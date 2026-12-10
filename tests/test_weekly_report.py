import unittest
from datetime import date
from unittest.mock import patch

from weekly_report import Totals, build_report, period_change


def traffic(day, department, examples, connected, minutes, mode="大神"):
    return {
        "日期": day, "模式": mode, "学部": department,
        "例子数": examples, "AI接通数": connected, "话单分钟数": minutes,
    }


class TestWeeklyReport(unittest.TestCase):
    def test_tuesday_to_sunday_and_weighted_totals_across_months(self):
        rows = [
            traffic("2026-10-27", "小学", 1, 100, 100),
            traffic("2026-11-01", "小学", 3, 900, 200),
            traffic("2026-11-07", "初中", 2, 100, 100),
            traffic("2026-11-08", "其他", 100, 100, 100),
            traffic("2026-11-08", "初中", 100, 100, 100, mode="爆量再植课"),
            traffic("2026-11-09", "小学", 100, 100, 100),  # Monday
            traffic("2026-11-10", "小学", 100, 100, 100),  # Still in progress
        ]
        workforce = [
            {"日期": day, "流转模式": "大神", "单量": 100, "出勤": 10}
            for day in ("2026-10-27", "2026-11-01", "2026-11-07")
        ]
        with patch("pipeline.load_labor_cost_rules", return_value=[
            {"流转模式": "大神", "人力成本": 500, "生效日期": "2026-10-01"},
            {"流转模式": "大神", "人力成本": 300, "生效日期": "2026-11-01"},
        ]):
            periods, weekly, subtotals, total = build_report(rows, workforce, "大神", date(2026, 11, 12))
        self.assertEqual(len(periods), 5)
        self.assertEqual(periods[:2], (date(2026, 11, 3), date(2026, 10, 27)))
        self.assertEqual(weekly["小学", date(2026, 10, 27)].cells(), ("4", "0.40%", "6", "48"))
        self.assertEqual(subtotals["小学"].cells(), ("4", "0.40%", "6", "48"))
        self.assertEqual(total.cells(), ("6", "0.55%", "6", "46"))

    def test_explosive_weekly_report_merges_other_departments_before_calculating_cost(self):
        day = "2026-12-01"
        mode = "爆量再植课"
        rows = [
            traffic(day, "小学", 4, 400, 100, mode),
            traffic(day, "其他", 6, 250, 300, mode),
            traffic(day, "自拼", 0, 350, 600, mode),
            traffic(day, "初中", 10, 500, 300, mode),
            traffic(day, "小学", 2, 200, 100),
            traffic(day, "其他", 5, 400, 900),
            traffic(day, "自拼", 3, 300, 150),
        ]
        workforce = [
            {"日期": day, "流转模式": work_mode, "单量": 100, "出勤": 10}
            for work_mode in (mode, "大神")
        ]
        with patch("pipeline.load_labor_cost_rules", return_value=[]):
            periods, weekly, subtotals, total = build_report(rows, workforce, mode, date(2026, 12, 7))
            _, _, expert_subtotals, expert_total = build_report(rows, workforce, "大神", date(2026, 12, 7))

        primary = weekly["小学", periods[0]]
        self.assertEqual(primary, subtotals["小学"])
        self.assertEqual((primary.examples, primary.connected, primary.minutes), (10, 1000, 1000))
        self.assertEqual(primary.cells(), ("10", "1.00%", "9", "39"))
        self.assertEqual(total.examples, 20)
        self.assertEqual(expert_subtotals["小学"].examples, 5)
        self.assertEqual(expert_total.examples, 5)
        self.assertEqual([row["学部"] for row in rows], ["小学", "其他", "自拼", "初中", "小学", "其他", "自拼"])

    def test_period_change_uses_unrounded_rates_and_requires_a_baseline(self):
        previous = Totals(examples=40, connected=10000)
        current = Totals(examples=41, connected=10000)
        self.assertEqual(period_change(current, previous), "+3%")
        self.assertEqual(period_change(Totals(examples=39, connected=10000), previous), "-3%")
        self.assertEqual(period_change(previous, previous), "0%")
        self.assertEqual(period_change(Totals(examples=0, connected=10000), previous), "-100%")
        self.assertEqual(period_change(current, None), "")
        self.assertEqual(period_change(current, Totals(connected=10000)), "")
        self.assertEqual(period_change(Totals(), previous), "")

    def test_missing_settlement_keeps_traffic_and_leaves_cost_unavailable(self):
        rows = [traffic("2026-12-01", "小学", 17, 0, 100)]
        with patch("pipeline.load_labor_cost_rules", return_value=[]):
            _, _, subtotals, total = build_report(rows, [], "大神", date(2026, 12, 7))
        self.assertEqual(subtotals["小学"].cells(), ("17", "—", "1", "—"))
        self.assertEqual(total.cells(), ("17", "—", "1", "—"))
