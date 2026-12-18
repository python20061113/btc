# -*- coding: utf-8 -*-
"""D5.3_趋势箱体隐含双核

核心逻辑（两大最低重合度正交卫星家族强强联手：D5.2 时间箱体突破 + A1.0 期权隐含偏离）：
1. 核心一（D5.2 增强版时间箱体突破，150~210s，ask ∈ [0.48, 0.78]）：
   保留时间加权箱体 + VR_120 >= 1.15 + 15s/5s 突破确认，新增 A1.0 去偏现货同侧 + 3s 防滞后过滤（>=-2.0），保留跨线塌陷止损(bid<=0.20)；
2. 核心二（A1.0 增强版隐含偏离，180~245s，ask ∈ [0.55, 0.80]）：
   砍掉 <180s 早段噪声，要求 |z_opt - z_chain| >= 0.80 + 3s 防滞后，并融入 D5.2 的 VR_120 >= 0.95 过滤纯均值回归震荡，持有到期；
3. 全天候运行，与主仓 B6.8/B5.0 天然低重合，统一 0.25x 比例凯利（1.5~3.0U，锚定 40U）。
"""
import importlib.util
import math
import statistics
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_NORM_INV = statistics.NormalDist().inv_cdf

ENABLED = True

STRATEGY = {
    "name": "D5.3_趋势箱体隐含双核",
    "series": "D",
    "version": "5.3",
    "category": "突破/接力",
    "source_family": "D52_A10_Orthogonal_DualCore",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 150,
    "entry_end": 245,
    "lookback": 15,
    "trend_lookback": 140,
    "continuous_lookback_seconds": 120,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 3,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.80,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "collapse_exit_max_bid": 0.20,
    "min_trend_vr": 1.15,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "family_principle": "时间加权箱体趋势突破与期权隐含概率偏离的正交双核协同",
    "engine_revision": "D5.2箱体(加现货3s防滞后) + A1.0隐含偏离(180-245s且VR120>=0.95) + 统一0.25x凯利",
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
    if not pts or len(pts) < 24:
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
    if not all(_KS.finite(x) for x in (el, rem, ref, target)) or float(rem) <= 54.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or fees is None:
        return None

    # Core 1: D5.2 enhanced time-weighted box breakout (150~210s)
    if 150.0 <= float(el) <= 210.0 and sp is not None:
        rid = _get(context.get("round"), "id")
        sess = context["state"]["session"].setdefault(STRATEGY["name"], {})
        c15, c5 = pv.change(15), pv.change(5)
        if rid and sess.get("last_signal_round") != rid and _KS.finite(c15) and _KS.finite(c5):
            side = None
            if float(ref) > float(target) + 8.0 and float(c15) >= 20.0 and float(c5) >= 2.0:
                side = "up"
            elif float(ref) < float(target) - 8.0 and float(c15) <= -20.0 and float(c5) <= -2.0:
                side = "down"
            if side is not None:
                direction = 1.0 if side == "up" else -1.0
                ask = context.get(side + "_ask")
                bid = context.get(side + "_bid")
                if (
                    _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                    and 0.48 <= float(ask) <= 0.78
                    and float(ask) - float(bid) <= 0.03 + 1e-9
                    and sp.has_continuous(120) and _KS.finite(sp.at(0, max_age_seconds=3))
                ):
                    sp_chg3 = sp.change(3)
                    if not _KS.finite(sp_chg3) or float(sp_chg3) * direction >= -2.0:
                        fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                        if _KS.finite(fair_sp) and (float(fair_sp) - float(target)) * direction > 0.0:
                            vr = _variance_ratio(pv, 120)
                            if vr is not None and vr >= float(p["min_trend_vr"]):
                                base = _time_weighted_base(context)
                                if base is not None:
                                    high, low, std = base
                                    if (
                                        (high - low) <= 52.0 and 0.5 <= std <= 16.0
                                        and ((side == "up" and float(ref) > high + 4.0) or (side == "down" and float(ref) < low - 4.0))
                                    ):
                                        alpha = min(0.28, 0.20 + 0.08 * min(1.0, max(0.0, vr - float(p["min_trend_vr"]))))
                                        sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.3)
                                        if sized is not None:
                                            amt, be_p, edge, eff_alpha = sized
                                            sess["last_signal_round"] = rid
                                            return {
                                                "side": side,
                                                "amount": amt,
                                                "hold_to_settlement": False,
                                                "reason": f"D5.3_C1_box_vr={vr:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                                "metadata": {"core": "D5.2_box", "vr": round(vr, 3), "be_prob": round(be_p, 4), "edge": round(edge, 4), "f_star": round(eff_alpha, 4)},
                                            }

    # Core 2: A1.0 enhanced option-implied deviation (180~245s, VR_120 >= 0.95 anti-chop)
    if 180.0 <= float(el) <= 245.0 and pv.has_continuous(180):
        ua = context.get("up_ask")
        ub = context.get("up_bid")
        if _KS.finite(ua) and _KS.finite(ub) and 0.0 < float(ub) <= float(ua) < 1.0 and float(ua) - float(ub) <= 0.02 + 1e-9:
            mid_up = 0.5 * (float(ua) + float(ub))
            if 0.04 < mid_up < 0.96:
                sig = pv.realized_volatility(window_seconds=180, min_samples=20)
                if _KS.finite(sig) and 0.18 <= float(sig) <= 7.5:
                    z_chain = (float(ref) - float(target)) / (float(sig) * math.sqrt(float(rem)))
                    z_opt = _NORM_INV(mid_up)
                    z_diff = z_opt - z_chain
                    if abs(z_diff) >= 0.80:
                        side = "up" if z_diff > 0.0 else "down"
                        direction = 1.0 if side == "up" else -1.0
                        ask = context.get(side + "_ask")
                        bid = context.get(side + "_bid")
                        if (
                            _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                            and 0.55 <= float(ask) <= 0.80
                            and float(ask) - float(bid) <= 0.02 + 1e-9
                        ):
                            spot_ok = True
                            if sp is not None and sp.has_continuous(60):
                                fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                                if _KS.finite(fair_sp):
                                    sp_chg3 = sp.change(3)
                                    if _KS.finite(sp_chg3) and float(sp_chg3) * direction < -3.0:
                                        spot_ok = False
                            if spot_ok:
                                vr = _variance_ratio(pv, 120)
                                if vr is None or vr >= 0.95:
                                    alpha = min(0.32, 0.18 + 0.18 * max(0.0, abs(z_diff) - 0.80))
                                    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.2)
                                    if sized is not None:
                                        amt, be_p, edge, eff_alpha = sized
                                        return {
                                            "side": side,
                                            "amount": amt,
                                            "hold_to_settlement": True,
                                            "reason": f"D5.3_C2_Q1_zd={z_diff:+.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                            "metadata": {"core": "A1.0_zdiff", "z_diff": round(z_diff, 4), "vr": round(vr, 3) if vr is not None else None, "edge": round(edge, 4), "f_star": round(eff_alpha, 4)},
                                        }
    return None


def should_exit(context):
    p = context["params"]
    pos = context.get("position") or {}
    side = pos.get("side")
    ref, target = context.get("reference"), context.get("target")
    if side not in ("up", "down") or not (_KS.finite(ref) and _KS.finite(target)):
        return None
    direction = 1.0 if side == "up" else -1.0
    if (float(ref) - float(target)) * direction >= 0.0:
        return None
    bid = context.get(side + "_bid")
    if _KS.finite(bid) and float(bid) <= float(p.get("collapse_exit_max_bid", 0.20)):
        return "box_reversal_collapse_stop"
    return None
