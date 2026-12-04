"""Read, validate and store the fields used by the channel cost dashboard."""

import json
import os
import tempfile
from contextlib import closing
from math import isfinite
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

FILTERS = {
    "year": "学年",
    "channel": "线索渠道二级分类",
    "season": "学季",
    "period": "流量期次",
    "department": "学部",
    "price": "价体",
}
METRICS = {"examples": "例子量", "settlement": "单例子结算成本"}
FIELDS = {**FILTERS, **METRICS}


class InvalidChannelCostWorkbook(ValueError):
    pass


def read_channel_cost_workbook(source):
    try:
        with closing(load_workbook(source, read_only=True, data_only=True)) as workbook:
            sheet = workbook.active
            if sheet is None:
                raise InvalidChannelCostWorkbook("Excel 没有可读取的工作表。")
            sheet.reset_dimensions()
            return _read_channel_cost_sheet(sheet)
    except InvalidChannelCostWorkbook:
        raise
    except (BadZipFile, InvalidFileException, ParseError, KeyError, ValueError) as exc:
        raise InvalidChannelCostWorkbook("无法读取 Excel 文件，请检查文件格式。") from exc


def _read_channel_cost_sheet(sheet):
    rows = sheet.iter_rows()
    headers = [str(cell.value).strip() if cell.value is not None else "" for cell in next(rows, ())]
    missing = [label for label in FIELDS.values() if label not in headers]
    if missing:
        raise InvalidChannelCostWorkbook(f"缺少列「{'、'.join(missing)}」。")
    repeated = [label for label in FIELDS.values() if headers.count(label) > 1]
    if repeated:
        raise InvalidChannelCostWorkbook(f"表头有重复列「{'、'.join(repeated)}」。")
    positions = {key: headers.index(label) for key, label in FIELDS.items()}

    records = []
    problems = []
    problem_count = 0
    for number, row in enumerate(rows, 2):
        if all(cell.value is None or not str(cell.value).strip() for cell in row):
            continue
        missing = []
        invalid = []
        record = {}
        for key, position in positions.items():
            cell = row[position] if position < len(row) else None
            value = cell.value if cell is not None else None
            if value is None or not str(value).strip():
                missing.append(FIELDS[key])
            elif cell.data_type == "e":
                invalid.append(FIELDS[key])
            elif key in METRICS:
                try:
                    numeric = value if type(value) in (int, float) else float(value)
                    if isinstance(value, bool) or not isfinite(numeric):
                        raise ValueError
                    record[key] = numeric
                except (TypeError, ValueError, OverflowError):
                    invalid.append(FIELDS[key])
            else:
                record[key] = str(value).strip()
        if missing or invalid:
            problem_count += 1
            if len(problems) < 8:
                issues = []
                if missing:
                    issues.append(f"缺少「{'、'.join(missing)}」")
                if invalid:
                    issues.append(f"「{'、'.join(invalid)}」的值无效")
                problems.append(f"第 {number} 行{'，'.join(issues)}")
        else:
            records.append(record)

    if problem_count:
        raise InvalidChannelCostWorkbook(f"共 {problem_count} 行有问题。{'。'.join(problems)}。")
    if not records:
        raise InvalidChannelCostWorkbook("表中没有可更新的明细。")
    return records


def replace_channel_cost_records(path, records):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".channel-cost-", delete=False
        ) as target:
            temporary_path = target.name
            json.dump(records, target, ensure_ascii=False, allow_nan=False)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            Path(temporary_path).unlink(missing_ok=True)
