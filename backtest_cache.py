# -*- coding: utf-8 -*-
"""Sidecar read-only cache for immutable settled historical backtest rounds."""
from __future__ import annotations

import array
import concurrent.futures
import hashlib
import json
import math
import multiprocessing
import os
import pickle
import sqlite3
import struct
import time
import zlib
from pathlib import Path

import numpy as np

from execution_model import market_status_allows_trading

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - optional fast path
    _orjson = None


CACHE_VERSION = 1
_INF = float("inf")
_HEADER_STRUCT = struct.Struct("<IIQQ")  # M (ob count), K (ofi count), statuses_len, fees_len
_MIN_IMMUTABLE_AGE_SECONDS = 600.0
_CACHE_CHUNK_SIZE = 8
_POOL_THRESHOLD = 8


def fast_json_loads(raw_bytes):
    """Decode UTF-8 JSON bytes using orjson when available, falling back to stdlib."""
    if _orjson is not None:
        try:
            return _orjson.loads(raw_bytes)
        except ValueError:
            pass
    return json.loads(raw_bytes)


def unpack_blob(blob):
    """Decompress and decode one recorded zlib-compressed JSON payload."""
    return fast_json_loads(zlib.decompress(blob))


def extract_top_of_book(book_dict, precision, yes_up):
    """Extract (order_count, up_bid, up_bid_size, up_ask, up_ask_size,
    down_bid, down_bid_size, down_ask, down_ask_size) matching market_features().
    """
    if not isinstance(book_dict, dict):
        return (None, None, None, None, None, None, None, None, None)

    order_count = book_dict.get("orderCount")

    def _best(levels, want_max):
        if not levels:
            return None, None
        chosen_p = -1.0 if want_max else 2.0
        chosen_q = 0.0
        found = False
        for item in levels:
            if len(item) < 2:
                continue
            p = item[0]
            q = item[1]
            if (type(p) is float or type(p) is int) and (type(q) is float or type(q) is int):
                pf = float(p)
                qf = float(q)
            else:
                try:
                    if isinstance(p, bool) or isinstance(q, bool):
                        continue
                    pf = float(p)
                    qf = float(q)
                except (TypeError, ValueError):
                    continue
            if 0.0 < pf <= 1.0 and 0.0 < qf < _INF:
                if not found or (pf > chosen_p if want_max else pf < chosen_p):
                    chosen_p = pf
                    chosen_q = qf
                    found = True
        return (chosen_p, chosen_q) if found else (None, None)

    raw_bid_p, raw_bid_q = _best(book_dict.get("bids"), True)
    raw_ask_p, raw_ask_q = _best(book_dict.get("asks"), False)

    comp_bid = round(1.0 - raw_ask_p, precision) if raw_ask_p is not None else None
    comp_ask = round(1.0 - raw_bid_p, precision) if raw_bid_p is not None else None

    if yes_up:
        return (
            order_count,
            raw_bid_p,
            raw_bid_q,
            raw_ask_p,
            raw_ask_q,
            comp_bid,
            raw_ask_q,
            comp_ask,
            raw_bid_q,
        )
    return (
        order_count,
        comp_bid,
        raw_ask_q,
        comp_ask,
        raw_bid_q,
        raw_bid_p,
        raw_bid_q,
        raw_ask_p,
        raw_ask_q,
    )


def top_tuple_to_dict(vals):
    """Convert extract_top_of_book tuple into the exact 9-key market_features dict."""
    return {
        "order_count": vals[0],
        "up_bid": vals[1],
        "up_bid_size": vals[2],
        "up_ask": vals[3],
        "up_ask_size": vals[4],
        "down_bid": vals[5],
        "down_bid_size": vals[6],
        "down_ask": vals[7],
        "down_ask_size": vals[8],
    }


def default_cache_path():
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local" / "share"))) / "BTCReplay"
    return base / f"backtest_cache_v{CACHE_VERSION}.sqlite"


def db_key_for(db_path):
    resolved = str(Path(db_path).expanduser().resolve())
    return resolved.lower() if os.name == "nt" else resolved


