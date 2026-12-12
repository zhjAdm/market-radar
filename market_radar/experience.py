"""Daily research journal. Keep observed decisions separate from simulated history."""
import asyncio
from collections import defaultdict
from datetime import date
import json
import math

from .backtest import run_backtest
from .strategies import TEMPLATES, normalize_params
from .tracking import completed_bars, exchange_day

DEFAULTS = ("ma_cross", "macd_cross", "rsi_reversal")
MIN_BARS = 120
WINDOW = 500


def universe(store, uid):
    rows = store.db.execute("""
        SELECT symbol,market FROM watchlist WHERE user_id=? AND enabled=1
        UNION SELECT symbol,market FROM holdings WHERE user_id=? AND shares>0 AND enabled=1
    """, (uid, uid))
    return {(r["symbol"], r["market"]) for r in rows}


def analyze(bars):
    studies, votes = [], set()
    for key in DEFAULTS:
        params = normalize_params(key, {})
        result = run_backtest(key, bars, params, horizons=(5, 20), fee_pct=0.05, slippage_bps=5)
        pair, tail = result["pair"], result["holdout"]
        signals = []
        for sig in result["signals"]:
            if sig["recent"] and sig["recent"][0]["date"] == bars[-1].date:
                votes.add(sig["side"])
                signals.append(sig["label"])
        studies.append(dict(template=key, name=TEMPLATES[key].name, params=params, signals=signals,
                            closed=pair["closed_trades"], change=pair["total_return"],
                            benchmark=pair["buy_hold"]["total_return"], drawdown=pair["max_drawdown"],
                            tail_excess=tail["excess_pct"], tail_closed=tail["closed_trades"]))
    # Do not pick a winner retrospectively. Conflicting signals remain neutral.
    direction = next(iter(votes)) if len(votes) == 1 else "mixed" if votes else "none"
    return direction, studies


def settle(db, uid, symbol, market, bars):
    positions = {b.date: i for i, b in enumerate(bars)}
    pending = db.execute("""
        SELECT day,price,change5,change20 FROM research_days
        WHERE uid=? AND symbol=? AND market=? AND change20 IS NULL
        ORDER BY day DESC LIMIT 21
    """, (uid, symbol, market)).fetchall()
    with db:
        for row in pending:
            i = positions.get(row["day"])
            if i is None or i + 5 >= len(bars):
                continue
            changes = [round((bars[i + n].close / row["price"] - 1) * 100, 4)
                       if i + n < len(bars) else None for n in (5, 20)]
            db.execute("""
                UPDATE research_days SET change5=COALESCE(change5,?),change20=COALESCE(change20,?)
                WHERE uid=? AND symbol=? AND market=? AND day=?
            """, (*changes, uid, symbol, market, row["day"]))


async def research(store, uid, symbol, market, now):
    bars = completed_bars(store, symbol, market, now)
    if not bars:
        return
    day = bars[-1].date
    key = (uid, symbol, market)
    if any(not math.isfinite(v) or v <= 0 for b in bars[-WINDOW:] for v in (b.open, b.close)):
        return
    settle(store.db, *key, bars)
    if len(bars) < MIN_BARS or store.db.execute(
        "SELECT 1 FROM research_days WHERE uid=? AND symbol=? AND market=? AND day=?", (*key, day)
    ).fetchone():
        return
    today = date.fromisoformat(exchange_day(market, now.timestamp()))
    if not 0 <= (today - date.fromisoformat(day)).days <= 7:
        return
    sample = bars[-WINDOW:]
    direction, studies = await asyncio.to_thread(analyze, sample)
    with store.db:
        store.db.execute("""
            INSERT OR IGNORE INTO research_days
            (uid,symbol,market,day,recorded,price,direction,studies,first_day,bars)
            SELECT ?,?,?,?,?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM users WHERE id=? AND enabled=1)
        """, (*key, day, now.timestamp(), sample[-1].close, direction,
              json.dumps(studies, ensure_ascii=False), sample[0].date, len(sample), uid))


def recall(db, uid, symbol, market):
    rows = db.execute("""
        SELECT day,price,direction,change5,change20 FROM research_days
        WHERE uid=? AND symbol=? AND market=? AND direction IN ('buy','sell')
        ORDER BY day DESC LIMIT 200
    """, (uid, symbol, market)).fetchall()
    groups = defaultdict(list)
    for row in rows:
        for horizon in (5, 20):
            change = row[f"change{horizon}"]
            if change is not None:
                groups[row["direction"], horizon].append(change)
    return summarize(groups, "rules")


def ai_lessons(rows):
    # Multiple intraday calls should not multiply a single day's evidence.
    grouped = defaultdict(lambda: defaultdict(list))
    seen = set()
    for row in reversed(rows):
        key = row["symbol"], row["market"]
        side = row["direction"]
        marker = key, row["day"], side
        if side not in ("buy", "sell") or marker in seen:
            continue
        seen.add(marker)
        for horizon in (5, 20):
            result = row.get(str(horizon))
            if result and result["hit"] is not None:
                grouped[key][side, horizon].append(result["change"])
    return {key: summarize(groups, "ai") for key, groups in grouped.items()}


def summarize(groups, source):
    lessons = []
    for (side, horizon), changes in sorted(groups.items()):
        sign = 1 if side == "buy" else -1
        hits = sum(c * sign > 0 for c in changes)
        lessons.append(dict(source=source, direction=side, bars=horizon, samples=len(changes), hits=hits,
                            mean_change_pct=round(sum(changes) / len(changes), 2),
                            worst_direction_pct=round(min(c * sign for c in changes), 2)))
    return lessons


def journal(store, uid, now, ai=None):
    items = []
    for symbol, market in sorted(universe(store, uid)):
        rows = store.db.execute("""
            SELECT * FROM research_days WHERE uid=? AND symbol=? AND market=? ORDER BY day DESC LIMIT 30
        """, (uid, symbol, market)).fetchall()
        bars = completed_bars(store, symbol, market, now)
        item = dict(symbol=symbol, market=market, available=len(bars), minimum=MIN_BARS,
                    last_bar=bars[-1].date if bars else None, lessons=recall(store.db, uid, symbol, market),
                    history=[], studies=[])
        item["lessons"].extend((ai or {}).get((symbol, market), []))
        if rows:
            latest = rows[0]
            item.update(day=latest["day"], direction=latest["direction"], bars=latest["bars"],
                        first_day=latest["first_day"], studies=json.loads(latest["studies"]))
            for row in rows:
                reasons = [name for s in json.loads(row["studies"]) for name in s["signals"]]
                item["history"].append(dict(day=row["day"], direction=row["direction"], price=row["price"],
                                            reasons=reasons, change5=row["change5"], change20=row["change20"]))
        items.append(item)
    return items
