# -*- coding: utf-8 -*-
"""B4.0_全天候稳态持有版
24 小时高纯度稳态持有版（175-195s）：
1. 前 150 秒严格筛除高风险拉锯：ITM >= 88%、中后段(60-150s)穿线 <= 1、贴线总时长 <= 25s；
2. 叠加去偏现货同侧、3秒现货无明显反向（>=-1.0）、短长波比 <= 1.85 与 t4 EV >= 2.0%；
3. 非美盘 1.8U、美盘(21-04 BJT)自动减仓至 1.0U，纯持有到期结算不割地板肉。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "B4.0_全天候稳态持有版",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 175,
    "entry_end": 195,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.52,
    "max_entry_ask": 0.78,
    "max_spread": 0.025,
    "tp": None,
    "exit_remaining": 0,
    "stop_loss": None,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "screen_seconds": 150,
    "min_itm_ratio": 0.88,
    "max_near_duration": 25.0,
    "min_edge": 0.020,
    "max_vol_ratio": 1.85,
    "max_screen_sigma": 5.5,
    "series": "B",
    "category": "趋势/路径",
    "version": "4.0",
    "source_family": "B6.2_Regime",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.2,
    "family_principle": "路径稳定与趋势延续",
    "engine_revision": "高纯度前150s稳态(ITM>=88%,贴线<=25s)+双源同侧EV>=2.0%，分美盘/非美盘调仓持有到期",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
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


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False):
        return None
    if context.get("position"):
        return None
    p = context["params"]
    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    target = context.get("target")
    ref = context.get("reference")
    if not all(_finite(x) for x in (elapsed, remaining, target, ref)):
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"] or remaining < 35.0:
        return None

    state = context["state"]["round"]
    if state.get("b4_blocked"):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _finite(sp.at(0, max_age_seconds=3)):
        return None

    if not state.get("b4_screened"):
        start_ms = int(context["round"]["start"] * 1000)
        cutoff_ms = start_ms + int(p["screen_seconds"] * 1000)
        pts = [(st, px) for st, px in pv.points(elapsed + 1) if start_ms <= st <= cutoff_ms]
        if len(pts) < p["screen_seconds"] * 0.75:
            state["b4_blocked"] = True
            return None
        sampled = []
        last_st = 0
        for st, px in pts:
            if st - last_st >= 3000:
                sampled.append((st, px))
                last_st = st
        if len(sampled) < 35:
            state["b4_blocked"] = True
            return None
        sq = 0.0; n_dt = 0
        for (t0, x0), (t1, x1) in zip(pts, pts[1:]):
            dt = (t1 - t0) / 1000.0
            if 0 < dt <= 5:
                sq += (x1 - x0) ** 2 / dt
                n_dt += 1
        sigma_scr = math.sqrt(sq / n_dt) if n_dt else 0.0
        if sigma_scr > float(p["max_screen_sigma"]):
            state["b4_blocked"] = True
            return None
        near_band = max(8.0, min(28.0, 0.8 * sigma_scr * math.sqrt(10.0)))
        up_cnt = 0; c_mid_late = 0; near_dur = 0.0; prev_s = 0; prev_el = None
        for st, px in sampled:
            el = (st - start_ms) / 1000.0
            d = px - float(target)
            s = 1 if d >= 0 else -1
            if s > 0: up_cnt += 1
            if abs(d) <= near_band and prev_el is not None:
                near_dur += max(0.0, el - prev_el)
            if prev_s and s != prev_s and el >= 60.0:
                c_mid_late += 1
            prev_s = s; prev_el = el
        itm = max(up_cnt, len(sampled) - up_cnt) / len(sampled)
        if itm < float(p["min_itm_ratio"]) or c_mid_late > 1 or near_dur > float(p["max_near_duration"]):
            state["b4_blocked"] = True
            return None
        state.update(b4_screened=True, itm=itm, near_dur=near_dur)

    fair_spot = _fair_spot(context)
    if not _finite(fair_spot):
        return None
    dist_ref = float(ref) - float(target)
    dist_spot = float(fair_spot) - float(target)
    if dist_ref * dist_spot <= 0:
        return None

    side = "up" if dist_ref > 0 else "down"
    direction = 1.0 if side == "up" else -1.0

    sp_chg3 = sp.change(3)
    if not _finite(sp_chg3) or float(sp_chg3) * direction < -1.0:
        return None
    vr = _vol_ratio(pv, 15, 180)
    if not _finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60), 0.1)

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"] + 1e-9:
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

    hour = _bjt_hour(context)
    is_us = hour is not None and (hour >= 21 or hour < 4)
    desired = 1.0 if is_us else 1.8

    acct = context.get("account") or {}
    cash, cap, risk = acct.get("available_cash"), acct.get("max_order_usdt"), acct.get("daily_remaining_risk")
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
        "reason": f"B4.0_itm={state['itm']:.2f}_edge={edge:+.3f}_ask={ask:.2f}",
        "metadata": {
            "itm": round(state["itm"], 3),
            "near_dur": round(state["near_dur"], 2),
            "edge": round(edge, 4),
            "is_us": is_us,
        },
    }

# [UNIFIED_FAIR_KELLY_HOOK]
def _attach_unified_fair_kelly():
    import importlib.util as _ilu, sys as _sys
    from pathlib import Path as _Path
    _fk_path = _Path(__file__).resolve().with_name("_fair_kelly.py")
    _mod = _sys.modules.get("_btc_new_fair_kelly")
    if _mod is None or getattr(_mod, "__file__", None) != str(_fk_path):
        _spec = _ilu.spec_from_file_location("_btc_new_fair_kelly", str(_fk_path))
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules["_btc_new_fair_kelly"] = _mod
        _spec.loader.exec_module(_mod)
    return _mod.wrap_fair_strategy(decide, STRATEGY)


decide = _attach_unified_fair_kelly()
