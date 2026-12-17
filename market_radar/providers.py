"""Lightweight HTTP market data providers (EastMoney + Yahoo Finance).

Two kinds of data are fetched:
- ``fetch_quote``: a cheap real-time snapshot (price, change %, PE/PB for A-shares).
- ``fetch_bars``: daily OHLCV history used by indicators, strategies, and backtests.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
import time

import httpx

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
EM_HEADERS = {"User-Agent": USER_AGENT, "Referer": "https://quote.eastmoney.com/"}
CN_TZ = timezone(timedelta(hours=8))

MARKETS = {
    "cn": "A股 / 场内ETF",
    "fund": "场外基金 (公募)",
    "hk": "港股",
    "us": "美股 / 美股ETF",
    "commodity": "黄金 / 大宗商品",
    "fx": "外汇汇率",
}

PRESETS = [
    {"symbol": "510300", "market": "cn", "name": "沪深300ETF", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "512890", "market": "cn", "name": "红利低波ETF", "val_low_pct": 25, "val_high_pct": 85},
    {"symbol": "513100", "market": "cn", "name": "纳指ETF", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "518880", "market": "cn", "name": "黄金ETF", "change_pct_below": -1.5, "change_pct_above": 1.5},
    {"symbol": "110011", "market": "fund", "name": "易方达优质精选", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "005827", "market": "fund", "name": "易方达蓝筹精选", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "000216", "market": "fund", "name": "华安黄金联接C", "change_pct_below": -1.5, "change_pct_above": 1.5},
    {"symbol": "050025", "market": "fund", "name": "博时标普500联接A", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "QQQ", "market": "us", "name": "纳斯达克100 (QQQ)", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "SPY", "market": "us", "name": "标普500 (SPY)", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "3033.HK", "market": "hk", "name": "恒生科技ETF", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "GC=F", "market": "commodity", "name": "COMEX 国际黄金", "change_pct_below": -1.5, "change_pct_above": 1.5},
    {"symbol": "CNH=X", "market": "fx", "name": "美元/离岸人民币", "price_below": 7.10, "price_above": 7.35},
]


@dataclass
class Quote:
    symbol: str
    market: str
    name: str
    price: float
    change_pct: float
    currency: str = ""
    pe: float | None = None
    pb: float | None = None
    percentile: float | None = None  # 0..100, filled from cached daily history by the engine
    date: str | None = None  # exchange-local trade date "YYYY-MM-DD"
    day_open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    prev_close: float | None = None
    vwap: float | None = None  # intraday volume-weighted average price (分时均价)
    source: str = ""
    estimated: bool = False
    quote_time: str = ""


@dataclass
class Bar:
    date: str  # "YYYY-MM-DD"
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def compute_percentile(current: float, history: list[float]) -> float | None:
    valid = [v for v in history if isinstance(v, (int, float)) and v > 0]
    if len(valid) < 10 or current <= 0:
        return None
    below = sum(1 for v in valid if v <= current)
    return round(below / len(valid) * 100.0, 1)


def to_eastmoney_secid(symbol: str) -> str:
    raw = symbol.strip().upper()
    if re.fullmatch(r"[01]\.[A-Z0-9]+", raw):
        return raw
    if raw.startswith("SH"):
        return f"1.{raw[2:].lstrip('.')}"
    if raw.startswith("SZ"):
        return f"0.{raw[2:].lstrip('.')}"
    code = raw.split(".")[0]
    if code.startswith(("5", "6", "9")):
        return f"1.{code}"
    return f"0.{code}"


def to_yahoo_symbol(symbol: str, market: str) -> str:
    raw = symbol.strip().upper()
    if market == "hk" and raw.isdigit():
        return f"{raw.zfill(4)}.HK"
    return raw


def _yahoo_range(days: int) -> str:
    if days <= 5:
        return "5d"
    if days <= 30:
        return "1mo"
    if days <= 90:
        return "3mo"
    if days <= 180:
        return "6mo"
    if days <= 365:
        return "1y"
    if days <= 730:
        return "2y"
    if days <= 1830:
        return "5y"
    return "10y"


# --- A-share / exchange ETF (EastMoney) ---


async def fetch_cn_quote(client: httpx.AsyncClient, symbol: str) -> Quote:
    secid = to_eastmoney_secid(symbol)
    resp = await client.get(
        "https://push2.eastmoney.com/api/qt/stock/get",
        params={"secid": secid, "fields": "f43,f44,f45,f46,f47,f48,f57,f58,f59,f60,f71,f86,f162,f167,f170"},
        headers=EM_HEADERS,
    )
    resp.raise_for_status()
    data = (resp.json() or {}).get("data")
    if not isinstance(data, dict) or data.get("f43") in (None, "-"):
        raise ValueError(f"未找到 A 股/ETF 标的: {symbol}")

    decimals = int(data.get("f59") or 2)
    scale = 10**decimals
    price = float(data["f43"]) / scale

    def _px(key: str) -> float | None:
        raw = data.get(key)
        if raw in (None, "-"):
            return None
        try:
            v = float(raw) / scale
            return round(v, decimals) if v > 0 else None
        except (TypeError, ValueError):
            return None

    day_high = _px("f44")
    day_low = _px("f45")
    day_open = _px("f46")
    prev_close = _px("f60")
    vwap = _px("f71")
    if vwap is None:
        try:
            vol_lots = float(data.get("f47") or 0)
            amt = float(data.get("f48") or 0)
            if vol_lots > 0 and amt > 0:
                vwap = round(amt / (vol_lots * 100.0), decimals)
        except (TypeError, ValueError):
            pass

    change_raw = data.get("f170")
    if change_raw not in (None, "-"):
        change_pct = round(float(change_raw) / 100.0, 2)
    else:
        change_pct = round((price - prev_close) / prev_close * 100.0, 2) if prev_close and prev_close > 0 else 0.0

    def _ratio(key: str) -> float | None:
        raw = data.get(key)
        if raw in (None, "-"):
            return None
        val = float(raw) / 100.0
        return round(val, 2) if val > 0 else None

    trade_date = None
    ts = data.get("f86")
    if isinstance(ts, (int, float)) and ts > 0:
        trade_date = datetime.fromtimestamp(ts, CN_TZ).date().isoformat()

    return Quote(
        source="东方财富", quote_time=datetime.fromtimestamp(ts, CN_TZ).isoformat() if trade_date else "",
        symbol=symbol,
        market="cn",
        name=str(data.get("f58") or symbol),
        price=round(price, decimals),
        change_pct=change_pct,
        currency="CNY",
        pe=_ratio("f162"),
        pb=_ratio("f167"),
        date=trade_date,
        day_open=day_open,
        day_high=day_high,
        day_low=day_low,
        prev_close=prev_close,
        vwap=vwap,
    )


async def fetch_cn_bars(client: httpx.AsyncClient, symbol: str, days: int = 1300) -> list[Bar]:
    resp = await client.get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={
            "secid": to_eastmoney_secid(symbol),
            "fields1": "f1",
            "fields2": "f51,f52,f53,f54,f55,f56",  # date, open, close, high, low, volume
            "klt": "101",  # daily
            "fqt": "1",  # forward-adjusted
            "lmt": str(max(1, int(days))),
            "end": "20500101",
        },
        headers=EM_HEADERS,
    )
    resp.raise_for_status()
    klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
    bars: list[Bar] = []
    for row in klines:
        parts = str(row).split(",")
        if len(parts) < 5:
            continue
        try:
            bars.append(
                Bar(
                    date=parts[0],
                    open=float(parts[1]),
                    close=float(parts[2]),
                    high=float(parts[3]),
                    low=float(parts[4]),
                    volume=float(parts[5]) if len(parts) > 5 and parts[5] not in ("", "-") else 0.0,
                )
            )
        except ValueError:
            continue
    return bars


# --- HK / US / commodities / FX (Yahoo Finance) ---


async def _yahoo_chart(client: httpx.AsyncClient, symbol: str, market: str, rng: str) -> dict:
    ysym = to_yahoo_symbol(symbol, market)
    resp = await client.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}",
        params={"range": rng, "interval": "1d"},
        headers={"User-Agent": USER_AGENT},
    )
    resp.raise_for_status()
    results = ((resp.json() or {}).get("chart") or {}).get("result") or []
    if not results:
        raise ValueError(f"未找到海外标的: {symbol}")
    return results[0]


def _yahoo_bars(item: dict) -> list[Bar]:
    meta = item.get("meta") or {}
    offset = int(meta.get("gmtoffset") or 0)
    stamps = item.get("timestamp") or []
    q = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    opens, highs, lows, closes, vols = (q.get(k) or [] for k in ("open", "high", "low", "close", "volume"))
    by_date: dict[str, Bar] = {}
    for i, ts in enumerate(stamps):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        o = opens[i] if i < len(opens) and opens[i] is not None else c
        h = highs[i] if i < len(highs) and highs[i] is not None else max(o, c)
        lo = lows[i] if i < len(lows) and lows[i] is not None else min(o, c)
        v = vols[i] if i < len(vols) and vols[i] is not None else 0.0
        d = datetime.fromtimestamp(ts + offset, timezone.utc).date().isoformat()
        by_date[d] = Bar(d, float(o), float(h), float(lo), float(c), float(v))
    return [by_date[d] for d in sorted(by_date)]


async def fetch_yahoo_quote(client: httpx.AsyncClient, symbol: str, market: str) -> Quote:
    item = await _yahoo_chart(client, symbol, market, "5d")
    meta = item.get("meta") or {}
    price = meta.get("regularMarketPrice")
    if price is None:
        raise ValueError(f"标的缺少有效价格: {symbol}")
    price = float(price)
    bars = _yahoo_bars(item)
    offset = int(meta.get("gmtoffset") or 0)
    trade_date = None
    if meta.get("regularMarketTime"):
        trade_date = datetime.fromtimestamp(int(meta["regularMarketTime"]) + offset, timezone.utc).date().isoformat()

    prev = meta.get("regularMarketPreviousClose") or meta.get("previousClose")
    if not prev and bars:
        earlier = [b for b in bars if trade_date is None or b.date < trade_date]
        prev = earlier[-1].close if earlier else meta.get("chartPreviousClose")
    change_pct = round((price - float(prev)) / float(prev) * 100.0, 2) if prev and float(prev) > 0 else 0.0

    def _y_pos(val) -> float | None:
        try:
            f = float(val)
            return round(f, 4 if market == "fx" else 3) if f > 0 else None
        except (TypeError, ValueError):
            return None

    y_high = _y_pos(meta.get("regularMarketDayHigh"))
    y_low = _y_pos(meta.get("regularMarketDayLow"))
    y_open = _y_pos(meta.get("regularMarketOpen"))
    y_prev = _y_pos(prev)
    y_vwap = round((y_high + y_low + price) / 3.0, 3) if (y_high and y_low) else None

    return Quote(
        source="Yahoo", quote_time=datetime.fromtimestamp(int(meta["regularMarketTime"]), timezone.utc).isoformat() if trade_date else "",
        symbol=symbol,
        market=market,
        name=str(meta.get("shortName") or meta.get("longName") or symbol),
        price=round(price, 4 if market == "fx" else 3),
        change_pct=change_pct,
        currency=str(meta.get("currency") or ""),
        date=trade_date,
        day_open=y_open,
        day_high=y_high,
        day_low=y_low,
        prev_close=y_prev,
        vwap=y_vwap,
    )


async def fetch_yahoo_bars(client: httpx.AsyncClient, symbol: str, market: str, days: int = 1300) -> list[Bar]:
    # Trading days -> calendar days (~1.45x) for range selection.
    item = await _yahoo_chart(client, symbol, market, _yahoo_range(int(days * 1.45)))
    return _yahoo_bars(item)


# --- Fallback provider: Tencent Finance (CN / HK / US) ---


def to_tencent_symbol(symbol: str, market: str) -> str:
    raw = symbol.strip().upper()
    if market == "cn":
        secid = to_eastmoney_secid(raw)
        mkt, code = secid.split(".", 1)
        return ("sh" if mkt == "1" else "sz") + code
    if market == "hk":
        code = raw.removesuffix(".HK")
        return f"hk{code.zfill(5)}" if code.isdigit() else f"hk{code}"
    if market == "us":
        return f"us{raw}"
    raise ValueError(f"腾讯行情暂不支持市场: {market}")


def _parse_tencent_date(raw: str) -> str | None:
    s = raw.strip()
    m = re.match(r"(\d{4})[-/]?(\d{2})[-/]?(\d{2})", s)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


async def _tencent_quote_parts(client: httpx.AsyncClient, tsym: str) -> list[str]:
    resp = await client.get(f"https://qt.gtimg.cn/q={tsym}", headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    text = resp.content.decode("gbk", errors="replace")
    m = re.search(r'"([^"]+)"', text)
    if not m:
        raise ValueError(f"腾讯行情未找到标的: {tsym}")
    parts = m.group(1).split("~")
    if len(parts) < 33 or not parts[3]:
        raise ValueError(f"腾讯行情缺少有效价格: {tsym}")
    return parts


async def fetch_tencent_quote(client: httpx.AsyncClient, symbol: str, market: str) -> Quote:
    tsym = to_tencent_symbol(symbol, market)
    parts = await _tencent_quote_parts(client, tsym)
    price = float(parts[3])
    if price <= 0:
        raise ValueError(f"标的缺少有效价格: {symbol}")
    try:
        change_pct = round(float(parts[32]), 2)
    except ValueError:
        prev = float(parts[4]) if parts[4] else 0.0
        change_pct = round((price - prev) / prev * 100.0, 2) if prev > 0 else 0.0

    pe = pb = None
    if market == "cn":
        if len(parts) > 39 and parts[39]:
            try:
                v = float(parts[39])
                if v > 0:
                    pe = round(v, 2)
            except ValueError:
                pass
        if len(parts) > 46 and parts[46]:
            try:
                v = float(parts[46])
                if v > 0:
                    pb = round(v, 2)
            except ValueError:
                pass

    def _t_pos(idx: int) -> float | None:
        if len(parts) <= idx or not parts[idx]:
            return None
        try:
            v = float(parts[idx])
            return round(v, 3) if v > 0 else None
        except ValueError:
            return None

    t_prev = _t_pos(4)
    t_open = _t_pos(5)
    t_high = _t_pos(33)
    t_low = _t_pos(34)
    t_vwap = _t_pos(51) if market == "cn" else None
    if t_vwap is None and market == "cn":
        vol_lots = _t_pos(36)
        amt_wan = _t_pos(37)
        if vol_lots and amt_wan:
            t_vwap = round((amt_wan * 10000.0) / (vol_lots * 100.0), 3)
    if t_vwap is None and t_high and t_low:
        t_vwap = round((t_high + t_low + price) / 3.0, 3)

    currency = {"cn": "CNY", "hk": "HKD", "us": "USD"}.get(market, "")
    return Quote(
        source="腾讯", quote_time=parts[30] if len(parts) > 30 else "",
        symbol=symbol,
        market=market,
        name=parts[1] or symbol,
        price=round(price, 3),
        change_pct=change_pct,
        currency=currency,
        pe=pe,
        pb=pb,
        date=_parse_tencent_date(parts[30]) if len(parts) > 30 else None,
        day_open=t_open,
        day_high=t_high,
        day_low=t_low,
        prev_close=t_prev,
        vwap=t_vwap,
    )


async def fetch_tencent_bars(client: httpx.AsyncClient, symbol: str, market: str, days: int = 1300) -> list[Bar]:
    tsym = to_tencent_symbol(symbol, market)
    kline_sym = tsym
    if market == "us" and "." not in symbol:
        parts = await _tencent_quote_parts(client, tsym)
        if len(parts) > 2 and parts[2]:
            kline_sym = f"us{parts[2]}"

    by_date: dict[str, Bar] = {}
    end_date = ""
    remaining = max(1, int(days))
    for _ in range(3):
        if remaining <= 0:
            break
        chunk = min(remaining, 640)
        resp = await client.get(
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            params={"param": f"{kline_sym},day,,{end_date},{chunk},qfq"},
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        node = ((resp.json() or {}).get("data") or {}).get(kline_sym) or {}
        rows = node.get("qfqday") or node.get("day") or []
        if not rows:
            break
        added = 0
        for row in rows:
            if len(row) < 5:
                continue
            try:
                d = str(row[0])
                if d not in by_date:
                    added += 1
                by_date[d] = Bar(
                    date=d,
                    open=float(row[1]),
                    close=float(row[2]),
                    high=float(row[3]),
                    low=float(row[4]),
                    volume=float(row[5]) if len(row) > 5 and row[5] not in ("", "-") else 0.0,
                )
            except ValueError:
                continue
        if added == 0 or len(rows) < chunk:
            break
        remaining -= added
        first_dt = datetime.strptime(str(rows[0][0]), "%Y-%m-%d").date() - timedelta(days=1)
        end_date = first_dt.isoformat()

    return [by_date[d] for d in sorted(by_date)]


async def fetch_intraday_series(client: httpx.AsyncClient, symbol: str, market: str) -> dict:
    """Fetch today's 1-minute intraday series (price + running VWAP) via Tencent Finance for CN/HK/US."""
    mkt = str(market or "cn").lower()
    if mkt not in ("cn", "hk", "us"):
        return {"mode": "intraday", "date": None, "prev_close": None, "points": []}
    tsym = to_tencent_symbol(symbol, mkt)
    q_sym = tsym
    if mkt == "us" and "." not in symbol:
        parts = await _tencent_quote_parts(client, tsym)
        if len(parts) > 2 and parts[2]:
            q_sym = f"us{parts[2]}"

    resp = await client.get(
        "https://web.ifzq.gtimg.cn/appstock/app/minute/query",
        params={"code": q_sym},
        headers={"User-Agent": USER_AGENT},
    )
    resp.raise_for_status()
    node = ((resp.json() or {}).get("data") or {}).get(q_sym) or {}
    data_obj = node.get("data") or {}
    raw_lines = data_obj.get("data") or []
    trade_date = _parse_tencent_date(str(data_obj.get("date") or ""))

    prev_close = None
    qt_arr = (node.get("qt") or {}).get(q_sym)
    if isinstance(qt_arr, list) and len(qt_arr) > 4:
        try:
            v = float(qt_arr[4])
            if v > 0:
                prev_close = round(v, 3)
        except (TypeError, ValueError):
            pass

    points: list[dict] = []
    sum_px = 0.0
    for line in raw_lines:
        parts = str(line).strip().split()
        if len(parts) < 2:
            continue
        hhmm = parts[0]
        t_str = f"{hhmm[:2]}:{hhmm[2:4]}" if len(hhmm) >= 4 else hhmm
        try:
            px = float(parts[1])
            if px <= 0:
                continue
        except ValueError:
            continue
        sum_px += px
        vwap_val = None
        if mkt == "cn" and len(parts) >= 4:
            try:
                cum_vol = float(parts[2])
                cum_amt = float(parts[3])
                if cum_vol > 0 and cum_amt > 0:
                    vwap_val = round(cum_amt / (cum_vol * 100.0), 3)
            except ValueError:
                pass
        if vwap_val is None:
            vwap_val = round(sum_px / (len(points) + 1), 3)
        points.append({"t": t_str, "p": round(px, 3), "v": vwap_val})

    return {
        "mode": "intraday",
        "date": trade_date,
        "prev_close": prev_close,
        "points": points,
    }


