# -*- coding: utf-8 -*-
"""E5.0_在线因子盘口
同系列大版本升级：专家权重按已结算结果在线更新，使用事前冻结概率评分与一致性弃权。
来源：V1.0_在线专家因果加权.py；尚未认定盈利。
"""
import math
import statistics

ENABLED = True

STRATEGY = {'name': 'E5.0_在线因子盘口',
 'mode': 'momentum',
 'allow_reentry': False,
 'stake': 1.5,
 'entry_start': 35,
 'entry_end': 170,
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
 'exit_remaining': 10,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'continuous_lookback_seconds': 180,
 'min_clean_rounds': 0,
 'learning_rate': 0.35,
 'daily_shrink': 0.25,
 'min_settled_rounds': 8,
 'min_consensus': 0.62,
 'max_trades_per_round': 1,
 'max_round_spend': 2.0,
 'reentry_cooldown_seconds': 25.0,
 'min_stake': 1.0,
 'daily_safety_buffer': 0.5,
 'scalp_end': 170,
 'scalp_min_score': 0.26,
 'scalp_max_spread': 0.01,
 'scalp_max_stake': 1.5,
 'hold_start': 175,
 'hold_min_score': 0.32,
 'hold_min_edge': 0.055,
 'hold_max_stake': 2.0,
 'scalp_tp_min': 0.15,
 'scalp_tp_ratio': 0.12,
 'scalp_trail_arm': 0.1,
 'scalp_trail_dd': 0.04,
 'scalp_stop_pnl': -0.14,
 'series': 'E',
 'category': '盘口/短线',
 'version': '5.0',
 'source_family': 'W2',
 'max_stake': 2.0,
 'slippage_buffer': 0.01,
 'depth_multiplier': 1.5,
 'validation_status': '候选，未通过盈利验收',
 'short_trade': True,
 'target_bid_gain': 0.08,
 'min_target_profit': 0.04,
 'family_principle': '盘口微观结构与主动兑现',
 'engine_revision': '专家权重按已结算结果在线更新，使用事前冻结概率评分与一致性弃权'}

_EXPERTS = ("pricing", "flow", "trend", "theta", "reversal", "breakout")
_PRIOR_W = (0.30, 0.20, 0.20, 0.10, 0.10, 0.10)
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
    return _ab_fair_spot(context)


def _compute_experts(context, lead_px, sigma_eff, mid_up):
    price = context["price"]
    spot = context.get("spot")
    book = context.get("book")
    target = float(context["target"])
    rem = float(context["remaining"])
    z = (lead_px - target) / (sigma_eff * math.sqrt(rem))
    p_up = _t5_cdf(z * _SCALE_T5)

    # 1. pricing
    f_pricing = _clamp((p_up - mid_up) / 0.12, -1.0, 1.0)

    # 2. flow
    if book is not None:
        ofi_15 = book.order_flow_imbalance("up", window_seconds=15, normalized=True)
        obi = book.imbalance("up")
        f_flow = _clamp(0.65 * (float(ofi_15) if _finite(ofi_15) else 0.0) + 0.35 * (float(obi) if _finite(obi) else 0.0), -1.0, 1.0)
    else:
        f_flow = 0.0

    # 3. trend
    pts120 = price.points(120)
    slope60 = price.slope(60)
    if len(pts120) >= 20 and _finite(slope60) and slope60 != 0:
        path = sum(abs(pts120[i][1] - pts120[i - 1][1]) for i in range(1, len(pts120)))
        er = abs(pts120[-1][1] - pts120[0][1]) / path if path > 1e-9 else 0.0
        f_trend = _clamp((1.0 if slope60 > 0 else -1.0) * er, -1.0, 1.0)
    else:
        f_trend = 0.0

    # 4. theta
    if rem > 12.0 and abs(lead_px - target) > 0:
        p_next = _t5_cdf(((lead_px - target) / (sigma_eff * math.sqrt(rem - 10.0))) * _SCALE_T5)
        theta_gain = abs(p_next - p_up)
        f_theta = _clamp((1.0 if lead_px > target else -1.0) * (theta_gain / 0.04), -1.0, 1.0)
    else:
        f_theta = 0.0

    # 5. reversal
    z120 = price.zscore(120)
    c5 = price.change(5)
    if _finite(z120) and _finite(c5) and abs(z120) >= 1.5 and z120 * c5 < 0:
        f_rev = _clamp((-1.0 if z120 > 0 else 1.0) * min(1.0, abs(z120) / 2.5), -1.0, 1.0)
    else:
        f_rev = 0.0

    # 6. breakout
    src = spot if (spot is not None and spot.has_continuous(60)) else price
    now_ms = src.now_ms
    box_vals = [float(px) for st, px in src.points(35) if now_ms - 33000 <= st <= now_ms - 3000 and _finite(px)]
    if len(box_vals) >= 6 and (max(box_vals) - min(box_vals)) > 0:
        cur = src.current
        if _finite(cur):
            if cur > max(box_vals):
                f_brk = 0.85
            elif cur < min(box_vals):
                f_brk = -0.85
            else:
                f_brk = 0.0
        else:
            f_brk = 0.0
    else:
        f_brk = 0.0

    return (f_pricing, f_flow, f_trend, f_theta, f_rev, f_brk), p_up


