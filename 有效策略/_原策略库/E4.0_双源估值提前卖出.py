# -*- coding: utf-8 -*-
"""E4.0_双源估值提前卖出。现货和参考价显示持有价值下降，当前可成交净价高于估值并留出误差后才卖出。 单局不重入。依赖同目录原策略。"""
import importlib.util
import math
from pathlib import Path

def _load(filename):
    path=Path(__file__).resolve().with_name(filename)
    spec=importlib.util.spec_from_file_location("_local_parent_"+path.stem,path)
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m
_base=_load("E1.0_夜盘翻转衰竭旗舰.py")
_ks=_load("_kelly_sizing.py")
ENABLED=True
STRATEGY=dict(_base.STRATEGY,name="E4.0_双源估值提前卖出",series="E",version="4.0",
    family_principle="现货和参考价显示持有价值下降，当前可成交净价高于估值并留出误差后才卖出。",engine_revision="E4.0_双源估值提前卖出",source_family="E1.0_夜盘翻转衰竭旗舰.py",
    exit_remaining=0,flip_multiple=0.,allow_reentry=False,tp=None,stop_loss=None)

def decide(context):
    plan=_base.decide(context)
    if not plan: return None
    return dict(plan,hold_to_settlement=False)

def confirmed(st,key,ok,now,seconds):
    if not ok:
        st.pop(key,None)
        return False
    first,last=st.get(key,(now,now))
    if now-last>1500 or now<last: first=now
    st[key]=(first,now)
    return now-first>=seconds*1000

def should_exit(context):
    c=context
    pos=c.get("position") or {}
    side=pos.get("side")
    if side not in ("up","down"):return None
    sign=1 if side=="up" else -1
    bid=c.get(side+"_bid")
    price=c.get("price")
    sp=c.get("spot")
    st=c["state"]["round"].setdefault("early_exit",{})
    rem=c.get("remaining")
    if price is None or sp is None or rem is None or rem<=3:return None
    fair=_ks.fair_spot(c)
    change=sp.change(5)
    chref=price.change(5)
    cost=pos.get("cost")
    if not all(isinstance(v,(int,float)) and math.isfinite(v) for v in
        (bid,c.get("reference"),c.get("target"),fair,change,chref,cost,pos.get("net_profit"),pos.get("peak_net_profit"),pos.get("age_seconds"))):
        st.clear()
        return None
    if cost<=0 or not 0<bid<1:return None
    ref=sign*(c["reference"]-c["target"])
    spot=sign*(fair-c["target"])
    move=sign*change
    retreat=sign*chref<0
    peak=pos["peak_net_profit"]/cost
    gain=pos["net_profit"]/cost
    age=pos["age_seconds"]
    now=price.now_ms
    if age<4 or rem<6 or bid<.07: return None
    shares=pos.get("shares")
    fast=price.realized_volatility(window_seconds=30,min_samples=12)
    slow=price.realized_volatility(window_seconds=180,min_samples=30)
    if not all(_ks.finite(v) and v>0 for v in (shares,fast,slow)):return None
    # Net sell value per share on the displayed depth. Extra margin for order latency.
    cash_now=(pos["net_profit"]+cost)/shares
    vol=max(1.0,float(fast),float(slow))
    scale=vol*math.sqrt(rem)
    # A reference-price update can trail spot. Require adverse spot as well as a
    # weak reference, or evidence of an already moving adverse spot shock.
    if spot>=0 or (ref>0 and (move>=0 or spot>=-.35*scale)):return None
    estimate=.65*spot+.35*ref
    guard=max(estimate,spot)
    if guard>=0:return None
    z=guard/scale
    value=max(_ks.t4_cdf(z*_ks.SCALE_T4),.5*math.erfc(-z/math.sqrt(2)))
    if cash_now>value+.09 and (move<0 or retreat):
        return "E_overbid"
    if ref<0 and spot<0 and z<=-1.9 and cash_now>value+.045:
        return "E_residual"

    return None
