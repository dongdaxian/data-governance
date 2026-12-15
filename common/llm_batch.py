# -*- coding: utf-8 -*-
"""LLM 批次调度 -- 切批、并发/串行执行、两级补跑、熔断。

与 common/llm_client.py 的分工：
  llm_client：单次调用（建客户端、错误分类、分类重试、token/日志）；
  llm_batch ：把一批数据切成若干次调用，并保证**单批失败不污染其他批次**。

核心不变量：
  1. 单批失败不向外抛异常，只记入 failed_rows / missing_rows；
  2. 结果按批次号升序拼接，与输入顺序一致，不丢不重；
  3. 熔断（连续失败 / 失败占比 / 连续空返回达到阈值）是唯一会抛出的情况，
     且必须由节点原样上抛，不能被当作单行失败吞掉（见 raise_if_abort）；
     是否把异常上携带的已完成结果落盘由各业务模块自行决定（目前仅
     quality_check 消费 run 字段，其余模块交由 main.py 统一打印并以退出码 2 结束）。
"""

import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field

from config import (
    BATCH_RETRY_ROUNDS,
    MISSING_ROWS_RETRY_ROUNDS,
    MISSING_ROW_SINGLE_RETRY_ROUNDS,
    BATCH_ABORT_CONSECUTIVE,
    BATCH_ABORT_RATIO,
    BATCH_ABORT_MIN_SAMPLES,
    BATCH_EMPTY_ABORT_CONSECUTIVE,
    BATCH_EMPTY_ABORT_RATIO,
    BATCH_EMPTY_ABORT_MIN_SAMPLES,
)

from common.exceptions import LLMBatchAbortError
from common.llm_client import append_module_log


@dataclass
class BatchRun:
    """一轮批次执行的结果。

    items:        成功的行（按批次号升序、扁平存放），结构与各模块原有的扁平结果一致；
    failed_rows:  整批彻底失败的行（补跑后仍失败）；
    missing_rows: 批次成功、但补跑后仍缺的行（模型只返回了其中一部分）。

    熔断时整个 BatchRun 挂在 LLMBatchAbortError.run 上：只有 quality_check
    消费它（降级落盘），其余模块不消费，见 common/exceptions.py。
    """
    items: list = field(default_factory=list)
    failed_rows: list = field(default_factory=list)
    missing_rows: list = field(default_factory=list)
    ok_batches: int = 0
    failed_batches: int = 0
    empty_batches: int = 0
    recovered_batches: int = 0   # 发生过"漏行补跑并恢复"的批次数
    recovered_rows: int = 0      # 靠补跑才拿回来的行数
    total_batches: int = 0
    aborted: bool = False
    abort_reason: str = ""
    elapsed: float = 0.0


def raise_if_abort(e: BaseException) -> None:
    """在节点的 except 分支里调用：熔断异常必须继续向上抛。

    普通批次失败已在 run_batches 内部消化，不会到达这里；一旦到达，
    说明是本轮熔断，必须终止流程，而不是把整表写成"未返回"或整表兜底值。
    上抛后由各模块自行决定是否降级（目前仅 quality_check）；未消费的
    模块由 `main.py` 入口统一打印原因/日志/文件状态并以退出码 2 结束。
    """
    if isinstance(e, LLMBatchAbortError):
        raise e


def _rows_range(batch: list[dict]) -> str:
    try:
        return f"行 {batch[0]['row_index']}~{batch[-1]['row_index']}"
    except (KeyError, IndexError):
        return "行 ?"


def _format_row_indices(rows: list[dict]) -> str:
    """格式化失败/漏行行号，便于模块日志保留批处理失败原因。"""
    indices = sorted({row.get("row_index") for row in rows if row.get("row_index") is not None})
    return ", ".join(str(index) for index in indices)


