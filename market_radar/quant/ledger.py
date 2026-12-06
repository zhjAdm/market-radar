"""Decimal transaction ledger with four-state cash and FIFO position lots."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN
from typing import Callable

from .models import (
    AssetClass,
    CashLedgerEntry,
    CashState,
    CN_TZ,
    CorporateAction,
    CorporateActionType,
    D,
    DividendMode,
    ExternalCashFlow,
    Fill,
    Instrument,
    ONE,
    OrderSide,
    PositionLot,
    ZERO,
    q_fund_shares,
    q_money,
)


class Ledger:
    """Authoritative decimal cash and position-lot ledger with idempotent event keys."""

    def __init__(self, initial_cash: Decimal, start_time: datetime):
        init = q_money(D(initial_cash))
        self.cash = CashState(available=init, withdrawable=init, frozen=ZERO, in_transit=ZERO)
        self.cash.validate()
        self.lots: dict[str, list[PositionLot]] = {}
        self.cash_entries: list[CashLedgerEntry] = []
        self.fills: list[Fill] = []
        self._applied_keys: set[str] = set()
        self._pending_withdrawable: list[tuple[date, Decimal]] = []
        self._seq = 0
        self.total_idle_interest: Decimal = ZERO
        self._record_cash_entry(
            timestamp=start_time,
            event_key="init_cash",
            description="Initial capital",
            avail_d=init,
            withd_d=init,
            frozen_d=ZERO,
            transit_d=ZERO,
        )

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:06d}"

    def _ensure_unique(self, event_key: str) -> None:
        if event_key in self._applied_keys:
            raise ValueError(f"Duplicate ledger event key: {event_key}")
        self._applied_keys.add(event_key)

    def _record_cash_entry(
        self,
        *,
        timestamp: datetime,
        event_key: str,
        description: str,
        avail_d: Decimal,
        withd_d: Decimal,
        frozen_d: Decimal,
        transit_d: Decimal,
    ) -> None:
        self.cash.validate()
        self.cash_entries.append(
            CashLedgerEntry(
                entry_id=self._next_id("cash"),
                timestamp=timestamp,
                event_key=event_key,
                description=description,
                available_delta=avail_d,
                withdrawable_delta=withd_d,
                frozen_delta=frozen_d,
                in_transit_delta=transit_d,
                balance_after=self.cash,
            )
        )

    # --- Cash state transitions ---

    def apply_external_cash_flow(self, flow: ExternalCashFlow, timestamp: datetime) -> None:
        self._ensure_unique(f"ext_cf:{flow.flow_id}")
        amt = q_money(flow.amount)
        if amt < ZERO and self.cash.withdrawable + amt < ZERO:
            raise ValueError(f"Insufficient withdrawable cash for withdrawal {amt}")
        self.cash = CashState(
            available=self.cash.available + amt,
            withdrawable=self.cash.withdrawable + amt,
            frozen=self.cash.frozen,
            in_transit=self.cash.in_transit,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=f"ext_cf:{flow.flow_id}",
            description=flow.description or f"External cash flow {flow.flow_id}",
            avail_d=amt,
            withd_d=amt,
            frozen_d=ZERO,
            transit_d=ZERO,
        )

    def unlock_withdrawable(self, today: date, timestamp: datetime) -> Decimal:
        """Unlock T+1 on-exchange sell proceeds into withdrawable cash."""
        remaining: list[tuple[date, Decimal]] = []
        unlocked = ZERO
        for unlock_date, amt in self._pending_withdrawable:
            if unlock_date <= today:
                unlocked += amt
            else:
                remaining.append((unlock_date, amt))
        self._pending_withdrawable = remaining
        if unlocked <= ZERO:
            return ZERO
        actual = min(unlocked, self.cash.available - self.cash.withdrawable)
        if actual <= ZERO:
            return ZERO
        self.cash = CashState(
            available=self.cash.available,
            withdrawable=self.cash.withdrawable + actual,
            frozen=self.cash.frozen,
            in_transit=self.cash.in_transit,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=f"unlock_withdrawable:{today.isoformat()}:{self._seq}",
            description="T+1 sell proceeds become withdrawable",
            avail_d=ZERO,
            withd_d=actual,
            frozen_d=ZERO,
            transit_d=ZERO,
        )
        return actual

    def accrue_idle_cash_interest(
        self,
        today: date,
        annual_rate: Decimal,
        timestamp: datetime,
    ) -> Decimal:
        """Accrue daily money-fund/demand interest on idle ``available`` cash."""
        if annual_rate <= ZERO or self.cash.available <= ZERO:
            return ZERO
        interest = q_money(self.cash.available * annual_rate / D("365"))
        if interest <= ZERO:
            return ZERO
        event_key = f"idle_interest:{today.isoformat()}"
        self._ensure_unique(event_key)
        self.cash = CashState(
            available=self.cash.available + interest,
            withdrawable=self.cash.withdrawable + interest,
            frozen=self.cash.frozen,
            in_transit=self.cash.in_transit,
        )
        self.total_idle_interest += interest
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=f"Idle cash interest ({(annual_rate * D('100')).quantize(D('0.01'))}% p.a.)",
            avail_d=interest,
            withd_d=interest,
            frozen_d=ZERO,
            transit_d=ZERO,
        )
        return interest

    def spend_available_for_exchange_buy(
        self,
        *,
        amount: Decimal,
        event_key: str,
        timestamp: datetime,
        description: str,
    ) -> None:
        """Spend ``available`` cash for A-share/ETF buy.

        Consumes non-withdrawable available cash first before reducing withdrawable.
        """
        self._ensure_unique(event_key)
        amt = q_money(amount)
        if amt > self.cash.available:
            raise ValueError(f"Insufficient available cash: need {amt}, have {self.cash.available}")
        non_withdrawable = self.cash.available - self.cash.withdrawable
        from_non_w = min(amt, non_withdrawable)
        from_w = amt - from_non_w

        # Reduce pending T+1 unlock queue by the portion of non-withdrawable cash consumed
        if from_non_w > ZERO and self._pending_withdrawable:
            to_reduce = from_non_w
            updated: list[tuple[date, Decimal]] = []
            for d, u_amt in self._pending_withdrawable:
                if to_reduce <= ZERO:
                    updated.append((d, u_amt))
                elif u_amt <= to_reduce:
                    to_reduce -= u_amt
                else:
                    updated.append((d, u_amt - to_reduce))
                    to_reduce = ZERO
            self._pending_withdrawable = updated

        self.cash = CashState(
            available=self.cash.available - amt,
            withdrawable=self.cash.withdrawable - from_w,
            frozen=self.cash.frozen,
            in_transit=self.cash.in_transit,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=description,
            avail_d=-amt,
            withd_d=-from_w,
            frozen_d=ZERO,
            transit_d=ZERO,
        )

    def credit_exchange_sell(
        self,
        *,
        amount: Decimal,
        unlock_date: date,
        event_key: str,
        timestamp: datetime,
        description: str,
    ) -> None:
        """Credit on-exchange sell proceeds: immediately available, withdrawable on T+1."""
        self._ensure_unique(event_key)
        amt = q_money(amount)
        self.cash = CashState(
            available=self.cash.available + amt,
            withdrawable=self.cash.withdrawable,
            frozen=self.cash.frozen,
            in_transit=self.cash.in_transit,
        )
        self._pending_withdrawable.append((unlock_date, amt))
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=description,
            avail_d=amt,
            withd_d=ZERO,
            frozen_d=ZERO,
            transit_d=ZERO,
        )

    def freeze_for_fund_subscribe(
        self,
        *,
        amount: Decimal,
        event_key: str,
        timestamp: datetime,
        description: str,
    ) -> None:
        """Freeze withdrawable cash for an off-exchange fund subscription."""
        self._ensure_unique(event_key)
        amt = q_money(amount)
        if amt > self.cash.withdrawable:
            raise ValueError(
                f"Insufficient withdrawable cash: need {amt}, have {self.cash.withdrawable}"
            )
        self.cash = CashState(
            available=self.cash.available - amt,
            withdrawable=self.cash.withdrawable - amt,
            frozen=self.cash.frozen + amt,
            in_transit=self.cash.in_transit,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=description,
            avail_d=-amt,
            withd_d=-amt,
            frozen_d=amt,
            transit_d=ZERO,
        )

    def unfreeze_fund_subscribe(
        self,
        *,
        amount: Decimal,
        event_key: str,
        timestamp: datetime,
        description: str,
    ) -> None:
        """Release frozen cash back to available & withdrawable when subscription is rejected."""
        self._ensure_unique(event_key)
        amt = q_money(amount)
        self.cash = CashState(
            available=self.cash.available + amt,
            withdrawable=self.cash.withdrawable + amt,
            frozen=self.cash.frozen - amt,
            in_transit=self.cash.in_transit,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=description,
            avail_d=amt,
            withd_d=amt,
            frozen_d=-amt,
            transit_d=ZERO,
        )

    def consume_frozen_for_fund_confirm(
        self,
        *,
        amount: Decimal,
        event_key: str,
        timestamp: datetime,
        description: str,
    ) -> None:
        """Deduct frozen cash permanently upon fund subscription confirmation."""
        self._ensure_unique(event_key)
        amt = q_money(amount)
        self.cash = CashState(
            available=self.cash.available,
            withdrawable=self.cash.withdrawable,
            frozen=self.cash.frozen - amt,
            in_transit=self.cash.in_transit,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=description,
            avail_d=ZERO,
            withd_d=ZERO,
            frozen_d=-amt,
            transit_d=ZERO,
        )

    def add_in_transit_for_fund_redeem(
        self,
        *,
        amount: Decimal,
        event_key: str,
        timestamp: datetime,
        description: str,
    ) -> None:
        """Record confirmed fund redemption net proceeds as in-transit cash."""
        self._ensure_unique(event_key)
        amt = q_money(amount)
        self.cash = CashState(
            available=self.cash.available,
            withdrawable=self.cash.withdrawable,
            frozen=self.cash.frozen,
            in_transit=self.cash.in_transit + amt,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=description,
            avail_d=ZERO,
            withd_d=ZERO,
            frozen_d=ZERO,
            transit_d=amt,
        )

    def settle_in_transit_cash(
        self,
        *,
        amount: Decimal,
        event_key: str,
        timestamp: datetime,
        description: str,
    ) -> None:
        """Move settled fund redemption cash from in_transit to available & withdrawable."""
        self._ensure_unique(event_key)
        amt = q_money(amount)
        self.cash = CashState(
            available=self.cash.available + amt,
            withdrawable=self.cash.withdrawable + amt,
            frozen=self.cash.frozen,
            in_transit=self.cash.in_transit - amt,
        )
        self._record_cash_entry(
            timestamp=timestamp,
            event_key=event_key,
            description=description,
            avail_d=amt,
            withd_d=amt,
            frozen_d=ZERO,
            transit_d=-amt,
        )

    # --- Position lot management ---

    def add_lot(
        self,
        *,
        instrument_id: str,
        shares: Decimal,
        cost_per_share: Decimal,
        acquired_date: date,
        sellable_date: date,
        holding_start_date: date,
        source: str = "trade",
    ) -> PositionLot:
        lot = PositionLot(
            lot_id=self._next_id("lot"),
            instrument_id=instrument_id,
            shares=shares,
            cost_per_share=cost_per_share,
            acquired_date=acquired_date,
            sellable_date=sellable_date,
            holding_start_date=holding_start_date,
            source=source,
        )
        self.lots.setdefault(instrument_id, []).append(lot)
        return lot

    def total_shares(self, instrument_id: str) -> Decimal:
        return sum((lot.shares for lot in self.lots.get(instrument_id, [])), ZERO)

    def sellable_shares(self, instrument_id: str, as_of: date) -> Decimal:
        return sum(
            (lot.shares for lot in self.lots.get(instrument_id, []) if lot.sellable_date <= as_of),
            ZERO,
        )

    def consume_lots_fifo(
        self,
        instrument_id: str,
        shares_to_consume: Decimal,
        as_of: date,
    ) -> list[tuple[PositionLot, Decimal, int]]:
        """Consume ``shares_to_consume`` from sellable lots in FIFO order.

        Returns list of ``(lot, consumed_shares, natural_holding_days)``.
        """
        if shares_to_consume <= ZERO:
            raise ValueError("shares_to_consume must be positive")
        avail = self.sellable_shares(instrument_id, as_of)
        if shares_to_consume > avail:
            raise ValueError(
                f"Insufficient sellable shares for {instrument_id}: need {shares_to_consume}, have {avail}"
            )
        remaining = shares_to_consume
        consumed: list[tuple[PositionLot, Decimal, int]] = []
        kept: list[PositionLot] = []
        for lot in self.lots.get(instrument_id, []):
            if remaining <= ZERO or lot.sellable_date > as_of:
                kept.append(lot)
                continue
            holding_days = (as_of - lot.holding_start_date).days
            if lot.shares <= remaining:
                consumed.append((lot, lot.shares, holding_days))
                remaining -= lot.shares
            else:
                consumed.append((lot, remaining, holding_days))
                lot.shares -= remaining
                remaining = ZERO
                kept.append(lot)
        self.lots[instrument_id] = [l for l in kept if l.shares > ZERO]
        return consumed

    # --- Corporate actions ---

    def apply_corporate_action(
        self,
        action: CorporateAction,
        inst: Instrument,
        timestamp: datetime,
        *,
        rights_policy: str = "waive",
    ) -> None:
        event_key = f"ca:{action.action_id}"
        self._ensure_unique(event_key)
        total = self.total_shares(inst.instrument_id)
        if total <= ZERO:
            return

        if action.action_type == CorporateActionType.CASH_DIVIDEND:
            div_cash = q_money(total * action.cash_per_share)
            mode = action.dividend_mode or inst.dividend_mode
            if mode == DividendMode.REINVEST:
                if action.reinvest_nav is None or action.reinvest_nav <= ZERO:
                    raise ValueError(f"Missing reinvest_nav for {action.action_id}")
                new_shares = q_fund_shares(div_cash / action.reinvest_nav)
                confirm_d = action.reinvest_confirm_date or action.ex_date
                if new_shares > ZERO:
                    # Reinvested fund shares start a fresh holding period from confirm_d!
                    self.add_lot(
                        instrument_id=inst.instrument_id,
                        shares=new_shares,
                        cost_per_share=action.reinvest_nav,
                        acquired_date=confirm_d,
                        sellable_date=confirm_d,
                        holding_start_date=confirm_d,
                        source="dividend_reinvest",
                    )
            else:
                self.cash = CashState(
                    available=self.cash.available + div_cash,
                    withdrawable=self.cash.withdrawable + div_cash,
                    frozen=self.cash.frozen,
                    in_transit=self.cash.in_transit,
                )
                self._record_cash_entry(
                    timestamp=timestamp,
                    event_key=event_key,
                    description=f"Cash dividend {inst.symbol}",
                    avail_d=div_cash,
                    withd_d=div_cash,
                    frozen_d=ZERO,
                    transit_d=ZERO,
                )

        elif action.action_type == CorporateActionType.STOCK_DIVIDEND:
            raw_bonus = total * action.stock_ratio
            bonus_shares = (
                raw_bonus.quantize(ONE, rounding=ROUND_DOWN)
                if inst.asset_class in (AssetClass.A_SHARE, AssetClass.ETF)
                else q_fund_shares(raw_bonus)
            )
            if bonus_shares > ZERO:
                self.add_lot(
                    instrument_id=inst.instrument_id,
                    shares=bonus_shares,
                    cost_per_share=ZERO,
                    acquired_date=action.ex_date,
                    sellable_date=action.ex_date,
                    holding_start_date=action.ex_date,
                    source="stock_dividend",
                )

        elif action.action_type in (CorporateActionType.ETF_SPLIT, CorporateActionType.ETF_MERGE):
            ratio = action.split_ratio
            if ratio <= ZERO:
                raise ValueError(f"Invalid split_ratio {ratio} for {action.action_id}")
            for lot in self.lots.get(inst.instrument_id, []):
                lot.shares = (lot.shares * ratio).quantize(ONE, rounding=ROUND_DOWN)
                lot.cost_per_share = lot.cost_per_share / ratio
            self.lots[inst.instrument_id] = [
                l for l in self.lots.get(inst.instrument_id, []) if l.shares > ZERO
            ]

        elif action.action_type == CorporateActionType.RIGHTS_ISSUE:
            if rights_policy == "participate" and action.rights_ratio > ZERO and action.rights_price > ZERO:
                entitled = (total * action.rights_ratio).quantize(ONE, rounding=ROUND_DOWN)
                max_affordable = (self.cash.available / action.rights_price).quantize(ONE, rounding=ROUND_DOWN)
                sub_shares = min(entitled, max_affordable)
                if sub_shares > ZERO:
                    cost = q_money(sub_shares * action.rights_price)
                    # Record spend directly without double-checking event_key
                    non_w = self.cash.available - self.cash.withdrawable
                    from_w = max(ZERO, cost - non_w)
                    self.cash = CashState(
                        available=self.cash.available - cost,
                        withdrawable=self.cash.withdrawable - from_w,
                        frozen=self.cash.frozen,
                        in_transit=self.cash.in_transit,
                    )
                    self._record_cash_entry(
                        timestamp=timestamp,
                        event_key=event_key,
                        description=f"Rights issue {inst.symbol} ({sub_shares} sh)",
                        avail_d=-cost,
                        withd_d=-from_w,
                        frozen_d=ZERO,
                        transit_d=ZERO,
                    )
                    self.add_lot(
                        instrument_id=inst.instrument_id,
                        shares=sub_shares,
                        cost_per_share=action.rights_price,
                        acquired_date=action.ex_date,
                        sellable_date=action.ex_date,
                        holding_start_date=action.ex_date,
                        source="rights_issue",
                    )

        elif action.action_type == CorporateActionType.DELIST_LIQUIDATION:
            liq_price = action.liquidation_price or ZERO
            proceeds = q_money(total * liq_price)
            self.lots[inst.instrument_id] = []
            if proceeds > ZERO:
                self.cash = CashState(
                    available=self.cash.available + proceeds,
                    withdrawable=self.cash.withdrawable + proceeds,
                    frozen=self.cash.frozen,
                    in_transit=self.cash.in_transit,
                )
                self._record_cash_entry(
                    timestamp=timestamp,
                    event_key=event_key,
                    description=f"Liquidation {inst.symbol}",
                    avail_d=proceeds,
                    withd_d=proceeds,
                    frozen_d=ZERO,
                    transit_d=ZERO,
                )

    # --- EOD Reconciliation ---

    def reconcile_eod(
        self,
        as_of: date,
        price_lookup: Callable[[str], Decimal | None],
    ) -> tuple[Decimal, Decimal, tuple[str, ...]]:
        """Assert ledger invariants and compute ``(market_value, total_equity, missing_ids)``."""
        self.cash.validate()
        market_value = ZERO
        missing: list[str] = []
        for inst_id, lot_list in sorted(self.lots.items()):
            tot = sum((l.shares for l in lot_list), ZERO)
            sellable = sum((l.shares for l in lot_list if l.sellable_date <= as_of), ZERO)
            if sellable > tot or sellable < ZERO or tot < ZERO:
                raise AssertionError(
                    f"Position invariant violated for {inst_id}: sellable={sellable}, total={tot}"
                )
            if tot == ZERO:
                continue
            px = price_lookup(inst_id)
            if px is None:
                missing.append(inst_id)
            else:
                market_value += q_money(tot * px)
        total_equity = market_value + self.cash.total
        if total_equity != market_value + self.cash.available + self.cash.frozen + self.cash.in_transit:
            raise AssertionError("Total equity reconciliation mismatch")
        return market_value, total_equity, tuple(missing)
