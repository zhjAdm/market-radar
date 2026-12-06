"""Three asset-specific executors: A-share, on-exchange ETF, and off-exchange mutual fund."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN
from typing import Callable

from .ledger import Ledger
from .models import (
    AssetClass,
    CENT,
    CN_TZ,
    D,
    DailyBar,
    Fill,
    FillPriceMode,
    FundAppStatus,
    FundApplication,
    FundNavRecord,
    Instrument,
    ONE,
    Order,
    OrderSide,
    OrderStatus,
    ZERO,
    q_fund_shares,
    q_money,
    q_price,
)
from .rules import ResolvedRule, RuleResolver


def _calc_limit_prices(
    prev_close: Decimal,
    limit_up_pct: Decimal | None,
    limit_down_pct: Decimal | None,
    tick: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    up = q_price(prev_close * (ONE + limit_up_pct), tick) if limit_up_pct is not None else None
    down = q_price(prev_close * (ONE - limit_down_pct), tick) if limit_down_pct is not None else None
    return up, down


def _select_fill_price(
    bar: DailyBar,
    side: OrderSide,
    mode: FillPriceMode,
    slippage_bps: Decimal,
    tick: Decimal,
) -> Decimal:
    if mode == FillPriceMode.NEXT_VWAP and bar.vwap is not None:
        base = bar.vwap
    elif mode == FillPriceMode.NEXT_CLOSE:
        base = bar.close
    else:
        base = bar.open
    slip = slippage_bps / D("10000")
    raw = base * (ONE + slip) if side == OrderSide.BUY else base * (ONE - slip)
    return q_price(raw, tick)


def _round_down_buy_lot(raw_shares: Decimal, min_unit: int, step_unit: int) -> Decimal:
    qty = int(raw_shares.to_integral_value(rounding=ROUND_DOWN))
    if qty < min_unit:
        return ZERO
    extra = ((qty - min_unit) // step_unit) * step_unit
    return D(min_unit + extra)


def _calc_exchange_fees(
    gross: Decimal,
    side: OrderSide,
    rule: ResolvedRule,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return ``(commission, stamp_duty, transfer_fee)``."""
    comm_rate: Decimal = rule.get("commission_rate", ZERO)
    min_comm: Decimal = rule.get("min_commission", ZERO)
    raw_comm = q_money(gross * comm_rate)
    commission = max(min_comm, raw_comm) if gross > ZERO and (comm_rate > ZERO or min_comm > ZERO) else ZERO

    stamp_rate: Decimal = rule.get("stamp_duty_sell_rate", ZERO)
    stamp_duty = q_money(gross * stamp_rate) if side == OrderSide.SELL else ZERO

    transfer_rate: Decimal = rule.get("transfer_fee_rate", ZERO)
    transfer_fee = q_money(gross * transfer_rate)
    return commission, stamp_duty, transfer_fee


