"""Pure-stdlib Walk-Forward ML Runtime (F Series)."""
import math, json, hashlib

TICKS = (105, 120, 135, 150, 165, 180, 195, 210, 225, 240, 255)
COLUMNS = (
    "mid", "logit_mid", "tau_frac", "spread", "book_skew", "log_depth",
    "fee_cost_over_mid", "z_ref", "z_spot", "z_cons",
    "t4_prior_minus_mid", "gauss_prior_minus_mid", "log_vol",
    "vol_ratio_15_120", "vol_ratio_30_120",
    "mom5", "mom15", "mom30", "mom60",
    "efficiency_60", "above_ratio_60", "crossings_60", "retrace_60",
    "max_jump_120", "spot_lead", "spot_mom10",
    "ofi_10", "ofi_30", "book_move_10", "is_ae",
)
_SCALE_T4 = math.sqrt(2.0)

def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

def _clip(x, lo, hi):
    return hi if x > hi else (lo if x < lo else x)

def _logit(p):
    p = _clip(p, 0.002, 0.998)
    return math.log(p / (1.0 - p))

def _sigmoid(z):
    return 1.0 / (1.0 + math.exp(-_clip(z, -32.0, 32.0)))

def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)

def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / 1.4142135623730951))

def compute_vector(context, side):
    c = context
    if not (c.get("data_quality") or {}).get("ready"):
        return None
    for s in ("up", "down"):
        for k in ("ask", "bid", "ask_size", "bid_size"):
            v = c.get(s + "_" + k)
            if not _finite(v) or v <= 0.0:
                return None

    pv = c.get("price")
    sv = c.get("spot")
    book = c.get("book")
    fees = c.get("fees")
    if pv is None or sv is None or book is None or fees is None:
        return None
    if not pv.has_continuous(120) or not sv.has_continuous(120):
        return None

    r = c.get("reference")
    tau = c.get("remaining")
    target = c.get("target")
    a = c.get(side + "_ask")
    b = c.get(side + "_bid")
    qa = c.get(side + "_ask_size")
    qb = c.get(side + "_bid_size")
    if not all(_finite(v) for v in (r, tau, target, a, b, qa, qb)):
        return None
    if tau <= 0.0 or target <= 0.0 or r <= 0.0 or b > a or a - b > 0.03000001:
        return None
    if not (0.18 <= a <= 0.85) or qa * a < 1.5 or qb <= 0.0:
        return None

    rate_bps = getattr(fees, "rate_bps", None)
    if not _finite(rate_bps):
        return None
    cost = fees.break_even_probability(a)
    if not _finite(cost) or cost >= 1.0:
        return None

    refs = [float(r)] + [pv.at(i, max_age_seconds=4) for i in range(5, 121, 5)]
    spots = [sv.at(i, max_age_seconds=4) for i in range(5, 121, 5)]
    if not all(_finite(v) and v > 0.0 for v in refs + spots):
        return None

    d = 1.0 if side == "up" else -1.0
    dist_ref = d * (float(r) - float(target))

    deltas = [d * (x - y) for x, y in zip(refs, refs[1:])]
    sq_sum = sum(x * x for x in deltas)
    vol = math.sqrt(sq_sum / 120.0)
    if vol <= 0.05:
        return None
    vol15 = math.sqrt(sum(x * x for x in deltas[:3]) / 15.0)
    vol30 = math.sqrt(sum(x * x for x in deltas[:6]) / 30.0)

    denom_tau = vol * math.sqrt(float(tau))
    z_ref = _clip(dist_ref / denom_tau, -6.0, 6.0)

    basis_vals = sorted(sv_i - rv_i for sv_i, rv_i in zip(spots[:12], refs[1:13]))
    baseline = 0.5 * (basis_vals[5] + basis_vals[6])
    fair_sp = spots[0] - baseline
    dist_spot = d * (fair_sp - float(target))
    z_spot = _clip(dist_spot / denom_tau, -6.0, 6.0)
    if dist_ref * dist_spot > 0.0:
        z_cons = math.copysign(min(abs(z_ref), abs(z_spot)), z_ref)
    else:
        z_cons = 0.5 * (z_ref + z_spot)

    m = 0.5 * (float(a) + float(b))
    spread = float(a) - float(b)
    skew = (float(qb) - float(qa)) / (float(qb) + float(qa))
    log_depth = math.log1p(min(1e6, float(qa) * float(a) + float(qb) * float(b)))

    t4_p = _t4_cdf(z_cons * _SCALE_T4)
    g_p = _gauss_cdf(z_ref)

    p60 = [d * (v - float(target)) for v in refs[:13]]
    n_cross = sum((x > 0.0) != (y > 0.0) for x, y in zip(p60, p60[1:]))
    above_ratio = sum(x > 0.0 for x in p60) / 13.0
    tot_abs_60 = max(0.01, sum(abs(x) for x in deltas[:12]))
    eff_60 = (p60[0] - p60[-1]) / tot_abs_60
    retrace_60 = (max(p60) - dist_ref) / (vol * math.sqrt(60.0))
    max_jump = max(abs(x) for x in deltas) / (vol * math.sqrt(5.0))

    m5 = _clip(d * (refs[0] - refs[1]) / (vol * math.sqrt(5.0)), -5.0, 5.0)
    m15 = _clip(d * (refs[0] - refs[3]) / (vol * math.sqrt(15.0)), -5.0, 5.0)
    m30 = _clip(d * (refs[0] - refs[6]) / (vol * math.sqrt(30.0)), -5.0, 5.0)
    m60 = _clip(d * (refs[0] - refs[12]) / (vol * math.sqrt(60.0)), -5.0, 5.0)

    spot_lead = _clip(d * (spots[0] - refs[1] - baseline) / (vol * math.sqrt(5.0)), -5.0, 5.0)
    spot_mom10 = _clip(d * (spots[0] - spots[2]) / (vol * math.sqrt(10.0)), -5.0, 5.0)

    ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    ofi_30 = book.order_flow_imbalance(side, window_seconds=30, normalized=True)
    ofi_10 = float(ofi_10) if _finite(ofi_10) else 0.0
    ofi_30 = float(ofi_30) if _finite(ofi_30) else 0.0

    snaps10 = book.snapshots(10)
    if snaps10:
        old_feat = snaps10[0][1]
        oa = old_feat.get(side + "_ask")
        ob = old_feat.get(side + "_bid")
        if _finite(oa) and _finite(ob):
            book_move_10 = m - 0.5 * (float(oa) + float(ob))
        else:
            book_move_10 = 0.0
    else:
        book_move_10 = 0.0

    st = (c.get("round") or {}).get("start")
    hr = int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else 12
    is_ae = 1.0 if 8 <= hr < 21 else 0.0

    vec = (
        m, _logit(m), float(tau) / 300.0, spread, skew, log_depth,
        float(cost) - m, z_ref, z_spot, z_cons,
        t4_p - m, g_p - m, math.log1p(vol),
        _clip(vol15 / vol, 0.0, 6.0), _clip(vol30 / vol, 0.0, 6.0),
        m5, m15, m30, m60,
        eff_60, above_ratio, n_cross / 12.0, _clip(retrace_60, -2.0, 6.0),
        _clip(max_jump, 0.0, 10.0), spot_lead, spot_mom10,
        _clip(ofi_10, -2.0, 2.0), _clip(ofi_30, -2.0, 2.0),
        _clip(book_move_10, -0.5, 0.5), is_ae,
    )
    if len(vec) != len(COLUMNS) or not all(map(_finite, vec)):
        return None
    return vec, float(a), float(b), float(cost)

