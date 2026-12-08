# -*- coding: utf-8 -*-
"""Offline Purged Walk-Forward Trainer, Bucketed Calibrator & 3D Bellman Solver for X9~X12.

支持两种离线数据源：
1) --arena-dir arena_runs/3h_20261208  (live_arena_runner 录制的 JSONL 行情带 + rounds.jsonl)
2) --db "E:\\预测数据\\BTC五分钟_当前长期数据.sqlite"  (多日 SQLite 历史库，支持按天 Purged Walk-Forward)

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
try:
    from sklearn.isotonic import IsotonicRegression
except Exception:
    IsotonicRegression = None

REPO_DIR = Path(__file__).resolve().parent
STRATEGY_DIR = REPO_DIR / "有效策略"
TZ = timezone(timedelta(hours=8))

if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from execution_model import buy_fok, sell_fok  # noqa: E402
from strategy_runtime import BookSeriesView, FeeView, PriceSeriesView  # noqa: E402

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
    """Load causal samples from a local BTCReplay SQLite database (memory-safe per-round queries)."""
    db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rounds = [dict(r) for r in db.execute(
            "SELECT id,start,end,market_id,target,final,yes_name FROM rounds WHERE target IS NOT NULL AND final IS NOT NULL AND final!=target ORDER BY start"
        ).fetchall()]
        sample_cols = {r[1] for r in db.execute("PRAGMA table_info(samples)").fetchall()}
        spot_expr = "spot_price" if "spot_price" in sample_cols else "NULL AS spot_price"
        s_rows = db.execute(
            f"SELECT COALESCE(sample_ms, ts*1000) AS ms, round_id, reference_price, {spot_expr} FROM samples WHERE reference_price IS NOT NULL ORDER BY ms"
        ).fetchall()

        ref_times, ref_vals, spot_times, spot_vals = [], [], [], []
        for r in s_rows:
            ms = int(r["ms"])
            if not ref_times or ms > ref_times[-1]:
                ref_times.append(ms)
                ref_vals.append(float(r["reference_price"]))
            if r["spot_price"] is not None and (not spot_times or ms > spot_times[-1]):
                spot_times.append(ms)
                spot_vals.append(float(r["spot_price"]))

        import bisect
        samples = []
        for r_info in rounds:
            rid = r_info["id"]
            mkt = int(r_info["market_id"])
            yes_up = str(r_info.get("yes_name") or "Up").strip().lower() in ("up", "涨", "上涨")
            y_label = 1 if float(r_info["final"]) > float(r_info["target"]) else 0
            day_str = datetime.fromtimestamp(float(r_info["start"]), TZ).strftime("%Y-%m-%d")

            topic = f"predictOrderbook/{mkt}"
            start_ms = int(float(r_info["start"]) * 1000)
            end_ms = int(float(r_info["end"]) * 1000)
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
                pv = PriceSeriesView(ref_times, ref_vals, ts_ms)
                sv = PriceSeriesView(spot_times, spot_vals, ts_ms)
                if pv.current is None:
                    continue
                bv = BookSeriesView(book_records, ts_ms, times=mkt_bt, segment_start_ms=pv.segment_id)
                qf = book_records[bi][1]
                ctx = {
                    "reference": pv.current,
                    "target": float(r_info["target"]),
                    "remaining": float(r_info["end"]) - ts_ms / 1000.0,
                    "elapsed": float(sec) + 0.5,
                    "spot_price": sv.current,
                    "spot_basis": (sv.current - pv.current) if sv.current is not None else None,
                    "fee_rate_bps": 200.0,
                    "price": pv,
                    "spot": sv,
                    "book": bv,
                    **qf,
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
                    "up_bid": float(qf["up_bid"]),
                    "up_ask": float(qf["up_ask"]),
                    "down_bid": float(qf["down_bid"]),
                    "down_ask": float(qf["down_ask"]),
                    "fee_bps": 200.0,
                    "feats": feats,
                    "y": y_label,
                })
        return samples
    finally:
        db.close()


def _purged_split(samples: list[dict], purge_rounds: int = 1):
    """Purged Walk-Forward split: by days if >=3 days, else chronological round blocks with purged gaps."""
    round_order = []
    seen = set()
    for s in samples:
        if s["round_id"] not in seen:
            seen.add(s["round_id"])
            round_order.append((s["round_id"], s["day"]))

    days = sorted({d for _, d in round_order})
    n_rounds = len(round_order)
    if len(days) >= 3:
        n_tr_d = max(1, int(round(len(days) * 0.55)))
        n_cal_d = max(1, int(round(len(days) * 0.20)))
        tr_days = set(days[:n_tr_d])
        cal_days = set(days[n_tr_d:n_tr_d + n_cal_d])
        oos_days = set(days[n_tr_d + n_cal_d:])
        tr_r = {rid for rid, d in round_order if d in tr_days}
        cal_r = {rid for rid, d in round_order if d in cal_days}
        oos_r = {rid for rid, d in round_order if d in oos_days}
        # Purge 1 round at each day boundary
        rids = [rid for rid, _ in round_order]
        for i in range(1, len(rids)):
            if round_order[i][1] != round_order[i - 1][1]:
                cal_r.discard(rids[i])
                oos_r.discard(rids[i])
    else:
        i1 = max(2, int(n_rounds * 0.50))
        i2 = max(i1 + purge_rounds + 2, int(n_rounds * 0.72))
        rids = [rid for rid, _ in round_order]
        tr_r = set(rids[:i1])
        cal_r = set(rids[i1 + purge_rounds:i2])
        oos_r = set(rids[i2 + purge_rounds:])

    tr = [s for s in samples if s["round_id"] in tr_r]
    cal = [s for s in samples if s["round_id"] in cal_r]
    oos = [s for s in samples if s["round_id"] in oos_r]
    return tr, cal, oos


def _fit_student_t_df(train_samples: list[dict]) -> float:
    zs = np.array([s["z_spot"] for s in train_samples], dtype=float)
    ys = np.array([s["y"] for s in train_samples], dtype=float)

    def nll(df_val):
        probs = np.array([_CORE.student_t_cdf(z, df=df_val) for z in zs], dtype=float)
        probs = np.clip(probs, 1e-5, 1.0 - 1e-5)
        return float(-np.mean(ys * np.log(probs) + (1.0 - ys) * np.log(1.0 - probs)))

    res = optimize.minimize_scalar(nll, bounds=(2.6, 25.0), method="bounded")
    return round(float(res.x), 3) if res.success else 5.0


# ==============================================================================
# Pure-NumPy Newton Binary Log-Loss GBDT (or LightGBM when available)
# ==============================================================================

def _fit_newton_tree(X, g, h, weights, feat_indices, max_depth=4, min_child=80, reg_lambda=8.0, min_gain=0.1):
    nodes = []

    def build(idx_mask, depth):
        node_id = len(nodes)
        nodes.append({"f": -1, "t": 0.0, "l": -1, "r": -1, "v": 0.0})
        G = float(np.sum(weights[idx_mask] * g[idx_mask]))
        H = float(np.sum(weights[idx_mask] * h[idx_mask]))
        leaf_val = -G / (H + reg_lambda)
        if depth >= max_depth or int(np.sum(idx_mask)) < 2 * min_child:
            nodes[node_id]["v"] = float(np.clip(leaf_val, -0.8, 0.8))
            return node_id

        parent_score = (G * G) / (H + reg_lambda)
        best_gain = min_gain
        best_split = None
        sub_X = X[idx_mask]
        sub_wg = weights[idx_mask] * g[idx_mask]
        sub_wh = weights[idx_mask] * h[idx_mask]

        for fi in feat_indices:
            col = sub_X[:, fi]
            qs = np.unique(np.quantile(col, np.linspace(0.08, 0.92, 13)))
            for thr in qs:
                left_m = col <= thr
                n_l = int(np.sum(left_m))
                n_r = len(col) - n_l
                if n_l < min_child or n_r < min_child:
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
    for i in range(len(X)):
        idx = 0
        f, t, l, r, v = tree["f"], tree["t"], tree["l"], tree["r"], tree["v"]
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


def _train_ensemble(train_samples: list[dict], prior_df: float, n_models: int = 5):
    feat_names = list(_CORE.FEATURE_NAMES)
    X = np.array([[float(s["feats"][fn]) for fn in feat_names] for s in train_samples], dtype=float)
    y = np.array([s["y"] for s in train_samples], dtype=float)
    p_prior = np.clip(np.array([_CORE.student_t_cdf(s["z_spot"], df=prior_df) for s in train_samples]), 0.002, 0.998)
    init_score = np.log(p_prior / (1.0 - p_prior))
    weights = np.array([1.5 if 0.15 <= s["p_mid"] <= 0.85 else 0.7 for s in train_samples], dtype=float)

    try:
        import lightgbm as lgb
        use_lgb = True
    except ImportError:
        use_lgb = False

    models = []
    n_feats = len(feat_names)
    min_child = max(25, min(200, len(train_samples) // 18))

    for m_idx in range(n_models):
        rng = np.random.default_rng(42 + m_idx * 101)
        if use_lgb:
            ds = lgb.Dataset(X, label=y, weight=weights, init_score=init_score, feature_name=feat_names, free_raw_data=False)
            booster = lgb.train(
                {
                    "objective": "binary", "metric": "binary_logloss", "learning_rate": 0.05,
                    "max_depth": 4, "num_leaves": 14, "min_data_in_leaf": min_child,
                    "feature_fraction": 0.7, "bagging_fraction": 0.85, "bagging_freq": 1,
                    "lambda_l2": 8.0, "seed": 42 + m_idx, "verbose": -1,
                },
                ds, num_boost_round=35,
            )
            dump = booster.dump_model()
            feat_map = {fn: i for i, fn in enumerate(feat_names)}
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
            lr = 0.06
            m_trees = []
            for _ in range(32):
                prob = 1.0 / (1.0 + np.exp(-np.clip(margin, -30.0, 30.0)))
                g = prob - y
                h = np.maximum(prob * (1.0 - prob), 1e-4)
                bag_mask = rng.random(len(X)) < 0.85
                feat_sub = sorted(rng.choice(n_feats, size=max(5, int(0.7 * n_feats)), replace=False).tolist())
                tr = _fit_newton_tree(
                    X[bag_mask], g[bag_mask], h[bag_mask], weights[bag_mask],
                    feat_sub, max_depth=4, min_child=min_child, reg_lambda=10.0, min_gain=0.15,
                )
                tr["v"] = [round(v * lr, 6) for v in tr["v"]]
                margin += _eval_tree_batch(tr, X)
                m_trees.append(tr)
            models.append(m_trees)
    return models, ("lightgbm" if use_lgb else "numpy_newton_gbdt")


def _fit_isotonic_pav(px: list[float], py: list[float], grid_x: np.ndarray, y_min: float = 0.005, y_max: float = 0.995) -> np.ndarray:
    """Pure-NumPy Pool Adjacent Violators isotonic regression fallback."""
    order = np.argsort(np.asarray(px, dtype=float))
    x_sorted = np.asarray(px, dtype=float)[order]
    y_sorted = np.asarray(py, dtype=float)[order]
    # Collapse duplicate x entries so tied probabilities get a uniform block mean
    uniq_x, inv = np.unique(x_sorted, return_inverse=True)
    sum_y = np.bincount(inv, weights=y_sorted)
    cnt = np.bincount(inv).astype(float)
    blocks = []  # [sum_y, count, x_idx_lo, x_idx_hi]
    for i in range(len(uniq_x)):
        blocks.append([float(sum_y[i]), float(cnt[i]), i, i])
        while len(blocks) >= 2:
            m1 = blocks[-2][0] / blocks[-2][1]
            m2 = blocks[-1][0] / blocks[-1][1]
            if m1 >= m2:
                b2 = blocks.pop()
                blocks[-1][0] += b2[0]
                blocks[-1][1] += b2[1]
                blocks[-1][3] = b2[3]
            else:
                break
    y_iso = np.empty(len(uniq_x), dtype=float)
    for sy, c, i_lo, i_hi in blocks:
        val = min(y_max, max(y_min, sy / c))
        y_iso[i_lo:i_hi + 1] = val
    return np.interp(grid_x, uniq_x, y_iso)


def _fit_calibrators(cal_samples: list[dict], models: list, prior_df: float) -> dict:
    ens = _CORE.ResidualEnsembleModel({"prior_df": prior_df, "feature_names": _CORE.FEATURE_NAMES, "models": models, "calibrators": {}})
    buckets = {"early": ([], []), "mid": ([], []), "late": ([], []), "global": ([], [])}
    for s in cal_samples:
        p_prior = _CORE.student_t_cdf(s["z_spot"], df=prior_df)
        pred = ens.predict(s["feats"], p_prior, s["tau"], kappa=0.0)
        b = "early" if s["tau"] > 180.0 else "mid" if s["tau"] > 60.0 else "late"
        buckets[b][0].append(pred["p_mean"])
        buckets[b][1].append(s["y"])
        buckets["global"][0].append(pred["p_mean"])
        buckets["global"][1].append(s["y"])

    calibrators = {}
    for bname, (px, py) in buckets.items():
        if len(px) < 40 or len(set(py)) < 2:
            continue
        grid_x = np.linspace(0.01, 0.99, 33)
        if IsotonicRegression is not None:
            iso = IsotonicRegression(y_min=0.005, y_max=0.995, out_of_bounds="clip")
            iso.fit(px, py)
            grid_y = iso.predict(grid_x)
        else:
            grid_y = _fit_isotonic_pav(px, py, grid_x, y_min=0.005, y_max=0.995)
        calibrators[bname] = {
            "x": [round(float(v), 5) for v in grid_x],
            "y": [round(float(v), 5) for v in grid_y],
        }
    return calibrators


def _eval_prob_metrics(probs: np.ndarray, ys: np.ndarray, mids: np.ndarray):
    probs = np.clip(probs, 1e-5, 1.0 - 1e-5)
    mids = np.clip(mids, 1e-5, 1.0 - 1e-5)
    logloss = float(-np.mean(ys * np.log(probs) + (1.0 - ys) * np.log(1.0 - probs)))
    bs_model = float(np.mean((probs - ys) ** 2))
    bs_mid = float(np.mean((mids - ys) ** 2))
    bss = 1.0 - bs_model / max(1e-9, bs_mid)

    # 10-bin ECE
    bins = np.linspace(0.0, 1.0, 11)
    ece = 0.0
    for i in range(10):
        mask = (probs >= bins[i]) & (probs <= bins[i + 1] if i == 9 else probs < bins[i + 1])
        if np.any(mask):
            ece += (float(np.sum(mask)) / len(probs)) * abs(float(np.mean(probs[mask])) - float(np.mean(ys[mask])))
    return logloss, bss, ece


def _fit_bellman_dynamics(cal_samples: list[dict], model: _CORE.ResidualEnsembleModel):
    by_r = defaultdict(list)
    for s in cal_samples:
        p_prior = _CORE.student_t_cdf(s["z_spot"], df=model.prior_df)
        pred = model.predict(s["feats"], p_prior, s["tau"], kappa=0.0)
        eps = float(s["up_bid"]) - pred["p_mean"]
        by_r[s["round_id"]].append((s["ts_ms"], _CORE.logit(pred["p_mean"]), eps))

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
        ex, ey = np.asarray(eps_x), np.asarray(eps_y)
        denom = float(np.sum(ex * ex))
        if denom > 1e-9:
            phi = _CORE.clamp(float(np.sum(ex * ey)) / denom, 0.20, 0.92)
        res = ey - phi * ex
        sigma_eps = _CORE.clamp(float(np.std(res)) / math.sqrt(max(1e-6, 1.0 - phi * phi)), 0.012, 0.09)

    sigma_x_base = 0.14
    if len(dx_steps) >= 20:
        sigma_x_base = _CORE.clamp(float(np.std(dx_steps)), 0.06, 0.35)
    return phi, sigma_eps, sigma_x_base


def _eval_early_exit_counterfactual(oos_samples: list[dict], model: _CORE.ResidualEnsembleModel, tables: dict, risk_averse: bool):
    """Evaluate counterfactual early-exit value added: sum q_i * (b_net - Y_i)."""
    by_r = defaultdict(list)
    for s in oos_samples:
        by_r[s["round_id"]].append(s)

    early_exits = 0
    delta_pnl = 0.0
    entries = 0
    for rid, rows in by_r.items():
        rows.sort(key=lambda r: r["ts_ms"])
        pos = None
        for s in rows:
            p_prior = _CORE.student_t_cdf(s["z_spot"], df=model.prior_df)
            pred = model.predict(s["feats"], p_prior, s["tau"], kappa=0.5)
            fv = FeeView(s["fee_bps"])
            if pos is None:
                if s["tau"] < 25.0:
                    continue
                for side, p_side, ask in (("up", pred["p_lcb_up"], s["up_ask"]), ("down", pred["p_lcb_down"], s["down_ask"])):
                    c_in = fv.break_even_probability(min(0.99, ask + 0.01))
                    if c_in is not None and p_side - c_in >= 0.040 and 0.15 <= ask <= 0.85:
                        shares = fv.buy_net_shares(2.0, ask) or (2.0 / ask)
                        pos = {"side": side, "shares": shares, "y": s["y"] if side == "up" else (1 - s["y"])}
                        entries += 1
                        break
            else:
                pred_c = model.predict(s["feats"], p_prior, s["tau"], kappa=0.0)
                p_side = pred_c["p_mean"] if pos["side"] == "up" else (1.0 - pred_c["p_mean"])
                bid = s["up_bid"] if pos["side"] == "up" else s["down_bid"]
                eps = _CORE.clamp(bid - p_side, -0.25, 0.25)
                fee_amt = (s["fee_bps"] / 10000.0) * min(bid, 1.0 - bid)
                b_net = _CORE.clamp(bid - fee_amt - float(tables["slip_exit"][0]), 0.0, 1.0)
                gamma_eff = _CORE.clamp(pos["shares"] * 0.30, 0.0, float(tables["gammas"][-1])) if risk_averse else 0.0
                v_cont = _CORE._interp_v_cont(tables, gamma_eff, s["tau"], _CORE.logit(p_side), eps)
                q_fail = float(tables["q_fail"][0])
                r_exit = (1.0 - q_fail) * float(_CORE._cara_u(b_net, gamma_eff)) + q_fail * v_cont
                if r_exit > v_cont + 1e-4:
                    early_exits += 1
                    delta_pnl += pos["shares"] * (b_net - pos["y"])
                    break
    return entries, early_exits, delta_pnl


def main():
    parser = argparse.ArgumentParser(description="Train residual GBDT & Bellman solver for X9~X12")
    parser.add_argument("--arena-dir", type=str, default="", help="Path to live_arena_runner output directory")
    parser.add_argument("--db", type=str, default="", help="Path to SQLite historical database")
    parser.add_argument("--out-dir", type=str, default=str(STRATEGY_DIR / "_x9_x12_artifacts"))
    parser.add_argument("--step-seconds", type=int, default=4, help="Downsampling interval per round (3~5s)")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.db:
        samples = _load_sqlite_dataset(Path(args.db), step_seconds=args.step_seconds)
        src_desc = f"SQLite({args.db})"
    elif args.arena_dir:
        samples = _load_arena_dataset(Path(args.arena_dir), step_seconds=args.step_seconds)
        src_desc = f"Arena({args.arena_dir})"
    else:
        raise SystemExit("请提供 --arena-dir 或 --db")

    tr, cal, oos = _purged_split(samples, purge_rounds=1)
    print(f"[DATA] source={src_desc} total={len(samples)} | train={len(tr)} | cal={len(cal)} | oos={len(oos)} (purged 1 round at splits)")

    prior_df = _fit_student_t_df(tr)
    print(f"[PRIOR] Fitted Student-t df={prior_df}")

    t0 = time.perf_counter()
    models, trainer_kind = _train_ensemble(tr, prior_df=prior_df, n_models=5)
    print(f"[GBDT] backend={trainer_kind}, models={len(models)}, train_time={time.perf_counter()-t0:.2f}s")

    calibrators = _fit_calibrators(cal, models, prior_df=prior_df)
    artifact = {
        "version": 1,
        "trained_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "source": src_desc,
        "trainer_backend": trainer_kind,
        "prior_df": prior_df,
        "feature_names": _CORE.FEATURE_NAMES,
        "models": models,
        "calibrators": calibrators,
    }
    ens_path = out_dir / "lgbm_ensemble.json"
    ens_path.write_text(json.dumps(artifact, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # Evaluate OOS probability quality
    raw_ens = _CORE.ResidualEnsembleModel({**artifact, "calibrators": {}})
    cal_ens = _CORE.ResidualEnsembleModel(artifact)
    ys_oos = np.array([s["y"] for s in oos], dtype=float)
    mids_oos = np.array([s["p_mid"] for s in oos], dtype=float)
    raw_p = np.array([raw_ens.predict(s["feats"], _CORE.student_t_cdf(s["z_spot"], df=prior_df), s["tau"], 0.0)["p_mean"] for s in oos])
    cal_p = np.array([cal_ens.predict(s["feats"], _CORE.student_t_cdf(s["z_spot"], df=prior_df), s["tau"], 0.0)["p_mean"] for s in oos])

    ll_raw, bss_raw, ece_raw = _eval_prob_metrics(raw_p, ys_oos, mids_oos)
    ll_cal, bss_cal, ece_cal = _eval_prob_metrics(cal_p, ys_oos, mids_oos)
    print(f"[OOS PROB] Raw : LogLoss={ll_raw:.4f} | BSS_vs_mid={bss_raw:+.4f} | ECE={ece_raw:.4f}")
    print(f"[OOS PROB] Cal : LogLoss={ll_cal:.4f} | BSS_vs_mid={bss_cal:+.4f} | ECE={ece_cal:.4f}")

    # Fit Bellman transition kernel & solve 3D DP tables
    phi, sigma_eps, sigma_x_base = _fit_bellman_dynamics(cal, cal_ens)
    t1 = time.perf_counter()
    tables = _CORE.solve_bellman_tables(phi=phi, sigma_eps=sigma_eps, sigma_x_base=sigma_x_base)
    solve_sec = time.perf_counter() - t1
    bellman_path = out_dir / "bellman_v_table.npz"
    np.savez_compressed(bellman_path, **tables)
    print(f"[BELLMAN] phi={phi:.3f}, sigma_eps={sigma_eps:.4f}, sigma_x={sigma_x_base:.3f} | solve_time={solve_sec:.2f}s | saved={bellman_path.name} ({bellman_path.stat().st_size} bytes)")

    for label, ra in (("M1(RN)", False), ("M2(CARA)", True)):
        ent, ex_n, d_pnl = _eval_early_exit_counterfactual(oos, cal_ens, tables, risk_averse=ra)
        print(f"[OOS EXIT {label}] entries={ent}, early_exits={ex_n}, counterfactual_dPnL_exit={d_pnl:+.4f} USDT")


if __name__ == "__main__":
    main()
