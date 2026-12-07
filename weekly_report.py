"""Build and render the weekly report from the current dashboard workbooks."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl.utils.exceptions import InvalidFileException
from PIL import Image, ImageDraw, ImageFont

from config import settings as S
from pipeline import aggregate_tongshi, compute_result, connection_rate, load_sheet, validate_headers


MODES = ("爆量再植课", "大神")
HEADERS = ("学部", "周期分割", "转化数", "接通转化率", "较上期变化", "线路成本", "单例子结算成本")
PERIOD_COUNT = 5
WEEK = timedelta(days=7)
PERIOD_LENGTH = timedelta(days=5)


class SourceError(ValueError):
    pass


@dataclass
class Totals:
    examples: float = 0.0
    connected: float = 0.0
    minutes: float = 0.0
    settlement_amount: float = 0.0
    settlement_complete: bool = True

    def add(self, other: "Totals") -> None:
        self.examples += other.examples
        self.connected += other.connected
        self.minutes += other.minutes
        self.settlement_amount += other.settlement_amount
        self.settlement_complete &= other.settlement_complete

    def cells(self) -> tuple[str, str, str, str]:
        rate = connection_rate(self.examples, self.connected)
        line = S.LINE_COST_UNIT * self.minutes / self.examples if self.examples else None
        settlement = self.settlement_amount / self.examples if self.examples and self.settlement_complete else None
        return (
            f"{self.examples:,.0f}",
            f"{rate:.2%}" if rate is not None else "—",
            _whole_cost(line),
            _whole_cost(settlement),
        )


def _whole_cost(cost: float | None) -> str:
    if cost is None:
        return "—"
    rounded = Decimal(str(cost)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"{rounded:,}"


def period_change(current: Totals | None, previous: Totals | None) -> str:
    if current is None or previous is None:
        return ""
    current_rate, previous_rate = (
        connection_rate(Fraction(str(totals.examples)), Fraction(str(totals.connected)))
        for totals in (current, previous)
    )
    if current_rate is None or not previous_rate:
        return ""
    percent = (current_rate / previous_rate - 1) * 100
    rounded = (Decimal(percent.numerator) / Decimal(percent.denominator)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return f"{rounded:+,}%" if rounded else "0%"


def _period_start(day: date) -> date | None:
    if day.weekday() == 0:
        return None
    return day - timedelta(days=day.weekday() - 1)


def load_sources():
    sources = []
    for path, required in (
        (S.FIXED_TONGSHI_PATH, S.TONGSHI_REQUIRED),
        (S.FIXED_ZHUANHUA_PATH, S.ZHUANHUA_REQUIRED),
    ):
        try:
            rows = load_sheet(path)
        except FileNotFoundError as exc:
            raise SourceError(f"找不到 {path.name}。") from exc
        except (BadZipFile, InvalidFileException, KeyError, ParseError) as exc:
            raise SourceError(f"无法读取 {path.name}，请检查 Excel 文件。") from exc
        missing = validate_headers(rows, required) if rows else []
        if missing:
            raise SourceError(f"{path.name} 缺少字段 {'、'.join(missing)}。")
        sources.append(rows)
    return tuple(sources)


def build_report(tongshi, zhuanhua, mode: str, today: date):
    tongshi = [
        {**row, "学部": "小学"}
        if str(row.get("模式") or "").strip() == "爆量再植课"
        and str(row.get("学部") or "").strip() in {"其他", "自拼"}
        else row
        for row in tongshi
    ]
    daily_traffic = aggregate_tongshi(tongshi)
    dated_rows = []
    for (day, row_mode, department), counts in daily_traffic.items():
        if row_mode not in MODES or department not in S.XUBU_WHITELIST:
            continue
        start = _period_start(date.fromisoformat(day))
        if start is not None and start + PERIOD_LENGTH < today:
            dated_rows.append((start, day, row_mode, department, counts))

    if not dated_rows:
        return (), {}, {}, Totals()

    latest = max(row[0] for row in dated_rows)
    periods = tuple(latest - index * WEEK for index in range(PERIOD_COUNT))
    settled_rows, _ = compute_result(
        [row for row in tongshi if str(row.get("模式") or "").strip() == mode],
        [row for row in zhuanhua if str(row.get("流转模式") or "").strip() == mode],
    )
    settlements = {
        (day, department): settlement
        for day, _, department, _, _, _, settlement, *_ in settled_rows
    }
    by_period = defaultdict(Totals)
    for start, day, row_mode, department, counts in dated_rows:
        if start not in periods or row_mode != mode:
            continue
        examples = counts["ex"]
        cost = settlements.get((day, department))
        by_period[department, start].add(Totals(
            examples=examples,
            connected=counts["ai"],
            minutes=counts["hd"],
            settlement_amount=cost * examples if cost is not None else 0.0,
            settlement_complete=not examples or cost is not None,
        ))

    subtotals = {dept: Totals() for dept in S.XUBU_WHITELIST}
    for (department, _), totals in by_period.items():
        subtotals[department].add(totals)
    grand_total = Totals()
    for subtotal in subtotals.values():
        grand_total.add(subtotal)
    return periods, by_period, subtotals, grand_total


@lru_cache(maxsize=1)
def _font_faces():
    system = Path("/System/Library")
    pingfang = system / "Fonts/PingFang.ttc"
    if not pingfang.is_file():
        pingfang = next((system / "AssetsV2").glob(
            "com_apple_MobileAsset_Font*/*.asset/AssetData/PingFang.ttc"
        ), None)
    if pingfang:
        return (pingfang, 3), (pingfang, 7), (pingfang, 11)
    heiti = system / "Fonts/STHeiti Medium.ttc"
    if heiti.is_file():
        return (heiti, 0), (heiti, 0), (heiti, 0)
    noto = Path("/usr/share/fonts/opentype/noto")
    return (noto / "NotoSansCJK-Regular.ttc", 2), (noto / "NotoSansCJK-Bold.ttc", 2), (noto / "NotoSansCJK-Bold.ttc", 2)


def _font(face, size):
    path, index = face
    return ImageFont.truetype(str(path), size, index=index)


def render_png(mode, report):
    periods, by_period, subtotals, grand_total = report
    regular, medium, semibold = _font_faces()
    title_font = _font(semibold, 47)
    body_font = _font(regular, 22)
    label_font = _font(medium, 22)
    emphasis = _font(medium, 23)

    bounds = (62, 185, 381, 533, 720, 906, 1092, 1378)
    centers = [(left + right) / 2 for left, right in zip(bounds, bounds[1:])]
    left, right = bounds[0], bounds[-1]
    table_top, header_height, row_height, subtotal_height, total_height = 142, 58, 46, 48, 54
    first_y = table_top + header_height
    group_height = len(periods) * row_height + subtotal_height
    total_y = first_y + len(S.XUBU_WHITELIST) * group_height
    table_bottom = total_y + total_height
    height = table_bottom + 70 if by_period else 275

    ink, navy, blue, paper = "#17263C", "#23446C", "#305D94", "#FFFFFF"
    image = Image.new("RGB", (1440, height), "#F2F5FA")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((24, 24, 1415, height - 25), radius=25, fill=paper, outline="#DCE5F0", width=2)
    draw.rounded_rectangle((62, 56, 70, 111), radius=4, fill="#366EAD")
    draw.text((89, 84), f"{mode}周报", font=title_font, fill=ink, anchor="lm")
    draw.text((1377, 86), "周二-周日", font=body_font, fill="#4F6077", anchor="rm")

    def draw_cells(y, values, *, change="", aggregate=False):
        for index, value in zip((2, 3, 5, 6), values):
            text_font = emphasis if aggregate or index == 3 else body_font
            color = blue if index == 3 and not aggregate else ink
            draw.text((centers[index], y), value, font=text_font, fill=color, anchor="mm")
        if change:
            color = {"+": "#18734D", "-": "#AB3A37"}.get(change[0], "#53637A")
            draw.text((centers[4], y), change, font=label_font, fill=color, anchor="mm")

    if not by_period:
        draw.text((left, 176), "暂无已结束周期的数据", font=emphasis, fill=ink, anchor="lm")
    else:
        draw.rounded_rectangle((left, table_top, right, table_bottom), radius=12, fill=paper, outline="#DDE5EF", width=2)
        draw.rounded_rectangle((left, table_top, right, first_y + 12), radius=12, fill=navy)
        draw.rectangle((left, first_y - 10, right, first_y), fill=navy)
        for x, header in zip(centers, HEADERS):
            draw.text((x, table_top + header_height / 2), header, font=label_font, fill=paper, anchor="mm")

        for group_index, department in enumerate(S.XUBU_WHITELIST):
            top = first_y + group_index * group_height
            sub_y = top + len(periods) * row_height
            draw.rectangle((left + 1, top + 1, bounds[1] - 1, sub_y - 1), fill="#F0F5FB")
            draw.text((centers[0], (top + sub_y) / 2), department, font=emphasis, fill=navy, anchor="mm")
            for row_index, start in enumerate(periods):
                top_row = top + row_index * row_height
                y = top_row + row_height / 2
                if row_index == 0:
                    draw.rectangle((bounds[1], top_row + 1, right - 1, top_row + row_height - 1), fill="#F4F8FD")
                else:
                    draw.line((bounds[1], top_row, right, top_row), fill="#E9EEF5")
                end = start + PERIOD_LENGTH
                draw.text((centers[1], y), f"{start:%m%d}-{end:%m%d}", font=body_font, fill=ink, anchor="mm")
                totals = by_period.get((department, start))
                previous = by_period.get((department, periods[row_index + 1])) if row_index + 1 < len(periods) else None
                values = totals.cells() if totals is not None else ("—",) * 4
                draw_cells(y, values, change=period_change(totals, previous))
            draw.rectangle((left + 1, sub_y, right - 1, sub_y + subtotal_height - 1), fill="#EEF3FA")
            draw.line((left, sub_y, right, sub_y), fill="#D5E1EF")
            y = sub_y + subtotal_height / 2
            draw.text((centers[1], y), f"{department}小计", font=label_font, fill=navy, anchor="mm")
            subtotal = subtotals[department]
            has_data = any((department, start) in by_period for start in periods)
            draw_cells(y, subtotal.cells() if has_data else ("—",) * 4, aggregate=True)
            if group_index:
                draw.line((left, top, right, top), fill="#C5D5E7", width=2)

        for x in bounds[1:-1]:
            draw.line((x, first_y + 1, x, total_y - 1), fill="#E1E9F2")
        draw.rounded_rectangle((left, total_y, right, table_bottom), radius=12, fill="#DBE8F7")
        draw.rectangle((left, total_y, right, total_y + 14), fill="#DBE8F7")
        draw.line((left, total_y, right, total_y), fill="#B8CDDF", width=2)
        y = total_y + total_height / 2
        draw.text((centers[0], y), "总计", font=emphasis, fill=navy, anchor="mm")
        draw_cells(y, grand_total.cells(), aggregate=True)

    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    output.seek(0)
    return output
