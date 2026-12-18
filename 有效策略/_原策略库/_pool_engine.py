# -*- coding: utf-8 -*-
"""策略层正交多核策略池共用引擎 (_pool_engine)

以 `_` 开头命名，`load_strategy_folder` 不会将其当作独立策略加载。
为外层元策略文件（如 `P1.0_正交三核稳态池.py`、`P1.1_正交四核增厚池.py`）提供：
1. 动态加载同目录子策略并保留各自深拷贝 `STRATEGY` 参数与 `decide`/`should_exit`；
2. `round` / `session` / `continuous` 三级命名空间严格隔离，互不串写键名；
3. O(1) 窗口与 BJT 时段预过滤 + Tier-2 卫星日预算防火墙（优先为 Tier-1 核心留足日内风险额度）；
4. 同帧反向信号一票否决（含 ML/箱体一次性发送状态回滚）+ 同向共振放大与多维风控上限夹紧；
5. 按归属成员路由 `should_exit(context)`。
"""
import copy
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_pool_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)


def _finite(x):
    return x is not None and not isinstance(x, bool) and math.isfinite(float(x))


def _load_member_module(pool_tag, spec):
    mid = spec["id"]
    path = Path(__file__).resolve().with_name(spec["file"])
    if not path.is_file():
        raise FileNotFoundError(f"策略池成员文件不存在: {path}")
    mod_name = f"_btc_pool_{pool_tag}_{mid}".replace(".", "_")
    mod_spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if mod_spec is None or mod_spec.loader is None:
        raise ImportError(f"无法构建模块加载器: {path}")
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    if not callable(getattr(mod, "decide", None)):
        raise ValueError(f"成员 {spec['file']} 缺少 decide(context)")
    params = copy.deepcopy(getattr(mod, "STRATEGY"))
    exit_fn = getattr(mod, "should_exit", None)
    return {
        "id": mid,
        "name": params["name"],
        "file": spec["file"],
        "tier": int(spec.get("tier", 1)),
        "weight": float(spec.get("weight", 1.0)),
        "min_stake": float(spec.get("min_stake", params.get("min_stake", 1.2))),
        "max_stake": float(spec.get("max_stake", params.get("max_stake", 3.0))),
        "max_stake_res": float(spec.get("max_stake_res", params.get("max_stake", 3.5))),
        "bjt_hours": spec.get("bjt_hours"),
        "entry_start": float(spec.get("entry_start", params.get("entry_start", 150))),
        "entry_end": float(spec.get("entry_end", params.get("entry_end", 255))),
        "depth_multiplier": float(spec.get("depth_multiplier", params.get("depth_multiplier", 1.2))),
        "min_clean_rounds": int(params.get("min_clean_rounds", 0) or 0),
        "history_lookback_seconds": float(params.get("history_lookback_seconds", 3600) or 3600),
        "params": params,
        "decide": mod.decide,
        "should_exit": exit_fn if callable(exit_fn) else None,
    }


def _member_state_ns(state_dict, mid):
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


def _rollback_member_sent(member, session_ns):
    session_ns.pop("_mlwf_sent", None)
    sub_sess = session_ns.get(member["name"])
    if isinstance(sub_sess, dict):
        sub_sess.pop("last_signal_round", None)
        sub_sess.pop("last_box_round", None)


