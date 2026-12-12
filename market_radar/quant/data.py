"""Data providers (unadjusted quotes + fund NAV), immutable SnapshotStore, and quality checks (V0.1b)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
from uuid import uuid4
import json
from pathlib import Path
from typing import Any

import httpx

from ..providers import EM_HEADERS, to_eastmoney_secid
from .engine import MarketDataSnapshot
from .models import (
    AssetClass,
    Board,
    CN_TZ,
    CorporateAction,
    CorporateActionType,
    D,
    DailyBar,
    DividendMode,
    FundNavRecord,
    Instrument,
    InstrumentStatus,
    ONE,
    ZERO,
)

# Controlled real-market sample universe for V0.1b (A-share + ETF + Mutual Fund + Delisted/Liquidated)
CONTROLLED_SAMPLE_UNIVERSE: tuple[Instrument, ...] = (
    Instrument("ASHARE:600519", "600519", "cn", AssetClass.A_SHARE, Board.MAIN),
    Instrument("ASHARE:000001", "000001", "cn", AssetClass.A_SHARE, Board.MAIN),
    Instrument("ETF:510300", "510300", "cn", AssetClass.ETF, Board.ETF_STOCK),
    Instrument("ETF:518880", "518880", "cn", AssetClass.ETF, Board.ETF_GOLD),
    Instrument("FUND:110011A", "110011", "fund", AssetClass.MUTUAL_FUND, Board.FUND_DOMESTIC, share_class="A"),
    Instrument("FUND:000216C", "000216", "fund", AssetClass.MUTUAL_FUND, Board.FUND_DOMESTIC, share_class="C"),
)


@dataclass(frozen=True)
class QualityCheckResult:
    passed: bool
    issues: tuple[str, ...]
    degradation_notes: tuple[str, ...]
    instrument_count: int
    bar_count: int
    nav_count: int
    corporate_action_count: int


def validate_snapshot(snapshot: MarketDataSnapshot) -> QualityCheckResult:
    """Run pre-flight data quality checks on an immutable snapshot."""
    issues: list[str] = []
    degradation: list[str] = []

    if not snapshot.instruments:
        issues.append("Snapshot contains no instruments")

    # 1. Check bars
    bars_by_inst: dict[str, list[DailyBar]] = {}
    for (iid, d), bar in snapshot.bars.items():
        if iid not in snapshot.instruments:
            issues.append(f"Orphan bar for unknown instrument {iid} on {d.isoformat()}")
        if bar.trade_date != d:
            issues.append(f"Bar date key mismatch for {iid}: key={d}, bar={bar.trade_date}")
        if bar.open <= ZERO or bar.high <= ZERO or bar.low <= ZERO or bar.close <= ZERO or bar.prev_close <= ZERO:
            issues.append(f"Non-positive OHLC/prev_close for {iid} on {d.isoformat()}")
        if bar.high < bar.low or bar.open > bar.high or bar.open < bar.low or bar.close > bar.high or bar.close < bar.low:
            issues.append(f"OHLC range violation for {iid} on {d.isoformat()}")
        if bar.volume < ZERO:
            issues.append(f"Negative volume for {iid} on {d.isoformat()}")
        if not bar.suspended and bar.prev_close > ZERO:
            jump = abs(bar.close - bar.prev_close) / bar.prev_close
            if jump > D("0.50"):
                # Flag extreme price jump unless there is a split/merge/dividend corporate action on ex_date
                has_ca = any(ca.instrument_id == iid and ca.ex_date == d for ca in snapshot.corporate_actions)
                if not has_ca:
                    issues.append(
                        f"Unexplained >50% price jump for {iid} on {d.isoformat()} ({bar.prev_close} -> {bar.close})"
                    )
        bars_by_inst.setdefault(iid, []).append(bar)

    # 2. Check fund NAVs
    has_proxy_nav_time = False
    for (iid, d), rec in snapshot.fund_navs.items():
        if iid not in snapshot.instruments:
            issues.append(f"Orphan NAV for unknown instrument {iid} on {d.isoformat()}")
        if rec.nav <= ZERO:
            issues.append(f"Non-positive NAV for {iid} on {d.isoformat()}")
        if rec.available_at.date() == d and rec.available_at.hour == 22 and rec.available_at.minute == 0:
            has_proxy_nav_time = True

    if has_proxy_nav_time:
        degradation.append("基金净值披露时刻采用保守代理（T 日 22:00，下一交易日盘前可用）")
    if snapshot.data_nature == "historical":
        degradation.append("未复权日线，仅计入导入的分红，请核对公司行动覆盖范围")
    if snapshot.data_nature == "synthetic":
        degradation.append("当前快照为受控合成/夹具样本，仅用于引擎与账本验证")
    if not any(
        ca.action_type == CorporateActionType.DELIST_LIQUIDATION for ca in snapshot.corporate_actions
    ):
        degradation.append("快照不含退市/清盘事件样本，全市场推演须补充幸存者偏差覆盖")

    return QualityCheckResult(
        passed=len(issues) == 0,
        issues=tuple(issues),
        degradation_notes=tuple(degradation),
        instrument_count=len(snapshot.instruments),
        bar_count=len(snapshot.bars),
        nav_count=len(snapshot.fund_navs),
        corporate_action_count=len(snapshot.corporate_actions),
    )


async def fetch_unadjusted_cn_bars(
    client: httpx.AsyncClient,
    instrument: Instrument,
    days: int = 365,
) -> list[DailyBar]:
    """Fetch unadjusted (``fqt=0``) daily bars for A-shares / ETFs from EastMoney."""
    resp = await client.get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={
            "secid": to_eastmoney_secid(instrument.symbol),
            "fields1": "f1",
            "fields2": "f51,f52,f53,f54,f55,f56",  # date, open, close, high, low, volume(lots)
            "klt": "101",
            "fqt": "0",  # strictly unadjusted for matching!
            "lmt": str(max(1, int(days))),
            "end": "20500101",
        },
        headers=EM_HEADERS,
    )
    resp.raise_for_status()
    klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
    out: list[DailyBar] = []
    prev_close: Decimal | None = None
    now = datetime.now(CN_TZ)
    for row in klines:
        parts = str(row).split(",")
        if len(parts) < 6:
            continue
        d = date.fromisoformat(parts[0])
        if d > now.date() or (d == now.date() and now.hour < 15):
            continue
        o, c, h, l = D(parts[1]), D(parts[2]), D(parts[3]), D(parts[4])
        # EastMoney kline volume is in hands (100 shares)
        vol = D(parts[5]) * D("100") if parts[5] not in ("", "-") else ZERO
        pc = prev_close if prev_close is not None else o
        out.append(
            DailyBar(
                instrument_id=instrument.instrument_id,
                trade_date=d,
                open=o,
                high=h,
                low=l,
                close=c,
                prev_close=pc,
                volume=vol,
                available_at=datetime(d.year, d.month, d.day, 15, 0, tzinfo=CN_TZ),
            )
        )
        prev_close = c
    return out


DEFAULT_REAL_ETF_POOL: tuple[tuple[str, Board], ...] = (
    ("510300", Board.ETF_STOCK),  # 沪深300ETF
    ("510500", Board.ETF_STOCK),  # 中证500ETF
    ("512890", Board.ETF_STOCK),  # 红利低波ETF
    ("518880", Board.ETF_GOLD),   # 黄金ETF (T+0)
    ("511010", Board.ETF_BOND),   # 国债ETF (T+0)
)


async def fetch_and_freeze_real_etf_snapshot(
    client: httpx.AsyncClient,
    store: SnapshotStore,
    *,
    etf_pool: tuple[tuple[str, Board], ...] = DEFAULT_REAL_ETF_POOL,
    days: int = 1300,
    snapshot_id: str | None = None,
    bars_fetcher=fetch_unadjusted_cn_bars,
    dividends: list[dict] | None = None,
) -> dict[str, Any]:
    """Fetch real unadjusted (fqt=0) daily bars for a controlled ETF pool and freeze as an immutable snapshot."""
    instruments: dict[str, Instrument] = {}
    bars: dict[tuple[str, date], DailyBar] = {}
    fetched_symbols: list[str] = []
    errors: list[str] = []

    for sym, board in etf_pool:
        iid = f"ETF:{sym}"
        inst = Instrument(iid, sym, "cn", AssetClass.ETF, board)
        try:
            series = await bars_fetcher(client, inst, days=days)
        except Exception as exc:
            errors.append(f"{sym}: {exc}")
            continue
        if not series:
            errors.append(f"{sym}: empty bars")
            continue
        instruments[iid] = inst
        fetched_symbols.append(sym)
        for b in series:
            bars[(iid, b.trade_date)] = b

    if not instruments:
        raise ValueError(f"未能获取任何真实 ETF 行情：{'; '.join(errors)}")

    actions = {}
    for row in dividends or []:
        iid = "ETF:" + str(row["symbol"]).strip()
        day = date.fromisoformat(row["ex_date"])
        cash = D(row["cash_per_share"])
        if (iid, day) not in bars or not cash.is_finite() or cash <= ZERO or (iid, day) in actions:
            raise ValueError(f"分红重复、金额无效或缺少除息日行情 {iid} {day}")
        actions[iid, day] = CorporateAction(f"{iid}_{day}", iid, day, CorporateActionType.CASH_DIVIDEND,
                                            cash_per_share=cash)
    sid = snapshot_id or f"real_etf_unadj_{date.today().isoformat()}_{uuid4().hex[:12]}"
    snap = MarketDataSnapshot(
        snapshot_id=sid,
        instruments=instruments,
        bars=bars,
        corporate_actions=tuple(actions.values()),
        data_nature="historical",
    )
    meta = store.save(snap)
    meta["fetched_symbols"] = fetched_symbols
    meta["errors"] = errors
    return meta


# --- Snapshot serialization & immutable storage ---


def snapshot_to_dict(snapshot: MarketDataSnapshot) -> dict[str, Any]:
    return {
        "snapshot_id": snapshot.snapshot_id,
        "data_nature": snapshot.data_nature,
        "instruments": [
            {
                "instrument_id": i.instrument_id,
                "symbol": i.symbol,
                "market": i.market,
                "asset_class": i.asset_class.value,
                "board": i.board.value,
                "share_class": i.share_class,
                "status": i.status.value,
                "status_history": [[d.isoformat(), st.value] for d, st in i.status_history],
                "calendar": i.calendar,
                "dividend_mode": i.dividend_mode.value,
            }
            for i in sorted(snapshot.instruments.values(), key=lambda x: x.instrument_id)
        ],
        "bars": [
            {
                "instrument_id": b.instrument_id,
                "trade_date": b.trade_date.isoformat(),
                "open": str(b.open),
                "high": str(b.high),
                "low": str(b.low),
                "close": str(b.close),
                "prev_close": str(b.prev_close),
                "volume": str(b.volume),
                "vwap": str(b.vwap) if b.vwap is not None else None,
                "suspended": b.suspended,
                "available_at": b.available_at.isoformat() if b.available_at else None,
            }
            for _, b in sorted(snapshot.bars.items(), key=lambda x: (x[0][0], x[0][1]))
        ],
        "fund_navs": [
            {
                "instrument_id": n.instrument_id,
                "nav_date": n.nav_date.isoformat(),
                "nav": str(n.nav),
                "acc_nav": str(n.acc_nav) if n.acc_nav is not None else None,
                "available_at": n.available_at.isoformat(),
                "can_subscribe": n.can_subscribe,
                "can_redeem": n.can_redeem,
                "subscribe_limit": str(n.subscribe_limit) if n.subscribe_limit is not None else None,
            }
            for _, n in sorted(snapshot.fund_navs.items(), key=lambda x: (x[0][0], x[0][1]))
        ],
        "corporate_actions": [
            {
                "action_id": c.action_id,
                "instrument_id": c.instrument_id,
                "ex_date": c.ex_date.isoformat(),
                "action_type": c.action_type.value,
                "cash_per_share": str(c.cash_per_share),
                "stock_ratio": str(c.stock_ratio),
                "split_ratio": str(c.split_ratio),
                "rights_ratio": str(c.rights_ratio),
                "rights_price": str(c.rights_price),
                "dividend_mode": c.dividend_mode.value if c.dividend_mode else None,
                "reinvest_nav": str(c.reinvest_nav) if c.reinvest_nav is not None else None,
                "reinvest_confirm_date": c.reinvest_confirm_date.isoformat() if c.reinvest_confirm_date else None,
                "liquidation_price": str(c.liquidation_price) if c.liquidation_price is not None else None,
            }
            for c in sorted(snapshot.corporate_actions, key=lambda x: (x.ex_date, x.action_id))
        ],
    }


def snapshot_from_dict(data: dict[str, Any]) -> MarketDataSnapshot:
    instruments: dict[str, Instrument] = {}
    for raw in data.get("instruments", []):
        inst = Instrument(
            instrument_id=raw["instrument_id"],
            symbol=raw["symbol"],
            market=raw["market"],
            asset_class=AssetClass(raw["asset_class"]),
            board=Board(raw["board"]),
            share_class=raw.get("share_class", ""),
            status=InstrumentStatus(raw.get("status", "normal")),
            status_history=tuple(
                (date.fromisoformat(d), InstrumentStatus(st)) for d, st in raw.get("status_history", [])
            ),
            calendar=raw.get("calendar", "cn"),
            dividend_mode=DividendMode(raw.get("dividend_mode", "cash")),
        )
        instruments[inst.instrument_id] = inst

    bars: dict[tuple[str, date], DailyBar] = {}
    for raw in data.get("bars", []):
        d = date.fromisoformat(raw["trade_date"])
        bars[(raw["instrument_id"], d)] = DailyBar(
            instrument_id=raw["instrument_id"],
            trade_date=d,
            open=D(raw["open"]),
            high=D(raw["high"]),
            low=D(raw["low"]),
            close=D(raw["close"]),
            prev_close=D(raw["prev_close"]),
            volume=D(raw["volume"]),
            vwap=D(raw["vwap"]) if raw.get("vwap") is not None else None,
            suspended=bool(raw.get("suspended", False)),
            available_at=datetime.fromisoformat(raw["available_at"]) if raw.get("available_at") else None,
        )

    fund_navs: dict[tuple[str, date], FundNavRecord] = {}
    for raw in data.get("fund_navs", []):
        d = date.fromisoformat(raw["nav_date"])
        fund_navs[(raw["instrument_id"], d)] = FundNavRecord(
            instrument_id=raw["instrument_id"],
            nav_date=d,
            nav=D(raw["nav"]),
            acc_nav=D(raw["acc_nav"]) if raw.get("acc_nav") is not None else None,
            available_at=datetime.fromisoformat(raw["available_at"]),
            can_subscribe=bool(raw.get("can_subscribe", True)),
            can_redeem=bool(raw.get("can_redeem", True)),
            subscribe_limit=D(raw["subscribe_limit"]) if raw.get("subscribe_limit") is not None else None,
        )

    actions: list[CorporateAction] = []
    for raw in data.get("corporate_actions", []):
        actions.append(
            CorporateAction(
                action_id=raw["action_id"],
                instrument_id=raw["instrument_id"],
                ex_date=date.fromisoformat(raw["ex_date"]),
                action_type=CorporateActionType(raw["action_type"]),
                cash_per_share=D(raw.get("cash_per_share", "0")),
                stock_ratio=D(raw.get("stock_ratio", "0")),
                split_ratio=D(raw.get("split_ratio", "1")),
                rights_ratio=D(raw.get("rights_ratio", "0")),
                rights_price=D(raw.get("rights_price", "0")),
                dividend_mode=DividendMode(raw["dividend_mode"]) if raw.get("dividend_mode") else None,
                reinvest_nav=D(raw["reinvest_nav"]) if raw.get("reinvest_nav") is not None else None,
                reinvest_confirm_date=(
                    date.fromisoformat(raw["reinvest_confirm_date"])
                    if raw.get("reinvest_confirm_date")
                    else None
                ),
                liquidation_price=D(raw["liquidation_price"]) if raw.get("liquidation_price") is not None else None,
            )
        )

    return MarketDataSnapshot(
        snapshot_id=data["snapshot_id"],
        instruments=instruments,
        bars=bars,
        fund_navs=fund_navs,
        corporate_actions=tuple(actions),
        data_nature=data.get("data_nature", "synthetic"),
    )


class SnapshotStore:
    """Immutable on-disk snapshot repository with SHA-256 integrity verification."""

    def __init__(self, root_dir: Path):
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, snapshot_id: str) -> Path:
        safe = snapshot_id.replace("/", "_").replace("..", "_")
        return self.root_dir / f"{safe}.json"

    def save(self, snapshot: MarketDataSnapshot, *, overwrite: bool = False) -> dict[str, Any]:
        path = self._path(snapshot.snapshot_id)
        if path.exists() and not overwrite:
            raise FileExistsError(f"Immutable snapshot already exists: {snapshot.snapshot_id}")
        qc = validate_snapshot(snapshot)
        if not qc.passed:
            raise ValueError(f"Snapshot failed quality check: {qc.issues}")
        body = snapshot_to_dict(snapshot)
        canonical = json.dumps(body, sort_keys=True, ensure_ascii=False)
        checksum = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        envelope = {
            "checksum": checksum,
            "quality": {
                "passed": qc.passed,
                "degradation_notes": list(qc.degradation_notes),
                "instrument_count": qc.instrument_count,
                "bar_count": qc.bar_count,
                "nav_count": qc.nav_count,
                "corporate_action_count": qc.corporate_action_count,
            },
            "snapshot": body,
        }
        tmp = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        return {"snapshot_id": snapshot.snapshot_id, "checksum": checksum, "path": str(path), "quality": envelope["quality"]}

    def load(self, snapshot_id: str) -> tuple[MarketDataSnapshot, dict[str, Any]]:
        path = self._path(snapshot_id)
        if not path.exists():
            raise FileNotFoundError(f"Snapshot not found: {snapshot_id}")
        envelope = json.loads(path.read_text(encoding="utf-8"))
        body = envelope["snapshot"]
        canonical = json.dumps(body, sort_keys=True, ensure_ascii=False)
        actual_checksum = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if actual_checksum != envelope["checksum"]:
            raise ValueError(
                f"Snapshot checksum mismatch for {snapshot_id}: expected {envelope['checksum']}, got {actual_checksum}"
            )
        return snapshot_from_dict(body), {**envelope["quality"], "checksum": actual_checksum}

    def list_snapshots(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.root_dir.glob("*.json")):
            try:
                env = json.loads(p.read_text(encoding="utf-8"))
                snap = env["snapshot"]
                out.append(
                    {
                        "snapshot_id": snap["snapshot_id"],
                        "data_nature": snap.get("data_nature", "synthetic"),
                        "checksum": env["checksum"],
                        "first_bar": min((b["trade_date"] for b in snap.get("bars", [])), default=None),
                        "last_bar": max((b["trade_date"] for b in snap.get("bars", [])), default=None),
                        "quality": env.get("quality", {}),
                        "instruments": [
                            {
                                "instrument_id": i["instrument_id"],
                                "symbol": i["symbol"],
                                "asset_class": i["asset_class"],
                                "board": i["board"],
                                "share_class": i.get("share_class", ""),
                            }
                            for i in snap.get("instruments", [])
                        ],
                    }
                )
            except Exception:
                continue
        return out


def build_controlled_sample_snapshot(snapshot_id: str = "v01b_controlled_sample_2026q2") -> MarketDataSnapshot:
    """Build a deterministic controlled 3-asset sample snapshot (incl. ETF split & delisted stock).

    Covers 2026-04-01 through 2026-06-30 across:
    - ``ASHARE:000001`` (Main board A-share, normal + 1 suspended day on 2026-05-06)
    - ``ASHARE:600DEL`` (Delisted A-share liquidated on 2026-05-20 at 2.00 RMB)
    - ``ETF:510300`` (Stock ETF with 1-to-2 split on 2026-05-15)
    - ``FUND:110011A`` (Domestic A-class mutual fund with conservative 22:00 NAV proxy)
    """
    a_norm = Instrument("ASHARE:000001", "000001", "cn", AssetClass.A_SHARE, Board.MAIN)
    a_del = Instrument("ASHARE:600DEL", "600DEL", "cn", AssetClass.A_SHARE, Board.MAIN)
    etf = Instrument("ETF:510300", "510300", "cn", AssetClass.ETF, Board.ETF_STOCK)
    fund = Instrument("FUND:110011A", "110011", "fund", AssetClass.MUTUAL_FUND, Board.FUND_DOMESTIC, share_class="A")

    instruments = {
        a_norm.instrument_id: a_norm,
        a_del.instrument_id: a_del,
        etf.instrument_id: etf,
        fund.instrument_id: fund,
    }

    bars: dict[tuple[str, date], DailyBar] = {}
    fund_navs: dict[tuple[str, date], FundNavRecord] = {}

    cur = date(2026, 4, 1)
    end = date(2026, 6, 30)
    idx = 0
    prev_a = D("10.00")
    prev_del = D("3.00")
    prev_etf = D("4.000")

    while cur <= end:
        if cur.weekday() < 5:
            # A-share normal: gentle trend 10.00 -> ~11.20; suspended on 2026-05-06
            if cur == date(2026, 5, 6):
                bars[(a_norm.instrument_id, cur)] = DailyBar(
                    a_norm.instrument_id, cur, prev_a, prev_a, prev_a, prev_a, prev_a, ZERO, suspended=True
                )
            else:
                px_a = (D("10.00") + D(idx) * D("0.02")).quantize(D("0.01"))
                bars[(a_norm.instrument_id, cur)] = DailyBar(
                    a_norm.instrument_id,
                    cur,
                    px_a,
                    px_a + D("0.05"),
                    px_a - D("0.05"),
                    px_a,
                    prev_a,
                    D("500000"),
                    available_at=datetime(cur.year, cur.month, cur.day, 15, 0, tzinfo=CN_TZ),
                )
                prev_a = px_a

            # Delisted stock: trades until 2026-05-19, liquidated on 2026-05-20 at 2.00
            if cur < date(2026, 5, 20):
                px_del = max(D("2.00"), (D("3.00") - D(idx) * D("0.02")).quantize(D("0.01")))
                bars[(a_del.instrument_id, cur)] = DailyBar(
                    a_del.instrument_id,
                    cur,
                    px_del,
                    px_del + D("0.02"),
                    px_del - D("0.02"),
                    px_del,
                    prev_del,
                    D("200000"),
                    available_at=datetime(cur.year, cur.month, cur.day, 15, 0, tzinfo=CN_TZ),
                )
                prev_del = px_del

            # ETF: 4.000 -> rises gently; 1-to-2 split on 2026-05-15
            raw_etf = (D("4.000") + D(idx) * D("0.010")).quantize(D("0.001"))
            if cur >= date(2026, 5, 15):
                px_etf = (raw_etf / D("2")).quantize(D("0.001"))
                pc_etf = (prev_etf / D("2")).quantize(D("0.001")) if cur == date(2026, 5, 15) else prev_etf
            else:
                px_etf = raw_etf
                pc_etf = prev_etf
            bars[(etf.instrument_id, cur)] = DailyBar(
                etf.instrument_id,
                cur,
                px_etf,
                px_etf + D("0.010"),
                px_etf - D("0.010"),
                px_etf,
                pc_etf,
                D("1000000"),
                available_at=datetime(cur.year, cur.month, cur.day, 15, 0, tzinfo=CN_TZ),
            )
            prev_etf = px_etf

            # Mutual fund NAV: 1.0000 -> ~1.1200, conservative 22:00 available_at proxy
            nav_val = (D("1.0000") + D(idx) * D("0.0020")).quantize(D("0.0001"))
            fund_navs[(fund.instrument_id, cur)] = FundNavRecord(
                instrument_id=fund.instrument_id,
                nav_date=cur,
                nav=nav_val,
                available_at=datetime(cur.year, cur.month, cur.day, 22, 0, tzinfo=CN_TZ),
            )
            idx += 1
        cur += timedelta(days=1)

    actions = (
        CorporateAction(
            action_id="ca_etf_split_20260515",
            instrument_id=etf.instrument_id,
            ex_date=date(2026, 5, 15),
            action_type=CorporateActionType.ETF_SPLIT,
            split_ratio=D("2"),
        ),
        CorporateAction(
            action_id="ca_delist_20260520",
            instrument_id=a_del.instrument_id,
            ex_date=date(2026, 5, 20),
            action_type=CorporateActionType.DELIST_LIQUIDATION,
            liquidation_price=D("2.00"),
        ),
    )

    return MarketDataSnapshot(
        snapshot_id=snapshot_id,
        instruments=instruments,
        bars=bars,
        fund_navs=fund_navs,
        corporate_actions=actions,
        data_nature="synthetic",
    )