class ExchangeExecutor:
    """Shared secondary-market executor parameterized for A-shares and on-exchange ETFs."""

    id_prefix: str = "fill"

    def __init__(
        self,
        resolver: RuleResolver,
        next_trading_day: Callable[[str, date], date],
        *,
        fill_price_mode: FillPriceMode = FillPriceMode.NEXT_OPEN,
        slippage_bps: Decimal = ZERO,
        max_participation_rate: Decimal = D("0.05"),
    ):
        self.resolver = resolver
        self.next_trading_day = next_trading_day
        self.fill_price_mode = fill_price_mode
        self.slippage_bps = slippage_bps
        self.max_participation_rate = max_participation_rate
        self._fill_seq = 0

    def _next_fill_id(self) -> str:
        self._fill_seq += 1
        return f"{self.id_prefix}_{self._fill_seq:06d}"

    def execute(
        self,
        order: Order,
        inst: Instrument,
        bar: DailyBar | None,
        ledger: Ledger,
        exec_time: datetime,
    ) -> Fill | None:
        trade_date = order.scheduled_date
        rule = self.resolver.resolve(inst, trade_date)
        order.rule_version = rule.version_id

        if bar is None or bar.suspended or bar.volume <= ZERO:
            order.status = OrderStatus.DEFERRED if order.defer_on_block else OrderStatus.REJECTED
            order.reject_reason = "suspended_or_no_volume"
            return None

        tick: Decimal = rule.get("price_tick", CENT)
        limit_up, limit_down = _calc_limit_prices(
            bar.prev_close,
            rule.get("limit_up_pct"),
            rule.get("limit_down_pct"),
            tick,
        )

        # Conservative daily-bar limit-up / limit-down blocking
        if order.side == OrderSide.BUY and limit_up is not None:
            if (bar.high == bar.low and bar.close >= limit_up) or bar.open >= limit_up:
                order.status = OrderStatus.DEFERRED if order.defer_on_block else OrderStatus.REJECTED
                order.reject_reason = "limit_up_blocked"
                return None

        if order.side == OrderSide.SELL and limit_down is not None:
            if (bar.high == bar.low and bar.close <= limit_down) or bar.open <= limit_down:
                order.status = OrderStatus.DEFERRED if order.defer_on_block else OrderStatus.REJECTED
                order.reject_reason = "limit_down_blocked"
                return None

        fill_price = _select_fill_price(bar, order.side, self.fill_price_mode, self.slippage_bps, tick)
        # Clamp fill price within daily limit band if applicable
        if limit_up is not None and fill_price > limit_up:
            fill_price = limit_up
        if limit_down is not None and fill_price < limit_down:
            fill_price = limit_down

        min_unit: int = int(rule.get("min_buy_unit", 100))
        step_unit: int = int(rule.get("buy_step_unit", 100))
        max_vol_shares = (bar.volume * self.max_participation_rate).to_integral_value(rounding=ROUND_DOWN)

        if order.side == OrderSide.BUY:
            return self._execute_buy(
                order, inst, trade_date, fill_price, min_unit, step_unit, max_vol_shares, rule, ledger, exec_time
            )
        if order.side == OrderSide.SELL:
            return self._execute_sell(
                order, inst, trade_date, fill_price, min_unit, step_unit, max_vol_shares, rule, ledger, exec_time
            )
        order.status = OrderStatus.REJECTED
        order.reject_reason = f"unsupported_side:{order.side.value}"
        return None

    def _execute_buy(
        self,
        order: Order,
        inst: Instrument,
        trade_date: date,
        fill_price: Decimal,
        min_unit: int,
        step_unit: int,
        max_vol_shares: Decimal,
        rule: ResolvedRule,
        ledger: Ledger,
        exec_time: datetime,
    ) -> Fill | None:
        if order.requested_shares is not None:
            desired = order.requested_shares
            if desired < min_unit or (int(desired) - min_unit) % step_unit != 0:
                order.status = OrderStatus.REJECTED
                order.reject_reason = "invalid_buy_lot_size"
                return None
        elif order.requested_amount is not None:
            budget = min(order.requested_amount, ledger.cash.available)
            est_rate = rule.get("commission_rate", ZERO) + rule.get("transfer_fee_rate", ZERO)
            min_comm = rule.get("min_commission", ZERO)
            usable = max(ZERO, budget - min_comm)
            raw_sh = usable / (fill_price * (ONE + est_rate)) if fill_price > ZERO else ZERO
            desired = _round_down_buy_lot(raw_sh, min_unit, step_unit)
            if desired <= ZERO:
                order.status = OrderStatus.REJECTED
                order.reject_reason = "insufficient_cash_for_min_lot"
                return None
        else:
            order.status = OrderStatus.REJECTED
            order.reject_reason = "missing_quantity_or_amount"
            return None

        # Enforce liquidity participation cap
        capped_vol = _round_down_buy_lot(max_vol_shares, min_unit, step_unit)
        exec_shares = min(desired, capped_vol)
        if exec_shares <= ZERO:
            order.status = OrderStatus.DEFERRED if order.defer_on_block else OrderStatus.REJECTED
            order.reject_reason = "insufficient_liquidity"
            return None

        # Trim down by step_unit if exact fee pushes total cost over available cash
        while exec_shares >= min_unit:
            gross = q_money(exec_shares * fill_price)
            comm, stamp, xfer = _calc_exchange_fees(gross, OrderSide.BUY, rule)
            total_cost = gross + comm + stamp + xfer
            if total_cost <= ledger.cash.available:
                break
            next_sh = exec_shares - step_unit
            if next_sh < min_unit:
                exec_shares = ZERO
                break
            exec_shares = next_sh

        if exec_shares <= ZERO:
            order.status = OrderStatus.REJECTED
            order.reject_reason = "insufficient_available_cash"
            return None

        gross = q_money(exec_shares * fill_price)
        comm, stamp, xfer = _calc_exchange_fees(gross, OrderSide.BUY, rule)
        total_fee = comm + stamp + xfer
        total_cost = gross + total_fee

        t_plus = int(rule.get("t_plus", 1))
        sellable_date = trade_date if t_plus == 0 else self.next_trading_day(inst.calendar, trade_date)

        fill = Fill(
            fill_id=self._next_fill_id(),
            order_id=order.order_id,
            instrument_id=inst.instrument_id,
            side=OrderSide.BUY,
            trade_date=trade_date,
            price=fill_price,
            shares=exec_shares,
            gross_amount=gross,
            commission=comm,
            stamp_duty=stamp,
            transfer_fee=xfer,
            dividend_tax=ZERO,
            total_fee=total_fee,
            net_cash_delta=-total_cost,
            rule_version=rule.version_id,
        )
        ledger.spend_available_for_exchange_buy(
            amount=total_cost,
            event_key=f"fill:{fill.fill_id}",
            timestamp=exec_time,
            description=f"Buy {inst.symbol} {exec_shares}@{fill_price}",
        )
        ledger.add_lot(
            instrument_id=inst.instrument_id,
            shares=exec_shares,
            cost_per_share=fill_price,
            acquired_date=trade_date,
            sellable_date=sellable_date,
            holding_start_date=trade_date,
            source="trade",
        )
        ledger.fills.append(fill)

        order.filled_shares = exec_shares
        if exec_shares < desired:
            order.status = OrderStatus.PARTIAL
            order.reject_reason = "liquidity_participation_capped"
        else:
            order.status = OrderStatus.FILLED
        return fill

    def _execute_sell(
        self,
        order: Order,
        inst: Instrument,
        trade_date: date,
        fill_price: Decimal,
        min_unit: int,
        step_unit: int,
        max_vol_shares: Decimal,
        rule: ResolvedRule,
        ledger: Ledger,
        exec_time: datetime,
    ) -> Fill | None:
        total_pos = ledger.total_shares(inst.instrument_id)
        sellable = ledger.sellable_shares(inst.instrument_id, trade_date)
        if sellable <= ZERO:
            order.status = OrderStatus.REJECTED
            order.reject_reason = "t_plus_1_locked" if total_pos > ZERO else "insufficient_position"
            return None

        desired = order.requested_shares if order.requested_shares is not None else sellable
        if desired > sellable:
            order.status = OrderStatus.REJECTED
            order.reject_reason = "exceeds_sellable_shares"
            return None

        # CN A-share / ETF odd-lot rule: odd portion must be sold in full in one order
        if rule.get("odd_lot_sell_all_only", True):
            sellable_odd = int(sellable) % step_unit
            desired_odd = int(desired) % step_unit
            if sellable < min_unit and desired != sellable:
                order.status = OrderStatus.REJECTED
                order.reject_reason = "odd_lot_must_sell_all"
                return None
            if desired_odd != 0 and desired_odd != sellable_odd:
                order.status = OrderStatus.REJECTED
                order.reject_reason = "odd_lot_must_sell_all"
                return None

        # Liquidity participation cap
        if max_vol_shares <= ZERO:
            order.status = OrderStatus.DEFERRED if order.defer_on_block else OrderStatus.REJECTED
            order.reject_reason = "insufficient_liquidity"
            return None

        if desired <= max_vol_shares:
            exec_shares = desired
        else:
            exec_shares = (max_vol_shares // step_unit) * step_unit
            if exec_shares <= ZERO:
                order.status = OrderStatus.DEFERRED if order.defer_on_block else OrderStatus.REJECTED
                order.reject_reason = "insufficient_liquidity"
                return None

        consumed = ledger.consume_lots_fifo(inst.instrument_id, exec_shares, trade_date)
        gross = q_money(exec_shares * fill_price)
        comm, stamp, xfer = _calc_exchange_fees(gross, OrderSide.SELL, rule)
        total_fee = comm + stamp + xfer
        net_proceeds = gross - total_fee
        unlock_date = self.next_trading_day(inst.calendar, trade_date)

        fill = Fill(
            fill_id=self._next_fill_id(),
            order_id=order.order_id,
            instrument_id=inst.instrument_id,
            side=OrderSide.SELL,
            trade_date=trade_date,
            price=fill_price,
            shares=exec_shares,
            gross_amount=gross,
            commission=comm,
            stamp_duty=stamp,
            transfer_fee=xfer,
            dividend_tax=ZERO,
            total_fee=total_fee,
            net_cash_delta=net_proceeds,
            rule_version=rule.version_id,
        )
        ledger.credit_exchange_sell(
            amount=net_proceeds,
            unlock_date=unlock_date,
            event_key=f"fill:{fill.fill_id}",
            timestamp=exec_time,
            description=f"Sell {inst.symbol} {exec_shares}@{fill_price} (lots={len(consumed)})",
        )
        ledger.fills.append(fill)

        order.filled_shares = exec_shares
        if exec_shares < desired:
            order.status = OrderStatus.PARTIAL
            order.reject_reason = "liquidity_participation_capped"
        else:
            order.status = OrderStatus.FILLED
        return fill


class AShareExecutor(ExchangeExecutor):
    """A-share secondary-market executor."""

    id_prefix = "afill"


class EtfExecutor(ExchangeExecutor):
    """On-exchange ETF secondary-market executor."""

    id_prefix = "efill"


class FundExecutor:
    """Off-exchange mutual fund subscription / redemption executor."""

    def __init__(
        self,
        resolver: RuleResolver,
        is_open_day: Callable[[str, date], bool],
        next_open_day: Callable[[str, date], date],
        add_open_days: Callable[[str, date, int], date],
    ):
        self.resolver = resolver
        self.is_open_day = is_open_day
        self.next_open_day = next_open_day
        self.add_open_days = add_open_days
        self.applications: list[FundApplication] = []
        self._app_seq = 0

    def _next_app_id(self) -> str:
        self._app_seq += 1
        return f"fapp_{self._app_seq:06d}"

    def submit(
        self,
        order: Order,
        inst: Instrument,
        ledger: Ledger,
    ) -> FundApplication | None:
        sub_time = order.created_at
        sub_date = sub_time.date()
        rule = self.resolver.resolve(inst, sub_date)
        order.rule_version = rule.version_id

        cutoff_str = str(rule.get("cutoff_hhmm", "15:00"))
        c_hour, c_min = (int(x) for x in cutoff_str.split(":"))
        before_cutoff = (sub_time.hour, sub_time.minute) <= (c_hour, c_min)

        if self.is_open_day(inst.calendar, sub_date) and before_cutoff:
            eff_nav_date = sub_date
        else:
            eff_nav_date = self.next_open_day(inst.calendar, sub_date)

        confirm_lag = int(rule.get("confirm_lag_days", 1))
        settle_lag = int(rule.get("redeem_settle_lag_days", 3))
        confirm_date = self.add_open_days(inst.calendar, eff_nav_date, confirm_lag)
        settle_date = (
            confirm_date
            if order.side == OrderSide.SUBSCRIBE
            else self.add_open_days(inst.calendar, eff_nav_date, settle_lag)
        )

        if order.side == OrderSide.SUBSCRIBE:
            amt = q_money(order.requested_amount or ZERO)
            if amt <= ZERO:
                order.status = OrderStatus.REJECTED
                order.reject_reason = "invalid_subscribe_amount"
                return None
            if amt > ledger.cash.withdrawable:
                if amt <= ledger.cash.available:
                    order.status = OrderStatus.DEFERRED if order.defer_on_block else OrderStatus.REJECTED
                    order.reject_reason = "cash_not_withdrawable"
                else:
                    order.status = OrderStatus.REJECTED
                    order.reject_reason = "insufficient_withdrawable_cash"
                return None

            app = FundApplication(
                app_id=self._next_app_id(),
                order_id=order.order_id,
                instrument_id=inst.instrument_id,
                side=OrderSide.SUBSCRIBE,
                submitted_at=sub_time,
                effective_nav_date=eff_nav_date,
                confirm_date=confirm_date,
                settle_date=settle_date,
                requested_amount=amt,
                status=FundAppStatus.SUBMITTED,
                rule_version=rule.version_id,
            )
            ledger.freeze_for_fund_subscribe(
                amount=amt,
                event_key=f"fsub_freeze:{app.app_id}",
                timestamp=sub_time,
                description=f"Freeze for {inst.symbol} subscription",
            )
            self.applications.append(app)
            return app

        if order.side == OrderSide.REDEEM:
            sellable = ledger.sellable_shares(inst.instrument_id, sub_date)
            req_shares = order.requested_shares if order.requested_shares is not None else sellable
            req_shares = q_fund_shares(req_shares)
            if req_shares <= ZERO or req_shares > sellable:
                order.status = OrderStatus.REJECTED
                order.reject_reason = "insufficient_sellable_fund_shares"
                return None
            app = FundApplication(
                app_id=self._next_app_id(),
                order_id=order.order_id,
                instrument_id=inst.instrument_id,
                side=OrderSide.REDEEM,
                submitted_at=sub_time,
                effective_nav_date=eff_nav_date,
                confirm_date=confirm_date,
                settle_date=settle_date,
                requested_shares=req_shares,
                status=FundAppStatus.SUBMITTED,
                rule_version=rule.version_id,
            )
            self.applications.append(app)
            return app

        order.status = OrderStatus.REJECTED
        order.reject_reason = f"unsupported_fund_side:{order.side.value}"
        return None

    def process_day(
        self,
        today: date,
        now_dt: datetime,
        instruments: dict[str, Instrument],
        nav_lookup: Callable[[str, date], FundNavRecord | None],
        order_lookup: dict[str, Order],
        ledger: Ledger,
    ) -> None:
        """Process confirmations (respecting PIT NAV disclosure) and redemption settlements."""
        # 1. Confirmations
        for app in self.applications:
            if app.status != FundAppStatus.SUBMITTED or app.confirm_date > today:
                continue
            inst = instruments[app.instrument_id]
            nav_rec = nav_lookup(app.instrument_id, app.effective_nav_date)
            # PIT check: cannot confirm until effective_nav_date's NAV is publicly available
            if nav_rec is None or nav_rec.available_at > now_dt:
                continue

            rule = self.resolver.resolve(inst, app.effective_nav_date)
            order = order_lookup[app.order_id]

            if app.side == OrderSide.SUBSCRIBE:
                req_amt = app.requested_amount or ZERO
                if not nav_rec.can_subscribe or (
                    nav_rec.subscribe_limit is not None and req_amt > nav_rec.subscribe_limit
                ):
                    app.status = FundAppStatus.REJECTED
                    app.reject_reason = "fund_subscription_blocked_or_limited"
                    order.status = OrderStatus.REJECTED
                    order.reject_reason = app.reject_reason
                    ledger.unfreeze_fund_subscribe(
                        amount=req_amt,
                        event_key=f"fsub_unfreeze:{app.app_id}",
                        timestamp=now_dt,
                        description=f"Unfreeze rejected {inst.symbol} subscription",
                    )
                    continue

                base_rate: Decimal = rule.get("subscribe_fee_rate", ZERO)
                discount: Decimal = rule.get("channel_fee_discount", ONE)
                eff_rate = base_rate * discount
                net_amt = q_money(req_amt / (ONE + eff_rate))
                fee = req_amt - net_amt
                shares = q_fund_shares(net_amt / nav_rec.nav)

                app.priced_nav = nav_rec.nav
                app.gross_amount = req_amt
                app.fee = fee
                app.net_amount = net_amt
                app.confirmed_shares = shares
                app.status = FundAppStatus.SETTLED  # subscription settles upon confirmation
                order.filled_shares = shares
                order.status = OrderStatus.FILLED

                ledger.consume_frozen_for_fund_confirm(
                    amount=req_amt,
                    event_key=f"fsub_confirm:{app.app_id}",
                    timestamp=now_dt,
                    description=f"Confirm {inst.symbol} subscription {shares}@{nav_rec.nav}",
                )
                ledger.add_lot(
                    instrument_id=inst.instrument_id,
                    shares=shares,
                    cost_per_share=nav_rec.nav,
                    acquired_date=today,
                    sellable_date=today,
                    holding_start_date=today,
                    source="fund_subscribe",
                )

            elif app.side == OrderSide.REDEEM:
                if not nav_rec.can_redeem:
                    app.status = FundAppStatus.REJECTED
                    app.reject_reason = "fund_redemption_blocked"
                    order.status = OrderStatus.REJECTED
                    order.reject_reason = app.reject_reason
                    continue

                req_shares = app.requested_shares or ZERO
                consumed = ledger.consume_lots_fifo(inst.instrument_id, req_shares, today)

                short_days = int(rule.get("short_term_redeem_days", 7))
                short_rate: Decimal = rule.get("short_term_redeem_fee_rate", D("0.015"))
                normal_rate: Decimal = rule.get("normal_redeem_fee_rate", D("0.005"))
                free_days = int(rule.get("long_term_free_days", 365))

                gross_total = ZERO
                fee_total = ZERO
                breakdown: list[dict] = []
                for lot, sh, holding_days in consumed:
                    lot_gross = q_money(sh * nav_rec.nav)
                    if holding_days < short_days:
                        rate = short_rate
                    elif holding_days < free_days:
                        rate = normal_rate
                    else:
                        rate = ZERO
                    lot_fee = q_money(lot_gross * rate)
                    gross_total += lot_gross
                    fee_total += lot_fee
                    breakdown.append(
                        {
                            "lot_id": lot.lot_id,
                            "source": lot.source,
                            "holding_start_date": lot.holding_start_date.isoformat(),
                            "holding_days": holding_days,
                            "shares": str(sh),
                            "fee_rate": str(rate),
                            "fee": str(lot_fee),
                        }
                    )

                net_amt = gross_total - fee_total
                app.priced_nav = nav_rec.nav
                app.confirmed_shares = req_shares
                app.gross_amount = gross_total
                app.fee = fee_total
                app.net_amount = net_amt
                app.holding_fee_breakdown = breakdown
                app.status = FundAppStatus.CONFIRMED
                order.filled_shares = req_shares
                order.status = OrderStatus.FILLED

                ledger.add_in_transit_for_fund_redeem(
                    amount=net_amt,
                    event_key=f"fred_confirm:{app.app_id}",
                    timestamp=now_dt,
                    description=f"Confirm {inst.symbol} redeem {req_shares}@{nav_rec.nav} (in-transit)",
                )

        # 2. Redemption settlements
        for app in self.applications:
            if (
                app.side == OrderSide.REDEEM
                and app.status == FundAppStatus.CONFIRMED
                and app.settle_date <= today
            ):
                inst = instruments[app.instrument_id]
                ledger.settle_in_transit_cash(
                    amount=app.net_amount,
                    event_key=f"fred_settle:{app.app_id}",
                    timestamp=now_dt,
                    description=f"Settle {inst.symbol} redemption proceeds",
                )
                app.status = FundAppStatus.SETTLED
