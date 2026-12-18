# -*- coding: utf-8 -*-
"""E4.0_固定因子盘口
同系列大版本升级：固定权重融合定价、订单流、趋势与跳跃质量，只运行主动兑现阶段。
来源：L1.0_固定因子双阶段.py；尚未认定盈利。
"""
import math
import statistics

ENABLED = True

STRATEGY = {'name': 'E4.0_固定因子盘口',
 'mode': 'momentum',
 'allow_reentry': False,
 'stake': 1.4,
 'entry_start': 35,
 'entry_end': 170,
 'lookback': 15,
 'trend_lookback': 180,
 'min_speed': 0.0,
 'min_impulse': 0.0,
 'min_distance': 0.0,
 'min_entry_ask': 0.48,
 'max_entry_ask': 0.82,
 'max_spread': 0.02,
 'tp': None,
 'stop_loss': None,
 'exit_remaining': 10,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'continuous_lookback_seconds': 180,
 'min_clean_rounds': 0,
 'max_trades_per_round': 1,
 'max_round_spend': 2.0,
 'reentry_cooldown_seconds': 12.0,
 'min_stake': 1.0,
 'daily_safety_buffer': 0.5,
 'scalp_end': 170,
 'scalp_min_score': 0.28,
 'scalp_min_ask': 0.52,
 'scalp_max_spread': 0.01,
 'scalp_max_stake': 1.5,
 'scalp_tp_min': 0.08,
 'scalp_tp_ratio': 0.07,
 'scalp_trail_arm': 0.07,
 'scalp_trail_dd': 0.04,
 'scalp_stop_pnl': -0.18,
 'hold_start': 175,
 'hold_min_score': 0.35,
 'hold_min_ask': 0.55,
 'hold_min_edge': 0.04,
 'hold_max_stake': 2.0,
 'series': 'E',
 'category': '盘口/短线',
 'version': '4.0',
 'source_family': 'X8',
 'max_stake': 2.0,
 'slippage_buffer': 0.01,
 'depth_multiplier': 1.5,
 'validation_status': '候选，未通过盈利验收',
 'short_trade': True,
 'target_bid_gain': 0.08,
 'min_target_profit': 0.04,
 'family_principle': '盘口微观结构与主动兑现',
 'engine_revision': '固定权重融合定价、订单流、趋势与跳跃质量，只运行主动兑现阶段'}

_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _t5_cdf(x):
    """Exact closed-form CDF of Student-t (df=5)."""
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _jump_quality(price_view):
    pts = price_view.points(180)
    sampled = []
    last_ms = None
    for st, px in pts:
        if _finite(px) and (last_ms is None or st - last_ms >= 2000):
            sampled.append((int(st), float(px)))
            last_ms = int(st)
    if len(sampled) < 15:
        return 0.75
    inc = []
    for (t0, p0), (t1, p1) in zip(sampled, sampled[1:]):
        dt = (t1 - t0) / 1000.0
        if 0.5 <= dt <= 6.0:
            inc.append((p1 - p0) / math.sqrt(dt))
    if len(inc) < 12:
        return 0.75
    rv = sum(r * r for r in inc) / len(inc)
    bv = (math.pi / 2.0) * sum(abs(inc[i]) * abs(inc[i - 1]) for i in range(1, len(inc))) / (len(inc) - 1)
    if rv <= 1e-12:
        return 0.75
    jump_ratio = max(0.0, (rv - bv) / rv)
    return _clamp(1.0 - jump_ratio, 0.30, 1.0)


def _efficiency_trend(price_view):
    pts = price_view.points(120)
    if len(pts) < 20:
        return 0.0
    path = sum(abs(pts[i][1] - pts[i - 1][1]) for i in range(1, len(pts)))
    er = abs(pts[-1][1] - pts[0][1]) / path if path > 1e-9 else 0.0
    slope_60 = price_view.slope(60)
    if not _finite(slope_60) or slope_60 == 0:
        return 0.0
    return _clamp((1.0 if slope_60 > 0 else -1.0) * er, -1.0, 1.0)


