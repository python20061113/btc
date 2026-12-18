# -*- coding: utf-8 -*-
"""Bundled strategy API runtime; independent of the user-selected strategy folder."""
"""Stable, shared Strategy API v2 primitives for offline and live simulation."""
import bisect
import math
import statistics
from collections import deque


API_VERSION = 3
CAPABILITIES = (
    "price_history", "multi_window_statistics", "book_history", "order_flow_imbalance",
    "prior_round_history", "fee_math", "position_state", "persistent_strategy_state",
    "dynamic_entry_plan", "hold_to_settlement", "trailing_exit_context",
    "gap_safe_series", "data_quality_gate", "continuous_strategy_state",
    "spot_price_series", "account_risk_context",
    "shared_frame_cache", "spot_basis_median", "volatility_ratio",
<<<<<<< HEAD
    "maker_limit_orders",
=======
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
)

DEFAULT_MAX_GAP_MS = 8000


def finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def build_segment_index(times_ms, max_gap_ms=DEFAULT_MAX_GAP_MS):
    """历史序列预建连续片段索引；当前视图只取now_ms之前的位置。"""
    from array import array
    starts = array('I')
    origin = 0
    for index, stamp in enumerate(times_ms):
        if index and stamp - times_ms[index-1] > max_gap_ms:
            origin = index
        starts.append(origin)
    return starts


