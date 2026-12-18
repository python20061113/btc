# -*- coding: utf-8 -*-
"""C5.0_报价错杀回归
同系列大版本升级：从标的反转切换为合约报价异常跌幅，双源估值解释后交易弹性回补。
来源：P1.0_错杀弹性回补.py；尚未认定盈利。
"""
import math
import statistics

ENABLED = True

STRATEGY = {'name': 'C5.0_报价错杀回归',
 'mode': 'momentum',
 'stake': 1.5,
 'entry_start': 30,
 'entry_end': 265,
 'lookback': 10,
 'trend_lookback': 120,
 'min_speed': 0.0,
 'min_impulse': 0.0,
 'min_distance': 0.0,
 'min_entry_ask': 0.2,
 'max_entry_ask': 0.78,
 'max_spread': 0.03,
 'tp': None,
 'stop_loss': None,
 'exit_remaining': 12,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'continuous_lookback_seconds': 120,
 'min_clean_rounds': 0,
 'min_ask_drop': 0.085,
 'min_abnormal_drop': 0.075,
 'reversion_target_ratio': 0.5,
 'depth_multiplier': 1.5,
 'fixed_stake': 1.5,
 'daily_safety_buffer': 0.5,
 'tp_net_usdt': 0.18,
 'abort_accel_sigma': 0.9,
 'max_hold_seconds': 18.0,
 'series': 'C',
 'category': '反转/回归',
 'version': '5.0',
 'source_family': 'Y5',
 'min_stake': 1.0,
 'max_stake': 2.0,
 'allow_reentry': False,
 'slippage_buffer': 0.01,
 'validation_status': '候选，未通过盈利验收',
 'short_trade': True,
 'target_bid_gain': 0.08,
 'min_target_profit': 0.04,
 'family_principle': '衰竭或错价后的均值回归',
 'engine_revision': '从标的反转切换为合约报价异常跌幅，双源估值解释后交易弹性回补'}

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
    fair=_ab_fair_spot(context)
    return (None,None) if fair is None else (fair,float(context['spot_price'])-fair)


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


