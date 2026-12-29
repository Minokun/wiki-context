"""Zero-dependency bilingual (ZH/EN) temporal parsing and bi-temporal interval helpers.

Pure Python standard library built on ``time_utils.py`` (+08:00 Asia/Shanghai).
Provides:
- Strict role-aware ISO/date-only bound parsing (``start`` -> 00:00:00, ``end``/``point`` -> 23:59:59.999999);
- ``coerce_occurred_iso`` preserving non-zero microseconds and rejecting unparseable input cleanly;
- Non-inverted ``note_event_span`` and ``merge_occurred_spans`` for sparse ``occurred_end`` records;
- Two-stage masked ZH/EN natural-language temporal extraction (compound lookbehinds + longest-span-first).
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass
from typing import Any, Literal, Sequence

from .time_utils import SHANGHAI_TZ, now_shanghai, parse_iso_shanghai

BoundRole = Literal["point", "start", "end"]

_DATE_ONLY_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")

# Stage-1 masking: code spans, URLs, paths, hex literals, and numeric-context 4-digit years
_CODE_SPAN_RE = re.compile(r"`[^`]*`")
_URL_RE = re.compile(r"https?://\S+", re.I)
_PATH_RE = re.compile(r"(?<![a-zA-Z0-9_])(?:~|/|\./)[\w./-]+")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_NUM_CTX_YEAR_BEFORE_RE = re.compile(
    r"(?:(?:port|pid|http|status|code|line|px|ms|timeout|版本|端口|行)\s*[:=#]?\s*|#)(?:19|20)\d{2}\b",
    re.I,
)
_NUM_CTX_YEAR_AFTER_RE = re.compile(r"\b(?:19|20)\d{2}\s*(?:端口|port|px|ms|行)\b", re.I)

# S-AB1 + B5: negative lookbehind protects "昨天亮屏故障", "昨天气温骤降", etc.
_CJK_TIAN_COMPOUND_RE = re.compile(r"(?<![昨今明前])(?:天津|天线|天黑|天亮|天气|天使|天赋|天数|天窗)")
_CJK_NON_TEMPORAL_COMPOUND_RE = re.compile(
    r"(?:目前|提前|售前|当前|空前|删去|除去|失去|免去|抹去|省去|减去|"
    r"年龄|年轻(?!量|化|微)|年薪|年税|年假|年度|年报(?!了|的|过)|"
    r"如今|当今|脚本|根本|版本|原本|样本|副本|成本|文本|账本|读本|"
    r"月份|月度|月报|月票|月亮|月球|周围|周期|周边|周转|(?<![本这上下])周报|周年)"
)

_CN_DIGIT_MAP: dict[str, int] = {
    "零": 0, "一": 1, "二": 2, "两": 2, "俩": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

_ZH_QUARTER_MAP: dict[str, int] = {
    "1": 1, "2": 2, "3": 3, "4": 4,
    "一": 1, "二": 2, "三": 3, "四": 4,
}


@dataclass(frozen=True)
class TemporalSpan:
    """Normalized Asia/Shanghai (+08:00) time span extracted from a query."""

    start_iso: str
    end_iso: str
    confidence: float
    matched_text: str
    start_idx: int = -1
    end_idx: int = -1


def format_shanghai_iso(ts: dt.datetime) -> str:
    """Format aware/naive datetime as +08:00 ISO-8601, preserving non-zero microseconds."""
    if ts.tzinfo is None:
        cur = ts.replace(tzinfo=SHANGHAI_TZ)
    else:
        cur = ts.astimezone(SHANGHAI_TZ)
    if cur.microsecond:
        return cur.strftime("%Y-%m-%dT%H:%M:%S.%f+08:00")
    return cur.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _day_start(d: dt.date) -> dt.datetime:
    return dt.datetime(d.year, d.month, d.day, 0, 0, 0, 0, tzinfo=SHANGHAI_TZ)


def _day_end(d: dt.date) -> dt.datetime:
    return dt.datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=SHANGHAI_TZ)


def _month_bounds(year: int, month: int) -> tuple[dt.datetime, dt.datetime]:
    last_day = calendar.monthrange(year, month)[1]
    return _day_start(dt.date(year, month, 1)), _day_end(dt.date(year, month, last_day))


def _quarter_bounds(year: int, quarter: int) -> tuple[dt.datetime, dt.datetime]:
    m_start = (quarter - 1) * 3 + 1
    m_end = m_start + 2
    last_day = calendar.monthrange(year, m_end)[1]
    return _day_start(dt.date(year, m_start, 1)), _day_end(dt.date(year, m_end, last_day))


def _year_bounds(year: int) -> tuple[dt.datetime, dt.datetime]:
    return _day_start(dt.date(year, 1, 1)), _day_end(dt.date(year, 12, 31))


def is_date_only_str(raw: str | None) -> bool:
    return bool(_DATE_ONLY_RE.match((raw or "").strip()))


def parse_temporal_bound(raw: str, *, role: BoundRole = "point") -> dt.datetime:
    """Parse a date-only or ISO-8601 string into an aware +08:00 bound datetime.

    Date-only strings map to 00:00:00+08:00 when role=='start' and
    23:59:59.999999+08:00 when role in {'end', 'point'}.
    """
    if not isinstance(raw, str):
        raise ValueError(f"Invalid temporal value: {raw!r}")
    s = raw.strip()
    if not s:
        raise ValueError("Temporal value must not be empty")
    m = _DATE_ONLY_RE.match(s)
    if m:
        yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            d = dt.date(yr, mo, dy)
        except ValueError as exc:
            raise ValueError(f"Invalid calendar date: '{s}'") from exc
        return _day_start(d) if role == "start" else _day_end(d)
    parsed = parse_iso_shanghai(s)
    if parsed is None:
        raise ValueError(f"Invalid ISO-8601 temporal value: '{s}'")
    return parsed


def coerce_occurred_iso(raw: Any, *, role: Literal["start", "end"] = "start", strict: bool = False) -> str:
    """Normalize occurred_start/occurred_end strictly without to_shanghai_iso() truncation."""
    if raw is None:
        return ""
    if isinstance(raw, (bool, list, tuple, dict, set)):
        if strict:
            raise ValueError(f"Invalid occurred_{role} value: {raw!r}")
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    try:
        dt_val = parse_temporal_bound(s, role=role)
    except ValueError:
        if strict:
            raise
        return ""
    return format_shanghai_iso(dt_val)


def note_event_span(note: Any) -> tuple[str, str] | None:
    """Return a non-inverted (start_iso, end_iso) span for a note, or None if undated."""
    os_val = str(getattr(note, "occurred_start", "") or "").strip()
    oe_val = str(getattr(note, "occurred_end", "") or "").strip()
    if os_val and oe_val:
        try:
            ds = parse_temporal_bound(os_val, role="start")
            de = parse_temporal_bound(oe_val, role="end")
            if de < ds:
                return (os_val, os_val)
            return (os_val, oe_val)
        except ValueError:
            return (os_val, os_val)
    if os_val:
        return (os_val, os_val)
    if oe_val:
        # Never pair sparse occurred_end with later valid_from/created_at
        return (oe_val, oe_val)
    fb = str(getattr(note, "valid_from", "") or getattr(note, "created_at", "") or "").strip()
    if fb:
        return (fb, fb)
    return None


def note_has_explicit_occurred(note: Any) -> bool:
    return bool(
        str(getattr(note, "occurred_start", "") or "").strip()
        or str(getattr(note, "occurred_end", "") or "").strip()
    )


def merge_occurred_spans(notes: Sequence[Any]) -> tuple[str, str]:
    """Merge explicit occurred_* spans across notes, ignoring undated/fallback notes."""
    starts: list[tuple[dt.datetime, str]] = []
    ends: list[tuple[dt.datetime, str]] = []
    for n in notes:
        if not note_has_explicit_occurred(n):
            continue
        sp = note_event_span(n)
        if sp is None:
            continue
        s_iso, e_iso = sp
        try:
            s_dt = parse_temporal_bound(s_iso, role="start")
            e_dt = parse_temporal_bound(e_iso, role="end")
        except ValueError:
            continue
        starts.append((s_dt, s_iso))
        ends.append((e_dt, e_iso))
    if not starts:
        return ("", "")
    min_dt, min_iso = min(starts, key=lambda x: x[0])
    max_dt, max_iso = max(ends, key=lambda x: x[0])
    if max_dt <= min_dt:
        return (min_iso, "")
    return (min_iso, max_iso)


def spans_overlap(
    a_start: dt.datetime,
    a_end: dt.datetime,
    b_start: dt.datetime,
    b_end: dt.datetime,
) -> bool:
    return a_start <= b_end and b_start <= a_end


def _mask_match(m: re.Match[str]) -> str:
    return " " * len(m.group(0))


def _mask_query_noise(query: str) -> str:
    s = query or ""
    for pat in (
        _CODE_SPAN_RE,
        _URL_RE,
        _PATH_RE,
        _HEX_RE,
        _NUM_CTX_YEAR_BEFORE_RE,
        _NUM_CTX_YEAR_AFTER_RE,
        _CJK_TIAN_COMPOUND_RE,
        _CJK_NON_TEMPORAL_COMPOUND_RE,
    ):
        s = pat.sub(_mask_match, s)
    return s


def _parse_cn_number(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if 1 <= val <= 3650 else None
    if s in _CN_DIGIT_MAP:
        v = _CN_DIGIT_MAP[s]
        return v if v > 0 else None
    if s.startswith("十") and len(s) == 2 and s[1] in _CN_DIGIT_MAP:
        return 10 + _CN_DIGIT_MAP[s[1]]
    if len(s) == 2 and s[0] in _CN_DIGIT_MAP and s[1] == "十":
        return _CN_DIGIT_MAP[s[0]] * 10
    if len(s) == 3 and s[0] in _CN_DIGIT_MAP and s[1] == "十" and s[2] in _CN_DIGIT_MAP:
        return _CN_DIGIT_MAP[s[0]] * 10 + _CN_DIGIT_MAP[s[2]]
    return None


def _shift_months(d: dt.date, months: int) -> dt.date:
    total = d.year * 12 + (d.month - 1) + months
    ny, nm = divmod(total, 12)
    nm += 1
    nd = min(d.day, calendar.monthrange(ny, nm)[1])
    return dt.date(ny, nm, nd)


def _ascii_bound(pat: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-zA-Z0-9_/-])(?:{pat})(?![a-zA-Z0-9_/-])", re.I)


# Ordered longest-span-first patterns (checked on masked string)
_ZH_REL_YQ_RE = re.compile(r"(前年|去年|今年)\s*的?\s*(?:Q([1-4])|第?([一二三四1-4])季度)", re.I)
_EN_REL_YQ_RE = _ascii_bound(r"(last|this)\s+year(?:'s)?\s+Q([1-4])")
_ABS_DATE_ZH_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_ABS_DATE_ISO_RE = re.compile(r"(?<![a-zA-Z0-9_/-])((?:19|20)\d{2})[-/](\d{1,2})[-/](\d{1,2})(?![a-zA-Z0-9_/-])")
_ABS_YQ_ZH_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年\s*第?\s*([一二三四1-4])\s*季度")
_ABS_YQ_ISO_RE = _ascii_bound(r"((?:19|20)\d{2})[- ]?Q([1-4])")
_ABS_QY_EN_RE = _ascii_bound(r"Q([1-4])\s+((?:19|20)\d{2})")
_ABS_YM_ZH_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月")
_ABS_YM_ISO_RE = re.compile(r"(?<![a-zA-Z0-9_/-])((?:19|20)\d{2})[-/](\d{1,2})(?![a-zA-Z0-9_/-])")
_ZH_REL_MULTI_RE = re.compile(r"(?:最近|近)\s*(\d+|[一二两俩三四五六七八九十]+)\s*(?:个)?(天|日|周|星期|礼拜|月|年)")
_EN_REL_MULTI_RE = _ascii_bound(r"(?:past|last)\s+(\d+)\s+(days?|weeks?|months?|years?)")
_ZH_REL_SINGLE_RE = re.compile(r"(今天|昨天|前天|本周|这周|上周|本月|这个月|上个月|上月|本季度|上个季度|上季度|今年|去年|前年)")
_EN_REL_SINGLE_RE = _ascii_bound(r"(today|yesterday|(?:this|last)\s+(?:week|month|quarter|year))")
_ABS_YEAR_ZH_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年")
_ABS_YEAR_EN_RE = _ascii_bound(r"in\s+((?:19|20)\d{2})")


def extract_query_temporal_span(query: str, *, now: dt.datetime | None = None) -> TemporalSpan | None:
    """Extract the most specific ZH/EN temporal span from a natural-language query."""
    q = (query or "").strip()
    if not q:
        return None
    cur_dt = (now.astimezone(SHANGHAI_TZ) if (now and now.tzinfo) else (now.replace(tzinfo=SHANGHAI_TZ) if now else now_shanghai()))
    today = cur_dt.date()
    masked = _mask_query_noise(q)

    def _emit(s_dt: dt.datetime, e_dt: dt.datetime, conf: float, m: re.Match[str]) -> TemporalSpan:
        return TemporalSpan(
            start_iso=format_shanghai_iso(s_dt),
            end_iso=format_shanghai_iso(e_dt),
            confidence=conf,
            matched_text=q[m.start():m.end()],
            start_idx=m.start(),
            end_idx=m.end(),
        )

    # 1. Compound relative-year + quarter ("去年Q2", "今年三季度", "last year's Q2")
    m = _ZH_REL_YQ_RE.search(masked)
    if m:
        yr_off = {"前年": -2, "去年": -1, "今年": 0}[m.group(1)]
        qt = _ZH_QUARTER_MAP[m.group(2) or m.group(3)]
        s_dt, e_dt = _quarter_bounds(today.year + yr_off, qt)
        return _emit(s_dt, e_dt, 0.96, m)

    m = _EN_REL_YQ_RE.search(masked)
    if m:
        yr_off = -1 if m.group(1).lower() == "last" else 0
        qt = int(m.group(2))
        s_dt, e_dt = _quarter_bounds(today.year + yr_off, qt)
        return _emit(s_dt, e_dt, 0.96, m)

    # 2. Explicit full calendar dates
    for pat in (_ABS_DATE_ZH_RE, _ABS_DATE_ISO_RE):
        m = pat.search(masked)
        if m:
            try:
                d = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                return _emit(_day_start(d), _day_end(d), 0.98, m)
            except ValueError:
                continue

    # 3. Explicit year + quarter
    m = _ABS_YQ_ZH_RE.search(masked)
    if m:
        s_dt, e_dt = _quarter_bounds(int(m.group(1)), _ZH_QUARTER_MAP[m.group(2)])
        return _emit(s_dt, e_dt, 0.95, m)
    m = _ABS_YQ_ISO_RE.search(masked)
    if m:
        s_dt, e_dt = _quarter_bounds(int(m.group(1)), int(m.group(2)))
        return _emit(s_dt, e_dt, 0.95, m)
    m = _ABS_QY_EN_RE.search(masked)
    if m:
        s_dt, e_dt = _quarter_bounds(int(m.group(2)), int(m.group(1)))
        return _emit(s_dt, e_dt, 0.95, m)

    # 4. Explicit year + month
    for pat in (_ABS_YM_ZH_RE, _ABS_YM_ISO_RE):
        m = pat.search(masked)
        if m:
            yr, mo = int(m.group(1)), int(m.group(2))
            if 1 <= mo <= 12:
                s_dt, e_dt = _month_bounds(yr, mo)
                return _emit(s_dt, e_dt, 0.94, m)

    # 5. Relative multi-unit spans ("近7天", "最近两周", "past 30 days")
    m = _ZH_REL_MULTI_RE.search(masked)
    if m:
        n_val = _parse_cn_number(m.group(1))
        unit = m.group(2)
        if n_val is not None:
            if unit in {"天", "日"}:
                start_d = today - dt.timedelta(days=max(0, n_val - 1))
            elif unit in {"周", "星期", "礼拜"}:
                start_d = today - dt.timedelta(days=n_val * 7 - 1)
            elif unit == "月":
                start_d = _shift_months(today, -n_val)
            else:
                start_d = _shift_months(today, -n_val * 12)
            return _emit(_day_start(start_d), _day_end(today), 0.9, m)

    m = _EN_REL_MULTI_RE.search(masked)
    if m:
        n_val = int(m.group(1))
        unit = m.group(2).lower().rstrip("s")
        if 1 <= n_val <= 3650:
            if unit == "day":
                start_d = today - dt.timedelta(days=max(0, n_val - 1))
            elif unit == "week":
                start_d = today - dt.timedelta(days=n_val * 7 - 1)
            elif unit == "month":
                start_d = _shift_months(today, -n_val)
            else:
                start_d = _shift_months(today, -n_val * 12)
            return _emit(_day_start(start_d), _day_end(today), 0.9, m)

    # 6. Relative named periods
    m = _ZH_REL_SINGLE_RE.search(masked)
    if m:
        tok = m.group(1)
        cur_q = (today.month - 1) // 3 + 1
        if tok == "今天":
            return _emit(_day_start(today), _day_end(today), 0.92, m)
        if tok == "昨天":
            d = today - dt.timedelta(days=1)
            return _emit(_day_start(d), _day_end(d), 0.92, m)
        if tok == "前天":
            d = today - dt.timedelta(days=2)
            return _emit(_day_start(d), _day_end(d), 0.92, m)
        if tok in {"本周", "这周"}:
            wk_s = today - dt.timedelta(days=today.weekday())
            return _emit(_day_start(wk_s), _day_end(wk_s + dt.timedelta(days=6)), 0.9, m)
        if tok == "上周":
            wk_s = today - dt.timedelta(days=today.weekday() + 7)
            return _emit(_day_start(wk_s), _day_end(wk_s + dt.timedelta(days=6)), 0.9, m)
        if tok in {"本月", "这个月"}:
            s_dt, e_dt = _month_bounds(today.year, today.month)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok in {"上个月", "上月"}:
            prev = _shift_months(today.replace(day=1), -1)
            s_dt, e_dt = _month_bounds(prev.year, prev.month)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok == "本季度":
            s_dt, e_dt = _quarter_bounds(today.year, cur_q)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok in {"上个季度", "上季度"}:
            qy, qq = (today.year - 1, 4) if cur_q == 1 else (today.year, cur_q - 1)
            s_dt, e_dt = _quarter_bounds(qy, qq)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok == "今年":
            s_dt, e_dt = _year_bounds(today.year)
            return _emit(s_dt, e_dt, 0.88, m)
        if tok == "去年":
            s_dt, e_dt = _year_bounds(today.year - 1)
            return _emit(s_dt, e_dt, 0.88, m)
        if tok == "前年":
            s_dt, e_dt = _year_bounds(today.year - 2)
            return _emit(s_dt, e_dt, 0.88, m)

    m = _EN_REL_SINGLE_RE.search(masked)
    if m:
        tok = re.sub(r"\s+", " ", m.group(1).lower())
        cur_q = (today.month - 1) // 3 + 1
        if tok == "today":
            return _emit(_day_start(today), _day_end(today), 0.92, m)
        if tok == "yesterday":
            d = today - dt.timedelta(days=1)
            return _emit(_day_start(d), _day_end(d), 0.92, m)
        if tok == "this week":
            wk_s = today - dt.timedelta(days=today.weekday())
            return _emit(_day_start(wk_s), _day_end(wk_s + dt.timedelta(days=6)), 0.9, m)
        if tok == "last week":
            wk_s = today - dt.timedelta(days=today.weekday() + 7)
            return _emit(_day_start(wk_s), _day_end(wk_s + dt.timedelta(days=6)), 0.9, m)
        if tok == "this month":
            s_dt, e_dt = _month_bounds(today.year, today.month)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok == "last month":
            prev = _shift_months(today.replace(day=1), -1)
            s_dt, e_dt = _month_bounds(prev.year, prev.month)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok == "this quarter":
            s_dt, e_dt = _quarter_bounds(today.year, cur_q)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok == "last quarter":
            qy, qq = (today.year - 1, 4) if cur_q == 1 else (today.year, cur_q - 1)
            s_dt, e_dt = _quarter_bounds(qy, qq)
            return _emit(s_dt, e_dt, 0.9, m)
        if tok == "this year":
            s_dt, e_dt = _year_bounds(today.year)
            return _emit(s_dt, e_dt, 0.88, m)
        if tok == "last year":
            s_dt, e_dt = _year_bounds(today.year - 1)
            return _emit(s_dt, e_dt, 0.88, m)

    # 7. Explicit year with explicit marker ("2025年", "in 2025")
    for pat in (_ABS_YEAR_ZH_RE, _ABS_YEAR_EN_RE):
        m = pat.search(masked)
        if m:
            s_dt, e_dt = _year_bounds(int(m.group(1)))
            return _emit(s_dt, e_dt, 0.86, m)

    return None


_STRIP_EDGE_CONNECTORS_ZH_RE = re.compile(r"^(?:的|期间|前后|之间|左右)+|(?:的|期间|前后|之间|左右)+$")
_STRIP_EDGE_PREPS_EN_RE = re.compile(r"^(?:from|in|on|during|for|of|since|at)\b\s*|\s*\b(?:from|in|on|during|for|of|since|at)$", re.I)


def strip_query_temporal_span(query: str, span: TemporalSpan | None) -> str:
    """Strip a matched temporal span using exact offsets without truncating CJK words.

    Falls back to the original query when stripping leaves fewer than 2 non-space chars.
    """
    q = (query or "").strip()
    if not q or span is None or not span.matched_text:
        return q
    if 0 <= span.start_idx < span.end_idx <= len(q):
        start_i, end_i = span.start_idx, span.end_idx
    else:
        start_i = q.find(span.matched_text)
        if start_i < 0:
            return q
        end_i = start_i + len(span.matched_text)
    before = q[:start_i].strip(" \t\r\n,.;:!?，。；：！？、/|-")
    after = q[end_i:].strip(" \t\r\n,.;:!?，。；：！？、/|-")
    before = _STRIP_EDGE_PREPS_EN_RE.sub("", before).strip()
    after = _STRIP_EDGE_PREPS_EN_RE.sub("", after).strip()
    after = re.sub(r"^(?:的|期间|前后|之间|左右)+", "", after).strip()
    before = re.sub(r"(?:的|期间|前后|之间|左右)+$", "", before).strip()
    cleaned = f"{before} {after}".strip() if (before and after) else (before or after)
    cleaned = _STRIP_EDGE_CONNECTORS_ZH_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(re.sub(r"\s+", "", cleaned)) < 2:
        return q
    return cleaned
