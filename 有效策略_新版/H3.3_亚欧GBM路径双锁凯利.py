# -*- coding: utf-8 -*-
"""H3.3_亚欧GBM路径双锁凯利

核心逻辑（H3.0亚欧扩散核 + B4.0因果150s路径纯度盾 + A3.1盘口OFI护栏 + B6.6塌陷止损）：
1. 在 H3.0（亚欧 08:00-21:00 BJT、180~248s、min(GBM, t4) 双保险定价、折价>=0.055、Edge>=3.0%、vr<=2.0）基础上；
2. 吸收 B4.0 因果前 150s 路径质量筛（ITM >= 78%、中后段穿线 <= 2、贴线总时长 <= 35s、screen_sigma <= 6.0）大幅压低 26.9U 最大回撤；
3. 叠加 OFI_10 >= -0.15 逆向毒流拦截、买价锁 [0.50, 0.78]、以及 B6.6 跨线塌陷止损（bid<=0.15），统一 0.25x 凯利（1.5~3.0U）。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_SQRT2 = 1.4142135623730951

ENABLED = True

STRATEGY = {
    "name": "H3.3_亚欧GBM路径双锁凯利",
    "series": "H",
    "version": "3.3",
    "category": "公允价值",
    "source_family": "H3_AE_PathLocked_FatTail",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 180,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.78,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "min_discount": 0.055,
    "min_edge": 0.030,
    "max_vol_ratio": 2.0,
    "screen_seconds": 150,
    "min_itm_ratio": 0.78,
    "max_near_duration": 35.0,
    "max_screen_sigma": 6.0,
    "cross_confirm_seconds": 3.0,
    "cross_exit_max_bid": 0.15,
    "family_principle": "亚欧扩散窗下因果路径纯度盾与双保险公允折价耦合",
    "engine_revision": "H3.0(亚欧180-248s双保险) + B4.0路径纯度(ITM>=78%,贴线<=35s) + OFI>=-0.15 + B6.6止损",
}


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _screen_h33_path(context, pv, target, elapsed, p):
    state = context["state"]["round"]
    if state.get("h33_blocked"):
        return False
    if state.get("h33_screened"):
        return True
    r_start = (context.get("round") or {}).get("start")
    if not _KS.finite(r_start):
        return False
    screen_sec = float(p.get("screen_seconds", 150.0))
    if float(elapsed) < screen_sec:
        return False

    start_ms = int(float(r_start) * 1000.0)
    cutoff_ms = start_ms + int(screen_sec * 1000.0)
    pts = [(st, px) for st, px in pv.points(float(elapsed) + 1.0) if start_ms <= st <= cutoff_ms and _KS.finite(px)]
    if len(pts) < screen_sec * 0.75:
        state["h33_blocked"] = True
        return False

    sampled = []
    last_st = 0
    for st, px in pts:
        if st - last_st >= 3000:
            sampled.append((st, px))
            last_st = st
    if len(sampled) < 35:
        state["h33_blocked"] = True
        return False

    sq = 0.0
    n_dt = 0
    for (t0, x0), (t1, x1) in zip(pts, pts[1:]):
        dt = (t1 - t0) / 1000.0
        if 0.0 < dt <= 5.0:
            sq += (x1 - x0) ** 2 / dt
            n_dt += 1
    sigma_scr = math.sqrt(sq / n_dt) if n_dt else 0.0
    if sigma_scr > float(p.get("max_screen_sigma", 6.0)):
        state["h33_blocked"] = True
        return False

    near_band = max(8.0, min(30.0, 0.80 * sigma_scr * math.sqrt(10.0)))
    up_cnt = 0
    c_mid_late = 0
    near_dur = 0.0
    prev_s = 0
    prev_el = None
    for st, px in sampled:
        el = (st - start_ms) / 1000.0
        d = float(px) - float(target)
        s = 1 if d >= 0.0 else -1
        if s > 0:
            up_cnt += 1
        if abs(d) <= near_band and prev_el is not None:
            near_dur += max(0.0, el - prev_el)
        if prev_s and s != prev_s and el >= 60.0:
            c_mid_late += 1
        prev_s = s
        prev_el = el

    itm = max(up_cnt, len(sampled) - up_cnt) / len(sampled)
    if itm < float(p.get("min_itm_ratio", 0.78)) or c_mid_late > 2 or near_dur > float(p.get("max_near_duration", 35.0)):
        state["h33_blocked"] = True
        return False

    state["h33_screened"] = True
    state["h33_itm"] = itm
    return True


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None

    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(v) for v in (el, rem, ref, target)) or float(rem) <= 50.0 or float(ref) <= 0.0 or float(target) <= 0.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None

    if not _screen_h33_path(context, pv, float(target), el, p):
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp) or float(fair_sp) <= 0.0:
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None

    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    chg3 = sp.change(3)
    if _KS.finite(chg3) and float(chg3) * direction < -3.0:
        return None

    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None

    if book is not None:
        ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        if _KS.finite(ofi10) and float(ofi10) < -0.15:
            return None

    vals60 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _KS.finite(v) for v in vals60):
        return None
    signed = [direction * (float(v) - float(target)) for v in vals60]
    if sum((x > 0.0) != (y > 0.0) for x, y in zip(signed, signed[1:])) > 1:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _KS.finite(rv180) or not _KS.finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.15 <= sigma <= 6.0):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    cons_spot = float(target) + direction * cons_dist
    z_log = direction * math.log(cons_spot / float(target)) / ((sigma / float(target)) * math.sqrt(float(rem)))
    z_norm = cons_dist / (sigma * math.sqrt(float(rem)))
    p_cons = min(_gauss_cdf(z_log), _KS.t4_cdf(z_norm * _SQRT2))

    if (p_cons - float(ask)) < float(p["min_discount"]):
        return None
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be) or (p_cons - float(be)) < float(p["min_edge"]):
        return None

    sized = _KS.kelly_stake(context, side, ask, p_cons, params=p, depth_multiplier=p["depth_multiplier"], require_positive_edge=True)
    if sized is None:
        return None
    amt, be_p, edge, f_star = sized

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": False,
        "reason": f"H3.3_lock_disc={p_cons-float(ask):+.3f}_edge={edge:+.3f}_s={amt:.2f}",
        "metadata": {
            "itm": round(context["state"]["round"].get("h33_itm", 0.0), 3),
            "p_cons": round(p_cons, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "vol_ratio": round(float(vr), 3),
            "f_star": round(f_star, 4),
            "bjt_hour": hour,
        },
    }


def should_exit(context):
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    distance = context.get("distance")
    if not _KS.finite(distance):
        return None
    direction = 1 if side == "up" else -1 if side == "down" else 0
    if not direction:
        return None
    state = context["state"]["round"]
    if float(distance) * direction > 0.0:
        state.pop("cross_armed_ms", None)
        return None
    pv = context.get("price")
    if pv is None:
        return None
    now_ms = pv.now_ms
    armed_ms = state.setdefault("cross_armed_ms", now_ms)
    if (now_ms - armed_ms) / 1000.0 < float(p.get("cross_confirm_seconds", 3.0)):
        return None
    impulse_5 = pv.change(5)
    slope_15 = pv.slope(15)
    continuing = (
        (_KS.finite(impulse_5) and float(impulse_5) * direction < 0.0)
        or (_KS.finite(slope_15) and float(slope_15) * direction < 0.0)
    )
    chosen_bid = context.get(side + "_bid")
    if continuing and _KS.finite(chosen_bid) and float(chosen_bid) <= float(p.get("cross_exit_max_bid", 0.15)):
        return "cross_and_market_collapse_stop"
    return None