class PriceSeriesView:
    """Read-only causal price history, clipped after the latest data gap."""
    def __init__(self, times_ms, values, now_ms, max_gap_ms=DEFAULT_MAX_GAP_MS, segment_starts=None, available_ms=None, segment_offset=0):
        self._times = times_ms
        self._prices = values
        self._end = bisect.bisect_right(times_ms, now_ms)
        if available_ms is not None:
            self._end = min(self._end, bisect.bisect_right(available_ms, now_ms))
        self.now_ms = int(now_ms)
        self.max_gap_ms = int(max_gap_ms)
        self._segment_origins = segment_starts
        self._segment_offset = int(segment_offset)
        self._segment_start = self._end
        if self._end and segment_starts is not None:
            self._segment_start = max(0, int(segment_starts[self._end - 1]) - self._segment_offset)
        else:
            if self._end:
                self._segment_start = self._end - 1
                while self._segment_start > 0:
                    if self._times[self._segment_start] - self._times[self._segment_start - 1] > self.max_gap_ms:
                        break
                    self._segment_start -= 1
        self._pts_cache = {}
        self._vals_cache = {}
        self._rv_cache = {}
        self._slope_cache = {}
        self._basis_cache = {}
        self._stat_features = None

    @property
    def segment_id(self):
        # Zero means no visible break inside the retained history.  This stays
        # stable when the live engine prunes old points from the left.
        if self._segment_start >= self._end:
            return None
        return self._times[self._segment_start] if self._segment_start > 0 else 0

    @property
    def continuous_seconds(self):
        if self._segment_start >= self._end:
            return 0.0
        return max(0.0, (self.now_ms - self._times[self._segment_start]) / 1000.0)

    def has_continuous(self, seconds):
        return self.continuous_seconds + 1e-9 >= float(seconds)

    @property
    def times(self):
        # A copy prevents a strategy from seeing future timestamps or mutating engine data.
        return list(self._times[self._segment_start:self._end])

    @property
    def prices(self):
        return list(self._prices[self._segment_start:self._end])

    @property
    def current(self):
        return self._prices[self._end - 1] if self._end else None

    def value_at_ms(self, stamp_ms, max_age_ms=8000):
        i = bisect.bisect_right(self._times, stamp_ms, self._segment_start, self._end) - 1
        if i < self._segment_start or stamp_ms - self._times[i] > max_age_ms:
            return None
        return self._prices[i]

    def _raw_value_at_ms(self, stamp_ms, max_age_ms=8000):
        i = bisect.bisect_right(self._times, stamp_ms, 0, self._end) - 1
        if i < 0 or stamp_ms - self._times[i] > max_age_ms:
            return None
        return self._prices[i]

    def _raw_is_continuous(self, start_ms, end_ms):
        """Internal full-history check used only for completed-round sampling."""
        left = bisect.bisect_right(self._times, start_ms, 0, self._end) - 1
        right = bisect.bisect_right(self._times, end_ms, 0, self._end)
        if left < 0 or start_ms - self._times[left] > self.max_gap_ms:
            return False
        if right <= left or end_ms - self._times[right - 1] > self.max_gap_ms:
            return False
        if self._segment_origins is not None:
            return max(0, int(self._segment_origins[right-1]) - self._segment_offset) <= left
        previous = self._times[left]
        for index in range(left + 1, right):
            stamp = self._times[index]
            if stamp - previous > self.max_gap_ms:
                return False
            previous = stamp
        return True

    def at(self, seconds_ago, max_age_seconds=5):
        return self.value_at_ms(self.now_ms - float(seconds_ago) * 1000, float(max_age_seconds) * 1000)

    def _points_seq(self, window_seconds):
        key = float(window_seconds)
        cached = self._pts_cache.get(key)
        if cached is None:
            start = bisect.bisect_left(self._times, self.now_ms - key * 1000,
                                       self._segment_start, self._end)
            cached = tuple(zip(self._times[start:self._end], self._prices[start:self._end]))
            self._pts_cache[key] = cached
        return cached

    def points(self, window_seconds):
        return list(self._points_seq(window_seconds))

    def _values_seq(self, window_seconds):
        key = float(window_seconds)
        cached = self._vals_cache.get(key)
        if cached is None:
            start = bisect.bisect_left(self._times, self.now_ms - key * 1000,
                                       self._segment_start, self._end)
            cached = tuple(self._prices[start:self._end])
            self._vals_cache[key] = cached
        return cached

    def values(self, window_seconds):
        return list(self._values_seq(window_seconds))

    def change(self, seconds):
        old = self.at(seconds)
        return None if old is None or self.current is None else self.current - old

    def changes(self, windows=(5, 10, 15, 30, 60, 120, 180, 300)):
        result = {}
        for window in windows:
            value = self.change(window)
            if value is not None:
                result[int(window)] = value
        return result

    def mean(self, window_seconds):
        xs = self._values_seq(window_seconds)
        return statistics.fmean(xs) if xs else None

    def std(self, window_seconds):
        xs = self._values_seq(window_seconds)
        return statistics.pstdev(xs) if len(xs) >= 2 else None

    def extrema(self, window_seconds):
        xs = self._values_seq(window_seconds)
        if not xs:
            return {"min": None, "max": None, "range": None}
        low, high = min(xs), max(xs)
        return {"min": low, "max": high, "range": high - low}

    def percentile(self, value=None, window_seconds=300):
        xs = self._values_seq(window_seconds)
        value = self.current if value is None else value
        return None if not xs or value is None else sum(x <= value for x in xs) / len(xs)

    def zscore(self, window_seconds):
        mean, std = self.mean(window_seconds), self.std(window_seconds)
        return None if mean is None or not std or self.current is None else (self.current - mean) / std

    def realized_volatility(self, window_seconds=300, min_samples=10):
        key = (float(window_seconds), int(min_samples))
        if key in self._rv_cache:
            return self._rv_cache[key]
        start = bisect.bisect_left(self._times, self.now_ms - float(window_seconds) * 1000,
                                   self._segment_start, self._end)
        times = self._times
        prices = self._prices
        squared = elapsed = 0.0
        samples = 0
        if start + 1 < self._end:
            t0 = times[start]
            p0 = prices[start]
            for i in range(start + 1, self._end):
                t1 = times[i]
                p1 = prices[i]
                dt = (t1 - t0) / 1000.0
                if 0 < dt <= 5:
                    squared += (p1 - p0) ** 2
                    elapsed += dt
                    samples += 1
                t0 = t1
                p0 = p1
        res = None if samples < min_samples or elapsed <= 0 else math.sqrt(squared / elapsed)
        self._rv_cache[key] = res
        return res

    def volatility_ratio(self, short_window=15, long_window=180, short_min_samples=5, long_min_samples=20):
        rv_short = self.realized_volatility(window_seconds=short_window, min_samples=short_min_samples)
        rv_long = self.realized_volatility(window_seconds=long_window, min_samples=long_min_samples)
        if rv_short is None or rv_long is None or rv_long <= 0:
            return None
        return rv_short / rv_long

    def spot_basis_median(self, spot_view, window_seconds=60, min_samples=15, max_age_ms=2000):
        if spot_view is None:
            return None
        key = (id(spot_view), float(window_seconds), int(min_samples), int(max_age_ms))
        cached = self._basis_cache.get(key)
        if cached is not None and cached[0] is spot_view:
            return cached[1]
        diffs = []
        last_second = None
        for stamp, value in spot_view._points_seq(window_seconds):
            second = int(stamp) // 1000
            if second == last_second:
                continue
            last_second = second
            ref = self.value_at_ms(stamp, max_age_ms=max_age_ms)
            if finite(value) and finite(ref):
                diffs.append(float(value) - float(ref))
        if len(diffs) < int(min_samples):
            res = None
        else:
            ordered = sorted(diffs)
            n = len(ordered)
            res = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0
        self._basis_cache[key] = (spot_view, res)
        return res

    def fair_spot(self, spot_view, window_seconds=60, min_samples=15, max_age_ms=2000):
        if spot_view is None:
            return None
        current = spot_view.current
        if not finite(current):
            return None
        median = self.spot_basis_median(
            spot_view,
            window_seconds=window_seconds,
            min_samples=min_samples,
            max_age_ms=max_age_ms,
        )
        if median is None:
            return None
        return float(current) - median

    def slope(self, window_seconds=60):
        key = float(window_seconds)
        if key in self._slope_cache:
            return self._slope_cache[key]
        points = self._points_seq(window_seconds)
        if len(points) < 2:
            self._slope_cache[key] = None
            return None
        x0 = points[0][0]
        xs = [(t - x0) / 1000.0 for t, _ in points]
        ys = [p for _, p in points]
        xm, ym = statistics.fmean(xs), statistics.fmean(ys)
        denominator = sum((x - xm) ** 2 for x in xs)
        res = None if denominator <= 0 else sum((x - xm) * (y - ym) for x, y in zip(xs, ys)) / denominator
        self._slope_cache[key] = res
        return res

    def direction_changes(self, window_seconds=60, deadband=0.0):
        points = self._points_seq(window_seconds)
        signs = []
        for (_, p0), (_, p1) in zip(points, points[1:]):
            delta = p1 - p0
            sign = 1 if delta > deadband else -1 if delta < -deadband else 0
            if sign and (not signs or sign != signs[-1]):
                signs.append(sign)
        return max(0, len(signs) - 1)


