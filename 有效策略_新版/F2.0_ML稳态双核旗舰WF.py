# -*- coding: utf-8 -*-
"""F2.0_ML稳态双核旗舰WF

核心逻辑（Walk-Forward ML + v13 前半程稳态补强，去尾盘毒流 + 统一 0.25x 凯利）：
1. 核心一（F3.0 Walk-Forward 8折三模型融合，165~255s 离散刻度，ask ∈ [0.54, 0.80]，阈值 3.0%）：
   完全复用 _ml_wf_20261214/F_MIX.json 严格滚动无未来函数模型；
2. 核心二（v13 稳态单边补强，180~186s，ask ∈ [0.48, 0.78]）：
   替换原 F3.1 的 H2.1 尾盘狙击毒流兜底，采用比例凯利消除高价反加仓；
3. 双核统一使用 0.25x 分数凯利（锚定 45U）按 1.5~3.0U 下注并持有到期。
"""
import importlib.util
import math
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
    "F2.0_ML稳态双核旗舰WF",
    "2.0",
    "F_MIX.json",
    "ce8e27fd9b34ca4120c19a843a9580334b8b3c280089061bea2dbbd815d8db5a",
    {
        "task": "F",
        "horizon": 0,
        "entry_start": 165,
        "entry_end": 255,
        "min_ask": 0.54,
        "max_ask": 0.80,
        "threshold": 0.030,
        "penalty": 0.25,
        "stake": 1.5,
        "min_stake": 1.5,
        "max_stake": 3.0,
        "dynamic": False,
        "daily_safety_buffer": 0.5,
    },
)
STRATEGY.update(
    kelly_bankroll=45.0,
    kelly_fraction=0.25,
    min_stake=1.5,
    max_stake=3.0,
    stake=1.5,
    entry_start=165,
    entry_end=255,
    min_entry_ask=0.48,
    max_entry_ask=0.80,
    max_spread=0.03,
    depth_multiplier=1.5,
    # v13 fallback settings
    v13_start=180,
    v13_end=186,
    v13_ask_min=0.48,
    v13_ask_max=0.78,
    screen_seconds=150,
    max_danger_1=3,
    max_danger_2=2,
    max_danger_3=1,
    max_near_duration=30.0,
    minimum_near_band=8.0,
    maximum_near_band=30.0,
    near_band_vol_multiple=0.80,
    max_screen_sigma=6.5,
    source_family="ML_WF_v13_DualCore",
    engine_revision="WF三模型融合(thr=0.030) + v13比例凯利补强 + 统一0.25x凯利(1.5-3.0U, 锚定45U)",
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

    # Core 1: Walk-Forward ML (165~255s discrete ticks)
    plan = _ml_decide(context)
    if plan is not None:
        meta = dict(plan.get("metadata") or {})
        side = plan.get("side")
        ask = context.get(str(side) + "_ask")
        pred = meta.get("pred")
        sd = meta.get("sd", 0.0)
        if _KS.finite(ask) and _KS.finite(pred) and _KS.finite(sd):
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
                meta.update(core="ML_WF", be_prob=round(be_p, 4), unified_edge=round(edge, 4), f_star=round(f_star, 4))
                plan["metadata"] = meta
                plan["reason"] = f"F2.0_C1_WF_edge={edge:+.3f}_ask={float(ask):.2f}_s={amt:.2f}"
                return plan
        session = (context.get("state") or {}).get("session")
        if session is not None:
            session.pop("_mlwf_sent", None)

    # Core 2: v13 前半程稳态单边补强 (180~186s)
    if not (p["v13_start"] <= el <= p["v13_end"]):
        return None
    ref = context.get("reference")
    target = context.get("target")
    pv = context.get("price")
    fees = context.get("fees")
    if pv is None or fees is None or not (_KS.finite(ref) and _KS.finite(target)):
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
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None
    if not (p["v13_ask_min"] <= float(ask) <= p["v13_ask_max"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    d3 = scr["crossings"][2]
    alpha = 0.25 if d3 == 0 else 0.17

    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.15)
    if sized is None:
        return None
    amt, be_p, edge, eff_alpha = sized
    p_win = min(0.95, be_p + eff_alpha * (1.0 - be_p))

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"F2.0_C2_v13_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "core": "v13",
            "p_win": round(p_win, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(eff_alpha, 4),
        },
    }
