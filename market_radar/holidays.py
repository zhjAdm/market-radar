"""Built-in and custom market holiday rules for Market Radar.

Zero external dependencies: uses Python standard library ``datetime`` only.
Covers:
- ``us``: NYSE/NASDAQ holidays computed algorithmically for any year.
- ``cn``: Official SSE/SZSE holiday schedules for 2025-2027 (plus fixed-date fallback).
- ``hk``: HKEX holiday schedules for 2025-2027 (plus Easter algorithm & fixed-date fallback).
- ``commodity``: New Year's Day, Good Friday, Christmas Day.
- ``fx``: New Year's Day, Christmas Day.
- User-defined custom holidays (single dates ``YYYY-MM-DD`` or ranges ``YYYY-MM-DD~YYYY-MM-DD``).
"""

from datetime import date, datetime, timedelta
from functools import lru_cache
import re

import httpx

CUSTOM_HOLIDAY_SCOPES = ("all", "cn", "fund", "hk", "us", "commodity", "fx")

CN_HOLIDAY_URLS = (
    "https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
    "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json",
)
HK_HOLIDAY_URL = "https://www.1823.gov.hk/common/ical/tc.json"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm (Meeus/Jones/Butcher) for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th (1-based) occurrence of ``weekday`` (0=Mon..6=Sun) in month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of ``weekday`` (0=Mon..6=Sun) in month."""
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_us(d: date) -> date:
    """NYSE observed date rule: Sat -> Fri, Sun -> Mon."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _expand_range(start_str: str, end_str: str, label: str, out: dict[date, str]):
    cur = date.fromisoformat(start_str)
    end = date.fromisoformat(end_str)
    while cur <= end:
        out[cur] = label
        cur += timedelta(days=1)


# Official A-share (SSE/SZSE) holiday schedules by year.
# Note: Weekend make-up workdays in China are STILL closed on A-share exchanges.
_CN_SCHEDULES: dict[int, list[tuple[str, str, str]]] = {
    2025: [
        ("2025-01-01", "2025-01-01", "元旦"),
        ("2025-01-28", "2025-02-04", "春节"),
        ("2025-04-04", "2025-04-06", "清明节"),
        ("2025-05-01", "2025-05-05", "劳动节"),
        ("2025-05-31", "2025-06-02", "端午节"),
        ("2025-10-01", "2025-10-08", "国庆节/中秋节"),
    ],
    2026: [
        ("2026-01-01", "2026-01-03", "元旦"),
        ("2026-02-15", "2026-02-23", "春节"),
        ("2026-04-04", "2026-04-06", "清明节"),
        ("2026-05-01", "2026-05-05", "劳动节"),
        ("2026-06-19", "2026-06-21", "端午节"),
        ("2026-09-25", "2026-09-27", "中秋节"),
        ("2026-10-01", "2026-10-07", "国庆节"),
    ],
    2027: [
        ("2027-01-01", "2027-01-03", "元旦"),
        ("2027-02-05", "2027-02-11", "春节"),
        ("2027-04-05", "2027-04-05", "清明节"),
        ("2027-05-01", "2027-05-05", "劳动节"),
        ("2027-06-09", "2027-06-09", "端午节"),
        ("2027-09-15", "2027-09-15", "中秋节"),
        ("2027-10-01", "2027-10-07", "国庆节"),
    ],
}

