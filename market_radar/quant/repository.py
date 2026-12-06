"""SQLite persistence for quant runs, ledgers, idempotency, and Markdown report rendering (V0.1b)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from .engine import RunReport


class QuantRepository:
    """Transactional SQLite store for backtest runs, orders, fills, fund apps, cash ledger, and NAV."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;

            CREATE TABLE IF NOT EXISTS quant_runs (
                run_id TEXT PRIMARY KEY,
                idempotency_key TEXT UNIQUE,
                strategy_name TEXT NOT NULL DEFAULT '',
                strategy_params TEXT NOT NULL DEFAULT '{}',
                snapshot_id TEXT NOT NULL,
                data_nature TEXT NOT NULL,
                verification_level TEXT NOT NULL DEFAULT 'L1',
                engine_version TEXT NOT NULL,
                frozen_config_hash TEXT NOT NULL,
                resolved_rule_versions TEXT NOT NULL DEFAULT '[]',
                degradation_notes TEXT NOT NULL DEFAULT '[]',
                fingerprint TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'succeeded',
                error TEXT NOT NULL DEFAULT '',
                metrics_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS quant_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES quant_runs(run_id) ON DELETE CASCADE,
                order_id TEXT NOT NULL,
                signal_id TEXT NOT NULL,
                instrument_id TEXT NOT NULL,
                side TEXT NOT NULL,
                scheduled_date TEXT NOT NULL,
                requested_shares TEXT,
                requested_amount TEXT,
                filled_shares TEXT NOT NULL,
                status TEXT NOT NULL,
                reject_reason TEXT NOT NULL DEFAULT '',
                rule_version TEXT NOT NULL DEFAULT '',
                UNIQUE (run_id, order_id)
            );

            CREATE TABLE IF NOT EXISTS quant_fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES quant_runs(run_id) ON DELETE CASCADE,
                fill_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                instrument_id TEXT NOT NULL,
                side TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                price TEXT NOT NULL,
                shares TEXT NOT NULL,
                gross_amount TEXT NOT NULL,
                commission TEXT NOT NULL,
                stamp_duty TEXT NOT NULL,
                transfer_fee TEXT NOT NULL,
                total_fee TEXT NOT NULL,
                net_cash_delta TEXT NOT NULL,
                rule_version TEXT NOT NULL DEFAULT '',
                UNIQUE (run_id, fill_id)
            );

            CREATE TABLE IF NOT EXISTS quant_fund_apps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES quant_runs(run_id) ON DELETE CASCADE,
                app_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                instrument_id TEXT NOT NULL,
                side TEXT NOT NULL,
                effective_nav_date TEXT NOT NULL,
                confirm_date TEXT NOT NULL,
                settle_date TEXT NOT NULL,
                priced_nav TEXT,
                confirmed_shares TEXT NOT NULL,
                gross_amount TEXT NOT NULL,
                fee TEXT NOT NULL,
                net_amount TEXT NOT NULL,
                status TEXT NOT NULL,
                reject_reason TEXT NOT NULL DEFAULT '',
                breakdown_json TEXT NOT NULL DEFAULT '[]',
                UNIQUE (run_id, app_id)
            );

            CREATE TABLE IF NOT EXISTS quant_cash_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES quant_runs(run_id) ON DELETE CASCADE,
                entry_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                event_key TEXT NOT NULL,
                description TEXT NOT NULL,
                available_delta TEXT NOT NULL,
                withdrawable_delta TEXT NOT NULL,
                frozen_delta TEXT NOT NULL,
                in_transit_delta TEXT NOT NULL,
                available_after TEXT NOT NULL,
                withdrawable_after TEXT NOT NULL,
                frozen_after TEXT NOT NULL,
                in_transit_after TEXT NOT NULL,
                UNIQUE (run_id, event_key)
            );

            CREATE TABLE IF NOT EXISTS quant_portfolio_nav (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES quant_runs(run_id) ON DELETE CASCADE,
                nav_date TEXT NOT NULL,
                valuation_basis TEXT NOT NULL,
                market_value TEXT NOT NULL,
                cash_total TEXT NOT NULL,
                total_equity TEXT NOT NULL,
                unit_nav TEXT NOT NULL,
                UNIQUE (run_id, nav_date, valuation_basis)
            );
            """
        )

    def close(self) -> None:
        self.db.close()

    def get_run_id_by_idempotency_key(self, key: str) -> str | None:
        row = self.db.execute(
            "SELECT run_id FROM quant_runs WHERE idempotency_key = ?", (key,)
        ).fetchone()
        return str(row["run_id"]) if row else None

    def save_run(
        self,
        report: RunReport,
        *,
        strategy_name: str = "",
        strategy_params: dict[str, Any] | None = None,
        verification_level: str = "L1",
        idempotency_key: str | None = None,
    ) -> str:
        """Atomically persist a completed ``RunReport`` and all its audit tables."""
        if idempotency_key:
            existing = self.get_run_id_by_idempotency_key(idempotency_key)
            if existing:
                return existing

        fp = report.fingerprint()
        # Make run_id unique if same config+snapshot is re-run without idempotency key
        run_id = report.run_id
        exists = self.db.execute("SELECT 1 FROM quant_runs WHERE run_id = ?", (run_id,)).fetchone()
        if exists:
            run_id = f"{report.run_id}_{int(time.time() * 1000)}"

        with self.db:
            self.db.execute(
                """
                INSERT INTO quant_runs (
                    run_id, idempotency_key, strategy_name, strategy_params,
                    snapshot_id, data_nature, verification_level, engine_version,
                    frozen_config_hash, resolved_rule_versions, degradation_notes,
                    fingerprint, status, error, metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'succeeded', '', ?, ?)
                """,
                (
                    run_id,
                    idempotency_key,
                    strategy_name,
                    json.dumps(strategy_params or {}, sort_keys=True, ensure_ascii=False),
                    report.snapshot_id,
                    report.data_nature,
                    verification_level,
                    report.engine_version,
                    report.frozen_config_hash,
                    json.dumps(list(report.resolved_rule_versions), ensure_ascii=False),
                    json.dumps(list(report.degradation_notes), ensure_ascii=False),
                    fp,
                    json.dumps(report.metrics, sort_keys=True, ensure_ascii=False),
                    time.time(),
                ),
            )
            self.db.executemany(
                """
                INSERT INTO quant_orders (
                    run_id, order_id, signal_id, instrument_id, side, scheduled_date,
                    requested_shares, requested_amount, filled_shares, status, reject_reason, rule_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        o.order_id,
                        o.signal_id,
                        o.instrument_id,
                        o.side.value,
                        o.scheduled_date.isoformat(),
                        str(o.requested_shares) if o.requested_shares is not None else None,
                        str(o.requested_amount) if o.requested_amount is not None else None,
                        str(o.filled_shares),
                        o.status.value,
                        o.reject_reason,
                        o.rule_version,
                    )
                    for o in report.orders
                ],
            )
            self.db.executemany(
                """
                INSERT INTO quant_fills (
                    run_id, fill_id, order_id, instrument_id, side, trade_date,
                    price, shares, gross_amount, commission, stamp_duty, transfer_fee,
                    total_fee, net_cash_delta, rule_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        f.fill_id,
                        f.order_id,
                        f.instrument_id,
                        f.side.value,
                        f.trade_date.isoformat(),
                        str(f.price),
                        str(f.shares),
                        str(f.gross_amount),
                        str(f.commission),
                        str(f.stamp_duty),
                        str(f.transfer_fee),
                        str(f.total_fee),
                        str(f.net_cash_delta),
                        f.rule_version,
                    )
                    for f in report.fills
                ],
            )
            self.db.executemany(
                """
                INSERT INTO quant_fund_apps (
                    run_id, app_id, order_id, instrument_id, side, effective_nav_date,
                    confirm_date, settle_date, priced_nav, confirmed_shares, gross_amount,
                    fee, net_amount, status, reject_reason, breakdown_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        a.app_id,
                        a.order_id,
                        a.instrument_id,
                        a.side.value,
                        a.effective_nav_date.isoformat(),
                        a.confirm_date.isoformat(),
                        a.settle_date.isoformat(),
                        str(a.priced_nav) if a.priced_nav is not None else None,
                        str(a.confirmed_shares),
                        str(a.gross_amount),
                        str(a.fee),
                        str(a.net_amount),
                        a.status.value,
                        a.reject_reason,
                        json.dumps(a.holding_fee_breakdown, ensure_ascii=False),
                    )
                    for a in report.fund_applications
                ],
            )
            self.db.executemany(
                """
                INSERT INTO quant_cash_ledger (
                    run_id, entry_id, timestamp, event_key, description,
                    available_delta, withdrawable_delta, frozen_delta, in_transit_delta,
                    available_after, withdrawable_after, frozen_after, in_transit_after
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        c.entry_id,
                        c.timestamp.isoformat(),
                        c.event_key,
                        c.description,
                        str(c.available_delta),
                        str(c.withdrawable_delta),
                        str(c.frozen_delta),
                        str(c.in_transit_delta),
                        str(c.balance_after.available),
                        str(c.balance_after.withdrawable),
                        str(c.balance_after.frozen),
                        str(c.balance_after.in_transit),
                    )
                    for c in report.cash_entries
                ],
            )
            nav_rows = []
            for n in report.nav_decision + report.nav_actual:
                nav_rows.append(
                    (
                        run_id,
                        n.nav_date.isoformat(),
                        n.valuation_basis.value,
                        str(n.market_value),
                        str(n.cash_total),
                        str(n.total_equity),
                        str(n.unit_nav),
                    )
                )
            self.db.executemany(
                """
                INSERT INTO quant_portfolio_nav (
                    run_id, nav_date, valuation_basis, market_value, cash_total, total_equity, unit_nav
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                nav_rows,
            )
        return run_id

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM quant_runs ORDER BY created_at DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [self._row_to_summary(r) for r in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM quant_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        summary = self._row_to_summary(row)
        summary["orders"] = [
            dict(r) for r in self.db.execute("SELECT * FROM quant_orders WHERE run_id = ? ORDER BY id", (run_id,))
        ]
        summary["fills"] = [
            dict(r) for r in self.db.execute("SELECT * FROM quant_fills WHERE run_id = ? ORDER BY id", (run_id,))
        ]
        summary["fund_applications"] = [
            dict(r) for r in self.db.execute("SELECT * FROM quant_fund_apps WHERE run_id = ? ORDER BY id", (run_id,))
        ]
        summary["nav_decision"] = [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM quant_portfolio_nav WHERE run_id = ? AND valuation_basis = 'as_of_decision' ORDER BY nav_date",
                (run_id,),
            )
        ]
        summary["nav_actual"] = [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM quant_portfolio_nav WHERE run_id = ? AND valuation_basis = 'settled_actual' ORDER BY nav_date",
                (run_id,),
            )
        ]
        return summary

    @staticmethod
    def _row_to_summary(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "idempotency_key": row["idempotency_key"],
            "strategy_name": row["strategy_name"],
            "strategy_params": json.loads(row["strategy_params"] or "{}"),
            "snapshot_id": row["snapshot_id"],
            "data_nature": row["data_nature"],
            "verification_level": row["verification_level"],
            "engine_version": row["engine_version"],
            "frozen_config_hash": row["frozen_config_hash"],
            "resolved_rule_versions": json.loads(row["resolved_rule_versions"] or "[]"),
            "degradation_notes": json.loads(row["degradation_notes"] or "[]"),
            "fingerprint": row["fingerprint"],
            "status": row["status"],
            "metrics": json.loads(row["metrics_json"] or "{}"),
            "created_at": row["created_at"],
        }


