# -*- coding: utf-8 -*-
"""W1_结算感知_预言机时滞锁定（API v3）：Chainlink 时滞分布积分 + 因果分位校准 + 盘口先知仲裁。

核心量化思路：
1. 结算价直接建模 R_end ≈ S*(end - tau)：Chainlink 预言机存在偏差+心跳引起的阶梯滞后 tau。
   - 在线利用过去 120 秒现货与参考价增量做互相关，自适应估计当前时滞分布 w_tau（冷启动/平盘回退 {2,3,4}s）；
   - 当剩余时间 r > tau：扩散方差只覆盖 (r - tau) 秒（比全额 r 更窄）；
   - 当剩余时间 r <= tau：结算对应的现货时刻已发生在过去，可用 spot.at(tau - r) 直接读取锁定值！
     借此精确区分“真实锁定（领先幅度 >= 2 * 基差噪声）”与“贴线赌博”，把尾盘最后 22 秒也安全纳入战场（90~285s）。
2. HAR 三窗波动率（20s/60s/180s）+ 双幂变差跳跃降权（J > 0.35 屏蔽）。
3. 因果会话残差校准：在 state["session"] 内仅使用 rounds.at_elapsed(295) 结算已完结局，滚动修正
   模型均值偏差（满 10 局启用，此前用校准 t5）。
4. 盘口滞后闸门（近 3~6s 模型概率明显变动而卖一几乎未动）+ 先知仲裁（若盘口伴随强 OFI 率先大跳
   而现货安静，严禁逆盘口下注）。
5. 0.25x 分数凯利仓位 + X6 式确认塌方保护退出（平时持有到期，exit_remaining=0）。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "W1_结算感知_预言机时滞锁定",
    "mode": "momentum",
    "stake": 2.20,
    "entry_start": 90,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
    "max_entry_ask": 0.88,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # W1 专属参数
    "max_lag_seconds": 10,
    "max_jump_ratio": 0.35,
    "lock_noise_mult": 2.0,
    "min_model_lag_move": 0.025,
    "max_book_lag_drift": 0.015,
    "prophet_ask_jump": 0.03,
    "prophet_ofi_abs": 0.30,
    "min_edge": 0.035,
    "slippage_buffer": 0.01,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 24.0,
    "min_stake": 1.00,
    "max_stake": 4.00,
    "daily_safety_buffer": 0.50,
    "cross_confirm_seconds": 3.0,
    "cross_exit_max_bid": 0.18,
}

_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)
_DEFAULT_TAU_WEIGHTS = ((2, 0.25), (3, 0.50), (4, 0.25))


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _t5_cdf(x):
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _basis_and_noise(spot_view, price_view, fallback_basis):
    if spot_view is None or price_view is None:
        return (float(fallback_basis) if _finite(fallback_basis) else None), 2.0
    pts = spot_view.points(60)
    diffs = []
    for st, sp in pts[::2]:
        if _finite(sp):
            rv = price_view.value_at_ms(st, max_age_ms=3000)
            if _finite(rv):
                diffs.append(float(sp) - float(rv))
    if len(diffs) >= 5:
        med = statistics.median(diffs)
        mad = statistics.median([abs(d - med) for d in diffs])
        noise = max(1.0, 1.4826 * mad)
        return med, noise
    return (float(fallback_basis) if _finite(fallback_basis) else None), 2.0


def _estimate_tau_weights(spot_view, price_view, max_lag):
    if spot_view is None or price_view is None:
        return _DEFAULT_TAU_WEIGHTS
    sp_g = []
    rf_g = []
    for sec_ago in range(120, -1, -1):
        sv = spot_view.at(sec_ago, max_age_seconds=3)
        rv = price_view.at(sec_ago, max_age_seconds=3)
        if not _finite(sv) or not _finite(rv):
            return _DEFAULT_TAU_WEIGHTS
        sp_g.append(float(sv))
        rf_g.append(float(rv))
    ds = [sp_g[i] - sp_g[i - 1] for i in range(1, len(sp_g))]
    dr = [rf_g[i] - rf_g[i - 1] for i in range(1, len(rf_g))]
    scores = []
    for lag in range(1, int(max_lag) + 1):
        n = len(ds) - lag
        if n < 30:
            continue
        cov = sum(ds[i] * dr[i + lag] for i in range(n))
        norm = math.sqrt(max(1e-12, sum(ds[i] ** 2 for i in range(n)) * sum(dr[i + lag] ** 2 for i in range(n))))
        corr = cov / norm
        if corr > 0.05:
            scores.append((lag, corr ** 2))
    if not scores:
        return _DEFAULT_TAU_WEIGHTS
    scores.sort(key=lambda x: x[1], reverse=True)
    top = scores[:4]
    tot = sum(w for _, w in top)
    return tuple((lag, w / tot) for lag, w in top) if tot > 0 else _DEFAULT_TAU_WEIGHTS


def _har_and_jump(price_view, spot_view):
    v20 = price_view.realized_volatility(window_seconds=20, min_samples=6)
    v60 = price_view.realized_volatility(window_seconds=60, min_samples=12)
    v180 = price_view.realized_volatility(window_seconds=180, min_samples=20)
    sp30 = spot_view.realized_volatility(window_seconds=30, min_samples=8) if spot_view is not None else None
    terms = [(w, float(v)) for w, v in ((0.40, v20), (0.35, v60), (0.25, v180)) if _finite(v) and v > 0.05]
    if not terms:
        return None, 0.0
    w_sum = sum(w for w, _ in terms)
    sigma_har = math.sqrt(sum((w / w_sum) * (v * v) for w, v in terms))
    if _finite(sp30) and float(sp30) > sigma_har:
        sigma_har = 0.5 * (sigma_har + float(sp30))

    jump_ratio = 0.0
    bpv_src = spot_view if (spot_view is not None and len(spot_view.points(180)) >= 20) else price_view
    pts = bpv_src.points(180)
    sampled = []
    last_ms = None
    for st, px in pts:
        if _finite(px) and (last_ms is None or st - last_ms >= 2000):
            sampled.append((int(st), float(px)))
            last_ms = int(st)
    if len(sampled) >= 15:
        inc = []
        for (t0, p0), (t1, p1) in zip(sampled, sampled[1:]):
            dt = (t1 - t0) / 1000.0
            if 0.5 <= dt <= 6.0:
                inc.append((p1 - p0) / math.sqrt(dt))
        if len(inc) >= 12:
            rv = sum(r * r for r in inc) / len(inc)
            bv = (math.pi / 2.0) * sum(abs(inc[i]) * abs(inc[i - 1]) for i in range(1, len(inc))) / (len(inc) - 1)
            if rv > 1e-12:
                jump_ratio = max(0.0, (rv - bv) / rv)
    return sigma_har, jump_ratio


def _sync_conformal_bias(context, p_raw_now):
    session = context["state"]["session"].setdefault("W1_cal", {"preds": {}, "residuals": []})
    r_info = context.get("round") or {}
    r_start = _get(r_info, "start")
    rounds = context.get("rounds")
    if rounds is not None and _finite(r_start):
        settled_rows = {}
        for row in (rounds.at_elapsed(295, lookback_seconds=7200) or []):
            rs = _get(row, "start")
            if rs is not None:
                settled_rows[int(rs)] = row
        done_keys = []
        for rs_key, p_pred in list(session["preds"].items()):
            if rs_key >= int(r_start):
                continue
            row = settled_rows.get(rs_key)
            if row is not None:
                fin, tgt = _get(row, "final"), _get(row, "target")
                if _finite(fin) and _finite(tgt) and fin != tgt:
                    y = 1.0 if fin > tgt else 0.0
                    session["residuals"].append(y - float(p_pred))
                    if len(session["residuals"]) > 60:
                        session["residuals"].pop(0)
                done_keys.append(rs_key)
            elif int(r_start) - rs_key > 1800:
                done_keys.append(rs_key)
        for k in done_keys:
            session["preds"].pop(k, None)
        if p_raw_now is not None and int(r_start) not in session["preds"]:
            session["preds"][int(r_start)] = float(p_raw_now)

    res = session["residuals"]
    if len(res) >= 10:
        # 二元结果 y in {0,1} 必须用均值（不可用中位数！中位数会向多数类注入系统性偏置），并做经验贝叶斯收缩
        n_res = len(res)
        alpha = 0.08
        ewma = res[0]
        for r_val in res[1:]:
            ewma = alpha * r_val + (1.0 - alpha) * ewma
        shrink = n_res / (n_res + 20.0)
        bias = max(-0.04, min(0.04, ewma * shrink))
        return bias
    return 0.0


def _integral_win_prob(s_star, ref, target, remaining, sigma_har, basis_med, basis_noise, tau_weights, spot_view):
    k = float(target)
    rem = float(remaining)
    p_sum = 0.0
    for tau, w in tau_weights:
        if rem <= float(tau):
            if spot_view is not None and _finite(basis_med):
                past_sp = spot_view.at(float(tau) - rem, max_age_seconds=4)
                px_lock = (float(past_sp) - float(basis_med)) if _finite(past_sp) else s_star
            else:
                px_lock = s_star if _finite(s_star) else float(ref)
            z = (px_lock - k) / max(1.0, basis_noise)
        else:
            px_cur = s_star if _finite(s_star) else float(ref)
            z = (px_cur - k) / (sigma_har * math.sqrt(rem - float(tau)))
        p_sum += w * _t5_cdf(z * _SCALE_T5)
    return max(0.01, min(0.99, p_sum))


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
    spot_view = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if not all(_finite(x) for x in (ref, target, remaining)) or float(remaining) <= 3.0 or price is None or fees is None:
        return None

    sigma_har, jump_ratio = _har_and_jump(price, spot_view)
    if sigma_har is None or jump_ratio > float(p["max_jump_ratio"]):
        return None

    basis_med, basis_noise = _basis_and_noise(spot_view, price, context.get("spot_basis"))
    sp_cur = context.get("spot_price")
    s_star = (float(sp_cur) - float(basis_med)) if (_finite(sp_cur) and _finite(basis_med)) else None

    tau_weights = _estimate_tau_weights(spot_view, price, p["max_lag_seconds"])
    med_tau = round(sum(float(t) * float(w) for t, w in tau_weights), 2)

    # 尾盘锁定区要求领先幅度明显大于基差噪声，防贴线赌博
    lead_px = s_star if _finite(s_star) else float(ref)
    if float(remaining) <= float(med_tau):
        if abs(lead_px - float(target)) < float(p["lock_noise_mult"]) * basis_noise:
            return None

    p_up_raw = _integral_win_prob(
        s_star, ref, target, remaining, sigma_har, basis_med, basis_noise, tau_weights, spot_view
    )
    bias = _sync_conformal_bias(context, p_up_raw)
    p_up = max(0.01, min(0.99, p_up_raw + bias))

    side = "up" if p_up >= 0.5 else "down"
    p_side = p_up if side == "up" else (1.0 - p_up)
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]) + 1e-9:
        return None

    # 盘口滞后闸门 & 先知仲裁
    if book is not None:
        now_ms = price.now_ms
        ask_5s = None
        for st, feat in reversed(book.snapshots(7)):
            if 3000 <= (now_ms - st) <= 6500 and _finite(feat.get(side + "_ask")):
                ask_5s = float(feat[side + "_ask"])
                break
        if _finite(ask_5s) and (float(ask) - ask_5s) > float(p["max_book_lag_drift"]):
            return None

        # 先知仲裁：若对手侧盘口率先大涨且伴随强 OFI 而现货几乎没动，禁止逆着聪明盘口下注
        opp = "down" if side == "up" else "up"
        opp_ask = context.get(opp + "_ask")
        opp_5s = None
        for st, feat in reversed(book.snapshots(7)):
            if 3000 <= (now_ms - st) <= 6500 and _finite(feat.get(opp + "_ask")):
                opp_5s = float(feat[opp + "_ask"])
                break
        opp_ofi = book.order_flow_imbalance(opp, window_seconds=10, normalized=True)
        if (
            _finite(opp_ask)
            and _finite(opp_5s)
            and _finite(opp_ofi)
            and (float(opp_ask) - opp_5s) >= float(p["prophet_ask_jump"])
            and float(opp_ofi) >= float(p["prophet_ofi_abs"])
        ):
            return None

        # 确认近 5 秒模型概率确实发生朝该侧移动（若非锁定区）
        if float(remaining) > float(med_tau):
            sp_5 = spot_view.at(5, max_age_seconds=4) if spot_view is not None else None
            rf_5 = price.at(5, max_age_seconds=4)
            s_star_5 = (float(sp_5) - float(basis_med)) if (_finite(sp_5) and _finite(basis_med)) else None
            if _finite(rf_5):
                p_up_5_raw = _integral_win_prob(
                    s_star_5, rf_5, target, float(remaining) + 5.0, sigma_har, basis_med, basis_noise, tau_weights, spot_view
                )
                if (p_up_raw - p_up_5_raw) * direction < float(p["min_model_lag_move"]):
                    return None

    eff_ask = min(0.99, float(ask) + float(p["slippage_buffer"]))
    be_eff = fees.break_even_probability(eff_ask)
    if not _finite(be_eff) or be_eff >= 1.0:
        return None
    edge = p_side - float(be_eff)
    if edge < float(p["min_edge"]):
        return None

    kelly_f = float(p["kelly_fraction"]) * edge / max(1e-6, 1.0 - float(be_eff))
    raw_stake = kelly_f * float(p["kelly_bankroll"]) * max(0.5, 1.0 - 0.5 * jump_ratio)
    stake = round(min(float(p["max_stake"]), max_order, safe_budget, raw_stake), 2)
    if stake < min_stake:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < 1.5 * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"W1_tau={med_tau:.1f}s_e={edge:+.3f}_ask={ask:.2f}",
        "metadata": {
            "med_tau": med_tau,
            "p_side": round(p_side, 4),
            "bias": round(bias, 4),
            "edge": round(edge, 4),
            "sigma_har": round(sigma_har, 3),
        },
    }


def should_exit(context):
    """Hold to settlement unless a confirmed cross + spot confirmation + bid collapse occurs."""
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    distance = context.get("distance")
    if side not in ("up", "down") or not _finite(distance):
        return None

    direction = 1.0 if side == "up" else -1.0
    state = context["state"]["round"]
    if float(distance) * direction > 0.0:
        state.pop("w1_cross_ms", None)
        return None

    price = context.get("price")
    if price is None:
        return None
    now_ms = price.now_ms
    armed_ms = state.setdefault("w1_cross_ms", now_ms)
    if (now_ms - armed_ms) / 1000.0 < float(p["cross_confirm_seconds"]):
        return None

    imp_5 = price.change(5)
    slope_15 = price.slope(15)
    continuing = (_finite(imp_5) and float(imp_5) * direction < 0) or (_finite(slope_15) and float(slope_15) * direction < 0)

    spot_price = context.get("spot_price")
    target = context.get("target")
    spot_crossed = True
    if _finite(spot_price) and _finite(target):
        spot_crossed = (float(spot_price) - float(target)) * direction <= 0.0

    bid = context.get(side + "_bid")
    if continuing and spot_crossed and _finite(bid) and float(bid) <= float(p["cross_exit_max_bid"]):
        return "W1_confirmed_collapse_stop"
    return None
