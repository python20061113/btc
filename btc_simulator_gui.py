"""BTC五分钟图形回放软件。Python 3.8+，仅标准库，无需API Key。
直接运行打开界面：python simulator.py
命令行：python simulator.py --headless --db "E:\\预测数据\\BTC五分钟_当前长期数据.sqlite"
离线合成测试：python simulator.py --selftest
"""
import argparse
import bisect
import copy
import csv
import html
import hashlib
import types
import json
import math
import multiprocessing
import os
import queue
import shutil
import sqlite3
import sys
import tempfile
import threading
import io
import zipfile
import zlib
import safety as BUILTIN_SAFETY
from execution_model import (BOOK_MAX_AGE_MS, REFERENCE_EVENT_MAX_AGE_MS, STRATEGY_TICK_OFFSET_MS,
 buy_fok, sell_fok, market_status_allows_trading)
from datetime import datetime, timezone, timedelta
from pathlib import Path
from strategy_runtime import (API_VERSION, CAPABILITIES, PriceSeriesView, RoundHistoryView,
 BookSeriesView, FeeView, normalize_entry_decision, normalize_exit_decision,
 statistical_features as gap_safe_statistical_features, data_quality, prepare_strategy_state,
 build_account_context, build_spot_context, build_segment_starts,
 SERIES_ORDER, SERIES_SHORT, SERIES_LABELS, CATEGORY_ORDER, CATEGORY_SHORT, classify_strategy, filter_profiles,
 parse_optional_positive_float, apply_manual_tp_sl, manual_tp_sl_exit)

ROOT=Path(sys.executable).resolve().parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent
TZ=timezone(timedelta(hours=8))
USER_DIR=Path(os.environ.get('LOCALAPPDATA',str(Path.home()/'.local'/'share')))/'BTCReplay'
USER_DIR.mkdir(parents=True,exist_ok=True)


def default_data_root():
 return Path(r'E:\预测数据') if Path('E:\\').exists() else (USER_DIR/'data')


def default_strategy_folder():
 for candidate in (ROOT/'有效策略',ROOT/'BTC'/'有效策略',Path.cwd()/'有效策略'):
  if candidate.is_dir():
   return str(candidate)
 return ''


CONFIG=USER_DIR/'settings.json'
MAX_IMPUTED_SAMPLE_SECONDS=2
STRATEGY_SIGNALS={}
STRATEGY_EXITS={}
STRATEGY_SIZERS={}
SAFETY_MODULE=None
DEFAULTS={
 'database':str(default_data_root()/'BTC五分钟_当前长期数据.sqlite'),'output':'',
 'day':'','coverage_mode':'window','initial_cash':100.0,'latency_ms':1000,'signal_max_age_seconds':2,
 'fee_bps_override':None,'beijing_hours':[],'tp_override':None,'stop_loss_override':None,'parallel_backtest':True,
 'profiles':[
  dict(name='01_开局情绪顺势',mode='open_bias',stake=2.0,entry_start=0,entry_end=20,
       lookback=30,min_speed=0.2,min_impulse=5,min_distance=0,trend_lookback=300,
       max_entry_ask=.60,min_entry_ask=.05,max_spread=.06,tp=.2,exit_remaining=90,
       stop_loss=None,flip_multiple=0,flip_min_impulse=15),
  dict(name='02_开局错误换边',mode='open_bias',stake=2.0,entry_start=0,entry_end=20,
       lookback=30,min_speed=.2,min_impulse=5,min_distance=0,trend_lookback=300,
       max_entry_ask=.60,min_entry_ask=.05,max_spread=.06,tp=.2,exit_remaining=90,
       stop_loss=None,flip_multiple=1.0,flip_min_impulse=15),
  dict(name='03_前段冲高急跌反向',mode='reversal',stake=2.0,entry_start=20,entry_end=120,
       lookback=10,min_speed=1.0,min_impulse=15,min_distance=50,trend_lookback=300,
       max_entry_ask=.60,min_entry_ask=.05,max_spread=.06,tp=.2,exit_remaining=90,
       stop_loss=None,flip_multiple=0,flip_min_impulse=15),
  dict(name='04_前段反向加趋势过滤',mode='reversal_trend',stake=2.0,entry_start=20,entry_end=120,
       lookback=15,min_speed=1.0,min_impulse=20,min_distance=60,trend_lookback=300,
       max_entry_ask=.60,min_entry_ask=.05,max_spread=.06,tp=.2,exit_remaining=120,
       stop_loss=None,flip_multiple=0,flip_min_impulse=15),
  dict(name='05_前段顺势赚价差',mode='momentum',stake=2.0,entry_start=20,entry_end=120,
       lookback=10,min_speed=1.0,min_impulse=15,min_distance=50,trend_lookback=300,
       max_entry_ask=.85,min_entry_ask=.05,max_spread=.06,tp=.2,exit_remaining=60,
       stop_loss=None,flip_multiple=0,flip_min_impulse=15),
  dict(name='06_后段领先阈值等结算',mode='late_hold',stake=2.0,entry_start=240,entry_end=270,
       lookback=10,min_speed=0,min_impulse=0,min_distance=200,trend_lookback=300,
       max_entry_ask=.98,min_entry_ask=.05,max_spread=.04,tp=None,exit_remaining=0,
       stop_loss=None,flip_multiple=0,flip_min_impulse=15)
 ]}
HELP='''入场标准用三项同时筛选：距离=参考价-该时刻已知目标价；冲量=当前参考价-回看N秒参考价；速度=冲量/N（美元/秒）。反向：目标线上方且近期正冲量买跌，下方且负冲量买涨；趋势过滤版还要求过去trend_lookback秒趋势同向。顺势版买冲量方向。开局版参考开局前历史趋势，在报价接近均等时入场。所有模式默认每局只入场一次，换边版仅允许一次先买对家再卖原仓。止盈看整个仓位按买价bid全部卖出的手续费后净利润，默认0.2 USDT；不是每份上涨0.2。没有固定止损时填null，仍按剩余时间强制退出。后段版持有到结算，平局不擅自推断。
所有初始阈值只是待检验参数，不是盈利结论。历史参考价缺失时不拿现货补。历史盘口回放不保证实盘成交。
数据断点会切开连续指标；恢复后按各策略声明的回看时长重新预热，不完整五分钟局不进入主要收益。'''


def local(t):return datetime.fromtimestamp(t,TZ).strftime('%Y-%m-%d %H:%M:%S')
def unpack(v):return json.loads(zlib.decompress(v))
def sign(v):return 1 if v>0 else -1 if v<0 else 0

def finite(v):
 try:return math.isfinite(float(v))
 except (ValueError,TypeError):return False
def _fmt_err(e):
 msg=str(e).strip()
 return (type(e).__name__+': '+msg) if msg else type(e).__name__
def _avail_ram_mb():
 if os.name!='nt':return None
 try:
  import ctypes
  class _MemStat(ctypes.Structure):
   _fields_=[('dwLength',ctypes.c_ulong),('dwMemoryLoad',ctypes.c_ulong),('ullTotalPhys',ctypes.c_ulonglong),
    ('ullAvailPhys',ctypes.c_ulonglong),('ullTotalPageFile',ctypes.c_ulonglong),('ullAvailPageFile',ctypes.c_ulonglong),
    ('ullTotalVirtual',ctypes.c_ulonglong),('ullAvailVirtual',ctypes.c_ulonglong),('ullAvailExtendedVirtual',ctypes.c_ulonglong)]
  st=_MemStat();st.dwLength=ctypes.sizeof(st)
  if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
   return float(st.ullAvailPhys)/(1024.0*1024.0)
 except Exception:
  pass
 return None


def validate(c):
 if not finite(c['initial_cash']) or c['initial_cash']<=0:raise ValueError('初始资金必须大于0')
 if not finite(c['latency_ms']) or not 0<=c['latency_ms']<=10000:raise ValueError('延迟须在0到10000毫秒之间')
 if c['fee_bps_override'] is not None and not 0<=c['fee_bps_override']<=1000:raise ValueError('手续费bps须为null或0到1000')
 if c['beijing_hours'] and any(not isinstance(h,int) or not 0<=h<=23 for h in c['beijing_hours']):raise ValueError('时段须为0到23的整数数组')
 if c.get('coverage_mode','strict') not in ('strict','window'):raise ValueError('完整性模式错误')
 if c.get('tp_override') is not None and (not finite(c['tp_override']) or float(c['tp_override'])<=0):raise ValueError('自定义止盈须为大于0的数字或null')
 if c.get('stop_loss_override') is not None and (not finite(c['stop_loss_override']) or float(c['stop_loss_override'])<=0):raise ValueError('自定义止损须为大于0的数字或null')
 if not c['profiles']:raise ValueError('至少保留一个策略版本')
 names=set()
 for p in c['profiles']:
  if p['name'] in names:raise ValueError('策略名称不能重复')
  names.add(p['name'])
  if p['mode'] not in ('open_bias','reversal','reversal_trend','momentum','late_hold'):raise ValueError('未知mode')
  for k in ('stake','lookback','min_speed','min_impulse','min_distance','trend_lookback','max_spread','flip_multiple','flip_min_impulse'):
   if not finite(p[k]) or p[k]<0:raise ValueError(p['name']+' 参数错误 '+k)
  if p['stake']<=0 or p['lookback']<=0 or p['trend_lookback']<=0:raise ValueError('金额和回看秒数须大于0')
  if not 0<=p['entry_start']<=p['entry_end']<300:raise ValueError('入场秒数须在0到299')
  if not 0<=p['exit_remaining']<=300:raise ValueError('剩余退出秒数须为0到300')
  if p['mode']!='late_hold' and p['entry_end']>=300-p['exit_remaining']:raise ValueError('最晚入场须早于强制退出时间')
  if not 0<=p['min_entry_ask']<=p['max_entry_ask']<=1:raise ValueError('买入报价范围须在0到1')
  if p['tp'] is not None and (not finite(p['tp']) or p['tp']<=0):raise ValueError('止盈须大于0或null')
  if p['stop_loss'] is not None and (not finite(p['stop_loss']) or p['stop_loss']<=0):raise ValueError('止损填正数或null')
  for key in ('continuous_lookback_seconds','history_lookback_seconds'):
   if key in p and (not finite(p[key]) or p[key]<0):raise ValueError(p['name']+' 参数错误 '+key)
  if 'min_clean_rounds' in p and (not isinstance(p['min_clean_rounds'],int) or p['min_clean_rounds']<0):raise ValueError(p['name']+' min_clean_rounds须为非负整数')


_S_TS,_S_MS,_S_RID,_S_TGT,_S_REF,_S_REV,_S_RRCV,_S_BC,_S_IMP=0,1,2,3,4,5,6,7,8


class History:
 def __init__(self,db,c):
  self.db,self.c=db,c
  where=[];params=[]
  r_start_ms=c.get('_range_start_ms');r_end_ms=c.get('_range_end_ms')
  if r_start_ms is not None or r_end_ms is not None:
   max_lb=max([7200.0]+[float(prof.get('stability_lookback_seconds',0) or 0)+600.0 for prof in c.get('profiles',())])
   if r_start_ms is not None:
    where.append('ts>=?');params.append(float(r_start_ms)/1000.0-max_lb-60.0)
   if r_end_ms is not None:
    where.append('ts<=?');params.append(float(r_end_ms)/1000.0+600.0)
  sample_cols={r[1] for r in db.execute('PRAGMA table_info(samples)')}
  sel_cols=['ts','sample_ms','round_id','target_price','reference_price','reference_event_ms','reference_recv_ms','book_connected']
  for sc in ('spot_price','spot_event_ms','spot_recv_ms'):
   sel_cols.append(sc if sc in sample_cols else 'NULL')
  sql='SELECT '+','.join(sel_cols)+' FROM samples'+(' WHERE '+' AND '.join(where) if where else '')+' ORDER BY sample_ms,ts'
  combined=[];intern=sys.intern
  for row in db.execute(sql,params):
   ts=row[0];sm=row[1];ms=sm if sm is not None else ts*1000
   rid=intern(str(row[2])) if row[2] is not None else None
   combined.append(((ts,ms,rid,row[3],row[4],row[5],row[6],row[7],False),(row[8],row[9],row[10])))
  combined.sort(key=lambda item:item[0][_S_MS])
  # Fill only tiny recorder holes in memory. This is causal last-observation
  # carry-forward, never a database write and never future-price interpolation.
  actual_by_round={}
  for tup,_ in combined:actual_by_round.setdefault(tup[_S_RID],[]).append(tup)
  original_times=[tup[_S_MS] for tup,_ in combined];synthetic=[]
  for meta in db.execute('SELECT id,start,end,market_id,target FROM rounds ORDER BY start'):
   rid,start,end,market_id,target=meta
   rows=actual_by_round.get(rid,[])
   if not rows or abs(float(end)-float(start)-300)>.01:continue
   actual={int(row[_S_TS]) for row in rows if start<=row[_S_TS]<end}
   missing=sorted(set(range(int(start),int(end)))-actual)
   if not 0<len(missing)<=MAX_IMPUTED_SAMPLE_SECONDS:continue
   rid_i=intern(str(rid))
   for second in missing:
    sample_ms=second*1000+999
    index=bisect.bisect_right(original_times,sample_ms)-1
    if index<0 or sample_ms-combined[index][0][_S_MS]>3000:continue
    base_t,base_sp=combined[index]
    synthetic.append(((float(second),sample_ms,rid_i,target,base_t[_S_REF],base_t[_S_REV],base_t[_S_RRCV],base_t[_S_BC],True),base_sp))
  if synthetic:
   combined.extend(synthetic);combined.sort(key=lambda item:item[0][_S_MS])
  self.timeline=[item[0] for item in combined]
  self.times=[t[_S_MS] for t in self.timeline]
  # Build the causal reference series once. Previously Strategy API v2 rebuilt and
  # copied the complete history at every decision, which was exact but quadratic.
  self.ref_times=[];self.ref_values=[]
  self.spot_times=[];self.spot_values=[]
  for t,sp in combined:
   ms=t[_S_MS]
   value=t[_S_REF];stamp=t[_S_REV] or ms;received=t[_S_RRCV]
   if finite(value) and stamp<=ms and (received is None or received<=ms):
    stamp=int(stamp);value=float(value)
    if self.ref_times and stamp==self.ref_times[-1]:self.ref_values[-1]=value
    elif not self.ref_times or stamp>self.ref_times[-1]:self.ref_times.append(stamp);self.ref_values.append(value)
   sval,sp_ev,sp_rc=sp
   sstamp=sp_ev or ms;srecv=sp_rc
   if finite(sval) and sstamp<=ms and (srecv is None or srecv<=ms):
    sstamp=int(sstamp);sval=float(sval)
    if self.spot_times and sstamp==self.spot_times[-1]:self.spot_values[-1]=sval
    elif not self.spot_times or sstamp>self.spot_times[-1]:self.spot_times.append(sstamp);self.spot_values.append(sval)
  del combined,actual_by_round,original_times,synthetic
  self._ref_seg_starts=build_segment_starts(self.ref_times)
  self._spot_seg_starts=build_segment_starts(self.spot_times)
  self._stat_cache={};self._round_history_cache={}
  self._pv_cache={};self._sv_cache={};self._rv_cache={};self._bv_cache={}
  self._spot_ctx_cache={};self._book_res_cache={};self._mkt_feat_cache={};self._book_levels_cache={};self._round_at_elapsed_cache={};self._blob_data_cache={}
  self._ofi_prefix=None
  self.by_round={}
  for r in self.timeline:self.by_round.setdefault(r[_S_RID],[]).append(r)
  self.conn=[tuple(r) for r in db.execute("SELECT recv_ms,connected FROM stream_events WHERE stream='prediction' ORDER BY recv_ms,id")]
  self.conn_times=[r[0] for r in self.conn]
  self.metadata={}
  self.fees={}

 def ref(self,ms):
  i=bisect.bisect_right(self.times,ms)-1
  if i<0:return None
  r=self.timeline[i];age=self.c['signal_max_age_seconds']*1000
  if ms-r[_S_MS]>age or r[_S_REF] is None:return None
  event=r[_S_REV];received=r[_S_RRCV]
  if event is None or received is None or received>ms or ms-received>age or not 0<=ms-event<=REFERENCE_EVENT_MAX_AGE_MS:return None
  return r[_S_REF]

 def statistical_features(self,ms,current=None):
  """Gap-safe causal features shared with the live simulator."""
  cached=self._stat_cache.get(ms)
  if cached is not None:return dict(cached,returns=dict(cached['returns']))
  result=gap_safe_statistical_features(self.price_view(ms))
  self._stat_cache[ms]=result
  return dict(result,returns=dict(result['returns']))

 def recent_round_stability(self,current_start,elapsed,lookback_seconds):
  """Prior completed five-minute rounds at the same elapsed second; causal only."""
  key=(current_start,elapsed,lookback_seconds);cached=self._round_history_cache.get(key)
  if cached is not None:return [dict(row) for row in cached]
  result=[];start=int(current_start)//300*300-300;oldest=current_start-lookback_seconds
  while start>=oldest:
   target=self.ref(start*1000);probe=self.ref((start+elapsed)*1000);final=self.ref((start+300)*1000)
   if target is not None and probe is not None and final is not None and probe!=target and final!=target:
    lead=1 if probe>target else -1;winner=1 if final>target else -1
    result.append(dict(distance=probe-target,lead=lead,stable=lead==winner))
   start-=300
  self._round_history_cache[key]=result
  return [dict(row) for row in result]

 def fee(self,mid,ms):
  if self.c['fee_bps_override'] is not None:return self.c['fee_bps_override']
  xs=self.fees.get(mid)
  if xs is None:
   row=self.db.execute('SELECT recv_ms,fee_bps FROM fee_history WHERE market_id=? AND recv_ms<=? ORDER BY recv_ms DESC,id DESC LIMIT 1',(mid,ms)).fetchone()
   return row[1] if row else None
  i=bisect.bisect_right(xs,(ms,float('inf')))-1
  return xs[i][1] if i>=0 else None

 def load_round(self,r):
  self._stat_cache.clear();self._round_history_cache.clear()
  self._pv_cache.clear();self._sv_cache.clear();self._rv_cache.clear();self._bv_cache.clear()
  self._spot_ctx_cache.clear();self._book_res_cache.clear();self._mkt_feat_cache.clear();self._book_levels_cache.clear();self._round_at_elapsed_cache.clear();self._blob_data_cache.clear()
  self._ofi_prefix=None
  self.fees.clear()
  mid=int(r['market_id']);start,end=r['start']*1000,r['end']*1000
  self.books=[];self._book_cache={};self._book_feature_cache={}
  ob_topic='predictOrderbook/'+str(mid);ts_topic='predictTradingStatus/'+str(mid);ms_topic='predictMarketStatus/'+str(mid)
  before=self.db.execute('SELECT recv_ms,payload FROM frames WHERE topic=? AND market_id=? AND recv_ms<? ORDER BY recv_ms DESC,id DESC LIMIT 1',(ob_topic,mid,start)).fetchone()
  if before:self.books.append((before[0],before[1]))
  ts_rows=list(self.db.execute('SELECT recv_ms,payload FROM frames WHERE topic=? AND market_id=? AND recv_ms<? ORDER BY recv_ms DESC,id DESC LIMIT 1',(ts_topic,mid,start)))
  ms_rows=list(self.db.execute('SELECT recv_ms,payload FROM frames WHERE topic=? AND market_id=? AND recv_ms<? ORDER BY recv_ms DESC,id DESC LIMIT 1',(ms_topic,mid,start)))
  for t,topic,blob in self.db.execute('SELECT recv_ms,topic,payload FROM frames WHERE market_id=? AND recv_ms>=? AND recv_ms<? ORDER BY recv_ms,id',(mid,start,end)):
   if topic==ob_topic:self.books.append((t,blob))
   elif topic==ts_topic:ts_rows.append((t,blob))
   elif topic==ms_topic:ms_rows.append((t,blob))
  self.booktimes=[x[0] for x in self.books]
  f_before=self.db.execute('SELECT recv_ms,fee_bps FROM fee_history WHERE market_id=? AND recv_ms<? ORDER BY recv_ms DESC,id DESC LIMIT 1',(mid,start)).fetchone()
  f_rows=([f_before] if f_before else [])+list(self.db.execute('SELECT recv_ms,fee_bps FROM fee_history WHERE market_id=? AND recv_ms>=? AND recv_ms<? ORDER BY recv_ms,id',(mid,start,end)))
  self.fees[mid]=[(row[0],row[1]) for row in f_rows]
  self.statuses=[]
  for rows in (ts_rows,ms_rows):
   events=[]
   for t,blob in rows:
    d=unpack(blob).get('data');v=d.get('tradingStatus',d.get('status')) if isinstance(d,dict) else d
    if v:events.append((t,str(v).upper()))
   events.sort();self.statuses.append(events)
  raw=json.loads(r['raw']);m=next((m for m in raw.get('markets',[]) if int(m['id'])==mid),{})
  self.precision=int(m.get('decimalPrecision',4));self.yes_up=r['yes_name'].lower() in ('up','涨','上涨')
  if r['yes_name'].lower() not in ('up','down','涨','跌','上涨','下跌'):raise ValueError('无法映射涨跌结果')
  self.current=r

 def price_view(self,ms):
  pv=self._pv_cache.get(ms)
  if pv is None:
   pv=PriceSeriesView(self.ref_times,self.ref_values,ms,segment_starts=self._ref_seg_starts)
   self._pv_cache[ms]=pv
  return pv

 def spot_view(self,ms):
  sv=self._sv_cache.get(ms)
  if sv is None:
   sv=PriceSeriesView(self.spot_times,self.spot_values,ms,segment_starts=self._spot_seg_starts)
   self._sv_cache[ms]=sv
  return sv

 def round_view(self,ms):
  rv=self._rv_cache.get(ms)
  if rv is None:
   rv=RoundHistoryView(self.price_view(ms),self.current['start'],cache=self._round_at_elapsed_cache)
   self._rv_cache[ms]=rv
  return rv

 def _ensure_ofi_prefix(self):
  if self._ofi_prefix is not None:return self._ofi_prefix
  pos=[];up_v=[];up_d=[];dn_v=[];dn_d=[]
  uv=ud=dv=dd=0.0
  prev=None
  for idx,(_,blob) in enumerate(self.books):
   feat=self.book_payload_features(blob)
   if feat is None:continue
   pos.append(idx)
   if prev is not None:
    b0=prev['up_bid'];b1=feat['up_bid'];a0=prev['up_ask'];a1=feat['up_ask']
    if b0 is not None and b1 is not None and a0 is not None and a1 is not None:
     qb0=prev['up_bid_size'] or 0.0;qb1=feat['up_bid_size'] or 0.0
     qa0=prev['up_ask_size'] or 0.0;qa1=feat['up_ask_size'] or 0.0
     uv+=(qb1 if b1>=b0 else 0.0)-(qb0 if b1<=b0 else 0.0)
     uv-=(qa1 if a1<=a0 else 0.0)-(qa0 if a1>=a0 else 0.0)
     ud+=(qb0+qb1+qa0+qa1)*0.25
    b0=prev['down_bid'];b1=feat['down_bid'];a0=prev['down_ask'];a1=feat['down_ask']
    if b0 is not None and b1 is not None and a0 is not None and a1 is not None:
     qb0=prev['down_bid_size'] or 0.0;qb1=feat['down_bid_size'] or 0.0
     qa0=prev['down_ask_size'] or 0.0;qa1=feat['down_ask_size'] or 0.0
     dv+=(qb1 if b1>=b0 else 0.0)-(qb0 if b1<=b0 else 0.0)
     dv-=(qa1 if a1<=a0 else 0.0)-(qa0 if a1>=a0 else 0.0)
     dd+=(qb0+qb1+qa0+qa1)*0.25
   up_v.append(uv);up_d.append(ud);dn_v.append(dv);dn_d.append(dd)
   prev=feat
  self._ofi_prefix=(pos,up_v,up_d,dn_v,dn_d)
  return self._ofi_prefix

 def _ofi_lookup(self,side,start,end,normalized):
  pos,up_v,up_d,dn_v,dn_d=self._ensure_ofi_prefix()
  lo=bisect.bisect_left(pos,start);hi=bisect.bisect_left(pos,end)
  if hi-lo<2:return 0.0
  if side=='up':
   val=up_v[hi-1]-up_v[lo];dep=up_d[hi-1]-up_d[lo]
  elif side=='down':
   val=dn_v[hi-1]-dn_v[lo];dep=dn_d[hi-1]-dn_d[lo]
  else:
   return 0.0
  return val/dep if normalized and dep>0 else val

 def book_view(self,ms):
  bv=self._bv_cache.get(ms)
  if bv is None:
   bv=BookSeriesView(self.books,ms,self.book_payload_features,self.booktimes,self.price_view(ms).segment_id,ofi_provider=self._ofi_lookup)
   self._bv_cache[ms]=bv
  return bv

 def spot_context(self,ms,price):
  key=(ms,price)
  ctx=self._spot_ctx_cache.get(key)
  if ctx is None:
   ctx=build_spot_context(self.spot_view(ms),price)
   self._spot_ctx_cache[key]=ctx
  return ctx

 def _decode_blob(self,blob):
  key=id(blob)
  if key not in self._blob_data_cache:
   data=unpack(blob).get('data')
   self._blob_data_cache[key]=data if isinstance(data,dict) else None
  return self._blob_data_cache[key]

 def book_data(self,index):
  if index not in self._book_cache:
   self._book_cache[index]=self._decode_blob(self.books[index][1])
  return self._book_cache[index]

 def book_payload_features(self,blob):
  key=id(blob)
  if key not in self._book_feature_cache:
   data=self._decode_blob(blob)
   self._book_feature_cache[key]=self.market_features_for(data) if data is not None else None
  return self._book_feature_cache[key]

 def market_features_for(self,b):
  if b is None:return {}
  key=id(b)
  res=self._mkt_feat_cache.get(key)
  if res is None:
   res=market_features(self,b)
   self._mkt_feat_cache[key]=res
  return res

 def book(self,ms):
  cached=self._book_res_cache.get(ms)
  if cached is not None:return cached
  r=self.current
  if not r['start']*1000<=ms<r['end']*1000:
   res=(None,'outside_round')
  else:
   # There must be a contemporaneous sampler row: no trading beyond recording end.
   i=bisect.bisect_right(self.times,ms)-1
   if i<0:
    res=(None,'missing_sample')
   else:
    sample=self.timeline[i]
    if ms-sample[_S_MS]>1500 or sample[_S_RID]!=r['id'] or not sample[_S_BC]:
     res=(None,'sample_or_connection_gap')
    else:
     i=bisect.bisect_right(self.booktimes,ms)-1
     while i>=0 and self.book_data(i) is None:i-=1
     if i<0:
      res=(None,'missing_book')
     else:
      bt=self.books[i][0];b=self.book_data(i)
      # Match the live paper engine: a connected websocket is not enough when the
      # most recent order book itself has stopped updating.
      if ms-bt>BOOK_MAX_AGE_MS:
       res=(None,'stale_book')
      else:
       j=bisect.bisect_right(self.conn_times,ms)-1
       if j<0 or not self.conn[j][1] or self.conn[j][0]>=bt:
        res=(None,'disconnected_or_stale_session')
       else:
        blocked=False
        for events in self.statuses:
         k=bisect.bisect_right(events,(ms,chr(0x10ffff)))-1
         if k>=0 and not market_status_allows_trading(events[k][1]):
          blocked=True;break
        res=(None,'market_not_open') if blocked else (b,'ok')
  self._book_res_cache[ms]=res
  return res

 def levels(self,b,side,buy):
  key=(id(b),side,buy)
  cached=self._book_levels_cache.get(key)
  if cached is not None:return cached
  yes=(side=='up')==self.yes_up;bkey='asks' if yes==buy else 'bids';out=[]
  for x in b.get(bkey,[]):
   if len(x)<2 or not finite(x[0]) or not finite(x[1]):continue
   p,q=float(x[0]),float(x[1]);p=p if yes else round(1-p,self.precision)
   if 0<p<=1 and q>0:out.append((p,q))
  res=tuple(sorted(out,reverse=not buy,key=lambda x:x[0]))
  self._book_levels_cache[key]=res
  return res


