# -*- coding: utf-8 -*-
"""Y2_双源异侧_穿线抢跑（API v3）：币安去偏现货已穿线 × Chainlink 仍在旧侧 × 冷门合约尚未改价。

核心量化思路：
1. 事件定义（抓第一次异侧）：
   - 上穿（Up）：上一秒 S* <= K，当前 S* > K，且 Chainlink R < K；
   - 下穿（Down）：上一秒 S* >= K，当前 S* < K，且 Chainlink R > K。
   连续停在异侧只触发一次，不重复追同一价差。
2. 衡量穿线价值：分别用 S* 与 R 在单位方差校准 t5 分布下计算 Up 概率，要求模型概率差 >= 0.06
   且最近 3 秒去偏现货仍朝穿线方向推进。
3. 买尚未更新的一侧：对比 3~6 秒前盘口卖一，要求合约尚未大幅改价（ask - ask_pre <= 0.04），
   且卖一低于现货模型概率（留出价差空间）。
4. 短线兑现：买一补价至目标回补位（或净利达标）即卖，不用等预言机最终追上；若 S* 先撤回原侧则止损。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Y2_双源异侧_穿线抢跑",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 20,
    "entry_end": 270,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.25,
    "max_entry_ask": 0.72,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 12,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    # Y2 专属参数
    "min_prob_gap": 0.06,
    "max_book_drift": 0.04,
    "min_spot_model_edge": 0.02,
    "target_capture_ratio": 0.65,
    "depth_multiplier": 1.5,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.08,
    "max_hold_seconds": 25.0,
}

_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _t5_cdf(x):
    """Exact closed-form CDF of Student-t (df=5)."""
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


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


def _sigma_eff(price_view, spot_view):
    vols = []
    if price_view is not None:
        vols.append(price_view.realized_volatility(window_seconds=20, min_samples=6))
        vols.append(price_view.realized_volatility(window_seconds=120, min_samples=15))
    if spot_view is not None:
        vols.append(spot_view.realized_volatility(window_seconds=20, min_samples=6))
        vols.append(spot_view.realized_volatility(window_seconds=120, min_samples=15))
    valid = [float(v) for v in vols if _finite(v) and v > 0.05]
    return max(valid) if valid else None


def _pre_ask(book_view, side, now_ms, min_ago_ms=3000, max_ago_ms=6500):
    if book_view is None:
        return None
    snaps = book_view.snapshots(8)
    for st, feat in reversed(snaps):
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
    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    spot_view = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if not all(_finite(x) for x in (ref, target, remaining)) or price is None or spot_view is None or fees is None:
        return None

    s_star, basis_med = _compute_s_star(context)
    if not _finite(s_star):
        return None

    rstate = context["state"]["round"]
    prev_s_star = rstate.get("y2_prev_s_star")
    rstate["y2_prev_s_star"] = s_star
    if not _finite(prev_s_star):
        return None

    if remaining <= float(p["exit_remaining"]) + 10.0:
        return None

    k = float(target)
    r = float(ref)
    side = None
    direction = 0.0
    if prev_s_star <= k < s_star and r < k:
        side, direction = "up", 1.0
    elif prev_s_star >= k > s_star and r > k:
        side, direction = "down", -1.0
    if side is None:
        return None

    fired_sides = rstate.setdefault("y2_fired_sides", set())
    if side in fired_sides:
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

    chg_3 = spot_view.change(3)
    if not _finite(chg_3) or float(chg_3) * direction <= 0.0:
        return None

    sigma = _sigma_eff(price, spot_view)
    if not _finite(sigma):
        return None
    denom = sigma * math.sqrt(float(remaining))
    if denom <= 0:
        return None

    p_spot_up = _t5_cdf(((s_star - k) / denom) * _SCALE_T5)
    p_ref_up = _t5_cdf(((r - k) / denom) * _SCALE_T5)
    prob_gap = (p_spot_up - p_ref_up) * direction
    if prob_gap < float(p["min_prob_gap"]):
        return None

    p_spot_side = p_spot_up if side == "up" else (1.0 - p_spot_up)

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None
    if float(ask) > p_spot_side - float(p["min_spot_model_edge"]):
        return None

    pre_ask = _pre_ask(book, side, price.now_ms)
    if _finite(pre_ask) and (float(ask) - float(pre_ask)) > float(p["max_book_drift"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
        return None

    fired_sides.add(side)
    target_bid = min(0.95, float(ask) + float(p["target_capture_ratio"]) * prob_gap)

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y2_cross_gap={prob_gap:.3f}_ask={ask:.2f}",
        "metadata": {
            "prob_gap": round(prob_gap, 4),
            "target_bid": round(target_bid, 4),
            "entry_ask": float(ask),
            "basis_med": round(basis_med, 2),
        },
    }


def should_exit(context):
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    if side not in ("up", "down"):
        return None
    direction = 1.0 if side == "up" else -1.0

    net_profit = context.get("net_profit")
    age = position.get("age_seconds")
    remaining = context.get("remaining")
    target = context.get("target")
    meta = position.get("metadata") or {}

    s_star, _ = _compute_s_star(context)
    if _finite(s_star) and _finite(target) and (s_star - float(target)) * direction <= 0.0:
        return "Y2_spot_reverted_across_K"

    bid = context.get(side + "_bid")
    target_bid = meta.get("target_bid")
    if _finite(bid) and _finite(target_bid) and float(bid) >= float(target_bid):
        if _finite(net_profit) and float(net_profit) > 0.02:
            return "Y2_bid_repriced_tp"

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y2_cross_take_profit"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return "Y2_cross_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y2_pre_expiry_exit"

    return None
