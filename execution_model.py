# -*- coding: utf-8 -*-
"""Shared conservative execution rules for live paper and historical replay."""

BOOK_MAX_AGE_MS = 1500
REFERENCE_EVENT_MAX_AGE_MS = 5000
# Live paper and historical replay both make their once-per-second decision at
# this phase. Keep it here so the two independently running engines cannot
# silently drift apart.
#奶龙
STRATEGY_TICK_OFFSET_MS = 500
BLOCKED_MARKET_STATUSES = frozenset({
    "CLOSED", "PAUSED", "RESOLVED", "HALTED", "INACTIVE", "SUSPENDED",
})


def market_status_allows_trading(value):
    """Unknown/missing status is tolerated; an explicit blocked status is not."""
    return value is None or str(value).upper() not in BLOCKED_MARKET_STATUSES


def buy_fok(levels, budget, fee_bps):
    """Walk asks and fill the whole budget or return None (conservative FOK)."""
    remaining, net_shares = float(budget), 0.0
    for price, available in levels:
        quantity = min(float(available), remaining / float(price))
        remaining -= float(price) * quantity
        net_shares += quantity - (float(fee_bps) / 10000.0) * min(float(price), 1.0 - float(price)) * quantity / float(price)
        if remaining <= 1e-8:
            break
    return net_shares if remaining <= 1e-8 else None


def sell_fok(levels, shares, fee_bps):
    """Walk bids and sell every share or return None (conservative FOK)."""
    remaining, money = float(shares), 0.0
    for price, available in levels:
        quantity = min(float(available), remaining)
        remaining -= quantity
        money += quantity * float(price) - (float(fee_bps) / 10000.0) * min(float(price), 1.0 - float(price)) * quantity
        if remaining <= 1e-8:
            break
    return money if remaining <= 1e-8 else None