def run_batches(
    batch_fn,
    llm,
    rows: list[dict],
    *,
    label: str,
    batch_size: int,
    concurrency: int = 1,
    module: str = "",
    batch_retry_rounds: int = None,
    missing_row_retry_rounds: int = None,
    abort_consecutive: int = None,
    abort_ratio: float = None,
    abort_min_samples: int = None,
) -> BatchRun:
    """切批执行，单批失败不影响其他批次；返回成功结果与失败行。

    Args:
        batch_fn: 单批调用函数，签名 (llm, batch) -> 带 .results 列表的对象。
        rows: 待处理行，每行须含 "row_index"。
        label: 日志标签（如"业务含义检查"）。
        batch_size: 每批行数。
        concurrency: 并发批次数；1 表示顺序执行且不建线程池。
        module: 日志目录名，失败堆栈会追加到该模块的日志文件。

    Raises:
        LLMBatchAbortError: 触发熔断（连续失败过多或失败率过高）。
    """
    retry_rounds = BATCH_RETRY_ROUNDS if batch_retry_rounds is None else batch_retry_rounds
    missing_rounds = (MISSING_ROWS_RETRY_ROUNDS if missing_row_retry_rounds is None
                      else missing_row_retry_rounds)
    single_missing_rounds = MISSING_ROW_SINGLE_RETRY_ROUNDS
    cfg = {
        "consecutive": BATCH_ABORT_CONSECUTIVE if abort_consecutive is None else abort_consecutive,
        "ratio": BATCH_ABORT_RATIO if abort_ratio is None else abort_ratio,
        "min_samples": BATCH_ABORT_MIN_SAMPLES if abort_min_samples is None else abort_min_samples,
        "empty_consecutive": BATCH_EMPTY_ABORT_CONSECUTIVE,
        "empty_ratio": BATCH_EMPTY_ABORT_RATIO,
        "empty_min_samples": BATCH_EMPTY_ABORT_MIN_SAMPLES,
    }

    t0 = time.perf_counter()
    batches = [rows[i:i + batch_size] for i in range(0, len(rows), batch_size)]
    total = len(batches)
    out = BatchRun(total_batches=total)
    if not batches:
        return out

    items_by_batch: dict[int, list] = {}
    failed_by_batch: dict[int, list[dict]] = {}
    missing_by_batch: dict[int, list[dict]] = {}
    stats = {
        "done": 0,
        "fail": 0,
        "consecutive": 0,
        "empty": 0,
        "consecutive_empty": 0,
        "recovered_batches": 0,
        "recovered_rows": 0,
        "aborted": False,
        "reason": "",
    }
    lock = threading.Lock()
    queue = deque(enumerate(batches))
    queue_lock = threading.Lock()

    def _log_failure(idx: int, e: Exception, round_no: int) -> None:
        print(f"  [WARNING] [{label}] 批次 {idx + 1}/{total} 第 {round_no} 轮失败：{e}")
        if module:
            append_module_log(
                module,
                f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{label}] "
                f"批次 {idx + 1}/{total} 第 {round_no} 轮失败：\n{traceback.format_exc()}\n",
            )

    def _call(batch: list[dict]) -> list:
        return list(batch_fn(llm, batch).results)

    def _fill_missing(batch: list[dict], got: list) -> tuple[list, list[dict]]:
        """批内漏行补跑；只接纳本批行号，防止重复或越界结果混入。"""
        have = {getattr(it, "row_index", None) for it in got}
        remaining = [r for r in batch if r["row_index"] not in have]
        for _ in range(missing_rounds):
            if not remaining:
                break
            wanted = {r["row_index"] for r in remaining}
            try:
                more = _call(remaining)
            except Exception:
                break
            got.extend(it for it in more if getattr(it, "row_index", None) in wanted)
            have = {getattr(it, "row_index", None) for it in got}
            remaining = [r for r in batch if r["row_index"] not in have]

        if remaining and single_missing_rounds > 0:
            for row in remaining[:]:
                for _ in range(single_missing_rounds):
                    try:
                        more = _call([row])
                    except Exception as e:
                        print(f"  [WARNING] [{label}] 行 {row['row_index']} 单行补跑失败：{e}")
                        if module:
                            append_module_log(
                                module,
                                f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{label}] "
                                f"行 {row['row_index']} 单行补跑失败：\n{traceback.format_exc()}\n",
                            )
                        break
                    got.extend(it for it in more if getattr(it, "row_index", None) == row["row_index"])
                    have = {getattr(it, "row_index", None) for it in got}
                    if row["row_index"] in have:
                        remaining.remove(row)
                        break
        return got, remaining

    def _one(idx: int, batch: list[dict], round_no: int):
        """跑一批；返回 (是否成功, 结果, 仍缺的行, 靠补跑恢复的行数)。"""
        print(f"  [{label}] 批次 {idx + 1}/{total}（{_rows_range(batch)}），"
              f"处理 {len(batch)} 行...")
        try:
            got = _call(batch)
            first_len = len(got)
            got, missing = _fill_missing(batch, got)
            return True, got, missing, len(got) - first_len
        except Exception as e:
            _log_failure(idx, e, round_no)
            return False, [], batch, 0

    def _record(idx: int, ok: bool, got: list, bad: list[dict], recovered: int,
                allow_abort: bool) -> None:
        with lock:
            stats["done"] += 1
            is_empty = ok and not got and len(bad) == len(batches[idx])
            if ok:
                items_by_batch[idx] = got
                if bad:
                    missing_by_batch[idx] = bad
                stats["consecutive"] = 0
            else:
                failed_by_batch[idx] = bad
                stats["consecutive"] += 1
                stats["fail"] += 1
            if recovered:
                stats["recovered_batches"] += 1
                stats["recovered_rows"] += recovered
            if is_empty:
                stats["empty"] += 1
                stats["consecutive_empty"] += 1
            else:
                stats["consecutive_empty"] = 0
            # 熔断判据只在第 0 轮（全量样本）判定：补跑轮的样本本就是"已失败批次"，
            # 连续失败是必然结果，据此熔断会造成误判。
            if allow_abort and not stats["aborted"]:
                if stats["consecutive_empty"] >= cfg["empty_consecutive"]:
                    stats["aborted"] = True
                    stats["reason"] = f"连续 {stats['consecutive_empty']} 批空返回"
                elif (stats["done"] >= cfg["empty_min_samples"]
                      and stats["empty"] / stats["done"] >= cfg["empty_ratio"]):
                    stats["aborted"] = True
                    stats["reason"] = (f"空返回批次占比 {stats['empty']}/{stats['done']} "
                                       f"≥ {cfg['empty_ratio']:.0%}")
                elif stats["consecutive"] >= cfg["consecutive"]:
                    stats["aborted"] = True
                    stats["reason"] = f"连续 {stats['consecutive']} 批失败"
                elif (stats["done"] >= cfg["min_samples"]
                      and stats["fail"] / stats["done"] >= cfg["ratio"]):
                    stats["aborted"] = True
                    stats["reason"] = (f"失败批次占比 {stats['fail']}/{stats['done']} "
                                       f"≥ {cfg['ratio']:.0%}")

    def _worker() -> None:
        while True:
            with lock:
                if stats["aborted"]:
                    return
            with queue_lock:
                if not queue:
                    return
                idx, batch = queue.popleft()
            ok, got, bad, recovered = _one(idx, batch, 1)
            _record(idx, ok, got, bad, recovered, allow_abort=True)

    if concurrency <= 1:
        _worker()
    else:
        threads = [threading.Thread(target=_worker, daemon=True) for _ in range(concurrency)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    # 补跑轮：只重跑整批失败的批次（每轮重置连续计数，避免跨轮累加）
    for round_no in range(2, retry_rounds + 2):
        if stats["aborted"] or not failed_by_batch:
            break
        stats["consecutive"] = 0
        for idx in list(failed_by_batch):
            if stats["aborted"]:
                break
            print(f"  [{label}] 批次 {idx + 1}/{total} 补跑（第 {round_no - 1} 轮）...")
            ok, got, bad, recovered = _one(idx, batches[idx], round_no)
            with lock:
                if recovered:
                    stats["recovered_batches"] += 1
                    stats["recovered_rows"] += recovered
                if ok:
                    items_by_batch[idx] = got
                    failed_by_batch.pop(idx, None)
                    if bad:
                        missing_by_batch[idx] = bad
                    stats["fail"] -= 1
                    stats["consecutive"] = 0
                else:
                    stats["consecutive"] += 1

    for idx in sorted(items_by_batch):
        out.items.extend(items_by_batch[idx])
        if items_by_batch[idx]:
            out.ok_batches += 1
    for idx in sorted(missing_by_batch):
        out.missing_rows.extend(missing_by_batch[idx])
    for idx in sorted(failed_by_batch):
        out.failed_rows.extend(failed_by_batch[idx])
        out.failed_batches += 1

    out.aborted = stats["aborted"]
    out.abort_reason = stats["reason"]
    out.empty_batches = stats["empty"]
    out.recovered_batches = stats["recovered_batches"]
    out.recovered_rows = stats["recovered_rows"]
    out.elapsed = time.perf_counter() - t0

    if out.recovered_rows:
        detail = (
            f"[{label}] 模型漏行后补跑恢复：{out.recovered_rows} 行"
            f"（涉及 {out.recovered_batches} 批），本路调用次数与耗时相应增加"
        )
        print(f"  [WARNING] {detail}")
        if module:
            append_module_log(module, f"\n[WARNING] {detail}\n")

    if out.failed_rows or out.missing_rows:
        detail = (
            f"[{label}] 批次执行完成后待复核："
            f"整批失败 {len(out.failed_rows)} 行（{_format_row_indices(out.failed_rows)}）；"
            f"模型漏返回 {len(out.missing_rows)} 行（{_format_row_indices(out.missing_rows)}）"
        )
        print(f"  [WARNING] {detail}")
        if module:
            append_module_log(module, f"\n[WARNING] {detail}\n")

    if out.aborted:
        # 只陈述事实（连续失败达到阈值并停止提交），不武断归因为"模型不可用"：
        # 批次函数自身持续报错同样会触发，原因需结合各批失败日志判断。
        msg = (f"[{label}] {out.abort_reason}，已停止提交后续批次"
               f"（成功 {out.ok_batches} 批 / 失败 {out.failed_batches} 批 / "
               f"空返回 {out.empty_batches} 批）")
        print(f"  [ERROR] {msg}")
        if module:
            append_module_log(module, f"\n[ERROR] {msg}\n")
        raise LLMBatchAbortError(msg, run=out)

    print(f"  [{label}] 完成：成功 {out.ok_batches} 批 / 失败 {out.failed_batches} 批"
          f" / 空返回 {out.empty_batches} 批"
          f" / 补跑恢复 {out.recovered_rows} 行"
          f" / 待复核 {len(out.failed_rows) + len(out.missing_rows)} 行"
          f" / 用时 {out.elapsed:.1f} 秒")
    return out
