"""D5.4_分位箱体双源突破
以驻留时间分位数削弱瞬时尖峰，突破幅度随箱体波动调整，保留原反转退出。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

ENABLED = True

STRATEGY = {
    "name": "D5.4_分位箱体双源突破",
    "series": "D",
    "version": "5.4",
    "category": "突破/接力",
    "source_family": "D5.0_BoxBreakout",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 155,
    "entry_end": 205,
    "lookback": 15,
    "trend_lookback": 140,
    "continuous_lookback_seconds": 140,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 3,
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
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
}


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _time_weighted_base(context):
    quality = context.get("data_quality")
    continuous = _get(quality, "continuous_seconds")
    if not _KS.finite(continuous) or float(continuous) < 140.0:
        return None
    start_ts = _get(context.get("round"), "start")
    if not _KS.finite(start_ts):
        return None
    now_ms = (float(start_ts) + float(context["elapsed"])) * 1000.0
    begin, end = now_ms - 140000.0, now_ms - 20000.0
    pv = context["price"]
    anchor = pv.value_at_ms(begin, max_age_ms=1500)
    if not _KS.finite(anchor):
        return None
    points = pv.points(140)
    if points is None:
        return None
    rows = [(begin, float(anchor))]
    for stamp, value in points:
        if not (_KS.finite(stamp) and _KS.finite(value)):
            return None
        if begin < stamp < end:
            if stamp <= rows[-1][0]:
                return None
            rows.append((stamp, float(value)))
    if len(rows) < 30:
        return None

    weighted = []
    for i,(stamp,value) in enumerate(rows):
        right = rows[i+1][0] if i+1 < len(rows) else end
        if not 0 < right-stamp <= 5000:
            return None
        weighted.append((value, right-stamp))
    weighted.sort()
    total = end-begin
    def quantile(q):
        acc = 0
        for value, weight in weighted:
            acc += weight
            if acc >= q*total:
                return value
        return weighted[-1][0]
    lo,hi = quantile(.04),quantile(.96)
    # 对两端缩尾，再计算时间加权标准差。
    ws = [(max(lo,min(hi,v)), w/total) for v,w in weighted]
    center = math.fsum(v*w for v,w in ws)
    return hi,lo,math.sqrt(math.fsum(w*(v-center)**2 for v,w in ws))


def _variance_ratio(pv, window_seconds=120):
    pts = pv.points(window_seconds)
    if len(pts) < 24:
        return None
    sampled = []
    last_t = None
    for ts, px in pts:
        if not _KS.finite(px):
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
    if context.get("position") or not _get(context.get("data_quality"), "ready", False):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(x) for x in (el, rem, ref, target)) or rem <= 50.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _KS.finite(sp.at(0, max_age_seconds=3)):
        return None
    fair = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair):
        return None

    vr = _variance_ratio(pv, 120)
    if vr is None or vr < float(p["min_trend_vr"]):
        return None

    rid = _get(context.get("round"), "id")
    sess = context["state"]["session"].setdefault(STRATEGY["name"], {})
    if not rid or sess.get("last_signal_round") == rid:
        return None

    base = _time_weighted_base(context)
    if base is None:
        return None
    high, low, std = base
    if (high - low) > 52.0 or not (0.5 <= std <= 16.0):
        return None

    c15, c5 = pv.change(15), pv.change(5)
    if not (_KS.finite(c15) and _KS.finite(c5)):
        return None

    sign = 1 if ref > high else -1 if ref < low else 0
    if not sign:
        return None
    boundary = high if sign > 0 else low
    side = 'up' if sign > 0 else 'down'
    buffer = max(3., .6*std)
    if sign*(ref-boundary) < buffer or sign*(fair-boundary) < .5*buffer:
        return None
    if sign*(ref-target) < max(7.,std) or sign*(fair-target) <= 0:
        return None
    if sign*c15 < max(12.,1.7*std) or sign*c5 < max(1.,.18*std):
        return None
    # 至少两个独立报价在突破侧，不能由同一条陈旧报价凑数。
    recent = pv.points(4)
    held = set()
    for t,v in reversed(recent):
        if not _KS.finite(v) or sign*(v-boundary)<=0:
            break
        held.add(int(t//1000))
        oldest = t
    if len(held)<2 or recent[-1][0]-oldest<1000 or pv.now_ms-recent[-1][0]>2000:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    alpha = min(0.28, 0.20 + 0.08 * min(1.0, max(0.0, vr - float(p["min_trend_vr"]))))
    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=p["depth_multiplier"])
    if sized is None or not _KS.finite(context.get(side+"_ask_size")):
        return None
    amt, be_p, edge, eff_alpha = sized

    sess["last_signal_round"] = rid
    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": False,
        "reason": f"D5.4_box_vr={vr:.2f}_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "confirmed_seconds": len(held),
            "box_high": round(high, 2),
            "box_low": round(low, 2),
            "box_std": round(std, 2),
            "vr": round(vr, 3),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(eff_alpha, 4),
        },
    }


def should_exit(context):
    p = context["params"]
    pos = context.get("position") or {}
    side = pos.get("side")
    ref, target = context.get("reference"), context.get("target")
    if side not in ("up", "down") or not (_KS.finite(ref) and _KS.finite(target)):
        return None
    direction = 1.0 if side == "up" else -1.0
    if (float(ref) - float(target)) * direction >= 0.0:
        return None
    bid = context.get(side + "_bid")
    if _KS.finite(bid) and float(bid) <= float(p.get("collapse_exit_max_bid", 0.25)):
        return "box_reversal_collapse_stop"
    return None
