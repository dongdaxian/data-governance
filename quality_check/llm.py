"""数据质量检查 -- 模块专用 LLM 调用。

包含业务含义检查和枚举值规范化的 LLM 调用逻辑。
批次调度（切批、并发、补跑、熔断）统一由 common/llm_batch.py 承担。
"""

import json

from config import BATCH_SIZE

from langchain_openai import ChatOpenAI

from common.llm_client import get_llm, call_with_retry
from common.llm_batch import run_batches
from common.exceptions import LLMBatchAbortError
from quality_check.state import (
    BusinessMeaningResult,
    EnumNormalizationResult,
    FieldTypeCheckResult,
    EnumAntonymResult,
    DataExampleCheckResult,
)
from quality_check.prompts import (
    BUSINESS_MEANING_SYSTEM,
    BUSINESS_MEANING_USER,
    ENUM_NORMALIZATION_SYSTEM,
    ENUM_NORMALIZATION_USER,
    FIELD_TYPE_CHECK_SYSTEM,
    FIELD_TYPE_CHECK_USER,
    ENUM_ANTONYM_SYSTEM,
    ENUM_ANTONYM_USER,
    DATA_EXAMPLE_CHECK_SYSTEM,
    DATA_EXAMPLE_CHECK_USER,
)


# 并发批次数：LLM 调用为 IO 密集，线程并发可显著提速（受 API 并发限制约束）
LLM_CONCURRENCY = 4

MODULE = "quality_check"


def _semantic_dict(item) -> dict:
    return {
        "row_index": item.row_index,
        "is_meaningful": item.is_meaningful,
        "reasoning": item.reasoning,
    }


def _enum_dict(item) -> dict:
    return {
        "row_index": item.row_index,
        "has_codes": item.has_codes,
        "needs_normalization": item.needs_normalization,
        "normalized": item.normalized,
        "reasoning": item.reasoning,
    }


def _type_dict(item) -> dict:
    return {
        "row_index": item.row_index,
        "is_correct": item.is_correct,
        "correct_type": item.correct_type,
        "reasoning": item.reasoning,
    }


def _antonym_dict(item) -> dict:
    return {
        "row_index": item.row_index,
        "is_antonym": item.is_antonym,
        "reasoning": item.reasoning,
    }


def _example_dict(item) -> dict:
    return {
        "row_index": item.row_index,
        "is_valid": item.is_valid,
        "reasoning": item.reasoning,
    }


def _run_route(batch_fn, llm, rows_data, label: str, mapper, abort) -> list[dict]:
    """跑一路批次调用，并把结果映射为模块约定的扁平字典。

    abort 为 None：保持原行为，熔断原样抛出。
    abort 为 dict：熔断降级——把**已完成批次**的结果返回，原因写入
    ``abort["reason"]``，由节点把缺依据的行按不通过落盘（说明写明"请重跑"）
    并决定退出码，避免整表作废。
    """
    try:
        out = run_batches(
            batch_fn, llm, rows_data,
            label=label, batch_size=BATCH_SIZE,
            concurrency=LLM_CONCURRENCY, module=MODULE,
        )
    except LLMBatchAbortError as e:
        if abort is None:
            raise
        abort["reason"] = str(e)
        run = getattr(e, "run", None)
        return [mapper(item) for item in (run.items if run else [])]
    return [mapper(item) for item in out.items]



# ============================================================
# 业务含义检查
# ============================================================

def check_business_meaning_batch(
    llm: ChatOpenAI,
    rows: list[dict],
) -> BusinessMeaningResult:
    """调用 LLM 批量检查业务含义是否有效。

    Args:
        llm: LLM 实例
        rows: [{"row_index": 0, "中文字段名": "...", "业务含义": "..."}, ...]

    Returns:
        BusinessMeaningResult
    """
    data_str = json.dumps(rows, ensure_ascii=False, indent=2)
    user_text = BUSINESS_MEANING_USER.format(data=data_str)
    return call_with_retry(
        llm, BusinessMeaningResult, BUSINESS_MEANING_SYSTEM, user_text,
        module="quality_check", label="业务含义检查",
    )


def check_business_meaning(
    llm: ChatOpenAI,
    rows_data: list[dict],
    abort: dict | None = None,
) -> list[dict]:
    """分批并发调用 LLM 检查业务含义，返回扁平结果列表。

    Args:
        llm: LLM 实例
        rows_data: [{"row_index": 0, "中文字段名": "...", "业务含义": "..."}, ...]
        abort: 传入 dict 时熔断降级为“返回已完成部分”，原因写入 abort["reason"]

    Returns:
        [{"row_index": 0, "is_meaningful": True, "reasoning": "..."}, ...]
    """
    return _run_route(
        check_business_meaning_batch, llm, rows_data,
        "业务含义检查", _semantic_dict, abort,
    )


# ============================================================
# 枚举值规范化
# ============================================================

def normalize_enum_batch(
    llm: ChatOpenAI,
    rows: list[dict],
) -> EnumNormalizationResult:
    """调用 LLM 批量规范化枚举值。

    Args:
        llm: LLM 实例
        rows: [{"row_index": 0, "枚举值": "..."}, ...]

    Returns:
        EnumNormalizationResult
    """
    data_str = json.dumps(rows, ensure_ascii=False, indent=2)
    user_text = ENUM_NORMALIZATION_USER.format(data=data_str)
    return call_with_retry(
        llm, EnumNormalizationResult, ENUM_NORMALIZATION_SYSTEM, user_text,
        module="quality_check", label="枚举值规范化",
    )