# HKEX holiday schedules (Good Friday & Easter Monday are added algorithmically).
_HK_SCHEDULES: dict[int, list[tuple[str, str, str]]] = {
    2025: [
        ("2025-01-01", "2025-01-01", "元旦"),
        ("2025-01-29", "2025-01-31", "农历新年"),
        ("2025-04-04", "2025-04-04", "清明节"),
        ("2025-05-01", "2025-05-01", "劳动节"),
        ("2025-05-05", "2025-05-05", "佛诞"),
        ("2025-07-01", "2025-07-01", "香港回归纪念日"),
        ("2025-10-01", "2025-10-01", "国庆节"),
        ("2025-10-07", "2025-10-07", "中秋节翌日"),
        ("2025-10-29", "2025-10-29", "重阳节"),
        ("2025-12-25", "2025-12-26", "圣诞节"),
    ],
    2026: [
        ("2026-01-01", "2026-01-01", "元旦"),
        ("2026-02-17", "2026-02-19", "农历新年"),
        ("2026-04-07", "2026-04-07", "清明节翌日补假"),
        ("2026-05-01", "2026-05-01", "劳动节"),
        ("2026-05-25", "2026-05-25", "佛诞翌日"),
        ("2026-06-19", "2026-06-19", "端午节"),
        ("2026-07-01", "2026-07-01", "香港回归纪念日"),
        ("2026-10-01", "2026-10-01", "国庆节"),
        ("2026-10-19", "2026-10-19", "重阳节翌日"),
        ("2026-12-25", "2026-12-25", "圣诞节"),
    ],
    2027: [
        ("2027-01-01", "2027-01-01", "元旦"),
        ("2027-02-08", "2027-02-09", "农历新年"),
        ("2027-04-05", "2027-04-05", "清明节"),
        ("2027-05-13", "2027-05-13", "佛诞"),
        ("2027-06-09", "2027-06-09", "端午节"),
        ("2027-07-01", "2027-07-01", "香港回归纪念日"),
        ("2027-09-16", "2027-09-16", "中秋节翌日"),
        ("2027-10-01", "2027-10-01", "国庆节"),
        ("2027-10-08", "2027-10-08", "重阳节"),
        ("2027-12-27", "2027-12-27", "圣诞节补假"),
    ],
}


@lru_cache(maxsize=64)
def builtin_holidays(market: str, year: int) -> dict[date, str]:
    """Return built-in exchange holidays ``{date: name}`` for a market and year."""
    out: dict[date, str] = {}
    if market in ("cn", "fund"):
        if year in _CN_SCHEDULES:
            for s, e, label in _CN_SCHEDULES[year]:
                _expand_range(s, e, label, out)
        else:
            out[date(year, 1, 1)] = "元旦"
            out[date(year, 5, 1)] = "劳动节"
            for day in (1, 2, 3):
                out[date(year, 10, day)] = "国庆节"
        return out

    if market == "hk":
        easter = _easter_sunday(year)
        out[easter - timedelta(days=2)] = "耶稣受难节"
        out[easter + timedelta(days=1)] = "复活节星期一"
        if year in _HK_SCHEDULES:
            for s, e, label in _HK_SCHEDULES[year]:
                _expand_range(s, e, label, out)
        else:
            out[date(year, 1, 1)] = "元旦"
            out[date(year, 5, 1)] = "劳动节"
            out[date(year, 7, 1)] = "香港回归纪念日"
            out[date(year, 10, 1)] = "国庆节"
            out[date(year, 12, 25)] = "圣诞节"
            out[date(year, 12, 26)] = "圣诞节次日"
        return out

    if market == "us":
        # New Year's Day: NYSE does not close on Dec 31 if Jan 1 is Saturday,
        # but observes Monday Jan 2 if Jan 1 is Sunday.
        nyd = date(year, 1, 1)
        if nyd.weekday() == 6:
            out[date(year, 1, 2)] = "元旦补休"
        elif nyd.weekday() < 5:
            out[nyd] = "元旦"
        out[_nth_weekday(year, 1, 0, 3)] = "马丁·路德·金纪念日"
        out[_nth_weekday(year, 2, 0, 3)] = "总统日"
        out[_easter_sunday(year) - timedelta(days=2)] = "耶稣受难日"
        out[_last_weekday(year, 5, 0)] = "阵亡将士纪念日"
        if year >= 2022:
            out[_observed_us(date(year, 6, 19))] = "六月节"
        out[_observed_us(date(year, 7, 4))] = "独立日"
        out[_nth_weekday(year, 9, 0, 1)] = "劳动节"
        out[_nth_weekday(year, 11, 3, 4)] = "感恩节"
        out[_observed_us(date(year, 12, 25))] = "圣诞节"
        return out

    if market == "commodity":
        nyd = date(year, 1, 1)
        if nyd.weekday() == 6:
            out[date(year, 1, 2)] = "元旦补休"
        elif nyd.weekday() < 5:
            out[nyd] = "元旦"
        out[_easter_sunday(year) - timedelta(days=2)] = "耶稣受难日"
        out[_observed_us(date(year, 12, 25))] = "圣诞节"
        return out

    if market == "fx":
        out[date(year, 1, 1)] = "元旦"
        out[date(year, 12, 25)] = "圣诞节"
        return out

    return out


