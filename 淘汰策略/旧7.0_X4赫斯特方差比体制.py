# -*- coding: utf-8 -*-
"""X4_体制自适应_Hurst方差比（API v3）：Lo-MacKinlay 方差比 + Kaufman 效率比识别行情体制。

核心量化思路：
1. 路径体制识别（Regime Detection）：在 180 秒预言机序列上重采样计算 1 秒增量与 5 秒增量，
   构造 Lo-MacKinlay 方差比 VR = Var(d5) / (5 * Var(d1)) 与 Kaufman 效率比 ER = |P_now - P_120| / sum(|d1|)。
2. 体制 A — 持续趋势（VR >= 1.25 且 ER >= 0.35）：
   表明路径存在显著正自相关与趋势效率；此时顺势介入中赔率区（ask ∈ [0.50, 0.80]），
   要求 60 秒斜率与 15 秒冲量共振、现货不逆向、且 t5 胜率具备正费后 Edge。
3. 体制 B — 均值回归震荡（VR <= 0.82 且 ER <= 0.22，120~220s）：
   表明路径呈强反持续震荡；当短期 Z 分数过伸（|zscore_120| >= 1.80）且 5 秒动量开始回撤向目标线时，
   在低价高赔率区（ask ∈ [0.25, 0.44]）反向埋伏。
4. 混沌随机游走区间（0.82 < VR < 1.25）主动空仓观望，避免在无特征噪声中磨损手续费。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "旧7.0_X4赫斯特方差比体制",
    "series": "旧",
    "version": "1.0",
    "source_family": "X4_体制自适应_Hurst方差比",
    "category": "趋势/路径",
    "mode": "momentum",
    "stake": 2.20,
    "entry_start": 120,
    "entry_end": 260,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.25,
    "max_entry_ask": 0.80,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # 体制参数
    "trend_vr_min": 1.10,
    "trend_er_min": 0.28,
    "trend_ask_min": 0.50,
    "trend_ask_max": 0.80,
    "trend_min_edge": 0.025,
    "mr_vr_max": 0.90,
    "mr_er_max": 0.25,
    "mr_end": 220,
    "mr_zscore_min": 1.80,
    "mr_ask_min": 0.25,
    "mr_ask_max": 0.44,
    "regime_max_spread": 0.02,
    "max_stake": 3.00,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
}

_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _t5_cdf(x):
    """Exact closed-form CDF of Student-t (df=5)."""
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _regime_metrics(price_view):
    """Compute Lo-MacKinlay variance ratio (q=5) and 120s Kaufman efficiency ratio."""
    grid = []
    for sec_ago in range(180, -1, -1):
        val = price_view.at(sec_ago, max_age_seconds=3)
        if not _finite(val):
            return None
        grid.append(float(val))
    d1 = [grid[i] - grid[i - 1] for i in range(1, len(grid))]
    d5 = [grid[i] - grid[i - 5] for i in range(5, len(grid))]
    if len(d1) < 60 or len(d5) < 30:
        return None

    v1 = statistics.pvariance(d1)
    v5 = statistics.pvariance(d5)
    if v1 <= 1e-12:
        return None
    vr = v5 / (5.0 * v1)

    d1_120 = d1[-120:]
    path_len = sum(abs(x) for x in d1_120)
    net_move = abs(grid[-1] - grid[-121])
    er = (net_move / path_len) if path_len > 1e-9 else 0.0
    return vr, er


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["max_stake"])
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    price = context.get("price")
    fees = context.get("fees")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)) or remaining <= 5.0 or price is None or fees is None:
        return None

    metrics = _regime_metrics(price)
    if metrics is None:
        return None
    vr, er = metrics

    rv_180 = price.realized_volatility(window_seconds=180, min_samples=20)
    rv_30 = price.realized_volatility(window_seconds=30, min_samples=8)
    valid_vols = [float(v) for v in (rv_180, rv_30) if _finite(v) and v > 0.05]
    if not valid_vols:
        return None
    sigma_eff = max(valid_vols)
    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None

    dist = float(ref) - float(target)
    z = dist / denom
    spot_price = context.get("spot_price")

    regime = None
    side = None
    conf = 0.0
    ask_min = ask_max = None

    # 体制 A：持续趋势
    if vr >= float(p["trend_vr_min"]) and er >= float(p["trend_er_min"]) and 0.60 <= abs(z) <= 2.20:
        direction = 1.0 if z > 0 else -1.0
        slope_60 = price.slope(60)
        chg_15 = price.change(15)
        if _finite(slope_60) and _finite(chg_15) and slope_60 * direction > 0 and chg_15 * direction > 0:
            if not _finite(spot_price) or (float(spot_price) - float(target)) * direction > 0:
                regime = "trend"
                side = "up" if direction > 0 else "down"
                ask_min, ask_max = float(p["trend_ask_min"]), float(p["trend_ask_max"])
                conf = min(1.0, 0.5 * (vr - 1.0) + er)

    # 体制 B：反持续均值回归
    elif vr <= float(p["mr_vr_max"]) and er <= float(p["mr_er_max"]) and float(elapsed) <= float(p["mr_end"]):
        zscore_120 = price.zscore(120)
        chg_5 = price.change(5)
        if _finite(zscore_120) and _finite(chg_5) and abs(zscore_120) >= float(p["mr_zscore_min"]) and 0.55 <= abs(z) <= 1.50:
            fade_dir = -1.0 if z > 0 else 1.0
            if float(zscore_120) * float(z) > 0 and float(chg_5) * fade_dir > 0:
                regime = "mean_reversion"
                side = "up" if fade_dir > 0 else "down"
                ask_min, ask_max = float(p["mr_ask_min"]), float(p["mr_ask_max"])
                conf = min(1.0, (1.0 - vr) + 0.2 * abs(zscore_120))

    if regime is None or side is None:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (ask_min <= float(ask) <= ask_max) or (float(ask) - float(bid)) > float(p["regime_max_spread"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    if regime == "trend":
        p_fair = _t5_cdf(abs(z) * _SCALE_T5)
        if p_fair - float(be_prob) < float(p["trend_min_edge"]):
            return None

    raw_stake = min_stake + (float(p["max_stake"]) - min_stake) * max(0.0, min(1.0, conf))
    stake = round(min(float(p["max_stake"]), max_order, safe_budget, raw_stake), 2)
    if stake < min_stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"X4_{regime}_vr={vr:.2f}_er={er:.2f}_ask={ask:.2f}",
        "metadata": {
            "regime": regime,
            "variance_ratio": round(vr, 4),
            "efficiency_ratio": round(er, 4),
            "z": round(z, 3),
            "confidence": round(conf, 3),
        },
    }