def buy(levels,budget,fee):
 return buy_fok(levels,budget,fee)


def sell(levels,shares,fee):
 return sell_fok(levels,shares,fee)




def load_safety(folder,settings):
 global SAFETY_MODULE
 module=BUILTIN_SAFETY
 values=module.SETTINGS
 for key in ('initial_cash','latency_ms','signal_max_age_seconds','fee_bps_override'):
  if key not in values:raise ValueError('safety.py SETTINGS缺少 '+key)
 if not finite(values['initial_cash']) or values['initial_cash']<=0:raise ValueError('安全文件初始资金必须大于0')
 if not finite(values['latency_ms']) or not 0<=values['latency_ms']<=10000:raise ValueError('安全文件延迟须为0到10000毫秒')
 if not finite(values['signal_max_age_seconds']) or values['signal_max_age_seconds']<=0:raise ValueError('安全文件信号有效秒数须大于0')
 fee=values['fee_bps_override']
 if fee is not None and (not finite(fee) or not 0<=fee<=1000):raise ValueError('安全文件费率bps须为null/None或0到1000')
 for key,value in module.LIMITS.items():
  if key=='allow_flip':
   if not isinstance(value,bool):raise ValueError('allow_flip必须为True/False')
  elif value is not None and (not finite(value) or value<=0):raise ValueError('风险限额须为正数或None：'+key)
 if not callable(getattr(module,'check_order',None)) or not callable(getattr(module,'force_exit',None)):raise ValueError('安全文件须定义check_order与force_exit')
 settings.update({k:values[k] for k in ('initial_cash','latency_ms','signal_max_age_seconds','fee_bps_override')})
 fingerprint=json.dumps({'settings':values,'limits':module.LIMITS},ensure_ascii=False,sort_keys=True,separators=(',',':'))
 settings['_safety_file']='EXE内置 safety.py';settings['_safety_sha256']=hashlib.sha256(fingerprint.encode()).hexdigest()
 settings['_safety_limits']=copy.deepcopy(module.LIMITS)
 SAFETY_MODULE=module


def safety_order(c,risk_state,amount,cash,spent,action):
 if SAFETY_MODULE is None or not c.get('_safety_sha256'):return None
 answer=SAFETY_MODULE.check_order(dict(amount=amount,available_cash=cash,round_gross_spent=spent,action=action,
      daily_realized_pnl=(risk_state or {}).get('daily_realized_pnl',0),total_realized_pnl=(risk_state or {}).get('total_realized_pnl',0)))
 if answer is not None and not isinstance(answer,str):raise ValueError('safety.check_order须返回原因字符串或None')
 return answer


def safety_exit(c,pnl):
 if SAFETY_MODULE is None or not c.get('_safety_sha256'):return None
 answer=SAFETY_MODULE.force_exit(dict(net_profit=pnl))
 if answer is not None and not isinstance(answer,str):raise ValueError('safety.force_exit须返回原因字符串或None')
 return answer


def load_strategy_folder(folder,settings):
 folder=Path(folder).expanduser().resolve()
 if not folder.is_dir():raise ValueError('策略文件夹不存在：'+str(folder))
 profiles=[];entries={};exits={};sizers={};seen=set()
 for path in sorted(folder.glob('*.py')):
  if path.name.startswith('_') or path.name.lower()=='safety.py':continue
  try:
   source=path.read_text(encoding='utf-8-sig');module=types.ModuleType('btc_strategy_'+path.stem);module.__file__=str(path)
   exec(compile(source,str(path),'exec'),module.__dict__)
   if not getattr(module,'ENABLED',True):continue
   profile=copy.deepcopy(module.STRATEGY)
   if profile['name'] in seen:raise ValueError('策略名称重复：'+profile['name'])
   if not callable(getattr(module,'decide',None)):raise ValueError('缺少decide(context)函数')
   test=copy.deepcopy(settings);test['profiles']=[profile];validate(test)
   profile['_source_file']=str(path);profile['_source_sha256']=hashlib.sha256(source.encode()).hexdigest()
   seen.add(profile['name']);profiles.append(profile);entries[profile['name']]=module.decide
   if callable(getattr(module,'should_exit',None)):exits[profile['name']]=module.should_exit
   if callable(getattr(module,'position_size',None)):sizers[profile['name']]=module.position_size
  except Exception as error:raise ValueError(path.name+'：'+str(error)) from error
 if not profiles:raise ValueError('文件夹里没有启用的策略.py文件')
 STRATEGY_SIGNALS.clear();STRATEGY_SIGNALS.update(entries);STRATEGY_EXITS.clear();STRATEGY_EXITS.update(exits);STRATEGY_SIZERS.clear();STRATEGY_SIZERS.update(sizers)
 return profiles


def market_features(h,book):
 if not isinstance(book,dict):
  return {'order_count':None,'up_bid':None,'up_bid_size':None,'up_ask':None,'up_ask_size':None,'down_bid':None,'down_bid_size':None,'down_ask':None,'down_ask_size':None}
 result={'order_count':book.get('orderCount')}
 _isfinite=math.isfinite
 def best(key,want_max):
  chosen_p=chosen_s=None
  for x in book.get(key,()):
   if len(x)<2:continue
   raw_p,raw_s=x[0],x[1]
   if type(raw_p) not in (int,float):
    try:raw_p=float(raw_p)
    except (TypeError,ValueError):continue
   if type(raw_s) not in (int,float):
    try:raw_s=float(raw_s)
    except (TypeError,ValueError):continue
   if not (_isfinite(raw_p) and _isfinite(raw_s)) or not 0<raw_p<=1 or raw_s<=0:continue
   if chosen_p is None or (raw_p>chosen_p if want_max else raw_p<chosen_p):chosen_p,chosen_s=float(raw_p),float(raw_s)
  return None if chosen_p is None else (chosen_p,chosen_s)
 raw_bid=best('bids',True);raw_ask=best('asks',False)
 yes={'bid':raw_bid[0] if raw_bid else None,'bid_size':raw_bid[1] if raw_bid else None,
      'ask':raw_ask[0] if raw_ask else None,'ask_size':raw_ask[1] if raw_ask else None}
 prec=h.precision
 comp=lambda value:None if value is None else round(1-value,prec)
 no={'bid':comp(raw_ask[0]) if raw_ask else None,'bid_size':raw_ask[1] if raw_ask else None,
     'ask':comp(raw_bid[0]) if raw_bid else None,'ask_size':raw_bid[1] if raw_bid else None}
 up,down=(yes,no) if h.yes_up else (no,yes)
 for side,values in (('up',up),('down',down)):
  for key,value in values.items():result[side+'_'+key]=value
 return result


def strategy_context(h,ms,p,info,market=None,state=None,position=None,account=None):
 anchor=h.current['start']*1000;price=info['reference'];price_view=h.price_view(ms)
 at_open=price_view.value_at_ms(anchor);before_open=price_view.value_at_ms(anchor-p['trend_lookback']*1000)
 trend_start=price_view.value_at_ms(ms-p['trend_lookback']*1000);fee_rate=h.fee(int(h.current['market_id']),ms)
 round_view=h.round_view(ms)
 strategy_state=state if state is not None else {'session':{},'round':{},'continuous':{}}
 prepare_strategy_state(strategy_state,price_view.segment_id)
 book_view=h.book_view(ms)
 context=dict(info,api_version=API_VERSION,capabilities=CAPABILITIES,params=p,
  elapsed=(ms-anchor)/1000,remaining=(h.current['end']*1000-ms)/1000,
  prior_trend=at_open-before_open if at_open is not None and before_open is not None else None,
  trend=price-trend_start if price is not None and trend_start is not None else None,fee_rate_bps=fee_rate,
  price=price_view,book=book_view,
  rounds=round_view,fees=FeeView(fee_rate),data_quality=data_quality(price_view,round_view,p,(ms-anchor)/1000),
  state=strategy_state,round={'id':h.current['id'],'start':h.current['start'],'end':h.current['end'],'target':info['target']},
  position=position,account=account or build_account_context(0.0,0.0,0.0,h.c.get('_safety_limits')))
 context.update(h.spot_context(ms,price))
 context.update(h.statistical_features(ms,price));context.update(market or {})
 if p.get('requires_round_history'):
  context['recent_rounds']=round_view.at_elapsed(context['elapsed'],p.get('stability_lookback_seconds',3600))
 return context


def signal(h,s,p,market=None,state=None,account=None):
 ms=s['_ms'];price=h.ref(ms);target=s.get('target_price')
 if target is None:target=h.current.get('target')
 if price is None or target is None:return None,None
 old=h.ref(ms-p['lookback']*1000)
 if old is None:return None,None
 delta=price-old;speed=delta/p['lookback'];distance=price-target
 info=dict(reference=price,target=target,distance=distance,impulse=delta,speed=speed)
 plugin=STRATEGY_SIGNALS.get(p['name'])
 if plugin:
  context=strategy_context(h,ms,p,info,market,state,account=account)
  if not context['data_quality']['ready']:
   info['data_quality']=context['data_quality'];return None,info
  answer=normalize_entry_decision(plugin(context))
  info.update(trend=context['trend'],prior_trend=context['prior_trend'])
  return answer,info
 if p['mode']=='late_hold':return (normalize_entry_decision('up' if distance>0 else 'down'),info) if abs(distance)>=p['min_distance'] and distance else (None,info)
 if p['mode']=='open_bias':
  # Historical interval ending exactly at this round's start, no future daily trend.
  anchor=h.current['start']*1000;a=h.ref(anchor);b=h.ref(anchor-p['trend_lookback']*1000)
  if a is None or b is None:return None,info
  trend=a-b
  if abs(trend)<p['min_impulse'] or abs(trend)/p['trend_lookback']<p['min_speed']:return None,info
  return normalize_entry_decision('up' if trend>0 else 'down'),info
 if abs(delta)<p['min_impulse'] or abs(speed)<p['min_speed'] or abs(distance)<p['min_distance']:return None,info
 if sign(delta)!=sign(distance):return None,info
 if p['mode']=='reversal_trend':
  trend_start=h.ref(ms-p['trend_lookback']*1000)
  if trend_start is None or sign(price-trend_start)!=sign(delta):return None,info
 if p['mode'] in ('reversal','reversal_trend'):return normalize_entry_decision('down' if delta>0 else 'up'),info
 return normalize_entry_decision('up' if delta>0 else 'down'),info


