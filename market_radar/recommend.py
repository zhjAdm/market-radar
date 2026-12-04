"""Rule-based multi-factor scoring for watchlist advice and market discovery."""

from __future__ import annotations

DISCOVERY_CATEGORIES = {
    "broad": "宽基指数",
    "dividend": "红利价值",
    "sector": "行业主题",
    "global": "跨境港美",
    "hedge": "避险商品",
}

DISCOVERY_UNIVERSE: list[dict] = [
    # 宽基指数
    {"symbol": "510300", "market": "cn", "name": "沪深300ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "510500", "market": "cn", "name": "中证500ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "159915", "market": "cn", "name": "创业板ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "588000", "market": "cn", "name": "科创50ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    # 红利价值
    {"symbol": "512890", "market": "cn", "name": "红利低波ETF", "category": "dividend", "val_low_pct": 25, "val_high_pct": 85},
    {"symbol": "510880", "market": "cn", "name": "红利ETF", "category": "dividend", "val_low_pct": 25, "val_high_pct": 85},
    {"symbol": "561580", "market": "cn", "name": "央企红利ETF", "category": "dividend", "val_low_pct": 25, "val_high_pct": 85},
    # 行业主题
    {"symbol": "512480", "market": "cn", "name": "半导体ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "512010", "market": "cn", "name": "医药ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "159928", "market": "cn", "name": "消费ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "512880", "market": "cn", "name": "证券ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "512800", "market": "cn", "name": "银行ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "512660", "market": "cn", "name": "军工ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "516160", "market": "cn", "name": "新能源ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 80},
    # 跨境港美
    {"symbol": "513100", "market": "cn", "name": "纳指ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "513500", "market": "cn", "name": "标普500ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "513330", "market": "cn", "name": "恒生互联网ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "3033.HK", "market": "hk", "name": "恒生科技ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "QQQ", "market": "us", "name": "纳斯达克100 (QQQ)", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "SPY", "market": "us", "name": "标普500 (SPY)", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    # 避险商品
    {"symbol": "518880", "market": "cn", "name": "黄金ETF", "category": "hedge", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "511090", "market": "cn", "name": "30年国债ETF", "category": "hedge", "val_low_pct": 20, "val_high_pct": 85},
]


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def score_item(
    percentile: float | None,
    snap: dict | None,
    change_pct: float | None = None,
) -> dict:
    """Compute a transparent 0-100 opportunity score and plain-language verdict.

    Higher score = more attractive accumulate/buy setup (low price percentile, oversold,
    turning momentum). Lower score = overheated / high-risk setup.
    """
    snap = snap or {}
    if percentile is None and not snap:
        return {
            "score": None,
            "level": "待刷新",
            "action": "pending",
            "tone": "neutral",
            "reasons": [],
            "summary": "刷新行情后自动生成综合评估",
            "dimensions": {},
        }

    reasons: list[str] = []

    # 1. Long-term price percentile (-25 .. +25)
    long_score = 0.0
    long_zone = "mid"
    if percentile is not None:
        if percentile <= 10:
            long_score = 25.0
            long_zone = "low"
            reasons.append(f"近5年极低位({percentile:.1f}%)")
        elif percentile <= 20:
            long_score = 20.0
            long_zone = "low"
            reasons.append(f"近5年低位({percentile:.1f}%)")
        elif percentile <= 35:
            long_score = 10.0
            long_zone = "low_mid"
            reasons.append(f"近5年偏低({percentile:.1f}%)")
        elif percentile >= 90:
            long_score = -25.0
            long_zone = "high"
            reasons.append(f"近5年极高位({percentile:.1f}%)")
        elif percentile >= 80:
            long_score = -20.0
            long_zone = "high"
            reasons.append(f"近5年高位({percentile:.1f}%)")
        elif percentile >= 65:
            long_score = -10.0
            long_zone = "high_mid"
            reasons.append(f"近5年偏高({percentile:.1f}%)")

    # 2. Short-term mean-reversion (-18 .. +18)
    short_score = 0.0
    rsi = snap.get("rsi14")
    boll = snap.get("boll_pct_b")
    kdj_j = snap.get("kdj_j")

    if rsi is not None:
        if rsi <= 25:
            short_score += 8.0
            reasons.append(f"RSI深度超卖({rsi:.1f})")
        elif rsi <= 35:
            short_score += 5.0
            reasons.append(f"RSI偏冷({rsi:.1f})")
        elif rsi >= 75:
            short_score -= 8.0
            reasons.append(f"RSI深度超买({rsi:.1f})")
        elif rsi >= 65:
            short_score -= 5.0
            reasons.append(f"RSI偏热({rsi:.1f})")

    if boll is not None:
        if boll <= 0:
            short_score += 7.0
            reasons.append(f"布林破下轨({boll:.1f}%)")
        elif boll <= 20:
            short_score += 4.0
            reasons.append(f"布林近下轨({boll:.1f}%)")
        elif boll >= 100:
            short_score -= 7.0
            reasons.append(f"布林破上轨({boll:.1f}%)")
        elif boll >= 80:
            short_score -= 4.0
            reasons.append(f"布林近上轨({boll:.1f}%)")

    if kdj_j is not None:
        if kdj_j < 0:
            short_score += 5.0
            reasons.append(f"KDJ超卖(J={kdj_j:.1f})")
        elif kdj_j <= 20:
            short_score += 3.0
        elif kdj_j > 100:
            short_score -= 5.0
            reasons.append(f"KDJ超买(J={kdj_j:.1f})")
        elif kdj_j >= 80:
            short_score -= 3.0

    short_score = _clamp(short_score, -18.0, 18.0)

    # 3. Trend & momentum (-10 .. +10)
    trend_score = 0.0
    macd_state = snap.get("macd_state")
    trend = snap.get("trend")
    adx = snap.get("adx14")

    if macd_state == "金叉区·零轴下":
        trend_score += 5.0
        reasons.append("MACD水下金叉")
    elif macd_state == "金叉区·零轴上":
        trend_score += 4.0
        reasons.append("MACD强势金叉")
    elif macd_state == "死叉区·零轴上":
        trend_score -= 3.0
    elif macd_state == "死叉区·零轴下":
        trend_score -= 5.0
        reasons.append("MACD弱势偏空")

    if trend == "多头":
        trend_score += 3.0
        if adx is not None and adx >= 25:
            trend_score += 2.0
    elif trend == "空头":
        trend_score -= 3.0
        if adx is not None and adx >= 25:
            trend_score -= 2.0

    trend_score = _clamp(trend_score, -10.0, 10.0)

    # 4. Drawdown & daily move supplement (-5 .. +7)
    dd_score = 0.0
    dd = snap.get("drawdown_52w")
    if dd is not None:
        if dd <= -20:
            dd_score += 5.0
            reasons.append(f"距52周高回撤{dd:.1f}%")
        elif dd <= -10:
            dd_score += 3.0
        elif dd >= -1.5:
            dd_score -= 2.0

    if change_pct is not None:
        if change_pct <= -2.5:
            dd_score += 2.0
        elif change_pct >= 3.0:
            dd_score -= 2.0

    dd_score = _clamp(dd_score, -5.0, 7.0)

    score = int(round(_clamp(50.0 + long_score + short_score + trend_score + dd_score, 0.0, 100.0)))

    if score >= 75:
        level, action, tone = "重点关注", "buy_strong", "good"
    elif score >= 62:
        level, action, tone = "偏低关注", "buy", "good"
    elif score >= 39:
        level, action, tone = "中性观望", "hold", "neutral"
    elif score >= 26:
        level, action, tone = "偏高谨慎", "caution", "warn"
    else:
        level, action, tone = "高位警惕", "sell_warn", "bad"

    summary = _build_summary(long_zone, short_score, trend_score, score)

    return {
        "score": score,
        "level": level,
        "action": action,
        "tone": tone,
        "reasons": reasons[:4],
        "summary": summary,
        "dimensions": {
            "long_term": round(long_score, 1),
            "short_term": round(short_score, 1),
            "trend": round(trend_score, 1),
            "drawdown": round(dd_score, 1),
        },
    }


def _build_summary(long_zone: str, short_score: float, trend_score: float, score: int) -> str:
    if long_zone == "low":
        if short_score >= 6:
            return "长期低位叠加短线超卖，性价比较高，可分批观察"
        if trend_score >= 4:
            return "长期处于低位且动能转强，具备左侧/右侧关注价值"
        return "长期价格分位较低，安全边际相对较好，适合定投观察"
    if long_zone == "high":
        if short_score <= -6:
            return "长期高位且短线偏热，追高风险较大，注意分批止盈"
        if short_score >= 6:
            return "长期高位但短线明显回调，宜控制仓位等待更佳位置"
        return "长期处于近5年高位区间，注意仓位管理与回撤风险"
    if score >= 65:
        return "短线回调充分或动能向好，可结合趋势择机关注"
    if score <= 35:
        return "短线偏热或趋势偏弱，建议谨慎追高、以观察为主"
    return "长期与短线指标整体中性，建议继续观察或按计划执行"


def format_recommendations_push(items: list[dict], top_n: int = 5) -> tuple[str, str]:
    """Format top-ranked discovery opportunities for Bark push notification."""
    scored = [x for x in items if (x.get("recommendation") or {}).get("score") is not None]
    scored.sort(key=lambda x: x["recommendation"]["score"], reverse=True)
    top = scored[:top_n]
    title = f"🎯 今日机会雷达 Top {len(top)}"
    if not top:
        return title, "暂无可评分标的，请先执行一次全市场机会扫描。"
    blocks: list[str] = []
    for idx, it in enumerate(top, 1):
        rec = it["recommendation"]
        pct = it.get("change_pct")
        chg = f"{pct:+.2f}%" if pct is not None else "—"
        p5 = f"5年分位 {it['percentile']:.1f}%" if it.get("percentile") is not None else ""
        reasons = "、".join((rec.get("reasons") or [])[:3])

        row1 = f"{idx}. {it['name']}({it['symbol']}) · {rec['score']}分 [{rec['level']}]"
        row2_parts = [f"现价 {it.get('price', '—')} ({chg})"]
        if p5:
            row2_parts.append(p5)
        card = [row1, " · ".join(row2_parts)]
        if reasons:
            card.append(f"理由：{reasons}")
        blocks.append("\n".join(card))
    blocks.append("注：基于价格分位与技术指标量化打分，仅供参考")
    return title, "\n\n".join(blocks)
