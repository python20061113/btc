"""Read-only one-hour live paper simulator panel for btc_simulator_gui.py.

No live orders and no live-market database writes.  websocket-client is loaded
only when the user starts a live session, so the historical application keeps
working without it.
"""
import ast
import bisect
import copy
import json
import math
import os
import queue
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from realtime_core import SharedFeed
from safety import entry_budget_status, REAL_EXECUTION
from market_data_quality import usable_reference, round_quality_reason
from datetime import datetime, timezone, timedelta
from pathlib import Path
from strategy_runtime import (API_VERSION, CAPABILITIES, PriceSeriesView, RoundHistoryView,
 BookSeriesView, FeeView, normalize_entry_decision, normalize_exit_decision,
 statistical_features as gap_safe_statistical_features, data_quality, prepare_strategy_state,
 build_account_context, build_spot_context, build_segment_index, DEFAULT_MAX_GAP_MS)
from execution_model import (BOOK_MAX_AGE_MS, REFERENCE_EVENT_MAX_AGE_MS, REFERENCE_RECV_MAX_AGE_MS,
 STRATEGY_TICK_OFFSET_MS, PRE_CLOSE_BUY_GUARD_MS,
 MAKER_FEE_BPS, MAKER_MIN_REST_MS,
 buy_fok, sell_fok, buy_limit_price, sell_limit_price, filter_buy_levels, filter_sell_levels,
 maker_post_only_valid, maker_buy_filled,
 market_speed_bump_ms, market_status_allows_trading, price_payout_factors)

TZ = timezone(timedelta(hours=8))
REFERENCE_TOPIC = "chainlinkAssetPriceUpdate/1"
API_BASE = "https://api.predict.fun"
PREDICT_WS = "wss://ws.predict.fun/ws"
SPOT_WS = "wss://data-stream.binance.vision/ws/btcusdt@trade"
LIVE_PREDICT_API_KEY = ""  # 请在本地 config.py 或环境变量 PREDICT_API_KEY 中配置，切勿硬编码提交到 GitHub


def finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def number(value):
    return float(value) if finite(value) else None


def epoch(value):
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 1e11 else float(value)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def local(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_round(category):
    start, end = epoch(category["startsAt"]), epoch(category["endsAt"])
    if abs(end - start - 300) > 2:
        raise ValueError("不是五分钟局")
    markets = category.get("markets") or []
    matches = [m for m in markets if any(str(o.get("name", "")).strip().lower() in ("up", "涨", "上涨") for o in m.get("outcomes", []))]
    market = matches[0] if len(matches) == 1 else markets[0] if len(markets) == 1 else None
    if market is None:
        raise ValueError("无法唯一识别涨跌市场")
    yes = next((o for o in market.get("outcomes", []) if int(o.get("indexSet", 0)) == 1), None)
    if not yes:
        raise ValueError("市场缺少Yes结果")
    name = str(yes.get("name", "")).strip()
    variants = {}
    for obj in (market, category):
        variants.update(obj.get("variantData") or {})
        details = obj.get("variantDetails") or {}
        variants.update(details.get("crypto") or {})
        variants.update(details.get("upDown") or {})
    return {
        "id": category.get("slug") or str(category.get("id")),
        "start": start,
        "end": end,
        "market_id": int(market["id"]),
        "market_details": copy.deepcopy(market),
        "target": number(variants.get("startPrice")),
        "final": number(variants.get("endPrice")),
        "provider": variants.get("priceFeedProvider"),
        "feed_id": variants.get("priceFeedId"),
        "yes_up": name.lower() in ("up", "涨", "上涨"),
        "precision": int(market.get("decimalPrecision", 4)),
        "fee_bps": number(market.get("feeRateBps")),
    }


def quote(book, yes_up, precision):
    def raw_levels(key):
        out = []
        for level in book.get(key, []):
            if len(level) >= 2 and finite(level[0]) and finite(level[1]) and float(level[1]) > 0:
                out.append((float(level[0]), float(level[1])))
        return out
    bids, asks = raw_levels("bids"), raw_levels("asks")
    bid = max(bids, default=(None, None), key=lambda x: x[0])
    ask = min(asks, default=(None, None), key=lambda x: x[0])
    comp = lambda x: None if x is None else round(1 - x, precision)
    yes = {"bid": bid[0], "bid_size": bid[1], "ask": ask[0], "ask_size": ask[1]}
    no = {"bid": comp(ask[0]), "bid_size": ask[1], "ask": comp(bid[0]), "ask_size": bid[1]}
    up, down = (yes, no) if yes_up else (no, yes)
    result = {direction + "_" + key: value for direction, values in (("up", up), ("down", down)) for key, value in values.items()}
    result["order_count"] = book.get("orderCount")
    return result


def levels(book, round_info, side, buying):
    yes = (side == "up") == round_info["yes_up"]
    key = "asks" if yes == buying else "bids"
    out = []
    for level in book.get(key, []):
        if len(level) < 2 or not finite(level[0]) or not finite(level[1]):
            continue
        price, size = float(level[0]), float(level[1])
        if not yes:
            price = round(1 - price, round_info["precision"])
        if 0 < price <= 1 and size > 0:
            out.append((price, size))
    return sorted(out, key=lambda x: x[0], reverse=not buying)


def buy(level_list, budget, fee_bps, breakdown=None):
    return buy_fok(level_list, budget, fee_bps, breakdown)


def sell(level_list, shares, fee_bps, breakdown=None):
    return sell_fok(level_list, shares, fee_bps, breakdown)


def discover_key(paths):
    env = os.environ.get("PREDICT_API_KEY", "").strip()
    if env:
        return env, "环境变量 PREDICT_API_KEY"
    if LIVE_PREDICT_API_KEY:
        return LIVE_PREDICT_API_KEY, "实时模拟专用内置 Key"
    seen = set()
    for item in paths:
        path = Path(item).resolve()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), str(path))
            for node in tree.body:
                if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("API_KEY", "PREDICT_API_KEY") for t in node.targets):
                    value = ast.literal_eval(node.value)
                    if isinstance(value, str) and value.strip() and not value.startswith("在这里"):
                        return value.strip(), str(path)
        except Exception:
            continue
    return "", "未找到；可临时粘贴，不会保存到软件设置"


class LiveFeed:
    """Independent read-only market connection; keeps no persistent records."""
    def __init__(self, api_key, emit):
        self.api_key, self.emit = api_key, emit
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.rounds = {}
        self.book = None
        self.book_recv_ms = None
        self.trading_status = {}
        self.market_restrictions = {}
        self.reference = None
        self.spot = None
        self.pred_connected = False
        self.spot_connected = False
        self.reference_ok = False
        self.discovery_ok = False
        self.last_discovery_warning = 0.0
        self.threads = []
        self.reference_events = deque(maxlen=12000)
        self.spot_events = deque(maxlen=40000)
        self.book_events = deque(maxlen=3000)
        self.book_sequence = 0
        self.transport_epoch=time.monotonic_ns()

    def start(self):
        self.threads = [threading.Thread(target=f, daemon=True) for f in (self.discovery, self.prediction, self.spot_stream)]
        for thread in self.threads:
            thread.start()

    def stop(self):
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=4)
        with self.lock:
            self.book = self.reference = self.spot = None
            self.trading_status.clear()
            self.rounds.clear()

    def mark_market_restricted(self, market_id, reason):
        # An explicit rejection affects this market only. It is not a global halt.
        with self.lock:
            self.market_restrictions[str(market_id)]=dict(reason=str(reason),recv_ms=int(time.time()*1000))
            while len(self.market_restrictions)>32:
                self.market_restrictions.pop(next(iter(self.market_restrictions)))

    def active(self, now=None):
        now = time.time() if now is None else now
        active = [r for r in self.rounds.values() if r["start"] <= now < r["end"]]
        return max(active, key=lambda r: r["start"]) if active else None

    def request(self, path):
        req = urllib.request.Request(API_BASE + "/v1" + path, headers={"x-api-key": self.api_key, "User-Agent": "BTC5mLivePaper/1.0"})
        with urllib.request.urlopen(req, timeout=12) as response:
            payload = json.load(response)
        if not payload.get("success"):
            raise ValueError("API success=false")
        return payload["data"]

    def discovery(self):
        while not self.stop_event.is_set():
            try:
                categories = self.request("/series/btc-updown-5m/rounds?status=ACTIVE&first=20")
                parsed = [parse_round(c) for c in categories]
                with self.lock:
                    for item in parsed:
                        self.rounds[item["id"]] = item
                    now = time.time()
                    self.rounds = {key: value for key, value in self.rounds.items() if value["end"] >= now - 600}
                if not self.discovery_ok:
                    self.emit("status", "Predict.fun局次连接正常")
                self.discovery_ok = True
            except Exception as error:
                self.discovery_ok = False
                if time.time() - self.last_discovery_warning >= 30:
                    self.last_discovery_warning = time.time()
                    self.emit("warning", "局次发现失败：%s %s" % (type(error).__name__, str(error)[:100]))
            self.stop_event.wait(5)

    def prediction(self):
        try:
            import websocket
        except ImportError:
            self.emit("fatal", "缺少 websocket-client，请运行：python -m pip install websocket-client")
            return
        while not self.stop_event.is_set():
            socket = None
            try:
                socket = websocket.create_connection(PREDICT_WS, header=["x-api-key: " + self.api_key], timeout=2)
                subscribed, requests, request_id = set(), {}, 0
                with self.lock:
                    self.pred_connected = True
                self.emit("status", "预测市场实时流已连接")
                while not self.stop_event.is_set():
                    with self.lock:
                        current = self.active()
                    wanted = {REFERENCE_TOPIC}
                    if current:
                        wanted.update({"predictOrderbook/" + str(current["market_id"]), "predictTradingStatus/" + str(current["market_id"])})
                    for topic in subscribed - wanted:
                        request_id += 1
                        socket.send(json.dumps({"method": "unsubscribe", "requestId": request_id, "params": [topic]}))
                    subscribed &= wanted
                    for topic in wanted - subscribed:
                        request_id += 1
                        requests[request_id] = topic
                        socket.send(json.dumps({"method": "subscribe", "requestId": request_id, "params": [topic]}))
                        subscribed.add(topic)
                    try:
                        message = json.loads(socket.recv())
                    except websocket.WebSocketTimeoutException:
                        continue
                    topic = message.get("topic", "")
                    if topic == "heartbeat":
                        socket.send(json.dumps({"method": "heartbeat", "data": message.get("data")}))
                        continue
                    if topic == "system" and isinstance(message.get("data"), dict) and message["data"].get("event") == "reconnect":
                        raise ConnectionError("服务器要求重连")
                    if message.get("type") == "R":
                        requested = requests.get(message.get("requestId"), "")
                        if requested == REFERENCE_TOPIC:
                            with self.lock:
                                self.reference_ok = bool(message.get("success"))
                        if not message.get("success"):
                            self.emit("warning", "订阅失败：" + requested + " / " + str(message.get("error")))
                        continue
                    data, now_ms = message.get("data"), int(time.time() * 1000)
                    if topic.startswith("predictTradingStatus/"):
                        market_id = topic.rsplit("/", 1)[-1]
                        value = data.get("tradingStatus", data.get("status")) if isinstance(data, dict) else data
                        if value is not None:
                            with self.lock:
                                self.trading_status[market_id] = {"value": str(value).upper(), "recv_ms": now_ms}
                        continue
                    if not isinstance(data, dict):
                        continue
                    if topic.startswith("predictOrderbook/"):
                        with self.lock:
                            self.book, self.book_recv_ms = data, now_ms
                            current = self.active(now_ms / 1000)
                            if current and str(data.get('marketId')) == str(current['market_id']):
                                self.book_sequence += 1
                                features=quote(data,current['yes_up'],current['precision']);features['market_id']=current['market_id']
                                self.book_events.append((now_ms,self.book_sequence,features))
                    elif topic.startswith("chainlinkAssetPriceUpdate/"):
                        price = number(data.get("price"))
                        stamp = data.get("publishTime", data.get("publish_time", data.get("timestamp")))
                        event_ms = int(epoch(stamp) * 1000) if stamp is not None else None
                        if price is not None and event_ms is not None:
                            with self.lock:
                                self.reference = {"price": price, "event_ms": event_ms, "recv_ms": now_ms}
                                if not self.reference_events or event_ms>self.reference_events[-1][0]:
                                    self.reference_events.append((event_ms,price,now_ms))
            except Exception as error:
                self.emit("warning", "预测流断开，正在重连：%s" % type(error).__name__)
            finally:
                with self.lock:
                    self.pred_connected = False
                    self.reference_ok = False
                    self.book = None
                    self.book_recv_ms = None
                if socket:
                    try:
                        socket.close()
                    except Exception:
                        pass
            self.stop_event.wait(2)

    def spot_stream(self):
        try:
            import websocket
        except ImportError:
            return
        while not self.stop_event.is_set():
            socket = None
            try:
                socket = websocket.create_connection(SPOT_WS, timeout=2)
                with self.lock:
                    self.spot_connected = True
                while not self.stop_event.is_set():
                    try:
                        data = json.loads(socket.recv())
                    except websocket.WebSocketTimeoutException:
                        continue
                    data = data.get("data", data)
                    price = number(data.get("p"))
                    if price is not None:
                        with self.lock:
                            self.spot = {"price": price, "event_ms": int(data.get("T", data.get("E", time.time() * 1000))), "recv_ms": int(time.time() * 1000)}
                            point=(self.spot['event_ms'],price,self.spot['recv_ms'])
                            if self.spot_events and point[0]<self.spot_events[-1][0]:continue
                            if self.spot_events and self.spot_events[-1][0]//100==point[0]//100:self.spot_events[-1]=point
                            else:self.spot_events.append(point)
            except Exception:
                self.emit("warning", "币安现货流断开，正在重连")
            finally:
                with self.lock:
                    self.spot_connected = False
                    self.spot = None
                if socket:
                    try:
                        socket.close()
                    except Exception:
                        pass
            self.stop_event.wait(2)

    def snapshot(self, signal_max_age_seconds=2):
        with self.lock:
            now_ms = int(time.time() * 1000)
            current = copy.deepcopy(self.active(now_ms / 1000))
            book_fresh = self.book_recv_ms is not None and now_ms-self.book_recv_ms <= BOOK_MAX_AGE_MS
            book = copy.deepcopy(self.book) if self.book and book_fresh and current and str(self.book.get("marketId")) == str(current["market_id"]) else None
            ref_recv_limit_ms = max(float(signal_max_age_seconds) * 1000.0, float(REFERENCE_RECV_MAX_AGE_MS))
            ref_event_limit_ms = float(REFERENCE_EVENT_MAX_AGE_MS)
            reference_fresh = (self.reference and self.reference_ok and
                               now_ms-self.reference["recv_ms"] <= ref_recv_limit_ms and
                               -2000 <= now_ms-self.reference["event_ms"] <= ref_event_limit_ms)
            reference = copy.deepcopy(self.reference) if reference_fresh else None
            spot = copy.deepcopy(self.spot) if self.spot and now_ms - self.spot["recv_ms"] <= 5000 else None
            if spot and spot.get("event_ms") is not None and spot["event_ms"] > now_ms:
                spot = None
            connected = self.pred_connected
            book_recv_ms = self.book_recv_ms
            ref_events=tuple((t,v) for t,v,recv in self.reference_events if t<=now_ms and recv<=now_ms)
            spot_events=tuple((t,v) for t,v,recv in self.spot_events if t<=now_ms and recv<=now_ms)
            book_events=tuple((t,seq,features) for t,seq,features in self.book_events if t<=now_ms)
            if reference and reference['event_ms']>now_ms:reference=None
            status = copy.deepcopy(self.trading_status.get(str(current["market_id"]))) if current else None
            metadata=(current or {}).get('market_details') or {}
            trading_value=status.get('value') if status else metadata.get('tradingStatus')
            restriction=copy.deepcopy(self.market_restrictions.get(str(current['market_id']))) if current else None
            if restriction:trading_value='MARKET_ORDERS_DISABLED'
            quality_issue=round_quality_reason(current['start'],current['end']) if current else None
            tradable=(quality_issue is None and market_status_allows_trading(trading_value)
                      and market_status_allows_trading(metadata.get('status')))
        quotes = quote(book, current["yes_up"], current["precision"]) if book and current else {}
        return {"now_ms": now_ms, "round": current, "book": book, "book_recv_ms": book_recv_ms,
                "reference": reference, "spot": spot, "quotes": quotes, "connected": connected,
                "market_status": trading_value, "tradable": tradable, "market_restriction":restriction,"data_quality_issue":quality_issue,
                "_shared_reference":ref_events,"_shared_spot":spot_events,"_shared_books":book_events,"_transport_epoch":self.transport_epoch}


