import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from app import app
from config import settings as S

HEADERS = [
    "学年", "线索渠道二级分类", "学季", "学部", "流量期次", "价体", "例子量", "单例子结算成本",
]
EXPORT_HEADERS = (*HEADERS[:3], HEADERS[4], HEADERS[3], *HEADERS[5:])


def make_workbook(headers, rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


class TestChannelCost(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sample = folder / "sample.xlsx"
        self.sample.write_bytes(make_workbook(
            HEADERS, [[2026, "原渠道", "寒", "小学", "寒1期", 0, 8, 50]],
        ).getvalue())
        self.records = folder / ".channel-cost.json"
        self.enterContext(patch.object(S, "CHANNEL_COST_PATH", self.sample))
        self.enterContext(patch.object(S, "CHANNEL_COST_RECORDS_PATH", self.records))
        self.client = app.test_client()

    def upload(self, workbook):
        return self.client.post("/channel-cost", data={"workbook": (workbook, "latest.xlsx")}, follow_redirects=True)

    def test_valid_upload_replaces_rows_and_keeps_only_requested_columns(self):
        original = self.sample.read_bytes()
        response = self.upload(make_workbook(
            ["其他指标"] + HEADERS[::-1],
            [["额外信息", 42.5, 9, 0, "春1期", "高中", "春", "新渠道", 2027]],
        ))
        html = response.get_data(as_text=True)
        self.assertEqual(200, response.status_code)
        self.assertIn("更新成功，已载入 1 条明细", html)
        self.assertIn("新渠道", html)
        self.assertNotIn("原渠道", html)
        self.assertNotIn("额外信息", self.records.read_text())
        self.assertEqual(original, self.sample.read_bytes())

        result = self.client.get("/channel-cost?export=1&stamp=202612041235")
        self.assertIn("202612041235.xlsx", result.headers["Content-Disposition"])
        workbook = load_workbook(io.BytesIO(result.data), read_only=True)
        try:
            headers, row = workbook.active.values
            self.assertEqual(EXPORT_HEADERS, headers)
            self.assertEqual(("2027", "新渠道", "春", "春1期", "高中", "0", 9, 42.5), row)
        finally:
            workbook.close()

    def test_missing_header_or_row_value_preserves_previous_update(self):
        self.upload(make_workbook(HEADERS, [[2027, "已更新渠道", "春", "小学", "春1期", 0, 1, 26]]))
        saved = self.records.read_bytes()
        cases = [
            (make_workbook(HEADERS[:-1], []), "缺少列「单例子结算成本」"),
            (make_workbook(HEADERS, [
                [2027, "待更新渠道", "春", "小学", "春1期", 0, 2, 1],
                [2027, "待更新渠道", "春", "小学", "春1期", 0, 2, None],
            ]), "第 3 行缺少「单例子结算成本」"),
            (io.BytesIO(b"invalid workbook"), "无法读取 Excel 文件"),
        ]
        for source, error in cases:
            with self.subTest(error=error):
                response = self.upload(source)
                self.assertEqual(400, response.status_code)
                self.assertIn(error, response.get_data(as_text=True))
                self.assertIn("已更新渠道", response.get_data(as_text=True))
                self.assertEqual(saved, self.records.read_bytes())

    def test_export_applies_multiselect_sort_and_column_selection_before_paging(self):
        rows = [
            [2027, "渠道甲" if value % 2 else "渠道乙", "春", "小学", "春1期", 0, 1, value]
            for value in range(55)
        ]
        rows.append([2026, "渠道甲", "春", "小学", "春1期", 0, 9, 99])
        self.upload(make_workbook(HEADERS, rows))
        query = "?channel=渠道甲&channel=渠道乙&year=2027&metrics_set=1&metric=settlement&sort=settlement&direction=asc"
        result = self.client.get("/channel-cost" + query + "&page=2")
        self.assertIn("共 55 条明细", result.get_data(as_text=True))
        self.assertIn("2 / 2 页", result.get_data(as_text=True))
        result = self.client.get("/channel-cost" + query + "&page=2&export=1")
        workbook = load_workbook(io.BytesIO(result.data), read_only=True)
        try:
            headers, *records = workbook.active.values
            self.assertEqual(EXPORT_HEADERS[:6] + EXPORT_HEADERS[-1:], headers)
            self.assertEqual(list(range(55)), [row[-1] for row in records])
        finally:
            workbook.close()
