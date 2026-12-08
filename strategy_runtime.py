# -*- coding: utf-8 -*-
"""Bundled strategy API runtime; independent of the user-selected strategy folder."""
"""Stable, shared Strategy API v2 primitives for offline and live simulation."""
import bisect
import math
import statistics

API_VERSION = 3
CAPABILITIES = (
    "price_history", "multi_window_statistics", "book_history", "order_flow_imbalance",
    "prior_round_history", "fee_math", "position_state", "persistent_strategy_state",
    "dynamic_entry_plan", "hold_to_settlement", "trailing_exit_context",
    "gap_safe_series", "data_quality_gate", "continuous_strategy_state",
    "spot_price_series", "account_risk_context",
)

DEFAULT_MAX_GAP_MS = 8000


def finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def build_segment_starts(times_ms, max_gap_ms=DEFAULT_MAX_GAP_MS):
    """Precompute continuous-segment start index for every point in O(N)."""
    n = len(times_ms)
    if not n:
        return []
    starts = [0] * n
    seg = 0
    gap = int(max_gap_ms)
    prev = times_ms[0]
    for i in range(1, n):
        cur = times_ms[i]
        if cur - prev > gap:
            seg = i
        starts[i] = seg
        prev = cur
    return starts


class PriceSeriesView:
    """Read-only causal price history, clipped after the latest data gap."""
    def __init__(self, times_ms, values, now_ms, max_gap_ms=DEFAULT_MAX_GAP_MS, segment_starts=None):
        self._times = times_ms
        self._prices = values
        self._end = bisect.bisect_right(times_ms, now_ms)
        self.now_ms = int(now_ms)
        self.max_gap_ms = int(max_gap_ms)
        self._seg_starts = segment_starts
        self._segment_start = self._end
        if self._end:
            if segment_starts is not None:
                self._segment_start = segment_starts[self._end - 1]
            else:
                self._segment_start = self._end - 1
                while self._segment_start > 0:
                    if self._times[self._segment_start] - self._times[self._segment_start - 1] > self.max_gap_ms:
                        break
                    self._segment_start -= 1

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
        if self._seg_starts is not None:
            return self._seg_starts[right - 1] <= left
        previous = self._times[left]
        for index in range(left + 1, right):
            stamp = self._times[index]
            if stamp - previous > self.max_gap_ms:
                return False
            previous = stamp
        return True

    def at(self, seconds_ago, max_age_seconds=5):
        return self.value_at_ms(self.now_ms - float(seconds_ago) * 1000, float(max_age_seconds) * 1000)

    def points(self, window_seconds):
        start = bisect.bisect_left(self._times, self.now_ms - float(window_seconds) * 1000,
                                   self._segment_start, self._end)
        return list(zip(self._times[start:self._end], self._prices[start:self._end]))

    def values(self, window_seconds):
        start = bisect.bisect_left(self._times, self.now_ms - float(window_seconds) * 1000,
                                   self._segment_start, self._end)
        return list(self._prices[start:self._end])

    def change(self, seconds):
        old = self.at(seconds)
        return None if old is None or self.current is None else self.current - old

    def changes(self, windows=(5, 10, 15, 30, 60, 120, 180, 300)):
        if self.current is None:
            return {}
        out = {}
        for w in windows:
            val = self.change(w)
            if val is not None:
                out[int(w)] = val
        return out

    def mean(self, window_seconds):
        xs = self.values(window_seconds)
        return statistics.fmean(xs) if xs else None

    def std(self, window_seconds):
        xs = self.values(window_seconds)
        return statistics.pstdev(xs) if len(xs) >= 2 else None

    def extrema(self, window_seconds):
        xs = self.values(window_seconds)
        if not xs:
            return {"min": None, "max": None, "range": None}
        low, high = min(xs), max(xs)
        return {"min": low, "max": high, "range": high - low}

    def percentile(self, value=None, window_seconds=300):
        xs = self.values(window_seconds)
        value = self.current if value is None else value
        return None if not xs or value is None else sum(x <= value for x in xs) / len(xs)

    def zscore(self, window_seconds):
        mean, std = self.mean(window_seconds), self.std(window_seconds)
        return None if mean is None or not std or self.current is None else (self.current - mean) / std

    def realized_volatility(self, window_seconds=300, min_samples=10):
        points = self.points(window_seconds)
        squared = elapsed = 0.0
        samples = 0
        for (t0, p0), (t1, p1) in zip(points, points[1:]):
            dt = (t1 - t0) / 1000.0
            if 0 < dt <= 5:
                squared += (p1 - p0) ** 2
                elapsed += dt
                samples += 1
        return None if samples < min_samples or elapsed <= 0 else math.sqrt(squared / elapsed)

    def slope(self, window_seconds=60):
        points = self.points(window_seconds)
        if len(points) < 2:
            return None
        x0 = points[0][0]
        xs = [(t - x0) / 1000.0 for t, _ in points]
        ys = [p for _, p in points]
        xm, ym = statistics.fmean(xs), statistics.fmean(ys)
        denominator = sum((x - xm) ** 2 for x in xs)
        return None if denominator <= 0 else sum((x - xm) * (y - ym) for x, y in zip(xs, ys)) / denominator

    def direction_changes(self, window_seconds=60, deadband=0.0):
        points = self.points(window_seconds)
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
        self._cache = cache

    def at_elapsed(self, elapsed, lookback_seconds=3600):
        cache_key = None
        if self._cache is not None:
            cache_key = (round(float(elapsed), 3), float(lookback_seconds))
            cached = self._cache.get(cache_key)
            if cached is not None:
                return list(cached)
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
        if cache_key is not None:
            self._cache[cache_key] = result
        return list(result)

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


