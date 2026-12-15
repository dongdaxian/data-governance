"""LLM 客户端通用封装 -- 使用 LangChain ChatOpenAI 接入火山引擎 GLM-5.2。

通过 with_structured_output 实现 Pydantic Schema 约束的结构化输出，
内置重试机制应对偶发的 API 超时或格式异常。

本模块只负责**单次调用**（建客户端、错误分类、分类重试、token/日志）；
**批次调度**（切批、并发、补跑、熔断）在 common/llm_batch.py。
"""

import datetime
import json
import os
import time
from dataclasses import dataclass

import httpx
from langchain_core.messages import SystemMessage, HumanMessage
from langchain_openai import ChatOpenAI

from config import (
    API_KEY,
    BASE_URL,
    LLM_MODEL,
    LLM_TEMPERATURE,
    LLM_MAX_TOKENS,
    LLM_REQUEST_TIMEOUT,
    LLM_CONNECT_TIMEOUT,
    LLM_TIMEOUT_RETRIES,
    LLM_FORMAT_RETRIES,
    LLM_RATELIMIT_RETRIES,
    MAX_RETRIES,
)

from common.exceptions import (
    LLMAuthError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMUnknownError,
    LLMResponseFormatError,
    NonRetryableError,
)


# ============================================================
# LLM 调用日志（logs/<模块>/<模块>_<时间戳>.txt）
# ============================================================

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_ROOT = os.path.join(PROJECT_ROOT, "logs")

# 进程内按模块缓存日志文件路径：一个模块一次运行只生成一个文件
_log_paths: dict[str, str] = {}


def _get_log_path(module: str) -> str:
    """按模块生成日志文件路径（首次调用时创建，文件名含程序开始时间戳）。"""
    if module not in _log_paths:
        sub = os.path.join(LOG_ROOT, module)
        os.makedirs(sub, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(sub, f"{module}_{ts}.txt")
        n = 2
        while os.path.exists(path):
            path = os.path.join(sub, f"{module}_{ts}_{n}.txt")
            n += 1
        _log_paths[module] = path
    return _log_paths[module]


def _append_log(module: str, text: str) -> None:
    """向模块日志文件追加内容；失败仅打印警告，不影响主流程。"""
    try:
        path = _get_log_path(module)
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        print(f"  [WARNING] 写入 LLM 日志失败: {e}")


def append_module_log(module: str, text: str) -> None:
    """向模块日志文件追加内容（供非 LLM 调用方复用同一模块日志文件）。"""
    _append_log(module, text)


def module_log_path(module: str) -> str:
    """返回本模块本次运行的日志文件路径（与 append_module_log 写入同一文件）。

    供入口在熔断提示中指明完整堆栈的落点；首次调用会创建日志目录并按当前
    时间生成文件名，之后再调用返回同一路径。
    """
    return _get_log_path(module)


def _result_to_json(result) -> str:
    """将 LLM 结构化结果序列化为便于阅读的 JSON 字符串。

    注意：pydantic 2.x 的 model_dump_json() 不接受 ensure_ascii 参数（传了会抛
    TypeError，且此处异常会被上层误判为「LLM 返回格式异常」触发无谓重试）；
    其默认输出即不转义非 ASCII 字符，中文可读性与 json.dumps(ensure_ascii=False) 一致。
    """
    if hasattr(result, "model_dump_json"):
        return result.model_dump_json(indent=2)
    if isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False, indent=2)
    return str(result)


# ============================================================
# Token 用量统计（进程内累计；所有走 call_with_retry 的成功调用都会计入）
# ============================================================

# 按 (module, label) 累计：命中缓存输入 / 未命中缓存输入 / 输出 token
_token_stats: dict[tuple[str, str], dict[str, int]] = {}


