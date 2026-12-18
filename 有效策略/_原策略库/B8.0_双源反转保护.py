# -*- coding: utf-8 -*-
"""B8.0_双源反转保护。两端价格反向且盘口走弱时减损，或趋势已转弱时锁定高价。 单局不重入。依赖同目录原策略。"""
import importlib.util
import math
from pathlib import Path

def _load(filename):
    path=Path(__file__).resolve().with_name(filename)
    spec=importlib.util.spec_from_file_location("_local_parent_"+path.stem,path)
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m
_base=_load("B5.0_全天候双体制旗舰.py")
_ks=_load("_kelly_sizing.py")
ENABLED=True
STRATEGY=dict(_base.STRATEGY,name="B8.0_双源反转保护",series="B",version="8.0",
    family_principle="两端价格反向且盘口走弱时减损，或趋势已转弱时锁定高价。",engine_revision="B8.0_双源反转保护",source_family="B5.0_全天候双体制旗舰.py",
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
    if age<5: return None
    if bid>=.93 and retreat and move<0 and gain>0:
        return "B_lock"
    if confirmed(st,"reverse",ref<0 and spot<0 and bid<=.42 and move<0,now,2):
        return "B_reverse"

    return None
