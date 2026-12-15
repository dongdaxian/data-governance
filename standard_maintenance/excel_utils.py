"""标准维护模块 Excel 输入输出适配层。"""

from common.excel_io import (
    ExcelColumnSpec,
    ExcelReadSpec,
    read_excel_rows,
    write_result_group,
)
from common.llm_client import append_module_log, format_token_stats_summary
from standard_maintenance.constants import (
    COL_DEFINITION,
    COL_ENUM_VALUES,
    COL_FIELD_NAME,
    COL_FIELD_TYPE,
    COL_IS_ENUM,
    COL_STD_ID,
    GROUP_CHANGE_STANDARD,
    INPUT_COLUMNS,
    RESULT_COLUMNS,
)
from standard_maintenance.state import DictEntryItem


REQUIRED_KEYS = {"field_name", "field_type", "is_enum", "business_meaning"}

READ_SPEC = ExcelReadSpec(
    columns=tuple(
        ExcelColumnSpec(key, name, required=key in REQUIRED_KEYS)
        for key, name in INPUT_COLUMNS.items()
    ),
    reader="openpyxl",
)


def read_excel(file_path: str) -> list[DictEntryItem]:
    """使用 openpyxl 读取字典维护输入 Excel。"""
    def row_factory(index: int, values: dict[str, str]) -> DictEntryItem:
        return DictEntryItem(
            index=index,
            field_name=values["field_name"],
            field_type=values["field_type"],
            is_enum=values["is_enum"],
            enum_values=values["enum_values"],
            business_meaning=values["business_meaning"],
            normalized_name="",
            generated_definition="",
            final_definition="",
        )

    return read_excel_rows(file_path, READ_SPEC, row_factory)


def _row_to_cells(row: dict) -> dict[str, object]:
    return {
        COL_STD_ID: "",
        COL_FIELD_NAME: row["normalized_name"],
        COL_FIELD_TYPE: row["field_type"],
        COL_IS_ENUM: row["is_enum"],
        COL_ENUM_VALUES: row["enum_values"],
        COL_DEFINITION: row["final_definition"],
    }


def write_excel(
    file_path: str,
    rows: list[DictEntryItem],
    input_file: str,
    append: bool = False,
):
    """写入“变更标准”结果组；增量写盘只覆盖传入行。"""
    write_result_group(
        file_path,
        input_file,
        rows,
        result_columns=RESULT_COLUMNS,
        group_header=GROUP_CHANGE_STANDARD,
        row_to_cells=_row_to_cells,
        append=append,
    )

    print(f"结果已写入: {file_path}")
    sorted_rows = sorted(rows, key=lambda row: row["index"])
    normalized = sum(1 for row in sorted_rows if row["normalized_name"] != row["field_name"])
    merged = sum(
        1 for row in sorted_rows
        if row["final_definition"] != row["generated_definition"]
    )
    print(
        f"  总计: {len(sorted_rows)} 行 | 字段名规范化改写: {normalized} "
        f"| 业务定义补充整合: {merged}"
    )

    try:
        token_log = format_token_stats_summary()
        print(token_log)
        append_module_log("standard_maintenance", "\n" + token_log + "\n")
    except Exception as error:
        print(f"  [WARNING] 写入 token 统计日志失败: {error}")
