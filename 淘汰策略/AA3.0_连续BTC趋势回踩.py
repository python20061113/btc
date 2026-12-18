# -*- coding: utf-8 -*-
"""连续BTC价格选边；仅用本局开盘前数据。研究候选，尚未验证盈利。"""
import math
ENABLED = True
KIND = 3
STRATEGY = {'name': 'AA3.0_连续BTC趋势回踩', 'series': 'AA', 'version': '3.0', 'category': 'BTC价格/开局', 'mode': 'momentum', 'family_principle': '连续现货价格分析；开局前选边，开局报价过滤，净收益退出；未验证盈利。', 'stake': 1.0, 'min_stake': 1.0, 'max_stake': 1.0, 'entry_start': 0, 'entry_end': 20, 'lookback': 15, 'trend_lookback': 320, 'continuous_lookback_seconds': 320, 'history_lookback_seconds': 600, 'min_clean_rounds': 0, 'min_speed': 0.0, 'min_impulse': 0.0, 'min_distance': 0.0, 'min_entry_ask': 0.35, 'max_entry_ask': 0.53, 'max_spread': 0.0200001, 'tp': None, 'stop_loss': None, 'exit_remaining': 150, 'flip_multiple': 0.0, 'flip_min_impulse': 9999.0, 'allow_reentry': False}

def finite(x):
    return isinstance(x, (int, float)) and math.isfinite(x)

def direction(c):
    s = c.get('spot')
    elapsed = c.get('elapsed')
    if s is None or not finite(elapsed) or elapsed < 0:
        return None
    # Anchor every observation to round opening, never to the current quote.
    opening = s.now_ms - elapsed * 1000
    if s.now_ms - opening > 21000 or not s.has_continuous(300 + elapsed):
        return None
    xs = [s.value_at_ms(opening - (300-i*5)*1000, max_age_ms=2000) for i in range(61)]
    if not all(finite(x) and x > 0 for x in xs):
        return None
    diffs = [b-a for a,b in zip(xs,xs[1:])]
    noise = math.sqrt(sum(x*x for x in diffs)/len(diffs))
    if noise <= 0:
        return None
    move = xs[-1]-xs[0]
    sign = 1 if move > 0 else -1
    efficiency = abs(move)/max(sum(abs(x) for x in diffs), 1e-12)
    fast = xs[-1]-xs[-7]
    slow = xs[-1]-xs[-25]
    if KIND == 1:
        if efficiency < .30 or abs(move) < 2.5*noise or sign*fast < .5*noise or sign*slow <= 0:
            return None
    elif KIND == 2:
        # Compare latest 15 seconds to the earlier 285-second range.
        high, low = max(xs[:-3]), min(xs[:-3])
        if xs[-1] > high + .4*noise and min(xs[-3:]) > high:
            sign = 1
        elif xs[-1] < low - .4*noise and max(xs[-3:]) < low:
            sign = -1
        else:
            return None
        if sign*fast < noise:
            return None
    else:
        # Established trend, a 30-second pullback, then a 10-second restart.
        trend = xs[-9]-xs[0]
        sign = 1 if trend > 0 else -1
        path = sum(abs(x) for x in diffs[:-8])
        pullback = sign*(xs[-3]-xs[-9])
        restart = sign*(xs[-1]-xs[-3])
        if abs(trend) < 3*noise or abs(trend)/max(path,1e-12) < .30:
            return None
        if not (-2.5*noise <= pullback <= -.5*noise) or restart < .5*noise:
            return None
    return ('up' if sign > 0 else 'down', noise)

def decide(c):
    if not c.get('data_quality', {}).get('ready') or c.get('position'):
        return None
    elapsed = c.get('elapsed')
    if not finite(elapsed) or not 0 <= elapsed <= 20:
        return None
    s = c.get('spot')
    if s is None or not finite(s.at(0, max_age_seconds=2)):
        return None
    signal = direction(c)
    if signal is None:
        return None
    side, noise = signal
    ask, bid = c.get(side+'_ask'), c.get(side+'_bid')
    aq, bq = c.get(side+'_ask_size'), c.get(side+'_bid_size')
    if not all(finite(x) for x in (ask,bid,aq,bq)):
        return None
    if not (.35 <= ask <= .53 and 0 < bid <= ask and ask-bid <= .02+1e-9):
        return None
    if aq*ask < 1.1 or bq*bid < 1.0 or not finite(c.get('fee_rate_bps')):
        return None
    return dict(side=side, amount=1., hold_to_settlement=False,
                reason='btc_price_before_open', metadata=dict(noise_5s=noise, model=KIND))

def should_exit(c):
    p = c.get('position') or {}
    cost, gain, age = p.get('cost'), p.get('net_profit'), p.get('age_seconds')
    if not all(finite(x) for x in (cost,gain,age)) or cost <= 0:
        return None
    roi = gain/cost
    if roi <= -.25:
        return 'btc_price_loss_guard'
    if roi >= .15:
        return 'btc_price_take_profit'
    if c.get('elapsed',0) >= 150:
        return 'btc_price_timed_exit'
    if age < 15 or not c.get('data_quality',{}).get('ready'):
        return None
    s = c.get('spot')
    noise = (p.get('metadata') or {}).get('noise_5s')
    if s is None or not finite(s.at(0,max_age_seconds=2)) or not finite(noise) or noise <= 0:
        return None
    change = s.change(15)
    sign = 1 if p.get('side') == 'up' else -1
    if finite(change) and sign*change <= -2*noise:
        return 'btc_price_direction_invalidated'
    return None
