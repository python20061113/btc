"""五分钟合约开局入场与中段卖出。只读当前及历史行情，模型参数随文件冻结。"""
import math
CHECKS=(20,30,40,50,60,70,80)
FIELDS=('ask','edge','loc','lead','advance','kick','slow','path','bidflow','fastflow','imb','depth','spr','shift','dev','rv','volratio','elapsed','under','accel','sync','pressure','pullback','trend')
def ok(z):return isinstance(z,(int,float)) and math.isfinite(z)
def features(c):
    p=c.get('price');s=c.get('spot');book=c.get('book')
    if p is None or s is None or book is None:return []
    t=c['target'];ref=c['reference'];rem=c['remaining']
    if not all(ok(z) for z in (t,ref,rem,c.get('fee_rate_bps'))) or t<=0 or rem<200:return []
    fair=p.fair_spot(s,window_seconds=60,min_samples=20,max_age_ms=2000)
    rv=p.realized_volatility(window_seconds=120,min_samples=40)
    v=p.realized_volatility(window_seconds=15,min_samples=8)
    a=[s.at(i,max_age_seconds=2) for i in range(0,21,2)]
    r=p.change(10)
    if not all(ok(z) for z in a+[fair,rv,v,r]) or rv<.2:return []
    scale=max(1.,.7*rv+.3*v);width=scale*math.sqrt(rem)
    diff=[x-y for x,y in zip(a,a[1:])]
    path=(a[0]-a[-1])/max(1.,sum(abs(x) for x in diff))
    prev=next((q for tm,q in reversed(book.snapshots(10)) if tm<=book.now_ms-6000),None)
    if not prev:return []
    out=[]
    for side,sign in [('up',1),('down',-1)]:
        ask,bid,aq,bq=[c.get(side+'_'+k) for k in ('ask','bid','ask_size','bid_size')]
        old=prev.get(side+'_bid')
        if not all(ok(z) for z in (ask,bid,aq,bq,old)):continue
        if not (.35<=ask<=.70 and 0<bid<ask and ask-bid<=.0200001 and aq*ask>=2 and bq*bid>=1.5):continue
        loc=sign*(fair-t)/width
        lead=sign*(fair-ref)/scale
        slow=sign*(a[0]-a[-1])/(scale*math.sqrt(20))
        kick=sign*(a[0]-a[2])/(scale*2)
        if loc<-.15 or (kick<.1 and slow<.35):continue
        flow=book.order_flow_imbalance(side,12,normalized=True)
        fast=book.order_flow_imbalance(side,4,normalized=True)
        if not all(ok(z) for z in [flow,fast]):continue
        edge=.5*math.erfc(-loc/math.sqrt(2))-ask
        imbalance=(bq-aq)/(bq+aq)
        shift=bid-old
        x=(ask,edge,loc,lead,sign*r/(scale*math.sqrt(10)),kick,slow,sign*path,flow,fast,
            imbalance,math.log1p(aq+bq),ask-bid,shift,sign*(ref-t)/width,
            rv*10000/t,v/max(rv,.5),c['elapsed']/100,loc-(ask-.50)*2.5,kick-slow,
            min(kick,slow),fast+imbalance,slow-10*shift,sign*path*abs(slow))
        if all(ok(z) for z in x):out.append((side,x))
    return out

def score(x,version,model):
    ask,edge,loc,lead,advance,kick,slow,path,flow,fast,imb,depth,spr,shift,dev,rv,volratio,elapsed,under,accel,sync,pressure,pullback,trend=x
    if version==1:
        # Spot has started moving but the contract ask has not fully repriced.
        if loc<.10 or lead<.35 or kick<.30 or slow<=0 or shift>.05 or fast<-.10:return None
        return edge+.012*min(2.,kick)+.005*min(3.,lead)
    if version==2:
        # Quiet bid build-up on a persistent move, with no large jump in the quote.
        if slow<.48 or path<.27 or kick<-.15 or not -.02<=shift<=.04 or flow<=0 or fast<0 or edge<-.045:return None
        return .50*imb+flow+.35*fast+edge
    if version==3:
        z=[min(4.,max(-4.,(v-m)/s)) for v,m,s in zip(x,model['mean'],model['sd'])]
        return model['intercept']+sum(b*v for b,v in zip(model['coef'],z))
    return None