def statistical_features(price_view):
    """Shared gap-safe features used identically by history and live engines."""
    current = price_view.current
    result = {"returns": {}, "volatility_per_s": None, "volatility_samples": 0, "twap_60": None}
    if current is None:
        return result
    result["returns"] = price_view.changes((5, 10, 15, 30, 60, 120, 180, 300))
    points = price_view.points(300)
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
    recent = price_view.values(60)
    if recent:
        result["twap_60"] = statistics.fmean(recent)
    return result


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
        return {"side": answer, "hold_to_settlement": False, "reason": "strategy_signal", "metadata": {}}
    if not isinstance(answer, dict):
        raise ValueError("decide须返回up/down、指令字典或None")
    plan = dict(answer)
    if plan.get("side") not in ("up", "down"):
        raise ValueError("入场指令side只能是up或down")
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


SERIES_ORDER = ("X", "Y", "Z", "W", "LGBM", "LEGACY")
SERIES_SHORT = {
    "X": "X系列",
    "Y": "Y系列",
    "Z": "Z系列",
    "W": "W系列",
    "LGBM": "LGBM系列",
    "LEGACY": "旧系列",
}
SERIES_LABELS = {
    "X": "X系列 (Gemini 4 Neon)",
    "Y": "Y系列 (GPT-6.2 Astra)",
    "Z": "Z系列 (DeepSeek v4.1)",
    "W": "W系列 (Qwen4 Max)",
    "LGBM": "LGBM系列 (残差定价+Bellman)",
    "LEGACY": "旧系列",
}
CATEGORY_ORDER = (
    "现货领跑与期权定价套利",
    "盘口微观结构与剥头皮",
    "趋势突破与体制自适应",
    "均值回归与极值反转",
    "稳态路径与尾盘凸性锁胜",
    "多因子与在线集成旗舰",
)
CATEGORY_SHORT = {
    "现货领跑与期权定价套利": "定价/现货套利",
    "盘口微观结构与剥头皮": "微观/剥头皮",
    "趋势突破与体制自适应": "趋势/体制",
    "均值回归与极值反转": "反转/回归",
    "稳态路径与尾盘凸性锁胜": "稳态/尾盘",
    "多因子与在线集成旗舰": "多因子/集成",
}
_CATEGORY_BY_KEY = {
    "X1_三层定价现货领跑套利.py": "现货领跑与期权定价套利",
    "X1_三层定价_现货领跑EV": "现货领跑与期权定价套利",
    "X2_双幂跳跃过滤与厚尾定价.py": "现货领跑与期权定价套利",
    "X2_双幂跳跃过滤_厚尾定价": "现货领跑与期权定价套利",
    "W1_结算感知预言机时滞锁定定价.py": "现货领跑与期权定价套利",
    "W1_结算感知_预言机时滞锁定": "现货领跑与期权定价套利",
    "Y2_双源异侧穿线抢跑.py": "现货领跑与期权定价套利",
    "Y2_双源异侧_穿线抢跑": "现货领跑与期权定价套利",
    "Z1_经验概率曲面相对错价.py": "现货领跑与期权定价套利",
    "Z1_经验概率曲面_相对错价": "现货领跑与期权定价套利",
    "Z2_隐含波动率方差溢价与合成套利.py": "现货领跑与期权定价套利",
    "Z2_隐含波动率_方差溢价套利": "现货领跑与期权定价套利",
    "Q1_期权隐含偏离套利.py": "现货领跑与期权定价套利",
    "Q1_期权隐含偏离套利": "现货领跑与期权定价套利",
    "LGBM1_先验纯持有_B0基线.py": "现货领跑与期权定价套利",
    "LGBM1_先验纯持有_B0基线": "现货领跑与期权定价套利",
    "LGBM2_残差纯持有_B1基线.py": "现货领跑与期权定价套利",
    "LGBM2_残差纯持有_B1基线": "现货领跑与期权定价套利",
    "LGBM3_Bellman风险中性_M1.py": "现货领跑与期权定价套利",
    "LGBM3_Bellman风险中性_M1": "现货领跑与期权定价套利",
    "LGBM4_Bellman风险厌恶_M2.py": "现货领跑与期权定价套利",
    "LGBM4_Bellman风险厌恶_M2": "现货领跑与期权定价套利",
    "X3_订单流微观结构与微价偏离.py": "盘口微观结构与剥头皮",
    "X3_微观结构_OFI微价驱动": "盘口微观结构与剥头皮",
    "W3_盘口压力毒性过滤统一剥头皮.py": "盘口微观结构与剥头皮",
    "W3_盘口压力_毒性过滤剥头皮": "盘口微观结构与剥头皮",
    "Y4_卖一耗竭扫档前置.py": "盘口微观结构与剥头皮",
    "Y4_卖一耗竭_扫档前置": "盘口微观结构与剥头皮",
    "Y5_盘口错杀报价弹性回补.py": "盘口微观结构与剥头皮",
    "Y5_盘口错杀_报价弹性回补": "盘口微观结构与剥头皮",
    "T1_高频反复进出测试版.py": "盘口微观结构与剥头皮",
    "T1_高频反复进出测试版": "盘口微观结构与剥头皮",
    "01_顺势合并.py": "趋势突破与体制自适应",
    "合并01_趋势与突破": "趋势突破与体制自适应",
    "X4_赫斯特与方差比体制自适应.py": "趋势突破与体制自适应",
    "X4_体制自适应_Hurst方差比": "趋势突破与体制自适应",
    "Y1_跨局接力开盘惯性抢价.py": "趋势突破与体制自适应",
    "Y1_跨局接力_开盘惯性抢价": "趋势突破与体制自适应",
    "Y3_波动压缩首破扩张.py": "趋势突破与体制自适应",
    "Y3_波动压缩_首破扩张": "趋势突破与体制自适应",
    "Y6_冲击接力跳跃第二脚.py": "趋势突破与体制自适应",
    "Y6_冲击接力_跳跃第二脚": "趋势突破与体制自适应",
    "Z3_时段体制钟双模切换.py": "趋势突破与体制自适应",
    "Z3_时段体制钟_趋势回归双模": "趋势突破与体制自适应",
    "P3_V5_零爆仓重炮版.py": "均值回归与极值反转",
    "P3_V5_零爆仓重炮版": "均值回归与极值反转",
    "X5_无量纲反转精修版.py": "均值回归与极值反转",
    "X5_无量纲反转_P3V6精修": "均值回归与极值反转",
    "02_反转尾盘合并.py": "均值回归与极值反转",
    "合并02_极值反转与尾盘": "均值回归与极值反转",
    "前半程稳定最牛第一版.py": "稳态路径与尾盘凸性锁胜",
    "07_前半程稳定_v13_高效平衡": "稳态路径与尾盘凸性锁胜",
    "07_path_stability_v14_adaptive.py": "稳态路径与尾盘凸性锁胜",
    "07_前半程稳定_v14_双层日稳": "稳态路径与尾盘凸性锁胜",
    "X6_前半程稳态与现货共振精修版.py": "稳态路径与尾盘凸性锁胜",
    "X6_稳态共振_v15精修": "稳态路径与尾盘凸性锁胜",
    "X7_尾盘凸性不对称与毒流过滤.py": "稳态路径与尾盘凸性锁胜",
    "X7_尾盘凸性_防毒流锁胜": "稳态路径与尾盘凸性锁胜",
    "Y7_尾盘挑战者穿线时间差.py": "稳态路径与尾盘凸性锁胜",
    "Y7_尾盘挑战者_穿线时间差": "稳态路径与尾盘凸性锁胜",
    "Y8_静止领先倒计时重定价.py": "稳态路径与尾盘凸性锁胜",
    "Y8_静止领先_倒计时重定价": "稳态路径与尾盘凸性锁胜",
    "X8_多因子集成与高频剥头皮旗舰.py": "多因子与在线集成旗舰",
    "X8_全因子集成_双擎旗舰": "多因子与在线集成旗舰",
    "W2_在线专家加权自适应集成旗舰.py": "多因子与在线集成旗舰",
    "W2_在线专家加权_自适应集成": "多因子与在线集成旗舰",
    "Q4_Q1V2与v13高胜率双核.py": "多因子与在线集成旗舰",
    "Q4_Q1V2与v13高胜率双核": "多因子与在线集成旗舰",
}