# --- Off-exchange public funds (Tiantian / EastMoney) ---

FUND_HEADERS = {"User-Agent": USER_AGENT, "Referer": "https://fundf10.eastmoney.com/"}
FUND_FAST_TIMEOUT = httpx.Timeout(5.0, read=8.0)


class EastMoneyBreaker:
    """Short-circuits EastMoney/Tiantian requests after consecutive network timeouts."""

    def __init__(self, threshold: int = 2, cooldown_seconds: int = 1800):
        self.threshold = max(1, int(threshold))
        self.cooldown_seconds = max(30, int(cooldown_seconds))
        self._failures = 0
        self._open_until = 0.0

    def is_open(self) -> bool:
        if self._open_until <= 0.0:
            return False
        if time.monotonic() >= self._open_until:
            self._open_until = 0.0
            self._failures = 0
            return False
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._open_until = 0.0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold:
            self._open_until = time.monotonic() + self.cooldown_seconds

    def reset(self) -> None:
        self._failures = 0
        self._open_until = 0.0


EASTMONEY_BREAKER = EastMoneyBreaker()
_CN_DATA_SOURCE = "auto"  # "auto" | "tencent" | "eastmoney"
_EM_PROXY_CLIENT: httpx.AsyncClient | None = None


def configure_cn_provider(
    *,
    source: str = "auto",
    proxy_url: str = "",
) -> httpx.AsyncClient | None:
    """Configure CN data source priority and optional scoped proxy for EastMoney/Tiantian only."""
    global _CN_DATA_SOURCE, _EM_PROXY_CLIENT
    src = (source or "auto").strip().lower()
    _CN_DATA_SOURCE = src if src in ("auto", "tencent", "eastmoney") else "auto"
    EASTMONEY_BREAKER.reset()
    proxy = (proxy_url or "").strip()
    if proxy:
        _EM_PROXY_CLIENT = httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=25.0),
            limits=httpx.Limits(max_connections=60, max_keepalive_connections=15, keepalive_expiry=20.0),
        )
    else:
        _EM_PROXY_CLIENT = None
    return _EM_PROXY_CLIENT