class RoundHistoryView:
    """Prior completed 300-second rounds derived only from already-known prices."""
    def __init__(self, price_view, current_start, cache=None):
        self.price = price_view
        self.current_start = float(current_start)
        self._probe_cache = cache

    def at_elapsed(self, elapsed, lookback_seconds=3600):
        key = (self.current_start, float(elapsed), float(lookback_seconds))
        if self._probe_cache is not None and key in self._probe_cache:
            return [dict(row) for row in self._probe_cache[key]]
        result = []
        start = int(self.current_start) // 300 * 300 - 300
        oldest = self.current_start - float(lookback_seconds)
        while start >= oldest:
            start_ms, end_ms = start * 1000, (start + 300) * 1000
            if not self.price._raw_is_continuous(start_ms, end_ms):
                start -= 300
                continue
            target = self.price._raw_value_at_ms(start_ms)
            probe = self.price._raw_value_at_ms(int((start + elapsed) * 1000))
            final = self.price._raw_value_at_ms(end_ms)
            if target is not None and probe is not None and final is not None and probe != target and final != target:
                lead = 1 if probe > target else -1
                winner = 1 if final > target else -1
                result.append({"start": start, "target": target, "probe": probe, "final": final,
                               "distance": probe - target, "lead": lead, "winner": winner, "stable": lead == winner})
            start -= 300
        if self._probe_cache is not None:
            self._probe_cache[key] = [dict(row) for row in result]
        return result

    def stability(self, elapsed, lookback_seconds=3600, direction=None, min_abs_distance=0.0):
        rows = [r for r in self.at_elapsed(elapsed, lookback_seconds)
                if abs(r["distance"]) >= min_abs_distance and (direction is None or r["lead"] == direction)]
        if not rows:
            return {"probability": None, "wins": 0, "total": 0, "rows": []}
        wins = sum(r["stable"] for r in rows)
        return {"probability": (wins + 1.0) / (len(rows) + 2.0), "wins": wins, "total": len(rows), "rows": rows}


