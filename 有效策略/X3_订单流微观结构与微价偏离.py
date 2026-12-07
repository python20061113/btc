# -*- coding: utf-8 -*-
"""X3_微观结构_OFI微价驱动（API v3）：盘口多窗订单流不平衡 + Microprice 偏离短线波段。

核心量化思路：
1. 纯微观结构驱动（hold_to_settlement=False）：不赌整局终值，专门捕捉盘口订单流与挂单失衡
   推动的短线盘口重定价价差。
2. 三重盘口共振：
   - 短期订单流 OFI_10 >= 0.25 且中期 OFI_30 >= 0.12（排除瞬时单帧撤挂假象）；
   - 盘口静态失衡 OBI = (bid_size - ask_size) / (bid_size + ask_size) >= 0.18；
   - 加权微价 Microprice > Midprice（买盘托单更厚，下一跳向上重定价概率更高）。
3. 防诱多校验：要求币安现货（优先）或预言机过去 10 秒变化同向非负，且按 Student-t (df=4)
   估值没有被严重高估（p_fair >= be_prob - 0.015）。
4. 主动退出闭环：净利达标止盈、峰值回撤移动止盈、订单流反转止损与到期前 12 秒平仓。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "X3_微观结构_OFI微价驱动",
    "mode": "momentum",
    "stake": 1.60,
    "entry_start": 60,
    "entry_end": 250,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.40,
    "max_entry_ask": 0.78,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 12,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    # 微观结构参数
    "min_book_snapshots": 6,
    "min_ofi_10": 0.25,
    "min_ofi_30": 0.12,
    "min_obi": 0.18,
    "min_val_buffer": -0.015,
    "max_stake": 2.50,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
    # 主动平仓参数
    "tp_min_usdt": 0.18,
    "tp_cost_ratio": 0.10,
    "trail_arm_usdt": 0.12,
    "trail_drawdown_usdt": 0.08,
    "ofi_stop_threshold": -0.30,
    "ofi_stop_min_age": 8.0,
    "ofi_stop_max_pnl": -0.10,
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


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["max_stake"])
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    book = context.get("book")
    fees = context.get("fees")
    if (
        not all(_finite(x) for x in (ref, target, remaining))
        or remaining <= float(p["exit_remaining"]) + 8.0
        or price is None
        or book is None
        or fees is None
    ):
        return None

    if len(book.snapshots(30)) < int(p["min_book_snapshots"]):
        return None

    sigma = price.realized_volatility(window_seconds=120, min_samples=15)
    if not _finite(sigma) or sigma <= 0.05:
        return None

    spot_view = context.get("spot")
    mom_10 = spot_view.change(10) if spot_view is not None else None
    if not _finite(mom_10):
        mom_10 = price.change(10)
    if not _finite(mom_10):
        return None

    z_ref = (float(ref) - float(target)) / (float(sigma) * math.sqrt(float(remaining)))
    p_up = _t4_cdf(z_ref * _SCALE_T4)

    best_pick = None
    for side, direction, p_fair in (("up", 1.0, p_up), ("down", -1.0, 1.0 - p_up)):
        if float(mom_10) * direction < 0.0:
            continue

        ask = context.get(side + "_ask")
        bid = context.get(side + "_bid")
        ask_sz = context.get(side + "_ask_size")
        bid_sz = context.get(side + "_bid_size")
        if not all(_finite(x) for x in (ask, bid, ask_sz, bid_sz)) or ask < bid:
            continue
        if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"]:
            continue
        if float(ask_sz) + float(bid_sz) <= 0:
            continue

        be_prob = fees.break_even_probability(float(ask))
        if not _finite(be_prob) or be_prob >= 1.0:
            continue
        if p_fair - float(be_prob) < float(p["min_val_buffer"]):
            continue

        ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        ofi_30 = book.order_flow_imbalance(side, window_seconds=30, normalized=True)
        obi = book.imbalance(side)
        if not all(_finite(x) for x in (ofi_10, ofi_30, obi)):
            continue
        if ofi_10 < float(p["min_ofi_10"]) or ofi_30 < float(p["min_ofi_30"]) or obi < float(p["min_obi"]):
            continue

        mid = 0.5 * (float(ask) + float(bid))
        micro = (float(bid) * float(ask_sz) + float(ask) * float(bid_sz)) / (float(bid_sz) + float(ask_sz))
        micro_edge = micro - mid
        if micro_edge <= 0:
            continue

        strength = min(1.0, 0.5 * float(ofi_10) + 0.3 * float(ofi_30) + 0.2 * float(obi))
        raw_stake = min_stake + (float(p["max_stake"]) - min_stake) * strength
        stake = round(min(float(p["max_stake"]), max_order, safe_budget, raw_stake), 2)
        if stake < min_stake:
            continue
        if float(ask_sz) * float(ask) < 1.5 * stake:
            continue

        if best_pick is None or strength > best_pick["strength"]:
            best_pick = {
                "side": side,
                "amount": stake,
                "strength": strength,
                "ofi_10": float(ofi_10),
                "ofi_30": float(ofi_30),
                "obi": float(obi),
                "micro_edge": micro_edge,
                "ask": float(ask),
            }

    if best_pick is None:
        return None

    return {
        "side": best_pick["side"],
        "amount": best_pick["amount"],
        "hold_to_settlement": False,
        "reason": f"X3_ofi={best_pick['ofi_10']:+.2f}_obi={best_pick['obi']:+.2f}_ask={best_pick['ask']:.2f}",
        "metadata": {
            "entry_ofi_10": round(best_pick["ofi_10"], 4),
            "entry_ofi_30": round(best_pick["ofi_30"], 4),
            "entry_obi": round(best_pick["obi"], 4),
            "micro_edge": round(best_pick["micro_edge"], 5),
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
    gross_cost = context.get("gross_cost") or position.get("cost") or 1.0
    remaining = context.get("remaining")
    age = position.get("age_seconds")
    dd = position.get("drawdown_from_peak")

    tp_target = max(float(p["tp_min_usdt"]), float(p["tp_cost_ratio"]) * float(gross_cost))
    if _finite(net_profit) and float(net_profit) >= tp_target:
        return "X3_ofi_take_profit"

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_drawdown_usdt"])
    ):
        return "X3_ofi_trailing_lock"

    book = context.get("book")
    if (
        book is not None
        and _finite(age)
        and float(age) >= float(p["ofi_stop_min_age"])
        and _finite(net_profit)
        and float(net_profit) <= float(p["ofi_stop_max_pnl"])
    ):
        ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        if _finite(ofi_10) and float(ofi_10) <= float(p["ofi_stop_threshold"]):
            return "X3_ofi_flow_reversal"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "X3_pre_expiry_exit"

    return None