def _fair_up_probability(context, sigma_eff, remaining):
    ref = float(context["reference"])
    target = float(context["target"])
    spot_price = context.get("spot_price")
    spot_view = context.get("spot")
    price_view = context["price"]
    fair_px = ref
    if _finite(spot_price) and spot_view is not None:
        pts = spot_view.points(60)
        diffs = []
        for st, sp in pts[::2]:
            if _finite(sp):
                rv = price_view.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(sp) - float(rv))
        if len(diffs) >= 5:
            fair_px = float(spot_price) - statistics.median(diffs)
    z = (fair_px - target) / (sigma_eff * math.sqrt(float(remaining)))
    return _t5_cdf(z * _SCALE_T5)


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else 5.0
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    price = context.get("price")
    book = context.get("book")
    fees = context.get("fees")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)) or remaining <= 12.0 or price is None or fees is None:
        return None

    rstate = context["state"]["round"]
    entries = int(rstate.get("x8_entries", 0))
    spent = float(rstate.get("x8_spent", 0.0))
    if entries >= int(p["max_trades_per_round"]):
        return None
    round_rem_budget = float(p["max_round_spend"]) - spent
    if round_rem_budget + 1e-9 < min_stake:
        return None

    last_exit = rstate.get("last_exit_elapsed")
    if last_exit is not None and (float(elapsed) - float(last_exit)) < float(p["reentry_cooldown_seconds"]):
        return None

    ua, ub = context.get("up_ask"), context.get("up_bid")
    if not _finite(ua) or not _finite(ub) or ua < ub:
        return None
    mid_up = 0.5 * (float(ua) + float(ub))

    rv_180 = price.realized_volatility(window_seconds=180, min_samples=20)
    rv_30 = price.realized_volatility(window_seconds=30, min_samples=8)
    valid_vols = [float(v) for v in (rv_180, rv_30) if _finite(v) and v > 0.05]
    if not valid_vols:
        return None
    sigma_eff = max(valid_vols)

    p_up = _fair_up_probability(context, sigma_eff, remaining)
    f_pricing = _clamp((p_up - mid_up) / 0.12, -1.0, 1.0)
    if book is not None:
        ofi_15 = book.order_flow_imbalance("up", window_seconds=15, normalized=True)
        obi = book.imbalance("up")
        f_flow = _clamp(0.65 * (float(ofi_15) if _finite(ofi_15) else 0.0) + 0.35 * (float(obi) if _finite(obi) else 0.0), -1.0, 1.0)
    else:
        f_flow = 0.0
    f_trend = _efficiency_trend(price)
    f_quality = _jump_quality(price)

    score = (0.45 * f_pricing + 0.25 * f_flow + 0.30 * f_trend) * f_quality
    side = "up" if score > 0 else "down"
    direction = 1.0 if side == "up" else -1.0
    p_side = p_up if side == "up" else (1.0 - p_up)

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None

    is_scalp = float(elapsed) <= float(p["scalp_end"])
    is_hold = float(elapsed) >= float(p["hold_start"])
    if not is_scalp and not is_hold:
        return None

    if is_scalp:
        if float(remaining) <= float(p["exit_remaining"]) + 10.0:
            return None
        if abs(score) < float(p["scalp_min_score"]):
            return None
        if not (float(p["scalp_min_ask"]) <= float(ask) <= float(p["max_entry_ask"])) or (float(ask) - float(bid)) > float(p["scalp_max_spread"]):
            return None
        be_prob = fees.break_even_probability(float(ask))
        if not _finite(be_prob) or be_prob >= 1.0 or (p_side - float(be_prob)) < -0.005:
            return None
        raw_stake = min_stake + (float(p["scalp_max_stake"]) - min_stake) * _clamp((abs(score) - 0.25) / 0.5, 0.0, 1.0)
        stake = round(min(float(p["scalp_max_stake"]), round_rem_budget, max_order, safe_budget), 2)
        stake = round(min(stake, raw_stake), 2)
        hold_flag = False
    else:
        if abs(score) < float(p["hold_min_score"]):
            return None
        spot_price = context.get("spot_price")
        if _finite(spot_price) and (float(spot_price) - float(target)) * direction <= 0:
            return None
        if not (float(p["hold_min_ask"]) <= float(ask) <= float(p["max_entry_ask"])) or (float(ask) - float(bid)) > float(p["max_spread"]):
            return None
        be_eff = fees.break_even_probability(min(0.99, float(ask) + 0.01))
        if not _finite(be_eff) or be_eff >= 1.0:
            return None
        edge = p_side - float(be_eff)
        if edge < float(p["hold_min_edge"]):
            return None
        raw_stake = min_stake + (float(p["hold_max_stake"]) - min_stake) * _clamp(edge / 0.12, 0.0, 1.0)
        stake = round(min(float(p["hold_max_stake"]), round_rem_budget, max_order, safe_budget, raw_stake), 2)
        hold_flag = True

    if stake < min_stake:
        return None
    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < 1.5 * stake:
        return None


    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": hold_flag,
        "reason": f"X8_{'hold' if hold_flag else 'scalp'}_sc={score:+.2f}_ask={ask:.2f}",
        "metadata": {
            "stage": "hold" if hold_flag else "scalp",
            "score": round(score, 4),
            "f_pricing": round(f_pricing, 3),
            "f_flow": round(f_flow, 3),
            "f_trend": round(f_trend, 3),
            "f_quality": round(f_quality, 3),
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
    elapsed = context.get("elapsed")
    age = position.get("age_seconds")
    dd = position.get("drawdown_from_peak")
    rstate = context.get("state", {}).get("round", {})

    def _mark_exit(reason):
        if _finite(elapsed):
            rstate["last_exit_elapsed"] = float(elapsed)
        return reason

    tp_target = max(float(p["scalp_tp_min"]), float(p["scalp_tp_ratio"]) * float(gross_cost))
    if _finite(net_profit) and float(net_profit) >= tp_target:
        return _mark_exit("X8_scalp_take_profit")

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["scalp_trail_arm"])
        and _finite(dd)
        and float(dd) >= float(p["scalp_trail_dd"])
    ):
        return _mark_exit("X8_scalp_trailing_lock")

    if _finite(net_profit) and float(net_profit) <= float(p["scalp_stop_pnl"]) and _finite(age) and float(age) >= 8.0:
        book = context.get("book")
        ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True) if book is not None else None
        direction = 1.0 if side == "up" else -1.0
        spot_view = context.get("spot")
        spot_chg5 = spot_view.change(5) if spot_view is not None else None
        if (_finite(ofi_10) and float(ofi_10) <= -0.20) or (_finite(spot_chg5) and float(spot_chg5) * direction < 0):
            return _mark_exit("X8_scalp_fast_stop")

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return _mark_exit("X8_pre_expiry_exit")

    return None

