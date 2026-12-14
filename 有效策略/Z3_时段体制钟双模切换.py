# -*- coding: utf-8 -*-
"""Z3_时段体制钟_趋势回归双模切换（API v3）：UTC 时段特征偏置 + 实时 VR/ER 硬仲裁。

核心量化思路（时间条件化的路径结构 Alpha，独立闭环）：
1. 不依赖任何经验概率表或隐含波动率反解，纯路径统计（方差比 VR + 效率比 ER）× UTC 时段时钟。
2. 8 个 3 小时 UTC 时段桶仅以 ±10% 温和调节阈值，且实时 VR/ER 永远优先于时钟（防止日历过拟合）：
   - 亚盘（00–06 UTC）：偏震荡，适当放宽回归阈值（0.90x）并收紧趋势阈值（1.10x）；
   - 美股时段（12–18 UTC）：趋势效率高，适当放宽趋势阈值（0.90x）并收紧回归阈值（1.10x）；
   - 资金费率交接点保护（00:00 / 08:00 / 16:00 UTC 前 10 分钟）：硬限 max_ask <= 0.65，避开假突破高价单。
3. 在线双模：
   - 趋势模（VR >= 1.20*mult 且 ER >= 0.35*mult，ask ∈ [0.50, 0.78]，2.50U，持有到期）：
     60s 斜率与 15s 冲量同向且币安现货同侧确认。
   - 回归模（VR <= 0.85*mult，|zscore_120| >= 1.80，5s 动量已向目标线拐头且现货未继续背离，
     ask ∈ [0.24, 0.44]，1.50U）：默认持有到期，仅在埋伏后现货重新加速远离目标线时立即止损（防接飞刀）。
"""
from datetime import datetime, timezone
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Z3_时段体制钟_趋势回归双模",
    "mode": "momentum",
    "stake": 2.00,
    "entry_start": 90,
    "entry_end": 260,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.24,
    "max_entry_ask": 0.78,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Z3 专属参数
    "base_trend_vr": 1.20,
    "base_trend_er": 0.35,
    "base_mr_vr": 0.85,
    "base_mr_zscore": 1.80,
    "trend_ask_min": 0.50,
    "trend_ask_max": 0.78,
    "mr_ask_min": 0.24,
    "mr_ask_max": 0.44,
    "mode_max_spread": 0.02,
    "handover_max_ask": 0.65,
    "trend_stake": 2.50,
    "mr_stake": 1.50,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
    "knife_abort_sigma": 1.20,
}

# 8 个 3 小时 UTC 桶先验：(trend_mult, mr_mult)
_UTC_BUCKET_MULTIPLIERS = {
    0: (1.10, 0.90),  # 00–03 UTC 亚盘
    1: (1.10, 0.90),  # 03–06 UTC 亚盘
    2: (1.00, 1.00),
    3: (1.00, 1.00),
    4: (0.90, 1.10),  # 12–15 UTC 欧美交汇
    5: (0.90, 1.10),  # 15–18 UTC 美股盘中
    6: (1.00, 1.00),
    7: (1.00, 1.00),
}


_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)


def _t5_cdf(x):
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _path_regime(price_view):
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
    er = (abs(grid[-1] - grid[-121]) / path_len) if path_len > 1e-9 else 0.0
    return vr, er


