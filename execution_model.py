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

# Merged market-data quality helpers.
DATA_QUALITY_REVISION = '20261211-retained-data-flat-payout-3'
REFERENCE_QUARANTINES_MS = ()
ROUND_QUARANTINES_SECONDS = ()

def usable_reference(stamp_ms):
    if stamp_ms is None:return False
    return not any(start <= stamp_ms < end for start,end in REFERENCE_QUARANTINES_MS)

def round_quality_reason(start_seconds, end_seconds):
    for start,end,reason in ROUND_QUARANTINES_SECONDS:
        if start_seconds < end and end_seconds > start:return reason
    return None

# Merged exchange match accounting helpers.
WEI=10**18

def actual_match_totals(rows, order_hash, action):
    gross_shares=gross_cash=share_fees=cash_fees=fee_value=0
    seen=set();executed_ms=0;count=0
    for row in rows:
        taker=row.get('taker') or {}
        if str(taker.get('hash','')).lower()!=str(order_hash).lower():continue
        identity=(row.get('transactionHash'),row.get('settlementId'))
        if not any(identity):raise ValueError('成交回执缺少唯一标识')
        if identity in seen:continue
        seen.add(identity)
        quantity=int(row['amountFilled']);price=int(row['priceExecuted'])
        fee=taker.get('fee')
        if quantity<=0 or not 0<price<=WEI or not isinstance(fee,dict):raise ValueError('成交金额或手续费回执无效')
        charge=int(fee['amount']);kind=fee['type']
        if charge<0 or kind not in ('SHARES','COLLATERAL'):raise ValueError('未知手续费类型')
        gross_shares+=quantity;gross_cash+=quantity*price//WEI
        if kind=='SHARES':share_fees+=charge;fee_value+=charge*price//WEI
        else:cash_fees+=charge;fee_value+=charge
        stamp=datetime.fromisoformat(str(row['executedAt']).replace('Z','+00:00'))
        if stamp.tzinfo is None:raise ValueError('成交时间缺少时区')
        executed_ms=max(executed_ms,int(stamp.timestamp()*1000));count+=1
    if not count:return None
    if action=='buy':
        net=gross_shares-share_fees
        if net<=0:raise ValueError('扣费后份额无效')
        maker,taker=gross_cash+cash_fees,net
    else:
        net=gross_cash-cash_fees
        if net<0:raise ValueError('扣费后卖回金额无效')
        maker,taker=gross_shares+share_fees,net
    return dict(gross_filled_wei=gross_shares,gross_filled_shares=gross_shares/WEI,
                filled_shares=(gross_shares-share_fees)/WEI if action=='buy' else gross_shares/WEI,
                maker_amount=maker/WEI,taker_amount=taker/WEI,fees_usdt=fee_value/WEI,
                executed_ms=executed_ms,accounting_source='EXCHANGE_MATCH_RECEIPTS')
