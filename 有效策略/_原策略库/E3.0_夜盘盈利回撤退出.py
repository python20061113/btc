# -*- coding: utf-8 -*-
"""E3.0_夜盘盈利回撤退出。夜盘翻转后有可兑现盈利，出现回吐和现货走弱时卖出。 单局不重入。依赖同目录原策略。"""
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
STRATEGY=dict(_base.STRATEGY,name="E3.0_夜盘盈利回撤退出",series="E",version="3.0",
    family_principle="夜盘翻转后有可兑现盈利，出现回吐和现货走弱时卖出。",engine_revision="E3.0_夜盘盈利回撤退出",source_family="E1.0_夜盘翻转衰竭旗舰.py",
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
    if age<4: return None
    if bid>=.95 and gain>0:
        return "E_high_cash"
    if peak>=.23 and peak-gain>=.09 and gain>.025 and move<0 and retreat:
        return "E_trail"

    return None
