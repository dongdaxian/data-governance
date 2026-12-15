# -*- coding: utf-8 -*-
"""通用 Excel 读写内核。

模板结构固定：第 1 行合并组表头、第 2 行列名、第 3 行起为数据。
本模块只负责按第 2 行的精确列名定位/取数/写值、原子保存和结果列组写入，
业务模块只定义自己的列名、行对象和取值映射。

结果列不依赖第 1 行的组表头文字：按结果列名原地复用，
所以"拿上一版输出当输入"时覆盖原值，而不是在表尾再追加一组同名列。
"""

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Sequence

import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Alignment
from openpyxl.worksheet.worksheet import Worksheet


HEADER_ROW = 2


@dataclass(frozen=True)
class ExcelColumnSpec:
    """输入列定义：一个内部键对应模板中唯一确定的列名。"""

    key: str
    name: str
    required: bool = False


@dataclass(frozen=True)
class ExcelReadSpec:
    """输入表读取配置；数据行索引从 0 开始，写入时由 header_row 推导。"""

    columns: tuple[ExcelColumnSpec, ...]
    header_row: int = HEADER_ROW
    reader: Literal["pandas", "openpyxl"] = "pandas"


def safe_str(value) -> str:
    """将 Excel 单元格值转换为业务层使用的字符串。"""
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("nan", "none", "nat"):
        return ""
    return text


def match_columns(
    actual_columns: Sequence,
    specs: Sequence[ExcelColumnSpec],
) -> dict[str, str]:
    """按模板列名精确匹配实际表头，返回 {内部键: 列名}（缺列不在结果中）。"""
    actual_names = {str(column) for column in actual_columns}
    return {spec.key: spec.name for spec in specs if spec.name in actual_names}


def read_excel_rows(
    file_path: str,
    spec: ExcelReadSpec,
    row_factory: Callable[[int, dict[str, str]], object],
):
    """读取输入表，并通过 row_factory 构造业务行对象。

    pandas 方式保持申请单模块原有读取语义；openpyxl 方式保持标准维护模块
    原有读取语义。两者都从 header_row 读取列名，其后的第一行业务行索引为 0。
    """
    column_index: dict[str, int] = {}
    if spec.reader == "pandas":
        frame = pd.read_excel(file_path, header=spec.header_row - 1)
        col_map = match_columns(frame.columns, spec.columns)
        raw_rows = list(frame.iterrows())
    else:
        workbook = load_workbook(file_path, read_only=True)
        worksheet = workbook.active
        rows_iter = worksheet.iter_rows(values_only=True)
        header = None
        for _ in range(spec.header_row):
            header = next(rows_iter, None)
        if header is None:
            workbook.close()
            raise ValueError(f"输入Excel缺少第 {spec.header_row} 行列名")
        col_map = match_columns(header, spec.columns)
        # 同名表头取最左一列（固定模板下不会出现重名）
        column_index = {
            safe_str(name): index
            for index, name in reversed(list(enumerate(header)))
            if safe_str(name)
        }
        raw_rows = list(enumerate(rows_iter))
        workbook.close()

    missing = [
        item.name for item in spec.columns if item.required and item.key not in col_map
    ]
    if missing:
        raise ValueError(f"输入Excel缺少必填列: {missing}，请检查输入文件格式。")

    rows = []
    for index, row in raw_rows:
        values = {}
        for item in spec.columns:
            if item.key not in col_map:
                values[item.key] = ""
            elif spec.reader == "pandas":
                values[item.key] = safe_str(row.get(item.name, ""))
            else:
                values[item.key] = safe_str(row[column_index[item.name]])
        rows.append(row_factory(index, values))

    print(f"已读取 {len(rows)} 行数据")
    print(f"  列映射: {col_map}")
    return rows


def locate_or_append_columns(
    worksheet: Worksheet,
    column_names: Sequence[str],
    header_row: int = HEADER_ROW,
) -> dict[str, int]:
    """按表头行精确列名定位列号；同名取最左一列，缺失的列按传入顺序追加到表尾。"""
    existing: dict[str, int] = {}
    for column in range(1, worksheet.max_column + 1):
        name = safe_str(worksheet.cell(row=header_row, column=column).value)
        if name and name not in existing:
            existing[name] = column

    column_index: dict[str, int] = {}
    next_column = worksheet.max_column + 1
    for name in column_names:
        if name in existing:
            column_index[name] = existing[name]
            continue
        column_index[name] = next_column
        worksheet.cell(row=header_row, column=next_column, value=name)
        next_column += 1
    return column_index


