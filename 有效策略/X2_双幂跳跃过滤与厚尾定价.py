# -*- coding: utf-8 -*-
"""X2_双幂跳跃过滤_厚尾定价（API v3）：Barndorff-Nielsen-Shephard 双幂变差跳跃检测 + Student-t (df=4) 定价。

核心量化思路：
1. 波动率分解（RV vs BV）：将 180 秒预言机序列重采样至约 2 秒等距增量，计算总已实现方差 RV 与
   抗跳跃双幂变差 BV = (pi / 2) * sum(|dr_i| * |dr_{i-1}|)。
2. 毒流/跳跃屏蔽：跳跃占比 J = max(0, (RV - BV) / RV)，当 J > 0.30 说明刚发生剧烈瞬时插针，
   此时传统概率模型与流动性深度极不稳定，直接避开交易。
3. 连续波动率 + 衰减微观漂移 + t4 厚尾定价：用连续方差根 sigma_c 与衰减短斜率估计漂移后，
   通过单位方差校准的 Student-t (df=4) 计算到期概率。
4. 盘口订单流（OFI >= -0.25）与现货方向同侧校验，防止逆着真实资金流接飞刀。
5. 跳跃惩罚分数凯利动态仓位，严格遵守 API v3 账户风控与单日护栏。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "X2_双幂跳跃过滤_厚尾定价",
    "mode": "momentum",
    "stake": 2.20,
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
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # 策略专属量化参数
    "bv_window": 180,
    "sample_step_ms": 2000,
    "max_jump_ratio": 0.30,
    "slippage_buffer": 0.015,
    "min_edge": 0.05,
    "min_ofi": -0.25,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 20.0,
    "max_stake": 3.50,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
}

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
    spot_view = context.get("spot")
    fees = context.get("fees")
    book = context.get("book")
    if not all(_finite(x) for x in (ref, target, remaining)) or remaining <= 15.0 or price is None or fees is None:
        return None

    # 优先使用连续高频币安现货计算双幂变差，避免 Chainlink 阶梯零增量虚高跳跃占比
    bpv_src = spot_view if (spot_view is not None and len(spot_view.points(int(p["bv_window"]))) >= 20) else price
    metrics = _bipower_metrics(bpv_src, int(p["bv_window"]), int(p["sample_step_ms"]))
    if metrics is None:
        return None
    sigma_c, jump_ratio = metrics
    if jump_ratio > float(p["max_jump_ratio"]):
        return None

    rv_60 = bpv_src.realized_volatility(window_seconds=60, min_samples=10)
    rf_180 = price.realized_volatility(window_seconds=180, min_samples=20)
    cand_vols = [sigma_c]
    if _finite(rv_60):
        cand_vols.append(0.90 * float(rv_60))
    if _finite(rf_180):
        cand_vols.append(float(rf_180))
    sigma_eff = max(cand_vols)
    if sigma_eff <= 0.05:
        return None

    # 去偏领跑现货无漂移定价（剔除滞后 Chainlink 斜率外推噪音）
    spot_price = context.get("spot_price")
    fair_px = float(ref)
    if _finite(spot_price) and spot_view is not None:
        pts_b = spot_view.points(60)
        diffs = []
        for st, sp in pts_b[::2]:
            if _finite(sp):
                rv = price.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(sp) - float(rv))
        basis_med = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        if _finite(basis_med):
            fair_px = float(spot_price) - float(basis_med)

    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None
    z_adj = (fair_px - float(target)) / denom
    p_up = _t4_cdf(z_adj * _SCALE_T4)

    side = "up" if p_up >= 0.5 else "down"
    p_side = p_up if side == "up" else (1.0 - p_up)
    direction = 1.0 if side == "up" else -1.0

    # 去偏现货与参考价不发生严重逆向背离
    if (fair_px - float(target)) * direction < -0.20 * denom:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"]:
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