def classify_strategy(profile):
    """Return consistent series & paradigm classification for any strategy profile."""
    import os
    src_name = os.path.basename(str(profile.get("_source_file") or ""))
    strat_name = str(profile.get("name") or "")
    probe = (src_name or strat_name).strip()
    upper = probe.upper()
    series_code = "LEGACY"
    if upper.startswith("LGBM"):
        series_code = "LGBM"
    elif len(upper) >= 2 and upper[0] in ("X", "Y", "Z", "W") and (upper[1].isdigit() or upper[1] == "_"):
        series_code = upper[0]
    category = _CATEGORY_BY_KEY.get(src_name) or _CATEGORY_BY_KEY.get(strat_name)
    if category is None:
        text = (src_name + " " + strat_name).lower()
        if any(k in text for k in ("集成", "双核", "多因子", "专家")):
            category = "多因子与在线集成旗舰"
        elif any(k in text for k in ("反转", "回归", "p3")):
            category = "均值回归与极值反转"
        elif any(k in text for k in ("剥头皮", "微观", "ofi", "耗竭", "错杀", "高频")):
            category = "盘口微观结构与剥头皮"
        elif any(k in text for k in ("稳态", "稳定", "尾盘", "凸性", "倒计时")):
            category = "稳态路径与尾盘凸性锁胜"
        elif any(k in text for k in ("定价", "期权", "波动率", "时滞", "概率", "穿线", "领跑", "lgbm", "bellman", "残差", "先验")):
            category = "现货领跑与期权定价套利"
        elif any(k in text for k in ("趋势", "突破", "体制", "接力", "扩张", "跳跃")):
            category = "趋势突破与体制自适应"
        else:
            category = "其他类型"
    return {
        "series_code": series_code,
        "series_short": SERIES_SHORT[series_code],
        "series_label": SERIES_LABELS[series_code],
        "category": category,
        "category_short": CATEGORY_SHORT.get(category, category),
    }


