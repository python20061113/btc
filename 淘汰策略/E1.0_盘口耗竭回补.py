# -*- coding: utf-8 -*-
"""E1.0_盘口耗竭回补：盘口耗竭和弹性回补共用毒性筛选；每局至多一次，双向执行成本检查。
来自 E_盘口压力毒性过滤统一剥头皮.py，本版本未通过未来盈利验证。
"""
import math
import statistics

ENABLED = True

STRATEGY = {'name': 'E1.0_盘口耗竭回补',
 'mode': 'momentum',
 'allow_reentry': False,
 'stake': 1.3,
 'entry_start': 30,
 'entry_end': 265,
 'lookback': 10,
 'trend_lookback': 120,
 'min_speed': 0.0,
 'min_impulse': 0.0,
 'min_distance': 0.0,
 'min_entry_ask': 0.3,
 'max_entry_ask': 0.75,
 'max_spread': 0.02,
 'tp': None,
 'stop_loss': None,
 'exit_remaining': 12,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'continuous_lookback_seconds': 120,
 'min_clean_rounds': 0,
 'max_trades_per_round': 1,
 'max_round_spend': 4.5,
 'reentry_cooldown_seconds': 60.0,
 'cont_stake': 1.4,
 'elastic_stake': 1.2,
 'min_stake': 1.0,
 'daily_safety_buffer': 0.5,
 'max_toxicity': 0.68,
 'elastic_max_toxicity': 0.45,
 'min_same_ask_frames': 3,
 'max_rem_peak_ratio': 0.45,
 'max_replenish_ratio': 0.25,
 'min_ask_drop': 0.08,
 'min_abnormal_drop': 0.075,
 'tp_net_usdt': 0.18,
 'trail_arm_usdt': 0.12,
 'trail_dd_usdt': 0.05,
 'abort_toxicity': 0.72,
 'max_hold_seconds': 20.0,
 'series': 'E',
 'category': '盘口/短线',
 'version': '1.0',
 'source_family': 'W3',
 'max_stake': 2.0,
 'slippage_buffer': 0.01,
 'depth_multiplier': 1.5,
 'short_trade': True,
 'target_bid_gain': 0.08,
 'min_target_profit': 0.04}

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
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _lead_px(context):
    ref = context.get("reference")
    sp = context.get("spot_price")
    sv = context.get("spot")
    pv = context.get("price")
    if _finite(sp) and sv is not None and pv is not None:
        pts = sv.points(60)
        diffs = []
        for st, val in pts[::2]:
            if _finite(val):
                rv = pv.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(val) - float(rv))
        basis = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        if _finite(basis):
            return float(sp) - float(basis), float(basis)
    return (float(ref) if _finite(ref) else None), 0.0


def _toxicity_score(context, sigma):
    book = context.get("book")
    price = context["price"]
    spot = context.get("spot")
    if book is None:
        return 1.0
    ofi_10 = book.order_flow_imbalance("up", window_seconds=10, normalized=True)
    ofi_30 = book.order_flow_imbalance("up", window_seconds=30, normalized=True)
    if not _finite(ofi_10) or not _finite(ofi_30):
        return 1.0
    ofi_term = max(abs(float(ofi_10)) if _finite(ofi_10) else 0.0, abs(float(ofi_30)) if _finite(ofi_30) else 0.0)

    snaps = book.snapshots(15)
    if len(snaps)<3:
        return 1.0
    spreads = []
    oc_deltas = []
    prev_oc = None
    for _, feat in snaps:
        ua, ub = feat.get("up_ask"), feat.get("up_bid")
        if _finite(ua) and _finite(ub) and ua >= ub:
            spreads.append(float(ua) - float(ub))
        oc = feat.get("order_count")
        if _finite(oc):
            if prev_oc is not None:
                oc_deltas.append(abs(float(oc) - prev_oc))
            prev_oc = float(oc)
    spread_vol = statistics.pstdev(spreads) if len(spreads) >= 3 else 0.0
    oc_term = _clamp(statistics.fmean(oc_deltas) / 80.0, 0.0, 1.0) if oc_deltas else 0.0

    src = spot if (spot is not None and spot.has_continuous(6)) else price
    c5 = src.change(5)
    accel_term = _clamp(abs(float(c5)) / (2.5 * max(0.1, sigma) * math.sqrt(5.0)), 0.0, 1.0) if _finite(c5) else 0.0

    observed_weight=1.0 if oc_deltas else 0.85
    tox = (0.35 * _clamp(ofi_term, 0.0, 1.0) + 0.25 * _clamp(spread_vol / 0.02, 0.0, 1.0) + 0.15 * oc_term + 0.25 * accel_term)/observed_weight
    return _clamp(tox, 0.0, 1.0)


