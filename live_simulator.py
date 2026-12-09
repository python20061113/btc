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
from datetime import datetime, timezone, timedelta
from pathlib import Path
from strategy_runtime import (API_VERSION, CAPABILITIES, PriceSeriesView, RoundHistoryView,
 BookSeriesView, FeeView, normalize_entry_decision, normalize_exit_decision,
 statistical_features as gap_safe_statistical_features, data_quality, prepare_strategy_state,
 build_account_context, build_spot_context,
 SERIES_ORDER, SERIES_SHORT, SERIES_LABELS, CATEGORY_ORDER, CATEGORY_SHORT, classify_strategy, filter_profiles,
 parse_optional_positive_float, apply_manual_tp_sl, manual_tp_sl_exit)
from execution_model import (BOOK_MAX_AGE_MS, REFERENCE_EVENT_MAX_AGE_MS, STRATEGY_TICK_OFFSET_MS,
 buy_fok, sell_fok, market_status_allows_trading)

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


def buy(level_list, budget, fee_bps):
    return buy_fok(level_list, budget, fee_bps)


def sell(level_list, shares, fee_bps):
    return sell_fok(level_list, shares, fee_bps)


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
        self.reference = None
        self.spot = None
        self.pred_connected = False
        self.spot_connected = False
        self.reference_ok = False
        self.discovery_ok = False
        self.last_discovery_warning = 0.0
        self.threads = []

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
                with self.lock:
                    cur_active = self.active()
                wait_sec = 1.5 if (cur_active is None or cur_active.get("target") is None) else 5.0
            except Exception as error:
                self.discovery_ok = False
                if time.time() - self.last_discovery_warning >= 30:
                    self.last_discovery_warning = time.time()
                    self.emit("warning", "局次发现失败：%s %s" % (type(error).__name__, str(error)[:100]))
                wait_sec = 3.0
            self.stop_event.wait(wait_sec)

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
                    elif topic.startswith("chainlinkAssetPriceUpdate/"):
                        price = number(data.get("price"))
                        stamp = data.get("publishTime", data.get("publish_time", data.get("timestamp")))
                        event_ms = int(epoch(stamp) * 1000) if stamp is not None else None
                        if price is not None and event_ms is not None:
                            with self.lock:
                                self.reference = {"price": price, "event_ms": event_ms, "recv_ms": now_ms}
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
        now_ms = int(time.time() * 1000)
        with self.lock:
            current = copy.deepcopy(self.active(now_ms / 1000))
            book_fresh = self.book_recv_ms is not None and now_ms-self.book_recv_ms <= BOOK_MAX_AGE_MS
            book = copy.deepcopy(self.book) if self.book and book_fresh and current and str(self.book.get("marketId")) == str(current["market_id"]) else None
            ref_recv_limit_ms = max(float(signal_max_age_seconds) * 1000.0, 6000.0)
            ref_event_limit_ms = max(float(REFERENCE_EVENT_MAX_AGE_MS), 10000.0)
            reference_fresh = (self.reference and self.reference_ok and
                               now_ms-self.reference["recv_ms"] <= ref_recv_limit_ms and
                               -2000 <= now_ms-self.reference["event_ms"] <= ref_event_limit_ms)
            reference = copy.deepcopy(self.reference) if reference_fresh else None
            spot = copy.deepcopy(self.spot) if self.spot and now_ms - self.spot["recv_ms"] <= 5000 else None
            connected = self.pred_connected
            status = copy.deepcopy(self.trading_status.get(str(current["market_id"]))) if current else None
            tradable = market_status_allows_trading(status.get("value") if status else None)
        quotes = quote(book, current["yes_up"], current["precision"]) if book and current else {}
        return {"now_ms": now_ms, "round": current, "book": book, "book_recv_ms": self.book_recv_ms,
                "reference": reference, "spot": spot, "quotes": quotes, "connected": connected,
                "market_status": status.get("value") if status else None, "tradable": tradable}


