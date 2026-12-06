"""Versioned domestic trading rule resolver (RuleResolver).

Resolves effective trading parameters by 5-tier specificity:
    market < asset_class < board < status < instrument_id
filtered by ``effective_from <= as_of_date <= effective_to``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import hashlib
import json
from typing import Any

from .models import AssetClass, Board, CENT, D, Instrument, InstrumentStatus, MILLI, ZERO


@dataclass(frozen=True)
class TradeRule:
    rule_id: str
    version: str
    effective_from: date
    params: dict[str, Any]
    effective_to: date | None = None
    source: str = ""
    market: str | None = None
    asset_class: AssetClass | None = None
    board: Board | None = None
    status: InstrumentStatus | None = None
    instrument_id: str | None = None

    @property
    def specificity(self) -> tuple[int, int, int, int, int]:
        """Higher tuple means more specific rule (instrument override wins)."""
        return (
            1 if self.instrument_id is not None else 0,
            1 if self.status is not None else 0,
            1 if self.board is not None else 0,
            1 if self.asset_class is not None else 0,
            1 if self.market is not None else 0,
        )

    def matches(self, inst: Instrument, as_of: date, status_on_date: InstrumentStatus) -> bool:
        if as_of < self.effective_from:
            return False
        if self.effective_to is not None and as_of > self.effective_to:
            return False
        if self.market is not None and inst.market != self.market:
            return False
        if self.asset_class is not None and inst.asset_class != self.asset_class:
            return False
        if self.board is not None and inst.board != self.board:
            return False
        if self.status is not None and status_on_date != self.status:
            return False
        if self.instrument_id is not None and inst.instrument_id != self.instrument_id:
            return False
        return True


@dataclass(frozen=True)
class ResolvedRule:
    instrument_id: str
    as_of_date: date
    params: dict[str, Any]
    matched_rules: tuple[str, ...]
    version_id: str

    def get(self, key: str, default: Any = None) -> Any:
        return self.params.get(key, default)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, tuple):
        return list(obj)
    return str(obj)


def default_china_rules() -> list[TradeRule]:
    """Built-in versioned domestic CN trading rules for V0.1a."""
    return [
        # --- A-share base ---
        TradeRule(
            rule_id="cn_a_share_base",
            version="2023.08.28",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.A_SHARE,
            source="SSE/SZSE/BSE Trading Rules",
            params={
                "t_plus": 1,
                "min_buy_unit": 100,
                "buy_step_unit": 100,
                "odd_lot_sell_all_only": True,
                "price_tick": CENT,
                "limit_up_pct": D("0.10"),
                "limit_down_pct": D("0.10"),
                "commission_rate": D("0.00025"),
                "min_commission": D("5.00"),
                "stamp_duty_sell_rate": D("0.001"),
                "transfer_fee_rate": D("0.00001"),
                "dividend_tax_enabled": False,
            },
        ),
        # Stamp duty halved on 2023-08-28
        TradeRule(
            rule_id="cn_a_share_stamp_duty_2023",
            version="2023.08.28",
            effective_from=date(2023, 8, 28),
            asset_class=AssetClass.A_SHARE,
            source="MOF/STA Announcement 2023 No.39",
            params={
                "stamp_duty_sell_rate": D("0.0005"),
            },
        ),
        # ChiNext 20%
        TradeRule(
            rule_id="cn_chinext_20pct",
            version="2020.08.24",
            effective_from=date(2020, 8, 24),
            asset_class=AssetClass.A_SHARE,
            board=Board.CHINEXT,
            source="SZSE ChiNext Registration Reform",
            params={
                "limit_up_pct": D("0.20"),
                "limit_down_pct": D("0.20"),
            },
        ),
        # STAR 20%, 200 shares minimum, 1 share step
        TradeRule(
            rule_id="cn_star_board",
            version="2019.07.22",
            effective_from=date(2019, 7, 22),
            asset_class=AssetClass.A_SHARE,
            board=Board.STAR,
            source="SSE STAR Market Trading Rules",
            params={
                "min_buy_unit": 200,
                "buy_step_unit": 1,
                "limit_up_pct": D("0.20"),
                "limit_down_pct": D("0.20"),
            },
        ),
        # BSE 30%, 100 shares minimum, 1 share step
        TradeRule(
            rule_id="cn_bse_board",
            version="2021.11.15",
            effective_from=date(2021, 11, 15),
            asset_class=AssetClass.A_SHARE,
            board=Board.BSE,
            source="BSE Trading Rules",
            params={
                "min_buy_unit": 100,
                "buy_step_unit": 1,
                "limit_up_pct": D("0.30"),
                "limit_down_pct": D("0.30"),
            },
        ),
        # Main board ST: 5% before 2026-07-06
        TradeRule(
            rule_id="cn_main_st_5pct",
            version="legacy_5pct",
            effective_from=date(2000, 1, 1),
            effective_to=date(2026, 7, 5),
            asset_class=AssetClass.A_SHARE,
            board=Board.MAIN,
            status=InstrumentStatus.ST,
            source="SSE/SZSE Risk Warning Rules (Pre-2026-07-06)",
            params={
                "limit_up_pct": D("0.05"),
                "limit_down_pct": D("0.05"),
            },
        ),
        # Main board ST: 10% from 2026-07-06 onward
        TradeRule(
            rule_id="cn_main_st_10pct_2026",
            version="2026.07.06",
            effective_from=date(2026, 7, 6),
            asset_class=AssetClass.A_SHARE,
            board=Board.MAIN,
            status=InstrumentStatus.ST,
            source="https://www.csrc.gov.cn/shanghai/c105566/c7643909/content.shtml",
            params={
                "limit_up_pct": D("0.10"),
                "limit_down_pct": D("0.10"),
            },
        ),
        # --- On-exchange ETF base ---
        TradeRule(
            rule_id="cn_etf_base",
            version="2024.01.18",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.ETF,
            source="https://www.sse.com.cn/assortment/fund/etf/question/c/c_20240118_5734755.shtml",
            params={
                "t_plus": 1,
                "min_buy_unit": 100,
                "buy_step_unit": 100,
                "odd_lot_sell_all_only": True,
                "price_tick": MILLI,
                "limit_up_pct": D("0.10"),
                "limit_down_pct": D("0.10"),
                "commission_rate": D("0.00025"),
                "min_commission": D("5.00"),
                "stamp_duty_sell_rate": ZERO,
                "transfer_fee_rate": ZERO,
                "dividend_tax_enabled": False,
            },
        ),
        # T+0 eligible ETF boards (bond, gold, QDII, money)
        TradeRule(
            rule_id="cn_etf_bond_t0",
            version="2024.01.18",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.ETF,
            board=Board.ETF_BOND,
            source="SSE/SZSE ETF T+0 Rules",
            params={"t_plus": 0},
        ),
        TradeRule(
            rule_id="cn_etf_gold_t0",
            version="2024.01.18",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.ETF,
            board=Board.ETF_GOLD,
            source="SSE/SZSE ETF T+0 Rules",
            params={"t_plus": 0},
        ),
        TradeRule(
            rule_id="cn_etf_qdii_t0",
            version="2024.01.18",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.ETF,
            board=Board.ETF_QDII,
            source="SSE/SZSE ETF T+0 Rules",
            params={"t_plus": 0},
        ),
        TradeRule(
            rule_id="cn_etf_money_t0",
            version="2024.01.18",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.ETF,
            board=Board.ETF_MONEY,
            source="SSE/SZSE ETF T+0 Rules",
            params={"t_plus": 0},
        ),
        # --- Off-exchange Mutual Fund base ---
        TradeRule(
            rule_id="cn_mutual_fund_base",
            version="2024.01.01",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.MUTUAL_FUND,
            source="https://www.csrc.gov.cn/csrc/c106256/c1653978/1653978/files/1b26d5810f794a629581888ace061d08.pdf#page=7",
            params={
                "cutoff_hhmm": "15:00",
                "confirm_lag_days": 1,
                "redeem_settle_lag_days": 3,
                "subscribe_fee_rate": D("0.015"),
                "channel_fee_discount": D("0.1"),  # 1 折默认渠道折扣
                "short_term_redeem_days": 7,  # natural days
                "short_term_redeem_fee_rate": D("0.015"),
                "normal_redeem_fee_rate": D("0.005"),
                "long_term_free_days": 365,
            },
        ),
        # QDII mutual fund longer confirm/settle lags
        TradeRule(
            rule_id="cn_mutual_fund_qdii",
            version="2024.01.01",
            effective_from=date(2000, 1, 1),
            asset_class=AssetClass.MUTUAL_FUND,
            board=Board.FUND_QDII,
            source="QDII Fund Prospectus Convention",
            params={
                "confirm_lag_days": 2,
                "redeem_settle_lag_days": 6,
            },
        ),
    ]


class RuleResolver:
    """Resolves point-in-time trading rules with strict 5-tier specificity."""

    def __init__(
        self,
        rules: list[TradeRule] | None = None,
        *,
        overrides: dict[str, Any] | None = None,
    ):
        self._rules: list[TradeRule] = list(rules) if rules is not None else default_china_rules()
        self._overrides: dict[str, Any] = dict(overrides or {})

    def add_rule(self, rule: TradeRule) -> None:
        self._rules.append(rule)

    def resolve(self, inst: Instrument, as_of: date) -> ResolvedRule:
        status_on_date = inst.status_on(as_of)
        matched = [r for r in self._rules if r.matches(inst, as_of, status_on_date)]
        if not matched:
            raise ValueError(
                f"No active trading rule found for {inst.instrument_id} on {as_of.isoformat()}"
            )
        # Sort least-specific -> most-specific; tie-break by effective_from then rule_id
        matched.sort(key=lambda r: (r.specificity, r.effective_from, r.rule_id))

        merged: dict[str, Any] = {}
        rule_tags: list[str] = []
        for r in matched:
            merged.update(r.params)
            rule_tags.append(f"{r.rule_id}@{r.version}")

        # C-class mutual fund default: 0 subscription fee unless explicitly overridden by instrument rule
        if (
            inst.asset_class == AssetClass.MUTUAL_FUND
            and inst.share_class.upper() == "C"
            and not any(r.instrument_id == inst.instrument_id and "subscribe_fee_rate" in r.params for r in matched)
        ):
            merged["subscribe_fee_rate"] = ZERO

        # Run-level overrides (e.g., min_commission=0 for 免五 or channel_fee_discount)
        for k, v in self._overrides.items():
            merged[k] = v

        payload = json.dumps(
            {"rules": rule_tags, "params": merged},
            sort_keys=True,
            default=_json_default,
        )
        ver_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
        return ResolvedRule(
            instrument_id=inst.instrument_id,
            as_of_date=as_of,
            params=merged,
            matched_rules=tuple(rule_tags),
            version_id=f"rv_{ver_hash}",
        )
