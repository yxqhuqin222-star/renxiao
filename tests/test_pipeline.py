import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl

import pipeline
from config import settings as S


class TestPipeline(unittest.TestCase):
    def test_dashen_labor_cost_uses_october_2026_numerator_only_in_october(self):
        for day, numerator in (
            ("2026-09-30", 395),
            ("2026-10-01", 476),
            ("2026-10-31", 476),
            ("2026-11-01", 395),
            ("2025-10-15", 395),
        ):
            with self.subTest(day=day):
                self.assertAlmostEqual(
                    numerator / 4 + 7,
                    pipeline.labor_cost("大神", 4, day, rules=[]),
                )

    def test_dashen_monthly_rules_use_the_formula_and_only_apply_to_the_selected_month(self):
        rules = [
            {"流转模式": "大神", "人力成本": 500, "生效日期": "2026-10-01"},
            {"流转模式": "大神", "人力成本": 524, "生效日期": "2026-11-01"},
            {"流转模式": "9.9池", "人力成本": 87, "生效日期": "2026-10-01"},
        ]

        self.assertEqual(132, pipeline.labor_cost("大神", 4, "2026-10-31", rules))
        self.assertEqual(138, pipeline.labor_cost("大神", 4, "2026-11-01", rules))
        self.assertEqual(105.75, pipeline.labor_cost("大神", 4, "2026-12-01", rules))
        self.assertIsNone(pipeline.labor_cost("大神", 0, "2026-11-01", rules))
        self.assertEqual(87, pipeline.labor_cost("9.9池", 4, "2026-12-01", rules))

    def test_normalize_date_accepts_common_input_formats(self):
        self.assertEqual("2026-08-19", pipeline.normalize_date("2026-08-19"))
        self.assertEqual("2026-08-19", pipeline.normalize_date("20260819"))
        self.assertEqual("2026-08-19", pipeline.normalize_date("2026/08/19"))
        self.assertIsNone(pipeline.normalize_date("2026/19/08"))

    def test_compute_result_normalizes_supported_date_formats(self):
        tongshi_rows = [
            {"日期": "20260819", "模式": "爆量算法池", "学部": "小学", "AI接通数": 200, "例子数": 10, "话单分钟数": 100},
            {"日期": "2026-08-19", "模式": "爆量算法池", "学部": " 自拼 ", "AI接通数": 100, "例子数": 0, "话单分钟数": 200},
        ]
        zhuanhua_rows = [
            {"日期": "2026/08/19", "流转模式": "爆量算法池", "单量": 50, "出勤": 10},
        ]
        mubiao_rows = [
            {"日期": "2026-08-19", "流转模式": "爆量算法池", "人效目标": 4.5},
        ]

        rows, skipped = pipeline.compute_result(tongshi_rows, zhuanhua_rows, mubiao_rows)

        self.assertEqual([], skipped)
        self.assertEqual(1, len(rows))
        self.assertEqual(("2026-08-19", "爆量算法池", "小学"), rows[0][:3])
        self.assertEqual(4.5, rows[0][4])
        self.assertAlmostEqual(2.55, rows[0][5])
        self.assertAlmostEqual(10 / 300, rows[0][7])

    def test_compute_result_uses_existing_cost_rules(self):
        original_db = S.DB_PATH
        original_seed_db = S.SEED_DB_PATH
        tongshi_rows = [
            {"日期": "2026-08-01", "模式": "大神", "学部": "小学", "AI接通数": 200, "例子数": 10, "话单分钟数": 100},
            {"日期": "2026-08-01", "模式": "爆量算法池", "学部": "高中", "AI接通数": 400, "例子数": 20, "话单分钟数": 80},
            {"日期": "2026-08-01", "模式": "爆量再植课", "学部": "小学", "AI接通数": 100, "例子数": 5, "话单分钟数": 50},
            {"日期": "2026-08-01", "模式": "爆量未加微", "学部": "高中", "AI接通数": 80, "例子数": 4, "话单分钟数": 40},
            {"日期": "2026-08-01", "模式": "爆量本地化", "学部": "初中", "AI接通数": 200, "例子数": 10, "话单分钟数": 100},
        ]
        zhuanhua_rows = [
            {"日期": "2026-08-01", "流转模式": "大神", "单量": 50, "出勤": 10},
            {"日期": "2026-08-01", "流转模式": "爆量算法池", "单量": 80, "出勤": 10},
            {"日期": "2026-08-01", "流转模式": "爆量再植课", "单量": 80, "出勤": 10},
            {"日期": "2026-08-01", "流转模式": "爆量未加微", "单量": 80, "出勤": 10},
            {"日期": "2026-08-01", "流转模式": "爆量本地化", "单量": 80, "出勤": 10},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            S.DB_PATH = Path(tmp) / "rules.db"
            S.SEED_DB_PATH = Path(tmp) / "missing-seed.db"
            try:
                pipeline.init_db()
                rows, skipped = pipeline.compute_result(tongshi_rows, zhuanhua_rows)
            finally:
                S.DB_PATH = original_db
                S.SEED_DB_PATH = original_seed_db

        self.assertEqual([], skipped)
        by_key = {(r[1], r[2]): r for r in rows}
        self.assertAlmostEqual(by_key[("大神", "小学")][3], 5.0)
        self.assertAlmostEqual(by_key[("大神", "小学")][5], 0.85)
        self.assertAlmostEqual(by_key[("大神", "小学")][6], 86.85)
        self.assertAlmostEqual(by_key[("大神", "小学")][7], 0.05)
        self.assertAlmostEqual(by_key[("爆量算法池", "高中")][6], 30.34)
        self.assertAlmostEqual(by_key[("爆量再植课", "小学")][6], 30.85)
        self.assertAlmostEqual(by_key[("爆量未加微", "高中")][5], 0.85)
        self.assertAlmostEqual(by_key[("爆量未加微", "高中")][6], 28.85)
        self.assertAlmostEqual(by_key[("爆量本地化", "初中")][6], 50.85)

    def test_compute_result_uses_latest_effective_labor_cost_rule(self):
        original_db = S.DB_PATH
        with tempfile.TemporaryDirectory() as tmp:
            S.DB_PATH = Path(tmp) / "rules.db"
            pipeline.init_db()
            pipeline.save_labor_cost_rule("爆量再植课", 30.0, "2026-08-01")
            pipeline.save_labor_cost_rule("爆量再植课", 45.0, "2026-08-10")
            tongshi_rows = [
                {"日期": "2026-08-01", "模式": "爆量再植课", "学部": "小学", "AI接通数": 100, "例子数": 10, "话单分钟数": 50},
                {"日期": "2026-08-11", "模式": "爆量再植课", "学部": "小学", "AI接通数": 100, "例子数": 10, "话单分钟数": 50},
            ]
            zhuanhua_rows = [
                {"日期": "2026-08-01", "流转模式": "爆量再植课", "单量": 80, "出勤": 10},
                {"日期": "2026-08-11", "流转模式": "爆量再植课", "单量": 80, "出勤": 10},
            ]
            rows, skipped = pipeline.compute_result(tongshi_rows, zhuanhua_rows)

        S.DB_PATH = original_db
        self.assertEqual([], skipped)
        by_day = {row[0]: row for row in rows}
        self.assertAlmostEqual(30.425, by_day["2026-08-01"][6])
        self.assertAlmostEqual(45.425, by_day["2026-08-11"][6])

    def test_fetch_filtered_latest_and_custom_range(self):
        original_db = S.DB_PATH
        with tempfile.TemporaryDirectory() as tmp:
            S.DB_PATH = Path(tmp) / "test.db"
            pipeline.upsert_rows(
                [
                    ("2026-08-01", "大神", "小学", 4.0, 4.5, 10.0, 100.0, 0.01, 10.0, 2.5, 10.0, 1000.0),
                    ("2026-08-02", "爆量再植课", "初中", 2.0, 2.5, 20.0, 110.0, 0.02, 20.0, 10.0, 20.0, 1000.0),
                    ("2026-08-03", "爆量算法池", "其他", 5.0, 5.5, 30.0, 120.0, 0.03, 30.0, 6.0, 30.0, 1000.0),
                ]
            )

            latest = pipeline.fetch_filtered()
            custom = pipeline.fetch_filtered(view="custom", start="2026-08-01", end="2026-08-02")
            custom_compact_dates = pipeline.fetch_filtered(view="custom", start="20260801", end="2026/08/02")
            xuebu_filtered = pipeline.fetch_filtered(view="all", xuebu=["小学", "初中"])

            self.assertEqual(["2026-08-02"], [row["日期"] for row in latest])
            self.assertEqual(["2026-08-02", "2026-08-01"], [row["日期"] for row in custom])
            self.assertEqual(["2026-08-02", "2026-08-01"], [row["日期"] for row in custom_compact_dates])
            self.assertEqual(["初中", "小学"], sorted(row["学部"] for row in xuebu_filtered))
        S.DB_PATH = original_db

    def test_dashboard_queries_exclude_hidden_modes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(S, "DB_PATH", Path(tmp) / "test.db"), patch.object(
            S, "SEED_DB_PATH", Path(tmp) / "missing-seed.db"
        ):
            pipeline.upsert_rows([
                ("2026-08-01", "大神", "高中", 4.0, 4.5, 10.0, 100.0, 0.1, 10.0, 2.5, 10.0, 100.0),
                ("2026-08-01", "9.9池", "高中", 2.0, 2.5, 20.0, 200.0, 0.2, 20.0, 10.0, 20.0, 100.0),
                ("2026-08-02", "爆量未加微", "高中", 2.0, 2.5, 20.0, 300.0, 0.3, 30.0, 15.0, 30.0, 100.0),
                ("2026-08-03", "爆量本地化", "高中", 2.0, 2.5, 20.0, 400.0, 0.4, 40.0, 20.0, 40.0, 100.0),
            ])

            self.assertEqual(["大神"], pipeline.distinct_modes())
            self.assertEqual(["2026-08-01"], pipeline.distinct_dates())
            self.assertEqual("2026-08-01", pipeline.latest_date())
            self.assertEqual(["大神"], [row["流转模式"] for row in pipeline.fetch_filtered()])
            self.assertEqual([], pipeline.fetch_filtered(view="all", mode=["9.9池", "爆量未加微", "爆量本地化"]))
            self.assertEqual([{"日期": "2026-08-01", "聚合单例子结算成本": 100, "总单量": 10}],
                             pipeline.fetch_cost_trend(view="7d"))
            self.assertEqual([{"日期": "2026-08-01", "聚合接通转化率": 0.1, "总单量": 10, "总AI接通数": 100}],
                             pipeline.fetch_conversion_rate_trend(view="all"))

    def test_recent_seven_days_include_seven_days_before_latest(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(S, "DB_PATH", Path(tmp) / "test.db"), patch.object(
            S, "SEED_DB_PATH", Path(tmp) / "missing-seed.db"
        ):
            pipeline.upsert_rows([
                (f"2026-10-{day:02d}", "大神", "小学", 4.0, 4.5, 10.0, 100.0, 0.01, 10.0, 2.5, 10.0, 100.0)
                for day in range(13, 21)
            ])

            expected = [f"2026-10-{day:02d}" for day in range(13, 21)]
            self.assertEqual(expected, [row["日期"] for row in reversed(pipeline.fetch_filtered(view="7d"))])
            self.assertEqual(expected, [row["日期"] for row in pipeline.fetch_cost_trend(view="7d")])
            self.assertEqual(expected, [row["日期"] for row in pipeline.fetch_conversion_rate_trend(view="7d")])

    def test_fetch_cost_trend_weights_selected_modes_by_examples(self):
        original_db = S.DB_PATH
        with tempfile.TemporaryDirectory() as tmp:
            S.DB_PATH = Path(tmp) / "test.db"
            pipeline.upsert_rows(
                [
                    ("2026-08-01", "大神", "小学", 4.0, 4.5, 10.0, 100.0, 0.01, 10.0, 2.5, 10.0, 1000.0),
                    ("2026-08-01", "爆量算法池", "高中", 5.0, 5.5, 20.0, 40.0, 0.02, 30.0, 6.0, 30.0, 1500.0),
                    ("2026-08-01", "9.9池", "初中", 2.0, 2.5, 30.0, 160.0, 0.03, 60.0, 30.0, 60.0, 2000.0),
                    ("2026-08-02", "大神", "小学", 4.0, 4.5, 10.0, 120.0, 0.01, 20.0, 5.0, 20.0, 2000.0),
                    ("2026-08-02", "爆量算法池", "高中", 5.0, 5.5, 20.0, 60.0, 0.02, 20.0, 4.0, 20.0, 1000.0),
                ]
            )

            trend = pipeline.fetch_cost_trend(view="all", mode=["大神", "爆量算法池"])

            self.assertEqual(["2026-08-01", "2026-08-02"], [row["日期"] for row in trend])
            self.assertAlmostEqual(trend[0]["聚合单例子结算成本"], 55.0)
            self.assertAlmostEqual(trend[0]["总单量"], 40.0)
            self.assertAlmostEqual(trend[1]["聚合单例子结算成本"], 90.0)
        S.DB_PATH = original_db

    def test_fetch_conversion_rate_trend_uses_source_denominators(self):
        original_db = S.DB_PATH
        with tempfile.TemporaryDirectory() as tmp:
            S.DB_PATH = Path(tmp) / "test.db"
            pipeline.upsert_rows(
                [
                    ("2026-08-01", "大神", "小学", 4.0, 4.5, 10.0, 100.0, 0.01, 10.0, 2.5, 10.0, 100.0),
                    ("2026-08-01", "爆量算法池", "高中", 5.0, 5.5, 20.0, 40.0, 0.02, 30.0, 6.0, 30.0, 300.0),
                    ("2026-08-01", "9.9池", "初中", 2.0, 2.5, 30.0, 160.0, 0.03, 60.0, 30.0, 60.0, 200.0),
                    ("2026-08-02", "大神", "小学", 4.0, 4.5, 10.0, 120.0, 0.01, 20.0, 5.0, 20.0, 200.0),
                    ("2026-08-02", "爆量算法池", "高中", 5.0, 5.5, 20.0, 60.0, 0.02, 20.0, 4.0, 20.0, 300.0),
                ]
            )

            trend = pipeline.fetch_conversion_rate_trend(view="all", mode=["大神", "爆量算法池"])

            self.assertEqual(["2026-08-01", "2026-08-02"], [row["日期"] for row in trend])
            self.assertAlmostEqual(trend[0]["聚合接通转化率"], 0.1)
            self.assertAlmostEqual(trend[1]["聚合接通转化率"], 0.08)
            self.assertEqual(400.0, trend[0]["总AI接通数"])

            elementary_trend = pipeline.fetch_conversion_rate_trend(view="all", xuebu=["小学"])
            self.assertEqual(["2026-08-01", "2026-08-02"], [row["日期"] for row in elementary_trend])
            self.assertAlmostEqual(elementary_trend[0]["聚合接通转化率"], 0.1)
            self.assertAlmostEqual(elementary_trend[1]["聚合接通转化率"], 0.1)
        S.DB_PATH = original_db

    def test_generate_result_xlsx_headers(self):
        buf = pipeline.generate_result_xlsx(
            [
                {
                    "日期": "2026-08-01",
                    "流转模式": "大神",
                    "学部": "小学",
                    "人效": 4.12,
                    "人效目标": 4.56,
                    "单量": 12.34,
                    "线路成本": 1.23,
                    "成本标": 1.56,
                    "单例子结算成本": 2.34,
                    "接通转化率": 0.01,
                }
            ]
        )
        wb = openpyxl.load_workbook(buf, data_only=True)
        ws = wb.active
        self.assertEqual(S.RESULT_HEADERS, [ws.cell(1, col).value for col in range(1, 11)])
        self.assertEqual("A1:J2", ws.auto_filter.ref)
        self.assertEqual(4.1, ws.cell(2, 4).value)
        self.assertEqual(4.6, ws.cell(2, 5).value)
        self.assertEqual(12, ws.cell(2, 6).value)
        self.assertEqual(1.2, ws.cell(2, 7).value)
        self.assertEqual(1.6, ws.cell(2, 8).value)
        self.assertEqual(2.3, ws.cell(2, 9).value)


if __name__ == "__main__":
    unittest.main(verbosity=2)
