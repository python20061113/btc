# -*- coding: utf-8 -*-
"""Shared causal runtime for LGBM1~LGBM4 ablation strategies (LGBM Residual Pricing + Bellman Optimal Stopping).

文件名以下划线开头，不会被策略加载器直接作为策略加载；LGBM1~LGBM4 通过 importlib 共享本模块与离线产物。
"""
from __future__ import annotations

import datetime as _dt
import importlib.util as _ilu
import json
import math
import statistics
import time
from pathlib import Path

_PS_MOD = None


def _get_path_stability_mod():
    global _PS_MOD
    if _PS_MOD is not None:
        return _PS_MOD
    ps_path = Path(__file__).resolve().with_name("_path_stability_factor.py")
    if not ps_path.is_file():
        return None
    spec = _ilu.spec_from_file_location("_btc_path_stability_factor", str(ps_path))
    if spec is None or spec.loader is None:
        return None
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _PS_MOD = mod
    return mod

import numpy as np
try:
    from scipy import special as _sp
except Exception:
    _sp = None
try:
    from scipy import stats as _scipy_stats
except Exception:
    _scipy_stats = None

ARTIFACT_DIR = Path(__file__).resolve().with_name("_x9_x12_artifacts")
ENSEMBLE_PATH = ARTIFACT_DIR / "lgbm_ensemble.json"
BELLMAN_PATH = ARTIFACT_DIR / "bellman_v_table.npz"

FEATURE_NAMES = [
    "z_spot",
    "z_ref",
    "sigma_30",
    "sigma_120",
    "sigma_600",
    "sigma_eff",
    "jump_share",
    "basis_z",
    "basis_chg_3",
    "basis_chg_10",
    "sec_since_ref_move",
    "last_ref_jump_z",
    "split_sign",
    "p_mid",
    "spread",
    "microprice_dev",
    "obi",
    "ofi_10",
    "ofi_30",
    "prior_minus_mid",
    "prior_minus_ask_up",
    "prior_minus_ask_down",
    "mom_3",
    "mom_10",
    "mom_30",
    "vr_5",
    "er_120",
    "sin_utc",
    "cos_utc",
    "round_progress",
]

# Scheme-B pruned orthogonal feature subset for residual GBDT (matches 3k+ round budget)
CORE_MODEL_FEATURES = [
    "z_spot",
    "prior_minus_mid",
    "basis_z",
    "sec_since_ref_move",
    "jump_share",
    "spread",
    "ofi_10",
    "mom_10",
    "round_progress",
]

_MODEL_CACHE = {"mtime": None, "model": None, "checked_at": 0.0}
_BELLMAN_CACHE = {"mtime": None, "tables": None, "checked_at": 0.0}
_FEAT_CACHE = {}
_FEAT_CACHE_ROUND = None


def finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def logit(p: float) -> float:
    p = clamp(float(p), 1e-4, 1.0 - 1e-4)
    return math.log(p / (1.0 - p))


def sigmoid(x: float) -> float:
    if x >= 35.0:
        return 1.0
    if x <= -35.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-x))


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for regularized incomplete beta."""
    maxit = 200
    eps = 3.0e-12
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, maxit + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _betainc_reg(a: float, b: float, x: float) -> float:
    """Pure-math regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def student_t_cdf(z: float, df: float = 5.0) -> float:
    """Unit-variance scaled Student-t CDF with scipy fallback and pure-math backup."""
    df = max(2.5, float(df))
    scale = math.sqrt(df / (df - 2.0))
    t_val = float(z) * scale
    if _sp is not None:
        return float(_sp.stdtr(df, t_val))
    if _scipy_stats is not None:
        return float(_scipy_stats.t.cdf(t_val, df))
    if t_val == 0.0:
        return 0.5
    x = df / (df + t_val * t_val)
    ib = _betainc_reg(0.5 * df, 0.5, x)
    return (1.0 - 0.5 * ib) if t_val > 0.0 else (0.5 * ib)