# Shared deterministic checks are inlined so each exported strategy is self-contained.
def _ab_fair_spot(context):
    sp, pv = context.get('spot'), context.get('price')
    current = context.get('spot_price')
    if sp is None or pv is None or not _finite(current):
        return None
    diffs = []
    last_second = None
    for stamp, value in sp.points(60):
        second = int(stamp)//1000
        if second == last_second:
            continue
        last_second = second
        ref = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(value) and _finite(ref):
            diffs.append(float(value)-float(ref))
    if len(diffs) < 15:
        return None
    ordered = sorted(diffs)
    n = len(ordered)
    median = ordered[n//2] if n%2 else (ordered[n//2-1]+ordered[n//2])/2
    return float(current)-median


def _ab_ready(context):
    p = context['params']
    if not (context.get('data_quality') or {}).get('ready', False):
        return False
    if context.get('position'):
        return False
    elapsed = context.get('elapsed')
    if not _finite(elapsed) or not p['entry_start'] <= elapsed <= p['entry_end']:
        return False
    sp = context.get('spot')
    if sp is None or not sp.has_continuous(p['continuous_lookback_seconds']):
        return False
    if not _finite(sp.at(0,max_age_seconds=3)):
        return False
    if _ab_fair_spot(context) is None:
        return False
    fees = context.get('fees')
    return fees is not None and _finite(getattr(fees, 'rate_bps', None))


def _ab_accept(context, decision):
    if decision is None:
        return None
    p = context['params']
    side = decision.get('side')
    if side not in ('up', 'down'):
        return None
    ask, bid, depth = (context.get(side+k) for k in ('_ask','_bid','_ask_size'))
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p['min_entry_ask'] <= ask <= p['max_entry_ask']:
        return None
    if ask-bid > p['max_spread']+1e-9:
        return None
    account = context.get('account') or {}
    cash, cap, risk = (account.get(k) for k in ('available_cash','max_order_usdt','daily_remaining_risk'))
    if not _finite(cash):
        return None
    limits = [float(cash), float(p['max_stake']), float(decision.get('amount', p['stake']))]
    if _finite(cap):
        limits.append(float(cap))
    if _finite(risk):
        limits.append(max(0.0,float(risk)-p['daily_safety_buffer']))
    # Floor instead of rounding above the account's remaining allowance.
    amount = math.floor((min(limits)+1e-9)*100)/100
    if amount < p['min_stake'] or depth*ask < p['depth_multiplier']*amount:
        return None
    decision = dict(decision, amount=amount)
    metadata = dict(decision.get('metadata') or {})
    if p.get('short_trade') and not decision.get('hold_to_settlement'):
        target_bid = metadata.get('target_bid')
        if not _finite(target_bid):
            target_bid = min(0.98,ask+p['target_bid_gain'])
            metadata['target_bid'] = target_bid
        effective_ask = ask+p['slippage_buffer']
        effective_bid = target_bid-p['slippage_buffer']
        if not 0 < effective_bid < 1 or effective_ask >= 1:
            return None
        shares = context['fees'].buy_net_shares(amount,effective_ask)
        if not _finite(shares):
            return None
        fee_per_share = context['fees'].rate_bps/10000*min(effective_bid,1-effective_bid)
        target_profit = shares*(effective_bid-fee_per_share)-amount
        if target_profit < p['min_target_profit']:
            return None
        metadata['target_profit_after_costs'] = round(target_profit,6)
    metadata['strategy_version'] = p['version']
    metadata['source_family'] = p['source_family']
    decision['metadata'] = metadata
    return decision


_ab_original_decide = decide


def decide(context):
    if not _ab_ready(context):
        return None
    # Original path screening may intentionally update state even without a signal.
    # Restore only if a proposed entry is rejected by the additional execution checks.
    state = context['state']['round']
    before = dict(state)
    decision = _ab_original_decide(context)
    accepted = _ab_accept(context,decision)
    if decision is not None and accepted is None:
        state.clear();state.update(before)
    return accepted


_major_base_decide = decide


def decide(context):
    decision=_major_base_decide(context)
    if decision is None:return None
    metadata=dict(decision.get('metadata') or {})
    if metadata.get('stage') != 'scalp':return None
    book=context.get('book')
    if book is None:return None
    ofi=book.order_flow_imbalance(decision['side'],window_seconds=10,normalized=True)
    if not _finite(ofi) or ofi<=0:return None
    decision=dict(decision)
    metadata.update(strategy_family=STRATEGY['series'],major_version=STRATEGY['version'],
                    engine_revision=STRATEGY['engine_revision'])
    decision['metadata']=metadata
    decision['reason']=STRATEGY['name']+' | '+str(decision.get('reason','signal'))
    return decision