def _skip_eastmoney() -> bool:
    if _CN_DATA_SOURCE == "tencent":
        return True
    if _CN_DATA_SOURCE == "eastmoney":
        return False
    return EASTMONEY_BREAKER.is_open()


def _em_client(default_client: httpx.AsyncClient) -> httpx.AsyncClient:
    return _EM_PROXY_CLIENT if _EM_PROXY_CLIENT is not None else default_client


async def fetch_tencent_fund_quote(client: httpx.AsyncClient, code: str) -> Quote:
    """Fallback public fund quote via Tencent Finance (``qt.gtimg.cn/q=jj{code}``).

    Works reliably on overseas/cloud servers when EastMoney endpoints time out.
    """
    resp = await client.get(
        f"https://qt.gtimg.cn/q=jj{code}",
        headers={"User-Agent": USER_AGENT},
        timeout=FUND_FAST_TIMEOUT,
    )
    resp.raise_for_status()
    text = resp.content.decode("gbk", errors="replace")
    m = re.search(r'"([^"]*)"', text)
    if not m or not m.group(1):
        raise ValueError(f"腾讯接口未找到场外基金: {code}")
    parts = m.group(1).split("~")
    if len(parts) < 9:
        raise ValueError(f"腾讯基金数据格式异常: {code}")
    name = (parts[1] or code).strip()
    # Prefer official unit NAV (parts[5]); use intraday estimate (parts[2]) only if > 0
    est_price = float(parts[2]) if parts[2] not in ("", "-") else 0.0
    nav_price = float(parts[5]) if parts[5] not in ("", "-") else 0.0
    if est_price > 0:
        price = est_price
        chg = float(parts[3]) if parts[3] not in ("", "-") else 0.0
    elif nav_price > 0:
        price = nav_price
        chg = float(parts[7]) if parts[7] not in ("", "-") else 0.0
    else:
        raise ValueError(f"腾讯基金缺少有效净值: {code}")
    nav_date = str(parts[8] or "").strip()[:10] or None
    return Quote(
        source="腾讯基金", estimated=est_price > 0,
        symbol=code,
        market="fund",
        name=name,
        price=round(price, 4),
        change_pct=round(chg, 2),
        currency="CNY",
        date=nav_date,
    )


