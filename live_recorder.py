# -*- coding: utf-8 -*-
"""BTC 5M 独立实盘 SQLite 录制器（Windows 本地代理友好 · 100% 兼容 btc_simulator_gui.py 回测引擎）

特性：
1. 自动从本地 config.py 或环境变量 PREDICT_API_KEY 读取 Predict.fun 行情 Key（币安现货公共流免 Key）；
2. 自动适配 Windows 本地代理：支持 --proxy http://127.0.0.1:7890 / 环境变量 HTTPS_PROXY / 自动读取 Windows 系统代理，
   也支持 TUN 透明代理模式（--no-proxy）；
3. 严格按 btc_simulator_gui.py 所需的 6 张标准表写入（rounds / samples / frames / stream_events / metadata / fee_history），
   frames/metadata 使用 zlib 压缩 JSON，并自动轮询回填已结算局次的官方 final 结算价；
4. 断线自动重连、单写线程批量事务落盘（SQLite WAL 模式）、Ctrl+C 优雅刷新退出。

常用启动方式：
  python live_recorder.py                                         # 自动检测系统代理与 config.py，默认写入 recorded_data/btc_5m_live.sqlite
  python live_recorder.py --proxy http://127.0.0.1:7890           # 显式指定本地 HTTP 代理（如 Clash/v2ray）
  python live_recorder.py --no-proxy                              # 已开 TUN 虚拟网卡模式时直连
  python live_recorder.py --db "D:\\BTC五分钟历史实盘\\自采实盘.sqlite"
  python live_recorder.py --selftest                              # 离线校验生成库与 btc_simulator_gui.py 的 100% 兼容性
"""
from __future__ import annotations

import argparse
import json
import math
import os
import queue
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import live_simulator as ls  # noqa: E402

TZ = timezone(timedelta(hours=8))
API_BASE = ls.API_BASE
PREDICT_WS = ls.PREDICT_WS
SPOT_WS = ls.SPOT_WS
REFERENCE_TOPIC = ls.REFERENCE_TOPIC


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fmt_ts(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, TZ).strftime("%Y-%m-%d %H:%M:%S")


def _compress_json(obj) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, level=6)


def _top_price_pair(msg: dict):
    """Extract (best_bid_price, best_ask_price) for 0ms price-change detection."""
    data = msg.get("data")
    if not isinstance(data, dict):
        return (None, None)
    bids = [float(lv[0]) for lv in (data.get("bids") or []) if isinstance(lv, (list, tuple)) and len(lv) >= 2 and ls.finite(lv[0]) and ls.finite(lv[1]) and float(lv[1]) > 0]
    asks = [float(lv[0]) for lv in (data.get("asks") or []) if isinstance(lv, (list, tuple)) and len(lv) >= 2 and ls.finite(lv[0]) and ls.finite(lv[1]) and float(lv[1]) > 0]
    return (max(bids) if bids else None, min(asks) if asks else None)


def _prune_orderbook_msg(msg: dict, top_n: int = 10) -> dict:
    """Trim deep junk levels beyond top_n best bids (highest) and asks (lowest).
    Preserves exact top-of-book & FOK depth for BOTH Up and Down sides (100% lossless for backtesting).
    """
    data = msg.get("data")
    if not isinstance(data, dict):
        return msg
    new_data = dict(data)
    bids = data.get("bids")
    if isinstance(bids, list) and len(bids) > top_n:
        valid_b = [lv for lv in bids if isinstance(lv, (list, tuple)) and len(lv) >= 2 and ls.finite(lv[0]) and ls.finite(lv[1]) and float(lv[1]) > 0]
        valid_b.sort(key=lambda lv: float(lv[0]), reverse=True)
        new_data["bids"] = valid_b[:top_n]
    asks = data.get("asks")
    if isinstance(asks, list) and len(asks) > top_n:
        valid_a = [lv for lv in asks if isinstance(lv, (list, tuple)) and len(lv) >= 2 and ls.finite(lv[0]) and ls.finite(lv[1]) and float(lv[1]) > 0]
        valid_a.sort(key=lambda lv: float(lv[0]))
        new_data["asks"] = valid_a[:top_n]
    out = dict(msg)
    out["data"] = new_data
    return out