def render_markdown_report(
    report: RunReport,
    *,
    strategy_name: str = "",
    verification_level: str = "L1",
) -> str:
    """Render a traceable, human-readable Markdown research report."""
    nature_labels = {
        "synthetic": "合成 / 受控夹具数据（非真实实盘历史）",
        "simulated": "仿真前向数据",
        "historical": "获授权真实历史数据",
    }
    nature_text = nature_labels.get(report.data_nature, report.data_nature)
    m = report.metrics
    lines = [
        f"# 量化研究复跑报告 · `{report.run_id}`",
        "",
        f"> **数据性质**：{nature_text}  ",
        f"> **验证等级**：`{verification_level}`  ",
        f"> **策略**：`{strategy_name or 'custom'}` | **快照**：`{report.snapshot_id}` | **引擎版本**：`{report.engine_version}`  ",
        f"> **配置哈希**：`{report.frozen_config_hash}` | **复跑指纹**：`{report.fingerprint()[:16]}`",
        "",
    ]
    if report.degradation_notes:
        lines.append("## 数据降级与边界说明")
        for note in report.degradation_notes:
            lines.append(f"- {note}")
        lines.append("")

    lines.extend(
        [
            "## 核心绩效与执行指标",
            "",
            "| 指标 | 数值 |",
            "| :--- | :--- |",
            f"| 期末总权益（RMB） | {m.get('ending_equity')} |",
            f"| 时间加权收益率 / CAGR | {m.get('total_return_pct')}% / {m.get('cagr_pct')}% |",
            f"| 最大回撤 / 恢复天数 | {m.get('max_drawdown_pct')}% / {m.get('max_drawdown_recovery_days')} 天 |",
            f"| 年化波动率 | {m.get('annual_volatility_pct')}% |",
            f"| Sharpe / Sortino / Calmar | {m.get('sharpe')} / {m.get('sortino')} / {m.get('calmar')} |",
            f"| 现金流年化收益率（XIRR） | {m.get('xirr_pct')}% |",
            f"| 换手率 / 资金利用率 | {m.get('turnover_pct')}% / {m.get('capital_utilization_pct')}% |",
            f"| 累计费用 / 闲置现金利息（RMB） | {m.get('total_fees')} / {m.get('idle_cash_interest', '0')} |",
            f"| 场内成交笔数 / 场外申赎笔数 | {m.get('fill_count')} / {m.get('fund_app_count')} |",
            f"| 拒单笔数 / 顺延笔数 | {m.get('rejected_order_count')} / {m.get('deferred_order_count')} |",
            f"| 生效规则版本 | {', '.join(report.resolved_rule_versions) or '无'} |",
            "",
        ]
    )
    return "\n".join(lines)
