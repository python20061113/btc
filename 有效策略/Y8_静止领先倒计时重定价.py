# -*- coding: utf-8 -*-
"""Y8_静止领先_倒计时重定价（API v3）：领先距离不缩 × 剩余时间递减 × 盘口 Theta 滞后。

核心量化思路：
1. 选择“领先但没涨”的稳态局（剩余 35~90 秒）：参考价 R 与去偏现货 S* 位于目标线 K 同侧，
   过去 12 秒领先距离基本稳定（0.85 * lead_12 <= lead <= 1.35 * lead_12），且短窗波动安静
   （rv_15 <= 0.90 * rv_120）。
2. 单独量出时间贡献（Theta）：固定当前领先距离与波动率，对比“当前时刻”与“再过 10 秒且价格不动”
   的校准 t5 模型概率差 theta_10s = p(lead, rem - 10) - p(lead, rem) >= 0.035。
3. 只买盘口没收走的时间价值：检查过去 6 秒倒计时已带来模型概率上升 >= 0.015，但合约卖一滞后
   （ask - ask_6s <= 0.005），且未来 10 秒预期概率高于盈亏平衡概率至少 0.03。
4. 退出：持有一个短倒计时窗口（最多 18 秒），盘口买一补价即卖；若领先距离缩水（<= 72%）或短窗
   波动突然放大（>= 1.6x 入场波动率），立即提前退出。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Y8_静止领先_倒计时重定价",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 210,
    "entry_end": 265,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.52,
    "max_entry_ask": 0.84,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 15,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    # Y8 专属参数
    "min_remaining": 35.0,
    "max_remaining": 90.0,
    "lead_stable_min_ratio": 0.85,
    "lead_stable_max_ratio": 1.35,
    "max_short_vol_ratio": 0.90,
    "min_theta_10s": 0.020,
    "min_past_theta_6s": 0.010,
    "max_past_ask_move": 0.005,
    "min_forward_edge": 0.03,
    "depth_multiplier": 1.5,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.06,
    "tp_bid_gain": 0.04,
    "lead_shrink_abort": 0.72,
    "vol_spike_abort": 1.60,
    "max_hold_seconds": 18.0,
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


def _p_lead(lead, sigma, rem):
    if lead <= 0 or sigma <= 0 or rem <= 0:
        return None
    z = lead / (sigma * math.sqrt(rem))
    return _t5_cdf(z * _SCALE_T5)


def _ask_at_ago(book_view, side, now_ms, min_ago_ms=4500, max_ago_ms=7500):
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
        or book is None
        or fees is None
    ):
        return None

    s_star, basis_med = _compute_s_star(context)
    if not _finite(s_star):
        return None

    k = float(target)
    r = float(ref)
    if s_star > k and r > k:
        side, direction = "up", 1.0
    elif s_star < k and r < k:
        side, direction = "down", -1.0
    else:
        return None

    lead = (s_star - k) * direction
    spot_12_raw = spot_view.at(12, max_age_seconds=5)
    if not _finite(spot_12_raw):
        return None
    lead_12 = ((float(spot_12_raw) - basis_med) - k) * direction
    if lead_12 <= 0:
        return None
    if not (float(p["lead_stable_min_ratio"]) * lead_12 <= lead <= float(p["lead_stable_max_ratio"]) * lead_12):
        return None

    rv_120 = max(
        price.realized_volatility(window_seconds=120, min_samples=15) or 0.0,
        spot_view.realized_volatility(window_seconds=120, min_samples=15) or 0.0,
    )
    rv_15 = spot_view.realized_volatility(window_seconds=15, min_samples=5)
    if rv_120 <= 0.05 or not _finite(rv_15) or float(rv_15) > float(p["max_short_vol_ratio"]) * rv_120:
        return None
    sigma = rv_120

    rem = float(remaining)
    p_now = _p_lead(lead, sigma, rem)
    p_plus10 = _p_lead(lead, sigma, rem - 10.0)
    p_past6 = _p_lead(lead, sigma, rem + 6.0)
    if p_now is None or p_plus10 is None or p_past6 is None:
        return None

    theta_10s = p_plus10 - p_now
    theta_past6 = p_now - p_past6
    if theta_10s < float(p["min_theta_10s"]) or theta_past6 < float(p["min_past_theta_6s"]):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None

    ask_6s = _ask_at_ago(book, side, price.now_ms)
    if not _finite(ask_6s) or (float(ask) - float(ask_6s)) > float(p["max_past_ask_move"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None
    if (p_plus10 - float(be_prob)) < float(p["min_forward_edge"]):
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y8_theta={theta_10s:.3f}_lead={lead:.1f}_ask={ask:.2f}",
        "metadata": {
            "theta_10s": round(theta_10s, 4),
            "entry_lead": round(lead, 2),
            "entry_sigma": round(sigma, 3),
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
    age = position.get("age_seconds")
    remaining = context.get("remaining")
    target = context.get("target")
    meta = position.get("metadata") or {}

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y8_theta_take_profit"

    bid = context.get(side + "_bid")
    entry_ask = meta.get("entry_ask")
    if _finite(bid) and _finite(entry_ask) and float(bid) >= float(entry_ask) + float(p["tp_bid_gain"]):
        if _finite(net_profit) and float(net_profit) > 0.02:
            return "Y8_theta_bid_follow_tp"

    s_star, _ = _compute_s_star(context)
    entry_lead = meta.get("entry_lead")
    if _finite(s_star) and _finite(target) and _finite(entry_lead):
        lead_now = (s_star - float(target)) * direction
        if lead_now <= 0.0 or lead_now <= float(p["lead_shrink_abort"]) * float(entry_lead):
            return "Y8_lead_shrank_abort"

    spot_view = context.get("spot")
    entry_sigma = meta.get("entry_sigma")
    if spot_view is not None and _finite(entry_sigma):
        rv_12 = spot_view.realized_volatility(window_seconds=12, min_samples=4)
        if _finite(rv_12) and float(rv_12) >= float(p["vol_spike_abort"]) * float(entry_sigma):
            return "Y8_vol_spike_abort"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return "Y8_theta_window_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y8_pre_expiry_exit"

    return None
