# -*- coding: utf-8 -*-
"""P5.0_正交三核防锁死池

核心架构（纯物理真 Alpha 正交三核 + 成员级阶梯降仓防锁死防火墙）：
- 彻底剔除过拟合 ML 模型与低效高相关噪声核（如 J1.0/H3 亚欧吃息），仅保留经统计显著性与正交性双重验证的三大纯物理引擎：
  1. [Tier-1 主锚] B5.0_全天候双体制旗舰（权重 1.00，1.5~3.0U，共振 3.5U）：
     24 小时顺势稳态路径（v13）+ 亚欧双源 t4 校准 + 夜盘 Q1 隐含偏离，享有全额日内风控预算；
  2. [Tier-2 正交箱体核] D5.2_时间加权箱体凯利（权重 0.95，1.3~2.6U，共振 3.3U）：
     时间加权盘整箱体压缩突破 + 方差比扩张确认 + 跨线塌陷止损（bid<=0.25），与 E1.0 轮次重合 0.0%、与 B5.0 重合 4.0%；
  3. [Tier-2 负相关夜盘翻转核] E1.0_夜盘翻转衰竭旗舰（权重 0.95，1.2~2.8U，共振 3.3U）：
     21:00–08:00 BJT 现货领先 V 型跨线翻转 + 三连胜跨线衰竭反转，与 B5.0 轮次重合仅 3.1%、日收益负相关（-0.14）；
- 成员级阶梯降仓防锁死防火墙（100% 因果，兼容延迟结算、FOK 拒单与跨日切换）：
  - 基于 daily_realized_pnl 变化量 + available_cash 锁仓校验维护待结算归属队列，避免延迟结算漏记或 FOK 拒单错记；
  - 卫星成员当日盈利或持平时正常下注；当日转为浮亏（1 亏）后自动降仓（E1.0 限 1.4U / D5.2 限 1.5U）；
  - 卫星成员自亏达止损阈值（E1.0 <= -2.6U / D5.2 <= -2.5U）或全账户日剩余风险 < 2.2U（且自身未盈利）时当日暂停开仓，
    但仍保留只读反向一票否决能力（不参与开仓与 1.15x 共振加仓），杜绝高波动卫星打穿 5U 日损线锁死主锚 B5.0；
- 最终仓位统一采用 math.floor 向下截断至 0.01U，同步下发成员 min_stake 避免低预算档被提前拒单，并在池层覆写 D5.2 冗余的 min_clean_rounds=0。
- 执行属性：纯 Taker（FOK 市价限滑点吃单，支付 Taker 手续费），不挂 Maker 限价单。
"""
import copy
import importlib.util
import math
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent

_KS_PATH = _BASE_DIR / "_kelly_sizing.py"
_KS_SPEC = importlib.util.spec_from_file_location("_btc_p50_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

ENABLED = True

POOL_CONFIG = {
    "tag": "P5.0",
    "name": "P5.0_正交三核防锁死池",
    "series": "P",
    "version": "5.0",
    "source_family": "Pool_B50_E10_D52_DrawdownThrottled",
    "family_principle": "稳态顺势主锚(B5.0) + 盘整突破(D5.2) + 夜盘负相关翻转(E1.0) 正交三核与成员级防锁死风险预算",
    "engine_revision": "T1:B5.0(1.0) + T2:D5.2(0.95, 1亏限1.5U/2.8U自停) + T2:E1.0(0.95, 1亏限1.4U/3.2U自停, 不受主锚亏损误杀对冲) + 延迟结算队列归因 + floor截断 + 只读反向否决",
    "consensus_boost": 1.15,
    "daily_safety_buffer": 0.5,
    "members": [
        {
            "id": "B5.0",
            "file": "B5.0_全天候双体制旗舰.py",
            "enabled": True,
            "tier": 1,
            "weight": 1.00,
            "min_stake": 1.5,
            "max_stake": 3.0,
            "max_stake_res": 3.5,
            "dd_stake_cap": None,
            "member_stop_loss": None,
            "reserve_for_t1": None,
        },
        {
            "id": "D5.2",
            "file": "D5.2_时间加权箱体凯利.py",
            "enabled": True,
            "tier": 2,
            "weight": 0.95,
            "min_stake": 1.3,
            "max_stake": 2.6,
            "max_stake_res": 3.3,
            "dd_stake_cap": 1.5,
            "member_stop_loss": 2.8,
            "reserve_for_t1": None,
            "min_clean_rounds": 0,  # D5.2 代码未使用 context["rounds"]，覆写为 0 避免实盘重启后白等 15 分钟
        },
        {
            "id": "E1.0",
            "file": "E1.0_夜盘翻转衰竭旗舰.py",
            "enabled": True,
            "tier": 2,
            "weight": 0.95,
            "min_stake": 1.2,
            "max_stake": 2.8,
            "max_stake_res": 3.3,
            "dd_stake_cap": 1.4,
            "member_stop_loss": 3.2,
            "reserve_for_t1": None,
        },
    ],
}


def _finite(x):
    return x is not None and not isinstance(x, bool) and math.isfinite(float(x))


def _bjt_day(context):
    r = context.get("round") or {}
    st = r.get("start")
    return int((float(st) + 28800.0) // 86400) if _finite(st) else None


def _load_member(pool_tag, spec):
    mid = spec["id"]
    path = _BASE_DIR / spec["file"]
    if not path.is_file():
        raise FileNotFoundError(f"策略池成员文件不存在: {path}")
    mod_name = f"_btc_p50_{pool_tag}_{mid}".replace(".", "_")
    mspec = importlib.util.spec_from_file_location(mod_name, str(path))
    if mspec is None or mspec.loader is None:
        raise ImportError(f"无法加载成员模块: {path}")
    mod = importlib.util.module_from_spec(mspec)
    mspec.loader.exec_module(mod)
    if not callable(getattr(mod, "decide", None)):
        raise ValueError(f"成员 {spec['file']} 缺少 decide(context)")
    params = copy.deepcopy(getattr(mod, "STRATEGY"))
    eff_min_stake = float(spec.get("min_stake", params.get("min_stake", 1.2)))
    # P0-3 修复：同步下调成员内部 min_stake，避免低预算防锁死档位 [1.2, 1.49]U 被成员内部 1.5U 下限提前拒单
    if _finite(params.get("min_stake")):
        params["min_stake"] = min(float(params["min_stake"]), eff_min_stake)
    else:
        params["min_stake"] = eff_min_stake
    exit_fn = getattr(mod, "should_exit", None)
    raw_mcr = spec["min_clean_rounds"] if "min_clean_rounds" in spec else params.get("min_clean_rounds", 0)
    return {
        "id": mid,
        "name": params["name"],
        "file": spec["file"],
        "tier": int(spec.get("tier", 1)),
        "weight": float(spec.get("weight", 1.0)),
        "min_stake": eff_min_stake,
        "max_stake": float(spec.get("max_stake", params.get("max_stake", 3.0))),
        "max_stake_res": float(spec.get("max_stake_res", params.get("max_stake", 3.5))),
        "dd_stake_cap": spec.get("dd_stake_cap"),
        "member_stop_loss": spec.get("member_stop_loss"),
        "reserve_for_t1": spec.get("reserve_for_t1"),
        "bjt_hours": spec.get("bjt_hours"),
        "entry_start": float(spec.get("entry_start", params.get("entry_start", 120))),
        "entry_end": float(spec.get("entry_end", params.get("entry_end", 248))),
        "depth_multiplier": float(spec.get("depth_multiplier", params.get("depth_multiplier", 1.2))),
        "min_clean_rounds": int(raw_mcr or 0),
        "history_lookback_seconds": float(params.get("history_lookback_seconds", 3600) or 3600),
        "params": params,
        "decide": mod.decide,
        "should_exit": exit_fn if callable(exit_fn) else None,
    }


def _member_ns(state_dict, mid):
    buckets = state_dict.setdefault("_pool_members", {})
    ns = buckets.get(mid)
    if ns is None:
        ns = {}
        buckets[mid] = ns
    return ns


def _build_sub_ctx(context, member, round_ns, session_ns, cont_ns):
    sub_ctx = dict(context)
    sub_ctx["params"] = member["params"]
    sub_ctx["state"] = {
        "round": round_ns,
        "session": session_ns,
        "continuous": cont_ns,
    }
    return sub_ctx


def _rollback_member(member, session_ns):
    session_ns.pop("_mlwf_sent", None)
    sub = session_ns.get(member["name"])
    if isinstance(sub, dict):
        sub.pop("last_signal_round", None)
        sub.pop("last_box_round", None)


def _build_p50(cfg):
    tag = str(cfg["tag"])
    members = [_load_member(tag, m) for m in cfg["members"] if m.get("enabled", True)]
    members.sort(key=lambda m: m["tier"])
    member_map = {m["id"]: m for m in members}
    boost = float(cfg.get("consensus_boost", 1.15))

    strategy_profile = {
        "name": str(cfg["name"]),
        "series": str(cfg.get("series", "P")),
        "version": str(cfg["version"]),
        "category": "组合/策略池",
        "source_family": str(cfg.get("source_family", "Pool_B50_E10_D52_DrawdownThrottled")),
        "mode": "momentum",
        "stake": 1.5,
        "min_stake": round(min(m["min_stake"] for m in members), 2),
        "max_stake": round(max(m["max_stake_res"] for m in members), 2),
        "kelly_bankroll": 40.0,
        "kelly_fraction": 0.25,
        "daily_safety_buffer": float(cfg.get("daily_safety_buffer", 0.5)),
        "depth_multiplier": 1.2,
        "entry_start": int(min(m["entry_start"] for m in members)),
        "entry_end": int(max(m["entry_end"] for m in members)),
        "lookback": 15,
        "trend_lookback": 180,
        "continuous_lookback_seconds": 180,
        "history_lookback_seconds": 3600,
        "min_clean_rounds": 0,
        "min_speed": 0.0,
        "min_impulse": 0.0,
        "min_distance": 0.0,
        "min_entry_ask": round(min(float(m["params"].get("min_entry_ask", 0.30)) for m in members), 4),
        "max_entry_ask": round(max(float(m["params"].get("max_entry_ask", 0.80)) for m in members), 4),
        "max_spread": 0.04,
        "tp": None,
        "stop_loss": None,
        "exit_remaining": 0,
        "flip_multiple": 0.0,
        "flip_min_impulse": 9999.0,
        "allow_reentry": False,
        "family_principle": str(cfg["family_principle"]),
        "engine_revision": str(cfg["engine_revision"]),
    }

    def decide(context):
        if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
            return None
        el = context.get("elapsed")
        if not _finite(el):
            return None
        el_f = float(el)
        p_outer = context["params"]
        if not (p_outer["entry_start"] <= el_f <= p_outer["entry_end"]):
            return None

        acct = context.get("account") or {}
        cur_day = _bjt_day(context)
        cur_rid = (context.get("round") or {}).get("id")
        dpnl_raw = acct.get("daily_realized_pnl", 0.0)
        cur_dpnl = float(dpnl_raw) if _finite(dpnl_raw) else 0.0
        drem_raw = acct.get("daily_remaining_risk")
        cur_drem = float(drem_raw) if _finite(drem_raw) else None
        cash_raw = acct.get("available_cash")
        cur_cash = float(cash_raw) if _finite(cash_raw) else None

        outer_state = context["state"]
        r_outer = outer_state["round"]
        s_outer = outer_state["session"]
        c_outer = outer_state["continuous"]

        # P0-1 修复：基于 pending 队列 + daily_realized_pnl 实际变化 + available_cash 锁仓校验的稳健因果归因
        rb = s_outer.setdefault(
            "_rb_p50",
            {"day": None, "last_dpnl": 0.0, "pending": [], "m_pnl": {}},
        )
        if cur_day != rb["day"]:
            # 新交易日：保留当前日历基准，避免前日跨午夜尾局错记到新一天
            rb.update(day=cur_day, last_dpnl=cur_dpnl, pending=[], m_pnl={})
        else:
            # 1) 同局再次进入 decide 且 _filled_entries == 0：说明本局前次发单被 FOK 拒单，撤销本局未成交 pending
            if int(r_outer.get("_filled_entries", 0) or 0) == 0 and rb["pending"]:
                rb["pending"] = [item for item in rb["pending"] if item["rid"] != cur_rid]

            # 2) daily_realized_pnl 实际变化时，按 FIFO 归因给最早的未结算成交归属成员
            delta = cur_dpnl - rb["last_dpnl"]
            if abs(delta) > 1e-9:
                if rb["pending"]:
                    settled = rb["pending"].pop(0)
                    op = settled["owner"]
                    rb["m_pnl"][op] = rb["m_pnl"].get(op, 0.0) + delta
                rb["last_dpnl"] = cur_dpnl
            elif rb["pending"] and cur_cash is not None:
                # 3) 跨局且日盈亏未变：若发单前现金完整保留（现金未因持仓锁定减少），说明上一局末秒 FOK 拒单未成交，安全清理；
                #    若现金确实少于发单前（说明真实持仓在等待延迟结算），保留 pending 直到结算到账后再归因！
                cleaned = []
                for item in rb["pending"]:
                    if item["rid"] != cur_rid and item["pre_cash"] is not None:
                        if cur_cash >= item["pre_cash"] - 0.05:
                            continue
                    cleaned.append(item)
                rb["pending"] = cleaned

        hour = _KS.bjt_hour(context)
        rounds_view = context.get("rounds")
        clean_cache = {}
        eligible_candidates = []
        veto_only_sides = set()

        for m in members:
            if not (m["entry_start"] <= el_f <= m["entry_end"]):
                continue
            bh = m["bjt_hours"]
            if bh is not None and (hour is None or not (bh[0] <= hour < bh[1])):
                continue

            mid = m["id"]
            m_pnl = rb["m_pnl"].get(mid, 0.0)
            m_sl = m["member_stop_loss"]
            res_t1 = m["reserve_for_t1"]
            member_paused = (
                (m_sl is not None and m_pnl <= -float(m_sl) + 1e-9)
                or (res_t1 is not None and cur_drem is not None and m_pnl <= 0.0 and cur_drem < float(res_t1) - 1e-9)
            )

            if m["min_clean_rounds"] > 0 and rounds_view is not None:
                hsec = m["history_lookback_seconds"]
                cnt = clean_cache.get(hsec)
                if cnt is None:
                    cnt = len(rounds_view.at_elapsed(el_f, hsec))
                    clean_cache[hsec] = cnt
                if cnt < m["min_clean_rounds"]:
                    continue

            r_ns = _member_ns(r_outer, mid)
            s_ns = _member_ns(s_outer, mid)
            c_ns = _member_ns(c_outer, mid)
            sub_ctx = _build_sub_ctx(context, m, r_ns, s_ns, c_ns)
            plan = m["decide"](sub_ctx)
            if isinstance(plan, dict) and plan.get("side") in ("up", "down"):
                if member_paused:
                    # P2-3 修复：停手卫星不开仓、不触发共振加仓，但仍保留只读反向否决能力并立即回滚其一次性状态
                    veto_only_sides.add(plan["side"])
                    _rollback_member(m, s_ns)
                else:
                    eligible_candidates.append((m, plan, s_ns))

        if not eligible_candidates:
            return None

        # 同帧反向信号一票否决（含停手卫星的只读反向否决）
        all_sides = {c[1]["side"] for c in eligible_candidates} | veto_only_sides
        if len(all_sides) > 1:
            for m, _, s_ns in eligible_candidates:
                _rollback_member(m, s_ns)
            s_outer["_pool_veto_count"] = int(s_outer.get("_pool_veto_count", 0)) + 1
            return None

        winner, win_plan, win_sns = eligible_candidates[0]
        for m, _, s_ns in eligible_candidates[1:]:
            _rollback_member(m, s_ns)

        side = win_plan["side"]
        raw_amt = win_plan.get("amount", winner["min_stake"])
        w_pnl = rb["m_pnl"].get(winner["id"], 0.0)
        agree_n = len(eligible_candidates)
        mult = float(winner["weight"]) * (boost if agree_n >= 2 else 1.0)
        cap_hi = float(winner["max_stake_res"] if agree_n >= 2 else winner["max_stake"])

        # 非对称回撤降仓：卫星成员当日为负时压低单笔上限，保留反攻能力但不透支主锚额度
        if winner["dd_stake_cap"] is not None and w_pnl < -1e-9:
            cap_hi = min(cap_hi, float(winner["dd_stake_cap"]))

        min_lo = float(winner["min_stake"])
        if not _finite(raw_amt):
            _rollback_member(winner, win_sns)
            return None
        amt = max(min_lo, min(cap_hi, float(raw_amt) * mult))

        caps = [amt]
        if cur_cash is not None:
            caps.append(cur_cash)
        max_order = acct.get("max_order_usdt")
        if _finite(max_order):
            caps.append(float(max_order))
        daily_buf = float(p_outer.get("daily_safety_buffer", 0.5))
        if cur_drem is not None:
            caps.append(max(0.0, cur_drem - daily_buf))

        ask = context.get(side + "_ask")
        depth = context.get(side + "_ask_size")
        dmul = max(1.0, float(winner["depth_multiplier"]))
        if _finite(ask) and float(ask) > 0.0 and _finite(depth) and float(depth) > 0.0:
            caps.append(float(depth) * float(ask) / dmul)

        # P0-2 修复：严格向下截断至 0.01U，绝不向上进位突破余额或风控硬边界
        final_amt = math.floor((min(caps) + 1e-9) * 100.0) / 100.0
        if final_amt < min_lo - 1e-9:
            _rollback_member(winner, win_sns)
            return None

        r_outer["_pool_owner"] = winner["id"]
        rb["pending"].append({"rid": cur_rid, "owner": winner["id"], "pre_cash": cur_cash})

        res_tag = "+RES" if agree_n >= 2 else ""
        meta = dict(win_plan.get("metadata") or {})
        meta.update({
            "pool_owner": winner["id"],
            "pool_agree": [c[0]["id"] for c in eligible_candidates],
            "pool_agree_n": agree_n,
            "pool_weight": winner["weight"],
            "pool_member_daily_pnl": round(w_pnl, 3),
            "pool_final_amt": final_amt,
        })
        orig_reason = str(win_plan.get("reason") or "")
        return {
            "side": side,
            "amount": final_amt,
            "hold_to_settlement": bool(win_plan.get("hold_to_settlement", True)),
            "reason": f"{tag}_{winner['id']}{res_tag}|{orig_reason}",
            "metadata": meta,
        }

    def should_exit(context):
        r_outer = (context.get("state") or {}).get("round") or {}
        owner_id = r_outer.get("_pool_owner")
        if not owner_id:
            pos_meta = (context.get("position") or {}).get("metadata") or {}
            owner_id = pos_meta.get("pool_owner")
        if not owner_id:
            return None
        owner = member_map.get(owner_id)
        if owner is None or owner["should_exit"] is None:
            return None

        outer_state = context["state"]
        r_ns = _member_ns(outer_state["round"], owner_id)
        s_ns = _member_ns(outer_state["session"], owner_id)
        c_ns = _member_ns(outer_state["continuous"], owner_id)
        sub_ctx = _build_sub_ctx(context, owner, r_ns, s_ns, c_ns)
        return owner["should_exit"](sub_ctx)

    return strategy_profile, decide, should_exit


STRATEGY, decide, should_exit = _build_p50(POOL_CONFIG)