def normalize_custom_holidays(raw) -> dict[str, list[str]]:
    """Validate and normalize custom holidays config into ``{scope: [entry, ...]}``.

    Each entry is ``YYYY-MM-DD`` or ``YYYY-MM-DD~YYYY-MM-DD`` (optional trailing label
    separated by whitespace, e.g. ``2026-10-08 临时休市``).
    """
    result: dict[str, list[str]] = {"all": [], "cn": [], "hk": [], "us": []}
    if not isinstance(raw, dict):
        return result
    for scope, entries in raw.items():
        scope_key = str(scope).strip().lower()
        if scope_key not in CUSTOM_HOLIDAY_SCOPES:
            continue
        if isinstance(entries, str):
            raw_list = [x.strip() for x in re.split(r"[,，\n;；]+", entries) if x.strip()]
        elif isinstance(entries, list):
            raw_list = [str(x).strip() for x in entries if str(x).strip()]
        else:
            continue
        cleaned: list[str] = []
        for item in raw_list:
            parts = item.split(None, 1)
            date_part = parts[0].replace("..", "~")
            label = parts[1].strip() if len(parts) > 1 else ""
            if "~" in date_part:
                s_str, e_str = date_part.split("~", 1)
                if not (_DATE_RE.match(s_str) and _DATE_RE.match(e_str)):
                    raise ValueError(f"自定义节假日格式无效：{item}（应为 YYYY-MM-DD 或 YYYY-MM-DD~YYYY-MM-DD）")
                s_dt = date.fromisoformat(s_str)
                e_dt = date.fromisoformat(e_str)
                if e_dt < s_dt:
                    raise ValueError(f"自定义节假日结束日期早于开始日期：{item}")
                if (e_dt - s_dt).days > 31:
                    raise ValueError(f"单条节假日区间不能超过 31 天：{item}")
                norm = f"{s_str}~{e_str}" + (f" {label}" if label else "")
            else:
                if not _DATE_RE.match(date_part):
                    raise ValueError(f"自定义节假日格式无效：{item}（应为 YYYY-MM-DD 或 YYYY-MM-DD~YYYY-MM-DD）")
                date.fromisoformat(date_part)  # validate real calendar date
                norm = date_part + (f" {label}" if label else "")
            if norm not in cleaned:
                cleaned.append(norm)
        result[scope_key] = cleaned
    return result


def _match_custom_holiday(d: date, entries: list[str] | None) -> str | None:
    if not entries:
        return None
    for item in entries:
        parts = str(item).strip().split(None, 1)
        if not parts:
            continue
        date_part = parts[0].replace("..", "~")
        label = parts[1].strip() if len(parts) > 1 else "自定义休市"
        try:
            if "~" in date_part:
                s_str, e_str = date_part.split("~", 1)
                if date.fromisoformat(s_str) <= d <= date.fromisoformat(e_str):
                    return label
            elif date.fromisoformat(date_part) == d:
                return label
        except ValueError:
            continue
    return None


