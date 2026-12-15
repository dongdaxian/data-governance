"""数据治理工具 -- 统一入口。

用法：
  python main.py quality-check --input 输入.xlsx --output 输出.xlsx
  python main.py standard-mapping --input 输入.xlsx --output 输出.xlsx
  python main.py enum-standard-mapping --input 输入.xlsx --output 输出.xlsx
  python main.py standard-maintenance --input 输入.xlsx --output 输出.xlsx

示例：
  python main.py quality-check --input data/qc_input.xlsx --output data/qc_output.xlsx
"""

# 必须在任何业务模块 import 之前加载 .env，
# 否则依赖链（如 common.llm_client -> huggingface_hub）会在环境变量生效前读取
# HF_HUB_OFFLINE / TRANSFORMERS_OFFLINE 等配置，导致离线模式不生效
from dotenv import load_dotenv

load_dotenv()

import argparse
import sys
import os
import time
import traceback


# ============================================================
# 进程退出码（不是 POSIX 标准语义，是本项目自定的约定，改这里即可）
#   0 = 正常跑完。数据判"不通过"也算跑完，结论在 Excel 里，不影响退出码。
#   1 = 程序或输入有问题（如输入文件不存在、Excel 结构缺列、代码异常），
#       会打印错误堆栈，结果不可用。
#   2 = 模型调用连续失败触发熔断，本次未全部完成：
#       可能是大模型服务不可用，也可能是调用本身持续报错；完整堆栈见当次模块日志
#       （logs/<模块>/），修复后重跑即可。四个子命令一致。
# ============================================================

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_LLM_UNAVAILABLE = 2


def _report_llm_abort(error, output_file: str, module: str, label: str, started_at: float) -> None:
    """打印熔断提示：原因、当次日志路径、本次是否写出输出文件。

    文件状态按修改时间判断"本次是否写过"，不用 `os.path.exists`：
    输出路径上可能已有上一轮的文件（或 --input 与 --output 同路径），
    不能说成本次已写出部分结果。
    """
    from common.llm_client import append_module_log, module_log_path

    log_path = ""
    try:
        append_module_log(
            module,
            f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{label}] 模型调用熔断，完整堆栈：\n"
            f"{traceback.format_exc()}\n",
        )
        log_path = module_log_path(module)
    except Exception as exc:
        print(f"  [WARNING] 写入熔断堆栈日志失败: {exc}")

    has_output = os.path.exists(output_file)
    written_now = has_output and os.path.getmtime(output_file) >= started_at

    print("\n" + "=" * 60)
    print(f"  [ERROR] 模型调用连续失败，本次{label}未全部完成")
    print(f"  判定依据：{error}")
    print("  连续多批调用失败可能是大模型服务不可用，也可能是调用本身持续报错；")
    if log_path:
        print(f"  完整堆栈见本次日志：{log_path}")
    if written_now:
        print(f"  本次已写出部分结果：{output_file}")
        print("  已完成的行已有结果，未处理的行结果列为空；该文件不代表完整结论，请修复后重跑")
    elif has_output:
        print(f"  本次未写出结果文件：{output_file}")
        print("  该路径上的现有文件是上一轮留下的，未被本次更新；请修复后重跑本文件")
    else:
        print("  本次未生成结果文件；请修复后重跑本文件")
    print("=" * 60)


def _invoke_or_abort(app, initial_state: dict, output_file: str, module: str, label: str):
    """执行工作流；模型调用熔断时打印原因/日志/文件状态并以退出码 2 结束。

    只捕获 LLMBatchAbortError：其余异常（输入错、代码 bug 等）照常抛出，
    保留堆栈并以退出码 1 结束。供落标、枚举落标、标准维护三个入口共用；
    质检的熔断不抛异常（节点降级写盘后走 state.abort_reason），不经此处。
    """
    from common.exceptions import LLMBatchAbortError

    started_at = time.time()
    try:
        return app.invoke(initial_state, config={"recursion_limit": 100})
    except LLMBatchAbortError as e:
        _report_llm_abort(e, output_file, module, label, started_at)
        sys.exit(EXIT_LLM_UNAVAILABLE)


def run_quality_check(args):
    """运行数据质量检查。"""
    from quality_check.graph import build_graph

    input_file = args.input
    if not os.path.exists(input_file):
        print(f"错误：输入文件不存在: {input_file}")
        sys.exit(EXIT_ERROR)

    output_file = args.output
    if output_file is None:
        base, ext = os.path.splitext(input_file)
        output_file = f"{base}_output{ext}"

    print("=" * 60)
    print("  数据质量检查工具")
    print(f"  输入文件: {input_file}")
    print(f"  输出文件: {output_file}")
    print("=" * 60)

    # 构建并执行工作流
    app = build_graph()

    initial_state = {
        "rows": [],
        "input_file": input_file,
        "output_file": output_file,
        "semantic_results": [],
        "enum_results": [],
    }

    final_state = app.invoke(initial_state, config={"recursion_limit": 100})
    abort_reason = (final_state or {}).get("abort_reason", "")
    if abort_reason:
        from common.llm_client import module_log_path

        print("\n" + "=" * 60)
        print("  [ERROR] 模型调用连续失败，本次检查未全部完成")
        print(f"  原因：{abort_reason}")
        print("  连续多批调用失败可能是大模型服务不可用，也可能是调用本身持续报错；")
        print(f"  各批失败过程见本次日志：{module_log_path('quality_check')}")
        print(f"  已完成部分已写入：{output_file}")
        print("  缺少模型依据的行已判「不通过」，说明列写明「LLM 中断…请重跑」；")
        print("  这些行不是数据问题，修复后重跑本文件即可")
        print("=" * 60)
        sys.exit(EXIT_LLM_UNAVAILABLE)

    print("\n" + "=" * 60)
    print("  检查完成！")
    print(f"  结果文件: {output_file}")
    print("=" * 60)