def to_fund_code(symbol: str) -> str:
    raw = symbol.strip().upper()
    if raw.startswith("OF"):
        raw = raw[2:]
    code = raw.split(".")[0]
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError(f"场外基金代码应为 6 位数字: {symbol}")
    return code


def _parse_jsonp_object(text: str) -> dict:
    s = (text or "").strip()
    lbrace = s.find("{")
    rbrace = s.rfind("}")
    if lbrace == -1 or rbrace == -1 or rbrace <= lbrace:
        return {}
    try:
        obj = json.loads(s[lbrace:rbrace + 1])
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


async def fetch_fund_quote(client: httpx.AsyncClient, symbol: str) -> Quote:
    """Fetch live intraday estimate (or latest official NAV fallback) for a Chinese public fund."""
    code = to_fund_code(symbol)

    if not _skip_eastmoney():
        em = _em_client(client)
        # 1. Try Tiantian intraday estimate endpoint (fast, includes gszzl & gsz).
        try:
            resp = await em.get(
                f"https://fundgz.1234567.com.cn/js/{code}.js",
                headers=FUND_HEADERS,
                timeout=FUND_FAST_TIMEOUT,
            )
            if resp.status_code == 200:
                data = _parse_jsonp_object(resp.text)
                gsz = data.get("gsz")
                dwjz = data.get("dwjz")
                price_raw = gsz if gsz not in (None, "", "-") else dwjz
                if price_raw not in (None, "", "-"):
                    EASTMONEY_BREAKER.record_success()
                    price = float(price_raw)
                    chg_raw = data.get("gszzl")
                    change_pct = float(chg_raw) if chg_raw not in (None, "", "-") else 0.0
                    gztime = str(data.get("gztime") or "").strip()
                    jzrq = str(data.get("jzrq") or "").strip()
                    trade_date = gztime[:10] if len(gztime) >= 10 else (jzrq[:10] if len(jzrq) >= 10 else None)
                    return Quote(
                        source="天天基金", estimated=price_raw == gsz, quote_time=gztime if price_raw == gsz else "",
                        symbol=code,
                        market="fund",
                        name=str(data.get("name") or code).strip(),
                        price=round(price, 4),
                        change_pct=round(change_pct, 2),
                        currency="CNY",
                        date=trade_date if price_raw == gsz else jzrq[:10] or None,
                    )
        except (httpx.TimeoutException, httpx.ConnectError):
            EASTMONEY_BREAKER.record_failure()
        except (httpx.HTTPError, ValueError):
            pass

        # 2. Fallback: EastMoney official historical NAV list (QDII / bond funds).
        if not _skip_eastmoney():
            try:
                resp = await em.get(
                    "https://api.fund.eastmoney.com/f10/lsjz",
                    params={"fundCode": code, "pageIndex": 1, "pageSize": 2},
                    headers=FUND_HEADERS,
                    timeout=FUND_FAST_TIMEOUT,
                )
                resp.raise_for_status()
                payload = resp.json() or {}
                rows = ((payload.get("Data") or {}).get("LSJZList")) or []
                if rows and rows[0].get("DWJZ"):
                    EASTMONEY_BREAKER.record_success()
                    latest = rows[0]
                    price = float(latest["DWJZ"])
                    chg_str = latest.get("JZZZL")
                    if chg_str not in (None, "", "-"):
                        change_pct = float(chg_str)
                    elif len(rows) >= 2 and rows[1].get("DWJZ"):
                        prev = float(rows[1]["DWJZ"])
                        change_pct = (price - prev) / prev * 100.0 if prev > 0 else 0.0
                    else:
                        change_pct = 0.0
                    fund_name = code
                    try:
                        pz = await em.get(
                            f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
                            headers=FUND_HEADERS,
                            timeout=httpx.Timeout(4.0, read=6.0),
                        )
                        if pz.status_code == 200:
                            m = re.search(r'var\s+fS_name\s*=\s*"([^"]+)"', pz.text)
                            if m and m.group(1).strip():
                                fund_name = m.group(1).strip()
                    except httpx.HTTPError:
                        pass
                    return Quote(
                        source="东方财富净值",
                        symbol=code,
                        market="fund",
                        name=fund_name,
                        price=round(price, 4),
                        change_pct=round(change_pct, 2),
                        currency="CNY",
                        date=str(latest.get("FSRQ") or "")[:10] or None,
                    )
            except (httpx.TimeoutException, httpx.ConnectError):
                EASTMONEY_BREAKER.record_failure()
            except (httpx.HTTPError, ValueError):
                pass

    # 3. Final fallback (or direct route when breaker is open / CN_DATA_SOURCE=tencent): Tencent Finance.
    return await fetch_tencent_fund_quote(client, code)


