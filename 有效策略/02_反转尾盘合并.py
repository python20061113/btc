# -*- coding: utf-8 -*-
"""API v2：R1极值反转 + R4尾盘扩散；分时路由，每轮一个信号。"""
import math

ENABLED = True

STRATEGY = {
    "name": "合并02_极值反转与尾盘",
    "mode": "momentum",
    "stake": 2.45,
    "entry_start": 135,
    "entry_end": 285,
    "lookback": 15,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.32,
    "max_entry_ask": 0.82,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 3,
    "reversal_stake": 2.45,
    "late_stake": 2.40,
    "reversal_ask_min": 0.32,
    "reversal_ask_max": 0.44,
    "late_ask_min": 0.60,
    "late_ask_max": 0.82,
    "late_min_z": 1.70,
    "late_min_edge": 0.035,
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
    if ask - bid > p["max_spread"]:
        return None
    fees = context.get("fees")
    if fees is None:
        return None
    be = fees.break_even_probability(ask)
    if not _finite(be) or not ask <= be < 1:
        return None
    return {"ask": ask, "bid": bid, "break_even_probability": be}


def _reversal(context):
    # 保留R1的距离与低价带，不混入N3的宽松报价范围。
    price = context["price"]
    c15, c5, slope = price.change(15), price.change(5), price.slope(20)
    if not all(_finite(x) for x in (c15, c5, slope)):
        return None
    distance = context["reference"] - context["target"]
    if not 36.0 <= abs(distance) <= 85.0:
        return None
    # 高于目标时买跌，低于目标时买涨；三个短期动量都须已经反向。
    direction = -1 if distance > 0 else 1
    if not (direction * c15 >= 12.0 and direction * c5 >= 3.0
            and direction * slope >= 0.35):
        return None
    return {"source": "reversal", "side": "up" if direction > 0 else "down",
            "amount": context["params"]["reversal_stake"]}


def _late(context):
    remaining, sigma = context["remaining"], context.get("volatility_per_s")
    if remaining <= 12.0 or not _finite(sigma) or sigma <= 0:
        return None
    # sigma单位为美元/sqrt(秒)。只在尾盘分支使用零漂移扩散假设。
    denominator = sigma * math.sqrt(remaining)
    if not _finite(denominator) or denominator <= 0:
        return None
    z = (context["reference"] - context["target"]) / denominator
    if not _finite(z):
        return None
    p = context["params"]
    if abs(z) < p["late_min_z"]:
        return None
    direction = 1 if z > 0 else -1
    price = context["price"]
    c10, slope = price.change(10), price.slope(30)
    if not all(_finite(x) for x in (c10, slope)):
        return None
    if direction * c10 < -1.5 or direction * slope < -0.08:
        return None
    # erfc直接计算获胜方向概率，避免1-Phi(z)的相减精度损失。
    model_p = 0.5 * math.erfc(-abs(z) / math.sqrt(2.0))
    return {"source": "late", "side": "up" if direction > 0 else "down",
            "amount": p["late_stake"], "model_probability": model_p, "z": z}


def decide(context):
    p = context["params"]
    elapsed, remaining = context.get("elapsed"), context.get("remaining")
    if not all(_finite(x) for x in (elapsed, remaining)) or remaining <= 0:
        return None
    if not p["entry_start"] <= elapsed <= p["entry_end"]:
        return None
    if not _get(context.get("data_quality"), "ready", False):
        return None
    if context.get("price") is None or not all(_finite(context.get(k)) for k in ("reference", "target")):
        return None
    rid = _get(context.get("round"), "id")
    if not rid or _session(context).get("last_signal_round") == rid:
        return None

    if 135 <= elapsed <= 215:
        signal = _reversal(context)
    elif 220 <= elapsed <= 285:
        signal = _late(context)
    else:
        return None
    if signal is None:
        return None
    source = signal["source"]
    quote = _quote(context, signal["side"], p[source + "_ask_min"], p[source + "_ask_max"])
    if quote is None or not _finite(signal["amount"]) or signal["amount"] <= 0:
        return None
    metadata = {"source": source, "quote": quote}
    if source == "late":
        edge = signal["model_probability"] - quote["break_even_probability"]
        if edge < p["late_min_edge"]:
            return None
        metadata.update(model_probability=signal["model_probability"], probability_edge=edge, z=signal["z"])
    # 只标记发出过信号，不伪造订单成交和日盈亏。
    # 中段发出信号后，本局不再发尾盘信号；拒单也不重复发单。
    _session(context)["last_signal_round"] = rid
    return {"side": signal["side"], "amount": signal["amount"],
            "hold_to_settlement": True, "reason": "merged02_" + source,
            "metadata": metadata}
