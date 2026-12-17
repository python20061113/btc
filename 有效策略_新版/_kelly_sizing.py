# -*- coding: utf-8 -*-
"""Shared unified Quarter-Kelly sizing, fair-spot, volatility-ratio, and v13 screening helpers.

Underscore prefix ensures load_strategy_folder ignores this module as a standalone strategy.
Strategies import it via importlib.util.spec_from_file_location using Path(__file__).with_name.
"""
import math

SCALE_T4 = math.sqrt(2.0)
REF_BTC_PRICE = 55000.0


def price_scale(target, ref_price=REF_BTC_PRICE):
    """Dimensionless BTC price scaling factor relative to 55k baseline (bps-invariant across price regimes)."""
    if not finite(target) or float(target) <= 0.0:
        return 1.0
    return max(0.25, min(4.0, float(target) / float(ref_price)))


def t4_fair_floor_ok(context, side, ask, floor_edge=-0.025, high_ask_floor=-0.005, high_ask_cutoff=0.70, use_spot=True):
    """Verify physical Student-t(df=4) fair probability does not severely trail market break-even ask.

    Prevents constant-alpha pseudo-Kelly cores from overpaying in empirically overpriced ask zones (e.g., 0.70-0.80).
    """
    pv = context.get("price")
    fees = context.get("fees")
    ref = context.get("reference")
    target = context.get("target")
    rem = context.get("remaining")
    if pv is None or fees is None or not all(finite(v) for v in (ref, target, rem, ask)) or float(rem) <= 1.0:
        return True
    be = fees.break_even_probability(float(ask))
    if not finite(be):
        return False
    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=12)
    sig_cands = [float(v) for v in (rv180, rv60) if finite(v) and float(v) > 0.05]
    if not sig_cands:
        return True
    sigma = max(sig_cands)
    sgn = 1.0 if side == "up" else -1.0
    d_ref = (float(ref) - float(target)) * sgn
    dist = d_ref
    if use_spot:
        fsp = fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
        if finite(fsp):
            d_sp = (float(fsp) - float(target)) * sgn
            dist = min(d_ref, d_sp) if (d_ref > 0.0 and d_sp > 0.0) else 0.5 * (d_ref + d_sp)
    z = dist / (sigma * math.sqrt(float(rem)))
    p_t4 = t4_cdf(z * SCALE_T4)
    min_req = float(high_ask_floor) if float(ask) > float(high_ask_cutoff) else float(floor_edge)
    return (p_t4 - float(be)) >= min_req


