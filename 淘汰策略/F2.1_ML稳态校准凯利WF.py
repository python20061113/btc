# -*- coding: utf-8 -*-
"""F2.1_ML稳态校准凯利WF

核心逻辑（吸取 F3.0 最优 threshold=0.025 / min_stake=1.0 与 F2.0 稳态双核，砍掉 <180s 低效噪声）：
1. 核心一（Walk-Forward 8折融合，180~255s，threshold=0.025，ask ∈ [0.54, 0.80]）：
   复用严格无未来函数 _ml_wf_20261214/F_MIX.json，剔除 165~179s 低效噪声明细，新增 vol_ratio <= 2.2 防脉冲，按 0.25x 凯利（1.0~3.0U）精确缩放；
2. 核心二（v13 稳态单边补强，180~186s，ask ∈ [0.48, 0.78]）：
   新增 vol_ratio <= 2.0 过滤并按比例 0.25x 凯利（1.0~2.8U）温和兜底补单。
"""
import importlib.util
from hashlib import sha256
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_dir = Path(__file__).resolve().parent / "_ml_wf_20261214"
_src = (_dir / "runtime.py").read_bytes()
if sha256(_src).hexdigest() != "d8a82ef08450b921a92a1e0065297bcc4d9c9b61bd2b5471759c05a6b0db4de3":
    raise ValueError("F 系列 WF 运行库校验失败")
_env = {"__name__": "_ml_wf_20261214", "__file__": str(_dir / "runtime.py")}
exec(compile(_src, _env["__file__"], "exec"), _env)

ENABLED = True
STRATEGY, _ml_decide, _ml_exit = _env["setup"](
    _dir,
    "F2.1_ML稳态校准凯利WF",
    "2.1",
    "F_MIX.json",
    "ce8e27fd9b34ca4120c19a843a9580334b8b3c280089061bea2dbbd815d8db5a",
    {
        "task": "F",
        "horizon": 0,
        "entry_start": 180,
        "entry_end": 255,
        "min_ask": 0.54,
        "max_ask": 0.80,
        "threshold": 0.025,
        "penalty": 0.25,
        "stake": 1.0,
        "min_stake": 1.0,
        "max_stake": 3.0,
        "dynamic": False,
        "daily_safety_buffer": 0.5,
    },
)
STRATEGY.update(
    kelly_bankroll=45.0,
    kelly_fraction=0.25,
    min_stake=1.0,
    max_stake=3.0,
    stake=1.0,
    entry_start=180,
    entry_end=255,
    min_entry_ask=0.48,
    max_entry_ask=0.80,
    max_spread=0.03,
    depth_multiplier=1.5,
    v13_start=180,
    v13_end=186,
    v13_ask_min=0.48,
    v13_ask_max=0.78,
    v13_max_stake=2.8,
    screen_seconds=150,
    max_danger_1=3,
    max_danger_2=2,
    max_danger_3=1,
    max_near_duration=30.0,
    minimum_near_band=8.0,
    maximum_near_band=30.0,
    near_band_vol_multiple=0.80,
    max_screen_sigma=6.5,
    source_family="ML_WF_v13_Calibrated",
    engine_revision="180~255s WF融合(thr=0.025, min=1.0U) + vr<=2.2防脉冲 + v13比例凯利补强(1.0-2.8U)",
)
if _ml_exit is not None:
    should_exit = _ml_exit


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    if not (_KS.finite(el) and _KS.finite(rem)) or float(rem) < 44.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")

    # Core 1: Walk-Forward ML (180~255s discrete ticks)
    plan = _ml_decide(context)
    if plan is not None:
        vr = _KS.vol_ratio(pv, 15, 180)
        vr_ok = _KS.finite(vr) and float(vr) <= 2.2
        meta = dict(plan.get("metadata") or {})
        side = plan.get("side")
        ask = context.get(str(side) + "_ask")
        pred = meta.get("pred")
        sd = meta.get("sd", 0.0)
        if vr_ok and _KS.finite(ask) and _KS.finite(pred) and _KS.finite(sd):
            p_win = float(pred) - 0.25 * float(sd)
            sized = _KS.kelly_stake(
                context,
                side,
                ask,
                p_win,
                params=p,
                depth_multiplier=p.get("depth_multiplier", 1.5),
                require_positive_edge=True,
            )
            if sized is not None:
                amt, be_p, edge, f_star = sized
                plan = dict(plan)
                plan["amount"] = amt
                meta.update(core="ML_WF", vol_ratio=round(float(vr), 3), be_prob=round(be_p, 4), unified_edge=round(edge, 4), f_star=round(f_star, 4))
                plan["metadata"] = meta
                plan["reason"] = f"F2.1_C1_WF_edge={edge:+.3f}_ask={float(ask):.2f}_s={amt:.2f}"
                return plan
        session = (context.get("state") or {}).get("session")
        if session is not None:
            session.pop("_mlwf_sent", None)

    # Core 2: v13 前半程稳态单边补强 (180~186s)
    if not (p["v13_start"] <= el <= p["v13_end"]):
        return None
    ref = context.get("reference")
    target = context.get("target")
    fees = context.get("fees")
    if pv is None or fees is None or not (_KS.finite(ref) and _KS.finite(target)):
        return None

    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > 2.0:
        return None

    scr = _KS.screen_v13(context, p, state_prefix="v13")
    if scr is None:
        return None
    dist = float(ref) - float(target)
    if dist == 0.0:
        return None
    side = "up" if dist > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    slope_60 = pv.slope(60)
    if not _KS.finite(slope_60) or float(slope_60) * direction < 0.0:
        context["state"]["round"]["v13_blocked"] = True
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0):
        return None
    if not (p["v13_ask_min"] <= float(ask) <= p["v13_ask_max"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    d3 = scr["crossings"][2]
    alpha = 0.25 if d3 == 0 else 0.17

    p_v13 = dict(p, max_stake=float(p.get("v13_max_stake", 2.8)))
    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p_v13, depth_multiplier=1.15)
    if sized is None:
        return None
    amt, be_p, edge, eff_alpha = sized
    p_win = min(0.95, be_p + eff_alpha * (1.0 - be_p))

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"F2.1_C2_v13_ask={float(ask):.2f}_s={amt:.2f}",
        "metadata": {
            "core": "v13",
            "vol_ratio": round(float(vr), 3),
            "p_win": round(p_win, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(eff_alpha, 4),
        },
    }
