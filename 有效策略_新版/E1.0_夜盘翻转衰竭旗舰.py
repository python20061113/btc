# -*- coding: utf-8 -*-
"""E1.0_夜盘翻转衰竭旗舰

核心逻辑（与 B5.0 完全正交的欧美夜盘反转与连胜衰竭双核旗舰，21:00–08:00 BJT）：
1. 夜盘核心一（NT_VRev 现货领先 V 型跨线翻转，120~245s，ask ∈ [0.30, 0.62]）：
   过去 [t-90s, t-12s] 预言机曾在目标价反侧偏离 >= $30，当前去偏币安现货已反向突破目标价 >= $10 且领先预言机 >= $5，
   叠加 5s/15s 现货动量加速（>= $5 / >= $15）、短长波动率稳定（VR <= 1.55）与盘口订单流非逆向（OFI10 >= 0），
   在 B5.0 无法参与的翻转低赔率区间（均价 ~0.59）捕捉高赔率反弹，持有到期；
2. 夜盘核心二（NT_Streak3_Flip 三连胜跨线衰竭反转，150~245s，ask ∈ [0.48, 0.78]）：
   因果核验前 3 局及以上连续同向结算后，当前局在过去 60s 内已至少跨线 1 次（c60 >= 1，天然与 B5.0 的零跨线互斥），
   预言机与去偏现货双双反转站稳目标价另一侧 >= $15 且 3s 现货无急反，持有到期；
3. 全程严格统一 0.25x 分数凯利（1.5~3.0U，锚定 40U），与 B5.0 轮次重合仅 ~6–10%。
"""
import importlib.util
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

ENABLED = True

STRATEGY = {
    "name": "E1.0_夜盘翻转衰竭旗舰",
    "series": "E",
    "version": "1.0",
    "category": "反转/套利",
    "source_family": "Night_VRev_Streak3Flip",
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
    "history_lookback_seconds": 2400,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.30,
    "max_entry_ask": 0.78,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "family_principle": "欧美夜盘现货领先V型跨线翻转与多连胜衰竭反转的正交双核",
    "engine_revision": "21-08 BJT运行NT_VRev(120-245s, ask 0.30-0.62)+NT_Streak3_Flip(150-245s, c60>=1)，0.25x凯利",
}


def _prior_streak(context):
    """P1-8 修复：直接基于因果 price_view 端点核验前序 5m 局胜负，不再因局中 t=150s 偶发缺点中断连胜计数。"""
    r_state = context["state"]["round"]
    cached = r_state.get("_e_streak")
    if cached is not None:
        return cached
    pv = context.get("price")
    r_info = context.get("round") or {}
    cur_start = r_info.get("start")
    if pv is None or not _KS.finite(cur_start):
        r_state["_e_streak"] = (None, 0)
        return r_state["_e_streak"]

    expected_start = int(float(cur_start)) // 300 * 300 - 300
    first_win = None
    cnt = 0
    for _ in range(8):
        s_ms = expected_start * 1000
        e_ms = (expected_start + 300) * 1000
        p0 = pv.value_at_ms(s_ms, max_age_ms=3000)
        p1 = pv.value_at_ms(e_ms, max_age_ms=3000)
        if not (_KS.finite(p0) and _KS.finite(p1)) or float(p1) == float(p0):
            break
        w = 1 if float(p1) > float(p0) else -1
        if first_win is None:
            first_win = w
            cnt = 1
        elif w == first_win:
            cnt += 1
        else:
            break
        expected_start -= 300

    res = (("up" if first_win > 0 else "down"), cnt) if first_win is not None else (None, 0)
    r_state["_e_streak"] = res
    return res


def _count_crossings_60(pv, ref, target):
    vals = [float(ref)]
    for k in range(5, 61, 5):
        v = pv.at(k, max_age_seconds=4)
        if not _KS.finite(v):
            return 0
        vals.append(float(v))
    prev_pos = vals[0] > target
    crosses = 0
    for v in vals[1:]:
        cur_pos = v > target
        if cur_pos != prev_pos:
            crosses += 1
        prev_pos = cur_pos
    return crosses