def normalize_enum_values(
    llm: ChatOpenAI,
    rows_data: list[dict],
    abort: dict | None = None,
) -> list[dict]:
    """分批并发调用 LLM 规范化枚举值，返回扁平结果列表。

    Args:
        llm: LLM 实例
        rows_data: [{"row_index": 0, "枚举值": "..."}, ...]
        abort: 传入 dict 时熔断降级为“返回已完成部分”，原因写入 abort["reason"]

    Returns:
        [{"row_index": 0, "has_codes": True, "needs_normalization": True,
          "normalized": "...", "reasoning": "..."}, ...]
    """
    return _run_route(
        normalize_enum_batch, llm, rows_data,
        "枚举值规范化", _enum_dict, abort,
    )


# ============================================================
# 字段所属类型检查
# ============================================================

def check_field_type_batch(
    llm: ChatOpenAI,
    rows: list[dict],
) -> FieldTypeCheckResult:
    """调用 LLM 批量检查字段所属类型是否正确。

    Args:
        llm: LLM 实例
        rows: [{"row_index": 0, "中文字段名": "...", "业务定义": "...", "字段所属类型": "..."}, ...]

    Returns:
        FieldTypeCheckResult
    """
    data_str = json.dumps(rows, ensure_ascii=False, indent=2)
    user_text = FIELD_TYPE_CHECK_USER.format(data=data_str)
    return call_with_retry(
        llm, FieldTypeCheckResult, FIELD_TYPE_CHECK_SYSTEM, user_text,
        module="quality_check", label="所属类型检查",
    )


def check_field_types(
    llm: ChatOpenAI,
    rows_data: list[dict],
    abort: dict | None = None,
) -> list[dict]:
    """分批并发调用 LLM 检查字段所属类型，返回扁平结果列表。

    Args:
        llm: LLM 实例
        rows_data: [{"row_index": 0, "中文字段名": "...", "业务定义": "...", "字段所属类型": "..."}, ...]
        abort: 传入 dict 时熔断降级为“返回已完成部分”，原因写入 abort["reason"]

    Returns:
        [{"row_index": 0, "is_correct": True, "correct_type": "", "reasoning": "..."}, ...]
    """
    return _run_route(
        check_field_type_batch, llm, rows_data,
        "所属类型检查", _type_dict, abort,
    )


# ============================================================
# 枚举值反义词判断
# ============================================================

def check_enum_antonym_batch(
    llm: ChatOpenAI,
    rows: list[dict],
) -> EnumAntonymResult:
    """调用 LLM 批量判断枚举值两项词语是否互补二元对立。

    Args:
        llm: LLM 实例
        rows: [{"row_index": 0, "中文字段名": "...", "词语1": "通过", "词语2": "不通过"}, ...]

    Returns:
        EnumAntonymResult
    """
    data_str = json.dumps(rows, ensure_ascii=False, indent=2)
    user_text = ENUM_ANTONYM_USER.format(data=data_str)
    return call_with_retry(
        llm, EnumAntonymResult, ENUM_ANTONYM_SYSTEM, user_text,
        module="quality_check", label="枚举反义词检查",
    )


def check_enum_antonyms(
    llm: ChatOpenAI,
    rows_data: list[dict],
    abort: dict | None = None,
) -> list[dict]:
    """并发分批调用 LLM 判断枚举值两项码值是否互补二元对立，返回扁平结果列表。

    Args:
        llm: LLM 实例
        rows_data: [{"row_index": 0, "中文字段名": "...", "枚举值1": "通过", "枚举值2": "不通过"}, ...]
        abort: 传入 dict 时熔断降级为“返回已完成部分”，原因写入 abort["reason"]

    Returns:
        [{"row_index": 0, "is_antonym": True, "reasoning": "..."}, ...]
    """
    return _run_route(
        check_enum_antonym_batch, llm, rows_data,
        "枚举反义词检查", _antonym_dict, abort,
    )


# ============================================================
# 数据示例语义检查
# ============================================================

def check_data_example_batch(
    llm: ChatOpenAI,
    rows: list[dict],
) -> DataExampleCheckResult:
    """调用 LLM 批量检查数据示例语义风险。

    Args:
        llm: LLM 实例
        rows: 数据示例检查输入列表

    Returns:
        DataExampleCheckResult
    """
    data_str = json.dumps(rows, ensure_ascii=False, indent=2)
    user_text = DATA_EXAMPLE_CHECK_USER.format(data=data_str)
    return call_with_retry(
        llm, DataExampleCheckResult, DATA_EXAMPLE_CHECK_SYSTEM, user_text,
        module="quality_check", label="数据示例语义检查",
    )


def check_data_examples(
    llm: ChatOpenAI,
    rows_data: list[dict],
    abort: dict | None = None,
) -> list[dict]:
    """分批并发调用 LLM 检查数据示例，返回扁平结果列表。

    Args:
        llm: LLM 实例
        rows_data: [{"row_index": 0, "中文字段名": "...", ...}, ...]
        abort: 传入 dict 时熔断降级为“返回已完成部分”，原因写入 abort["reason"]

    Returns:
        [{"row_index": 0, "is_valid": True, "reasoning": "..."}, ...]
    """
    return _run_route(
        check_data_example_batch, llm, rows_data,
        "数据示例语义检查", _example_dict, abort,
    )
