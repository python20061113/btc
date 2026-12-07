# -*- coding: utf-8 -*-
"""Y5_盘口错杀_报价弹性回补（API v3）：合约卖一急跌 × 双源标的未恶化 × 半幅回补退出。

核心量化思路：
1. 计算异常跌幅（3~8 秒窗口）：
   - 比较最近 3~8 秒内该侧合约卖一的实际跌幅（必须卖一真降，排除仅买一撤单导致点差扩大的假便宜）；
   - 同步计算按照去偏现货 S* 与 Chainlink R 在校准 t5 分布下的模型概率变化 dp_model（取二者更保守者）；
   - 当额外错杀跌幅 (-d_ask) - max(0, -dp_model) >= 0.055 时触发候选。
2. 跌时直接买：不等待盘口自行反弹确认，只要现货与 Chainlink 最近 3 秒都没有足以解释跌价的
   新走势、新卖一上有足够覆盖整单的深度、且点差合理，即买入 1.50U。
3. 目标设为回补异常跌幅的一半（target_bid = ask_now + 0.50 * abnormal_drop），不假设回到原价。
4. 退出：买一回补至目标位或净利达标即卖；若持仓后现货沿盘口跌价方向加速，立即放弃错杀解释止损；
   持仓超过 18 秒未修复则平仓，绝不拖成押到期结算。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Y5_盘口错杀_报价弹性回补",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 30,
    "entry_end": 265,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.20,
    "max_entry_ask": 0.78,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 12,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    # Y5 专属参数
    "min_ask_drop": 0.085,
    "min_abnormal_drop": 0.075,
    "reversion_target_ratio": 0.50,
    "depth_multiplier": 1.5,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.18,
    "abort_accel_sigma": 0.90,
    "max_hold_seconds": 18.0,
}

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
    spot_price = context.get("spot_price")
    if not _finite(spot_price):
        return None, None
    basis_med = _estimate_basis_median(
        context.get("spot"), context.get("price"), 60, context.get("spot_basis")
    )
    if not _finite(basis_med):
        return None, None
    return float(spot_price) - float(basis_med), float(basis_med)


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