class PaperSession:
    def __init__(self, runtime, preload=None, daily_realized=0.0, daily_key=None):
        self.profile = runtime["profile"]
        self.decide = runtime["decide"]
        self.exit_rule = runtime.get("exit")
        self.sizer = runtime.get("sizer")
        self.safety = runtime.get("safety")
        self.settings = runtime["settings"]
        self.account_provider = runtime.get("account_provider")
        self.real_account_constraint = None
        self.entry_status = None
        self._entry_status_key = None
        self._entry_status_second = None
        if self.account_provider is None:
            from safety import LivePaperSafety
            self.safety=LivePaperSafety()
        self.refs = deque(maxlen=10000)
        self.spots = deque(maxlen=10000)
        self.ref_times = []
        self.ref_values = []
        self.ref_segments = []
        self.ref_segment_offset = 0
        self.spot_times = []
        self.spot_values = []
        self.spot_segments = []
        self.spot_segment_offset = 0
        self._book_version = 0
        self._book_cache_version = -1
        self._book_cache = ((), ())
        self._warmup_cache = None
        for stamp, price in preload or []:
            self.add_reference(stamp, price)
        self.initial_cash = float(self.settings.get("initial_cash", 100))
        self.cash = self.initial_cash
        self.position = None
        self.pending = None
        self.resting_order = None
        self.traded_rounds = set()
        self.realized = 0.0
        self.fees_usdt = 0.0
        self.fees_by_day = {}
        self.unresolved_by_day = {}
        self.daily_realized = float(daily_realized)
        self.daily_key = daily_key or datetime.now(TZ).strftime("%Y-%m-%d")
        self.wins = self.losses = 0
        self.trade_count = 0
        self.events = deque(maxlen=1000)
        self.closed_trades = []
        self.unresolved_count = 0
        self.started_ms = int(time.time() * 1000)
        self.equity_peak = self.initial_cash
        self.max_drawdown = 0.0
        self.last_mark = None
        self.book_features = deque(maxlen=3000)
        self.strategy_state = {"session": {}, "round": {}, "continuous": {}}
        self.state_round_id = None
        self.last_strategy_second = None
        self.diagnostic_keys = set()
        self.history_db_path = None
        self.live_start_ms = None
        self.history_stitched = False
        self._last_stitch_check = 0.0
        self._stitch_in_flight = False
        self._stitch_pending = None

    def add_reference(self, stamp_ms, price):
        if price is None or stamp_ms is None:
            return
        stamp_ms, price = int(stamp_ms), float(price)
        if not usable_reference(stamp_ms):return
        if self.ref_times and stamp_ms <= self.ref_times[-1]:
            return
        origin = (len(self.ref_times) + self.ref_segment_offset) if not self.ref_times or stamp_ms-self.ref_times[-1]>DEFAULT_MAX_GAP_MS else self.ref_segments[-1]
        self.ref_times.append(stamp_ms)
        self.ref_values.append(price)
        self.ref_segments.append(origin)
        cutoff = stamp_ms - 3600 * 1000
        first = bisect.bisect_left(self.ref_times, cutoff)
        if first:
            del self.ref_times[:first]
            del self.ref_values[:first]
            del self.ref_segments[:first]
            self.ref_segment_offset += first
        if len(self.ref_times) > 10000:
            removed=len(self.ref_times)-8000
            self.ref_times = self.ref_times[-8000:]
            self.ref_values = self.ref_values[-8000:]
            self.ref_segments = self.ref_segments[-8000:]
            self.ref_segment_offset += removed

    def add_spot(self, stamp_ms, price):
        if price is None or stamp_ms is None:
            return
        stamp_ms, price = int(stamp_ms), float(price)
        if self.spot_times and stamp_ms < self.spot_times[-1]:
            return
        if self.spot_times and stamp_ms == self.spot_times[-1]:
            self.spot_values[-1] = price
            return
        origin = (len(self.spot_times) + self.spot_segment_offset) if not self.spot_times or stamp_ms-self.spot_times[-1]>DEFAULT_MAX_GAP_MS else self.spot_segments[-1]
        self.spot_times.append(stamp_ms)
        self.spot_values.append(price)
        self.spot_segments.append(origin)
        cutoff = stamp_ms - 3600 * 1000
        first = bisect.bisect_left(self.spot_times, cutoff)
        if first:
            del self.spot_times[:first]
            del self.spot_values[:first]
            del self.spot_segments[:first]
            self.spot_segment_offset += first
        if len(self.spot_times) > 10000:
            removed=len(self.spot_times)-8000
            self.spot_times = self.spot_times[-8000:]
            self.spot_values = self.spot_values[-8000:]
            self.spot_segments = self.spot_segments[-8000:]
            self.spot_segment_offset += removed

    def _book_snapshot_arrays(self):
        if self._book_cache_version != self._book_version:
            records = tuple(self.book_features)
            times = tuple(int(t) for t, _ in records)
            self._book_cache = (records, times)
            self._book_cache_version = self._book_version
        return self._book_cache

    def _get_frame_views(self, snapshot, now_ms, round_info=None):
        cache = snapshot.get("_frame_view_cache")
        ref_rel_last = (self.ref_segments[-1] - self.ref_segment_offset) if self.ref_segments else 0
        pv_key = (
            "pv",
            now_ms,
            len(self.ref_times),
            self.ref_times[0] if self.ref_times else None,
            self.ref_times[-1] if self.ref_times else None,
            ref_rel_last,
        )
        spot_rel_last = (self.spot_segments[-1] - self.spot_segment_offset) if self.spot_segments else 0
        sv_key = (
            "sv",
            now_ms,
            len(self.spot_times),
            self.spot_times[0] if self.spot_times else None,
            self.spot_times[-1] if self.spot_times else None,
            spot_rel_last,
        )
        price_view = cache.get(pv_key) if cache is not None else None
        if price_view is None:
            price_view = PriceSeriesView(
                self.ref_times,
                self.ref_values,
                now_ms,
                segment_starts=self.ref_segments,
                segment_offset=self.ref_segment_offset,
            )
            if cache is not None:
                cache[pv_key] = price_view

        spot_view = cache.get(sv_key) if cache is not None else None
        if spot_view is None:
            spot_view = PriceSeriesView(
                self.spot_times,
                self.spot_values,
                now_ms,
                segment_starts=self.spot_segments,
                segment_offset=self.spot_segment_offset,
            )
            if cache is not None:
                cache[sv_key] = spot_view

        market_id = (round_info or {}).get("market_id")
        bv_key = (
            "bv",
            now_ms,
            market_id,
            len(self.book_features),
            self.book_features[0][0] if self.book_features else None,
            self.book_features[-1][0] if self.book_features else None,
            price_view.segment_id,
        )
        book_view = cache.get(bv_key) if cache is not None else None
        if book_view is None:
            records, times = self._book_snapshot_arrays()
            book_view = BookSeriesView(
                records,
                now_ms,
                times=times,
                segment_start_ms=price_view.segment_id,
            )
            if cache is not None:
                cache[bv_key] = book_view

        round_view = None
        if round_info is not None and round_info.get("start") is not None:
            rstart = float(round_info["start"])
            rv_key = ("rv", pv_key, rstart)
            round_view = cache.get(rv_key) if cache is not None else None
            if round_view is None:
                probe_cache = cache.setdefault("round_probe_cache", {}) if cache is not None else None
                round_view = RoundHistoryView(price_view, rstart, cache=probe_cache)
                if cache is not None:
                    cache[rv_key] = round_view

        return price_view, spot_view, book_view, round_view

    def ref_at(self, stamp_ms, max_age_ms=None):
        if max_age_ms is None:
            max_age_ms = max(int(float(self.settings.get("signal_max_age_seconds", 2)) * 1000), 8000)
        index = bisect.bisect_right(self.ref_times, stamp_ms) - 1
        if index < 0 or stamp_ms - self.ref_times[index] > max_age_ms:
            return None
        return self.ref_values[index]

    def statistical_features(self, now_ms, current):
        """Same gap-safe causal features used by the offline simulator."""
        return gap_safe_statistical_features(
            PriceSeriesView(
                self.ref_times,
                self.ref_values,
                now_ms,
                segment_starts=self.ref_segments,
                segment_offset=self.ref_segment_offset,
            )
        )

    def recent_round_stability(self, current_start, elapsed, lookback_seconds):
        result = []
        start = int(current_start) // 300 * 300 - 300
        oldest = current_start - lookback_seconds
        while start >= oldest:
            target = self.ref_at(start * 1000)
            probe = self.ref_at(int((start + elapsed) * 1000))
            final = self.ref_at((start + 300) * 1000)
            if target is not None and probe is not None and final is not None and probe != target and final != target:
                lead = 1 if probe > target else -1
                winner = 1 if final > target else -1
                result.append({"distance": probe - target, "lead": lead, "stable": lead == winner})
            start -= 300
        return result

    def event(self, kind, text, **data):
        item = {"time": time.time(), "kind": kind, "text": text}
        item.update(data)
        self.events.append(item)
        return item

    def diagnostic_once(self, key, text, **data):
        """Return one diagnostic event per round/reason without flooding logs."""
        marker = (self.state_round_id, str(key))
        if marker in self.diagnostic_keys:
            return []
        self.diagnostic_keys.add(marker)
        return [self.event("diagnostic", text, reason=str(key), **data)]

    def _slippage_bps(self):
        return (self.real_account_constraint or {}).get("slippage_bps", REAL_EXECUTION["slippage_bps"])

    def _order_latency_ms(self, snapshot, round_info):
        if self.account_provider is not None:
            return int(self.settings["latency_ms"])
        observed = snapshot.get("_real_execution_delay_ms", 0)
        bump = market_speed_bump_ms((round_info or {}).get("market_details"), snapshot.get("now_ms"))
        return max(int(self.settings["latency_ms"]), int(observed), int(bump))

    def order_allowed(self, amount, action="entry_buy", round_gross_spent=0.0):
        account = self.account_snapshot()
        if amount > account["available_cash"] + 1e-9:
            return "资金不足"
        if self.safety:
            return self.safety.check_order({"amount": amount, "available_cash": account["available_cash"],
                    "round_gross_spent": round_gross_spent, "action": action,
                    "daily_realized_pnl": account["daily_realized_pnl"],
                    "total_realized_pnl": account["total_realized_pnl"]})
        return None

    def signal(self, snapshot):
        profile, round_info, now_ms = self.profile, snapshot["round"], snapshot["now_ms"]
        reference = snapshot["reference"]["price"] if snapshot.get("reference") else None
        target = round_info.get("target") if round_info else None
        if reference is None or target is None:
            return None, None
        old = self.ref_at(now_ms - profile["lookback"] * 1000)
        if old is None:
            return None, None
        impulse = reference - old
        info = {"reference": reference, "target": target, "distance": reference - target, "impulse": impulse, "speed": impulse / profile["lookback"]}
        price_view, spot_view, book_view, round_view = self._get_frame_views(snapshot, now_ms, round_info)
        trend_start = price_view.value_at_ms(now_ms - profile["trend_lookback"] * 1000)
        at_open = price_view.value_at_ms(int(round_info["start"] * 1000))
        before_open = price_view.value_at_ms(int((round_info["start"] - profile["trend_lookback"]) * 1000))
        fee_rate = round_info.get("fee_bps")
        prepare_strategy_state(self.strategy_state, price_view.segment_id)
        limits = getattr(self.safety, "LIMITS", None) if self.safety else None
        acct = self.account_snapshot()
        context = dict(info, api_version=API_VERSION, capabilities=CAPABILITIES, params=profile, elapsed=now_ms / 1000 - round_info["start"], remaining=round_info["end"] - now_ms / 1000,
                       trend=reference - trend_start if trend_start is not None else None,
                       prior_trend=at_open - before_open if at_open is not None and before_open is not None else None,
                       fee_rate_bps=fee_rate, price=price_view, book=book_view,
                       rounds=round_view, fees=FeeView(fee_rate),
                       data_quality=data_quality(price_view, round_view, profile, now_ms / 1000 - round_info["start"]),
                       state=self.strategy_state, round={"id": round_info["id"], "start": round_info["start"], "end": round_info["end"], "target": target},
                       position=None, account=acct)
        context.update(build_spot_context(spot_view, reference))
        context.update(gap_safe_statistical_features(price_view))
        if profile.get("requires_round_history"):
            context["recent_rounds"] = round_view.at_elapsed(context["elapsed"], profile.get("stability_lookback_seconds", 3600))
        context.update(snapshot.get("quotes") or {})
        if not context["data_quality"]["ready"]:
            info["data_quality"] = context["data_quality"]
            return None, info
        answer = normalize_entry_decision(self.decide(context))
        info.update(trend=context["trend"], prior_trend=context["prior_trend"])
        if answer:
            info['decision_audit'] = dict(snapshot_id=snapshot.get('_snapshot_id'),source_ms=now_ms,
                clock_source=snapshot.get('_clock_source'),strategy_hash=profile.get('_source_sha256'),
                reference_count=len(self.ref_times),reference_first_ms=self.ref_times[0] if self.ref_times else None,
                spot_count=len(self.spot_times),book_count=len(self.book_features),
                book_sequence=getattr(self,'last_market_book_sequence',None),history_stitched=self.history_stitched,
                account=acct,reason=answer.get('reason'),metadata=answer.get('metadata'))
        return answer, info

    def _check_history_stitch(self):
        if self.history_stitched or self._stitch_in_flight or not self.history_db_path or self.live_start_ms is None:
            return
        now_m = time.monotonic()
        if now_m - self._last_stitch_check < 5.0:
            return
        self._last_stitch_check = now_m
        path = str(self.history_db_path)
        if not path.lower().endswith((".sqlite", ".sqlite3", ".db")):
            return
        live_start = int(self.live_start_ms)
        self._stitch_in_flight = True
        def worker():
            try:
                import sqlite3
                db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
                row = db.execute("SELECT MAX(COALESCE(reference_event_ms,sample_ms,ts*1000)) FROM samples WHERE reference_price IS NOT NULL").fetchone()
                max_ms = int(row[0]) if row and row[0] is not None else 0
                if max_ms >= live_start - 8000:
                    start_s = (live_start - 3600 * 1000) / 1000.0 - 5.0
                    end_s = live_start / 1000.0 + 5.0
                    rows = db.execute(
                        "SELECT COALESCE(reference_event_ms,sample_ms,ts*1000),reference_price FROM samples "
                        "WHERE ts>=? AND ts<=? AND reference_price IS NOT NULL ORDER BY ts",
                        (start_s, end_s),
                    ).fetchall()
                    self._stitch_pending = [(int(s), float(p)) for s, p in rows]
                db.close()
            except Exception:
                pass
            finally:
                self._stitch_in_flight = False
        threading.Thread(target=worker, daemon=True).start()

    def _apply_stitched_history(self):
        rows = self._stitch_pending
        if rows is None:
            return None
        self._stitch_pending = None
        if not rows or not self.ref_times:
            return None
        first_live = self.ref_times[0]
        pre_t, pre_v = [], []
        last_t = -1
        for stamp, price in rows:
            if usable_reference(stamp) and stamp < first_live and stamp > last_t:
                pre_t.append(stamp); pre_v.append(price); last_t = stamp
        if not pre_t:
            self.history_stitched = True
            return None
        # Only mark stitched if the prefix actually connects continuously (<= 8s gap) to live stream
        if first_live - pre_t[-1] <= 8000:
            self.ref_times = pre_t + self.ref_times
            self.ref_values = pre_v + self.ref_values
            cutoff = self.ref_times[-1] - 3600 * 1000
            first = bisect.bisect_left(self.ref_times, cutoff)
            if first:
                del self.ref_times[:first]
                del self.ref_values[:first]
            self.history_stitched = True
            self.ref_segments=list(build_segment_index(self.ref_times))
            self.ref_segment_offset = 0
            self._warmup_cache = None
            return len(pre_t)
        return None

    def warmup_status(self, now_ms, round_start=None):
        pv = PriceSeriesView(
            self.ref_times,
            self.ref_values,
            now_ms,
            segment_starts=self.ref_segments,
            segment_offset=self.ref_segment_offset,
        )
        default_req = max(
            float(self.profile.get("lookback") or 0.0),
            float(self.profile.get("trend_lookback") or 0.0),
        )
        req_sec = float(self.profile.get("continuous_lookback_seconds", default_req) or 0.0)
        req_rounds = int(self.profile.get("min_clean_rounds") or 0)
        hist_sec = float(self.profile.get("history_lookback_seconds", 3600) or 3600)
        cont = pv.continuous_seconds
        seg_id = pv.segment_id
        cache_key = (seg_id, round_start, req_sec, req_rounds, self.history_stitched)
        cached = self._warmup_cache
        if cached is not None and cached[0] == cache_key and cont + 1e-9 >= req_sec:
            return cont, req_sec, cached[1], req_rounds, True, self.history_stitched
        clean_rounds = 0
        if req_rounds > 0 and round_start is not None:
            elapsed = max(0.0, now_ms / 1000.0 - float(round_start))
            clean_rounds = len(RoundHistoryView(pv, float(round_start)).at_elapsed(elapsed, hist_sec))
        ready = (cont + 1e-9 >= req_sec) and (clean_rounds >= req_rounds)
        if ready:
            self._warmup_cache = (cache_key, clean_rounds)
        return cont, req_sec, clean_rounds, req_rounds, ready, self.history_stitched

    def ingest_market(self, snapshot):
        frame_key=(snapshot.get('_transport_epoch'),snapshot.get('_snapshot_id'))
        if frame_key[1] is not None and frame_key==getattr(self,'_ingested_frame_key',None):return
        epoch_id=snapshot.get('_transport_epoch')
        market_id=(snapshot.get('round') or {}).get('market_id')
        if epoch_id!=getattr(self,'market_transport_epoch',None) or market_id!=getattr(self,'history_market_id',None):
            self.book_features.clear()
            self._book_version += 1
            self.last_market_book_sequence=0
            self.market_transport_epoch=epoch_id;self.history_market_id=market_id
        refs=snapshot.get('_shared_reference',())
        if refs:
            start=bisect.bisect_right(refs,(self.ref_times[-1],float('inf'))) if self.ref_times else 0
            for stamp,value in refs[start:]:self.add_reference(stamp,value)
        spots=snapshot.get('_shared_spot',())
        if spots:
            start=bisect.bisect_right(spots,(self.spot_times[-1],float('inf'))) if self.spot_times else 0
            for stamp,value in spots[start:]:self.add_spot(stamp,value)
        previous=getattr(self,'last_market_book_sequence',0)
        fresh=[]
        for item in reversed(snapshot.get('_shared_books',())):
            if item[1]<=previous:break
            fresh.append(item)
        for stamp,sequence,features in reversed(fresh):
            if features.get('market_id')==market_id:
                self.book_features.append((stamp,dict(features)))
                self._book_version += 1
            self.last_market_book_sequence=sequence
        self._ingested_frame_key=frame_key

    def update(self, snapshot):
        self.ingest_market(snapshot)
        if self.account_provider is None and not snapshot.get('_alignment_wait'):
            self.real_account_constraint = snapshot.get('_real_account')
        now_ms, round_info = snapshot["now_ms"], snapshot.get("round")
        strategy_second = now_ms // 1000
        # Match historical replay's deterministic decision phase instead of
        # letting Tk scheduling jitter choose a different quote each run.
        strategy_tick = (now_ms % 1000 >= STRATEGY_TICK_OFFSET_MS and
                         strategy_second != self.last_strategy_second)
        if strategy_tick:
            self.last_strategy_second = strategy_second
        today = datetime.fromtimestamp(now_ms / 1000, TZ).strftime("%Y-%m-%d")
        if today != self.daily_key:
            self.daily_key, self.daily_realized = today, 0.0
        output = []
        if self._entry_status_second != strategy_second:
            self._entry_status_second = strategy_second
            self.entry_status = entry_budget_status(self.profile, self.account_snapshot())
            marker = (self.entry_status['blocked'], self.entry_status['reason'], bool(self.real_account_constraint))
            if marker != self._entry_status_key:
                previous = self._entry_status_key
                self._entry_status_key = marker
                if self.entry_status['blocked'] or previous is not None:
                    output.append(self.event('risk_status', self.entry_status['text'] if self.entry_status['blocked'] else '入场额度已恢复：'+self.entry_status['text'], **{k:v for k,v in self.entry_status.items() if k!='text'}))
        if snapshot.get("reference"):
            ev_ms = snapshot["reference"]["event_ms"]
            if self.live_start_ms is None and ev_ms is not None:
                self.live_start_ms = int(ev_ms)
            self.add_reference(ev_ms, snapshot["reference"]["price"])
            stitched = self._apply_stitched_history()
            if stitched:
                output.append(self.event("status", "✓ 历史数据库已与实时流重合对接（无缝补齐过去1小时连续数据，共%d条）" % stitched))
            elif not self.history_stitched:
                self._check_history_stitch()
        if snapshot.get("spot") and snapshot["spot"].get("price") is not None:
            s_ms = snapshot["spot"].get("event_ms") or snapshot["spot"].get("recv_ms") or now_ms
            self.add_spot(s_ms, snapshot["spot"]["price"])
        if round_info and snapshot.get("quotes"):
            if self.state_round_id != round_info["id"]:
                self.state_round_id = round_info["id"]
                self.strategy_state["round"] = {"_filled_entries": 0, "_filled_spent": 0.0}
                self.resting_order = None
                self.diagnostic_keys.clear()
            features = dict(snapshot["quotes"])
            features["order_count"] = (snapshot.get("book") or {}).get("orderCount")
            if '_shared_books' not in snapshot and (strategy_tick or not self.book_features or self.book_features[-1][1] != features):
                self.book_features.append((now_ms, features))
                self._book_version += 1
        if self.pending and now_ms >= self.pending["due_ms"]:
            output.extend(self.execute_pending(snapshot))
        if self.resting_order and not self.position:
            output.extend(self._manage_resting_order(snapshot))
        if self.position and now_ms >= self.position.get("end_ms", float("inf")):
            output.extend(self.settle_expired_position(now_ms))
        if not round_info or not snapshot.get("book") or not snapshot.get("connected") or not snapshot.get("tradable", True):
            return output
        if self.position and self.position["round_id"] != round_info["id"]:
            if now_ms - self.position.get("end_ms", now_ms) <= 10000:
                return output
            output.append(self.event("unresolved", "跨局前未能可靠退出，纸面仓位已隔离"))
            self.unresolved_count += 1
            day = datetime.fromtimestamp(now_ms / 1000, TZ).strftime('%Y-%m-%d')
            self.unresolved_by_day[day] = self.unresolved_by_day.get(day, 0) + 1
            self.position = self.pending = None
        if self.position:
            if strategy_tick:
                output.extend(self.manage_position(snapshot))
            return output
        if self.pending or self.resting_order or round_info["id"] in self.traded_rounds:
            return output
        if not strategy_tick:
            return output
        elapsed = now_ms / 1000 - round_info["start"]
        if not self.profile["entry_start"] <= elapsed <= self.profile["entry_end"]:
            return output
        # No actual fill is required to evaluate a paper strategy.
        # Pending orders still use configured/observed/market delays below.
        plan, info = self.signal(snapshot)
        if not plan:
            quality = (info or {}).get("data_quality") if info else None
            if quality and not quality.get("ready", True):
                cont_s = float(quality.get("continuous_seconds") or 0.0)
                req_s = float(quality.get("required_continuous_seconds") or 0.0)
                c_r = int(quality.get("clean_rounds") or 0)
                r_r = int(quality.get("required_clean_rounds") or 0)
                if r_r > 0 and c_r < r_r:
                    dmsg = "策略暂不判断：连续完整历史局数不足（%d / %d 局，等待历史库重合对接中）" % (c_r, r_r)
                else:
                    dmsg = "策略暂不判断：连续历史数据不足（已连续 %.0f / %.0f 秒）" % (cont_s, req_s)
                output.extend(self.diagnostic_once(
                    "data_incomplete",
                    dmsg,
                    data_quality=quality,
                    round_id=round_info["id"],
                ))
            return output
        if self.account_provider is None and int(time.time()*1000)-now_ms>int(self.settings.get('signal_max_age_seconds',2)*1000):
            return output+self.diagnostic_once('stale_computation','模拟信号计算完成时已过期，本次不成交')
        side = plan["side"]
        buy_levels, sell_levels = levels(snapshot["book"], round_info, side, True), levels(snapshot["book"], round_info, side, False)
        if not buy_levels or not sell_levels:
            output.extend(self.diagnostic_once(
                "one_sided_book_%s" % side,
                "策略信号未执行：%s侧盘口单边或缺少可成交档位" % ("涨" if side == "up" else "跌"),
                side=side,
                buy_levels=len(buy_levels),
                sell_levels=len(sell_levels),
                round_id=round_info["id"],
            ))
            return output
        ask, bid = buy_levels[0][0], sell_levels[0][0]
        order_type = plan.get("order_type", "market")
        check_px = plan["limit_price"] if order_type == "limit_post_only" else ask
        if not self.profile["min_entry_ask"] <= check_px <= self.profile["max_entry_ask"] or ask - bid > self.profile["max_spread"]:
            output.extend(self.diagnostic_once(
                "quote_filter_%s" % side,
                "策略信号未执行：报价或买卖差超过策略允许范围",
                side=side, ask=ask, bid=bid, spread=ask-bid,
                min_ask=self.profile["min_entry_ask"], max_ask=self.profile["max_entry_ask"],
                max_spread=self.profile["max_spread"], round_id=round_info["id"],
            ))
            return output
        amount = float(plan.get("amount", self.profile["stake"]))
        if self.sizer:
            amount = float(self.sizer(dict(params=self.profile, side=side, elapsed=elapsed, remaining=round_info["end"] - now_ms / 1000,
                ask=ask, bid=bid, spread=ask-bid, ask_depth=buy_levels[0][1], bid_depth=sell_levels[0][1], available_cash=self.cash, **info)))
        if not finite(amount) or amount <= 0:
            output.append(self.event("error", "策略返回了无效投入金额"))
            self.traded_rounds.add(round_info["id"])
            return output
        refusal = self.order_allowed(amount)
        if refusal:
            output.append(self.event("blocked", "安全规则拒绝入场：" + refusal))
            self.traded_rounds.add(round_info["id"])
            return output
        if order_type == "limit_post_only":
            remaining_s = round_info["end"] - now_ms / 1000.0
            if remaining_s <= float(plan.get("cancel_remaining", 20.0)):
                return output
            if self.settings.get("real_limit_direct"):
                spot_now = (snapshot.get("spot") or {}).get("price")
                st_feat = self.statistical_features(now_ms, info.get("reference")) if info.get("reference") is not None else {}
                output.append(self.event(
                    "limit_buy",
                    "Maker限价挂单(Post-Only)：买%s %.2f USDT @ %.4f" % ("涨" if side == "up" else "跌", amount, plan["limit_price"]),
                    side=side, amount=amount, limit_price=float(plan["limit_price"]),
                    ttl_seconds=float(plan.get("ttl_seconds", 12.0)),
                    cancel_remaining=float(plan.get("cancel_remaining", 20.0)),
                    cancel_on_spot_shock_sigma=plan.get("cancel_on_spot_shock_sigma"),
                    place_spot=spot_now, place_sigma=st_feat.get("volatility_per_s") or 3.0,
                    hold_to_settlement=bool(plan.get("hold_to_settlement", True)),
                    reason=plan.get("reason"), round_id=round_info["id"],
                ))
                return output
            base_lat = int(self.settings.get("latency_ms", 0) or 0)
            spot_now = (snapshot.get("spot") or {}).get("price")
            st_feat = self.statistical_features(now_ms, info.get("reference")) if info.get("reference") is not None else {}
            self.resting_order = {
                "round_id": round_info["id"], "side": side, "amount": amount,
                "limit_price": float(plan["limit_price"]), "placed_ms": now_ms + base_lat,
                "active": False, "ttl_seconds": float(plan.get("ttl_seconds", 12.0)),
                "cancel_remaining": float(plan.get("cancel_remaining", 20.0)),
                "shock_sigma": plan.get("cancel_on_spot_shock_sigma"),
                "place_spot": spot_now, "place_sigma": st_feat.get("volatility_per_s") or 3.0,
                "cancel_due_ms": None, "cancel_reason": None, "entry_elapsed": elapsed,
                "info": info, "plan": plan,
            }
            output.append(self.event("limit_place", "提交Maker挂单：%s %.2f U @ %.4f" % ("涨" if side == "up" else "跌", amount, plan["limit_price"]),
                                     side=side, amount=amount, limit_price=plan["limit_price"], round_id=round_info["id"]))
            return output
        latency = self._order_latency_ms(snapshot, round_info)
        if self.account_provider is None and now_ms + latency + PRE_CLOSE_BUY_GUARD_MS >= int(round_info["end"] * 1000):
            return output + self.diagnostic_once(
                "too_close_to_expiry",
                "策略信号未执行：距离关盘不足10秒保护期",
                round_id=round_info["id"],
            )
        limit_price = buy_limit_price(ask, self._slippage_bps())
        self.pending = {"kind": "buy", "due_ms": now_ms + latency, "round_id": round_info["id"], "side": side, "amount": amount, "entry_elapsed": elapsed, "info": info, "plan": plan, "limit_price":limit_price, "decision_ask": ask}
        safety_reentry = bool((getattr(self.safety, "LIMITS", None) or {}).get("allow_reentry", False))
        if not (safety_reentry and self.profile.get("allow_reentry")):
            self.traded_rounds.add(round_info["id"])
        output.append(self.event("signal", "信号：%s，计划投入 %.2f USDT" % ("涨" if side == "up" else "跌", amount),
                                 decision_audit=info.get('decision_audit'),limit_price=limit_price,latency_ms=latency))
        return output

    def _manage_resting_order(self, snapshot):
        ro = self.resting_order
        round_info = snapshot.get("round")
        now_ms = snapshot["now_ms"]
        if not ro or not round_info or ro["round_id"] != round_info["id"]:
            self.resting_order = None
            return []
        if now_ms < ro["placed_ms"] or not snapshot.get("book"):
            return []
        buy_levels = levels(snapshot["book"], round_info, ro["side"], True)
        sell_levels = levels(snapshot["book"], round_info, ro["side"], False)
        if not ro["active"]:
            if not maker_post_only_valid(ro["limit_price"], buy_levels):
                self.resting_order = None
                return [self.event("limit_cancel", "Post-Only挂单触碰卖一被拒，已撤回", side=ro["side"], round_id=round_info["id"])]
            ro["active"] = True
        if now_ms >= ro["placed_ms"] + MAKER_MIN_REST_MS and buy_levels:
            m_det = {}
            qty = maker_buy_filled(ro["limit_price"], ro["amount"], buy_levels, fee_bps=MAKER_FEE_BPS, strict_cross=True, breakdown=m_det)
            if qty is not None:
                self.resting_order = None
                self.record_fees(m_det.get("fees_usdt", 0.0), now_ms)
                self.cash -= ro["amount"]
                self.strategy_state["round"]["_filled_entries"] = int(self.strategy_state["round"].get("_filled_entries", 0)) + 1
                self.strategy_state["round"]["_filled_spent"] = float(self.strategy_state["round"].get("_filled_spent", 0.0)) + ro["amount"]
                safety_reentry = bool((getattr(self.safety, "LIMITS", None) or {}).get("allow_reentry", False))
                if not (safety_reentry and self.profile.get("allow_reentry")):
                    self.traded_rounds.add(round_info["id"])
                plan = ro.get("plan") or {}
                info = ro["info"]
                self.position = {
                    "fees_usdt": m_det.get("fees_usdt", 0.0), "round_id": round_info["id"], "side": ro["side"],
                    "shares": qty, "cost": ro["amount"], "proceeds": 0.0, "flipped": False,
                    "entry_ms": now_ms, "entry_elapsed": now_ms / 1000.0 - round_info["start"], "peak_pnl": None,
                    "target": round_info.get("target"), "end_ms": int(round_info["end"] * 1000), "info": info,
                    "hold_to_settlement": bool(plan.get("hold_to_settlement", True)),
                    "metadata": dict(plan.get("metadata") or {}, order_type="limit_post_only", limit_price=ro["limit_price"]),
                    "entry_reference": info.get("reference"), "entry_distance": info.get("distance"),
                    "entry_impulse": info.get("impulse"), "entry_speed": info.get("speed"),
                    "entry_ask": ro["limit_price"], "entry_bid": sell_levels[0][0] if sell_levels else ro["limit_price"],
                    "entry_book_recv_ms": snapshot.get("book_recv_ms"),
                    "entry_reference_event_ms": (snapshot.get("reference") or {}).get("event_ms"),
                }
                self.trade_count += 1
                return [self.event("buy", "Maker限价成交(0%%费率)：买%s %.2f USDT @ %.4f" % ("涨" if ro["side"] == "up" else "跌", ro["amount"], ro["limit_price"]),
                                   amount=ro["amount"], side=ro["side"], limit_price=ro["limit_price"], round_id=round_info["id"])]
        if ro["cancel_due_ms"] is not None and now_ms >= ro["cancel_due_ms"]:
            reason = ro.get("cancel_reason") or "cancel"
            self.resting_order = None
            return [self.event("limit_cancel", "Maker挂单已撤单（%s）" % reason, side=ro["side"], reason=reason, round_id=round_info["id"])]
        if ro["cancel_due_ms"] is None:
            age_rest = (now_ms - ro["placed_ms"]) / 1000.0
            remaining_s = round_info["end"] - now_ms / 1000.0
            c_reason = None
            if remaining_s <= ro["cancel_remaining"]:
                c_reason = "near_expiry_cancel"
            elif age_rest >= ro["ttl_seconds"]:
                c_reason = "ttl_expired"
            elif ro.get("shock_sigma") is not None and ro.get("place_spot") is not None:
                spot_now = (snapshot.get("spot") or {}).get("price")
                if finite(spot_now) and finite(ro.get("place_sigma")):
                    d_sign = 1.0 if ro["side"] == "up" else -1.0
                    adv = -(float(spot_now) - float(ro["place_spot"])) * d_sign
                    if adv >= float(ro["shock_sigma"]) * float(ro["place_sigma"]) * math.sqrt(max(1.0, age_rest)):
                        c_reason = "adverse_spot_shock"
            if c_reason is not None:
                ro["cancel_due_ms"] = now_ms + int(self.settings.get("latency_ms", 0) or 0)
                ro["cancel_reason"] = c_reason
        return []

    def execute_pending(self, snapshot):
        pending, round_info = self.pending, snapshot.get("round")
        self.pending = None
        if not pending or not round_info or pending["round_id"] != round_info["id"] or not snapshot.get("book"):
            return [self.event("cancel", "订单到达时盘口不可用，已取消")]
        if not snapshot.get('connected') or not snapshot.get('tradable',True):
            return [self.event('cancel','订单到达时市场暂停撮合或行情断开，本单不成交')]
        if self.account_provider is None and (snapshot['now_ms']-pending['due_ms']>1500 or int(time.time()*1000)-snapshot['now_ms']>int(self.settings.get('signal_max_age_seconds',2)*1000)):
            return [self.event('cancel','模拟计算错过订单到达时刻，本单不补成交')]
        fee = round_info.get("fee_bps")
        if fee is None:
            return [self.event("cancel", "市场手续费未知，拒绝模拟成交")]
        if not snapshot.get("tradable", True):
            if pending["kind"] == "sell" and snapshot["now_ms"] < int(round_info["end"] * 1000):
                self.pending = dict(pending, due_ms=snapshot["now_ms"] + 250)
                return []
            return [self.event("cancel", "市场状态不可交易，订单被拒绝")]
        if pending["kind"] == "buy":
            buy_levels = levels(snapshot["book"], round_info, pending["side"], True)
            sell_levels = levels(snapshot["book"], round_info, pending["side"], False)
            if self.account_provider is None:
                budget = entry_budget_status(self.profile, self.account_snapshot())
                if pending['amount'] > budget['available']+1e-9:
                    return [self.event('cancel','订单到达时额度不足，取消模拟买入', **{k:v for k,v in budget.items() if k!='text'})]
                buy_levels = filter_buy_levels(buy_levels, pending.get('limit_price'))
                min_ask_floor = self.profile.get("min_entry_ask")
                if buy_levels and min_ask_floor is not None and float(buy_levels[0][0]) < float(min_ask_floor) - 0.05 - 1e-9:
                    return [self.event("cancel", "订单到达时盘口闪跌破策略最低买价保护(%.3f < %.3f)，取消模拟成交" % (float(buy_levels[0][0]), float(min_ask_floor) - 0.05))]
            details = {}
            quantity = buy(buy_levels, pending["amount"], fee, details)
            if quantity is None:
                return [self.event("cancel", "订单限价范围内深度不足，FOK取消，本单不成交")]
            self.record_fees(details["fees_usdt"], snapshot["now_ms"])
            self.cash -= pending["amount"]
            self.strategy_state["round"]["_filled_entries"] = int(self.strategy_state["round"].get("_filled_entries", 0)) + 1
            self.strategy_state["round"]["_filled_spent"] = float(self.strategy_state["round"].get("_filled_spent", 0.0)) + pending["amount"]
            plan = pending.get("plan") or {}
            info = pending["info"]
            self.position = {"fees_usdt": details["fees_usdt"], "round_id": round_info["id"], "side": pending["side"], "shares": quantity, "cost": pending["amount"], "proceeds": 0.0, "flipped": False, "entry_ms": snapshot["now_ms"], "entry_elapsed": pending.get("entry_elapsed"), "peak_pnl": None, "target": round_info.get("target"), "end_ms": int(round_info["end"]*1000), "info": info, "hold_to_settlement": bool(plan.get("hold_to_settlement")), "metadata": plan.get("metadata") or {},
                "entry_reference": info.get("reference"), "entry_distance": info.get("distance"),
                "entry_impulse": info.get("impulse"), "entry_speed": info.get("speed"),
                "entry_ask": buy_levels[0][0] if buy_levels else None,
                "entry_bid": sell_levels[0][0] if sell_levels else None,
                "entry_book_recv_ms": snapshot.get("book_recv_ms"),
                "entry_reference_event_ms": (snapshot.get("reference") or {}).get("event_ms")}
            self.trade_count += 1
            return [self.event("buy", "模拟买%s %.2f USDT" % ("涨" if pending["side"] == "up" else "跌", pending["amount"]),
                               amount=pending["amount"], side=pending["side"], round_id=round_info["id"],
                               limit_price=pending.get("limit_price"), decision_ask=pending.get("decision_ask"))]
        position = self.position
        if not position:
            return []
        if pending["kind"] == "flip":
            other, amount = pending["side"], pending["amount"]
            buy_details, sell_details = {}, {}
            flip_asks = levels(snapshot["book"], round_info, other, True)
            flip_bids = levels(snapshot["book"], round_info, position["side"], False)
            if self.account_provider is None:
                flip_asks = filter_buy_levels(flip_asks, pending.get("buy_limit_price"))
                flip_bids = filter_sell_levels(flip_bids, pending.get("sell_limit_price"))
            new_shares = buy(flip_asks, amount, fee, buy_details)
            old_return = sell(flip_bids, position["shares"], fee, sell_details)
            if new_shares is None or old_return is None:
                return [self.event("cancel", "换边到达时盘口深度不足，保留原仓")]
            paid = buy_details["fees_usdt"] + sell_details["fees_usdt"]
            self.record_fees(paid, snapshot["now_ms"])
            position["fees_usdt"] = position.get("fees_usdt", 0.0) + paid
            old_side = position["side"]
            self.cash += old_return - amount
            position["cost"] += amount
            position["proceeds"] = position.get("proceeds", 0.0) + old_return
            position["side"] = other
            position["shares"] = new_shares
            position["flipped"] = True
            position["peak_pnl"] = None
            position["entry_ms"] = snapshot["now_ms"]
            position["metadata"] = dict(position.get("metadata") or {}, flipped_from=old_side)
            return [self.event("flip", "模拟换边：先买%s %.2f USDT，再卖出原%s仓" %
                               ("涨" if other == "up" else "跌", amount, "涨" if old_side == "up" else "跌"),
                               old_side=old_side, new_side=other, amount=amount, old_return=old_return,
                               round_id=round_info["id"], buy_limit_price=pending.get("buy_limit_price"))]
        details = {}
        raw_sell = levels(snapshot["book"], round_info, position["side"], False)
        sell_lvls = filter_sell_levels(raw_sell, pending.get("limit_price")) if self.account_provider is None else raw_sell
        returned = sell(sell_lvls, position["shares"], fee, details)
        if returned is None:
            retry_ms = 1500 if self.account_provider is None else 250
            new_limit = sell_limit_price(raw_sell[0][0], self._slippage_bps()) if (self.account_provider is None and raw_sell) else pending.get("limit_price")
            self.pending = dict(pending, due_ms=snapshot["now_ms"] + retry_ms, limit_price=new_limit)
            return []
        self.record_fees(details["fees_usdt"], snapshot["now_ms"])
        position["fees_usdt"] = position.get("fees_usdt", 0.0) + details["fees_usdt"]
        gross_return = position.get("proceeds", 0.0) + returned
        pnl = gross_return - position["cost"]
        self.cash += returned
        self.realized += pnl
        self.daily_realized += pnl
        self.wins += pnl > 0
        self.losses += pnl < 0
        reason = pending.get("reason", "exit")
        trade = {"fees_usdt": position.get("fees_usdt"), "round_id": position["round_id"], "side": position["side"], "cost": position["cost"], "returned": gross_return,
                 "pnl": pnl, "reason": reason, "flipped": bool(position.get("flipped")), "entry_ms": position["entry_ms"], "exit_ms": snapshot["now_ms"],
                 "entry_reference": position.get("entry_reference"), "entry_distance": position.get("entry_distance"),
                 "entry_impulse": position.get("entry_impulse"), "entry_speed": position.get("entry_speed"),
                 "entry_ask": position.get("entry_ask"), "entry_bid": position.get("entry_bid"),
                 "entry_book_recv_ms": position.get("entry_book_recv_ms"),
                 "entry_reference_event_ms": position.get("entry_reference_event_ms")}
        self.closed_trades.append(trade)
        equity = self.initial_cash + self.realized
        self.equity_peak = max(self.equity_peak, equity)
        self.max_drawdown = max(self.max_drawdown, self.equity_peak - equity)
        self.position = None
        return [self.event("sell", "模拟卖出，净盈亏 %+.4f USDT（%s）" % (pnl, reason), **trade)]

    def manage_position(self, snapshot):
        round_info, now_ms = snapshot["round"], snapshot["now_ms"]
        fee = round_info.get("fee_bps")
        if fee is None:
            return []
        sell_levels = levels(snapshot["book"], round_info, self.position["side"], False)
        returned = sell(sell_levels, self.position["shares"], fee)
        if returned is None:
            return []
        pnl = self.position.get("proceeds", 0.0) + returned - self.position["cost"]
        self.last_mark = pnl
        peak = self.position.get("peak_pnl")
        peak = pnl if peak is None else max(peak, pnl)
        self.position["peak_pnl"] = peak
        reason = None
        if self.safety:
            reason = self.safety.force_exit({"net_profit": pnl})
        hold = bool(self.position.get("hold_to_settlement"))
        if reason is None and self.exit_rule and not hold:
            reference = snapshot["reference"]["price"] if snapshot.get("reference") else None
            target = round_info.get("target")
            price_view, spot_view, book_view, round_view = self._get_frame_views(snapshot, now_ms, round_info)
            prepare_strategy_state(self.strategy_state, price_view.segment_id)
            limits = getattr(self.safety, "LIMITS", None) if self.safety else None
            acct = self.account_snapshot()
            position_view = {"side": self.position["side"], "cost": self.position["cost"], "shares": self.position["shares"],
                "entry_elapsed": self.position.get("entry_elapsed"), "net_profit": pnl, "peak_net_profit": peak,
                "drawdown_from_peak": peak-pnl, "age_seconds": (now_ms-self.position["entry_ms"])/1000,
                "hold_to_settlement": hold, "metadata": self.position.get("metadata") or {}}
            context = {"api_version": API_VERSION, "capabilities": CAPABILITIES, "params": self.profile,
                "reference": reference, "target": target, "distance": reference-target if reference is not None and target is not None else None,
                "elapsed": now_ms/1000-round_info["start"], "remaining": round_info["end"]-now_ms/1000,
                "fee_rate_bps": fee, "price": price_view,
                "book": book_view,
                "rounds": round_view, "fees": FeeView(fee), "state": self.strategy_state,
                "data_quality": data_quality(price_view, round_view, self.profile, now_ms/1000-round_info["start"]),
                "round": {"id": round_info["id"], "start": round_info["start"], "end": round_info["end"], "target": target},
                "position": position_view, "account": acct, "net_profit": pnl, "peak_net_profit": peak,
                "entry_elapsed": self.position.get("entry_elapsed"), "gross_cost": self.position["cost"]}
            context.update(build_spot_context(spot_view, reference))
            context.update(gap_safe_statistical_features(price_view) if reference is not None else {})
            context.update(snapshot.get("quotes") or {})
            reason = normalize_exit_decision(self.exit_rule(context))
        cutoff_ms = int((round_info["end"] - self.profile["exit_remaining"]) * 1000)
        if reason is None and not hold and now_ms >= cutoff_ms:
            reason = "time_exit"
        if reason and not self.pending:
            latency = self._order_latency_ms(snapshot, round_info)
            limit_price = sell_limit_price(sell_levels[0][0], self._slippage_bps()) if self.account_provider is None else None
            self.pending = {"kind": "sell", "due_ms": now_ms + latency, "round_id": round_info["id"], "reason": reason, "limit_price": limit_price}
            return [self.event("exit", "触发退出：" + reason)]
        if not hold and not self.pending and self.profile.get("flip_multiple", 0) and not self.position.get("flipped"):
            reference = snapshot["reference"]["price"] if snapshot.get("reference") else None
            old_reference = self.ref_at(now_ms - int(self.profile["lookback"] * 1000))
            if reference is not None and old_reference is not None:
                impulse = reference - old_reference
                wrong = impulse < 0 if self.position["side"] == "up" else impulse > 0
                if wrong and abs(impulse) >= self.profile.get("flip_min_impulse", float("inf")):
                    other = "down" if self.position["side"] == "up" else "up"
                    amount = self.position["cost"] * float(self.profile["flip_multiple"])
                    latency = self._order_latency_ms(snapshot, round_info)
                    if self.account_provider is None and now_ms + latency + PRE_CLOSE_BUY_GUARD_MS >= int(round_info["end"] * 1000):
                        return []
                    refusal = self.order_allowed(amount, "flip_buy", self.position["cost"])
                    if refusal:
                        return [self.event("blocked", "安全规则拒绝换边：" + refusal)]
                    buy_lim = sell_lim = None
                    if self.account_provider is None:
                        other_asks = levels(snapshot["book"], round_info, other, True)
                        if not other_asks or not sell_levels:
                            return []
                        slip_bps = self._slippage_bps()
                        buy_lim = buy_limit_price(other_asks[0][0], slip_bps)
                        sell_lim = sell_limit_price(sell_levels[0][0], slip_bps)
                    self.pending = {"kind": "flip", "due_ms": now_ms + latency,
                                    "round_id": round_info["id"], "side": other, "amount": amount,
                                    "buy_limit_price": buy_lim, "sell_limit_price": sell_lim}
                    return [self.event("flip_signal", "方向转弱，计划先买%s再卖原仓" % ("涨" if other == "up" else "跌"))]
        return []

    def settle_expired_position(self, now_ms):
        position = self.position
        if not position:
            return []
        end_ms = int(position["end_ms"])
        latest_ref_ms = self.ref_times[-1] if self.ref_times else -1
        if latest_ref_ms < end_ms and now_ms - end_ms < 3500:
            return []
        final = self.ref_at(end_ms, max_age_ms=10000)
        target = position.get("target")
        if final is None or target is None:
            if now_ms - position["end_ms"] <= 10000:
                return []
            self.unresolved_count += 1
            self.position = None
            return [self.event("unresolved", "到期参考价不可用，纸面仓位列为不确定")]
        payouts=price_payout_factors(target,final)
        if payouts is None:
            return []
        returned=position['shares']*payouts[0 if position['side']=='up' else 1]
        gross_return = position.get("proceeds", 0.0) + returned
        pnl = gross_return - position["cost"]
        self.cash += returned;self.realized += pnl;self.daily_realized += pnl
        self.wins += pnl > 0;self.losses += pnl < 0;self.last_mark = pnl
        trade = {"fees_usdt": position.get("fees_usdt"), "round_id": position["round_id"], "side": position["side"], "cost": position["cost"], "returned": gross_return,
                 "pnl": pnl, "reason": "settlement", "flipped": bool(position.get("flipped")), "entry_ms": position["entry_ms"], "exit_ms": position["end_ms"],
                 "entry_reference": position.get("entry_reference"), "entry_distance": position.get("entry_distance"),
                 "entry_impulse": position.get("entry_impulse"), "entry_speed": position.get("entry_speed"),
                 "entry_ask": position.get("entry_ask"), "entry_bid": position.get("entry_bid"),
                 "entry_book_recv_ms": position.get("entry_book_recv_ms"),
                 "entry_reference_event_ms": position.get("entry_reference_event_ms")}
        self.closed_trades.append(trade)
        equity = self.initial_cash + self.realized;self.equity_peak = max(self.equity_peak, equity);self.max_drawdown = max(self.max_drawdown, self.equity_peak - equity)
        self.position = None
        return [self.event("settlement", "到期结算，净盈亏 %+.4f USDT" % pnl, **trade)]

    def force_close(self, snapshot):
        if getattr(self,'comparison_frozen',False):return
        if not self.position or not snapshot or not snapshot.get("round") or not snapshot.get("book"):
            return
        self.pending = {"kind": "sell", "due_ms": snapshot["now_ms"], "round_id": self.position["round_id"], "reason": "manual_stop"}
        self.execute_pending(snapshot)

    def purge_market_data(self):
        self.refs.clear()
        self.spots.clear()
        self.ref_times.clear()
        self.ref_values.clear()
        self.ref_segments.clear()
        self.ref_segment_offset = 0
        self.spot_times.clear();self.spot_values.clear();self.spot_segments.clear()
        self.spot_segment_offset = 0
        self.book_features.clear()
        self._book_version += 1
        self._warmup_cache = None

    def record_fees(self, amount, now_ms):
        # Informational ledger only: fills have already deducted the fee.
        self.fees_usdt += amount
        day = datetime.fromtimestamp(now_ms / 1000, TZ).strftime("%Y-%m-%d")
        self.fees_by_day[day] = self.fees_by_day.get(day, 0.0) + amount

    def daily_rows(self):
        groups = {}
        for trade in self.closed_trades:
            day = datetime.fromtimestamp(trade["exit_ms"] / 1000, TZ).strftime("%Y-%m-%d")
            groups.setdefault(day, []).append(trade)
        days = sorted(set(groups) | set(self.fees_by_day) | set(self.unresolved_by_day) | {self.daily_key}, reverse=True)
        limit = (getattr(self.safety, "LIMITS", {}) if self.safety else {}).get("max_daily_loss_usdt")
        rows = []
        for day in days:
            trades = groups.get(day, [])
            pnl = sum(t["pnl"] for t in trades)
            # Current-day account includes the risk ledger inherited at start.
            risk_pnl = self.daily_realized if day == self.daily_key else pnl
            locked = finite(limit) and risk_pnl <= -float(limit) + 1e-9
            running = risk_pnl - pnl
            trigger_time, trigger_loss = '', None
            for trade in sorted(trades, key=lambda item: item['exit_ms']):
                running += trade['pnl']
                if finite(limit) and running <= -float(limit) + 1e-9:
                    trigger_time = local(trade['exit_ms'] / 1000)
                    trigger_loss = -running
                    break
            rows.append(dict(day=day, known_net_profit=pnl, fees_usdt=self.fees_by_day.get(day, 0.0),
                             closed_rounds=len(trades), winning_rounds=sum(t["pnl"] > 0 for t in trades),
                             losing_rounds=sum(t["pnl"] < 0 for t in trades), trades=trades,
                             risk_status="单日爆仓" if locked else "正常", risk_pnl=risk_pnl,
                             liquidation_time=trigger_time, liquidation_loss=trigger_loss,
                             uncertain_rounds=self.unresolved_by_day.get(day, 0),
                             note="本次会话收益；今日风控累计含继承账本 %+.4f U" % risk_pnl if day == self.daily_key else "本次会话记录"))
        if getattr(self,'alignment_note',None):
            for row in rows:row['note']+='；'+self.alignment_note
        return rows

    def report(self):
        trades = list(self.closed_trades)
        count = len(trades)
        amounts = {"1": 0, "2": 0, "5": 0, "other": 0}
        reasons = {}
        for trade in trades:
            key = str(int(trade["cost"])) if trade["cost"] in (1.0, 2.0, 5.0) else "other"
            amounts[key] += 1
            reasons[trade["reason"]] = reasons.get(trade["reason"], 0) + 1
        average = self.realized / count if count else 0.0
        return {
            "strategy": self.profile["name"],
            "strategy_profile": copy.deepcopy(self.profile),
            "execution_model": "FOK_DEPTH_WALK",
            "latency_ms": self.settings.get("latency_ms"),
            "signal_max_age_seconds": self.settings.get("signal_max_age_seconds"),
            "book_max_age_ms": BOOK_MAX_AGE_MS,
            "started_at": local(self.started_ms / 1000),
            "ended_at": local(time.time()),
            "duration_seconds": max(0, int(time.time() * 1000) - self.started_ms) // 1000,
            "realized_pnl": round(self.realized, 8),
            "fees_usdt": round(self.fees_usdt, 8),
            "fee_model": "MARKET_TAKER_BUY_SHARES_SELL_USDT",
            "ending_cash": round(self.cash, 8),
            "closed_trades": count,
            "wins": self.wins,
            "losses": self.losses,
            "win_rate": round(self.wins / count, 6) if count else 0.0,
            "average_pnl": round(average, 8),
            "max_realized_drawdown": round(self.max_drawdown, 8),
            "unresolved": self.unresolved_count,
            "position_sizes": amounts,
            "exit_reasons": reasons,
            "trades": trades,
        }


    def account_snapshot(self):
        limits = getattr(self.safety, "LIMITS", None) if self.safety else None
        if self.account_provider is not None:
            actual = self.account_provider()
            return build_account_context(actual["available_cash"], actual["daily_realized_pnl"], actual["total_realized_pnl"], limits)
        actual = self.real_account_constraint
        if actual:
            return build_account_context(min(self.cash, actual['available_cash']),
                min(self.daily_realized, actual['daily_realized_pnl']),
                min(self.realized, actual['total_realized_pnl']), limits)
        return build_account_context(self.cash, self.daily_realized, self.realized, limits)


