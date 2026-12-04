"""Background polling, alert evaluation, cooldown enforcement, and daily digest."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import math
import time

import httpx

from . import indicators
from .history import HistoryService, merge_live_bar
from .notifier import BarkNotifier
from .providers import Quote, compute_percentile, fetch_bars, fetch_quote
from .strategies import TEMPLATES, live_signals

DIGEST_WINDOW_MINUTES = 15


def is_market_open(market: str, now_dt: datetime) -> bool:
    """Return True if the given market is currently in or near active trading hours (Beijing time)."""
    wd = now_dt.weekday()  # 0=Mon .. 6=Sun
    hhmm = now_dt.hour * 100 + now_dt.minute
    if market == "cn":
        if wd >= 5:
            return False
        return (915 <= hhmm <= 1135) or (1255 <= hhmm <= 1505)
    if market == "hk":
        if wd >= 5:
            return False
        return (915 <= hhmm <= 1205) or (1255 <= hhmm <= 1610)
    if market == "us":
        # Covers both daylight and standard time (21:00 - 05:10 Beijing time).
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


_MACD_LABELS = {
    "金叉区·零轴上": "金叉·零轴上(强势偏多)",
    "金叉区·零轴下": "金叉·零轴下(水下反弹)",
    "死叉区·零轴上": "死叉·零轴上(高位回调)",
    "死叉区·零轴下": "死叉·零轴下(弱势偏空)",
}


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

    return f"总结：{'，'.join(parts)}；{advice}"


def evaluate_rules(
    item: dict, quote: Quote, snap: dict | None = None
) -> tuple[list[tuple[str, str, str, str]], int | None]:
    """Evaluate all configured alert rules for an item.

    Returns (alerts, new_grid_level), where each alert is (rule_key, group, title, body).
    """
    alerts: list[tuple[str, str, str, str]] = []
    label = item["name"] or quote.name or item["symbol"]
    sign = "+" if quote.change_pct >= 0 else ""
    price_line = f"现价 {quote.price} {quote.currency}（{sign}{quote.change_pct:.2f}%）".strip()
    summary = price_line
    if quote.percentile is not None:
        summary += f" · 5年分位 {quote.percentile:.1f}%"
    if quote.pe is not None:
        summary += f" · PE {quote.pe:.2f}"

    if item["price_above"] is not None and quote.price >= item["price_above"]:
        alerts.append((
            "price_above",
            "价格预警",
            f"📈 {label} 突破目标价 {item['price_above']}",
            f"{summary}\n标的：{item['symbol']}",
        ))

    if item["price_below"] is not None and quote.price <= item["price_below"]:
        alerts.append((
            "price_below",
            "价格预警",
            f"📉 {label} 跌破目标价 {item['price_below']}",
            f"{summary}\n标的：{item['symbol']}",
        ))

    if item["change_pct_above"] is not None and quote.change_pct >= item["change_pct_above"]:
        alerts.append((
            "change_pct_above",
            "价格预警",
            f"🚀 {label} 单日大涨 {sign}{quote.change_pct:.2f}%",
            f"{summary}（阈值 ≥ +{item['change_pct_above']}%）",
        ))

    if item["change_pct_below"] is not None and quote.change_pct <= item["change_pct_below"]:
        alerts.append((
            "change_pct_below",
            "价格预警",
            f"⚠️ {label} 单日大跌 {sign}{quote.change_pct:.2f}%",
            f"{summary}（阈值 ≤ {item['change_pct_below']}%）",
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
                f"{summary}\n基准价 {item['grid_base']}，步长 {item['grid_step_pct']}%",
            ))

    if quote.percentile is not None:
        if item["val_low_pct"] is not None and quote.percentile <= item["val_low_pct"]:
            alerts.append((
                "val_low_pct",
                "价格温度",
                f"🧊 {label} 处于近5年低位（{quote.percentile:.1f}%）",
                f"{price_line} · 低于近5年{100.0 - quote.percentile:.1f}%的时候（低位线 ≤ {item['val_low_pct']}%）",
            ))
        if item["val_high_pct"] is not None and quote.percentile >= item["val_high_pct"]:
            alerts.append((
                "val_high_pct",
                "价格温度",
                f"🔥 {label} 处于近5年高位（{quote.percentile:.1f}%）",
                f"{price_line} · 高于近5年{quote.percentile:.1f}%的时候（高位线 ≥ {item['val_high_pct']}%）",
            ))

    if alerts:
        summary_text = plain_summary(quote, snap)
        snap_text = snapshot_line(snap) if snap else ""
        extra_lines = []
        if summary_text:
            extra_lines.append(summary_text)
        if snap_text:
            extra_lines.append(f"--- 技术参考 ---\n{snap_text}")
        if extra_lines:
            suffix = "\n" + "\n".join(extra_lines)
            alerts = [
                (rule_key, group, title, body + suffix)
                for rule_key, group, title, body in alerts
            ]

    return alerts, new_grid_level


def snapshot_line(snap: dict) -> str:
    if not snap:
        return ""
    lines = []

    row1 = []
    if snap.get("trend"):
        row1.append(f"趋势 {snap['trend']}")
    if snap.get("rsi14") is not None:
        rsi = snap["rsi14"]
        row1.append(f"RSI14 {rsi:.1f}({_rsi_tag(rsi)})")
    if snap.get("macd_state"):
        macd_txt = _MACD_LABELS.get(snap["macd_state"], snap["macd_state"])
        row1.append(f"MACD {macd_txt}")
    if row1:
        lines.append(" · ".join(row1))

    row2 = []
    if snap.get("boll_pct_b") is not None:
        boll = snap["boll_pct_b"]
        row2.append(f"布林%B {boll:.1f}%({_boll_tag(boll)})")
    if snap.get("atr_pct") is not None:
        row2.append(f"日均波幅 {snap['atr_pct']:.2f}%")
    if snap.get("drawdown_52w") is not None:
        row2.append(f"距52周高 {snap['drawdown_52w']:.2f}%")
    if row2:
        lines.append(" · ".join(row2))

    row3 = []
    if snap.get("ma20") is not None and snap.get("ma60") is not None:
        row3.append(f"MA20/60 {_fmt_num(snap['ma20'])}/{_fmt_num(snap['ma60'])}")
    if snap.get("kdj_j") is not None:
        kdj_j = snap["kdj_j"]
        row3.append(f"KDJ·J {kdj_j:.1f}({_kdj_tag(kdj_j)})")
    if snap.get("adx14") is not None:
        adx_val = snap["adx14"]
        adx_str = f"{adx_val:.0f}" if float(adx_val).is_integer() else f"{adx_val:.1f}"
        row3.append(f"ADX {adx_str}({_adx_tag(adx_val)})")
    if row3:
        lines.append(" · ".join(row3))

    return "\n".join(lines)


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
    def __init__(self, store, config, client: httpx.AsyncClient, fetcher=fetch_quote, bars_fetcher=fetch_bars):
        self.store = store
        self.config = config
        self.client = client
        self.fetcher = fetcher
        self.notifier = BarkNotifier(client)
        self.history = HistoryService(store, client, bars_fetcher=bars_fetcher)
        self.tz = timezone(timedelta(hours=config.timezone_offset_hours))
        self.task: asyncio.Task | None = None
        self.last_run_at: float = 0.0
        self._lock = asyncio.Lock()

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
                await self.run_cycle(force=False)
                await self.check_scheduled_digest()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            settings = self.store.get_settings(self.config.default_bark_url)
            interval = max(15, int(settings.get("poll_interval_seconds") or self.config.poll_interval_seconds))
            await asyncio.sleep(interval)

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

    async def run_cycle(self, *, force: bool = False) -> dict:
        async with self._lock:
            return await self._run_cycle(force)

    async def _run_cycle(self, force: bool) -> dict:
        settings = self.store.get_settings(self.config.default_bark_url)
        respect_hours = bool(settings.get("respect_market_hours", True))
        now_dt = datetime.now(self.tz)
        checked = triggered = errors = 0

        for item in self.store.list_items():
            if not item["enabled"]:
                continue
            if not force and respect_hours and not is_market_open(item["market"], now_dt):
                continue
            checked += 1
            try:
                quote = await self.fetcher(self.client, item["symbol"], item["market"])
            except Exception as exc:
                errors += 1
                self.store.update_quote(item["id"], error=f"{type(exc).__name__}: {exc}")
                continue

            try:
                cached = await self.history.get_bars(item["symbol"], item["market"])
            except Exception:
                cached = []
            bars = merge_live_bar(cached, quote)
            if quote.percentile is None and len(bars) >= 10:
                quote.percentile = compute_percentile(quote.price, [b.close for b in bars[-1250:]])
            snap = indicators.snapshot(bars) if bars else {}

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
                delivered, err_text = await self._deliver(
                    settings, title=title, body=body, group=group, level="timeSensitive"
                )
                self.store.mark_notified(item["id"], rule_key)
                self.store.record_history(
                    kind=group, title=title, body=body, delivered=delivered, error=err_text,
                    item_id=item["id"], symbol=item["symbol"], name=label,
                )
                triggered += 1

            # Strategy rules: edge-triggered (once per bar per signal) + cooldown.
            if len(bars) >= 3:
                triggered += await self._run_strategies(item, label, quote, bars, snap, settings)

        self.last_run_at = time.time()
        return {"checked": checked, "triggered": triggered, "errors": errors}

    async def _run_strategies(self, item, label, quote: Quote, bars, snap, settings) -> int:
        count = 0
        sign = "+" if quote.change_pct >= 0 else ""
        summary = f"现价 {quote.price} {quote.currency}（{sign}{quote.change_pct:.2f}%）".strip()
        summary_text = plain_summary(quote, snap)
        snap_text = snapshot_line(snap)
        tech_block = f"--- 技术参考 ---\n{snap_text}" if snap_text else ""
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
                title = f"{sig['emoji']} {label} {tpl.name}·{sig['label']}"
                body = "\n".join(x for x in (summary, sig["detail"], summary_text, tech_block, f"标的：{item['symbol']}") if x)
                delivered, err_text = await self._deliver(
                    settings, title=title, body=body, group="策略信号", level="timeSensitive"
                )
                self.store.mark_rule_fired(rule["id"], sig["key"], sig["date"], sig["label"])
                self.store.record_history(
                    kind="策略信号", title=title, body=body, delivered=delivered, error=err_text,
                    item_id=item["id"], symbol=item["symbol"], name=label,
                )
                count += 1
        return count

    async def check_scheduled_digest(self):
        settings = self.store.get_settings(self.config.default_bark_url)
        if not settings.get("digest_enabled") or not settings.get("bark_url"):
            return
        now_dt = datetime.now(self.tz)
        for hhmm in settings.get("digest_times") or []:
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
            except ValueError:
                continue
            scheduled = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if not (timedelta(0) <= now_dt - scheduled < timedelta(minutes=DIGEST_WINDOW_MINUTES)):
                continue
            slot = f"{now_dt.date().isoformat()} {hhmm}"
            if self.store.digest_sent(slot):
                continue
            self.store.mark_digest_sent(slot)
            await self.send_digest()
            return

    async def send_digest(self) -> dict:
        settings = self.store.get_settings(self.config.default_bark_url)
        bark_url = settings.get("bark_url", "")
        if not bark_url:
            raise ValueError("尚未配置 Bark 推送地址")
        await self.run_cycle(force=True)
        items = [i for i in self.store.list_items() if i["enabled"]]
        if not items:
            raise ValueError("当前没有已启用的自选标的")

        lines = []
        for item in items[:20]:
            label = item["name"] or item["symbol"]
            if item["last_price"] is None:
                lines.append(f"• {label}：暂无行情")
                continue
            pct = item["last_change_pct"] or 0.0
            sign = "+" if pct >= 0 else ""
            extra = f" | 分位{item['last_percentile']:.0f}%" if item["last_percentile"] is not None else ""
            try:
                snap = json.loads(item.get("last_indicators") or "{}")
            except ValueError:
                snap = {}
            if snap.get("trend"):
                extra += f" | {snap['trend']}"
            if snap.get("rsi14") is not None:
                extra += f" RSI{snap['rsi14']:.0f}"
            lines.append(f"• {label}：{item['last_price']}（{sign}{pct:.2f}%{extra}）")

        title = f"📊 行情与估值简报 ({datetime.now(self.tz).strftime('%m-%d %H:%M')})"
        body = "\n".join(lines)
        await self.notifier.send(
            bark_url,
            title=title,
            body=body,
            group="每日简报",
            level="active",
            sound=settings.get("bark_sound", "minuet"),
            icon=settings.get("bark_icon", ""),
        )
        return self.store.record_history(kind="每日简报", title=title, body=body, delivered=True)
