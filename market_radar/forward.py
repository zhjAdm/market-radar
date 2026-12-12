"""Paper accounts use finalized daily bars only and never write to holdings."""
import asyncio
from datetime import datetime
import json
import logging
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import experience
from .backup import backup
from .backtest import fill_open
from .strategies import TEMPLATES, compute_events, is_template_applicable
from .tracking import capture, completed_bars, exchange_day, history, portfolio, reviews

log = logging.getLogger(__name__)


class PaperRequest(BaseModel):
    rule_id: int
    initial: float = Field(default=100000, gt=0, le=1e10)
    fee: float = Field(default=0.05, ge=0, le=1)
    slip: float = Field(default=5, ge=0, le=500)


def choices(store, uid):
    items = {i["id"]: i for i in store.list_items(user_id=uid)}
    for rule in store.list_rules(user_id=uid):
        item = items[rule["item_id"]]
        template = TEMPLATES.get(rule["template"])
        if not template or item["market"] not in ("cn", "hk", "us"):
            continue
        if not is_template_applicable(template.key, item["market"]):
            continue
        if {"buy", "sell"} <= {s.side for s in template.signals}:
            yield dict(rule_id=rule["id"], symbol=item["symbol"], market=item["market"],
                       template=template.key, name=template.name, params=rule["params"])


def advance(db, account, bars):
    last = db.execute("SELECT * FROM paper_days WHERE account=? ORDER BY day DESC LIMIT 1",
                      (account["id"],)).fetchone()
    cutoff = last["day"] if last else account["started"]
    if not bars or bars[-1].date <= cutoff:
        return
    cash, units, pending = (last["cash"], last["units"], last["pending"]) if last else (account["initial"], 0, "")
    tpl = TEMPLATES[account["template"]]
    start = next(i for i, b in enumerate(bars) if b.date > account["started"])
    events = compute_events(tpl.key, bars, json.loads(account["params"]), start)
    costs = account["fee"], account["slip"]
    # Keep benchmark units fixed even if past provider bars change.
    benchmark_units = last["benchmark_units"] if last else None
    with db:
        for i, bar in enumerate(bars):
            if bar.date <= cutoff or bar.open <= 0 or bar.close <= 0:
                continue
            if benchmark_units is None:
                _, benchmark_units, _ = fill_open(account["initial"], 0, "buy", bar.open, *costs)
            cash, units, px = fill_open(cash, units, pending, bar.open, *costs)
            side = pending if px else ""
            wanted = "sell" if units else "buy"
            pending = wanted if any(events[s.key][i] for s in tpl.signals if s.side == wanted) else ""
            db.execute("INSERT INTO paper_days VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (account["id"], bar.date, cash, units, cash + units * bar.close,
                        benchmark_units * bar.close, pending, side, px, benchmark_units))


def accounts(store, uid):
    result = []
    for row in store.db.execute("SELECT * FROM paper_accounts WHERE uid=? ORDER BY id DESC", (uid,)):
        a = dict(row)
        a["name"] = TEMPLATES[a["template"]].name
        days = [dict(r) for r in store.db.execute(
            "SELECT * FROM paper_days WHERE account=? ORDER BY day", (a["id"],))]
        a["days"] = days
        peak = a["initial"]
        worst = 0
        for d in days:
            peak = max(peak, d["equity"])
            worst = min(worst, d["equity"] / peak - 1)
        a["drawdown"] = round(worst * 100, 2)
        result.append(a)
    return result


