# -*- coding: utf-8 -*-
"""Shared conservative execution rules for live paper and historical replay."""
import math
import time
from datetime import datetime

BOOK_MAX_AGE_MS = 1500
REFERENCE_EVENT_MAX_AGE_MS = 10000
REFERENCE_RECV_MAX_AGE_MS = 6000
DEFAULT_SLIPPAGE_BPS = 200
PRE_CLOSE_BUY_GUARD_MS = 10000
<<<<<<< HEAD
MAKER_FEE_BPS = 0.0
MAKER_MIN_REST_MS = 1000
=======
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
# Live paper and historical replay both make their once-per-second decision at
# this phase. Keep it here so the two independently running engines cannot
# silently drift apart.
STRATEGY_TICK_OFFSET_MS = 500
BLOCKED_MARKET_STATUSES = frozenset({
    "CLOSED", "PAUSED", "RESOLVED", "HALTED", "INACTIVE", "SUSPENDED",
    "MATCHING_NOT_ENABLED", "CANCEL_ONLY", "REMOVED", "MARKET_ORDERS_DISABLED",
})


def market_status_allows_trading(value):
    """Unknown/missing status is tolerated; an explicit blocked status is not."""
    return value is None or str(value).upper() not in BLOCKED_MARKET_STATUSES


def price_payout_factors(target, final):
    """Logical Up/Down USDT per share, including the documented 50/50 tie."""
    if target is None or final is None:
        return None
    try:
        if not math.isfinite(target) or not math.isfinite(final):return None
    except TypeError:
        return None
    if final == target:return (0.5, 0.5)
    return (1.0, 0.0) if final > target else (0.0, 1.0)


def resolved_payout_factors(market):
    """IndexSet 1/2 payouts from a complete official resolved outcome vector.

    `resolution` is a single display outcome. In a tie it may say Up while
    BOTH outcomes are WON. It cannot be treated as an exclusive winner.
    """
    if str(market.get('status','')).upper() != 'RESOLVED':return None
    outcomes={str(item.get('indexSet')):str(item.get('status','')).upper()
              for item in market.get('outcomes',[]) if isinstance(item,dict)}
    state=(outcomes.get('1'),outcomes.get('2'))
    if state == ('WON','WON'):return (0.5, 0.5)
    if state == ('WON','LOST'):return (1.0, 0.0)
    if state == ('LOST','WON'):return (0.0, 1.0)
    return None


def buy_fok(levels, budget, fee_bps, breakdown=None):
    """Walk asks and fill the whole budget or return None (conservative FOK)."""
    remaining, net_shares, fees = float(budget), 0.0, 0.0
    for price, available in levels:
        quantity = min(float(available), remaining / float(price))
        remaining -= float(price) * quantity
        fees += (float(fee_bps) / 10000.0) * min(float(price), 1.0 - float(price)) * quantity
        net_shares += quantity - (float(fee_bps) / 10000.0) * min(float(price), 1.0 - float(price)) * quantity / float(price)
        if remaining <= 1e-8:
            break
    if remaining <= 1e-8:
        if breakdown is not None:
            breakdown['fees_usdt'] = fees
        return net_shares
    return None


def sell_fok(levels, shares, fee_bps, breakdown=None):
    """Walk bids and sell every share or return None (conservative FOK)."""
    remaining, money, fees = float(shares), 0.0, 0.0
    for price, available in levels:
        quantity = min(float(available), remaining)
        remaining -= quantity
        fees += (float(fee_bps) / 10000.0) * min(float(price), 1.0 - float(price)) * quantity
        money += quantity * float(price) - (float(fee_bps) / 10000.0) * min(float(price), 1.0 - float(price)) * quantity
        if remaining <= 1e-8:
            break
    if remaining <= 1e-8:
        if breakdown is not None:
            breakdown['fees_usdt'] = fees
        return money
    return None


def buy_limit_price(best_ask, slippage_bps=DEFAULT_SLIPPAGE_BPS):
    """Upper FOK limit price matching Predict.fun MarketHelperValueInput."""
    if best_ask is None:
        return None
    bps = max(0.0, float(slippage_bps or 0.0))
    return min(1.0, float(best_ask) / max(1e-9, 1.0 - bps / 10000.0))


def sell_limit_price(best_bid, slippage_bps=DEFAULT_SLIPPAGE_BPS):
    """Lower FOK limit price matching Predict.fun MarketHelperInput."""
    if best_bid is None:
        return None
    bps = max(0.0, float(slippage_bps or 0.0))
    return max(0.0, float(best_bid) * max(0.0, 1.0 - bps / 10000.0))


def filter_buy_levels(levels, limit_price):
    """Keep ask levels at or below limit_price."""
    if limit_price is None:
        return levels
    return [(p, q) for p, q in levels if p <= limit_price + 1e-12]


def filter_sell_levels(levels, limit_price):
    """Keep bid levels at or above limit_price."""
    if limit_price is None:
        return levels
    return [(p, q) for p, q in levels if p >= limit_price - 1e-12]


def market_speed_bump_ms(market, now_ms=None):
    """Extract active taker speed-bump delay in ms from market metadata."""
    if not isinstance(market, dict):
        return 0
    speed = market.get("speedBump") or {}
    delay = speed.get("delayMs") or 0
    live_from = speed.get("liveFrom")
    if live_from and speed.get("liveDelayMs") is not None:
        try:
            ref_s = time.time() if now_ms is None else float(now_ms) / 1000.0
            live_s = datetime.fromisoformat(str(live_from).replace("Z", "+00:00")).timestamp()
            if ref_s >= live_s:
                delay = speed.get("liveDelayMs") or 0
        except (TypeError, ValueError):
            pass
    try:
        return max(0, int(delay))
    except (TypeError, ValueError):
        return 0
<<<<<<< HEAD


def round_tick_down(price, tick=0.01):
    """Floor a probability price onto the exchange tick grid."""
    if price is None or not math.isfinite(float(price)):
        return None
    t = max(1e-4, float(tick))
    val = math.floor(float(price) / t + 1e-9) * t
    return round(max(t, min(1.0 - t, val)), 4)


def maker_post_only_valid(limit_price, ask_levels):
    """Strict Post-Only check: limit buy must rest strictly below current best ask."""
    if limit_price is None or not ask_levels:
        return False
    best_ask = float(ask_levels[0][0])
    return 0.01 <= float(limit_price) < best_ask - 1e-9


def maker_buy_filled(limit_price, budget, ask_levels, fee_bps=MAKER_FEE_BPS, strict_cross=True, breakdown=None):
    """Conservative passive Maker buy fill check (0% default fee, strict cross clearance)."""
    if limit_price is None or budget is None or float(budget) <= 0 or not ask_levels:
        return None
    lp = float(limit_price)
    best_ask = float(ask_levels[0][0])
    if strict_cross:
        if best_ask > lp + 1e-9:
            return None
    else:
        if best_ask > lp + 0.01 + 1e-9:
            return None
    gross = float(budget) / lp
    fee_val = (float(fee_bps) / 10000.0) * min(lp, 1.0 - lp) * gross
    net_shares = gross - fee_val / lp
    if breakdown is not None:
        breakdown['fees_usdt'] = fee_val
    return net_shares if net_shares > 0 else None
=======
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
