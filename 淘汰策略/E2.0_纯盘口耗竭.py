# -*- coding: utf-8 -*-
"""E2.0_纯盘口耗竭
同系列大版本升级：同一卖价持续耗竭、补单不足、买一托单确认，移除弹性错杀分支。
来源：O1.0_同价卖一耗竭.py；尚未认定盈利。
"""
import math

ENABLED = True

STRATEGY = {'name': 'E2.0_纯盘口耗竭',
 'mode': 'momentum',
 'stake': 1.5,
 'entry_start': 30,
 'entry_end': 265,
 'lookback': 10,
 'trend_lookback': 120,
 'min_speed': 0.0,
 'min_impulse': 0.0,
 'min_distance': 0.0,
 'min_entry_ask': 0.25,
 'max_entry_ask': 0.78,
 'max_spread': 0.02,
 'tp': None,
 'stop_loss': None,
 'exit_remaining': 12,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'continuous_lookback_seconds': 120,
 'min_clean_rounds': 0,
 'scan_window_seconds': 15,
 'min_same_price_frames': 4,
 'min_depletion_seconds': 2.5,
 'min_spot_impulse_sigma': 0.8,
 'max_rem_peak_ratio': 0.35,
 'max_replenish_ratio': 0.25,
 'min_bid_size_ratio': 0.65,
 'depth_multiplier': 1.5,
 'fixed_stake': 1.5,
 'daily_safety_buffer': 0.5,
 'tp_net_usdt': 0.15,
 'trail_arm_usdt': 0.1,
 'trail_dd_usdt': 0.025,
 'replenish_abort_mult': 2.2,
 'bid_retreat_tol': 0.02,
 'max_hold_seconds': 12.0,
 'series': 'E',
 'category': '盘口/短线',
 'version': '2.0',
 'source_family': 'Y4',
 'min_stake': 1.0,
 'max_stake': 2.0,
 'allow_reentry': False,
 'slippage_buffer': 0.01,
 'validation_status': '候选，未通过盈利验收',
 'short_trade': True,
 'target_bid_gain': 0.08,
 'min_target_profit': 0.04,
 'family_principle': '盘口微观结构与主动兑现',
 'engine_revision': '同一卖价持续耗竭、补单不足、买一托单确认，移除弹性错杀分支'}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _depletion_score(snaps, side, p):
    """Inspect contiguous same-ask run ending at the latest snapshot."""
    if len(snaps) < int(p["min_same_price_frames"]):
        return None
    latest = snaps[-1][1]
    ask0 = latest.get(side + "_ask")
    bid0 = latest.get(side + "_bid")
    asz0 = latest.get(side + "_ask_size")
    bsz0 = latest.get(side + "_bid_size")
    if not all(_finite(x) for x in (ask0, bid0, asz0, bsz0)) or ask0 <= 0 or asz0 <= 0:
        return None

    run = []
    for ts, feat in reversed(snaps):
        a = feat.get(side + "_ask")
        b = feat.get(side + "_bid")
        az = feat.get(side + "_ask_size")
        bz = feat.get(side + "_bid_size")
        if not all(_finite(x) for x in (a, b, az, bz)):
            break
        if abs(float(a) - float(ask0)) >= 1e-6:
            break
        run.append((int(ts), float(az), float(b), float(bz)))

    if len(run) < int(p["min_same_price_frames"]):
        return None
    run.reverse()  # chronological order on identical ask0
    if (run[-1][0] - run[0][0]) / 1000.0 < float(p["min_depletion_seconds"]):
        return None

    peak_sz = max(item[1] for item in run)
    if peak_sz <= 0 or float(asz0) > float(p["max_rem_peak_ratio"]) * peak_sz:
        return None
    net_drop = peak_sz - float(asz0)
    if net_drop <= 0:
        return None

    replenish = 0.0
    for i in range(1, len(run)):
        delta = run[i][1] - run[i - 1][1]
        if delta > 0:
            replenish += delta
    if replenish > float(p["max_replenish_ratio"]) * net_drop:
        return None

    start_bid, start_bsz = run[0][2], run[0][3]
    if float(bid0) < start_bid - 1e-6:
        return None
    if start_bsz > 0 and float(bsz0) < float(p["min_bid_size_ratio"]) * start_bsz:
        return None

    depletion_ratio = 1.0 - float(asz0) / peak_sz
    return {
        "ask": float(ask0),
        "bid": float(bid0),
        "ask_sz": float(asz0),
        "peak_sz": peak_sz,
        "frames": len(run),
        "depletion_ratio": depletion_ratio,
    }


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

    remaining = context.get("remaining")
    price = context.get("price")
    book = context.get("book")
    fees = context.get("fees")
    if (
        not _finite(remaining)
        or remaining <= float(p["exit_remaining"]) + 8.0
        or price is None
        or book is None
        or fees is None
    ):
        return None

    snaps = book.snapshots(int(p["scan_window_seconds"]))
    if len(snaps) < int(p["min_same_price_frames"]):
        return None

    sigma = price.realized_volatility(window_seconds=60, min_samples=10)
    if not _finite(sigma) or sigma <= 0.05:
        return None

    spot_view = context.get("spot")
    chg_5 = spot_view.change(5) if spot_view is not None else None
    if not _finite(chg_5):
        chg_5 = price.change(5)

    best_pick = None
    for side, direction in (("up", 1.0), ("down", -1.0)):
        if not _finite(chg_5) or float(chg_5) * direction < float(p["min_spot_impulse_sigma"]) * float(sigma) * math.sqrt(5.0):
            continue

        dep = _depletion_score(snaps, side, p)
        if dep is None:
            continue

        ask, bid, ask_sz = dep["ask"], dep["bid"], dep["ask_sz"]
        if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > float(p["max_spread"]):
            continue
        if ask_sz * ask < float(p["depth_multiplier"]) * stake:
            continue

        be_prob = fees.break_even_probability(ask)
        if not _finite(be_prob) or be_prob >= 1.0:
            continue

        if best_pick is None or dep["depletion_ratio"] > best_pick["depletion_ratio"]:
            dep["side"] = side
            best_pick = dep

    if best_pick is None:
        return None

    return {
        "side": best_pick["side"],
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y4_depl={best_pick['depletion_ratio']:.2f}_n={best_pick['frames']}_ask={best_pick['ask']:.2f}",
        "metadata": {
            "entry_ask": best_pick["ask"],
            "entry_bid": best_pick["bid"],
            "entry_ask_sz": best_pick["ask_sz"],
            "frames": best_pick["frames"],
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

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y4_bid_step_take_profit"

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return "Y4_depl_trailing_lock"

    cur_ask = context.get(side + "_ask")
    cur_ask_sz = context.get(side + "_ask_size")
    entry_ask = meta.get("entry_ask")
    entry_ask_sz = meta.get("entry_ask_sz")
    if (
        _finite(cur_ask)
        and _finite(cur_ask_sz)
        and _finite(entry_ask)
        and _finite(entry_ask_sz)
        and abs(float(cur_ask) - float(entry_ask)) < 1e-6
        and float(cur_ask_sz) >= float(p["replenish_abort_mult"]) * float(entry_ask_sz)
    ):
        return "Y4_ask_replenished_abort"

    cur_bid = context.get(side + "_bid")
    entry_bid = meta.get("entry_bid")
    if _finite(cur_bid) and _finite(entry_bid) and float(cur_bid) <= float(entry_bid) - float(p["bid_retreat_tol"]):
        return "Y4_bid_retreat_abort"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]) and _finite(net_profit) and float(net_profit) <= 0.01:
        return "Y4_no_bid_follow_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y4_pre_expiry_exit"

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