def eval_model(model, x):
    kind = model["kind"]
    if kind == "logit":
        return _sigmoid(model["intercept"] + sum(xi * wi for xi, wi in zip(x, model["w"])))
    if kind == "ridge":
        return model["intercept"] + sum(xi * wi for xi, wi in zip(x, model["w"]))
    if kind in ("gbdt_clf", "gbdt_clf_mid"):
        total = _logit(x[0]) if kind == "gbdt_clf_mid" else model["init"]
        lr = model["lr"]
        for root in model["forest"]:
            node = root
            while isinstance(node, list):
                node = node[2] if x[node[0]] <= node[1] else node[3]
            total += lr * node
        return _sigmoid(total)
    if kind == "blend":
        vals = [eval_model(m, x) for m in model["models"]]
        mean = sum(vals) / len(vals)
        return mean
    raise ValueError("未知模型类型: " + str(kind))

def eval_ensemble(model, x):
    if model["kind"] == "blend":
        vals = [eval_model(m, x) for m in model["models"]]
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        return mean, math.sqrt(var)
    return eval_model(model, x), 0.0

def setup(root, name, version, json_name, json_sha, cfg):
    raw = (root / json_name).read_bytes()
    if hashlib.sha256(raw).hexdigest() != json_sha:
        raise ValueError(name + " 模型校验失败")
    pack = json.loads(raw)
    if pack.get("columns") != list(COLUMNS):
        raise ValueError("特征列不匹配")
    banks = pack["banks"]
    if not banks or not all(b["last_end"] <= b["start"] - 600 for b in banks):
        raise ValueError("Walk-Forward 隔离窗口校验失败")

    task = cfg["task"]
    horizon = int(cfg.get("horizon", 0))
    entry_start = int(cfg.get("entry_start", 165))
    entry_end = min(265, int(cfg.get("entry_end", 256)))
    min_ask = float(cfg.get("min_ask", 0.48))
    max_ask = float(cfg.get("max_ask", 0.82))
    thr = float(cfg["threshold"])
    penalty = float(cfg.get("penalty", 0.0))
    min_stake = max(1.0, float(cfg.get("min_stake", 1.0)))
    max_stake = min(4.0, float(cfg.get("max_stake", 4.0)))
    kelly_fraction = float(cfg.get("kelly_fraction", 0.25))
    kelly_bankroll = float(cfg.get("kelly_bankroll", 40.0))
    dynamic = bool(cfg.get("dynamic", True))
    buf = float(cfg.get("daily_safety_buffer", 0.5))

    profile = dict(
        name=name,
        series="F",
        version=version,
        category="短线价差" if horizon else "趋势/路径",
        source_family="ML_WF_" + task,
        mode="momentum" if horizon else "late_hold",
        stake=float(cfg.get("stake", 2.0)),
        min_stake=min_stake,
        max_stake=max_stake,
        kelly_fraction=kelly_fraction,
        kelly_bankroll=kelly_bankroll,
        daily_safety_buffer=buf,
        depth_multiplier=1.4,
        entry_start=entry_start,
        entry_end=entry_end,
        lookback=10,
        trend_lookback=120,
        continuous_lookback_seconds=120,
        min_clean_rounds=0,
        min_speed=0.0,
        min_impulse=0.0,
        min_distance=0.0,
        min_entry_ask=min_ask,
        max_entry_ask=max_ask,
        max_spread=0.03000001,
        tp=None,
        stop_loss=None,
        exit_remaining=5 if horizon else 0,
        flip_multiple=0.0,
        flip_min_impulse=9999.0,
        allow_reentry=False,
        research_model=True,
        model_sha256=json_sha,
        validation_status="8折扩展Walk-Forward校验",
        evaluation_start=banks[0]["start"],
        engine_revision="F-WF-" + version,
    )

    def decide(context):
        c = context
        if c.get("position") or not (c.get("data_quality") or {}).get("ready"):
            return None
        rid = (c.get("round") or {}).get("start")
        el = c.get("elapsed")
        rem = c.get("remaining")
        if not _finite(rid) or rid < banks[0]["start"] or not _finite(el) or not _finite(rem):
            return None
        if float(rem) < 35.0:
            return None
        sec = int(el)
        if sec not in TICKS or not (entry_start <= el <= entry_end):
            return None

        session = (c.get("state") or {}).get("session")
        if session is not None and session.get("_mlwf_sent") == (rid, sec):
            return None
        bank = next((b for b in reversed(banks) if b["start"] <= rid), None)
        if bank is None:
            return None

        acct = c.get("account") or {}
        avail = acct.get("available_cash")
        max_ord = acct.get("max_order_usdt")
        rem_risk = acct.get("daily_remaining_risk")
        if not _finite(avail) or avail < min_stake:
            return None
        if max_ord is not None and (not _finite(max_ord) or max_ord < min_stake):
            return None
        if rem_risk is not None and (not _finite(rem_risk) or rem_risk - buf < min_stake):
            return None

        best = None
        for side in ("up", "down"):
            res = compute_vector(c, side)
            if res is None:
                continue
            vec, ask, bid, cost = res
            if not (min_ask <= ask <= max_ask):
                continue
            if task == "F" and vec[7] <= 0.0:
                continue
            pred, sd = eval_ensemble(bank["model"], vec)
            edge = pred if horizon else (pred - cost - penalty * sd)
            if not _finite(edge) or edge < thr:
                continue
            qa = float(c[side + "_ask_size"])
            qb = float(c[side + "_bid_size"])
            limits = [avail, max_stake]
            if _finite(max_ord):
                limits.append(float(max_ord))
            if _finite(rem_risk):
                limits.append(max(0.0, float(rem_risk) - buf))
            limits.append(qa * ask / 1.4)
            if horizon:
                limits.append(qb * cost / 1.4)
            kelly_f = kelly_fraction * max(0.0, edge) / max(0.08, 1.0 - cost)
            desired = max(min_stake, min(max_stake, kelly_f * kelly_bankroll))
            amt = math.floor((min(desired, *limits) + 1e-9) * 100.0) / 100.0
            if amt < min_stake:
                continue
            if horizon and _finite(c.get("remaining")) and float(c["remaining"]) <= horizon + 5.0:
                continue
            if best is None or edge > best[0]:
                meta = dict(edge=round(edge, 6), pred=round(pred, 6), sd=round(sd, 6),
                            kelly_f=round(kelly_f, 4), unified_kelly=True,
                            decision_second=sec, horizon=horizon, model_from=bank["start"])
                best = (edge, dict(side=side, amount=amt, hold_to_settlement=not horizon,
                                   reason=f"{name}_edge={edge:+.3f}_ask={ask:.2f}", metadata=meta))
        if best is None:
            return None
        if session is not None:
            session["_mlwf_sent"] = (rid, sec)
        return best[1]

    def should_exit(context):
        if not horizon:
            return None
        pos = context.get("position") or {}
        t0 = (pos.get("metadata") or {}).get("decision_second", pos.get("entry_elapsed", context.get("entry_elapsed")))
        el = context.get("elapsed")
        if _finite(t0) and _finite(el) and int(el) >= int(t0) + horizon:
            return {"action": "sell", "reason": f"MLWF_{horizon}s_exit"}
        return None

    return profile, decide, (should_exit if horizon else None)
