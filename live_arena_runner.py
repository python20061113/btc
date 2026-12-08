# -*- coding: utf-8 -*-
"""30-strategy simultaneous live paper-trading arena & structured message recorder."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=8))

if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import btc_simulator_gui  # noqa: E402
import live_simulator  # noqa: E402

SERIES_LABELS = {
    "X": "X系列 (Gemini 4 Neon)",
    "Y": "Y系列 (GPT-6.2 Astra)",
    "Z": "Z系列 (DeepSeek v4.1 Flash1017)",
    "W": "W系列 (Qwen4 Max)",
    "LEGACY": "旧系列 (基线策略)",
}

CATEGORY_BY_FILENAME = {
    # 1. 现货领跑与期权定价套利
    "X1_三层定价现货领跑套利.py": "现货领跑与期权定价套利",
    "X2_双幂跳跃过滤与厚尾定价.py": "现货领跑与期权定价套利",
    "W1_结算感知预言机时滞锁定定价.py": "现货领跑与期权定价套利",
    "Y2_双源异侧穿线抢跑.py": "现货领跑与期权定价套利",
    "Z1_经验概率曲面相对错价.py": "现货领跑与期权定价套利",
    "Z2_隐含波动率方差溢价与合成套利.py": "现货领跑与期权定价套利",
    "Q1_期权隐含偏离套利.py": "现货领跑与期权定价套利",
    "X9_先验纯持有_B0基线.py": "现货领跑与期权定价套利",
    "X10_LGBM残差纯持有_B1基线.py": "现货领跑与期权定价套利",
    "X11_LGBM_Bellman风险中性_M1.py": "现货领跑与期权定价套利",
    "X12_LGBM_Bellman风险厌恶_M2.py": "现货领跑与期权定价套利",
    # 2. 盘口微观结构与剥头皮
    "X3_订单流微观结构与微价偏离.py": "盘口微观结构与剥头皮",
    "W3_盘口压力毒性过滤统一剥头皮.py": "盘口微观结构与剥头皮",
    "Y4_卖一耗竭扫档前置.py": "盘口微观结构与剥头皮",
    "Y5_盘口错杀报价弹性回补.py": "盘口微观结构与剥头皮",
    "T1_高频反复进出测试版.py": "盘口微观结构与剥头皮",
    # 3. 趋势突破与体制自适应
    "01_顺势合并.py": "趋势突破与体制自适应",
    "X4_赫斯特与方差比体制自适应.py": "趋势突破与体制自适应",
    "Y1_跨局接力开盘惯性抢价.py": "趋势突破与体制自适应",
    "Y3_波动压缩首破扩张.py": "趋势突破与体制自适应",
    "Y6_冲击接力跳跃第二脚.py": "趋势突破与体制自适应",
    "Z3_时段体制钟双模切换.py": "趋势突破与体制自适应",
    # 4. 均值回归与极值反转
    "P3_V5_零爆仓重炮版.py": "均值回归与极值反转",
    "X5_无量纲反转精修版.py": "均值回归与极值反转",
    "02_反转尾盘合并.py": "均值回归与极值反转",
    # 5. 稳态路径与尾盘凸性锁胜
    "前半程稳定最牛第一版.py": "稳态路径与尾盘凸性锁胜",
    "07_path_stability_v14_adaptive.py": "稳态路径与尾盘凸性锁胜",
    "X6_前半程稳态与现货共振精修版.py": "稳态路径与尾盘凸性锁胜",
    "X7_尾盘凸性不对称与毒流过滤.py": "稳态路径与尾盘凸性锁胜",
    "Y7_尾盘挑战者穿线时间差.py": "稳态路径与尾盘凸性锁胜",
    "Y8_静止领先倒计时重定价.py": "稳态路径与尾盘凸性锁胜",
    # 6. 多因子与在线集成旗舰
    "X8_多因子集成与高频剥头皮旗舰.py": "多因子与在线集成旗舰",
    "W2_在线专家加权自适应集成旗舰.py": "多因子与在线集成旗舰",
    "Q4_Q1V2与v13高胜率双核.py": "多因子与在线集成旗舰",
}

IMPORTANT_KINDS = frozenset({
    "signal", "buy", "sell", "settlement", "flip", "flip_signal",
    "cancel", "blocked", "error", "unresolved",
})


def now_str():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def ts_to_str(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, TZ).strftime("%Y-%m-%d %H:%M:%S")


def classify_series(filename: str) -> tuple[str, str]:
    name = Path(filename).name
    prefix = name[0].upper() if name else ""
    if prefix in ("X", "Y", "Z", "W"):
        return prefix, SERIES_LABELS[prefix]
    return "LEGACY", SERIES_LABELS["LEGACY"]


def classify_category(filename: str) -> str:
    name = Path(filename).name
    return CATEGORY_BY_FILENAME.get(name, "未分类")


def _safe_float(v):
    if v is None:
        return None
    try:
        f = float(v)
        return f if live_simulator.finite(f) else None
    except Exception:
        return None


def _round_finalize(acc: dict) -> dict:
    target = acc.get("target")
    final_ref = acc.get("last_ref")
    high_ref = acc.get("high_ref")
    low_ref = acc.get("low_ref")
    price_change = (final_ref - target) if (final_ref is not None and target is not None) else None
    abs_change = abs(price_change) if price_change is not None else None
    winner = None
    if price_change is not None:
        winner = "up" if price_change > 0 else "down" if price_change < 0 else "tie"
    range_ref = (high_ref - low_ref) if (high_ref is not None and low_ref is not None) else None
    spreads = acc.get("spreads") or []
    avg_spread = (sum(spreads) / len(spreads)) if spreads else None
    return {
        "round_id": acc["round_id"],
        "start": acc["start"],
        "end": acc["end"],
        "start_time": ts_to_str(int(acc["start"] * 1000)),
        "end_time": ts_to_str(int(acc["end"] * 1000)),
        "target": target,
        "first_ref": acc.get("first_ref"),
        "final_ref": final_ref,
        "winner": winner,
        "price_change": round(price_change, 4) if price_change is not None else None,
        "abs_change": round(abs_change, 4) if abs_change is not None else None,
        "high_ref": high_ref,
        "low_ref": low_ref,
        "range_ref": round(range_ref, 4) if range_ref is not None else None,
        "max_up_dist": round(acc["max_up_dist"], 4) if acc.get("max_up_dist") is not None else None,
        "max_down_dist": round(acc["max_down_dist"], 4) if acc.get("max_down_dist") is not None else None,
        "max_abs_basis": round(acc["max_abs_basis"], 4) if acc.get("max_abs_basis") is not None else None,
        "avg_spread": round(avg_spread, 5) if avg_spread is not None else None,
        "samples": acc["samples"],
        "fee_bps": acc.get("fee_bps"),
    }


def _aggregate_group(rows: list[dict], key_field: str) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[row[key_field]].append(row)
    out = []
    for key, items in groups.items():
        n = len(items)
        total_realized = sum(float(r["report"]["realized_pnl"]) for r in items)
        total_pnl = sum(float(r["total_pnl"]) for r in items)
        total_trades = sum(int(r["report"]["closed_trades"]) for r in items)
        total_wins = sum(int(r["report"]["wins"]) for r in items)
        total_losses = sum(int(r["report"]["losses"]) for r in items)
        positive_cnt = sum(1 for r in items if r["total_pnl"] > 1e-9)
        traded_cnt = sum(1 for r in items if int(r["report"]["closed_trades"]) > 0 or r["open_position"] is not None)
        best = max(items, key=lambda r: (r["total_pnl"], r["report"]["win_rate"]))
        out.append({
            key_field: key,
            "strategy_count": n,
            "traded_strategies": traded_cnt,
            "positive_strategies": positive_cnt,
            "total_trades": total_trades,
            "total_wins": total_wins,
            "total_losses": total_losses,
            "win_rate": round(total_wins / total_trades, 6) if total_trades else 0.0,
            "total_realized_pnl": round(total_realized, 6),
            "total_pnl": round(total_pnl, 6),
            "avg_pnl_per_strategy": round(total_pnl / n, 6) if n else 0.0,
            "best_strategy": best["strategy"],
            "best_strategy_pnl": best["total_pnl"],
        })
    out.sort(key=lambda g: (g["total_pnl"], g["avg_pnl_per_strategy"], g["win_rate"]), reverse=True)
    for idx, g in enumerate(out, 1):
        g["rank"] = idx
    return out


def build_summary(
    sessions: dict,
    meta_map: dict,
    event_counters: dict,
    diag_counters: dict,
    seen_rounds: list[str],
    completed_rounds: list[dict],
    feed_stats: dict,
    start_wall: str,
    start_mono: float,
    duration_seconds: int,
    snap_now: dict | None,
    elapsed_offset: float = 0.0,
    resumed_info: dict | None = None,
) -> dict:
    now_ms = snap_now["now_ms"] if snap_now else int(time.time() * 1000)
    round_info = snap_now.get("round") if snap_now else None
    round_start = round_info["start"] if round_info else None

    rows = []
    for name, session in sessions.items():
        rep = session.report()
        meta = meta_map[name]
        cont_s, req_s, clean_r, req_r, ready, stitched = session.warmup_status(now_ms, round_start)
        open_pos = None
        unrealized = 0.0
        if session.position:
            unrealized = float(session.last_mark) if session.last_mark is not None else 0.0
            open_pos = {
                "round_id": session.position.get("round_id"),
                "side": session.position.get("side"),
                "cost": round(float(session.position.get("cost") or 0.0), 6),
                "unrealized_pnl": round(unrealized, 6),
                "end_ms": session.position.get("end_ms"),
                "entry_reason": session.position.get("entry_reason"),
            }
        realized = float(rep.get("realized_pnl") or 0.0)
        total_pnl = realized + (unrealized if open_pos else 0.0)
        rows.append({
            "strategy": name,
            "source_file": meta["filename"],
            "series_code": meta["series_code"],
            "series": meta["series_label"],
            "category": meta["category"],
            "stake": session.profile.get("stake"),
            "allow_reentry": bool(session.profile.get("allow_reentry", False)),
            "entry_window": [session.profile.get("entry_start"), session.profile.get("entry_end")],
            "warmup": {
                "continuous_seconds": round(cont_s, 1),
                "required_seconds": round(req_s, 1),
                "clean_rounds": clean_r,
                "required_rounds": req_r,
                "ready": bool(ready),
                "history_stitched": bool(stitched),
            },
            "report": rep,
            "event_counts": dict(event_counters[name]),
            "diagnostic_reasons": dict(diag_counters[name]),
            "open_position": open_pos,
            "total_pnl": round(total_pnl, 8),
        })

    rows.sort(
        key=lambda r: (
            r["total_pnl"],
            float(r["report"].get("realized_pnl") or 0.0),
            float(r["report"].get("win_rate") or 0.0),
            int(r["report"].get("closed_trades") or 0),
        ),
        reverse=True,
    )
    for idx, row in enumerate(rows, 1):
        row["rank"] = idx

    # Intra-category ranks
    cat_rank_map = defaultdict(int)
    for row in rows:
        cat_rank_map[row["category"]] += 1
        row["category_rank"] = cat_rank_map[row["category"]]

    series_summary = _aggregate_group(rows, "series")
    category_summary = _aggregate_group(rows, "category")

    summary_obj = {
        "started_at": start_wall,
        "updated_at": now_str(),
        "elapsed_seconds": round(elapsed_offset + (time.monotonic() - start_mono), 1),
        "target_duration_seconds": duration_seconds,
        "seen_rounds": seen_rounds,
        "seen_rounds_count": len(seen_rounds),
        "completed_rounds_count": len(completed_rounds),
        "feed_stats": dict(feed_stats),
        "series_legend": SERIES_LABELS,
        "series_summary": series_summary,
        "category_summary": category_summary,
        "strategies": rows,
    }
    if resumed_info is not None:
        summary_obj["resumed_info"] = resumed_info
    return summary_obj


def write_json_atomic(path: Path, payload: dict):
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.08 * (attempt + 1))
    # Fallback on persistent Windows lock (e.g. antivirus/indexer briefly holding target)
    path.write_text(text, encoding="utf-8")
    try:
        if tmp.exists():
            tmp.unlink()
    except OSError:
        pass


def main():
    parser = argparse.ArgumentParser(description="30-strategy live paper-trading arena & message recorder")
    parser.add_argument("--duration", type=int, default=10800, help="Run duration in seconds (default 10800 = 3h)")
    parser.add_argument("--out-dir", type=str, default="", help="Output directory for logs and summary")
    parser.add_argument("--tick", type=float, default=0.2, help="Loop sleep interval in seconds")
    parser.add_argument("--equity-interval", type=float, default=10.0, help="Seconds between equity_curve snapshots")
    parser.add_argument("--checkpoint-interval", type=float, default=60.0, help="Seconds between summary.json checkpoints")
    parser.add_argument("--resume", action="store_true", help="Resume from existing summary.json and tape in --out-dir")
    args = parser.parse_args()

    out_dir = Path(args.out_dir) if args.out_dir else (REPO_DIR / "arena_runs" / f"run_{datetime.now(TZ).strftime('%Y%m%d_%H%M%S')}")
    out_dir.mkdir(parents=True, exist_ok=True)

    strategy_dir = REPO_DIR / "有效策略"
    settings = copy.deepcopy(btc_simulator_gui.DEFAULTS)
    btc_simulator_gui.load_safety(str(strategy_dir), settings)
    profiles = btc_simulator_gui.load_strategy_folder(str(strategy_dir), settings)
    key, key_src = live_simulator.discover_key([REPO_DIR / "config.py"])
    if not key:
        raise RuntimeError(f"API key missing: {key_src}")

    sessions = {}
    meta_map = {}
    event_counters = {}
    diag_counters = {}

    for p in profiles:
        name = p["name"]
        src_file = Path(p.get("_source_file") or "")
        s_code, s_label = classify_series(src_file.name)
        category = classify_category(src_file.name)
        runtime = {
            "profile": copy.deepcopy(p),
            "decide": btc_simulator_gui.STRATEGY_SIGNALS[name],
            "exit": btc_simulator_gui.STRATEGY_EXITS.get(name),
            "sizer": btc_simulator_gui.STRATEGY_SIZERS.get(name),
            "safety": btc_simulator_gui.SAFETY_MODULE,
            "settings": copy.deepcopy(settings),
        }
        sessions[name] = live_simulator.PaperSession(runtime)
        meta_map[name] = {
            "filename": src_file.name,
            "series_code": s_code,
            "series_label": s_label,
            "category": category,
        }
        event_counters[name] = Counter()
        diag_counters[name] = Counter()

    print(
        f"[{now_str()}] Arena initialized: {len(sessions)} strategies, duration={args.duration}s, "
        f"latency_ms={settings['latency_ms']}, out_dir={out_dir}, key_src={Path(key_src).name}",
        flush=True,
    )

    feed_stats = {"status_events": 0, "warnings": 0, "fatals": 0, "tape_rows": 0, "equity_rows": 0, "message_rows": 0}
    start_wall = now_str()
    elapsed_offset = 0.0
    seen_rounds = []
    seen_round_set = set()
    completed_rounds = []
    completed_round_set = set()
    resumed_info = None

    summary_path = out_dir / "summary.json"
    if args.resume and summary_path.is_file():
        prev = json.loads(summary_path.read_text(encoding="utf-8"))
        start_wall = str(prev.get("started_at") or start_wall)
        elapsed_offset = float(prev.get("elapsed_seconds") or 0.0)
        seen_rounds = list(prev.get("seen_rounds") or [])
        seen_round_set = set(seen_rounds)
        if (out_dir / "rounds.jsonl").is_file():
            for line in (out_dir / "rounds.jsonl").read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    r_obj = json.loads(line)
                    completed_rounds.append(r_obj)
                    completed_round_set.add(r_obj["round_id"])
        for k, v in (prev.get("feed_stats") or {}).items():
            feed_stats[k] = int(v)

        started_dt = datetime.strptime(start_wall, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        started_ms_val = int(started_dt.timestamp() * 1000)
        prev_updated_str = str(prev.get("updated_at") or start_wall)
        prev_updated_ms = int(datetime.strptime(prev_updated_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp() * 1000)

        # If equity_curve.jsonl progressed past summary.json, advance elapsed_offset accordingly
        eq_path = out_dir / "equity_curve.jsonl"
        if eq_path.is_file():
            eq_lines = [l.strip() for l in eq_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            if eq_lines:
                try:
                    last_eq = json.loads(eq_lines[-1])
                    elapsed_offset = max(elapsed_offset, float(last_eq.get("elapsed_s") or 0.0))
                except Exception:
                    pass

        # Preload up to last 3600s of reference & spot prices from market_tape.jsonl
        tape_path = out_dir / "market_tape.jsonl"
        preload_refs, preload_spots = [], []
        if tape_path.is_file():
            cutoff_ms = int(time.time() * 1000) - 3600 * 1000
            for line in tape_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    t_rec = json.loads(line)
                except Exception:
                    continue
                t_ms = t_rec.get("ts_ms")
                if t_ms is None or int(t_ms) < cutoff_ms:
                    continue
                if t_rec.get("reference") is not None:
                    preload_refs.append((int(t_ms), float(t_rec["reference"])))
                if t_rec.get("spot") is not None:
                    preload_spots.append((int(t_ms), float(t_rec["spot"])))

        prev_by_name = {row["strategy"]: row for row in prev.get("strategies", [])}
        restored_trades = 0
        for name, session in sessions.items():
            for t_ms, px in preload_refs:
                session.add_reference(t_ms, px)
            for t_ms, px in preload_spots:
                session.add_spot(t_ms, px)
            session.started_ms = started_ms_val
            row = prev_by_name.get(name)
            if not row:
                continue
            rep = row.get("report") or {}
            trades = list(rep.get("trades") or [])
            session.closed_trades = trades
            session.realized = float(rep.get("realized_pnl") or 0.0)
            session.daily_realized = session.realized
            session.cash = float(rep.get("ending_cash") or (session.initial_cash + session.realized))
            session.wins = int(rep.get("wins") or 0)
            session.losses = int(rep.get("losses") or 0)
            session.trade_count = len(trades)
            session.unresolved_count = int(rep.get("unresolved") or 0)
            session.max_drawdown = float(rep.get("max_realized_drawdown") or 0.0)
            eq_peak = session.initial_cash
            running_eq = session.initial_cash
            for tr in trades:
                running_eq += float(tr.get("pnl") or 0.0)
                if running_eq > eq_peak:
                    eq_peak = running_eq
            session.equity_peak = eq_peak
            event_counters[name] = Counter(row.get("event_counts") or {})
            diag_counters[name] = Counter(row.get("diagnostic_reasons") or {})
            restored_trades += len(trades)

        # Replay any messages written after summary.json's last updated_at
        msg_path = out_dir / "messages.jsonl"
        caught_up_trades = 0
        if msg_path.is_file():
            for line in msg_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    m = json.loads(line)
                except Exception:
                    continue
                m_ts = int(m.get("ts_ms") or 0)
                m_name = m.get("strategy")
                if m_ts <= prev_updated_ms or m_name not in sessions:
                    continue
                kind = m.get("kind", "")
                event_counters[m_name][kind] += 1
                if kind == "diagnostic" and m.get("reason"):
                    diag_counters[m_name][str(m["reason"])] += 1
                if kind in ("sell", "settlement") and m.get("pnl") is not None:
                    session = sessions[m_name]
                    pnl = float(m["pnl"])
                    cost = float(m.get("cost") or 0.0)
                    returned = float(m.get("returned") or (cost + pnl))
                    session.closed_trades.append({
                        "round_id": m.get("round_id"), "side": m.get("side"),
                        "cost": cost, "returned": returned, "pnl": pnl,
                        "reason": m.get("reason") or ("settlement" if kind == "settlement" else "exit"),
                        "entry_reason": m.get("entry_reason"), "entry_metadata": {},
                        "flipped": False, "entry_ms": m_ts, "exit_ms": m_ts,
                        "entry_ask": m.get("entry_ask"), "entry_bid": m.get("entry_bid"),
                        "entry_distance": m.get("entry_distance"),
                    })
                    session.realized += pnl
                    session.daily_realized += pnl
                    session.cash += pnl
                    session.wins += int(pnl > 0)
                    session.losses += int(pnl < 0)
                    session.trade_count = len(session.closed_trades)
                    eq_now = session.initial_cash + session.realized
                    session.equity_peak = max(session.equity_peak, eq_now)
                    session.max_drawdown = max(session.max_drawdown, session.equity_peak - eq_now)
                    caught_up_trades += 1
                    restored_trades += 1

        resumed_info = {
            "resumed_at": now_str(),
            "prior_elapsed_seconds": round(elapsed_offset, 1),
            "prior_closed_trades": restored_trades,
            "caught_up_trades_from_log": caught_up_trades,
            "preloaded_ref_points": len(preload_refs),
            "preloaded_spot_points": len(preload_spots),
        }
        print(
            f"[{now_str()}] Resumed from {summary_path.name}: prior_elapsed={elapsed_offset:.1f}s, "
            f"restored_trades={restored_trades} (caught_up={caught_up_trades}), "
            f"preloaded_refs={len(preload_refs)}, preloaded_spots={len(preload_spots)}",
            flush=True,
        )

    msg_file = (out_dir / "messages.jsonl").open("a", encoding="utf-8", buffering=1)
    tape_file = (out_dir / "market_tape.jsonl").open("a", encoding="utf-8", buffering=1)
    eq_file = (out_dir / "equity_curve.jsonl").open("a", encoding="utf-8", buffering=1)
    rounds_file = (out_dir / "rounds.jsonl").open("a", encoding="utf-8", buffering=1)

    feed_lock = __import__("threading").Lock()

    def write_jsonl(fp, record: dict):
        fp.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        fp.flush()

    if resumed_info is not None:
        write_jsonl(msg_file, {
            "ts_ms": int(time.time() * 1000), "time": now_str(), "round_id": None,
            "strategy": "__SYSTEM__", "series": "SYSTEM", "category": "SYSTEM",
            "kind": "status",
            "text": (
                f"服务器重启后恢复运行：已承接前序 {resumed_info['prior_elapsed_seconds']}s、"
                f"{resumed_info['prior_closed_trades']} 笔已平仓记录，继续完成剩余时长。"
            ),
        })
        feed_stats["message_rows"] += 1

    def emit(kind, msg):
        t_str = now_str()
        ts_ms = int(time.time() * 1000)
        rec = {
            "ts_ms": ts_ms, "time": t_str, "round_id": None,
            "strategy": "__FEED__", "series": "SYSTEM", "category": "SYSTEM",
            "kind": str(kind), "text": str(msg),
        }
        with feed_lock:
            write_jsonl(msg_file, rec)
            feed_stats["message_rows"] += 1
            if kind == "status":
                feed_stats["status_events"] += 1
            elif kind == "warning":
                feed_stats["warnings"] += 1
            elif kind == "fatal":
                feed_stats["fatals"] += 1
        if kind in ("status", "warning", "fatal"):
            print(f"[{t_str}] [FEED:{kind}] {msg}", flush=True)

    feed = live_simulator.LiveFeed(key, emit)
    feed.start()

    start_mono = time.monotonic()
    run_seconds = max(60.0, float(args.duration) - elapsed_offset) if resumed_info is not None else float(args.duration)
    end_mono = start_mono + run_seconds
    last_tape_sec = -1
    last_eq_mono = start_mono - args.equity_interval
    last_ckpt_mono = start_mono
    round_accs = {}
    last_snap = None
    grace_seconds = 30.0
    if resumed_info is not None:
        print(f"[{now_str()}] Remaining run duration: {run_seconds:.1f}s (target total {args.duration}s)", flush=True)

    try:
        while True:
            now_mono = time.monotonic()
            if now_mono >= end_mono:
                now_ms_chk = int(time.time() * 1000)
                expiring = any(
                    s.position and (s.position.get("end_ms", float("inf")) - now_ms_chk) <= 25000
                    for s in sessions.values()
                )
                if not expiring or (now_mono - end_mono) >= grace_seconds:
                    break

            snap = feed.snapshot(settings["signal_max_age_seconds"])
            last_snap = snap
            now_ms = snap["now_ms"]
            now_sec = now_ms // 1000
            r = snap.get("round")

            # Track rounds & finalize finished ones
            if r:
                rid = r["id"]
                if rid not in round_accs and rid not in completed_round_set:
                    # Finalize any previous round whose end <= current start
                    for prev_id in list(round_accs.keys()):
                        if prev_id != rid and round_accs[prev_id]["end"] <= r["start"] + 1:
                            fin = _round_finalize(round_accs.pop(prev_id))
                            completed_rounds.append(fin)
                            completed_round_set.add(fin["round_id"])
                            write_jsonl(rounds_file, fin)
                            print(
                                f"[{now_str()}] [ROUND_DONE] {fin['round_id']} winner={fin['winner']} "
                                f"chg={fin['price_change']} range={fin['range_ref']}",
                                flush=True,
                            )
                    if rid not in seen_round_set:
                        seen_round_set.add(rid)
                        seen_rounds.append(rid)
                    round_accs[rid] = {
                        "round_id": rid, "start": r["start"], "end": r["end"],
                        "target": r.get("target"), "fee_bps": r.get("fee_bps"),
                        "first_ref": None, "last_ref": None, "high_ref": None, "low_ref": None,
                        "max_up_dist": None, "max_down_dist": None, "max_abs_basis": None,
                        "spreads": [], "samples": 0,
                    }
                    print(f"[{now_str()}] [ROUND] {rid} target={r.get('target')} fee_bps={r.get('fee_bps')}", flush=True)
                elif rid in round_accs:
                    if round_accs[rid].get("target") is None and r.get("target") is not None:
                        round_accs[rid]["target"] = r.get("target")
                        print(f"[{now_str()}] [ROUND_TARGET] {rid} target={r.get('target')}", flush=True)

            # 1 Hz market tape + round stats accumulation
            if now_sec != last_tape_sec:
                last_tape_sec = now_sec
                ref_px = _safe_float((snap.get("reference") or {}).get("price"))
                spot_px = _safe_float((snap.get("spot") or {}).get("price"))
                basis = (spot_px - ref_px) if (spot_px is not None and ref_px is not None) else None
                quotes = snap.get("quotes") or {}
                tgt = r.get("target") if r else None
                elapsed = round(now_ms / 1000.0 - float(r["start"]), 3) if r else None
                tape_rec = {
                    "ts_ms": now_ms,
                    "time": ts_to_str(now_ms),
                    "round_id": r["id"] if r else None,
                    "round_start": r["start"] if r else None,
                    "round_end": r["end"] if r else None,
                    "elapsed": elapsed,
                    "target": tgt,
                    "reference": ref_px,
                    "spot": spot_px,
                    "spot_basis": round(basis, 4) if basis is not None else None,
                    "up_bid": quotes.get("up_bid"),
                    "up_ask": quotes.get("up_ask"),
                    "up_bid_size": quotes.get("up_bid_size"),
                    "up_ask_size": quotes.get("up_ask_size"),
                    "down_bid": quotes.get("down_bid"),
                    "down_ask": quotes.get("down_ask"),
                    "down_bid_size": quotes.get("down_bid_size"),
                    "down_ask_size": quotes.get("down_ask_size"),
                    "order_count": quotes.get("order_count"),
                    "fee_bps": r.get("fee_bps") if r else None,
                    "connected": bool(snap.get("connected")),
                    "tradable": bool(snap.get("tradable", True)),
                }
                write_jsonl(tape_file, tape_rec)
                feed_stats["tape_rows"] += 1

                if r and r["id"] in round_accs and ref_px is not None:
                    acc = round_accs[r["id"]]
                    acc["samples"] += 1
                    if acc["first_ref"] is None:
                        acc["first_ref"] = ref_px
                    acc["last_ref"] = ref_px
                    acc["high_ref"] = ref_px if acc["high_ref"] is None else max(acc["high_ref"], ref_px)
                    acc["low_ref"] = ref_px if acc["low_ref"] is None else min(acc["low_ref"], ref_px)
                    if acc.get("target") is not None:
                        dist = ref_px - acc["target"]
                        acc["max_up_dist"] = dist if acc["max_up_dist"] is None else max(acc["max_up_dist"], dist)
                        acc["max_down_dist"] = dist if acc["max_down_dist"] is None else min(acc["max_down_dist"], dist)
                    if basis is not None:
                        acc["max_abs_basis"] = abs(basis) if acc["max_abs_basis"] is None else max(acc["max_abs_basis"], abs(basis))
                    up_ask, up_bid = quotes.get("up_ask"), quotes.get("up_bid")
                    if up_ask is not None and up_bid is not None:
                        acc["spreads"].append(float(up_ask) - float(up_bid))

            # Step all 30 strategy sessions
            for name, session in sessions.items():
                meta = meta_map[name]
                events = session.update(snap)
                for ev in events:
                    kind = ev.get("kind", "unknown")
                    event_counters[name][kind] += 1
                    if kind == "diagnostic" and ev.get("reason"):
                        diag_counters[name][str(ev["reason"])] += 1
                    msg_rec = {
                        "ts_ms": now_ms,
                        "time": ts_to_str(now_ms),
                        "round_id": ev.get("round_id") or (r["id"] if r else None),
                        "strategy": name,
                        "series": meta["series_label"],
                        "category": meta["category"],
                        "kind": kind,
                        "text": ev.get("text"),
                    }
                    for field in (
                        "reason", "entry_reason", "side", "amount", "pnl", "cost", "returned",
                        "entry_ask", "entry_bid", "entry_distance", "old_side", "new_side",
                    ):
                        if field in ev and ev[field] is not None:
                            msg_rec[field] = ev[field]
                    with feed_lock:
                        write_jsonl(msg_file, msg_rec)
                        feed_stats["message_rows"] += 1
                    if kind in IMPORTANT_KINDS:
                        print(f"[{now_str()}] [{name}] [{kind}] {ev.get('text')}", flush=True)

            # Periodic equity curve snapshot
            if now_mono - last_eq_mono >= args.equity_interval:
                last_eq_mono = now_mono
                curve = {}
                for name, session in sessions.items():
                    unrl = float(session.last_mark) if (session.position and session.last_mark is not None) else 0.0
                    tot = session.realized + unrl
                    _, _, _, _, rdy, _ = session.warmup_status(now_ms, r["start"] if r else None)
                    curve[name] = [
                        round(session.realized, 5),
                        round(unrl, 5),
                        round(tot, 5),
                        len(session.closed_trades),
                        session.wins,
                        session.losses,
                        1 if rdy else 0,
                    ]
                write_jsonl(eq_file, {
                    "ts_ms": now_ms,
                    "time": ts_to_str(now_ms),
                    "elapsed_s": round(elapsed_offset + (now_mono - start_mono), 1),
                    "round_id": r["id"] if r else None,
                    "s": curve,
                })
                feed_stats["equity_rows"] += 1

            # Periodic checkpoint summary.json
            if now_mono - last_ckpt_mono >= args.checkpoint_interval:
                last_ckpt_mono = now_mono
                summary = build_summary(
                    sessions, meta_map, event_counters, diag_counters,
                    seen_rounds, completed_rounds, feed_stats,
                    start_wall, start_mono, args.duration, snap,
                    elapsed_offset=elapsed_offset, resumed_info=resumed_info,
                )
                try:
                    write_json_atomic(out_dir / "summary.json", summary)
                except OSError as ckpt_err:
                    print(f"[{now_str()}] [WARN] checkpoint write skipped: {ckpt_err}", flush=True)
                ready_cnt = sum(1 for row in summary["strategies"] if row["warmup"]["ready"])
                total_trades = sum(int(row["report"]["closed_trades"]) for row in summary["strategies"])
                open_cnt = sum(1 for row in summary["strategies"] if row["open_position"] is not None)
                top1 = summary["strategies"][0]
                print(
                    f"[{now_str()}] [CHECKPOINT] {summary['elapsed_seconds']:.0f}s/{args.duration}s | "
                    f"round={r['id'] if r else None} | ready={ready_cnt}/{len(sessions)} | "
                    f"closed={total_trades} | open={open_cnt} | #1={top1['strategy']}({top1['total_pnl']:+.4f})",
                    flush=True,
                )

            time.sleep(args.tick)
    finally:
        feed.stop()
        # Flush any remaining in-progress round summary
        for rid in list(round_accs.keys()):
            fin = _round_finalize(round_accs.pop(rid))
            completed_rounds.append(fin)
            completed_round_set.add(fin["round_id"])
            write_jsonl(rounds_file, fin)

        summary = build_summary(
            sessions, meta_map, event_counters, diag_counters,
            seen_rounds, completed_rounds, feed_stats,
            start_wall, start_mono, args.duration, last_snap,
            elapsed_offset=elapsed_offset, resumed_info=resumed_info,
        )
        summary["ended_at"] = now_str()
        write_json_atomic(out_dir / "summary.json", summary)
        for fp in (msg_file, tape_file, eq_file, rounds_file):
            try:
                fp.close()
            except Exception:
                pass

    print(f"\n[{now_str()}] === ARENA FINISHED ({summary['elapsed_seconds']:.1f}s) ===", flush=True)
    for row in summary["strategies"][:10]:
        rep = row["report"]
        print(
            f"#{row['rank']:02d} [{row['series_code']}] {row['strategy']} | "
            f"trades={rep['closed_trades']} (W{rep['wins']}/L{rep['losses']}) | "
            f"realized={rep['realized_pnl']:+.4f} | total={row['total_pnl']:+.4f}",
            flush=True,
        )


if __name__ == "__main__":
    main()
