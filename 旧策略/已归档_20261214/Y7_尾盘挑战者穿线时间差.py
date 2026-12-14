# -*- coding: utf-8 -*-
"""Y7_尾盘挑战者_穿线时间差（API v3）：剩余时间 × 逼近速度 × 冷门赔率上修（0.18~0.42 追近段）。

核心量化思路：
1. 专攻穿线前的冷门上修段（剩余 20~65 秒，卖一 0.18~0.42）：去偏现货 S* 与参考价 R 均仍处于目标线 K
   的落后侧（未穿线；已穿线归 Y2 处理），捕捉“靠近目标线带动的冷门买一重定价”。
2. 稳健到线时间估算 tau_hit：分别计算最近 3 秒和 8 秒现货向目标线 K 的逼近速度 v3 与 v8，
   取两者均朝 K 逼近时的较慢速度 v_eff = min(v3, v8)，得到 tau_hit = |K - S*| / v_eff，
   防止单帧跳价虚构过快逼近；要求 tau_hit < 0.50 * remaining 且 tau_hit <= 25s。
3. 冷门盘口尚未跟价：近 5 秒卖一涨幅 <= 0.08，仍处于低价赔率区。
4. 退出：冷门向均衡价靠拢（买一达到目标位或净利达标）即兑现，不赌最终必穿线赢下整局；
   若逼近速度消失导致连续 2 次估算 tau_hit 拉长或转向，立即平仓止损。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Y7_尾盘挑战者_穿线时间差",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 235,
    "entry_end": 280,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.18,
    "max_entry_ask": 0.42,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 8,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    # Y7 专属参数
    "min_remaining": 20.0,
    "max_remaining": 65.0,
    "max_tau_ratio": 0.35,
    "max_tau_seconds": 15.0,
    "max_dist_sigma": 0.60,
    "min_accel_ratio": 1.15,
    "max_ask_runup_5s": 0.08,
    "depth_multiplier": 1.5,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.20,
    "trail_arm_usdt": 0.14,
    "trail_dd_usdt": 0.06,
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


def _pre_ask_5s(book_view, side, now_ms):
    if book_view is None:
        return None
    for st, feat in reversed(book_view.snapshots(7)):
        if 3500 <= (now_ms - st) <= 6500:
            v = feat.get(side + "_ask")
            if _finite(v):
                return float(v)
    return None


def _estimate_tau(spot_view, s_star, k, direction):
    """Conservative hit-time estimate using slower of 3s and 8s approach speeds."""
    dist = (k - s_star) * direction
    if dist <= 0:
        return 0.0
    c3 = spot_view.change(3)
    c8 = spot_view.change(8)
    if not _finite(c3) or not _finite(c8):
        return None
    v3 = (float(c3) * direction) / 3.0
    v8 = (float(c8) * direction) / 8.0
    if v3 <= 0.0 or v8 <= 0.0:
        return None
    v_eff = min(v3, v8)
    return dist / v_eff


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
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

    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    spot_view = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if (
        not all(_finite(x) for x in (ref, target, remaining))
        or not (float(p["min_remaining"]) <= float(remaining) <= float(p["max_remaining"]))
        or price is None
        or spot_view is None
        or fees is None
    ):
        return None

    s_star, _ = _compute_s_star(context)
    if not _finite(s_star):
        return None

    k = float(target)
    r = float(ref)
    if s_star < k and r < k:
        side, direction = "up", 1.0
    elif s_star > k and r > k:
        side, direction = "down", -1.0
    else:
        return None

    sigma = price.realized_volatility(window_seconds=60, min_samples=10)
    if not _finite(sigma) or float(sigma) <= 0.05:
        return None
    if abs(k - s_star) > float(p["max_dist_sigma"]) * float(sigma) * math.sqrt(float(remaining)):
        return None

    d3 = spot_view.change(3)
    d8 = spot_view.change(8)
    if not _finite(d3) or not _finite(d8):
        return None
    v3, v8 = float(d3) * direction / 3.0, float(d8) * direction / 8.0
    if v3 <= 0.0 or v8 <= 0.0 or v3 < float(p["min_accel_ratio"]) * v8:
        return None

    tau_hit = _estimate_tau(spot_view, s_star, k, direction)
    if tau_hit is None or tau_hit <= 0.0:
        return None
    if tau_hit >= float(p["max_tau_ratio"]) * float(remaining) or tau_hit > float(p["max_tau_seconds"]):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None

    pre_ask = _pre_ask_5s(book, side, price.now_ms)
    if _finite(pre_ask) and (float(ask) - float(pre_ask)) > float(p["max_ask_runup_5s"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
        return None

    target_bid = min(0.55, max(float(ask) + 0.10, 0.42))
    rstate = context["state"]["round"]
    rstate["y7_prev_tau"] = tau_hit
    rstate["y7_stall_count"] = 0

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y7_challenger_tau={tau_hit:.1f}s_ask={ask:.2f}",
        "metadata": {
            "entry_tau": round(tau_hit, 2),
            "target_bid": round(target_bid, 4),
            "entry_ask": float(ask),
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
    peak_profit = context.get("peak_net_profit")
    dd = position.get("drawdown_from_peak")
    remaining = context.get("remaining")
    target = context.get("target")
    meta = position.get("metadata") or {}

    bid = context.get(side + "_bid")
    target_bid = meta.get("target_bid")
    if _finite(bid) and _finite(target_bid) and float(bid) >= float(target_bid):
        if _finite(net_profit) and float(net_profit) > 0.04:
            return "Y7_near_even_repriced_tp"

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y7_challenger_take_profit"

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return "Y7_challenger_trailing_lock"

    s_star, _ = _compute_s_star(context)
    spot_view = context.get("spot")
    if _finite(s_star) and _finite(target) and spot_view is not None:
        # 若已过线并有盈利可交由止盈或继续观察；未过线则跟踪 tau_hit 是否恶化
        if (float(target) - s_star) * direction > 0.0:
            rstate = context.get("state", {}).get("round", {})
            tau_now = _estimate_tau(spot_view, s_star, float(target), direction)
            prev_tau = rstate.get("y7_prev_tau", meta.get("entry_tau"))
            if tau_now is None or (_finite(prev_tau) and tau_now > float(prev_tau) * 1.05):
                rstate["y7_stall_count"] = int(rstate.get("y7_stall_count", 0)) + 1
            else:
                rstate["y7_stall_count"] = 0
                rstate["y7_prev_tau"] = tau_now
            if int(rstate.get("y7_stall_count", 0)) >= 2:
                return "Y7_approach_stalled_abort"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y7_pre_expiry_exit"

    return None