class PaperSession:
    def __init__(self, runtime, preload=None, daily_realized=0.0, daily_key=None):
        self.profile = runtime["profile"]
        self.decide = runtime["decide"]
        self.exit_rule = runtime.get("exit")
        self.sizer = runtime.get("sizer")
        self.safety = runtime.get("safety")
        self.settings = runtime["settings"]
        self.refs = deque(maxlen=10000)
        self.spots = deque(maxlen=10000)
        self.ref_times = []
        self.ref_values = []
        self.spot_times = []
        self.spot_values = []
        for stamp, price in preload or []:
            self.add_reference(stamp, price)
        self.initial_cash = float(self.settings.get("initial_cash", 100))
        self.cash = self.initial_cash
        self.position = None
        self.pending = None
        self.traded_rounds = set()
        self.round_spent = {}
        self.realized = 0.0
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
        if self.ref_times and stamp_ms <= self.ref_times[-1]:
            return
        self.ref_times.append(stamp_ms)
        self.ref_values.append(price)
        cutoff = stamp_ms - 3600 * 1000
        first = bisect.bisect_left(self.ref_times, cutoff)
        if first:
            del self.ref_times[:first]
            del self.ref_values[:first]
        if len(self.ref_times) > 10000:
            self.ref_times = self.ref_times[-8000:]
            self.ref_values = self.ref_values[-8000:]

    def add_spot(self, stamp_ms, price):
        if price is None or stamp_ms is None:
            return
        stamp_ms, price = int(stamp_ms), float(price)
        if self.spot_times and stamp_ms < self.spot_times[-1]:
            return
        if self.spot_times and stamp_ms == self.spot_times[-1]:
            self.spot_values[-1] = price
            return
        self.spot_times.append(stamp_ms)
        self.spot_values.append(price)
        cutoff = stamp_ms - 3600 * 1000
        first = bisect.bisect_left(self.spot_times, cutoff)
        if first:
            del self.spot_times[:first]
            del self.spot_values[:first]
        if len(self.spot_times) > 10000:
            self.spot_times = self.spot_times[-8000:]
            self.spot_values = self.spot_values[-8000:]

    def ref_at(self, stamp_ms, max_age_ms=None):
        if max_age_ms is None:
            max_age_ms = max(int(float(self.settings.get("signal_max_age_seconds", 2)) * 1000), 8000)
        index = bisect.bisect_right(self.ref_times, stamp_ms) - 1
        if index < 0 or stamp_ms - self.ref_times[index] > max_age_ms:
            return None
        return self.ref_values[index]

    def statistical_features(self, now_ms, current):
        """Same gap-safe causal features used by the offline simulator."""
        return gap_safe_statistical_features(PriceSeriesView(self.ref_times, self.ref_values, now_ms))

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

    def order_allowed(self, amount, action="entry_buy", round_gross_spent=0.0):
        if amount > self.cash + 1e-9:
            return "资金不足"
        if self.safety:
            answer = self.safety.check_order({"amount": amount, "available_cash": self.cash, "round_gross_spent": round_gross_spent, "action": action, "daily_realized_pnl": self.daily_realized, "total_realized_pnl": self.realized})
            if answer:
                return answer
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
        price_view = PriceSeriesView(self.ref_times, self.ref_values, now_ms)
        spot_view = PriceSeriesView(self.spot_times, self.spot_values, now_ms)
        trend_start = price_view.value_at_ms(now_ms - profile["trend_lookback"] * 1000)
        at_open = price_view.value_at_ms(int(round_info["start"] * 1000))
        before_open = price_view.value_at_ms(int((round_info["start"] - profile["trend_lookback"]) * 1000))
        fee_rate = round_info.get("fee_bps")
        round_view = RoundHistoryView(price_view, round_info["start"])
        prepare_strategy_state(self.strategy_state, price_view.segment_id)
        book_view = BookSeriesView(self.book_features, now_ms, segment_start_ms=price_view.segment_id)
        limits = getattr(self.safety, "LIMITS", None) if self.safety else None
        acct = build_account_context(self.cash, self.daily_realized, self.realized, limits)
        context = dict(info, api_version=API_VERSION, capabilities=CAPABILITIES, params=profile, elapsed=now_ms / 1000 - round_info["start"], remaining=round_info["end"] - now_ms / 1000,
                       trend=reference - trend_start if trend_start is not None else None,
                       prior_trend=at_open - before_open if at_open is not None and before_open is not None else None,
                       fee_rate_bps=fee_rate, price=price_view, book=book_view,
                       rounds=round_view, fees=FeeView(fee_rate),
                       data_quality=data_quality(price_view, round_view, profile, now_ms / 1000 - round_info["start"]),
                       state=self.strategy_state, round={"id": round_info["id"], "start": round_info["start"], "end": round_info["end"], "target": target},
                       position=None, account=acct)
        context.update(build_spot_context(spot_view, reference))
        context.update(self.statistical_features(now_ms, reference))
        if profile.get("requires_round_history"):
            context["recent_rounds"] = round_view.at_elapsed(context["elapsed"], profile.get("stability_lookback_seconds", 3600))
        context.update(snapshot.get("quotes") or {})
        if not context["data_quality"]["ready"]:
            info["data_quality"] = context["data_quality"]
            return None, info
        answer = normalize_entry_decision(self.decide(context))
        info.update(trend=context["trend"], prior_trend=context["prior_trend"])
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
            if stamp < first_live and stamp > last_t:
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
            return len(pre_t)
        return None

    def warmup_status(self, now_ms, round_start=None):
        pv = PriceSeriesView(self.ref_times, self.ref_values, now_ms)
        default_req = max(
            float(self.profile.get("lookback") or 0.0),
            float(self.profile.get("trend_lookback") or 0.0),
        )
        req_sec = float(self.profile.get("continuous_lookback_seconds", default_req) or 0.0)
        req_rounds = int(self.profile.get("min_clean_rounds") or 0)
        hist_sec = float(self.profile.get("history_lookback_seconds", 3600) or 3600)
        cont = pv.continuous_seconds
        clean_rounds = 0
        if req_rounds > 0 and round_start is not None:
            elapsed = max(0.0, now_ms / 1000.0 - float(round_start))
            clean_rounds = len(RoundHistoryView(pv, float(round_start)).at_elapsed(elapsed, hist_sec))
        ready = (cont + 1e-9 >= req_sec) and (clean_rounds >= req_rounds)
        return cont, req_sec, clean_rounds, req_rounds, ready, self.history_stitched

    def daily_risk_status(self):
        """Return (locked, remaining_risk, daily_limit) based on safety limits and strategy self-lock buffer."""
        limits = getattr(self.safety, "LIMITS", None) if self.safety else None
        daily_limit = limits.get("max_daily_loss_usdt") if isinstance(limits, dict) else None
        if not finite(daily_limit):
            return False, None, None
        limit_val = float(daily_limit)
        remaining = max(0.0, limit_val + float(self.daily_realized))
        if float(self.daily_realized) <= -limit_val + 1e-9:
            return True, remaining, limit_val
        buf = float(self.profile.get("daily_safety_buffer") or 0.0)
        min_stake = float(self.profile.get("min_stake") or 0.0)
        if (buf > 0.0 or min_stake > 0.0) and (remaining - buf + 1e-9 < max(min_stake, 0.01)):
            return True, remaining, limit_val
        return False, remaining, limit_val

    def update(self, snapshot):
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
                self.strategy_state["round"] = {}
                self.diagnostic_keys.clear()
            features = dict(snapshot["quotes"])
            features["order_count"] = (snapshot.get("book") or {}).get("orderCount")
            if strategy_tick or not self.book_features or self.book_features[-1][1] != features:
                self.book_features.append((now_ms, features))
        if self.pending and now_ms >= self.pending["due_ms"]:
            output.extend(self.execute_pending(snapshot))
        if self.position and now_ms >= self.position.get("end_ms", float("inf")):
            output.extend(self.settle_expired_position(now_ms))
        if not round_info or not snapshot.get("book") or not snapshot.get("connected") or not snapshot.get("tradable", True):
            return output
        if self.position and self.position["round_id"] != round_info["id"]:
            if now_ms - self.position.get("end_ms", now_ms) <= 10000:
                return output
            output.append(self.event("unresolved", "跨局前未能可靠退出，纸面仓位已隔离"))
            self.unresolved_count += 1
            self.position = self.pending = None
        if self.position:
            if strategy_tick:
                output.extend(self.manage_position(snapshot))
            return output
        if self.pending or round_info["id"] in self.traded_rounds:
            return output
        if not strategy_tick:
            return output
        elapsed = now_ms / 1000 - round_info["start"]
        if not self.profile["entry_start"] <= elapsed <= self.profile["entry_end"]:
            return output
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
        if not self.profile["min_entry_ask"] <= ask <= self.profile["max_entry_ask"] or ask - bid > self.profile["max_spread"]:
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
        round_spent = self.round_spent.get(round_info["id"], 0.0)
        refusal = self.order_allowed(amount, "entry_buy", round_spent)
        if refusal:
            output.append(self.event("blocked", "安全规则拒绝入场：" + refusal))
            self.traded_rounds.add(round_info["id"])
            return output
        self.pending = {"kind": "buy", "due_ms": now_ms + int(self.settings["latency_ms"]), "round_id": round_info["id"], "side": side, "amount": amount, "entry_elapsed": elapsed, "info": info, "plan": plan}
        safety_reentry = bool((getattr(self.safety, "LIMITS", None) or {}).get("allow_reentry", False))
        if not (safety_reentry and self.profile.get("allow_reentry")):
            self.traded_rounds.add(round_info["id"])
        output.append(self.event("signal", "信号：%s，计划投入 %.2f USDT" % ("涨" if side == "up" else "跌", amount),
                                 side=side, amount=amount, reason=plan.get("reason"), round_id=round_info["id"]))
        return output

    def execute_pending(self, snapshot):
        pending, round_info = self.pending, snapshot.get("round")
        self.pending = None
        if not pending or not round_info or pending["round_id"] != round_info["id"] or not snapshot.get("book"):
            return [self.event("cancel", "订单到达时盘口不可用，已取消")]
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
            quantity = buy(buy_levels, pending["amount"], fee)
            if quantity is None:
                return [self.event("cancel", "入场盘口深度不足")]
            self.cash -= pending["amount"]
            self.round_spent[round_info["id"]] = self.round_spent.get(round_info["id"], 0.0) + pending["amount"]
            plan = pending.get("plan") or {}
            info = pending["info"]
            self.position = {"round_id": round_info["id"], "side": pending["side"], "shares": quantity, "cost": pending["amount"], "proceeds": 0.0, "flipped": False, "entry_ms": snapshot["now_ms"], "entry_elapsed": pending.get("entry_elapsed"), "peak_pnl": None, "target": round_info.get("target"), "end_ms": int(round_info["end"]*1000), "info": info, "hold_to_settlement": bool(plan.get("hold_to_settlement")), "entry_reason": plan.get("reason"), "metadata": plan.get("metadata") or {},
                "entry_reference": info.get("reference"), "entry_distance": info.get("distance"),
                "entry_impulse": info.get("impulse"), "entry_speed": info.get("speed"),
                "entry_ask": buy_levels[0][0] if buy_levels else None,
                "entry_bid": sell_levels[0][0] if sell_levels else None,
                "entry_book_recv_ms": snapshot.get("book_recv_ms"),
                "entry_reference_event_ms": (snapshot.get("reference") or {}).get("event_ms")}
            self.trade_count += 1
            return [self.event("buy", "模拟买%s %.2f USDT" % ("涨" if pending["side"] == "up" else "跌", pending["amount"]),
                               amount=pending["amount"], side=pending["side"], reason=plan.get("reason"), round_id=round_info["id"])]
        position = self.position
        if not position:
            return []
        if pending["kind"] == "flip":
            other, amount = pending["side"], pending["amount"]
            new_shares = buy(levels(snapshot["book"], round_info, other, True), amount, fee)
            old_return = sell(levels(snapshot["book"], round_info, position["side"], False), position["shares"], fee)
            if new_shares is None or old_return is None:
                return [self.event("cancel", "换边到达时盘口深度不足，保留原仓")]
            old_side = position["side"]
            self.cash += old_return - amount
            self.round_spent[round_info["id"]] = self.round_spent.get(round_info["id"], 0.0) + amount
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
                               round_id=round_info["id"])]
        returned = sell(levels(snapshot["book"], round_info, position["side"], False), position["shares"], fee)
        if returned is None:
            self.pending = dict(pending, due_ms=snapshot["now_ms"] + 250)
            return []
        gross_return = position.get("proceeds", 0.0) + returned
        pnl = gross_return - position["cost"]
        self.cash += returned
        self.realized += pnl
        self.daily_realized += pnl
        self.wins += pnl > 0
        self.losses += pnl < 0
        reason = pending.get("reason", "exit")
        trade = {"round_id": position["round_id"], "side": position["side"], "cost": position["cost"], "returned": gross_return,
                 "pnl": pnl, "reason": reason, "entry_reason": position.get("entry_reason"),
                 "entry_metadata": position.get("metadata") or {},
                 "flipped": bool(position.get("flipped")), "entry_ms": position["entry_ms"], "exit_ms": snapshot["now_ms"],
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
        returned = sell(levels(snapshot["book"], round_info, self.position["side"], False), self.position["shares"], fee)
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
        if reason is None:
            man_tp = self.profile.get("_manual_tp")
            if man_tp is None:
                man_tp = self.settings.get("tp_override")
            man_sl = self.profile.get("_manual_stop_loss")
            if man_sl is None:
                man_sl = self.settings.get("stop_loss_override")
            reason = manual_tp_sl_exit(pnl, man_tp, man_sl)
        hold = bool(self.position.get("hold_to_settlement"))
        if reason is None and self.exit_rule and not hold:
            reference = snapshot["reference"]["price"] if snapshot.get("reference") else None
            target = round_info.get("target")
            price_view = PriceSeriesView(self.ref_times, self.ref_values, now_ms)
            spot_view = PriceSeriesView(self.spot_times, self.spot_values, now_ms)
            round_view = RoundHistoryView(price_view, round_info["start"])
            prepare_strategy_state(self.strategy_state, price_view.segment_id)
            limits = getattr(self.safety, "LIMITS", None) if self.safety else None
            acct = build_account_context(self.cash, self.daily_realized, self.realized, limits)
            position_view = {"side": self.position["side"], "cost": self.position["cost"], "shares": self.position["shares"],
                "entry_elapsed": self.position.get("entry_elapsed"), "net_profit": pnl, "peak_net_profit": peak,
                "drawdown_from_peak": peak-pnl, "age_seconds": (now_ms-self.position["entry_ms"])/1000,
                "hold_to_settlement": hold, "metadata": self.position.get("metadata") or {}}
            context = {"api_version": API_VERSION, "capabilities": CAPABILITIES, "params": self.profile,
                "reference": reference, "target": target, "distance": reference-target if reference is not None and target is not None else None,
                "elapsed": now_ms/1000-round_info["start"], "remaining": round_info["end"]-now_ms/1000,
                "fee_rate_bps": fee, "price": price_view,
                "book": BookSeriesView(self.book_features, now_ms, segment_start_ms=price_view.segment_id),
                "rounds": round_view, "fees": FeeView(fee), "state": self.strategy_state,
                "data_quality": data_quality(price_view, round_view, self.profile, now_ms/1000-round_info["start"]),
                "round": {"id": round_info["id"], "start": round_info["start"], "end": round_info["end"], "target": target},
                "position": position_view, "account": acct, "net_profit": pnl, "peak_net_profit": peak,
                "entry_elapsed": self.position.get("entry_elapsed"), "gross_cost": self.position["cost"]}
            context.update(build_spot_context(spot_view, reference))
            context.update(self.statistical_features(now_ms, reference) if reference is not None else {})
            context.update(snapshot.get("quotes") or {})
            reason = normalize_exit_decision(self.exit_rule(context))
        cutoff_ms = int((round_info["end"] - self.profile["exit_remaining"]) * 1000)
        if reason is None and not hold and now_ms >= cutoff_ms:
            reason = "time_exit"
        if reason and not self.pending:
            self.pending = {"kind": "sell", "due_ms": now_ms + int(self.settings["latency_ms"]), "round_id": round_info["id"], "reason": reason}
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
                    refusal = self.order_allowed(amount, "flip_buy", self.round_spent.get(round_info["id"], self.position["cost"]))
                    if refusal:
                        return [self.event("blocked", "安全规则拒绝换边：" + refusal)]
                    self.pending = {"kind": "flip", "due_ms": now_ms + int(self.settings["latency_ms"]),
                                    "round_id": round_info["id"], "side": other, "amount": amount}
                    return [self.event("flip_signal", "方向转弱，计划先买%s再卖原仓" % ("涨" if other == "up" else "跌"))]
        return []

    def settle_expired_position(self, now_ms):
        position = self.position
        if not position:
            return []
        final = self.ref_at(position["end_ms"], max_age_ms=10000)
        target = position.get("target")
        if final is None or target is None:
            if now_ms - position["end_ms"] <= 10000:
                return []
            self.unresolved_count += 1
            self.position = None
            return [self.event("unresolved", "到期参考价不可用，纸面仓位列为不确定")]
        if final == target:
            returned = position["shares"] * 0.5
        else:
            winner = "up" if final > target else "down"
            returned = position["shares"] if position["side"] == winner else 0.0
        gross_return = position.get("proceeds", 0.0) + returned
        pnl = gross_return - position["cost"]
        self.cash += returned;self.realized += pnl;self.daily_realized += pnl
        self.wins += pnl > 0;self.losses += pnl < 0;self.last_mark = pnl
        trade = {"round_id": position["round_id"], "side": position["side"], "cost": position["cost"], "returned": gross_return,
                 "pnl": pnl, "reason": "settlement", "entry_reason": position.get("entry_reason"),
                 "entry_metadata": position.get("metadata") or {},
                 "flipped": bool(position.get("flipped")), "entry_ms": position["entry_ms"], "exit_ms": position["end_ms"],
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
        if not self.position or not snapshot or not snapshot.get("round") or not snapshot.get("book"):
            return
        self.pending = {"kind": "sell", "due_ms": snapshot["now_ms"], "round_id": self.position["round_id"], "reason": "manual_stop"}
        self.execute_pending(snapshot)

    def purge_market_data(self):
        self.refs.clear()
        self.spots.clear()
        self.ref_times.clear()
        self.ref_values.clear()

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
        self.sessions = {}
        self.selected_strategies = []
        self.warmup_announced_map = {}
        self.risk_locked_announced_map = {}
        self.active_tab = "log"
        self.selector_window = None
        self.last_rank_refresh = 0.0
        self.last_rank_sig = None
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
        style = ttk.Style(self.parent)
        style.configure("LiveRank.Treeview", font=("Microsoft YaHei UI", 9), rowheight=23,
                        background="#08101c", fieldbackground="#08101c", foreground=self.TEXT, borderwidth=0)
        style.configure("LiveRank.Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"),
                        background="#162235", foreground="#cbd5e1", padding=(4, 5), relief="flat")
        style.map("LiveRank.Treeview", background=[("selected", "#1e3a5f")], foreground=[("selected", self.TEXT)])

        header = tk.Frame(self.parent, bg=self.BG, padx=22, pady=16);header.pack(fill="x")
        self.label(header, "实时模拟盘（已合并影子模拟）", size=23, bold=True, side="left")
        self.live_status = tk.StringVar(value="未启动 · 支持单选或多模型同测 · 不发送真实订单")
        self.label(header, variable=self.live_status, size=11, color=self.MUTED, side="right")

        control = tk.Frame(self.parent, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=18, pady=12);control.pack(fill="x", padx=22, pady=(0, 10))
        left = tk.Frame(control, bg=self.CARD);left.pack(side="left", fill="x", expand=True)
        filter_row = tk.Frame(left, bg=self.CARD);filter_row.pack(fill="x", anchor="w")
        self.label(filter_row, "按系列", size=9, color=self.MUTED, side="left")
        self.filter_series_var = tk.StringVar(value="全部系列")
        self.filter_series_box = ttk.Combobox(filter_row, textvariable=self.filter_series_var,
                                              values=["全部系列"] + [SERIES_LABELS[c] for c in SERIES_ORDER],
                                              state="readonly", width=18, font=("Microsoft YaHei UI", 9))
        self.filter_series_box.pack(side="left", padx=(4, 10))
        self.filter_series_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh_profiles())
        self.label(filter_row, "按类型", size=9, color=self.MUTED, side="left")
        self.filter_category_var = tk.StringVar(value="全部类型")
        self.filter_category_box = ttk.Combobox(filter_row, textvariable=self.filter_category_var,
                                                values=["全部类型"] + list(CATEGORY_ORDER),
                                                state="readonly", width=18, font=("Microsoft YaHei UI", 9))
        self.filter_category_box.pack(side="left", padx=(4, 0))
        self.filter_category_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh_profiles())

        picker_row = tk.Frame(left, bg=self.CARD);picker_row.pack(side="left", pady=(6, 0))
        self.strategy_var = tk.StringVar()
        self.strategy_box = ttk.Combobox(picker_row, textvariable=self.strategy_var, state="readonly", width=28, height=12, font=("Microsoft YaHei UI", 10))
        self.strategy_box.pack(side="left")
        self.strategy_box.bind("<<ComboboxSelected>>", self._on_single_select)
        self.multi_select_btn = tk.Button(picker_row, text="多选策略 (1)", command=self.open_multi_selector, bg="#1e293b", fg=self.ACCENT,
                                          font=("Microsoft YaHei UI", 9, "bold"), relief="flat", cursor="hand2", padx=10, pady=5)
        self.multi_select_btn.pack(side="left", padx=(8, 4))
        self.select_all_btn = tk.Button(picker_row, text="全选/选中筛选", command=self.select_all_strategies, bg="#1e293b", fg=self.TEXT,
                                        font=("Microsoft YaHei UI", 9, "bold"), relief="flat", cursor="hand2", padx=10, pady=5)
        self.select_all_btn.pack(side="left", padx=2)
        tpsl_row = tk.Frame(left, bg=self.CARD);tpsl_row.pack(fill="x", anchor="w", pady=(6, 0))
        self.label(tpsl_row, "自定义止盈(U)", size=9, color=self.MUTED, side="left")
        self.tp_override_var = tk.StringVar(value="")
        self.tp_override_entry = tk.Entry(tpsl_row, textvariable=self.tp_override_var, width=7, bg="#0b1322", fg=self.TEXT,
                                          insertbackground=self.TEXT, relief="flat", highlightthickness=1, highlightbackground=self.BORDER,
                                          font=("Microsoft YaHei UI", 9))
        self.tp_override_entry.pack(side="left", padx=(4, 10))
        self.label(tpsl_row, "自定义止损(U)", size=9, color=self.MUTED, side="left")
        self.sl_override_var = tk.StringVar(value="")
        self.sl_override_entry = tk.Entry(tpsl_row, textvariable=self.sl_override_var, width=7, bg="#0b1322", fg=self.TEXT,
                                          insertbackground=self.TEXT, relief="flat", highlightthickness=1, highlightbackground=self.BORDER,
                                          font=("Microsoft YaHei UI", 9))
        self.sl_override_entry.pack(side="left", padx=(4, 8))
        self.clear_tpsl_btn = tk.Button(tpsl_row, text="清空", command=lambda: (self.tp_override_var.set(""), self.sl_override_var.set("")),
                                        bg="#1e293b", fg=self.MUTED, font=("Microsoft YaHei UI", 8), relief="flat", cursor="hand2", padx=7, pady=2)
        self.clear_tpsl_btn.pack(side="left")
        self.label(tpsl_row, "留空=策略默认", size=8, color=self.MUTED, side="left", padx=(8, 0))
        buttons = tk.Frame(control, bg=self.CARD);buttons.pack(side="right")
        self.start_btn = tk.Button(buttons, text="▶ 开始实时模拟", command=self.start, bg=self.GREEN, fg="#04140f", font=("Microsoft YaHei UI", 11, "bold"), relief="flat", cursor="hand2", padx=18, pady=9);self.start_btn.pack(side="left", padx=4)
        self.stop_btn = tk.Button(buttons, text="停止", command=self.stop, state="disabled", bg="#f59e0b", fg="#1a1104", font=("Microsoft YaHei UI", 11, "bold"), relief="flat", cursor="hand2", padx=14, pady=9);self.stop_btn.pack(side="left", padx=4)
        self.reset_risk_btn = tk.Button(buttons, text="重置今日额度", command=self.reset_daily_risk, bg="#6366f1", fg="white", font=("Microsoft YaHei UI", 10, "bold"), relief="flat", cursor="hand2", padx=12, pady=9);self.reset_risk_btn.pack(side="left", padx=4)
        self.end_btn = tk.Button(buttons, text="结束本次", command=self.end_session, bg=self.RED, fg="white", font=("Microsoft YaHei UI", 11, "bold"), relief="flat", cursor="hand2", padx=14, pady=9);self.end_btn.pack(side="left", padx=4)

        warmup_card = tk.Frame(self.parent, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=18, pady=9);warmup_card.pack(fill="x", padx=22, pady=(0, 10))
        self.warmup_var = tk.StringVar(value="等待开始 · 启动后自动预热（支持单策略或多模型同盘）")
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
        acct_top = tk.Frame(account, bg=self.CARD);acct_top.pack(fill="x")
        self.label(acct_top, "纸面账户 / 多模型实时对比", size=12, bold=True, side="left")
        tab_bar = tk.Frame(acct_top, bg=self.CARD);tab_bar.pack(side="right")
        self.tab_rank_btn = tk.Button(tab_bar, text="实时排名榜", command=lambda: self.switch_account_tab("rank"),
                                      font=("Microsoft YaHei UI", 9, "bold"), relief="flat", cursor="hand2", padx=8, pady=2)
        self.tab_rank_btn.pack(side="left", padx=(0, 4))
        self.tab_log_btn = tk.Button(tab_bar, text="实时日志", command=lambda: self.switch_account_tab("log"),
                                     font=("Microsoft YaHei UI", 9, "bold"), relief="flat", cursor="hand2", padx=8, pady=2)
        self.tab_log_btn.pack(side="left")

        self.account_text = tk.StringVar(value="等待开始")
        self.label(account, variable=self.account_text, size=10, fill="x", pady=(6, 6))

        self.account_body = tk.Frame(account, bg=self.CARD);self.account_body.pack(fill="both", expand=True)
        self.log_frame = tk.Frame(self.account_body, bg=self.CARD)
        self.log = tk.Listbox(self.log_frame, bg="#08101c", fg=self.TEXT, selectbackground="#1e3a5f", borderwidth=0, highlightthickness=1, highlightbackground="#172538", font=("Microsoft YaHei UI", 9))
        self.log.pack(fill="both", expand=True)

        self.rank_frame = tk.Frame(self.account_body, bg=self.CARD)
        rank_cols = ("rank", "name", "status", "trades", "realized", "unrealized", "total", "pos")
        self.rank_tree = ttk.Treeview(self.rank_frame, columns=rank_cols, show="headings", style="LiveRank.Treeview", selectmode="browse")
        rank_specs = (
            ("rank", "#", 32, "center"),
            ("name", "策略名称", 155, "w"),
            ("status", "状态", 64, "center"),
            ("trades", "平仓(胜/负)", 76, "center"),
            ("realized", "已实现", 68, "e"),
            ("unrealized", "浮动", 62, "e"),
            ("total", "总盈亏", 70, "e"),
            ("pos", "持仓", 52, "center"),
        )
        for cid, heading, width, anchor in rank_specs:
            self.rank_tree.heading(cid, text=heading)
            self.rank_tree.column(cid, width=width, minwidth=30, anchor=anchor, stretch=(cid == "name"))
        self.rank_tree.tag_configure("pos", foreground=self.GREEN)
        self.rank_tree.tag_configure("neg", foreground=self.RED)
        self.rank_tree.tag_configure("flat", foreground="#cbd5e1")
        self.rank_tree.tag_configure("locked", foreground=self.RED)
        rank_scroll = ttk.Scrollbar(self.rank_frame, orient="vertical", command=self.rank_tree.yview)
        self.rank_tree.configure(yscrollcommand=rank_scroll.set)
        self.rank_tree.pack(side="left", fill="both", expand=True)
        rank_scroll.pack(side="right", fill="y")
        self.switch_account_tab("log")

    def switch_account_tab(self, tab):
        self.active_tab = "rank" if tab == "rank" else "log"
        if self.active_tab == "rank":
            self.log_frame.pack_forget()
            self.rank_frame.pack(fill="both", expand=True)
            self.tab_rank_btn.configure(bg=self.ACCENT, fg="#04141f")
            self.tab_log_btn.configure(bg="#1e293b", fg=self.MUTED)
        else:
            self.rank_frame.pack_forget()
            self.log_frame.pack(fill="both", expand=True)
            self.tab_log_btn.configure(bg=self.ACCENT, fg="#04141f")
            self.tab_rank_btn.configure(bg="#1e293b", fg=self.MUTED)

    @staticmethod
    def _series_tag(profile):
        return classify_strategy(profile)["series_short"]

    def _on_single_select(self, _event=None):
        name = self.strategy_var.get()
        if name:
            self.selected_strategies = [name]
            self._sync_selector_label()

    def _sync_selector_label(self):
        total = len(self.cb["profiles"]())
        count = len(self.selected_strategies)
        if count <= 1:
            self.multi_select_btn.configure(text="多选策略 (%d)" % count, fg=self.ACCENT)
        else:
            self.multi_select_btn.configure(text="多选策略 (已选 %d/%d)" % (count, total), fg=self.GREEN)

    def select_all_strategies(self):
        if self.locked:
            return
        names = list(self.strategy_box["values"])
        if not names:
            return
        self.selected_strategies = names
        if self.strategy_var.get() not in names:
            self.strategy_var.set(names[0])
        self._sync_selector_label()

    def open_multi_selector(self):
        if self.locked:
            return
        tk = self.tk
        profiles = self.cb["profiles"]()
        names = [p["name"] for p in profiles]
        if not names:
            return
        if self.selector_window is not None and self.selector_window.winfo_exists():
            self.selector_window.lift()
            self.selector_window.focus_force()
            return

        win = tk.Toplevel(self.parent)
        self.selector_window = win
        win.title("选择同时测试的模型（按系列 / 按类型筛选勾选）")
        win.configure(bg=self.BG)
        win.geometry("640x630")
        win.transient(self.parent.winfo_toplevel())

        top = tk.Frame(win, bg=self.BG, padx=14, pady=10);top.pack(fill="x")
        self.label(top, "先按系列或按类型筛选，再逐个勾选或“全选当前”；切换筛选条件会保留已勾选项", size=10, color=self.MUTED, anchor="w", fill="x")

        meta_map = {p["name"]: classify_strategy(p) for p in profiles}
        vars_map = {}
        for p in profiles:
            vars_map[p["name"]] = tk.BooleanVar(value=(p["name"] in set(self.selected_strategies or ([self.strategy_var.get()] if self.strategy_var.get() else []))))
        status_var = tk.StringVar()
        filter_state = {
            "series": self.filter_series_var.get() if hasattr(self, "filter_series_var") else "全部系列",
            "category": self.filter_category_var.get() if hasattr(self, "filter_category_var") else "全部类型",
        }
        series_btns = {}
        cat_btns = {}

        quick1 = tk.Frame(win, bg=self.BG, padx=14, pady=2);quick1.pack(fill="x")
        self.label(quick1, "按系列：", size=9, color=self.MUTED, side="left")
        quick2 = tk.Frame(win, bg=self.BG, padx=14, pady=4);quick2.pack(fill="x")
        self.label(quick2, "按类型：", size=9, color=self.MUTED, side="left")

        list_wrap = tk.Frame(win, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=6, pady=6)
        list_wrap.pack(fill="both", expand=True, padx=14, pady=6)
        canvas = tk.Canvas(list_wrap, bg="#08101c", highlightthickness=0)
        vbar = self.ttk.Scrollbar(list_wrap, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg="#08101c")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas_win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(canvas_win, width=e.width))
        canvas.configure(yscrollcommand=vbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")

        def _on_wheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")

        canvas.bind("<MouseWheel>", _on_wheel)
        inner.bind("<MouseWheel>", _on_wheel)

        def visible_profiles():
            return filter_profiles(profiles, filter_state["series"], filter_state["category"])

        def update_count():
            vis_cnt = len(visible_profiles())
            cnt = sum(1 for v in vars_map.values() if v.get())
            status_var.set("显示 %d/%d · 已勾选 %d/%d" % (vis_cnt, len(names), cnt, len(names)))

        def render_list():
            for key_s, btn in series_btns.items():
                active = (filter_state["series"] == key_s)
                btn.configure(bg=self.ACCENT if active else "#1e293b", fg="#04141f" if active else self.TEXT)
            for key_c, btn in cat_btns.items():
                active = (filter_state["category"] == key_c)
                btn.configure(bg=self.ACCENT if active else "#162235", fg="#04141f" if active else self.TEXT)
            for child in inner.winfo_children():
                child.destroy()
            vis = visible_profiles()
            if not vis:
                self.label(inner, "当前筛选条件下没有匹配的策略，请切换系列或类型。", size=10, color=self.MUTED, padx=10, pady=12)
            else:
                for p in vis:
                    name = p["name"]
                    m = meta_map[name]
                    cb = tk.Checkbutton(
                        inner, text="[%s · %s] %s" % (m["series_short"], m["category_short"], name),
                        variable=vars_map[name], command=update_count,
                        bg="#08101c", fg=self.TEXT, selectcolor="#1e3a5f", activebackground="#0f1c30", activeforeground=self.TEXT,
                        anchor="w", font=("Microsoft YaHei UI", 10), padx=8, pady=3, highlightthickness=0,
                    )
                    cb.pack(fill="x")
                    cb.bind("<MouseWheel>", _on_wheel)
            canvas.yview_moveto(0)
            update_count()

        def set_filter(series=None, category=None):
            if series is not None:
                filter_state["series"] = series
            if category is not None:
                filter_state["category"] = category
            render_list()

        def set_visible(flag):
            for p in visible_profiles():
                vars_map[p["name"]].set(flag)
            update_count()

        def clear_all():
            for v in vars_map.values():
                v.set(False)
            update_count()

        b_all_s = tk.Button(quick1, text="全部(%d)" % len(profiles), command=lambda: set_filter(series="全部系列"),
                            font=("Microsoft YaHei UI", 9, "bold"), relief="flat", cursor="hand2", padx=7, pady=3)
        b_all_s.pack(side="left", padx=2)
        series_btns["全部系列"] = b_all_s
        for code in SERIES_ORDER:
            cnt = sum(1 for p in profiles if meta_map[p["name"]]["series_code"] == code)
            if cnt:
                s_lbl = SERIES_LABELS[code]
                btn = tk.Button(quick1, text="%s(%d)" % (SERIES_SHORT[code], cnt),
                                command=lambda sl=s_lbl: set_filter(series=sl),
                                font=("Microsoft YaHei UI", 9, "bold"), relief="flat", cursor="hand2", padx=7, pady=3)
                btn.pack(side="left", padx=2)
                series_btns[s_lbl] = btn

        b_all_c = tk.Button(quick2, text="全部(%d)" % len(profiles), command=lambda: set_filter(category="全部类型"),
                            font=("Microsoft YaHei UI", 8, "bold"), relief="flat", cursor="hand2", padx=6, pady=3)
        b_all_c.pack(side="left", padx=2)
        cat_btns["全部类型"] = b_all_c
        cats = list(CATEGORY_ORDER) + sorted({m["category"] for m in meta_map.values() if m["category"] not in CATEGORY_ORDER})
        for cat in cats:
            cnt = sum(1 for p in profiles if meta_map[p["name"]]["category"] == cat)
            if cnt:
                btn = tk.Button(quick2, text="%s(%d)" % (CATEGORY_SHORT.get(cat, cat), cnt),
                                command=lambda ct=cat: set_filter(category=ct),
                                font=("Microsoft YaHei UI", 8, "bold"), relief="flat", cursor="hand2", padx=6, pady=3)
                btn.pack(side="left", padx=2)
                cat_btns[cat] = btn

        render_list()
        bottom = tk.Frame(win, bg=self.BG, padx=14, pady=10);bottom.pack(fill="x")
        for text, cmd, bg_c, fg_c in (
            ("全选当前", lambda: set_visible(True), "#1e293b", self.ACCENT),
            ("取消当前", lambda: set_visible(False), "#1e293b", self.TEXT),
            ("清空全部", clear_all, "#1e293b", "#f87171"),
        ):
            tk.Button(bottom, text=text, command=cmd, bg=bg_c, fg=fg_c, font=("Microsoft YaHei UI", 9, "bold"),
                      relief="flat", cursor="hand2", padx=8, pady=5).pack(side="left", padx=2)
        self.label(bottom, variable=status_var, size=9, color=self.ACCENT, bold=True, side="left", padx=(8, 0))

        def confirm():
            chosen = [n for n in names if vars_map[n].get()]
            if not chosen:
                from tkinter import messagebox
                messagebox.showinfo("提示", "请至少勾选 1 个策略。", parent=win)
                return
            self.selected_strategies = chosen
            self.strategy_var.set(chosen[0])
            self._sync_selector_label()
            win.destroy()

        tk.Button(bottom, text="取消", command=win.destroy, bg="#334155", fg=self.TEXT, font=("Microsoft YaHei UI", 10),
                  relief="flat", cursor="hand2", padx=12, pady=6).pack(side="right", padx=(6, 0))
        tk.Button(bottom, text="确定", command=confirm, bg=self.GREEN, fg="#04140f", font=("Microsoft YaHei UI", 10, "bold"),
                  relief="flat", cursor="hand2", padx=14, pady=6).pack(side="right")

        win._set_filter = set_filter
        win._set_visible = set_visible
        win._clear_all = clear_all
        win._inner = inner
        win._confirm = confirm

    def refresh_profiles(self):
        profiles = self.cb["profiles"]()
        all_names = [p["name"] for p in profiles]
        s_val = self.filter_series_var.get() if hasattr(self, "filter_series_var") else "全部系列"
        c_val = self.filter_category_var.get() if hasattr(self, "filter_category_var") else "全部类型"
        filtered_names = [p["name"] for p in filter_profiles(profiles, s_val, c_val)]
        self.strategy_box["values"] = filtered_names
        self.selected_strategies = [n for n in self.selected_strategies if n in all_names]
        if self.strategy_var.get() not in filtered_names:
            self.strategy_var.set(filtered_names[0] if filtered_names else "")
        if not self.selected_strategies and self.strategy_var.get() in all_names:
            self.selected_strategies = [self.strategy_var.get()]
        elif len(self.selected_strategies) == 1 and filtered_names and self.selected_strategies[0] not in filtered_names:
            self.selected_strategies = [self.strategy_var.get()]
        self._sync_selector_label()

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

    def read_daily_risk_map(self):
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        try:
            data = json.loads(Path(self.cb["risk_path"]()).read_text(encoding="utf-8"))
            if data.get("date") == today:
                by_s = {}
                raw_map = data.get("by_strategy")
                if isinstance(raw_map, dict):
                    for k, v in raw_map.items():
                        if finite(v):
                            by_s[str(k)] = float(v)
                if not by_s and finite(data.get("realized_pnl")):
                    by_s["__legacy__"] = float(data["realized_pnl"])
                return today, by_s
        except Exception:
            pass
        return today, {}

    def save_daily_risk(self):
        if not self.sessions:
            return
        primary = self.session or next(iter(self.sessions.values()))
        by_s = {name: round(sess.daily_realized, 10) for name, sess in self.sessions.items()}
        value = (primary.daily_key, round(primary.daily_realized, 10), tuple(sorted(by_s.items())))
        if value == self.saved_daily:
            return
        try:
            path = Path(self.cb["risk_path"]());path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"date": value[0], "realized_pnl": value[1], "by_strategy": by_s}, ensure_ascii=False), encoding="utf-8")
            self.saved_daily = value
        except OSError:
            self.add_log("警告：无法保存当日风险账本")

    def reset_daily_risk(self):
        """Reset only the persisted daily paper-risk allowance."""
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        if self.sessions:
            for sess in self.sessions.values():
                sess.daily_key = today
                sess.daily_realized = 0.0
            self.risk_locked_announced_map.clear()
            self.saved_daily = None
            self.save_daily_risk()
            self.refresh_leaderboard(self.last_snapshot, force=True)
        else:
            try:
                path = Path(self.cb["risk_path"]());path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_suffix(path.suffix + ".tmp")
                temp.write_text(json.dumps({"date": today, "realized_pnl": 0.0, "by_strategy": {}}, ensure_ascii=False), encoding="utf-8")
                temp.replace(path);self.saved_daily = (today, 0.0, ())
            except OSError:
                self.add_log("警告：无法重置当日风险账本")
                return
        self.add_log("已重置今日模拟风控额度；余额和本次盈亏保持不变")

    def _set_picker_state(self, locked):
        if locked:
            self.strategy_box.configure(state="disabled")
            self.filter_series_box.configure(state="disabled")
            self.filter_category_box.configure(state="disabled")
            self.multi_select_btn.configure(state="disabled")
            self.select_all_btn.configure(state="disabled")
            if hasattr(self, "tp_override_entry"):
                self.tp_override_entry.configure(state="disabled")
                self.sl_override_entry.configure(state="disabled")
                self.clear_tpsl_btn.configure(state="disabled")
        else:
            self.strategy_box.configure(state="readonly")
            self.filter_series_box.configure(state="readonly")
            self.filter_category_box.configure(state="readonly")
            self.multi_select_btn.configure(state="normal")
            self.select_all_btn.configure(state="normal")
            if hasattr(self, "tp_override_entry"):
                self.tp_override_entry.configure(state="normal")
                self.sl_override_entry.configure(state="normal")
                self.clear_tpsl_btn.configure(state="normal")

    def start(self):
        from tkinter import messagebox
        if self.running:
            return
        key, source = discover_key(self.cb["config_paths"]())
        if not key:
            messagebox.showinfo("缺少API Key", "实时模拟专用API Key不可用。")
            return
        if self.locked and self.sessions:
            self.feed = LiveFeed(key, self.emit);self.feed.start();self.running = True
            self.start_btn.configure(state="disabled");self.stop_btn.configure(state="normal")
            if len(self.sessions) > 1:
                self.live_status.set("运行中 · 同测 %d 个模型 · 最近一小时滚动缓存" % len(self.sessions))
            else:
                self.live_status.set("运行中 · %s · 最近一小时滚动缓存" % next(iter(self.sessions)))
            self.add_log("继续实时模拟；原统计与缓存保留")
            return
        try:
            tp_ov = parse_optional_positive_float(self.tp_override_var.get() if hasattr(self, "tp_override_var") else "", "自定义止盈")
            sl_ov = parse_optional_positive_float(self.sl_override_var.get() if hasattr(self, "sl_override_var") else "", "自定义止损")
        except ValueError as exc:
            messagebox.showerror("止盈止损无效", str(exc))
            return
        # Use the strategy snapshot already loaded by the desktop application.
        self.refresh_profiles()
        available = list(self.strategy_box["values"])
        names = [n for n in self.selected_strategies if n in available]
        if not names and self.strategy_var.get() in available:
            names = [self.strategy_var.get()]
        if not names:
            messagebox.showinfo("选择策略", "请先选择至少一个策略")
            return
        runtimes = [self.cb["runtime"](n) for n in names]
        for rt in runtimes:
            rt["profile"] = apply_manual_tp_sl(rt["profile"], tp_ov, sl_ov)
            rt["settings"]["tp_override"] = tp_ov
            rt["settings"]["stop_loss_override"] = sl_ov
        lookback = max(
            max(rt["profile"]["trend_lookback"], rt["profile"]["lookback"], rt["profile"].get("stability_lookback_seconds", 0))
            for rt in runtimes
        ) + 15
        daily_key, daily_map = self.read_daily_risk_map()
        preload = self.preload(lookback)
        history_db = self.cb["history_db"]()
        self.sessions = {}
        self.warmup_announced_map = {}
        self.risk_locked_announced_map = {}
        inherited_locked = []
        inherited_neg = []
        for n, rt in zip(names, runtimes):
            d_pnl = daily_map.get(n, daily_map.get("__legacy__", 0.0) if len(names) == 1 else 0.0)
            sess = PaperSession(rt, preload, d_pnl, daily_key)
            sess.history_db_path = history_db
            self.sessions[n] = sess
            self.warmup_announced_map[n] = False
            if sess.daily_risk_status()[0]:
                self.risk_locked_announced_map[n] = True
                inherited_locked.append((n, sess.daily_realized))
            elif sess.daily_realized < -1e-9:
                inherited_neg.append((n, sess.daily_realized))
        self.session = next(iter(self.sessions.values()))
        self.saved_daily = None
        self.save_daily_risk()
        self.feed = LiveFeed(key, self.emit)
        self.feed.start()
        self.started_at = time.time()
        self.running = self.locked = True
        self.warmup_announced = False
        self.last_rank_refresh = 0.0
        self.last_rank_sig = None
        self.price_points.clear();self.last_chart_second = None;self.log.delete(0, "end")
        self._set_picker_state(True)
        self.start_btn.configure(state="disabled");self.stop_btn.configure(state="normal")
        if len(names) > 1:
            self.switch_account_tab("rank")
            self.live_status.set("运行中 · 同测 %d 个模型 · 最近一小时滚动缓存" % len(names))
            self.add_log("开始同盘多模型测试（共 %d 个）：%s" % (len(names), "、".join(names[:5]) + ("…" if len(names) > 5 else "")))
            self.refresh_leaderboard(force=True)
        else:
            self.switch_account_tab("log")
            self.live_status.set("运行中 · %s · 最近一小时滚动缓存" % names[0])
            self.add_log("开始：" + names[0])
            self.add_log("今日风控账本：%+.4f U" % self.session.daily_realized)
        if inherited_locked:
            preview = "、".join("%s(%+.2fU)" % (n, p) for n, p in inherited_locked[:6])
            suffix = "…等共%d个" % len(inherited_locked) if len(inherited_locked) > 6 else ""
            self.add_log("⚠ 继承今日历史日亏，以下 %d 个策略已触及日额停盘线（不开新仓，可点“重置今日额度”解除）：%s%s" % (len(inherited_locked), preview, suffix))
        if inherited_neg and len(names) > 1:
            worst = min(p for _, p in inherited_neg)
            self.add_log("提示：另有 %d 个策略继承了今日已有亏损（最大 %+.2f U），可按需点“重置今日额度”" % (len(inherited_neg), worst))
        self.add_log("历史预热：%d条；不足时自动等待实时数据补齐" % len(preload))
        if tp_ov is not None or sl_ov is not None:
            parts = []
            if tp_ov is not None:
                parts.append("止盈 %gU" % tp_ov)
            if sl_ov is not None:
                parts.append("止损 %gU" % sl_ov)
            self.add_log("已启用自定义止盈/止损：" + "｜".join(parts) + "（未填项沿用策略默认）")

    def stop(self):
        if not self.running:
            return
        if self.sessions and self.last_snapshot:
            for sess in self.sessions.values():
                sess.force_close(self.last_snapshot)
            self.save_daily_risk()
        if self.feed:
            old_feed=self.feed;threading.Thread(target=old_feed.stop, daemon=True).start();self.feed=None
        self.running = False
        self.stop_btn.configure(state="disabled")
        self.start_btn.configure(state="normal",text="继续实时模拟")
        self.live_status.set("已停止 · 缓存和统计保留；可继续或结束本次")
        self.add_log("已停止连接；缓存未删除")

    def _show_multi_report_dialog(self, summary, report_path):
        tk = self.tk
        win = tk.Toplevel(self.parent)
        win.title("多模型实时模拟对比报告")
        win.configure(bg=self.BG)
        win.geometry("760x480")
        win.transient(self.parent.winfo_toplevel())

        top = tk.Frame(win, bg=self.BG, padx=16, pady=12);top.pack(fill="x")
        mins, secs = divmod(summary["duration_seconds"], 60)
        self.label(top, "多模型同盘实时模拟对比报告（共 %d 个模型 · 运行 %d分%02d秒）" %
                   (summary["strategy_count"], mins, secs), size=13, bold=True, anchor="w", fill="x")
        self.label(top, "总平仓 %d 笔（%d胜/%d负）｜累计总已实现盈亏 %+.4f USDT｜已保存：%s" %
                   (summary["total_closed_trades"], summary["total_wins"], summary["total_losses"],
                    summary["total_realized_pnl"], report_path), size=9, color=self.MUTED, anchor="w", fill="x", pady=(4, 0))

        box = tk.Frame(win, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=8, pady=8)
        box.pack(fill="both", expand=True, padx=16, pady=(0, 10))
        cols = ("rank", "name", "trades", "win_rate", "realized", "avg", "dd")
        tree = self.ttk.Treeview(box, columns=cols, show="headings", style="LiveRank.Treeview")
        for cid, title, w, anc in (
            ("rank", "排名", 44, "center"), ("name", "策略名称", 220, "w"), ("trades", "平仓(胜/负)", 92, "center"),
            ("win_rate", "胜率", 64, "center"), ("realized", "已实现盈亏", 92, "e"),
            ("avg", "均笔盈亏", 86, "e"), ("dd", "最大回撤", 84, "e"),
        ):
            tree.heading(cid, text=title)
            tree.column(cid, width=w, anchor=anc, stretch=(cid == "name"))
        tree.tag_configure("pos", foreground=self.GREEN)
        tree.tag_configure("neg", foreground=self.RED)
        tree.tag_configure("flat", foreground="#cbd5e1")
        for idx, rep in enumerate(summary["strategies"], 1):
            pnl = float(rep["realized_pnl"])
            tag = "pos" if pnl > 1e-9 else "neg" if pnl < -1e-9 else "flat"
            tree.insert("", "end", values=(
                "#%d" % idx, rep["strategy"], "%d (%d/%d)" % (rep["closed_trades"], rep["wins"], rep["losses"]),
                "%.1f%%" % (rep["win_rate"] * 100), "%+.4f" % pnl, "%+.4f" % rep["average_pnl"],
                "%.4f" % rep["max_realized_drawdown"],
            ), tags=(tag,))
        sb = self.ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        btn_bar = tk.Frame(win, bg=self.BG, padx=16, pady=8);btn_bar.pack(fill="x")
        tk.Button(btn_bar, text="关闭", command=win.destroy, bg=self.ACCENT, fg="#04141f",
                  font=("Microsoft YaHei UI", 10, "bold"), relief="flat", cursor="hand2", padx=18, pady=6).pack(side="right")

    def end_session(self):
        from tkinter import messagebox
        if not self.sessions:
            return
        if self.running:
            self.stop()
        reports = [sess.report() for sess in self.sessions.values()]
        path = Path(self.cb["report_path"]());path.parent.mkdir(parents=True,exist_ok=True)

        if len(reports) == 1:
            report = reports[0]
            payload = json.dumps(report,ensure_ascii=False,indent=2)
        else:
            reports.sort(key=lambda r: (r["realized_pnl"], r["win_rate"], r["closed_trades"]), reverse=True)
            total_trades = sum(int(r["closed_trades"]) for r in reports)
            total_wins = sum(int(r["wins"]) for r in reports)
            total_losses = sum(int(r["losses"]) for r in reports)
            total_pnl = round(sum(float(r["realized_pnl"]) for r in reports), 8)
            duration_s = max((int(r.get("duration_seconds") or 0) for r in reports), default=0)
            report = {
                "mode": "multi_strategy",
                "strategy": "多模型同测 (%d个)" % len(reports),
                "strategy_count": len(reports),
                "duration_seconds": duration_s,
                "total_closed_trades": total_trades,
                "total_wins": total_wins,
                "total_losses": total_losses,
                "total_realized_pnl": total_pnl,
                "strategies": reports,
            }
            payload = json.dumps(report, ensure_ascii=False, indent=2)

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

        for sess in self.sessions.values():
            sess.purge_market_data()
        self.feed = self.session = self.last_snapshot = None
        self.sessions = {}
        self.warmup_announced_map = {}
        self.risk_locked_announced_map = {}
        self.locked = False;self.started_at = None
        self.price_points.clear();self.log.delete(0, "end")
        for item in self.rank_tree.get_children():
            self.rank_tree.delete(item)
        self._set_picker_state(False)
        self.start_btn.configure(state="normal",text="开始实时模拟");self.stop_btn.configure(state="disabled")
        self.live_status.set("未启动 · 支持单选或多模型同测 · 不发送真实订单")
        self.round_time.set("等待连接");self.round_detail.set("目标 —\n参考 —\n价差 —");self.price_text.set("参考价 —   现货 —")
        for variables in (self.up_vars, self.down_vars):
            for variable in variables: variable.set("—")
        self.connection.set("预测流 ○   参考价 ○   币安 ○");self.draw_chart()

        if len(reports) == 1:
            r0 = reports[0]
            minutes, seconds = divmod(r0["duration_seconds"], 60)
            text = ("策略：%s\n运行：%d分%02d秒\n已实现净收益：%+.4f USDT\n平仓：%d（%d胜/%d负） 胜率：%.1f%%\n"
                    "平均每笔：%+.4f USDT\n最大已实现回撤：%.4f USDT\n投入次数：1U=%d，2U=%d，5U=%d\n不确定仓位：%d\n\n最新报告已覆盖保存：%s" %
                    (r0["strategy"], minutes, seconds, r0["realized_pnl"], r0["closed_trades"], r0["wins"], r0["losses"],
                     r0["win_rate"]*100, r0["average_pnl"], r0["max_realized_drawdown"], r0["position_sizes"]["1"],
                     r0["position_sizes"]["2"], r0["position_sizes"]["5"], r0["unresolved"], path))
            self.account_text.set("上次报告\n净收益 %+.4f U｜%d胜/%d负｜最大回撤 %.4f U" %
                                  (r0["realized_pnl"], r0["wins"], r0["losses"], r0["max_realized_drawdown"]))
            messagebox.showinfo("本次实时模拟报告", text)
        else:
            top1 = reports[0]
            self.account_text.set("上次多模型报告（%d个）｜总平仓 %d 笔｜累计 %+.4f U\n最佳 #%s (%+.4f U)" %
                                  (report["strategy_count"], report["total_closed_trades"], report["total_realized_pnl"],
                                   top1["strategy"], top1["realized_pnl"]))
            self._show_multi_report_dialog(report, path)

    def add_log(self, text):
        self.log.insert("end", datetime.now(TZ).strftime("%H:%M:%S  ") + text)
        if self.log.size() > 300:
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
        if self.running and self.feed and self.sessions:
            signal_age = max(float(s.settings.get("signal_max_age_seconds", 2)) for s in self.sessions.values())
            snapshot = self.feed.snapshot(signal_age);self.last_snapshot = snapshot
            multi = len(self.sessions) > 1
            for name, sess in self.sessions.items():
                for event in sess.update(snapshot):
                    if multi:
                        if event.get("kind") != "diagnostic":
                            self.add_log("[%s] %s" % (name, event["text"]))
                    else:
                        self.add_log(event["text"])
            self.save_daily_risk()
            self.update_display(snapshot)
        self.parent.after(250, self.tick)

    def _ranked_rows(self, now_ms, rstart):
        rows = []
        for name, sess in self.sessions.items():
            pos = sess.position
            unrl = float(sess.last_mark) if (pos and sess.last_mark is not None) else 0.0
            total = sess.realized + unrl
            win_rate = (sess.wins / len(sess.closed_trades)) if sess.closed_trades else 0.0
            _, _, _, _, ready, _ = sess.warmup_status(now_ms, rstart)
            risk_locked, _, _ = sess.daily_risk_status()
            pos_str = "—" if not pos else ("%s %.1f" % ("涨" if pos["side"] == "up" else "跌", pos["cost"]))
            rows.append((total, sess.realized, win_rate, len(sess.closed_trades), name, ready, sess.wins, sess.losses, unrl, pos_str, risk_locked))
        rows.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
        return rows

    def refresh_leaderboard(self, snapshot=None, force=False):
        if not self.sessions:
            return
        now_m = time.monotonic()
        if not force and now_m - self.last_rank_refresh < 0.9:
            return
        now_ms = snapshot["now_ms"] if snapshot else int(time.time() * 1000)
        rstart = (snapshot.get("round") or {}).get("start") if snapshot else None
        rows = self._ranked_rows(now_ms, rstart)
        sig = tuple((r[4], round(r[0], 4), r[3], r[5], r[9], r[10]) for r in rows)
        if not force and sig == self.last_rank_sig:
            self.last_rank_refresh = now_m
            return
        self.last_rank_sig = sig
        self.last_rank_refresh = now_m
        for item in self.rank_tree.get_children():
            self.rank_tree.delete(item)
        for idx, (total, realized, _wr, n_tr, name, ready, wins, losses, unrl, pos_str, risk_locked) in enumerate(rows, 1):
            status_text = "日额停盘" if risk_locked else ("就绪" if ready else "预热")
            tag = "locked" if risk_locked else ("pos" if total > 1e-9 else "neg" if total < -1e-9 else "flat")
            self.rank_tree.insert("", "end", values=(
                idx, name, status_text, "%d(%d/%d)" % (n_tr, wins, losses),
                "%+.3f" % realized, "%+.3f" % unrl, "%+.3f" % total, pos_str,
            ), tags=(tag,))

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

        rstart = round_info.get("start") if round_info else None
        elapsed = max(0, int(time.time() - self.started_at)) if self.started_at else 0

        if len(self.sessions) == 1:
            name = next(iter(self.sessions))
            sess = self.sessions[name]
            position = sess.position
            position_text = "无持仓" if not position else "%s %.2fU｜浮动 %s" % ("涨" if position["side"] == "up" else "跌", position["cost"], "—" if sess.last_mark is None else "%+.4f" % sess.last_mark)
            self.account_text.set("余额 %.4f U｜已实现 %+.4f U｜今日风控 %+.4f U\n%s｜交易 %d｜%d胜/%d负\n已运行 %02d:%02d｜原始策略数据仅保留最近1小时" %
                (sess.cash, sess.realized, sess.daily_realized, position_text, sess.trade_count, sess.wins, sess.losses, elapsed // 60, elapsed % 60))
            cont, req_s, c_r, r_r, ready, stitched = sess.warmup_status(snapshot["now_ms"], rstart)
            risk_locked, _, daily_limit = sess.daily_risk_status()
            p_sec = min(1.0, cont / req_s) if req_s > 0 else 1.0
            p_rnd = min(1.0, c_r / r_r) if r_r > 0 else 1.0
            pct = min(100.0, min(p_sec, p_rnd) * 100.0)
            self.warmup_bar["value"] = pct
            self.warmup_pct.set("%.0f%%" % pct)
            if risk_locked:
                self.warmup_var.set("⚠ 日额停盘（今日风控 %+.2f / -%.2f U，可点“重置今日额度”解除）" % (sess.daily_realized, daily_limit))
                self.warmup_label.configure(fg=self.RED)
                self.live_status.set("运行中 · 日额停盘（可点重置今日额度）")
                if not self.risk_locked_announced_map.get(name):
                    self.risk_locked_announced_map[name] = True
                    self.add_log("⚠ 今日风控 %+.2f U 已触及日额停盘线，今日停止开新仓（可点“重置今日额度”解除）" % sess.daily_realized)
            elif ready:
                if self.risk_locked_announced_map.get(name):
                    self.risk_locked_announced_map[name] = False
                    self.live_status.set("运行中 · 数据已完整对接")
                tag = "历史库已无缝对接" if stitched else "已满足策略所需窗口"
                self.warmup_var.set("✓ 数据已完整对接（%s）· 策略正式运行中（已连续 %d 秒）" % (tag, int(cont)))
                self.warmup_label.configure(fg=self.GREEN)
                if not self.warmup_announced:
                    self.warmup_announced = True
                    self.live_status.set("运行中 · 数据已完整对接")
                    self.add_log("✓ %s，数据已完整对接，策略正式开始运行！" % tag)
            else:
                self.risk_locked_announced_map[name] = False
                rem_s = max(0, int(math.ceil(req_s - cont)))
                if r_r > 0 and c_r < r_r:
                    self.warmup_var.set("数据预热中：已连续 %d/%d 秒｜完整局 %d/%d（等待历史库重合对接…）" % (int(cont), int(req_s), c_r, r_r))
                else:
                    self.warmup_var.set("数据预热中：已连续 %d / %d 秒（还需约 %d 秒｜同步检测历史库重合…）" % (int(cont), int(req_s), rem_s))
                self.warmup_label.configure(fg="#fbbf24")
                if self.warmup_announced:
                    self.warmup_announced = False
                    self.live_status.set("重新预热中…")
            self.refresh_leaderboard(snapshot)
        else:
            rows = self._ranked_rows(snapshot["now_ms"], rstart)
            ready_cnt = sum(1 for r in rows if r[5])
            locked_cnt = sum(1 for r in rows if r[10])
            total_closed = sum(r[3] for r in rows)
            total_wins = sum(r[6] for r in rows)
            total_losses = sum(r[7] for r in rows)
            sum_total = sum(r[0] for r in rows)
            top1 = rows[0]
            lock_seg = ("｜日额停盘 %d" % locked_cnt) if locked_cnt else ""
            self.account_text.set("同测 %d 模型｜就绪 %d/%d%s｜平仓 %d (%d胜/%d负)｜累计总盈亏 %+.4f U\n领跑 #%s (%+.4f U)｜已运行 %02d:%02d" %
                (len(rows), ready_cnt, len(rows), lock_seg, total_closed, total_wins, total_losses, sum_total, top1[4], top1[0], elapsed // 60, elapsed % 60))
            self.refresh_leaderboard(snapshot)

            pcts = []
            max_rem_s = 0
            stitched_any = False
            cont_max = 0
            for name, sess in self.sessions.items():
                cont, req_s, c_r, r_r, ready, stitched = sess.warmup_status(snapshot["now_ms"], rstart)
                cont_max = max(cont_max, int(cont))
                stitched_any = stitched_any or stitched
                p_sec = min(1.0, cont / req_s) if req_s > 0 else 1.0
                p_rnd = min(1.0, c_r / r_r) if r_r > 0 else 1.0
                pcts.append(min(p_sec, p_rnd) * 100.0)
                if not ready:
                    max_rem_s = max(max_rem_s, int(math.ceil(max(0.0, req_s - cont))))
                if ready and not self.warmup_announced_map.get(name):
                    self.warmup_announced_map[name] = True
                    self.add_log("✓ [%s] 预热就绪，开始实盘判断" % name)
                elif not ready and self.warmup_announced_map.get(name):
                    self.warmup_announced_map[name] = False
                risk_locked, _, _ = sess.daily_risk_status()
                if risk_locked and not self.risk_locked_announced_map.get(name):
                    self.risk_locked_announced_map[name] = True
                    self.add_log("⚠ [%s] 今日风控 %+.2f U 已触及日额停盘线，今日停止开新仓" % (name, sess.daily_realized))
                elif not risk_locked:
                    self.risk_locked_announced_map[name] = False
            avg_pct = min(100.0, sum(pcts) / len(pcts)) if pcts else 0.0
            self.warmup_bar["value"] = avg_pct
            self.warmup_pct.set("%d/%d" % (ready_cnt, len(rows)))
            if ready_cnt == len(rows):
                tag = "历史库已无缝对接" if stitched_any else "全部模型已满足预热"
                self.warmup_var.set("✓ %s · %d 个模型全部运行中（已连续 %d 秒）" % (tag, len(rows), cont_max))
                self.warmup_label.configure(fg=self.GREEN)
                self.live_status.set("运行中 · 同测 %d 模型（全部就绪）" % len(rows))
            else:
                self.warmup_var.set("多模型预热中：已就绪 %d/%d 个｜已连续 %d 秒（其余约需 %d 秒或等待完整局）" % (ready_cnt, len(rows), cont_max, max_rem_s))
                self.warmup_label.configure(fg="#fbbf24")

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