def market_trade_date(market: str, now_dt: datetime) -> date:
    """Map Beijing-time ``now_dt`` to the active exchange session's trade date.

    For US stocks, 00:00-05:15 Beijing time belongs to the previous calendar day's
    US trading session. For commodity/FX, 00:00-06:00 belongs to the prior session.
    """
    hhmm = now_dt.hour * 100 + now_dt.minute
    if market == "us" and hhmm <= 515:
        return (now_dt - timedelta(days=1)).date()
    if market in ("commodity", "fx") and hhmm < 600:
        return (now_dt - timedelta(days=1)).date()
    return now_dt.date()


def get_holiday_name(
    market: str,
    d: date,
    custom_holidays: dict | None = None,
    synced_holidays: dict | None = None,
) -> str | None:
    """Return the holiday name if ``d`` is a holiday for ``market``, else ``None``.

    Priority: custom_holidays > synced_holidays (cached online) > builtin_holidays.
    """
    if isinstance(custom_holidays, dict):
        hit = _match_custom_holiday(d, custom_holidays.get("all"))
        if hit:
            return hit
        hit = _match_custom_holiday(d, custom_holidays.get(market))
        if hit:
            return hit
    if isinstance(synced_holidays, dict):
        lookup_market = "cn" if market == "fund" else market
        market_map = synced_holidays.get(market) or synced_holidays.get(lookup_market)
        if isinstance(market_map, dict):
            hit = market_map.get(d.isoformat())
            if hit:
                return str(hit)
    return builtin_holidays(market, d.year).get(d)


def is_trading_day(
    market: str,
    d: date,
    custom_holidays: dict | None = None,
    synced_holidays: dict | None = None,
) -> bool:
    """Return True if ``d`` is a weekday and not a holiday for ``market``."""
    if d.weekday() >= 5:
        return False
    return get_holiday_name(market, d, custom_holidays, synced_holidays) is None


def upcoming_holidays(
    markets: list[str] | tuple[str, ...],
    from_date: date,
    *,
    days: int = 60,
    custom_holidays: dict | None = None,
    synced_holidays: dict | None = None,
) -> list[dict]:
    """List upcoming weekday holidays within ``days`` for UI display."""
    items: list[dict] = []
    for offset in range(max(1, days)):
        d = from_date + timedelta(days=offset)
        if d.weekday() >= 5:
            continue
        for market in markets:
            name = get_holiday_name(market, d, custom_holidays, synced_holidays)
            if name:
                items.append({
                    "date": d.isoformat(),
                    "market": market,
                    "name": name,
                })
    return items[:20]


def parse_cn_holiday_payload(payload: dict) -> dict[str, str]:
    """Parse NateScarlet/holiday-cn JSON payload into ``{YYYY-MM-DD: name}``."""
    out: dict[str, str] = {}
    for item in payload.get("days") or []:
        if not isinstance(item, dict):
            continue
        if not item.get("isOffDay"):
            continue
        d_str = str(item.get("date") or "").strip()
        if not _DATE_RE.match(d_str):
            continue
        try:
            date.fromisoformat(d_str)
        except ValueError:
            continue
        out[d_str] = str(item.get("name") or "法定节假日").strip()
    return out


