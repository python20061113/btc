"""Pure live-compatible feature and expression code. No file, network or model access."""
import math

FIELDS=('mid','imbalance','depth','orders','spread','flow3','flow15','flow45',
        'flow_delta','price_gap','spot_gap','basis','bchange','spot3','spot12','spot45',
        'reference5','reference30','acceleration','shortvol','longvol','volratio',
        'location','travel','efficiency','changes','flatness','turns','excursion',
        'asymmetry','quote_shift','imb_change','book_activity','bid_size','ask_size')
OPS=('add','sub','mul','pdiv','max','min','gate','abs','neg','squash','signed_root','square')
def _finite(v):
    return v is not None and math.isfinite(v)
def feature_pair(c):
    p,s,b=c.get('price'),c.get('spot'),c.get('book')
    if p is None or s is None or b is None or not c['data_quality']['ready']:
        return None
    tick=c.get('fee_rate_bps')
    if not _finite(tick) or not 0<=tick<=200:
        return None
    a,l=c.get('up_ask'),c.get('up_bid')
    u,v=c.get('up_bid_size'),c.get('up_ask_size')
    n=c.get('order_count')
    if not all(_finite(x) for x in (a,l,u,v,n,c['target'],c['reference'])):
        return None
    if not (0<l<a<1 and a-l<.0300001 and min(u,v)>0 and n>=0 and c['target']>0):
        return None
    # Fixed lags from the causal views available when the decision is made.
    sp=[s.at(j,max_age_seconds=3) for j in range(0,46,3)]
    ref=c['reference']; r5=p.at(5);r30=p.at(30)
    if not all(_finite(x) for x in sp+[r5,r30]):
        return None
    dif=[x-y for x,y in zip(sp,sp[1:])]
    power=sum(x*x for x in dif)
    rv=math.sqrt(power/45)
    sv=math.sqrt(sum(x*x for x in dif[:4])/12)
    scale=max(1.,rv)
    width=scale*math.sqrt(c['remaining'])
    unit=max(1.,sum(abs(x) for x in dif))
    hi,lo=max(sp),min(sp)
    f3,f15,f45=[b.order_flow_imbalance('up',j,normalized=True) for j in (3,15,45)]
    if not all(_finite(x) for x in (f3,f15,f45)):
        return None
    mid=.5*(a+l)
    imbalance=(u-v)/(u+v)
    past=b.snapshots(6)
    prior=None
    for stamp,q in reversed(past):
        if stamp<=b.now_ms-4000:
            prior=q
            break
    if not prior or not all(_finite(prior.get(k)) for k in ('up_bid','up_ask','up_bid_size','up_ask_size')):
        return None
    pu,pv=prior['up_bid_size'],prior['up_ask_size']
    if pu+pv<=0:
        return None
    shift=mid-.5*(prior['up_ask']+prior['up_bid'])
    delta=imbalance-(pu-pv)/(pu+pv)
    x=sp[0]; t=c['target']
    vol_raw=rv*10000/t
    common={
      'depth':math.log1p(u+v)/3-1.8,'orders':math.log1p(n)/2-3,
      'spread':(a-l)*100-1.5,'shortvol':sv*10000/t-.6,'longvol':vol_raw-.6,
      'volratio':sv/scale-1,'travel':unit/(scale*10)-1,
      'flatness':sum(abs(j)<.03 for j in dif)/7.5-1,
      'turns':sum(j*k<0 for j,k in zip(dif,dif[1:]))/5-1,
      'excursion':(hi-lo)/(scale*6)-1,'book_activity':math.log1p(len(past))/2-2}
    directional={
      'mid':(mid-.5)*2,'imbalance':imbalance,'flow3':f3*2,'flow15':f15*3,
      'flow45':f45*4,'flow_delta':(f3-f15)*2,'price_gap':(ref-t)/width,
      'spot_gap':(x-t)/width,'basis':(x-ref)/scale,'bchange':(x-ref-(sp[10]-r30))/(scale*2),
      'spot3':dif[0]/(scale*1.732),'spot12':(x-sp[4])/(scale*3.464),
      'spot45':(x-sp[-1])/(scale*6.708),'reference5':(ref-r5)/(scale*2.236),
      'reference30':(ref-r30)/(scale*5.477),'acceleration':(dif[0]-dif[1])/(scale*2.45),
      'location':(2*x-hi-lo)/max(1.,hi-lo),'efficiency':(x-sp[-1])/unit,
      'changes':sum((i>.03)-(i<-.03) for i in map(float,dif))/6,
      'asymmetry':sum(i*abs(i) for i in dif)/max(power,1.),
      'quote_shift':shift*12,'imb_change':delta}
    rows=[]
    for sign in (1,-1):
        z=dict(common)
        z.update({k:val*sign for k,val in directional.items()})
        z['bid_size']=math.log1p(u if sign==1 else v)/3-1.5
        z['ask_size']=math.log1p(v if sign==1 else u)/3-1.5
        rows.append([max(-4.,min(4.,float(z[k]))) for k in FIELDS])
    return rows

