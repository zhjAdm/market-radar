"""Core domain models for the domestic quantitative research engine (V0.1a).

All monetary amounts, prices, and share quantities use ``Decimal`` to avoid
floating-point drift in ledger accounting and deterministic replay.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN
from enum import Enum
from typing import Any

CN_TZ = timezone(timedelta(hours=8))

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
MILLI = Decimal("0.001")
SHARE_Q_FUND = Decimal("0.01")


def D(value: Decimal | int | float | str) -> Decimal:
    """Convert numeric inputs safely into ``Decimal``."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def q_money(value: Decimal) -> Decimal:
    """Quantize RMB monetary amount to 2 decimal places (fen)."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def q_price(value: Decimal, tick: Decimal = CENT) -> Decimal:
    """Quantize price to the instrument's minimum price tick."""
    return value.quantize(tick, rounding=ROUND_HALF_UP)


def q_fund_shares(value: Decimal) -> Decimal:
    """Quantize mutual fund shares to 2 decimal places (truncate down per CN practice)."""
    return value.quantize(SHARE_Q_FUND, rounding=ROUND_DOWN)


class AssetClass(str, Enum):
    A_SHARE = "a_share"
    ETF = "etf"
    MUTUAL_FUND = "mutual_fund"


class Board(str, Enum):
    MAIN = "main"
    CHINEXT = "chinext"
    STAR = "star"
    BSE = "bse"
    ETF_STOCK = "etf_stock"
    ETF_BOND = "etf_bond"
    ETF_GOLD = "etf_gold"
    ETF_QDII = "etf_qdii"
    ETF_MONEY = "etf_money"
    FUND_DOMESTIC = "fund_domestic"
    FUND_QDII = "fund_qdii"


class InstrumentStatus(str, Enum):
    NORMAL = "normal"
    ST = "st"
    DELISTING = "delisting"
    SUSPENDED = "suspended"


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"
    SUBSCRIBE = "subscribe"
    REDEEM = "redeem"


class OrderStatus(str, Enum):
    PENDING = "pending"
    PARTIAL = "partial"
    FILLED = "filled"
    REJECTED = "rejected"
    DEFERRED = "deferred"
    CANCELLED = "cancelled"


class FundAppStatus(str, Enum):
    SUBMITTED = "submitted"
    PRICED = "priced"
    CONFIRMED = "confirmed"
    SETTLED = "settled"
    REJECTED = "rejected"


class CorporateActionType(str, Enum):
    CASH_DIVIDEND = "cash_dividend"
    STOCK_DIVIDEND = "stock_dividend"
    RIGHTS_ISSUE = "rights_issue"
    ETF_SPLIT = "etf_split"
    ETF_MERGE = "etf_merge"
    DELIST_LIQUIDATION = "delist_liquidation"


class FillPriceMode(str, Enum):
    NEXT_OPEN = "next_open"
    NEXT_VWAP = "next_vwap"
    NEXT_CLOSE = "next_close"


class ValuationBasis(str, Enum):
    AS_OF_DECISION = "as_of_decision"
    SETTLED_ACTUAL = "settled_actual"


class DividendMode(str, Enum):
    CASH = "cash"
    REINVEST = "reinvest"


@dataclass(frozen=True)
class Instrument:
    instrument_id: str
    symbol: str
    market: str
    asset_class: AssetClass
    board: Board
    share_class: str = ""
    status: InstrumentStatus = InstrumentStatus.NORMAL
    status_history: tuple[tuple[date, InstrumentStatus], ...] = ()
    calendar: str = "cn"
    dividend_mode: DividendMode = DividendMode.CASH

    def status_on(self, as_of: date) -> InstrumentStatus:
        """Return effective instrument status on ``as_of`` using point-in-time history."""
        if not self.status_history:
            return self.status
        current = self.status
        for eff_date, st in sorted(self.status_history, key=lambda x: x[0]):
            if eff_date <= as_of:
                current = st
            else:
                break
        return current


@dataclass(frozen=True)
class DailyBar:
    instrument_id: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    prev_close: Decimal
    volume: Decimal
    vwap: Decimal | None = None
    suspended: bool = False
    available_at: datetime | None = None


@dataclass(frozen=True)
class FundNavRecord:
    instrument_id: str
    nav_date: date
    nav: Decimal
    available_at: datetime
    acc_nav: Decimal | None = None
    can_subscribe: bool = True
    can_redeem: bool = True
    subscribe_limit: Decimal | None = None


