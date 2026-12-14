# -*- coding: utf-8 -*-
"""D5.1_箱体突破防插针版
在 D5.0_时间加权箱体突破 基础上增加两项实证防误触升级：
1. 去偏现货同侧破箱确认：要求去偏现货价同样站出箱体与目标线，避免预言机滞后假突破；
2. 极高波插针过滤：收紧箱体宽度(<=48U)与标准差(<=14U)，并剔除 180s 波动率 > 6.5 的剧烈扫盘体制。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "D5.1_箱体突破防插针版",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 155,
    "entry_end": 205,
    "lookback": 15,
    "trend_lookback": 140,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.48,
    "max_entry_ask": 0.77,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "collapse_exit_max_bid": 0.25,
    "min_trend_vr": 1.15,
    "flip_multiple": 0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 3,
    "breakout_stake": 2.0,
    "breakout_ask_min": 0.48,
    "breakout_ask_max": 0.77,
    "max_box_range": 48.0,
    "max_box_std": 14.0,
    "max_rv_180": 6.5,
    "series": "D",
    "category": "突破/接力",
    "version": "5.1",
    "source_family": "D5.0",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.01,
    "depth_multiplier": 1.5,
    "family_principle": "突破与信息传导接力",
    "engine_revision": "在D5.0上增加去偏现货同侧破箱确认与极高波插针过滤",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _session(context):
    return context["state"]["session"].setdefault(STRATEGY["name"], {})


def _quote(context, side, low, high):
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    if not all(_finite(x) for x in (ask, bid)) or not 0 <= bid <= ask < 1:
        return None
    p = context["params"]
    if not max(low, p["min_entry_ask"]) <= ask <= min(high, p["max_entry_ask"]):
        return None
    if ask - bid > p["max_spread"] + 1e-9:
        return None
    fees = context.get("fees")
    if fees is None:
        return None
    be = fees.break_even_probability(ask)
    if not _finite(be) or not ask <= be < 1:
        return None
    return {"ask": ask, "bid": bid, "break_even_probability": be}


def _time_weighted_base(context):
    quality = context.get("data_quality")
    continuous = _get(quality, "continuous_seconds")
    if not _finite(continuous) or continuous < 140:
        return None
    start_ts = _get(context.get("round"), "start")
    if not _finite(start_ts):
        return None
    now_ms = (start_ts + context["elapsed"]) * 1000.0
    begin, end = now_ms - 140000.0, now_ms - 20000.0
    price = context["price"]
    anchor = price.value_at_ms(begin, max_age_ms=1500)
    if not _finite(anchor):
        return None
    points = price.points(140)
    if points is None:
        return None
    rows = [(begin, anchor)]
    for stamp, value in points:
        if not all(_finite(x) for x in (stamp, value)):
            return None
        if begin < stamp < end:
            if stamp <= rows[-1][0]:
                return None
            rows.append((stamp, value))
    if len(rows) < 30:
        return None
    high = max(value for _, value in rows)
    low = min(value for _, value in rows)
    weights, first, second = [], [], []
    for i, (stamp, value) in enumerate(rows):
        right = rows[i + 1][0] if i + 1 < len(rows) else end
        weight = right - stamp
        if weight <= 0:
            return None
        delta = value - anchor
        weights.append(weight)
        first.append(weight * delta)
        second.append(weight * delta * delta)
    total = math.fsum(weights)
    mean_delta = math.fsum(first) / total
    variance = max(0.0, math.fsum(second) / total - mean_delta * mean_delta)
    return high, low, math.sqrt(variance)


def _ab_fair_spot(context):
    sp, pv = context.get("spot"), context.get("price")
    if sp is None or pv is None:
        return None
    if hasattr(pv, "fair_spot"):
        return pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    current = context.get("spot_price")
    if not _finite(current):
        return None
    diffs = []
    last_second = None
    for stamp, value in sp.points(60):
        second = int(stamp) // 1000
        if second == last_second:
            continue
        last_second = second
        ref = pv.value_at_ms(stamp, max_age_ms=2000)
        if _finite(value) and _finite(ref):
            diffs.append(float(value) - float(ref))
    if len(diffs) < 15:
        return None
    ordered = sorted(diffs)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    return float(current) - median


def _breakout(context):
    p = context["params"]
    if not p["entry_start"] <= context["elapsed"] <= p["entry_end"]:
        return None
    base = _time_weighted_base(context)
    if base is None:
        return None
    high, low, std = base
    if high - low > float(p["max_box_range"]) or not 0.5 <= std <= float(p["max_box_std"]):
        return None
    price = context["price"]
    rv180 = price.realized_volatility(window_seconds=180, min_samples=20)
    if _finite(rv180) and rv180 > float(p["max_rv_180"]):
        return None
    c15, c5 = price.change(15), price.change(5)
    if not all(_finite(x) for x in (c15, c5)):
        return None
    fair_spot = _ab_fair_spot(context)
    if not _finite(fair_spot):
        return None
    ref, target = context["reference"], context["target"]
    side = None
    if (
        ref > high + 4.0
        and ref > target + 8.0
        and fair_spot > high + 1.0
        and fair_spot > target + 8.0
        and c15 >= 20.0
        and c5 >= 2.0
    ):
        side = "up"
    elif (
        ref < low - 4.0
        and ref < target - 8.0
        and fair_spot < low - 1.0
        and fair_spot < target - 8.0
        and c15 <= -20.0
        and c5 <= -2.0
    ):
        side = "down"
    if side is None:
        return None
    return {"source": "breakout", "side": side, "amount": p["breakout_stake"]}


def _variance_ratio(price_view, window_seconds=120):
    pts = price_view.points(window_seconds)
    if len(pts) < 24:
        return None
    sampled = []
    last_t = None
    for ts, px in pts:
        if not _finite(px):
            continue
        if last_t is None or ts - last_t >= 950:
            sampled.append(float(px))
            last_t = ts
    if len(sampled) < 20:
        return None
    r1 = [sampled[i] - sampled[i - 1] for i in range(1, len(sampled))]
    r5 = [sampled[i] - sampled[i - 5] for i in range(5, len(sampled))]
    if len(r1) < 10 or len(r5) < 6:
        return None
    v1 = sum(x * x for x in r1) / len(r1)
    v5 = sum(x * x for x in r5) / len(r5)
    if v1 <= 1e-9:
        return None
    return v5 / (5.0 * v1)


def _ab_ready(context):
    p = context["params"]
    if not (context.get("data_quality") or {}).get("ready", False):
        return False
    if context.get("position"):
        return False
    elapsed = context.get("elapsed")
    if not _finite(elapsed) or not p["entry_start"] <= elapsed <= p["entry_end"]:
        return False
    sp = context.get("spot")
    if sp is None or not sp.has_continuous(p["continuous_lookback_seconds"]):
        return False
    if not _finite(sp.at(0, max_age_seconds=3)):
        return False
    if _ab_fair_spot(context) is None:
        return False
    fees = context.get("fees")
    return fees is not None and _finite(getattr(fees, "rate_bps", None))


def _ab_accept(context, decision):
    if decision is None:
        return None
    p = context["params"]
    side = decision.get("side")
    if side not in ("up", "down"):
        return None
    ask, bid, depth = (context.get(side + k) for k in ("_ask", "_bid", "_ask_size"))
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1 or depth <= 0:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"]:
        return None
    if ask - bid > p["max_spread"] + 1e-9:
        return None
    account = context.get("account") or {}
    cash, cap, risk = (account.get(k) for k in ("available_cash", "max_order_usdt", "daily_remaining_risk"))
    if not _finite(cash):
        return None
    limits = [float(cash), float(p["max_stake"]), float(decision.get("amount", p["stake"]))]
    if _finite(cap):
        limits.append(float(cap))
    if _finite(risk):
        limits.append(max(0.0, float(risk) - p["daily_safety_buffer"]))
    amount = math.floor((min(limits) + 1e-9) * 100) / 100
    if amount < p["min_stake"] or depth * ask < p["depth_multiplier"] * amount:
        return None
    decision = dict(decision, amount=amount)
    metadata = dict(decision.get("metadata") or {})
    metadata.update(
        strategy_family=p["series"],
        major_version=p["version"],
        source_family=p["source_family"],
        engine_revision=p["engine_revision"],
    )
    decision["metadata"] = metadata
    decision["reason"] = p["name"] + " | " + str(decision.get("reason", "signal"))
    return decision


def decide(context):
    if not _ab_ready(context):
        return None
    p = context["params"]
    remaining = context.get("remaining")
    if not _finite(remaining) or remaining < 35.0:
        return None
    if context.get("price") is None or not all(_finite(context.get(k)) for k in ("reference", "target")):
        return None
    vr = _variance_ratio(context["price"], 120)
    if vr is None or vr < float(p.get("min_trend_vr", 1.15)):
        return None
    rid = _get(context.get("round"), "id")
    if not rid or _session(context).get("last_signal_round") == rid:
        return None

    signal = _breakout(context)
    if signal is None:
        return None
    quote = _quote(context, signal["side"], p["breakout_ask_min"], p["breakout_ask_max"])
    if quote is None:
        return None
    proposal = {
        "side": signal["side"],
        "amount": signal["amount"],
        "hold_to_settlement": False,
        "reason": "D5.1_spot_confirmed_breakout",
        "metadata": {"quote": quote, "vr": round(vr, 3)},
    }
    accepted = _ab_accept(context, proposal)
    if accepted is not None:
        _session(context)["last_signal_round"] = rid
    return accepted


def should_exit(context):
    p = context["params"]
    pos = context.get("position") or {}
    side = pos.get("side")
    ref, target = context.get("reference"), context.get("target")
    if side not in ("up", "down") or not _finite(ref) or not _finite(target):
        return None
    direction = 1.0 if side == "up" else -1.0
    if (float(ref) - float(target)) * direction >= 0.0:
        return None
    bid = context.get(side + "_bid")
    if _finite(bid) and float(bid) <= float(p.get("collapse_exit_max_bid", 0.25)):
        return "D5.1_reversal_collapse_stop"
    return None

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
