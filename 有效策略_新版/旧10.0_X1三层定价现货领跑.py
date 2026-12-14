# -*- coding: utf-8 -*-
"""X1_三层定价_现货领跑EV（API v3）：Binance Spot × Predict Orderbook × Chainlink Oracle 三层跨市场定价。

核心量化思路：
1. 信息传导链：币安现货（最快） -> Predict 盘口（次快） -> Chainlink 预言机（结算基准，滞后）。
2. 基差去偏：利用成对的现货与预言机样本估算滚动 60 秒稳健基差中位数，剔除交易所永久价差，
   得到无偏现货公允价 fair_spot，并计算实时基差冲击 shock = (spot - ref) - basis_med。
3. 双窗保守波动率 + 单位方差校准 Student-t (df=5) 定价：
   sigma_eff = max(spot_rv_30, ref_rv_180, spot_rv_180)，防止波动率突增期低估尾险；
   对标准化距离 z_spot 使用校准后的 t5 分布计算真实到期胜率 p_fair。
4. 费后 + 滑点净期望筛选：仅当 p_fair 显著高于含 1% 滑点缓冲的盈亏平衡概率 be_eff，
   且高于当前盘口中位隐含概率（说明盘口尚未充分重定价），同时盘口深度充足时入场。
5. 0.25x 二元凯利动态仓位 + API v3 账户日内风控护栏（兼容三盘及真金盘 1U~5U 约束）。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "旧10.0_X1三层定价现货领跑",
    "series": "旧",
    "version": "1.0",
    "source_family": "X1_三层定价_现货领跑EV",
    "category": "定价/现货",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 90,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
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
    "vol_short_window": 30,
    "vol_long_window": 180,
    "basis_window": 60,
    "slippage_buffer": 0.01,
    "min_edge": 0.045,
    "min_book_lag": 0.02,
    "min_basis_shock_sigma": 0.15,
    "depth_multiplier": 2.0,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
    "max_stake": 4.0,
    "min_stake": 1.0,
    "daily_safety_buffer": 0.5,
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
    """Estimate steady-state spot - reference offset without future leakage."""
    pts = spot_view.points(window_seconds)
    diffs = []
    for stamp_ms, sp in pts[::2]:
        if not _finite(sp):
            continue
        rv = price_view.value_at_ms(stamp_ms, max_age_ms=3000)
        if _finite(rv):
            diffs.append(float(sp) - float(rv))
    if len(diffs) >= 5:
        return statistics.median(diffs)
    return float(fallback_basis) if _finite(fallback_basis) else None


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
    spot_price = context.get("spot_price")
    spot_view = context.get("spot")
    if (
        not all(_finite(x) for x in (ref, target, remaining, spot_price))
        or remaining < 35.0
        or price is None
        or fees is None
        or spot_view is None
    ):
        return None

    if not getattr(spot_view, "has_continuous", lambda s: False)(p["vol_short_window"]):
        return None

    basis_med = _estimate_basis_median(spot_view, price, p["basis_window"], context.get("spot_basis"))
    if not _finite(basis_med):
        return None

    vols = [
        spot_view.realized_volatility(window_seconds=int(p["vol_short_window"]), min_samples=8),
        spot_view.realized_volatility(window_seconds=int(p["vol_long_window"]), min_samples=20),
        price.realized_volatility(window_seconds=int(p["vol_long_window"]), min_samples=20),
    ]
    valid_vols = [float(v) for v in vols if _finite(v) and v > 0.05]
    if not valid_vols:
        return None
    sigma_eff = max(valid_vols)

    fair_spot = float(spot_price) - basis_med
    shock = (float(spot_price) - float(ref)) - basis_med
    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None

    z_spot = (fair_spot - float(target)) / denom
    p_up = _t5_cdf(z_spot * _SCALE_T5)

    best_pick = None
    for side, p_side, direction in (("up", p_up, 1.0), ("down", 1.0 - p_up, -1.0)):
        if shock * direction < float(p["min_basis_shock_sigma"]) * sigma_eff:
            continue
        ask = context.get(side + "_ask")
        bid = context.get(side + "_bid")
        if not _finite(ask) or not _finite(bid) or not (0.0 < bid <= ask < 1.0):
            continue
        if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"] + 1e-9:
            continue

        mid = 0.5 * (float(ask) + float(bid))
        if p_side - mid < float(p["min_book_lag"]):
            continue

        eff_ask = min(0.99, float(ask) + float(p["slippage_buffer"]))
        be_eff = fees.break_even_probability(eff_ask)
        if not _finite(be_eff) or be_eff >= 1.0:
            continue

        edge = p_side - float(be_eff)
        if edge < float(p["min_edge"]):
            continue

        kelly_f = float(p["kelly_fraction"]) * edge / max(0.08, 1.0 - float(be_eff))
        raw_stake = max(min_stake, kelly_f * float(p["kelly_bankroll"]))
        stake = math.floor((min(float(p["max_stake"]), max_order, safe_budget, raw_stake) + 1e-9) * 100.0) / 100.0
        if stake < min_stake:
            continue

        ask_size = context.get(side + "_ask_size")
        if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
            continue

        if best_pick is None or edge > best_pick["edge"]:
            best_pick = {
                "side": side,
                "amount": stake,
                "edge": edge,
                "ask": float(ask),
                "p_side": p_side,
                "be_eff": float(be_eff),
            }

    if best_pick is None:
        return None

    return {
        "side": best_pick["side"],
        "amount": best_pick["amount"],
        "hold_to_settlement": True,
        "reason": f"X1_spot_ev_e={best_pick['edge']:+.3f}_ask={best_pick['ask']:.2f}",
        "metadata": {
            "p_fair": round(best_pick["p_side"], 4),
            "be_eff": round(best_pick["be_eff"], 4),
            "edge": round(best_pick["edge"], 4),
            "basis_med": round(basis_med, 2),
            "shock": round(shock, 2),
            "sigma_eff": round(sigma_eff, 3),
        },
    }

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
