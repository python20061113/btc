# -*- coding: utf-8 -*-
"""Q4_Q1V2与v13高胜率双核（API v3 版）：两条正交高胜率引擎互补合并（Q1_V2 + v13）。

经随机 4 天初筛 + 11 天全量验证胜出（V4 方案，无任何时段过滤，避免过拟合）：
1. 引擎 A（Q1_V2 期权隐含偏离，120~275s，ask ∈ [0.55, 0.80]，单笔 2.50U）：
   捕捉期权盘口领先预言机的定价偏离，剔除 0.80 以上输 1 抵 8 的高价陷阱；
2. 引擎 B（v13 前半程低抖动单边，180~185s，ask ∈ [0.20, 0.80]，单笔 3.00U）：
   确认前 150 秒 BTC 预言机几乎未穿越目标线且 60 秒斜率一致，捡盘口滞后低价单；
3. 统一接入 API v3 context["account"] 真实日内风控，全程在 7.0U (~¥50) 日损红线内自动缩仓，三盘 100% 一致。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf

STRATEGY = {
    "name": "旧1.0_Q4双核高胜率",
    "series": "旧",
    "version": "1.0",
    "source_family": "Q4_Q1V2与v13高胜率双核",
    "category": "定价/现货",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    "max_entry_ask": 0.80,
    "max_spread": 0.04,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    # Q1_V2 parameters
    "q1_ask_min": 0.55,
    "q1_ask_max": 0.80,
    "q1_max_spread": 0.02,
    "q1_z_diff": 0.80,
    "q1_vol_window": 180,
    "q1_stake": 2.50,
    # v13 parameters
    "v13_start": 180,
    "v13_end": 185,
    "v13_screen_seconds": 150,
    "v13_max_danger_1": 3,
    "v13_max_danger_2": 2,
    "v13_max_danger_3": 1,
    "v13_max_danger_duration": 30.0,
    "v13_min_near_band": 8.0,
    "v13_max_near_band": 30.0,
    "v13_near_band_vol_mult": 0.80,
    "v13_ask_min": 0.20,
    "v13_ask_max": 0.80,
    "v13_max_spread": 0.04,
    "v13_stake": 3.00,
    # API v3 unified risk control
    "daily_safety_buffer": 0.5,
    "min_stake": 1.0,
    "max_stake": 4.0,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def _v13_screen(points, target, near_band, start_ms, screen_sec):
    filtered = []
    last_stamp = 0
    for stamp, px in points:
        if stamp - last_stamp >= 3000:
            filtered.append((stamp, px))
            last_stamp = stamp
    d1 = d2 = d3 = 0
    d_time = 0.0
    last_side = 0
    last_sec = 0.0
    for stamp, px in filtered:
        el = (stamp - start_ms) / 1000.0
        if el > screen_sec:
            break
        cur_side = 1 if px >= target else -1
        if abs(px - target) <= near_band and last_sec > 0:
            d_time += (el - last_sec)
        if last_side != 0 and cur_side != last_side:
            if el < 60:
                d1 += 1
            elif el < 120:
                d2 += 1
            else:
                d3 += 1
        last_side = cur_side
        last_sec = el
    return d1, d2, d3, d_time


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else 5.0
    min_stake = float(p["min_stake"])
    if safe_budget < min_stake:
        return None

    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    price = context.get("price")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)) or remaining < 35.0 or price is None:
        return None

    # 引擎 B：v13 前半程稳态单边（180~185s，单笔 3.00U）
    if p["v13_start"] <= elapsed <= p["v13_end"]:
        rstate = context["state"]["round"]
        if not rstate.get("v13_blocked"):
            if not rstate.get("v13_screened"):
                start_ms = int(context["round"]["start"] * 1000)
                screen_sec = float(p["v13_screen_seconds"])
                cutoff_ms = start_ms + int(screen_sec * 1000)
                pts = [(st, px) for st, px in price.points(elapsed + 1) if start_ms <= st <= cutoff_ms]
                if len(pts) < screen_sec * 0.80:
                    rstate["v13_blocked"] = True
                else:
                    sq = 0.0
                    vs = 0
                    for (t0, x0), (t1, x1) in zip(pts, pts[1:]):
                        dt = (t1 - t0) / 1000.0
                        if 0 < dt <= 5:
                            sq += (x1 - x0) ** 2 / dt
                            vs += 1
                    sigma = math.sqrt(sq / vs) if vs else 0.0
                    near_band = max(
                        float(p["v13_min_near_band"]),
                        min(float(p["v13_max_near_band"]), float(p["v13_near_band_vol_mult"]) * sigma * math.sqrt(10.0)),
                    )
                    d1, d2, d3, d_time = _v13_screen(pts, target, near_band, start_ms, screen_sec)
                    if (
                        d1 > p["v13_max_danger_1"]
                        or d2 > p["v13_max_danger_2"]
                        or d3 > p["v13_max_danger_3"]
                        or d_time > p["v13_max_danger_duration"]
                    ):
                        rstate["v13_blocked"] = True
                    else:
                        rstate["v13_screened"] = True

            if rstate.get("v13_screened") and not rstate.get("v13_blocked"):
                dist = ref - target
                side = "up" if dist > 0 else "down"
                slope_60 = price.slope(60)
                if slope_60 is not None and ((side == "up" and slope_60 < 0) or (side == "down" and slope_60 > 0)):
                    pass
                else:
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if (
                        _finite(ask) and _finite(bid)
                        and p["v13_ask_min"] <= ask <= p["v13_ask_max"]
                        and 0.0 < bid <= ask < 1.0 and (ask - bid) <= p["v13_max_spread"] + 1e-9
                    ):
                        stake = math.floor((min(float(p["v13_stake"]), safe_budget, max_order) + 1e-9) * 100.0) / 100.0
                        if stake >= min_stake:
                            return {
                                "side": side,
                                "amount": stake,
                                "hold_to_settlement": True,
                                "reason": f"Q4_v13_ask={ask:.2f}_s={stake:.2f}",
                            }

    # 引擎 A：Q1_V2 期权隐含偏离（120~275s，ask ∈ [0.55, 0.80]，单笔 2.50U）
    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if _finite(ua) and _finite(ub) and ua >= ub and (ua - ub) <= p["q1_max_spread"] + 1e-9:
        mid_up = 0.5 * (ua + ub)
        if 0.04 < mid_up < 0.96:
            sig = price.realized_volatility(window_seconds=int(p["q1_vol_window"]), min_samples=20)
            if _finite(sig) and sig > 0.1:
                z_chain = (ref - target) / (sig * math.sqrt(remaining))
                z_opt = _NORM_INV(mid_up)
                z_diff = z_opt - z_chain
                if abs(z_diff) >= float(p["q1_z_diff"]):
                    side = "up" if z_diff > 0 else "down"
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if (
                        _finite(ask) and _finite(bid)
                        and p["q1_ask_min"] <= ask <= p["q1_ask_max"]
                        and (ask - bid) <= p["q1_max_spread"] + 1e-9
                    ):
                        stake = math.floor((min(float(p["q1_stake"]), safe_budget, max_order) + 1e-9) * 100.0) / 100.0
                        if stake >= min_stake:
                            return {
                                "side": side,
                                "amount": stake,
                                "hold_to_settlement": True,
                                "reason": f"Q4_Q1V2_zd={z_diff:+.2f}_ask={ask:.2f}_s={stake:.2f}",
                            }

    return None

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
