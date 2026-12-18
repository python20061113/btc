# -*- coding: utf-8 -*-
"""A1.0_亚欧盘中段热门校准
基于 A6.1 实证高胜率核心并针对真实盘 2.4 秒提交延迟升级：
1. 仅运行北京时间 08:00-21:00 亚欧盘黄金时段（自动避开 21:00-04:00 美盘高毒流）；
2. 引入防 2.4s 逆向选择护栏：3秒现货未反向、短长波动率比 <= 2.0、OFI_10 >= -0.20；
3. 扣费盈亏平衡之上保留 >= 3.2% 安全垫，按优势强度 1.0U / 1.5U 分层轻仓并持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "A1.0_亚欧盘中段热门校准",
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 120,
    "entry_end": 205,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.74,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_edge": 0.032,
    "strong_edge": 0.050,
    "min_sigma": 0.15,
    "max_sigma": 5.50,
    "max_vol_ratio": 2.0,
    "min_ofi_10": -0.20,
    "series": "A",
    "category": "定价/现货",
    "version": "1.0",
    "source_family": "A6.1_AE",
    "min_stake": 1.0,
    "max_stake": 2.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.2,
    "family_principle": "终值概率与盘口定价锚",
    "engine_revision": "亚欧盘(08-21)中段热门校准，叠加3秒现货防逆向、短长波比防插针与3.2%厚尾安全垫分层轻仓",
}

_SCALE_T4 = math.sqrt(2.0)


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def _bjt_hour(context):
    r = context.get("round") or {}
    st = r.get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else None


def _fair_spot(context):
    sp, pv = context.get("spot"), context.get("price")
    if sp is None or pv is None:
        return None
    if hasattr(pv, "fair_spot"):
        return pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    current = context.get("spot_price")
    if not _finite(current):
        return None
    diffs = []
    last_sec = None
    for stamp, val in sp.points(60):
        sec = int(stamp) // 1000
        if sec == last_sec:
            continue
        last_sec = sec
        ref = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(val) and _finite(ref):
            diffs.append(float(val) - float(ref))
    if len(diffs) < 15:
        return None
    diffs.sort()
    n = len(diffs)
    med = diffs[n // 2] if n % 2 else 0.5 * (diffs[n // 2 - 1] + diffs[n // 2])
    return float(current) - med


def _vol_ratio(pv, short_w=15, long_w=180):
    if hasattr(pv, "volatility_ratio"):
        return pv.volatility_ratio(short_window=short_w, long_window=long_w, short_min_samples=5, long_min_samples=20)
    rv_s = pv.realized_volatility(window_seconds=short_w, min_samples=5)
    rv_l = pv.realized_volatility(window_seconds=long_w, min_samples=20)
    if not _finite(rv_s) or not _finite(rv_l) or rv_l <= 0:
        return None
    return float(rv_s) / float(rv_l)


def _ofi10(book, side):
    if book is None:
        return 0.0
    val = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    return float(val) if _finite(val) else 0.0


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False):
        return None
    if context.get("position"):
        return None
    hour = _bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None

    p = context["params"]
    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)):
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"] or remaining <= 10.0:
        return None

    sp = context.get("spot")
    pv = context.get("price")
    book = context.get("book")
    fees = context.get("fees")
    if sp is None or pv is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _finite(sp.at(0, max_age_seconds=3)):
        return None

    fair_spot = _fair_spot(context)
    if not _finite(fair_spot):
        return None

    dist_ref = float(ref) - float(target)
    dist_spot = float(fair_spot) - float(target)
    if dist_ref * dist_spot <= 0:
        return None

    side = "up" if dist_ref > 0 else "down"
    direction = 1.0 if side == "up" else -1.0

    slope_60 = pv.slope(60)
    if not _finite(slope_60) or float(slope_60) * direction <= 0:
        return None
    sp_chg3 = sp.change(3)
    if not _finite(sp_chg3) or float(sp_chg3) * direction < 0:
        return None

    vr = _vol_ratio(pv, 15, 180)
    if not _finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None

    ofi = _ofi10(book, side)
    if ofi < float(p["min_ofi_10"]):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"] + 1e-9:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not float(p["min_sigma"]) <= sigma <= float(p["max_sigma"]):
        return None

    conservative_dist = min(abs(dist_ref), abs(dist_spot))
    z = conservative_dist / (sigma * math.sqrt(float(remaining)))
    p_t4 = _t4_cdf(z * _SCALE_T4)
    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob):
        return None
    edge = p_t4 - float(be_prob)
    if edge < float(p["min_edge"]):
        return None

    desired = 1.5 if edge >= float(p["strong_edge"]) else 1.0
    account = context.get("account") or {}
    cash = account.get("available_cash")
    cap = account.get("max_order_usdt")
    risk = account.get("daily_remaining_risk")
    if not _finite(cash):
        return None
    limits = [float(cash), float(p["max_stake"]), desired]
    if _finite(cap):
        limits.append(float(cap))
    if _finite(risk):
        limits.append(max(0.0, float(risk) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100) / 100
    if amount < float(p["min_stake"]) or depth * ask < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"A1.0_ae_mid_edge={edge:+.3f}_ask={ask:.2f}_h={hour}",
        "metadata": {
            "p_t4": round(p_t4, 4),
            "be_prob": round(float(be_prob), 4),
            "edge": round(edge, 4),
            "sigma": round(sigma, 3),
            "vol_ratio": round(float(vr), 3),
            "ofi_10": round(ofi, 3),
            "bjt_hour": hour,
        },
    }
