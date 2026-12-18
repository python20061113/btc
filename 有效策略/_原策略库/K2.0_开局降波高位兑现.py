# -*- coding: utf-8 -*-
"""K2.0_开局降波高位兑现。开局高价合约先兑现接近上限的报价，扩张失效时提前止损。 单局不重入。依赖同目录原策略。"""
import importlib.util
import math
from pathlib import Path

def _load(filename):
    path=Path(__file__).resolve().with_name(filename)
    spec=importlib.util.spec_from_file_location("_local_parent_"+path.stem,path)
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m
_base=_load("K1.0_开局扩张后降波.py")
_ks=_load("_kelly_sizing.py")
ENABLED=True
STRATEGY=dict(_base.STRATEGY,name="K2.0_开局降波高位兑现",series="K",version="2.0",
    family_principle="开局高价合约先兑现接近上限的报价，扩张失效时提前止损。",engine_revision="K2.0_开局降波高位兑现",source_family="K1.0_开局扩张后降波.py",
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
    if age<6: return None
    if gain>0 and bid>=.97:
        return "K_high_cash"
    if confirmed(st,"failed",bid<=.55 and ref<0 and spot<0 and move<0,now,3):
        return "K_failed"

    return None