def _clamp_amount(context, winner, side, raw_amount, consensus_count, consensus_boost):
    p_outer = context["params"]
    mult = float(winner["weight"]) * (float(consensus_boost) if consensus_count >= 2 else 1.0)
    cap_hi = float(winner["max_stake_res"] if consensus_count >= 2 else winner["max_stake"])
    min_lo = float(winner["min_stake"])

    amt = float(raw_amount) * mult
    if not _finite(amt):
        return None
    amt = max(min_lo, min(cap_hi, amt))

    acct = context.get("account") or {}
    caps = [amt]

    avail_cash = acct.get("available_cash")
    if _finite(avail_cash):
        caps.append(float(avail_cash))

    max_order = acct.get("max_order_usdt")
    if _finite(max_order):
        caps.append(float(max_order))

    daily_rem = acct.get("daily_remaining_risk")
    daily_buf = float(p_outer.get("daily_safety_buffer", 0.5))
    if _finite(daily_rem):
        caps.append(max(0.0, float(daily_rem) - daily_buf))

    ask = context.get(side + "_ask")
    depth = context.get(side + "_ask_size")
    dmul = max(1.0, float(winner["depth_multiplier"]))
    if _finite(ask) and float(ask) > 0.0 and _finite(depth) and float(depth) > 0.0:
        caps.append(float(depth) * float(ask) / dmul)

    final_amt = round(min(caps), 2)
    if final_amt < min_lo - 1e-9:
        return None
    return final_amt