def simulate_round(h,r,p,c,cash,risk_state=None,strategy_state=None,checkpoint=None):
 rows=h.by_round.get(r['id'],[]);result=dict(strategy=p['name'],round_id=r['id'],start=local(r['start']),
  status='no_entry',reason='no_signal',entry_time='',exit_time='',side='',cost=0.,returned=None,pnl=None,
  flipped=False,entry_reference=None,entry_distance=None,entry_impulse=None,entry_speed=None,entry_ask=None,entry_bid=None)
 if not rows:return result
 strategy_state=strategy_state or {'session':{},'round':{},'continuous':{}};strategy_state['round']={}
 positions={};cost=0.;proceeds=0.;entry_ms=None;entry_elapsed=None;entry_plan=None;peak_pnl=None;flip=False;trace=[];gap=bool(r.get('_coverage_gap'));last_ms=None
 cutoff=(r['end']-p['exit_remaining'])*1000;lat=c['latency_ms']
 def liquidate(ms):
  b,why=h.book(ms);fee=h.fee(int(r['market_id']),ms)
  if b is None:return None,why
  if fee is None:return None,'missing_fee'
  total=0.
  for side,qty in positions.items():
   value=sell(h.levels(b,side,False),qty,fee)
   if value is None:return None,'insufficient_sell_depth'
   total+=value
  return total,'ok'
 man_tp=p.get('_manual_tp')
 if man_tp is None:man_tp=c.get('tp_override')
 man_sl=p.get('_manual_stop_loss')
 if man_sl is None:man_sl=c.get('stop_loss_override')
 processed_strategy_seconds=set()
 for recorded_sample in rows:
  if checkpoint:checkpoint()
  # Recorder samples arrive at a variable phase within each second. Replaying
  # directly at sample_ms made brief quote transitions eligible in only one of
  # live/history. Both engines now decide at the same mid-second phase.
  strategy_second=int(recorded_sample[_S_MS]//1000)
  ms=strategy_second*1000+STRATEGY_TICK_OFFSET_MS
  if strategy_second in processed_strategy_seconds or recorded_sample[_S_MS]>ms:continue
  processed_strategy_seconds.add(strategy_second)
  s={'_ms':ms,'target_price':recorded_sample[_S_TGT]}
  elapsed=(ms-r['start']*1000)/1000
  if entry_ms is None:
   if not p['entry_start']<=elapsed<=p['entry_end']:continue
   decision_book,why=h.book(ms)
   if decision_book is None:result['reason']=why;continue
   acct=build_account_context(cash,(risk_state or {}).get('daily_realized_pnl',0.0),(risk_state or {}).get('total_realized_pnl',0.0),c.get('_safety_limits'))
   entry_plan,info=signal(h,s,p,h.market_features_for(decision_book),strategy_state,account=acct)
   if entry_plan is None:
    if info and info.get('data_quality'):
     result['reason']='data_quality:'+','.join(info['data_quality']['reasons'])
    continue
   side=entry_plan['side']
   asks=h.levels(decision_book,side,True);bids=h.levels(decision_book,side,False)
   if not asks or not bids:result['reason']='empty_top';continue
   if not p['min_entry_ask']<=asks[0][0]<=p['max_entry_ask'] or asks[0][0]-bids[0][0]>p['max_spread']:continue
   amount=float(entry_plan.get('amount',p['stake']));sizer=STRATEGY_SIZERS.get(p['name'])
   if sizer:
    amount=sizer(dict(params=p,side=side,elapsed=elapsed,remaining=(r['end']*1000-ms)/1000,
      reference=info['reference'],target=info['target'],distance=info['distance'],impulse=info['impulse'],speed=info['speed'],
      trend=info.get('trend'),prior_trend=info.get('prior_trend'),
      ask=asks[0][0],bid=bids[0][0],spread=asks[0][0]-bids[0][0],ask_depth=asks[0][1],bid_depth=bids[0][1],available_cash=cash))
    if not finite(amount) or amount<=0:raise ValueError(p['name']+' position_size须返回正数金额')
    amount=float(amount)
   if cash<amount:result['reason']='insufficient_cash';continue
   refusal=safety_order(c,risk_state,amount,cash,0,'entry_buy')
   if refusal:result['reason']='safety:'+refusal;continue
   arrival=ms+lat
   if not entry_plan.get('hold_to_settlement') and arrival>=cutoff:continue
   b,why=h.book(arrival);fee=h.fee(int(r['market_id']),arrival)
   if b is None or fee is None:result['reason']=why if b is None else 'missing_fee';continue
   qty=buy(h.levels(b,side,True),amount,fee)
   if qty is None:result['reason']='insufficient_buy_depth';continue
   positions={side:qty};cost=amount;entry_ms=arrival;entry_elapsed=elapsed;last_ms=ms
   result.update(status='holding',reason='',entry_time=local(arrival/1000),side=side,cost=cost,
    entry_reference=info['reference'],entry_distance=info['distance'],entry_impulse=info['impulse'],entry_speed=info['speed'],
    entry_ask=asks[0][0],entry_bid=bids[0][0])
   trace.append(dict(time=local(ms/1000),event='buy',side=side,amount=amount,net_shares=qty))
   continue
  if ms<entry_ms:continue
  if last_ms is not None and ms-last_ms>2000:gap=True
  last_ms=ms
  if entry_plan and entry_plan.get('hold_to_settlement'):
   mark,mark_reason=liquidate(ms)
   if mark is not None:
    mark_pnl=proceeds+mark-cost
    forced=safety_exit(c,mark_pnl)
    if not forced:forced=manual_tp_sl_exit(mark_pnl,man_tp,man_sl)
    if forced:
     realized,why=liquidate(ms+lat)
     if realized is None:result['reason']='safety_exit_unavailable:'+why;gap=True;break
     proceeds+=realized;positions={};result.update(status='closed_with_gap' if gap else 'closed',reason=forced,exit_time=local((ms+lat)/1000),returned=proceeds,pnl=proceeds-cost,cost=cost);break
   continue
  value,why=liquidate(ms)
  if value is None:
   gap=True
   if ms>=cutoff:
    result['reason']='exit_unavailable:'+why
    break
   continue
  pnl=proceeds+value-cost
  peak_pnl=pnl if peak_pnl is None else max(peak_pnl,pnl)
  exit_plugin=STRATEGY_EXITS.get(p['name'])
  forced=safety_exit(c,pnl)
  man_exit=manual_tp_sl_exit(pnl,man_tp,man_sl)
  if forced:trigger=forced
  elif man_exit:trigger=man_exit
  elif exit_plugin:
   position_context={'side':next(iter(positions)) if positions else None,'cost':cost,'shares':sum(positions.values()),'entry_elapsed':entry_elapsed,'net_profit':pnl,'peak_net_profit':peak_pnl,'drawdown_from_peak':peak_pnl-pnl if peak_pnl is not None else 0.,'age_seconds':(ms-entry_ms)/1000,'hold_to_settlement':False,'metadata':(entry_plan or {}).get('metadata',{})}
   exit_reference=h.ref(ms);exit_distance=exit_reference-r['target'] if exit_reference is not None and r['target'] is not None else None
   exit_acct=build_account_context(cash+proceeds-cost,(risk_state or {}).get('daily_realized_pnl',0.0),(risk_state or {}).get('total_realized_pnl',0.0),c.get('_safety_limits'))
   exit_context=strategy_context(h,ms,p,dict(reference=exit_reference,target=r['target'],distance=exit_distance,impulse=0.,speed=0.),h.market_features_for(h.book(ms)[0]),strategy_state,position_context,account=exit_acct)
   exit_context.update(net_profit=pnl,peak_net_profit=peak_pnl,entry_elapsed=entry_elapsed,gross_cost=cost)
   trigger=normalize_exit_decision(exit_plugin(exit_context))
   if trigger is None and ms>=cutoff:trigger='time_exit'
  else:
   trigger='take_profit' if p['tp'] is not None and pnl>=p['tp'] else 'stop_loss' if p['stop_loss'] is not None and pnl<=-p['stop_loss'] else 'time_exit' if ms>=cutoff else None
  if trigger:
   realized,why=liquidate(ms+lat)
   if realized is None:
    result['reason']='exit_unavailable:'+why;gap=True;break
   proceeds+=realized;positions={};result.update(status='closed_with_gap' if gap else 'closed',reason=trigger,exit_time=local((ms+lat)/1000),returned=proceeds,pnl=proceeds-cost,cost=cost);break
  # First strategy: a single opposite purchase, followed by a separate original-side sale.
  if p['flip_multiple'] and not flip and len(positions)==1:
   current=next(iter(positions));now=h.ref(ms);old=h.ref(ms-p['lookback']*1000)
   if now is not None and old is not None and abs(now-old)>=p['flip_min_impulse'] and sign(now-old)==(-1 if current=='up' else 1):
    other='down' if current=='up' else 'up';amount=cost*p['flip_multiple']
    if cash+proceeds-cost<amount:continue
    refusal=safety_order(c,risk_state,amount,cash+proceeds-cost,cost,'flip_buy')
    if refusal:continue
    b,why=h.book(ms+lat);fee=h.fee(int(r['market_id']),ms+lat)
    if b is None or fee is None:continue
    qty=buy(h.levels(b,other,True),amount,fee)
    if qty is None:continue
    positions[other]=qty;cost+=amount;flip=True;result['flipped']=True
    trace.append(dict(time=local((ms+lat)/1000),event='buy_opposite',side=other,amount=amount,net_shares=qty))
    # Live paper execution submits the opposite buy and original-side sell at
    # the same due snapshot. Replay must use the same timestamp and book.
    b,why=h.book(ms+lat);fee=h.fee(int(r['market_id']),ms+lat)
    got=sell(h.levels(b,current,False),positions[current],fee) if b is not None and fee is not None else None
    if got is None:gap=True;result['reason']='flip_original_sale_failed';break
    proceeds+=got;del positions[current]
    trace.append(dict(time=local((ms+2*lat)/1000),event='sell_original',side=current,net_return=got))
    entry_ms=ms+lat
 if positions:
  # A binary position that could not be sold does not disappear. Live paper
  # settles every still-open position at expiry, so replay must do the same for
  # momentum strategies instead of hiding the outcome as unresolved.
  if r['target'] is not None and r['final'] is not None and r['final']!=r['target']:
   winner='up' if r['final']>r['target'] else 'down';proceeds+=positions.get(winner,0)
   settlement_reason='settlement' if (entry_plan and entry_plan.get('hold_to_settlement')) or p['mode']=='late_hold' else 'settlement_after_exit_unavailable'
   result.update(status='closed_with_gap' if gap else 'closed',reason=settlement_reason,exit_time=local(r['end']),returned=proceeds,pnl=proceeds-cost,cost=cost)
  else:result.update(status='unresolved',reason='missing_final_or_flat_payout',cost=cost)
 result['trace']=trace;result['cost']=cost
 return result


def write_csv(path,rows,fields):
 with path.open('w',encoding='utf-8-sig',newline='') as f:
  w=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore');w.writeheader();w.writerows(rows)


def write_backtest_export(destination,output_dirs,strategy_files,summary_rows,manifest):
 destination=Path(destination)
 with zipfile.ZipFile(destination,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
  seen=set()
  for folder in output_dirs:
   folder=Path(folder)
   if not folder.is_dir():continue
   prefix=Path('回测结果')/folder.name
   for source in folder.rglob('*'):
    if source.is_file():archive.write(source,(prefix/source.relative_to(folder)).as_posix())
  for source in strategy_files:
   source=Path(source)
   if not source.is_file() or source.name in seen:continue
   seen.add(source.name);archive.write(source,(Path('策略文件')/source.name).as_posix())
  fields=['strategy','period','risk_status','eligible_complete_rounds','excluded_incomplete_rounds',
          'known_net_profit','closed_rounds','winning_rounds','losing_rounds','uncertain_rounds','max_realized_drawdown']
  stream=io.StringIO(newline='');writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore')
  writer.writeheader();writer.writerows(summary_rows)
  archive.writestr('当前显示汇总.csv','\ufeff'+stream.getvalue())
  archive.writestr('导出说明.json',json.dumps(manifest,ensure_ascii=False,indent=2))
  archive.writestr('README.txt','本压缩包用于分析和修改策略。\n原始数据库体积较大，未复制进压缩包；其路径记录在“导出说明.json”。\n回测结果包含总汇总、逐局交易、完整性原因、参数及成交轨迹。\n')


def validate_downloaded_database(path):
 path=Path(path)
 if not path.is_file() or path.stat().st_size<=0:raise ValueError('下载文件不存在或为空')
 db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=20)
 try:
  check=db.execute('PRAGMA quick_check').fetchone()
  if not check or str(check[0]).lower()!='ok':raise ValueError('SQLite quick_check失败：'+str(check[0] if check else '无结果'))
  required={'rounds','samples','frames','stream_events','metadata','fee_history'}
  actual={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
  missing=required-actual
  if missing:raise ValueError('数据库缺少表：'+', '.join(sorted(missing)))
  count=int(db.execute('SELECT COUNT(*) FROM samples').fetchone()[0])
  row=db.execute('SELECT MAX(COALESCE(reference_event_ms,sample_ms,ts*1000)) FROM samples').fetchone()
  latest=int(row[0]) if row and row[0] is not None else None
  if count<=0 or latest is None:raise ValueError('数据库没有有效采样')
  return dict(bytes=path.stat().st_size,samples=count,latest_ms=latest)
 finally:db.close()



def complete_round(h,r):
 rows=h.by_round.get(r['id'],[])
 buckets={int(row[_S_TS]) for row in rows if r['start']<=row[_S_TS]<r['end']}
 imputed={int(row[_S_TS]) for row in rows if row[_S_IMP] and r['start']<=row[_S_TS]<r['end']}
 actual_buckets=buckets-imputed
 expected=set(range(int(r['start']),int(r['end'])))
 reasons=[]
 if abs(r['end']-r['start']-300)>.01:reasons.append('not_300s_round')
 missing=len(expected-buckets)
 if missing:reasons.append('missing_seconds:'+str(missing))
 if imputed:reasons.append('imputed_seconds:'+str(len(imputed)))
 if r['target'] is None:reasons.append('missing_target')
 if r['final'] is None:reasons.append('missing_final')
 bad_target=bad_ref=bad_book=bad_fee=0
 for row in rows:
  if not r['start']<=row[_S_TS]<r['end']:continue
  ms=row[_S_MS]
  bad_target+=row[_S_TGT] is None
  bad_ref+=h.ref(ms) is None
  bad_book+=h.book(ms)[0] is None
  bad_fee+=h.fee(int(r['market_id']),ms) is None
 if bad_target:reasons.append('missing_target_samples:'+str(bad_target))
 if bad_ref:reasons.append('missing_reference_samples:'+str(bad_ref))
 if bad_book:reasons.append('missing_book_samples:'+str(bad_book))
 if bad_fee:reasons.append('missing_fee_samples:'+str(bad_fee))
 # Window mode excludes real sampler holes and missing settlement metadata.
 # Per-second target/reference/book/fee startup delays stay visible in the
 # report, while signal freshness and the strategy data-quality gate prevent
 # those unavailable seconds from being used for a decision.
 window_complete=(missing==0 and len(imputed)<=MAX_IMPUTED_SAMPLE_SECONDS and
                  len(expected)==300 and r['target'] is not None and r['final'] is not None)
 strict_complete=not reasons
 return dict(round_id=r['id'],start=local(r['start']),complete=strict_complete if h.c.get('coverage_mode','strict')=='strict' else window_complete,strict_complete=strict_complete,window_complete=window_complete,
             recorded_seconds=len(actual_buckets),imputed_seconds=len(imputed),missing_seconds=missing,reason=';'.join(reasons) or 'complete')


class BacktestCancelled(Exception):
 pass


def _build_live_rank_row(name,st,risk_ev,meta,done_rounds,total_rounds):
 closed=st['closed']
 return {
  'strategy':name,
  'series_short':meta.get('series_short','旧系列'),
  'series_label':meta.get('series_label','旧系列'),
  'category_short':meta.get('category_short','其他'),
  'risk_status':'单日爆仓' if risk_ev else '正常',
  'known_net_profit':st['net_pnl'] if st['has_eligible'] else None,
  'closed_rounds':closed,
  'winning_rounds':st['wins'],
  'losing_rounds':st['losses'],
  'win_rate':(st['wins']/closed) if closed>0 else None,
  'max_realized_drawdown':st['max_dd'],
  'done_rounds':done_rounds,
  'total_rounds':total_rounds,
 }


def _partition_profile_names(profiles,n_workers):
 shards=[[] for _ in range(n_workers)]
 lgbm=[p['name'] for p in profiles if str(p['name']).upper().startswith('LGBM')]
 others=[p['name'] for p in profiles if not str(p['name']).upper().startswith('LGBM')]
 if lgbm and len(others)>=max(1,n_workers-1):
  shards[0].extend(lgbm)
  ordered=others
 else:
  ordered=[p['name'] for p in profiles]
 for name in ordered:
  idx=min(range(n_workers),key=lambda i:len(shards[i]))
  shards[idx].append(name)
 return [s for s in shards if s]


def _simulate_round_loop(h,rounds,c,profiles,checkpoint,on_progress,on_live):
 import time
 coverage=[]
 results={p['name']:[] for p in profiles};cash={p['name']:c['initial_cash'] for p in profiles}
 strategy_states={p['name']:{'session':{},'round':{},'continuous':{}} for p in profiles}
 daily_pnl={};total_pnl={p['name']:0. for p in profiles}
 risk_events={p['name']:None for p in profiles};daily_limit=(c.get('_safety_limits') or {}).get('max_daily_loss_usdt')
 live_stats={p['name']:{'closed':0,'wins':0,'losses':0,'net_pnl':0.0,'equity':float(c['initial_cash']),'peak':float(c['initial_cash']),'max_dd':0.0,'has_eligible':False} for p in profiles}
 meta_by_name={p['name']:classify_strategy(p) for p in profiles}
 last_prog=0.0;last_live=0.0;total_rounds=len(rounds)
 for n,r in enumerate(rounds):
  checkpoint()
  h.load_round(r)
  check=complete_round(h,r);coverage.append(check)
  if not check['complete']:
   now_t=time.monotonic()
   if on_progress and (n==0 or n+1==total_rounds or now_t-last_prog>=0.1):
    last_prog=now_t;on_progress(n+1,total_rounds,True)
   if on_live and (n+1==total_rounds or now_t-last_live>=0.8):
    last_live=now_t
    on_live([_build_live_rank_row(p['name'],live_stats[p['name']],risk_events[p['name']],meta_by_name[p['name']],n+1,total_rounds) for p in profiles],n+1,total_rounds)
   continue
  r['_coverage_gap']=bool(check['missing_seconds'] or check.get('imputed_seconds') or not check['strict_complete'])
  for p in profiles:
   checkpoint()
   pname=p['name']
   live_stats[pname]['has_eligible']=True
   day=local(r['start'])[:10];daykey=(pname,day)
   risk_state=dict(daily_realized_pnl=daily_pnl.get(daykey,0.),total_realized_pnl=total_pnl[pname])
   trade=simulate_round(h,r,p,c,cash[pname],risk_state,strategy_states[pname],checkpoint);results[pname].append(trade)
   if trade['status'] in ('closed','closed_with_gap'):
    # A gap makes the decision path uncertain, but a recorded exit still releases
    # capital and its realized result must count toward the daily safety stop.
    pnl_v=float(trade['pnl'] or 0.0)
    cash[pname]+=pnl_v;daily_pnl[daykey]=daily_pnl.get(daykey,0.)+pnl_v;total_pnl[pname]+=pnl_v
    st=live_stats[pname];st['closed']+=1;st['net_pnl']+=pnl_v;st['equity']+=pnl_v
    if pnl_v>0:st['wins']+=1
    elif pnl_v<0:st['losses']+=1
    if st['equity']>st['peak']:st['peak']=st['equity']
    dd=st['peak']-st['equity']
    if dd>st['max_dd']:st['max_dd']=dd
   elif trade['status']=='unresolved':
    # No reliable exit exists, so reserve the gross outlay rather than free funds.
    cash[pname]-=max(0,trade['cost'])
   daily_loss=max(0.,-daily_pnl.get(daykey,0.))
   if daily_limit is not None and daily_loss>=daily_limit-1e-9 and risk_events[pname] is None:
    risk_events[pname]=dict(time=trade.get('exit_time') or local(r['end']),day=day,round_id=r['id'],loss=daily_loss)
  now_t=time.monotonic()
  if on_progress and (n==0 or n+1==total_rounds or now_t-last_prog>=0.1):
   last_prog=now_t;on_progress(n+1,total_rounds,False)
  if on_live and (n+1==total_rounds or now_t-last_live>=0.8):
   last_live=now_t
   on_live([_build_live_rank_row(p['name'],live_stats[p['name']],risk_events[p['name']],meta_by_name[p['name']],n+1,total_rounds) for p in profiles],n+1,total_rounds)
 return coverage,results,cash,risk_events


def _backtest_worker_shard(task):
 import time
 sid=int(task['shard_id']);cfg=copy.deepcopy(task['config'])
 folder=task['strategy_folder']
 load_safety(folder,cfg)
 loaded=load_strategy_folder(folder,cfg)
 wanted=set(task['profile_names'])
 tp_ov=cfg.get('tp_override');sl_ov=cfg.get('stop_loss_override')
 profiles=[apply_manual_tp_sl(p,tp_ov,sl_ov) for p in loaded if p['name'] in wanted]
 cfg['profiles']=profiles;cfg['parallel_backtest']=False
 cancel_ev=task['cancel_ev'];pause_ev=task['pause_ev'];prog_q=task['progress_q']
 def checkpoint():
  if cancel_ev.is_set():raise BacktestCancelled()
  while pause_ev.is_set():
   if cancel_ev.is_set():raise BacktestCancelled()
   time.sleep(0.05)
 db=sqlite3.connect(Path(cfg['database']).resolve().as_uri()+'?mode=ro',uri=True,timeout=20);db.row_factory=sqlite3.Row
 try:
  db.execute('BEGIN')
  h=History(db,cfg)
  rounds=[dict(r) for r in db.execute('SELECT * FROM rounds ORDER BY start')]
  rounds=[r for r in rounds if r['start']*1000>=cfg.get('_range_start_ms',float('-inf')) and r['end']*1000<=cfg.get('_range_end_ms',float('inf'))]
  rounds=[r for r in rounds if r['id'] in h.by_round and (not cfg['day'] or local(r['start'])[:10]==cfg['day']) and (not cfg['beijing_hours'] or datetime.fromtimestamp(r['start'],TZ).hour in cfg['beijing_hours'])]
  last_p=[0.0]
  def on_prog(done_n,tot_n,inc):
   nt=time.monotonic()
   if done_n<=1 or done_n==tot_n or nt-last_p[0]>=0.4:
    last_p[0]=nt;prog_q.put(('prog',sid,done_n,tot_n,inc))
  def on_live(rows,done_n,tot_n):
   prog_q.put(('live',sid,done_n,tot_n,rows))
  coverage,results,cash,risk_events=_simulate_round_loop(h,rounds,cfg,profiles,checkpoint,on_prog,on_live)
  rounds_meta=[{'id':q['id'],'start':q['start']} for q in rounds] if sid==0 else None
  return sid,results,cash,risk_events,coverage if sid==0 else None,rounds_meta
 finally:
  db.close()


def run_backtest(c,progress=lambda s:None,control=None,on_live_update=None):
 def checkpoint():
  if control is None:return
  cancel,pause=control['cancel'],control['pause']
  if cancel.is_set():raise BacktestCancelled()
  while pause.is_set():
   if cancel.wait(.05):raise BacktestCancelled()
 validate(c);path=Path(c['database']).expanduser()
 if c.get('strategy_folder') and not c.get('_safety_limits'):load_safety(c['strategy_folder'],c)
 checkpoint()
 if not path.is_file():raise ValueError('找不到数据库：'+str(path))
 db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=20);db.row_factory=sqlite3.Row
 # One read-only snapshot for the whole run, including the collector's WAL state.
 db.execute('BEGIN')
 required={'samples','rounds','frames','stream_events','fee_history'}
 actual={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
 if not required<=actual:
  db.close();raise ValueError('数据库缺少v2完整盘口表：'+str(required-actual))
 use_parallel=bool(c.get('parallel_backtest',True)) and len(c['profiles'])>=2 and bool(c.get('strategy_folder')) and all(p.get('_source_file') for p in c['profiles'])
 if use_parallel:
  rounds=[dict(r) for r in db.execute('SELECT * FROM rounds ORDER BY start')]
  rounds=[r for r in rounds if r['start']*1000>=c.get('_range_start_ms',float('-inf')) and r['end']*1000<=c.get('_range_end_ms',float('inf'))]
  rounds=[r for r in rounds if (not c['day'] or local(r['start'])[:10]==c['day']) and (not c['beijing_hours'] or datetime.fromtimestamp(r['start'],TZ).hour in c['beijing_hours'])]
  db.close()
  if len(rounds)<6:use_parallel=False
 if use_parallel:
  req_w=int(c.get('parallel_workers') or 0)
  n_workers=req_w if req_w>0 else min(len(c['profiles']),max(2,min(12,(os.cpu_count() or 4)-1)))
  avail_mb=_avail_ram_mb()
  if req_w<=0 and avail_mb is not None and avail_mb<n_workers*850.0:
   n_workers=max(2,min(n_workers,int(avail_mb//850.0)))
  shards=_partition_profile_names(c['profiles'],n_workers)
  n_workers=len(shards)
  if n_workers<2:use_parallel=False
 if use_parallel:
  import concurrent.futures
  mp_ctx=multiprocessing.get_context('spawn')
  total_est=len(rounds)
  shard_live={};shard_done={i:0 for i in range(n_workers)};shard_tot={}
  worker_cfg=copy.deepcopy(c);worker_cfg['profiles']=[]
  coverage=[];results={};cash={};risk_events={};rounds_meta=[]
  progress('正在启动 %d 核并行回测 %d 个策略（%d 局）…'%(n_workers,len(c['profiles']),total_est))
  with mp_ctx.Manager() as mgr:
   prog_q=mgr.Queue();cancel_ev=mgr.Event();pause_ev=mgr.Event()
   tasks=[{'shard_id':sid,'config':worker_cfg,'strategy_folder':str(c['strategy_folder']),'profile_names':s_names,
           'progress_q':prog_q,'cancel_ev':cancel_ev,'pause_ev':pause_ev} for sid,s_names in enumerate(shards)]
   with concurrent.futures.ProcessPoolExecutor(max_workers=n_workers,mp_context=mp_ctx) as pool:
    futs=[pool.submit(_backtest_worker_shard,t) for t in tasks]
    last_emit=0.0
    def _emit_status(force=False):
     nonlocal last_emit
     import time as _t
     now_t=_t.monotonic()
     if not force and now_t-last_emit<0.25:return
     if not shard_live and not any(shard_done.values()):return
     last_emit=now_t
     disp_tot=max(shard_tot.values()) if shard_tot else total_est
     active_cnt=sum(1 for v in shard_done.values() if v>0)
     avg_dn=int(round(sum(shard_done.values())/max(1,n_workers)))
     min_dn=min(shard_done.values()) if shard_done else 0
     max_dn=max(shard_done.values()) if shard_done else 0
     progress('并行(%d核｜%d核运行中) 已分析 %s / %s 局（最慢 %s，最快 %s）'%(n_workers,active_cnt,avg_dn,disp_tot,min_dn,max_dn))
     if on_live_update and shard_live:
      on_live_update(list(shard_live.values()),avg_dn,disp_tot,n_workers)
    def _drain_q():
     while True:
      try:msg=prog_q.get_nowait()
      except queue.Empty:break
      kind=msg[0]
      if kind=='prog':
       _,sid,dn,tn,inc=msg
       shard_done[sid]=dn;shard_tot[sid]=tn
      elif kind=='live':
       _,sid,dn,tn,rows=msg
       shard_done[sid]=dn;shard_tot[sid]=tn
       for row in rows:shard_live[row['strategy']]=row
     _emit_status(False)
    while not all(f.done() for f in futs):
     for fut in futs:
      if fut.done():
       err=fut.exception()
       if err is not None:
        cancel_ev.set();raise err
     if control is not None:
      if control['cancel'].is_set():cancel_ev.set()
      if control['pause'].is_set():pause_ev.set()
      else:pause_ev.clear()
     _drain_q()
     try:
      msg=prog_q.get(timeout=0.08)
      kind=msg[0]
      if kind=='prog':
       _,sid,dn,tn,inc=msg;shard_done[sid]=dn;shard_tot[sid]=tn
      elif kind=='live':
       _,sid,dn,tn,rows=msg;shard_done[sid]=dn;shard_tot[sid]=tn
       for row in rows:shard_live[row['strategy']]=row
      _drain_q()
     except queue.Empty:pass
    _drain_q();_emit_status(True)
    for fut in futs:
     sid,res_s,cash_s,risk_s,cov_s,rmeta=fut.result()
     results.update(res_s);cash.update(cash_s);risk_events.update(risk_s)
     if cov_s is not None:coverage=cov_s
     if rmeta is not None:rounds_meta=rmeta
  if not rounds_meta:raise ValueError('选定范围内没有带采样的完整五分钟窗口，请扩大时间范围。')
  rounds=rounds_meta
  if on_live_update and shard_live:on_live_update(list(shard_live.values()),len(rounds),len(rounds),n_workers)
 else:
  try:db.execute('SELECT 1')
  except sqlite3.ProgrammingError:
   db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=20);db.row_factory=sqlite3.Row
   db.execute('BEGIN')
  h=History(db,c);rounds=[dict(r) for r in db.execute('SELECT * FROM rounds ORDER BY start')]
  rounds=[r for r in rounds if r['start']*1000>=c.get('_range_start_ms',float('-inf')) and r['end']*1000<=c.get('_range_end_ms',float('inf'))]
  rounds=[r for r in rounds if r['id'] in h.by_round and (not c['day'] or local(r['start'])[:10]==c['day']) and (not c['beijing_hours'] or datetime.fromtimestamp(r['start'],TZ).hour in c['beijing_hours'])]
  if not rounds:
   db.close();raise ValueError('选定范围内没有带采样的完整五分钟窗口，请扩大时间范围。')
  def _ser_prog(done_n,tot_n,inc):
   progress(('回测进度 %s / %s 局（跳过不完整局）' if inc else '已分析 %s / %s 局')%(done_n,tot_n))
  def _ser_live(rows,done_n,tot_n):
   if on_live_update:on_live_update(rows,done_n,tot_n,1)
  coverage,results,cash,risk_events=_simulate_round_loop(h,rounds,c,c['profiles'],checkpoint,_ser_prog,_ser_live)
  db.close()
 checkpoint()
 # Results follow the selected database, never the program's location.
 stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f');parent=path.resolve().parent/'simulation_results';parent.mkdir(parents=True,exist_ok=True)
 out=parent/('.partial_'+stamp);out.mkdir()
 if control is not None:control['partial']=str(out)
 summary=[];alltrades=[];round_start_by_id={q['id']:int(q['start']) for q in rounds}
 for p in c['profiles']:
  checkpoint()
  xs=results[p['name']];valid=[r for r in xs if r['status'] in ('closed','closed_with_gap')];uncertain=[r for r in xs if r['status'] in ('unresolved','closed_with_gap')]
  pnls=[r['pnl'] for r in valid];equity=peak=c['initial_cash'];drawdown=0
  for v in pnls:equity+=v;peak=max(peak,equity);drawdown=max(drawdown,peak-equity)
  event=risk_events[p['name']]
  summary.append(dict(strategy=p['name'],risk_status='单日爆仓' if event else '正常',liquidation_day=event['day'] if event else '',liquidation_time=event['time'] if event else '',liquidation_round=event['round_id'] if event else '',liquidation_loss=event['loss'] if event else None,coverage_mode=c.get('coverage_mode','strict'),strict_complete_rounds=sum(x['strict_complete'] for x in coverage),window_complete_rounds=sum(x['window_complete'] for x in coverage),eligible_complete_rounds=sum(x['complete'] for x in coverage),excluded_incomplete_rounds=sum(not x['complete'] for x in coverage),known_net_profit=sum(pnls) if any(x['complete'] for x in coverage) else None,closed_rounds=len(valid),winning_rounds=sum(v>0 for v in pnls),
   losing_rounds=sum(v<0 for v in pnls),win_rate=sum(v>0 for v in pnls)/len(pnls) if pnls else None,
   average_pnl=sum(pnls)/len(pnls) if pnls else None,max_loss=min(pnls) if pnls else None,max_realized_drawdown=drawdown,
   uncertain_rounds=len(uncertain),uncertain_gross_cost=sum(t['cost'] for t in uncertain),no_entry_rounds=sum(t['status']=='no_entry' for t in xs),
   conservative_available_cash=cash[p['name']],complete_profit_available=bool(valid) and not uncertain))
  strat_traces={}
  for r in xs:
   checkpoint()
   trace=r.pop('trace',[])
   if trace:
    st=round_start_by_id.get(r['round_id'])
    if st is not None:strat_traces[str(st)]=trace
   alltrades.append(r)
  if strat_traces:
   safe=''.join(ch for ch in p['name'] if ch.isalnum() or ch in '_-')
   tdir=out/'traces';tdir.mkdir(parents=True,exist_ok=True)
   (tdir/(safe+'.json')).write_text(json.dumps(strat_traces,ensure_ascii=False,separators=(',',':')),encoding='utf-8')
 checkpoint()
 write_csv(out/'summary.csv',summary,list(summary[0]))
 write_csv(out/'round_coverage.csv',coverage,['round_id','start','complete','strict_complete','window_complete','recorded_seconds','imputed_seconds','missing_seconds','reason'])
 fields=['strategy','round_id','start','status','reason','entry_time','exit_time','side','cost','returned','pnl','flipped','entry_reference','entry_distance','entry_impulse','entry_speed','entry_ask','entry_bid']
 write_csv(out/'trades.csv',alltrades,fields)
 (out/'parameters.json').write_text(json.dumps(c,ensure_ascii=False,indent=2),encoding='utf-8')
 checkpoint()
 final=parent/stamp;out.replace(final);out=final
 if control is not None:control['partial']=None
 # Keep the last successfully completed report only.  Timestamp validation keeps
 # unrelated user folders under simulation_results outside the cleanup scope.
 cleanup_errors=[]
 for old in out.parent.iterdir():
  checkpoint()
  if old==out or not old.is_dir():continue
  try:datetime.strptime(old.name,'%Y%m%d_%H%M%S_%f')
  except ValueError:continue
  try:shutil.rmtree(old)
  except OSError as error:cleanup_errors.append(old.name+': '+str(error))
 if cleanup_errors:progress('旧汇总清理失败：'+'；'.join(cleanup_errors))
 # Reports are displayed inside the desktop application; CSV/JSON remain optional audit files.
 checkpoint()
 progress('完成：'+str(out));return summary,out


def load_config():
 if not CONFIG.exists():CONFIG.write_text(json.dumps(DEFAULTS,ensure_ascii=False,indent=2),encoding='utf-8')
 settings=json.loads(CONFIG.read_text(encoding='utf-8'));settings['coverage_mode']='window'
 settings.setdefault('tp_override',None);settings.setdefault('stop_loss_override',None);settings.setdefault('parallel_backtest',True);return settings


def selftest():
 # Financial arithmetic and synthetic end-to-end database, no external connection.
 import numpy as np
 from scipy import interpolate, linalg, ndimage, optimize, signal, stats
 xs=np.asarray([1.,2.,3.,4.,5.])
 assert abs(float(np.mean(xs))-3.)<1e-12
 assert abs(float(stats.norm.cdf(0.))-0.5)<1e-12
 assert len(signal.savgol_filter(xs,3,1))==5
 assert abs(float(optimize.minimize_scalar(lambda x:(x-2.)**2).x)-2.)<1e-5
 assert abs(float(interpolate.interp1d([0.,1.],[0.,2.])(.5))-1.)<1e-12
 assert abs(float(linalg.norm([3.,4.]))-5.)<1e-12
 assert len(ndimage.gaussian_filter1d(xs,1.))==5
 gap_view=PriceSeriesView([0,1000,10000,11000],[1.,2.,3.,4.],11000)
 assert gap_view.values(60)==[3.,4.] and gap_view.at(11) is None and gap_view.continuous_seconds==1.
 assert abs(buy([(.5,10),(.6,100)],11,200)-19.666666666666668)<1e-9
 assert buy([(.5,1)],10,0) is None
 assert sell([(.5,1)],10,0) is None
 assert abs(sell([(.7,10),(.6,100)],19.666666666666668,200)-12.662666666666667)<1e-9
 with tempfile.TemporaryDirectory() as tmp:
  path=Path(tmp)/'synthetic.sqlite';db=sqlite3.connect(path)
  db.executescript('''CREATE TABLE samples(ts REAL,sample_ms REAL,round_id TEXT,market_id REAL,target_price REAL,reference_price REAL,reference_event_ms REAL,reference_recv_ms REAL,book_connected REAL);
CREATE TABLE rounds(id TEXT,start REAL,end REAL,market_id INTEGER,target REAL,final REAL,provider TEXT,yes_name TEXT,raw TEXT);
CREATE TABLE frames(id INTEGER PRIMARY KEY,recv_ms INTEGER,topic TEXT,market_id INTEGER,payload BLOB);
CREATE TABLE stream_events(id INTEGER PRIMARY KEY,recv_ms INTEGER,stream TEXT,connected INTEGER);
CREATE TABLE fee_history(id INTEGER PRIMARY KEY,recv_ms INTEGER,market_id INTEGER,fee_bps REAL);''')
  raw=json.dumps({'markets':[{'id':1,'decimalPrecision':3}]})
  db.execute('INSERT INTO rounds VALUES(?,?,?,?,?,?,?,?,?)',('synthetic',1000,1300,1,100,150,'CHAINLINK','Up',raw))
  db.execute("INSERT INTO stream_events VALUES(1,1,'prediction',1)")
  db.execute('INSERT INTO fee_history VALUES(1,1,1,0)')
  for t in range(980,1300):
   ms=t*1000+10;price=100+(t-1000)*2
   db.execute('INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?)',(t,ms,'synthetic' if t>=1000 else 'previous',1,100,price,t*1000,t*1000,1))
   if t>=1000:
    bid=.50 if t<1020 else .60;data={'data':{'marketId':1,'asks':[[bid+.01,100]],'bids':[[bid,100]]}}
    db.execute('INSERT INTO frames(recv_ms,topic,market_id,payload) VALUES(?,?,?,?)',(ms-1,'predictOrderbook/1',1,zlib.compress(json.dumps(data).encode())))
  db.commit();db.close()
  c=copy.deepcopy(DEFAULTS);c.update(database=str(path),output=str(Path(tmp)/'out'),latency_ms=0,coverage_mode='strict')
  p=c['profiles'][4];p.update(name='test',entry_start=10,entry_end=15,lookback=5,min_speed=1,min_impulse=5,min_distance=5,max_entry_ask=.8,tp=.2)
  c['profiles']=[p];summaries,out=run_backtest(c)
  assert summaries[0]['closed_rounds']==1 and summaries[0]['known_net_profit']>.2
  assert (out/'summary.csv').exists()
  # Missing future samples must not be treated as an executable book.
  ro=sqlite3.connect(path);ro.row_factory=sqlite3.Row;h=History(ro,c);r=dict(ro.execute('SELECT * FROM rounds').fetchone());h.load_round(r)
  assert h.book(1300000)[0] is None
  assert h.ref(1009000)==116 # excludes the 1009s+10ms sample
  assert h.book(1019999)[0]['bids'][0][0]==.5 # future .60 bid not visible
  assert h.fee(1,0) is None # no future fee rate
  assert complete_round(h,r)['complete']
  saved=h.by_round[r['id']]
  h.by_round[r['id']]=saved[1:]
  skipped=complete_round(h,r)
  assert not skipped['complete'] and skipped['missing_seconds']==1
  h.by_round[r['id']]=saved
  saved_row=saved[10];saved[10]=saved_row[:_S_TGT]+(None,)+saved_row[_S_TGT+1:]
  assert not complete_round(h,r)['complete']
  saved[10]=saved_row
  incomplete=dict(r,final=None)
  assert not complete_round(h,incomplete)['complete']
  hold=copy.deepcopy(p);hold['tp']=100
  timed=simulate_round(h,r,hold,c,100)
  assert timed['status']=='closed' and timed['reason']=='time_exit'
  stop=copy.deepcopy(p);stop['stop_loss']=.001
  stopped=simulate_round(h,r,stop,c,100)
  assert stopped['reason']=='stop_loss' and stopped['pnl']<0
  late=copy.deepcopy(DEFAULTS['profiles'][5])
  settled=simulate_round(h,r,late,c,100)
  assert settled['reason']=='settlement' and settled['pnl']>0
  ro.close()
  # Reproduce the uploaded report: 300 rows but a missing opening target.
  edit=sqlite3.connect(path);edit.execute('UPDATE samples SET target_price=NULL WHERE ts=1000');edit.commit();edit.close()
  strict=copy.deepcopy(c);strict['coverage_mode']='strict'
  totals,strict_out=run_backtest(strict)
  assert totals[0]['eligible_complete_rounds']==0 and totals[0]['window_complete_rounds']==1
  assert totals[0]['known_net_profit'] is None
  assert not (strict_out/'report.html').exists()
  window=copy.deepcopy(c);window['coverage_mode']='window'
  totals,window_out=run_backtest(window)
  assert totals[0]['eligible_complete_rounds']==1 and totals[0]['strict_complete_rounds']==0 and totals[0]['closed_rounds']==1
  # A one-second recorder hole is filled only in History memory. The source
  # SQLite row count stays unchanged and the report exposes the imputed second.
  edit=sqlite3.connect(path);edit.execute("UPDATE samples SET target_price=100 WHERE ts=1000");edit.execute("DELETE FROM samples WHERE round_id='synthetic' AND ts=1100");edit.commit();edit.close()
  ro=sqlite3.connect(path);ro.row_factory=sqlite3.Row;h=History(ro,window);r=dict(ro.execute('SELECT * FROM rounds').fetchone());h.load_round(r)
  imputed=complete_round(h,r)
  assert imputed['window_complete'] and imputed['imputed_seconds']==1 and imputed['recorded_seconds']==299
  assert ro.execute("SELECT COUNT(*) FROM samples WHERE round_id='synthetic'").fetchone()[0]==299
  ro.close()
 print('PASS: multi-level fees/depth, no future signal, end-to-end take-profit, missing/outside-round safeguards. Synthetic only.')


def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--headless',action='store_true');p.add_argument('--db');p.add_argument('--output');p.add_argument('--day');p.add_argument('--tp');p.add_argument('--stop-loss');p.add_argument('--serial',action='store_true');p.add_argument('--workers',type=int,default=0);p.add_argument('--selftest',action='store_true');p.add_argument('--real-package-selftest-output');a=p.parse_args()
 if a.real_package_selftest_output:
  result={'ok':False}
  try:
   from real_trader import CredentialStore, PredictRealClient, API_CREDENTIAL, KEY_CREDENTIAL
   cfg_path=USER_DIR/'real_trading.json'
   cfg=json.loads(cfg_path.read_text(encoding='utf-8')) if cfg_path.is_file() else {}
   account=str(cfg.get('predict_account','')).strip()
   api=CredentialStore.read(API_CREDENTIAL)
   key=CredentialStore.read_private_key(KEY_CREDENTIAL)
   if not account:raise ValueError('缺少Predict账户地址')
   if not api:raise ValueError('缺少API Key')
   client=PredictRealClient(api,key,account)
   result={'ok':True,'signer_ready':bool(client.signer_address),'key_length':len(key),'api_length':len(api)}
  except Exception as error:
   result={'ok':False,'error_type':type(error).__name__,'error':str(error)[:500]}
  Path(a.real_package_selftest_output).write_text(json.dumps(result,ensure_ascii=False),encoding='utf-8')
  return
 if a.selftest:selftest();return
 if not a.headless:gui();return
 c=load_config()
 load_safety(c.get('strategy_folder',str(ROOT/'strategies')),c)
 c['profiles']=load_strategy_folder(c.get('strategy_folder',str(ROOT/'strategies')),c)
 if a.db:c['database']=a.db
 if a.output:c['output']=a.output
 if a.day:c['day']=a.day
 if a.serial:c['parallel_backtest']=False
 if a.workers>0:c['parallel_workers']=a.workers
 if a.tp is not None:c['tp_override']=parse_optional_positive_float(a.tp,'自定义止盈')
 if a.stop_loss is not None:c['stop_loss_override']=parse_optional_positive_float(a.stop_loss,'自定义止损')
 if c.get('tp_override') is not None or c.get('stop_loss_override') is not None:
  c['profiles']=[apply_manual_tp_sl(prof,c.get('tp_override'),c.get('stop_loss_override')) for prof in c['profiles']]
 sums,out=run_backtest(c,print)
 for r in sums:print(r['strategy'],'已知净收益=',round(r['known_net_profit'],4) if r['known_net_profit'] is not None else '未回测','有效局=',r['closed_rounds'],'不确定局=',r['uncertain_rounds'])
 print('结果文件夹:',out)



VIEW_FIELDS=['ts','sample_ms','round_id','target_price','reference_price','spot_price','up_bid','up_ask','down_bid','down_ask']


def read_dataset(path):
 """Read any selected collector database or exported CSV; no fixed script/data path."""
 path=Path(path).expanduser().resolve();rows=[];rounds={};kind='sqlite'
 if path.suffix.lower()=='.csv':
  kind='csv'
  with path.open(encoding='utf-8-sig',newline='') as f:
   for source in csv.DictReader(f):
    if not finite(source.get('ts')):continue
    r={k:float(source[k]) if k!='round_id' and finite(source.get(k)) else source.get(k) if k=='round_id' else None for k in VIEW_FIELDS}
    r['ts']=float(source['ts']);r['round_id']=r.get('round_id') or 'csv-'+str(int(r['ts'])//300*300);rows.append(r)
 else:
  db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=20);db.row_factory=sqlite3.Row
  try:
   names={r['name'] for r in db.execute('PRAGMA table_info(samples)')}
   if 'ts' not in names:raise ValueError('该文件不是采集器数据库：缺少samples.ts')
   columns=','.join('"'+k+'"' if k in names else 'NULL AS "'+k+'"' for k in VIEW_FIELDS)
   db.execute('BEGIN')
   rows=[dict(r) for r in db.execute('SELECT '+columns+' FROM samples ORDER BY ts')]
   if db.execute("SELECT 1 FROM sqlite_master WHERE name='rounds'").fetchone():
    rounds={r['id']:dict(r) for r in db.execute('SELECT * FROM rounds')}
  finally:db.close()
 if not rows:raise ValueError('文件中没有有效的时间序列记录')
 rows.sort(key=lambda r:r['ts'])
 for r in rows:
  if not finite(r['ts']):raise ValueError('数据中有无效时间戳')
  r['_t']=float(r['ts'])
 return dict(path=str(path),kind=kind,rows=rows,rounds=rounds,
             first=rows[0]['_t'],last=rows[-1]['_t']+1,
             dates=sorted({local(r['_t'])[:10] for r in rows}))



def trade_event_marks(trade,events,strategy):
 marks=[];first_side=trade.get('side','');last_side=first_side
 for event in events:
  if event.get('event')=='buy_opposite':last_side=event.get('side',last_side)
 candidates=[]
 if trade.get('entry_time'):candidates.append((trade['entry_time'],'buy',first_side,'买涨' if first_side=='up' else '买跌'))
 if trade.get('exit_time'):
  kind='settlement' if trade.get('reason')=='settlement' else 'sell'
  candidates.append((trade['exit_time'],kind,last_side,'到期结算' if kind=='settlement' else '卖涨' if last_side=='up' else '卖跌'))
 for event in events:
  if event.get('event') in ('buy_opposite','sell_original'):
   kind='buy' if event['event']=='buy_opposite' else 'sell';side=event.get('side','')
   candidates.append((event['time'],kind,side,('换边买' if kind=='buy' else '卖原仓')+('涨' if side=='up' else '跌')))
 for stamp,kind,side,title in candidates:
  t=datetime.strptime(stamp,'%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ).timestamp()
  marks.append(dict(time=t,kind=kind,side=side,round_id=trade['round_id'],title=title,label=strategy+' | '+title+' '+stamp+' | 单局净盈亏 '+str(trade.get('pnl','—'))+' USDT'))
 return marks


class DesktopApp:
 def __init__(self,root):
  import tkinter as tk
  from tkinter import ttk
  self.tk,self.ttk,self.root=tk,ttk,root;root.title('BTC 五分钟历史模拟盘');root.geometry('1280x900');root.minsize(1050,720)
  self.settings=load_config();self.dataset=None;self.start=self.end=0;self.cache={};self.busy=False;self.events=queue.Queue();self.drag=None;self.drop_refs=None;self.backtest_selection={};self.strategy_selector_window=None;self.strategy_selector_body=None
  self.backtest_generation=0;self.backtest_cancel_event=None;self.backtest_pause_event=None;self.backtest_restart_job=None;self.restart_after_dataset_load=False
  saved_folder=str(self.settings.get('strategy_folder','') or '').strip()
  if not saved_folder or not Path(saved_folder).expanduser().is_dir():
   saved_folder=default_strategy_folder()
  self.strategy_folder=tk.StringVar(value=saved_folder)
  self.parallel_backtest_var=tk.BooleanVar(value=bool(self.settings.get('parallel_backtest',True)))
  self.tp_override_var=tk.StringVar(value=self._fmt_opt(self.settings.get('tp_override')))
  self.sl_override_var=tk.StringVar(value=self._fmt_opt(self.settings.get('stop_loss_override')))
  self.backtest_range_start=tk.StringVar(value=self.settings.get('backtest_range_start',''))
  self.backtest_range_end=tk.StringVar(value=self.settings.get('backtest_range_end',''))
  self.bt_start_date=tk.StringVar();self.bt_start_hour=tk.StringVar();self.bt_start_minute=tk.StringVar()
  self.bt_end_date=tk.StringVar();self.bt_end_hour=tk.StringVar();self.bt_end_minute=tk.StringVar()
  self.backtest_start_map={};self.backtest_end_map={};self.backtest_start_values=[];self.backtest_end_values=[]
  self.filename=tk.StringVar(value='拖入采集数据库，或点击“打开数据文件”');self.status=tk.StringVar(value='支持采集器.sqlite/.db与导出的.csv。数据库可回测，CSV用于看曲线。')
  self.period=tk.StringVar(value='单日');self.date=tk.StringVar();self.start_text=tk.StringVar();self.end_text=tk.StringVar()
  self.summary_period=tk.StringVar(value='全部')

  self.strategy=tk.StringVar(value=self.settings['profiles'][0]['name']);self.metrics=tk.StringVar(value='选择数据后即可浏览所有时刻；回测结果会显示在这里。')
  # Modern Quant Desk UI Theme
  style=ttk.Style(root)
  try:style.theme_use('clam')
  except Exception:pass
  BG_APP='#eef2f7';BG_CARD='#ffffff';BORDER_SUB='#d8e1ec';TXT_MAIN='#0f172a';TXT_MUTED='#475569'
  style.configure('.',font=('Microsoft YaHei UI',10),background=BG_APP,foreground=TXT_MAIN)
  style.configure('TFrame',background=BG_APP)
  style.configure('Card.TFrame',background=BG_CARD)
  style.configure('TLabel',background=BG_APP,foreground=TXT_MAIN)
  style.configure('Card.TLabel',background=BG_CARD,foreground=TXT_MAIN)
  style.configure('Muted.TLabel',background=BG_CARD,foreground=TXT_MUTED,font=('Microsoft YaHei UI',9))
  style.configure('TButton',font=('Microsoft YaHei UI',10),padding=(11,5),background='#f1f5f9',foreground=TXT_MAIN,borderwidth=1,relief='flat')
  style.map('TButton',background=[('active','#e2e8f0'),('disabled','#f8fafc')],foreground=[('disabled','#94a3b8')])
  style.configure('Accent.TButton',font=('Microsoft YaHei UI',10,'bold'),padding=(14,6),background='#2563eb',foreground='#ffffff',borderwidth=0)
  style.map('Accent.TButton',background=[('active','#1d4ed8'),('disabled','#93c5fd')],foreground=[('disabled','#eff6ff')])
  style.configure('TCombobox',padding=(6,4),fieldbackground='#ffffff',background='#f1f5f9',bordercolor=BORDER_SUB,arrowcolor='#334155')
  style.configure('Treeview',font=('Microsoft YaHei UI',10),rowheight=28,background='#ffffff',fieldbackground='#ffffff',foreground=TXT_MAIN,borderwidth=0)
  style.configure('Treeview.Heading',font=('Microsoft YaHei UI',10,'bold'),background='#f1f5f9',foreground='#1e293b',padding=(8,7),relief='flat')
  style.map('Treeview',background=[('selected','#dbeafe')],foreground=[('selected','#0f172a')])
  style.configure('Main.TNotebook',background=BG_APP,borderwidth=0,tabmargins=(0,6,0,0))
  style.configure('Main.TNotebook.Tab',font=('Microsoft YaHei UI',10,'bold'),padding=(18,8),background='#e2e8f0',foreground='#475569',borderwidth=0)
  style.map('Main.TNotebook.Tab',foreground=[('selected','#1d4ed8'),('active','#0f172a')],background=[('selected','#ffffff'),('active','#f1f5f9')])
  style.configure('Accent.Horizontal.TProgressbar',troughcolor='#cbd5e1',background='#2563eb',bordercolor='#cbd5e1',lightcolor='#2563eb',darkcolor='#2563eb',thickness=8)
  style.configure('Live.Horizontal.TProgressbar',troughcolor='#1e293b',background='#10b981',bordercolor='#1e293b',lightcolor='#10b981',darkcolor='#10b981',thickness=8)
  style.configure('Real.Horizontal.TProgressbar',troughcolor='#1e293b',background='#10b981',bordercolor='#1e293b',lightcolor='#10b981',darkcolor='#10b981',thickness=8)

  mode_bar=tk.Frame(root,bg='#0f172a',padx=16,pady=10);mode_bar.pack(fill='x')
  brand=tk.Frame(mode_bar,bg='#0f172a');brand.pack(side='left',padx=(0,18))
  tk.Label(brand,text='BTC 5M QUANT',bg='#0f172a',fg='#f8fafc',font=('Segoe UI',13,'bold')).pack(anchor='w')
  tk.Label(brand,text='API v3 · 三盘统一引擎',bg='#0f172a',fg='#64748b',font=('Microsoft YaHei UI',8)).pack(anchor='w')
  self.history_mode_button=tk.Button(mode_bar,text='历史模拟盘',command=lambda:self.show_mode('history'),font=('Microsoft YaHei UI',12,'bold'),padx=22,pady=8,bd=0,relief='flat',cursor='hand2',activebackground='#1d4ed8',activeforeground='white');self.history_mode_button.pack(side='left',padx=(0,8))
  self.live_mode_button=tk.Button(mode_bar,text='实时模拟盘',command=lambda:self.show_mode('live'),font=('Microsoft YaHei UI',12,'bold'),padx=22,pady=8,bd=0,relief='flat',cursor='hand2',activebackground='#0284c7',activeforeground='white');self.live_mode_button.pack(side='left',padx=8)
  self.real_mode_button=tk.Button(mode_bar,text='真实交易盘',command=lambda:self.show_mode('real'),font=('Microsoft YaHei UI',12,'bold'),padx=22,pady=8,bd=0,relief='flat',cursor='hand2',activebackground='#be123c',activeforeground='white');self.real_mode_button.pack(side='left',padx=8)
  tk.Label(mode_bar,text='🔒 真实盘默认锁定 · 密钥仅存 Windows 凭据管理器',bg='#1e293b',fg='#cbd5e1',font=('Microsoft YaHei UI',9),padx=10,pady=5).pack(side='right',padx=4)
  tk.Frame(root,bg='#1e293b',height=1).pack(fill='x')
  self.mode_content=tk.Frame(root,bg=BG_APP);self.mode_content.pack(fill='both',expand=True)
  self.history_host=tk.Frame(self.mode_content,bg=BG_APP);self.live_host=tk.Frame(self.mode_content,bg='#091321');self.real_host=tk.Frame(self.mode_content,bg='#091321')
  outer=ttk.Frame(self.history_host,padding=(12,10,12,8));outer.pack(fill='both',expand=True)

  # Card 1: Data & Time Controls
  card1_wrap=tk.Frame(outer,bg=BG_CARD,highlightthickness=1,highlightbackground=BORDER_SUB,padx=12,pady=8);card1_wrap.pack(fill='x',pady=(0,8))
  bar=ttk.Frame(card1_wrap,style='Card.TFrame');bar.pack(fill='x')
  ttk.Label(bar,text='数据来源',style='Muted.TLabel').pack(side='left')
  ttk.Button(bar,text='打开本地文件',command=self.choose).pack(side='left',padx=(8,4))
  ttk.Label(bar,textvariable=self.filename,style='Card.TLabel').pack(side='left',padx=10)
  ttk.Button(bar,text='刷新当前文件',command=self.reload).pack(side='right')
  controls=ttk.Frame(card1_wrap,style='Card.TFrame');controls.pack(fill='x',pady=(7,6))
  ttk.Label(controls,text='显示范围',style='Muted.TLabel').pack(side='left');self.period_box=ttk.Combobox(controls,textvariable=self.period,values=['全部时间','单日','单局五分钟'],state='readonly',width=11);self.period_box.pack(side='left',padx=(6,4));self.period_box.bind('<<ComboboxSelected>>',self.apply_range)
  ttk.Button(controls,text='回到全部时间',command=self.show_all_time).pack(side='left',padx=4)
  ttk.Label(controls,text='定位日期',style='Muted.TLabel').pack(side='left',padx=(8,0));self.date_box=ttk.Combobox(controls,textvariable=self.date,state='readonly',width=11);self.date_box.pack(side='left',padx=(6,4));self.date_box.bind('<<ComboboxSelected>>',self.date_changed)
  self.previous_round_button=ttk.Button(controls,text='◀ 上一天',command=lambda:self.shift(-1),state='disabled');self.previous_round_button.pack(side='left',padx=3)
  self.next_round_button=ttk.Button(controls,text='下一天 ▶',command=lambda:self.shift(1),state='disabled');self.next_round_button.pack(side='left',padx=3)
  ttk.Label(controls,textvariable=self.start_text,style='Muted.TLabel').pack(side='left',padx=(10,3));ttk.Label(controls,text='—',style='Muted.TLabel').pack(side='left');ttk.Label(controls,textvariable=self.end_text,style='Muted.TLabel').pack(side='left',padx=3)
  range_bar=ttk.Frame(card1_wrap,style='Card.TFrame');range_bar.pack(fill='x')
  ttk.Label(range_bar,text='回测区间',style='Muted.TLabel').pack(side='left')
  ttk.Label(range_bar,text='起',style='Muted.TLabel').pack(side='left',padx=(8,3))
  self.bt_start_date_box=ttk.Combobox(range_bar,textvariable=self.bt_start_date,state='readonly',width=10);self.bt_start_date_box.pack(side='left')
  self.bt_start_hour_box=ttk.Combobox(range_bar,textvariable=self.bt_start_hour,state='readonly',width=3);self.bt_start_hour_box.pack(side='left',padx=2)
  self.bt_start_minute_box=ttk.Combobox(range_bar,textvariable=self.bt_start_minute,state='readonly',width=3);self.bt_start_minute_box.pack(side='left')
  ttk.Label(range_bar,text='至',style='Muted.TLabel').pack(side='left',padx=(8,3))
  self.bt_end_date_box=ttk.Combobox(range_bar,textvariable=self.bt_end_date,state='readonly',width=10);self.bt_end_date_box.pack(side='left')
  self.bt_end_hour_box=ttk.Combobox(range_bar,textvariable=self.bt_end_hour,state='readonly',width=3);self.bt_end_hour_box.pack(side='left',padx=2)
  self.bt_end_minute_box=ttk.Combobox(range_bar,textvariable=self.bt_end_minute,state='readonly',width=3);self.bt_end_minute_box.pack(side='left')
  self.bt_start_date_box.bind('<<ComboboxSelected>>',lambda event:self.boundary_changed('start','date'))
  self.bt_start_hour_box.bind('<<ComboboxSelected>>',lambda event:self.boundary_changed('start','hour'))
  self.bt_start_minute_box.bind('<<ComboboxSelected>>',lambda event:self.boundary_changed('start','minute'))
  self.bt_end_date_box.bind('<<ComboboxSelected>>',lambda event:self.boundary_changed('end','date'))
  self.bt_end_hour_box.bind('<<ComboboxSelected>>',lambda event:self.boundary_changed('end','hour'))
  self.bt_end_minute_box.bind('<<ComboboxSelected>>',lambda event:self.boundary_changed('end','minute'))
  ttk.Button(range_bar,text='应用范围',command=self.apply_backtest_range).pack(side='left',padx=(8,3))
  ttk.Button(range_bar,text='使用当前显示范围',command=self.use_view_as_backtest_range).pack(side='left',padx=3)
  ttk.Button(range_bar,text='全部数据',command=self.clear_backtest_range).pack(side='left',padx=3)
  ttk.Label(range_bar,text='日 / 时 / 5分钟',style='Muted.TLabel').pack(side='left',padx=7)

  # Card 2: Strategy & Backtest Controls
  card2_wrap=tk.Frame(outer,bg=BG_CARD,highlightthickness=1,highlightbackground=BORDER_SUB,padx=12,pady=8);card2_wrap.pack(fill='x',pady=(0,8))
  strategies=ttk.Frame(card2_wrap,style='Card.TFrame');strategies.pack(fill='x',pady=(0,6))
  self.strategy_select_button=ttk.Button(strategies,text='选择策略',command=self.open_strategy_selector,width=40);self.strategy_select_button.pack(side='left',padx=(0,6))
  self.rebuild_backtest_selector(self.settings['profiles'],initial=True)
  ttk.Button(strategies,text='全选策略',command=lambda:self.set_all_backtest_strategies(True)).pack(side='left',padx=3)
  ttk.Button(strategies,text='▶ 回测所选策略',style='Accent.TButton',command=self.backtest).pack(side='left',padx=6)
  self.pause_backtest_button=ttk.Button(strategies,text='暂停回测',command=self.toggle_backtest_pause,state='disabled');self.pause_backtest_button.pack(side='left',padx=3)
  ttk.Checkbutton(strategies,text='多核并行(%d核)'%max(2,min(12,(os.cpu_count() or 4)-1)),variable=self.parallel_backtest_var).pack(side='left',padx=(8,4))
  ttk.Button(strategies,text='📊 实时看盘',command=lambda:self.notebook.select(self.live_rank_tab)).pack(side='left',padx=3)
  ttk.Button(strategies,text='说明',command=self.help).pack(side='right')
  folder_bar=ttk.Frame(card2_wrap,style='Card.TFrame');folder_bar.pack(fill='x')
  ttk.Label(folder_bar,text='策略目录',style='Muted.TLabel').pack(side='left');ttk.Label(folder_bar,textvariable=self.strategy_folder,style='Card.TLabel').pack(side='left',padx=8)
  ttk.Button(folder_bar,text='选择文件夹',command=self.choose_strategy_folder).pack(side='left',padx=4);ttk.Button(folder_bar,text='重新读取策略文件',command=self.reload_strategies).pack(side='left',padx=2)
  tpsl_bar=ttk.Frame(card2_wrap,style='Card.TFrame');tpsl_bar.pack(fill='x',pady=(6,0))
  ttk.Label(tpsl_bar,text='自定义止盈(U)',style='Muted.TLabel').pack(side='left')
  self.tp_override_entry=ttk.Entry(tpsl_bar,textvariable=self.tp_override_var,width=8);self.tp_override_entry.pack(side='left',padx=(6,12))
  ttk.Label(tpsl_bar,text='自定义止损(U)',style='Muted.TLabel').pack(side='left')
  self.sl_override_entry=ttk.Entry(tpsl_bar,textvariable=self.sl_override_var,width=8);self.sl_override_entry.pack(side='left',padx=(6,10))
  ttk.Button(tpsl_bar,text='清空默认',command=lambda:(self.tp_override_var.set(''),self.sl_override_var.set(''))).pack(side='left',padx=2)
  ttk.Label(tpsl_bar,text='留空 = 沿用策略默认（按整仓手续费后净利润计）',style='Muted.TLabel').pack(side='left',padx=8)

  # Metrics Banner + Legend
  metrics_bar=tk.Frame(outer,bg='#f8fafc',highlightthickness=1,highlightbackground='#cbd5e1');metrics_bar.pack(fill='x',pady=(0,6))
  tk.Frame(metrics_bar,bg='#2563eb',width=4).pack(side='left',fill='y')
  metrics_inner=tk.Frame(metrics_bar,bg='#f8fafc',padx=10,pady=6);metrics_inner.pack(side='left',fill='both',expand=True)
  tk.Label(metrics_inner,textvariable=self.metrics,bg='#f8fafc',fg='#0f172a',font=('Microsoft YaHei UI',10,'bold'),justify='left',anchor='w',wraplength=1200).pack(fill='x')
  legend=tk.Frame(metrics_inner,bg='#f8fafc');legend.pack(fill='x',pady=(4,0))
  for text,color in [('▲ 买涨  ■ 卖涨','#2563eb'),('▼ 买跌  ■ 卖跌','#7c3aed'),('◆ 到期结算','#64748b'),('收益图：● 盈利平仓','#059669'),('● 亏损平仓','#e11d48')]:
   tk.Label(legend,text=text,bg='#f8fafc',fg=color,font=('Microsoft YaHei UI',9)).pack(side='left',padx=(0,16))

  # Pack footer BEFORE notebook with side='bottom' so status & progress bar are never clipped.
  footer=tk.Frame(outer,bg='#f8fafc',highlightthickness=1,highlightbackground='#cbd5e1',padx=10,pady=6);footer.pack(side='bottom',fill='x',pady=(6,0))
  status_row=tk.Frame(footer,bg='#f8fafc');status_row.pack(fill='x')
  self.status_label=tk.Label(status_row,textvariable=self.status,bg='#f8fafc',fg='#1e293b',font=('Microsoft YaHei UI',9,'bold'),anchor='w',wraplength=880);self.status_label.pack(side='left',fill='x',expand=True)
  self.progress_text=tk.StringVar(value='就绪')
  tk.Label(status_row,textvariable=self.progress_text,bg='#f8fafc',fg='#475569',font=('Microsoft YaHei UI',9),width=12,anchor='e').pack(side='right',padx=(6,0))
  self.progress_bar=ttk.Progressbar(status_row,style='Accent.Horizontal.TProgressbar',orient='horizontal',length=220,mode='determinate',maximum=100);self.progress_bar.pack(side='right',padx=(10,0))
  self.cursor=tk.StringVar(value='蓝▲买涨/蓝■卖涨；紫▼买跌/紫■卖跌；灰◆结算。全部时间：滚轮缩放、左键拖动；单局五分钟：滚轮或左右按钮切换整局。')
  tk.Label(footer,textvariable=self.cursor,bg='#f8fafc',fg='#475569',font=('Microsoft YaHei UI',9),anchor='w').pack(fill='x',pady=(3,0))

  self.notebook=ttk.Notebook(outer,style='Main.TNotebook');self.notebook.pack(fill='both',expand=True)
  self.chart_tab=ttk.Frame(self.notebook);self.notebook.add(self.chart_tab,text='行情曲线')
  self.build_inapp_tabs()
  self.canvas=tk.Canvas(self.chart_tab,background='#ffffff',highlightthickness=1,highlightbackground=BORDER_SUB);self.canvas.pack(fill='both',expand=True)
  self.canvas.bind('<Configure>',lambda e:self.draw());self.canvas.bind('<Motion>',self.hover);self.canvas.bind('<MouseWheel>',self.wheel)
  self.canvas.bind('<Button-4>',lambda e:self.linux_wheel(e,1));self.canvas.bind('<Button-5>',lambda e:self.linux_wheel(e,-1))
  self.canvas.bind('<ButtonPress-1>',self.drag_start);self.canvas.bind('<B1-Motion>',self.drag_move);self.canvas.bind('<ButtonRelease-1>',self.drag_end)
  self.canvas.bind('<Double-1>',self.open_clicked_round)
  from live_simulator import LiveSimulationPanel
  self.live_panel=LiveSimulationPanel(self.live_host,tk,ttk,dict(
   profiles=lambda:self.settings['profiles'],reload=lambda:self.reload_strategies(quiet=False),runtime=self.live_runtime,
   history_db=lambda:self.dataset['path'] if self.dataset and self.dataset.get('kind')=='sqlite' else self.settings.get('database',''),
   config_paths=lambda:[ROOT/'config.py',ROOT/'BTC'/'config.py',Path.cwd()/'config.py',ROOT.parent/'config.py',ROOT.parent/'btc_recorder_v2'/'config.py'],
   risk_path=lambda:USER_DIR/'live_daily_risk.json',report_path=lambda:USER_DIR/'live_last_report.json'))
  from real_trader import RealTradingPanel
  self.real_panel=RealTradingPanel(self.real_host,tk,ttk,dict(
   profiles=lambda:self.settings['profiles'],runtime=self.live_runtime,
   history_db=lambda:self.dataset['path'] if self.dataset and self.dataset.get('kind')=='sqlite' else self.settings.get('database',''),
   config_path=lambda:USER_DIR/'real_trading.json',ledger_path=lambda:default_data_root()/'真实盘账本'/'real_trading.sqlite',
   log_dir=lambda:default_data_root()/'真实交易日志'))
  self.show_mode('history')
  self.install_drop();root.after(100,self.poll);root.after(150,lambda:self.reload_strategies(quiet=True))
  root.after(250,self.load_default_database)
  root.protocol('WM_DELETE_WINDOW',self.close)

 def show_mode(self,mode):
  self.history_host.pack_forget();self.live_host.pack_forget();self.real_host.pack_forget()
  inactive='#1e293b';inactive_fg='#94a3b8'
  if mode=='real':
   self.real_host.pack(fill='both',expand=True);self.root.title('BTC 五分钟真实交易盘 · API v3')
   self.real_mode_button.configure(bg='#e11d48',fg='white');self.live_mode_button.configure(bg=inactive,fg=inactive_fg);self.history_mode_button.configure(bg=inactive,fg=inactive_fg)
   if not self.busy:self.reload_strategies(quiet=True)
   if hasattr(self,'real_panel'):self.real_panel.refresh_profiles()
  elif mode=='live':
   self.live_host.pack(fill='both',expand=True);self.root.title('BTC 五分钟实时模拟盘 · API v3')
   self.live_mode_button.configure(bg='#0284c7',fg='white');self.history_mode_button.configure(bg=inactive,fg=inactive_fg);self.real_mode_button.configure(bg=inactive,fg=inactive_fg)
   if not self.busy:self.reload_strategies(quiet=True)
   if hasattr(self,'live_panel'):self.live_panel.refresh_profiles()
  else:
   self.history_host.pack(fill='both',expand=True);self.root.title('BTC 五分钟历史模拟盘 · API v3')
   self.history_mode_button.configure(bg='#2563eb',fg='white');self.live_mode_button.configure(bg=inactive,fg=inactive_fg);self.real_mode_button.configure(bg=inactive,fg=inactive_fg)

 def live_runtime(self,name):
  profile=next(p for p in self.settings['profiles'] if p['name']==name)
  return dict(profile=copy.deepcopy(profile),decide=STRATEGY_SIGNALS[name],exit=STRATEGY_EXITS.get(name),sizer=STRATEGY_SIZERS.get(name),
              safety=SAFETY_MODULE,settings=copy.deepcopy(self.settings))

 def help(self):
  from tkinter import messagebox
  messagebox.showinfo('使用说明','1. 点击“打开本地文件”读取任意SQLite/CSV。树莓派采集数据会通过可靠增量通道自动写入主机的 E:\\预测数据\\BTC五分钟_当前长期数据.sqlite，本软件只读取本地文件。\n2. 数据文件可以放在任何位置，也可直接拖入窗口。若窗口以管理员权限运行，普通资源管理器可能不能向其拖放。\n3. 行情显示支持全部时间、单日和单局五分钟。全部时间与单日模式可用滚轮围绕鼠标缩放、按住左键拖动平移；双击行情进入对应一局。\n4. 图一：参考价绿、现货灰、目标线黄虚线；图二：涨绿跌红，买入实线、卖出虚线；图三：所选策略累计已知净收益。\n5. 点击顶部“策略”按钮打开常驻选择窗口，可连续勾选多个策略；最后点击的策略用于当前查看，回测只运行勾选项目。窗口内和顶部都可一键全选。\n6. 内部统一采用300秒采样覆盖、目标价和最终价齐全的局；缺失时刻禁止交易，不倒填当时未知的目标价。\n7. 数据断线不填造；不确定局单列，不算成盈利。CSV缺少完整盘口，只能看曲线。\n\n'+HELP)

 def backtest_active(self):
  return self.backtest_cancel_event is not None

 def cancel_backtest(self,reason):
  if not self.backtest_active():return False
  self.backtest_cancel_event.set();self.backtest_pause_event.clear();self.backtest_generation+=1
  self.backtest_cancel_event=self.backtest_pause_event=None;self.busy=False
  self.pause_backtest_button.configure(state='disabled',text='暂停回测')
  self.status.set('已停止当前回测：'+reason+'；将按最新条件从头计算。')
  return True

 def schedule_backtest_restart(self,delay=350):
  if self.backtest_restart_job is not None:
   try:self.root.after_cancel(self.backtest_restart_job)
   except Exception:pass
  self.backtest_restart_job=self.root.after(delay,self.restart_backtest)

 def restart_backtest(self):
  self.backtest_restart_job=None
  if not self.busy and self.dataset and self.dataset.get('kind')=='sqlite' and self.selected_backtest_names():self.backtest()

 def toggle_backtest_pause(self):
  if not self.backtest_active():return
  if self.backtest_pause_event.is_set():
   self.backtest_pause_event.clear();self.pause_backtest_button.configure(text='暂停回测');self.status.set('继续回测…')
  else:
   self.backtest_pause_event.set();self.pause_backtest_button.configure(text='继续回测');self.status.set('回测已暂停；实时盘继续独立运行。')

 def choose(self):
  from tkinter import filedialog
  path=filedialog.askopenfilename(filetypes=[('BTC采集数据','*.sqlite *.db *.sqlite3 *.csv'),('所有文件','*.*')])
  if path:self.load(path)

 def reload(self):
  if self.dataset:self.load(self.dataset['path'])

 def load_default_database(self):
  path=str(self.settings.get('database','')).strip()
  if path and Path(path).is_file() and not self.busy:self.load(path)

 def set_progress(self,state,message=None,value=None):
  if message is not None:self.status.set(message)
  if not hasattr(self,'progress_bar'):return
  if state=='indeterminate':
   self.progress_bar.configure(mode='indeterminate');self.progress_bar.start(12)
   self.progress_text.set('处理中…');self.status_label.configure(fg='#1d4ed8')
  elif state=='determinate':
   self.progress_bar.stop();self.progress_bar.configure(mode='determinate')
   pct=max(0.0,min(100.0,float(value or 0.0)))
   self.progress_bar['value']=pct;self.progress_text.set('%.0f%%'%pct);self.status_label.configure(fg='#1d4ed8')
  elif state=='done':
   self.progress_bar.stop();self.progress_bar.configure(mode='determinate');self.progress_bar['value']=100
   self.progress_text.set('✓ 已完成');self.status_label.configure(fg='#059669')
  elif state=='error':
   self.progress_bar.stop();self.progress_bar.configure(mode='determinate');self.progress_bar['value']=0
   self.progress_text.set('✗ 失败');self.status_label.configure(fg='#dc2626')
  else:
   self.progress_bar.stop();self.progress_bar.configure(mode='determinate');self.progress_bar['value']=0
   self.progress_text.set('就绪');self.status_label.configure(fg='#1e293b')

 def load(self,path):
  restart=self.cancel_backtest('数据文件已刷新')
  if self.busy:return
  if restart:self.restart_after_dataset_load=True
  self.busy=True;self.set_progress('indeterminate','正在读取/刷新数据文件和时间范围…')
  def worker():
   try:self.events.put(('loaded',read_dataset(path)))
   except Exception as e:self.events.put(('error',_fmt_err(e)))
  threading.Thread(target=worker,daemon=True).start()

 def poll(self):
  try:
   while True:
    action,data=self.events.get_nowait()
    if action=='loaded':
     self.busy=False;self.dataset=data;self.plot_times=[r['_t'] for r in data['rows']];self.cache={};self.filename.set(data['path']);self.date_box['values']=data['dates']
     if data['kind']=='sqlite':self.settings['database']=data['path'];self.save_settings()
     self.set_progress('done','✓ 文件加载成功｜%s 至 %s（北京时间）｜%s条采样｜%s个日期｜%s'%(local(data['first']),local(data['last']),len(data['rows']),len(data['dates']),'CSV仅看图' if data['kind']=='csv' else '数据库可回测'))
     self.refresh_backtest_range_choices()
     self.show_day(data['dates'][-1])
     self.metrics.set('文件已识别；选择策略后点击回测，或直接浏览曲线。')
     if self.restart_after_dataset_load:
      self.restart_after_dataset_load=False;self.schedule_backtest_restart(50)
    elif action=='progress':self.status.set(data)
    elif action=='backtested':
     self.busy=False;summary,out,trades,key,profiles=data
     for p in profiles:
      self.cache[p['name']]=dict(summary=next(s for s in summary if s['strategy']==p['name']),trades=[t for t in trades if t['strategy']==p['name']],output=out,key=key)
     self.show_result();self.set_progress('done','✓ 回测完成，报告保存在 '+str(out))
    elif action=='error':
     from tkinter import messagebox
     self.busy=False;self.restart_after_dataset_load=False;self.set_progress('error','失败：'+data);messagebox.showerror('无法完成',data)
  except queue.Empty:pass
  self.root.after(100,self.poll)

 def parse_time(self,text):return datetime.strptime(text.strip(),'%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ).timestamp()
 def sync_times(self):
  self.start_text.set(local(self.start));self.end_text.set(local(self.end))
  if hasattr(self,'previous_round_button'):
   mode=self.period.get()
   if self.dataset is not None and mode=='单局五分钟':
    first=int(self.dataset['first'])//300*300;last=int(self.dataset['last']-1)//300*300
    self.previous_round_button.configure(text='◀ 上一局',state='normal' if self.start>first else 'disabled')
    self.next_round_button.configure(text='下一局 ▶',state='normal' if self.start<last else 'disabled')
   elif self.dataset is not None and mode=='单日':
    dates=self.dataset.get('dates',[]);cur=self.date.get()
    if cur in dates:
     idx=dates.index(cur);has_prev=idx>0;has_next=idx<len(dates)-1
    else:
     has_prev=any(d<cur for d in dates);has_next=any(d>cur for d in dates)
    self.previous_round_button.configure(text='◀ 上一天',state='normal' if has_prev else 'disabled')
    self.next_round_button.configure(text='下一天 ▶',state='normal' if has_next else 'disabled')
   else:
    self.previous_round_button.configure(text='◀ 上一局',state='disabled')
    self.next_round_button.configure(text='下一局 ▶',state='disabled')
 def show_all_time(self):
  if not self.dataset:return
  self.period.set('全部时间');self.start=self.dataset['first'];self.end=self.dataset['last'];self.sync_times();self.show_result()
 def show_single_round(self,anchor):
  if not self.dataset:return
  first=int(self.dataset['first'])//300*300;last=int(self.dataset['last']-1)//300*300
  self.start=max(first,min(last,int(anchor)//300*300));self.end=self.start+300
  self.period.set('单局五分钟');self.sync_times();self.show_result()
 def show_day(self,date_text=None):
  if not self.dataset:return
  date_text=(date_text or self.date.get()).strip()
  try:day_start=datetime.strptime(date_text,'%Y-%m-%d').replace(tzinfo=TZ).timestamp()
  except ValueError:return
  start=max(self.dataset['first'],day_start);end=min(self.dataset['last'],day_start+86400)
  if end<=start:return
  self.date.set(date_text);self.period.set('单日');self.start,self.end=start,end;self.sync_times();self.show_result()
 def apply_range(self,event=None):
  if not self.dataset:return
  if self.period.get()=='全部时间':self.show_all_time()
  elif self.period.get()=='单日':self.show_day()
  else:self.show_single_round(self.start)
 def date_changed(self,event=None):
  if not self.dataset:return
  self.show_day(self.date.get())
 def shift(self,direction):
  if not self.dataset:return
  mode=self.period.get()
  if mode=='单局五分钟':
   self.show_single_round(self.start+300*direction)
  elif mode=='单日':
   dates=self.dataset.get('dates',[]);cur=self.date.get()
   if cur in dates:
    target=dates.index(cur)+direction
    if 0<=target<len(dates):self.show_day(dates[target])
   else:
    candidates=[d for d in dates if (d<cur if direction<0 else d>cur)]
    if candidates:self.show_day(candidates[-1] if direction<0 else candidates[0])
 def view_bounds(self):
  if not self.dataset:return 0,1
  if self.period.get()=='单日':
   try:day_start=datetime.strptime(self.date.get(),'%Y-%m-%d').replace(tzinfo=TZ).timestamp()
   except ValueError:return self.dataset['first'],self.dataset['last']
   return max(self.dataset['first'],day_start),min(self.dataset['last'],day_start+86400)
  return self.dataset['first'],self.dataset['last']
 def clamp_view(self,start,end):
  first,last=self.view_bounds();total=max(1,last-first);span=min(total,max(1,end-start))
  start=max(first,min(last-span,start));return start,start+span
 def zoom(self,factor,x):
  if not self.dataset or self.period.get() not in ('全部时间','单日'):return
  first,last=self.view_bounds();left=78;usable=max(1,self.canvas.winfo_width()-100);part=max(0,min(1,(x-left)/usable));span=max(1,self.end-self.start);total=max(1,last-first)
  new=max(min(5,total),min(total,span*factor));anchor=self.start+part*span;self.start,self.end=self.clamp_view(anchor-part*new,anchor+(1-part)*new)
  self.sync_times();self.draw()
 def wheel(self,e):
  if self.period.get()=='单局五分钟':self.shift(-1 if e.delta>0 else 1)
  else:self.zoom(.75 if e.delta>0 else 1.3,e.x)
 def linux_wheel(self,e,direction):
  if self.period.get()=='单局五分钟':self.shift(-1 if direction>0 else 1)
  else:self.zoom(.75 if direction>0 else 1.3,e.x)
 def drag_start(self,e):
  if self.dataset and self.period.get() in ('全部时间','单日'):self.drag=(e.x,self.start,self.end)
 def drag_move(self,e):
  if self.drag and self.dataset and self.period.get() in ('全部时间','单日'):
   x,a,b=self.drag;delta=(e.x-x)/max(1,self.canvas.winfo_width()-100)*(b-a);self.start,self.end=self.clamp_view(a-delta,b-delta);self.sync_times();self.draw()
 def drag_end(self,e):
  if self.drag:
   self.drag=None;self.show_result()
 def open_clicked_round(self,e):
  if not self.dataset:return
  t=self.start+(e.x-78)/max(1,self.canvas.winfo_width()-100)*(self.end-self.start)
  self.show_single_round(t)

 def refresh_backtest_range_choices(self):
  starts=[];ends=[]
  if self.dataset and self.dataset.get('kind')=='sqlite':
   recorded={row.get('round_id') for row in self.dataset['rows'] if row.get('round_id')}
   valid=[r for rid,r in self.dataset.get('rounds',{}).items() if rid in recorded and finite(r.get('start')) and finite(r.get('end')) and abs(float(r['end'])-float(r['start'])-300)<=2]
   starts=sorted({datetime.fromtimestamp(float(r['start']),TZ).strftime('%Y-%m-%d %H:%M') for r in valid})
   ends=sorted({datetime.fromtimestamp(float(r['end']),TZ).strftime('%Y-%m-%d %H:%M') for r in valid})
  def make_map(values):
   result={}
   for text in values:
    day,clock=text.split();hour,minute=clock.split(':')
    result.setdefault(day,{}).setdefault(hour,[]).append(minute)
   return result
  self.backtest_start_values=starts;self.backtest_end_values=ends
  self.backtest_start_map=make_map(starts);self.backtest_end_map=make_map(ends)
  self.set_boundary_selection('start',self.backtest_range_start.get() if self.backtest_range_start.get() in starts else (starts[0] if starts else ''))
  self.set_boundary_selection('end',self.backtest_range_end.get() if self.backtest_range_end.get() in ends else (ends[-1] if ends else ''))

 def set_boundary_selection(self,kind,text):
  mapping=self.backtest_start_map if kind=='start' else self.backtest_end_map
  date_var=getattr(self,'bt_'+kind+'_date');hour_var=getattr(self,'bt_'+kind+'_hour');minute_var=getattr(self,'bt_'+kind+'_minute')
  date_box=getattr(self,'bt_'+kind+'_date_box');hour_box=getattr(self,'bt_'+kind+'_hour_box');minute_box=getattr(self,'bt_'+kind+'_minute_box')
  date_box['values']=sorted(mapping)
  if not text or ' ' not in text:
   date_var.set('');hour_var.set('');minute_var.set('');hour_box['values']=();minute_box['values']=();
   (self.backtest_range_start if kind=='start' else self.backtest_range_end).set('');return
  day,clock=text.split();hour,minute=clock.split(':')
  if day not in mapping:day=sorted(mapping)[0 if kind=='start' else -1]
  hours=sorted(mapping[day]);hour=hour if hour in hours else hours[0 if kind=='start' else -1]
  minutes=sorted(set(mapping[day][hour]));minute=minute if minute in minutes else minutes[0 if kind=='start' else -1]
  date_var.set(day);date_box['values']=sorted(mapping);hour_var.set(hour);hour_box['values']=hours;minute_var.set(minute);minute_box['values']=minutes
  (self.backtest_range_start if kind=='start' else self.backtest_range_end).set('%s %s:%s'%(day,hour,minute))

 def boundary_changed(self,kind,level):
  mapping=self.backtest_start_map if kind=='start' else self.backtest_end_map
  date_var=getattr(self,'bt_'+kind+'_date');hour_var=getattr(self,'bt_'+kind+'_hour');minute_var=getattr(self,'bt_'+kind+'_minute')
  hour_box=getattr(self,'bt_'+kind+'_hour_box');minute_box=getattr(self,'bt_'+kind+'_minute_box')
  day=date_var.get()
  if day not in mapping:return
  hours=sorted(mapping[day]);hour=hour_var.get()
  if level=='date' or hour not in hours:hour=hours[0 if kind=='start' else -1];hour_var.set(hour)
  hour_box['values']=hours
  minutes=sorted(set(mapping[day][hour]));minute=minute_var.get()
  if level in ('date','hour') or minute not in minutes:minute=minutes[0 if kind=='start' else -1];minute_var.set(minute)
  minute_box['values']=minutes
  (self.backtest_range_start if kind=='start' else self.backtest_range_end).set('%s %s:%s'%(day,hour,minute))
  self.backtest_range_choice_changed()

 def backtest_range_choice_changed(self):
  try:self.parse_backtest_range()
  except ValueError:
   self.status.set('请选择一个晚于起点的结束边界。');return
  self.apply_backtest_range()

 def parse_backtest_range(self):
  start_text=self.backtest_range_start.get().strip();end_text=self.backtest_range_end.get().strip()
  if not start_text and not end_text:return None,None
  if not start_text or not end_text:raise ValueError('起始和结束时间必须同时填写。')
  try:
   start=datetime.strptime(start_text,'%Y-%m-%d %H:%M').replace(tzinfo=TZ)
   end=datetime.strptime(end_text,'%Y-%m-%d %H:%M').replace(tzinfo=TZ)
  except ValueError as error:raise ValueError('时间格式必须是 YYYY-MM-DD HH:MM。') from error
  if start.minute%5 or end.minute%5 or start.second or end.second:raise ValueError('起始和结束必须落在整五分钟边界，例如 10:00、10:05、10:10。')
  if end<=start:raise ValueError('结束边界必须晚于起始边界。')
  return start.timestamp(),end.timestamp()

 def apply_backtest_range(self):
  from tkinter import messagebox
  try:start,end=self.parse_backtest_range()
  except ValueError as error:messagebox.showerror('回测时间段无效',str(error));return False
  if start is not None:
   self.backtest_range_start.set(datetime.fromtimestamp(start,TZ).strftime('%Y-%m-%d %H:%M'))
   self.backtest_range_end.set(datetime.fromtimestamp(end,TZ).strftime('%Y-%m-%d %H:%M'))
  self.settings['backtest_range_start']=self.backtest_range_start.get().strip();self.settings['backtest_range_end']=self.backtest_range_end.get().strip();self.save_settings()
  restart=self.cancel_backtest('回测时间段已改变');self.cache={};self.refresh_inapp();self.show_result()
  if restart:self.schedule_backtest_restart(50)
  label='全部完整五分钟局' if start is None else '%s 至 %s（结束不包含）'%(self.backtest_range_start.get(),self.backtest_range_end.get())
  self.status.set('已应用回测范围：'+label)
  return True

 def use_view_as_backtest_range(self):
  from tkinter import messagebox
  if not self.dataset:return
  starts=self.backtest_start_values;ends=self.backtest_end_values
  start_choices=[text for text in starts if datetime.strptime(text,'%Y-%m-%d %H:%M').replace(tzinfo=TZ).timestamp()>=self.start]
  end_choices=[text for text in ends if datetime.strptime(text,'%Y-%m-%d %H:%M').replace(tzinfo=TZ).timestamp()<=self.end]
  if not start_choices or not end_choices:
   messagebox.showinfo('显示范围不足','当前显示范围内没有一个完整的五分钟区间。');return
  self.set_boundary_selection('start',start_choices[0]);self.set_boundary_selection('end',end_choices[-1])
  try:start,end=self.parse_backtest_range()
  except ValueError:
   messagebox.showinfo('显示范围不足','当前显示范围内没有一个完整的五分钟区间。');return
  self.apply_backtest_range()

 def clear_backtest_range(self):
  starts=self.backtest_start_values;ends=self.backtest_end_values
  self.set_boundary_selection('start',starts[0] if starts else '');self.set_boundary_selection('end',ends[-1] if ends else '');self.apply_backtest_range()

 @staticmethod
 def _fmt_opt(val):
  return '' if val is None else ('%g'%float(val))

 def key(self,p):
  base=dict(p);base.pop('_manual_tp',None);base.pop('_manual_stop_loss',None)
  if self.settings.get('tp_override') is not None:base['tp']=float(self.settings['tp_override'])
  if self.settings.get('stop_loss_override') is not None:base['stop_loss']=float(self.settings['stop_loss_override'])
  return (self.dataset['path'] if self.dataset else '',self.backtest_range_start.get().strip(),self.backtest_range_end.get().strip(),self.settings.get('coverage_mode','strict'),self.settings.get('_safety_sha256'),json.dumps(base,sort_keys=True))

 def _result_matches(self,name,result):
  if not result:return False
  cur_db=self.dataset['path'] if self.dataset else ''
  if result.get('dataset_path') and cur_db and result.get('dataset_path')!=cur_db:return False
  p=next((p for p in self.settings['profiles'] if p['name']==name),None)
  if p is None:p=result.get('profile')
  return bool(p and result.get('key')==self.key(p)) or bool(result.get('dataset_path')==cur_db and cur_db)

 def coverage_rows(self,result):
  path=result['output']/'round_coverage.csv';key=str(path)
  if not hasattr(self,'_coverage_cache'):self._coverage_cache={}
  if key not in self._coverage_cache:
   try:
    with path.open(encoding='utf-8-sig',newline='') as f:self._coverage_cache[key]=list(csv.DictReader(f))
   except OSError:self._coverage_cache[key]=[]
  return self._coverage_cache[key]

 def update_summary_periods(self):
  if not hasattr(self,'summary_period_box'):return
  dates=set()
  for name,result in self.cache.items():
   if not self._result_matches(name,result):continue
   dates.update(r.get('start','')[:10] for r in self.coverage_rows(result) if len(r.get('start',''))>=10)
  values=['全部']+sorted(dates)
  self.summary_period_box['values']=values
  if self.summary_period.get() not in values:self.summary_period.set('全部')

 def summary_period_changed(self,event=None):
  self.show_result()

 def export_backtest_data(self):
  from tkinter import filedialog,messagebox
  valid=[]
  for name,result in self.cache.items():
   if not self._result_matches(name,result):continue
   profile=next((p for p in self.settings['profiles'] if p['name']==name),None) or result.get('profile')
   if profile:valid.append((name,profile,result))
  if not valid:
   messagebox.showinfo('没有可导出的结果','请先完成一次回测。');return
  desktop=Path.home()/'Desktop'
  if not desktop.is_dir():desktop=Path.home()
  filename='策略回测数据_'+datetime.now().strftime('%Y%m%d_%H%M%S')+'.zip'
  destination=filedialog.asksaveasfilename(title='导出回测数据',initialdir=str(desktop),initialfile=filename,
   defaultextension='.zip',filetypes=[('ZIP压缩包','*.zip')])
  if not destination:return
  period=self.summary_period.get() or '全部';summary_rows=[]
  for name,profile,result in valid:
   row=dict(self.summary_for_result(result));row.update(strategy=name,period=period);summary_rows.append(row)
  output_dirs=[]
  for _,_,result in valid:
   folder=Path(result['output'])
   if folder not in output_dirs:output_dirs.append(folder)
  strategy_files=[]
  for _,profile,_ in valid:
   source=profile.get('_source_file')
   if source:strategy_files.append(Path(source))
  folder=Path(self.strategy_folder.get()).expanduser()
  for name in ('_STRATEGY_API.md','_template_v2.py'):
   if (folder/name).is_file():strategy_files.append(folder/name)
  manifest=dict(exported_at=datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S %z'),
   data_source=self.dataset['path'] if self.dataset else self.settings.get('database',''),database_included=False,
   displayed_summary_period=period,backtest_range_start=self.backtest_range_start.get().strip(),
   backtest_range_end=self.backtest_range_end.get().strip(),strategies=[name for name,_,_ in valid],
   result_folders=[str(path) for path in output_dirs])
  if hasattr(self,'export_backtest_button'):self.export_backtest_button.configure(state='disabled')
  self.status.set('正在导出回测数据到：'+str(destination))
  def worker():
   try:
    write_backtest_export(destination,output_dirs,strategy_files,summary_rows,manifest)
    self.events.put(('export_done',str(destination)))
   except Exception as error:self.events.put(('export_error',_fmt_err(error)))
  threading.Thread(target=worker,daemon=True).start()

 def summary_for_result(self,result):
  day=self.summary_period.get() if hasattr(self,'summary_period') else '全部'
  if not day or day=='全部':return result['summary']
  coverage=[r for r in self.coverage_rows(result) if r.get('start','')[:10]==day]
  trades=[t for t in result['trades'] if t.get('start','')[:10]==day]
  valid=[t for t in trades if t.get('status') in ('closed','closed_with_gap')]
  uncertain=[t for t in trades if t.get('status') in ('unresolved','closed_with_gap')]
  pnls=[]
  for trade in valid:
   try:pnls.append(float(trade['pnl']))
   except (TypeError,ValueError):pass
  equity=peak=drawdown=0.0
  for value in pnls:
   equity+=value;peak=max(peak,equity);drawdown=max(drawdown,peak-equity)
  risk_status='正常';liquidation_time='';liquidation_loss=None
  limit=(self.settings.get('_safety_limits') or {}).get('max_daily_loss_usdt')
  if finite(limit):
   running=0.0
   for trade in valid:
    try:running+=float(trade['pnl'])
    except (TypeError,ValueError):continue
    if running<=-float(limit)+1e-9:
     risk_status='单日爆仓';liquidation_time=trade.get('exit_time') or trade.get('start','');liquidation_loss=-running;break
  complete=sum(str(r.get('complete','')).lower() in ('true','1') for r in coverage)
  strict=sum(str(r.get('strict_complete','')).lower() in ('true','1') for r in coverage)
  window=sum(str(r.get('window_complete','')).lower() in ('true','1') for r in coverage)
  return dict(result['summary'],risk_status=risk_status,liquidation_day=day,
   liquidation_time=liquidation_time,liquidation_loss=liquidation_loss,
   strict_complete_rounds=strict,window_complete_rounds=window,
   eligible_complete_rounds=complete,excluded_incomplete_rounds=len(coverage)-complete,
   known_net_profit=sum(pnls) if complete else None,closed_rounds=len(valid),
   winning_rounds=sum(v>0 for v in pnls),losing_rounds=sum(v<0 for v in pnls),
   uncertain_rounds=len(uncertain),max_realized_drawdown=drawdown,
   no_entry_rounds=sum(t.get('status')=='no_entry' for t in trades))

 def show_result(self):
  if hasattr(self,'strategy_select_button'):self.update_backtest_selection_label()
  self.update_summary_periods()
  p=next((p for p in self.settings['profiles'] if p['name']==self.strategy.get()),None)
  result=self.cache.get(p['name']) if p else None
  if result and self._result_matches(p['name'],result):
   s=self.summary_for_result(result);money='未回测' if s['known_net_profit'] is None else '%.4f USDT'%s['known_net_profit']
   risk=('单日爆仓：%s，单日损失 %.4f USDT'%(s.get('liquidation_time',''),s.get('liquidation_loss') or 0)) if s.get('risk_status')=='单日爆仓' else '正常'
   period='全部日期' if self.summary_period.get()=='全部' else self.summary_period.get()
   self.metrics.set('%s｜严格完整 %s局 / 时间覆盖完整 %s局｜本规则纳入 %s局、排除 %s局｜净收益 %s｜有效平仓 %s局｜盈利 %s / 亏损 %s｜不确定 %s局｜风控 %s'%(period,s['strict_complete_rounds'],s['window_complete_rounds'],s['eligible_complete_rounds'],s['excluded_incomplete_rounds'],money,s['closed_rounds'],s['winning_rounds'],s['losing_rounds'],s['uncertain_rounds'],risk))
  elif p:self.metrics.set(p['name']+'｜当前参数尚未回测全部完整局。图中可先查看价格与盘口报价。')
  self.draw()
  self.refresh_inapp()

 def choose_strategy_folder(self):
  from tkinter import filedialog
  if self.busy and not self.backtest_active():return
  folder=filedialog.askdirectory(title='选择包含策略.py文件的文件夹')
  if folder:self.strategy_folder.set(folder);self.reload_strategies()

 def rebuild_backtest_selector(self,profiles,initial=False):
  names=[p['name'] for p in profiles]
  if hasattr(self,'trade_strategy_box'):self.refresh_trade_strategy_box()
  if initial:
   configured=self.settings.get('backtest_selected')
   selected=set(names if configured is None else configured)
  else:
   old_names=set(self.backtest_selection)
   selected={name for name,var in self.backtest_selection.items() if var.get()}
   if old_names and selected==old_names:selected=set(names)
  self.backtest_selection={}
  for name in names:
   variable=self.tk.BooleanVar(master=self.root,value=name in selected)
   self.backtest_selection[name]=variable
  self.update_backtest_selection_label()
  if self.strategy_selector_window is not None and self.strategy_selector_window.winfo_exists():self.populate_strategy_selector()

 def open_strategy_selector(self):
  if self.strategy_selector_window is not None and self.strategy_selector_window.winfo_exists():
   self.strategy_selector_window.lift();self.strategy_selector_window.focus_force();return
  self._sel_series_filter='全部系列'
  self._sel_cat_filter='全部类型'
  window=self.tk.Toplevel(self.root);self.strategy_selector_window=window
  window.title('选择策略（按系列 / 按类型筛选勾选）');window.transient(self.root);window.geometry('640x640');window.minsize(540,480)
  window.protocol('WM_DELETE_WINDOW',self.close_strategy_selector)
  self.ttk.Label(window,text='先按系列或按类型筛选，再逐个勾选或“全选当前”；切换筛选条件会保留已勾选项。',padding=(12,10,12,4)).pack(fill='x')
  self.selector_quick_frame=self.ttk.Frame(window,padding=(12,2,12,6));self.selector_quick_frame.pack(fill='x')
  list_wrap=self.ttk.Frame(window,padding=(12,2,12,6));list_wrap.pack(fill='both',expand=True)
  canvas=self.tk.Canvas(list_wrap,bg='#ffffff',highlightthickness=1,highlightbackground='#cbd5e1')
  vbar=self.ttk.Scrollbar(list_wrap,orient='vertical',command=canvas.yview)
  self.strategy_selector_body=self.ttk.Frame(canvas,padding=(8,6,8,6))
  self.strategy_selector_body.bind('<Configure>',lambda _e:canvas.configure(scrollregion=canvas.bbox('all')))
  cwin=canvas.create_window((0,0),window=self.strategy_selector_body,anchor='nw')
  canvas.bind('<Configure>',lambda e:canvas.itemconfigure(cwin,width=e.width))
  canvas.configure(yscrollcommand=vbar.set);canvas.pack(side='left',fill='both',expand=True);vbar.pack(side='right',fill='y')
  def _wheel(e):canvas.yview_scroll(int(-1*(e.delta/120)),'units')
  canvas.bind('<MouseWheel>',_wheel);self.strategy_selector_body.bind('<MouseWheel>',_wheel)
  self._selector_wheel=_wheel;self._selector_canvas=canvas
  buttons=self.ttk.Frame(window,padding=(12,4,12,12));buttons.pack(fill='x')
  self.ttk.Button(buttons,text='全选当前',command=lambda:self.set_visible_backtest_strategies(True)).pack(side='left')
  self.ttk.Button(buttons,text='取消当前',command=lambda:self.set_visible_backtest_strategies(False)).pack(side='left',padx=4)
  self.ttk.Button(buttons,text='清空全部',command=lambda:self.set_all_backtest_strategies(False)).pack(side='left',padx=4)
  self.selector_count_var=self.tk.StringVar(value='')
  self.ttk.Label(buttons,textvariable=self.selector_count_var).pack(side='left',padx=10)
  self.ttk.Button(buttons,text='完成',command=self.close_strategy_selector).pack(side='right')
  self.populate_strategy_selector();window.update_idletasks()
  x=self.root.winfo_rootx()+max(20,(self.root.winfo_width()-window.winfo_reqwidth())//2);y=self.root.winfo_rooty()+60
  window.geometry('+%d+%d'%(x,y));window.focus_force()

 def set_backtest_filter(self,series_filter=None,cat_filter=None):
  if series_filter is not None:self._sel_series_filter=series_filter
  if cat_filter is not None:self._sel_cat_filter=cat_filter
  self.populate_strategy_selector()
  if hasattr(self,'_selector_canvas') and self._selector_canvas is not None:
   self._selector_canvas.yview_moveto(0)

 def visible_backtest_names(self):
  profiles=self.settings.get('profiles',[])
  s_f=getattr(self,'_sel_series_filter','全部系列')
  c_f=getattr(self,'_sel_cat_filter','全部类型')
  return [p['name'] for p in filter_profiles(profiles,s_f,c_f) if p['name'] in self.backtest_selection]

 def set_visible_backtest_strategies(self,value):
  for name in self.visible_backtest_names():
   self.backtest_selection[name].set(bool(value))
  self.backtest_selection_changed()

 def populate_strategy_selector(self):
  if self.strategy_selector_body is None:return
  profiles=self.settings.get('profiles',[])
  meta_by_name={p['name']:classify_strategy(p) for p in profiles}
  s_f=getattr(self,'_sel_series_filter','全部系列')
  c_f=getattr(self,'_sel_cat_filter','全部类型')
  if hasattr(self,'selector_quick_frame') and self.selector_quick_frame is not None:
   for child in self.selector_quick_frame.winfo_children():child.destroy()
   row_series=self.ttk.Frame(self.selector_quick_frame);row_series.pack(fill='x',pady=(0,4))
   self.ttk.Label(row_series,text='按系列：',width=8).pack(side='left')
   self.ttk.Button(row_series,text='全部(%d)'%len(profiles),style='Accent.TButton' if s_f=='全部系列' else 'TButton',
                   command=lambda:self.set_backtest_filter(series_filter='全部系列')).pack(side='left',padx=2)
   for code in SERIES_ORDER:
    cnt=sum(1 for p in profiles if meta_by_name[p['name']]['series_code']==code)
    if cnt:
     st='Accent.TButton' if s_f==SERIES_SHORT[code] else 'TButton'
     self.ttk.Button(row_series,text='%s(%d)'%(SERIES_SHORT[code],cnt),style=st,
                     command=lambda sc=SERIES_SHORT[code]:self.set_backtest_filter(series_filter=sc)).pack(side='left',padx=2)
   row_cat=self.ttk.Frame(self.selector_quick_frame);row_cat.pack(fill='x')
   self.ttk.Label(row_cat,text='按类型：',width=8).pack(side='left')
   self.ttk.Button(row_cat,text='全部(%d)'%len(profiles),style='Accent.TButton' if c_f=='全部类型' else 'TButton',
                   command=lambda:self.set_backtest_filter(cat_filter='全部类型')).pack(side='left',padx=2)
   cats=list(CATEGORY_ORDER)+sorted({m['category'] for m in meta_by_name.values() if m['category'] not in CATEGORY_ORDER})
   for cat in cats:
    cnt=sum(1 for p in profiles if meta_by_name[p['name']]['category']==cat)
    if cnt:
     st='Accent.TButton' if c_f==cat else 'TButton'
     self.ttk.Button(row_cat,text='%s(%d)'%(CATEGORY_SHORT.get(cat,cat),cnt),style=st,
                     command=lambda ct=cat:self.set_backtest_filter(cat_filter=ct)).pack(side='left',padx=2)
  for child in self.strategy_selector_body.winfo_children():child.destroy()
  visible=self.visible_backtest_names()
  if not visible:
   self.ttk.Label(self.strategy_selector_body,text='当前筛选条件下没有匹配的策略，请切换系列或类型。').grid(row=0,column=0,sticky='w',pady=12)
  else:
   for row,name in enumerate(visible):
    variable=self.backtest_selection[name]
    m=meta_by_name.get(name,{'series_short':'旧系列','category_short':'其他'})
    label='[%s · %s] %s'%(m['series_short'],m['category_short'],name)
    cb=self.ttk.Checkbutton(self.strategy_selector_body,text=label,variable=variable,command=lambda n=name:self.strategy_check_changed(n))
    cb.grid(row=row,column=0,sticky='w',pady=3)
    if hasattr(self,'_selector_wheel'):cb.bind('<MouseWheel>',self._selector_wheel)
  if hasattr(self,'selector_count_var'):
   self.selector_count_var.set('显示 %d/%d · 已勾选 %d/%d'%(len(visible),len(self.backtest_selection),len(self.selected_backtest_names()),len(self.backtest_selection)))

 def close_strategy_selector(self):
  if self.strategy_selector_window is not None:
   self.strategy_selector_window.destroy();self.strategy_selector_window=None;self.strategy_selector_body=None

 def strategy_check_changed(self,name):
  self.strategy.set(name);self.backtest_selection_changed();self.show_result()

 def selected_backtest_names(self):
  return [name for name,var in self.backtest_selection.items() if var.get()]

 def update_backtest_selection_label(self):
  selected=len(self.selected_backtest_names());total=len(self.backtest_selection)
  current=self.strategy.get() or '—';self.strategy_select_button.configure(text='策略：%s｜回测 %d/%d'%(current,selected,total))
  if hasattr(self,'selector_count_var') and self.strategy_selector_window is not None and self.strategy_selector_window.winfo_exists():
   visible_cnt=len(self.visible_backtest_names())
   self.selector_count_var.set('显示 %d/%d · 已勾选 %d/%d'%(visible_cnt,total,selected,total))

 def backtest_selection_changed(self):
  restart=self.cancel_backtest('回测策略选择已改变')
  self.update_backtest_selection_label();self.settings['backtest_selected']=self.selected_backtest_names();self.save_settings()
  if restart or self.backtest_restart_job is not None:self.schedule_backtest_restart()

 def set_all_backtest_strategies(self,value):
  for variable in self.backtest_selection.values():variable.set(bool(value))
  self.backtest_selection_changed()

 def refresh_trade_strategy_box(self):
  if not hasattr(self,'trade_strategy_box'):return
  profiles=self.settings.get('profiles',[])
  s_val=self.trade_series_filter.get() if hasattr(self,'trade_series_filter') else '全部系列'
  c_val=self.trade_category_filter.get() if hasattr(self,'trade_category_filter') else '全部类型'
  filtered=[p['name'] for p in filter_profiles(profiles,s_val,c_val)]
  self.trade_strategy_box['values']=filtered
  if filtered and self.strategy.get() not in filtered:
   self.strategy.set(filtered[0]);self.show_result()

 def reload_strategies(self,quiet=False):
  from tkinter import messagebox
  restart=self.cancel_backtest('策略文件已刷新')
  if self.busy:return False
  try:
   old_safety=self.settings.get('_safety_sha256')
   load_safety(self.strategy_folder.get(),self.settings)
   profiles=load_strategy_folder(self.strategy_folder.get(),self.settings)
   changed=old_safety!=self.settings.get('_safety_sha256') or json.dumps(self.settings['profiles'],sort_keys=True)!=json.dumps(profiles,sort_keys=True)
   self.settings['profiles']=profiles;self.settings['strategy_folder']=self.strategy_folder.get()
   self.rebuild_backtest_selector(profiles)
   if self.strategy.get() not in [p['name'] for p in profiles]:self.strategy.set(profiles[0]['name'])
   if changed:self.cache={}
   if hasattr(self,'live_panel'):self.live_panel.refresh_profiles()
   if hasattr(self,'real_panel'):self.real_panel.refresh_profiles()
   self.save_settings();self.show_result();self.status.set('已识别%s个交易策略；安全规则由程序内置 safety.py 统一提供。'%len(profiles))
   if restart:self.schedule_backtest_restart(50)
   return True
  except Exception as error:
   self.status.set('策略加载失败：'+str(error))
   if not quiet:messagebox.showerror('策略文件错误',str(error))
   return False

 def summary_selected(self,event=None):
  selected=self.summary_tree.selection()
  if not selected:return
  values=self.summary_tree.item(selected[0],'values')
  if values and values[0]!=self.strategy.get():self.strategy.set(values[0]);self.show_result()

 def save_settings(self):
  try:CONFIG.write_text(json.dumps(self.settings,ensure_ascii=False,indent=2),encoding='utf-8')
  except OSError:pass

 def backtest(self):
  from tkinter import messagebox,filedialog
  if self.busy:return
  if not self.dataset:messagebox.showinfo('先打开数据','请打开或拖入采集数据库');return
  if self.dataset['kind']!='sqlite':messagebox.showinfo('缺少完整盘口','CSV可以看曲线；策略模拟需要采集器保存的SQLite数据库。');return
  try:range_start,range_end=self.parse_backtest_range()
  except ValueError as error:messagebox.showerror('回测时间段无效',str(error));return
  try:
   tp_ov=parse_optional_positive_float(self.tp_override_var.get(),'自定义止盈')
   sl_ov=parse_optional_positive_float(self.sl_override_var.get(),'自定义止损')
  except ValueError as error:messagebox.showerror('止盈止损无效',str(error));return
  self.settings['tp_override']=tp_ov;self.settings['stop_loss_override']=sl_ov
  self.settings['parallel_backtest']=bool(self.parallel_backtest_var.get()) if hasattr(self,'parallel_backtest_var') else True
  self.settings['backtest_range_start']=self.backtest_range_start.get().strip();self.settings['backtest_range_end']=self.backtest_range_end.get().strip();self.save_settings()
  if not self.reload_strategies():return
  selected=set(self.selected_backtest_names())
  if not selected:messagebox.showinfo('未选择策略','请先在“策略”窗口中至少勾选一个策略。');return
  c=copy.deepcopy(self.settings);raw_selected=[p for p in c['profiles'] if p['name'] in selected]
  key_by_name={p['name']:self.key(p) for p in raw_selected}
  profiles=[apply_manual_tp_sl(p,tp_ov,sl_ov) for p in raw_selected];c['profiles']=profiles
  c['tp_override']=tp_ov;c['stop_loss_override']=sl_ov;c['parallel_backtest']=bool(self.parallel_backtest_var.get()) if hasattr(self,'parallel_backtest_var') else True
  c.update(database=self.dataset['path'],output=str(Path(self.dataset['path']).parent/'simulation_results'),day='',beijing_hours=[],coverage_mode='window')
  if range_start is None:
   c.pop('_range_start_ms',None);c.pop('_range_end_ms',None)
  else:
   c['_range_start_ms']=int(range_start*1000);c['_range_end_ms']=int(range_end*1000)
  self.cache={};self._live_rank_rows=[];self._live_rank_meta=(0,0,1);self.refresh_inapp();self.update_live_rank_view()
  self.busy=True
  if len(profiles)>=2 and hasattr(self,'live_rank_tab'):self.notebook.select(self.live_rank_tab)
  self.backtest_generation+=1;task_id=self.backtest_generation
  cancel_event=threading.Event();pause_event=threading.Event();control={'cancel':cancel_event,'pause':pause_event,'partial':None}
  self.backtest_cancel_event=cancel_event;self.backtest_pause_event=pause_event
  self.pause_backtest_button.configure(state='normal',text='暂停回测')
  range_label='全部时间' if range_start is None else '%s 至 %s'%(self.backtest_range_start.get(),self.backtest_range_end.get())
  tpsl_parts=[]
  if tp_ov is not None:tpsl_parts.append('止盈 %gU'%tp_ov)
  if sl_ov is not None:tpsl_parts.append('止损 %gU'%sl_ov)
  tpsl_tag=('｜自定义'+' '.join(tpsl_parts)) if tpsl_parts else ''
  self.set_progress('determinate','正在回测 %s 个策略｜%s%s｜仅纳入完整五分钟局…'%(len(profiles),range_label,tpsl_tag),2)
  def worker():
   try:
    summary,out=run_backtest(
     c,
     lambda msg:self.events.put(('backtest_progress',(task_id,msg))),
     control,
     on_live_update=lambda rows,done,tot,nw:self.events.put(('backtest_live_rank',(task_id,rows,done,tot,nw))),
    )
    with (out/'trades.csv').open(encoding='utf-8-sig',newline='') as f:trades=list(csv.DictReader(f))
    self.events.put(('backtested_multi',(task_id,summary,out,trades,key_by_name,profiles)))
   except BacktestCancelled:
    partial=control.get('partial')
    if partial and Path(partial).is_dir():shutil.rmtree(partial,ignore_errors=True)
    self.events.put(('backtest_cancelled',task_id))
   except Exception as e:self.events.put(('backtest_error',(task_id,_fmt_err(e))))
  # Normalize the multi-profile keys in one main-thread queue delivery.
  threading.Thread(target=worker,daemon=True).start()

 def series_rows(self):
  rows=self.dataset['rows'];times=self.plot_times
  a,b=bisect.bisect_left(times,self.start),bisect.bisect_right(times,self.end)
  return rows[max(0,a-1):b]

 def draw(self):
  c=self.canvas;c.delete('all');self.marker_tooltips={};w=c.winfo_width();height=c.winfo_height()
  if w<200 or height<200:return
  if not self.dataset:
   c.create_text(w/2,height/2,text='将 BTC 采集数据库拖到这里\n或点击左上角“打开数据文件”\n\n自动识别时间 · 小时/天/周切换 · 策略比较',justify='center',font=('Microsoft YaHei',18),fill='#66788b');return
  self.plot_times=getattr(self,'plot_times',None) or [r['_t'] for r in self.dataset['rows']];rows=self.series_rows();span=max(1,self.end-self.start);left,right=78,w-22;pw=right-left
  top=42;axes=[]
  btc_definition=('BTC价格：参考价绿 / 现货灰 / 目标黄虚线',[('reference_price','#148d73',None),('spot_price','#9aa3b0',None),('target_price','#c68a17',(4,3))],False)
  definitions=[btc_definition] if self.period.get()=='全部时间' else [btc_definition,('预测份额报价：涨绿 / 跌红；买入实线 / 卖出虚线',[('up_ask','#148d73',None),('up_bid','#148d73',(4,3)),('down_ask','#d2586d',None),('down_bid','#d2586d',(4,3))],True),('累计已实现收益：每笔平仓/结算一个点，不连线（不确定局不计入）',[],False)]
  panel=(height-70)/len(definitions)
  self.plot_axes=[]
  for idx,(label,series,prob) in enumerate(definitions):
   y0=top+idx*panel;y1=y0+panel-34;c.create_text(left,y0-12,text=label,anchor='w',fill='#3e526a',font=('Microsoft YaHei',10))
   vals=[r[k] for r in rows for k,_,_ in series if r.get(k) is not None]
   result=self.cache.get(self.strategy.get());valid_result=self._result_matches(self.strategy.get(),result)
   equity=[]
   if idx==2 and valid_result and any(t['status']=='closed' for t in result['trades']):
    total=0;equity=[]
    for t in result['trades']:
     if t['status']=='closed' and t['exit_time']:
      timestamp=self.parse_time(t['exit_time']);total+=float(t['pnl'])
      if self.start<=timestamp<=self.end:equity.append((timestamp,total,float(t['pnl']),t['round_id']))
    vals=[v[1] for v in equity]
   lo,hi=(0.,1.) if prob else (min(vals),max(vals)) if vals else (0.,1.)
   if lo==hi:lo-=1;hi+=1
   if not prob:pad=(hi-lo)*.08;lo-=pad;hi+=pad
   xp=lambda t:left+(t-self.start)/span*pw
   yp=lambda v:y1-(v-lo)/(hi-lo)*(y1-y0)
   self.plot_axes.append((y0,y1,xp,yp))
   for j in range(5):
    v=lo+(hi-lo)*j/4;y=yp(v);c.create_line(left,y,right,y,fill='#e7edf3');c.create_text(left-7,y,text=('%.0f%%'%(v*100) if prob else '%.2f'%v),anchor='e',fill='#7b8795',font=('Consolas',9))
   # Every five minutes when zoomed in; thin boundary lines at wider scales.
   step=300*max(1,math.ceil(span/300/150));boundary=math.ceil(self.start/step)*step
   for t in range(int(boundary),int(self.end)+1,int(step)):c.create_line(xp(t),y0,xp(t),y1,fill='#eef0f4',dash=(2,4))
   if idx==2:
    if equity:
     for timestamp,cumulative,trade_profit,rid in equity:
      x,y=xp(timestamp),yp(cumulative);color='#198d70' if trade_profit>=0 else '#d2596b'
      item=c.create_oval(x-3,y-3,x+3,y+3,fill=color,outline='white')
      self.marker_tooltips[item]='平仓/结算 '+local(timestamp)+' | 本局净盈亏 %.4f USDT | 累计已知净收益 %.4f USDT | %s'%(trade_profit,cumulative,rid)
    else:c.create_text((left+right)/2,(y0+y1)/2,text='当前时间范围没有已实现收益点',fill='#9aa4af')
   else:
    for key,color,dash in series:self.draw_series(rows,key,color,dash,xp,yp,left,right)
    if idx==0 and valid_result:
     for mark in self.strategy_marks(result):
      t=mark['time'];i=bisect.bisect_right(self.plot_times,t)-1
      if not self.start<=t<=self.end or i<0:continue
      row=self.dataset['rows'][i]
      if (row['round_id']!=mark['round_id'] and mark['kind']!='settlement') or t-row['_t']>2:continue
      v=row.get('reference_price')
      if v is None:continue
      x,y=xp(t),yp(v);kind=mark['kind']
      color='#2d65ba' if mark['side']=='up' else '#8b56b3'
      if kind=='buy':
       item=c.create_polygon(*( (x,y-5,x-4,y+3,x+4,y+3) if mark['side']=='up' else (x,y+5,x-4,y-3,x+4,y-3) ),fill=color,outline='white')
      elif kind=='settlement':item=c.create_polygon(x,y-4,x-4,y,x,y+4,x+4,y,fill='#777',outline='white')
      else:item=c.create_rectangle(x-3,y-3,x+3,y+3,fill=color,outline='white')
      self.marker_tooltips[item]=mark['label']
  # A shared time axis labels dates as the selected range grows.
  for j in range(7):
   t=self.start+span*j/6;x=left+pw*j/6;label=local(t)[11:] if span<=86400 else local(t)[5:16]
   c.create_text(x,height-14,text=label,fill='#657588',font=('Consolas',9))
  c.create_text(left,top-27,text=local(self.start)+' — '+local(self.end)+'  北京时间',anchor='w',fill='#495e74')

 def strategy_marks(self,result):
  cache_key=(str(result['output']),self.strategy.get())
  if not hasattr(self,'_marks_cache'):self._marks_cache={}
  if cache_key in self._marks_cache:return self._marks_cache[cache_key]
  marks=[];safe=''.join(ch for ch in self.strategy.get() if ch.isalnum() or ch in '_-')
  bundle_path=result['output']/'traces'/(safe+'.json');bundle=None
  if bundle_path.is_file():
   try:bundle=json.loads(bundle_path.read_text(encoding='utf-8'))
   except (OSError,ValueError):bundle={}
  for trade in result['trades']:
   r=self.dataset['rounds'].get(trade['round_id']);events=[]
   if r:
    key=str(int(r['start']))
    if bundle is not None:events=bundle.get(key,[])
    else:
     path=result['output']/'traces'/safe/(key+'.json')
     try:events=json.loads(path.read_text(encoding='utf-8'))
     except (OSError,ValueError):events=[]
   marks.extend(trade_event_marks(trade,events,self.strategy.get()))
  self._marks_cache[cache_key]=marks
  return marks

 def draw_series(self,rows,key,color,dash,xp,yp,left,right):
  # Reduce within each screen pixel while keeping extrema and real gaps.
  segments=[];current=[];prev=None;round_id=None
  for r in rows:
   value=r.get(key);t=r['_t']
   if t<self.start or t>self.end:continue
   gap=value is None or (prev is not None and t-prev>2) or (key=='target_price' and round_id is not None and r['round_id']!=round_id)
   if gap:
    if current:segments.append(current);current=[]
   if value is not None:current.append((t,value))
   prev=t;round_id=r['round_id']
  if current:segments.append(current)
  for seg in segments:
   buckets={}
   for t,v in seg:buckets.setdefault(int(xp(t)),[]).append((t,v))
   reduced=[]
   for values in buckets.values():
    chosen={values[0],values[-1],min(values,key=lambda a:a[1]),max(values,key=lambda a:a[1])};reduced.extend(sorted(chosen))
   points=[]
   for t,v in reduced:points.extend((xp(t),yp(v)))
   if len(points)>=4:self.canvas.create_line(*points,fill=color,width=1.4,dash=dash)
   elif len(points)==2:self.canvas.create_oval(points[0]-1,points[1]-1,points[0]+1,points[1]+1,fill=color,outline='')

 def hover(self,e):
  current=self.canvas.find_withtag('current')
  if current and current[0] in getattr(self,'marker_tooltips',{}):
   self.cursor.set(self.marker_tooltips[current[0]]);return
  if not self.dataset or not hasattr(self,'plot_times'):return
  span=self.end-self.start;t=self.start+(e.x-78)/max(1,self.canvas.winfo_width()-100)*span;i=bisect.bisect_left(self.plot_times,t)
  if i>=len(self.plot_times):return
  r=self.dataset['rows'][i]
  def f(k):return '缺失' if r.get(k) is None else '%.4f'%r[k]
  if self.period.get()=='全部时间':
   self.cursor.set(local(r['_t'])+'｜目标 '+f('target_price')+'｜参考 '+f('reference_price')+'｜现货 '+f('spot_price'))
  else:
   self.cursor.set(local(r['_t'])+'｜目标 '+f('target_price')+'｜参考 '+f('reference_price')+'｜买涨 '+f('up_ask')+' / 卖涨 '+f('up_bid')+'｜买跌 '+f('down_ask')+' / 卖跌 '+f('down_bid'))

 def build_inapp_tabs(self):
  tk,ttk=self.tk,self.ttk
  self.live_rank_tab=ttk.Frame(self.notebook,padding=10);self.notebook.add(self.live_rank_tab,text='实时排名/看盘')
  lr_bar=ttk.Frame(self.live_rank_tab);lr_bar.pack(fill='x',pady=(0,7))
  ttk.Label(lr_bar,text='系列筛选').pack(side='left')
  self.live_rank_series_var=tk.StringVar(value='全部系列')
  lr_sbox=ttk.Combobox(lr_bar,textvariable=self.live_rank_series_var,values=['全部系列']+[SERIES_LABELS[c] for c in SERIES_ORDER],state='readonly',width=20)
  lr_sbox.pack(side='left',padx=(4,10));lr_sbox.bind('<<ComboboxSelected>>',lambda _e:self.update_live_rank_view())
  ttk.Label(lr_bar,text='排序方式').pack(side='left')
  self.live_rank_sort_var=tk.StringVar(value='按净收益')
  lr_sort=ttk.Combobox(lr_bar,textvariable=self.live_rank_sort_var,values=['按净收益','按胜率','按回撤'],state='readonly',width=10)
  lr_sort.pack(side='left',padx=(4,12));lr_sort.bind('<<ComboboxSelected>>',lambda _e:self.update_live_rank_view())
  self.live_rank_info=tk.StringVar(value='点击“回测所选策略”后，这里将按局实时刷新所有模型的动态盈亏排名与风控状态（双击行可跳至行情与明细）。')
  ttk.Label(lr_bar,textvariable=self.live_rank_info,wraplength=760).pack(side='left',fill='x',expand=True)
  lr_cols=('rank','series','strategy','risk','pnl','win_rate','wl','drawdown','progress')
  self.live_rank_tree=self.make_tree(self.live_rank_tab,lr_cols,['排名','系列','策略名称','风控','当前净收益(U)','胜率','平仓(胜/负)','最大回撤(U)','回测进度'],[55,95,240,85,115,80,105,110,95])
  self.live_rank_tree.tag_configure('pos',foreground='#059669')
  self.live_rank_tree.tag_configure('neg',foreground='#e11d48')
  self.live_rank_tree.tag_configure('liquidated',foreground='#c62828')
  self.live_rank_tree.bind('<Double-1>',self.live_rank_selected)
  self._live_rank_rows=[];self._live_rank_meta=(0,0,1)
  self.summary_tab=ttk.Frame(self.notebook,padding=10);self.notebook.add(self.summary_tab,text='收益汇总')
  summary_bar=ttk.Frame(self.summary_tab);summary_bar.pack(fill='x',pady=(0,7))
  ttk.Label(summary_bar,text='汇总日期').pack(side='left')
  self.summary_period_box=ttk.Combobox(summary_bar,textvariable=self.summary_period,values=['全部'],state='readonly',width=13)
  self.summary_period_box.pack(side='left',padx=(7,10));self.summary_period_box.bind('<<ComboboxSelected>>',self.summary_period_changed)
  ttk.Label(summary_bar,text='这里只切换统计展示，不会重新回测或改变交易记录。').pack(side='left')
  self.export_backtest_button=ttk.Button(summary_bar,text='导出回测数据',command=self.export_backtest_data)
  self.export_backtest_button.pack(side='right')
  self.inapp_info=tk.StringVar(value='先运行回测，收益将直接显示在本页，不使用浏览器。')
  ttk.Label(self.summary_tab,textvariable=self.inapp_info,wraplength=1150).pack(fill='x',pady=(0,8))
  cols=('strategy','risk','eligible','excluded','pnl','closed','wins','losses','unknown','drawdown')
  self.summary_tree=self.make_tree(self.summary_tab,cols,['策略','风控状态','纳入局','排除局','已知净收益','平仓局','盈利局','亏损局','不确定局','已实现最大回撤'],[210,100,75,75,110,75,75,75,85,145])
  self.summary_tree.tag_configure('liquidated',foreground='#c62828')
  self.summary_tree.bind('<<TreeviewSelect>>',self.summary_selected)
  self.trade_tab=ttk.Frame(self.notebook,padding=10);self.notebook.add(self.trade_tab,text='逐局交易记录')
  trade_bar=ttk.Frame(self.trade_tab);trade_bar.pack(fill='x',pady=(0,8))
  ttk.Label(trade_bar,text='按系列').pack(side='left')
  self.trade_series_filter=tk.StringVar(value='全部系列')
  self.trade_series_box=ttk.Combobox(trade_bar,textvariable=self.trade_series_filter,values=['全部系列']+[SERIES_LABELS[c] for c in SERIES_ORDER],state='readonly',width=20)
  self.trade_series_box.pack(side='left',padx=(4,8))
  self.trade_series_box.bind('<<ComboboxSelected>>',lambda _e:self.refresh_trade_strategy_box())
  ttk.Label(trade_bar,text='按类型').pack(side='left')
  self.trade_category_filter=tk.StringVar(value='全部类型')
  self.trade_category_box=ttk.Combobox(trade_bar,textvariable=self.trade_category_filter,values=['全部类型']+list(CATEGORY_ORDER),state='readonly',width=20)
  self.trade_category_box.pack(side='left',padx=(4,8))
  self.trade_category_box.bind('<<ComboboxSelected>>',lambda _e:self.refresh_trade_strategy_box())
  ttk.Label(trade_bar,text='查看策略').pack(side='left')
  self.trade_strategy_box=ttk.Combobox(trade_bar,textvariable=self.strategy,values=[p['name'] for p in self.settings['profiles']],state='readonly',width=30);self.trade_strategy_box.pack(side='left',padx=6)
  self.trade_strategy_box.bind('<<ComboboxSelected>>',lambda event:self.show_result())
  cols=('round','start','side','entry','exit','cost','returned','pnl','status','reason')
  self.trade_tree=self.make_tree(self.trade_tab,cols,['局号','本局开始','方向','入场时间','出场时间','投入','卖回/兑付','单局净盈亏','状态','退出/跳过原因'],[210,145,60,145,145,70,90,90,100,180])
  self.coverage_tab=ttk.Frame(self.notebook,padding=10);self.notebook.add(self.coverage_tab,text='完整性及排除原因')
  self.coverage_tree=self.make_tree(self.coverage_tab,('round','start','seconds','imputed','strict','window','selected','reason'),['局号','开始时间','真实采样秒','内存补秒','逐秒严格','300秒时间窗','本次纳入','缺失/补数说明'],[230,155,95,75,85,100,85,430])

 def make_tree(self,parent,columns,labels,widths):
  ttk=self.ttk;frame=ttk.Frame(parent);frame.pack(fill='both',expand=True)
  tree=ttk.Treeview(frame,columns=columns,show='headings',selectmode='browse')
  for key,label,width in zip(columns,labels,widths):tree.heading(key,text=label);tree.column(key,width=width,minwidth=55,stretch=key in ('strategy','reason','round'))
  vertical=ttk.Scrollbar(frame,orient='vertical',command=tree.yview);horizontal=ttk.Scrollbar(frame,orient='horizontal',command=tree.xview)
  tree.configure(yscrollcommand=vertical.set,xscrollcommand=horizontal.set);tree.grid(row=0,column=0,sticky='nsew');vertical.grid(row=0,column=1,sticky='ns');horizontal.grid(row=1,column=0,sticky='ew');frame.rowconfigure(0,weight=1);frame.columnconfigure(0,weight=1)
  return tree

 def display_num(self,value):
  if value in (None,'','None'):return '—'
  try:return '%.4f'%float(value)
  except (ValueError,TypeError):return str(value)

 def live_rank_selected(self,event=None):
  if not hasattr(self,'live_rank_tree'):return
  sel=self.live_rank_tree.selection()
  if not sel:return
  vals=self.live_rank_tree.item(sel[0],'values')
  if not vals or len(vals)<3:return
  name=str(vals[2])
  if any(p['name']==name for p in self.settings.get('profiles',[])):
   self.strategy.set(name);self.show_result();self.notebook.select(self.chart_tab)

 def update_live_rank_view(self):
  if not hasattr(self,'live_rank_tree'):return
  self.live_rank_tree.delete(*self.live_rank_tree.get_children())
  raw_rows=list(getattr(self,'_live_rank_rows',[]) or [])
  sf=self.live_rank_series_var.get() if hasattr(self,'live_rank_series_var') else '全部系列'
  if sf and sf!='全部系列':
   rows=[r for r in raw_rows if r.get('series_short')==sf or r.get('series_label')==sf]
  else:
   rows=raw_rows
  smode=self.live_rank_sort_var.get() if hasattr(self,'live_rank_sort_var') else '按净收益'
  if smode=='按胜率':
   rows.sort(key=lambda r:(r['win_rate'] if r['win_rate'] is not None else -1.0,r['known_net_profit'] if r['known_net_profit'] is not None else -1e9),reverse=True)
  elif smode=='按回撤':
   rows.sort(key=lambda r:(float(r.get('max_realized_drawdown') or 0.0),-(r['known_net_profit'] if r['known_net_profit'] is not None else -1e9)))
  else:
   rows.sort(key=lambda r:(r['known_net_profit'] if r['known_net_profit'] is not None else -1e9,r['win_rate'] if r['win_rate'] is not None else -1.0),reverse=True)
  done,tot,nw=getattr(self,'_live_rank_meta',(0,0,1))
  if not raw_rows:
   self.live_rank_info.set('点击“回测所选策略”后，这里将按局实时刷新所有模型的动态盈亏排名与风控状态（双击行可跳至行情与明细）。')
   return
  mode_txt=('%d核并行'%nw) if nw>1 else '单核串行'
  leader=rows[0] if rows else None
  lead_txt=('｜领跑 #%d：%s (%s U)'%(1,leader['strategy'],self.display_num(leader['known_net_profit']))) if leader else ''
  self.live_rank_info.set('实时看盘｜%s｜进度 %d / %d 局｜显示 %d/%d 个模型%s'%(mode_txt,done,tot,len(rows),len(raw_rows),lead_txt))
  for idx,r in enumerate(rows,1):
   pnl=r['known_net_profit']
   wr='—' if r['win_rate'] is None else ('%.1f%%'%(r['win_rate']*100.0))
   wl='%d (%d/%d)'%(r['closed_rounds'],r['winning_rounds'],r['losing_rounds'])
   prog='%d/%d'%(r['done_rounds'],r['total_rounds']) if r['total_rounds'] else '—'
   tag=('liquidated',) if r['risk_status']=='单日爆仓' else ('pos',) if (pnl is not None and pnl>1e-9) else ('neg',) if (pnl is not None and pnl<-1e-9) else ()
   pnl_s=('+' if pnl is not None and pnl>0 else '')+self.display_num(pnl)
   self.live_rank_tree.insert('','end',values=['#%d'%idx,r['series_short'],r['strategy'],r['risk_status'],pnl_s,wr,wl,self.display_num(r['max_realized_drawdown']),prog],tags=tag)

 def refresh_inapp(self):
  if not hasattr(self,'summary_tree'):return
  self.update_summary_periods()
  for tree in (self.summary_tree,self.trade_tree,self.coverage_tree):tree.delete(*tree.get_children())
  rows_out=[]
  for name,r in self.cache.items():
   if not self._result_matches(name,r):continue
   s=self.summary_for_result(r)
   pnl_v=s.get('known_net_profit')
   rows_out.append((pnl_v if pnl_v is not None else float('-inf'),name,s))
  rows_out.sort(key=lambda item:item[0],reverse=True)
  for _,name,s in rows_out:
   tag=('liquidated',) if s.get('risk_status')=='单日爆仓' else ()
   self.summary_tree.insert('', 'end',values=[name,s.get('risk_status','正常'),s['eligible_complete_rounds'],s['excluded_incomplete_rounds'],self.display_num(s['known_net_profit']),s['closed_rounds'],s['winning_rounds'],s['losing_rounds'],s['uncertain_rounds'],self.display_num(s['max_realized_drawdown'])],tags=tag)
  cur_name=self.strategy.get()
  result=self.cache.get(cur_name)
  if self._result_matches(cur_name,result):
   self.inapp_info.set(self.metrics.get()+'。收益为盘口回放估算；已实际平仓/结算的缺口局计入收益，未能定价的仓位仍单列不确定。')
   seen_iids=set()
   for idx_t,t in enumerate(result['trades']):
    iid_t=t['round_id'] if t['round_id'] not in seen_iids else f"{t['round_id']}#{idx_t}"
    seen_iids.add(iid_t)
    self.trade_tree.insert('', 'end',iid=iid_t,values=[t['round_id'],t['start'],'涨' if t['side']=='up' else '跌' if t['side']=='down' else '—',t['entry_time'],t['exit_time'],self.display_num(t['cost']),self.display_num(t['returned']),self.display_num(t['pnl']),t['status'],t['reason']])
   for r in self.coverage_rows(result):self.coverage_tree.insert('', 'end',values=[r['round_id'],r['start'],r['recorded_seconds'],r.get('imputed_seconds','0'),r.get('strict_complete'),r.get('window_complete'),r['complete'],r['reason']])
  else:self.inapp_info.set('当前策略还没有回测结果。请点击“▶ 回测所选策略”。')
 def install_drop(self):
  if sys.platform!='win32':return
  # Native Windows WM_DROPFILES; no pip dependency and no fixed working directory.
  try:
   import ctypes
   from ctypes import wintypes
   self.root.update_idletasks();user=ctypes.windll.user32;shell=ctypes.windll.shell32
   user.GetParent.argtypes=[wintypes.HWND];user.GetParent.restype=wintypes.HWND
   hwnd=user.GetParent(self.root.winfo_id()) or self.root.winfo_id()
   WPARAM=ctypes.c_size_t;LPARAM=ctypes.c_ssize_t;LRESULT=ctypes.c_ssize_t
   WNDPROC=ctypes.WINFUNCTYPE(LRESULT,wintypes.HWND,wintypes.UINT,WPARAM,LPARAM)
   setter=user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p)==8 else user.SetWindowLongW
   setter.argtypes=[wintypes.HWND,ctypes.c_int,ctypes.c_void_p];setter.restype=ctypes.c_void_p
   user.CallWindowProcW.argtypes=[ctypes.c_void_p,wintypes.HWND,wintypes.UINT,WPARAM,LPARAM];user.CallWindowProcW.restype=LRESULT
   shell.DragAcceptFiles.argtypes=[wintypes.HWND,wintypes.BOOL]
   shell.DragQueryFileW.argtypes=[wintypes.HANDLE,wintypes.UINT,wintypes.LPWSTR,wintypes.UINT];shell.DragQueryFileW.restype=wintypes.UINT
   shell.DragFinish.argtypes=[wintypes.HANDLE]
   old=[None]
   def callback(h,msg,wp,lp):
    if msg==0x233:
     try:
      count=shell.DragQueryFileW(wp,0xffffffff,None,0)
      if count:
       n=shell.DragQueryFileW(wp,0,None,0);buf=ctypes.create_unicode_buffer(n+1);shell.DragQueryFileW(wp,0,buf,n+1);self.events.put(('drop',buf.value))
     finally:shell.DragFinish(wp)
     return 0
    return user.CallWindowProcW(old[0],h,msg,wp,lp)
   proc=WNDPROC(callback);old[0]=setter(hwnd,-4,ctypes.cast(proc,ctypes.c_void_p));shell.DragAcceptFiles(hwnd,True)
   if not old[0]:raise OSError('Window procedure hook unavailable')
   self.drop_refs=(proc,old[0],setter,hwnd,shell)
  except Exception:
   self.status.set('原生拖放暂不可用；点击“打开数据文件”效果相同。')

 def close(self):
  if self.backtest_active():
   self.backtest_cancel_event.set();self.backtest_pause_event.clear()
  if hasattr(self,'live_panel') and self.live_panel.feed:
   threading.Thread(target=self.live_panel.close,daemon=True).start()
  if hasattr(self,'real_panel'):
   self.real_panel.close()
  if self.drop_refs:
   proc,old,setter,hwnd,shell=self.drop_refs
   try:
    shell.DragAcceptFiles(hwnd,False);setter(hwnd,-4,old)
   except Exception:pass
  self.root.destroy()


# Extend queue handling for file drops and per-strategy cached graph keys.
_original_poll=DesktopApp.poll

def _poll(self):
 # Convert specialized events, then delegate to one normal main-thread event loop.
 pending=[]
 latest_live_rank=None
 try:
  while True:
   action,data=self.events.get_nowait()
   if action=='drop':self.load(data)
   elif action=='backtest_live_rank':
    task_id,rows,done,tot,nw=data
    if task_id==self.backtest_generation:latest_live_rank=(rows,done,tot,nw)
   elif action=='backtest_progress':
    task_id,message=data
    if task_id==self.backtest_generation:
     import re
     m=re.search(r'(\d+)\s*/\s*(\d+)',str(message))
     if m and int(m.group(2))>0:
      pct=100.0*int(m.group(1))/int(m.group(2))
      self.set_progress('determinate',message,pct)
     else:
      self.status.set(message)
   elif action=='backtested_multi':
    task_id,summary,out,trades,keys,profiles=data
    if task_id!=self.backtest_generation:continue
    self.busy=False;self.backtest_cancel_event=self.backtest_pause_event=None
    self.pause_backtest_button.configure(state='disabled',text='暂停回测')
    cur_db=self.dataset['path'] if self.dataset else ''
    for p in profiles:
     self.cache[p['name']]=dict(summary=next(s for s in summary if s['strategy']==p['name']),trades=[t for t in trades if t['strategy']==p['name']],output=out,key=keys[p['name']],dataset_path=cur_db,profile=p)
    if self.strategy.get() not in self.cache and summary:
     best_row=max(summary,key=lambda item:item['known_net_profit'] if item.get('known_net_profit') is not None else float('-inf'))
     self.strategy.set(best_row['strategy'])
    meta_by={p['name']:classify_strategy(p) for p in profiles}
    final_rows=[]
    for s in summary:
     m=meta_by.get(s['strategy'],{})
     tot_r=int((s.get('eligible_complete_rounds') or 0)+(s.get('excluded_incomplete_rounds') or 0))
     final_rows.append({
      'strategy':s['strategy'],'series_short':m.get('series_short','旧系列'),'series_label':m.get('series_label','旧系列'),
      'category_short':m.get('category_short','其他'),'risk_status':s.get('risk_status','正常'),
      'known_net_profit':s.get('known_net_profit'),'closed_rounds':int(s.get('closed_rounds') or 0),
      'winning_rounds':int(s.get('winning_rounds') or 0),'losing_rounds':int(s.get('losing_rounds') or 0),
      'win_rate':s.get('win_rate'),'max_realized_drawdown':float(s.get('max_realized_drawdown') or 0.0),
      'done_rounds':tot_r,'total_rounds':tot_r,
     })
    nw_last=(self._live_rank_meta[2] if hasattr(self,'_live_rank_meta') else 1)
    tot_last=final_rows[0]['total_rounds'] if final_rows else 0
    self._live_rank_rows=final_rows;self._live_rank_meta=(tot_last,tot_last,nw_last)
    latest_live_rank=None
    self.update_live_rank_view()
    self.show_result();self.notebook.select(self.summary_tab);self.set_progress('done','✓ 回测完成，结果已显示在软件内。')
    liquidated=[s for s in summary if s.get('risk_status')=='单日爆仓']
    if liquidated:
     from tkinter import messagebox
     messagebox.showwarning('单日爆仓警告','以下策略的北京时间单日损失已达到或超过风控线，触发后仅停止当天后续交易，次日重新计算：\n\n'+'\n'.join('%s：%s 单日损失 %.4f USDT，%s'%(s['strategy'],s.get('liquidation_day') or '日期未知',s.get('liquidation_loss') or 0,s.get('liquidation_time') or '时间未知') for s in liquidated))
   elif action=='backtest_cancelled':
    if data==self.backtest_generation:
     self.busy=False;self.backtest_cancel_event=self.backtest_pause_event=None
     self.pause_backtest_button.configure(state='disabled',text='暂停回测');self.set_progress('idle','回测已停止。')
   elif action=='backtest_error':
    task_id,message=data
    if task_id==self.backtest_generation:
     from tkinter import messagebox
     self.busy=False;self.backtest_cancel_event=self.backtest_pause_event=None
     self.pause_backtest_button.configure(state='disabled',text='暂停回测');self.set_progress('error','失败：'+message);messagebox.showerror('无法完成',message)
   elif action=='export_done':
    from tkinter import messagebox
    if hasattr(self,'export_backtest_button'):self.export_backtest_button.configure(state='normal')
    self.status.set('回测数据已导出：'+data);messagebox.showinfo('导出完成','回测数据已保存到：\n'+data)
   elif action=='export_error':
    from tkinter import messagebox
    if hasattr(self,'export_backtest_button'):self.export_backtest_button.configure(state='normal')
    self.status.set('导出失败：'+data);messagebox.showerror('导出失败',data)
   else:pending.append((action,data))
 except queue.Empty:pass
 if latest_live_rank is not None:
  rows,done,tot,nw=latest_live_rank
  self._live_rank_rows=rows;self._live_rank_meta=(done,tot,nw)
  self.update_live_rank_view()
 for item in pending:self.events.put(item)
 _original_poll(self)
DesktopApp.poll=_poll


def gui():
 import tkinter as tk
 root=tk.Tk();DesktopApp(root);root.mainloop()

if __name__=='__main__':
 multiprocessing.freeze_support()
 main()