def _init_cache_schema(conn):
    if conn.execute("PRAGMA page_count").fetchone()[0] == 0:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS round_cache (
            db_key TEXT NOT NULL,
            round_id TEXT NOT NULL,
            market_id INTEGER NOT NULL,
            start_ms INTEGER NOT NULL,
            end_ms INTEGER NOT NULL,
            precision INTEGER NOT NULL,
            yes_up INTEGER NOT NULL,
            cache_version INTEGER NOT NULL,
            frame_count INTEGER NOT NULL,
            max_frame_id INTEGER NOT NULL,
            fee_count INTEGER NOT NULL,
            max_fee_id INTEGER NOT NULL,
            payload BLOB NOT NULL,
            PRIMARY KEY (db_key, round_id, market_id, start_ms, end_ms, precision, yes_up, cache_version)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coverage_cache (
            db_key TEXT NOT NULL,
            round_id TEXT NOT NULL,
            cache_version INTEGER NOT NULL,
            cov_config_hash TEXT NOT NULL,
            round_token TEXT NOT NULL,
            coverage_json TEXT NOT NULL,
            PRIMARY KEY (db_key, round_id, cache_version)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS strategy_checkpoints (
            db_key TEXT NOT NULL,
            strategy_name TEXT NOT NULL,
            cache_version INTEGER NOT NULL,
            run_key TEXT NOT NULL,
            prefix_len INTEGER NOT NULL,
            prefix_hash TEXT NOT NULL,
            updated_ms INTEGER NOT NULL,
            state_blob BLOB NOT NULL,
            PRIMARY KEY (db_key, strategy_name, cache_version)
        )
        """
    )


def _round_fingerprint(db, market_id, end_ms):
    f_cnt, f_max = db.execute(
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM frames WHERE market_id=? AND recv_ms<?",
        (market_id, end_ms),
    ).fetchone()
    h_cnt, h_max = db.execute(
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM fee_history WHERE market_id=? AND recv_ms<?",
        (market_id, end_ms),
    ).fetchone()
    return (int(f_cnt), int(f_max), int(h_cnt), int(h_max))


def _pack_round_payload(book_times, book_ids, valid_mask, order_counts, top8, ofi_pos, ofi_uv, ofi_ud, ofi_dv, ofi_dd, statuses, fees):
    m = len(book_times)
    k = len(ofi_pos)
    st_bytes = json.dumps(statuses, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fee_bytes = json.dumps(fees, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    arr_bt = np.asarray(book_times, dtype=np.int64)
    arr_bi = np.asarray(book_ids, dtype=np.int64)
    arr_vm = np.asarray(valid_mask, dtype=np.uint8)
    arr_oc = np.asarray(order_counts, dtype=np.int64)
    arr_t8 = np.asarray(top8, dtype=np.float64)
    arr_pos = np.asarray(ofi_pos, dtype=np.int32)
    arr_uv = np.asarray(ofi_uv, dtype=np.float64)
    arr_ud = np.asarray(ofi_ud, dtype=np.float64)
    arr_dv = np.asarray(ofi_dv, dtype=np.float64)
    arr_dd = np.asarray(ofi_dd, dtype=np.float64)

    header = _HEADER_STRUCT.pack(m, k, len(st_bytes), len(fee_bytes))
    raw = b"".join(
        (
            header,
            arr_bt.tobytes(),
            arr_bi.tobytes(),
            arr_vm.tobytes(),
            arr_oc.tobytes(),
            arr_t8.tobytes(),
            arr_pos.tobytes(),
            arr_uv.tobytes(),
            arr_ud.tobytes(),
            arr_dv.tobytes(),
            arr_dd.tobytes(),
            st_bytes,
            fee_bytes,
        )
    )
    return zlib.compress(raw, level=1)


class CachedRound:
    """Decoded cached round data with zero per-frame dict allocations until queried."""

    __slots__ = (
        "book_times",
        "book_frame_ids",
        "valid_mask",
        "order_counts",
        "top8",
        "ofi_prefix",
        "statuses",
        "fees",
        "_n",
    )

    def __init__(self, book_times, book_frame_ids, valid_mask, order_counts, top8, ofi_prefix, statuses, fees):
        self.book_times = book_times
        self.book_frame_ids = book_frame_ids
        self.valid_mask = valid_mask
        self.order_counts = order_counts
        self.top8 = top8
        self.ofi_prefix = ofi_prefix
        self.statuses = statuses
        self.fees = fees
        self._n = len(book_times)

    def feature_dict(self, idx):
        if idx < 0 or idx >= self._n or not self.valid_mask[idx]:
            return None
        oc = int(self.order_counts[idx])
        order_count = None if oc < 0 else oc
        base = idx * 8
        t8 = self.top8
        v0 = t8[base]
        v1 = t8[base + 1]
        v2 = t8[base + 2]
        v3 = t8[base + 3]
        v4 = t8[base + 4]
        v5 = t8[base + 5]
        v6 = t8[base + 6]
        v7 = t8[base + 7]
        return {
            "order_count": order_count,
            "up_bid": None if math.isnan(v0) else v0,
            "up_bid_size": None if math.isnan(v1) else v1,
            "up_ask": None if math.isnan(v2) else v2,
            "up_ask_size": None if math.isnan(v3) else v3,
            "down_bid": None if math.isnan(v4) else v4,
            "down_bid_size": None if math.isnan(v5) else v5,
            "down_ask": None if math.isnan(v6) else v6,
            "down_ask_size": None if math.isnan(v7) else v7,
        }

    def top_side(self, idx, side, is_buy):
        """Return (price, size) for (side, is_buy) without allocating a dict."""
        if idx < 0 or idx >= self._n or not self.valid_mask[idx]:
            return None, None
        if side == "up":
            off = 2 if is_buy else 0
        else:
            off = 6 if is_buy else 4
        base = idx * 8 + off
        p = self.top8[base]
        q = self.top8[base + 1]
        if math.isnan(p) or math.isnan(q):
            return None, None
        return p, q


def decode_round_payload(payload_blob):
    """Unpack one cached round payload into memoryviews/arrays."""
    raw = memoryview(zlib.decompress(payload_blob))
    m, k, st_len, fee_len = _HEADER_STRUCT.unpack_from(raw, 0)
    pos = _HEADER_STRUCT.size

    def _slice(nbytes):
        nonlocal pos
        s = raw[pos : pos + nbytes]
        pos += nbytes
        return s

    book_times = array.array("q")
    if m:
        book_times.frombytes(_slice(m * 8))
    book_frame_ids = array.array("q")
    if m:
        book_frame_ids.frombytes(_slice(m * 8))
    valid_mask = bytes(_slice(m))
    order_counts = array.array("q")
    if m:
        order_counts.frombytes(_slice(m * 8))
    top8 = array.array("d")
    if m:
        top8.frombytes(_slice(m * 8 * 8))

    ofi_pos = array.array("i")
    ofi_uv = array.array("d")
    ofi_ud = array.array("d")
    ofi_dv = array.array("d")
    ofi_dd = array.array("d")
    if k:
        ofi_pos.frombytes(_slice(k * 4))
        ofi_uv.frombytes(_slice(k * 8))
        ofi_ud.frombytes(_slice(k * 8))
        ofi_dv.frombytes(_slice(k * 8))
        ofi_dd.frombytes(_slice(k * 8))

    st_bytes = bytes(_slice(st_len))
    fee_bytes = bytes(_slice(fee_len))
    statuses_raw = fast_json_loads(st_bytes)
    statuses = [[(int(t), str(v)) for t, v in evs] for evs in statuses_raw]
    fees = [(int(t), float(v)) for t, v in fast_json_loads(fee_bytes)]

    return CachedRound(
        book_times=book_times,
        book_frame_ids=book_frame_ids,
        valid_mask=valid_mask,
        order_counts=order_counts,
        top8=top8,
        ofi_prefix=(ofi_pos, ofi_uv, ofi_ud, ofi_dv, ofi_dd),
        statuses=statuses,
        fees=fees,
    )


def build_round_payload(db, spec):
    """Read one settled round from source DB (RO) and compute its cached payload."""
    _rid, mid, start_ms, end_ms, precision, yes_up = spec
    ob_topic = f"predictOrderbook/{mid}"
    ts_topic = f"predictTradingStatus/{mid}"
    ms_topic = f"predictMarketStatus/{mid}"

    ob_rows = []
    before = db.execute(
        "SELECT id, recv_ms, payload FROM frames WHERE topic=? AND market_id=? AND recv_ms<? ORDER BY recv_ms DESC, id DESC LIMIT 1",
        (ob_topic, mid, start_ms),
    ).fetchone()
    if before:
        ob_rows.append((int(before[0]), int(before[1]), before[2]))

    ts_rows = [
        (int(r[0]), r[1])
        for r in db.execute(
            "SELECT recv_ms, payload FROM frames WHERE topic=? AND market_id=? AND recv_ms<? ORDER BY recv_ms DESC, id DESC LIMIT 1",
            (ts_topic, mid, start_ms),
        )
    ]
    ms_rows = [
        (int(r[0]), r[1])
        for r in db.execute(
            "SELECT recv_ms, payload FROM frames WHERE topic=? AND market_id=? AND recv_ms<? ORDER BY recv_ms DESC, id DESC LIMIT 1",
            (ms_topic, mid, start_ms),
        )
    ]

    for fid, t, topic, blob in db.execute(
        "SELECT id, recv_ms, topic, payload FROM frames WHERE market_id=? AND recv_ms>=? AND recv_ms<? ORDER BY recv_ms, id",
        (mid, start_ms, end_ms),
    ):
        if topic == ob_topic:
            ob_rows.append((int(fid), int(t), blob))
        elif topic == ts_topic:
            ts_rows.append((int(t), blob))
        elif topic == ms_topic:
            ms_rows.append((int(t), blob))

    f_before = db.execute(
        "SELECT recv_ms, fee_bps FROM fee_history WHERE market_id=? AND recv_ms<? ORDER BY recv_ms DESC, id DESC LIMIT 1",
        (mid, start_ms),
    ).fetchone()
    f_rows = ([f_before] if f_before else []) + list(
        db.execute(
            "SELECT recv_ms, fee_bps FROM fee_history WHERE market_id=? AND recv_ms>=? AND recv_ms<? ORDER BY recv_ms, id",
            (mid, start_ms, end_ms),
        )
    )
    fees = [(int(row[0]), float(row[1])) for row in f_rows]

    statuses = []
    for rows in (ts_rows, ms_rows):
        events = []
        for t, blob in rows:
            d = unpack_blob(blob).get("data")
            v = d.get("tradingStatus", d.get("status")) if isinstance(d, dict) else d
            if v:
                events.append((int(t), str(v).upper()))
        events.sort()
        statuses.append(events)

    m = len(ob_rows)
    book_times = [0] * m
    book_ids = [0] * m
    valid_mask = [0] * m
    order_counts = [-1] * m
    nan = float("nan")
    top8 = np.full((m, 8), nan, dtype=np.float64)

    ofi_pos = []
    ofi_uv = []
    ofi_ud = []
    ofi_dv = []
    ofi_dd = []
    uv = ud = dv = dd = 0.0
    prev = None
    yes_flag = bool(yes_up)
    prec = int(precision)

    for idx, (fid, recv_ms, blob) in enumerate(ob_rows):
        book_ids[idx] = fid
        book_times[idx] = recv_ms
        data = unpack_blob(blob).get("data")
        if not isinstance(data, dict):
            continue
        valid_mask[idx] = 1
        oc, ub, ubs, ua, uas, db_, dbs, da, das = extract_top_of_book(data, prec, yes_flag)
        if oc is not None and not isinstance(oc, bool):
            try:
                order_counts[idx] = int(oc)
            except (TypeError, ValueError):
                order_counts[idx] = -1
        top8[idx, 0] = nan if ub is None else ub
        top8[idx, 1] = nan if ubs is None else ubs
        top8[idx, 2] = nan if ua is None else ua
        top8[idx, 3] = nan if uas is None else uas
        top8[idx, 4] = nan if db_ is None else db_
        top8[idx, 5] = nan if dbs is None else dbs
        top8[idx, 6] = nan if da is None else da
        top8[idx, 7] = nan if das is None else das

        curr = (ub, ubs, ua, uas, db_, dbs, da, das)
        ofi_pos.append(idx)
        if prev is not None:
            pb, pbs, pa, pas, pdb, pdbs, pda, pdas = prev
            if pb is not None and ub is not None and pa is not None and ua is not None:
                qb0 = pbs or 0.0
                qb1 = ubs or 0.0
                qa0 = pas or 0.0
                qa1 = uas or 0.0
                uv += (qb1 if ub >= pb else 0.0) - (qb0 if ub <= pb else 0.0)
                uv -= (qa1 if ua <= pa else 0.0) - (qa0 if ua >= pa else 0.0)
                ud += (qb0 + qb1 + qa0 + qa1) * 0.25
            if pdb is not None and db_ is not None and pda is not None and da is not None:
                qb0 = pdbs or 0.0
                qb1 = dbs or 0.0
                qa0 = pdas or 0.0
                qa1 = das or 0.0
                dv += (qb1 if db_ >= pdb else 0.0) - (qb0 if db_ <= pdb else 0.0)
                dv -= (qa1 if da <= pda else 0.0) - (qa0 if da >= pda else 0.0)
                dd += (qb0 + qb1 + qa0 + qa1) * 0.25
        ofi_uv.append(uv)
        ofi_ud.append(ud)
        ofi_dv.append(dv)
        ofi_dd.append(dd)
        prev = curr

    return _pack_round_payload(
        book_times, book_ids, valid_mask, order_counts, top8, ofi_pos, ofi_uv, ofi_ud, ofi_dv, ofi_dd, statuses, fees
    )


def _build_cache_chunk(args):
    db_uri, specs = args
    db = sqlite3.connect(db_uri, uri=True, timeout=20)
    try:
        db.execute("BEGIN")
        return [(spec, build_round_payload(db, spec)) for spec in specs]
    finally:
        db.close()


def _round_cache_key_values(db_key, r):
    yes_name = str(r.get("yes_name") or "").lower()
    if yes_name not in ("up", "down", "涨", "跌", "上涨", "下跌"):
        return None
    yes_up = 1 if yes_name in ("up", "涨", "上涨") else 0
    prec = int(r.get("_precision", 4))
    return (
        db_key,
        str(r["id"]),
        int(r["market_id"]),
        int(round(float(r["start"]) * 1000)),
        int(round(float(r["end"]) * 1000)),
        prec,
        yes_up,
        CACHE_VERSION,
    )


def ensure_round_cache(db_path, rounds, config, db=None, workers=1, checkpoint=None, progress=None):
    """Ensure settled immutable rounds exist in the sidecar SQLite cache.

    Returns (cache_path_str_or_None, set_of_cached_round_ids, round_fingerprints).
    """
    if config.get("_disable_round_cache"):
        return None, set(), {}

    cache_path = Path(config.get("_cache_path") or default_cache_path())
    min_age = float(config.get("_cache_min_age_seconds", _MIN_IMMUTABLE_AGE_SECONDS))
    cutoff_ms = (time.time() - min_age) * 1000.0
    key = db_key_for(db_path)

    eligible = []
    for r in rounds:
        if r.get("final") is None:
            continue
        end_ms = int(round(float(r["end"]) * 1000))
        if end_ms >= cutoff_ms:
            continue
        key_vals = _round_cache_key_values(key, r)
        if key_vals is not None:
            eligible.append((r, key_vals))

    if not eligible:
        return None, set(), {}

    own_db = False
    if db is None:
        db = sqlite3.connect(Path(db_path).expanduser().resolve().as_uri() + "?mode=ro", uri=True, timeout=20)
        db.execute("BEGIN")
        own_db = True

    try:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_conn = sqlite3.connect(str(cache_path), timeout=20)
            cache_conn.execute("PRAGMA journal_mode=DELETE")
            cache_conn.execute("PRAGMA synchronous=NORMAL")
            _init_cache_schema(cache_conn)
        except (OSError, sqlite3.Error):
            return None, set(), {}

        try:
            existing = {}
            for row in cache_conn.execute(
                """
                SELECT round_id, market_id, start_ms, end_ms, precision, yes_up,
                       frame_count, max_frame_id, fee_count, max_fee_id
                FROM round_cache
                WHERE db_key=? AND cache_version=?
                """,
                (key, CACHE_VERSION),
            ):
                existing[(row[0], int(row[1]), int(row[2]), int(row[3]), int(row[4]), int(row[5]))] = (
                    int(row[6]),
                    int(row[7]),
                    int(row[8]),
                    int(row[9]),
                )

            cached_ids = set()
            round_fingerprints = {}
            missing = []
            last_emit = 0.0
            total_el = len(eligible)
            for idx, (_r, kv) in enumerate(eligible, 1):
                if checkpoint and (idx == 1 or idx % 32 == 0):
                    checkpoint()
                rid, mid, start_ms, end_ms, prec, yes_up = kv[1], kv[2], kv[3], kv[4], kv[5], kv[6]
                fp = _round_fingerprint(db, mid, end_ms)
                round_fingerprints[rid] = fp
                subkey = (rid, mid, start_ms, end_ms, prec, yes_up)
                if existing.get(subkey) == fp:
                    cached_ids.add(rid)
                else:
                    missing.append(((rid, mid, start_ms, end_ms, prec, yes_up), fp))
                now = time.monotonic()
                if progress and (idx == total_el or now - last_emit >= 0.4):
                    last_emit = now
                    progress(f"正在校验历史盘口缓存 {idx} / {total_el} 局")

            if missing:
                db_uri = Path(db_path).expanduser().resolve().as_uri() + "?mode=ro"
                total_miss = len(missing)
                fp_by_spec = {spec: fp for spec, fp in missing}
                specs = [spec for spec, _ in missing]
                use_pool = (
                    total_miss >= _POOL_THRESHOLD
                    and config.get("parallel_backtest", True)
                )
                cpu = os.cpu_count() or 4
                pool_workers = min(
                    max(1, total_miss // 4),
                    max(1, int(workers) if workers and workers > 1 else min(8, max(1, cpu // 2))),
                )
                insert_sql = """
                    INSERT OR REPLACE INTO round_cache(
                        db_key, round_id, market_id, start_ms, end_ms, precision, yes_up,
                        cache_version, frame_count, max_frame_id, fee_count, max_fee_id, payload
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """
                done_miss = 0
                pending_writes = 0
                last_emit = 0.0

                if use_pool and pool_workers > 1:
                    chunks = [specs[i : i + _CACHE_CHUNK_SIZE] for i in range(0, len(specs), _CACHE_CHUNK_SIZE)]
                    mp_ctx = multiprocessing.get_context("spawn")
                    with concurrent.futures.ProcessPoolExecutor(max_workers=pool_workers, mp_context=mp_ctx) as pool:
                        futs = [pool.submit(_build_cache_chunk, (db_uri, ch)) for ch in chunks]
                        try:
                            pending = set(futs)
                            while pending:
                                if checkpoint:
                                    checkpoint()
                                done_set, pending = concurrent.futures.wait(
                                    pending, timeout=0.08, return_when=concurrent.futures.FIRST_COMPLETED
                                )
                                for fut in done_set:
                                    rows_out = fut.result()
                                    for spec, payload_blob in rows_out:
                                        rid, mid, start_ms, end_ms, prec, yes_up = spec
                                        fc, mfi, hfc, mhfi = fp_by_spec[spec]
                                        cache_conn.execute(
                                            insert_sql,
                                            (key, rid, mid, start_ms, end_ms, prec, yes_up, CACHE_VERSION, fc, mfi, hfc, mhfi, payload_blob),
                                        )
                                        cached_ids.add(rid)
                                        done_miss += 1
                                        pending_writes += 1
                                if pending_writes >= 32:
                                    cache_conn.commit()
                                    pending_writes = 0
                                now = time.monotonic()
                                if progress and (not pending or now - last_emit >= 0.4):
                                    last_emit = now
                                    progress(f"正在建立历史盘口缓存 {done_miss} / {total_miss} 局")
                        except BaseException:
                            for fut in futs:
                                fut.cancel()
                            raise
                else:
                    for spec in specs:
                        if checkpoint:
                            checkpoint()
                        payload_blob = build_round_payload(db, spec)
                        rid, mid, start_ms, end_ms, prec, yes_up = spec
                        fc, mfi, hfc, mhfi = fp_by_spec[spec]
                        cache_conn.execute(
                            insert_sql,
                            (key, rid, mid, start_ms, end_ms, prec, yes_up, CACHE_VERSION, fc, mfi, hfc, mhfi, payload_blob),
                        )
                        cached_ids.add(rid)
                        done_miss += 1
                        pending_writes += 1
                        if pending_writes >= 32:
                            cache_conn.commit()
                            pending_writes = 0
                        now = time.monotonic()
                        if progress and (done_miss == total_miss or now - last_emit >= 0.4):
                            last_emit = now
                            progress(f"正在建立历史盘口缓存 {done_miss} / {total_miss} 局")

                cache_conn.commit()

            return str(cache_path), cached_ids, round_fingerprints
        except (OSError, sqlite3.Error):
            return None, set(), {}
        finally:
            try:
                cache_conn.close()
            except sqlite3.Error:
                pass
    finally:
        if own_db:
            db.close()


def open_cache_ro(cache_path):
    """Open sidecar cache SQLite database in strict read-only mode."""
    if not cache_path:
        return None
    p = Path(cache_path)
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=20)
        return conn
    except (OSError, sqlite3.Error):
        return None


def load_cached_round(cache_conn, db_key, r):
    """Fetch and decode one round from cache_conn; returns CachedRound or None."""
    if cache_conn is None or not db_key:
        return None
    kv = _round_cache_key_values(db_key, r)
    if kv is None:
        return None
    try:
        row = cache_conn.execute(
            """
            SELECT payload FROM round_cache
            WHERE db_key=? AND round_id=? AND market_id=? AND start_ms=? AND end_ms=?
              AND precision=? AND yes_up=? AND cache_version=?
            LIMIT 1
            """,
            kv,
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    return decode_round_payload(row[0])


def _canonical_sha256(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def aux_folder_signature(strategy_folder):
    """Fingerprint shared helper scripts and model artifacts in strategy_folder."""
    if not strategy_folder:
        return ""
    root = Path(strategy_folder)
    if not root.is_dir():
        return ""
    items = []
    try:
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            name = entry.name
            if name == "__pycache__":
                continue
            if entry.is_file() and name.startswith("_"):
                st = entry.stat()
                items.append((name, st.st_size, st.st_mtime_ns))
            elif entry.is_dir() and name.startswith("_"):
                for sub in sorted(entry.rglob("*"), key=lambda p: p.as_posix()):
                    if "__pycache__" in sub.parts or not sub.is_file():
                        continue
                    st = sub.stat()
                    items.append((sub.relative_to(root).as_posix(), st.st_size, st.st_mtime_ns))
    except OSError:
        return ""
    return _canonical_sha256(items)


def coverage_config_hash(config):
    return _canonical_sha256(
        {
            "coverage_mode": config.get("coverage_mode", "strict"),
            "signal_max_age_seconds": config.get("signal_max_age_seconds"),
            "fee_bps_override": config.get("fee_bps_override"),
            "data_quality_revision": config.get("data_quality_revision"),
        }
    )


def build_round_tokens_and_prefixes(rounds, spans, round_fingerprints, samples_mv=None):
    """Compute per-round immutable tokens and rolling prefix SHA-256 hashes."""
    tokens = []
    prefixes = []
    prev = ""
    lookback_sig = ""
    if samples_mv is not None and rounds:
        first_spans = spans.get(str(rounds[0]["id"]), ())
        if first_spans:
            first_lo = first_spans[0][0]
            if first_lo > 0:
                lookback_sig = hashlib.sha256(samples_mv[: first_lo * 72]).hexdigest()
    for idx, r in enumerate(rounds):
        rid = str(r["id"])
        r_spans = spans.get(rid, ())
        sample_cnt = sum(hi - lo for lo, hi in r_spans)
        if samples_mv is not None and r_spans:
            hs = hashlib.sha256()
            for lo, hi in r_spans:
                hs.update(samples_mv[lo * 72 : hi * 72])
            sample_sig = hs.hexdigest()
        else:
            sample_sig = sample_cnt
        fp = round_fingerprints.get(rid)
        tok = _canonical_sha256(
            [
                rid,
                int(round(float(r["start"]) * 1000)),
                int(round(float(r["end"]) * 1000)),
                int(r["market_id"]),
                r.get("target"),
                r.get("final"),
                r.get("yes_name"),
                int(r.get("_precision", 4)),
                int(r.get("_speed_bump_ms", 0)),
                list(fp) if fp is not None else None,
                sample_sig,
                lookback_sig if idx == 0 else "",
            ]
        )
        tokens.append(tok)
        prev = hashlib.sha256((prev + "|" + tok).encode("ascii")).hexdigest()
        prefixes.append(prev)
    return tokens, prefixes


def strategy_run_key(db_key, config, profile, first_round_token, aux_sig):
    strat_sig = profile.get("_source_sha256")
    if not strat_sig:
        strat_sig = _canonical_sha256({k: v for k, v in profile.items() if not str(k).startswith("_")})
    return _canonical_sha256(
        {
            "db_key": db_key,
            "strategy": profile["name"],
            "strat_sig": strat_sig,
            "aux_sig": aux_sig,
            "first_round_token": first_round_token,
            "safety_sha256": config.get("_safety_sha256"),
            "coverage_mode": config.get("coverage_mode", "strict"),
            "initial_cash": config.get("initial_cash"),
            "latency_ms": config.get("latency_ms"),
            "slippage_bps": config.get("slippage_bps"),
            "signal_max_age_seconds": config.get("signal_max_age_seconds"),
            "fee_bps_override": config.get("fee_bps_override"),
            "day": config.get("day", ""),
            "beijing_hours": sorted(config.get("beijing_hours") or []),
            "data_quality_revision": config.get("data_quality_revision"),
            "execution_model_revision": 2,
            "cache_version": CACHE_VERSION,
        }
    )


def load_cached_coverages(cache_path, db_key, cov_cfg_hash, rounds, round_tokens):
    """Return {round_idx: coverage_dict} for cached rounds matching token and config."""
    if not cache_path or not db_key or not rounds:
        return {}
    conn = open_cache_ro(cache_path)
    if conn is None:
        return {}
    try:
        idx_by_id = {str(r["id"]): i for i, r in enumerate(rounds)}
        out = {}
        for rid, tok, cov_json in conn.execute(
            """
            SELECT round_id, round_token, coverage_json
            FROM coverage_cache
            WHERE db_key=? AND cache_version=? AND cov_config_hash=?
            """,
            (db_key, CACHE_VERSION, cov_cfg_hash),
        ):
            idx = idx_by_id.get(rid)
            if idx is not None and round_tokens[idx] == tok:
                out[idx] = json.loads(cov_json)
        return out
    except (OSError, sqlite3.Error, ValueError):
        return {}
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def save_cached_coverages(cache_path, db_key, cov_cfg_hash, rounds, round_tokens, cached_round_ids, coverage_list):
    """Persist strictly the latest coverage row per (db_key, round_id)."""
    if not cache_path or not db_key or not cached_round_ids or not coverage_list:
        return
    rows = []
    for i, cov in enumerate(coverage_list):
        if i >= len(rounds):
            break
        rid = str(rounds[i]["id"])
        if rid not in cached_round_ids:
            continue
        rows.append(
            (
                db_key,
                rid,
                CACHE_VERSION,
                cov_cfg_hash,
                round_tokens[i],
                json.dumps(cov, ensure_ascii=False, separators=(",", ":")),
            )
        )
    if not rows:
        return
    try:
        conn = sqlite3.connect(str(cache_path), timeout=20)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=NORMAL")
            _init_cache_schema(conn)
            conn.executemany(
                """
                INSERT OR REPLACE INTO coverage_cache(
                    db_key, round_id, cache_version, cov_config_hash, round_token, coverage_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        pass


def load_strategy_checkpoints(cache_path, db_key, run_keys_by_name, prefix_hashes, total_rounds, cached_coverages):
    """Load the single latest valid checkpoint per strategy whose prefix & coverages match."""
    if not cache_path or not db_key or not run_keys_by_name or not prefix_hashes or total_rounds <= 0:
        return {}
    conn = open_cache_ro(cache_path)
    if conn is None:
        return {}
    try:
        # Precompute longest contiguous coverage prefix cached so we verify range(K) in O(1).
        cov_contiguous = 0
        while cov_contiguous < total_rounds and cov_contiguous in cached_coverages:
            cov_contiguous += 1
        if cov_contiguous <= 0:
            return {}

        out = {}
        for pname, run_key in run_keys_by_name.items():
            row = conn.execute(
                """
                SELECT run_key, prefix_len, prefix_hash, state_blob
                FROM strategy_checkpoints
                WHERE db_key=? AND strategy_name=? AND cache_version=?
                LIMIT 1
                """,
                (db_key, pname, CACHE_VERSION),
            ).fetchone()
            if row is None:
                continue
            r_key, p_len, p_hash, blob = row
            p_len = int(p_len)
            if r_key != run_key or not (0 < p_len <= cov_contiguous):
                continue
            if p_hash != prefix_hashes[p_len - 1]:
                continue
            try:
                snap = pickle.loads(zlib.decompress(blob))
            except (zlib.error, pickle.UnpicklingError, TypeError, ValueError, EOFError, AttributeError):
                continue
            if not isinstance(snap, dict) or int(snap.get("prefix_len", -1)) != p_len:
                continue
            snap["resume_idx"] = p_len
            out[pname] = snap
        return out
    except (OSError, sqlite3.Error):
        return {}
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def save_strategy_checkpoints(cache_path, db_key, run_keys_by_name, prefix_hashes, immutable_prefix_len, snapshots_by_name):
    """Persist strictly the single latest checkpoint per (db_key, strategy_name)."""
    if not cache_path or not db_key or immutable_prefix_len <= 0 or not snapshots_by_name:
        return
    p_hash = prefix_hashes[immutable_prefix_len - 1]
    now_ms = int(time.time() * 1000)
    rows = []
    for pname, snap in snapshots_by_name.items():
        run_key = run_keys_by_name.get(pname)
        if not run_key or int(snap.get("prefix_len", -1)) != immutable_prefix_len:
            continue
        try:
            blob = zlib.compress(pickle.dumps(snap, protocol=pickle.HIGHEST_PROTOCOL), level=1)
        except (pickle.PicklingError, TypeError, AttributeError):
            continue
        rows.append((db_key, pname, CACHE_VERSION, run_key, int(immutable_prefix_len), p_hash, now_ms, blob))
    if not rows:
        return
    try:
        conn = sqlite3.connect(str(cache_path), timeout=20)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=NORMAL")
            _init_cache_schema(conn)
            conn.executemany(
                """
                INSERT OR REPLACE INTO strategy_checkpoints(
                    db_key, strategy_name, cache_version, run_key, prefix_len, prefix_hash, updated_ms, state_blob
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
            try:
                conn.execute("PRAGMA incremental_vacuum(64)")
            except sqlite3.Error:
                pass
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        pass