class BookSeriesView:
    """Current and recent top-of-book features for Up and Down."""
    def __init__(self, records, now_ms, converter=None, times=None, segment_start_ms=None, ofi_provider=None):
        self.now_ms = int(now_ms)
        # deque[i] walks from an end. Repeated indexed window queries over a
        # live deque otherwise turn a linear feature pass into quadratic work.
        if isinstance(records,deque):records=tuple(records)
        self._records = records
        self._times = times if times is not None else [int(t) for t, _ in records]
        self._end = bisect.bisect_right(self._times, now_ms)
        self._converter = converter or (lambda value: dict(value))
        self._segment_start = bisect.bisect_left(
            self._times, int(segment_start_ms), 0, self._end
        ) if segment_start_ms is not None else 0
        self._ofi_provider = ofi_provider
        self._ofi_cache = {}
        self._snap_cache = {}

    @property
    def records(self):
        out = []
        for i in range(self._segment_start, self._end):
            value = self._converter(self._records[i][1])
            if value is not None:
                out.append((int(self._records[i][0]), value))
        return out

    @property
    def current(self):
        for i in range(self._end - 1, self._segment_start - 1, -1):
            value = self._converter(self._records[i][1])
            if value is not None:
                return value
        return {}

    def snapshots(self, window_seconds=60):
        win = float(window_seconds)
        cached = self._snap_cache.get(win)
        if cached is not None:
            return list(cached)
        cutoff = self.now_ms - win * 1000
        start = bisect.bisect_left(self._times, cutoff, self._segment_start, self._end)
        out = []
        for i in range(start, self._end):
            value = self._converter(self._records[i][1])
            if value is not None:
                out.append((int(self._records[i][0]), value))
        self._snap_cache[win] = out
        return list(out)

    def spread(self, side):
        ask, bid = self.current.get(side + "_ask"), self.current.get(side + "_bid")
        return None if ask is None or bid is None else ask - bid

    def imbalance(self, side):
        bid = self.current.get(side + "_bid_size") or 0.0
        ask = self.current.get(side + "_ask_size") or 0.0
        total = bid + ask
        return 0.0 if total <= 0 else (bid - ask) / total

    def order_flow_imbalance(self, side, window_seconds=10, normalized=True):
        key = (side, float(window_seconds), bool(normalized))
        cached = self._ofi_cache.get(key)
        if cached is not None:
            return cached
        if self._ofi_provider is not None:
            cutoff = self.now_ms - float(window_seconds) * 1000
            start = bisect.bisect_left(self._times, cutoff, self._segment_start, self._end)
            res = self._ofi_provider(side, start, self._end, normalized)
            self._ofi_cache[key] = res
            return res
        rows = self.snapshots(window_seconds)
        value = depth = 0.0
        for (_, old), (_, new) in zip(rows, rows[1:]):
            b0, b1 = old.get(side + "_bid"), new.get(side + "_bid")
            a0, a1 = old.get(side + "_ask"), new.get(side + "_ask")
            qb0, qb1 = old.get(side + "_bid_size") or 0.0, new.get(side + "_bid_size") or 0.0
            qa0, qa1 = old.get(side + "_ask_size") or 0.0, new.get(side + "_ask_size") or 0.0
            if None in (b0, b1, a0, a1):
                continue
            value += (qb1 if b1 >= b0 else 0.0) - (qb0 if b1 <= b0 else 0.0)
            value -= (qa1 if a1 <= a0 else 0.0) - (qa0 if a1 >= a0 else 0.0)
            depth += (qb0 + qb1 + qa0 + qa1) / 4.0
        res = value / depth if normalized and depth > 0 else value
        self._ofi_cache[key] = res
        return res