def _resample_1hz(points, window_seconds: int, now_ms: int):
    """Downsample irregular (ts_ms, price) ticks to an ordered 1-second grid."""
    if not points:
        return [], []
    cutoff = int(now_ms) - int(window_seconds) * 1000
    sec_map = {}
    for ts, px in points:
        if ts < cutoff or not finite(px) or float(px) <= 0:
            continue
        sec_map[int(ts) // 1000] = float(px)
    if len(sec_map) < 2:
        return [], []
    secs = sorted(sec_map)
    vals = [sec_map[s] for s in secs]
    return secs, vals


def _ewma_vol_usd(secs, vals, halflife_s: float, min_samples: int = 8):
    if len(vals) < min_samples:
        return None
    alpha = 1.0 - math.exp(-math.log(2.0) / max(1.0, float(halflife_s)))
    ewma_var = None
    for i in range(1, len(vals)):
        dt = secs[i] - secs[i - 1]
        if 0 < dt <= 5:
            diff = vals[i] - vals[i - 1]
            per_s_sq = (diff * diff) / float(dt)
            ewma_var = per_s_sq if ewma_var is None else (alpha * per_s_sq + (1.0 - alpha) * ewma_var)
    if ewma_var is None or ewma_var <= 0:
        return None
    return math.sqrt(ewma_var)


def _bipower_jump_share(secs, vals):
    """Barndorff-Nielsen-Shephard bipower variation jump ratio on 1s increments."""
    diffs = []
    for i in range(1, len(vals)):
        dt = secs[i] - secs[i - 1]
        if 0 < dt <= 3:
            diffs.append((vals[i] - vals[i - 1]) / math.sqrt(float(dt)))
    if len(diffs) < 12:
        return 0.0
    rv = sum(d * d for d in diffs) / len(diffs)
    bv = (math.pi / 2.0) * sum(abs(diffs[i]) * abs(diffs[i - 1]) for i in range(1, len(diffs))) / (len(diffs) - 1)
    if rv <= 1e-12:
        return 0.0
    return clamp(1.0 - bv / rv, 0.0, 1.0)


def _variance_ratio_and_er(secs, vals, window_s: int = 120):
    if len(vals) < 15:
        return 1.0, 0.0
    cutoff = secs[-1] - int(window_s)
    sub = [(s, v) for s, v in zip(secs, vals) if s >= cutoff]
    if len(sub) < 12:
        return 1.0, 0.0
    r1 = [(sub[i][1] - sub[i - 1][1]) / math.sqrt(float(sub[i][0] - sub[i - 1][0]))
          for i in range(1, len(sub)) if 0 < (sub[i][0] - sub[i - 1][0]) <= 5]
    r5 = []
    for i in range(5, len(sub)):
        dt = sub[i][0] - sub[i - 5][0]
        if 3 <= dt <= 10:
            r5.append((sub[i][1] - sub[i - 5][1]) / math.sqrt(float(dt)))
    vr = 1.0
    if len(r1) >= 8 and len(r5) >= 4:
        v1 = sum(x * x for x in r1) / len(r1)
        v5 = sum(x * x for x in r5) / len(r5)
        if v1 > 1e-12:
            vr = clamp(v5 / v1, 0.1, 4.0)
    tot_abs = sum(abs(sub[i][1] - sub[i - 1][1]) for i in range(1, len(sub)))
    er = abs(sub[-1][1] - sub[0][1]) / tot_abs if tot_abs > 1e-9 else 0.0
    return vr, clamp(er, 0.0, 1.0)


def _oracle_staleness(price_view, now_ms: int, sigma_eff: float):
    pts = price_view.points(120) if price_view is not None else []
    if len(pts) < 2:
        return 0.0, 0.0
    last_px = float(pts[-1][1])
    for i in range(len(pts) - 2, -1, -1):
        px = float(pts[i][1])
        if abs(last_px - px) > 1e-6:
            sec_since = max(0.0, (int(now_ms) - int(pts[i + 1][0])) / 1000.0)
            jump_z = (last_px - px) / max(0.05, sigma_eff)
            return sec_since, jump_z
    return max(0.0, (int(now_ms) - int(pts[0][0])) / 1000.0), 0.0


def _basis_stats(spot_view, price_view, fallback_basis):
    if spot_view is None or price_view is None:
        return (float(fallback_basis) if finite(fallback_basis) else 0.0), 0.0, 0.0
    pts = spot_view.points(60)
    pairs = []
    for st, sp in pts[::2]:
        if not finite(sp):
            continue
        rv = price_view.value_at_ms(st, max_age_ms=3000)
        if finite(rv):
            pairs.append((int(st), float(sp) - float(rv)))
    if len(pairs) >= 5:
        med = statistics.median(d for _, d in pairs)
    else:
        med = float(fallback_basis) if finite(fallback_basis) else 0.0
    now_diff = pairs[-1][1] if pairs else med
    d3 = next((d for t, d in reversed(pairs) if pairs and pairs[-1][0] - t >= 2500), now_diff)
    d10 = next((d for t, d in reversed(pairs) if pairs and pairs[-1][0] - t >= 9000), now_diff)
    return med, now_diff - d3, now_diff - d10


def extract_features(context: dict, prior_df: float = 5.0):
    """Extract all Module-1 strictly causal dimensionless features from context."""
    global _FEAT_CACHE_ROUND
    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    elapsed = context.get("elapsed")
    price_view = context.get("price")
    spot_view = context.get("spot")
    book_view = context.get("book")

    if not all(finite(x) for x in (ref, target, remaining, elapsed)) or price_view is None:
        return None, None
    tau = max(1.0, float(remaining))
    now_ms = int(price_view.now_ms)
    rnd_id = (context.get("round") or {}).get("id")
    if rnd_id is not None and rnd_id != _FEAT_CACHE_ROUND:
        _FEAT_CACHE.clear()
        _FEAT_CACHE_ROUND = rnd_id
    spot_px = context.get("spot_price")
    up_bid = context.get("up_bid")
    up_ask = context.get("up_ask")
    down_ask = context.get("down_ask")
    up_bsz = context.get("up_bid_size") or 0.0
    up_asz = context.get("up_ask_size") or 0.0
    f_key = (
        rnd_id, now_ms, round(float(prior_df), 4),
        float(target), tau, float(ref),
        up_bid, up_ask, down_ask, up_bsz, up_asz, spot_px,
    )
    cached = _FEAT_CACHE.get(f_key)
    if cached is not None and cached[0] is price_view and cached[1] is spot_view and cached[2] is book_view:
        return dict(cached[3]), dict(cached[4])

    # Primary volatility source: Binance spot 1Hz, fallback to Chainlink
    sp_pts = spot_view.points(600) if spot_view is not None else []
    rf_pts = price_view.points(600)
    secs_s, vals_s = _resample_1hz(sp_pts, 600, now_ms)
    secs_r, vals_r = _resample_1hz(rf_pts, 600, now_ms)
    secs_use, vals_use = (secs_s, vals_s) if len(vals_s) >= 20 else (secs_r, vals_r)
    if len(vals_use) < 12:
        return None, None

    s30 = _ewma_vol_usd(secs_use, vals_use, 15.0, min_samples=8)
    s120 = _ewma_vol_usd(secs_use, vals_use, 60.0, min_samples=12)
    s600 = _ewma_vol_usd(secs_use, vals_use, 240.0, min_samples=15)
    r120 = _ewma_vol_usd(secs_r, vals_r, 60.0, min_samples=10)
    valid_vols = [v for v in (s30, s120, s600, r120) if finite(v) and v > 0.05]
    if not valid_vols:
        return None, None
    sigma_eff = max(valid_vols)
    sigma_30 = s30 if finite(s30) else sigma_eff
    sigma_120 = s120 if finite(s120) else sigma_eff
    sigma_600 = s600 if finite(s600) else sigma_120

    jump_share = _bipower_jump_share(secs_use[-120:], vals_use[-120:])
    vr_5, er_120 = _variance_ratio_and_er(secs_use, vals_use, 120)

    basis_med, basis_chg_3, basis_chg_10 = _basis_stats(spot_view, price_view, context.get("spot_basis"))
    s_star = (float(spot_px) - basis_med) if finite(spot_px) else float(ref)
    basis_now = (float(spot_px) - float(ref) - basis_med) if finite(spot_px) else 0.0

    denom = sigma_eff * math.sqrt(tau)
    z_spot = (s_star - float(target)) / denom
    z_ref = (float(ref) - float(target)) / denom
    p_prior = clamp(student_t_cdf(z_spot, df=prior_df), 0.002, 0.998)

    sec_stale, last_jump_z = _oracle_staleness(price_view, now_ms, sigma_eff)
    split_sign = 1.0 if (s_star - float(target)) * (float(ref) - float(target)) < 0.0 else 0.0

    if not finite(up_bid) or not finite(up_ask):
        return None, None
    p_mid = 0.5 * (float(up_bid) + float(up_ask))
    spread = float(up_ask) - float(up_bid)
    tot_sz = float(up_bsz) + float(up_asz)
    microprice = (float(up_ask) * float(up_bsz) + float(up_bid) * float(up_asz)) / tot_sz if tot_sz > 0 else p_mid
    microprice_dev = microprice - p_mid
    obi = (float(up_bsz) - float(up_asz)) / tot_sz if tot_sz > 0 else 0.0

    ofi_10 = book_view.order_flow_imbalance("up", window_seconds=10, normalized=True) if book_view is not None else 0.0
    ofi_10_down = book_view.order_flow_imbalance("down", window_seconds=10, normalized=True) if book_view is not None else -ofi_10
    ofi_30 = book_view.order_flow_imbalance("up", window_seconds=30, normalized=True) if book_view is not None else 0.0
    if not finite(ofi_10):
        ofi_10 = 0.0
    if not finite(ofi_10_down):
        ofi_10_down = -ofi_10
    if not finite(ofi_30):
        ofi_30 = 0.0

    d_ask_val = float(down_ask) if finite(down_ask) else (1.0 - float(up_bid))

    # Spot momentum (fallback to Chainlink)
    src_view = spot_view if (spot_view is not None and finite(spot_view.change(3))) else price_view
    m3 = src_view.change(3)
    m10 = src_view.change(10)
    m30 = src_view.change(30)
    mom_3 = float(m3) / (sigma_eff * math.sqrt(3.0)) if finite(m3) else 0.0
    mom_10 = float(m10) / (sigma_eff * math.sqrt(10.0)) if finite(m10) else 0.0
    mom_30 = float(m30) / (sigma_eff * math.sqrt(30.0)) if finite(m30) else 0.0

    utc_dt = _dt.datetime.fromtimestamp(now_ms / 1000.0, _dt.timezone.utc)
    utc_angle = 2.0 * math.pi * (utc_dt.hour * 3600 + utc_dt.minute * 60 + utc_dt.second) / 86400.0

    feats = {
        "z_spot": z_spot,
        "z_ref": z_ref,
        "sigma_30": sigma_30,
        "sigma_120": sigma_120,
        "sigma_600": sigma_600,
        "sigma_eff": sigma_eff,
        "jump_share": jump_share,
        "basis_z": basis_now / max(0.05, sigma_eff),
        "basis_chg_3": basis_chg_3 / max(0.05, sigma_eff),
        "basis_chg_10": basis_chg_10 / max(0.05, sigma_eff),
        "sec_since_ref_move": sec_stale,
        "last_ref_jump_z": last_jump_z,
        "split_sign": split_sign,
        "p_mid": p_mid,
        "spread": spread,
        "microprice_dev": microprice_dev,
        "obi": obi,
        "ofi_10": float(ofi_10),
        "ofi_10_down": float(ofi_10_down),
        "ofi_30": float(ofi_30),
        "prior_minus_mid": p_prior - p_mid,
        "prior_minus_ask_up": p_prior - float(up_ask),
        "prior_minus_ask_down": (1.0 - p_prior) - d_ask_val,
        "mom_3": mom_3,
        "mom_10": mom_10,
        "mom_30": mom_30,
        "vr_5": vr_5,
        "er_120": er_120,
        "sin_utc": math.sin(utc_angle),
        "cos_utc": math.cos(utc_angle),
        "round_progress": clamp(float(elapsed) / 300.0, 0.0, 1.0),
    }
    bundle = {
        "p_prior": p_prior,
        "s_star": s_star,
        "sigma_eff": sigma_eff,
        "tau": tau,
        "p_mid": p_mid,
        "spread": spread,
        "mom_3": mom_3,
    }
    if len(_FEAT_CACHE) > 1024:
        _FEAT_CACHE.clear()
    _FEAT_CACHE[f_key] = (price_view, spot_view, book_view, dict(feats), dict(bundle))
    return feats, bundle


def _eval_tree(tree: dict, x_vec: list[float]) -> float:
    """Fast iterative evaluation of binary tree, oblivious symmetric tree, or spline GAM."""
    kind = tree.get("kind")
    if kind == "oblivious":
        leaf_idx = 0
        for bit_i, (fi, thr) in enumerate(tree["splits"]):
            if x_vec[fi] > thr:
                leaf_idx |= (1 << bit_i)
        return tree["leaves"][leaf_idx]
    if kind == "spline_gam":
        total = float(tree["intercept"])
        for spec in tree["features"]:
            z = (x_vec[spec["fi"]] - spec["mean"]) / spec["std"]
            if z < -3.5:
                z = -3.5
            elif z > 3.5:
                z = 3.5
            total += spec["w_lin"] * z
            for k_val, w_h in zip(spec["knots"], spec["w_hinges"]):
                if z > k_val:
                    total += w_h * (z - k_val)
        return total
    idx = 0
    feat_idx = tree["f"]
    thresh = tree["t"]
    left = tree["l"]
    right = tree["r"]
    val = tree["v"]
    while True:
        fi = feat_idx[idx]
        if fi < 0:
            return val[idx]
        idx = left[idx] if x_vec[fi] <= thresh[idx] else right[idx]


def _interp_knots(xs: list[float], ys: list[float], x: float) -> float:
    if not xs:
        return x
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    lo, hi = 0, len(xs) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if xs[mid] <= x:
            lo = mid
        else:
            hi = mid
    span = xs[hi] - xs[lo]
    w = (x - xs[lo]) / span if span > 1e-12 else 0.0
    return ys[lo] + w * (ys[hi] - ys[lo])


def _apply_calibrator(p_raw: float, tau: float, calibrator: dict | None, legacy_calibrators: dict) -> float:
    """Apply parametric Platt/Beta calibration (with optional tau/300 interaction) or legacy knots."""
    if isinstance(calibrator, dict) and calibrator:
        ctype = calibrator.get("type", "platt_tau")
        t_norm = clamp(float(tau) / 300.0, 0.0, 1.0)
        if ctype == "platt_tau":
            a = float(calibrator.get("a", 0.0))
            b = float(calibrator.get("b", 1.0))
            c = float(calibrator.get("c", 0.0))
            return sigmoid(a + (b + c * t_norm) * logit(p_raw))
        if ctype == "beta_tau":
            a = float(calibrator.get("a", 0.0))
            b1 = float(calibrator.get("b1", 1.0))
            b2 = float(calibrator.get("b2", 1.0))
            c = float(calibrator.get("c", 0.0))
            p_c = clamp(p_raw, 1e-4, 1.0 - 1e-4)
            return sigmoid(a + (b1 + c * t_norm) * math.log(p_c) - (b2 + c * t_norm) * math.log(1.0 - p_c))
    if isinstance(legacy_calibrators, dict) and legacy_calibrators:
        bucket = "early" if tau > 180.0 else "mid" if tau > 60.0 else "late"
        cal = legacy_calibrators.get(bucket) or legacy_calibrators.get("global")
        if cal:
            return _interp_knots(cal["x"], cal["y"], p_raw)
    return p_raw


class ResidualEnsembleModel:
    """Residual Log-Odds GBDT Ensemble + Parametric Calibration + LCB/UCB."""

    def __init__(self, artifact: dict | None = None):
        self.artifact = artifact
        self.base_mode = str(artifact.get("base_mode", "prior")) if artifact else "prior"
        self.prior_df = float(artifact.get("prior_df", 5.0)) if artifact else 5.0
        self.feature_names = list(artifact.get("feature_names", CORE_MODEL_FEATURES)) if artifact else list(CORE_MODEL_FEATURES)
        self.models = artifact.get("models", []) if artifact else []
        self.calibrator = artifact.get("calibrator") if artifact else None
        self.calibrators = artifact.get("calibrators", {}) if artifact else {}

    def predict(self, feats: dict, p_prior: float, tau: float, kappa: float = 0.50, p_mid: float | None = None):
        if self.base_mode == "mid":
            raw_mid = p_mid if p_mid is not None else feats.get("p_mid", p_prior)
            p_base = clamp(float(raw_mid), 0.002, 0.998) if finite(raw_mid) else p_prior
            l_base = logit(p_base)
        else:
            l_base = logit(p_prior)
        if not self.models:
            # Cold-start fallback before offline training: perturbed multi-expert ensemble around analytical prior
            d_logit = (
                0.18 * clamp(feats["basis_z"], -2.5, 2.5)
                + 0.12 * clamp(feats["ofi_10"], -1.5, 1.5)
                + 0.10 * clamp(feats["mom_10"], -2.0, 2.0)
                - 0.25 * clamp(feats["prior_minus_mid"], -0.2, 0.2)
            )
            p0 = sigmoid(l_base + 0.5 * d_logit)
            p1 = sigmoid(l_base + 1.0 * d_logit)
            p2 = sigmoid(l_base + 0.8 * d_logit + 0.08 * feats["split_sign"] * (1.0 if feats["z_spot"] > 0 else -1.0))
            preds = [p0, p1, p2]
            p_mean = sum(preds) / len(preds)
            var = sum((p - p_mean) ** 2 for p in preds) / len(preds)
        else:
            x_vec = [float(feats.get(fn, 0.0)) for fn in self.feature_names]
            raw_preds = []
            for m_trees in self.models:
                raw_delta = 0.0
                for tr in m_trees:
                    raw_delta += _eval_tree(tr, x_vec)
                raw_preds.append(clamp(sigmoid(l_base + clamp(raw_delta, -2.5, 2.5)), 0.002, 0.998))
            # Apply calibrator ONCE on the ensemble mean (matching _fit_platt_calibrator, avoiding Jensen bias)
            p_mean_raw = sum(raw_preds) / len(raw_preds)
            p_mean = clamp(_apply_calibrator(p_mean_raw, tau, self.calibrator, self.calibrators), 0.002, 0.998)
            cal_members = [clamp(_apply_calibrator(pr, tau, self.calibrator, self.calibrators), 0.002, 0.998) for pr in raw_preds]
            var = sum((p - p_mean) ** 2 for p in cal_members) / len(cal_members)
        p_std = math.sqrt(max(0.0, var))
        p_lcb_up = clamp(p_mean - kappa * p_std, 0.002, 0.998)
        p_lcb_down = clamp((1.0 - p_mean) - kappa * p_std, 0.002, 0.998)
        p_ucb_up = clamp(p_mean + kappa * p_std, 0.002, 0.998)
        p_ucb_down = clamp((1.0 - p_mean) + kappa * p_std, 0.002, 0.998)
        return {
            "p_mean": p_mean,
            "p_std": p_std,
            "p_lcb_up": p_lcb_up,
            "p_lcb_down": p_lcb_down,
            "p_ucb_up": p_ucb_up,
            "p_ucb_down": p_ucb_down,
        }


_MODEL_CACHE_BY_PATH: dict[str, dict] = {}


def get_ensemble_model(artifact_name: str | None = None) -> ResidualEnsembleModel:
    if not artifact_name:
        target_path = ENSEMBLE_PATH
        cache = _MODEL_CACHE
    else:
        target_path = ARTIFACT_DIR / str(artifact_name)
        cache = _MODEL_CACHE_BY_PATH.setdefault(str(target_path), {"mtime": None, "model": None, "checked_at": 0.0})
    now = time.monotonic()
    if cache["model"] is not None and now - cache["checked_at"] < 2.0:
        return cache["model"]
    cache["checked_at"] = now
    if target_path.is_file():
        mtime = target_path.stat().st_mtime
        if cache["model"] is not None and cache["mtime"] == mtime:
            return cache["model"]
        data = json.loads(target_path.read_text(encoding="utf-8"))
        model = ResidualEnsembleModel(data)
        cache["mtime"] = mtime
        cache["model"] = model
        return model
    if cache["model"] is None:
        cache["model"] = ResidualEnsembleModel(None)
    return cache["model"]


# ==============================================================================
# Module 4: 3D Finite-Horizon Bellman Optimal Stopping Solver & Controller
# ==============================================================================

def _cara_u(w: np.ndarray | float, gamma: float):
    if gamma <= 1e-8:
        return w
    return (1.0 - np.exp(-gamma * w)) / gamma


def _fee_rate_vec(p: np.ndarray | float, fee_bps: float = 200.0):
    return (float(fee_bps) / 10000.0) * np.minimum(p, 1.0 - p)


def solve_bellman_tables(
    dt: float = 2.0,
    horizon: float = 300.0,
    phi: float = 0.65,
    sigma_eps: float = 0.035,
    sigma_x_base: float = 0.14,
    mu_eps: float = -0.008,
    slip_exit: float = 0.008,
    q_fail: float = 0.05,
    fee_bps: float = 200.0,
    gammas: tuple[float, ...] = (0.0, 0.10, 0.25, 0.50),
) -> dict:
    """Solve 3D (tau, x=logit(p), eps=bid-p) Bellman DP table using Gauss-Hermite quadrature."""
    taus = np.arange(0.0, horizon + 1e-9, dt, dtype=float)  # 151 steps
    xs = np.linspace(-4.5, 4.5, 61, dtype=float)
    eps_grid = np.linspace(-0.25, 0.25, 25, dtype=float)
    ps = 1.0 / (1.0 + np.exp(-xs))

    # 5-point Gauss-Hermite nodes -> standard normal z & weights
    gh_x, gh_w = np.polynomial.hermite.hermgauss(5)
    z_nodes = math.sqrt(2.0) * gh_x
    w_nodes = gh_w / math.sqrt(math.pi)
    zz1, zz2 = np.meshgrid(z_nodes, z_nodes, indexing="ij")
    ww = (w_nodes[:, None] * w_nodes[None, :]).ravel()  # 25 joint quadrature weights
    z1 = zz1.ravel()
    z2 = zz2.ravel()

    nx, ne = len(xs), len(eps_grid)
    x_min, x_step = xs[0], xs[1] - xs[0]
    e_min, e_step = eps_grid[0], eps_grid[1] - eps_grid[0]

    # Precompute OU eps transition indices & weights with non-zero mean mu_eps
    eps_next = np.clip(
        mu_eps + phi * (eps_grid[:, None] - mu_eps) + sigma_eps * math.sqrt(max(1e-6, 1.0 - phi * phi)) * z2[None, :],
        eps_grid[0],
        eps_grid[-1],
    )
    e_pos = (eps_next - e_min) / e_step
    e_lo = np.clip(np.floor(e_pos).astype(int), 0, ne - 2)
    e_hi = e_lo + 1
    e_w = np.clip(e_pos - e_lo, 0.0, 1.0)  # (ne, 25)

    # Precompute immediate net selling price b_net on (nx, ne)
    quote_bid = np.clip(ps[:, None] + eps_grid[None, :], 0.01, 0.99)
    b_net = np.clip(quote_bid - _fee_rate_vec(quote_bid, fee_bps) - slip_exit, 0.0, 1.0)

    n_g = len(gammas)
    v_cont_all = np.zeros((n_g, len(taus), nx, ne), dtype=np.float32)

    for gi, gamma in enumerate(gammas):
        u_win = float(_cara_u(1.0, gamma))
        u_lose = float(_cara_u(0.0, gamma))
        u_exit = _cara_u(b_net, gamma)

        # Boundary tau = 0
        v_cur = np.broadcast_to((ps * u_win + (1.0 - ps) * u_lose)[:, None], (nx, ne)).copy()
        v_cont_all[gi, 0] = v_cur

        for ti in range(1, len(taus)):
            tau_rem = max(dt, taus[ti])
            # Diffusion step increases near expiry (short-horizon logit variance scales ~ 1/sqrt(tau))
            step_vol = sigma_x_base * math.sqrt(dt) * clamp(math.sqrt(90.0 / tau_rem), 0.7, 2.2)
            # Newton-calibrate drift mu so E[sigmoid(x + mu + step_vol * z_nodes)] == p
            mu = np.zeros(nx, dtype=float)
            x_base = xs[:, None] + step_vol * z_nodes[None, :]
            for _ in range(3):
                p_next = 1.0 / (1.0 + np.exp(-np.clip(x_base + mu[:, None], -30.0, 30.0)))
                err = p_next @ w_nodes - ps
                deriv = (p_next * (1.0 - p_next)) @ w_nodes
                mu -= err / np.maximum(deriv, 1e-6)

            # Full 25-node x' positions
            x_next = np.clip(xs[:, None] + mu[:, None] + step_vol * z1[None, :], xs[0], xs[-1])
            x_pos = (x_next - x_min) / x_step
            x_lo = np.clip(np.floor(x_pos).astype(int), 0, nx - 2)
            x_hi = x_lo + 1
            x_w = np.clip(x_pos - x_lo, 0.0, 1.0)  # (nx, 25)

            # Vectorized bilinear expectation E[V(x', eps')] across all (nx, ne, 25)
            v00 = v_cur[x_lo[:, None, :], e_lo[None, :, :]]
            v01 = v_cur[x_lo[:, None, :], e_hi[None, :, :]]
            v10 = v_cur[x_hi[:, None, :], e_lo[None, :, :]]
            v11 = v_cur[x_hi[:, None, :], e_hi[None, :, :]]
            xw = x_w[:, None, :]
            ew = e_w[None, :, :]
            v_interp = (
                (1.0 - xw) * (1.0 - ew) * v00
                + (1.0 - xw) * ew * v01
                + xw * (1.0 - ew) * v10
                + xw * ew * v11
            )
            v_cont = v_interp @ ww  # (nx, ne)
            r_exit = (1.0 - q_fail) * u_exit + q_fail * v_cont
            v_cur = np.maximum(r_exit, v_cont)
            v_cont_all[gi, ti] = v_cont.astype(np.float32)

    return {
        "gammas": np.asarray(gammas, dtype=float),
        "taus": taus,
        "xs": xs,
        "eps_grid": eps_grid,
        "v_cont": v_cont_all,
        "q_fail": np.asarray([q_fail], dtype=float),
        "slip_exit": np.asarray([slip_exit], dtype=float),
        "fee_bps": np.asarray([fee_bps], dtype=float),
        "mu_eps": np.asarray([mu_eps], dtype=float),
    }


def get_bellman_tables() -> dict:
    now = time.monotonic()
    if _BELLMAN_CACHE["tables"] is not None and now - _BELLMAN_CACHE["checked_at"] < 2.0:
        return _BELLMAN_CACHE["tables"]
    _BELLMAN_CACHE["checked_at"] = now
    if BELLMAN_PATH.is_file():
        mtime = BELLMAN_PATH.stat().st_mtime
        if _BELLMAN_CACHE["tables"] is not None and _BELLMAN_CACHE["mtime"] == mtime:
            return _BELLMAN_CACHE["tables"]
        with np.load(BELLMAN_PATH) as npz:
            tables = {k: npz[k] for k in npz.files}
        _BELLMAN_CACHE["mtime"] = mtime
        _BELLMAN_CACHE["tables"] = tables
        return tables
    if _BELLMAN_CACHE["tables"] is None:
        _BELLMAN_CACHE["tables"] = solve_bellman_tables()
    return _BELLMAN_CACHE["tables"]


def _interp_v_cont(tables: dict, gamma_eff: float, tau: float, x_val: float, eps_val: float) -> float:
    gammas = tables["gammas"]
    taus = tables["taus"]
    xs = tables["xs"]
    eps_grid = tables["eps_grid"]
    v_cont = tables["v_cont"]

    # Gamma interpolation
    g = clamp(float(gamma_eff), float(gammas[0]), float(gammas[-1]))
    gi = int(np.searchsorted(gammas, g, side="right")) - 1
    gi = max(0, min(len(gammas) - 2, gi))
    gw = (g - gammas[gi]) / max(1e-9, gammas[gi + 1] - gammas[gi])

    # Tau nearest/linear
    t = clamp(float(tau), float(taus[0]), float(taus[-1]))
    ti = int(np.searchsorted(taus, t, side="right")) - 1
    ti = max(0, min(len(taus) - 2, ti))
    tw = (t - taus[ti]) / max(1e-9, taus[ti + 1] - taus[ti])

    # X & eps bilinear
    xv = clamp(float(x_val), float(xs[0]), float(xs[-1]))
    xi = max(0, min(len(xs) - 2, int((xv - xs[0]) / (xs[1] - xs[0]))))
    xw = clamp((xv - xs[xi]) / (xs[xi + 1] - xs[xi]), 0.0, 1.0)

    ev = clamp(float(eps_val), float(eps_grid[0]), float(eps_grid[-1]))
    ei = max(0, min(len(eps_grid) - 2, int((ev - eps_grid[0]) / (eps_grid[1] - eps_grid[0]))))
    ew = clamp((ev - eps_grid[ei]) / (eps_grid[ei + 1] - eps_grid[ei]), 0.0, 1.0)

    def _slice_2d(g_idx, t_idx):
        arr = v_cont[g_idx, t_idx]
        return float(
            (1.0 - xw) * (1.0 - ew) * arr[xi, ei]
            + (1.0 - xw) * ew * arr[xi, ei + 1]
            + xw * (1.0 - ew) * arr[xi + 1, ei]
            + xw * ew * arr[xi + 1, ei + 1]
        )

    v0 = (1.0 - tw) * _slice_2d(gi, ti) + tw * _slice_2d(gi, ti + 1)
    v1 = (1.0 - tw) * _slice_2d(gi + 1, ti) + tw * _slice_2d(gi + 1, ti + 1)
    return (1.0 - gw) * v0 + gw * v1


def decide_x_strategy(context: dict, mode: str):
    """Unified entry decision for LGBM1(B0), LGBM2(B1), LGBM3(M1), LGBM4(M2)."""
    if not context.get("data_quality", {}).get("ready", True):
        return None
    p = context["params"]
    remaining = context.get("remaining")
    if not finite(remaining) or float(remaining) < float(p.get("min_remaining", 25.0)):
        return None

    fees = context.get("fees")
    if fees is None:
        return None

    model = get_ensemble_model(p.get("artifact_name"))
    feats, bundle = extract_features(context, prior_df=model.prior_df)
    if feats is None:
        return None
    if bundle["spread"] > float(p["max_spread"]) + 1e-9:
        return None

    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_cap = min(max_order, float(avail_cash)) if finite(avail_cash) else max_order
    if finite(rem_risk):
        safe_cap = min(safe_cap, max(0.0, float(rem_risk) - float(p.get("daily_safety_buffer", 0.50))))
    min_stake = float(p.get("min_stake", 1.0))
    if safe_cap + 1e-9 < min_stake:
        return None

    if mode == "B0":
        p_up = bundle["p_prior"]
        p_down = 1.0 - p_up
        p_std = 0.0
    else:
        pred = model.predict(feats, bundle["p_prior"], bundle["tau"], kappa=float(p.get("lcb_kappa", 0.50)), p_mid=bundle["p_mid"])
        p_up = pred["p_lcb_up"]
        p_down = pred["p_lcb_down"]
        p_std = pred["p_std"]

    slip_buf = float(p.get("slippage_buffer", 0.01))
    min_ev = float(p.get("min_ev", 0.040))
    stab_mult = 1.0
    if p.get("use_path_stability"):
        ps_mod = _get_path_stability_mod()
        ps = ps_mod.compute_path_stability(context, window_seconds=150.0, band_sigma_mult=0.35) if ps_mod is not None else None
        if ps is not None:
            if ps["is_choppy"]:
                min_ev += float(p.get("choppy_extra_ev", 0.020))
                stab_mult = float(p.get("choppy_stake_mult", 0.70))
            elif ps["is_stable"]:
                stab_mult = float(p.get("stable_stake_mult", 1.15))
    best = None
    for side, p_side in (("up", p_up), ("down", p_down)):
        ask = context.get(side + "_ask")
        bid = context.get(side + "_bid")
        ask_sz = context.get(side + "_ask_size")
        if not finite(ask) or not finite(bid) or ask < bid:
            continue
        if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]):
            continue
        if float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
            continue
        if p.get("require_spot_alignment"):
            d_sign = 1.0 if side == "up" else -1.0
            bz = float(feats.get("basis_z", 0.0)) * d_sign
            m10 = float(feats.get("mom_10", 0.0)) * d_sign
            o10 = float(feats.get("ofi_10", 0.0)) if side == "up" else float(feats.get("ofi_10_down", -feats.get("ofi_10", 0.0)))
            if (
                bz < float(p.get("min_align_basis_z", -0.20))
                or m10 < float(p.get("min_align_mom_10", -0.30))
                or o10 < float(p.get("min_align_ofi_10", -0.35))
                or (bz <= 0.0 and m10 <= 0.0 and o10 <= 0.0)
            ):
                continue
        c_in = fees.break_even_probability(min(0.99, float(ask) + slip_buf))
        if not finite(c_in) or c_in >= 1.0:
            continue
        ev = float(p_side) - float(c_in)
        if ev < min_ev:
            continue
        if best is None or ev > best["ev"]:
            best = {
                "side": side,
                "p_side": float(p_side),
                "c_in": float(c_in),
                "ev": ev,
                "ask": float(ask),
                "ask_sz": float(ask_sz) if finite(ask_sz) else None,
            }

    if best is None:
        return None

    if mode == "B0":
        stake = math.floor((min(float(p["stake"]), safe_cap) + 1e-9) * 100.0) / 100.0
    else:
        kelly_f = best["ev"] / max(0.08, 1.0 - best["c_in"])
        raw_stake = float(p.get("kelly_fraction", 0.25)) * kelly_f * float(p.get("kelly_bankroll", 40.0)) * stab_mult
        cap_stake = min(float(p.get("max_stake", 4.0)), safe_cap)
        if best["ask_sz"] is not None and best["ask_sz"] > 0:
            cap_stake = min(cap_stake, best["ask_sz"] * best["ask"] / 1.25)
        stake = math.floor((clamp(raw_stake, min_stake, cap_stake) + 1e-9) * 100.0) / 100.0

    if stake < min_stake or stake > safe_cap + 1e-9:
        return None
    if best["ask_sz"] is not None and best["ask_sz"] * best["ask"] < 1.25 * stake:
        return None

    hold_flag = mode in ("B0", "B1")
    return {
        "side": best["side"],
        "amount": stake,
        "hold_to_settlement": hold_flag,
        "reason": f"{mode}_{best['side']}_ev={best['ev']:.3f}_p={best['p_side']:.3f}",
        "metadata": {
            "mode": mode,
            "entry_p": round(best["p_side"], 4),
            "entry_ev": round(best["ev"], 4),
            "entry_std": round(p_std, 4),
            "c_in": round(best["c_in"], 4),
        },
    }


