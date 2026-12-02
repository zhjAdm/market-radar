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


def evaluate_rules(item: dict, quote: Quote) -> tuple[list[tuple[str, str, str, str]], int | None]:
    """Evaluate all configured alert rules for an item.

    Returns (alerts, new_grid_level), where each alert is (rule_key, group, title, body).
    """
    alerts: list[tuple[str, str, str, str]] = []
    label = item["name"] or quote.name or item["symbol"]
    sign = "+" if quote.change_pct >= 0 else ""
    summary = f"现价 {quote.price} {quote.currency}（{sign}{quote.change_pct:.2f}%）".strip()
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
                "估值温度",
                f"🧊 {label} 进入低估区（分位 {quote.percentile:.1f}%）",
                f"{summary}（低估线 ≤ {item['val_low_pct']}%）",
            ))
        if item["val_high_pct"] is not None and quote.percentile >= item["val_high_pct"]:
            alerts.append((
                "val_high_pct",
                "估值温度",
                f"🔥 {label} 进入高估区（分位 {quote.percentile:.1f}%）",
                f"{summary}（高估线 ≥ {item['val_high_pct']}%）",
            ))

    return alerts, new_grid_level


def snapshot_line(snap: dict) -> str:
    if not snap:
        return ""
    bits = []
    if snap.get("trend"):
        bits.append(f"趋势 {snap['trend']}")
    if snap.get("rsi14") is not None:
        bits.append(f"RSI {snap['rsi14']:.0f}")
    if snap.get("macd_state"):
        bits.append(f"MACD {snap['macd_state']}")
    if snap.get("atr_pct") is not None:
        bits.append(f"ATR {snap['atr_pct']:.2f}%")
    if snap.get("drawdown_52w") is not None:
        bits.append(f"距52周高 {snap['drawdown_52w']:.1f}%")
    return " · ".join(bits)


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

            alerts, new_grid_level = evaluate_rules(item, quote)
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
        snap_text = snapshot_line(snap)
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
                body = "\n".join(x for x in (summary, sig["detail"], snap_text, f"标的：{item['symbol']}") if x)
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