def estimate_tokens(text) -> int:
    """字符数近似 token 数（中文为主场景，1 token ≈ 2 字符，偏保守取大）。

    仅用于 API 未返回 usage 时的兜底估算。
    """
    n = len(str(text or ""))
    return max(1, n // 2)


def _extract_usage(result) -> tuple[int, int, int]:
    """从 LLM 返回中提取 (命中缓存输入, 未命中缓存输入, 输出) token 数。

    优先读 result.usage_metadata 的 input_token_details / output_tokens；
    缺失时返回全 0（由调用方回退字符估算）。
    """
    usage = getattr(result, "usage_metadata", None)
    if usage is not None:
        input_details = getattr(usage, "input_token_details", None) or {}
        cached = int(getattr(input_details, "cache_read", None) or 0)
        uncached = int(getattr(input_details, "cache_creation", None) or 0)
        input_tokens = int(getattr(usage, "input_tokens", None) or 0)
        if uncached == 0 and input_tokens:
            uncached = max(0, input_tokens - cached)
        output = int(getattr(usage, "output_tokens", None) or 0)
        return cached, uncached, output
    return 0, 0, 0


def _accumulate_call_token_usage(module: str, label: str, system_text: str, user_text: str, result) -> None:
    """累计一次成功调用的 token 用量。

    优先使用 API 返回的 usage_metadata（含命中/未命中缓存输入、输出 token）；
    若 API 未返回 usage（或全为 0），则回退字符估算：system=命中缓存输入，
    user=未命中缓存输入，输出按返回内容字符数估算。
    """
    cached, uncached, output = _extract_usage(result)
    if cached == 0 and uncached == 0 and output == 0:
        cached = estimate_tokens(system_text)
        uncached = estimate_tokens(user_text)
        output = estimate_tokens(_result_to_json(result))
    bucket = _token_stats.setdefault((module, label), {"cached_input": 0, "uncached_input": 0, "output": 0})
    bucket["cached_input"] += cached
    bucket["uncached_input"] += uncached
    bucket["output"] += output


def get_token_stats_summary() -> dict:
    """返回当前 token 统计：总量 + 按 (模块, 调用类型) 拆分。"""
    totals = {"cached_input": 0, "uncached_input": 0, "output": 0}
    breakdown = []
    for (module, label), b in sorted(_token_stats.items()):
        totals["cached_input"] += b["cached_input"]
        totals["uncached_input"] += b["uncached_input"]
        totals["output"] += b["output"]
        breakdown.append({
            "module": module,
            "label": label,
            "cached_input": b["cached_input"],
            "uncached_input": b["uncached_input"],
            "output": b["output"],
        })
    return {"totals": totals, "breakdown": breakdown}


def format_token_stats_summary() -> str:
    """格式化当前 token 统计为可读文本（写日志用）。"""
    info = get_token_stats_summary()
    t = info["totals"]
    total_input = t["cached_input"] + t["uncached_input"]
    lines = [
        f"Token 统计: 命中缓存输入={t['cached_input']} | 未命中缓存输入={t['uncached_input']} | "
        f"输出={t['output']} | 输入合计={total_input} | 总token={total_input + t['output']}"
    ]
    for b in info["breakdown"]:
        lines.append(
            f"  [{b['module']}/{b['label']}] 命中={b['cached_input']} "
            f"未命中={b['uncached_input']} 输出={b['output']}"
        )
    return "\n".join(lines)


def get_llm() -> ChatOpenAI:
    """创建 LLM 实例。

    request_timeout：分两级控制——
        connect：建连超时，连接层问题快速失败，不陪着等读超时；
        read：等模型返回的上限（LLM_REQUEST_TIMEOUT，默认 300 秒）。
        接口偶发极慢时可长达数分钟，设上限后交由 call_with_retry 的退避重试处理，
        避免整体卡死。
    max_retries=0：关闭 SDK 内置重试，重试策略统一由 call_with_retry 控制，
        避免 SDK(2 次) × 自研(5 次) 叠加放大调用量。
    """
    return ChatOpenAI(
        model=LLM_MODEL,
        api_key=API_KEY,
        base_url=BASE_URL,
        temperature=LLM_TEMPERATURE,
        max_tokens=LLM_MAX_TOKENS,
        request_timeout=httpx.Timeout(
            connect=LLM_CONNECT_TIMEOUT,
            read=LLM_REQUEST_TIMEOUT,
            write=60,
            pool=LLM_CONNECT_TIMEOUT,
        ),
        max_retries=0,
    )


def translate_llm_error(e: Exception):
    """将 LLM 原始异常翻译为分类异常。

    注意：LLMResponseFormatError 归为可重试——结构化输出偶发格式抖动
    （function call 未触发等）快速重试即可恢复，与原快速重试逻辑一致。
    """
    try:
        import openai
    except ImportError:
        openai = None

    if openai is not None:
        if isinstance(e, openai.AuthenticationError):
            return LLMAuthError(f"LLM API Key 无效或过期: {e}")
        if isinstance(e, openai.RateLimitError):
            return LLMRateLimitError(f"LLM 触发限流: {e}")
        if isinstance(e, (openai.APITimeoutError, openai.APIConnectionError)):
            return LLMTimeoutError(f"LLM 网络超时/连接错误: {e}")

    if isinstance(e, (ValueError, KeyError)):
        return LLMResponseFormatError(f"LLM 返回格式异常: {e}")

    return LLMUnknownError(f"未分类 LLM 错误: {type(e).__name__}: {e}")


# ============================================================
# 重试策略：按错误类型区分次数与退避
# ============================================================

@dataclass(frozen=True)
class RetryPolicy:
    """单次调用的重试策略。

    max_attempts: 总尝试次数（含首次），1 表示不重试。
    backoff:      第 n 次失败后的等待秒数；轮次超出序列长度时取最后一档。
    """
    max_attempts: int
    backoff: tuple = ()


RETRY_POLICIES = {
    # 鉴权/配置类：重试无意义，立即失败
    LLMAuthError: RetryPolicy(1),
    # 结构化输出格式抖动：1 秒快重试，5 次机会
    LLMResponseFormatError: RetryPolicy(
        max(1, LLM_FORMAT_RETRIES), (1,) * max(0, LLM_FORMAT_RETRIES - 1)
    ),
    # 超时/连接中断：单次等待已经很长，次数不宜多
    LLMTimeoutError: RetryPolicy(max(1, LLM_TIMEOUT_RETRIES), (1, 2, 4, 8)),
    # 限流：需要冷却，退避更长
    LLMRateLimitError: RetryPolicy(max(1, LLM_RATELIMIT_RETRIES), (5, 10, 20, 30)),
    # 未分类：可能是瞬时故障，也可能是确定性缺陷，只做有限重试
    LLMUnknownError: RetryPolicy(2, (1,)),
}

DEFAULT_RETRY_POLICY = RetryPolicy(max(1, MAX_RETRIES), (1, 2, 4, 8, 16))


def get_retry_policy(translated: Exception) -> RetryPolicy:
    """按已翻译的异常类型取重试策略；未登记的走默认策略。"""
    if isinstance(translated, NonRetryableError):
        return RetryPolicy(1)
    return RETRY_POLICIES.get(type(translated), DEFAULT_RETRY_POLICY)


def call_with_retry(
    llm: ChatOpenAI,
    schema,
    system_text: str,
    user_text: str,
    module: str = "general",
    label: str = "",
):
    """带重试的结构化输出调用，并把每次输入/输出追加到 logs/<module>/ 下的 txt 日志。

    重试次数与退避按错误类型决定（见 RETRY_POLICIES）：
    鉴权 1 次、格式 5 次×1s、超时 3 次×1/2s、限流 3 次×5/10s、未分类 2 次×1s。
    """
    structured_llm = llm.with_structured_output(schema, method="function_calling")
    messages = [SystemMessage(content=system_text), HumanMessage(content=user_text)]

    model_name = getattr(llm, "model_name", None) or LLM_MODEL

    attempt = 0
    while True:
        attempt += 1
        print(f"  [LLM 调用] 第 {attempt} 次尝试")
        print(f"  [LLM 调用] system({len(system_text)}字): {system_text}")
        print(f"  [LLM 调用] user({len(user_text)}字): {user_text}")
        _append_log(
            module,
            "\n" + "=" * 60
            + f"\n[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
            + f"模块: {module} | 调用: {label or '-'} | 模型: {model_name} | 第 {attempt} 次尝试"
            + f"\n--- system ---\n{system_text}"
            + f"\n--- user ---\n{user_text}\n",
        )
        start = time.perf_counter()
        try:
            result = structured_llm.invoke(messages)
            elapsed = time.perf_counter() - start
            print(f"  [LLM 调用] 耗时 {elapsed:.1f}秒，返回: {result}")
            if result is None:
                raise ValueError("LLM returned None (function call not invoked)")
            _append_log(
                module,
                f"--- result ---\n{_result_to_json(result)}\n"
                f"耗时 {elapsed:.1f}秒\n",
            )
            # 累计 token 用量（命中/未命中缓存输入、输出）
            _accumulate_call_token_usage(module, label, system_text, user_text, result)
            return result
        except Exception as e:
            elapsed = time.perf_counter() - start
            translated = translate_llm_error(e)
            policy = get_retry_policy(translated)
            # 鉴权/配置类错误重试无意义，立刻向上抛
            if isinstance(translated, NonRetryableError):
                _append_log(module, f"--- error ---\n{e}\n")
                raise translated from e
            if attempt >= policy.max_attempts:
                _append_log(module, f"--- error ---\n{e}\n")
                raise RuntimeError(
                    f"LLM 调用失败（共尝试 {attempt} 次，最后错误：{translated}）: {e}"
                ) from e
            # 按策略表取本次失败后的等待时长（超时/限流为指数退避，格式抖动为 1 秒）
            idx = min(attempt - 1, len(policy.backoff) - 1) if policy.backoff else 0
            wait = policy.backoff[idx] if policy.backoff else 0
            print(f"  [重试 {attempt}/{policy.max_attempts}] 本次耗时 {elapsed:.1f}秒，"
                  f"{wait}秒后重试... 错误: {translated}")
            _append_log(
                module,
                f"--- error (本次耗时 {elapsed:.1f}秒) ---\n{e}\n{wait}秒后重试\n",
            )
            time.sleep(wait)


def chunked(items: list, size: int):
    """将列表分块。"""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def build_row_result_map(results: list[dict]) -> tuple[dict, set]:
    """按 row_index 建立 LLM 结果索引，并识别重复返回的行号。"""
    result_map = {}
    duplicate_indices = set()
    for result in results:
        row_index = result["row_index"]
        if row_index in result_map:
            duplicate_indices.add(row_index)
        result_map[row_index] = result
    return result_map, duplicate_indices
