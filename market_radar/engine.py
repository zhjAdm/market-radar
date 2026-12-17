"""Background polling, alert evaluation, cooldown enforcement, and daily digest."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import math
import re
import time

import httpx

from . import indicators, tracking
from .history import HistoryService, merge_live_bar
from .holidays import (
    fetch_online_holidays,
    get_holiday_name,
    is_trading_day,
    market_trade_date,
)
from .notifier import BarkNotifier
from .providers import MARKETS, Quote, compute_percentile, fetch_bars, fetch_quote
from .recommend import (
    DISCOVERY_CATEGORIES,
    DISCOVERY_UNIVERSE,
    FUND_ROTATION_UNIVERSE,
    advise_holding_action,
    advise_watchlist_action,
    enrich_intraday_snapshot,
    evaluate_fund_metrics,
    evaluate_intraday_t,
    evaluate_open_t_trades,
    evaluate_recovery_plan,
    format_fund_rotation_push,
    format_recommendations_push,
    rank_fund_rotation,
    score_item,
)
from .strategies import TEMPLATES, live_signals

DIGEST_WINDOW_MINUTES = 15
HOLIDAY_SYNC_INTERVAL_SECONDS = 7 * 86400
HOLIDAY_RETRY_COOLDOWN_SECONDS = 6 * 3600


def _in_regular_hours(market: str, now_dt: datetime) -> bool:
    """Return True if ``now_dt`` (Beijing time) falls in regular weekday trading hours."""
    wd = now_dt.weekday()  # 0=Mon .. 6=Sun
    hhmm = now_dt.hour * 100 + now_dt.minute
    if market == "cn":
        if wd >= 5:
            return False
        return (915 <= hhmm <= 1135) or (1255 <= hhmm <= 1505)
    if market == "fund":
        if wd >= 5:
            return False
        # Domestic mutual funds accept same-day orders before 15:00 Beijing time.
        return 930 <= hhmm <= 1500
    if market == "hk":
        if wd >= 5:
            return False
        return (915 <= hhmm <= 1205) or (1255 <= hhmm <= 1610)
    if market == "us":
        # Covers both daylight and standard time (21:00 - 05:15 Beijing time).
        if wd == 5 and hhmm >= 515:
            return False
        if wd == 6:
            return False
        if wd == 0 and hhmm < 2100:
            return False
        return hhmm >= 2100 or hhmm <= 515
    # Commodity & FX trade nearly 24x5 (closed Sat 06:00 - Mon 06:00 Beijing time).
    if wd == 5 and hhmm >= 600:
        return False
    if wd == 6:
        return False
    if wd == 0 and hhmm < 600:
        return False
    return True


def is_fund_nav_sync_window(
    now_dt: datetime,
    custom_holidays: dict | None = None,
    respect_holidays: bool = True,
    synced_holidays: dict | None = None,
) -> bool:
    """Return True during the evening official NAV publish window (20:00-22:30 CST on CN trading days).

    Used to silently refresh fund NAVs and holding P&L without emitting trade alerts or AI decisions.
    """
    if now_dt.weekday() >= 5:
        return False
    hhmm = now_dt.hour * 100 + now_dt.minute
    if not (2000 <= hhmm <= 2230):
        return False
    if respect_holidays:
        trade_day = market_trade_date("fund", now_dt)
        if get_holiday_name("fund", trade_day, custom_holidays, synced_holidays) is not None:
            return False
    return True


def is_market_open(
    market: str,
    now_dt: datetime,
    custom_holidays: dict | None = None,
    respect_holidays: bool = True,
    synced_holidays: dict | None = None,
) -> bool:
    """Return True if the given market is currently in or near active trading hours (Beijing time)."""
    if not _in_regular_hours(market, now_dt):
        return False
    if respect_holidays:
        trade_day = market_trade_date(market, now_dt)
        if get_holiday_name(market, trade_day, custom_holidays, synced_holidays) is not None:
            return False
    return True


def market_status(
    market: str,
    now_dt: datetime,
    custom_holidays: dict | None = None,
    respect_holidays: bool = True,
    synced_holidays: dict | None = None,
) -> dict:
    """Return human-readable open/closed status for a market at ``now_dt`` (Beijing time)."""
    trade_day = market_trade_date(market, now_dt)
    holiday = (
        get_holiday_name(market, trade_day, custom_holidays, synced_holidays)
        if respect_holidays
        else None
    )
    if holiday:
        return {
            "open": False,
            "trade_date": trade_day.isoformat(),
            "holiday": holiday,
            "reason": f"节假日休市（{holiday}）",
        }
    if trade_day.weekday() >= 5:
        return {
            "open": False,
            "trade_date": trade_day.isoformat(),
            "holiday": None,
            "reason": "周末休市",
        }
    if _in_regular_hours(market, now_dt):
        return {
            "open": True,
            "trade_date": trade_day.isoformat(),
            "holiday": None,
            "reason": "交易中",
        }
    return {
        "open": False,
        "trade_date": trade_day.isoformat(),
        "holiday": None,
        "reason": "非交易时段",
    }


_MACD_LABELS = {
    "金叉区·零轴上": "金叉·零轴上(强势偏多)",
    "金叉区·零轴下": "金叉·零轴下(水下反弹)",
    "死叉区·零轴上": "死叉·零轴上(高位回调)",
    "死叉区·零轴下": "死叉·零轴下(弱势偏空)",
}


def _clean_name(name: str) -> str:
    """Trim redundant spaces around CJK characters (e.g. '全 聚 德' -> '全聚德')."""
    s = re.sub(r"\s+", " ", str(name or "").strip())
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])", "", s)


def _fmt_num(v: float) -> str:
    if abs(v) >= 100:
        return f"{v:.1f}"
    if abs(v) >= 10:
        return f"{v:.2f}"
    return f"{v:.3f}"


def _rsi_tag(v: float) -> str:
    if v <= 30:
        return "超卖"
    if v >= 70:
        return "超买"
    return "中性"


def _boll_tag(v: float) -> str:
    if v <= 0:
        return "破下轨"
    if v <= 25:
        return "近下轨"
    if v >= 100:
        return "破上轨"
    if v >= 75:
        return "近上轨"
    return "通道内"


def _kdj_tag(v: float) -> str:
    if v < 0:
        return "超卖"
    if v <= 20:
        return "偏冷"
    if v > 100:
        return "超买"
    if v >= 80:
        return "偏热"
    return "中性"


def _adx_tag(v: float) -> str:
    if v < 20:
        return "震荡"
    if v < 25:
        return "弱趋势"
    return "强趋势"


def plain_summary(quote: Quote, snap: dict | None = None) -> str:
    """Build a concise beginner-friendly summary with cited indicator evidence."""
    parts: list[str] = []
    pct = quote.percentile
    long_zone = "mid"
    if pct is not None:
        if pct >= 80:
            long_zone = "high"
            parts.append(f"长期处于近5年高位（价格分位{pct:.1f}%，非PE/PB）")
        elif pct <= 20:
            long_zone = "low"
            parts.append(f"长期处于近5年低位（价格分位{pct:.1f}%，非PE/PB）")
        else:
            parts.append(f"长期处于近5年中位（价格分位{pct:.1f}%）")

    short_state = "neutral"
    if snap:
        boll = snap.get("boll_pct_b")
        kdj_j = snap.get("kdj_j")
        rsi = snap.get("rsi14")
        macd_state = snap.get("macd_state")
        trend = snap.get("trend")
        adx = snap.get("adx14")

        cold_ev: list[str] = []
        if boll is not None and boll <= 0:
            cold_ev.append(f"布林%B {boll:.1f}%破下轨")
        elif boll is not None and boll <= 25:
            cold_ev.append(f"布林%B {boll:.1f}%近下轨")
        if kdj_j is not None and kdj_j < 0:
            cold_ev.append(f"KDJ·J {kdj_j:.1f}超卖")
        elif kdj_j is not None and kdj_j <= 20:
            cold_ev.append(f"KDJ·J {kdj_j:.1f}偏冷")
        if rsi is not None and rsi <= 30:
            cold_ev.append(f"RSI {rsi:.1f}超卖")
        if macd_state == "死叉区·零轴上":
            cold_ev.append("MACD高位回调")
        elif macd_state == "死叉区·零轴下":
            cold_ev.append("MACD弱势偏空")

        hot_ev: list[str] = []
        if boll is not None and boll >= 100:
            hot_ev.append(f"布林%B {boll:.1f}%破上轨")
        elif boll is not None and boll >= 75:
            hot_ev.append(f"布林%B {boll:.1f}%近上轨")
        if kdj_j is not None and kdj_j > 100:
            hot_ev.append(f"KDJ·J {kdj_j:.1f}超买")
        elif kdj_j is not None and kdj_j >= 80:
            hot_ev.append(f"KDJ·J {kdj_j:.1f}偏热")
        if rsi is not None and rsi >= 70:
            hot_ev.append(f"RSI {rsi:.1f}超买")
        if macd_state == "金叉区·零轴上":
            hot_ev.append("MACD强势偏多")

        is_cold = (
            (boll is not None and boll <= 25)
            or (kdj_j is not None and kdj_j <= 20)
            or (rsi is not None and rsi <= 30)
            or macd_state in ("死叉区·零轴上", "死叉区·零轴下")
        )
        is_hot = (
            (boll is not None and boll >= 75)
            or (kdj_j is not None and kdj_j >= 80)
            or (rsi is not None and rsi >= 70)
        )

        if is_cold and not is_hot:
            short_state = "cold"
            if (boll is not None and boll <= 0) or (rsi is not None and rsi <= 30) or (kdj_j is not None and kdj_j < 0):
                label = "短线超卖偏冷"
            elif boll is not None and boll <= 25:
                label = "短线回调接近下轨"
            else:
                label = "短线偏弱回调"
            parts.append(f"{label}（{'、'.join(cold_ev[:3])}）")
        elif is_hot and not is_cold:
            short_state = "hot"
            if (boll is not None and boll >= 100) or (rsi is not None and rsi >= 70) or (kdj_j is not None and kdj_j > 100):
                label = "短线超买偏热"
            else:
                label = "短线走强接近上轨"
            parts.append(f"{label}（{'、'.join(hot_ev[:3])}）")
        else:
            ev = []
            if trend:
                ev.append(f"趋势{trend}")
            if rsi is not None:
                ev.append(f"RSI {rsi:.1f}")
            if adx is not None:
                adx_str = f"{adx:.0f}" if float(adx).is_integer() else f"{adx:.1f}"
                ev.append(f"ADX {adx_str}{_adx_tag(adx)}")
            if ev:
                label = "短线偏多运行" if trend == "多头" else "短线偏空运行" if trend == "空头" else "短线震荡中性"
                parts.append(f"{label}（{'、'.join(ev[:3])}）")

    if not parts:
        return ""

    if long_zone == "high":
        if short_state == "cold":
            advice = "空仓勿重仓追高，持仓留意企稳或分批止盈，建议核对股息率/PE。"
        elif short_state == "hot":
            advice = "谨防追高回落，持仓可考虑分批止盈，建议核对股息率/PE。"
        else:
            advice = "空仓勿重仓追高，持仓留意趋势变化，建议核对股息率/PE。"
    elif long_zone == "low":
        if short_state == "cold":
            advice = "可关注分批低吸或定投，等待止跌企稳并核对基本面/股息率。"
        else:
            advice = "处于历史低位区间，可结合趋势分批布局并核对基本面/股息率。"
    else:
        if short_state == "hot":
            advice = "短线偏热，避免盲目追高，持仓注意止盈保护。"
        elif short_state == "cold":
            advice = "短线偏冷回调，关注支撑位企稳信号再行动。"
        else:
            advice = "信号偏中性，结合趋势与自身仓位节奏操作。"

    lines = ["【结论与建议】"]
    for p in parts:
        lines.append(f"• {p}")
    lines.append(f"• 建议：{advice}")
    return "\n".join(lines)


def evaluate_rules(
    item: dict, quote: Quote, snap: dict | None = None
) -> tuple[list[tuple[str, str, str, str]], int | None]:
    """Evaluate all configured alert rules for an item.

    Returns (alerts, new_grid_level), where each alert is (rule_key, group, title, body).
    """
    alerts: list[tuple[str, str, str, str]] = []
    label = _clean_name(item["name"] or quote.name or item["symbol"])
    sign = "+" if quote.change_pct >= 0 else ""
    currency = f" {quote.currency}" if quote.currency else ""
    price_line = f"现价 {quote.price}{currency} ({sign}{quote.change_pct:.2f}%)"
    meta_parts: list[str] = []
    if quote.percentile is not None:
        meta_parts.append(f"5年分位 {quote.percentile:.1f}%")
    if quote.pe is not None:
        meta_parts.append(f"PE {quote.pe:.2f}")
    meta_parts.append(f"标的 {item['symbol']}")
    meta_line = " · ".join(meta_parts)

    if item["price_above"] is not None and quote.price >= item["price_above"]:
        alerts.append((
            "price_above",
            "价格预警",
            f"📈 {label} 突破目标价 {item['price_above']}",
            f"{price_line}\n{meta_line}",
        ))

    if item["price_below"] is not None and quote.price <= item["price_below"]:
        alerts.append((
            "price_below",
            "价格预警",
            f"📉 {label} 跌破目标价 {item['price_below']}",
            f"{price_line}\n{meta_line}",
        ))

    if item["change_pct_above"] is not None and quote.change_pct >= item["change_pct_above"]:
        alerts.append((
            "change_pct_above",
            "价格预警",
            f"🚀 {label} 单日大涨 {sign}{quote.change_pct:.2f}%",
            f"{price_line}\n触发阈值 ≥ +{item['change_pct_above']}% · {meta_line}",
        ))

    if item["change_pct_below"] is not None and quote.change_pct <= item["change_pct_below"]:
        alerts.append((
            "change_pct_below",
            "价格预警",
            f"⚠️ {label} 单日大跌 {sign}{quote.change_pct:.2f}%",
            f"{price_line}\n触发阈值 ≤ {item['change_pct_below']}% · {meta_line}",
        ))

    new_grid_level: int | None = None
    if (
        item["grid_base"] is not None
        and item["grid_base"] > 0
        and item["grid_step_pct"] is not None
        and item["grid_step_pct"] > 0
    ):
        pct_diff = (quote.price - item["grid_base"]) / item["grid_base"] * 100.0
        level = int(math.trunc(pct_diff / item["grid_step_pct"]))
        prev_level = int(item.get("last_grid_level") or 0)
        if level != prev_level:
            new_grid_level = level
            direction = "网格止盈档" if level > prev_level else "网格加仓档"
            alerts.append((
                f"grid_{level}",
                "网格提醒",
                f"🎯 {label} 触发{direction}（第 {level:+d} 档）",
                f"{price_line}\n基准价 {item['grid_base']} · 步长 {item['grid_step_pct']}% · 标的 {item['symbol']}",
            ))

    if quote.percentile is not None:
        if item["val_low_pct"] is not None and quote.percentile <= item["val_low_pct"]:
            alerts.append((
                "val_low_pct",
                "价格温度",
                f"🧊 {label} 处于近5年低位（{quote.percentile:.1f}%）",
                f"{price_line}\n低于近5年{100.0 - quote.percentile:.1f}%的时候（低位线 ≤ {item['val_low_pct']}%）",
            ))
        if item["val_high_pct"] is not None and quote.percentile >= item["val_high_pct"]:
            alerts.append((
                "val_high_pct",
                "价格温度",
                f"🔥 {label} 处于近5年高位（{quote.percentile:.1f}%）",
                f"{price_line}\n高于近5年{quote.percentile:.1f}%的时候（高位线 ≥ {item['val_high_pct']}%）",
            ))

    if alerts:
        summary_text = plain_summary(quote, snap)
        snap_text = snapshot_line(snap) if snap else ""
        extra_blocks = []
        if summary_text:
            extra_blocks.append(summary_text)
        if snap_text:
            extra_blocks.append(f"【技术参考】\n{snap_text}")
        if extra_blocks:
            suffix = "\n\n" + "\n\n".join(extra_blocks)
            alerts = [
                (rule_key, group, title, body + suffix)
                for rule_key, group, title, body in alerts
            ]

    return alerts, new_grid_level


def snapshot_line(snap: dict) -> str:
    if not snap:
        return ""
    if snap.get("close_only"):
        lines = []
        row1 = []
        if snap.get("trend"):
            row1.append(f"趋势 {snap['trend']}")
        if snap.get("dca_label"):
            dev_txt = f"({snap['ma250_dev']:+.1f}%)" if snap.get("ma250_dev") is not None else ""
            row1.append(f"定投 {snap['dca_label']}{dev_txt}")
        if row1:
            lines.append(" · ".join(row1))

        row2 = []
        if snap.get("ret_20d") is not None:
            row2.append(f"近20日 {snap['ret_20d']:+.2f}%")
        if snap.get("ret_60d") is not None:
            row2.append(f"近60日 {snap['ret_60d']:+.2f}%")
        if snap.get("ret_250d") is not None:
            row2.append(f"近1年 {snap['ret_250d']:+.2f}%")
        if row2:
            lines.append(" · ".join(row2))

        row3 = []
        if snap.get("drawdown_52w") is not None:
            row3.append(f"距52周高 {snap['drawdown_52w']:.2f}%")
        if snap.get("max_dd_1y") is not None:
            row3.append(f"1年最大回撤 {snap['max_dd_1y']:.2f}%")
        if row3:
            lines.append(" · ".join(row3))

        row4 = []
        if snap.get("ann_vol_1y") is not None:
            row4.append(f"年化波动 {snap['ann_vol_1y']:.1f}%")
        if snap.get("sharpe_1y") is not None:
            row4.append(f"夏普 {snap['sharpe_1y']:.2f}")
        if row4:
            lines.append(" · ".join(row4))
        return "\n".join(lines)

    lines = []

    row1 = []
    if snap.get("trend"):
        row1.append(f"趋势 {snap['trend']}")
    if snap.get("adx14") is not None:
        adx_val = snap["adx14"]
        adx_str = f"{adx_val:.0f}" if float(adx_val).is_integer() else f"{adx_val:.1f}"
        row1.append(f"ADX {adx_str}({_adx_tag(adx_val)})")
    if row1:
        lines.append(" · ".join(row1))

    if snap.get("macd_state"):
        macd_txt = _MACD_LABELS.get(snap["macd_state"], snap["macd_state"])
        lines.append(f"MACD {macd_txt}")

    row3 = []
    if snap.get("rsi14") is not None:
        rsi = snap["rsi14"]
        row3.append(f"RSI14 {rsi:.1f}({_rsi_tag(rsi)})")
    if snap.get("kdj_j") is not None:
        kdj_j = snap["kdj_j"]
        row3.append(f"KDJ·J {kdj_j:.1f}({_kdj_tag(kdj_j)})")
    if row3:
        lines.append(" · ".join(row3))

    row4 = []
    if snap.get("boll_pct_b") is not None:
        boll = snap["boll_pct_b"]
        row4.append(f"布林%B {boll:.1f}%({_boll_tag(boll)})")
    if snap.get("atr_pct") is not None:
        row4.append(f"日均波幅 {snap['atr_pct']:.2f}%")
    if row4:
        lines.append(" · ".join(row4))

    row5 = []
    if snap.get("ma20") is not None and snap.get("ma60") is not None:
        row5.append(f"MA20/60 {_fmt_num(snap['ma20'])}/{_fmt_num(snap['ma60'])}")
    if snap.get("drawdown_52w") is not None:
        row5.append(f"距52周高 {snap['drawdown_52w']:.2f}%")
    if row5:
        lines.append(" · ".join(row5))

    return "\n".join(lines)


def format_digest_body(items: list[dict]) -> str:
    """Format watchlist digest as mobile-friendly two-line cards separated by blank lines."""
    blocks: list[str] = []
    for item in items[:20]:
        label = _clean_name(item["name"] or item["symbol"])
        if item["last_price"] is None:
            blocks.append(f"▪️ {label}  暂无行情")
            continue
        pct = item["last_change_pct"] or 0.0
        sign = "+" if pct >= 0 else ""
        icon = "🔺" if pct > 0 else "🔻" if pct < 0 else "▪️"
        try:
            snap = json.loads(item.get("last_indicators") or "{}")
        except ValueError:
            snap = {}
        rec = score_item(item["last_percentile"], snap, item["last_change_pct"])

        score_tag = f"  {rec['score']}分" if rec.get("score") is not None else ""
        head = f"{icon} {label}  {item['last_price']} ({sign}{pct:.2f}%){score_tag}"

        meta: list[str] = []
        if item["last_percentile"] is not None:
            meta.append(f"分位{item['last_percentile']:.0f}%")
        if snap.get("trend"):
            meta.append(snap["trend"])
        if snap.get("rsi14") is not None:
            meta.append(f"RSI{snap['rsi14']:.0f}")
        if rec.get("score") is not None and rec.get("level"):
            meta.append(rec["level"])

        if meta:
            blocks.append(f"{head}\n{' · '.join(meta)}")
        else:
            blocks.append(head)
    return "\n\n".join(blocks)


def _strategy_start_index(bars: list, created_at: float, tz) -> int:
    """Index of the last bar on/before the rule creation date (stateful templates start there)."""
    created = datetime.fromtimestamp(created_at, tz).date().isoformat()
    idx = 0
    for i, b in enumerate(bars):
        if b.date <= created:
            idx = i
        else:
            break
    return idx


class RadarEngine:
    def __init__(
        self,
        store,
        config,
        client: httpx.AsyncClient,
        fetcher=fetch_quote,
        bars_fetcher=fetch_bars,
        holiday_fetcher=fetch_online_holidays,
    ):
        self.store = store
        self.config = config
        self.client = client
        self.fetcher = fetcher
        self.holiday_fetcher = holiday_fetcher
        self.notifier = BarkNotifier(client)
        self.history = HistoryService(store, client, bars_fetcher=bars_fetcher)
        self.tz = timezone(timedelta(hours=config.timezone_offset_hours))
        self.task: asyncio.Task | None = None
        self.last_run_at: float = 0.0
        self.poll_status: dict = {}
        self._lock = asyncio.Lock()
        self.last_recommendations: list[dict] = []
        self.last_rec_at: float = 0.0
        self._rec_lock = asyncio.Lock()
        self.last_fund_rotation: dict = {"defensive_mode": False, "advice": "", "items": []}
        self.last_fund_rot_at: float = 0.0
        self._fund_rot_lock = asyncio.Lock()
        self._holiday_sync_lock = asyncio.Lock()
        self._last_holiday_attempt_at: float = 0.0

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._loop())

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None

    async def _loop(self):
        while True:
            try:
                await self.maybe_sync_holidays()
                result = await self.run_cycle(force=False)
                self.poll_status = dict(result, completed=time.time())
                await self.check_scheduled_digest()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.poll_status.update(error=type(exc).__name__, failed_at=time.time())
            settings = self.store.get_settings(self.config.default_bark_url)
            interval = max(15, int(settings.get("poll_interval_seconds") or self.config.poll_interval_seconds))
            await asyncio.sleep(interval)

    async def maybe_sync_holidays(self, now_dt: datetime | None = None) -> bool:
        """Periodically sync CN/HK holiday calendars in the background (weekly)."""
        now_ts = time.time()
        if now_ts - self._last_holiday_attempt_at < HOLIDAY_RETRY_COOLDOWN_SECONDS:
            return False
        meta = self.store.get_holiday_sync_meta()
        needs_sync = False
        for market in ("cn", "hk"):
            info = meta.get(market)
            if not info or (now_ts - info["synced_at"]) >= HOLIDAY_SYNC_INTERVAL_SECONDS:
                needs_sync = True
                break
        if not needs_sync:
            return False
        await self.sync_holidays(force=False, now_dt=now_dt)
        return True

    async def sync_holidays(self, *, force: bool = False, now_dt: datetime | None = None) -> dict:
        """Fetch latest CN/HK holidays online and persist them into SQLite."""
        async with self._holiday_sync_lock:
            now_ts = time.time()
            if not force and (now_ts - self._last_holiday_attempt_at) < 60:
                return {"skipped": True, "meta": self.store.get_holiday_sync_meta()}
            self._last_holiday_attempt_at = now_ts
            cur_year = (now_dt or datetime.now(self.tz)).year
            results = await self.holiday_fetcher(self.client, cur_year)
            summary: dict[str, dict] = {}
            for market, res in results.items():
                if res.get("ok"):
                    count = self.store.replace_synced_holidays(
                        market,
                        int(res["year_min"]),
                        int(res["year_max"]),
                        res.get("entries") or {},
                        source=str(res.get("source") or ""),
                    )
                    summary[market] = {"ok": True, "synced_count": count, "source": res.get("source", "")}
                else:
                    err = str(res.get("error") or "同步失败")
                    self.store.record_holiday_sync_error(market, err)
                    summary[market] = {"ok": False, "error": err}
            return {"ok": any(v.get("ok") for v in summary.values()), "results": summary, "meta": self.store.get_holiday_sync_meta()}

    async def _deliver(self, settings: dict, *, title: str, body: str, group: str, level: str) -> tuple[bool, str]:
        bark_url = settings.get("bark_url", "")
        if not bark_url:
            return False, "未配置 Bark 推送地址"
        try:
            await self.notifier.send(
                bark_url,
                title=title,
                body=body,
                group=group,
                level=level,
                sound=settings.get("bark_sound", "minuet"),
                icon=settings.get("bark_icon", ""),
            )
            return True, ""
        except Exception as exc:
            return False, str(exc)

    async def run_cycle(
        self,
        *,
        force: bool = False,
        now_dt: datetime | None = None,
        markets: set[str] | None = None,
        user_id: int | None = None,
    ) -> dict:
        async with self._lock:
            return await self._run_cycle(force, now_dt=now_dt, markets=markets, user_id=user_id)

    async def _run_cycle(
        self,
        force: bool,
        *,
        now_dt: datetime | None = None,
        markets: set[str] | None = None,
        user_id: int | None = None,
    ) -> dict:
        sys_settings = self.store.get_system_settings()
        respect_hours = bool(sys_settings.get("respect_market_hours", True))
        respect_holidays = bool(sys_settings.get("respect_holidays", True))
        custom_holidays = sys_settings.get("custom_holidays")
        synced_holidays = self.store.get_synced_holidays()
        now_dt = now_dt or datetime.now(self.tz)
        checked = triggered = errors = 0

        items = (
            self.store.list_items(user_id=user_id)
            if user_id is not None
            else self.store.list_items(active_users_only=True)
        )

        # Deduplicate upstream quote/bar fetches per (symbol, market) across all users.
        quote_cache: dict[tuple[str, str], tuple[Quote | None, str]] = {}
        bars_cache: dict[tuple[str, str], tuple[list, dict]] = {}
        user_settings_cache: dict[int, dict] = {}
        pending_by_user: dict[int, list[dict]] = {}

        def _get_user_settings(uid: int) -> dict:
            if uid not in user_settings_cache:
                user_settings_cache[uid] = self.store.get_settings(
                    self.config.default_bark_url, user_id=uid
                )
            return user_settings_cache[uid]

        for item in items:
            if not item["enabled"]:
                continue
            if markets is not None and item["market"] not in markets:
                continue
            silent_nav_sync = False
            if not force:
                if respect_hours:
                    if not is_market_open(
                        item["market"],
                        now_dt,
                        custom_holidays=custom_holidays,
                        respect_holidays=respect_holidays,
                        synced_holidays=synced_holidays,
                    ):
                        if item["market"] == "fund" and is_fund_nav_sync_window(
                            now_dt,
                            custom_holidays=custom_holidays,
                            respect_holidays=respect_holidays,
                            synced_holidays=synced_holidays,
                        ):
                            silent_nav_sync = True
                        else:
                            continue
                elif respect_holidays:
                    trade_day = market_trade_date(item["market"], now_dt)
                    if get_holiday_name(item["market"], trade_day, custom_holidays, synced_holidays) is not None:
                        continue
            checked += 1
            key = (item["symbol"].upper(), item["market"])
            if key not in quote_cache:
                try:
                    q = await self.fetcher(self.client, item["symbol"], item["market"])
                    quote_cache[key] = (q, "")
                except Exception as exc:
                    quote_cache[key] = (None, f"{type(exc).__name__}: {exc}")

            quote, err_msg = quote_cache[key]
            status = tracking.observe(self.store.db, item, quote, now_dt, custom_holidays, synced_holidays)
            if status == "error" or (quote.source and status != "ok"):
                errors += 1
                self.store.update_quote(item["id"], error=err_msg or f"行情时效异常 {status} · {quote.date if quote else '-'}")
                continue

            if key not in bars_cache:
                try:
                    cached = await self.history.get_bars(item["symbol"], item["market"])
                except Exception:
                    cached = []
                merged = merge_live_bar(cached, quote)
                if quote.percentile is None and len(merged) >= 10:
                    quote.percentile = compute_percentile(quote.price, [b.close for b in merged[-1250:]])
                snap_val = indicators.snapshot(merged, close_only=(item["market"] == "fund")) if merged else {}
                snap_val = enrich_intraday_snapshot(snap_val, quote, merged)
                bars_cache[key] = (merged, snap_val)

            bars, snap = bars_cache[key]
            item_uid = int(item.get("user_id") or 1)
            u_settings = _get_user_settings(item_uid)

            if silent_nav_sync:
                self.store.update_quote(
                    item["id"],
                    name=quote.name,
                    price=quote.price,
                    change_pct=quote.change_pct,
                    pe=quote.pe,
                    pb=quote.pb,
                    percentile=quote.percentile,
                    currency=quote.currency,
                )
                self.store.set_indicators(item["id"], snap)
                continue

            alerts, new_grid_level = evaluate_rules(item, quote, snap=snap)
            self.store.update_quote(
                item["id"],
                name=quote.name,
                price=quote.price,
                change_pct=quote.change_pct,
                pe=quote.pe,
                pb=quote.pb,
                percentile=quote.percentile,
                currency=quote.currency,
                grid_level=new_grid_level,
            )
            self.store.set_indicators(item["id"], snap)
            label = item["name"] or quote.name or item["symbol"]

            # Basic threshold rules (legacy fields), cooldown-limited.
            for rule_key, group, title, body in alerts:
                if not self.store.can_notify(item["id"], rule_key, item["cooldown_minutes"]):
                    continue
                pending_by_user.setdefault(item_uid, []).append({
                    "group": group,
                    "title": title,
                    "body": body,
                    "item_id": item["id"],
                    "symbol": item["symbol"],
                    "name": label,
                    "mark_sent": lambda iid=item["id"], rk=rule_key: self.store.mark_notified(iid, rk),
                })

            # Strategy rules: edge-triggered (once per bar per signal) + cooldown.
            if len(bars) >= 3:
                await self._run_strategies(
                    item,
                    label,
                    quote,
                    bars,
                    snap,
                    u_settings,
                    user_id=item_uid,
                    pending_by_user=pending_by_user,
                )

            # Actionable buy/avoid signal push for watchlist (controlled by push_action_advice setting)
            w_adv = advise_watchlist_action(quote.percentile, snap, quote.change_pct)
            w_rule = w_adv.get("push_rule")
            if (
                u_settings.get("push_action_advice")
                and w_rule
                and self.store.can_notify(item["id"], w_rule, max(240, int(item["cooldown_minutes"])))
            ):
                group = "买入提示" if w_rule == "action_buy" else "高位提示"
                title = f"{w_adv['label']} · {_clean_name(label)}"
                body = f"现价 {quote.price} ({quote.change_pct:+.2f}%) · 标的 {item['symbol']}\n{w_adv['reason']}"
                pending_by_user.setdefault(item_uid, []).append({
                    "group": group,
                    "title": title,
                    "body": body,
                    "item_id": item["id"],
                    "symbol": item["symbol"],
                    "name": _clean_name(label),
                    "mark_sent": lambda iid=item["id"], rk=w_rule: self.store.mark_notified(iid, rk),
                })

        # Monitor user holdings (purchased positions): take-profit, stop-loss, trailing-stop, fund 7-day free, high-sell, low-add
        holdings = (
            self.store.list_holdings(user_id=user_id)
            if user_id is not None
            else self.store.list_holdings(active_users_only=True)
        )
        h_checked, h_triggered, h_errors = await self._refresh_holdings_inner(
            holdings,
            quote_cache=quote_cache,
            bars_cache=bars_cache,
            get_user_settings=_get_user_settings,
            force=force,
            now_dt=now_dt,
            markets=markets,
            respect_hours=respect_hours,
            respect_holidays=respect_holidays,
            custom_holidays=custom_holidays,
            synced_holidays=synced_holidays,
            pending_by_user=pending_by_user,
        )
        checked += h_checked
        errors += h_errors

        triggered += await self._flush_pending_alerts(pending_by_user, _get_user_settings)
        for uid in {int(h["user_id"]) for h in holdings}:
            tracking.capture(self.store, uid, now_dt.date().isoformat())
        self.last_run_at = time.time()
        return {"checked": checked, "triggered": triggered, "errors": errors}

    async def refresh_holdings(
        self,
        *,
        user_id: int | None = None,
        force: bool = True,
        now_dt: datetime | None = None,
    ) -> dict:
        """Refresh quotes and evaluate alerts strictly for holdings."""
        async with self._lock:
            sys_settings = self.store.get_system_settings()
            now_dt = now_dt or datetime.now(self.tz)
            holdings = (
                self.store.list_holdings(user_id=user_id)
                if user_id is not None
                else self.store.list_holdings(active_users_only=True)
            )
            u_cache: dict[int, dict] = {}

            def _get_u(uid: int) -> dict:
                if uid not in u_cache:
                    u_cache[uid] = self.store.get_settings(self.config.default_bark_url, user_id=uid)
                return u_cache[uid]

            pending_by_user: dict[int, list[dict]] = {}
            checked, _h_triggered, errors = await self._refresh_holdings_inner(
                holdings,
                quote_cache={},
                bars_cache={},
                get_user_settings=_get_u,
                force=force,
                now_dt=now_dt,
                markets=None,
                respect_hours=bool(sys_settings.get("respect_market_hours", True)),
                respect_holidays=bool(sys_settings.get("respect_holidays", True)),
                custom_holidays=sys_settings.get("custom_holidays"),
                synced_holidays=self.store.get_synced_holidays(),
                pending_by_user=pending_by_user,
            )
            triggered = await self._flush_pending_alerts(pending_by_user, _get_u)
            for uid in {int(h["user_id"]) for h in holdings}:
                tracking.capture(self.store, uid, now_dt.date().isoformat())
            return {"checked": checked, "triggered": triggered, "errors": errors}

    async def _flush_pending_alerts(
        self,
        pending_by_user: dict[int, list[dict]],
        get_user_settings,
        *,
        max_body_chars: int = 3200,
    ) -> int:
        """Deliver queued alerts per user, merging multiple simultaneous alerts into a single Bark push."""
        total_triggered = 0
        for uid, items in pending_by_user.items():
            if not items:
                continue
            u_settings = get_user_settings(uid)

            # Split into chunks so Bark payload stays within APNs/Bark size limits
            chunks: list[list[dict]] = []
            cur_chunk: list[dict] = []
            cur_len = 0
            for entry in items:
                piece_len = len(entry["title"]) + len(entry["body"]) + 12
                if cur_chunk and (cur_len + piece_len > max_body_chars):
                    chunks.append(cur_chunk)
                    cur_chunk = [entry]
                    cur_len = piece_len
                else:
                    cur_chunk.append(entry)
                    cur_len += piece_len
            if cur_chunk:
                chunks.append(cur_chunk)

            for chunk in chunks:
                if len(chunk) == 1:
                    a = chunk[0]
                    delivered, err_text = await self._deliver(
                        u_settings,
                        title=a["title"],
                        body=a["body"],
                        group=a["group"],
                        level="timeSensitive",
                    )
                else:
                    groups = {a["group"] for a in chunk}
                    if len(groups) == 1:
                        merged_group = next(iter(groups))
                        merged_title = f"📢 {merged_group}（共 {len(chunk)} 条）"
                    else:
                        merged_group = "合并提醒"
                        merged_title = f"📢 市场雷达合并提醒（共 {len(chunk)} 条）"
                    sections = [
                        f"{idx}. {a['title']}\n{a['body']}"
                        for idx, a in enumerate(chunk, start=1)
                    ]
                    merged_body = "\n\n".join(sections)
                    delivered, err_text = await self._deliver(
                        u_settings,
                        title=merged_title,
                        body=merged_body,
                        group=merged_group,
                        level="timeSensitive",
                    )

                for a in chunk:
                    a["mark_sent"]()
                    self.store.record_history(
                        kind=a["group"],
                        title=a["title"],
                        body=a["body"],
                        delivered=delivered,
                        error=err_text,
                        item_id=a.get("item_id"),
                        symbol=a.get("symbol", ""),
                        name=a.get("name", ""),
                        user_id=uid,
                    )
                    total_triggered += 1
        return total_triggered

    async def _refresh_holdings_inner(
        self,
        holdings: list[dict],
        *,
        quote_cache: dict[tuple[str, str], tuple[Quote | None, str]],
        bars_cache: dict[tuple[str, str], tuple[list, dict]],
        get_user_settings,
        force: bool,
        now_dt: datetime,
        markets: set[str] | None,
        respect_hours: bool,
        respect_holidays: bool,
        custom_holidays,
        synced_holidays,
        pending_by_user: dict[int, list[dict]] | None = None,
    ) -> tuple[int, int, int]:
        checked = triggered = errors = 0
        for h in holdings:
            if not h.get("enabled") or float(h.get("shares") or 0) <= 0:
                continue
            if markets is not None and h["market"] not in markets:
                continue
            silent_nav_sync = False
            if not force:
                if respect_hours:
                    if not is_market_open(
                        h["market"],
                        now_dt,
                        custom_holidays=custom_holidays,
                        respect_holidays=respect_holidays,
                        synced_holidays=synced_holidays,
                    ):
                        if h["market"] == "fund" and is_fund_nav_sync_window(
                            now_dt,
                            custom_holidays=custom_holidays,
                            respect_holidays=respect_holidays,
                            synced_holidays=synced_holidays,
                        ):
                            silent_nav_sync = True
                        else:
                            continue
                elif respect_holidays:
                    trade_day = market_trade_date(h["market"], now_dt)
                    if get_holiday_name(h["market"], trade_day, custom_holidays, synced_holidays) is not None:
                        continue
            checked += 1
            key = (h["symbol"].upper(), h["market"])
            if key not in quote_cache:
                try:
                    q = await self.fetcher(self.client, h["symbol"], h["market"])
                    quote_cache[key] = (q, "")
                except Exception as exc:
                    quote_cache[key] = (None, f"{type(exc).__name__}: {exc}")

            quote, err_msg = quote_cache[key]
            status = tracking.observe(self.store.db, h, quote, now_dt, custom_holidays, synced_holidays)
            if status == "error" or (quote.source and status != "ok"):
                errors += 1
                self.store.update_holding_quote(h["id"], error=err_msg or f"行情时效异常 {status} · {quote.date if quote else '-'}")
                continue

            if key not in bars_cache:
                try:
                    cached = await self.history.get_bars(h["symbol"], h["market"])
                except Exception:
                    cached = []
                merged = merge_live_bar(cached, quote)
                if quote.percentile is None and len(merged) >= 10:
                    quote.percentile = compute_percentile(quote.price, [b.close for b in merged[-1250:]])
                snap_val = indicators.snapshot(merged, close_only=(h["market"] == "fund")) if merged else {}
                snap_val = enrich_intraday_snapshot(snap_val, quote, merged)
                bars_cache[key] = (merged, snap_val)

            _, h_snap = bars_cache[key]

            self.store.update_holding_quote(
                h["id"],
                price=quote.price,
                change_pct=quote.change_pct,
                percentile=quote.percentile,
                indicators_json=json.dumps(h_snap, ensure_ascii=False) if h_snap else "",
                name=quote.name,
                currency=quote.currency,
            )
            if silent_nav_sync:
                continue
            updated = self.store.get_holding(h["id"])
            if not updated:
                continue

            h_uid = int(updated.get("user_id") or 1)
            u_settings = get_user_settings(h_uid)
            label = _clean_name(updated["name"] or updated["symbol"])
            pnl_pct = updated.get("pnl_pct")
            pnl_amt = updated.get("pnl_amount")
            dd_peak = updated.get("drawdown_from_peak_pct")
            cooldown = int(updated.get("cooldown_minutes") or 120)

            h_alerts: list[tuple[str, str, str, str, int]] = []
            if pnl_pct is not None and updated.get("take_profit_pct") is not None:
                tp = float(updated["take_profit_pct"])
                if pnl_pct >= tp:
                    h_alerts.append((
                        "take_profit",
                        "持仓止盈",
                        f"🎯 {label} 达到止盈目标 (+{pnl_pct:.2f}%)",
                        f"现价 {quote.price} · 成本 {updated['avg_cost']} · 持有 {updated['shares']} 份\n"
                        f"当前浮盈 {pnl_amt:+.2f}（目标止盈 +{tp:.1f}%），可考虑分批止盈。",
                        cooldown,
                    ))
            if pnl_pct is not None and updated.get("stop_loss_pct") is not None:
                sl = abs(float(updated["stop_loss_pct"]))
                if pnl_pct <= -sl:
                    h_alerts.append((
                        "stop_loss",
                        "持仓止损",
                        f"🛑 {label} 触及止损线 ({pnl_pct:.2f}%)",
                        f"现价 {quote.price} · 成本 {updated['avg_cost']} · 持有 {updated['shares']} 份\n"
                        f"当前浮亏 {pnl_amt:+.2f}（止损阈值 -{sl:.1f}%），请及时复核风险。",
                        cooldown,
                    ))
            if (
                dd_peak is not None
                and pnl_pct > 0
                and updated.get("trailing_stop_pct") is not None
                and updated.get("peak_price")
                and float(updated["peak_price"]) > float(updated["avg_cost"]) > 0
            ):
                ts = abs(float(updated["trailing_stop_pct"]))
                peak_gain_pct = (float(updated["peak_price"]) / float(updated["avg_cost"]) - 1.0) * 100.0
                if peak_gain_pct >= max(ts, 5.0) and dd_peak >= ts:
                    h_alerts.append((
                        "trailing_stop",
                        "移动止盈",
                        f"📉 {label} 触发移动止盈（回撤 {dd_peak:.2f}%）",
                        f"现价 {quote.price} · 买入后高点 {updated['peak_price']} · 成本 {updated['avg_cost']}\n"
                        f"当前浮盈 {pnl_pct:+.2f}%（{pnl_amt:+.2f}），已超过回撤阈值 {ts:.1f}%。",
                        cooldown,
                    ))
            if updated.get("fund_7d_free"):
                fl = updated.get("fund_lots") or {}
                free_sh = fl.get("free_shares", updated["shares"])
                locked_sh = fl.get("locked_shares", 0)
                # Key by unlocked free share count so each newly-unlocked batch notifies once
                free_key = f"fund_7d_free:{free_sh:.2f}"
                extra_locked = (
                    f"（另有 {locked_sh:.2f} 份未满7天，下批 {fl.get('next_unlock_date')} 解锁）"
                    if locked_sh and locked_sh > 0
                    else "（全部份额已免 1.5% 惩罚费）"
                )
                h_alerts.append((
                    free_key,
                    "持仓提醒",
                    f"✅ {label} 已有 {free_sh:.2f} 份满 7 天（免 1.5% 惩罚费）",
                    f"可免惩罚费赎回份额：{free_sh:.2f} 份{extra_locked}\n"
                    f"现净值 {quote.price} · 均价 {updated['avg_cost']} · 浮盈 {pnl_pct:+.2f}%",
                    365 * 24 * 60,  # once per unlocked share milestone
                ))

            # Market-driven buy-add / high-sell advice push (when not already covered by hard rules)
            h_adv = advise_holding_action(updated, updated.get("last_percentile"), h_snap)
            if h_adv.get("push_rule") == "advice_high_sell":
                h_alerts.append((
                    "advice_high_sell",
                    "持仓止盈",
                    f"🔴 {label} 高位超买可考虑分批止盈",
                    f"现价 {quote.price} · 成本 {updated['avg_cost']} · 浮盈 {pnl_pct:+.2f}%\n{h_adv['reason']}",
                    max(240, cooldown),
                ))
            elif h_adv.get("push_rule") == "advice_low_add":
                h_alerts.append((
                    "advice_low_add",
                    "持仓补仓",
                    f"🟢 {label} 低位超卖可考虑分批补仓",
                    f"现价 {quote.price} · 成本 {updated['avg_cost']} · 浮亏 {pnl_pct:+.2f}%\n{h_adv['reason']}",
                    max(240, cooldown),
                ))

            # Adopted recovery plan milestone & breakeven alerts
            rp = evaluate_recovery_plan(updated)
            if rp:
                plan_key = rp["plan_key"]
                plan_name = rp.get("short_title") or plan_key
                if rp.get("recovered"):
                    h_alerts.append((
                        f"recovery_done:{plan_key}",
                        "回本达成",
                        f"🎉 {label} 已回本！计划「{plan_name}」达成",
                        f"现价 {quote.price} · 成本 {updated['avg_cost']} · 浮盈 {pnl_pct:+.2f}%（{pnl_amt:+.2f}）\n"
                        f"计划步骤进度：{rp['done_steps']}/{rp['total_steps']}，可在持仓页结束该回本计划。",
                        365 * 24 * 60,
                    ))
                else:
                    for stp in rp.get("triggered_steps") or []:
                        act = stp.get("action")
                        op = "≤" if stp.get("direction") == "lte" else "≥"
                        detail_bits = []
                        if stp.get("amount"):
                            detail_bits.append(f"建议金额 ¥{stp['amount']:.0f}")
                        if stp.get("shares"):
                            detail_bits.append(f"建议份额 {stp['shares']:g} 份")
                        if updated.get("market") == "fund":
                            detail_bits.append("请在交易日 15:00 前提交")
                        detail_txt = " · ".join(detail_bits)
                        if act == "buy":
                            icon, grp, act_lbl = "🟢", "回本买点", "到达回本买点"
                        elif act == "stop":
                            icon, grp, act_lbl = "🛑", "回本防线", "触及回本防线"
                        else:
                            icon, grp, act_lbl = "🟠", "回本卖点", "到达回本卖点"
                        h_alerts.append((
                            f"recovery_step:{plan_key}:{stp['id']}",
                            grp,
                            f"{icon} {label} {act_lbl}：{stp['label']}",
                            f"计划「{plan_name}」进度 {rp['done_steps']}/{rp['total_steps']} · 回本进度 {rp['breakeven_progress_pct']}%\n"
                            f"现价 {quote.price}（目标 {op}{stp['target_price']}）· 均价 {updated['avg_cost']} · 浮亏 {pnl_pct:+.2f}%\n"
                            f"{detail_txt}",
                            max(240, cooldown),
                        ))

            # Intraday T+0 radar alerts for exchange-traded stocks/ETFs (cn/hk/us only)
            it_res = evaluate_intraday_t(
                market=updated["market"],
                last_price=quote.price,
                change_pct=quote.change_pct,
                snap=h_snap,
                has_position=True,
                shares=float(updated.get("shares") or 0),
                now_dt=now_dt,
                open_t_trades=updated.get("open_t_trades"),
                recent_t_trades=updated.get("recent_t_trades"),
                t_summary=updated.get("t_summary"),
                recent_txns=updated.get("recent_txns"),
            )
            t_ctx_line = ((it_res or {}).get("t_context") or {}).get("summary_line") or ""
            if it_res and it_res.get("push_rule"):
                t_day = quote.date or now_dt.date().isoformat()
                ctx_block = f"\n交易上下文：{t_ctx_line}" if t_ctx_line else ""
                h_alerts.append((
                    f"{it_res['push_rule']}:{t_day}",
                    "日内做T",
                    f"{it_res['label']} · {label}",
                    f"{it_res['reason']}\n"
                    f"买入区间：{it_res['t_buy_range']} · 卖出区间：{it_res['t_sell_range']} · 接回目标价：{it_res['t_buyback_target']}\n"
                    f"持仓均价 {updated['avg_cost']} · 浮盈亏 {pnl_pct:+.2f}%{ctx_block}",
                    max(120, cooldown),
                ))

            # Open half-leg T-trade target buy-back / sell-high alerts + 14:45 EOD reminder
            it_ref_line = (
                f"\n日内参考：{it_res['anchor_source']} {it_res['anchor_price']} · 买入区间 {it_res['t_buy_range']} · 卖出区间 {it_res['t_sell_range']}"
                if it_res
                else ""
            )
            t_sum = updated.get("t_summary") or {}
            hist_t_line = (
                f"\n历史做T：{t_sum['count']}次（胜 {t_sum['win_count']} 次，累计降本 {t_sum['total_profit']:+.2f}元）"
                if t_sum.get("count")
                else ""
            )
            for ot in evaluate_open_t_trades(updated, now_dt=now_dt):
                if ot.get("hit"):
                    h_alerts.append((
                        f"t_open_hit:{ot['id']}",
                        "做T接回" if ot["direction"] == "reverse" else "做T高抛",
                        f"{ot['label']} · {label}",
                        f"{ot['summary']}\n持仓均价 {updated['avg_cost']} · 浮盈亏 {pnl_pct:+.2f}%{it_ref_line}{hist_t_line}",
                        max(60, cooldown // 2),
                    ))
                elif ot.get("eod_warn"):
                    h_alerts.append((
                        f"t_open_eod:{ot['id']}:{now_dt.date().isoformat()}",
                        "做T尾盘提醒",
                        f"⏰ 尾盘做T未闭环 · {label}",
                        f"{ot['summary']}\n临近 15:00 收盘，请确认是否接回/高抛或留作减仓/加仓。{it_ref_line}{hist_t_line}",
                        24 * 60,
                    ))

            for rule_key, group, title, body, cd in h_alerts:
                if not self.store.can_alert_holding(updated["id"], rule_key, cd):
                    continue
                if pending_by_user is not None:
                    pending_by_user.setdefault(h_uid, []).append({
                        "group": group,
                        "title": title,
                        "body": body,
                        "symbol": updated["symbol"],
                        "name": label,
                        "mark_sent": lambda hid=updated["id"], rk=rule_key: self.store.mark_holding_alerted(hid, rk),
                    })
                else:
                    delivered, err_text = await self._deliver(
                        u_settings, title=title, body=body, group=group, level="timeSensitive"
                    )
                    self.store.mark_holding_alerted(updated["id"], rule_key)
                    self.store.record_history(
                        kind=group,
                        title=title,
                        body=body,
                        delivered=delivered,
                        error=err_text,
                        symbol=updated["symbol"],
                        name=label,
                        user_id=h_uid,
                    )
                triggered += 1

        return checked, triggered, errors

    async def _run_strategies(
        self,
        item,
        label,
        quote: Quote,
        bars,
        snap,
        settings,
        *,
        user_id: int = 1,
        pending_by_user: dict[int, list[dict]] | None = None,
    ) -> int:
        count = 0
        clean_label = _clean_name(label)
        sign = "+" if quote.change_pct >= 0 else ""
        currency = f" {quote.currency}" if quote.currency else ""
        price_line = f"现价 {quote.price}{currency} ({sign}{quote.change_pct:.2f}%) · 标的 {item['symbol']}"
        summary_text = plain_summary(quote, snap)
        snap_text = snapshot_line(snap)
        tech_block = f"【技术参考】\n{snap_text}" if snap_text else ""
        for rule in self.store.list_rules(item["id"]):
            if not rule["enabled"] or rule["template"] not in TEMPLATES:
                continue
            tpl = TEMPLATES[rule["template"]]
            start = _strategy_start_index(bars, rule["created_at"], self.tz) if tpl.stateful else 0
            try:
                fired = live_signals(rule["template"], bars, rule["params"], start)
            except Exception:
                continue
            for sig in fired:
                last_date, fired_at = self.store.rule_fired_on(rule["id"], sig["key"])
                if last_date == sig["date"]:
                    continue  # already notified for this bar
                if time.time() - fired_at < rule["cooldown_minutes"] * 60:
                    continue
                title = f"{sig['emoji']} {clean_label} {tpl.name}·{sig['label']}"
                header = f"{price_line}\n触发：{sig['detail']}" if sig.get("detail") else price_line
                body = "\n\n".join(x for x in (header, summary_text, tech_block) if x)
                if pending_by_user is not None:
                    pending_by_user.setdefault(user_id, []).append({
                        "group": "策略信号",
                        "title": title,
                        "body": body,
                        "item_id": item["id"],
                        "symbol": item["symbol"],
                        "name": clean_label,
                        "mark_sent": lambda rid=rule["id"], sk=sig["key"], sd=sig["date"], sl=sig["label"]: self.store.mark_rule_fired(rid, sk, sd, sl),
                    })
                else:
                    delivered, err_text = await self._deliver(
                        settings, title=title, body=body, group="策略信号", level="timeSensitive"
                    )
                    self.store.mark_rule_fired(rule["id"], sig["key"], sig["date"], sig["label"])
                    self.store.record_history(
                        kind="策略信号", title=title, body=body, delivered=delivered, error=err_text,
                        item_id=item["id"], symbol=item["symbol"], name=clean_label, user_id=user_id,
                    )
                count += 1
        return count

    async def check_scheduled_digest(self, now_dt: datetime | None = None) -> bool:
        now_dt = now_dt or datetime.now(self.tz)
        synced_holidays = self.store.get_synced_holidays()
        any_sent = False

        for user in self.store.list_users():
            if not user["enabled"]:
                continue
            uid = user["id"]
            settings = self.store.get_settings(self.config.default_bark_url, user_id=uid)
            if not settings.get("digest_enabled") or not settings.get("bark_url"):
                continue
            skip_holidays = bool(settings.get("skip_digest_on_holidays", True))
            if skip_holidays:
                custom_holidays = settings.get("custom_holidays")
                active_markets = {
                    i["market"] for i in self.store.list_items(user_id=uid) if i["enabled"]
                } or {"cn"}
                today = now_dt.date()
                if not any(is_trading_day(m, today, custom_holidays, synced_holidays) for m in active_markets):
                    continue
            for hhmm in settings.get("digest_times") or []:
                try:
                    hh, mm = (int(x) for x in hhmm.split(":"))
                except ValueError:
                    continue
                scheduled = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if not (timedelta(0) <= now_dt - scheduled < timedelta(minutes=DIGEST_WINDOW_MINUTES)):
                    continue
                slot = f"{uid}:{now_dt.date().isoformat()} {hhmm}"
                if self.store.digest_sent(slot):
                    continue
                self.store.mark_digest_sent(slot)
                try:
                    await self.send_digest(user_id=uid, trading_only=skip_holidays, now_dt=now_dt)
                    any_sent = True
                except Exception as exc:
                    self.store.record_history(
                        kind="每日简报",
                        title="📊 每日简报发送失败",
                        body=str(exc),
                        delivered=False,
                        error=str(exc),
                        user_id=uid,
                    )
                break
        return any_sent

    async def send_digest(
        self,
        *,
        user_id: int = 1,
        trading_only: bool = False,
        now_dt: datetime | None = None,
    ) -> dict:
        uid = int(user_id)
        settings = self.store.get_settings(self.config.default_bark_url, user_id=uid)
        bark_url = settings.get("bark_url", "")
        if not bark_url:
            raise ValueError("尚未配置 Bark 推送地址")
        now_dt = now_dt or datetime.now(self.tz)

        all_enabled = [i for i in self.store.list_items(user_id=uid) if i["enabled"]]
        if not all_enabled:
            raise ValueError("当前没有已启用的自选标的")

        skipped_labels: list[str] = []
        target_markets: set[str] | None = None
        if trading_only:
            today = now_dt.date()
            custom_holidays = settings.get("custom_holidays")
            synced_holidays = self.store.get_synced_holidays()
            enabled_markets = {i["market"] for i in all_enabled}
            open_markets = {
                m for m in enabled_markets if is_trading_day(m, today, custom_holidays, synced_holidays)
            }
            if not open_markets:
                raise ValueError("今日所有自选标的所属市场均休市")
            closed_markets = [m for m in MARKETS if m in enabled_markets and m not in open_markets]
            for m in closed_markets:
                short = MARKETS.get(m, m).split(" / ")[0]
                h_name = get_holiday_name(m, today, custom_holidays, synced_holidays)
                skipped_labels.append(f"{short}({h_name})" if h_name else f"{short}(休市)")
            target_markets = open_markets

        await self.run_cycle(force=True, now_dt=now_dt, markets=target_markets, user_id=uid)
        items = [
            i for i in self.store.list_items(user_id=uid)
            if i["enabled"] and (target_markets is None or i["market"] in target_markets)
        ]
        if not items:
            raise ValueError("当前没有可推送的自选标的")

        title = f"📊 行情与估值简报 ({now_dt.strftime('%m-%d %H:%M')})"
        body = format_digest_body(items)
        if skipped_labels:
            body += f"\n\n⏸ 已跳过今日休市：{'、'.join(skipped_labels)}"
        await self.notifier.send(
            bark_url,
            title=title,
            body=body,
            group="每日简报",
            level="active",
            sound=settings.get("bark_sound", "minuet"),
            icon=settings.get("bark_icon", ""),
        )
        return self.store.record_history(
            kind="每日简报", title=title, body=body, delivered=True, user_id=uid
        )

    def _annotate_in_watchlist(self, rows: list[dict], *, user_id: int = 1) -> list[dict]:
        watch_keys = {
            (i["symbol"].upper(), i["market"])
            for i in self.store.list_items(user_id=user_id)
        }
        out = []
        for r in rows:
            copy = dict(r)
            copy["in_watchlist"] = (r["symbol"].upper(), r["market"]) in watch_keys
            out.append(copy)
        return out

    def get_cached_recommendations(self, *, user_id: int = 1) -> dict:
        return {
            "scanned_at": self.last_rec_at,
            "categories": DISCOVERY_CATEGORIES,
            "universe_size": len(DISCOVERY_UNIVERSE),
            "items": self._annotate_in_watchlist(self.last_recommendations, user_id=user_id),
        }

    async def scan_recommendations(self, force: bool = False, *, user_id: int = 1) -> dict:
        async with self._rec_lock:
            now = time.time()
            if not force and self.last_recommendations and (now - self.last_rec_at) < 900:
                return self.get_cached_recommendations(user_id=user_id)

            sem = asyncio.Semaphore(4)

            async def _eval_one(cand: dict) -> dict:
                async with sem:
                    row = {
                        "symbol": cand["symbol"],
                        "market": cand["market"],
                        "name": cand["name"],
                        "category": cand["category"],
                        "category_name": DISCOVERY_CATEGORIES.get(cand["category"], cand["category"]),
                        "val_low_pct": cand.get("val_low_pct", 20),
                        "val_high_pct": cand.get("val_high_pct", 80),
                        "price": None,
                        "change_pct": None,
                        "currency": "",
                        "percentile": None,
                        "indicators": {},
                        "recommendation": score_item(None, None, None),
                        "error": "",
                    }
                    try:
                        quote = await self.fetcher(self.client, cand["symbol"], cand["market"])
                        bars = await self.history.get_bars(cand["symbol"], cand["market"])
                        eff_bars = merge_live_bar(bars, quote) if bars else []
                        closes = [b.close for b in eff_bars]
                        percentile = compute_percentile(quote.price, closes) if closes else None
                        snap = indicators.snapshot(eff_bars) if eff_bars else {}
                        row["price"] = quote.price
                        row["change_pct"] = quote.change_pct
                        row["currency"] = quote.currency
                        row["percentile"] = percentile
                        row["indicators"] = snap
                        row["recommendation"] = score_item(percentile, snap, quote.change_pct)
                    except Exception as exc:
                        row["error"] = str(exc)
                    return row

            rows = await asyncio.gather(*(_eval_one(c) for c in DISCOVERY_UNIVERSE))
            rows.sort(
                key=lambda r: (
                    r["recommendation"]["score"] is not None,
                    r["recommendation"]["score"] if r["recommendation"]["score"] is not None else -1,
                ),
                reverse=True,
            )
            self.last_recommendations = rows
            self.last_rec_at = time.time()
            return self.get_cached_recommendations(user_id=user_id)

    async def push_recommendations(self, top_n: int = 5, *, user_id: int = 1) -> dict:
        uid = int(user_id)
        settings = self.store.get_settings(self.config.default_bark_url, user_id=uid)
        bark_url = settings.get("bark_url", "")
        if not bark_url:
            raise ValueError("尚未配置 Bark 推送地址")
        data = await self.scan_recommendations(force=False, user_id=uid)
        title, body = format_recommendations_push(data["items"], top_n=max(1, min(10, int(top_n))))
        await self.notifier.send(
            bark_url,
            title=title,
            body=body,
            group="机会推荐",
            level="active",
            sound=settings.get("bark_sound", "minuet"),
            icon=settings.get("bark_icon", ""),
        )
        return self.store.record_history(
            kind="机会推荐", title=title, body=body, delivered=True, user_id=uid
        )

    def get_cached_fund_rotation(self, *, user_id: int = 1) -> dict:
        return {
            "scanned_at": self.last_fund_rot_at,
            "universe_size": len(FUND_ROTATION_UNIVERSE),
            "defensive_mode": self.last_fund_rotation.get("defensive_mode", False),
            "advice": self.last_fund_rotation.get("advice", ""),
            "items": self._annotate_in_watchlist(
                self.last_fund_rotation.get("items") or [], user_id=user_id
            ),
        }

    async def scan_fund_rotation(self, force: bool = False, *, user_id: int = 1) -> dict:
        async with self._fund_rot_lock:
            now = time.time()
            if not force and self.last_fund_rotation.get("items") and (now - self.last_fund_rot_at) < 900:
                return self.get_cached_fund_rotation(user_id=user_id)

            sem = asyncio.Semaphore(4)

            async def _eval_fund(cand: dict) -> dict:
                async with sem:
                    row = {
                        "symbol": cand["symbol"],
                        "market": "fund",
                        "name": cand["name"],
                        "role": cand["role"],
                        "defensive": bool(cand.get("defensive")),
                        "price": None,
                        "change_pct": None,
                        "percentile": None,
                        "ret_20d": None,
                        "ret_60d": None,
                        "vol_20d": None,
                        "momentum_score": None,
                        "above_ma20": None,
                        "ma250_dev": None,
                        "dca_mult": 1.0,
                        "dca_label": "常规 1.0x",
                        "error": "",
                    }
                    try:
                        quote = await self.fetcher(self.client, cand["symbol"], "fund")
                        bars = await self.history.get_bars(cand["symbol"], "fund")
                        eff_bars = merge_live_bar(bars, quote) if bars else []
                        closes = [b.close for b in eff_bars]
                        metrics = evaluate_fund_metrics(closes)
                        row.update(metrics)
                        row["price"] = quote.price
                        row["change_pct"] = quote.change_pct
                        row["percentile"] = compute_percentile(quote.price, closes[-1250:]) if closes else None
                    except Exception as exc:
                        row["error"] = str(exc)
                    return row

            rows = await asyncio.gather(*(_eval_fund(c) for c in FUND_ROTATION_UNIVERSE))
            self.last_fund_rotation = rank_fund_rotation(rows, top_n=2)
            self.last_fund_rot_at = time.time()
            return self.get_cached_fund_rotation(user_id=user_id)

    async def push_fund_rotation(self, *, user_id: int = 1) -> dict:
        uid = int(user_id)
        settings = self.store.get_settings(self.config.default_bark_url, user_id=uid)
        bark_url = settings.get("bark_url", "")
        if not bark_url:
            raise ValueError("尚未配置 Bark 推送地址")
        data = await self.scan_fund_rotation(force=False, user_id=uid)
        title, body = format_fund_rotation_push(data)
        await self.notifier.send(
            bark_url,
            title=title,
            body=body,
            group="基金轮动",
            level="active",
            sound=settings.get("bark_sound", "minuet"),
            icon=settings.get("bark_icon", ""),
        )
        return self.store.record_history(
            kind="基金轮动", title=title, body=body, delivered=True, user_id=uid
        )
