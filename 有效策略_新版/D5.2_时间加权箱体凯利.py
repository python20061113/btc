# -*- coding: utf-8 -*-
"""D5.2_时间加权箱体凯利

核心逻辑（去冗余精简 + 统一 0.25x 凯利）：
1. 在 155~205s 中段，基于真实毫秒时间戳对 [t-140s, t-20s) 历史区间积分计算时间加权箱体高/低点与标准差；
2. 要求箱体高度 <= 52、标准差 ∈ [0.5, 16.0]、方差比 VR_120 >= 1.15，出现 15s >= 20 与 5s >= 2 突破确认后入场；
3. 保留去偏现货数据校验与反转塌陷止损（bid <= 0.25），并接入按方差比梯度缩放的比例 0.25x 凯利（锚定 40U）1.5~3.0U 下注。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

ENABLED = True

STRATEGY = {
    "name": "D5.2_时间加权箱体凯利",
    "series": "D",
    "version": "5.2",
    "category": "突破/接力",
    "source_family": "D5.0_BoxBreakout",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 155,
    "entry_end": 205,
    "lookback": 15,
    "trend_lookback": 140,
    "continuous_lookback_seconds": 120,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.77,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "collapse_exit_max_bid": 0.25,
    "min_trend_vr": 1.15,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "family_principle": "时间加权盘整箱体突破与动量延续",
    "engine_revision": "保留D5.0(+14.15%ROI)时间加权箱体突破内核 + 比例0.25x凯利(1.5-3.0U, 锚定40U)",
}


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _time_weighted_base(context):
    quality = context.get("data_quality")
    continuous = _get(quality, "continuous_seconds")
    if not _KS.finite(continuous) or float(continuous) < 140.0:
        return None
    start_ts = _get(context.get("round"), "start")
    if not _KS.finite(start_ts):
        return None
    now_ms = (float(start_ts) + float(context["elapsed"])) * 1000.0
    begin, end = now_ms - 140000.0, now_ms - 20000.0
    pv = context["price"]
    anchor = pv.value_at_ms(begin, max_age_ms=1500)
    if not _KS.finite(anchor):
        return None
    points = pv.points(140)
    if points is None:
        return None
    rows = [(begin, float(anchor))]
    for stamp, value in points:
        if not (_KS.finite(stamp) and _KS.finite(value)):
            return None
        if begin < stamp < end:
            if stamp <= rows[-1][0]:
                return None
            rows.append((stamp, float(value)))
    if len(rows) < 30:
        return None

    high = max(v for _, v in rows)
    low = min(v for _, v in rows)
    weights, first, second = [], [], []
    for i, (stamp, value) in enumerate(rows):
        right = rows[i + 1][0] if i + 1 < len(rows) else end
        weight = right - stamp
        if weight <= 0.0:
            return None
        delta = value - float(anchor)
        weights.append(weight)
        first.append(weight * delta)
        second.append(weight * delta * delta)
    total = math.fsum(weights)
    mean_delta = math.fsum(first) / total
    variance = max(0.0, math.fsum(second) / total - mean_delta * mean_delta)
    return high, low, math.sqrt(variance)


def _variance_ratio(pv, window_seconds=120):
    pts = pv.points(window_seconds)
    if len(pts) < 24:
        return None
    sampled = []
    last_t = None
    for ts, px in pts:
        if not _KS.finite(px):
            continue
        if last_t is None or ts - last_t >= 950:
            sampled.append(float(px))
            last_t = ts
    if len(sampled) < 20:
        return None
    r1 = [sampled[i] - sampled[i - 1] for i in range(1, len(sampled))]
    r5 = [sampled[i] - sampled[i - 5] for i in range(5, len(sampled))]
    if len(r1) < 10 or len(r5) < 6:
        return None
    v1 = sum(x * x for x in r1) / len(r1)
    v5 = sum(x * x for x in r5) / len(r5)
    if v1 <= 1e-9:
        return None
    return v5 / (5.0 * v1)


def decide(context):
    if context.get("position") or not _get(context.get("data_quality"), "ready", False):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(x) for x in (el, rem, ref, target)) or rem <= 50.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _KS.finite(sp.at(0, max_age_seconds=3)):
        return None
    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return None

    vr = _variance_ratio(pv, 120)
    if vr is None or vr < float(p["min_trend_vr"]):
        return None

    # P1-6 修复：改用引擎成交计数 _filled_entries 防重入，避免实盘 FOK 拒单后整局自锁
    if int((context.get("state") or {}).get("round", {}).get("_filled_entries", 0) or 0) > 0:
        return None

    base = _time_weighted_base(context)
    if base is None:
        return None
    high, low, std = base
    sc = _KS.price_scale(target)
    if (high - low) > 52.0 * sc or not (0.5 * sc <= std <= 16.0 * sc):
        return None

    c15, c5 = pv.change(15), pv.change(5)
    if not (_KS.finite(c15) and _KS.finite(c5)):
        return None

    side = None
    if float(ref) > high + 4.0 * sc and float(ref) > float(target) + 8.0 * sc and float(c15) >= 20.0 * sc and float(c5) >= 2.0 * sc:
        side = "up"
    elif float(ref) < low - 4.0 * sc and float(ref) < float(target) - 8.0 * sc and float(c15) <= -20.0 * sc and float(c5) <= -2.0 * sc:
        side = "down"
    if side is None:
        return None

    # P1-5 修复：真正用去偏现货 fair_sp 校验突破方向且 3s 现货未回砸假突破
    direction = 1.0 if side == "up" else -1.0
    if (float(fair_sp) - float(target)) * direction <= 0.0:
        return None
    sp_chg3 = sp.change(3)
    if _KS.finite(sp_chg3) and float(sp_chg3) * direction < -3.0 * sc:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    alpha = min(0.28, 0.20 + 0.08 * min(1.0, max(0.0, vr - float(p["min_trend_vr"]))))
    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=p["depth_multiplier"])
    if sized is None:
        return None
    amt, be_p, edge, eff_alpha = sized
    p_win = min(0.95, be_p + eff_alpha * (1.0 - be_p))

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": False,
        "reason": f"D5.2_box_vr={vr:.2f}_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "box_high": round(high, 2),
            "box_low": round(low, 2),
            "box_std": round(std, 2),
            "vr": round(vr, 3),
            "p_win": round(p_win, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(eff_alpha, 4),
        },
    }


def should_exit(context):
    p = context["params"]
    pos = context.get("position") or {}
    side = pos.get("side")
    ref, target = context.get("reference"), context.get("target")
    r_state = (context.get("state") or {}).get("round")
    if side not in ("up", "down") or not (_KS.finite(ref) and _KS.finite(target)):
        if isinstance(r_state, dict):
            r_state["_d52_collapse_ticks"] = 0
        return None
    direction = 1.0 if side == "up" else -1.0
    bid = context.get(side + "_bid")
    crossed_ref = (float(ref) - float(target)) * direction < 0.0
    bid_collapsed = _KS.finite(bid) and float(bid) <= float(p.get("collapse_exit_max_bid", 0.25))
    # P1-6 修复：要求连续 2 秒跨线塌陷 + 去偏现货未回到有利侧，防止单帧插针砍在地板价
    spot_recovered = False
    fsp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if _KS.finite(fsp) and (float(fsp) - float(target)) * direction > 0.0:
        spot_recovered = True
    if crossed_ref and bid_collapsed and not spot_recovered:
        ticks = int(r_state.get("_d52_collapse_ticks", 0)) + 1 if isinstance(r_state, dict) else 2
        if isinstance(r_state, dict):
            r_state["_d52_collapse_ticks"] = ticks
        if ticks >= 2:
            return "box_reversal_collapse_stop"
        return None
    if isinstance(r_state, dict):
        r_state["_d52_collapse_ticks"] = 0
    return None