def run_standard_mapping(args):
    """运行落标处理。"""
    from standard_mapping.graph import build_graph

    input_file = args.input
    if not os.path.exists(input_file):
        print(f"错误：输入文件不存在: {input_file}")
        sys.exit(EXIT_ERROR)

    output_file = args.output
    if output_file is None:
        base, ext = os.path.splitext(input_file)
        output_file = f"{base}_output{ext}"

    print("=" * 60)
    print("  落标处理工具")
    print(f"  输入文件: {input_file}")
    print(f"  输出文件: {output_file}")
    print("=" * 60)

    # 构建并执行工作流
    app = build_graph()

    initial_state = {
        "rows": [],
        "input_file": input_file,
        "output_file": output_file,
        "domain_results": [],
        "selection_results": [],
        "include_candidates": True,
    }

    _invoke_or_abort(app, initial_state, output_file, "standard_mapping", "落标处理")

    print("\n" + "=" * 60)
    print("  落标处理完成！")
    print(f"  结果文件: {output_file}")
    print("=" * 60)


def run_enum_standard_mapping(args):
    """运行代码枚举类字段落标处理。"""
    from enum_standard_mapping.graph import build_graph

    input_file = args.input
    if not os.path.exists(input_file):
        print(f"错误：输入文件不存在: {input_file}")
        sys.exit(EXIT_ERROR)

    output_file = args.output
    if output_file is None:
        base, ext = os.path.splitext(input_file)
        output_file = f"{base}_output{ext}"

    print("=" * 60)
    print("  代码枚举类字段落标处理工具")
    print(f"  输入文件: {input_file}")
    print(f"  输出文件: {output_file}")
    print("=" * 60)

    app = build_graph()

    initial_state = {
        "rows": [],
        "input_file": input_file,
        "output_file": output_file,
        "selection_results": [],
        "include_candidates": args.include_candidates,
    }

    _invoke_or_abort(app, initial_state, output_file, "enum_standard_mapping", "枚举落标处理")

    print("\n" + "=" * 60)
    print("  枚举落标处理完成！")
    print(f"  结果文件: {output_file}")
    print("=" * 60)


def run_standard_maintenance(args):
    """运行标准维护。"""
    from standard_maintenance.graph import build_graph

    input_file = args.input
    if not os.path.exists(input_file):
        print(f"错误：输入文件不存在: {input_file}")
        sys.exit(EXIT_ERROR)

    output_file = args.output
    if output_file is None:
        base, ext = os.path.splitext(input_file)
        output_file = f"{base}_output{ext}"

    print("=" * 60)
    print("  标准维护工具（字典新增逻辑）")
    print(f"  输入文件: {input_file}")
    print(f"  输出文件: {output_file}")
    print("=" * 60)

    # 构建并执行工作流
    app = build_graph()

    initial_state = {
        "rows": [],
        "input_file": input_file,
        "output_file": output_file,
    }

    _invoke_or_abort(app, initial_state, output_file, "standard_maintenance", "标准维护")

    print("\n" + "=" * 60)
    print("  标准维护完成！")
    print(f"  结果文件: {output_file}")
    print("=" * 60)


def main():
    parser = argparse.ArgumentParser(description="数据治理工具")
    subparsers = parser.add_subparsers(dest="command", help="选择功能模块")

    # quality-check
    qc_parser = subparsers.add_parser("quality-check", help="数据质量检查")
    qc_parser.add_argument("--input", "-i", required=True, help="输入 Excel 文件路径")
    qc_parser.add_argument("--output", "-o", default=None, help="输出 Excel 文件路径（默认在输入文件名后加 _output）")

    # standard-mapping
    sm_parser = subparsers.add_parser("standard-mapping", help="落标处理")
    sm_parser.add_argument("--input", "-i", required=True, help="输入 Excel 文件路径")
    sm_parser.add_argument("--output", "-o", default=None, help="输出 Excel 文件路径（默认在输入文件名后加 _output）")
    sm_parser.add_argument(
        "--include-candidates",
        action="store_true",
        help="输出中附带候选标准及得分明细列（测试/调试用，默认关闭）",
    )

    # enum-standard-mapping
    esm_parser = subparsers.add_parser("enum-standard-mapping", help="代码枚举类字段落标处理")
    esm_parser.add_argument("--input", "-i", required=True, help="输入 Excel 文件路径")
    esm_parser.add_argument("--output", "-o", default=None, help="输出 Excel 文件路径（默认在输入文件名后加 _output）")
    esm_parser.add_argument(
        "--include-candidates",
        action="store_true",
        help="输出中附带候选及得分明细列（测试/调试用，默认关闭）",
    )

    # standard-maintenance
    stm_parser = subparsers.add_parser("standard-maintenance", help="标准维护")
    stm_parser.add_argument("--input", "-i", required=True, help="输入 Excel 文件路径")
    stm_parser.add_argument("--output", "-o", default=None, help="输出 Excel 文件路径（默认在输入文件名后加 _output）")

    args = parser.parse_args()
    if args.command == "quality-check":
        run_quality_check(args)
    elif args.command == "standard-mapping":
        run_standard_mapping(args)
    elif args.command == "enum-standard-mapping":
        run_enum_standard_mapping(args)
    elif args.command == "standard-maintenance":
        run_standard_maintenance(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
