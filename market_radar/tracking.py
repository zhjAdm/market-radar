"""User-scoped monitoring, portfolio history and fixed-horizon signal reviews."""
from datetime import date, datetime, timedelta
import json
import math
from zoneinfo import ZoneInfo

from .holidays import is_trading_day, market_trade_date
from .providers import CN_TZ


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS research_days(
            uid INTEGER REFERENCES users(id) ON DELETE CASCADE, symbol TEXT, market TEXT, day TEXT,
            recorded REAL, price REAL, direction TEXT, studies TEXT, first_day TEXT, bars INTEGER,
            change5 REAL, change20 REAL, PRIMARY KEY(uid,symbol,market,day));
        CREATE TABLE IF NOT EXISTS quote_health(
            uid INTEGER REFERENCES users(id) ON DELETE CASCADE, symbol TEXT, market TEXT,
            source TEXT, trade_date TEXT, quote_time TEXT, estimated INTEGER, fetched REAL,
            status TEXT, attempts INTEGER, failures INTEGER, last_ok REAL,
            PRIMARY KEY(uid,symbol,market));
        CREATE TABLE IF NOT EXISTS portfolio_days(
            uid INTEGER REFERENCES users(id) ON DELETE CASCADE, currency TEXT, day TEXT,
            value REAL, profit REAL, positions TEXT, PRIMARY KEY(uid,currency,day));
        CREATE TABLE IF NOT EXISTS paper_accounts(
            id INTEGER PRIMARY KEY, uid INTEGER REFERENCES users(id) ON DELETE CASCADE,
            symbol TEXT, market TEXT, template TEXT, params TEXT, started TEXT,
            initial REAL, fee REAL, slip REAL, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS paper_days(
            account INTEGER REFERENCES paper_accounts(id) ON DELETE CASCADE, day TEXT,
            cash REAL, units REAL, equity REAL, benchmark REAL, pending TEXT,
            side TEXT, price REAL, benchmark_units REAL, PRIMARY KEY(account,day));
    """)


def quality(quote, market, now, custom=None, synced=None):
    if quote is None or not math.isfinite(quote.price) or quote.price <= 0:
        return "error"
    if not quote.date:
        return "unknown"
    try:
        day = date.fromisoformat(quote.date)
    except ValueError:
        return "unknown"
    now = now.replace(tzinfo=CN_TZ) if now.tzinfo is None else now.astimezone(CN_TZ)
    expected = market_trade_date(market, now)
    if market == "us":
        expected = now.astimezone(ZoneInfo("America/New_York")).date()
    if day > expected:
        return "future"
    if market in ("cn", "hk", "us") and quote.quote_time:
        try:
            raw = quote.quote_time
            if len(raw) == 14 and raw.isdigit() and market in ("cn", "hk"):
                stamped = datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=CN_TZ)
            else:
                stamped = datetime.fromisoformat(raw)
        except ValueError:
            stamped = None
        if stamped and stamped.tzinfo:
            age = (now - stamped).total_seconds()
            if age < -300:
                return "future"
            zone = ZoneInfo("America/New_York") if market == "us" else CN_TZ
            local = now.astimezone(zone)
            minute = local.hour * 60 + local.minute
            close = 900 if market == "cn" else 960
            session = 570 <= minute < close
            if market != "us" and (690 if market == "cn" else 720) <= minute < 780:
                session = False
            if session and age > 1800 and is_trading_day(market, local.date(), custom, synced):
                return "stale"
    if market == "fund" and not quote.estimated:
        # A confirmed NAV can legitimately refer to the preceding trading day.
        expected -= timedelta(days=1)
    for _ in range(31):
        if is_trading_day(market, expected, custom, synced):
            break
        expected -= timedelta(days=1)
    return "stale" if day < expected else "ok"


def observe(db, owner, quote, now, custom=None, synced=None):
    status = quality(quote, owner["market"], now, custom, synced)
    ts = now.timestamp()
    failed = int(status != "ok")
    with db:
        db.execute("""
            INSERT INTO quote_health VALUES(?,?,?,?,?,?,?,?,?,1,?,?)
            ON CONFLICT(uid,symbol,market) DO UPDATE SET
              source=excluded.source,trade_date=excluded.trade_date,quote_time=excluded.quote_time,
              estimated=excluded.estimated,fetched=excluded.fetched,status=excluded.status,
              attempts=attempts+1,failures=failures+excluded.failures,
              last_ok=COALESCE(excluded.last_ok,last_ok)
        """, (owner["user_id"], owner["symbol"], owner["market"], getattr(quote, "source", ""),
              getattr(quote, "date", None), getattr(quote, "quote_time", ""), int(bool(quote and quote.estimated)),
              ts, status, failed, ts if status == "ok" else None))
    return status


def portfolio(store, uid):
    groups = {}
    for h in store.list_holdings(user_id=uid):
        currency = h.get("last_currency") or {"us": "USD", "hk": "HKD", "fund": "CNY", "cn": "CNY"}.get(h["market"], "未知")
        g = groups.setdefault(currency, dict(currency=currency, value=0, realized=0, unrealized=0,
                                             missing=0, positions=[], cost=0))
        qty = avg = realized = 0.0
        for t in store._holding_txns_asc(h["id"]):
            amount = t["shares"]
            if t["side"] == "buy":
                avg = (qty * avg + amount * t["price"]) / (qty + amount)
                qty += amount
            elif t["side"] == "sell":
                sold = min(qty, amount)
                realized += sold * (t["price"] - avg)
                qty -= sold
        # Closed T trades reduce stored cost. Rebuild buy/sell cost separately so
        # their profit is counted once even after the position is fully sold.
        t_gain = (h.get("t_summary") or {}).get("total_profit") or 0
        g["realized"] += realized + t_gain
        if h["shares"] <= 0:
            continue
        if not h["last_price"] or h.get("last_error"):
            g["missing"] += 1
            continue
        g["value"] += h["market_value"]
        cost = round(avg * qty, 2) if t_gain and abs(qty - h["shares"]) < 0.0001 else h["cost_amount"]
        pnl = round(h["market_value"] - cost, 2)
        g["cost"] += cost
        g["unrealized"] += pnl
        g["positions"].append(dict(id=h["id"], symbol=h["symbol"], name=h["name"],
                                   value=h["market_value"], pnl=pnl, shares=h["shares"]))
    for g in groups.values():
        for key in ("cost", "value", "realized", "unrealized"):
            g[key] = round(g[key], 2)
        g["profit"] = round(g["realized"] + g["unrealized"], 2)
        for pos in g["positions"]:
            pos["weight"] = round(100 * pos["value"] / g["value"], 2) if g["value"] else 0
        g["positions"].sort(key=lambda p: -p["value"])
    return list(groups.values())


def capture(store, uid, day):
    with store.db:
        for g in portfolio(store, uid):
            if g["missing"]:
                continue
            store.db.execute("INSERT OR REPLACE INTO portfolio_days VALUES(?,?,?,?,?,?)",
                             (uid, g["currency"], day, g["value"], g["profit"], json.dumps(g["positions"])))


def history(db, uid, currency):
    # Chain only overlapping positions at prior close weights to neutralize trades.
    previous = {}
    nav = peak = 1.0
    worst = 0
    series = []
    for row in db.execute("SELECT * FROM portfolio_days WHERE uid=? AND currency=? ORDER BY day", (uid, currency)):
        current = {p["id"]: p for p in json.loads(row["positions"])}
        shared = previous.keys() & current.keys()
        base = sum(previous[k]["value"] for k in shared)
        if base:
            nav *= sum(current[k]["value"] / current[k]["shares"] * previous[k]["shares"] for k in shared) / base
        peak = max(nav, peak)
        worst = min(worst, nav / peak - 1)
        series.append(dict(day=row["day"], value=row["value"], profit=row["profit"], nav=round(nav, 6)))
        previous = current
    return dict(series=series, drawdown=round(100 * worst, 2), change=round(100 * (nav - 1), 2))


def exchange_day(market, ts):
    zone = ZoneInfo("America/New_York") if market == "us" else CN_TZ
    return datetime.fromtimestamp(ts, zone).date().isoformat()


def completed_bars(store, symbol, market, now):
    # Exclude current exchange day and any bar last fetched before its close.
    ts = min(now.timestamp(), store.bars_fetched_at(symbol, market))
    day = exchange_day(market, ts)
    local = datetime.fromtimestamp(ts, ZoneInfo("America/New_York") if market == "us" else CN_TZ)
    close_hour = {"cn": 15, "hk": 17, "us": 16, "fund": 23}.get(market, 24)
    return [b for b in store.load_bars(symbol, market, limit=3000)
            if b.date < day or (b.date == day and local.hour >= close_hour)]


def reviews(store, brain, uid, now):
    from .brain.store import evaluate_signal_outcome, action_direction
    rows, cache = [], {}
    for s in brain.list_signals(uid, 200):
        if s["guardrail_status"] not in ("approved", "adjusted") or not s["price_at_signal"]:
            continue
        key = s["symbol"], s["market"]
        if key not in cache:
            cache[key] = completed_bars(store, *key, now)
        bars = cache[key]
        day = exchange_day(s["market"], s["created_at"])
        prior = [b for b in bars if b.date < day]
        after = [b for b in bars if b.date > day]
        rule = None
        if len(prior) >= 20:
            rule = "buy" if prior[-1].close > sum(b.close for b in prior[-20:]) / 20 else "sell"
        row = dict(day=day, symbol=s["symbol"], market=s["market"], action=s["action"],
                   direction=action_direction(s["action"]), rule=rule, price=s["price_at_signal"])
        for horizon in (5, 20):
            if len(after) < horizon:
                continue
            bar = after[horizon - 1]
            ret, hit = evaluate_signal_outcome(s["action"], s["price_at_signal"], bar.close)
            rule_hit = None if not rule or ret is None or abs(ret) < 0.05 else int((ret > 0) == (rule == "buy"))
            row[str(horizon)] = dict(day=bar.date, change=ret, hit=hit, rule_hit=rule_hit)
        rows.append(row)
    summary = {}
    for h in ("5", "20"):
        valid = [r[h] for r in rows if r.get(h, {}).get("hit") is not None]
        paired = [v for v in valid if v["rule_hit"] is not None]
        summary[h] = dict(count=len(valid), hits=sum(v["hit"] for v in valid), paired=len(paired),
                          paired_hits=sum(v["hit"] for v in paired), rule_hits=sum(v["rule_hit"] for v in paired))
    usage = brain.db.execute("SELECT COUNT(*),COALESCE(SUM(total_tokens),0) FROM brain_runs WHERE user_id=?", (uid,)).fetchone()
    return dict(rows=rows, summary=summary, calls=usage[0], tokens=usage[1])
