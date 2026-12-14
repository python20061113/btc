# -*- coding: utf-8 -*-
"""W3_盘口压力_毒性过滤剥头皮（API v3）：订单流毒性闸门 × 延续耗竭/弹性错杀 × 重定价速度退出。

核心量化思路（100% 买卖闭环高频机器，与 W1/W2 盈亏来源零重叠）：
1. 统一逆向选择毒性仪表（tox ∈ [0, 1]）：
   合成 10s/30s 订单流极端度、15s 点差抖动、order_count 撤补频次（缺失自动为 0）与 5s 现货加速度。
   当 tox >= 0.68 时全闸门关闭（避开高毒性扫盘期，弥补传统高频追单的致命弱点）。
2. 共用毒性闸门的两类入场（中赔率带 0.30~0.75，单笔固定小仓 1.20~1.50U，单局 <= 3 笔，冷却 >= 10s）：
   - 延续型（Y4 + X3 精修）：同价位卖一连续耗竭（<= 45% 峰值、补单 <= 25%）、买一托单不退、
     Microprice > Midprice 且现货不逆行；
   - 弹性型（Y5 精修）：低毒性（tox <= 0.45）下卖一 3~8 秒急跌且校准 t5 双源模型无法解释
     （额外错杀 >= 0.05），目标设异常跌幅半幅回补。
3. 重定价速度感知退出引擎：估算当前剩余可回补空间（OFI 衰减 + 5s Theta 贡献），当剩余空间不足以
   覆盖点差与手续费且已有 >= 0.03U 净利时主动落袋；配合常规止盈、移动锁盈、毒性突增止损、
   20s 最长持仓与到期前 12s 强制清仓（绝不触发真金盘到期锁停）。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "W3_盘口压力_毒性过滤剥头皮",
    "mode": "momentum",
    "allow_reentry": False,
    "stake": 1.30,
    "entry_start": 30,
    "entry_end": 265,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.30,
    "max_entry_ask": 0.75,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 12,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    # 高频闭环与仓位
    "max_trades_per_round": 1,
    "max_round_spend": 4.50,
    "reentry_cooldown_seconds": 60.0,
    "cont_stake": 1.40,
    "elastic_stake": 1.20,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
    # 毒性闸门与入场参数
    "max_toxicity": 0.68,
    "elastic_max_toxicity": 0.45,
    "min_same_ask_frames": 3,
    "max_rem_peak_ratio": 0.45,
    "max_replenish_ratio": 0.25,
    "min_ask_drop": 0.08,
    "min_abnormal_drop": 0.075,
    # 速度感知退出参数
    "tp_net_usdt": 0.18,
    "trail_arm_usdt": 0.12,
    "trail_dd_usdt": 0.05,
    "abort_toxicity": 0.72,
    "max_hold_seconds": 20.0,
}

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
    ofi_term = max(abs(float(ofi_10)) if _finite(ofi_10) else 0.0, abs(float(ofi_30)) if _finite(ofi_30) else 0.0)

    snaps = book.snapshots(15)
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

    tox = 0.35 * _clamp(ofi_term, 0.0, 1.0) + 0.25 * _clamp(spread_vol / 0.02, 0.0, 1.0) + 0.15 * oc_term + 0.25 * accel_term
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
    for _, feat in reversed(snaps):
        a, b = feat.get(side + "_ask"), feat.get(side + "_bid")
        az, bz = feat.get(side + "_ask_size"), feat.get(side + "_bid_size")
        if not all(_finite(x) for x in (a, b, az, bz)) or abs(float(a) - float(ask0)) >= 1e-6:
            break
        run.append((float(az), float(b), float(bz)))
    if len(run) < int(p["min_same_ask_frames"]):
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

    rstate["w3_entries"] = entries + 1
    rstate["w3_spent"] = round(spent + chosen["stake"], 4)
    return {
        "side": chosen["side"],
        "amount": chosen["stake"],
        "hold_to_settlement": False,
        "reason": f"W3_{chosen['kind']}_tox={tox:.2f}_ask={chosen['ask']:.2f}",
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
        return _mark("W3_take_profit")

    bid = context.get(side + "_bid")
    ask = context.get(side + "_ask")
    target_bid = meta.get("target_bid")
    if _finite(bid) and _finite(target_bid) and float(bid) >= float(target_bid) and _finite(net_profit) and float(net_profit) > 0.02:
        return _mark("W3_elastic_target_tp")

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return _mark("W3_trailing_lock")

    # 重定价速度感知退出：若剩余预期空间 < 点差 + 手续费近似成本，且已赚 >= 0.03U 则主动兑现
    book = context.get("book")
    price = context.get("price")
    if book is not None and price is not None and _finite(ask) and _finite(bid) and _finite(net_profit) and float(net_profit) >= 0.03:
        ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        spread = float(ask) - float(bid)
        fee_est = (float(context.get("fee_rate_bps") or 200.0) / 10000.0) * min(float(bid), 1.0 - float(bid))
        rem_ofi_gain = max(0.0, float(ofi_10) if _finite(ofi_10) else 0.0) * 0.03
        if _finite(age) and float(age) >= 5.0 and rem_ofi_gain < spread + fee_est:
            return _mark("W3_reprice_exhausted_tp")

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
            return _mark("W3_toxicity_abort")
        if adverse_spot:
            return _mark("W3_adverse_spot_abort")

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return _mark("W3_20s_timeout")

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return _mark("W3_pre_expiry_exit")

    return None