def filter_profiles(profiles, series_filter="全部系列", category_filter="全部类型"):
    """Filter profiles by series (code/short/label) and category (full/short)."""
    out = []
    for p in profiles:
        meta = classify_strategy(p)
        if series_filter and series_filter != "全部系列":
            if series_filter not in (meta["series_code"], meta["series_short"], meta["series_label"]):
                continue
        if category_filter and category_filter != "全部类型":
            if category_filter not in (meta["category"], meta["category_short"]):
                continue
        out.append(p)
    return out


def parse_optional_positive_float(raw, label="参数"):
    """Parse an optional positive float; blank or None keeps strategy defaults."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}须为大于0的数字或留空") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"{label}须为大于0的数字或留空")
    return val


def apply_manual_tp_sl(profile, tp_override=None, stop_loss_override=None):
    """Return a profile copy with optional software-level TP/SL overrides applied."""
    out = dict(profile)
    out.pop("_manual_tp", None)
    out.pop("_manual_stop_loss", None)
    if tp_override is not None:
        val = float(tp_override)
        out["tp"] = val
        out["_manual_tp"] = val
    if stop_loss_override is not None:
        val = float(stop_loss_override)
        out["stop_loss"] = val
        out["_manual_stop_loss"] = val
    return out


def manual_tp_sl_exit(net_profit, tp_override=None, stop_loss_override=None):
    """Evaluate software-level manual TP/SL override on net position profit (USDT)."""
    if net_profit is None:
        return None
    try:
        pnl = float(net_profit)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(pnl):
        return None
    if tp_override is not None and pnl >= float(tp_override):
        return "manual_take_profit"
    if stop_loss_override is not None and pnl <= -float(stop_loss_override):
        return "manual_stop_loss"
    return None
