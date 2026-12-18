"""J1.1_双源折价回撤压力
两路价格取更保守的领先幅度，扣除近期六秒逆向变动的九十分位后复核折价。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_G1_PATH = Path(__file__).resolve().with_name("G1.0_折价翻转双体制旗舰.py")
_G1_SPEC = importlib.util.spec_from_file_location("_btc_g10_j_ref", str(_G1_PATH))
_G1 = importlib.util.module_from_spec(_G1_SPEC)
_G1_SPEC.loader.exec_module(_G1)

_G2_PATH = Path(__file__).resolve().with_name("G2.0_折价翻转极稳旗舰.py")
_G2_SPEC = importlib.util.spec_from_file_location("_btc_g20_j_ref", str(_G2_PATH))
_G2 = importlib.util.module_from_spec(_G2_SPEC)
_G2_SPEC.loader.exec_module(_G2)

ENABLED = True

STRATEGY = {
    "name": "J1.1_双源折价回撤压力",
    "series": "J",
    "version": "1.1",
    "category": "折价/稳态",
    "source_family": "PureDiscount_H3_58_HighFav_80_88",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.25,
    "entry_start": 170,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.58,
    "max_entry_ask": 0.88,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "min_discount": 0.055,
    "min_edge": 0.030,
    "max_vol_ratio": 2.0,
}


def _candidate(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None:
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    pv = context.get("price")
    fees = context.get("fees")
    if pv is None or fees is None or not all(_KS.finite(v) for v in (el, rem, ref, target)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None
    if 8 <= hour < 21:
        plan = _G1.eval_ae_h3_58(context, p, hour, tag_prefix="J1.1")
        if plan is not None:
            return plan
    return _G2.eval_high_fav(context, p, hour, tag_prefix="J1.1")


def decide(context):
    plan = _candidate(context)
    if not plan:
        return None
    pv = context["price"]
    side = plan["side"]
    d = 1 if side=="up" else -1
    rem = context["remaining"]
    fair = _KS.fair_spot(context)
    ask = context.get(side+"_ask")
    depth = context.get(side+"_ask_size")
    slow = pv.realized_volatility(window_seconds=180,min_samples=20)
    fast = pv.realized_volatility(window_seconds=15,min_samples=5)
    if not all(_KS.finite(v) for v in (fair,ask,depth,slow,fast)) or min(rem,ask,depth,slow)<=0:
        return None
    # 从现在向过去采样，方向相反的变化为正损失。
    path = [context["reference"]]+[pv.at(i,max_age_seconds=3) for i in range(6,121,6)]
    if not all(_KS.finite(v) for v in path):
        return None
    loss = sorted(max(0.,d*(past-now)) for now,past in zip(path,path[1:]))[17]
    lead = min(d*(v-context["target"]) for v in (path[0],fair))
    if lead<=loss:
        return None
    z = (lead-loss)/(max(fast,slow)*math.sqrt(rem))
    stressed = _KS.t4_cdf(z*_KS.SCALE_T4)
    be = context["fees"].break_even_probability(ask)
    if not (_KS.finite(be) and _KS.finite(stressed)) or stressed<=be+.005:
        return None
    meta = dict(plan["metadata"])
    weight = min(1.,(stressed-be)/max(.005,meta["edge"]))
    floor = context["params"]["min_stake"]
    raw = plan["amount"]
    amt = math.floor(min(raw, floor+weight*(raw-floor), depth*ask/1.4)*100+1e-9)/100
    if amt<floor:
        return None
    meta.update(adverse_6s=round(loss,3), stress_prob=round(stressed,5), final_amount=amt)
    return dict(plan,amount=amt,metadata=meta,reason=f"J1.1_{meta['core']}_stress={stressed:.3f}_s={amt:.2f}")
