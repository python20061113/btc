# -*- coding: utf-8 -*-
"""A2.0_跳跃分解定价
同系列大版本升级：用总方差/双幂变差分解与厚尾终值分布替代单纯现货领先估值。
来源：H1.0_跳跃过滤厚尾定价.py；尚未认定盈利。
"""
import math

ENABLED = True

STRATEGY = {'name': 'A2.0_跳跃分解定价',
 'mode': 'momentum',
 'stake': 2.0,
 'entry_start': 120,
 'entry_end': 265,
 'lookback': 15,
 'trend_lookback': 180,
 'min_speed': 0.0,
 'min_impulse': 0.0,
 'min_distance': 0.0,
 'min_entry_ask': 0.45,
 'max_entry_ask': 0.82,
 'max_spread': 0.02,
 'tp': None,
 'stop_loss': None,
 'exit_remaining': 3,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'continuous_lookback_seconds': 180,
 'min_clean_rounds': 0,
 'bv_window': 180,
 'sample_step_ms': 2000,
 'max_jump_ratio': 0.3,
 'slippage_buffer': 0.015,
 'min_edge': 0.05,
 'min_ofi': -0.25,
 'kelly_fraction': 0.25,
 'kelly_bankroll': 40.0,
 'max_stake': 4.0,
 'min_stake': 1.0,
 'daily_safety_buffer': 0.5,
 'series': 'A',
 'category': '定价/现货',
 'version': '2.0',
 'source_family': 'X2',
 'allow_reentry': False,
 'depth_multiplier': 1.5,
 'validation_status': '候选，未通过盈利验收',
 'family_principle': '终值概率与可成交价格偏离',
 'engine_revision': '用总方差/双幂变差分解与厚尾终值分布替代单纯现货领先估值'}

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


def _bipower_metrics(price_view, window_seconds, step_ms):
    """Compute per-second RV, BV, continuous sigma, and jump ratio on ~2s grid."""
    pts = price_view.points(window_seconds)
    if len(pts) < 20:
        return None
    sampled = []
    last_ms = None
    for stamp_ms, val in pts:
        if not _finite(val):
            continue
        if last_ms is None or stamp_ms - last_ms >= step_ms:
            sampled.append((int(stamp_ms), float(val)))
            last_ms = int(stamp_ms)
    if len(sampled) < 15:
        return None

    inc = []
    total_dt = 0.0
    for (t0, p0), (t1, p1) in zip(sampled, sampled[1:]):
        dt = (t1 - t0) / 1000.0
        if 0.5 <= dt <= 6.0:
            inc.append((p1 - p0) / math.sqrt(dt))
            total_dt += dt
    if len(inc) < 12 or total_dt <= 0:
        return None

    n = len(inc)
    rv_per_s = sum(r * r for r in inc) / n
    bv_per_s = (math.pi / 2.0) * sum(abs(inc[i]) * abs(inc[i - 1]) for i in range(1, n)) / (n - 1)
    if rv_per_s <= 1e-12:
        return None
    jump_ratio = max(0.0, (rv_per_s - bv_per_s) / rv_per_s)
    sigma_c = math.sqrt(max(bv_per_s, 1e-12))
    return sigma_c, jump_ratio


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
    fees = context.get("fees")
    book = context.get("book")
    if not all(_finite(x) for x in (ref, target, remaining)) or remaining < 35.0 or price is None or fees is None:
        return None

    metrics = _bipower_metrics(price, int(p["bv_window"]), int(p["sample_step_ms"]))
    if metrics is None:
        return None
    sigma_c, jump_ratio = metrics
    if jump_ratio > float(p["max_jump_ratio"]):
        return None

    rv_60 = price.realized_volatility(window_seconds=60, min_samples=10)
    if _finite(rv_60):
        sigma_eff = max(sigma_c, 0.85 * float(rv_60))
    else:
        sigma_eff = sigma_c
    if sigma_eff <= 0.05:
        return None

    slope_30 = price.slope(30)
    if _finite(slope_30):
        capped_slope = max(-0.5 * sigma_eff, min(0.5 * sigma_eff, float(slope_30)))
        drift = capped_slope * min(float(remaining), 20.0) * 0.35
    else:
        drift = 0.0

    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None
    z_adj = (float(ref) + drift - float(target)) / denom
    p_up = _t4_cdf(z_adj * _SCALE_T4)

    side = "up" if p_up >= 0.5 else "down"
    p_side = p_up if side == "up" else (1.0 - p_up)
    direction = 1.0 if side == "up" else -1.0

    spot_price = context.get("spot_price")
    if _finite(spot_price):
        if (float(spot_price) - float(target)) * direction < -0.25 * denom:
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or not (0.0 < bid <= ask < 1.0):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"] + 1e-9:
        return None

    if book is not None:
        ofi_15 = book.order_flow_imbalance(side, window_seconds=15, normalized=True)
        if _finite(ofi_15) and float(ofi_15) < float(p["min_ofi"]):
            return None
    else:
        ofi_15 = None

    eff_ask = min(0.99, float(ask) + float(p["slippage_buffer"]))
    be_eff = fees.break_even_probability(eff_ask)
    if not _finite(be_eff) or be_eff >= 1.0:
        return None

    edge = p_side - float(be_eff)
    if edge < float(p["min_edge"]):
        return None

    kelly_f = float(p["kelly_fraction"]) * edge / max(0.08, 1.0 - float(be_eff))
    raw_stake = max(min_stake, kelly_f * float(p["kelly_bankroll"]) * max(0.5, 1.0 - 0.5 * jump_ratio))
    stake = math.floor((min(float(p["max_stake"]), max_order, safe_budget, raw_stake) + 1e-9) * 100.0) / 100.0
    if stake < min_stake:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < 1.5 * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"X2_bv_j={jump_ratio:.2f}_e={edge:+.3f}_ask={ask:.2f}",
        "metadata": {
            "jump_ratio": round(jump_ratio, 4),
            "sigma_eff": round(sigma_eff, 3),
            "p_side": round(p_side, 4),
            "be_eff": round(be_eff, 4),
            "edge": round(edge, 4),
            "ofi_15": round(ofi_15, 3) if _finite(ofi_15) else None,
        },
    }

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

# [UNIFIED_FAIR_KELLY_HOOK]
def _attach_unified_fair_kelly():
    import importlib.util as _ilu, sys as _sys
    from pathlib import Path as _Path
    _fk_path = _Path(__file__).resolve().with_name("_fair_kelly.py")
    _mod = _sys.modules.get("_btc_new_fair_kelly")
    if _mod is None or getattr(_mod, "__file__", None) != str(_fk_path):
        _spec = _ilu.spec_from_file_location("_btc_new_fair_kelly", str(_fk_path))
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules["_btc_new_fair_kelly"] = _mod
        _spec.loader.exec_module(_mod)
    return _mod.wrap_fair_strategy(decide, STRATEGY)


decide = _attach_unified_fair_kelly()
