# -*- coding: utf-8 -*-
"""B6.5_稳态突破三核旗舰
完全不依赖 Q1 隐含偏离、纯正交三大物理价格/盘口引擎的三核旗舰：
1. 核心一（D5.0 时间加权箱体突破，155-205s，ask ∈ [0.48, 0.78]）：捕捉横盘收窄后真突破（原版 +14.1% ROI），提仓至 3.5-4.5U；
2. 核心二（B6.1/v13 前半程稳态单边，180-188s，ask ∈ [0.45, 0.78]）：捕捉前 150s 稳定贴线趋势，黄金区 [0.48, 0.72] 满配 4.0-4.5U；
3. 核心三（H2.1 尾盘高胜率狙击兜底，258-287s，ask ∈ [0.76, 0.91]）：前两核未成交时，尾盘高确定性 + OBI/OFI 收割 3.0-4.5U。
"""
import math

ENABLED = True

_SCALE_T4 = math.sqrt(2.0)

STRATEGY = {
    "name": "B6.5_稳态突破三核旗舰",
    "mode": "momentum",
    "stake": 3.5,
    "entry_start": 155,
    "entry_end": 287,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.45,
    "max_entry_ask": 0.91,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "screen_seconds": 150,
    "max_danger_1": 3,
    "max_danger_2": 2,
    "max_danger_3": 1,
    "max_near_duration": 30.0,
    "minimum_near_band": 8.0,
    "maximum_near_band": 30.0,
    "near_band_vol_multiple": 0.80,
    "max_screen_sigma": 6.5,
    "series": "B",
    "category": "趋势/路径",
    "version": "6.5",
    "source_family": "B6_Breakout_Triple_6.5",
    "min_stake": 1.5,
    "max_stake": 4.5,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.25,
    "family_principle": "箱体突破 + 路径稳态 + 尾盘狙击正交三核",
    "engine_revision": "无Q1独立三核(D5箱体突破 + B61路径稳态 + H21尾盘狙击)重仓持有到期",
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def _sample(points):
    sampled = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000:
            sampled.append((stamp, price))
            last_stamp = stamp
    return sampled


def _strict_path_metrics(points, target, near_band, start_ms):
    crossings = [0, 0, 0]
    last_line_side = 0
    near_duration = 0.0
    previous_elapsed = None
    for stamp, price in _sample(points):
        elapsed = (stamp - start_ms) / 1000.0
        if elapsed > 150:
            break
        index = 0 if elapsed < 60 else 1 if elapsed < 120 else 2
        distance = price - target
        line_side = 1 if distance >= 0 else -1
        if abs(distance) <= near_band and previous_elapsed is not None:
            near_duration += max(0.0, elapsed - previous_elapsed)
        if last_line_side and line_side != last_line_side:
            crossings[index] += 1
        last_line_side = line_side
        previous_elapsed = elapsed
    return tuple(crossings), near_duration


def _time_weighted_base(context, pv):
    start_ts = (context.get("round") or {}).get("start")
    if not _finite(start_ts):
        return None
    now_ms = (float(start_ts) + float(context["elapsed"])) * 1000.0
    begin, end = now_ms - 140000.0, now_ms - 20000.0
    anchor = pv.value_at_ms(begin, max_age_ms=1500)
    if not _finite(anchor):
        return None
    points = pv.points(140)
    if points is None:
        return None
    rows = [(begin, anchor)]
    for stamp, value in points:
        if not all(_finite(x) for x in (stamp, value)):
            return None
        if begin < stamp < end:
            if stamp <= rows[-1][0]:
                return None
            rows.append((stamp, value))
    if len(rows) < 30:
        return None
    high = max(value for _, value in rows)
    low = min(value for _, value in rows)
    weights, first, second = [], [], []
    for i, (stamp, value) in enumerate(rows):
        right = rows[i + 1][0] if i + 1 < len(rows) else end
        w = right - stamp
        if w <= 0:
            return None
        delta = value - anchor
        weights.append(w)
        first.append(w * delta)
        second.append(w * delta * delta)
    total = math.fsum(weights)
    mean_d = math.fsum(first) / total
    var = max(0.0, math.fsum(second) / total - mean_d * mean_d)
    return high, low, math.sqrt(var)


def _variance_ratio(pv, window_seconds=120):
    pts = pv.points(window_seconds)
    if len(pts) < 24:
        return None
    sampled = []
    last_t = None
    for ts, px in pts:
        if not _finite(px):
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
    return None if v1 <= 1e-9 else v5 / (5.0 * v1)


def _capped_stake(context, p, target_u):
    acct = context.get("account") or {}
    limits = [float(target_u), float(p["max_stake"])]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - float(p["daily_safety_buffer"])))
    return math.floor((min(limits) + 1e-9) * 100.0) / 100.0


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", True) or context.get("position"):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    target = context.get("target")
    ref = context.get("reference")
    if not all(_finite(v) for v in (el, rem, target, ref)) or rem < 12.0:
        return None
    if not p["entry_start"] <= el <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if pv is None or not pv.has_continuous(180):
        return None

    # Core 1: D5.0 Time-Weighted Box Breakout (155-205s)
    if 155.0 <= el <= 205.0:
        vr = _variance_ratio(pv, 120)
        if vr is not None and vr >= 1.15:
            base = _time_weighted_base(context, pv)
            if base is not None:
                high, low, std = base
                if high - low <= 52.0 and 0.5 <= std <= 16.0:
                    c15, c5 = pv.change(15), pv.change(5)
                    if _finite(c15) and _finite(c5):
                        side = None
                        if ref > high + 4.0 and ref > target + 8.0 and c15 >= 20.0 and c5 >= 2.0:
                            side = "up"
                        elif ref < low - 4.0 and ref < target - 8.0 and c15 <= -20.0 and c5 <= -2.0:
                            side = "down"
                        if side is not None:
                            ask = context.get(side + "_ask")
                            bid = context.get(side + "_bid")
                            depth = context.get(side + "_ask_size")
                            if all(_finite(v) for v in (ask, bid, depth)) and 0 < bid <= ask < 1:
                                if 0.48 <= ask <= 0.78 and (ask - bid) <= 0.03 + 1e-9:
                                    amt = _capped_stake(context, p, 4.2)
                                    if amt >= float(p["min_stake"]) and float(depth) * float(ask) >= float(p["depth_multiplier"]) * amt:
                                        return {
                                            "side": side,
                                            "amount": amt,
                                            "hold_to_settlement": True,
                                            "reason": f"B6.5_C1_brk_ask={ask:.2f}_u={amt:.2f}",
                                            "metadata": {"core": "D50"},
                                        }

    # Core 2: B6.1/v13 Strict Steady Path (180-188s)
    if 180.0 <= el <= 188.0:
        state = context["state"]["round"]
        if not state.get("b65_blocked"):
            if not state.get("b65_screened"):
                start_ms = int(context["round"]["start"] * 1000)
                cutoff_ms = start_ms + int(p["screen_seconds"] * 1000)
                points = [(st, pr) for st, pr in pv.points(el + 1) if start_ms <= st <= cutoff_ms]
                if len(points) < p["screen_seconds"] * 0.80:
                    state["b65_blocked"] = True
                else:
                    sq = 0.0
                    steps = 0
                    for (t0, x0), (t1, x1) in zip(points, points[1:]):
                        sec = (t1 - t0) / 1000.0
                        if 0 < sec <= 5:
                            sq += (x1 - x0) ** 2 / sec
                            steps += 1
                    sigma = math.sqrt(sq / steps) if steps else 0.0
                    if sigma <= 0.05 or sigma > float(p["max_screen_sigma"]):
                        state["b65_blocked"] = True
                    else:
                        near_band = max(p["minimum_near_band"], min(p["maximum_near_band"], p["near_band_vol_multiple"] * sigma * math.sqrt(10.0)))
                        crossings, near_dur = _strict_path_metrics(points, target, near_band, start_ms)
                        limits = (p["max_danger_1"], p["max_danger_2"], p["max_danger_3"])
                        if all(v <= lim for v, lim in zip(crossings, limits)) and near_dur <= p["max_near_duration"]:
                            state["b65_screened"] = True
                        else:
                            state["b65_blocked"] = True
            if state.get("b65_screened") and not state.get("b65_blocked"):
                dist = float(ref) - float(target)
                if dist != 0.0:
                    side = "up" if dist > 0.0 else "down"
                    direction = 1.0 if side == "up" else -1.0
                    sl60 = pv.slope(60)
                    if sl60 is not None and sl60 * direction >= 0.0:
                        ask = context.get(side + "_ask")
                        bid = context.get(side + "_bid")
                        depth = context.get(side + "_ask_size")
                        if all(_finite(v) for v in (ask, bid, depth)) and 0 < bid <= ask < 1:
                            if 0.45 <= ask <= 0.78 and (ask - bid) <= 0.03 + 1e-9:
                                if 0.48 <= ask <= 0.72:
                                    s_dyn = float(p["max_stake"])
                                else:
                                    taper = max(0.0, min(1.0, (0.78 - float(ask)) / 0.06)) if ask > 0.72 else 0.85
                                    s_dyn = 3.0 + (float(p["max_stake"]) - 3.0) * taper
                                amt = _capped_stake(context, p, s_dyn)
                                if amt >= float(p["min_stake"]) and float(depth) * float(ask) >= float(p["depth_multiplier"]) * amt:
                                    return {
                                        "side": side,
                                        "amount": amt,
                                        "hold_to_settlement": True,
                                        "reason": f"B6.5_C2_stdy_ask={ask:.2f}_u={amt:.2f}",
                                        "metadata": {"core": "B61"},
                                    }

    # Core 3: H2.1 Endgame Sniper Fallback (258-287s, ask <= 0.91)
    if 258.0 <= el <= 287.0 and sp is not None and book is not None and fees is not None and sp.has_continuous(60):
        fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=12, max_age_ms=2000)
        if _finite(fair_sp):
            d_ref = float(ref) - float(target)
            d_sp = float(fair_sp) - float(target)
            if d_ref * d_sp > 0.0:
                side = "up" if d_ref > 0.0 else "down"
                direction = 1.0 if side == "up" else -1.0
                chg3 = sp.change(3)
                if not (_finite(chg3) and float(chg3) * direction < -5.0):
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    depth = context.get(side + "_ask_size")
                    if all(_finite(v) for v in (ask, bid, depth)) and 0 < bid <= ask < 1:
                        if 0.76 <= ask <= 0.91 and (ask - bid) <= 0.03 + 1e-9:
                            obi = book.imbalance(side)
                            ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
                            if (_finite(obi) and float(obi) >= 0.15) or (_finite(ofi10) and float(ofi10) >= 0.10):
                                rv120 = pv.realized_volatility(window_seconds=120, min_samples=15)
                                rv30 = pv.realized_volatility(window_seconds=30, min_samples=8)
                                if _finite(rv120) and _finite(rv30):
                                    sigma = max(float(rv120), float(rv30))
                                    if 0.10 <= sigma <= 7.0:
                                        p_cons = _t4_cdf(min(abs(d_ref), abs(d_sp)) / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
                                        be = fees.break_even_probability(float(ask))
                                        if p_cons >= 0.91 and _finite(be) and (p_cons - float(be)) >= 0.015:
                                            edge = p_cons - float(be)
                                            kf = 0.25 * edge / max(0.06, 1.0 - float(be))
                                            s_dyn = 3.0 + (float(p["max_stake"]) - 3.0) * min(1.0, kf / 0.14)
                                            amt = _capped_stake(context, p, s_dyn)
                                            if amt >= float(p["min_stake"]) and float(depth) * float(ask) >= float(p["depth_multiplier"]) * amt:
                                                return {
                                                    "side": side,
                                                    "amount": amt,
                                                    "hold_to_settlement": True,
                                                    "reason": f"B6.5_C3_snp_p={p_cons:.3f}_u={amt:.2f}",
                                                    "metadata": {"core": "H21", "p_cons": round(p_cons, 4)},
                                                }
    return None
