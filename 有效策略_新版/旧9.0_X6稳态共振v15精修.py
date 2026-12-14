# -*- coding: utf-8 -*-
"""X6_稳态共振_v15精修（API v3）：合并精修 v13/v14 路径稳态筛选 + 现货共振 + 真实塌方止损。

相比旧版 v13 / v14 的核心升级：
1. 修复 v13 死代码：v13 设了 hold_to_settlement=True 却写了 should_exit()；本版设为 False 且
   exit_remaining=0（平时一直持有到期结算，仅在确认“过线 + 现货/动量继续恶化 + bid 跌破 0.18”
   时触发塌方保护止损）。
2. 自适应无量纲贴线带（near_band）：随 BTC 价格水平比例缩放区间上下限，不依赖硬编码 8~30U。
3. 增加 Time-in-Money（前 150 秒站稳目标线同侧的时间比例 >= 85%）与币安现货同侧共振过滤。
4. 引入 t4 厚尾费率估值底线（p_t4 >= be_prob - 0.01），过滤稳态但盘口已高估的坏赔率单。
5. 分层仓位（高纯度稳态且正 Edge 时 3.00U，普通合格稳态 1.40U），并严格接入 API v3 风控。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "旧9.0_X6稳态共振v15精修",
    "series": "旧",
    "version": "1.0",
    "source_family": "X6_稳态共振_v15精修",
    "category": "趋势/路径",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 165,
    "entry_end": 205,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    "max_entry_ask": 0.80,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # 路径稳态筛选参数
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 28.0,
    "min_itm_ratio": 0.75,
    "near_band_vol_mult": 0.80,
    "min_val_buffer": -0.01,
    # 分层仓位与保护止损
    "strict_stake": 3.00,
    "std_stake": 1.40,
    "min_stake": 1.0,
    "daily_safety_buffer": 0.5,
    "cross_confirm_seconds": 3.0,
    "cross_exit_max_bid": 0.18,
    "max_stake": 4.0,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}

_SCALE_T4 = math.sqrt(2.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _t4_cdf(x):
    """Exact closed-form CDF of Student-t (df=4)."""
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def _screen_path(points, target, near_band, start_ms, screen_sec):
    sampled = []
    last_stamp = 0
    for stamp, px in points:
        if stamp - last_stamp >= 3000:
            sampled.append((stamp, px))
            last_stamp = stamp
    if len(sampled) < 10:
        return None

    d1 = d2 = d3 = 0
    near_dur = 0.0
    up_samples = down_samples = 0
    last_side = 0
    last_sec = None

    for stamp, px in sampled:
        el = (stamp - start_ms) / 1000.0
        if el > screen_sec:
            break
        cur_side = 1 if px >= target else -1
        if cur_side > 0:
            up_samples += 1
        else:
            down_samples += 1
        if abs(px - target) <= near_band and last_sec is not None:
            near_dur += max(0.0, el - last_sec)
        if last_side != 0 and cur_side != last_side:
            if el < 60.0:
                d1 += 1
            elif el < 120.0:
                d2 += 1
            else:
                d3 += 1
        last_side = cur_side
        last_sec = el

    total = up_samples + down_samples
    if total == 0:
        return None
    return d1, d2, d3, near_dur, up_samples / total, down_samples / total


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["strict_stake"])
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    rstate = context["state"]["round"]
    if rstate.get("v15_blocked"):
        return None

    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    price = context.get("price")
    fees = context.get("fees")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)) or remaining < 35.0 or price is None or fees is None:
        return None
    if float(elapsed) < float(p["entry_start"]):
        return None

    if not rstate.get("v15_screened"):
        start_ms = int(context["round"]["start"] * 1000)
        screen_sec = float(p["screen_seconds"])
        cutoff_ms = start_ms + int(screen_sec * 1000)
        pts = [(st, px) for st, px in price.points(float(elapsed) + 1.0) if start_ms <= st <= cutoff_ms]
        if len(pts) < screen_sec * 0.75:
            rstate["v15_blocked"] = True
            return None

        sq = 0.0
        steps = 0
        for (t0, x0), (t1, x1) in zip(pts, pts[1:]):
            dt = (t1 - t0) / 1000.0
            if 0 < dt <= 5.0:
                sq += (x1 - x0) ** 2 / dt
                steps += 1
        sigma = math.sqrt(sq / steps) if steps else 0.0
        min_band = max(4.0, float(ref) * 1.0e-4)
        max_band = max(18.0, float(ref) * 5.0e-4)
        near_band = max(min_band, min(max_band, float(p["near_band_vol_mult"]) * sigma * math.sqrt(10.0)))

        res = _screen_path(pts, float(target), near_band, start_ms, screen_sec)
        if res is None:
            rstate["v15_blocked"] = True
            return None
        d1, d2, d3, near_dur, up_ratio, down_ratio = res
        if (
            d1 > int(p["max_danger_1"])
            or d2 > int(p["max_danger_2"])
            or d3 > int(p["max_danger_3"])
            or near_dur > float(p["max_near_duration"])
        ):
            rstate["v15_blocked"] = True
            return None

        rstate["v15_screened"] = True
        rstate["v15_crossings"] = d1 + d2 + d3
        rstate["v15_up_ratio"] = up_ratio
        rstate["v15_down_ratio"] = down_ratio
        rstate["v15_sigma"] = sigma

    dist = float(ref) - float(target)
    if dist == 0:
        return None
    side = "up" if dist > 0 else "down"
    direction = 1.0 if side == "up" else -1.0

    itm_ratio = rstate["v15_up_ratio"] if side == "up" else rstate["v15_down_ratio"]
    if itm_ratio < float(p["min_itm_ratio"]):
        rstate["v15_blocked"] = True
        return None

    slope_60 = price.slope(60)
    if _finite(slope_60) and float(slope_60) * direction < 0:
        return None

    spot_view = context.get("spot")
    fair_sp = price.fair_spot(spot_view, window_seconds=60, min_samples=12, max_age_ms=2000) if (spot_view is not None and hasattr(price, "fair_spot")) else None
    if _finite(fair_sp) and (float(fair_sp) - float(target)) * direction <= 0:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or not (0.0 < float(bid) <= float(ask) < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]) + 1e-9:
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    rv_180 = price.realized_volatility(window_seconds=180, min_samples=20)
    sigma_eff = max(float(rv_180) if _finite(rv_180) else 0.0, float(rstate.get("v15_sigma") or 0.0))
    if sigma_eff <= 0.05:
        return None

    z_ref = abs(dist) / (sigma_eff * math.sqrt(float(remaining)))
    p_fair = _t4_cdf(z_ref * _SCALE_T4)
    edge = p_fair - float(be_prob)
    if edge < float(p["min_val_buffer"]):
        return None

    is_strict = (rstate["v15_crossings"] <= 2 and edge >= 0.02)
    desired = float(p["strict_stake"]) if is_strict else float(p["std_stake"])
    stake = math.floor((min(desired, max_order, safe_budget, 5.0) + 1e-9) * 100.0) / 100.0
    if stake < min_stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"X6_{'strict' if is_strict else 'std'}_itm={itm_ratio:.2f}_ask={ask:.2f}",
        "metadata": {
            "tier": "strict" if is_strict else "std",
            "crossings": rstate["v15_crossings"],
            "itm_ratio": round(itm_ratio, 3),
            "edge": round(edge, 4),
        },
    }


def should_exit(context):
    """Hold to settlement unless a confirmed cross + collapse occurs."""
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    distance = context.get("distance")
    if side not in ("up", "down") or not _finite(distance):
        return None

    direction = 1.0 if side == "up" else -1.0
    state = context["state"]["round"]
    if float(distance) * direction > 0.0:
        state.pop("v15_cross_ms", None)
        return None

    price = context.get("price")
    if price is None:
        return None
    now_ms = price.now_ms
    armed_ms = state.setdefault("v15_cross_ms", now_ms)
    if (now_ms - armed_ms) / 1000.0 < float(p["cross_confirm_seconds"]):
        return None

    imp_5 = price.change(5)
    slope_15 = price.slope(15)
    continuing = (_finite(imp_5) and float(imp_5) * direction < 0) or (_finite(slope_15) and float(slope_15) * direction < 0)

    spot_view = context.get("spot")
    fair_sp = price.fair_spot(spot_view, window_seconds=60, min_samples=12, max_age_ms=2000) if (spot_view is not None and hasattr(price, "fair_spot")) else None
    target = context.get("target")
    spot_ok_to_exit = True
    if _finite(fair_sp) and _finite(target):
        spot_ok_to_exit = (float(fair_sp) - float(target)) * direction <= 0.0

    bid = context.get(side + "_bid")
    if continuing and spot_ok_to_exit and _finite(bid) and float(bid) <= float(p["cross_exit_max_bid"]):
        return "X6_confirmed_collapse_stop"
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