def _model_up(px, target, sigma, rem):
    if not all(_finite(x) for x in (px, target, sigma, rem)) or sigma <= 0 or rem <= 0:
        return None
    z = (float(px) - float(target)) / (float(sigma) * math.sqrt(float(rem)))
    return _t5_cdf(z * _SCALE_T5)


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
        or remaining <= float(p["exit_remaining"]) + 10.0
        or price is None
        or spot_view is None
        or book is None
        or fees is None
    ):
        return None

    s_star, basis_med = _compute_s_star(context)
    if not _finite(s_star):
        return None

    sigma = _sigma_eff(price, spot_view)
    if not _finite(sigma):
        return None

    now_ms = price.now_ms
    snaps = book.snapshots(9)
    cand_snaps = [(st, feat) for st, feat in snaps if 3000 <= (now_ms - st) <= 8000]
    if not cand_snaps:
        return None

    p_spot_now = _model_up(s_star, target, sigma, remaining)
    p_ref_now = _model_up(ref, target, sigma, remaining)
    if p_spot_now is None or p_ref_now is None:
        return None

    spot_chg3 = spot_view.change(3)
    ref_chg3 = price.change(3)

    best_pick = None
    for side, direction in (("up", 1.0), ("down", -1.0)):
        if _finite(spot_chg3) and float(spot_chg3) * direction < -0.40 * sigma * math.sqrt(3.0):
            continue
        if _finite(ref_chg3) and float(ref_chg3) * direction < -0.40 * sigma * math.sqrt(3.0):
            continue

        ask = context.get(side + "_ask")
        bid = context.get(side + "_bid")
        ask_sz = context.get(side + "_ask_size")
        if not _finite(ask) or not _finite(bid) or ask < bid:
            continue
        if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
            continue
        if _finite(ask_sz) and float(ask_sz) * float(ask) < float(p["depth_multiplier"]) * stake:
            continue

        be_prob = fees.break_even_probability(float(ask))
        if not _finite(be_prob) or be_prob >= 1.0:
            continue

        best_prev = None
        for st_prev, feat in cand_snaps:
            ask_prev = feat.get(side + "_ask")
            if not _finite(ask_prev):
                continue
            d_ask = float(ask) - float(ask_prev)
            if d_ask > -float(p["min_ask_drop"]):
                continue
            ago_s = (now_ms - st_prev) / 1000.0
            sp_prev_raw = spot_view.value_at_ms(st_prev, max_age_ms=3000)
            rf_prev = price.value_at_ms(st_prev, max_age_ms=3000)
            if not _finite(sp_prev_raw) or not _finite(rf_prev):
                continue
            s_prev_star = float(sp_prev_raw) - basis_med
            rem_prev = float(remaining) + ago_s
            p_sp_prev = _model_up(s_prev_star, target, sigma, rem_prev)
            p_rf_prev = _model_up(rf_prev, target, sigma, rem_prev)
            if p_sp_prev is None or p_rf_prev is None:
                continue

            if side == "up":
                dp_model = min(p_spot_now - p_sp_prev, p_ref_now - p_rf_prev)
            else:
                dp_model = min((1.0 - p_spot_now) - (1.0 - p_sp_prev), (1.0 - p_ref_now) - (1.0 - p_rf_prev))

            abnormal_drop = (-d_ask) - max(0.0, -dp_model)
            if abnormal_drop >= float(p["min_abnormal_drop"]):
                if best_prev is None or abnormal_drop > best_prev["abnormal_drop"]:
                    best_prev = {"abnormal_drop": abnormal_drop, "d_ask": d_ask, "ask_prev": float(ask_prev)}

        if best_prev is not None:
            if best_pick is None or best_prev["abnormal_drop"] > best_pick["abnormal_drop"]:
                best_pick = {
                    "side": side,
                    "ask": float(ask),
                    "abnormal_drop": best_prev["abnormal_drop"],
                    "d_ask": best_prev["d_ask"],
                    "target_bid": min(0.95, float(ask) + float(p["reversion_target_ratio"]) * best_prev["abnormal_drop"]),
                }

    if best_pick is None:
        return None

    return {
        "side": best_pick["side"],
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y5_miskill_ab={best_pick['abnormal_drop']:.3f}_ask={best_pick['ask']:.2f}",
        "metadata": {
            "abnormal_drop": round(best_pick["abnormal_drop"], 4),
            "target_bid": round(best_pick["target_bid"], 4),
            "entry_s_star": round(s_star, 2),
            "entry_sigma": round(sigma, 3),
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
    meta = position.get("metadata") or {}

    bid = context.get(side + "_bid")
    target_bid = meta.get("target_bid")
    if _finite(bid) and _finite(target_bid) and float(bid) >= float(target_bid):
        if _finite(net_profit) and float(net_profit) > 0.02:
            return "Y5_half_reversion_tp"

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y5_elastic_take_profit"

    s_star, _ = _compute_s_star(context)
    entry_s_star = meta.get("entry_s_star")
    entry_sigma = meta.get("entry_sigma")
    if _finite(s_star) and _finite(entry_s_star) and _finite(entry_sigma) and _finite(age):
        thresh = float(p["abort_accel_sigma"]) * float(entry_sigma) * math.sqrt(max(3.0, float(age)))
        if (s_star - float(entry_s_star)) * direction <= -thresh:
            return "Y5_informed_flow_abort"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return "Y5_miskill_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y5_pre_expiry_exit"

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
    
    decision=dict(decision)
    metadata.update(strategy_family=STRATEGY['series'],major_version=STRATEGY['version'],
                    engine_revision=STRATEGY['engine_revision'])
    decision['metadata']=metadata
    decision['reason']=STRATEGY['name']+' | '+str(decision.get('reason','signal'))
    return decision