def build_pool_strategy(pool_cfg):
    """构建符合 BTC 模拟器与实盘引擎规范的策略三元组 (STRATEGY, decide, should_exit)。"""
    pool_tag = str(pool_cfg["tag"])
    pool_name = str(pool_cfg["name"])
    pool_version = str(pool_cfg["version"])
    sat_min_daily_pnl = float(pool_cfg.get("sat_min_daily_pnl", -1.5))
    sat_min_rem_risk = float(pool_cfg.get("sat_min_remaining_risk", 3.0))
    consensus_boost = float(pool_cfg.get("consensus_boost", 1.15))

    raw_members = [m for m in pool_cfg["members"] if m.get("enabled", True)]
    members = [_load_member_module(pool_tag, m) for m in raw_members]
    members.sort(key=lambda m: m["tier"])
    member_map = {m["id"]: m for m in members}

    min_entry = int(min(m["entry_start"] for m in members))
    max_entry = int(max(m["entry_end"] for m in members))
    min_stake_all = round(min(m["min_stake"] for m in members), 2)
    max_stake_all = round(max(m["max_stake_res"] for m in members), 2)
    min_ask_all = round(min(float(m["params"].get("min_entry_ask", 0.48)) for m in members), 4)
    max_ask_all = round(max(float(m["params"].get("max_entry_ask", 0.80)) for m in members), 4)

    strategy_profile = {
        "name": pool_name,
        "series": str(pool_cfg.get("series", "P")),
        "version": pool_version,
        "category": "组合/策略池",
        "source_family": str(pool_cfg.get("source_family", "Orthogonal_Strategy_Pool")),
        "mode": "momentum",
        "stake": 1.5,
        "min_stake": min_stake_all,
        "max_stake": max_stake_all,
        "kelly_bankroll": 40.0,
        "kelly_fraction": 0.25,
        "daily_safety_buffer": float(pool_cfg.get("daily_safety_buffer", 0.5)),
        "depth_multiplier": 1.2,
        "entry_start": min_entry,
        "entry_end": max_entry,
        "lookback": 15,
        "trend_lookback": 180,
        "continuous_lookback_seconds": 180,
        "history_lookback_seconds": 3600,
        "min_clean_rounds": 0,
        "min_speed": 0.0,
        "min_impulse": 0.0,
        "min_distance": 0.0,
        "min_entry_ask": min_ask_all,
        "max_entry_ask": max_ask_all,
        "max_spread": 0.04,
        "tp": None,
        "stop_loss": None,
        "exit_remaining": 0,
        "flip_multiple": 0.0,
        "flip_min_impulse": 9999.0,
        "allow_reentry": False,
        "family_principle": str(pool_cfg.get("family_principle", "跨家族正交多策略协同与日内分层风控")),
        "engine_revision": str(pool_cfg.get("engine_revision", "策略层方案一：状态隔离+反向否决+同向共振+Tier2日预算防火墙")),
    }

    def decide(context):
        if context.get("position"):
            return None
        dq = context.get("data_quality") or {}
        if not dq.get("ready", False):
            return None

        el = context.get("elapsed")
        if not _finite(el):
            return None
        el_f = float(el)
        p_outer = context["params"]
        if not (p_outer["entry_start"] <= el_f <= p_outer["entry_end"]):
            return None

        hour = _KS.bjt_hour(context)
        rounds_view = context.get("rounds")
        clean_cache = {}

        acct = context.get("account") or {}
        daily_pnl_raw = acct.get("daily_realized_pnl", 0.0)
        daily_pnl = float(daily_pnl_raw) if _finite(daily_pnl_raw) else 0.0
        daily_rem = acct.get("daily_remaining_risk")
        sat_blocked = (daily_pnl < sat_min_daily_pnl - 1e-9) or (
            _finite(daily_rem) and float(daily_rem) < sat_min_rem_risk - 1e-9
        )

        outer_state = context["state"]
        r_outer = outer_state["round"]
        s_outer = outer_state["session"]
        c_outer = outer_state["continuous"]

        candidates = []
        for m in members:
            if not (m["entry_start"] <= el_f <= m["entry_end"]):
                continue
            bh = m["bjt_hours"]
            if bh is not None:
                if hour is None or not (bh[0] <= hour < bh[1]):
                    continue
            if m["tier"] >= 2 and sat_blocked:
                continue
            if m["min_clean_rounds"] > 0 and rounds_view is not None:
                hsec = m["history_lookback_seconds"]
                cnt = clean_cache.get(hsec)
                if cnt is None:
                    cnt = len(rounds_view.at_elapsed(el_f, hsec))
                    clean_cache[hsec] = cnt
                if cnt < m["min_clean_rounds"]:
                    continue

            mid = m["id"]
            r_ns = _member_state_ns(r_outer, mid)
            s_ns = _member_state_ns(s_outer, mid)
            c_ns = _member_state_ns(c_outer, mid)
            sub_ctx = _build_sub_ctx(context, m, r_ns, s_ns, c_ns)
            plan = m["decide"](sub_ctx)
            if isinstance(plan, dict) and plan.get("side") in ("up", "down"):
                candidates.append((m, plan, s_ns))

        if not candidates:
            return None

        sides = {c[1]["side"] for c in candidates}
        if len(sides) > 1:
            for m, _, s_ns in candidates:
                _rollback_member_sent(m, s_ns)
            s_outer["_pool_veto_count"] = int(s_outer.get("_pool_veto_count", 0)) + 1
            return None

        winner, win_plan, win_sns = candidates[0]
        for m, _, s_ns in candidates[1:]:
            _rollback_member_sent(m, s_ns)

        side = win_plan["side"]
        raw_amt = win_plan.get("amount", winner["min_stake"])
        amt = _clamp_amount(context, winner, side, raw_amt, len(candidates), consensus_boost)
        if amt is None:
            _rollback_member_sent(winner, win_sns)
            return None

        r_outer["_pool_owner"] = winner["id"]
        res_tag = "+RES" if len(candidates) >= 2 else ""
        meta = dict(win_plan.get("metadata") or {})
        meta.update({
            "pool_owner": winner["id"],
            "pool_agree": [c[0]["id"] for c in candidates],
            "pool_agree_n": len(candidates),
            "pool_weight": winner["weight"],
            "pool_raw_amt": round(float(raw_amt), 2) if _finite(raw_amt) else None,
            "pool_final_amt": amt,
        })
        orig_reason = str(win_plan.get("reason") or "")
        return {
            "side": side,
            "amount": amt,
            "hold_to_settlement": bool(win_plan.get("hold_to_settlement", True)),
            "reason": f"{pool_tag}_{winner['id']}{res_tag}|{orig_reason}",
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
        r_ns = _member_state_ns(outer_state["round"], owner_id)
        s_ns = _member_state_ns(outer_state["session"], owner_id)
        c_ns = _member_state_ns(outer_state["continuous"], owner_id)
        sub_ctx = _build_sub_ctx(context, owner, r_ns, s_ns, c_ns)
        return owner["should_exit"](sub_ctx)

    return strategy_profile, decide, should_exit
