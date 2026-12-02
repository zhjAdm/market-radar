"""SQLite persistence for watchlist items, settings, snapshots, and alert history."""

import json
from pathlib import Path
import sqlite3
import time

DEFAULT_SETTINGS = {
    "bark_url": "",
    "bark_sound": "minuet",
    "bark_icon": "",
    "poll_interval_seconds": 60,
    "digest_times": ["08:00", "15:10"],
    "digest_enabled": True,
    "respect_market_hours": True,
}


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                price_above REAL,
                price_below REAL,
                change_pct_above REAL,
                change_pct_below REAL,
                grid_base REAL,
                grid_step_pct REAL,
                val_low_pct REAL,
                val_high_pct REAL,
                cooldown_minutes INTEGER NOT NULL DEFAULT 120,
                notes TEXT NOT NULL DEFAULT '',
                last_price REAL,
                last_change_pct REAL,
                last_pe REAL,
                last_pb REAL,
                last_percentile REAL,
                last_currency TEXT NOT NULL DEFAULT '',
                last_updated REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                last_grid_level INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cooldown (
                item_id INTEGER NOT NULL,
                rule TEXT NOT NULL,
                last_sent REAL NOT NULL,
                PRIMARY KEY (item_id, rule)
            );
            CREATE TABLE IF NOT EXISTS alert_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER,
                symbol TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 1,
                error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS digest_log (
                slot TEXT PRIMARY KEY,
                sent_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bars (
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                date TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (symbol, market, date)
            );
            CREATE TABLE IF NOT EXISTS bar_meta (
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                fetched_at REAL NOT NULL,
                PRIMARY KEY (symbol, market)
            );
            CREATE TABLE IF NOT EXISTS rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                template TEXT NOT NULL,
                params TEXT NOT NULL DEFAULT '{}',
                enabled INTEGER NOT NULL DEFAULT 1,
                cooldown_minutes INTEGER NOT NULL DEFAULT 240,
                last_signal TEXT NOT NULL DEFAULT '',
                last_signal_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rule_state (
                rule_id INTEGER NOT NULL,
                signal TEXT NOT NULL,
                bar_date TEXT NOT NULL,
                fired_at REAL NOT NULL,
                PRIMARY KEY (rule_id, signal)
            );
            """
        )
        self._migrate()

    def _migrate(self):
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(watchlist)")}
        if "last_indicators" not in cols:
            with self.db:
                self.db.execute(
                    "ALTER TABLE watchlist ADD COLUMN last_indicators TEXT NOT NULL DEFAULT ''"
                )

    def close(self):
        self.db.close()

    # --- Settings ---

    def get_settings(self, default_bark_url: str = "") -> dict:
        result = dict(DEFAULT_SETTINGS)
        if default_bark_url:
            result["bark_url"] = default_bark_url
        for row in self.db.execute("SELECT key, value FROM settings"):
            try:
                result[row["key"]] = json.loads(row["value"])
            except ValueError:
                result[row["key"]] = row["value"]
        return result

    def save_settings(self, updates: dict, default_bark_url: str = "") -> dict:
        allowed = set(DEFAULT_SETTINGS.keys())
        clean = {k: v for k, v in updates.items() if k in allowed}
        if "poll_interval_seconds" in clean:
            clean["poll_interval_seconds"] = max(15, min(3600, int(clean["poll_interval_seconds"])))
        if "digest_times" in clean:
            times = []
            for item in clean["digest_times"] or []:
                s = str(item).strip()
                if len(s) == 5 and s[2] == ":" and s[:2].isdigit() and s[3:].isdigit():
                    hh, mm = int(s[:2]), int(s[3:])
                    if 0 <= hh <= 23 and 0 <= mm <= 59 and s not in times:
                        times.append(s)
            clean["digest_times"] = times
        with self.db:
            for k, v in clean.items():
                self.db.execute(
                    "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
        return self.get_settings(default_bark_url)

    # --- Watchlist ---

    def list_items(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM watchlist ORDER BY enabled DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_item(self, item_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM watchlist WHERE id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def create_item(self, payload: dict) -> dict:
        now = time.time()
        with self.db:
            cur = self.db.execute(
                """
                INSERT INTO watchlist (
                    symbol, market, name, enabled,
                    price_above, price_below, change_pct_above, change_pct_below,
                    grid_base, grid_step_pct, val_low_pct, val_high_pct,
                    cooldown_minutes, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(payload["symbol"]).strip(),
                    str(payload["market"]).strip(),
                    str(payload.get("name") or "").strip(),
                    1 if payload.get("enabled", True) else 0,
                    _opt_float(payload.get("price_above")),
                    _opt_float(payload.get("price_below")),
                    _opt_float(payload.get("change_pct_above")),
                    _opt_float(payload.get("change_pct_below")),
                    _opt_float(payload.get("grid_base")),
                    _opt_float(payload.get("grid_step_pct")),
                    _opt_float(payload.get("val_low_pct")),
                    _opt_float(payload.get("val_high_pct")),
                    max(1, int(payload.get("cooldown_minutes") or 120)),
                    str(payload.get("notes") or "").strip(),
                    now,
                ),
            )
            item_id = cur.lastrowid
        return self.get_item(item_id)

    def update_item(self, item_id: int, payload: dict) -> dict | None:
        existing = self.get_item(item_id)
        if not existing:
            return None
        fields = {
            "symbol": str(payload.get("symbol", existing["symbol"])).strip(),
            "market": str(payload.get("market", existing["market"])).strip(),
            "name": str(payload.get("name", existing["name"])).strip(),
            "enabled": 1 if payload.get("enabled", bool(existing["enabled"])) else 0,
            "price_above": _opt_float(payload.get("price_above", existing["price_above"])),
            "price_below": _opt_float(payload.get("price_below", existing["price_below"])),
            "change_pct_above": _opt_float(
                payload.get("change_pct_above", existing["change_pct_above"])
            ),
            "change_pct_below": _opt_float(
                payload.get("change_pct_below", existing["change_pct_below"])
            ),
            "grid_base": _opt_float(payload.get("grid_base", existing["grid_base"])),
            "grid_step_pct": _opt_float(
                payload.get("grid_step_pct", existing["grid_step_pct"])
            ),
            "val_low_pct": _opt_float(payload.get("val_low_pct", existing["val_low_pct"])),
            "val_high_pct": _opt_float(payload.get("val_high_pct", existing["val_high_pct"])),
            "cooldown_minutes": max(
                1, int(payload.get("cooldown_minutes", existing["cooldown_minutes"]) or 120)
            ),
            "notes": str(payload.get("notes", existing["notes"])).strip(),
        }
        # Grid parameters changed -> restart grid level tracking from the new base.
        if (
            fields["grid_base"] != existing["grid_base"]
            or fields["grid_step_pct"] != existing["grid_step_pct"]
        ):
            fields["last_grid_level"] = 0
        with self.db:
            self.db.execute(
                "UPDATE watchlist SET "
                + ", ".join(f"{k}=?" for k in fields)
                + " WHERE id=?",
                (*fields.values(), item_id),
            )
        return self.get_item(item_id)

    def delete_item(self, item_id: int) -> bool:
        with self.db:
            self.db.execute("DELETE FROM cooldown WHERE item_id=?", (item_id,))
            self.db.execute(
                "DELETE FROM rule_state WHERE rule_id IN (SELECT id FROM rules WHERE item_id=?)",
                (item_id,),
            )
            self.db.execute("DELETE FROM rules WHERE item_id=?", (item_id,))
            cur = self.db.execute("DELETE FROM watchlist WHERE id=?", (item_id,))
        return cur.rowcount > 0

    def set_indicators(self, item_id: int, snapshot: dict):
        with self.db:
            self.db.execute(
                "UPDATE watchlist SET last_indicators=? WHERE id=?",
                (json.dumps(snapshot, ensure_ascii=False) if snapshot else "", item_id),
            )

    # --- Daily bars cache ---

    def upsert_bars(self, symbol: str, market: str, bars: list) -> int:
        rows = [
            (symbol, market, b.date, b.open, b.high, b.low, b.close, b.volume or 0.0)
            for b in bars
        ]
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO bars(symbol, market, date, open, high, low, close, volume) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            self.db.execute(
                "INSERT OR REPLACE INTO bar_meta(symbol, market, fetched_at) VALUES(?, ?, ?)",
                (symbol, market, time.time()),
            )
        return len(rows)

    def load_bars(self, symbol: str, market: str, limit: int = 1500) -> list:
        from .providers import Bar

        rows = self.db.execute(
            "SELECT date, open, high, low, close, volume FROM bars WHERE symbol=? AND market=? "
            "ORDER BY date DESC LIMIT ?",
            (symbol, market, int(limit)),
        ).fetchall()
        return [
            Bar(r["date"], r["open"], r["high"], r["low"], r["close"], r["volume"])
            for r in reversed(rows)
        ]

    def bars_fetched_at(self, symbol: str, market: str) -> float:
        row = self.db.execute(
            "SELECT fetched_at FROM bar_meta WHERE symbol=? AND market=?", (symbol, market)
        ).fetchone()
        return float(row["fetched_at"]) if row else 0.0

    # --- Strategy rules ---

    def list_rules(self, item_id: int | None = None) -> list[dict]:
        if item_id is None:
            rows = self.db.execute("SELECT * FROM rules ORDER BY item_id, id").fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM rules WHERE item_id=? ORDER BY id", (item_id,)
            ).fetchall()
        return [_rule_row(r) for r in rows]

    def get_rule(self, rule_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM rules WHERE id=?", (rule_id,)).fetchone()
        return _rule_row(row) if row else None

    def create_rule(self, item_id: int, template: str, params: dict, *, enabled: bool = True,
                    cooldown_minutes: int = 240) -> dict:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO rules(item_id, template, params, enabled, cooldown_minutes, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    item_id,
                    template,
                    json.dumps(params, ensure_ascii=False),
                    1 if enabled else 0,
                    max(1, int(cooldown_minutes)),
                    time.time(),
                ),
            )
        return self.get_rule(cur.lastrowid)

    def update_rule(self, rule_id: int, *, params: dict | None = None, enabled: bool | None = None,
                    cooldown_minutes: int | None = None) -> dict | None:
        existing = self.get_rule(rule_id)
        if not existing:
            return None
        new_params = existing["params"] if params is None else params
        with self.db:
            self.db.execute(
                "UPDATE rules SET params=?, enabled=?, cooldown_minutes=? WHERE id=?",
                (
                    json.dumps(new_params, ensure_ascii=False),
                    (1 if enabled else 0) if enabled is not None else existing["enabled"],
                    max(1, int(cooldown_minutes)) if cooldown_minutes is not None
                    else existing["cooldown_minutes"],
                    rule_id,
                ),
            )
            if params is not None and params != existing["params"]:
                # Parameters changed: forget previous signal state.
                self.db.execute("DELETE FROM rule_state WHERE rule_id=?", (rule_id,))
        return self.get_rule(rule_id)

    def delete_rule(self, rule_id: int) -> bool:
        with self.db:
            self.db.execute("DELETE FROM rule_state WHERE rule_id=?", (rule_id,))
            cur = self.db.execute("DELETE FROM rules WHERE id=?", (rule_id,))
        return cur.rowcount > 0

    def rule_fired_on(self, rule_id: int, signal: str) -> tuple[str, float]:
        row = self.db.execute(
            "SELECT bar_date, fired_at FROM rule_state WHERE rule_id=? AND signal=?",
            (rule_id, signal),
        ).fetchone()
        return (row["bar_date"], float(row["fired_at"])) if row else ("", 0.0)

    def mark_rule_fired(self, rule_id: int, signal: str, bar_date: str, label: str):
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO rule_state(rule_id, signal, bar_date, fired_at) VALUES(?, ?, ?, ?)",
                (rule_id, signal, bar_date, now),
            )
            self.db.execute(
                "UPDATE rules SET last_signal=?, last_signal_at=? WHERE id=?",
                (label, now, rule_id),
            )

    def update_quote(
        self,
        item_id: int,
        *,
        name: str | None = None,
        price: float | None = None,
        change_pct: float | None = None,
        pe: float | None = None,
        pb: float | None = None,
        percentile: float | None = None,
        currency: str = "",
        error: str = "",
        grid_level: int | None = None,
    ):
        now = time.time()
        with self.db:
            if error:
                self.db.execute(
                    "UPDATE watchlist SET last_error=?, last_updated=? WHERE id=?",
                    (error[:240], now, item_id),
                )
                return
            current = self.get_item(item_id)
            if not current:
                return
            final_name = current["name"] or (name or "")
            final_grid = current["last_grid_level"] if grid_level is None else grid_level
            self.db.execute(
                """
                UPDATE watchlist
                SET name=?, last_price=?, last_change_pct=?, last_pe=?, last_pb=?,
                    last_percentile=?, last_currency=?, last_updated=?, last_error='',
                    last_grid_level=?
                WHERE id=?
                """,
                (
                    final_name,
                    price,
                    change_pct,
                    pe,
                    pb,
                    percentile,
                    currency,
                    now,
                    final_grid,
                    item_id,
                ),
            )

    # --- Cooldown & History ---

    def can_notify(self, item_id: int, rule: str, cooldown_minutes: int, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        row = self.db.execute(
            "SELECT last_sent FROM cooldown WHERE item_id=? AND rule=?",
            (item_id, rule),
        ).fetchone()
        if not row:
            return True
        return (now - row["last_sent"]) >= cooldown_minutes * 60

    def mark_notified(self, item_id: int, rule: str, now: float | None = None):
        now = time.time() if now is None else now
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO cooldown(item_id, rule, last_sent) VALUES(?, ?, ?)",
                (item_id, rule, now),
            )

    def record_history(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        delivered: bool,
        error: str = "",
        item_id: int | None = None,
        symbol: str = "",
        name: str = "",
    ) -> dict:
        now = time.time()
        with self.db:
            cur = self.db.execute(
                """
                INSERT INTO alert_history(item_id, symbol, name, kind, title, body, delivered, error, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, symbol, name, kind, title, body, 1 if delivered else 0, error[:240], now),
            )
            # Keep history bounded at 500 entries.
            self.db.execute(
                "DELETE FROM alert_history WHERE id NOT IN (SELECT id FROM alert_history ORDER BY id DESC LIMIT 500)"
            )
            row_id = cur.lastrowid
        row = self.db.execute("SELECT * FROM alert_history WHERE id=?", (row_id,)).fetchone()
        return dict(row)

    def list_history(self, limit: int = 60) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM alert_history ORDER BY id DESC LIMIT ?",
            (max(1, min(200, int(limit))),),
        ).fetchall()
        return [dict(r) for r in rows]

    def digest_sent(self, slot: str) -> bool:
        return (
            self.db.execute("SELECT 1 FROM digest_log WHERE slot=?", (slot,)).fetchone()
            is not None
        )

    def mark_digest_sent(self, slot: str):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO digest_log(slot, sent_at) VALUES(?, ?)",
                (slot, time.time()),
            )
            self.db.execute(
                "DELETE FROM digest_log WHERE sent_at < ?",
                (time.time() - 14 * 86400,),
            )


def _rule_row(row) -> dict:
    d = dict(row)
    try:
        d["params"] = json.loads(d.get("params") or "{}")
    except ValueError:
        d["params"] = {}
    return d


def _opt_float(value) -> float | None:
    if value is None or value == "":
        return None
    return float(value)