def should_exit_bellman(context: dict, risk_averse: bool = False):
    """Online O(1) Bellman optimal stopping controller for LGBM3(M1) and LGBM4(M2)."""
    pos = context.get("position") or {}
    side = pos.get("side")
    if side not in ("up", "down"):
        return None

    p = context["params"]
    min_hold_sec = float(p.get("min_hold_seconds", 15.0))
    age_sec = pos.get("age_seconds")
    if not finite(age_sec) and finite(context.get("elapsed")) and finite(pos.get("entry_elapsed")):
        age_sec = float(context["elapsed"]) - float(pos["entry_elapsed"])
    if finite(age_sec) and float(age_sec) < min_hold_sec:
        return None

    remaining = context.get("remaining")
    sell_bid = context.get(side + "_bid")
    if not finite(remaining) or not finite(sell_bid) or float(sell_bid) <= 0.0:
        return None

    model = get_ensemble_model(p.get("artifact_name"))
    feats, bundle = extract_features(context, prior_df=model.prior_df)
    if feats is None:
        return None

    exit_kappa = float(p.get("exit_ucb_kappa", 0.50))
    pred = model.predict(feats, bundle["p_prior"], bundle["tau"], kappa=exit_kappa, p_mid=bundle["p_mid"])
    p_side = pred["p_ucb_up"] if side == "up" else pred["p_ucb_down"]
    p_side = clamp(p_side, 0.002, 0.998)
    eps_now = clamp(float(sell_bid) - p_side, -0.25, 0.25)

    tables = get_bellman_tables()
    q_fail = float(tables["q_fail"][0])
    slip_base = float(tables["slip_exit"][0])
    fee_bps = context.get("fee_rate_bps")
    fee_bps = float(fee_bps) if finite(fee_bps) else float(tables["fee_bps"][0])

    # Dynamic momentum-adjusted lag slippage on exit
    direction = 1.0 if side == "up" else -1.0
    adv_mom = max(0.0, -float(feats["mom_3"]) * direction)
    slip_dyn = slip_base + 0.004 * clamp(adv_mom, 0.0, 2.5)
    b_net = clamp(float(sell_bid) - float(_fee_rate_vec(float(sell_bid), fee_bps)) - slip_dyn, 0.0, 1.0)

    gamma_eff = 0.0
    if risk_averse:
        base_g = float(p.get("cara_gamma", 0.35))
        stake = float(pos.get("cost") or pos.get("stake") or (float(pos.get("shares") or 1.0) * float(sell_bid)))
        acct = context.get("account") or {}
        d_rem = acct.get("daily_remaining_risk")
        denom = max(2.0, float(d_rem)) if finite(d_rem) else 15.0
        exposure_ratio = clamp(stake / denom, 0.05, 1.50)
        gamma_eff = clamp(base_g * exposure_ratio, 0.0, float(tables["gammas"][-1]))

    v_cont = _interp_v_cont(tables, gamma_eff, float(remaining), logit(p_side), eps_now)
    u_exit = float(_cara_u(b_net, gamma_eff))
    r_exit = (1.0 - q_fail) * u_exit + q_fail * v_cont

    min_advantage = float(p.get("bellman_min_advantage", 0.012))
    if r_exit > v_cont + min_advantage:
        tag = "M2_bellman_cara_exit" if risk_averse else "M1_bellman_rn_exit"
        return f"{tag}(b={b_net:.3f},p={p_side:.3f},eps={eps_now:+.3f})"
    return None
