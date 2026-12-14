# -*- coding: utf-8 -*-
"""API v2：R3趋势 + N1时间窗突破；独立触发、同向合并，每轮一个信号。"""
import math

ENABLED = True

STRATEGY = {
    "name": "旧5.0_合并01趋势与突破",
    "series": "旧",
    "version": "1.0",
    "source_family": "合并01_趋势与突破",
    "category": "趋势/路径",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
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
    "trend_stake": 2.40,
    "breakout_stake": 2.35,
    "trend_ask_min": 0.56,
    "trend_ask_max": 0.65,
    "breakout_ask_min": 0.48,
    "breakout_ask_max": 0.77,
    "min_stake": 1.0,
    "max_stake": 4.0,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
    "daily_safety_buffer": 0.5,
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


def _trend(context):
    # 保留R3的趋势信号，不叠加零漂移概率过滤。
    if not 120 <= context["elapsed"] <= 185:
        return None
    ref, target, twap = context.get("reference"), context.get("target"), context.get("twap_60")
    if not all(_finite(x) for x in (ref, target, twap)):
        return None
    price = context["price"]
    c20, c5, slope = price.change(20), price.change(5), price.slope(60)
    if not all(_finite(x) for x in (c20, c5, slope)):
        return None
    d = ref - target
    direction = 1 if d > 0 else -1
    if not 16.0 <= abs(d) <= 27.5:
        return None
    if not (direction * (ref - twap) > 5.0 and direction * c20 >= 18.0
            and direction * c5 >= 2.0 and direction * slope >= 0.35):
        return None
    return {"source": "trend", "side": "up" if direction > 0 else "down",
            "amount": context["params"]["trend_stake"]}


def _time_weighted_base(context):
    # 对[t-140秒,t-20秒)积分。使用价格的真实毫秒时间戳，非“最后20个样本”。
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
    # 零阶保持：每个已知报价只对它出现后的时间区间贡献权重。
    # 以anchor中心化计算二阶矩，避免BTC大价格平方相减的精度损失。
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


def _breakout(context):
    if not 155 <= context["elapsed"] <= 205:
        return None
    base = _time_weighted_base(context)
    if base is None:
        return None
    high, low, std = base
    if high - low > 52.0 or not 0.5 <= std <= 16.0:
        return None
    price = context["price"]
    c15, c5 = price.change(15), price.change(5)
    if not all(_finite(x) for x in (c15, c5)):
        return None
    ref, target = context["reference"], context["target"]
    side = None
    if ref > high + 4.0 and ref > target + 8.0 and c15 >= 20.0 and c5 >= 2.0:
        side = "up"
    elif ref < low - 4.0 and ref < target - 8.0 and c15 <= -20.0 and c5 <= -2.0:
        side = "down"
    if side is None:
        return None
    return {"source": "breakout", "side": side,
            "amount": context["params"]["breakout_stake"]}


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


def decide(context):
    p = context["params"]
    elapsed, remaining = context.get("elapsed"), context.get("remaining")
    if not all(_finite(x) for x in (elapsed, remaining)) or remaining < 35.0:
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"]:
        return None
    if not _get(context.get("data_quality"), "ready", False):
        return None
    if context.get("price") is None or not all(_finite(context.get(k)) for k in ("reference", "target")):
        return None
    vr = _variance_ratio(context["price"], 120)
    if vr is None or vr < float(p.get("min_trend_vr", 1.15)):
        return None
    rid = _get(context.get("round"), "id")
    if not rid or _session(context).get("last_signal_round") == rid:
        return None

    candidates = []
    # 两个分支分别满足自己的盘口区间才参与合并。
    for branch in (_trend, _breakout):
        signal = branch(context)
        if signal is None:
            continue
        source = signal["source"]
        quote = _quote(context, signal["side"], p[source + "_ask_min"], p[source + "_ask_max"])
        if quote is None or not _finite(signal["amount"]) or signal["amount"] <= 0:
            continue
        signal["quote"] = quote
        candidates.append(signal)
    if not candidates or len({signal["side"] for signal in candidates}) != 1:
        return None
    # 同向共振不叠加本金；固定顺序优先使用R3的仓位，不用虚构胜率打分。
    chosen = candidates[0]
    sources = [signal["source"] for signal in candidates]
    _session(context)["last_signal_round"] = rid
    return {"side": chosen["side"], "amount": chosen["amount"],
            "hold_to_settlement": False, "reason": "merged01_" + "+".join(sources),
            "metadata": {"sources": sources, "quote": chosen["quote"]}}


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
        return "merged01_reversal_collapse_stop"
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