def eligible(c,side):
    a,l,q=[c.get(side+'_'+k) for k in ('ask','bid','ask_size')]
    return (all(_finite(x) for x in (a,l,q)) and .18<=a<=.95 and
            0<l<a and a-l<=.0300001 and a*q>=1.25)

def value(tree,x):
    if isinstance(tree,int):
        return x[tree]
    op=tree[0];a=value(tree[1],x)
    if op=='abs':return abs(a)
    if op=='neg':return -a
    if op=='squash':return a/(1.+abs(a))
    if op=='signed_root':return math.copysign(math.sqrt(abs(a)),a)
    if op=='square':return min(8.,a*a)
    b=value(tree[2],x)
    if op=='max':return max(a,b)
    if op=='min':return min(a,b)
    if op=='gate':return a if b>0 else 0.
    y={'add':lambda:a+b,'sub':lambda:a-b,'mul':lambda:a*b,
       'pdiv':lambda:a/(.5+abs(b))}[op]()
    return min(8.,max(-8.,y))

def decide(context):
    c=context
    if c.get('position') or int(c['elapsed']) not in CHECKS or c['state']['round'].get('attempt'):
        return None
    acct=c.get('account') or {}
    if acct.get('available_cash',0)<1:
        return None
    for key,amt in (('daily_remaining_risk',1.25),('max_order_usdt',1.)):
        if acct.get(key) is not None and acct[key]<amt:return None
    pair=feature_pair(c)
    if pair is None:return None
    a,b=[value(TREE,x) for x in pair]
    if abs(a-b)<1.e-8 or max(a,b)<THRESHOLD:return None
    side='up' if a>b else 'down'
    if not eligible(c,side):return None
    c['state']['round']['attempt']=True
    return {'side':side,'amount':1.,'hold_to_settlement':not HORIZON,
            'reason':STRATEGY['name'],'metadata':{'strength':round(max(a,b),6)}}

def should_exit(context):
    if HORIZON and context['position']['age_seconds']>=HORIZON:
        return {'action':'sell','reason':'elapsed_exit'}
    return {'action':'hold'}

CHECKS = [135, 165, 195]

HORIZON = 0

TREE = ['mul', ['mul', ['signed_root', 29], 23], ['pdiv', ['max', 24, 30], ['sub', 10, ['mul', ['neg', 5], ['pdiv', 11, 9]]]]]

THRESHOLD = 0.5538220601992431

ENABLED = True

STRATEGY = {'name': 'T1.0_中段演化持有到期', 'series': 'T', 'category': '公式演化', 'version': '1.0', 'mode': 'momentum', 'stake': 1.0, 'min_stake': 1.0, 'max_stake': 1.0, 'daily_safety_buffer': 0.25, 'entry_start': 135, 'entry_end': 196, 'lookback': 1, 'trend_lookback': 45, 'continuous_lookback_seconds': 45, 'history_lookback_seconds': 300, 'min_clean_rounds': 0, 'min_speed': 0.0, 'min_impulse': 0.0, 'min_distance': 0.0, 'min_entry_ask': 0.18, 'max_entry_ask': 0.95, 'max_spread': 0.0300001, 'tp': None, 'stop_loss': None, 'exit_remaining': 3, 'flip_multiple': 0.0, 'flip_min_impulse': 9999.0, 'allow_reentry': False}