def parse_hk_1823_payload(
    payload: dict, *, year_min: int | None = None, year_max: int | None = None
) -> dict[str, str]:
    """Parse HK Gov 1823 jCal JSON payload into ``{YYYY-MM-DD: name}``."""
    out: dict[str, str] = {}
    calendars = payload.get("vcalendar") or []
    for cal in calendars:
        if not isinstance(cal, dict):
            continue
        for ev in cal.get("vevent") or []:
            if not isinstance(ev, dict):
                continue
            dtstart = ev.get("dtstart")
            dtend = ev.get("dtend")
            start_raw = str(dtstart[0] if isinstance(dtstart, list) and dtstart else "").strip()
            end_raw = str(dtend[0] if isinstance(dtend, list) and dtend else "").strip()
            if len(start_raw) != 8 or not start_raw.isdigit():
                continue
            try:
                start_d = date(int(start_raw[:4]), int(start_raw[4:6]), int(start_raw[6:8]))
            except ValueError:
                continue
            if len(end_raw) == 8 and end_raw.isdigit():
                try:
                    end_d = date(int(end_raw[:4]), int(end_raw[4:6]), int(end_raw[6:8]))
                except ValueError:
                    end_d = start_d + timedelta(days=1)
            else:
                end_d = start_d + timedelta(days=1)
            if end_d <= start_d:
                end_d = start_d + timedelta(days=1)
            name = str(ev.get("summary") or "香港公众假期").strip()
            cur = start_d
            while cur < end_d and (cur - start_d).days < 15:
                if (year_min is None or cur.year >= year_min) and (
                    year_max is None or cur.year <= year_max
                ):
                    out[cur.isoformat()] = name
                cur += timedelta(days=1)
    return out


async def fetch_cn_holidays_online(
    client: httpx.AsyncClient, years: list[int] | tuple[int, ...]
) -> tuple[dict[str, str], str]:
    """Fetch China official holidays for the given years from holiday-cn mirrors."""
    merged: dict[str, str] = {}
    used_source = ""
    last_error: Exception | None = None
    fetched_any = False

    for year in years:
        year_ok = False
        for tmpl in CN_HOLIDAY_URLS:
            url = tmpl.format(year=year)
            try:
                resp = await client.get(url, timeout=12.0)
                if resp.status_code == 404:
                    # Next year's schedule may not be published yet; skip gracefully.
                    year_ok = True
                    break
                resp.raise_for_status()
                merged.update(parse_cn_holiday_payload(resp.json()))
                used_source = "holiday-cn"
                fetched_any = True
                year_ok = True
                break
            except Exception as exc:
                last_error = exc
        if not year_ok and not fetched_any and last_error is not None:
            raise last_error

    if not fetched_any and last_error is not None:
        raise last_error
    return merged, used_source or "holiday-cn"


async def fetch_hk_holidays_online(
    client: httpx.AsyncClient, year_min: int, year_max: int
) -> tuple[dict[str, str], str]:
    """Fetch Hong Kong public holidays from HK Gov 1823 official open data."""
    resp = await client.get(HK_HOLIDAY_URL, timeout=12.0)
    resp.raise_for_status()
    parsed = parse_hk_1823_payload(resp.json(), year_min=year_min, year_max=year_max)
    if not parsed:
        raise ValueError("香港节假日数据源返回为空")
    return parsed, "hk-1823"


async def fetch_online_holidays(
    client: httpx.AsyncClient, current_year: int
) -> dict[str, dict]:
    """Fetch online holidays for CN and HK, returning per-market result dicts."""
    years = [current_year, current_year + 1]
    results: dict[str, dict] = {}

    try:
        cn_entries, cn_source = await fetch_cn_holidays_online(client, years)
        results["cn"] = {
            "ok": True,
            "entries": cn_entries,
            "source": cn_source,
            "year_min": years[0],
            "year_max": years[-1],
            "error": "",
        }
    except Exception as exc:
        results["cn"] = {
            "ok": False,
            "entries": {},
            "source": "",
            "year_min": years[0],
            "year_max": years[-1],
            "error": f"{type(exc).__name__}: {exc}",
        }

    try:
        hk_entries, hk_source = await fetch_hk_holidays_online(
            client, years[0], years[-1]
        )
        results["hk"] = {
            "ok": True,
            "entries": hk_entries,
            "source": hk_source,
            "year_min": years[0],
            "year_max": years[-1],
            "error": "",
        }
    except Exception as exc:
        results["hk"] = {
            "ok": False,
            "entries": {},
            "source": "",
            "year_min": years[0],
            "year_max": years[-1],
            "error": f"{type(exc).__name__}: {exc}",
        }

    return results