def finite(value):
    """Return True if value is a finite real number (excluding bool)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def t4_cdf(x):
    """Closed-form Student-t(df=4) cumulative distribution function."""
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def bjt_hour(context):
    """Return Beijing Time (UTC+8) hour [0..23] for the current round start."""
    r = context.get("round") or {}
    st = r.get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if finite(st) else None


def fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000):
    """Return de-biased spot price using API v3 fast path with pure-Python fallback."""
    sp, pv = context.get("spot"), context.get("price")
    if sp is None or pv is None:
        return None
    if hasattr(pv, "fair_spot"):
        return pv.fair_spot(sp, window_seconds=window_seconds, min_samples=min_samples, max_age_ms=max_age_ms)
    current = context.get("spot_price")
    if not finite(current):
        return None
    diffs = []
    last_sec = None
    for stamp, val in sp.points(window_seconds):
        sec = int(stamp) // 1000
        if sec == last_sec:
            continue
        last_sec = sec
        ref = pv.value_at_ms(stamp, max_age_ms=max_age_ms)
        if finite(val) and finite(ref):
            diffs.append(float(val) - float(ref))
    if len(diffs) < min_samples:
        return None
    diffs.sort()
    n = len(diffs)
    med = diffs[n // 2] if n % 2 else 0.5 * (diffs[n // 2 - 1] + diffs[n // 2])
    return float(current) - med


def vol_ratio(pv, short_w=15, long_w=180):
    """Return short/long realized volatility ratio using API v3 fast path with fallback."""
    if pv is None:
        return None
    if hasattr(pv, "volatility_ratio"):
        return pv.volatility_ratio(short_window=short_w, long_window=long_w, short_min_samples=5, long_min_samples=20)
    rv_s = pv.realized_volatility(window_seconds=short_w, min_samples=5)
    rv_l = pv.realized_volatility(window_seconds=long_w, min_samples=20)
    if not finite(rv_s) or not finite(rv_l) or rv_l <= 0:
        return None
    return float(rv_s) / float(rv_l)


def kelly_stake(context, side, ask, p_win, params=None, depth_multiplier=None, require_positive_edge=False):
    """Compute true fractional Quarter-Kelly stake strictly bounded by bankroll and daily risk limits.

    Returns (amount, break_even_prob, edge, full_kelly_f) or None if rejected.
    """
    if not finite(ask) or not finite(p_win) or not (0.0 < float(ask) < 1.0):
        return None
    fees = context.get("fees")
    if fees is None:
        return None
    be = fees.break_even_probability(float(ask))
    if not finite(be) or not (0.0 < float(be) < 1.0):
        return None
    be = float(be)
    edge = float(p_win) - be
    if require_positive_edge and edge <= 0.0:
        return None

    f_star = max(0.0, edge / max(0.20, 1.0 - be))

    p = params if params is not None else (context.get("params") or {})
    acct = context.get("account") or {}
    avail = acct.get("available_cash")
    if not finite(avail):
        return None
    avail_f = float(avail)

    bankroll = min(avail_f, float(p.get("kelly_bankroll", 40.0)))
    kelly_frac = float(p.get("kelly_fraction", 0.25))
    min_stake = float(p.get("min_stake", 1.5))
    max_stake = float(p.get("max_stake", 3.0))

    raw = bankroll * kelly_frac * f_star
    desired = min(max_stake, max(min_stake, raw))

    limits = [desired, avail_f, max_stake]
    cap = acct.get("max_order_usdt")
    if finite(cap):
        limits.append(float(cap))
    rem_risk = acct.get("daily_remaining_risk")
    if finite(rem_risk):
        limits.append(max(0.0, float(rem_risk) - float(p.get("daily_safety_buffer", 0.5))))

    dm = depth_multiplier if depth_multiplier is not None else p.get("depth_multiplier", 1.2)
    depth = context.get(side + "_ask_size")
    if finite(depth):
        if float(depth) <= 0.0:
            return None
        if finite(dm) and float(dm) > 0.0:
            limits.append((float(depth) * float(ask)) / float(dm))

    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < min_stake:
        return None
    return amount, be, edge, f_star


def proportional_kelly_stake(context, side, ask, alpha, params=None, depth_multiplier=None):
    """Size by structural edge fraction alpha = (p_win - be)/(1 - be) with gentle high-ask skew discount.

    Prevents flat additive win-prob bumps from reverse-sizing high asks (0.78) larger than value asks (0.55).
    Returns (amount, break_even_prob, implied_edge, eff_alpha) or None if rejected.
    """
    if not finite(ask) or not finite(alpha) or not (0.0 < float(ask) < 1.0) or float(alpha) <= 0.0:
        return None
    fees = context.get("fees")
    if fees is None:
        return None
    be = fees.break_even_probability(float(ask))
    if not finite(be) or not (0.0 < float(be) < 1.0):
        return None
    be = float(be)

    # Gentle discount above 0.70 ask so 0.78-0.80 never sizes larger than 0.55 on equal structural edge
    skew_factor = 1.0 - 0.35 * max(0.0, float(ask) - 0.70) / 0.10
    eff_alpha = max(0.0, float(alpha) * max(0.50, skew_factor))
    p_win = min(0.95, be + eff_alpha * (1.0 - be))
    edge = p_win - be

    p = params if params is not None else (context.get("params") or {})
    acct = context.get("account") or {}
    avail = acct.get("available_cash")
    if not finite(avail):
        return None
    avail_f = float(avail)

    bankroll = min(avail_f, float(p.get("kelly_bankroll", 40.0)))
    kelly_frac = float(p.get("kelly_fraction", 0.25))
    min_stake = float(p.get("min_stake", 1.5))
    max_stake = float(p.get("max_stake", 3.0))

    raw = bankroll * kelly_frac * eff_alpha
    desired = min(max_stake, max(min_stake, raw))

    limits = [desired, avail_f, max_stake]
    cap = acct.get("max_order_usdt")
    if finite(cap):
        limits.append(float(cap))
    rem_risk = acct.get("daily_remaining_risk")
    if finite(rem_risk):
        limits.append(max(0.0, float(rem_risk) - float(p.get("daily_safety_buffer", 0.5))))

    dm = depth_multiplier if depth_multiplier is not None else p.get("depth_multiplier", 1.2)
    depth = context.get(side + "_ask_size")
    if finite(depth):
        if float(depth) <= 0.0:
            return None
        if finite(dm) and float(dm) > 0.0:
            limits.append((float(depth) * float(ask)) / float(dm))

    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < min_stake:
        return None
    return amount, be, edge, eff_alpha


def _sample_3s(points):
    sampled = []
    last_stamp = 0
    for stamp, price in points:
        if stamp - last_stamp >= 3000:
            sampled.append((stamp, price))
            last_stamp = stamp
    return sampled


def _strict_path_metrics(points, target, near_band, start_ms, screen_sec):
    crossings = [0, 0, 0]
    last_line_side = 0
    near_duration = 0.0
    previous_elapsed = None
    for stamp, price in _sample_3s(points):
        el = (stamp - start_ms) / 1000.0
        if el > screen_sec:
            break
        idx = 0 if el < 60.0 else 1 if el < 120.0 else 2
        distance = price - target
        line_side = 1 if distance >= 0.0 else -1
        if abs(distance) <= near_band and previous_elapsed is not None:
            near_duration += max(0.0, el - previous_elapsed)
        if last_line_side and line_side != last_line_side:
            crossings[idx] += 1
        last_line_side = line_side
        previous_elapsed = el
    return tuple(crossings), near_duration


def screen_v13(context, p, state_prefix="v13"):
    """Run and cache causal 150s v13 path-stability screen in round state.

    Returns {"sigma", "crossings", "near_duration"} on pass, or None if blocked/failed.
    """
    state = (context.get("state") or {}).get("round")
    if state is None:
        return None
    blk_key = f"{state_prefix}_blocked"
    scr_key = f"{state_prefix}_screened"
    if state.get(blk_key):
        return None

    sig_key = f"{state_prefix}_sigma"
    crs_key = f"{state_prefix}_crossings"
    nd_key = f"{state_prefix}_near_duration"

    if state.get(scr_key):
        return {
            "sigma": state[sig_key],
            "crossings": state[crs_key],
            "near_duration": state[nd_key],
        }

    elapsed = context.get("elapsed")
    target = context.get("target")
    pv = context.get("price")
    r_start = (context.get("round") or {}).get("start")
    if not all(finite(v) for v in (elapsed, target, r_start)) or pv is None:
        return None

    screen_sec = float(p.get("screen_seconds", 150.0))
    if float(elapsed) < screen_sec:
        return None

    start_ms = int(float(r_start) * 1000.0)
    cutoff_ms = start_ms + int(screen_sec * 1000.0)
    points = [
        (stamp, px)
        for stamp, px in pv.points(float(elapsed) + 1.0)
        if start_ms <= stamp <= cutoff_ms and finite(px)
    ]
    if len(points) < screen_sec * 0.80:
        state[blk_key] = True
        return None

    squared = 0.0
    steps = 0
    for (t0, x0), (t1, x1) in zip(points, points[1:]):
        sec = (t1 - t0) / 1000.0
        if 0.0 < sec <= 5.0:
            squared += (x1 - x0) ** 2 / sec
            steps += 1
    sigma = math.sqrt(squared / steps) if steps else 0.0
    sc = price_scale(target)
    max_sigma = p.get("max_screen_sigma", 6.5)
    if max_sigma is not None and sigma > float(max_sigma) * sc:
        state[blk_key] = True
        return None

    near_band = max(
        float(p.get("minimum_near_band", 8.0)) * sc,
        min(
            float(p.get("maximum_near_band", 30.0)) * sc,
            float(p.get("near_band_vol_multiple", 0.80)) * sigma * math.sqrt(10.0),
        ),
    )
    crossings, near_duration = _strict_path_metrics(points, float(target), near_band, start_ms, screen_sec)
    limits = (
        int(p.get("max_danger_1", 3)),
        int(p.get("max_danger_2", 2)),
        int(p.get("max_danger_3", 1)),
    )
    max_near_dur = float(p.get("max_near_duration", 30.0))
    if not (all(v <= lim for v, lim in zip(crossings, limits)) and near_duration <= max_near_dur):
        state[blk_key] = True
        return None

    state[scr_key] = True
    state[sig_key] = sigma
    state[crs_key] = crossings
    state[nd_key] = near_duration
    return {
        "sigma": sigma,
        "crossings": crossings,
        "near_duration": near_duration,
    }
