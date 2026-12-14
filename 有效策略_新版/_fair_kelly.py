# -*- coding: utf-8 -*-
"""Unified fair fractional-Kelly sizing & no-tail-end-taker guard for 有效策略_新版.

文件名以下划线开头，不会被策略加载器直接作为独立策略加载。
设计目标：
1. 尾盘不吃单：所有 Taker 策略统一在 elapsed <= 265s 且 remaining >= 35.0s 前完成入场，
   彻底避开最后 35 秒预言机结算操纵与极端毒流窗口；
2. 公平统一凯利：所有策略共用完全相同的 1/4 凯利公式与资金尺：
      kelly_f = 0.25 * max(0, edge) / max(0.08, 1 - be)
      desired = clamp(kelly_f * 40.0 * cap_mult, 1.00, 4.00)
   - 若策略自身已输出校准概率或边际（metadata 中的 edge/ev/p_t4/p_cons/p_side/pi_t/prob/pred），直接采用；
   - 若策略为纯路径/突破/偏离信号未显式给概率，则使用统一的无漂移双源去偏 Student-t4 保守概率估算 edge；
   - 严格受 available_cash、max_order_usdt、daily_remaining_risk - 0.50、L1 盘口深度约束，
     并向下取整到 0.01U（绝不超额触发风控拒单），同时保证 >= 1.00U（真金盘合规下限）。
"""
from __future__ import annotations

import math

MAX_TAKER_ENTRY_END = 265.0
MIN_TAKER_REMAINING = 35.0
UNIFIED_KELLY_FRACTION = 0.25
UNIFIED_KELLY_BANKROLL = 40.0
UNIFIED_MIN_STAKE = 1.0
UNIFIED_MAX_STAKE = 4.0
UNIFIED_DAILY_SAFETY_BUFFER = 0.5
UNIFIED_DEPTH_MULTIPLIER = 1.25

_SCALE_T4 = math.sqrt(2.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def _fair_spot(context):
    pv = context.get("price")
    sp = context.get("spot")
    if pv is None or sp is None:
        return None
    if hasattr(pv, "fair_spot"):
        val = pv.fair_spot(sp, window_seconds=60, min_samples=12, max_age_ms=2000)
        if _finite(val):
            return float(val)
    current = context.get("spot_price")
    if not _finite(current):
        return None
    diffs = []
    last_sec = None
    for stamp, val in sp.points(60):
        sec = int(stamp) // 1000
        if sec == last_sec:
            continue
        last_sec = sec
        rv = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(val) and _finite(rv):
            diffs.append(float(val) - float(rv))
    if len(diffs) < 10:
        return None
    diffs.sort()
    n = len(diffs)
    med = diffs[n // 2] if n % 2 else 0.5 * (diffs[n // 2 - 1] + diffs[n // 2])
    return float(current) - med


def estimate_t4_edge(context, side, ask):
    """Strictly causal dual-source debiased Student-t4 edge estimate."""
    ref = context.get("reference")
    target = context.get("target")
    rem = context.get("remaining")
    pv = context.get("price")
    fees = context.get("fees")
    if not all(_finite(x) for x in (ref, target, rem, ask)) or rem <= 0.0 or pv is None or fees is None:
        return None, None
    be = fees.break_even_probability(float(ask))
    if not _finite(be) or be >= 1.0:
        return None, None
    direction = 1.0 if side == "up" else -1.0
    d_ref = direction * (float(ref) - float(target))
    fair_sp = _fair_spot(context)
    if _finite(fair_sp):
        d_sp = direction * (float(fair_sp) - float(target))
        if d_ref > 0.0 and d_sp > 0.0:
            signed_dist = min(d_ref, d_sp)
        elif d_ref < 0.0 and d_sp < 0.0:
            signed_dist = max(d_ref, d_sp)
        else:
            signed_dist = 0.5 * (d_ref + d_sp)
    else:
        signed_dist = d_ref

    vols = [
        pv.realized_volatility(window_seconds=180, min_samples=15),
        pv.realized_volatility(window_seconds=60, min_samples=10),
    ]
    valid_v = [float(v) for v in vols if _finite(v) and float(v) > 0.05]
    if not valid_v:
        return 0.0, float(be)
    sigma = max(valid_v)
    z = signed_dist / (sigma * math.sqrt(float(rem)))
    p_t4 = _t4_cdf(z * _SCALE_T4)
    return max(0.0, p_t4 - float(be)), float(be)


def compute_fair_kelly_amount(
    context,
    side,
    ask,
    edge=None,
    p_win=None,
    be=None,
    p=None,
    depth=None,
    cap_mult=1.0,
    is_maker=False,
):
    """Return (amount, kelly_f, used_edge) under unified fair 1/4-Kelly & no-tail-taker rules."""
    p = p if p is not None else (context.get("params") or {})
    elapsed = context.get("elapsed")
    rem = context.get("remaining")
    if not is_maker:
        max_ee = min(MAX_TAKER_ENTRY_END, float(p.get("entry_end", MAX_TAKER_ENTRY_END)))
        if not _finite(elapsed) or not _finite(rem):
            return None
        if float(elapsed) > max_ee + 1e-9 or float(rem) < MIN_TAKER_REMAINING - 1e-9:
            return None

    bid = context.get(side + "_bid")
    if depth is None:
        depth = context.get(side + "_ask_size")
    if not all(_finite(x) for x in (ask, bid)) or not (0.0 < float(bid) <= float(ask) < 1.0):
        return None
    max_spread = p.get("max_spread")
    if _finite(max_spread) and (float(ask) - float(bid)) > float(max_spread) + 1e-9:
        return None

    fees = context.get("fees")
    if not _finite(be):
        if fees is not None:
            be = fees.break_even_probability(float(ask))
        else:
            be = float(ask)
    if not _finite(be) or float(be) >= 0.995:
        return None
    be = float(be)

    if _finite(edge):
        used_edge = max(0.0, float(edge))
    elif _finite(p_win):
        used_edge = max(0.0, float(p_win) - be)
    else:
        est_edge, est_be = estimate_t4_edge(context, side, float(ask))
        used_edge = max(0.0, float(est_edge)) if _finite(est_edge) else 0.0
        if _finite(est_be):
            be = float(est_be)

    kf = float(p.get("kelly_fraction", UNIFIED_KELLY_FRACTION))
    kb = float(p.get("kelly_bankroll", UNIFIED_KELLY_BANKROLL))
    min_s = max(UNIFIED_MIN_STAKE, float(p.get("min_stake", UNIFIED_MIN_STAKE)))
    max_s = min(UNIFIED_MAX_STAKE, float(p.get("max_stake", UNIFIED_MAX_STAKE)))
    if max_s < min_s:
        max_s = min_s
    buf = float(p.get("daily_safety_buffer", UNIFIED_DAILY_SAFETY_BUFFER))
    depth_mult = max(1.2, float(p.get("depth_multiplier", UNIFIED_DEPTH_MULTIPLIER)))

    kelly_f = kf * used_edge / max(0.08, 1.0 - be)
    desired = max(min_s, min(max_s, kelly_f * kb * float(cap_mult)))

    acct = context.get("account") or {}
    limits = [desired, max_s]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - buf))
    if _finite(depth) and float(depth) > 0.0:
        limits.append(float(depth) * float(ask) / depth_mult)

    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < min_s:
        return None
    return amount, kelly_f, used_edge


