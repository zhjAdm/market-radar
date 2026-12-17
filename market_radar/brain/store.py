"""SQLite persistence for AI Decision Brain config, committee runs, and signal outcome tracking."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from .llm import LLMConfig, mask_api_key

BUY_ACTIONS = {"buy", "add"}
SELL_ACTIONS = {"sell", "reduce", "take_profit", "stop_loss"}
T_TRADE_ACTIONS = {"t_trade"}
ACTIONABLE_ACTIONS = BUY_ACTIONS | SELL_ACTIONS | T_TRADE_ACTIONS

DEFAULT_BRAIN_CONFIG: dict[str, Any] = {
    "llm_base_url": "",
    "llm_api_key": "",
    "llm_model": "",
    "llm_temperature": 0.2,
    "llm_timeout_seconds": 60,
    "auto_enabled": False,
    "interval_minutes": 60,
    "push_bark": True,
    "min_confidence": 0.65,
    "max_single_weight_pct": 30.0,
    "max_single_action_pct": 15.0,
    "min_cash_pct": 10.0,
    "cooldown_minutes": 120,
    "include_holdings": True,
    "include_watchlist": True,
    "custom_prompt": "",
    "min_price_change_pct": 1.5,
    "heartbeat_minutes": 240,
    "last_auto_run_at": 0.0,
    "last_skip_at": 0.0,
    "last_skip_reason": "",
    "skipped_count": 0,
}


def action_direction(action: str) -> str:
    a = (action or "").strip().lower()
    if a in BUY_ACTIONS:
        return "buy"
    if a in SELL_ACTIONS:
        return "sell"
    if a in T_TRADE_ACTIONS:
        return "t_trade"
    return "hold"


def evaluate_signal_outcome(action: str, price_at_signal: float | None, latest_price: float | None) -> tuple[float | None, int | None]:
    """Compute raw price change % and directional hit (1=hit, 0=miss, None=N/A)."""
    if not price_at_signal or price_at_signal <= 0 or not latest_price or latest_price <= 0:
        return None, None
    ret_pct = round((latest_price - price_at_signal) / price_at_signal * 100.0, 2)
    direction = action_direction(action)
    if direction == "buy":
        if abs(ret_pct) < 0.05:
            return ret_pct, None
        return ret_pct, 1 if ret_pct > 0 else 0
    if direction == "sell":
        if abs(ret_pct) < 0.05:
            return ret_pct, None
        # Selling / reducing is considered a hit when price subsequently falls
        return ret_pct, 1 if ret_pct < 0 else 0
    return ret_pct, None


class BrainStore:
    """SQLite store (data/brain.db) for AI Decision Brain."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;

            CREATE TABLE IF NOT EXISTS brain_config (
                user_id INTEGER PRIMARY KEY,
                llm_base_url TEXT NOT NULL DEFAULT '',
                llm_api_key TEXT NOT NULL DEFAULT '',
                llm_model TEXT NOT NULL DEFAULT '',
                llm_temperature REAL NOT NULL DEFAULT 0.2,
                llm_timeout_seconds INTEGER NOT NULL DEFAULT 60,
                auto_enabled INTEGER NOT NULL DEFAULT 0,
                interval_minutes INTEGER NOT NULL DEFAULT 60,
                push_bark INTEGER NOT NULL DEFAULT 1,
                min_confidence REAL NOT NULL DEFAULT 0.65,
                max_single_weight_pct REAL NOT NULL DEFAULT 30.0,
                max_single_action_pct REAL NOT NULL DEFAULT 15.0,
                min_cash_pct REAL NOT NULL DEFAULT 10.0,
                cooldown_minutes INTEGER NOT NULL DEFAULT 120,
                include_holdings INTEGER NOT NULL DEFAULT 1,
                include_watchlist INTEGER NOT NULL DEFAULT 1,
                custom_prompt TEXT NOT NULL DEFAULT '',
                min_price_change_pct REAL NOT NULL DEFAULT 1.5,
                heartbeat_minutes INTEGER NOT NULL DEFAULT 240,
                last_auto_run_at REAL NOT NULL DEFAULT 0,
                last_skip_at REAL NOT NULL DEFAULT 0,
                last_skip_reason TEXT NOT NULL DEFAULT '',
                skipped_count INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS brain_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                trigger TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'succeeded',
                model TEXT NOT NULL DEFAULT '',
                market_view TEXT NOT NULL DEFAULT '',
                risk_level TEXT NOT NULL DEFAULT 'medium',
                suggested_max_position_pct REAL,
                actionable_count INTEGER NOT NULL DEFAULT 0,
                context_json TEXT NOT NULL DEFAULT '{}',
                technical_json TEXT NOT NULL DEFAULT '{}',
                valuation_json TEXT NOT NULL DEFAULT '{}',
                risk_json TEXT NOT NULL DEFAULT '{}',
                chair_json TEXT NOT NULL DEFAULT '{}',
                final_actions_json TEXT NOT NULL DEFAULT '[]',
                guardrail_notes_json TEXT NOT NULL DEFAULT '[]',
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                bark_pushed INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_brain_runs_user_time
                ON brain_runs (user_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS brain_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL REFERENCES brain_runs(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL DEFAULT 1,
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0,
                suggested_pct REAL,
                reason TEXT NOT NULL DEFAULT '',
                guardrail_status TEXT NOT NULL DEFAULT 'approved',
                guardrail_note TEXT NOT NULL DEFAULT '',
                price_at_signal REAL,
                latest_price REAL,
                latest_price_at REAL,
                return_pct REAL,
                is_hit INTEGER,
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_brain_signals_user_time
                ON brain_signals (user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_brain_signals_symbol
                ON brain_signals (user_id, symbol, market, created_at DESC);

            CREATE TABLE IF NOT EXISTS holding_ai_diagnoses (
                holding_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL DEFAULT 1,
                symbol TEXT NOT NULL,
                market TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, holding_id)
            );

            CREATE TABLE IF NOT EXISTS portfolio_ai_diagnoses (
                user_id INTEGER NOT NULL DEFAULT 1,
                scope TEXT NOT NULL DEFAULT 'all',
                payload_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, scope)
            );
            """
        )
        self._migrate_columns()

    def _migrate_columns(self) -> None:
        cols = {
            r["name"]
            for r in self.db.execute("PRAGMA table_info(brain_config)").fetchall()
        }
        migrations = [
            ("min_price_change_pct", "REAL NOT NULL DEFAULT 1.5"),
            ("heartbeat_minutes", "INTEGER NOT NULL DEFAULT 240"),
            ("last_skip_at", "REAL NOT NULL DEFAULT 0"),
            ("last_skip_reason", "TEXT NOT NULL DEFAULT ''"),
            ("skipped_count", "INTEGER NOT NULL DEFAULT 0"),
        ]
        with self.db:
            for col, ddl in migrations:
                if col not in cols:
                    self.db.execute(f"ALTER TABLE brain_config ADD COLUMN {col} {ddl}")

    def close(self) -> None:
        self.db.close()

    # --- Configuration ---

    def get_config(
        self,
        user_id: int = 1,
        *,
        env_base_url: str = "",
        env_api_key: str = "",
        env_model: str = "",
    ) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT * FROM brain_config WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        cfg = dict(DEFAULT_BRAIN_CONFIG)
        if row:
            cfg.update(
                {
                    "llm_base_url": str(row["llm_base_url"] or ""),
                    "llm_api_key": str(row["llm_api_key"] or ""),
                    "llm_model": str(row["llm_model"] or ""),
                    "llm_temperature": float(row["llm_temperature"]),
                    "llm_timeout_seconds": int(row["llm_timeout_seconds"]),
                    "auto_enabled": bool(row["auto_enabled"]),
                    "interval_minutes": int(row["interval_minutes"]),
                    "push_bark": bool(row["push_bark"]),
                    "min_confidence": float(row["min_confidence"]),
                    "max_single_weight_pct": float(row["max_single_weight_pct"]),
                    "max_single_action_pct": float(row["max_single_action_pct"]),
                    "min_cash_pct": float(row["min_cash_pct"]),
                    "cooldown_minutes": int(row["cooldown_minutes"]),
                    "include_holdings": bool(row["include_holdings"]),
                    "include_watchlist": bool(row["include_watchlist"]),
                    "custom_prompt": str(row["custom_prompt"] or ""),
                    "min_price_change_pct": float(row["min_price_change_pct"]),
                    "heartbeat_minutes": int(row["heartbeat_minutes"]),
                    "last_auto_run_at": float(row["last_auto_run_at"] or 0.0),
                    "last_skip_at": float(row["last_skip_at"] or 0.0),
                    "last_skip_reason": str(row["last_skip_reason"] or ""),
                    "skipped_count": int(row["skipped_count"] or 0),
                }
            )
        if not cfg["llm_base_url"] and env_base_url:
            cfg["llm_base_url"] = env_base_url
        if not cfg["llm_api_key"] and env_api_key:
            cfg["llm_api_key"] = env_api_key
        if not cfg["llm_model"] and env_model:
            cfg["llm_model"] = env_model
        return cfg

    def get_public_config(
        self,
        user_id: int = 1,
        *,
        env_base_url: str = "",
        env_api_key: str = "",
        env_model: str = "",
    ) -> dict[str, Any]:
        cfg = self.get_config(
            user_id,
            env_base_url=env_base_url,
            env_api_key=env_api_key,
            env_model=env_model,
        )
        raw_key = cfg.pop("llm_api_key", "")
        cfg["has_api_key"] = bool(raw_key)
        cfg["llm_api_key_masked"] = mask_api_key(raw_key)
        cfg["llm_configured"] = bool(cfg["llm_base_url"] and cfg["llm_model"])
        return cfg

    def to_llm_config(self, cfg: dict[str, Any]) -> LLMConfig:
        return LLMConfig(
            base_url=str(cfg.get("llm_base_url") or ""),
            api_key=str(cfg.get("llm_api_key") or ""),
            model=str(cfg.get("llm_model") or ""),
            temperature=float(cfg.get("llm_temperature", 0.2)),
            timeout_seconds=float(cfg.get("llm_timeout_seconds", 60)),
        )

    def save_config(
        self,
        payload: dict[str, Any],
        user_id: int = 1,
        *,
        env_base_url: str = "",
        env_api_key: str = "",
        env_model: str = "",
    ) -> dict[str, Any]:
        current = self.get_config(
            user_id,
            env_base_url=env_base_url,
            env_api_key=env_api_key,
            env_model=env_model,
        )

        def _clamp(val: float, lo: float, hi: float) -> float:
            return max(lo, min(hi, val))

        if "llm_base_url" in payload:
            current["llm_base_url"] = str(payload.get("llm_base_url") or "").strip().rstrip("/")
        if "llm_api_key" in payload:
            incoming_key = str(payload.get("llm_api_key") or "").strip()
            # Keep existing key if blank unless explicitly cleared via clear_api_key
            if incoming_key:
                current["llm_api_key"] = incoming_key
        if payload.get("clear_api_key"):
            current["llm_api_key"] = ""
        if "llm_model" in payload:
            current["llm_model"] = str(payload.get("llm_model") or "").strip()
        if "llm_temperature" in payload:
            current["llm_temperature"] = round(_clamp(float(payload["llm_temperature"]), 0.0, 1.0), 2)
        if "llm_timeout_seconds" in payload:
            current["llm_timeout_seconds"] = int(_clamp(float(payload["llm_timeout_seconds"]), 15, 180))
        if "auto_enabled" in payload:
            current["auto_enabled"] = bool(payload["auto_enabled"])
        if "interval_minutes" in payload:
            current["interval_minutes"] = int(_clamp(float(payload["interval_minutes"]), 10, 720))
        if "push_bark" in payload:
            current["push_bark"] = bool(payload["push_bark"])
        if "min_confidence" in payload:
            current["min_confidence"] = round(_clamp(float(payload["min_confidence"]), 0.3, 0.95), 2)
        if "max_single_weight_pct" in payload:
            current["max_single_weight_pct"] = round(_clamp(float(payload["max_single_weight_pct"]), 5.0, 100.0), 1)
        if "max_single_action_pct" in payload:
            current["max_single_action_pct"] = round(_clamp(float(payload["max_single_action_pct"]), 1.0, 100.0), 1)
        if "min_cash_pct" in payload:
            current["min_cash_pct"] = round(_clamp(float(payload["min_cash_pct"]), 0.0, 80.0), 1)
        if "cooldown_minutes" in payload:
            current["cooldown_minutes"] = int(_clamp(float(payload["cooldown_minutes"]), 0, 1440))
        if "include_holdings" in payload:
            current["include_holdings"] = bool(payload["include_holdings"])
        if "include_watchlist" in payload:
            current["include_watchlist"] = bool(payload["include_watchlist"])
        if "custom_prompt" in payload:
            current["custom_prompt"] = str(payload.get("custom_prompt") or "").strip()[:800]
        if "min_price_change_pct" in payload:
            current["min_price_change_pct"] = round(_clamp(float(payload["min_price_change_pct"]), 0.0, 20.0), 2)
        if "heartbeat_minutes" in payload:
            current["heartbeat_minutes"] = int(_clamp(float(payload["heartbeat_minutes"]), 0, 1440))

        now = time.time()
        with self.db:
            self.db.execute(
                """
                INSERT INTO brain_config (
                    user_id, llm_base_url, llm_api_key, llm_model, llm_temperature, llm_timeout_seconds,
                    auto_enabled, interval_minutes, push_bark, min_confidence,
                    max_single_weight_pct, max_single_action_pct, min_cash_pct, cooldown_minutes,
                    include_holdings, include_watchlist, custom_prompt,
                    min_price_change_pct, heartbeat_minutes, last_auto_run_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    llm_base_url = excluded.llm_base_url,
                    llm_api_key = excluded.llm_api_key,
                    llm_model = excluded.llm_model,
                    llm_temperature = excluded.llm_temperature,
                    llm_timeout_seconds = excluded.llm_timeout_seconds,
                    auto_enabled = excluded.auto_enabled,
                    interval_minutes = excluded.interval_minutes,
                    push_bark = excluded.push_bark,
                    min_confidence = excluded.min_confidence,
                    max_single_weight_pct = excluded.max_single_weight_pct,
                    max_single_action_pct = excluded.max_single_action_pct,
                    min_cash_pct = excluded.min_cash_pct,
                    cooldown_minutes = excluded.cooldown_minutes,
                    include_holdings = excluded.include_holdings,
                    include_watchlist = excluded.include_watchlist,
                    custom_prompt = excluded.custom_prompt,
                    min_price_change_pct = excluded.min_price_change_pct,
                    heartbeat_minutes = excluded.heartbeat_minutes,
                    updated_at = excluded.updated_at
                """,
                (
                    int(user_id),
                    current["llm_base_url"],
                    current["llm_api_key"],
                    current["llm_model"],
                    current["llm_temperature"],
                    current["llm_timeout_seconds"],
                    1 if current["auto_enabled"] else 0,
                    current["interval_minutes"],
                    1 if current["push_bark"] else 0,
                    current["min_confidence"],
                    current["max_single_weight_pct"],
                    current["max_single_action_pct"],
                    current["min_cash_pct"],
                    current["cooldown_minutes"],
                    1 if current["include_holdings"] else 0,
                    1 if current["include_watchlist"] else 0,
                    current["custom_prompt"],
                    current["min_price_change_pct"],
                    current["heartbeat_minutes"],
                    current["last_auto_run_at"],
                    now,
                ),
            )
        return self.get_public_config(
            user_id,
            env_base_url=env_base_url,
            env_api_key=env_api_key,
            env_model=env_model,
        )

    def list_auto_enabled_user_ids(self) -> list[int]:
        rows = self.db.execute(
            "SELECT user_id FROM brain_config WHERE auto_enabled = 1"
        ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def mark_auto_run(self, user_id: int, ts: float | None = None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE brain_config SET last_auto_run_at = ? WHERE user_id = ?",
                (ts if ts is not None else time.time(), int(user_id)),
            )

    def record_skip(self, user_id: int, reason: str, ts: float | None = None) -> None:
        with self.db:
            self.db.execute(
                """
                UPDATE brain_config
                SET last_skip_at = ?, last_skip_reason = ?, skipped_count = skipped_count + 1
                WHERE user_id = ?
                """,
                (ts if ts is not None else time.time(), str(reason or "")[:240], int(user_id)),
            )

    def get_latest_succeeded_run(self, user_id: int = 1) -> dict[str, Any] | None:
        row = self.db.execute(
            """
            SELECT * FROM brain_runs
            WHERE user_id = ? AND status = 'succeeded'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (int(user_id),),
        ).fetchone()
        return self._hydrate_run(row) if row else None

    # --- Cooldown & Runs ---

    def has_recent_signal(
        self,
        user_id: int,
        symbol: str,
        market: str,
        direction: str,
        cooldown_minutes: int,
        *,
        now: float | None = None,
    ) -> bool:
        if cooldown_minutes <= 0 or direction not in ("buy", "sell", "t_trade"):
            return False
        cutoff = (now if now is not None else time.time()) - cooldown_minutes * 60.0
        if direction == "buy":
            actions = tuple(BUY_ACTIONS)
        elif direction == "sell":
            actions = tuple(SELL_ACTIONS)
        else:
            actions = tuple(T_TRADE_ACTIONS)
        placeholders = ",".join("?" for _ in actions)
        row = self.db.execute(
            f"""
            SELECT 1 FROM brain_signals
            WHERE user_id = ? AND symbol = ? AND market = ?
              AND action IN ({placeholders})
              AND guardrail_status IN ('approved', 'adjusted')
              AND created_at >= ?
            LIMIT 1
            """,
            (int(user_id), symbol, market, *actions, cutoff),
        ).fetchone()
        return row is not None

    def save_run(
        self,
        *,
        user_id: int,
        trigger: str,
        status: str,
        model: str,
        market_view: str,
        risk_level: str,
        suggested_max_position_pct: float | None,
        context: dict[str, Any],
        technical: dict[str, Any],
        valuation: dict[str, Any],
        risk: dict[str, Any],
        chair: dict[str, Any],
        final_actions: list[dict[str, Any]],
        guardrail_notes: list[str],
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: int = 0,
        bark_pushed: bool = False,
        error: str = "",
        created_at: float | None = None,
    ) -> dict[str, Any]:
        ts = created_at if created_at is not None else time.time()
        actionable = [
            a
            for a in final_actions
            if a.get("action") in ACTIONABLE_ACTIONS
            and a.get("guardrail_status") in ("approved", "adjusted")
        ]
        with self.db:
            cur = self.db.execute(
                """
                INSERT INTO brain_runs (
                    user_id, trigger, status, model, market_view, risk_level,
                    suggested_max_position_pct, actionable_count,
                    context_json, technical_json, valuation_json, risk_json, chair_json,
                    final_actions_json, guardrail_notes_json,
                    prompt_tokens, completion_tokens, total_tokens, latency_ms,
                    bark_pushed, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    trigger,
                    status,
                    model,
                    market_view,
                    risk_level,
                    suggested_max_position_pct,
                    len(actionable),
                    json.dumps(context, ensure_ascii=False),
                    json.dumps(technical, ensure_ascii=False),
                    json.dumps(valuation, ensure_ascii=False),
                    json.dumps(risk, ensure_ascii=False),
                    json.dumps(chair, ensure_ascii=False),
                    json.dumps(final_actions, ensure_ascii=False),
                    json.dumps(guardrail_notes, ensure_ascii=False),
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(total_tokens),
                    int(latency_ms),
                    1 if bark_pushed else 0,
                    error,
                    ts,
                ),
            )
            run_id = int(cur.lastrowid)
            for act in final_actions:
                if act.get("action") not in ACTIONABLE_ACTIONS:
                    continue
                price = act.get("price_at_signal")
                self.db.execute(
                    """
                    INSERT INTO brain_signals (
                        run_id, user_id, symbol, market, name, action, confidence,
                        suggested_pct, reason, guardrail_status, guardrail_note,
                        price_at_signal, latest_price, latest_price_at, return_pct, is_hit, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        int(user_id),
                        str(act.get("symbol") or ""),
                        str(act.get("market") or ""),
                        str(act.get("name") or ""),
                        str(act.get("action") or "hold"),
                        float(act.get("confidence") or 0.0),
                        act.get("suggested_pct"),
                        str(act.get("reason") or ""),
                        str(act.get("guardrail_status") or "approved"),
                        str(act.get("guardrail_note") or ""),
                        float(price) if price is not None else None,
                        float(price) if price is not None else None,
                        ts if price is not None else None,
                        0.0 if price is not None else None,
                        None,
                        ts,
                    ),
                )
        return self.get_run(run_id, user_id=user_id) or {"id": run_id}

    def _hydrate_run(self, row: sqlite3.Row) -> dict[str, Any]:
        def _loads(val: str, default: Any) -> Any:
            try:
                return json.loads(val) if val else default
            except Exception:
                return default

        return {
            "id": int(row["id"]),
            "user_id": int(row["user_id"]),
            "trigger": row["trigger"],
            "status": row["status"],
            "model": row["model"],
            "market_view": row["market_view"],
            "risk_level": row["risk_level"],
            "suggested_max_position_pct": row["suggested_max_position_pct"],
            "actionable_count": int(row["actionable_count"]),
            "context": _loads(row["context_json"], {}),
            "technical": _loads(row["technical_json"], {}),
            "valuation": _loads(row["valuation_json"], {}),
            "risk": _loads(row["risk_json"], {}),
            "chair": _loads(row["chair_json"], {}),
            "final_actions": _loads(row["final_actions_json"], []),
            "guardrail_notes": _loads(row["guardrail_notes_json"], []),
            "prompt_tokens": int(row["prompt_tokens"]),
            "completion_tokens": int(row["completion_tokens"]),
            "total_tokens": int(row["total_tokens"]),
            "latency_ms": int(row["latency_ms"]),
            "bark_pushed": bool(row["bark_pushed"]),
            "error": row["error"],
            "created_at": float(row["created_at"]),
        }

    def get_run(self, run_id: int, *, user_id: int | None = None) -> dict[str, Any] | None:
        if user_id is None:
            row = self.db.execute("SELECT * FROM brain_runs WHERE id = ?", (int(run_id),)).fetchone()
        else:
            row = self.db.execute(
                "SELECT * FROM brain_runs WHERE id = ? AND user_id = ?",
                (int(run_id), int(user_id)),
            ).fetchone()
        return self._hydrate_run(row) if row else None

    def list_runs(self, user_id: int = 1, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM brain_runs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (int(user_id), max(1, min(int(limit), 100))),
        ).fetchall()
        return [self._hydrate_run(r) for r in rows]

    def get_latest_actions_map(self, user_id: int = 1) -> dict[tuple[str, str], dict[str, Any]]:
        """Return latest succeeded committee action per (SYMBOL, market) for holding cards."""
        row = self.db.execute(
            """
            SELECT id, risk_level, final_actions_json, created_at
            FROM brain_runs
            WHERE user_id = ? AND status = 'succeeded'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (int(user_id),),
        ).fetchone()
        if not row:
            return {}
        try:
            actions = json.loads(row["final_actions_json"] or "[]")
        except Exception:
            return {}
        result: dict[tuple[str, str], dict[str, Any]] = {}
        for a in actions:
            if not isinstance(a, dict) or not a.get("symbol"):
                continue
            key = (str(a["symbol"]).upper(), str(a.get("market") or "").lower())
            result[key] = {
                "run_id": int(row["id"]),
                "created_at": float(row["created_at"]),
                "risk_level": str(row["risk_level"] or "medium"),
                "action": a.get("action") or "hold",
                "action_label": a.get("action_label") or a.get("action") or "观望",
                "confidence": a.get("confidence"),
                "suggested_pct": a.get("suggested_pct"),
                "target_weight_pct": a.get("target_weight_pct"),
                "t_buy_ref": a.get("t_buy_ref") or "",
                "t_sell_ref": a.get("t_sell_ref") or "",
                "t_buyback_ref": a.get("t_buyback_ref") or "",
                "stop_loss_ref": a.get("stop_loss_ref") or "",
                "take_profit_ref": a.get("take_profit_ref") or "",
                "reason": a.get("reason") or "",
                "guardrail_status": a.get("guardrail_status") or "approved",
                "guardrail_note": a.get("guardrail_note") or "",
            }
        return result

    # --- Signal Outcome Tracking ---

    def refresh_signal_prices(self, user_id: int, price_map: dict[tuple[str, str], float]) -> int:
        """Update tracked signals using latest known prices {(symbol, market): price}."""
        if not price_map:
            return 0
        rows = self.db.execute(
            """
            SELECT id, symbol, market, action, price_at_signal
            FROM brain_signals
            WHERE user_id = ? AND guardrail_status IN ('approved', 'adjusted')
            ORDER BY created_at DESC
            LIMIT 200
            """,
            (int(user_id),),
        ).fetchall()
        now = time.time()
        updated = 0
        with self.db:
            for r in rows:
                key = (str(r["symbol"]), str(r["market"]))
                latest = price_map.get(key)
                if latest is None or latest <= 0:
                    continue
                ret_pct, is_hit = evaluate_signal_outcome(r["action"], r["price_at_signal"], latest)
                self.db.execute(
                    """
                    UPDATE brain_signals
                    SET latest_price = ?, latest_price_at = ?, return_pct = ?, is_hit = ?
                    WHERE id = ?
                    """,
                    (float(latest), now, ret_pct, is_hit, int(r["id"])),
                )
                updated += 1
        return updated

    def list_signals(self, user_id: int = 1, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.execute(
            """
            SELECT * FROM brain_signals
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (int(user_id), max(1, min(int(limit), 200))),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_performance_summary(self, user_id: int = 1) -> dict[str, Any]:
        rows = self.db.execute(
            """
            SELECT action, return_pct, is_hit, guardrail_status
            FROM brain_signals
            WHERE user_id = ? AND guardrail_status IN ('approved', 'adjusted')
            ORDER BY created_at DESC
            LIMIT 200
            """,
            (int(user_id),),
        ).fetchall()
        total = len(rows)
        evaluated = [r for r in rows if r["is_hit"] is not None]
        hits = sum(1 for r in evaluated if int(r["is_hit"]) == 1)
        hit_rate = round(hits / len(evaluated) * 100.0, 1) if evaluated else None

        buy_rets = [
            float(r["return_pct"])
            for r in rows
            if r["action"] in BUY_ACTIONS and r["return_pct"] is not None
        ]
        sell_rets = [
            float(r["return_pct"])
            for r in rows
            if r["action"] in SELL_ACTIONS and r["return_pct"] is not None
        ]
        avg_buy_ret = round(sum(buy_rets) / len(buy_rets), 2) if buy_rets else None
        # Positive means price fell after sell call (drawdown avoided)
        avg_sell_avoided = round(-sum(sell_rets) / len(sell_rets), 2) if sell_rets else None

        runs_row = self.db.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(total_tokens), 0) AS tokens
            FROM brain_runs
            WHERE user_id = ? AND status = 'succeeded'
            """,
            (int(user_id),),
        ).fetchone()
        return {
            "total_runs": int(runs_row["cnt"]) if runs_row else 0,
            "total_tokens": int(runs_row["tokens"]) if runs_row else 0,
            "total_signals": total,
            "evaluated_signals": len(evaluated),
            "hit_count": hits,
            "hit_rate_pct": hit_rate,
            "avg_buy_return_pct": avg_buy_ret,
            "avg_sell_avoided_pct": avg_sell_avoided,
        }

    def save_holding_diagnosis(
        self,
        user_id: int,
        holding_id: int,
        symbol: str,
        market: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        now = time.time()
        stored = {**data, "holding_id": int(holding_id), "updated_at": now}
        with self.db:
            self.db.execute(
                """
                INSERT INTO holding_ai_diagnoses (holding_id, user_id, symbol, market, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, holding_id) DO UPDATE SET
                    symbol = excluded.symbol,
                    market = excluded.market,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    int(holding_id),
                    int(user_id),
                    str(symbol).upper(),
                    str(market).lower(),
                    json.dumps(stored, ensure_ascii=False),
                    now,
                ),
            )
        return stored

    def get_holding_diagnoses_map(self, user_id: int = 1) -> dict[int, dict[str, Any]]:
        rows = self.db.execute(
            """
            SELECT holding_id, payload_json, updated_at
            FROM holding_ai_diagnoses
            WHERE user_id = ?
            """,
            (int(user_id),),
        ).fetchall()
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except ValueError:
                continue
            if isinstance(payload, dict):
                payload.setdefault("updated_at", float(r["updated_at"]))
                out[int(r["holding_id"])] = payload
        return out

    def get_holding_diagnosis(self, user_id: int, holding_id: int) -> dict[str, Any] | None:
        return self.get_holding_diagnoses_map(user_id).get(int(holding_id))

    def save_portfolio_diagnosis(
        self,
        user_id: int,
        data: dict[str, Any],
        scope: str = "all",
    ) -> dict[str, Any]:
        now = time.time()
        stored = {**data, "scope": scope, "updated_at": now}
        with self.db:
            self.db.execute(
                """
                INSERT INTO portfolio_ai_diagnoses (user_id, scope, payload_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, scope) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    int(user_id),
                    str(scope),
                    json.dumps(stored, ensure_ascii=False),
                    now,
                ),
            )
        return stored

    def get_portfolio_diagnosis(self, user_id: int = 1, scope: str = "all") -> dict[str, Any] | None:
        row = self.db.execute(
            """
            SELECT payload_json, updated_at
            FROM portfolio_ai_diagnoses
            WHERE user_id = ? AND scope = ?
            """,
            (int(user_id), str(scope)),
        ).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            return None
        if isinstance(payload, dict):
            payload.setdefault("updated_at", float(row["updated_at"]))
            return payload
        return None