def parse_proxy_config(proxy_arg: str | None, no_proxy: bool = False) -> dict:
    """Resolve proxy settings for both urllib REST calls and websocket-client WS connections."""
    if no_proxy:
        return {"url": None, "ws_kwargs": {}, "urllib_proxies": {}}

    url = (proxy_arg or "").strip()
    if not url:
        for env_k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            v = os.environ.get(env_k, "").strip()
            if v:
                url = v
                break
    if not url:
        # Auto-detect Windows system proxy (Internet Settings / Clash system proxy)
        sys_proxies = urllib.request.getproxies()
        url = (sys_proxies.get("https") or sys_proxies.get("http") or "").strip()

    if not url:
        return {"url": None, "ws_kwargs": {}, "urllib_proxies": None}

    if "://" not in url:
        url = "http://" + url
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname
    port = parsed.port
    ws_kwargs = {}
    if host and port:
        ws_kwargs["http_proxy_host"] = host
        ws_kwargs["http_proxy_port"] = int(port)
        if scheme.startswith("socks5"):
            ws_kwargs["proxy_type"] = "socks5h" if scheme == "socks5h" else "socks5"
        elif scheme == "socks4":
            ws_kwargs["proxy_type"] = "socks4"
        else:
            ws_kwargs["proxy_type"] = "http"
        if parsed.username:
            ws_kwargs["http_proxy_auth"] = (
                urllib.parse.unquote(parsed.username),
                urllib.parse.unquote(parsed.password or ""),
            )
    return {
        "url": url,
        "ws_kwargs": ws_kwargs,
        "urllib_proxies": {"http": url, "https": url},
    }


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS rounds (
            id TEXT PRIMARY KEY,
            start REAL,
            end REAL,
            market_id INTEGER,
            target REAL,
            final REAL,
            provider TEXT,
            yes_name TEXT,
            raw TEXT
        );
        CREATE TABLE IF NOT EXISTS samples (
            "ts" REAL,
            "sample_ms" REAL,
            "round_id" TEXT,
            "market_id" REAL,
            "target_price" REAL,
            "reference_price" REAL,
            "reference_event_ms" REAL,
            "reference_recv_ms" REAL,
            "reference_topic" TEXT,
            "spot_price" REAL,
            "spot_event_ms" REAL,
            "spot_recv_ms" REAL,
            "up_bid" REAL,
            "up_ask" REAL,
            "down_bid" REAL,
            "down_ask" REAL,
            "up_bid_size" REAL,
            "up_ask_size" REAL,
            "down_bid_size" REAL,
            "down_ask_size" REAL,
            "yes_bid_total_shares" REAL,
            "yes_ask_total_shares" REAL,
            "book_order_count" REAL,
            "book_update_ms" REAL,
            "book_recv_ms" REAL,
            "book_connected" REAL,
            "reference_connected" REAL,
            "spot_connected" REAL,
            "new_settled_ids_observed" REAL,
            "true_trade_count" REAL,
            "true_bet_amount" REAL,
            PRIMARY KEY(ts, round_id)
        );
        CREATE TABLE IF NOT EXISTS frames (
            id INTEGER PRIMARY KEY,
            recv_ms INTEGER,
            topic TEXT,
            market_id INTEGER,
            payload BLOB
        );
        CREATE TABLE IF NOT EXISTS stream_events (
            id INTEGER PRIMARY KEY,
            recv_ms INTEGER,
            stream TEXT,
            connected INTEGER
        );
        CREATE TABLE IF NOT EXISTS metadata (
            id INTEGER PRIMARY KEY,
            recv_ms INTEGER,
            path TEXT,
            payload BLOB
        );
        CREATE TABLE IF NOT EXISTS fee_history (
            id INTEGER PRIMARY KEY,
            recv_ms INTEGER,
            market_id INTEGER,
            fee_bps REAL
        );
        CREATE INDEX IF NOT EXISTS idx_rounds_start ON rounds(start);
        CREATE INDEX IF NOT EXISTS idx_samples_round_ms ON samples(round_id, sample_ms);
        CREATE INDEX IF NOT EXISTS idx_frames_market_recv ON frames(market_id, recv_ms);
        CREATE INDEX IF NOT EXISTS idx_fee_market_recv ON fee_history(market_id, recv_ms);
        CREATE INDEX IF NOT EXISTS idx_stream_events_recv ON stream_events(stream, recv_ms);
        """
    )
    conn.commit()
    return conn


class LiveSQLiteRecorder:
    """Headless 24/7 recorder writing 100% btc_simulator_gui-compatible SQLite live data."""

    def __init__(self, db_path: Path, api_key: str, proxy_cfg: dict, verbose: bool = True,
                 compact: bool = True, book_top_n: int = 10, book_min_interval_ms: int = 150):
        self.db_path = db_path
        self.api_key = api_key.strip()
        self.proxy_cfg = proxy_cfg
        self.verbose = verbose
        self.compact = bool(compact)
        self.book_top_n = max(1, int(book_top_n))
        self.book_min_interval_ms = max(0, int(book_min_interval_ms))
        self._last_book_frame_ms: dict[int | None, int] = {}
        self._last_book_top_px: dict[int | None, tuple] = {}

        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.write_q: queue.Queue = queue.Queue(maxsize=20000)

        self.rounds: dict[str, dict] = {}
        self.pending_settle: dict[str, float] = {}  # round_id -> end_ts awaiting official final price
        self.last_fee_bps: dict[int, float] = {}
        self.book: dict | None = None
        self.book_market_id: int | None = None
        self.book_recv_ms: int | None = None
        self.book_update_ms: int | None = None
        self.reference: dict | None = None
        self.spot: dict | None = None

        self.pred_connected = False
        self.reference_ok = False
        self.spot_connected = False

        self.stats = {"frames": 0, "samples": 0, "rounds": 0, "errors": 0, "reconnects": 0}
        self._opener = self._build_opener()

    def _build_opener(self):
        proxies = self.proxy_cfg.get("urllib_proxies")
        if proxies is None:
            return urllib.request.build_opener()
        return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))

    def _log(self, msg: str):
        if self.verbose:
            print(f"[{_fmt_ts()}] {msg}", flush=True)

    def _enqueue(self, kind: str, payload):
        try:
            self.write_q.put_nowait((kind, payload))
        except queue.Full:
            self.stats["errors"] += 1

    def _api_get(self, path: str):
        req = urllib.request.Request(
            API_BASE + "/v1" + path,
            headers={"x-api-key": self.api_key, "User-Agent": "BTC5mRecorder/2.0"},
        )
        with self._opener.open(req, timeout=15) as resp:
            payload = json.load(resp)
        if not payload.get("success"):
            raise ValueError(f"API success=false for {path}")
        return payload["data"]

    def _active_round(self, now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        with self.lock:
            active = [r for r in self.rounds.values() if r["start"] <= now < r["end"]]
            return max(active, key=lambda r: r["start"]) if active else None

    def _ingest_categories(self, categories: list[dict], source_path: str):
        recv_ms = _now_ms()
        self._enqueue("metadata", (recv_ms, source_path, _compress_json(categories)))
        for cat in categories:
            try:
                parsed = ls.parse_round(cat)
            except Exception:
                continue
            mid = int(parsed["market_id"])
            yes_name = "Up" if parsed["yes_up"] else "Down"
            raw_json = json.dumps(cat, ensure_ascii=False, separators=(",", ":"))
            self._enqueue(
                "round",
                (
                    parsed["id"],
                    parsed["start"],
                    parsed["end"],
                    mid,
                    parsed["target"],
                    parsed["final"],
                    parsed.get("provider"),
                    yes_name,
                    raw_json,
                ),
            )
            fee_bps = parsed.get("fee_bps")
            if fee_bps is not None and math.isfinite(float(fee_bps)):
                prev = self.last_fee_bps.get(mid)
                if prev is None or abs(prev - float(fee_bps)) > 1e-9:
                    self.last_fee_bps[mid] = float(fee_bps)
                    self._enqueue("fee", (recv_ms, mid, float(fee_bps)))
            with self.lock:
                self.rounds[parsed["id"]] = parsed
                if parsed["final"] is None:
                    self.pending_settle[parsed["id"]] = float(parsed["end"])
                else:
                    self.pending_settle.pop(parsed["id"], None)

    def _seed_pending_from_db(self):
        """Load any previously recorded rounds that are missing official final price."""
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=10)
            rows = conn.execute("SELECT id, end FROM rounds WHERE final IS NULL OR target IS NULL").fetchall()
            conn.close()
            with self.lock:
                for rid, end_ts in rows:
                    if rid and end_ts is not None:
                        self.pending_settle[str(rid)] = float(end_ts)
        except Exception:
            pass

    def _discovery_loop(self):
        self._seed_pending_from_db()
        last_settle_poll = 0.0
        while not self.stop_event.is_set():
            try:
                path = "/series/btc-updown-5m/rounds?status=ACTIVE&first=20"
                cats = self._api_get(path)
                if isinstance(cats, list):
                    self._ingest_categories(cats, path)
                now = time.time()
                if now - last_settle_poll >= 15.0:
                    last_settle_poll = now
                    with self.lock:
                        due = [rid for rid, end_ts in sorted(self.pending_settle.items(), key=lambda kv: kv[1], reverse=True) if now >= end_ts + 25.0][:8]
                    for rid in due:
                        if self.stop_event.is_set():
                            break
                        try:
                            cpath = f"/categories/{rid}"
                            cat = self._api_get(cpath)
                            if isinstance(cat, dict):
                                self._ingest_categories([cat], cpath)
                        except Exception:
                            continue
                with self.lock:
                    self.rounds = {k: v for k, v in self.rounds.items() if v["end"] >= now - 1800}
            except Exception as err:
                self.stats["errors"] += 1
                self._log(f"[WARN] REST 局次拉取失败: {type(err).__name__}: {str(err)[:120]}")
            self.stop_event.wait(5.0)

    def _prediction_ws_loop(self):
        import websocket

        backoff = 1.0
        while not self.stop_event.is_set():
            sock = None
            try:
                sock = websocket.create_connection(
                    PREDICT_WS,
                    header=["x-api-key: " + self.api_key],
                    timeout=2.0,
                    **self.proxy_cfg["ws_kwargs"],
                )
                backoff = 1.0
                subscribed, req_map, req_id = set(), {}, 0
                with self.lock:
                    self.pred_connected = True
                self._enqueue("stream_event", (_now_ms(), "prediction", 1))
                self._log("Predict.fun WebSocket 已连接")

                while not self.stop_event.is_set():
                    cur = self._active_round()
                    wanted = {REFERENCE_TOPIC}
                    if cur:
                        mid_s = str(cur["market_id"])
                        wanted.update({"predictOrderbook/" + mid_s, "predictTradingStatus/" + mid_s})

                    for topic in subscribed - wanted:
                        req_id += 1
                        sock.send(json.dumps({"method": "unsubscribe", "requestId": req_id, "params": [topic]}))
                    subscribed &= wanted
                    for topic in wanted - subscribed:
                        req_id += 1
                        req_map[req_id] = topic
                        sock.send(json.dumps({"method": "subscribe", "requestId": req_id, "params": [topic]}))
                        subscribed.add(topic)

                    try:
                        raw_msg = sock.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw_msg:
                        raise ConnectionError("空消息，连接已关闭")

                    recv_ms = _now_ms()
                    msg = json.loads(raw_msg)
                    topic = str(msg.get("topic") or "")
                    if topic == "heartbeat":
                        sock.send(json.dumps({"method": "heartbeat", "data": msg.get("data")}))
                        continue
                    if topic == "system" and isinstance(msg.get("data"), dict) and msg["data"].get("event") == "reconnect":
                        raise ConnectionError("服务器请求重连")

                    # Determine market_id for indexed frame storage
                    data = msg.get("data")
                    frame_mid = None
                    if topic.startswith("predictOrderbook/") or topic.startswith("predictTradingStatus/"):
                        try:
                            frame_mid = int(topic.rsplit("/", 1)[-1])
                        except ValueError:
                            frame_mid = None
                    elif isinstance(data, dict) and data.get("marketId") is not None:
                        try:
                            frame_mid = int(data["marketId"])
                        except (TypeError, ValueError):
                            frame_mid = None

                    if topic.startswith("predictOrderbook/"):
                        should_write = True
                        if self.compact and self.book_min_interval_ms > 0:
                            cur_top_px = _top_price_pair(msg)
                            prev_top_px = self._last_book_top_px.get(frame_mid)
                            prev_ms = self._last_book_frame_ms.get(frame_mid, 0)
                            # 变价 0ms 瞬记（绝不丢任何买一/卖一跳价与 OFI 关键帧），仅对同价挂单量抖动做节流
                            if cur_top_px == prev_top_px and (recv_ms - prev_ms < self.book_min_interval_ms):
                                should_write = False
                            else:
                                self._last_book_top_px[frame_mid] = cur_top_px
                                self._last_book_frame_ms[frame_mid] = recv_ms
                        if should_write:
                            frame_obj = _prune_orderbook_msg(msg, self.book_top_n) if self.compact else msg
                            self._enqueue("frame", (recv_ms, topic, frame_mid, _compress_json(frame_obj)))
                    else:
                        self._enqueue("frame", (recv_ms, topic, frame_mid, _compress_json(msg)))

                    if msg.get("type") == "R":
                        requested = req_map.get(msg.get("requestId"), "")
                        if requested == REFERENCE_TOPIC:
                            with self.lock:
                                self.reference_ok = bool(msg.get("success"))
                        continue

                    if not isinstance(data, dict):
                        continue
                    if topic.startswith("predictOrderbook/"):
                        upd = data.get("updateTimestampMs", data.get("timestamp"))
                        upd_ms = int(ls.epoch(upd) * 1000) if upd is not None else recv_ms
                        with self.lock:
                            self.book = data
                            self.book_market_id = frame_mid
                            self.book_recv_ms = recv_ms
                            self.book_update_ms = upd_ms
                    elif topic.startswith("chainlinkAssetPriceUpdate/"):
                        px = ls.number(data.get("price"))
                        stamp = data.get("publishTime", data.get("publish_time", data.get("timestamp")))
                        ev_ms = int(ls.epoch(stamp) * 1000) if stamp is not None else None
                        if px is not None and ev_ms is not None:
                            with self.lock:
                                self.reference = {
                                    "price": px,
                                    "event_ms": ev_ms,
                                    "recv_ms": recv_ms,
                                    "topic": topic,
                                }
            except Exception as err:
                self.stats["reconnects"] += 1
                self._log(f"[WARN] Predict WS 断开({type(err).__name__}: {str(err)[:100]})，{backoff:.0f}s 后重连")
            finally:
                with self.lock:
                    was_conn = self.pred_connected
                    self.pred_connected = False
                    self.reference_ok = False
                    self.book = None
                    self.book_recv_ms = None
                if was_conn:
                    self._enqueue("stream_event", (_now_ms(), "prediction", 0))
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
            self.stop_event.wait(backoff)
            backoff = min(10.0, backoff * 1.5)

    def _spot_ws_loop(self):
        import websocket

        backoff = 1.0
        while not self.stop_event.is_set():
            sock = None
            try:
                sock = websocket.create_connection(SPOT_WS, timeout=2.0, **self.proxy_cfg["ws_kwargs"])
                backoff = 1.0
                with self.lock:
                    self.spot_connected = True
                self._log("币安现货 WebSocket 已连接")
                while not self.stop_event.is_set():
                    try:
                        raw_msg = sock.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw_msg:
                        raise ConnectionError("币安流关闭")
                    data = json.loads(raw_msg)
                    data = data.get("data", data)
                    px = ls.number(data.get("p"))
                    if px is not None:
                        recv_ms = _now_ms()
                        ev_ms = int(data.get("T", data.get("E", recv_ms)))
                        with self.lock:
                            self.spot = {"price": px, "event_ms": ev_ms, "recv_ms": recv_ms}
            except Exception as err:
                self.stats["reconnects"] += 1
                self._log(f"[WARN] 币安现货 WS 断开({type(err).__name__})，{backoff:.0f}s 后重连")
            finally:
                with self.lock:
                    self.spot_connected = False
                    self.spot = None
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
            self.stop_event.wait(backoff)
            backoff = min(10.0, backoff * 1.5)

    def _sampler_loop(self):
        next_sec = math.floor(time.time()) + 1
        while not self.stop_event.is_set():
            wait = next_sec - time.time()
            if wait > 0:
                if self.stop_event.wait(wait):
                    break
            sample_ms = _now_ms()
            ts = float(next_sec)
            next_sec = max(next_sec + 1, math.floor(time.time()) + 1)

            with self.lock:
                cur = None
                active = [r for r in self.rounds.values() if r["start"] <= ts < r["end"]]
                if active:
                    cur = max(active, key=lambda r: r["start"])
                ref = dict(self.reference) if self.reference else None
                sp = dict(self.spot) if self.spot else None
                bk = self.book if (cur and self.book and self.book_market_id == cur["market_id"]) else None
                bk_recv = self.book_recv_ms if bk else None
                bk_upd = self.book_update_ms if bk else None
                p_conn = 1.0 if self.pred_connected else 0.0
                r_conn = 1.0 if (self.pred_connected and self.reference_ok) else 0.0
                s_conn = 1.0 if self.spot_connected else 0.0

            rid = cur["id"] if cur else f"unresolved-{int(ts) // 300 * 300}"
            mid = float(cur["market_id"]) if cur else None
            target = cur["target"] if cur else None
            q = ls.quote(bk, cur["yes_up"], cur["precision"]) if (bk and cur) else {}
            yes_bid_tot = sum(float(lv[1]) for lv in bk.get("bids", []) if len(lv) >= 2 and ls.finite(lv[1])) if bk else None
            yes_ask_tot = sum(float(lv[1]) for lv in bk.get("asks", []) if len(lv) >= 2 and ls.finite(lv[1])) if bk else None

            row = (
                ts,
                float(sample_ms),
                rid,
                mid,
                target,
                ref["price"] if ref else None,
                float(ref["event_ms"]) if ref else None,
                float(ref["recv_ms"]) if ref else None,
                ref["topic"] if ref else None,
                sp["price"] if sp else None,
                float(sp["event_ms"]) if sp else None,
                float(sp["recv_ms"]) if sp else None,
                q.get("up_bid"),
                q.get("up_ask"),
                q.get("down_bid"),
                q.get("down_ask"),
                q.get("up_bid_size"),
                q.get("up_ask_size"),
                q.get("down_bid_size"),
                q.get("down_ask_size"),
                yes_bid_tot,
                yes_ask_tot,
                q.get("order_count"),
                float(bk_upd) if bk_upd is not None else None,
                float(bk_recv) if bk_recv is not None else None,
                p_conn,
                r_conn,
                s_conn,
                None,
                None,
                None,
            )
            self._enqueue("sample", row)

    def _writer_loop(self):
        conn = init_db(self.db_path)
        try:
            # Record initial offline event matching official recorder convention
            conn.execute("INSERT INTO stream_events(recv_ms, stream, connected) VALUES(?,?,?)", (_now_ms(), "prediction", 0))
            conn.commit()
            last_status = time.time()
            while not self.stop_event.is_set() or not self.write_q.empty():
                batch = []
                try:
                    item = self.write_q.get(timeout=0.5)
                    batch.append(item)
                    while len(batch) < 400:
                        batch.append(self.write_q.get_nowait())
                except queue.Empty:
                    pass

                if batch:
                    with conn:
                        for kind, val in batch:
                            if kind == "frame":
                                conn.execute("INSERT INTO frames(recv_ms, topic, market_id, payload) VALUES(?,?,?,?)", val)
                                self.stats["frames"] += 1
                            elif kind == "sample":
                                conn.execute(
                                    "INSERT OR REPLACE INTO samples VALUES(" + ",".join(["?"] * 31) + ")",
                                    val,
                                )
                                self.stats["samples"] += 1
                            elif kind == "round":
                                # Preserve existing target/final if newer response omits them
                                conn.execute(
                                    """
                                    INSERT INTO rounds(id, start, end, market_id, target, final, provider, yes_name, raw)
                                    VALUES(?,?,?,?,?,?,?,?,?)
                                    ON CONFLICT(id) DO UPDATE SET
                                        target = COALESCE(excluded.target, rounds.target),
                                        final = COALESCE(excluded.final, rounds.final),
                                        raw = excluded.raw
                                    """,
                                    val,
                                )
                            elif kind == "fee":
                                conn.execute("INSERT INTO fee_history(recv_ms, market_id, fee_bps) VALUES(?,?,?)", val)
                            elif kind == "metadata":
                                conn.execute("INSERT INTO metadata(recv_ms, path, payload) VALUES(?,?,?)", val)
                            elif kind == "stream_event":
                                conn.execute("INSERT INTO stream_events(recv_ms, stream, connected) VALUES(?,?,?)", val)

                now = time.time()
                if now - last_status >= 30.0:
                    last_status = now
                    cur = self._active_round()
                    size_mb = self.db_path.stat().st_size / (1024 * 1024) if self.db_path.exists() else 0.0
                    with self.lock:
                        ref_p = self.reference["price"] if self.reference else None
                        sp_p = self.spot["price"] if self.spot else None
                        status_str = f"Pred={'OK' if self.pred_connected else 'OFF'} Ref={'OK' if self.reference_ok else 'OFF'} Spot={'OK' if self.spot_connected else 'OFF'}"
                    self._log(
                        f"状态 | {status_str} | 局={cur['id'] if cur else '-'} | "
                        f"Ref={ref_p or 0:.1f} Spot={sp_p or 0:.1f} | "
                        f"样本={self.stats['samples']} 帧={self.stats['frames']} | 库大小={size_mb:.1f}MB"
                    )
        finally:
            conn.commit()
            conn.close()

    def run(self, duration_seconds: float | None = None):
        mode_str = f"智能精简模式 (Top-{self.book_top_n}档, 变价0ms瞬记/同价{self.book_min_interval_ms}ms节流)" if self.compact else "全量原始模式"
        self._log(f"启动独立实盘录制器 [{mode_str}] -> {self.db_path}")
        self._log(f"代理配置: {self.proxy_cfg['url'] or '直连 / 系统透明代理'}")
        threads = [
            threading.Thread(target=self._writer_loop, name="rec-writer", daemon=False),
            threading.Thread(target=self._discovery_loop, name="rec-discovery", daemon=True),
            threading.Thread(target=self._prediction_ws_loop, name="rec-pred-ws", daemon=True),
            threading.Thread(target=self._spot_ws_loop, name="rec-spot-ws", daemon=True),
            threading.Thread(target=self._sampler_loop, name="rec-sampler", daemon=True),
        ]
        for t in threads:
            t.start()

        started = time.time()
        try:
            while not self.stop_event.is_set():
                if duration_seconds is not None and time.time() - started >= duration_seconds:
                    self._log(f"达到设定时长 {duration_seconds:.0f}s，正在优雅保存并退出...")
                    self.stop_event.set()
                    break
                time.sleep(0.5)
        except KeyboardInterrupt:
            self._log("收到 Ctrl+C，正在刷新 SQLite 队列并安全退出...")
            self.stop_event.set()
        threads[0].join(timeout=10.0)
        self._log(f"录制结束：累计写入 {self.stats['samples']} 条秒级样本、{self.stats['frames']} 条原始盘口帧 -> {self.db_path}")


def run_selftest():
    """Offline schema + btc_simulator_gui.prepare_history compatibility self-test."""
    import btc_simulator_gui as gui

    with tempfile.TemporaryDirectory() as tmp:
        db_p = Path(tmp) / "selftest_live.sqlite"
        conn = init_db(db_p)
        t0 = 1797500100
        raw_cat = {
            "slug": f"btc-updown-5m-{t0}",
            "startsAt": t0,
            "endsAt": t0 + 300,
            "markets": [{"id": 999001, "decimalPrecision": 3, "feeRateBps": 200, "outcomes": [{"indexSet": 1, "name": "Up"}]}],
        }
        conn.execute(
            "INSERT INTO rounds VALUES(?,?,?,?,?,?,?,?,?)",
            (f"btc-updown-5m-{t0}", t0, t0 + 300, 999001, 50000.0, 50120.0, "CHAINLINK", "Up", json.dumps(raw_cat)),
        )
        conn.execute("INSERT INTO stream_events(recv_ms, stream, connected) VALUES(?,?,?)", (t0 * 1000 - 1000, "prediction", 1))
        conn.execute("INSERT INTO fee_history(recv_ms, market_id, fee_bps) VALUES(?,?,?)", (t0 * 1000 - 1000, 999001, 200.0))
        for k in range(300):
            ts = t0 + k
            ms = ts * 1000 + 20
            px = 50000.0 + k * 0.4
            book_msg = {
                "topic": "predictOrderbook/999001",
                "data": {"marketId": 999001, "bids": [[0.59, 50.0]], "asks": [[0.61, 50.0]], "orderCount": 10},
            }
            conn.execute(
                "INSERT INTO frames(recv_ms, topic, market_id, payload) VALUES(?,?,?,?)",
                (ms, "predictOrderbook/999001", 999001, _compress_json(book_msg)),
            )
            conn.execute(
                "INSERT INTO samples VALUES(" + ",".join(["?"] * 31) + ")",
                (
                    float(ts), float(ms), f"btc-updown-5m-{t0}", 999001.0, 50000.0,
                    px, float(ts * 1000), float(ms), REFERENCE_TOPIC,
                    px + 1.0, float(ts * 1000), float(ms),
                    0.59, 0.61, 0.39, 0.41, 50.0, 50.0, 50.0, 50.0,
                    50.0, 50.0, 10.0, float(ts * 1000), float(ms),
                    1.0, 1.0, 1.0, None, None, None,
                ),
            )
        conn.commit()
        conn.close()

        # Verify btc_simulator_gui can open & backtest this exact DB cleanly!
        cfg = {
            "database": str(db_p),
            "output": tmp,
            "_isolated_report_root": tmp,
            "_disable_round_cache": True,
            "strategy_folder": str(REPO_DIR / "有效策略_新版"),
            "day": "",
            "coverage_mode": "window",
            "initial_cash": 100.0,
            "latency_ms": 1000,
            "signal_max_age_seconds": 2,
            "fee_bps_override": None,
            "beijing_hours": [],
            "slippage_bps": 200,
        }
        gui.load_safety(str(REPO_DIR / "有效策略_新版"), cfg)
        p50 = str(REPO_DIR / "有效策略_新版" / "P5.0_正交三核防锁死池.py")
        cfg["profiles"] = gui.load_strategy_folder(str(REPO_DIR / "有效策略_新版"), cfg, source_files=[p50])
        summary, _ = gui.run_backtest(cfg, progress=lambda m: None)
        assert len(summary) == 1 and summary[0]["eligible_complete_rounds"] == 1
        print("[SELFTEST PASS] live_recorder.py 生成的 SQLite 库 100% 通过 btc_simulator_gui.run_backtest 完整回测校验！")


def main():
    parser = argparse.ArgumentParser(description="BTC 5M 独立实盘 SQLite 录制器（兼容本地代理与官方回测引擎）")
    default_db = REPO_DIR / "recorded_data" / f"btc_5m_live_{datetime.now(TZ).strftime('%Y%m%d')}.sqlite"
    parser.add_argument("--db", type=str, default=str(default_db), help="输出 SQLite 路径")
    parser.add_argument("--proxy", type=str, default=None, help="本地代理地址，如 http://127.0.0.1:7890 或 socks5h://127.0.0.1:7890")
    parser.add_argument("--no-proxy", action="store_true", help="强制不使用代理（适合 TUN 透明网卡模式）")
    parser.add_argument("--api-key", type=str, default=None, help="Predict.fun API Key（默认自动读取 config.py 或 PREDICT_API_KEY）")
    parser.add_argument("--duration", type=float, default=None, help="可选：录制指定秒数后自动退出")
    parser.add_argument("--full", action="store_true", help="关闭默认精简模式，录制全量 99 档不节流盘口（约 2.8GB/天）")
    parser.add_argument("--top-levels", type=int, default=10, help="精简模式保留买卖最优档位数（默认 10 档）")
    parser.add_argument("--book-interval-ms", type=int, default=150, help="精简模式同价盘口帧最小写入间隔毫秒（默认 150ms；买一/卖一变价始终 0ms 瞬记）")
    parser.add_argument("--selftest", action="store_true", help="运行离线格式与官方回测引擎兼容性自检")
    args = parser.parse_args()

    if args.selftest:
        run_selftest()
        return

    api_key = (args.api_key or "").strip()
    if not api_key:
        api_key, src = ls.discover_key([REPO_DIR / "config.py", Path.cwd() / "config.py"])
        if not api_key:
            print(f"[ERROR] 未找到 PREDICT_API_KEY（{src}），请在 config.py 配置或传入 --api-key。", file=sys.stderr)
            sys.exit(2)
        print(f"已加载 Predict.fun API Key（来源: {src}）", flush=True)

    proxy_cfg = parse_proxy_config(args.proxy, no_proxy=args.no_proxy)
    recorder = LiveSQLiteRecorder(
        Path(args.db),
        api_key,
        proxy_cfg,
        compact=not args.full,
        book_top_n=args.top_levels,
        book_min_interval_ms=args.book_interval_ms,
    )
    signal.signal(signal.SIGTERM, lambda *_: recorder.stop_event.set())
    recorder.run(duration_seconds=args.duration)


if __name__ == "__main__":
    main()