class FeeView:
    def __init__(self, rate_bps):
        self.rate_bps = float(rate_bps) if finite(rate_bps) else None

    def buy_net_shares(self, budget, ask):
        if self.rate_bps is None or not ask or ask <= 0:
            return None
        gross = float(budget) / ask
        fee_value = self.rate_bps / 10000.0 * min(ask, 1.0 - ask) * gross
        return gross - fee_value / ask

    def break_even_probability(self, ask):
        shares = self.buy_net_shares(1.0, ask)
        return None if not shares or shares <= 0 else 1.0 / shares

    def maker_buy_net_shares(self, budget, limit_price, maker_fee_bps=0.0):
        if not finite(limit_price) or float(limit_price) <= 0:
            return None
        lp = float(limit_price)
        gross = float(budget) / lp
        fee_value = (float(maker_fee_bps) / 10000.0) * min(lp, 1.0 - lp) * gross
        return gross - fee_value / lp

    def maker_break_even_probability(self, limit_price, maker_fee_bps=0.0):
        shares = self.maker_buy_net_shares(1.0, limit_price, maker_fee_bps=maker_fee_bps)
        return None if not shares or shares <= 0 else 1.0 / shares


def statistical_features(price_view):
    """Shared gap-safe features used identically by history and live engines."""
    cached = getattr(price_view, "_stat_features", None)
    if cached is not None:
        return dict(cached, returns=dict(cached["returns"]))
    current = price_view.current
    result = {"returns": {}, "volatility_per_s": None, "volatility_samples": 0, "twap_60": None}
    if current is None:
        return result
    result["returns"] = price_view.changes((5, 10, 15, 30, 60, 120, 180, 300))
    if hasattr(price_view, "_times") and hasattr(price_view, "_prices") and hasattr(price_view, "_segment_start"):
        times = price_view._times
        prices = price_view._prices
        seg_start = price_view._segment_start
        end = price_view._end
        now_ms = price_view.now_ms
        max_gap_s = price_view.max_gap_ms / 1000.0
        start300 = bisect.bisect_left(times, now_ms - 300000.0, seg_start, end)
        squared = elapsed = 0.0
        samples = 0
        if start300 + 1 < end:
            t0 = times[start300]
            p0 = prices[start300]
            for i in range(start300 + 1, end):
                t1 = times[i]
                p1 = prices[i]
                dt = (t1 - t0) / 1000.0
                if 0 < dt <= max_gap_s:
                    squared += (p1 - p0) ** 2
                    elapsed += dt
                    samples += 1
                t0 = t1
                p0 = p1
        if samples >= 30 and elapsed > 0:
            result["volatility_per_s"] = math.sqrt(squared / elapsed)
            result["volatility_samples"] = samples
        start60 = bisect.bisect_left(times, now_ms - 60000.0, seg_start, end)
        if start60 < end:
            result["twap_60"] = statistics.fmean(prices[start60:end])
    else:
        points = price_view._points_seq(300) if hasattr(price_view, "_points_seq") else price_view.points(300)
        squared = elapsed = 0.0
        samples = 0
        for (t0, p0), (t1, p1) in zip(points, points[1:]):
            dt = (t1 - t0) / 1000.0
            if 0 < dt <= price_view.max_gap_ms / 1000.0:
                squared += (p1 - p0) ** 2
                elapsed += dt
                samples += 1
        if samples >= 30 and elapsed > 0:
            result["volatility_per_s"] = math.sqrt(squared / elapsed)
            result["volatility_samples"] = samples
        recent = price_view._values_seq(60) if hasattr(price_view, "_values_seq") else price_view.values(60)
        if recent:
            result["twap_60"] = statistics.fmean(recent)
    if hasattr(price_view, "_stat_features"):
        price_view._stat_features = result
    return dict(result, returns=dict(result["returns"]))


