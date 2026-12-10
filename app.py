from __future__ import annotations

import io
import json
import math
import os
import re
import sqlite3
import shutil
import socket
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse, urlencode
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, redirect, render_template, request, send_file, send_from_directory, url_for
from openpyxl import Workbook
from werkzeug.exceptions import RequestEntityTooLarge

import channel_cost as channel_data
import weekly_report as weekly_data
from config import settings as S
from period_data import build_period_rows, period_ranges
from pipeline import (
    compute_result,
    distinct_dates,
    distinct_modes,
    fetch_conversion_rate_trend,
    fetch_cost_trend,
    fetch_filtered,
    generate_result_xlsx,
    init_db,
    latest_date,
    delete_labor_cost_rule,
    load_labor_cost_rules,
    load_sheet,
    save_labor_cost_rule,
    upsert_rows,
    validate_headers,
)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024

PROJECT_DIR = Path(__file__).resolve().parent
PUBLIC_PAGES_URL = "https://yxqhuqin222-star.github.io/renxiao/"
DEFAULT_GITHUB_PROXY = "http://127.0.0.1:21081"
ANNOUNCEMENT_MAX_LENGTH = 5000
PERIOD_MAPPING_PATH = PROJECT_DIR.parent.parent / "rizhuizong" / "tongji_target.xlsx"
CHANNEL_COST_PAGE_SIZE = 50

FAVICON_FILES = {
    "android-chrome-192x192.png",
    "android-chrome-512x512.png",
    "apple-touch-icon.png",
    "favicon-16x16.png",
    "favicon-32x32.png",
    "favicon.ico",
    "site.webmanifest",
}


def _proxy_is_reachable(proxy_url: str) -> bool:
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            return False
        with socket.create_connection((host, port), timeout=1):
            return True
    except (OSError, ValueError):
        return False


