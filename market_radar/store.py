"""SQLite persistence for users, watchlist items, settings, snapshots, and alert history."""

import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time

from .holidays import normalize_custom_holidays

SYSTEM_SETTING_KEYS = {
    "poll_interval_seconds",
    "respect_market_hours",
    "respect_holidays",
    "custom_holidays",
}

USER_SETTING_KEYS = {
    "bark_url",
    "bark_sound",
    "bark_icon",
    "digest_times",
    "digest_enabled",
    "skip_digest_on_holidays",
}

DEFAULT_SETTINGS = {
    "bark_url": "",
    "bark_sound": "minuet",
    "bark_icon": "",
    "poll_interval_seconds": 60,
    "digest_times": ["08:00", "15:10"],
    "digest_enabled": True,
    "respect_market_hours": True,
    "respect_holidays": True,
    "skip_digest_on_holidays": True,
    "custom_holidays": {"all": [], "cn": [], "hk": [], "us": []},
}

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,32}$")


def hash_password(password: str) -> str:
    """Hash a plaintext password using salted scrypt."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash."""
    if not stored or not stored.startswith("scrypt$"):
        return False
    parts = stored.split("$")
    if len(parts) != 3:
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=len(expected))
    return hmac.compare_digest(dk, expected)


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (user_id, key)
            );
            CREATE TABLE IF NOT EXISTS watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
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
                last_indicators TEXT NOT NULL DEFAULT '',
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
                user_id INTEGER NOT NULL DEFAULT 1,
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
            CREATE TABLE IF NOT EXISTS synced_holidays (
                market TEXT NOT NULL,
                date TEXT NOT NULL,
                name TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (market, date)
            );
            CREATE TABLE IF NOT EXISTS holiday_sync_meta (
                market TEXT PRIMARY KEY,
                synced_at REAL NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT ''
            );
            """
        )
        self._migrate()

    def _migrate(self):
        with self.db:
            wl_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(watchlist)")}
            if "last_indicators" not in wl_cols:
                self.db.execute(
                    "ALTER TABLE watchlist ADD COLUMN last_indicators TEXT NOT NULL DEFAULT ''"
                )
            if "user_id" not in wl_cols:
                self.db.execute(
                    "ALTER TABLE watchlist ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1"
                )
            hist_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(alert_history)")}
            if "user_id" not in hist_cols:
                self.db.execute(
                    "ALTER TABLE alert_history ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1"
                )

            # Ensure default admin user (id=1) exists.
            has_user = self.db.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            if not has_user:
                self.db.execute(
                    "INSERT INTO users(id, username, password_hash, role, enabled, created_at) "
                    "VALUES(1, 'admin', '', 'admin', 1, ?)",
                    (time.time(),),
                )

            # Migrate legacy user-scoped keys from global settings into user_settings(user_id=1).
            has_admin_settings = self.db.execute(
                "SELECT 1 FROM user_settings WHERE user_id=1 LIMIT 1"
            ).fetchone()
            if not has_admin_settings:
                for row in self.db.execute("SELECT key, value FROM settings"):
                    if row["key"] in USER_SETTING_KEYS:
                        self.db.execute(
                            "INSERT OR IGNORE INTO user_settings(user_id, key, value) VALUES(1, ?, ?)",
                            (row["key"], row["value"]),
                        )

    def close(self):
        self.db.close()

    # --- Users ---

    def ensure_admin(self, admin_password: str = "") -> dict:
        row = self.db.execute("SELECT * FROM users WHERE username='admin'").fetchone()
        if not row:
            with self.db:
                cur = self.db.execute(
                    "INSERT INTO users(username, password_hash, role, enabled, created_at) "
                    "VALUES('admin', ?, 'admin', 1, ?)",
                    (hash_password(admin_password) if admin_password else "", time.time()),
                )
                row = self.db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
        return _user_public(row)

    def get_user(self, user_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        return _user_public(row) if row else None

    def get_user_by_username(self, username: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM users WHERE lower(username)=lower(?)", (str(username).strip(),)
        ).fetchone()
        return _user_public(row) if row else None

    def list_users(self) -> list[dict]:
        rows = self.db.execute(
            """
            SELECT u.*,
                   (SELECT COUNT(*) FROM watchlist w WHERE w.user_id = u.id) AS item_count,
                   (SELECT value FROM user_settings s WHERE s.user_id = u.id AND s.key = 'bark_url') AS bark_val
            FROM users u
            ORDER BY u.id ASC
            """
        ).fetchall()
        out = []
        for r in rows:
            d = _user_public(r)
            d["item_count"] = int(r["item_count"] or 0)
            bark_raw = r["bark_val"]
            bark_url = ""
            if bark_raw:
                try:
                    bark_url = str(json.loads(bark_raw) or "")
                except ValueError:
                    bark_url = str(bark_raw)
            d["has_bark"] = bool(bark_url.strip())
            out.append(d)
        return out

    def count_users(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"])

    def auth_required(self, env_admin_password: str = "") -> bool:
        """Return True if login is required (password set or multiple users exist)."""
        if env_admin_password:
            return True
        if self.count_users() > 1:
            return True
        row = self.db.execute("SELECT password_hash FROM users WHERE id=1").fetchone()
        return bool(row and row["password_hash"])

    def verify_login(
        self, username: str, password: str, env_admin_password: str = ""
    ) -> dict | None:
        uname = str(username or "admin").strip() or "admin"
        row = self.db.execute(
            "SELECT * FROM users WHERE lower(username)=lower(?)", (uname,)
        ).fetchone()
        if not row or not row["enabled"]:
            return None
        stored = row["password_hash"] or ""
        if stored:
            if verify_password(password, stored):
                return _user_public(row)
            return None
        # Fallback for initial admin using ADMIN_PASSWORD env var before setting a DB password.
        if row["username"] == "admin" and env_admin_password:
            if hmac.compare_digest(password, env_admin_password):
                return _user_public(row)
        return None

    def create_user(
        self, username: str, password: str, *, role: str = "user", enabled: bool = True
    ) -> dict:
        uname = str(username or "").strip()
        if not _USERNAME_RE.match(uname):
            raise ValueError("用户名需为 2-32 位字母、数字、下划线、点或连字符")
        pwd = str(password or "")
        if len(pwd) < 6:
            raise ValueError("密码长度至少 6 位")
        role_clean = "admin" if role == "admin" else "user"
        existing = self.db.execute(
            "SELECT 1 FROM users WHERE lower(username)=lower(?)", (uname,)
        ).fetchone()
        if existing:
            raise ValueError(f"用户名 {uname} 已存在")
        with self.db:
            cur = self.db.execute(
                "INSERT INTO users(username, password_hash, role, enabled, created_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (uname, hash_password(pwd), role_clean, 1 if enabled else 0, time.time()),
            )
            uid = cur.lastrowid
        return self.get_user(uid)

    def update_user(
        self,
        user_id: int,
        *,
        password: str | None = None,
        role: str | None = None,
        enabled: bool | None = None,
    ) -> dict | None:
        row = self.db.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        if not row:
            return None
        new_role = ("admin" if role == "admin" else "user") if role is not None else row["role"]
        new_enabled = (1 if enabled else 0) if enabled is not None else row["enabled"]
        # Prevent disabling or demoting the last active admin.
        if row["role"] == "admin" and (new_role != "admin" or new_enabled == 0):
            other_admins = self.db.execute(
                "SELECT COUNT(*) AS c FROM users WHERE role='admin' AND enabled=1 AND id!=?",
                (int(user_id),),
            ).fetchone()["c"]
            if other_admins == 0:
                raise ValueError("系统至少需要保留一个启用状态的管理员账号")
        new_hash = row["password_hash"]
        if password is not None and password != "":
            if len(str(password)) < 6:
                raise ValueError("密码长度至少 6 位")
            new_hash = hash_password(str(password))
        with self.db:
            self.db.execute(
                "UPDATE users SET password_hash=?, role=?, enabled=? WHERE id=?",
                (new_hash, new_role, new_enabled, int(user_id)),
            )
        return self.get_user(user_id)

    def change_own_password(
        self, user_id: int, old_password: str, new_password: str, env_admin_password: str = ""
    ) -> bool:
        row = self.db.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        if not row:
            raise ValueError("用户不存在")
        if len(str(new_password or "")) < 6:
            raise ValueError("新密码长度至少 6 位")
        stored = row["password_hash"] or ""
        if stored:
            if not verify_password(old_password, stored):
                raise ValueError("原密码错误")
        elif row["username"] == "admin" and env_admin_password:
            if not hmac.compare_digest(old_password, env_admin_password):
                raise ValueError("原密码错误")
        with self.db:
            self.db.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (hash_password(str(new_password)), int(user_id)),
            )
        return True

    def delete_user(self, user_id: int) -> bool:
        row = self.db.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        if not row:
            return False
        if row["role"] == "admin":
            other_admins = self.db.execute(
                "SELECT COUNT(*) AS c FROM users WHERE role='admin' AND enabled=1 AND id!=?",
                (int(user_id),),
            ).fetchone()["c"]
            if other_admins == 0:
                raise ValueError("不能删除最后一个管理员账号")
        with self.db:
            self.db.execute(
                "DELETE FROM cooldown WHERE item_id IN (SELECT id FROM watchlist WHERE user_id=?)",
                (int(user_id),),
            )
            self.db.execute(
                "DELETE FROM rule_state WHERE rule_id IN ("
                "SELECT r.id FROM rules r JOIN watchlist w ON r.item_id=w.id WHERE w.user_id=?)",
                (int(user_id),),
            )
            self.db.execute(
                "DELETE FROM rules WHERE item_id IN (SELECT id FROM watchlist WHERE user_id=?)",
                (int(user_id),),
            )
            self.db.execute("DELETE FROM watchlist WHERE user_id=?", (int(user_id),))
            self.db.execute("DELETE FROM user_settings WHERE user_id=?", (int(user_id),))
            self.db.execute("DELETE FROM alert_history WHERE user_id=?", (int(user_id),))
            cur = self.db.execute("DELETE FROM users WHERE id=?", (int(user_id),))
        return cur.rowcount > 0

    # --- Settings ---

    def get_system_settings(self) -> dict:
        result = {k: DEFAULT_SETTINGS[k] for k in SYSTEM_SETTING_KEYS}
        for row in self.db.execute("SELECT key, value FROM settings"):
            if row["key"] in SYSTEM_SETTING_KEYS:
                try:
                    result[row["key"]] = json.loads(row["value"])
                except ValueError:
                    result[row["key"]] = row["value"]
        return result

    def get_settings(self, default_bark_url: str = "", *, user_id: int = 1) -> dict:
        result = dict(DEFAULT_SETTINGS)
        # System-level settings
        for row in self.db.execute("SELECT key, value FROM settings"):
            if row["key"] in SYSTEM_SETTING_KEYS:
                try:
                    result[row["key"]] = json.loads(row["value"])
                except ValueError:
                    result[row["key"]] = row["value"]
        # Default BARK_URL env var applies only to admin (user_id=1) as fallback
        if default_bark_url and int(user_id) == 1:
            result["bark_url"] = default_bark_url
        # User-level settings
        for row in self.db.execute(
            "SELECT key, value FROM user_settings WHERE user_id=?", (int(user_id),)
        ):
            if row["key"] in USER_SETTING_KEYS:
                try:
                    result[row["key"]] = json.loads(row["value"])
                except ValueError:
                    result[row["key"]] = row["value"]
        return result

    def save_settings(
        self,
        updates: dict,
        default_bark_url: str = "",
        *,
        user_id: int = 1,
        allow_system: bool = True,
    ) -> dict:
        allowed = USER_SETTING_KEYS | (SYSTEM_SETTING_KEYS if allow_system else set())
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
        for bool_key in (
            "digest_enabled",
            "respect_market_hours",
            "respect_holidays",
            "skip_digest_on_holidays",
        ):
            if bool_key in clean:
                clean[bool_key] = bool(clean[bool_key])
        if "custom_holidays" in clean:
            clean["custom_holidays"] = normalize_custom_holidays(clean["custom_holidays"])
        with self.db:
            for k, v in clean.items():
                encoded = json.dumps(v, ensure_ascii=False)
                if k in SYSTEM_SETTING_KEYS:
                    self.db.execute(
                        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                        (k, encoded),
                    )
                else:
                    self.db.execute(
                        "INSERT OR REPLACE INTO user_settings(user_id, key, value) VALUES(?, ?, ?)",
                        (int(user_id), k, encoded),
                    )
        return self.get_settings(default_bark_url, user_id=user_id)

    # --- Watchlist ---

    def list_items(self, *, user_id: int | None = None, active_users_only: bool = False) -> list[dict]:
        if user_id is not None:
            rows = self.db.execute(
                "SELECT * FROM watchlist WHERE user_id=? ORDER BY enabled DESC, id DESC",
                (int(user_id),),
            ).fetchall()
        elif active_users_only:
            rows = self.db.execute(
                """
                SELECT w.* FROM watchlist w
                JOIN users u ON w.user_id = u.id
                WHERE u.enabled = 1
                ORDER BY w.enabled DESC, w.id DESC
                """
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM watchlist ORDER BY enabled DESC, id DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_item(self, item_id: int, *, user_id: int | None = None) -> dict | None:
        if user_id is not None:
            row = self.db.execute(
                "SELECT * FROM watchlist WHERE id=? AND user_id=?",
                (int(item_id), int(user_id)),
            ).fetchone()
        else:
            row = self.db.execute("SELECT * FROM watchlist WHERE id=?", (int(item_id),)).fetchone()
        return dict(row) if row else None

    def create_item(self, payload: dict, *, user_id: int = 1) -> dict:
        now = time.time()
        with self.db:
            cur = self.db.execute(
                """
                INSERT INTO watchlist (
                    user_id, symbol, market, name, enabled,
                    price_above, price_below, change_pct_above, change_pct_below,
                    grid_base, grid_step_pct, val_low_pct, val_high_pct,
                    cooldown_minutes, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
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

    def update_item(self, item_id: int, payload: dict, *, user_id: int | None = None) -> dict | None:
        existing = self.get_item(item_id, user_id=user_id)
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

    def delete_item(self, item_id: int, *, user_id: int | None = None) -> bool:
        if user_id is not None and not self.get_item(item_id, user_id=user_id):
            return False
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

    # --- Daily bars cache (global shared) ---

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

    def list_rules(self, item_id: int | None = None, *, user_id: int | None = None) -> list[dict]:
        if item_id is not None:
            if user_id is not None:
                rows = self.db.execute(
                    "SELECT r.* FROM rules r JOIN watchlist w ON r.item_id=w.id "
                    "WHERE r.item_id=? AND w.user_id=? ORDER BY r.id",
                    (int(item_id), int(user_id)),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM rules WHERE item_id=? ORDER BY id", (int(item_id),)
                ).fetchall()
        elif user_id is not None:
            rows = self.db.execute(
                "SELECT r.* FROM rules r JOIN watchlist w ON r.item_id=w.id "
                "WHERE w.user_id=? ORDER BY r.item_id, r.id",
                (int(user_id),),
            ).fetchall()
        else:
            rows = self.db.execute("SELECT * FROM rules ORDER BY item_id, id").fetchall()
        return [_rule_row(r) for r in rows]

    def get_rule(self, rule_id: int, *, user_id: int | None = None) -> dict | None:
        if user_id is not None:
            row = self.db.execute(
                "SELECT r.* FROM rules r JOIN watchlist w ON r.item_id=w.id "
                "WHERE r.id=? AND w.user_id=?",
                (int(rule_id), int(user_id)),
            ).fetchone()
        else:
            row = self.db.execute("SELECT * FROM rules WHERE id=?", (int(rule_id),)).fetchone()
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
                    cooldown_minutes: int | None = None, user_id: int | None = None) -> dict | None:
        existing = self.get_rule(rule_id, user_id=user_id)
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

    def delete_rule(self, rule_id: int, *, user_id: int | None = None) -> bool:
        if user_id is not None and not self.get_rule(rule_id, user_id=user_id):
            return False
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
        user_id: int = 1,
    ) -> dict:
        now = time.time()
        uid = int(user_id)
        with self.db:
            cur = self.db.execute(
                """
                INSERT INTO alert_history(user_id, item_id, symbol, name, kind, title, body, delivered, error, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, item_id, symbol, name, kind, title, body, 1 if delivered else 0, error[:240], now),
            )
            # Keep history bounded at 500 entries per user.
            self.db.execute(
                "DELETE FROM alert_history WHERE user_id=? AND id NOT IN ("
                "SELECT id FROM alert_history WHERE user_id=? ORDER BY id DESC LIMIT 500)",
                (uid, uid),
            )
            row_id = cur.lastrowid
        row = self.db.execute("SELECT * FROM alert_history WHERE id=?", (row_id,)).fetchone()
        return dict(row)

    def list_history(self, limit: int = 60, *, user_id: int | None = None) -> list[dict]:
        lim = max(1, min(200, int(limit)))
        if user_id is not None:
            rows = self.db.execute(
                "SELECT * FROM alert_history WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (int(user_id), lim),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM alert_history ORDER BY id DESC LIMIT ?",
                (lim,),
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

    # --- Synced holidays cache (global shared) ---

    def replace_synced_holidays(
        self,
        market: str,
        year_min: int,
        year_max: int,
        entries: dict[str, str],
        source: str = "",
    ) -> int:
        now = time.time()
        date_lo = f"{int(year_min):04d}-01-01"
        date_hi = f"{int(year_max):04d}-12-31"
        rows = [(market, d, str(name), source) for d, name in entries.items()]
        with self.db:
            self.db.execute(
                "DELETE FROM synced_holidays WHERE market=? AND date>=? AND date<=?",
                (market, date_lo, date_hi),
            )
            if rows:
                self.db.executemany(
                    "INSERT OR REPLACE INTO synced_holidays(market, date, name, source) VALUES(?, ?, ?, ?)",
                    rows,
                )
            total = self.db.execute(
                "SELECT COUNT(*) AS c FROM synced_holidays WHERE market=?", (market,)
            ).fetchone()["c"]
            self.db.execute(
                "INSERT OR REPLACE INTO holiday_sync_meta(market, synced_at, count, source, error) "
                "VALUES(?, ?, ?, ?, '')",
                (market, now, int(total), source),
            )
        return len(rows)

    def record_holiday_sync_error(self, market: str, error: str):
        existing = self.db.execute(
            "SELECT synced_at, count, source FROM holiday_sync_meta WHERE market=?",
            (market,),
        ).fetchone()
        synced_at = float(existing["synced_at"]) if existing else 0.0
        count = int(existing["count"]) if existing else 0
        source = str(existing["source"]) if existing else ""
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO holiday_sync_meta(market, synced_at, count, source, error) "
                "VALUES(?, ?, ?, ?, ?)",
                (market, synced_at, count, source, str(error)[:240]),
            )

    def get_synced_holidays(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for row in self.db.execute("SELECT market, date, name FROM synced_holidays"):
            out.setdefault(row["market"], {})[row["date"]] = row["name"]
        return out

    def get_holiday_sync_meta(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for row in self.db.execute("SELECT * FROM holiday_sync_meta"):
            out[row["market"]] = {
                "synced_at": float(row["synced_at"]),
                "count": int(row["count"]),
                "source": row["source"],
                "error": row["error"],
            }
        return out


def _user_public(row) -> dict:
    return {
        "id": int(row["id"]),
        "username": str(row["username"]),
        "role": str(row["role"]),
        "enabled": bool(row["enabled"]),
        "created_at": float(row["created_at"]),
    }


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
