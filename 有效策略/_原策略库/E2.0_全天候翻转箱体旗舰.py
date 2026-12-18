# -*- coding: utf-8 -*-
"""E2.0_全天候翻转箱体旗舰

核心逻辑（与 B5.0 结构性正交的全天候双体制镜像旗舰，24小时低重合运行）：
1. 欧美高波夜盘（21:00–08:00 BJT）：完整采用 E1.0 两大夜盘翻转核心（NT_VRev 现货领先V型翻转 120~245s + NT_Streak3_Flip 三连胜新鲜跨线反转 150~245s），均持有到期；
2. 亚欧稳态扩散盘（08:00–21:00 BJT）：采用低重合亚欧正交双核（150~245s）：
   - 亚欧核心一：时间加权箱体趋势突破（150~210s，VR_120 >= 1.15 + 去偏现货同侧 + 3s 防滞后，配套反转塌陷止损 bid <= 0.20）；
   - 亚欧核心二：期权隐含概率偏离（180~245s，|z_opt - z_chain| >= 0.80 + VR_120 >= 0.95 过滤纯震荡，持有到期），精准覆盖 B5.0 亚欧盘空窗；
3. 全天统一采用 0.25x 比例凯利（1.5~3.0U，锚定 40U）。
"""
import importlib.util
import math
import statistics
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_E1_PATH = Path(__file__).resolve().with_name("E1.0_夜盘翻转衰竭旗舰.py")
_E1_SPEC = importlib.util.spec_from_file_location("_btc_e10_night_ref", str(_E1_PATH))
_E1 = importlib.util.module_from_spec(_E1_SPEC)
_E1_SPEC.loader.exec_module(_E1)

_D53_PATH = Path(__file__).resolve().with_name("D5.3_趋势箱体隐含双核.py")
_D53_SPEC = importlib.util.spec_from_file_location("_btc_d53_ae_ref", str(_D53_PATH))
_D53 = importlib.util.module_from_spec(_D53_SPEC)
_D53_SPEC.loader.exec_module(_D53)

_NORM_INV = statistics.NormalDist().inv_cdf

ENABLED = True

STRATEGY = {
    "name": "E2.0_全天候翻转箱体旗舰",
    "series": "E",
    "version": "2.0",
    "category": "反转/正交",
    "source_family": "AllDay_Ortho_E10NT_D53AE",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.25,
    "entry_start": 120,
    "entry_end": 245,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.30,
    "max_entry_ask": 0.80,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "collapse_exit_max_bid": 0.20,
    "min_trend_vr": 1.15,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "family_principle": "亚欧箱体突破与隐含偏离(D5.3内核) + 夜盘V型翻转与三连胜反转(E1.0内核)的全天候正交双体制",
    "engine_revision": "08-21 BJT用D5.3亚欧双核(箱体止损+隐含偏离) + 21-08 BJT用E1.0夜盘双核(VRev+St3Flip)，0.25x凯利",
}