def _write_group_header(
    worksheet: Worksheet,
    columns: Sequence[int],
    group_header: str,
) -> None:
    """在第 1 行给一组结果列写合并组表头。

    该区间已有内容、或已被别的组表头覆盖时保持原样——旧版输出上的组名
    （如"数管反馈"）属于用户文件，不覆盖；只有新追加的结果列才补写组表头。
    """
    if not columns:
        return
    start_column, end_column = min(columns), max(columns)
    if any(
        safe_str(worksheet.cell(row=1, column=column).value)
        for column in range(start_column, end_column + 1)
    ):
        return
    for merged in worksheet.merged_cells.ranges:
        if (
            merged.min_row == 1
            and merged.max_row == 1
            and merged.min_col <= end_column
            and start_column <= merged.max_col
        ):
            return
    worksheet.merge_cells(
        start_row=1,
        start_column=start_column,
        end_row=1,
        end_column=end_column,
    )
    worksheet.cell(row=1, column=start_column, value=group_header)


def _temporary_excel_path(output_file: str) -> str:
    """在同一目录创建临时文件，保证 os.replace 的原子性。"""
    directory = os.path.dirname(os.path.abspath(output_file))
    prefix = f".{Path(output_file).stem}."
    descriptor, temp_path = tempfile.mkstemp(
        prefix=prefix,
        suffix=".tmp.xlsx",
        dir=directory,
    )
    os.close(descriptor)
    return temp_path


def write_result_group(
    output_file: str,
    input_file: str,
    rows: list,
    *,
    result_columns: Sequence[str],
    group_header: str,
    row_to_cells: Callable[[dict], dict[str, object]],
    prewrite_columns: Sequence[str] = (),
    prewrite_row_to_cells: Callable[[dict], dict[str, object]] | None = None,
    append: bool = False,
    fill_missing_rows: bool = False,
    wrap_text_columns: set[str] | None = None,
    header_row: int = HEADER_ROW,
):
    """按固定结果列组写入 Excel。

    结果列按第 2 行列名逐个定位：已存在就原地覆盖（拿上一版输出当输入不会重复
    追加同名列），缺失才追加到表尾并补写第 1 行组表头。append=False 时先把输入
    文件复制到临时文件再写；append=True 时打开既有输出文件只写传入行。两种方式
    都先保存临时文件，再原子替换目标文件。

    fill_missing_rows=True 时按输出文件的实际行数对齐：没传入的行由本函数直接
    把结果列清空（重跑不留上一版残值），业务模块不需要提供"空行长什么样"。
    prewrite_columns 用于先写不属于结果组的结果列（如质检的枚举值列）。
    """
    if prewrite_columns and prewrite_row_to_cells is None:
        raise ValueError("prewrite_columns 非空时必须提供 prewrite_row_to_cells。")

    wrap_text_columns = wrap_text_columns or set()
    temp_path = _temporary_excel_path(output_file)
    try:
        if append:
            workbook = load_workbook(output_file)
        else:
            shutil.copyfile(input_file, temp_path)
            workbook = load_workbook(temp_path)

        worksheet = workbook.active
        prewrite_index = locate_or_append_columns(
            worksheet, prewrite_columns, header_row
        )
        column_index = locate_or_append_columns(worksheet, result_columns, header_row)
        _write_group_header(
            worksheet,
            [column_index[name] for name in result_columns],
            group_header,
        )

        if append or not fill_missing_rows:
            targets = [(row["index"], row) for row in rows]
        else:
            row_map = {row["index"]: row for row in rows}
            total_rows = max(0, worksheet.max_row - header_row)
            targets = [(index, row_map.get(index)) for index in range(total_rows)]

        for index, row in targets:
            excel_row = header_row + index + 1
            if row is None:
                # 未传入的行：只清空结果列，不动预写列（如枚举值原值）
                for name in result_columns:
                    worksheet.cell(row=excel_row, column=column_index[name], value="")
                continue

            if prewrite_columns:
                prewrite_cells = prewrite_row_to_cells(row)
                for name in prewrite_columns:
                    worksheet.cell(
                        row=excel_row,
                        column=prewrite_index[name],
                        value=prewrite_cells.get(name, ""),
                    )

            cells = row_to_cells(row)
            for name in result_columns:
                cell = worksheet.cell(
                    row=excel_row,
                    column=column_index[name],
                    value=cells.get(name, ""),
                )
                if name in wrap_text_columns:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")

        workbook.save(temp_path)
        os.replace(temp_path, output_file)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