def _sync_online_weights(context, expert_scores, mid_up):
    p = context["params"]
    sess = context["state"]["session"].setdefault("W2_hedge", {
        "weights": list(_PRIOR_W),
        "day_id": None,
        "probes": {},
        "settled": 0,
        "ens_brier": [],
        "mkt_brier": [],
    })
    r_info = context.get("round") or {}
    r_start = int(_get(r_info, "start", 0) or 0)
    day_id = int((r_start + 8 * 3600) // 86400) if r_start else 0

    if sess["day_id"] is not None and sess["day_id"] != day_id:
        shrink = float(p["daily_shrink"])
        sess["weights"] = [(1.0 - shrink) * w + shrink * pr for w, pr in zip(sess["weights"], _PRIOR_W)]
        tot = sum(sess["weights"])
        if tot > 0:
            sess["weights"] = [w / tot for w in sess["weights"]]
    sess["day_id"] = day_id

    rounds = context.get("rounds")
    lr = float(p["learning_rate"])
    if rounds is not None and r_start:
        row_map = {}
        for row in (rounds.at_elapsed(295, lookback_seconds=7200) or []):
            rs = _get(row, "start")
            if rs is not None:
                row_map[int(rs)] = row
        done = []
        for rs_key, rec in list(sess["probes"].items()):
            if rs_key >= r_start:
                continue
            row = row_map.get(rs_key)
            if row is not None:
                fin, tgt = _get(row, "final"), _get(row, "target")
                if _finite(fin) and _finite(tgt) and fin != tgt:
                    y = 1.0 if fin > tgt else 0.0
                    qs = rec["qs"]
                    new_w = []
                    for w, q in zip(sess["weights"], qs):
                        loss = (y - q) ** 2
                        new_w.append(max(1e-4, w * math.exp(-lr * loss)))
                    tot = sum(new_w)
                    sess["weights"] = [w / tot for w in new_w]
                    ens_q = rec["ens_q"]  # probability frozen before observing this outcome
                    sess["ens_brier"].append((y - ens_q) ** 2)
                    sess["mkt_brier"].append((y - rec["mid_up"]) ** 2)
                    if len(sess["ens_brier"]) > 60:
                        sess["ens_brier"].pop(0)
                        sess["mkt_brier"].pop(0)
                    sess["settled"] += 1
                done.append(rs_key)
            elif r_start - rs_key > 1800:
                done.append(rs_key)
        for k in done:
            sess["probes"].pop(k, None)

        if r_start not in sess["probes"]:
            qs = [0.5 + 0.4 * s for s in expert_scores]
            probe_w=list(sess["weights"]) if sess["settled"]>=int(p["min_settled_rounds"]) else list(_PRIOR_W)
            sess["probes"][r_start] = {"qs": qs, "mid_up": mid_up, "ens_q": sum(w*q for w,q in zip(probe_w,qs))}

    active_w = list(sess["weights"]) if sess["settled"] >= int(p["min_settled_rounds"]) else list(_PRIOR_W)
    cal_ok = True
    if sess["settled"] >= 12 and sess["ens_brier"] and sess["mkt_brier"]:
        cal_ok = statistics.fmean(sess["ens_brier"]) <= statistics.fmean(sess["mkt_brier"]) + 0.02
    return active_w, sess["settled"], cal_ok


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
    fees = context.get("fees")
    if not all(_finite(x) for x in (elapsed, remaining, ref, target)) or float(remaining) <= 12.0 or price is None or fees is None:
        return None

    rstate = context["state"]["round"]
    entries = int(rstate.get("w2_entries", 0))
    spent = float(rstate.get("w2_spent", 0.0))
    if entries >= int(p["max_trades_per_round"]):
        return None
    round_rem = float(p["max_round_spend"]) - spent
    if round_rem + 1e-9 < min_stake:
        return None
    last_exit = rstate.get("last_exit_elapsed")
    if last_exit is not None and (float(elapsed) - float(last_exit)) < float(p["reentry_cooldown_seconds"]):
        return None

    ua, ub = context.get("up_ask"), context.get("up_bid")
    if not _finite(ua) or not _finite(ub) or ua < ub:
        return None
    mid_up = 0.5 * (float(ua) + float(ub))

    v180 = price.realized_volatility(window_seconds=180, min_samples=20)
    v30 = price.realized_volatility(window_seconds=30, min_samples=8)
    valid_v = [float(v) for v in (v180, v30) if _finite(v) and v > 0.05]
    if not valid_v:
        return None
    sigma_eff = max(valid_v)

    lead_px = _lead_px(context)
    if not _finite(lead_px):
        return None

    scores, p_up = _compute_experts(context, lead_px, sigma_eff, mid_up)
    weights, settled_n, cal_ok = _sync_online_weights(context, scores, mid_up)
    if not cal_ok:
        return None

    comp_score = sum(w * s for w, s in zip(weights, scores))
    if comp_score == 0:
        return None
    direction = 1.0 if comp_score > 0 else -1.0
    consensus = sum(w for w, s in zip(weights, scores) if s * direction > 0.05)
    if consensus < float(p["min_consensus"]):
        return None

    side = "up" if direction > 0 else "down"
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
        if abs(comp_score) < float(p["scalp_min_score"]):
            return None
        if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["scalp_max_spread"]) + 1e-9:
            return None
        be = fees.break_even_probability(float(ask))
        if not _finite(be) or be >= 1.0 or (p_side - float(be)) < -0.005:
            return None
        raw_stake = min_stake + (float(p["scalp_max_stake"]) - min_stake) * _clamp((abs(comp_score) - 0.25) / 0.5, 0.0, 1.0)
        stake = round(min(float(p["scalp_max_stake"]), round_rem, max_order, safe_budget, raw_stake), 2)
        hold_flag = False
    else:
        if abs(comp_score) < float(p["hold_min_score"]):
            return None
        if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]) + 1e-9:
            return None
        be_eff = fees.break_even_probability(min(0.99, float(ask) + 0.01))
        if not _finite(be_eff) or be_eff >= 1.0:
            return None
        edge = p_side - float(be_eff)
        if edge < float(p["hold_min_edge"]):
            return None
        raw_stake = min_stake + (float(p["hold_max_stake"]) - min_stake) * _clamp(edge / 0.12, 0.0, 1.0)
        stake = round(min(float(p["hold_max_stake"]), round_rem, max_order, safe_budget, raw_stake), 2)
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
        "reason": f"W2_{'hold' if hold_flag else 'scalp'}_sc={comp_score:+.2f}_c={consensus:.2f}",
        "metadata": {
            "stage": "hold" if hold_flag else "scalp",
            "score": round(comp_score, 4),
            "consensus": round(consensus, 3),
            "settled_n": settled_n,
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
    meta = position.get("metadata") or {}
    rstate = context.get("state", {}).get("round", {})

    def _mark(reason):
        if _finite(elapsed):
            rstate["last_exit_elapsed"] = float(elapsed)
        return reason

    if meta.get("stage") == "hold":
        # Stage 2 持有到期，但若尾盘 <=45s 现货反向穿线且浮亏超 50% 则保护止损
        spot_px = context.get("spot_price")
        target = context.get("target")
        if (
            _finite(remaining)
            and float(remaining) <= 45.0
            and _finite(spot_px)
            and _finite(target)
            and _finite(net_profit)
            and float(net_profit) <= -0.50 * float(gross_cost)
        ):
            direction = 1.0 if side == "up" else -1.0
            if (float(spot_px) - float(target)) * direction < 0.0:
                return _mark("W2_hold_late_reversal_stop")
        return None

    tp_target = max(float(p["scalp_tp_min"]), float(p["scalp_tp_ratio"]) * float(gross_cost))
    if _finite(net_profit) and float(net_profit) >= tp_target:
        return _mark("W2_scalp_take_profit")

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["scalp_trail_arm"])
        and _finite(dd)
        and float(dd) >= float(p["scalp_trail_dd"])
    ):
        return _mark("W2_scalp_trailing_lock")

    if _finite(net_profit) and float(net_profit) <= float(p["scalp_stop_pnl"]) and _finite(age) and float(age) >= 8.0:
        book = context.get("book")
        ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True) if book is not None else None
        direction = 1.0 if side == "up" else -1.0
        spot = context.get("spot")
        sp_c5 = spot.change(5) if spot is not None else None
        if (_finite(ofi_10) and float(ofi_10) <= -0.20) or (_finite(sp_c5) and float(sp_c5) * direction < 0):
            return _mark("W2_scalp_fast_stop")

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return _mark("W2_pre_expiry_exit")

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