def decide(c):
    sec=int(c['elapsed'])
    if sec not in CHECKS or c.get('position') or not c['data_quality']['ready']:return None
    state=c['state']['round']
    if state.get('_opened'):return None
    ac=c.get('account') or {}
    if ac.get('available_cash',0)<1:return None
    if any(ac.get(key) is not None and ac[key]<lim for key,lim in [('daily_remaining_risk',1.5),('max_order_usdt',1.)]):return None
    orders=[]
    for side,x in features(c):
        u=score(x,VERSION,MODEL)
        if u is not None and u>=THRESHOLD:orders.append((u,side))
    if not orders:return None
    u,side=max(orders)
    state['_opened']=True
    return dict(side=side,amount=1.,hold_to_settlement=False,reason='open_lead',
                metadata=dict(strength=round(u,6),core='opening_follow'))
def sell_rule(sec,age,gain):
    if age<4:return None
    # No price stop in this ablation. Keep the mid-round exit.
    if sec>=90 and gain>=.12:return 'chase_bid'
    if sec>=175:return 'mid_close'
    return None
def should_exit(c):
    z=c['position']
    if FIXED:return 'fixed_150' if c['elapsed']>=150 else None
    return sell_rule(c['elapsed'],z['age_seconds'],z['net_profit']/z['cost'])

ENABLED = True

STRATEGY = {'name': 'I3.1_中段净收益预测_中段等价退出', 'series': 'I', 'version': '3.1', 'category': '开局/追价', 'mode': 'momentum', 'family_principle': '开局观察现货领先与买盘，中段按可成交净回款退出。', 'stake': 1.0, 'min_stake': 1.0, 'max_stake': 1.0, 'daily_safety_buffer': 0.5, 'entry_start': 20, 'entry_end': 81, 'lookback': 1, 'trend_lookback': 120, 'history_lookback_seconds': 300, 'continuous_lookback_seconds': 120, 'min_clean_rounds': 0, 'min_speed': 0.0, 'min_impulse': 0.0, 'min_distance': 0.0, 'min_entry_ask': 0.35, 'max_entry_ask': 0.7, 'max_spread': 0.0200001, 'tp': None, 'stop_loss': None, 'exit_remaining': 125, 'flip_multiple': 0.0, 'flip_min_impulse': 9999.0, 'allow_reentry': False}

VERSION = 3

THRESHOLD = 0.010455581670281081

FIXED = False

MODEL = {'intercept': -0.0321684386761264, 'mean': [0.5971822829131654, 0.01445160979678572, 0.2936076223728501, 0.5254854362011001, 0.5433542186026389, 0.4992755140160748, 0.942669885576617, 0.48598989480811144, 0.022761720265468285, 0.023617647293331764, -0.029258969644064464, 7.473622144282815, 0.010157583033213296, 0.02628497398959584, 0.2608078577560864, 1.1613326366227834, 0.9628529294839454, 0.41936668000533533, 0.05065191508993691, -0.44339437156054196, 0.1741132887128237, -0.005641322350732708, 0.6798201456806586, 0.6733769832699658], 'sd': [0.06981749164132171, 0.051711883653086765, 0.2500233759551803, 1.6128957964010306, 0.900537020362262, 1.002228055686889, 0.8333936601074359, 0.39823822296755146, 0.05455913906734399, 0.08946152817009036, 0.5981676640991315, 0.5899142838299483, 0.001245390669539544, 0.055479795469986014, 0.26214102919268045, 1.0759762232278278, 0.5103062158582239, 0.19818931858694144, 0.1525510005470404, 1.2478372712236214, 0.7691845132764309, 0.6303308141040801, 0.9795541334092734, 0.7482677030456394], 'coef': [0.013253858123916875, -0.010830069238180922, 0.0028124129307584753, 0.007016657310307195, 0.00551774907940028, 0.0051565740862441626, 0.0056280783856419775, -0.014176126216287834, 0.0055081912805307965, -0.003618760468925449, 0.004348305182965847, -0.0029749967485795175, 0.014195278994213368, -0.005871107399602097, 0.0003509416649532994, 0.0048512508013288285, 0.011102586884565998, -0.014289516483894888, -0.008328010072623331, 0.00023475332754496373, 0.0027053398768724537, 0.003653946072130909, 0.008420868311753605, 0.004643839924782312]}