def _extract_js_array(text: str, var_name: str) -> list:
    m = re.search(rf"var\s+{re.escape(var_name)}\s*=\s*(\[.*?\])\s*;", text, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(1))
        return arr if isinstance(arr, list) else []
    except ValueError:
        return []


async def fetch_fund_bars(client: httpx.AsyncClient, symbol: str, days: int = 1300) -> list[Bar]:
    """Fetch official daily NAV history for a Chinese public fund.

    Prefers forward-adjusted cumulative NAV (``Data_ACWorthTrend`` scaled to match
    the latest unit NAV) so dividends and splits do not create artificial drops
    in percentiles, moving averages, or drawdown calculations.
    """
    code = to_fund_code(symbol)
    bars: list[Bar] = []

    # 1. Primary: pingzhongdata JS contains full NAV history in a single request.
    try:
        resp = await client.get(
            f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
            headers=FUND_HEADERS,
        )
        if resp.status_code == 200:
            unit_trend = _extract_js_array(resp.text, "Data_netWorthTrend")
            ac_trend = _extract_js_array(resp.text, "Data_ACWorthTrend")

            # Compute forward-adjustment scale factor from latest valid unit / AC NAV.
            latest_unit = None
            for row in reversed(unit_trend):
                if isinstance(row, dict) and row.get("y") not in (None, ""):
                    try:
                        v = float(row["y"])
                        if v > 0:
                            latest_unit = v
                            break
                    except (TypeError, ValueError):
                        pass

            if ac_trend and latest_unit is not None:
                latest_ac = None
                for row in reversed(ac_trend):
                    if isinstance(row, list) and len(row) >= 2 and row[1] not in (None, ""):
                        try:
                            v = float(row[1])
                            if v > 0:
                                latest_ac = v
                                break
                        except (TypeError, ValueError):
                            pass
                if latest_ac and latest_ac > 0:
                    scale = latest_unit / latest_ac
                    for row in ac_trend[-max(1, int(days)):]:
                        if not isinstance(row, list) or len(row) < 2:
                            continue
                        x, y = row[0], row[1]
                        if x is None or y is None:
                            continue
                        try:
                            nav = round(float(y) * scale, 4)
                            if nav <= 0:
                                continue
                            d = datetime.fromtimestamp(float(x) / 1000.0, CN_TZ).date().isoformat()
                            bars.append(Bar(date=d, open=nav, high=nav, low=nav, close=nav, volume=0.0))
                        except (TypeError, ValueError, OSError):
                            continue
                    if bars:
                        return bars

            if unit_trend:
                for row in unit_trend[-max(1, int(days)):]:
                    if not isinstance(row, dict):
                        continue
                    x = row.get("x")
                    y = row.get("y")
                    if x is None or y is None:
                        continue
                    try:
                        nav = float(y)
                        if nav <= 0:
                            continue
                        d = datetime.fromtimestamp(float(x) / 1000.0, CN_TZ).date().isoformat()
                        bars.append(Bar(date=d, open=nav, high=nav, low=nav, close=nav, volume=0.0))
                    except (TypeError, ValueError, OSError):
                        continue
                if bars:
                    return bars
    except httpx.HTTPError:
        pass

    # 2. Fallback: paginated lsjz API (up to 200 recent trading days).
    resp = await client.get(
        "https://api.fund.eastmoney.com/f10/lsjz",
        params={"fundCode": code, "pageIndex": 1, "pageSize": min(200, max(20, int(days)))},
        headers=FUND_HEADERS,
    )
    resp.raise_for_status()
    rows = (((resp.json() or {}).get("Data") or {}).get("LSJZList")) or []
    by_date: dict[str, Bar] = {}
    for row in rows:
        d = str(row.get("FSRQ") or "")[:10]
        nav_str = row.get("DWJZ")
        if not d or not nav_str:
            continue
        try:
            nav = float(nav_str)
            if nav > 0:
                by_date[d] = Bar(date=d, open=nav, high=nav, low=nav, close=nav, volume=0.0)
        except ValueError:
            continue
    return [by_date[d] for d in sorted(by_date)]


