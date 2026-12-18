# -*- coding: utf-8 -*-
"""Shared dimensionless path-stability factor (upgraded from v13) for X7 / M1 / Q4.

文件名以下划线开头，不会被策略加载器直接作为独立策略加载。
核心改进（相对旧版 v13）：
1. 彻底移除硬编码美元带宽（$8~$30），改用无量纲波动率带宽 near_band = k * sigma_eff * sqrt(min(elapsed, 150))；
2. 同时返回 3 秒降噪分段穿越次数 (d1, d2, d3)、贴线逗留占比 near_band_ratio、同侧占比 itm_ratio
   及综合稳态评分 stability_score ∈ [0, 1]，用于区分“单边稳态局”与“来回扫盘锯齿局”。
"""
import math


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def compute_path_stability(context, window_seconds=150.0, band_sigma_mult=0.35):
    """Return strictly causal dimensionless path stability metrics for the current round."""
    r_info = context.get("round") or {}
    r_start = r_info.get("start")
    target = context.get("target")
    elapsed = context.get("elapsed")
    price = context.get("price")
    spot = context.get("spot")
    if not all(_finite(x) for x in (r_start, target, elapsed)) or price is None or float(elapsed) < 30.0:
        return None

    # Use Chainlink reference for exact strike-crossing semantics (settlement source)
    start_ms = int(float(r_start) * 1000)
    span_s = min(float(elapsed), float(window_seconds))
    cutoff_ms = start_ms + int(span_s * 1000)
    raw_pts = [(int(st), float(px)) for st, px in price.points(float(elapsed) + 2.0) if start_ms <= st <= cutoff_ms and _finite(px)]
    if len(raw_pts) < max(8, int(span_s * 0.45)):
        return None

    # Estimate dimensionless volatility scale (prefer max of spot & reference)
    vols = [price.realized_volatility(window_seconds=180, min_samples=15)]
    if spot is not None:
        vols.append(spot.realized_volatility(window_seconds=120, min_samples=15))
    valid_v = [float(v) for v in vols if _finite(v) and float(v) > 0.05]
    if not valid_v:
        return None
    sigma_eff = max(valid_v)
    near_band = max(1e-6, float(band_sigma_mult) * sigma_eff * math.sqrt(max(10.0, span_s)))

    # 3-second denoised resampling
    filtered = []
    last_ms = -1
    for st, px in raw_pts:
        if last_ms < 0 or st - last_ms >= 3000:
            filtered.append((st, px))
            last_ms = st
    if len(filtered) < 6:
        return None

    tgt = float(target)
    cur_ref = float(raw_pts[-1][1])
    cur_dir = 1 if cur_ref > tgt else (-1 if cur_ref < tgt else 0)

    d1 = d2 = d3 = 0
    near_time = 0.0
    itm_time = 0.0
    covered = 0.0
    last_side = 0
    last_el = None

    for st, px in filtered:
        el = (st - start_ms) / 1000.0
        dist = px - tgt
        side = 1 if dist > 0 else (-1 if dist < 0 else last_side)
        if last_el is not None:
            dt = max(0.0, el - last_el)
            covered += dt
            if abs(dist) <= near_band:
                near_time += dt
            if cur_dir != 0 and dist * cur_dir > 0:
                itm_time += dt
        if last_side != 0 and side != 0 and side != last_side:
            if el < 60.0:
                d1 += 1
            elif el < 120.0:
                d2 += 1
            else:
                d3 += 1
        if side != 0:
            last_side = side
        last_el = el

    if covered <= 1e-6:
        return None
    near_ratio = min(1.0, near_time / covered)
    itm_ratio = min(1.0, itm_time / covered) if cur_dir != 0 else 0.5
    cross_total = d1 + d2 + d3

    # Composite stability score in [0, 1]
    c_pen = min(1.0, (0.12 * d1 + 0.22 * d2 + 0.35 * d3))
    n_pen = min(1.0, near_ratio / 0.50)
    score = max(0.0, min(1.0, 1.0 - 0.55 * c_pen - 0.30 * n_pen + 0.15 * (itm_ratio - 0.5)))

    is_choppy = bool(cross_total >= 5 or d3 >= 2 or near_ratio > 0.38 or score < 0.42)
    is_stable = bool(d1 <= 3 and d2 <= 2 and d3 <= 1 and near_ratio <= 0.25 and itm_ratio >= 0.72 and cur_dir != 0)
    return {
        "d1": d1,
        "d2": d2,
        "d3": d3,
        "crossings": cross_total,
        "near_band_ratio": near_ratio,
        "itm_ratio": itm_ratio,
        "stability_score": score,
        "is_choppy": is_choppy,
        "is_stable": is_stable,
        "near_band_usd": near_band,
        "sigma_eff": sigma_eff,
    }