async def refresh_tracking(app, uid, now, force=False):
    engine, store = app.state.engine, app.state.store
    capture(store, uid, now.date().isoformat())
    active = store.db.execute("SELECT * FROM paper_accounts WHERE uid=? AND active=1", (uid,)).fetchall()
    keys = {(a["symbol"], a["market"]) for a in active}
    for s in app.state.brain_store.list_signals(uid, 200):
        if now.timestamp() - s["created_at"] < 60 * 86400:
            keys.add((s["symbol"], s["market"]))
    assets = experience.universe(store, uid)
    for key in sorted(keys | assets):
        await engine.history.get_bars(*key, force=force)
        if key in assets:
            try:
                await experience.research(store, uid, *key, now)
            except Exception:
                log.exception("Automatic research failed for user %s, %s", uid, key)
    for a in active:
        # A manual refresh may race the worker or a stop request during HTTP I/O.
        current = store.db.execute("SELECT * FROM paper_accounts WHERE id=? AND uid=? AND active=1",
                                   (a["id"], uid)).fetchone()
        if current:
            advance(store.db, current, completed_bars(store, a["symbol"], a["market"], now))


async def maintenance(app):
    status = app.state.maintenance
    while True:
        now = datetime.now(app.state.engine.tz)
        if status.get("backup") != now.date().isoformat():
            try:
                await asyncio.to_thread(backup, app.state.config.data_dir, now.date())
                status["backup"] = now.date().isoformat()
                status.pop("backup_error", None)
            except Exception as exc:
                log.exception("Daily backup failed")
                status["backup_error"] = type(exc).__name__
        failed = 0
        for user in app.state.store.list_users():
            if user["enabled"]:
                try:
                    await refresh_tracking(app, user["id"], now)
                except Exception:
                    failed += 1
                    log.exception("Tracking failed for user %s", user["id"])
        status.update(last_tracking=time.time(), failed_users=failed)
        await asyncio.sleep(1800)


def tracking_router(require_auth):
    router = APIRouter(prefix="/api/tracking")

    @router.get("")
    async def overview(request: Request):
        user = require_auth(request)
        uid = user["id"]
        state = request.app.state
        store = state.store
        groups = portfolio(store, uid)
        for g in groups:
            g.update(history(store.db, uid, g["currency"]))
        quality = [dict(r) for r in store.db.execute("""
            SELECT * FROM quote_health WHERE uid=? AND (symbol,market) IN (
              SELECT symbol,market FROM watchlist WHERE user_id=?
              UNION SELECT symbol,market FROM holdings WHERE user_id=?)
            ORDER BY fetched DESC""", (uid, uid, uid))]
        now = datetime.now(state.engine.tz)
        review = reviews(store, state.brain_store, uid, now)
        return dict(portfolio=groups, quality=quality, last_cycle=state.engine.last_run_at,
                    maintenance=dict(state.maintenance, poll=state.engine.poll_status) if user["role"] == "admin" else None,
                    journal=experience.journal(store, uid, now, experience.ai_lessons(review["rows"])),
                    reviews=review,
                    choices=list(choices(store, uid)), accounts=accounts(store, uid))

    @router.post("/refresh")
    async def refresh(request: Request):
        uid = require_auth(request)["id"]
        await refresh_tracking(request.app, uid, datetime.now(request.app.state.engine.tz), force=True)
        return {"ok": True}

    @router.post("/paper")
    async def create(request: Request, body: PaperRequest):
        uid = require_auth(request)["id"]
        store = request.app.state.store
        rule = next((r for r in choices(store, uid) if r["rule_id"] == body.rule_id), None)
        if rule is None:
            raise HTTPException(400, "请选择自己的双向股票或 ETF 策略")
        with store.db:
            cur = store.db.execute("""
                INSERT INTO paper_accounts(uid,symbol,market,template,params,started,initial,fee,slip)
                VALUES(?,?,?,?,?,?,?,?,?)""", (uid, rule["symbol"], rule["market"], rule["template"],
                json.dumps(rule["params"]), exchange_day(rule["market"], time.time()),
                body.initial, body.fee, body.slip))
        return {"id": cur.lastrowid}

    @router.post("/paper/{account_id}/stop")
    async def stop(request: Request, account_id: int):
        uid = require_auth(request)["id"]
        db = request.app.state.store.db
        with db:
            if not db.execute("UPDATE paper_accounts SET active=0 WHERE uid=? AND id=?", (uid, account_id)).rowcount:
                raise HTTPException(404, "账户不存在")
        return {"ok": True}

    return router
