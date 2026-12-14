# -*- coding: utf-8 -*-
"""Offline Rolling Purged Walk-Forward Trainer, Platt-Tau Calibrator & 3D Bellman Solver for LGBM1~LGBM4.

支持两种离线数据源：
1) --arena-dir arena_runs/3h_20261208  (live_arena_runner 录制的 JSONL 行情带 + rounds.jsonl)
2) --db "E:\\预测数据\\BTC五分钟_当前长期数据.sqlite"  (多日 SQLite 历史库，支持滚动 6d/2d/1d Purged Walk-Forward)

输出产物默认写入：有效策略/_x9_x12_artifacts/{lgbm_ensemble.json, bellman_v_table.npz}
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sqlite3
import sys
import time
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from scipy import optimize

REPO_DIR = Path(__file__).resolve().parent
STRATEGY_DIR = REPO_DIR / "有效策略"
TZ = timezone(timedelta(hours=8))

if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from execution_model import buy_fok, sell_fok  # noqa: E402
from strategy_runtime import BookSeriesView, FeeView, PriceSeriesView, build_segment_starts  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("_x9_x12_core", str(STRATEGY_DIR / "_x9_x12_core.py"))
_CORE = importlib.util.module_from_spec(_SPEC)
sys.modules["_x9_x12_core"] = _CORE
try:
    _SPEC.loader.exec_module(_CORE)
except Exception:
    sys.modules.pop("_x9_x12_core", None)
    raise


def _load_arena_dataset(arena_dir: Path, step_seconds: int = 4):
    rounds = [json.loads(l) for l in (arena_dir / "rounds.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    tape = [json.loads(l) for l in (arena_dir / "market_tape.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]

    round_map = {r["round_id"]: r for r in rounds if r.get("target") is not None and r.get("final_ref") is not None and r.get("winner") in ("up", "down")}

    ref_times, ref_vals = [], []
    spot_times, spot_vals = [], []
    book_records = []
    rows_by_round = defaultdict(list)

    for rec in tape:
        ts_ms = rec.get("ts_ms")
        if ts_ms is None:
            continue
        ts_ms = int(ts_ms)
        if rec.get("reference") is not None:
            if not ref_times or ts_ms > ref_times[-1]:
                ref_times.append(ts_ms)
                ref_vals.append(float(rec["reference"]))
        if rec.get("spot") is not None:
            if not spot_times or ts_ms > spot_times[-1]:
                spot_times.append(ts_ms)
                spot_vals.append(float(rec["spot"]))
        if rec.get("up_bid") is not None and rec.get("up_ask") is not None:
            feat = {
                "up_bid": rec["up_bid"], "up_ask": rec["up_ask"],
                "up_bid_size": rec.get("up_bid_size") or 0.0, "up_ask_size": rec.get("up_ask_size") or 0.0,
                "down_bid": rec.get("down_bid"), "down_ask": rec.get("down_ask"),
                "down_bid_size": rec.get("down_bid_size") or 0.0, "down_ask_size": rec.get("down_ask_size") or 0.0,
                "order_count": rec.get("order_count"),
            }
            book_records.append((ts_ms, feat))
            rid = rec.get("round_id")
            if rid in round_map:
                rows_by_round[rid].append((ts_ms, rec, feat))

    book_times = [t for t, _ in book_records]
    samples = []
    for rid, r_info in sorted(round_map.items(), key=lambda kv: kv[1]["start"]):
        y_label = 1 if r_info["winner"] == "up" else 0
        day_str = datetime.fromtimestamp(float(r_info["start"]), TZ).strftime("%Y-%m-%d")
        last_picked_s = -999.0
        for ts_ms, rec, quote_feat in rows_by_round.get(rid, []):
            elapsed = float(rec.get("elapsed") or 0.0)
            if elapsed < 10.0 or elapsed > 292.0 or (elapsed - last_picked_s) < step_seconds:
                continue
            last_picked_s = elapsed
            pv = PriceSeriesView(ref_times, ref_vals, ts_ms)
            sv = PriceSeriesView(spot_times, spot_vals, ts_ms)
            bv = BookSeriesView(book_records, ts_ms, times=book_times, segment_start_ms=pv.segment_id)
            ctx = {
                "reference": rec.get("reference"),
                "target": r_info["target"],
                "remaining": float(r_info["end"]) - ts_ms / 1000.0,
                "elapsed": elapsed,
                "spot_price": rec.get("spot"),
                "spot_basis": rec.get("spot_basis"),
                "fee_rate_bps": rec.get("fee_bps") or 200.0,
                "price": pv,
                "spot": sv,
                "book": bv,
                **quote_feat,
            }
            feats, bundle = _CORE.extract_features(ctx, prior_df=5.0)
            if feats is None:
                continue
            samples.append({
                "round_id": rid,
                "round_start": float(r_info["start"]),
                "day": day_str,
                "ts_ms": ts_ms,
                "tau": bundle["tau"],
                "z_spot": feats["z_spot"],
                "p_mid": bundle["p_mid"],
                "up_bid": float(quote_feat["up_bid"]),
                "up_ask": float(quote_feat["up_ask"]),
                "down_bid": float(quote_feat["down_bid"]) if quote_feat["down_bid"] is not None else (1.0 - float(quote_feat["up_ask"])),
                "down_ask": float(quote_feat["down_ask"]) if quote_feat["down_ask"] is not None else (1.0 - float(quote_feat["up_bid"])),
                "fee_bps": float(rec.get("fee_bps") or 200.0),
                "feats": feats,
                "y": y_label,
            })
    return samples


def _load_sqlite_dataset(db_path: Path, step_seconds: int = 4):
    """Load causal samples from a local BTCReplay SQLite database (memory-safe fast path via samples)."""
    db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rounds = [dict(r) for r in db.execute(
            "SELECT id,start,end,market_id,target,final,yes_name FROM rounds WHERE target IS NOT NULL AND final IS NOT NULL AND final!=target ORDER BY start"
        ).fetchall()]
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        has_fees = "fee_history" in tables
        sample_cols = {r[1] for r in db.execute("PRAGMA table_info(samples)").fetchall()}
        has_sample_quotes = {"up_bid", "up_ask", "up_bid_size", "up_ask_size"}.issubset(sample_cols)
        spot_expr = "spot_price" if "spot_price" in sample_cols else "NULL AS spot_price"
        extra_cols = []
        for col in ("up_bid", "up_ask", "down_bid", "down_ask", "up_bid_size", "up_ask_size", "down_bid_size", "down_ask_size", "book_order_count", "book_connected"):
            extra_cols.append(col if col in sample_cols else f"NULL AS {col}")
        select_extra = (", " + ", ".join(extra_cols)) if has_sample_quotes else ""
        s_rows = db.execute(
            f"SELECT COALESCE(sample_ms, ts*1000) AS ms, round_id, reference_price, {spot_expr}{select_extra} FROM samples WHERE reference_price IS NOT NULL ORDER BY ms"
        ).fetchall()

        ref_times, ref_vals, spot_times, spot_vals = [], [], [], []
        sample_quotes_by_rid: dict[str, list[tuple[int, dict]]] = {}
        for r in s_rows:
            ms = int(r["ms"])
            if not ref_times or ms > ref_times[-1]:
                ref_times.append(ms)
                ref_vals.append(float(r["reference_price"]))
            if r["spot_price"] is not None and (not spot_times or ms > spot_times[-1]):
                spot_times.append(ms)
                spot_vals.append(float(r["spot_price"]))
            if has_sample_quotes:
                ub = r["up_bid"]
                ua = r["up_ask"]
                bc = r["book_connected"]
                if ub is not None and ua is not None and (bc is None or int(bc) != 0):
                    ub_f = float(ub)
                    ua_f = float(ua)
                    ubs_f = float(r["up_bid_size"] or 0.0)
                    uas_f = float(r["up_ask_size"] or 0.0)
                    db_f = float(r["down_bid"]) if r["down_bid"] is not None else round(1.0 - ua_f, 4)
                    da_f = float(r["down_ask"]) if r["down_ask"] is not None else round(1.0 - ub_f, 4)
                    dbs_f = float(r["down_bid_size"]) if r["down_bid_size"] is not None else uas_f
                    das_f = float(r["down_ask_size"]) if r["down_ask_size"] is not None else ubs_f
                    feat = {
                        "up_bid": ub_f,
                        "up_ask": ua_f,
                        "up_bid_size": ubs_f,
                        "up_ask_size": uas_f,
                        "down_bid": db_f,
                        "down_ask": da_f,
                        "down_bid_size": dbs_f,
                        "down_ask_size": das_f,
                    }
                    if r["book_order_count"] is not None:
                        feat["book_order_count"] = int(r["book_order_count"])
                    rid_str = str(r["round_id"])
                    lst = sample_quotes_by_rid.get(rid_str)
                    if lst is None:
                        sample_quotes_by_rid[rid_str] = [(ms, feat)]
                    elif ms > lst[-1][0]:
                        lst.append((ms, feat))

        ref_seg_starts = build_segment_starts(ref_times)
        spot_seg_starts = build_segment_starts(spot_times)

        import bisect
        samples = []
        for r_info in rounds:
            rid = r_info["id"]
            mkt = int(r_info["market_id"])
            yes_up = str(r_info.get("yes_name") or "Up").strip().lower() in ("up", "涨", "上涨")
            y_label = 1 if float(r_info["final"]) > float(r_info["target"]) else 0
            day_str = datetime.fromtimestamp(float(r_info["start"]), TZ).strftime("%Y-%m-%d")
            start_ms = int(float(r_info["start"]) * 1000)
            end_ms = int(float(r_info["end"]) * 1000)

            fee_bps = 200.0
            if has_fees:
                f_row = db.execute(
                    "SELECT fee_bps FROM fee_history WHERE market_id=? AND recv_ms<=? ORDER BY recv_ms DESC, id DESC LIMIT 1",
                    (mkt, start_ms),
                ).fetchone()
                if f_row is not None and f_row[0] is not None:
                    fee_bps = float(f_row[0])

            if has_sample_quotes:
                book_records = sample_quotes_by_rid.get(str(rid), [])
                if not book_records:
                    continue
                mkt_bt = [b[0] for b in book_records]
            else:
                topic = f"predictOrderbook/{mkt}"
                before = db.execute(
                    "SELECT recv_ms, payload FROM frames WHERE topic=? AND market_id=? AND recv_ms<? ORDER BY recv_ms DESC, id DESC LIMIT 1",
                    (topic, mkt, start_ms),
                ).fetchone()
                f_rows = ([before] if before else []) + db.execute(
                    "SELECT recv_ms, payload FROM frames WHERE topic=? AND market_id=? AND recv_ms>=? AND recv_ms<? ORDER BY recv_ms, id",
                    (topic, mkt, start_ms, end_ms),
                ).fetchall()
                if not f_rows:
                    continue

                mkt_books = []
                for fr in f_rows:
                    try:
                        obj = json.loads(zlib.decompress(fr["payload"]).decode("utf-8"))
                        d = obj.get("data") or {}
                        asks = [(float(p), float(q)) for p, q in d.get("asks", []) if float(q) > 0]
                        bids = [(float(p), float(q)) for p, q in d.get("bids", []) if float(q) > 0]
                        if not asks or not bids:
                            continue
                        ba = min(asks, key=lambda x: x[0])
                        bb = max(bids, key=lambda x: x[0])
                        mkt_books.append((int(fr["recv_ms"]), ba[0], ba[1], bb[0], bb[1]))
                    except Exception:
                        continue

                if not mkt_books:
                    continue
                mkt_bt = [b[0] for b in mkt_books]
                book_records = []
                for b in mkt_books:
                    _, ya, yas, yb, ybs = b
                    feat = (
                        {"up_ask": ya, "up_ask_size": yas, "up_bid": yb, "up_bid_size": ybs,
                         "down_ask": round(1.0 - yb, 4), "down_ask_size": ybs, "down_bid": round(1.0 - ya, 4), "down_bid_size": yas}
                        if yes_up else
                        {"up_ask": round(1.0 - yb, 4), "up_ask_size": ybs, "up_bid": round(1.0 - ya, 4), "up_bid_size": yas,
                         "down_ask": ya, "down_ask_size": yas, "down_bid": yb, "down_bid_size": ybs}
                    )
                    book_records.append((b[0], feat))

            for sec in range(12, 292, step_seconds):
                ts_ms = int((float(r_info["start"]) + sec) * 1000 + 500)
                bi = bisect.bisect_right(mkt_bt, ts_ms) - 1
                if bi < 0 or ts_ms - mkt_bt[bi] > 1500:
                    continue
                pv = PriceSeriesView(ref_times, ref_vals, ts_ms, segment_starts=ref_seg_starts)
                sv = PriceSeriesView(spot_times, spot_vals, ts_ms, segment_starts=spot_seg_starts)
                if pv.current is None:
                    continue
                bv = BookSeriesView(book_records, ts_ms, times=mkt_bt, segment_start_ms=pv.segment_id)
                qf = book_records[bi][1]
                ctx = {
                    "round_id": rid,
                    "reference": pv.current,
                    "target": float(r_info["target"]),
                    "remaining": float(r_info["end"]) - ts_ms / 1000.0,
                    "elapsed": float(sec) + 0.5,
                    "spot_price": sv.current,
                    "spot_basis": (sv.current - pv.current) if sv.current is not None else None,
                    "fee_rate_bps": fee_bps,
                    "price": pv,
                    "spot": sv,
                    "book": bv,
                    **qf,
                }
                feats, bundle = _CORE.extract_features(ctx, prior_df=5.0)
                if feats is None:
                    continue
                exec_quotes = {}
                for lat_ms in (0, 1000, 2000):
                    ti = bisect.bisect_right(mkt_bt, ts_ms + lat_ms) - 1
                    if ti >= 0 and (ts_ms + lat_ms) - mkt_bt[ti] <= 1500:
                        q_lat = book_records[ti][1]
                        exec_quotes[lat_ms] = (
                            float(q_lat["up_ask"]), float(q_lat.get("up_ask_size") or 0.0), float(q_lat["up_bid"]),
                            float(q_lat["down_ask"]), float(q_lat.get("down_ask_size") or 0.0), float(q_lat["down_bid"]),
                        )
                # Conservative future min-ask in [ts+2s, min(ts+15s, end-20s)] for Maker Post-Only OOS eval ONLY
                m_start_ms = ts_ms + 2000
                m_end_ms = min(ts_ms + 15000, end_ms - 20000)
                min_ua_15 = 1.0
                min_da_15 = 1.0
                if m_end_ms > m_start_ms:
                    mi0 = bisect.bisect_left(mkt_bt, m_start_ms)
                    mi1 = bisect.bisect_right(mkt_bt, m_end_ms)
                    for mi in range(mi0, mi1):
                        qm = book_records[mi][1]
                        if qm["up_ask"] < min_ua_15:
                            min_ua_15 = float(qm["up_ask"])
                        if qm["down_ask"] < min_da_15:
                            min_da_15 = float(qm["down_ask"])
                samples.append({
                    "round_id": rid,
                    "round_start": float(r_info["start"]),
                    "day": day_str,
                    "ts_ms": ts_ms,
                    "tau": bundle["tau"],
                    "z_spot": feats["z_spot"],
                    "p_mid": bundle["p_mid"],
                    "up_bid": float(qf["up_bid"]),
                    "up_ask": float(qf["up_ask"]),
                    "up_ask_size": float(qf.get("up_ask_size") or 0.0),
                    "down_bid": float(qf["down_bid"]),
                    "down_ask": float(qf["down_ask"]),
                    "down_ask_size": float(qf.get("down_ask_size") or 0.0),
                    "exec_quotes": exec_quotes,
                    "maker_min_ask_15s": (min_ua_15, min_da_15),
                    "fee_bps": fee_bps,
                    "feats": feats,
                    "y": y_label,
                })
        return samples
    finally:
        db.close()


def _feats_with_df(s: dict, prior_df: float) -> tuple[dict, float]:
    """Recompute prior-dependent features using exact fold prior_df (fixes train/serve skew)."""
    p_prior = _CORE.clamp(_CORE.student_t_cdf(s["z_spot"], df=prior_df), 0.002, 0.998)
    f = dict(s["feats"])
    f["prior_minus_mid"] = p_prior - float(s["p_mid"])
    f["prior_minus_ask_up"] = p_prior - float(s["up_ask"])
    f["prior_minus_ask_down"] = (1.0 - p_prior) - float(s["down_ask"])
    return f, p_prior


def _round_equal_weights(samples: list[dict]) -> np.ndarray:
    """Assign each row 1 / n_rows_in_round so every round sums to total weight 1.0."""
    counts = defaultdict(int)
    for s in samples:
        counts[s["round_id"]] += 1
    return np.array([1.0 / max(1, counts[s["round_id"]]) for s in samples], dtype=float)


def _chronological_round_order(samples: list[dict]) -> list[tuple[str, str, float]]:
    meta = {}
    for s in samples:
        rid = s["round_id"]
        if rid not in meta:
            meta[rid] = (rid, s["day"], float(s.get("round_start", s["ts_ms"] / 1000.0)))
    return sorted(meta.values(), key=lambda x: x[2])


def _build_rolling_folds(
    samples: list[dict],
    train_days: int = 6,
    cal_days: int = 2,
    test_days: int = 1,
    purge_rounds: int = 1,
) -> list[dict]:
    """Build rolling Purged Walk-Forward folds (default 6d train -> 2d cal -> 1d test, purged boundaries)."""
    round_order = _chronological_round_order(samples)
    days = sorted({d for _, d, _ in round_order})
    n_rounds = len(round_order)
    purge = max(1, int(purge_rounds))
    folds = []

    if len(days) >= 4:
        if len(days) >= train_days + cal_days + test_days:
            tr_d, cal_d, te_d = train_days, cal_days, test_days
        else:
            te_d = 1
            cal_d = 2 if len(days) >= 6 else 1
            tr_d = max(2, len(days) - cal_d - te_d)

        for d0 in range(0, len(days) - (tr_d + cal_d + te_d) + 1, te_d):
            tr_days = set(days[d0:d0 + tr_d])
            cal_days_s = set(days[d0 + tr_d:d0 + tr_d + cal_d])
            te_days = set(days[d0 + tr_d + cal_d:d0 + tr_d + cal_d + te_d])

            tr_rids = [rid for rid, d, _ in round_order if d in tr_days]
            cal_rids = [rid for rid, d, _ in round_order if d in cal_days_s][purge:]
            te_rids = [rid for rid, d, _ in round_order if d in te_days][purge:]
            if len(tr_rids) < 2 or len(cal_rids) < 2 or len(te_rids) < 1:
                continue
            tr_set, cal_set, te_set = set(tr_rids), set(cal_rids), set(te_rids)
            folds.append({
                "fold": len(folds) + 1,
                "label": f"{days[d0]}..{days[d0 + tr_d - 1]} -> cal {days[d0 + tr_d]}..{days[d0 + tr_d + cal_d - 1]} -> oos {days[d0 + tr_d + cal_d]}..{days[d0 + tr_d + cal_d + te_d - 1]}",
                "tr": [s for s in samples if s["round_id"] in tr_set],
                "cal": [s for s in samples if s["round_id"] in cal_set],
                "oos": [s for s in samples if s["round_id"] in te_set],
                "n_tr_rounds": len(tr_rids),
                "n_cal_rounds": len(cal_rids),
                "n_oos_rounds": len(te_rids),
            })

    if not folds and n_rounds >= 24:
        rids = [rid for rid, _, _ in round_order]
        cal_len = max(4, int(round(n_r := n_rounds) * 0.18))
        te_len = max(3, int(round(n_r * 0.15)))
        first_te_start = max(6 + cal_len + 2 * purge, n_r - 3 * te_len)
        for k in range(3):
            te_s = first_te_start + k * te_len
            te_e = n_r if k == 2 else min(n_r, te_s + te_len)
            cal_e = te_s - purge
            cal_s = max(4 + purge, cal_e - cal_len)
            tr_e = cal_s - purge
            if tr_e < 4 or (cal_e - cal_s) < 3 or (te_e - te_s) < 2:
                continue
            tr_rids = rids[:tr_e]
            cal_rids = rids[cal_s:cal_e]
            te_rids = rids[te_s:te_e]
            tr_set, cal_set, te_set = set(tr_rids), set(cal_rids), set(te_rids)
            folds.append({
                "fold": len(folds) + 1,
                "label": f"rounds[0:{tr_e}) -> cal[{cal_s}:{cal_e}) -> oos[{te_s}:{te_e}) (short-data rolling fallback)",
                "tr": [s for s in samples if s["round_id"] in tr_set],
                "cal": [s for s in samples if s["round_id"] in cal_set],
                "oos": [s for s in samples if s["round_id"] in te_set],
                "n_tr_rounds": len(tr_rids),
                "n_cal_rounds": len(cal_rids),
                "n_oos_rounds": len(te_rids),
            })

    if not folds:
        rids = [rid for rid, _, _ in round_order]
        i1 = max(2, int(n_rounds * 0.50))
        i2 = max(i1 + purge + 2, int(n_rounds * 0.72))
        tr_rids = rids[:i1]
        cal_rids = rids[i1 + purge:i2]
        te_rids = rids[i2 + purge:]
        tr_set, cal_set, te_set = set(tr_rids), set(cal_rids), set(te_rids)
        folds.append({
            "fold": 1,
            "label": f"rounds[0:{i1}) -> cal[{i1 + purge}:{i2}) -> oos[{i2 + purge}:{n_rounds}) (single short fallback)",
            "tr": [s for s in samples if s["round_id"] in tr_set],
            "cal": [s for s in samples if s["round_id"] in cal_set],
            "oos": [s for s in samples if s["round_id"] in te_set],
            "n_tr_rounds": len(tr_rids),
            "n_cal_rounds": len(cal_rids),
            "n_oos_rounds": len(te_rids),
        })
    return folds


def _select_deploy_split(samples: list[dict], train_days: int = 6, cal_days: int = 2, purge_rounds: int = 1):
    """Select the most recent purged train -> cal split for final deployment artifacts."""
    round_order = _chronological_round_order(samples)
    days = sorted({d for _, d, _ in round_order})
    purge = max(1, int(purge_rounds))
    if len(days) >= train_days + cal_days:
        tr_days = set(days[-(train_days + cal_days):-cal_days])
        cal_days_s = set(days[-cal_days:])
        tr_rids = [rid for rid, d, _ in round_order if d in tr_days]
        cal_rids = [rid for rid, d, _ in round_order if d in cal_days_s][purge:]
    elif len(days) >= 3:
        tr_days = set(days[:-1])
        cal_days_s = set(days[-1:])
        tr_rids = [rid for rid, d, _ in round_order if d in tr_days]
        cal_rids = [rid for rid, d, _ in round_order if d in cal_days_s][purge:]
    else:
        rids = [rid for rid, _, _ in round_order]
        split = max(2, int(len(rids) * 0.72))
        tr_rids = rids[:split]
        cal_rids = rids[split + purge:] or rids[split:]
    tr_set, cal_set = set(tr_rids), set(cal_rids)
    return (
        [s for s in samples if s["round_id"] in tr_set],
        [s for s in samples if s["round_id"] in cal_set],
        len(tr_rids),
        len(cal_rids),
    )


def _fit_student_t_df(train_samples: list[dict]) -> float:
    zs = np.array([s["z_spot"] for s in train_samples], dtype=float)
    ys = np.array([s["y"] for s in train_samples], dtype=float)
    w = _round_equal_weights(train_samples)
    w_norm = w / max(1e-12, float(np.sum(w)))

    def nll(df_val):
        probs = np.array([_CORE.student_t_cdf(z, df=df_val) for z in zs], dtype=float)
        probs = np.clip(probs, 1e-5, 1.0 - 1e-5)
        return float(-np.sum(w_norm * (ys * np.log(probs) + (1.0 - ys) * np.log(1.0 - probs))))

    res = optimize.minimize_scalar(nll, bounds=(2.6, 25.0), method="bounded")
    return round(float(res.x), 3) if res.success else 5.0


# ==============================================================================
# Scheme-B Shallow Regularized Residual GBDT (depth=2, leaves=4, round-weighted)
# ==============================================================================

def _fit_newton_tree(X, g, h, weights, feat_indices, max_depth=2, min_child_weight=10.0, reg_lambda=30.0, min_gain=1e-3):
    nodes = []

    def build(idx_mask, depth):
        node_id = len(nodes)
        nodes.append({"f": -1, "t": 0.0, "l": -1, "r": -1, "v": 0.0})
        w_sum = float(np.sum(weights[idx_mask]))
        G = float(np.sum(weights[idx_mask] * g[idx_mask]))
        H = float(np.sum(weights[idx_mask] * h[idx_mask]))
        leaf_val = -G / (H + reg_lambda)
        if depth >= max_depth or w_sum < 2.0 * min_child_weight:
            nodes[node_id]["v"] = float(np.clip(leaf_val, -0.8, 0.8))
            return node_id

        parent_score = (G * G) / (H + reg_lambda)
        best_gain = min_gain
        best_split = None
        sub_X = X[idx_mask]
        sub_w = weights[idx_mask]
        sub_wg = sub_w * g[idx_mask]
        sub_wh = sub_w * h[idx_mask]

        for fi in feat_indices:
            col = sub_X[:, fi]
            qs = np.unique(np.quantile(col, np.linspace(0.08, 0.92, 13)))
            for thr in qs:
                left_m = col <= thr
                wl = float(np.sum(sub_w[left_m]))
                wr = w_sum - wl
                if wl < min_child_weight or wr < min_child_weight:
                    continue
                gl = float(np.sum(sub_wg[left_m]))
                hl = float(np.sum(sub_wh[left_m]))
                gr = G - gl
                hr = H - hl
                gain = 0.5 * ((gl * gl) / (hl + reg_lambda) + (gr * gr) / (hr + reg_lambda) - parent_score)
                if gain > best_gain:
                    best_gain = gain
                    best_split = (int(fi), float(thr))

        if best_split is None:
            nodes[node_id]["v"] = float(np.clip(leaf_val, -0.8, 0.8))
            return node_id

        fi, thr = best_split
        left_mask = idx_mask & (X[:, fi] <= thr)
        right_mask = idx_mask & (X[:, fi] > thr)
        l_id = build(left_mask, depth + 1)
        r_id = build(right_mask, depth + 1)
        nodes[node_id].update({"f": fi, "t": thr, "l": l_id, "r": r_id, "v": 0.0})
        return node_id

    build(np.ones(len(X), dtype=bool), 0)
    return {
        "f": [n["f"] for n in nodes],
        "t": [round(n["t"], 6) for n in nodes],
        "l": [n["l"] for n in nodes],
        "r": [n["r"] for n in nodes],
        "v": [round(n["v"], 6) for n in nodes],
    }


def _eval_tree_batch(tree: dict, X: np.ndarray) -> np.ndarray:
    out = np.empty(len(X), dtype=float)
    f, t, l, r, v = tree["f"], tree["t"], tree["l"], tree["r"], tree["v"]
    for i in range(len(X)):
        idx = 0
        while True:
            fi = f[idx]
            if fi < 0:
                out[i] = v[idx]
                break
            idx = l[idx] if X[i, fi] <= t[idx] else r[idx]
    return out


def _convert_lgb_tree(lgb_node: dict, feat_map: dict, nodes: list):
    node_id = len(nodes)
    nodes.append({"f": -1, "t": 0.0, "l": -1, "r": -1, "v": 0.0})
    if "leaf_value" in lgb_node:
        nodes[node_id]["v"] = round(float(lgb_node["leaf_value"]), 6)
        return node_id
    sf = lgb_node["split_feature"]
    fi = int(sf) if isinstance(sf, int) else feat_map[sf]
    thr = round(float(lgb_node["threshold"]), 6)
    l_id = _convert_lgb_tree(lgb_node["left_child"], feat_map, nodes)
    r_id = _convert_lgb_tree(lgb_node["right_child"], feat_map, nodes)
    nodes[node_id].update({"f": fi, "t": thr, "l": l_id, "r": r_id})
    return node_id


def _prepare_bagged_batch(
    round_lists: list[list[dict]],
    feat_names: list[str],
    prior_df: float,
    base_mode: str,
    rng: np.random.Generator,
    frames_per_round: int,
):
    sub_samples = []
    sub_weights = []
    for rows in round_lists:
        if frames_per_round > 0 and len(rows) > frames_per_round:
            chosen = rng.choice(len(rows), size=frames_per_round, replace=False)
            picked = [rows[int(i)] for i in sorted(chosen)]
        else:
            picked = rows
        w_round = 1.0 / max(1, len(picked))
        sub_samples.extend(picked)
        sub_weights.extend([w_round] * len(picked))
    X = np.array([[float(s["feats"][fn]) for fn in feat_names] for s in sub_samples], dtype=float)
    y = np.array([s["y"] for s in sub_samples], dtype=float)
    if base_mode == "mid":
        p_base = np.clip(np.array([float(s["p_mid"]) for s in sub_samples], dtype=float), 0.002, 0.998)
    else:
        p_base = np.clip(np.array([_CORE.student_t_cdf(s["z_spot"], df=prior_df) for s in sub_samples]), 0.002, 0.998)
    init_score = np.log(p_base / (1.0 - p_base))
    return X, y, np.asarray(sub_weights, dtype=float), init_score


def _fit_oblivious_numpy_tree(
    X: np.ndarray,
    g: np.ndarray,
    h: np.ndarray,
    w: np.ndarray,
    feat_sub: list[int],
    max_depth: int = 3,
    min_child_weight: float = 12.0,
    reg_lambda: float = 30.0,
    min_gain: float = 1e-3,
) -> dict:
    wg = w * g
    wh = w * h
    leaf_ids = np.zeros(len(X), dtype=int)
    splits = []
    for depth in range(int(max_depth)):
        n_cur = 1 << depth
        g_cur = np.bincount(leaf_ids, weights=wg, minlength=n_cur)
        h_cur = np.bincount(leaf_ids, weights=wh, minlength=n_cur)
        parent_score = float(np.sum((g_cur * g_cur) / (h_cur + reg_lambda)))
        best_gain = float(min_gain)
        best_split = None
        for fi in feat_sub:
            col = X[:, fi]
            if float(np.max(col) - np.min(col)) <= 1e-9:
                continue
            qs = np.unique(np.quantile(col, [0.15, 0.30, 0.50, 0.70, 0.85]))
            for thr in qs:
                right_b = (col > float(thr)).astype(int)
                new_ids = leaf_ids | (right_b << depth)
                g_new = np.bincount(new_ids, weights=wg, minlength=n_cur * 2)
                h_new = np.bincount(new_ids, weights=wh, minlength=n_cur * 2)
                w_new = np.bincount(new_ids, weights=w, minlength=n_cur * 2)
                w_pairs = w_new.reshape(n_cur, 2)
                active_ok = True
                for li in range(n_cur):
                    if (w_pairs[li, 0] + w_pairs[li, 1]) > 1e-9 and (w_pairs[li, 0] < min_child_weight or w_pairs[li, 1] < min_child_weight):
                        active_ok = False
                        break
                if not active_ok:
                    continue
                gain = 0.5 * (float(np.sum((g_new * g_new) / (h_new + reg_lambda))) - parent_score)
                if gain > best_gain:
                    best_gain = gain
                    best_split = (int(fi), float(thr))
        if best_split is None:
            break
        fi, thr = best_split
        splits.append([fi, round(thr, 6)])
        leaf_ids = leaf_ids | (((X[:, fi] > thr).astype(int)) << depth)

    n_leaves = 1 << len(splits)
    g_fin = np.bincount(leaf_ids, weights=wg, minlength=n_leaves)
    h_fin = np.bincount(leaf_ids, weights=wh, minlength=n_leaves)
    leaves = [round(float(np.clip(-g_fin[i] / (h_fin[i] + reg_lambda), -0.8, 0.8)), 6) for i in range(n_leaves)]
    return {"kind": "oblivious", "splits": splits, "leaves": leaves}


def _train_catboost_ensemble(
    train_samples: list[dict],
    prior_df: float,
    feat_names: list[str] | None = None,
    n_models: int = 5,
    reg_lambda: float = 30.0,
    frames_per_round: int = 4,
    base_mode: str = "prior",
):
    feat_names = list(feat_names or _CORE.CORE_MODEL_FEATURES)
    by_round = defaultdict(list)
    for s in train_samples:
        by_round[s["round_id"]].append(s)
    round_lists = list(by_round.values())
    n_rounds = len(round_lists)
    if n_rounds == 0:
        return [], "empty"
    try:
        import catboost as cb
        use_cb = True
    except ImportError:
        use_cb = False

    models = []
    n_feats = len(feat_names)
    min_rounds_leaf = max(3, min(40, n_rounds // 14))
    backend_tag = "catboost" if use_cb else "numpy_oblivious_gbdt"
    for m_idx in range(n_models):
        rng = np.random.default_rng(142 + m_idx * 101)
        X, y, weights, init_score = _prepare_bagged_batch(round_lists, feat_names, prior_df, base_mode, rng, frames_per_round)
        if use_cb:
            import tempfile
            pool = cb.Pool(X, label=y, weight=weights, baseline=init_score)
            clf = cb.CatBoostClassifier(
                iterations=40,
                depth=3,
                learning_rate=0.05,
                l2_leaf_reg=float(reg_lambda),
                loss_function="Logloss",
                random_seed=142 + m_idx,
                verbose=False,
            )
            clf.fit(pool)
            with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
                tmp_path = Path(tf.name)
            try:
                clf.save_model(str(tmp_path), format="json")
                cb_dump = json.loads(tmp_path.read_text(encoding="utf-8"))
            finally:
                tmp_path.unlink(missing_ok=True)
            sb = cb_dump.get("scale_and_bias") or [1.0, 0.0]
            scale = float(sb[0]) if len(sb) >= 1 else 1.0
            bias = float(sb[1]) if len(sb) >= 2 else 0.0
            raw_trees = cb_dump.get("oblivious_trees") or []
            n_t = max(1, len(raw_trees))
            probe_n = min(120, len(X))
            probe_pool = cb.Pool(X[:probe_n], baseline=np.zeros(probe_n))
            cb_raw = np.asarray(clf.predict(probe_pool, prediction_type="RawFormulaVal"), dtype=float)
            cand_orders = []
            for rev in (False, True):
                m_cand = []
                for ot in raw_trees:
                    sp = [
                        [int(sp_d.get("float_feature_index", sp_d.get("feature_index", 0))), round(float(sp_d["border"]), 6)]
                        for sp_d in (reversed(ot["splits"]) if rev else ot["splits"])
                    ]
                    lvs = [round(float(v) * scale + bias / n_t, 6) for v in ot["leaf_values"]]
                    m_cand.append({"kind": "oblivious", "splits": sp, "leaves": lvs})
                est = np.array([sum(_CORE._eval_tree(tr, X[i].tolist()) for tr in m_cand) for i in range(probe_n)], dtype=float)
                cand_orders.append((float(np.max(np.abs(est - cb_raw))), m_cand))
            cand_orders.sort(key=lambda item: item[0])
            if cand_orders[0][0] > 5e-3:
                raise RuntimeError(f"CatBoost dump parity mismatch: max_err={cand_orders[0][0]:.6f}")
            models.append(cand_orders[0][1])
        else:
            margin = init_score.copy()
            lr = 0.05
            m_trees = []
            for _ in range(36):
                prob = 1.0 / (1.0 + np.exp(-np.clip(margin, -30.0, 30.0)))
                g = prob - y
                h = np.maximum(prob * (1.0 - prob), 1e-4)
                bag_mask = rng.random(len(X)) < 0.85
                feat_sub = sorted(rng.choice(n_feats, size=max(4, int(round(0.8 * n_feats))), replace=False).tolist())
                tr = _fit_oblivious_numpy_tree(
                    X[bag_mask], g[bag_mask], h[bag_mask], weights[bag_mask],
                    feat_sub, max_depth=3, min_child_weight=float(min_rounds_leaf),
                    reg_lambda=float(reg_lambda), min_gain=1e-3,
                )
                tr["leaves"] = [round(v * lr, 6) for v in tr["leaves"]]
                est_step = np.array([_CORE._eval_tree(tr, X[i].tolist()) for i in range(len(X))], dtype=float)
                margin += est_step
                m_trees.append(tr)
            models.append(m_trees)
    return models, backend_tag


def _convert_xgb_tree(xgb_node: dict, feat_map: dict, nodes: list):
    node_id = len(nodes)
    nodes.append({"f": -1, "t": 0.0, "l": -1, "r": -1, "v": 0.0})
    if "leaf" in xgb_node:
        nodes[node_id]["v"] = round(float(xgb_node["leaf"]), 6)
        return node_id
    sp = xgb_node["split"]
    fi = int(sp) if isinstance(sp, int) else feat_map[sp]
    sc = float(np.float32(xgb_node["split_condition"]))
    prev_f32 = float(np.nextafter(np.float32(sc), np.float32(-np.inf)))
    thr = 0.5 * (prev_f32 + sc)
    children = {int(ch["nodeid"]): ch for ch in xgb_node["children"]}
    l_id = _convert_xgb_tree(children[int(xgb_node["yes"])], feat_map, nodes)
    r_id = _convert_xgb_tree(children[int(xgb_node["no"])], feat_map, nodes)
    nodes[node_id].update({"f": fi, "t": thr, "l": l_id, "r": r_id})
    return node_id


def _train_xgboost_ensemble(
    train_samples: list[dict],
    prior_df: float,
    feat_names: list[str] | None = None,
    n_models: int = 5,
    max_depth: int = 2,
    reg_lambda: float = 30.0,
    frames_per_round: int = 4,
    base_mode: str = "prior",
):
    import xgboost as xgb

    feat_names = list(feat_names or _CORE.CORE_MODEL_FEATURES)
    by_round = defaultdict(list)
    for s in train_samples:
        by_round[s["round_id"]].append(s)
    round_lists = list(by_round.values())
    n_rounds = len(round_lists)
    if n_rounds == 0:
        return [], "empty"
    min_rounds_leaf = max(3, min(50, n_rounds // 12))
    feat_map = {fn: i for i, fn in enumerate(feat_names)}
    mono_pos = {"z_spot", "basis_z", "ofi_10", "mom_10"}
    mono_str = "(" + ",".join("1" if fn in mono_pos else "0" for fn in feat_names) + ")"
    models = []
    for m_idx in range(n_models):
        rng = np.random.default_rng(242 + m_idx * 101)
        X, y, weights, init_score = _prepare_bagged_batch(round_lists, feat_names, prior_df, base_mode, rng, frames_per_round)
        dmat = xgb.DMatrix(X, label=y, weight=weights, base_margin=init_score, feature_names=feat_names)
        booster = xgb.train(
            {
                "objective": "binary:logistic",
                "eval_metric": "logloss",
                "max_depth": int(max_depth),
                "eta": 0.05,
                "lambda": float(reg_lambda),
                "gamma": 0.10,
                "min_child_weight": float(min_rounds_leaf * 0.15),
                "subsample": 0.85,
                "colsample_bytree": 0.80,
                "monotone_constraints": mono_str,
                "base_score": 0.5,
                "seed": 242 + m_idx,
                "verbosity": 0,
            },
            dmat,
            num_boost_round=35,
        )
        m_trees = []
        for raw_json in booster.get_dump(dump_format="json"):
            nodes = []
            _convert_xgb_tree(json.loads(raw_json), feat_map, nodes)
            m_trees.append({
                "f": [n["f"] for n in nodes], "t": [n["t"] for n in nodes],
                "l": [n["l"] for n in nodes], "r": [n["r"] for n in nodes], "v": [n["v"] for n in nodes],
            })
        probe_n = min(120, len(X))
        X_probe = X[:probe_n].astype(np.float32)
        probe_mat = xgb.DMatrix(X_probe, base_margin=np.zeros(probe_n), feature_names=feat_names)
        xgb_raw = np.asarray(booster.predict(probe_mat, output_margin=True), dtype=float)
        est = np.array([sum(_CORE._eval_tree(tr, X_probe[i].tolist()) for tr in m_trees) for i in range(probe_n)], dtype=float)
        max_err = float(np.max(np.abs(est - xgb_raw)))
        if max_err > 5e-3:
            raise RuntimeError(f"XGBoost dump parity mismatch: max_err={max_err:.6f}")
        models.append(m_trees)
    return models, "xgboost_monotone"


def _train_spline_gam_ensemble(
    train_samples: list[dict],
    prior_df: float,
    feat_names: list[str] | None = None,
    n_models: int = 5,
    reg_l2: float = 18.0,
    frames_per_round: int = 4,
    base_mode: str = "prior",
):
    feat_names = list(feat_names or _CORE.CORE_MODEL_FEATURES)
    by_round = defaultdict(list)
    for s in train_samples:
        by_round[s["round_id"]].append(s)
    round_lists = list(by_round.values())
    n_rounds = len(round_lists)
    if n_rounds == 0:
        return [], "empty"
    knots = (-1.0, 0.0, 1.0)
    models = []
    for m_idx in range(n_models):
        rng = np.random.default_rng(342 + m_idx * 101)
        X, y, weights, init_score = _prepare_bagged_batch(round_lists, feat_names, prior_df, base_mode, rng, frames_per_round)
        means = np.mean(X, axis=0)
        stds = np.maximum(1e-4, np.std(X, axis=0))
        Z = np.clip((X - means) / stds, -3.5, 3.5)
        cols = [np.ones(len(Z), dtype=float)]
        hinge_mask = [0.0]
        for j in range(Z.shape[1]):
            zj = Z[:, j]
            cols.append(zj)
            hinge_mask.append(1.0)
            for kv in knots:
                cols.append(np.maximum(0.0, zj - kv))
                hinge_mask.append(3.0)
        B = np.column_stack(cols)
        pen_vec = np.asarray(hinge_mask, dtype=float) * (float(reg_l2) / max(1.0, float(np.sum(weights))))
        w_norm = weights / max(1e-9, float(np.sum(weights)))

        def obj_grad(w_vec):
            logits = init_score + B @ w_vec
            probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -30.0, 30.0)))
            nll = float(np.sum(w_norm * (np.logaddexp(0.0, logits) - y * logits)))
            pen = 0.5 * float(np.sum(pen_vec * (w_vec * w_vec)))
            grad = B.T @ (w_norm * (probs - y)) + pen_vec * w_vec
            return nll + pen, grad

        res = optimize.minimize(obj_grad, np.zeros(B.shape[1], dtype=float), jac=True, method="L-BFGS-B")
        w_opt = res.x
        feat_specs = []
        off = 1
        stride = 1 + len(knots)
        for j in range(Z.shape[1]):
            feat_specs.append({
                "fi": int(j),
                "mean": round(float(means[j]), 6),
                "std": round(float(stds[j]), 6),
                "knots": list(knots),
                "w_lin": round(float(w_opt[off]), 6),
                "w_hinges": [round(float(v), 6) for v in w_opt[off + 1:off + stride]],
            })
            off += stride
        models.append([{"kind": "spline_gam", "intercept": round(float(w_opt[0]), 6), "features": feat_specs}])
    return models, "spline_gam"


def _run_extended_suite(samples: list[dict], folds: list[dict], args, feat_names: list[str], out_dir: Path, src_desc: str):
    """Evaluate LGBM_6 (CatBoost), LGBM_7 (XGBoost monotone), and LGBM_5 (LGBM2+CatBoost+SplineGAM) across rolling OOS folds."""
    tr_dep, cal_dep, n_tr_dep, n_cal_dep = _select_deploy_split(samples, train_days=args.train_days, cal_days=args.cal_days, purge_rounds=args.purge_rounds)
    fold_cache = {}
    for f in folds:
        tr, cal, oos = f["tr"], f["cal"], f["oos"]
        f_df = _fit_student_t_df(tr)
        m_lgbm, _ = _train_ensemble(tr, prior_df=f_df, feat_names=feat_names, n_models=5, max_depth=args.max_depth, num_leaves=args.num_leaves, reg_lambda=args.reg_lambda, frames_per_round=args.frames_per_round, base_mode=args.base_mode)
        m_cb, cb_kind = _train_catboost_ensemble(tr, prior_df=f_df, feat_names=feat_names, n_models=5, reg_lambda=args.reg_lambda, frames_per_round=args.frames_per_round, base_mode=args.base_mode)
        m_xgb, xgb_kind = _train_xgboost_ensemble(tr, prior_df=f_df, feat_names=feat_names, n_models=5, max_depth=args.max_depth, reg_lambda=args.reg_lambda, frames_per_round=args.frames_per_round, base_mode=args.base_mode)
        m_gam, _ = _train_spline_gam_ensemble(tr, prior_df=f_df, feat_names=feat_names, n_models=5, reg_l2=18.0, frames_per_round=args.frames_per_round, base_mode=args.base_mode)
        fold_cache[f["fold"]] = {
            "f_df": f_df, "cal": cal, "oos": oos,
            "LGBM_6": (m_cb, cb_kind),
            "LGBM_7": (m_xgb, xgb_kind),
            "LGBM_5": (m_lgbm + m_cb + m_gam, f"blend(lightgbm+{cb_kind}+spline_gam)"),
        }

    specs = [
        ("LGBM_5", "lgbm5_blend_ensemble.json"),
        ("LGBM_6", "lgbm6_catboost_ensemble.json"),
        ("LGBM_7", "lgbm7_xgboost_ensemble.json"),
    ]
    for tag, fname in specs:
        pooled_oos, pooled_cal_p, pooled_m1 = [], [], []
        kind_str = tag
        for f in folds:
            fc = fold_cache[f["fold"]]
            f_df, cal, oos = fc["f_df"], fc["cal"], fc["oos"]
            f_models, kind_str = fc[tag]
            f_cal = _fit_platt_calibrator(cal, f_models, f_df, feat_names, use_tau_term=not args.no_tau_cal, base_mode=args.base_mode)
            cal_ens = _CORE.ResidualEnsembleModel({"base_mode": args.base_mode, "prior_df": f_df, "feature_names": feat_names, "models": f_models, "calibrator": f_cal})
            cal_f = np.array([cal_ens.predict(s["feats"], _CORE.student_t_cdf(s["z_spot"], df=f_df), s["tau"], 0.0, p_mid=s["p_mid"])["p_mean"] for s in oos], dtype=float)
            phi, sigma_eps, sigma_x_base, mu_eps = _fit_bellman_dynamics(cal, cal_ens)
            f_tables = _CORE.solve_bellman_tables(phi=phi, sigma_eps=sigma_eps, sigma_x_base=sigma_x_base, mu_eps=mu_eps)
            pooled_m1.extend(_eval_oos_round_pnl(oos, cal_ens, f_tables, risk_averse=False, exit_ucb_kappa=args.exit_ucb_kappa, min_hold_seconds=args.min_hold_seconds, bellman_min_adv=args.bellman_min_adv))
            pooled_oos.extend(oos)
            pooled_cal_p.extend(cal_f.tolist())

        w_pool = _round_equal_weights(pooled_oos)
        ys_pool = np.array([s["y"] for s in pooled_oos], dtype=float)
        mids_pool = np.array([s["p_mid"] for s in pooled_oos], dtype=float)
        ll_cal, ll_mid, bss_cal, ece_cal = _eval_prob_metrics(np.asarray(pooled_cal_p), ys_pool, mids_pool, weights=w_pool)
        round_probs = _aggregate_round_probs(pooled_oos, np.asarray(pooled_cal_p))
        boot = _round_block_bootstrap(round_probs, pooled_m1, pooled_m1, n_boot=args.bootstrap, block_rounds=args.block_rounds)
        b1_ent = sum(1 for r in pooled_m1 if r["entered"])
        print(
            f"[EXT {tag} | {kind_str}] OOS LogLoss={ll_cal:.4f}(mid={ll_mid:.4f}) BSS={bss_cal:+.4f} ECE={ece_cal:.4f} | "
            f"B1 Hold entries={b1_ent} TotalPnL={boot['b1_hold_pnl']['point']:+.2f} U (95%CI {boot['b1_hold_pnl']['ci95']})"
        )

    # Deploy final artifacts on tr_dep + cal_dep
    dep_df = _fit_student_t_df(tr_dep)
    dep_lgbm, _ = _train_ensemble(tr_dep, prior_df=dep_df, feat_names=feat_names, n_models=5, max_depth=args.max_depth, num_leaves=args.num_leaves, reg_lambda=args.reg_lambda, frames_per_round=args.frames_per_round, base_mode=args.base_mode)
    dep_cb, cb_kind = _train_catboost_ensemble(tr_dep, prior_df=dep_df, feat_names=feat_names, n_models=5, reg_lambda=args.reg_lambda, frames_per_round=args.frames_per_round, base_mode=args.base_mode)
    dep_xgb, xgb_kind = _train_xgboost_ensemble(tr_dep, prior_df=dep_df, feat_names=feat_names, n_models=5, max_depth=args.max_depth, reg_lambda=args.reg_lambda, frames_per_round=args.frames_per_round, base_mode=args.base_mode)
    dep_gam, _ = _train_spline_gam_ensemble(tr_dep, prior_df=dep_df, feat_names=feat_names, n_models=5, reg_l2=18.0, frames_per_round=args.frames_per_round, base_mode=args.base_mode)

    deploy_map = {
        "lgbm5_blend_ensemble.json": (dep_lgbm + dep_cb + dep_gam, f"blend(lightgbm+{cb_kind}+spline_gam)"),
        "lgbm6_catboost_ensemble.json": (dep_cb, cb_kind),
        "lgbm7_xgboost_ensemble.json": (dep_xgb, xgb_kind),
    }
    for fname, (d_models, d_kind) in deploy_map.items():
        d_cal = _fit_platt_calibrator(cal_dep, d_models, dep_df, feat_names, use_tau_term=not args.no_tau_cal, base_mode=args.base_mode)
        art = {
            "version": 3,
            "base_mode": args.base_mode,
            "trained_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "source": src_desc,
            "trainer_backend": d_kind,
            "prior_df": dep_df,
            "feature_names": feat_names,
            "models": d_models,
            "calibrator": d_cal,
            "calibrators": {},
            "training_config": {"base_mode": args.base_mode, "reg_lambda": args.reg_lambda, "deploy_rounds": {"train": n_tr_dep, "cal": n_cal_dep}},
        }
        p = out_dir / fname
        p.write_text(json.dumps(art, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"[EXT DEPLOY] saved={p.name} backend={d_kind} members={len(d_models)} platt=(a={d_cal['a']:+.4f},b={d_cal['b']:.4f},c={d_cal['c']:+.4f})")


def _train_ensemble(
    train_samples: list[dict],
    prior_df: float,
    feat_names: list[str] | None = None,
    n_models: int = 5,
    max_depth: int = 2,
    num_leaves: int = 4,
    reg_lambda: float = 30.0,
    frames_per_round: int = 4,
    base_mode: str = "prior",
):
    feat_names = list(feat_names or _CORE.CORE_MODEL_FEATURES)
    by_round = defaultdict(list)
    for s in train_samples:
        by_round[s["round_id"]].append(s)
    round_lists = list(by_round.values())
    n_rounds = len(round_lists)
    if n_rounds == 0:
        return [], "empty"

    try:
        import lightgbm as lgb
        use_lgb = True
    except ImportError:
        use_lgb = False

    models = []
    n_feats = len(feat_names)
    min_rounds_leaf = max(3, min(50, n_rounds // 12))
    feat_map = {fn: i for i, fn in enumerate(feat_names)}

    for m_idx in range(n_models):
        rng = np.random.default_rng(42 + m_idx * 101)
        # Round-level bootstrap so ensemble members capture genuine epistemic variance
        if n_rounds >= 10:
            boot_idx = rng.integers(0, n_rounds, size=n_rounds)
            sampled_rounds = [round_lists[int(i)] for i in boot_idx]
        else:
            sampled_rounds = round_lists
        sub_samples = []
        sub_weights = []
        for rows in sampled_rounds:
            if frames_per_round > 0 and len(rows) > frames_per_round:
                chosen = rng.choice(len(rows), size=frames_per_round, replace=False)
                picked = [rows[int(i)] for i in sorted(chosen)]
            else:
                picked = rows
            w_round = 1.0 / max(1, len(picked))
            sub_samples.extend(picked)
            sub_weights.extend([w_round] * len(picked))

        X_rows = []
        p_prior_list = []
        for s in sub_samples:
            f_adj, p_pr = _feats_with_df(s, prior_df)
            X_rows.append([float(f_adj[fn]) for fn in feat_names])
            p_prior_list.append(p_pr)
        X = np.array(X_rows, dtype=float)
        y = np.array([s["y"] for s in sub_samples], dtype=float)
        if base_mode == "mid":
            p_base = np.clip(np.array([float(s["p_mid"]) for s in sub_samples], dtype=float), 0.002, 0.998)
        else:
            p_base = np.clip(np.asarray(p_prior_list, dtype=float), 0.002, 0.998)
        init_score = np.log(p_base / (1.0 - p_base))
        weights = np.asarray(sub_weights, dtype=float)

        if use_lgb:
            min_data_leaf = max(4, min(len(sub_samples) // 4, min_rounds_leaf * max(1, frames_per_round)))
            min_hess_leaf = max(0.25, 0.08 * min_rounds_leaf)
            ds = lgb.Dataset(X, label=y, weight=weights, init_score=init_score, feature_name=feat_names, free_raw_data=False)
            booster = lgb.train(
                {
                    "objective": "binary",
                    "metric": "binary_logloss",
                    "learning_rate": 0.05,
                    "max_depth": int(max_depth),
                    "num_leaves": int(num_leaves),
                    "min_data_in_leaf": int(min_data_leaf),
                    "min_sum_hessian_in_leaf": float(min_hess_leaf),
                    "feature_fraction": 0.8,
                    "bagging_fraction": 0.85,
                    "bagging_freq": 1,
                    "lambda_l2": float(reg_lambda),
                    "seed": 42 + m_idx,
                    "verbose": -1,
                },
                ds,
                num_boost_round=35,
            )
            dump = booster.dump_model()
            m_trees = []
            for info in dump["tree_info"]:
                nodes = []
                _convert_lgb_tree(info["tree_structure"], feat_map, nodes)
                m_trees.append({
                    "f": [n["f"] for n in nodes], "t": [n["t"] for n in nodes],
                    "l": [n["l"] for n in nodes], "r": [n["r"] for n in nodes], "v": [n["v"] for n in nodes],
                })
            models.append(m_trees)
        else:
            margin = init_score.copy()
            lr = 0.05
            m_trees = []
            for _ in range(32):
                prob = 1.0 / (1.0 + np.exp(-np.clip(margin, -30.0, 30.0)))
                g = prob - y
                h = np.maximum(prob * (1.0 - prob), 1e-4)
                bag_mask = rng.random(len(X)) < 0.85
                feat_sub = sorted(rng.choice(n_feats, size=max(4, int(round(0.8 * n_feats))), replace=False).tolist())
                tr = _fit_newton_tree(
                    X[bag_mask], g[bag_mask], h[bag_mask], weights[bag_mask],
                    feat_sub, max_depth=int(max_depth), min_child_weight=float(min_rounds_leaf),
                    reg_lambda=float(reg_lambda), min_gain=1e-3,
                )
                tr["v"] = [round(v * lr, 6) for v in tr["v"]]
                margin += _eval_tree_batch(tr, X)
                m_trees.append(tr)
            models.append(m_trees)
    return models, ("lightgbm" if use_lgb else "numpy_newton_gbdt")


def _fit_platt_calibrator(
    cal_samples: list[dict],
    models: list,
    prior_df: float,
    feat_names: list[str],
    use_tau_term: bool = True,
    reg_l2: float = 0.5,
    base_mode: str = "prior",
) -> dict:
    """Global parametric Platt scaling with optional smooth tau/300 slope interaction."""
    if not cal_samples or not models:
        return {"type": "platt_tau", "a": 0.0, "b": 1.0, "c": 0.0}

    ens = _CORE.ResidualEnsembleModel({
        "base_mode": base_mode,
        "prior_df": prior_df,
        "feature_names": list(feat_names),
        "models": models,
        "calibrator": None,
        "calibrators": {},
    })
    raw_logits = []
    t_norms = []
    ys = []
    for s in cal_samples:
        f_adj, p_prior = _feats_with_df(s, prior_df)
        p_raw = ens.predict(f_adj, p_prior, s["tau"], kappa=0.0, p_mid=s["p_mid"])["p_mean"]
        raw_logits.append(_CORE.logit(p_raw))
        t_norms.append(_CORE.clamp(float(s["tau"]) / 300.0, 0.0, 1.0))
        ys.append(float(s["y"]))

    l_arr = np.asarray(raw_logits, dtype=float)
    t_arr = np.asarray(t_norms, dtype=float)
    y_arr = np.asarray(ys, dtype=float)
    w = _round_equal_weights(cal_samples)
    n_cal_rounds = float(np.sum(w))
    if n_cal_rounds < 6.0 or len(np.unique(y_arr)) < 2:
        return {"type": "platt_tau", "a": 0.0, "b": 1.0, "c": 0.0}

    w_norm = w / n_cal_rounds
    pen_scale = float(reg_l2) / max(1.0, n_cal_rounds)

    if use_tau_term:
        def obj_tau(theta):
            a, s0, s1 = theta
            z = a + (s0 + (s1 - s0) * t_arr) * l_arr
            nll = float(np.sum(w_norm * (np.logaddexp(0.0, z) - y_arr * z)))
            pen = pen_scale * (a * a + (s0 - 1.0) ** 2 + (s1 - 1.0) ** 2 + 2.0 * (s1 - s0) ** 2)
            return nll + pen

        res = optimize.minimize(
            obj_tau,
            x0=np.array([0.0, 1.0, 1.0], dtype=float),
            bounds=[(-2.0, 2.0), (0.15, 3.0), (0.15, 3.0)],
            method="L-BFGS-B",
        )
        a, s0, s1 = [float(v) for v in (res.x if res.success else (0.0, 1.0, 1.0))]
        return {"type": "platt_tau", "a": round(a, 6), "b": round(s0, 6), "c": round(s1 - s0, 6)}

    def obj_2p(theta):
        a, b = theta
        z = a + b * l_arr
        nll = float(np.sum(w_norm * (np.logaddexp(0.0, z) - y_arr * z)))
        pen = pen_scale * (a * a + (b - 1.0) ** 2)
        return nll + pen

    res = optimize.minimize(
        obj_2p,
        x0=np.array([0.0, 1.0], dtype=float),
        bounds=[(-2.0, 2.0), (0.15, 3.0)],
        method="L-BFGS-B",
    )
    a, b = [float(v) for v in (res.x if res.success else (0.0, 1.0))]
    return {"type": "platt_tau", "a": round(a, 6), "b": round(b, 6), "c": 0.0}


def _eval_prob_metrics(probs: np.ndarray, ys: np.ndarray, mids: np.ndarray, weights: np.ndarray | None = None):
    probs = np.clip(probs, 1e-5, 1.0 - 1e-5)
    mids = np.clip(mids, 1e-5, 1.0 - 1e-5)
    w = np.ones(len(probs), dtype=float) if weights is None else np.asarray(weights, dtype=float)
    wn = w / max(1e-12, float(np.sum(w)))

    logloss = float(-np.sum(wn * (ys * np.log(probs) + (1.0 - ys) * np.log(1.0 - probs))))
    mid_logloss = float(-np.sum(wn * (ys * np.log(mids) + (1.0 - ys) * np.log(1.0 - mids))))
    bs_model = float(np.sum(wn * ((probs - ys) ** 2)))
    bs_mid = float(np.sum(wn * ((mids - ys) ** 2)))
    bss = 1.0 - bs_model / max(1e-9, bs_mid)

    bins = np.linspace(0.0, 1.0, 11)
    ece = 0.0
    for i in range(10):
        mask = (probs >= bins[i]) & (probs <= bins[i + 1] if i == 9 else probs < bins[i + 1])
        mw = float(np.sum(wn[mask]))
        if mw > 0.0:
            p_bar = float(np.sum(wn[mask] * probs[mask]) / mw)
            y_bar = float(np.sum(wn[mask] * ys[mask]) / mw)
            ece += mw * abs(p_bar - y_bar)
    return logloss, mid_logloss, bss, ece


def _aggregate_round_probs(oos_samples: list[dict], cal_probs: np.ndarray) -> list[dict]:
    """Aggregate per-round probability scores so bootstrap resamples independent rounds."""
    by_r = defaultdict(list)
    for s, p in zip(oos_samples, cal_probs):
        by_r[s["round_id"]].append((s, float(p)))
    out = []
    for rid, items in by_r.items():
        ys = np.array([it[0]["y"] for it in items], dtype=float)
        pc = np.clip(np.array([it[1] for it in items], dtype=float), 1e-5, 1.0 - 1e-5)
        pm = np.clip(np.array([it[0]["p_mid"] for it in items], dtype=float), 1e-5, 1.0 - 1e-5)
        out.append({
            "round_id": rid,
            "ll_cal": float(-np.mean(ys * np.log(pc) + (1.0 - ys) * np.log(1.0 - pc))),
            "ll_mid": float(-np.mean(ys * np.log(pm) + (1.0 - ys) * np.log(1.0 - pm))),
            "bs_cal": float(np.mean((pc - ys) ** 2)),
            "bs_mid": float(np.mean((pm - ys) ** 2)),
        })
    return out


def _fit_bellman_dynamics(cal_samples: list[dict], model: _CORE.ResidualEnsembleModel, exit_ucb_kappa: float = 0.50):
    """Fit Bellman eps = bid - p_ucb symmetrically across BOTH up and down sides."""
    by_r = defaultdict(list)
    all_eps = []
    for s in cal_samples:
        f_adj, p_prior = _feats_with_df(s, model.prior_df)
        pred = model.predict(f_adj, p_prior, s["tau"], kappa=exit_ucb_kappa, p_mid=s["p_mid"])
        eps_up = float(s["up_bid"]) - pred["p_ucb_up"]
        eps_dn = float(s["down_bid"]) - pred["p_ucb_down"]
        all_eps.append(eps_up)
        all_eps.append(eps_dn)
        by_r[s["round_id"]].append((s["ts_ms"], _CORE.logit(pred["p_mean"]), 0.5 * (eps_up + eps_dn)))

    mu_eps = _CORE.clamp(float(np.mean(all_eps)), -0.06, -0.002) if len(all_eps) >= 20 else -0.012
    eps_x, eps_y, dx_steps = [], [], []
    for rows in by_r.values():
        rows.sort(key=lambda r: r[0])
        for (t0, x0, e0), (t1, x1, e1) in zip(rows, rows[1:]):
            dt = (t1 - t0) / 1000.0
            if 1.0 <= dt <= 10.0:
                eps_x.append(e0)
                eps_y.append(e1)
                dx_steps.append((x1 - x0) / math.sqrt(dt))

    phi = 0.65
    sigma_eps = 0.035
    if len(eps_x) >= 20:
        ex, ey = np.asarray(eps_x) - mu_eps, np.asarray(eps_y) - mu_eps
        denom = float(np.sum(ex * ex))
        if denom > 1e-9:
            phi = _CORE.clamp(float(np.sum(ex * ey)) / denom, 0.20, 0.92)
        res = ey - phi * ex
        sigma_eps = _CORE.clamp(float(np.std(res)) / math.sqrt(max(1e-6, 1.0 - phi * phi)), 0.012, 0.09)

    sigma_x_base = 0.14
    if len(dx_steps) >= 20:
        sigma_x_base = _CORE.clamp(float(np.std(dx_steps)), 0.06, 0.35)
    return phi, sigma_eps, sigma_x_base, mu_eps


def _eval_oos_round_pnl(
    oos_samples: list[dict],
    model: _CORE.ResidualEnsembleModel,
    tables: dict,
    risk_averse: bool,
    exit_ucb_kappa: float = 0.50,
    min_hold_seconds: float = 15.0,
    bellman_min_adv: float = 0.012,
    latency_ms: int = 1000,
    kelly_bankroll: float = 25.0,
    max_spread: float = 0.02,
    maker_mode: bool = False,
) -> list[dict]:
    """Simulate per-round OOS PnL with realistic latency, FOK depth/spread checks, and live bankroll."""
    by_r = defaultdict(list)
    for s in oos_samples:
        by_r[s["round_id"]].append(s)

    records = []
    for rid, rows in by_r.items():
        rows.sort(key=lambda r: r["ts_ms"])
        pos = None
        pnl_hold = 0.0
        pnl_exit = 0.0
        d_exit = 0.0
        early_exited = False
        entry_p_cal = None
        entry_p_mid = None
        entry_y_side = None
        for s in rows:
            f_adj, p_prior = _feats_with_df(s, model.prior_df)
            pred = model.predict(f_adj, p_prior, s["tau"], kappa=0.50, p_mid=s["p_mid"])
            fv = FeeView(s["fee_bps"])
            if pos is None:
                if s["tau"] < 35.0:
                    continue
                if float(s["up_ask"]) - float(s["up_bid"]) > max_spread + 1e-9:
                    continue
                best = None
                if maker_mode:
                    for side, p_side, bid, ask in (
                        ("up", pred["p_lcb_up"], s["up_bid"], s["up_ask"]),
                        ("down", pred["p_lcb_down"], s["down_bid"], s["down_ask"]),
                    ):
                        # Conservative Post-Only bid strictly below ask, targeting non-longshot zone
                        lp = round(min(float(bid), math.floor((float(p_side) - 0.025) * 100.0) / 100.0), 4)
                        if lp >= float(ask) - 1e-9 or not (0.40 <= lp <= 0.85):
                            continue
                        ev = float(p_side) - lp  # 0% Maker fee
                        if ev >= 0.025 and (best is None or ev > best[0]):
                            best = (ev, side, lp, lp, float(p_side))
                else:
                    for side, p_side, ask, bid, asz in (
                        ("up", pred["p_lcb_up"], s["up_ask"], s["up_bid"], s.get("up_ask_size", 0.0)),
                        ("down", pred["p_lcb_down"], s["down_ask"], s["down_bid"], s.get("down_ask_size", 0.0)),
                    ):
                        if float(ask) - float(bid) > max_spread + 1e-9:
                            continue
                        if not (0.15 <= float(ask) <= 0.85):
                            continue
                        c_in = fv.break_even_probability(min(0.99, float(ask) + 0.01))
                        if c_in is None or c_in >= 1.0:
                            continue
                        ev = float(p_side) - float(c_in)
                        if ev >= 0.040 and (best is None or ev > best[0]):
                            best = (ev, side, float(ask), float(c_in), float(p_side))
                if best is not None:
                    ev, side, sig_px, c_in, p_used = best
                    kelly_f = ev / max(1e-6, 1.0 - c_in)
                    stake = round(_CORE.clamp(0.25 * kelly_f * float(kelly_bankroll), 1.0, 5.0), 2)
                    if maker_mode:
                        # Check Post-Only validity at +1s arrival & conservative crossing fill within 15s
                        eq = (s.get("exec_quotes") or {}).get(1000) or (s["up_ask"], s.get("up_ask_size", 1e6), s["up_bid"], s["down_ask"], s.get("down_ask_size", 1e6), s["down_bid"])
                        arr_ask = eq[0] if side == "up" else eq[3]
                        if sig_px >= arr_ask - 1e-9:
                            continue
                        m_asks = s.get("maker_min_ask_15s")
                        if not m_asks:
                            continue
                        fut_min_ask = m_asks[0] if side == "up" else m_asks[1]
                        if fut_min_ask > sig_px + 1e-9:
                            continue  # Unfilled within 15s TTL
                        shares = stake / sig_px  # 0% Maker fee
                    else:
                        eq_map = s.get("exec_quotes") or {}
                        eq = eq_map.get(int(latency_ms))
                        if eq is None:
                            if int(latency_ms) == 0:
                                eq = (s["up_ask"], max(100.0, s.get("up_ask_size", 100.0)), s["up_bid"], s["down_ask"], max(100.0, s.get("down_ask_size", 100.0)), s["down_bid"])
                            else:
                                continue
                        ex_ask, ex_sz = (eq[0], eq[1]) if side == "up" else (eq[3], eq[4])
                        if ex_ask <= 0.0 or ex_ask >= 0.99:
                            continue
                        # Enforce real FOK fill against delayed L1 depth
                        shares = buy_fok([(ex_ask, ex_sz)], stake, s["fee_bps"])
                        if shares is None:
                            continue
                    y_side = float(s["y"] if side == "up" else (1 - s["y"]))
                    pnl_hold = shares * y_side - stake
                    pnl_exit = pnl_hold
                    entry_p_cal = float(pred["p_mean"] if side == "up" else (1.0 - pred["p_mean"]))
                    entry_p_mid = float(s["p_mid"] if side == "up" else (1.0 - s["p_mid"]))
                    entry_y_side = y_side
                    pos = {"side": side, "shares": shares, "stake": stake, "y": y_side, "entry_ts_ms": s["ts_ms"]}
                    if maker_mode:
                        break
            else:
                if (s["ts_ms"] - pos["entry_ts_ms"]) / 1000.0 < min_hold_seconds:
                    continue
                pred_c = model.predict(f_adj, p_prior, s["tau"], kappa=exit_ucb_kappa, p_mid=s["p_mid"])
                p_side = pred_c["p_ucb_up"] if pos["side"] == "up" else pred_c["p_ucb_down"]
                p_side = _CORE.clamp(p_side, 0.002, 0.998)
                bid = s["up_bid"] if pos["side"] == "up" else s["down_bid"]
                eps = _CORE.clamp(bid - p_side, -0.25, 0.25)
                fee_amt = (s["fee_bps"] / 10000.0) * min(bid, 1.0 - bid)
                b_net = _CORE.clamp(bid - fee_amt - float(tables["slip_exit"][0]), 0.0, 1.0)
                gamma_eff = _CORE.clamp(0.35 * _CORE.clamp(pos["stake"] / 15.0, 0.05, 1.50), 0.0, float(tables["gammas"][-1])) if risk_averse else 0.0
                v_cont = _CORE._interp_v_cont(tables, gamma_eff, s["tau"], _CORE.logit(p_side), eps)
                q_fail = float(tables["q_fail"][0])
                r_exit = (1.0 - q_fail) * float(_CORE._cara_u(b_net, gamma_eff)) + q_fail * v_cont
                if r_exit > v_cont + bellman_min_adv:
                    eq_map = s.get("exec_quotes") or {}
                    eq = eq_map.get(int(latency_ms))
                    ex_bid = (eq[2] if pos["side"] == "up" else eq[5]) if eq is not None else bid
                    ex_proc = sell_fok([(ex_bid, pos["shares"] * 2.0)], pos["shares"], s["fee_bps"])
                    if ex_proc is None:
                        continue
                    early_exited = True
                    pnl_exit = ex_proc - pos["stake"]
                    d_exit = pnl_exit - pnl_hold
                    break
        records.append({
            "round_id": rid,
            "entered": pos is not None,
            "early_exited": early_exited,
            "pnl_hold": float(pnl_hold),
            "pnl_exit": float(pnl_exit),
            "delta_pnl_exit": float(d_exit),
            "entry_p_cal": entry_p_cal,
            "entry_p_mid": entry_p_mid,
            "entry_y_side": entry_y_side,
        })
    return records


def _round_block_bootstrap(
    round_probs: list[dict],
    round_m1: list[dict],
    round_m2: list[dict],
    n_boot: int = 1000,
    block_rounds: int = 1,
    seed: int = 42,
) -> dict:
    """Round-clustered Block Bootstrap 95% CIs across pooled OOS rounds."""
    k = len(round_probs)
    if k == 0:
        return {}
    ll_cal = np.array([r["ll_cal"] for r in round_probs], dtype=float)
    ll_mid = np.array([r["ll_mid"] for r in round_probs], dtype=float)
    bs_cal = np.array([r["bs_cal"] for r in round_probs], dtype=float)
    bs_mid = np.array([r["bs_mid"] for r in round_probs], dtype=float)

    m1_by = {r["round_id"]: r for r in round_m1}
    m2_by = {r["round_id"]: r for r in round_m2}
    rids = [r["round_id"] for r in round_probs]
    b1_pnl = np.array([m1_by[rid]["pnl_hold"] for rid in rids], dtype=float)
    m1_pnl = np.array([m1_by[rid]["pnl_exit"] for rid in rids], dtype=float)
    m1_dpnl = np.array([m1_by[rid]["delta_pnl_exit"] for rid in rids], dtype=float)
    m2_pnl = np.array([m2_by[rid]["pnl_exit"] for rid in rids], dtype=float)
    m2_dpnl = np.array([m2_by[rid]["delta_pnl_exit"] for rid in rids], dtype=float)

    blk = max(1, min(k, int(block_rounds)))
    n_blocks = int(math.ceil(k / blk))
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, k, size=(max(100, int(n_boot)), n_blocks))
    offsets = np.arange(blk)[None, None, :]
    idx = ((starts[:, :, None] + offsets) % k).reshape(starts.shape[0], -1)[:, :k]

    b_ll_cal = np.mean(ll_cal[idx], axis=1)
    b_ll_mid = np.mean(ll_mid[idx], axis=1)
    b_ll_diff = b_ll_cal - b_ll_mid
    b_bss = 1.0 - np.mean(bs_cal[idx], axis=1) / np.maximum(1e-9, np.mean(bs_mid[idx], axis=1))
    b_b1 = np.sum(b1_pnl[idx], axis=1)
    b_m1 = np.sum(m1_pnl[idx], axis=1)
    b_m1d = np.sum(m1_dpnl[idx], axis=1)
    b_m2 = np.sum(m2_pnl[idx], axis=1)
    b_m2d = np.sum(m2_dpnl[idx], axis=1)

    def _ci(pt, arr):
        lo, hi = np.percentile(arr, [2.5, 97.5])
        return {"point": float(pt), "ci95": [round(float(lo), 4), round(float(hi), 4)]}

    return {
        "n_rounds": k,
        "block_rounds": blk,
        "n_boot": int(starts.shape[0]),
        "ll_cal": _ci(np.mean(ll_cal), b_ll_cal),
        "ll_mid": _ci(np.mean(ll_mid), b_ll_mid),
        "ll_diff": _ci(np.mean(ll_cal) - np.mean(ll_mid), b_ll_diff),
        "bss_vs_mid": _ci(1.0 - np.mean(bs_cal) / max(1e-9, np.mean(bs_mid)), b_bss),
        "b1_hold_pnl": _ci(np.sum(b1_pnl), b_b1),
        "m1_pnl": _ci(np.sum(m1_pnl), b_m1),
        "m1_dpnl_exit": _ci(np.sum(m1_dpnl), b_m1d),
        "m2_pnl": _ci(np.sum(m2_pnl), b_m2),
        "m2_dpnl_exit": _ci(np.sum(m2_dpnl), b_m2d),
    }


def main():
    parser = argparse.ArgumentParser(description="Rolling Purged Walk-Forward Trainer for LGBM1~LGBM4 (Scheme-B GBDT + Platt-Tau + Bellman)")
    parser.add_argument("--arena-dir", type=str, default="", help="Path to live_arena_runner output directory")
    parser.add_argument("--db", type=str, default="", help="Path to SQLite historical database")
    parser.add_argument("--out-dir", type=str, default=str(STRATEGY_DIR / "_x9_x12_artifacts"))
    parser.add_argument("--step-seconds", type=int, default=4, help="Downsampling interval per round (3~5s)")
    parser.add_argument("--train-days", type=int, default=6, help="Rolling train window in days")
    parser.add_argument("--cal-days", type=int, default=2, help="Rolling calibration window in days")
    parser.add_argument("--test-days", type=int, default=1, help="Rolling OOS test step in days")
    parser.add_argument("--purge-rounds", type=int, default=3, help="Rounds purged at each split boundary (>=3 covers 600s vol window)")
    parser.add_argument("--latency-ms", type=int, default=1000, help="Realistic OOS Taker execution latency in ms (0/1000/2000)")
    parser.add_argument("--kelly-bankroll", type=float, default=25.0, help="Kelly bankroll matching live strategy config (25.0)")
    parser.add_argument("--force-deploy", action="store_true", help="Overwrite production artifacts even if OOS probability gate fails")
    parser.add_argument("--max-depth", type=int, default=2, help="Scheme-B max tree depth")
    parser.add_argument("--num-leaves", type=int, default=4, help="Scheme-B max leaves per tree")
    parser.add_argument("--reg-lambda", type=float, default=30.0, help="L2 leaf regularization (20~50 recommended)")
    parser.add_argument("--frames-per-round", type=int, default=4, help="Random frames sampled per round for each bagged model")
    parser.add_argument("--no-tau-cal", action="store_true", help="Disable tau/300 interaction and use pure 2-param Platt scaling")
    parser.add_argument("--base-mode", choices=["mid", "prior"], default="prior", help="Base log-odds anchor (prior or mid)")
    parser.add_argument("--exit-ucb-kappa", type=float, default=0.50, help="UCB multiplier on exit-side probability")
    parser.add_argument("--min-hold-seconds", type=float, default=15.0, help="Cooldown seconds before Bellman early exit is allowed")
    parser.add_argument("--bellman-min-adv", type=float, default=0.012, help="Minimum utility advantage threshold to trigger early exit")
    parser.add_argument("--bootstrap", type=int, default=1000, help="Round-clustered Block Bootstrap iterations")
    parser.add_argument("--block-rounds", type=int, default=1, help="Block size in rounds for Block Bootstrap")
    parser.add_argument("--force-bellman-eval", action="store_true", help="Print Bellman OOS PnL comparison even when probability gate fails")
    parser.add_argument("--extended-models", action="store_true", help="Train and evaluate LGBM_5 (Blend), LGBM_6 (CatBoost), LGBM_7 (XGBoost)")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    feat_names = list(_CORE.CORE_MODEL_FEATURES)

    if args.db:
        samples = _load_sqlite_dataset(Path(args.db), step_seconds=args.step_seconds)
        src_desc = f"SQLite({args.db})"
    elif args.arena_dir:
        samples = _load_arena_dataset(Path(args.arena_dir), step_seconds=args.step_seconds)
        src_desc = f"Arena({args.arena_dir})"
    else:
        raise SystemExit("请提供 --arena-dir 或 --db")

    folds = _build_rolling_folds(
        samples,
        train_days=args.train_days,
        cal_days=args.cal_days,
        test_days=args.test_days,
        purge_rounds=args.purge_rounds,
    )
    print(f"[DATA] source={src_desc} total_rows={len(samples)} | features={len(feat_names)} | rolling_folds={len(folds)} (purge>={max(1, args.purge_rounds)} round)")

    pooled_oos_samples = []
    pooled_prior_p = []
    pooled_raw_p = []
    pooled_cal_p = []
    pooled_m1_pnl = []
    pooled_m2_pnl = []
    pooled_lat0_pnl = []
    pooled_lat2_pnl = []
    pooled_maker_pnl = []
    trainer_kind = "unknown"

    for f in folds:
        tr, cal, oos = f["tr"], f["cal"], f["oos"]
        f_df = _fit_student_t_df(tr)
        f_models, trainer_kind = _train_ensemble(
            tr,
            prior_df=f_df,
            feat_names=feat_names,
            n_models=5,
            max_depth=args.max_depth,
            num_leaves=args.num_leaves,
            reg_lambda=args.reg_lambda,
            frames_per_round=args.frames_per_round,
            base_mode=args.base_mode,
        )
        f_cal = _fit_platt_calibrator(cal, f_models, f_df, feat_names, use_tau_term=not args.no_tau_cal, base_mode=args.base_mode)
        raw_ens = _CORE.ResidualEnsembleModel({"base_mode": args.base_mode, "prior_df": f_df, "feature_names": feat_names, "models": f_models, "calibrator": None})
        cal_ens = _CORE.ResidualEnsembleModel({"base_mode": args.base_mode, "prior_df": f_df, "feature_names": feat_names, "models": f_models, "calibrator": f_cal})

        w_oos = _round_equal_weights(oos)
        ys_f = np.array([s["y"] for s in oos], dtype=float)
        mids_f = np.array([s["p_mid"] for s in oos], dtype=float)
        adj_oos = [_feats_with_df(s, f_df) for s in oos]
        prior_f = np.array([pp for _, pp in adj_oos], dtype=float)
        raw_f = np.array([raw_ens.predict(fa, pp, s["tau"], 0.0, p_mid=s["p_mid"])["p_mean"] for s, (fa, pp) in zip(oos, adj_oos)], dtype=float)
        cal_f = np.array([cal_ens.predict(fa, pp, s["tau"], 0.0, p_mid=s["p_mid"])["p_mean"] for s, (fa, pp) in zip(oos, adj_oos)], dtype=float)

        ll_c, ll_m, bss_c, ece_c = _eval_prob_metrics(cal_f, ys_f, mids_f, weights=w_oos)
        print(
            f"  [FOLD {f['fold']}] {f['label']} | rounds(tr={f['n_tr_rounds']},cal={f['n_cal_rounds']},oos={f['n_oos_rounds']})"
            f" | df={f_df:.2f} | platt=(a={f_cal['a']:+.3f},b={f_cal['b']:.3f},c={f_cal['c']:+.3f})"
            f" | OOS LogLoss={ll_c:.4f}(mid={ll_m:.4f}) BSS={bss_c:+.4f} ECE={ece_c:.4f}"
        )

        phi, sigma_eps, sigma_x_base, mu_eps = _fit_bellman_dynamics(cal, cal_ens, exit_ucb_kappa=args.exit_ucb_kappa)
        f_tables = _CORE.solve_bellman_tables(phi=phi, sigma_eps=sigma_eps, sigma_x_base=sigma_x_base, mu_eps=mu_eps)
        pooled_m1_pnl.extend(_eval_oos_round_pnl(oos, cal_ens, f_tables, risk_averse=False, exit_ucb_kappa=args.exit_ucb_kappa, min_hold_seconds=args.min_hold_seconds, bellman_min_adv=args.bellman_min_adv, latency_ms=args.latency_ms, kelly_bankroll=args.kelly_bankroll))
        pooled_m2_pnl.extend(_eval_oos_round_pnl(oos, cal_ens, f_tables, risk_averse=True, exit_ucb_kappa=args.exit_ucb_kappa, min_hold_seconds=args.min_hold_seconds, bellman_min_adv=args.bellman_min_adv, latency_ms=args.latency_ms, kelly_bankroll=args.kelly_bankroll))
        pooled_lat0_pnl.extend(_eval_oos_round_pnl(oos, cal_ens, f_tables, risk_averse=False, latency_ms=0, kelly_bankroll=args.kelly_bankroll))
        pooled_lat2_pnl.extend(_eval_oos_round_pnl(oos, cal_ens, f_tables, risk_averse=False, latency_ms=2000, kelly_bankroll=args.kelly_bankroll))
        pooled_maker_pnl.extend(_eval_oos_round_pnl(oos, cal_ens, f_tables, risk_averse=False, latency_ms=1000, kelly_bankroll=args.kelly_bankroll, maker_mode=True))

        pooled_oos_samples.extend(oos)
        pooled_prior_p.extend(prior_f.tolist())
        pooled_raw_p.extend(raw_f.tolist())
        pooled_cal_p.extend(cal_f.tolist())

    # Pooled OOS probability summary (round-equal weighted)
    w_pool = _round_equal_weights(pooled_oos_samples)
    ys_pool = np.array([s["y"] for s in pooled_oos_samples], dtype=float)
    mids_pool = np.array([s["p_mid"] for s in pooled_oos_samples], dtype=float)
    ll_prior, ll_mid, bss_prior, ece_prior = _eval_prob_metrics(np.asarray(pooled_prior_p), ys_pool, mids_pool, weights=w_pool)
    ll_raw, _, bss_raw, ece_raw = _eval_prob_metrics(np.asarray(pooled_raw_p), ys_pool, mids_pool, weights=w_pool)
    ll_cal, _, bss_cal, ece_cal = _eval_prob_metrics(np.asarray(pooled_cal_p), ys_pool, mids_pool, weights=w_pool)

    round_probs = _aggregate_round_probs(pooled_oos_samples, np.asarray(pooled_cal_p))
    boot = _round_block_bootstrap(round_probs, pooled_m1_pnl, pooled_m2_pnl, n_boot=args.bootstrap, block_rounds=args.block_rounds)
    prob_gate_pass = bool(bss_cal > 0.0 and ll_cal < ll_mid)

    print(f"[POOLED OOS PROB] rounds={boot.get('n_rounds', 0)} | backend={trainer_kind} | Mid   : LogLoss={ll_mid:.4f}")
    print(f"[POOLED OOS PROB] Prior : LogLoss={ll_prior:.4f} | BSS_vs_mid={bss_prior:+.4f} | ECE={ece_prior:.4f}")
    print(f"[POOLED OOS PROB] Raw   : LogLoss={ll_raw:.4f} | BSS_vs_mid={bss_raw:+.4f} | ECE={ece_raw:.4f}")
    print(
        f"[POOLED OOS PROB] Cal   : LogLoss={ll_cal:.4f} (95%CI {boot['ll_cal']['ci95']}) | "
        f"LogLoss_diff={boot['ll_diff']['point']:+.4f} (95%CI {boot['ll_diff']['ci95']}) | "
        f"BSS_vs_mid={bss_cal:+.4f} (95%CI {boot['bss_vs_mid']['ci95']}) | ECE={ece_cal:.4f}"
    )

    traded_m1 = [r for r in pooled_m1_pnl if r["entered"] and r.get("entry_p_cal") is not None]
    cond_bss = None
    if traded_m1:
        t_pc = np.array([r["entry_p_cal"] for r in traded_m1], dtype=float)
        t_pm = np.array([r["entry_p_mid"] for r in traded_m1], dtype=float)
        t_y = np.array([r["entry_y_side"] for r in traded_m1], dtype=float)
        cond_ll, cond_mid_ll, cond_bss, _ = _eval_prob_metrics(t_pc, t_y, t_pm)
        print(f"[CONDITIONAL OOS PROB (Traded n={len(traded_m1)})] Cal LogLoss={cond_ll:.4f} (mid={cond_mid_ll:.4f}) | Cond_BSS_vs_mid={cond_bss:+.4f}")

    # Latency & Execution Mode Sensitivity Matrix (bankroll matched to live)
    def _sum_mode(recs):
        ent = [r for r in recs if r["entered"]]
        wins = sum(1 for r in ent if r["pnl_hold"] > 0)
        tot = sum(r["pnl_hold"] for r in ent)
        return len(ent), (wins / len(ent) if ent else 0.0), tot

    n0, wr0, p0 = _sum_mode(pooled_lat0_pnl)
    n1, wr1, p1 = _sum_mode(pooled_m1_pnl)
    n2, wr2, p2 = _sum_mode(pooled_lat2_pnl)
    nm, wrm, pm = _sum_mode(pooled_maker_pnl)
    print(f"[EXECUTION SENSITIVITY (kelly_bankroll={args.kelly_bankroll:.1f}U, real FOK depth)]")
    print(f"  Taker FOK  0ms  : entries={n0:4d} | WR={wr0:5.1%} | TotalPnL={p0:+8.2f} U")
    print(f"  Taker FOK {args.latency_ms}ms : entries={n1:4d} | WR={wr1:5.1%} | TotalPnL={p1:+8.2f} U (95%CI {boot['b1_hold_pnl']['ci95']})")
    print(f"  Taker FOK 2000ms: entries={n2:4d} | WR={wr2:5.1%} | TotalPnL={p2:+8.2f} U")
    print(f"  Maker Post-Only : entries={nm:4d} | WR={wrm:5.1%} | TotalPnL={pm:+8.2f} U (0% fee, strict cross within 15s)")

    if prob_gate_pass or args.force_bellman_eval:
        gate_tag = "GATE PASS" if prob_gate_pass else "FORCED DIAGNOSTIC (PROB GATE NOT MET)"
        b1_ent = sum(1 for r in pooled_m1_pnl if r["entered"])
        m1_ex = sum(1 for r in pooled_m1_pnl if r["early_exited"])
        m2_ex = sum(1 for r in pooled_m2_pnl if r["early_exited"])
        print(f"[BELLMAN OOS EVAL - {gate_tag}] (BlockBootstrap n={boot['n_boot']}, block={boot['block_rounds']} rounds)")
        print(f"  B1(Hold) : entries={b1_ent} | TotalPnL={boot['b1_hold_pnl']['point']:+.4f} USDT (95%CI {boot['b1_hold_pnl']['ci95']})")
        print(
            f"  M1(RN)   : entries={b1_ent}, early_exits={m1_ex} | TotalPnL={boot['m1_pnl']['point']:+.4f} (95%CI {boot['m1_pnl']['ci95']}) | "
            f"dPnL_exit={boot['m1_dpnl_exit']['point']:+.4f} (95%CI {boot['m1_dpnl_exit']['ci95']})"
        )
        print(
            f"  M2(CARA) : entries={b1_ent}, early_exits={m2_ex} | TotalPnL={boot['m2_pnl']['point']:+.4f} (95%CI {boot['m2_pnl']['ci95']}) | "
            f"dPnL_exit={boot['m2_dpnl_exit']['point']:+.4f} (95%CI {boot['m2_dpnl_exit']['ci95']})"
        )
    else:
        print(
            f"[GATE LOCKED] 概率端未稳步满足 BSS_vs_mid > 0 ({bss_cal:+.4f}) 且 LogLoss < Mid_LogLoss ({ll_cal:.4f} vs {ll_mid:.4f})，"
            "暂不放开 Bellman 早退比较（可用 --force-bellman-eval 强制查看诊断指标）。"
        )

    # Fit final deployment artifacts on latest rolling train+cal window
    tr_dep, cal_dep, n_tr_dep, n_cal_dep = _select_deploy_split(samples, train_days=args.train_days, cal_days=args.cal_days, purge_rounds=args.purge_rounds)
    t0 = time.perf_counter()
    prior_df = _fit_student_t_df(tr_dep)
    models, trainer_kind = _train_ensemble(
        tr_dep,
        prior_df=prior_df,
        feat_names=feat_names,
        n_models=5,
        max_depth=args.max_depth,
        num_leaves=args.num_leaves,
        reg_lambda=args.reg_lambda,
        frames_per_round=args.frames_per_round,
        base_mode=args.base_mode,
    )
    platt_cal = _fit_platt_calibrator(cal_dep, models, prior_df, feat_names, use_tau_term=not args.no_tau_cal, base_mode=args.base_mode)
    artifact = {
        "version": 3,
        "base_mode": args.base_mode,
        "trained_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "source": src_desc,
        "trainer_backend": trainer_kind,
        "prior_df": prior_df,
        "feature_names": feat_names,
        "models": models,
        "calibrator": platt_cal,
        "calibrators": {},
        "training_config": {
            "base_mode": args.base_mode,
            "max_depth": args.max_depth,
            "num_leaves": args.num_leaves,
            "reg_lambda": args.reg_lambda,
            "frames_per_round": args.frames_per_round,
            "use_tau_cal": not args.no_tau_cal,
            "exit_ucb_kappa": args.exit_ucb_kappa,
            "min_hold_seconds": args.min_hold_seconds,
            "bellman_min_adv": args.bellman_min_adv,
            "deploy_rounds": {"train": n_tr_dep, "cal": n_cal_dep},
        },
        "rolling_oos_summary": {
            "prob_gate_pass": prob_gate_pass,
            "ll_mid": round(ll_mid, 5),
            "ll_cal": round(ll_cal, 5),
            "bss_vs_mid": round(bss_cal, 5),
            "cond_bss_traded": round(float(cond_bss), 5) if cond_bss is not None else None,
            "ece_cal": round(ece_cal, 5),
            "latency_ms_eval": int(args.latency_ms),
            "kelly_bankroll_eval": float(args.kelly_bankroll),
            "sensitivity": {
                "taker_0ms": {"entries": n0, "win_rate": round(wr0, 4), "pnl": round(p0, 2)},
                "taker_1000ms": {"entries": n1, "win_rate": round(wr1, 4), "pnl": round(p1, 2)},
                "taker_2000ms": {"entries": n2, "win_rate": round(wr2, 4), "pnl": round(p2, 2)},
                "maker_post_only": {"entries": nm, "win_rate": round(wrm, 4), "pnl": round(pm, 2)},
            },
            "bootstrap": boot,
        },
    }
    deploy_ok = bool(prob_gate_pass or (cond_bss is not None and cond_bss > 0.0 and p1 > 0.0) or args.force_deploy)
    ens_name = "lgbm_ensemble.json" if deploy_ok else "lgbm_ensemble_candidate.json"
    bellman_name = "bellman_v_table.npz" if deploy_ok else "bellman_v_table_candidate.npz"
    ens_path = out_dir / ens_name
    ens_path.write_text(json.dumps(artifact, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    cal_ens = _CORE.ResidualEnsembleModel(artifact)
    phi, sigma_eps, sigma_x_base, mu_eps = _fit_bellman_dynamics(cal_dep, cal_ens, exit_ucb_kappa=args.exit_ucb_kappa)
    t1 = time.perf_counter()
    tables = _CORE.solve_bellman_tables(phi=phi, sigma_eps=sigma_eps, sigma_x_base=sigma_x_base, mu_eps=mu_eps)
    solve_sec = time.perf_counter() - t1
    bellman_path = out_dir / bellman_name
    np.savez_compressed(bellman_path, **tables)
    print(
        f"[DEPLOY {'LIVE' if deploy_ok else 'CANDIDATE_ONLY'}] base={args.base_mode} rounds(tr={n_tr_dep},cal={n_cal_dep}) | df={prior_df} | "
        f"platt=(a={platt_cal['a']:+.4f},b={platt_cal['b']:.4f},c={platt_cal['c']:+.4f}) | "
        f"train_time={t1 - t0:.2f}s | bellman(mu_eps={mu_eps:+.4f},phi={phi:.3f},sigma_eps={sigma_eps:.4f},sigma_x={sigma_x_base:.3f}) "
        f"solve_time={solve_sec:.2f}s | saved={ens_path.name},{bellman_path.name}"
    )
    if args.extended_models:
        _run_extended_suite(samples, folds, args, feat_names, out_dir, src_desc)


if __name__ == "__main__":
    main()
