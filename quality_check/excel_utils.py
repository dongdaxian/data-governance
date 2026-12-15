# -*- coding: utf-8 -*-
"""质检模块 Excel 输入输出适配层。"""

from common.excel_io import (
    ExcelColumnSpec,
    ExcelReadSpec,
    read_excel_rows,
    write_result_group,
)
from common.llm_client import append_module_log, format_token_stats_summary
from quality_check.constants import (
    COL_CHECK_RESULT,
    COL_FAIL_REASON,
    COL_SOFT_CHECK_RESULT,
    INPUT_COLUMNS,
)
from quality_check.state import RowData


READ_SPEC = ExcelReadSpec(
    columns=tuple(
        ExcelColumnSpec(key, name, required=key != "enum_values")
        for key, name in INPUT_COLUMNS.items()
    )
)

RESULT_COLUMNS = (
    COL_CHECK_RESULT,
    COL_FAIL_REASON,
    COL_SOFT_CHECK_RESULT,
)
PREWRITE_COLUMNS = (INPUT_COLUMNS["enum_values"],)


def read_excel(file_path: str) -> list[RowData]:
    """读取申请单 Excel 并初始化质检行对象。"""
    def row_factory(index: int, values: dict[str, str]) -> RowData:
        return RowData(
            index=index,
            table_name=values["table_name"],
            field_name=values["field_name"],
            field_type=values["field_type"],
            domain_type=values["domain_type"],
            data_example=values["data_example"],
            is_enum=values["is_enum"],
            business_meaning=values["business_meaning"],
            enum_values=values["enum_values"],
            rule_issues=[],
            rule_passed=True,
            is_meaningful=True,
            meaning_reason="",
            normalized_enum="",
            flag_issues=[],
            check_result="",
            fail_reason="",
        )

    return read_excel_rows(file_path, READ_SPEC, row_factory)


def _prewrite_row_to_cells(row: dict) -> dict[str, object]:
    """枚举值列不属于新增结果组，但仍需在质检输出中覆盖。"""
    return {
        INPUT_COLUMNS["enum_values"]: row["normalized_enum"] or row["enum_values"],
    }


def _row_to_cells(row: dict) -> dict[str, object]:
    return {
        COL_CHECK_RESULT: row["check_result"],
        COL_FAIL_REASON: row["fail_reason"],
        COL_SOFT_CHECK_RESULT: row.get("soft_check_result", ""),
    }


def write_excel(file_path: str, rows: list[RowData], input_file: str):
    """复制输入文件并写入质检结果，保留原始格式和全部数据行。

    结果列按列名原地覆盖：输出文件再次作为输入时不会追加重复列。
    """
    write_result_group(
        file_path,
        input_file,
        rows,
        result_columns=RESULT_COLUMNS,
        group_header="质量检查结果",
        row_to_cells=_row_to_cells,
        prewrite_columns=PREWRITE_COLUMNS,
        prewrite_row_to_cells=_prewrite_row_to_cells,
    )

    sorted_rows = sorted(rows, key=lambda row: row["index"])
    print(f"结果已写入: {file_path}")
    total = len(sorted_rows)
    passed = sum(1 for row in sorted_rows if row["check_result"] == "通过")
    detail = f"  总计: {total} 行 | 通过: {passed} | 不通过: {total - passed}"
    print(detail)

    try:
        token_log = format_token_stats_summary()
        print(token_log)
        append_module_log("quality_check", "\n" + token_log + "\n")
    except Exception as error:
        print(f"  [WARNING] 写入 token 统计日志失败: {error}")