@dataclass(frozen=True)
class CorporateAction:
    action_id: str
    instrument_id: str
    ex_date: date
    action_type: CorporateActionType
    cash_per_share: Decimal = ZERO
    stock_ratio: Decimal = ZERO  # e.g. 10送5 => Decimal("0.5")
    split_ratio: Decimal = ONE  # e.g. 1拆2 => Decimal("2"), 2合1 => Decimal("0.5")
    rights_ratio: Decimal = ZERO
    rights_price: Decimal = ZERO
    dividend_mode: DividendMode | None = None
    reinvest_nav: Decimal | None = None
    reinvest_confirm_date: date | None = None
    liquidation_price: Decimal | None = None


@dataclass(frozen=True)
class ExternalCashFlow:
    flow_id: str
    flow_date: date
    amount: Decimal  # positive for deposit, negative for withdrawal
    description: str = ""


@dataclass(frozen=True)
class Signal:
    signal_id: str
    instrument_id: str
    side: OrderSide
    signal_time: datetime
    target_amount: Decimal | None = None
    target_shares: Decimal | None = None
    reason: str = ""
    defer_on_block: bool = False


@dataclass
class Order:
    order_id: str
    signal_id: str
    instrument_id: str
    side: OrderSide
    created_at: datetime
    scheduled_date: date
    requested_shares: Decimal | None = None
    requested_amount: Decimal | None = None
    filled_shares: Decimal = ZERO
    status: OrderStatus = OrderStatus.PENDING
    reject_reason: str = ""
    rule_version: str = ""
    defer_on_block: bool = False


@dataclass(frozen=True)
class Fill:
    fill_id: str
    order_id: str
    instrument_id: str
    side: OrderSide
    trade_date: date
    price: Decimal
    shares: Decimal
    gross_amount: Decimal
    commission: Decimal
    stamp_duty: Decimal
    transfer_fee: Decimal
    dividend_tax: Decimal
    total_fee: Decimal
    net_cash_delta: Decimal
    rule_version: str


@dataclass
class FundApplication:
    app_id: str
    order_id: str
    instrument_id: str
    side: OrderSide
    submitted_at: datetime
    effective_nav_date: date
    confirm_date: date
    settle_date: date
    requested_amount: Decimal | None = None
    requested_shares: Decimal | None = None
    priced_nav: Decimal | None = None
    confirmed_shares: Decimal = ZERO
    gross_amount: Decimal = ZERO
    fee: Decimal = ZERO
    net_amount: Decimal = ZERO
    status: FundAppStatus = FundAppStatus.SUBMITTED
    reject_reason: str = ""
    rule_version: str = ""
    holding_fee_breakdown: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class PositionLot:
    lot_id: str
    instrument_id: str
    shares: Decimal
    cost_per_share: Decimal
    acquired_date: date
    sellable_date: date
    holding_start_date: date
    source: str = "trade"


@dataclass(frozen=True)
class CashState:
    """Four-state RMB cash model.

    Note: ``withdrawable`` is a subset of ``available`` (proceeds from selling
    A-shares/ETFs are immediately ``available`` for on-exchange purchases but
    only become ``withdrawable`` on T+1 for off-exchange fund subscriptions).
    Therefore ``total == available + frozen + in_transit`` and
    ``0 <= withdrawable <= available``.
    """

    available: Decimal
    withdrawable: Decimal
    frozen: Decimal = ZERO
    in_transit: Decimal = ZERO

    @property
    def total(self) -> Decimal:
        return self.available + self.frozen + self.in_transit

    def validate(self) -> None:
        if self.available < ZERO:
            raise AssertionError(f"Negative available cash: {self.available}")
        if self.withdrawable < ZERO:
            raise AssertionError(f"Negative withdrawable cash: {self.withdrawable}")
        if self.withdrawable > self.available:
            raise AssertionError(
                f"Withdrawable cash ({self.withdrawable}) exceeds available ({self.available})"
            )
        if self.frozen < ZERO:
            raise AssertionError(f"Negative frozen cash: {self.frozen}")
        if self.in_transit < ZERO:
            raise AssertionError(f"Negative in_transit cash: {self.in_transit}")


@dataclass(frozen=True)
class CashLedgerEntry:
    entry_id: str
    timestamp: datetime
    event_key: str
    description: str
    available_delta: Decimal
    withdrawable_delta: Decimal
    frozen_delta: Decimal
    in_transit_delta: Decimal
    balance_after: CashState


@dataclass(frozen=True)
class PortfolioNav:
    nav_date: date
    valuation_basis: ValuationBasis
    market_value: Decimal
    cash_total: Decimal
    total_equity: Decimal
    unit_nav: Decimal
    shares_outstanding: Decimal
    missing_valuations: tuple[str, ...] = ()