def wrap_fair_strategy(base_decide, strategy_dict=None):
    """Wrap a strategy decide() with unified no-tail-end-taker guard + fair 1/4-Kelly sizing."""
    def _wrapped(context):
        p = context.get("params") or strategy_dict or {}
        elapsed = context.get("elapsed")
        rem = context.get("remaining")
        max_ee = min(MAX_TAKER_ENTRY_END, float(p.get("entry_end", MAX_TAKER_ENTRY_END)))
        if not _finite(elapsed) or not _finite(rem):
            return None
        if float(elapsed) > max_ee + 1e-9 or float(rem) < MIN_TAKER_REMAINING - 1e-9:
            return None

        rstate = (context.get("state") or {}).get("round")
        before = dict(rstate) if isinstance(rstate, dict) else None

        decision = base_decide(context)
        if decision is None or not isinstance(decision, dict):
            return None

        side = decision.get("side")
        if side not in ("up", "down"):
            return None
        is_maker = str(decision.get("order_type") or "").lower() == "limit_post_only"
        ask = context.get(side + "_ask")
        depth = context.get(side + "_ask_size")
        if not _finite(ask):
            if before is not None:
                rstate.clear()
                rstate.update(before)
            return None

        meta = dict(decision.get("metadata") or {})
        edge_val = None
        for k in ("edge", "ev"):
            if _finite(meta.get(k)):
                edge_val = float(meta[k])
                break
        p_win = None
        if edge_val is None:
            for k in ("p_t4", "p_cons", "p_side", "p_fair", "pi_t", "prob", "pred"):
                if _finite(meta.get(k)):
                    p_win = float(meta[k])
                    break
        be_val = float(meta["be_eff"]) if _finite(meta.get("be_eff")) else (
            float(meta["be_prob"]) if _finite(meta.get("be_prob")) else None
        )

        # Preserve explicit US-session defensive scaling if strategy set cap_mult in metadata
        cap_mult = float(meta.get("cap_mult", 1.0)) if _finite(meta.get("cap_mult")) else 1.0
        sized = compute_fair_kelly_amount(
            context,
            side=side,
            ask=float(ask),
            edge=edge_val,
            p_win=p_win,
            be=be_val,
            p=p,
            depth=depth,
            cap_mult=cap_mult,
            is_maker=is_maker,
        )
        if sized is None:
            if before is not None:
                rstate.clear()
                rstate.update(before)
            return None

        amount, kelly_f, used_edge = sized
        out = dict(decision)
        out["amount"] = amount
        meta["kelly_f"] = round(kelly_f, 4)
        meta["kelly_edge"] = round(used_edge, 4)
        meta["unified_kelly"] = True
        out["metadata"] = meta
        return out

    return _wrapped
