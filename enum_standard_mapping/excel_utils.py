"""枚举落标模块 Excel 输入输出适配层。"""

from common.excel_io import (
    ExcelColumnSpec,
    ExcelReadSpec,
    read_excel_rows,
    write_result_group,
)
from common.llm_client import append_module_log, format_token_stats_summary
from enum_standard_mapping.constants import (
    COL_CANDIDATES,
    COL_ENUM_CODE_ACTION,
    COL_LLM_REASON,
    COL_MAPPING_RESULT,
    COL_SELECTED_STD_ID,
    COL_SELECTED_STD_NAME,
    INPUT_COLUMNS,
)
from enum_standard_mapping.state import FieldToMap


READ_SPEC = ExcelReadSpec(
    columns=tuple(
        ExcelColumnSpec(key, name, required=True)
        for key, name in INPUT_COLUMNS.items()
    )
)

BASE_RESULT_COLUMNS = (
    COL_MAPPING_RESULT,
    COL_SELECTED_STD_ID,
    COL_SELECTED_STD_NAME,
    COL_ENUM_CODE_ACTION,
    COL_LLM_REASON,
)


def read_excel(file_path: str) -> list[FieldToMap]:
    """读取质检输出格式的 Excel，返回全部行。"""
    def row_factory(index: int, values: dict[str, str]) -> FieldToMap:
        return FieldToMap(
            index=index,
            field_name=values["field_name"],
            field_type=values["field_type"],
            business_meaning=values["business_meaning"],
            enum_values=values["enum_values"],
            pairs=[],
            candidates=[],
            candidate_fetch_error="",
            mapping_result="",
            selected_std_id="",
            selected_std_name="",
            enum_code_suggestion="",
            llm_reason="",
        )

    return read_excel_rows(file_path, READ_SPEC, row_factory)


def _format_candidates(candidates) -> str:
    """将候选枚举代码格式化为明细文本。"""
    if not candidates:
        return ""
    return "; ".join(
        f"{candidate['item_id']} {candidate['item_name']}"
        f"(得分{candidate['score']}/n,{candidate['operation']},"
        f"标准{'+'.join(standard['std_id'] for standard in candidate['standards'])})"
        for candidate in candidates
    )


def _row_to_cells(row: dict, include_candidates: bool) -> dict[str, object]:
    cells = {
        COL_MAPPING_RESULT: row["mapping_result"],
        COL_SELECTED_STD_ID: row["selected_std_id"],
        COL_SELECTED_STD_NAME: row["selected_std_name"],
        COL_ENUM_CODE_ACTION: row["enum_code_suggestion"],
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
    """写入枚举落标结果；全量写盘保留所有输入行。"""
    result_columns = BASE_RESULT_COLUMNS + ((COL_CANDIDATES,) if include_candidates else ())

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
    )

    print(f"结果已写入: {file_path}")
    sorted_rows = sorted(rows, key=lambda row: row["index"])
    total = len(sorted_rows)
    reuse_reuse = sum(1 for row in sorted_rows if row["mapping_result"] == "复用枚举代码+复用已有标准")
    modify_reuse = sum(1 for row in sorted_rows if row["mapping_result"] == "修改枚举代码+复用已有标准")
    new_standard = sum(1 for row in sorted_rows if row["mapping_result"] == "新增枚举代码新增标准")
    fetch_error = sum(1 for row in sorted_rows if "检索失败" in row["mapping_result"])
    print(
        f"  总计: {total} 行 | 复用代码复用标准: {reuse_reuse} | "
        f"修改代码复用标准: {modify_reuse} | 新增代码新增标准: {new_standard} "
        f"| 检索失败: {fetch_error}"
    )

    try:
        token_log = format_token_stats_summary()
        print(token_log)
        append_module_log("enum_standard_mapping", "\n" + token_log + "\n")
    except Exception as error:
        print(f"  [WARNING] 写入 token 统计日志失败: {error}")