def _clock_context(now_ms):
    dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    bucket = dt.hour // 3
    trend_mult, mr_mult = _UTC_BUCKET_MULTIPLIERS.get(bucket, (1.0, 1.0))
    is_handover = (dt.hour in (23, 7, 15)) and (dt.minute >= 50)
    return bucket, trend_mult, mr_mult, is_handover


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else 5.0
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    fees = context.get("fees")
    if not all(_finite(x) for x in (ref, target, remaining)) or remaining <= 10.0 or price is None or fees is None:
        return None

    spot_view = context.get("spot")
    reg_src = spot_view if (spot_view is not None and getattr(spot_view, "has_continuous", lambda s: False)(180)) else price
    regime_stats = _path_regime(reg_src)
    if regime_stats is None:
        return None
    vr, er = regime_stats

    bucket, trend_mult, mr_mult, is_handover = _clock_context(price.now_ms)
    spot_price = context.get("spot_price")
    fair_px = float(ref)
    if _finite(spot_price) and spot_view is not None:
        pts_b = spot_view.points(60)
        diffs = []
        for st, sp in pts_b[::2]:
            if _finite(sp):
                rv = price.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(sp) - float(rv))
        basis_med = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        if _finite(basis_med):
            fair_px = float(spot_price) - float(basis_med)

    dist = fair_px - float(target)
    if dist == 0.0:
        return None

    mode_chosen = None
    side = None
    ask_min = ask_max = None
    desired_stake = 0.0
    hold_flag = True

    # 1. 趋势模式（实时 VR/ER 优先）
    if vr >= float(p["base_trend_vr"]) * trend_mult and er >= float(p["base_trend_er"]) * trend_mult:
        direction = 1.0 if dist > 0 else -1.0
        slope_60 = price.slope(60)
        chg_15 = price.change(15)
        if _finite(slope_60) and _finite(chg_15) and slope_60 * direction > 0 and chg_15 * direction > 0:
            if not _finite(spot_price) or (float(spot_price) - float(target)) * direction > 0:
                mode_chosen = "trend"
                side = "up" if direction > 0 else "down"
                ask_min, ask_max = float(p["trend_ask_min"]), float(p["trend_ask_max"])
                desired_stake = float(p["trend_stake"])
                hold_flag = True

    # 2. 均值回归模式（修复符号方向：亚盘 mr_mult=0.90 应放宽 VR 上限 base_mr_vr/mr_mult）
    elif vr <= float(p["base_mr_vr"]) / max(0.5, float(mr_mult)):
        z120 = price.zscore(120)
        chg_5 = price.change(5)
        fade_dir = -1.0 if dist > 0 else 1.0
        if (
            _finite(z120)
            and _finite(chg_5)
            and abs(z120) >= float(p["base_mr_zscore"]) * mr_mult
            and float(z120) * dist > 0
            and float(chg_5) * fade_dir > 0
        ):
            spot_ok = True
            if spot_view is not None:
                sp_chg5 = spot_view.change(5)
                if _finite(sp_chg5) and float(sp_chg5) * fade_dir < 0.0:
                    spot_ok = False
            if spot_ok:
                mode_chosen = "reversion"
                side = "up" if fade_dir > 0 else "down"
                ask_min, ask_max = float(p["mr_ask_min"]), float(p["mr_ask_max"])
                desired_stake = float(p["mr_stake"])
                hold_flag = False

    if mode_chosen is None or side is None:
        return None

    if is_handover:
        ask_max = min(ask_max, float(p["handover_max_ask"]))

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (ask_min <= float(ask) <= ask_max) or (float(ask) - float(bid)) > float(p["mode_max_spread"]) + 1e-9:
        return None

    be = fees.break_even_probability(min(0.99, float(ask) + 0.01))
    if not _finite(be) or be >= 1.0:
        return None
    rv_180 = reg_src.realized_volatility(window_seconds=180, min_samples=20)
    rv_30 = reg_src.realized_volatility(window_seconds=30, min_samples=8)
    valid_v = [float(v) for v in (rv_180, rv_30) if _finite(v) and v > 0.05]
    if not valid_v:
        return None
    sigma_eff = max(valid_v)
    p_up = _t5_cdf((dist / (sigma_eff * math.sqrt(float(remaining)))) * _SCALE_T5)
    p_side = p_up if side == "up" else (1.0 - p_up)
    if p_side - float(be) < 0.025:
        return None
    hold_flag = True

    stake = round(min(desired_stake, max_order, safe_budget), 2)
    if stake < min_stake:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < 1.5 * stake:
        return None

    rv_60 = price.realized_volatility(window_seconds=60, min_samples=10)
    entry_px = float(spot_price) if _finite(spot_price) else float(ref)

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": hold_flag,
        "reason": f"Z3_{mode_chosen}_b{bucket}_vr={vr:.2f}_ask={ask:.2f}",
        "metadata": {
            "mode": mode_chosen,
            "utc_bucket": bucket,
            "handover": is_handover,
            "vr": round(vr, 3),
            "er": round(er, 3),
            "entry_px": round(entry_px, 2),
            "entry_sigma": round(float(rv_60), 3) if _finite(rv_60) else None,
        },
    }


def should_exit(context):
    """Hold to settlement in both modes, except aborting reversion trades if price accelerates further away."""
    p = context["params"]
    position = context.get("position") or {}
    meta = position.get("metadata") or {}
    if meta.get("mode") != "reversion":
        return None

    side = position.get("side")
    if side not in ("up", "down"):
        return None
    direction = 1.0 if side == "up" else -1.0

    px = context.get("spot_price")
    if not _finite(px):
        px = context.get("reference")
    entry_px = meta.get("entry_px")
    entry_sigma = meta.get("entry_sigma")
    age = position.get("age_seconds")
    if not all(_finite(x) for x in (px, entry_px, entry_sigma, age)) or float(entry_sigma) <= 0:
        return None

    thresh = float(p["knife_abort_sigma"]) * float(entry_sigma) * math.sqrt(max(3.0, float(age)))
    if (float(px) - float(entry_px)) * direction <= -thresh:
        return "Z3_reversion_knife_abort"
    return None
