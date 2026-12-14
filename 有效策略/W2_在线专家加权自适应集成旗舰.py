# -*- coding: utf-8 -*-
"""W2_在线专家加权_自适应集成旗舰（API v3）：6 位正交专家 × Hedge 指数梯度学习 × 一致性弃权。

核心量化思路（X8 直系在线进化升级版）：
1. 6 位正交轻量化专家（均输出 [-1, +1] 方向信号，完全自包含）：
   - pricing：去偏现货 t5 概率 vs 盘口中位概率；
   - flow：盘口 15s OFI + 静态 OBI；
   - trend：120s 路径效率比 ER × 60s 斜率方向；
   - theta：剩余倒计时 10s 固定距离时间价值贡献；
   - reversal：短线 Z 分数过伸 + 5s 反转衰竭（天然与趋势负相关）；
   - breakout：30s 压缩箱体首破信号。
2. 因果在线指数梯度学习（Exponentiated Gradient / Hedge）：
   - 每局探测一次专家原始概率，换局后仅利用 rounds.at_elapsed(295) 结算历史计算 Brier 损失；
   - 按 w_i <- w_i * exp(-lr * loss_i) 更新权重，并每日向先验权重温和收缩，防单日过拟合；
   - 冷启动期（< 8 局已结算样本）使用先验权重，可调超参仅 lr、shrink、threshold 三个。
3. 一致性弃权闸门：综合分达标 + 加权同向一致率 >= 62% +（满 12 局后）组合 Brier 不劣于盘口基准，
   三者齐备才出手，混沌期自动弃权空仓。
4. 双引擎骨架（allow_reentry=True，单局 <= 3 笔、冷却 >= 12s、总投入 <= 4.50U）：
   - Stage 1（35~170s）：低点差剥头皮（hold_to_settlement=False），主动止盈/移动锁盈/快速止损；
   - Stage 2（175~270s）：高确信度锁胜持有到期（hold_to_settlement=True）。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "W2_在线专家加权_自适应集成",
    "mode": "momentum",
    "allow_reentry": False,
    "stake": 2.00,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.45,
    "max_entry_ask": 0.82,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 10,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # 仅 3 个在线学习核心超参 + 调度护栏
    "learning_rate": 0.35,
    "daily_shrink": 0.25,
    "min_settled_rounds": 8,
    "min_consensus": 0.62,
    "max_trades_per_round": 2,
    "max_round_spend": 4.50,
    "reentry_cooldown_seconds": 25.0,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
    # 纯持有集成（已移除高摩擦前段 Taker 剥头皮并修复 Stage2 误强平与前视 Bug）
    "scalp_end": 0,
    "scalp_min_score": 9.99,
    "scalp_max_spread": 0.01,
    "scalp_max_stake": 1.50,
    "hold_start": 120,
    "hold_min_score": 0.28,
    "hold_min_edge": 0.045,
    "hold_max_stake": 3.50,
    "scalp_tp_min": 0.15,
    "scalp_tp_ratio": 0.12,
    "scalp_trail_arm": 0.10,
    "scalp_trail_dd": 0.04,
    "scalp_stop_pnl": -0.14,
}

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
            return float(sp) - float(basis)
    return float(ref) if _finite(ref) else None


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
                    # 先用更新前（严格因果）的权重计算本局组合 Brier，杜绝样本内前视偏差
                    ens_q_oos = sum(w * q for w, q in zip(sess["weights"], qs))
                    sess["ens_brier"].append((y - ens_q_oos) ** 2)
                    sess["mkt_brier"].append((y - rec["mid_up"]) ** 2)
                    new_w = []
                    for w, q in zip(sess["weights"], qs):
                        loss = (y - q) ** 2
                        new_w.append(max(1e-4, w * math.exp(-lr * loss)))
                    tot = sum(new_w)
                    sess["weights"] = [w / tot for w in new_w]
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
            sess["probes"][r_start] = {"qs": qs, "mid_up": mid_up}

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
    entries = int(rstate.get("_filled_entries", 0))
    spent = float(rstate.get("_filled_spent", 0.0))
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