def eval_night_cores(context, p, hour, tag_prefix="E1.0"):
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    if rem <= 50.0 or not (120.0 <= el <= 245.0):
        return None

    ref = float(context["reference"])
    target = float(context["target"])
    pv = context["price"]
    sp = context.get("spot")
    book = context.get("book")
    if sp is None or not sp.has_continuous(60) or not _KS.finite(sp.at(0, max_age_seconds=3)):
        return None

    # Night Core 1: Spot-led V-shape cross-target reversal (120~245s, ask ∈ [0.30, 0.62], 无量纲价格比例缩放)
    sc = _KS.price_scale(target)
    sp5 = sp.change(5)
    sp15 = sp.change(15)
    if _KS.finite(sp5) and _KS.finite(sp15) and abs(float(sp5)) >= 5.0 * sc and abs(float(sp15)) >= 15.0 * sc:
        cand_side = "up" if float(sp15) > 0.0 else "down"
        sgn = 1.0 if cand_side == "up" else -1.0
        if float(sp5) * sgn >= 5.0 * sc and float(sp15) * sgn >= 15.0 * sc:
            ask = context.get(cand_side + "_ask")
            bid = context.get(cand_side + "_bid")
            if (
                _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                and 0.30 <= float(ask) <= 0.62
                and float(ask) - float(bid) <= 0.025 + 1e-9
            ):
                fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                if _KS.finite(fair_sp):
                    d_sp = (float(fair_sp) - target) * sgn
                    lead = (float(fair_sp) - ref) * sgn
                    if d_sp >= 10.0 * sc and lead >= 5.0 * sc and pv.has_continuous(180):
                        vr = _KS.vol_ratio(pv, 15, 180)
                        if _KS.finite(vr) and float(vr) <= 1.55:
                            ofi_ok = True
                            if book is not None:
                                ofi10 = book.order_flow_imbalance(cand_side, window_seconds=10, normalized=True)
                                if _KS.finite(ofi10) and float(ofi10) < 0.0:
                                    ofi_ok = False
                            if ofi_ok:
                                opp_ext = 0.0
                                for k in range(12, 91, 6):
                                    vk = pv.at(k, max_age_seconds=4)
                                    if _KS.finite(vk):
                                        exc = -sgn * (float(vk) - target)
                                        if exc > opp_ext:
                                            opp_ext = exc
                                if opp_ext >= 30.0 * sc:
                                    alpha = 0.28 if (opp_ext >= 45.0 * sc and lead >= 8.0 * sc) else 0.24
                                    sized = _KS.proportional_kelly_stake(context, cand_side, ask, alpha, params=p, depth_multiplier=1.25)
                                    if sized is not None:
                                        amt, be_p, edge, eff_alpha = sized
                                        return {
                                            "side": cand_side,
                                            "amount": amt,
                                            "hold_to_settlement": True,
                                            "reason": f"{tag_prefix}_NT_VRev_ext={opp_ext:.0f}_ld={lead:.0f}_a={float(ask):.2f}_s={amt:.2f}",
                                            "metadata": {"regime": "NT", "core": "NT_VRev", "opp_ext": round(opp_ext, 1), "lead": round(lead, 1), "edge": round(edge, 4), "bjt_hour": hour},
                                        }

    # Night Core 2: Multi-round (>=3) exhaustion flip with fresh crossing (150~245s, ask ∈ [0.48, 0.78])
    if 150.0 <= el <= 245.0 and pv.has_continuous(90):
        st_side, st_cnt = _prior_streak(context)
        if st_cnt >= 3 and st_side in ("up", "down"):
            side = "down" if st_side == "up" else "up"
            sgn = 1.0 if side == "up" else -1.0
            if (ref - target) * sgn >= 15.0 * sc:
                sp3 = sp.change(3)
                if not _KS.finite(sp3) or float(sp3) * sgn >= 0.0:
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if (
                        _KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0
                        and 0.48 <= float(ask) <= 0.78
                        and float(ask) - float(bid) <= 0.025 + 1e-9
                        and _KS.t4_fair_floor_ok(context, side, ask, floor_edge=-0.04, high_ask_floor=-0.015)
                    ):
                        fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
                        if _KS.finite(fair_sp) and (float(fair_sp) - target) * sgn >= 15.0 * sc:
                            c60 = _count_crossings_60(pv, ref, target)
                            if c60 >= 1:
                                alpha = 0.30 if st_cnt >= 4 else 0.26
                                sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=1.20)
                                if sized is not None:
                                    amt, be_p, edge, eff_alpha = sized
                                    return {
                                        "side": side,
                                        "amount": amt,
                                        "hold_to_settlement": True,
                                        "reason": f"{tag_prefix}_NT_St{st_cnt}Flip_c={c60}_a={float(ask):.2f}_s={amt:.2f}",
                                        "metadata": {"regime": "NT", "core": "NT_StreakFlip", "streak": st_cnt, "c60": c60, "edge": round(edge, 4), "bjt_hour": hour},
                                    }
    return None


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None or (8 <= hour < 21):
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
    return eval_night_cores(context, p, hour, tag_prefix="E1.0")
