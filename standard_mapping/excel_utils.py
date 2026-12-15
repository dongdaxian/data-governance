"""落标处理模块 Excel 输入输出适配层。"""

from common.excel_io import (
    ExcelColumnSpec,
    ExcelReadSpec,
    read_excel_rows,
    write_result_group,
)
from common.llm_client import append_module_log, format_token_stats_summary
from standard_mapping.constants import (
    COL_CANDIDATES,
    COL_LLM_REASON,
    COL_MAPPING_RESULT,
    COL_SELECTED_STD_ID,
    COL_SELECTED_STD_NAME,
    INPUT_COLUMNS,
)
from standard_mapping.state import FieldToMap


REQUIRED_KEYS = {"field_name", "field_type", "business_meaning", "data_example"}

READ_SPEC = ExcelReadSpec(
    columns=tuple(
        ExcelColumnSpec(key, name, required=key in REQUIRED_KEYS)
        for key, name in INPUT_COLUMNS.items()
    )
)

RESULT_COLUMNS = (
    COL_MAPPING_RESULT,
    COL_SELECTED_STD_ID,
    COL_SELECTED_STD_NAME,
    COL_LLM_REASON,
)


def read_excel(file_path: str) -> list[FieldToMap]:
    """读取待落标 Excel 并初始化业务行对象。"""
    def row_factory(index: int, values: dict[str, str]) -> FieldToMap:
        return FieldToMap(
            index=index,
            field_name=values["field_name"],
            field_type=values["field_type"],
            business_meaning=values["business_meaning"],
            enum_values=values["enum_values"],
            data_example=values["data_example"],
            business_caliber=values["business_caliber"],
            candidates=[],
            candidate_fetch_error="",
            is_indicator=False,
            rewritten_field_name="",
            rewritten_business_meaning="",
            domain_check_details="",
            mapping_result="",
            selected_std_id="",
            selected_std_name="",
            llm_reason="",
        )

    return read_excel_rows(file_path, READ_SPEC, row_factory)


def _format_candidates(candidates) -> str:
    """将候选标准格式化为多行明细文本。"""
    if not candidates:
        return ""
    return "\n".join(
        f"{candidate['std_id']} {candidate['std_name']}" for candidate in candidates
    )


def _row_to_cells(row: dict, include_candidates: bool) -> dict[str, object]:
    cells = {
        COL_MAPPING_RESULT: row["mapping_result"],
        COL_SELECTED_STD_ID: row["selected_std_id"],
        COL_SELECTED_STD_NAME: row["selected_std_name"],
        COL_LLM_REASON: row["llm_reason"],
    }
    if include_candidates:
        cells[COL_CANDIDATES] = _format_candidates(row["candidates"])
    return cells


def write_excel(
    file_path: str,
    rows: list[FieldToMap],
    input_file: str,
    include_candidates: bool = False,
    append: bool = False,
):
    """写入落标结果；全量写盘保留所有输入行。"""
    result_columns = RESULT_COLUMNS + ((COL_CANDIDATES,) if include_candidates else ())

    def row_to_cells(row: dict) -> dict[str, object]:
        return _row_to_cells(row, include_candidates)

    write_result_group(
        file_path,
        input_file,
        rows,
        result_columns=result_columns,
        group_header="落标结果",
        row_to_cells=row_to_cells,
        append=append,
        fill_missing_rows=True,
        wrap_text_columns={COL_CANDIDATES} if include_candidates else set(),
    )

    print(f"结果已写入: {file_path}")
    sorted_rows = sorted(rows, key=lambda row: row["index"])
    total = len(sorted_rows)
    reuse = sum(1 for row in sorted_rows if row["mapping_result"] == "复用已有标准")
    new_standard = sum(1 for row in sorted_rows if row["mapping_result"] == "新增标准")
    fetch_error = sum(1 for row in sorted_rows if "检索失败" in row["mapping_result"])
    print(
        f"  总计: {total} 行 | 复用已有标准: {reuse} | 新增标准: {new_standard} "
        f"| 检索失败: {fetch_error}"
    )

    try:
        token_log = format_token_stats_summary()
        print(token_log)
        append_module_log("standard_mapping", "\n" + token_log + "\n")
    except Exception as error:
        print(f"  [WARNING] 写入 token 统计日志失败: {error}")
