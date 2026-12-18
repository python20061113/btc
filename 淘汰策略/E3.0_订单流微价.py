# -*- coding: utf-8 -*-
"""E3.0_订单流微价
同系列大版本升级：多窗OFI、静态深度失衡和微价共振代替单价耗竭触发。
来源：I1.0_订单流微价驱动.py；尚未认定盈利。
"""
import math

ENABLED = True

STRATEGY = {'name': 'E3.0_订单流微价',
 'mode': 'momentum',
 'stake': 1.6,
 'entry_start': 60,
 'entry_end': 250,
 'lookback': 15,
 'trend_lookback': 180,
 'min_speed': 0.0,
 'min_impulse': 0.0,
 'min_distance': 0.0,
 'min_entry_ask': 0.4,
 'max_entry_ask': 0.78,
 'max_spread': 0.02,
 'tp': None,
 'stop_loss': None,
 'exit_remaining': 12,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'continuous_lookback_seconds': 120,
 'min_clean_rounds': 0,
 'min_book_snapshots': 6,
 'min_ofi_10': 0.25,
 'min_ofi_30': 0.12,
 'min_obi': 0.18,
 'min_val_buffer': -0.015,
 'max_stake': 2.0,
 'min_stake': 1.0,
 'daily_safety_buffer': 0.5,
 'tp_min_usdt': 0.18,
 'tp_cost_ratio': 0.1,
 'trail_arm_usdt': 0.12,
 'trail_drawdown_usdt': 0.08,
 'ofi_stop_threshold': -0.3,
 'ofi_stop_min_age': 8.0,
 'ofi_stop_max_pnl': -0.1,
 'series': 'E',
 'category': '盘口/短线',
 'version': '3.0',
 'source_family': 'X3',
 'allow_reentry': False,
 'slippage_buffer': 0.01,
 'depth_multiplier': 1.5,
 'validation_status': '候选，未通过盈利验收',
 'short_trade': True,
 'target_bid_gain': 0.08,
 'min_target_profit': 0.04,
 'family_principle': '盘口微观结构与主动兑现',
 'engine_revision': '多窗OFI、静态深度失衡和微价共振代替单价耗竭触发'}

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