# --- Dispatchers ---


async def fetch_quote(client: httpx.AsyncClient, symbol: str, market: str) -> Quote:
    if market == "fund":
        return await fetch_fund_quote(client, symbol)
    if market == "cn":
        if _skip_eastmoney():
            return await fetch_tencent_quote(client, symbol, market)
        try:
            q = await fetch_cn_quote(_em_client(client), symbol)
            EASTMONEY_BREAKER.record_success()
            return q
        except (httpx.TimeoutException, httpx.ConnectError):
            EASTMONEY_BREAKER.record_failure()
            return await fetch_tencent_quote(client, symbol, market)
        except httpx.HTTPError:
            return await fetch_tencent_quote(client, symbol, market)
    try:
        return await fetch_yahoo_quote(client, symbol, market)
    except httpx.HTTPError:
        if market in ("hk", "us"):
            return await fetch_tencent_quote(client, symbol, market)
        raise


async def fetch_bars(client: httpx.AsyncClient, symbol: str, market: str, days: int = 1300) -> list[Bar]:
    if market == "fund":
        if _skip_eastmoney():
            return []
        try:
            bars = await fetch_fund_bars(_em_client(client), symbol, days)
            if bars:
                EASTMONEY_BREAKER.record_success()
            return bars
        except (httpx.TimeoutException, httpx.ConnectError):
            EASTMONEY_BREAKER.record_failure()
            return []
    if market == "cn":
        if _skip_eastmoney():
            return await fetch_tencent_bars(client, symbol, market, days)
        try:
            bars = await fetch_cn_bars(_em_client(client), symbol, days)
            EASTMONEY_BREAKER.record_success()
            return bars
        except (httpx.TimeoutException, httpx.ConnectError):
            EASTMONEY_BREAKER.record_failure()
            return await fetch_tencent_bars(client, symbol, market, days)
        except httpx.HTTPError:
            return await fetch_tencent_bars(client, symbol, market, days)
    try:
        return await fetch_yahoo_bars(client, symbol, market, days)
    except httpx.HTTPError:
        if market in ("hk", "us"):
            return await fetch_tencent_bars(client, symbol, market, days)
        raise