class LiveSimulationPanel:
    CHART_WINDOW_SECONDS = 180
    BG = "#0b1220"
    CARD = "#111c2d"
    BORDER = "#1e293b"
    TEXT = "#f1f5f9"
    MUTED = "#94a3b8"
    GREEN = "#10b981"
    RED = "#f43f5e"
    ACCENT = "#38bdf8"

    def __init__(self, parent, tk, ttk, callbacks):
        self.parent, self.tk, self.ttk, self.cb = parent, tk, ttk, callbacks
        self.feed = self.session = None
        self.running = False
        self.locked = False
        self.started_at = None
        self.last_snapshot = None
        self.messages = queue.Queue()
        self.price_points = []
        self.last_chart_second = None
        self.saved_daily = None
        self.warmup_announced = False
        self.build()
        self.refresh_profiles()
        parent.after(200, self.tick)

    def label(self, parent, text="", variable=None, size=11, color=None, bold=False, **pack):
        widget = self.tk.Label(parent, text=text, textvariable=variable, bg=parent.cget("bg"), fg=color or self.TEXT,
                               font=("Microsoft YaHei", size, "bold" if bold else "normal"), anchor=pack.pop("anchor", "w"))
        widget.pack(**pack)
        return widget

    def build(self):
        tk, ttk = self.tk, self.ttk
        self.parent.configure(bg=self.BG)
        header = tk.Frame(self.parent, bg=self.BG, padx=22, pady=16);header.pack(fill="x")
        self.label(header, "实时模拟盘（已合并影子模拟）", size=23, bold=True, side="left")
        self.live_status = tk.StringVar(value="未启动 · 模拟与影子逻辑已统一 · 不发送真实订单")
        self.label(header, variable=self.live_status, size=11, color=self.MUTED, side="right")

        control = tk.Frame(self.parent, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=18, pady=12);control.pack(fill="x", padx=22, pady=(0, 10))
        left = tk.Frame(control, bg=self.CARD);left.pack(side="left", fill="x", expand=True)
        self.label(left, "策略", size=9, color=self.MUTED, side="top", anchor="w")
        self.strategy_var = tk.StringVar()
        self.strategy_controls = left
        buttons = tk.Frame(control, bg=self.CARD);buttons.pack(side="right")
        self.start_btn = tk.Button(buttons, text="▶ 开始实时模拟", command=self.start, bg=self.GREEN, fg="#04140f", font=("Microsoft YaHei UI", 11, "bold"), relief="flat", cursor="hand2", padx=18, pady=9);self.start_btn.pack(side="left", padx=4)
        self.stop_btn = tk.Button(buttons, text="停止", command=self.stop, state="disabled", bg="#f59e0b", fg="#1a1104", font=("Microsoft YaHei UI", 11, "bold"), relief="flat", cursor="hand2", padx=14, pady=9);self.stop_btn.pack(side="left", padx=4)
        self.reset_risk_btn = tk.Button(buttons, text="重置今日额度", command=self.reset_daily_risk, bg="#6366f1", fg="white", font=("Microsoft YaHei UI", 10, "bold"), relief="flat", cursor="hand2", padx=12, pady=9);self.reset_risk_btn.pack(side="left", padx=4)
        self.end_btn = tk.Button(buttons, text="结束本次", command=self.end_session, bg=self.RED, fg="white", font=("Microsoft YaHei UI", 11, "bold"), relief="flat", cursor="hand2", padx=14, pady=9);self.end_btn.pack(side="left", padx=4)

        warmup_card = tk.Frame(self.parent, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=18, pady=9);warmup_card.pack(fill="x", padx=22, pady=(0, 10))
        self.warmup_var = tk.StringVar(value="等待开始 · 启动后自动预热 180 秒（3分钟）")
        self.warmup_label = self.label(warmup_card, variable=self.warmup_var, size=10, color=self.MUTED, bold=True, side="left")
        self.warmup_pct = tk.StringVar(value="0%")
        self.label(warmup_card, variable=self.warmup_pct, size=10, color=self.MUTED, side="right", padx=(8, 0))
        self.warmup_bar = ttk.Progressbar(warmup_card, style="Live.Horizontal.TProgressbar", orient="horizontal", length=280, mode="determinate", maximum=100)
        self.warmup_bar.pack(side="right", padx=(12, 0))

        body = tk.Frame(self.parent, bg=self.BG);body.pack(fill="both", expand=True, padx=22, pady=(0, 16));body.columnconfigure(0, weight=3);body.columnconfigure(1, weight=2);body.rowconfigure(0, weight=3);body.rowconfigure(1, weight=2)
        chart_card = tk.Frame(body, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=14, pady=12);chart_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=(0, 8))
        top = tk.Frame(chart_card, bg=self.CARD);top.pack(fill="x")
        self.label(top, "BTC 实时价格 · 固定显示最近180秒（3分钟）", size=12, bold=True, side="left")
        self.price_text = tk.StringVar(value="参考价 —   现货 —")
        self.label(top, variable=self.price_text, size=11, color=self.GREEN, side="right")
        self.chart = tk.Canvas(chart_card, bg="#08101c", highlightthickness=1, highlightbackground="#172538");self.chart.pack(fill="both", expand=True, pady=(8, 0));self.chart.bind("<Configure>", lambda e:self.draw_chart())

        round_card = tk.Frame(body, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=18, pady=14);round_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0), pady=(0, 8))
        self.label(round_card, "当前五分钟", size=12, bold=True, fill="x")
        self.round_time = tk.StringVar(value="等待连接")
        self.label(round_card, variable=self.round_time, size=22, color=self.ACCENT, bold=True, fill="x", pady=(14, 6))
        self.round_detail = tk.StringVar(value="目标 —\n参考 —\n价差 —")
        self.label(round_card, variable=self.round_detail, size=12, fill="x", pady=6)
        self.connection = tk.StringVar(value="预测流 ○   参考价 ○   币安 ○")
        self.label(round_card, variable=self.connection, size=10, color=self.MUTED, fill="x", pady=(10, 0))

        market = tk.Frame(body, bg=self.BG);market.grid(row=1, column=0, sticky="nsew", padx=(0, 8), pady=(8, 0));market.columnconfigure(0, weight=1);market.columnconfigure(1, weight=1)
        self.up_vars = [tk.StringVar(value="—") for _ in range(3)];self.down_vars = [tk.StringVar(value="—") for _ in range(3)]
        for col, (title, color, variables) in enumerate((("涨 UP", self.GREEN, self.up_vars), ("跌 DOWN", self.RED, self.down_vars))):
            card = tk.Frame(market, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=18, pady=13);card.grid(row=0, column=col, sticky="nsew", padx=(0, 7) if col == 0 else (7, 0))
            self.label(card, title, size=14, color=color, bold=True, fill="x")
            self.label(card, variable=variables[0], size=25, color=color, bold=True, fill="x", pady=(6, 4))
            self.label(card, variable=variables[1], size=11, fill="x")
            self.label(card, variable=variables[2], size=10, color=self.MUTED, fill="x", pady=(4, 0))

        account = tk.Frame(body, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=16, pady=12);account.grid(row=1, column=1, sticky="nsew", padx=(8, 0), pady=(8, 0))
        self.label(account, "首个模拟账户 · 全部策略见实时看盘", size=12, bold=True, fill="x")
        self.account_text = tk.StringVar(value="等待开始")
        self.label(account, variable=self.account_text, size=11, fill="x", pady=(6, 6))
        self.log = tk.Listbox(account, bg="#08101c", fg=self.TEXT, selectbackground="#1e3a5f", borderwidth=0, highlightthickness=1, highlightbackground="#172538", font=("Microsoft YaHei UI", 9));self.log.pack(fill="both", expand=True)

    def refresh_profiles(self):
        profiles = self.cb["profiles"]()
        names = [p["name"] for p in profiles]
        if self.strategy_var.get() not in names and names:
            self.strategy_var.set(names[0])

    def emit(self, kind, text):
        self.messages.put((kind, text))

    def preload(self, seconds):
        path = self.cb["history_db"]()
        if not path or not str(path).lower().endswith((".sqlite", ".sqlite3", ".db")):
            return []
        try:
            import sqlite3
            db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
            cutoff = time.time() - seconds
            rows = db.execute("SELECT COALESCE(reference_event_ms,sample_ms,ts*1000),reference_price FROM samples WHERE ts>=? AND reference_price IS NOT NULL ORDER BY ts", (cutoff,)).fetchall()
            db.close()
            return [(int(stamp), float(price)) for stamp, price in rows]
        except Exception:
            return []

    def read_daily_risk(self):
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        try:
            data = json.loads(Path(self.cb["risk_path"]()).read_text(encoding="utf-8"))
            if data.get("date") == today and finite(data.get("realized_pnl")):
                return today, float(data["realized_pnl"])
        except Exception:
            pass
        return today, 0.0

    def save_daily_risk(self):
        if not self.session:
            return
        value = (self.session.daily_key, round(self.session.daily_realized, 10))
        if value == self.saved_daily:
            return
        try:
            path = Path(self.cb["risk_path"]());path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"date": value[0], "realized_pnl": value[1]}, ensure_ascii=False), encoding="utf-8")
            self.saved_daily = value
        except OSError:
            self.add_log("警告：无法保存当日风险账本")

    def reset_daily_risk(self):
        """Reset only the persisted daily paper-risk allowance."""
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        if self.session:
            self.session.daily_key = today
            self.session.daily_realized = 0.0
            self.saved_daily = None
            self.save_daily_risk()
        else:
            try:
                path = Path(self.cb["risk_path"]());path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_suffix(path.suffix + ".tmp")
                temp.write_text(json.dumps({"date": today, "realized_pnl": 0.0}, ensure_ascii=False), encoding="utf-8")
                temp.replace(path);self.saved_daily = (today, 0.0)
            except OSError:
                self.add_log("警告：无法重置当日风险账本")
                return
        self.add_log("已重置今日模拟风控额度；余额和本次盈亏保持不变")

    def start(self):
        from tkinter import messagebox
        if self.running:
            return
        key, source = discover_key(self.cb["config_paths"]())
        if not key:
            messagebox.showinfo("缺少API Key", "实时模拟专用API Key不可用。")
            return
        if self.locked and self.session:
            self.feed = SharedFeed(key, self.emit);self.feed.start();self.running = True
            self.start_btn.configure(state="disabled");self.stop_btn.configure(state="normal")
            self.live_status.set("运行中 · %s · 最近一小时滚动缓存" % self.session.profile["name"])
            self.add_log("继续实时模拟；原统计与缓存保留")
            return
        # Use the strategy snapshot already loaded by the desktop application.
        # Reloading here used to couple live startup to the historical panel's
        # global ``busy`` flag, so a running backtest incorrectly prevented an
        # otherwise independent live paper session from starting.
        self.refresh_profiles()
        name = self.strategy_var.get()
        if not name:
            messagebox.showinfo("选择策略", "请先选择一个策略")
            return
        runtime = self.cb["runtime"](name)
        lookback = max(runtime["profile"]["trend_lookback"], runtime["profile"]["lookback"], runtime["profile"].get("stability_lookback_seconds", 0)) + 15
        daily_key, daily_pnl = self.read_daily_risk()
        preload = self.preload(lookback)
        self.session = PaperSession(runtime, preload, daily_pnl, daily_key)
        self.session.history_db_path = self.cb["history_db"]()
        self.saved_daily = (daily_key, round(daily_pnl, 10))
        self.feed = SharedFeed(key, self.emit)
        self.feed.start()
        self.started_at = time.time()
        self.running = self.locked = True
        self.price_points.clear();self.last_chart_second = None;self.log.delete(0, "end")
        self.choose_button.configure(state="disabled")
        self.start_btn.configure(state="disabled");self.stop_btn.configure(state="normal")
        self.live_status.set("运行中 · %s · 最近一小时滚动缓存" % name)
        self.add_log("开始：" + name)
        self.add_log("今日风控账本：%+.4f U" % self.session.daily_realized)
        self.add_log("历史预热：%d条；不足时自动等待实时数据补齐" % len(preload))

    def stop(self):
        if not self.running:
            return
        if self.session and self.last_snapshot:
            self.session.force_close(self.last_snapshot)
            self.save_daily_risk()
        if self.feed:
            old_feed=self.feed;threading.Thread(target=old_feed.stop, daemon=True).start();self.feed=None
        self.running = False
        self.stop_btn.configure(state="disabled")
        self.start_btn.configure(state="normal",text="继续实时模拟")
        self.live_status.set("已停止 · 缓存和统计保留；可继续或结束本次")
        self.add_log("已停止连接；缓存未删除")

    def end_session(self):
        from tkinter import messagebox
        if not self.session:
            return
        if self.running:
            self.stop()
        report = self.session.report()
        path = Path(self.cb["report_path"]());path.parent.mkdir(parents=True,exist_ok=True)
        payload = json.dumps(report,ensure_ascii=False,indent=2)
        temp = path.with_suffix(path.suffix+".tmp")
        temp.write_text(payload,encoding="utf-8");temp.replace(path)
        stamp = datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
        hist = path.parent / ("live_report_%s.json" % stamp)
        hist_tmp = hist.with_suffix(".json.tmp")
        hist_tmp.write_text(payload,encoding="utf-8");hist_tmp.replace(hist)
        old_reports = sorted(path.parent.glob("live_report_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in old_reports[3:]:
            try: stale.unlink()
            except OSError: pass
        minutes,seconds=divmod(report["duration_seconds"],60)
        text=("策略：%s\n运行：%d分%02d秒\n已实现净收益：%+.4f USDT\n平仓：%d（%d胜/%d负） 胜率：%.1f%%\n"
              "平均每笔：%+.4f USDT\n最大已实现回撤：%.4f USDT\n投入次数：1U=%d，2U=%d，5U=%d\n不确定仓位：%d\n\n最新报告已覆盖保存：%s" %
              (report["strategy"],minutes,seconds,report["realized_pnl"],report["closed_trades"],report["wins"],report["losses"],
               report["win_rate"]*100,report["average_pnl"],report["max_realized_drawdown"],report["position_sizes"]["1"],
               report["position_sizes"]["2"],report["position_sizes"]["5"],report["unresolved"],path))
        self.session.purge_market_data()
        self.feed = self.session = self.last_snapshot = None
        self.locked = False;self.started_at = None
        self.price_points.clear();self.log.delete(0, "end")
        self.choose_button.configure(state="normal")
        self.start_btn.configure(state="normal",text="开始实时模拟");self.stop_btn.configure(state="disabled")
        self.live_status.set("未启动 · 模拟与影子逻辑已统一 · 不发送真实订单")
        self.round_time.set("等待连接");self.round_detail.set("目标 —\n参考 —\n价差 —");self.price_text.set("参考价 —   现货 —")
        for variables in (self.up_vars, self.down_vars):
            for variable in variables: variable.set("—")
        self.account_text.set("上次报告\n净收益 %+.4f U｜%d胜/%d负｜最大回撤 %.4f U" %
                              (report["realized_pnl"],report["wins"],report["losses"],report["max_realized_drawdown"]))
        self.connection.set("预测流 ○   参考价 ○   币安 ○");self.draw_chart()
        messagebox.showinfo("本次实时模拟报告",text)

    def add_log(self, text):
        self.log.insert("end", datetime.now(TZ).strftime("%H:%M:%S  ") + text)
        if self.log.size() > 100:
            self.log.delete(0)
        self.log.yview_moveto(1)

    def tick(self):
        try:
            while True:
                kind, message = self.messages.get_nowait()
                self.add_log(message)
                if kind == "fatal":
                    self.live_status.set("启动失败：" + message);self.stop()
        except queue.Empty:
            pass
        if self.running and self.feed:
            snapshot = self.feed.snapshot(self.session.settings.get("signal_max_age_seconds",2));self.last_snapshot = snapshot
            for event in self.session.update(snapshot):
                self.add_log(event["text"])
            self.save_daily_risk()
            self.update_display(snapshot)
        self.parent.after(250, self.tick)

    def update_display(self, snapshot):
        now, round_info = snapshot["now_ms"] / 1000, snapshot.get("round")
        reference = snapshot["reference"]["price"] if snapshot.get("reference") else None
        spot = snapshot["spot"]["price"] if snapshot.get("spot") else None
        self.price_text.set("参考价 %s   现货 %s" % ("—" if reference is None else "%.2f" % reference, "—" if spot is None else "%.2f" % spot))
        second = int(now)
        if second != self.last_chart_second and (reference is not None or spot is not None):
            self.last_chart_second = second;self.price_points.append((now, reference, spot))
            cutoff = now - self.CHART_WINDOW_SECONDS;self.price_points = [point for point in self.price_points if point[0] >= cutoff]
            self.draw_chart()
        if round_info:
            remaining = max(0, round_info["end"] - now)
            self.round_time.set("%02d:%02d" % (remaining // 60, remaining % 60))
            difference = None if reference is None or round_info.get("target") is None else reference - round_info["target"]
            self.round_detail.set("目标  %s\n参考  %s\n价差  %s" %
                ("—" if round_info.get("target") is None else "%.2f" % round_info["target"], "—" if reference is None else "%.2f" % reference,
                 "—" if difference is None else "%+.2f" % difference))
        quotes = snapshot.get("quotes", {})
        for prefix, variables in (("up", self.up_vars), ("down", self.down_vars)):
            ask, bid = quotes.get(prefix + "_ask"), quotes.get(prefix + "_bid")
            variables[0].set("—" if ask is None else "%.1f%%" % (ask * 100))
            variables[1].set("买入 %s   卖出 %s" % ("—" if ask is None else "%.3f" % ask, "—" if bid is None else "%.3f" % bid))
            variables[2].set("最优买档份额 %s   最优卖档份额 %s" %
                ("—" if quotes.get(prefix + "_ask_size") is None else "%.2f" % quotes[prefix + "_ask_size"], "—" if quotes.get(prefix + "_bid_size") is None else "%.2f" % quotes[prefix + "_bid_size"]))
        ref_ok = snapshot.get("reference") is not None
        self.connection.set("预测流 %s   参考价 %s   币安 %s" % ("●" if snapshot.get("connected") else "○", "●" if ref_ok else "○", "●" if snapshot.get("spot") else "○"))
        position = self.session.position
        position_text = "无持仓" if not position else "%s %.2fU｜浮动 %s" % ("涨" if position["side"] == "up" else "跌", position["cost"], "—" if self.session.last_mark is None else "%+.4f" % self.session.last_mark)
        elapsed = max(0,int(time.time()-self.started_at)) if self.started_at else 0
        self.account_text.set("余额 %.4f U｜已实现 %+.4f U｜今日风控 %+.4f U\n%s｜交易 %d｜%d胜/%d负\n已运行 %02d:%02d｜原始策略数据仅保留最近1小时" %
            (self.session.cash, self.session.realized, self.session.daily_realized, position_text, self.session.trade_count, self.session.wins, self.session.losses, elapsed // 60, elapsed % 60))
        if self.session.entry_status:self.account_text.set(self.account_text.get()+'\n'+self.session.entry_status['text'])
        rstart = round_info.get("start") if round_info else None
        cont, req_s, c_r, r_r, ready, stitched = self.session.warmup_status(snapshot["now_ms"], rstart)
        p_sec = min(1.0, cont / req_s) if req_s > 0 else 1.0
        p_rnd = min(1.0, c_r / r_r) if r_r > 0 else 1.0
        pct = min(100.0, min(p_sec, p_rnd) * 100.0)
        self.warmup_bar["value"] = pct
        self.warmup_pct.set("%.0f%%" % pct)
        if ready:
            tag = "历史库已无缝对接" if stitched else "已满足策略所需窗口"
            self.warmup_var.set("✓ 数据已完整对接（%s）· 策略正式运行中（已连续 %d 秒）" % (tag, int(cont)))
            self.warmup_label.configure(fg=self.GREEN)
            if not self.warmup_announced:
                self.warmup_announced = True
                self.live_status.set("运行中 · 数据已完整对接")
                self.add_log("✓ %s，数据已完整对接，策略正式开始运行！" % tag)
        else:
            rem_s = max(0, int(math.ceil(req_s - cont)))
            if r_r > 0 and c_r < r_r:
                self.warmup_var.set("数据预热中：已连续 %d/%d 秒｜完整局 %d/%d（等待历史库重合对接…）" % (int(cont), int(req_s), c_r, r_r))
            else:
                self.warmup_var.set("数据预热中：已连续 %d / %d 秒（还需约 %d 秒｜同步检测历史库重合…）" % (int(cont), int(req_s), rem_s))
            self.warmup_label.configure(fg="#fbbf24")
            if self.warmup_announced:
                self.warmup_announced = False
                self.live_status.set("重新预热中…")

    def draw_chart(self):
        canvas = self.chart;canvas.delete("all");width,height = canvas.winfo_width(),canvas.winfo_height()
        if width < 100 or height < 100:
            return
        points = self.price_points
        if not points:
            canvas.create_text(width/2, height/2, text="启动后固定显示最近180秒（3分钟）BTC曲线\n停止保留缓存，结束本次才清除", fill=self.MUTED, font=("Microsoft YaHei", 13), justify="center")
            return
        left,right,top,bottom = 64,width-16,18,height-32
        values = [value for _, ref, spot in points for value in (ref, spot) if value is not None]
        lo,hi = min(values),max(values)
        if lo == hi:lo -= 1;hi += 1
        pad = (hi-lo)*.08;lo -= pad;hi += pad
        end=max(points[-1][0],time.time());start=end-self.CHART_WINDOW_SECONDS
        x=lambda stamp:left+(stamp-start)/(end-start)*(right-left);y=lambda value:bottom-(value-lo)/(hi-lo)*(bottom-top)
        for index in range(5):
            value=lo+(hi-lo)*index/4;yy=y(value);canvas.create_line(left,yy,right,yy,fill="#1d3046");canvas.create_text(left-7,yy,text="%.1f"%value,fill=self.MUTED,anchor="e",font=("Consolas",9))
        for position in range(7):
            stamp=start+(end-start)*position/6;xx=x(stamp);canvas.create_text(xx,height-12,text=datetime.fromtimestamp(stamp,TZ).strftime("%H:%M"),fill=self.MUTED,font=("Consolas",9))
        for field,color in ((1,self.GREEN),(2,"#a9b7c8")):
            coords=[]
            for point in points:
                value=point[field]
                if value is not None:coords.extend((x(point[0]),y(value)))
            if len(coords)>=4:canvas.create_line(*coords,fill=color,width=1.7)

    def close(self):
        if self.feed:
            self.feed.stop()



# 保留上方原面板和全部PaperSession实现，在界面层扩展多策略看盘。
from software_dashboard import make_live_panel
LiveSimulationPanel = make_live_panel(LiveSimulationPanel, PaperSession, TZ)