def data_quality(price_view, rounds_view, params, elapsed):
    default_required = max(float(params.get("lookback", 0) or 0),
                           float(params.get("trend_lookback", 0) or 0))
    required = float(params.get("continuous_lookback_seconds", default_required) or 0)
    history_seconds = float(params.get("history_lookback_seconds", 3600) or 3600)
    min_rounds = int(params.get("min_clean_rounds", 0) or 0)
    clean_rounds = rounds_view.at_elapsed(elapsed, history_seconds) if min_rounds else []
    reasons = []
    if price_view.continuous_seconds + 1e-9 < required:
        reasons.append("continuous_history_short")
    if len(clean_rounds) < min_rounds:
        reasons.append("clean_rounds_short")
    return {
        "ready": not reasons,
        "reasons": reasons,
        "segment_id": price_view.segment_id,
        "continuous_seconds": price_view.continuous_seconds,
        "required_continuous_seconds": required,
        "clean_rounds": len(clean_rounds),
        "required_clean_rounds": min_rounds,
        "history_lookback_seconds": history_seconds,
    }


def prepare_strategy_state(state, segment_id):
    """Reset path-dependent state once when a new continuous segment begins."""
    state.setdefault("session", {})
    state.setdefault("round", {})
    state.setdefault("continuous", {})
    if state.get("_data_segment_id") != segment_id:
        state["round"].clear()
        state["continuous"].clear()
        state["_data_segment_id"] = segment_id
    return state


def build_account_context(available_cash, daily_realized_pnl, total_realized_pnl, limits=None):
    """Unified causal account & risk snapshot shared by history, live paper, and real trading."""
    limits = limits or {}
    daily_limit = limits.get("max_daily_loss_usdt")
    max_order = limits.get("max_order_usdt")
    daily_pnl = float(daily_realized_pnl or 0.0)
    remaining_risk = max(0.0, float(daily_limit) + daily_pnl) if finite(daily_limit) else None
    return {
        "available_cash": float(available_cash) if finite(available_cash) else 0.0,
        "daily_realized_pnl": daily_pnl,
        "total_realized_pnl": float(total_realized_pnl or 0.0),
        "daily_loss_limit": float(daily_limit) if finite(daily_limit) else None,
        "max_order_usdt": float(max_order) if finite(max_order) else None,
        "daily_remaining_risk": remaining_risk,
    }


def build_spot_context(spot_view, reference=None):
    """Unified causal Binance spot price view & basis shared across all three engines."""
    spot_price = spot_view.current if spot_view is not None else None
    if not finite(spot_price):
        spot_price = None
    basis = (float(spot_price) - float(reference)) if (spot_price is not None and finite(reference)) else None
    return {
        "spot": spot_view,
        "spot_price": float(spot_price) if spot_price is not None else None,
        "spot_basis": basis,
    }


def normalize_entry_decision(answer):
    if answer is None:
        return None
    if isinstance(answer, str):
        return {"side": answer, "hold_to_settlement": False, "order_type": "market", "reason": "strategy_signal", "metadata": {}}
    if not isinstance(answer, dict):
        raise ValueError("decide须返回up/down、指令字典或None")
    plan = dict(answer)
    if plan.get("side") not in ("up", "down"):
        raise ValueError("入场指令side只能是up或down")
    order_type = str(plan.get("order_type") or "market").strip().lower()
    if order_type not in ("market", "limit_post_only"):
        raise ValueError("order_type只能是market或limit_post_only")
    plan["order_type"] = order_type
    if order_type == "limit_post_only":
        lp = plan.get("limit_price")
        if not finite(lp) or not (0.01 <= float(lp) <= 0.99):
            raise ValueError("limit_post_only入场必须提供有效limit_price(0.01~0.99)")
        plan["limit_price"] = round(float(lp), 4)
        plan["ttl_seconds"] = max(2.0, float(plan.get("ttl_seconds", 12.0)))
        plan["cancel_remaining"] = max(5.0, float(plan.get("cancel_remaining", 20.0)))
        shock = plan.get("cancel_on_spot_shock_sigma")
        plan["cancel_on_spot_shock_sigma"] = float(shock) if finite(shock) and float(shock) > 0 else None
    plan.setdefault("hold_to_settlement", False)
    plan.setdefault("reason", "strategy_signal")
    plan.setdefault("metadata", {})
    return plan


def normalize_exit_decision(answer):
    if answer is None or answer is False:
        return None
    if isinstance(answer, str):
        return answer
    if isinstance(answer, dict):
        if answer.get("action", "sell") == "hold":
            return None
        return str(answer.get("reason") or "strategy_exit")
    raise ValueError("should_exit须返回原因字符串、退出指令字典或None")
