# -*- coding: utf-8 -*-
"""Y3_波动压缩_首破扩张（API v3）：窄幅压缩 × 第一次有效突破 × 赔率滞后。

核心量化思路：
1. 固定压缩箱体：使用当前时刻前 [t-33s, t-3s] 的现货高低点构建箱体（不把当前突破价计入箱体），
   并与前序 4 个互不重叠的 30 秒历史箱体比较宽度；仅当当前箱体宽度 <= 历史中位宽度的 0.70 倍、
   且去偏箱体位于目标价 K 内部或边缘时准备触发。
2. 首破即触发：去偏现货首次突破箱顶（或跌破箱底），且最近 3 秒净位移显著大于压缩期正常波动，
   不等回踩直接买入突破方向；每局仅交易首次突破。
3. 判断是否追晚：比对 4~7 秒前对应侧卖一，若盘口涨幅 <= 0.05 且仍位于 0.35~0.68 均衡偏早区才入场。
4. 短线退出：随买一上移移动锁利或止盈；若去偏现货重新跌回/涨回原箱体内，立即认定首破失败平仓。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Y3_波动压缩_首破扩张",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 45,
    "entry_end": 255,
    "lookback": 10,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
    "max_entry_ask": 0.68,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 12,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Y3 专属参数
    "max_compression_ratio": 0.70,
    "min_breakout_box_mult": 0.55,
    "min_breakout_vol_mult": 1.20,
    "max_k_margin_mult": 0.50,
    "max_ask_chase": 0.05,
    "depth_multiplier": 1.5,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.14,
    "trail_arm_usdt": 0.08,
    "trail_dd_usdt": 0.04,
    "stall_seconds": 35.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _estimate_basis_median(spot_view, price_view, window_seconds, fallback_basis):
    if spot_view is None or price_view is None:
        return float(fallback_basis) if _finite(fallback_basis) else None
    pts = spot_view.points(window_seconds)
    diffs = []
    for st, sp in pts[::2]:
        if not _finite(sp):
            continue
        rv = price_view.value_at_ms(st, max_age_ms=3000)
        if _finite(rv):
            diffs.append(float(sp) - float(rv))
    if len(diffs) >= 5:
        return statistics.median(diffs)
    return float(fallback_basis) if _finite(fallback_basis) else None


def _compute_s_star(context):
    spot_price = context.get("spot_price")
    if not _finite(spot_price):
        return None, None
    basis_med = _estimate_basis_median(
        context.get("spot"), context.get("price"), 60, context.get("spot_basis")
    )
    if not _finite(basis_med):
        return None, None
    return float(spot_price) - float(basis_med), float(basis_med)


def _box_stats(pts, start_ms, end_ms):
    vals = [float(px) for st, px in pts if start_ms <= st <= end_ms and _finite(px)]
    if len(vals) < 6:
        return None
    hi, lo = max(vals), min(vals)
    sq = 0.0
    sub = [(int(st), float(px)) for st, px in pts if start_ms <= st <= end_ms and _finite(px)]
    el = 0.0
    for (t0, p0), (t1, p1) in zip(sub, sub[1:]):
        dt = (t1 - t0) / 1000.0
        if 0 < dt <= 5.0:
            sq += (p1 - p0) ** 2
            el += dt
    sigma_box = math.sqrt(sq / el) if el > 0 else 0.0
    return lo, hi, hi - lo, sigma_box


def _pre_ask(book_view, side, now_ms, min_ago_ms=4000, max_ago_ms=7500):
    if book_view is None:
        return None
    for st, feat in reversed(book_view.snapshots(9)):
        age = now_ms - st
        if min_ago_ms <= age <= max_ago_ms:
            v = feat.get(side + "_ask")
            if _finite(v):
                return float(v)
    return None


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    rstate = context["state"]["round"]
    if rstate.get("y3_box_fired"):
        return None

    stake = float(p["fixed_stake"])
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    if _finite(rem_risk) and float(rem_risk) - float(p["daily_safety_buffer"]) + 1e-9 < stake:
        return None
    if _finite(avail_cash) and float(avail_cash) + 1e-9 < stake:
        return None
    if stake > max_order + 1e-9:
        return None

    remaining = context.get("remaining")
    target = context.get("target")
    price = context.get("price")
    spot_view = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if (
        not all(_finite(x) for x in (remaining, target))
        or remaining <= float(p["exit_remaining"]) + 12.0
        or price is None
        or spot_view is None
        or fees is None
    ):
        return None

    s_star, basis_med = _compute_s_star(context)
    if not _finite(s_star):
        return None

    now_ms = spot_view.now_ms
    pts = spot_view.points(185)
    cur_box = _box_stats(pts, now_ms - 33000, now_ms - 3000)
    if cur_box is None:
        return None
    box_lo_raw, box_hi_raw, box_width, sigma_box = cur_box
    if box_width <= 1e-6:
        return None

    prior_widths = []
    for k_win in range(1, 5):
        end_w = now_ms - 3000 - k_win * 30000
        start_w = end_w - 30000
        st_box = _box_stats(pts, start_w, end_w)
        if st_box is not None and st_box[2] > 0:
            prior_widths.append(st_box[2])
    if len(prior_widths) < 2:
        return None
    if box_width > float(p["max_compression_ratio"]) * statistics.median(prior_widths):
        return None

    box_lo_star = box_lo_raw - basis_med
    box_hi_star = box_hi_raw - basis_med
    k_price = float(target)
    margin = float(p["max_k_margin_mult"]) * box_width
    if not (box_lo_star - margin <= k_price <= box_hi_star + margin):
        return None

    spot_3s_raw = spot_view.at(3, max_age_seconds=5)
    chg_3 = spot_view.change(3)
    if not _finite(spot_3s_raw) or not _finite(chg_3):
        return None
    s_star_3s = float(spot_3s_raw) - basis_med
    min_disp = max(float(p["min_breakout_box_mult"]) * box_width, float(p["min_breakout_vol_mult"]) * sigma_box * math.sqrt(3.0))

    side = None
    if s_star > box_hi_star and s_star_3s <= box_hi_star and float(chg_3) >= min_disp:
        side = "up"
    elif s_star < box_lo_star and s_star_3s >= box_lo_star and float(chg_3) <= -min_disp:
        side = "down"
    if side is None:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None

    pre_ask = _pre_ask(book, side, price.now_ms)
    if _finite(pre_ask) and (float(ask) - float(pre_ask)) > float(p["max_ask_chase"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
        return None

    rstate["y3_box_fired"] = True
    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y3_box_break_w={box_width:.1f}_ask={ask:.2f}",
        "metadata": {
            "box_lo_star": round(box_lo_star, 2),
            "box_hi_star": round(box_hi_star, 2),
            "box_width": round(box_width, 2),
            "entry_ask": float(ask),
        },
    }


def should_exit(context):
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    if side not in ("up", "down"):
        return None

    net_profit = context.get("net_profit")
    peak_profit = context.get("peak_net_profit")
    dd = position.get("drawdown_from_peak")
    age = position.get("age_seconds")
    remaining = context.get("remaining")
    meta = position.get("metadata") or {}

    s_star, _ = _compute_s_star(context)
    box_lo = meta.get("box_lo_star")
    box_hi = meta.get("box_hi_star")
    if _finite(s_star) and _finite(box_lo) and _finite(box_hi):
        if (side == "up" and s_star <= float(box_hi)) or (side == "down" and s_star >= float(box_lo)):
            return "Y3_box_reentry_fail"

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y3_breakout_take_profit"

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return "Y3_breakout_trailing_lock"

    if _finite(age) and float(age) >= float(p["stall_seconds"]) and _finite(net_profit) and float(net_profit) <= 0.02:
        return "Y3_breakout_stall_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y3_pre_expiry_exit"

    return None