def _system_https_proxy_url() -> str | None:
    try:
        proxy_config = subprocess.run(
            ["scutil", "--proxy"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proxy_config.returncode != 0:
        return None

    values: dict[str, str] = {}
    for line in proxy_config.stdout.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        values[key.strip()] = value.strip()

    if values.get("HTTPSEnable") != "1":
        return None
    host = values.get("HTTPSProxy")
    port_text = values.get("HTTPSPort")
    if not host or not port_text:
        return None
    proxy_url = f"http://{host}:{port_text}"
    if not _proxy_is_reachable(proxy_url):
        return None
    return proxy_url


def _publish_env() -> dict[str, str]:
    env = os.environ.copy()
    candidate_proxy_urls = [
        env.get("HTTPS_PROXY"),
        env.get("https_proxy"),
        env.get("HTTP_PROXY"),
        env.get("http_proxy"),
        env.get("RENXIAO_GITHUB_PROXY"),
        _system_https_proxy_url(),
        DEFAULT_GITHUB_PROXY,
    ]
    for proxy_url in candidate_proxy_urls:
        if proxy_url and _proxy_is_reachable(proxy_url):
            env["HTTPS_PROXY"] = proxy_url
            env.setdefault("HTTP_PROXY", proxy_url)
            env.setdefault("ALL_PROXY", proxy_url)
            break
    return env


def _github_publish_blocker() -> str | None:
    env = _publish_env()
    if env.get("HTTPS_PROXY") or env.get("https_proxy"):
        return None
    try:
        with socket.create_connection(("github.com", 443), timeout=5):
            return None
    except OSError:
        return (
            "没有检测到可用 GitHub 代理，且当前网络无法直连 github.com:443。"
            "请先打开 xiaomao/代理（本机默认端口 127.0.0.1:21081），再重新上传或发布。"
        )


def _short_command_output(result: subprocess.CompletedProcess[str]) -> str:
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    output = " ".join(output.split())
    return output[:240] + ("…" if len(output) > 240 else "")


def _python_executable() -> str:
    if Path(sys.executable).exists():
        return sys.executable
    return shutil.which("python3") or shutil.which("python") or sys.executable


def _announcement_now() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="microseconds")


def _announcements() -> list[dict[str, object]]:
    init_db()
    with closing(sqlite3.connect(S.DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, record, created_at, updated_at, revision "
            "FROM announcement ORDER BY updated_at DESC, id DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def _run_publish_step(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=PROJECT_DIR,
        env=_publish_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _publish_readonly_snapshot() -> tuple[bool, str]:
    export = _run_publish_step([_python_executable(), "scripts/export_readonly.py"])
    if export.returncode != 0:
        return False, "本地数据已更新，但公开页导出失败：" + _short_command_output(export)

    diff = _run_publish_step(["git", "diff", "--quiet", "HEAD", "--", "docs/index.html"])
    if diff.returncode == 0:
        return True, f"公开页数据没有变化，无需发布；地址：{PUBLIC_PAGES_URL}"
    if diff.returncode != 1:
        return False, "本地数据已更新，但检查公开页变更失败：" + _short_command_output(diff)

    add = _run_publish_step(["git", "add", "docs/index.html"])
    if add.returncode != 0:
        return False, "本地数据已更新，但暂存公开页失败：" + _short_command_output(add)

    staged = _run_publish_step(["git", "diff", "--cached", "--quiet", "--", "docs/index.html"])
    if staged.returncode == 0:
        return True, f"公开页数据没有变化，无需发布；地址：{PUBLIC_PAGES_URL}"
    if staged.returncode != 1:
        return False, "本地数据已更新，但检查待发布文件失败：" + _short_command_output(staged)

    commit = _run_publish_step(["git", "commit", "-m", "chore: update dashboard data"])
    if commit.returncode != 0:
        return False, "本地数据已更新，但提交公开页失败：" + _short_command_output(commit)

    blocker = _github_publish_blocker()
    if blocker:
        return False, "本地数据已更新并已提交，但推送公开页失败：" + blocker

    push = _run_publish_step(["git", "push", "origin", "main"], timeout=180)
    if push.returncode != 0:
        return False, "本地数据已更新并已提交，但推送公开页失败：" + _short_command_output(push)

    return True, f"已同步公开页，GitHub Pages 稍后刷新：{PUBLIC_PAGES_URL}"


def _filters_from_request(prefix: str, include_xuebu: bool = False, default_view: str = "7d") -> dict[str, object]:
    filters: dict[str, object] = {
        "view": request.values.get(f"{prefix}_view") or default_view,
        "start": request.values.get(f"{prefix}_start") or None,
        "end": request.values.get(f"{prefix}_end") or None,
        "modes": [mode for mode in request.values.getlist(f"{prefix}_mode") if mode],
    }
    if include_xuebu:
        filters["xuebus"] = [xuebu for xuebu in request.values.getlist(f"{prefix}_xuebu") if xuebu]
    filters["periods"] = [period for period in request.values.getlist(f"{prefix}_period") if period]
    return filters


def _prefixed_args(prefix: str, filters: dict[str, object]) -> list[tuple[str, object]]:
    args = [
        (f"{prefix}_view", filters["view"]),
        (f"{prefix}_start", filters["start"] or ""),
        (f"{prefix}_end", filters["end"] or ""),
    ]
    args.extend((f"{prefix}_mode", mode) for mode in filters["modes"])
    if "xuebus" in filters:
        args.extend((f"{prefix}_xuebu", xuebu) for xuebu in filters["xuebus"])
    args.extend((f"{prefix}_period", period) for period in filters.get("periods", []))
    return args


def _default_filters(include_xuebu: bool = False, view: str = "7d") -> dict[str, object]:
    filters: dict[str, object] = {"view": view, "start": None, "end": None, "modes": []}
    if include_xuebu:
        filters["xuebus"] = []
    return filters


def _url_with_filters(*filter_groups: tuple[str, dict[str, object]]) -> str:
    args: list[tuple[str, object]] = []
    for prefix, filters in filter_groups:
        args.extend(_prefixed_args(prefix, filters))
    return url_for("index") + "?" + urlencode(args)


def _template_preserve_args(prefix: str, filters: dict[str, object]) -> list[dict[str, object]]:
    args = []
    for key, value in _prefixed_args(prefix, filters):
        if isinstance(value, str) and value == "":
            continue
        args.append({"name": key, "value": value})
    return args


def _legacy_filters_from_request() -> dict[str, object]:
    xuebus = request.values.getlist("xuebu")
    if not xuebus and request.values.get("xuebu"):
        xuebus = [request.values.get("xuebu")]
    return {
        "view": request.values.get("view") or "latest",
        "start": request.values.get("start") or None,
        "end": request.values.get("end") or None,
        "modes": [mode for mode in request.values.getlist("mode") if mode],
        "xuebus": [xuebu for xuebu in xuebus if xuebu],
    }


def _fmt_num(value: object, digits: int = 1) -> str:
    if value is None:
        return "-"
    return f"{float(value):.{digits}f}"


def _fmt_cost(value: object) -> str:
    if value is None:
        return "-"
    return f"{float(value):.1f}"


def _fmt_rate(value: object) -> str:
    if value is None:
        return "-"
    return f"{float(value) * 100:.2f}%"


def _fmt_int(value: object) -> str:
    if value is None:
        return "-"
    return str(int(round(float(value))))


@app.template_filter("date_with_weekday")
def _date_with_weekday(value: object) -> str:
    """Keep ISO dates for values while adding a Chinese weekday to labels."""
    text = str(value or "")
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return text
    weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    return f"{text} {weekdays[parsed.weekday()]}"


@app.route("/favicon.ico")
@app.route("/apple-touch-icon.png")
@app.route("/android-chrome-192x192.png")
@app.route("/android-chrome-512x512.png")
@app.route("/site.webmanifest")
@app.route("/favicon_io/<path:filename>")
def favicon_asset(filename: str | None = None):
    filename = filename or request.path.rsplit("/", 1)[-1]
    if filename not in FAVICON_FILES:
        abort(404)
    return send_from_directory("favicon_io", filename)


def _metrics(rows: list[dict]) -> dict[str, object]:
    if not rows:
        return {
            "avg_eff": "-",
            "avg_case_cost": "-",
            "avg_rate": "-",
            "attention": "暂无可展示数据",
            "attention_detail": "上传底表后会在这里显示异常关注项。",
        }
    avg_eff = sum(float(r["人效"] or 0) for r in rows) / len(rows)
    avg_case = sum(float(r["单例子结算成本"] or 0) for r in rows) / len(rows)
    avg_rate = sum(float(r["接通转化率"] or 0) for r in rows) / len(rows)
    high_cost = max(rows, key=lambda r: float(r["单例子结算成本"] or 0))
    low_rate = min(rows, key=lambda r: float(r["接通转化率"] or 0))
    return {
        "avg_eff": _fmt_num(avg_eff, 1),
        "avg_case_cost": _fmt_cost(avg_case),
        "avg_rate": _fmt_rate(avg_rate),
        "attention": f"{high_cost['流转模式']} · {high_cost['学部']} 成本最高",
        "attention_detail": f"单例子结算成本 {_fmt_cost(high_cost['单例子结算成本'])}；最低转化率为 {low_rate['流转模式']} · {low_rate['学部']} {_fmt_rate(low_rate['接通转化率'])}",
    }


def _table_aggregate(rows: list[dict], workforce: list[dict] | None = None) -> dict[str, str]:
    total_examples = sum(float(row.get("单量") or 0) for row in rows)
    if total_examples <= 0 and workforce is None:
        return {
            "efficiency": "-",
            "target": "-",
            "case_cost": "-",
            "line_cost": "-",
            "cost_standard": "-",
            "rate": "-",
            "total_examples": "-",
        }
    case_cost = (sum(float(row["单例子结算成本"]) * float(row.get("单量") or 0) for row in rows if row.get("单例子结算成本") is not None) / total_examples
                 if total_examples and all(row.get("单例子结算成本") is not None for row in rows if float(row.get("单量") or 0) > 0) else None)
    line_cost = (sum(float(row["线路成本"]) * float(row.get("单量") or 0) for row in rows if row.get("线路成本") is not None) / total_examples if total_examples else None)
    positive_rows = [row for row in rows if float(row.get("单量") or 0) > 0]
    standard = None
    if total_examples > 0 and all(row.get("成本标") is not None for row in positive_rows):
        standard = sum(float(row["成本标"]) * float(row["单量"]) for row in positive_rows) / total_examples
    ai_connected = sum(float(row.get("AI接通数") or 0) for row in rows)
    by_day_mode = {}
    for row in rows if workforce is None else workforce:
        key = (row["日期"], row["流转模式"])
        by_day_mode.setdefault(key, row)
    total_attendance = sum(float(row.get("出勤") or 0) for row in by_day_mode.values())
    total_efficiency_volume = sum(float(row.get("人效单量") or 0) for row in by_day_mode.values())
    target_attendance = sum(float(row.get("出勤") or 0) for row in by_day_mode.values() if row.get("人效目标") is not None)
    target_volume = sum(
        float(row.get("人效目标") or 0) * float(row.get("出勤") or 0)
        for row in by_day_mode.values()
        if row.get("人效目标") is not None
    )
    return {
        "efficiency": _fmt_num(total_efficiency_volume / total_attendance, 1) if total_attendance else "-",
        "target": _fmt_num(target_volume / target_attendance, 1) if target_attendance else "-",
        "case_cost": _fmt_cost(case_cost),
        "line_cost": _fmt_cost(line_cost),
        "cost_standard": _fmt_cost(standard),
        "rate": _fmt_rate(total_examples / ai_connected) if ai_connected else "-",
        "total_examples": _fmt_int(total_examples),
    }


def _table_daily_aggregates(rows: list[dict], workforce: list[dict] | None = None) -> list[dict[str, str]]:
    by_date: dict[str, list[dict]] = {}
    for row in rows:
        by_date.setdefault(str(row["日期"]), []).append(row)
    if workforce is not None:
        for row in workforce:
            by_date.setdefault(str(row["日期"]), [])
    return [
        {
            "date": day,
            **_table_aggregate(day_rows, None if workforce is None else [r for r in workforce if r['日期'] == day]),
        }
        for day, day_rows in sorted(by_date.items(), reverse=True)
    ]


def _parse_day(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


def _date_delta(day: str | None, days: int) -> str | None:
    parsed = _parse_day(day)
    if not parsed:
        return None
    return (parsed - timedelta(days=days)).strftime("%Y-%m-%d")


def _fmt_delta(value: object, digits: int = 1) -> str:
    if value is None:
        return "-"
    number = float(value)
    if abs(number) < 0.0000001:
        return "0.0" if digits == 1 else f"{0:.{digits}f}"
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.{digits}f}"


def _daily_broadcast(latest: str | None, modes: list[str]) -> dict[str, object]:
    if not latest:
        return {
            "date_label": "暂无数据",
            "latest_date": None,
            "yesterday": None,
            "last_week": None,
            "overview": _table_aggregate([]),
            "row_count": 0,
            "groups": [],
            "notice": "上传并更新后会在这里生成每日播报。",
        }

    yesterday = _date_delta(latest, 1)
    last_week = _date_delta(latest, 7)
    today_rows = fetch_filtered(view=latest)
    yesterday_rows = fetch_filtered(view=yesterday) if yesterday else []
    last_week_rows = fetch_filtered(view=last_week) if last_week else []

    def by_key(rows: list[dict]) -> dict[tuple[str, str], dict]:
        return {(str(row["学部"]), str(row["流转模式"])): row for row in rows}

    yesterday_by_key = by_key(yesterday_rows)
    last_week_by_key = by_key(last_week_rows)
    today_by_key = by_key(today_rows)
    today_modes = {str(row["流转模式"]) for row in today_rows}
    ordered_modes = [mode for mode in modes if mode in today_modes]
    ordered_modes.extend(sorted(today_modes - set(ordered_modes)))

    groups = []
    for xuebu in S.XUBU_WHITELIST:
        rows = []
        for mode in ordered_modes:
            row = today_by_key.get((xuebu, mode))
            yesterday_row = yesterday_by_key.get((xuebu, mode))
            last_week_row = last_week_by_key.get((xuebu, mode))
            if not row:
                continue
            line_cost = row.get("线路成本")
            case_cost = row.get("单例子结算成本")
            yesterday_line_cost = yesterday_row.get("线路成本") if yesterday_row else None
            yesterday_case_cost = yesterday_row.get("单例子结算成本") if yesterday_row else None
            last_week_line_cost = last_week_row.get("线路成本") if last_week_row else None
            last_week_case_cost = last_week_row.get("单例子结算成本") if last_week_row else None
            rows.append(
                {
                    "mode": mode,
                    "line_cost": _fmt_cost(line_cost),
                    "line_vs_yesterday": _fmt_delta(float(line_cost) - float(yesterday_line_cost)) if line_cost is not None and yesterday_line_cost is not None else "-",
                    "line_vs_last_week": _fmt_delta(float(line_cost) - float(last_week_line_cost)) if line_cost is not None and last_week_line_cost is not None else "-",
                    "case_cost": _fmt_cost(case_cost),
                    "case_vs_yesterday": _fmt_delta(float(case_cost) - float(yesterday_case_cost)) if case_cost is not None and yesterday_case_cost is not None else "-",
                    "case_vs_last_week": _fmt_delta(float(case_cost) - float(last_week_case_cost)) if case_cost is not None and last_week_case_cost is not None else "-",
                }
            )
        groups.append({"xuebu": xuebu, "rows": rows})

    expected_pairs = len(S.XUBU_WHITELIST) * max(len(modes), 1)
    missing_note = ""
    if today_rows and len(today_rows) < expected_pairs:
        missing_note = f"今日只有 {len(today_rows)} 行，可能并未覆盖全部学部/流转模式；空值按无数据处理，不按 0 计算。"
    notice = missing_note or "今日数据已按最新日期生成，成本对比为当前值减对比日值。"

    return {
        "date_label": latest[5:].replace("-", "月") + "日",
        "latest_date": latest,
        "yesterday": yesterday,
        "last_week": last_week,
        "overview": _table_aggregate(today_rows),
        "row_count": len(today_rows),
        "groups": groups,
        "notice": notice,
    }


def _view_label(filters: dict[str, object]) -> str:
    view = str(filters["view"])
    if view == "latest":
        return "最新一天"
    if view == "all":
        return "全部历史"
    if view == "7d":
        return "近 7 天"
    if view == "30d":
        return "近 30 天"
    if view == "custom":
        start = filters.get("start") or "开始"
        end = filters.get("end") or "结束"
        return f"{start} 至 {end}"
    return str(view)


def _download_url(filters: dict[str, object]) -> str:
    args = _prefixed_args("table", filters)
    return url_for("download") + "?" + urlencode(args)


def _recalculate_fixed_data() -> tuple[bool, str]:
    """Rebuild stored results after a rule change, using the current fixed inputs."""
    paths = (S.FIXED_TONGSHI_PATH, S.FIXED_ZHUANHUA_PATH, S.FIXED_MUBIAO_PATH)
    missing_files = [path.name for path in paths if not path.exists()]
    if missing_files:
        return False, "固定文件缺失：" + "、".join(missing_files)
    tongshi_rows = load_sheet(paths[0])
    zhuanhua_rows = load_sheet(paths[1])
    mubiao_rows = load_sheet(paths[2])
    missing = (
        validate_headers(tongshi_rows, S.TONGSHI_REQUIRED)
        + validate_headers(zhuanhua_rows, S.ZHUANHUA_REQUIRED)
        + validate_headers(mubiao_rows, S.MUBIAO_REQUIRED)
    )
    if missing:
        return False, "表头缺失：" + "、".join(sorted(set(missing)))
    rows, skipped = compute_result(tongshi_rows, zhuanhua_rows, mubiao_rows)
    upsert_rows(rows)
    return True, f"已自动重算 {len(rows)} 行，跳过 {len(skipped)} 行。"


def _period_sources():
    paths = (PERIOD_MAPPING_PATH, S.FIXED_TONGSHI_PATH, S.FIXED_ZHUANHUA_PATH, S.FIXED_MUBIAO_PATH)
    missing = [str(path) for path in paths if not path.exists()]
    if missing:
        raise ValueError("期次数据文件缺失：" + "、".join(missing))
    mapping, tongshi, zhuanhua, mubiao = (load_sheet(path) for path in paths)
    for name, data, required in (
        ("期次映射表", mapping, {"学部", "期次", "进量日期", "target_time"}),
        ("tongshi", tongshi, S.TONGSHI_REQUIRED | {"流量期次"}),
        ("zhuanhua", zhuanhua, S.ZHUANHUA_REQUIRED),
        ("人效目标", mubiao, S.MUBIAO_REQUIRED),
    ):
        missing_headers = validate_headers(data, required)
        if name == "tongshi" and "流量期次" in missing_headers and "流量期次_学部" in (data[0].keys() if data else ()):
            for row in data:
                row["流量期次"] = row.get("流量期次_学部")
            missing_headers = validate_headers(data, required)
        if missing_headers:
            raise ValueError(f"{name}缺少字段：" + "、".join(missing_headers))
    ranges = period_ranges(mapping)
    if not ranges:
        raise ValueError("期次映射表没有小学、初中或高中的日期区间")
    return ranges, tongshi, zhuanhua, mubiao


def _period_query(filters, sources):
    ranges, tongshi, zhuanhua, mubiao = sources
    return build_period_rows(tongshi, zhuanhua, mubiao, ranges, filters['xuebus'], filters['periods'], filters['modes'])


def _period_trend(rows, rate=False):
    days = {}
    for row in rows:
        examples = float(row['单量'] or 0)
        if examples <= 0 and not rate:
            continue
        entry = days.setdefault(row['日期'], {'examples': 0., 'ai': 0., 'cost': 0., 'missing': False})
        entry['examples'] += examples
        entry['ai'] += float(row['AI接通数'] or 0)
        if row['单例子结算成本'] is None:
            entry['missing'] = True
        else:
            entry['cost'] += row['单例子结算成本'] * examples
    if rate:
        return [{'日期': d, '聚合接通转化率': round(v['examples'] / v['ai'], 6), '总单量': v['examples'], '总AI接通数': v['ai']} for d, v in sorted(days.items()) if v['ai']]
    return [{'日期': d, '聚合单例子结算成本': round(v['cost'] / v['examples'], S.COST_DECIMALS), '总单量': v['examples']} for d, v in sorted(days.items()) if not v['missing']]


@app.route("/", methods=["GET"])
def index():
    chart_filters = _filters_from_request("chart", include_xuebu=True, default_view="7d")
    rate_chart_filters = _filters_from_request("rate_chart", include_xuebu=True, default_view="7d")
    table_filters = _filters_from_request("table", include_xuebu=True, default_view="latest")
    period_error = None
    try:
        sources = _period_sources()
        periods = sorted({period for _, period in sources[0]})
    except (OSError, ValueError) as exc:
        sources, periods, period_error = None, [], str(exc)
        if chart_filters['periods'] or rate_chart_filters['periods'] or table_filters['periods']:
            abort(503, description=period_error)
    all_modes = distinct_modes()
    current_latest_date = latest_date()
    rows = fetch_filtered(
        view=str(table_filters["view"]),
        start=table_filters["start"],
        end=table_filters["end"],
        mode=table_filters["modes"],
        xuebu=table_filters["xuebus"],
    )

    trend = fetch_cost_trend(
        view=str(chart_filters["view"]),
        start=chart_filters["start"],
        end=chart_filters["end"],
        mode=chart_filters["modes"],
        xuebu=chart_filters["xuebus"],
    )
    rate_trend = fetch_conversion_rate_trend(
        view=str(rate_chart_filters["view"]),
        start=rate_chart_filters["start"],
        end=rate_chart_filters["end"],
        mode=rate_chart_filters["modes"],
        xuebu=rate_chart_filters["xuebus"],
    )
    workforce = None
    if table_filters['periods']:
        rows, workforce = _period_query(table_filters, sources)
    if chart_filters['periods']:
        chart_rows, _ = _period_query(chart_filters, sources)
        trend = _period_trend(chart_rows)
    if rate_chart_filters['periods']:
        rate_rows, _ = _period_query(rate_chart_filters, sources)
        rate_trend = _period_trend(rate_rows, rate=True)
    formatted_rows = []
    for row in rows:
        item = dict(row)
        item["人效_display"] = _fmt_num(row["人效"], 1)
        item["人效目标_display"] = _fmt_num(row["人效目标"], 1)
        item["单量_display"] = _fmt_int(row["单量"])
        item["出勤_display"] = _fmt_int(row.get("出勤"))
        item["线路成本_display"] = _fmt_cost(row["线路成本"])
        item["成本标_display"] = _fmt_cost(row.get("成本标"))
        item["单例子结算成本_display"] = _fmt_cost(row["单例子结算成本"])
        item["接通转化率_display"] = _fmt_rate(row["接通转化率"])
        formatted_rows.append(item)
    status = request.args.get("status")
    return render_template(
        "index.html",
        rows=formatted_rows,
        metrics=_metrics(rows),
        table_aggregate=_table_aggregate(rows, workforce),
        table_daily_aggregates=_table_daily_aggregates(rows, workforce),
        dates=distinct_dates(),
        modes=all_modes,
        xuebus=S.XUBU_WHITELIST,
        periods=periods,
        period_error=period_error,
        latest_date=current_latest_date,
        announcements=_announcements(),
        readonly=request.args.get("readonly") == "1",
        announcement_open=request.args.get("announcement_open") == "1",
        chart_filters=chart_filters,
        rate_chart_filters=rate_chart_filters,
        table_filters=table_filters,
        chart_preserve_args=_template_preserve_args("rate_chart", rate_chart_filters) + _template_preserve_args("table", table_filters),
        rate_chart_preserve_args=_template_preserve_args("chart", chart_filters) + _template_preserve_args("table", table_filters),
        table_preserve_args=_template_preserve_args("chart", chart_filters) + _template_preserve_args("rate_chart", rate_chart_filters),
        trend=trend,
        rate_trend=rate_trend,
        view_label="所选期次完整日期" if table_filters['periods'] else _view_label(table_filters),
        download_url=_download_url(table_filters),
        chart_reset_url=_url_with_filters(("chart", _default_filters(include_xuebu=True)), ("rate_chart", rate_chart_filters), ("table", table_filters)),
        rate_chart_reset_url=_url_with_filters(("chart", chart_filters), ("rate_chart", _default_filters(include_xuebu=True)), ("table", table_filters)),
        table_reset_url=_url_with_filters(("chart", chart_filters), ("rate_chart", rate_chart_filters), ("table", _default_filters(include_xuebu=True, view="latest"))),
        status=status,
    )


def _channel_cost_sort(value):
    if isinstance(value, (int, float)):
        return value
    parts = re.split(r"(\d+(?:\.\d+)?)", value.casefold())
    return tuple(float(part) if index % 2 else part for index, part in enumerate(parts))


def _export_channel_cost(rows, fields):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "渠道成本"
    sheet.append(list(fields.values()))
    for number, row in enumerate(rows, 2):
        sheet.append([row[key] for key in fields])
        for cell, key in zip(sheet[number], fields):
            if key in channel_data.FILTERS:
                cell.data_type = "s"
            else:
                cell.number_format = "#,##0"
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    stamp = request.args.get("stamp", "")
    if not re.fullmatch(r"[0-9]{12}", stamp):
        stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d%H%M")
    return send_file(output, as_attachment=True, download_name=f"渠道成本_{stamp}.xlsx")


@app.route("/channel-cost", methods=["GET", "POST"])
def channel_cost():
    filters = channel_data.FILTERS
    available_metrics = channel_data.METRICS
    selected = {key: request.args.getlist(key) for key in filters if request.args.getlist(key)}
    chosen = request.args.getlist("metric") if "metrics_set" in request.args else available_metrics
    metrics = {key: label for key, label in available_metrics.items() if key in chosen}
    fields = {**filters, **metrics}
    sort = request.args.get("sort", "year")
    if sort not in fields:
        sort = "year"
    direction = request.args.get("direction", "desc")
    if direction not in ("asc", "desc"):
        direction = "desc"
    query = {**selected, "metrics_set": "1", "metric": list(metrics), "sort": sort, "direction": direction}

    upload_error = None
    status = 200
    if request.method == "POST":
        try:
            upload = request.files.get("workbook")
            if not upload or not upload.filename or not upload.filename.lower().endswith(".xlsx"):
                raise channel_data.InvalidChannelCostWorkbook("请选择 .xlsx 文件。")
            rows = channel_data.read_channel_cost_workbook(upload.stream)
            channel_data.replace_channel_cost_records(S.CHANNEL_COST_RECORDS_PATH, rows)
        except channel_data.InvalidChannelCostWorkbook as exc:
            upload_error, status = str(exc), 400
        except RequestEntityTooLarge:
            upload_error, status = "文件大小超过 32 MB。", 413
        except OSError:
            app.logger.exception("Failed to update channel cost records")
            upload_error, status = "无法保存渠道成本数据，请检查本地服务。", 503
        else:
            return redirect(url_for("channel_cost", updated=1), code=303)

    try:
        try:
            with S.CHANNEL_COST_RECORDS_PATH.open(encoding="utf-8") as saved:
                rows = json.load(saved)
        except FileNotFoundError:
            rows = channel_data.read_channel_cost_workbook(S.CHANNEL_COST_PATH)
    except FileNotFoundError:
        error = "找不到成本记录demo.xlsx，请上传渠道成本 Excel。"
    except channel_data.InvalidChannelCostWorkbook as exc:
        error = f"成本记录demo.xlsx：{exc}"
    except (OSError, ValueError):
        app.logger.exception("Failed to load channel cost records")
        error = "无法读取渠道成本数据。"
    else:
        error = None

    if error:
        return render_template(
            "channel_cost.html", error=error, upload_error=upload_error, query=query,
        ), status if upload_error else 503

    options = {key: sorted({row[key] for row in rows}, key=_channel_cost_sort) for key in filters}
    selected_sets = {key: set(values) for key, values in selected.items()}
    rows = [
        row for row in rows
        if all(row[key] in values for key, values in selected_sets.items())
    ]
    rows.sort(key=lambda row: _channel_cost_sort(row[sort]), reverse=direction == "desc")
    if request.method == "GET" and request.args.get("export") == "1":
        return _export_channel_cost(rows, fields)

    total = len(rows)
    page_count = max(1, math.ceil(total / CHANNEL_COST_PAGE_SIZE))
    page = min(max(1, request.args.get("page", 1, type=int)), page_count)
    start = (page - 1) * CHANNEL_COST_PAGE_SIZE
    return render_template(
        "channel_cost.html",
        upload_error=upload_error,
        updated_total=total if request.method == "GET" and request.args.get("updated") == "1" else None,
        filters=filters,
        options=options,
        selected=selected,
        available_metrics=available_metrics,
        metrics=metrics,
        fields=fields,
        sort=sort,
        direction=direction,
        rows=rows[start:start + CHANNEL_COST_PAGE_SIZE],
        total=total,
        page=page,
        page_count=page_count,
        query=query,
    ), status


@app.get("/weekly-report")
def weekly_report():
    return render_template("weekly_report.html", modes=weekly_data.MODES)


@app.get("/weekly-report/<mode>.png")
def weekly_report_png(mode):
    if mode not in weekly_data.MODES:
        abort(404)
    try:
        tongshi, zhuanhua = weekly_data.load_sources()
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        report = weekly_data.build_report(tongshi, zhuanhua, mode, today)
        output = weekly_data.render_png(mode, report)
    except weekly_data.SourceError as exc:
        return Response(str(exc), status=503, mimetype="text/plain")
    except (OSError, sqlite3.Error):
        app.logger.exception("Failed to render weekly report")
        return Response("无法生成周报图片，请检查本地服务。", status=503, mimetype="text/plain")

    response = send_file(
        output,
        mimetype="image/png",
        as_attachment=request.args.get("download") == "1",
        download_name=f"{mode}周报.png",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/announcements/save", methods=["POST"])
def save_announcement():
    record = (request.form.get("record") or "").strip()
    announcement_id = (request.form.get("announcement_id") or "").strip()
    if not record or len(record) > ANNOUNCEMENT_MAX_LENGTH:
        return redirect(url_for("index", status=f"公告记录需填写，且不能超过 {ANNOUNCEMENT_MAX_LENGTH} 字。", announcement_open=1))
    try:
        row_id = int(announcement_id) if announcement_id else None
        if row_id is not None and row_id <= 0:
            raise ValueError
    except ValueError:
        return redirect(url_for("index", status="公告编号无效。", announcement_open=1))
    init_db()
    now = _announcement_now()
    with closing(sqlite3.connect(S.DB_PATH)) as conn:
        with conn:
            if row_id is None:
                conn.execute(
                    "INSERT INTO announcement(record, created_at, updated_at) VALUES(?,?,?)",
                    (record, now, now),
                )
                status = "公告已发布。"
            else:
                result = conn.execute(
                    "UPDATE announcement SET record=?, updated_at=?, revision=revision+1 WHERE id=?",
                    (record, now, row_id),
                )
                status = "公告已更新。" if result.rowcount else "公告不存在或已删除。"
    return redirect(url_for("index", status=status, announcement_open=1))


@app.route("/announcements/delete", methods=["POST"])
def delete_announcement():
    try:
        row_id = int(request.form.get("announcement_id", ""))
        if row_id <= 0:
            raise ValueError
    except ValueError:
        return redirect(url_for("index", status="公告编号无效。", announcement_open=1))
    init_db()
    with closing(sqlite3.connect(S.DB_PATH)) as conn:
        with conn:
            result = conn.execute("DELETE FROM announcement WHERE id=?", (row_id,))
    status = "公告已删除。" if result.rowcount else "公告不存在或已删除。"
    return redirect(url_for("index", status=status, announcement_open=1))


@app.route("/admin", methods=["GET"])
def admin():
    return render_template(
        "admin.html",
        rules=load_labor_cost_rules(),
        standard_rules=load_labor_cost_rules(standard=True),
        modes=sorted(S.MODE_ORDER),
        dashen_default=f"{S.DSHEN_LABOR_NUMERATOR:g}",
        dashen_october_default=f"{S.DSHEN_OCTOBER_2026_LABOR_NUMERATOR:g}",
        status=request.args.get("status"),
        status_section=request.args.get("section"),
    )


@app.route("/admin/rules", methods=["POST"])
@app.route("/admin/cost-standard/rules", methods=["POST"], defaults={"standard": True}, endpoint="save_standard_rule")
def save_admin_rule(standard=False):
    field = "成本标" if standard else "人力成本"
    anchor = "cost-standard" if standard else None

    mode = (request.form.get("mode") or "").strip()
    if mode == "大神池":
        mode = "大神"
    if mode not in S.MODE_ORDER:
        return redirect(url_for("admin", _anchor=anchor, section=anchor, status="保存失败，请从下拉框选择流转模式。"))
    effective_date = (request.form.get("effective_date") or "").strip()
    month = (request.form.get("month") or "").strip()
    cost_text = (request.form.get("cost_standard" if standard else "labor_cost") or "").strip()
    rule_id_text = (request.form.get("rule_id") or "").strip()
    try:
        cost = float(cost_text)
        rule_id = int(rule_id_text) if rule_id_text else None
        if mode == "大神" and month:
            effective_date = f"{month}-01"
        parsed_date = datetime.strptime(effective_date, "%Y-%m-%d").date()
        if not math.isfinite(cost) or cost < 0 or (mode == "大神" and parsed_date.day != 1):
            raise ValueError
        effective_date = parsed_date.isoformat()
        if standard:
            save_labor_cost_rule(mode, cost, effective_date, rule_id, standard=True)
        else:
            save_labor_cost_rule(mode, cost, effective_date, rule_id)
    except sqlite3.IntegrityError:
        return redirect(url_for("admin", _anchor=anchor, section=anchor, status="该模式在所选日期或月份已有规则，请编辑已有规则。"))
    except (TypeError, ValueError):
        status = (
            f"保存失败，请填写有效月份和不小于 0 的{field}{'' if standard else '基数'}。"
            if mode == "大神" else f"保存失败，请填写流转模式、有效日期和不小于 0 的{field}。"
        )
        return redirect(url_for("admin", _anchor=anchor, section=anchor, status=status))
    if standard:
        return redirect(url_for("admin", _anchor=anchor, section=anchor, status="成本标规则已保存。"))
    recalculated, detail = _recalculate_fixed_data()
    prefix = "已保存规则；" if recalculated else "规则已保存，但结果未重算；"
    return redirect(url_for("admin", _anchor=anchor, section=anchor, status=prefix + detail))


@app.route("/admin/rules/delete", methods=["POST"])
@app.route("/admin/cost-standard/rules/delete", methods=["POST"], defaults={"standard": True}, endpoint="delete_standard_rule")
def delete_admin_rule(standard=False):
    anchor = "cost-standard" if standard else None
    try:
        rule_id = int(request.form.get("rule_id", ""))
        delete_labor_cost_rule(rule_id, standard=standard)
    except (TypeError, ValueError):
        return redirect(url_for("admin", _anchor=anchor, section=anchor, status="删除失败：规则编号无效。"))
    if standard:
        return redirect(url_for("admin", _anchor=anchor, section=anchor, status="成本标规则已删除。"))
    recalculated, detail = _recalculate_fixed_data()
    prefix = "规则已删除。" if recalculated else "规则已删除，结果重算失败。"
    return redirect(url_for("admin", _anchor=anchor, section=anchor, status=prefix + detail))


@app.route("/upload", methods=["POST"])
def upload():
    tongshi_path = S.FIXED_TONGSHI_PATH
    zhuanhua_path = S.FIXED_ZHUANHUA_PATH
    mubiao_path = S.FIXED_MUBIAO_PATH
    missing_files = [path.name for path in (tongshi_path, zhuanhua_path, mubiao_path) if not path.exists()]
    if missing_files:
        return redirect(url_for("index", status="固定文件缺失：" + "、".join(missing_files)))
    tongshi_rows = load_sheet(tongshi_path)
    zhuanhua_rows = load_sheet(zhuanhua_path)
    mubiao_rows = load_sheet(mubiao_path)
    missing = (
        validate_headers(tongshi_rows, S.TONGSHI_REQUIRED)
        + validate_headers(zhuanhua_rows, S.ZHUANHUA_REQUIRED)
        + validate_headers(mubiao_rows, S.MUBIAO_REQUIRED)
    )
    if missing:
        return redirect(url_for("index", status="表头缺失：" + "、".join(sorted(set(missing)))))
    rows, skipped = compute_result(tongshi_rows, zhuanhua_rows, mubiao_rows)
    upsert_rows(rows)
    publish_ok, publish_status = _publish_readonly_snapshot()
    status_prefix = f"已更新 {len(rows)} 行，跳过 {len(skipped)} 行"
    status = f"{status_prefix}；{publish_status}"
    if not publish_ok:
        status = f"{status_prefix}；⚠️ {publish_status}"
    return redirect(url_for("index", status=status))


@app.route("/download")
def download():
    filters = _filters_from_request("table", include_xuebu=True, default_view="latest")
    if not request.values.get("table_view") and request.values.get("view"):
        filters = _legacy_filters_from_request()
    rows = fetch_filtered(
        view=str(filters["view"]),
        start=filters["start"],
        end=filters["end"],
        mode=filters["modes"],
        xuebu=filters["xuebus"],
    )
    if filters.get('periods'):
        rows, _ = _period_query(filters, _period_sources())
    return send_file(
        generate_result_xlsx(rows),
        as_attachment=True,
        download_name="result.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/health")
def health():
    return {"ok": True, "latest_date": latest_date()}


def _local_lan_ipv4() -> str | None:
    """Return the Mac's current LAN IPv4 address when a default route exists."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
    except OSError:
        return None
    return ip if ip and not ip.startswith("127.") else None


def _print_startup_addresses() -> None:
    host = S.HOST
    port = S.PORT
    print(f"开发服务器监听: {host}:{port}", flush=True)
    print(f"本机访问地址: http://127.0.0.1:{port}", flush=True)
    lan_ip = _local_lan_ipv4()
    if lan_ip:
        print(f"局域网访问地址: http://{lan_ip}:{port}", flush=True)
    else:
        print("局域网访问地址: 未检测到可用的局域网 IPv4 地址", flush=True)
    print(
        "如果同一 Wi-Fi 设备无法访问，请在 macOS 防火墙中允许 Python 接收入站连接，"
        "或到 系统设置 > 网络 > 防火墙 > 选项 中允许本服务。",
        flush=True,
    )


if __name__ == "__main__":
    _print_startup_addresses()
    app.run(host=S.HOST, port=S.PORT, debug=False)