def _eval_ae_d53(context, p, hour, tag_prefix="E2.0"):
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    if rem <= 54.0 or not (150.0 <= el <= 245.0):
        return None
    ref = float(context["reference"])
    target = float(context["target"])
    pv = context["price"]
    sp = context.get("spot")

    # AE Core 1: D5.2 box breakout (150~210s), honoring min_clean_rounds=3 causally via rounds view
    if 150.0 <= el <= 210.0 and sp is not None:
        rid = _D53._get(context.get("round"), "id")
        sess = context["state"]["session"].setdefault(p["name"], {})
        c15, c5 = pv.change(15), pv.change(5)
        if rid and sess.get("last_signal_round") != rid and _KS.finite(c15) and _KS.finite(c5):
            side = None
            if ref > target + 8.0 and float(c15) >= 20.0 and float(c5) >= 2.0:
                side = "up"
            elif ref < target - 8.0 and float(c15) <= -20.0 and float(c5) <= -2.0:
                side = "down"
            if side is not None:
                direction = 1.0 if side == "up" else -1.0
                ask = context.get(side + "_ask")
                bid = context.get(side + "_bid")
                if (
                    _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                    and 0.48 <= float(ask) <= 0.78
                    and float(ask) - float(bid) <= 0.03 + 1e-9
                    and sp.has_continuous(120) and _KS.finite(sp.at(0, max_age_seconds=3))
                ):
                    rounds_view = context.get("rounds")
                    if rounds_view is None or len(rounds_view.at_elapsed(el, 3600.0)) >= 3:
                        sp_chg3 = sp.change(3)
                        if not _KS.finite(sp_chg3) or float(sp_chg3) * direction >= -2.0:
                            fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                            if _KS.finite(fair_sp) and (float(fair_sp) - target) * direction > 0.0:
                                vr = _D53._variance_ratio(pv, 120)
                                if vr is not None and vr >= float(p["min_trend_vr"]):
                                    base = _D53._time_weighted_base(context)
                                    if base is not None:
                                        high, low, std = base
                                        if (
                                            (high - low) <= 52.0 and 0.5 <= std <= 16.0
                                            and ((side == "up" and ref > high + 4.0) or (side == "down" and ref < low - 4.0))
                                        ):
                                            alpha = min(0.28, 0.20 + 0.08 * min(1.0, max(0.0, vr - float(p["min_trend_vr"]))))
                                            sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.3)
                                            if sized is not None:
                                                amt, be_p, edge, eff_alpha = sized
                                                sess["last_signal_round"] = rid
                                                return {
                                                    "side": side,
                                                    "amount": amt,
                                                    "hold_to_settlement": False,
                                                    "reason": f"{tag_prefix}_AE_box_vr={vr:.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                                    "metadata": {"regime": "AE", "core": "D5.2_box", "vr": round(vr, 3), "edge": round(edge, 4), "bjt_hour": hour},
                                                }

    # AE Core 2: A1.0 option-implied deviation (180~245s, VR_120 >= 0.95)
    return _eval_ae_zdiff(context, p, hour, tag_prefix=tag_prefix)


def _eval_ae_zdiff(context, p, hour, tag_prefix="E2.0"):
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    if rem <= 54.0 or not (180.0 <= el <= 245.0):
        return None
    ref = float(context["reference"])
    target = float(context["target"])
    pv = context["price"]
    sp = context.get("spot")
    if pv.has_continuous(180):
        ua = context.get("up_ask")
        ub = context.get("up_bid")
        if _KS.finite(ua) and _KS.finite(ub) and 0.0 < float(ub) <= float(ua) < 1.0 and float(ua) - float(ub) <= 0.02 + 1e-9:
            mid_up = 0.5 * (float(ua) + float(ub))
            if 0.04 < mid_up < 0.96:
                sig = pv.realized_volatility(window_seconds=180, min_samples=20)
                if _KS.finite(sig) and 0.18 <= float(sig) <= 7.5:
                    z_chain = (ref - target) / (float(sig) * math.sqrt(rem))
                    z_opt = _NORM_INV(mid_up)
                    z_diff = z_opt - z_chain
                    if abs(z_diff) >= 0.80:
                        side = "up" if z_diff > 0.0 else "down"
                        direction = 1.0 if side == "up" else -1.0
                        ask = context.get(side + "_ask")
                        bid = context.get(side + "_bid")
                        if (
                            _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                            and 0.55 <= float(ask) <= 0.80
                            and float(ask) - float(bid) <= 0.02 + 1e-9
                        ):
                            spot_ok = True
                            if sp is not None and sp.has_continuous(60):
                                fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                                if _KS.finite(fair_sp):
                                    sp_chg3 = sp.change(3)
                                    if _KS.finite(sp_chg3) and float(sp_chg3) * direction < -3.0:
                                        spot_ok = False
                            if spot_ok:
                                vr = _D53._variance_ratio(pv, 120)
                                if vr is None or vr >= 0.95:
                                    alpha = min(0.32, 0.18 + 0.18 * max(0.0, abs(z_diff) - 0.80))
                                    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.2)
                                    if sized is not None:
                                        amt, be_p, edge, eff_alpha = sized
                                        return {
                                            "side": side,
                                            "amount": amt,
                                            "hold_to_settlement": True,
                                            "reason": f"{tag_prefix}_AE_Q1_zd={z_diff:+.2f}_ask={float(ask):.2f}_s={amt:.2f}",
                                            "metadata": {"regime": "AE", "core": "A1.0_zdiff", "z_diff": round(z_diff, 4), "edge": round(edge, 4), "bjt_hour": hour},
                                        }
    return None


def decide(context):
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
        return _eval_ae_d53(context, p, hour, tag_prefix="E2.0")
    return _E1.eval_night_cores(context, p, hour, tag_prefix="E2.0")


def should_exit(context):
    return _D53.should_exit(context)