def _depletion_check(snaps, side, p):
    if len(snaps) < int(p["min_same_ask_frames"]):
        return None
    latest = snaps[-1][1]
    ask0, bid0 = latest.get(side + "_ask"), latest.get(side + "_bid")
    asz0, bsz0 = latest.get(side + "_ask_size"), latest.get(side + "_bid_size")
    if not all(_finite(x) for x in (ask0, bid0, asz0, bsz0)) or ask0 <= 0 or asz0 <= 0 or bsz0 <= 0:
        return None
    mid = 0.5 * (float(ask0) + float(bid0))
    micro = (float(bid0) * float(asz0) + float(ask0) * float(bsz0)) / (float(asz0) + float(bsz0))
    if micro <= mid:
        return None

    run = []
    stamps = []
    for stamp, feat in reversed(snaps):
        a, b = feat.get(side + "_ask"), feat.get(side + "_bid")
        az, bz = feat.get(side + "_ask_size"), feat.get(side + "_bid_size")
        if not all(_finite(x) for x in (a, b, az, bz)) or abs(float(a) - float(ask0)) >= 1e-6:
            break
        run.append((float(az), float(b), float(bz)))
        stamps.append(stamp)
    if len(run) < int(p["min_same_ask_frames"]) or max(stamps)-min(stamps)<2500:
        return None
    run.reverse()
    peak = max(x[0] for x in run)
    net_drop = peak - float(asz0)
    if peak <= 0 or float(asz0) > float(p["max_rem_peak_ratio"]) * peak or net_drop <= 0:
        return None
    rep = sum(max(0.0, run[i][0] - run[i - 1][0]) for i in range(1, len(run)))
    if rep > float(p["max_replenish_ratio"]) * net_drop:
        return None
    if float(bid0) < run[0][1] - 1e-6 or (run[0][2] > 0 and float(bsz0) < 0.65 * run[0][2]):
        return None
    return {"ask": float(ask0), "bid": float(bid0), "ask_sz": float(asz0), "depletion": 1.0 - float(asz0) / peak}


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
    if (
        not all(_finite(x) for x in (elapsed, remaining, ref, target))
        or float(remaining) <= float(p["exit_remaining"]) + 8.0
        or price is None
        or book is None
        or fees is None
    ):
        return None

    rstate = context["state"]["round"]
    entries = int(rstate.get("w3_entries", 0))
    spent = float(rstate.get("w3_spent", 0.0))
    if entries >= int(p["max_trades_per_round"]):
        return None
    round_rem = float(p["max_round_spend"]) - spent
    if round_rem + 1e-9 < min_stake:
        return None
    last_exit = rstate.get("last_exit_elapsed")
    if last_exit is not None and (float(elapsed) - float(last_exit)) < float(p["reentry_cooldown_seconds"]):
        return None

    sigma = max(
        price.realized_volatility(window_seconds=20, min_samples=6) or 0.0,
        price.realized_volatility(window_seconds=120, min_samples=15) or 0.0,
    )
    if sigma <= 0.05:
        return None

    tox = _toxicity_score(context, sigma)
    if tox >= float(p["max_toxicity"]):
        return None

    snaps15 = book.snapshots(15)
    snaps9 = [item for item in snaps15 if (price.now_ms - item[0]) <= 9000]
    spot_view = context.get("spot")
    src = spot_view if (spot_view is not None and spot_view.has_continuous(8)) else price
    chg_5 = src.change(5)
    chg_3 = src.change(3)

    lead_px, basis_med = _lead_px(context)
    if not _finite(lead_px):
        return None

    chosen = None

    # 1. 延续型：耗竭 + 微价 + 买盘托单
    for side, direction in (("up", 1.0), ("down", -1.0)):
        if _finite(chg_5) and float(chg_5) * direction < -0.30 * sigma * math.sqrt(5.0):
            continue
        dep = _depletion_check(snaps15, side, p)
        if dep is None:
            continue
        ask, bid = dep["ask"], dep["bid"]
        if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > float(p["max_spread"]) + 1e-9:
            continue
        be = fees.break_even_probability(ask)
        if not _finite(be) or be >= 1.0:
            continue
        stake = round(min(float(p["cont_stake"]), round_rem, max_order, safe_budget), 2)
        if stake >= min_stake and dep["ask_sz"] * ask >= 1.25 * stake:
            chosen = {
                "kind": "continuation",
                "side": side,
                "stake": stake,
                "ask": ask,
                "bid": bid,
                "meta": {"kind": "continuation", "entry_ask": ask, "entry_bid": bid, "entry_px": lead_px, "entry_sigma": sigma},
            }
            break

    # 2. 弹性错杀型（要求低毒性 <= 0.45）
    if chosen is None and tox <= float(p["elastic_max_toxicity"]):
        cand_prev = [(st, feat) for st, feat in snaps9 if 3000 <= (price.now_ms - st) <= 8000]
        if cand_prev:
            p_lead_now = _t5_cdf(((lead_px - float(target)) / (sigma * math.sqrt(float(remaining)))) * _SCALE_T5)
            for side, direction in (("up", 1.0), ("down", -1.0)):
                if _finite(chg_3) and float(chg_3) * direction < -0.40 * sigma * math.sqrt(3.0):
                    continue
                ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
                ask_sz = context.get(side + "_ask_size")
                if not _finite(ask) or not _finite(bid) or ask < bid:
                    continue
                if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]) + 1e-9:
                    continue
                be = fees.break_even_probability(float(ask))
                if not _finite(be) or be >= 1.0:
                    continue
                best_ab = 0.0
                for st_prev, feat in cand_prev:
                    a_prev = feat.get(side + "_ask")
                    if not _finite(a_prev) or (float(ask) - float(a_prev)) > -float(p["min_ask_drop"]):
                        continue
                    ago = (price.now_ms - st_prev) / 1000.0
                    rf_prev = price.value_at_ms(st_prev, max_age_ms=3000)
                    sp_prev = spot_view.value_at_ms(st_prev, max_age_ms=3000) if spot_view is not None else None
                    px_prev = (float(sp_prev) - basis_med) if _finite(sp_prev) else (float(rf_prev) if _finite(rf_prev) else None)
                    if not _finite(px_prev):
                        continue
                    p_prev = _t5_cdf(((px_prev - float(target)) / (sigma * math.sqrt(float(remaining) + ago))) * _SCALE_T5)
                    dp = (p_lead_now - p_prev) if side == "up" else ((1.0 - p_lead_now) - (1.0 - p_prev))
                    ab = (float(a_prev) - float(ask)) - max(0.0, -dp)
                    if ab > best_ab:
                        best_ab = ab
                if best_ab >= float(p["min_abnormal_drop"]):
                    stake = round(min(float(p["elastic_stake"]), round_rem, max_order, safe_budget), 2)
                    if stake >= min_stake and (not _finite(ask_sz) or float(ask_sz) * float(ask) >= 1.5 * stake):
                        target_bid = min(0.95, float(ask) + 0.50 * best_ab)
                        chosen = {
                            "kind": "elastic",
                            "side": side,
                            "stake": stake,
                            "ask": float(ask),
                            "bid": float(bid),
                            "meta": {
                                "kind": "elastic",
                                "entry_ask": float(ask),
                                "entry_bid": float(bid),
                                "target_bid": round(target_bid, 4),
                                "entry_px": lead_px,
                                "entry_sigma": sigma,
                            },
                        }
                        break

    if chosen is None:
        return None

    return {
        "side": chosen["side"],
        "amount": chosen["stake"],
        "hold_to_settlement": False,
        "reason": f"E_{chosen['kind']}_tox={tox:.2f}_ask={chosen['ask']:.2f}",
        "metadata": dict(chosen["meta"], tox=round(tox, 3)),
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
    age = position.get("age_seconds")
    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    meta = position.get("metadata") or {}
    rstate = context.get("state", {}).get("round", {})

    def _mark(reason):
        if _finite(elapsed):
            rstate["last_exit_elapsed"] = float(elapsed)
        return reason

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return _mark("E_take_profit")

    bid = context.get(side + "_bid")
    ask = context.get(side + "_ask")
    target_bid = meta.get("target_bid")
    if _finite(bid) and _finite(target_bid) and float(bid) >= float(target_bid) and _finite(net_profit) and float(net_profit) > 0.02:
        return _mark("E_elastic_target_tp")

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return _mark("E_trailing_lock")

    # 重定价速度感知退出：若剩余预期空间 < 点差 + 手续费近似成本，且已赚 >= 0.03U 则主动兑现
    book = context.get("book")
    price = context.get("price")
    if book is not None and price is not None and _finite(ask) and _finite(bid) and _finite(net_profit) and float(net_profit) >= 0.03:
        ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        spread = float(ask) - float(bid)
        fee_est = (float(context.get("fee_rate_bps") or 200.0) / 10000.0) * min(float(bid), 1.0 - float(bid))
        rem_ofi_gain = max(0.0, float(ofi_10) if _finite(ofi_10) else 0.0) * 0.03
        if _finite(age) and float(age) >= 5.0 and rem_ofi_gain < spread + fee_est:
            return _mark("E_reprice_exhausted_tp")

    # 毒性突增或现货反向加速止损
    entry_sigma = meta.get("entry_sigma") or 1.0
    if price is not None and _finite(age) and float(age) >= 4.0:
        tox_now = _toxicity_score(context, float(entry_sigma))
        lead_now, _ = _lead_px(context)
        entry_px = meta.get("entry_px")
        adverse_spot = (
            _finite(lead_now)
            and _finite(entry_px)
            and (float(lead_now) - float(entry_px)) * direction <= -1.2 * float(entry_sigma) * math.sqrt(float(age))
        )
        if tox_now >= float(p["abort_toxicity"]) and _finite(net_profit) and float(net_profit) < 0.0:
            return _mark("E_toxicity_abort")
        if adverse_spot:
            return _mark("E_adverse_spot_abort")

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return _mark("E_20s_timeout")

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return _mark("E_pre_expiry_exit")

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
    if p.get('short_trade'):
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
