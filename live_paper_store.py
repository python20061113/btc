"""Persistent realtime paper history. Importing starts no tasks or connections."""
import json
import math
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone, timedelta

TZ = timezone(timedelta(hours=8))


class PaperHistory:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), timeout=3, check_same_thread=False)
        try:
            page_count = self.db.execute('PRAGMA page_count').fetchone()[0]
            if page_count == 0:
                self.db.execute('PRAGMA auto_vacuum=INCREMENTAL')
        except sqlite3.DatabaseError:
            pass
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS sessions(
              id TEXT PRIMARY KEY, started_ms INTEGER NOT NULL, ended_ms INTEGER, status TEXT NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS single_running_session ON sessions(status) WHERE status='running';
            CREATE TABLE IF NOT EXISTS states(
              session TEXT NOT NULL, strategy TEXT NOT NULL, stamp INTEGER NOT NULL, day TEXT NOT NULL,
              row_json TEXT NOT NULL, PRIMARY KEY(session,strategy,stamp));
            CREATE INDEX IF NOT EXISTS state_time ON states(session,stamp);
            CREATE INDEX IF NOT EXISTS state_day ON states(session,strategy,day,stamp);
            CREATE TABLE IF NOT EXISTS trades(
              id INTEGER PRIMARY KEY, session TEXT NOT NULL, strategy TEXT NOT NULL,
              stamp INTEGER NOT NULL, day TEXT NOT NULL, pnl REAL, fees REAL, doc TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS trade_lookup ON trades(session,strategy,day,stamp,id);
            CREATE TABLE IF NOT EXISTS events(
              id INTEGER PRIMARY KEY, session TEXT NOT NULL, strategy TEXT NOT NULL,
              stamp INTEGER NOT NULL, kind TEXT NOT NULL, doc TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS event_lookup ON events(session,strategy,stamp,id);
            CREATE TABLE IF NOT EXISTS profiles(session TEXT, strategy TEXT, doc TEXT,
              PRIMARY KEY(session,strategy));
            CREATE TABLE IF NOT EXISTS market_frames(session TEXT, stamp INTEGER, doc TEXT,
              PRIMARY KEY(session,stamp));
        ''')
        self.db.commit()
        self._last_rows = {}
        self._last_row_core = {}
        self._last_row_stamp = {}
        self._last_market_key = {}
        self._last_market_stamp = {}
        self._last_prune_ms = 0

    @staticmethod
    def _sanitize_row(row):
        clean = dict(row)
        pos = clean.get('position')
        if isinstance(pos, dict):
            clean['position'] = {
                k: pos[k] for k in (
                    'round_id', 'side', 'shares', 'cost', 'proceeds', 'flipped',
                    'entry_ms', 'entry_elapsed', 'target', 'end_ms',
                    'hold_to_settlement', 'entry_ask', 'entry_bid', 'fees_usdt',
                ) if k in pos
            }
        pend = clean.get('pending')
        if isinstance(pend, dict):
            clean['pending'] = {
                k: pend[k] for k in (
                    'kind', 'due_ms', 'round_id', 'side', 'amount',
                    'entry_elapsed', 'limit_price',
                ) if k in pend
            }
        for fld in ('unrealized_pnl', 'known_net_profit'):
            val = clean.get(fld)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                clean[fld] = round(val, 2)
        return clean

    @staticmethod
    def encode(value):
        def clean(item):
            if isinstance(item,float) and not math.isfinite(item):return None
            if isinstance(item,dict):return {str(k):clean(v) for k,v in item.items()}
            if isinstance(item,(list,tuple)):return [clean(v) for v in item]
            return item
        return json.dumps(clean(value), ensure_ascii=False, separators=(',', ':'), allow_nan=False)

    def begin(self, stamp):
        sid = uuid.uuid4().hex
        with self.lock, self.db:
            # Caller holds the single paper-writer OS lease. Never resume trading
            # automatically after a crash; preserve the old session for review.
            self.db.execute("UPDATE sessions SET status='interrupted' WHERE status='running'")
            self.db.execute('INSERT INTO sessions VALUES(?,?,NULL,?)', (sid, stamp, 'running'))
        self._last_rows.clear()
        self._last_row_core.clear()
        self._last_row_stamp.clear()
        self._last_market_key.clear()
        self._last_market_stamp.clear()
        self._last_prune_ms = stamp
        try:
            self.prune_history(compact_running=False)
        except sqlite3.DatabaseError:
            pass
        return sid

    def save_profile(self, sid, name, profile):
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO profiles VALUES(?,?,?)',(sid,name,self.encode(profile)))

    def set_status(self, sid, status, ended=False):
        if not sid:
            return
        with self.lock, self.db:
            self.db.execute('UPDATE sessions SET status=?,ended_ms=CASE WHEN ? THEN ? ELSE ended_ms END WHERE id=?',
                            (status, ended, int(time.time()*1000), sid))
        if ended or status in ('ended', 'paused'):
            try:
                self.prune_history(compact_running=False)
            except sqlite3.DatabaseError:
                pass

    def sessions(self):
        with self.lock:
            return self.db.execute('SELECT id,started_ms,ended_ms,status FROM sessions ORDER BY started_ms DESC').fetchall()

    def record_event(self, sid, name, event):
        with self.lock:
            self.db.execute('INSERT INTO events(session,strategy,stamp,kind,doc) VALUES(?,?,?,?,?)',
                            (sid,name,int(event.get('time',time.time())*1000),event.get('kind',''),self.encode(event)))

    def record_trade(self, sid, name, trade):
        stamp = int(trade['exit_ms'])
        day = datetime.fromtimestamp(stamp/1000,TZ).strftime('%Y-%m-%d')
        with self.lock:
            self.db.execute('INSERT INTO trades(session,strategy,stamp,day,pnl,fees,doc) VALUES(?,?,?,?,?,?,?)',
                            (sid,name,stamp,day,trade.get('pnl'),trade.get('fees_usdt'),self.encode(trade)))

    def trade_count(self, sid, name):
        with self.lock:
            return self.db.execute('SELECT count(*) FROM trades WHERE session=? AND strategy=?',(sid,name)).fetchone()[0]

    def iter_trades(self, sid, name):
        # Separate read snapshot; fetch in bounded pages instead of retaining a list.
        conn=sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)
        try:
            cursor=conn.execute('SELECT doc FROM trades WHERE session=? AND strategy=? ORDER BY stamp,id',(sid,name))
            while True:
                batch=cursor.fetchmany(128)
                if not batch:break
                for row in batch:yield json.loads(row[0])
        finally:conn.close()

    def _delete_rowids(self, table, rowids, batch_size=500):
        deleted = 0
        chunk_size = min(int(batch_size), 500)
        for i in range(0, len(rowids), chunk_size):
            chunk = rowids[i:i + chunk_size]
            marks = ','.join('?' * len(chunk))
            with self.lock, self.db:
                cur = self.db.execute(f'DELETE FROM {table} WHERE rowid IN ({marks})', chunk)
                deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else len(chunk)
        return deleted

    def prune_history(self, keep_sessions=10, running_window_ms=7200000, compact_running=True, batch_size=2000):
        now_ms = int(time.time() * 1000)
        total_deleted = {'sessions': 0, 'states': 0, 'market_frames': 0, 'events': 0, 'trades': 0, 'profiles': 0}
        with self.lock:
            sessions = self.db.execute(
                'SELECT id, started_ms, ended_ms, status FROM sessions ORDER BY started_ms DESC'
            ).fetchall()
        non_running = [s for s in sessions if s[3] != 'running']
        running_ids = [s[0] for s in sessions if s[3] == 'running']
        delete_sids = []
        retained_sids = []
        for sid, sm, em, _ in non_running:
            with self.lock:
                tr_cnt = self.db.execute('SELECT count(*) FROM trades WHERE session=?', (sid,)).fetchone()[0]
            short_ended = em is not None and (em - sm) < 600000
            stale_unended = em is None and (now_ms - sm) > 3600000
            if tr_cnt == 0 and (short_ended or stale_unended):
                delete_sids.append(sid)
            elif len(retained_sids) >= int(keep_sessions):
                delete_sids.append(sid)
            else:
                retained_sids.append(sid)

        for sid in delete_sids:
            for tbl in ('states', 'market_frames', 'events', 'trades', 'profiles'):
                with self.lock:
                    rids = [r[0] for r in self.db.execute(f'SELECT rowid FROM {tbl} WHERE session=?', (sid,)).fetchall()]
                if rids:
                    total_deleted[tbl] += self._delete_rowids(tbl, rids, batch_size=batch_size)
            with self.lock, self.db:
                cur = self.db.execute('DELETE FROM sessions WHERE id=?', (sid,))
                total_deleted['sessions'] += cur.rowcount if cur.rowcount > 0 else 0

        for sid in retained_sids:
            with self.lock:
                keep_st = {r[0] for r in self.db.execute(
                    'SELECT rowid FROM states WHERE session=? AND (strategy, day, stamp) IN '
                    '(SELECT strategy, day, max(stamp) FROM states WHERE session=? GROUP BY strategy, day)',
                    (sid, sid),
                ).fetchall()}
                all_st = [r[0] for r in self.db.execute('SELECT rowid FROM states WHERE session=?', (sid,)).fetchall()]
            del_st = [rid for rid in all_st if rid not in keep_st]
            if del_st:
                total_deleted['states'] += self._delete_rowids('states', del_st, batch_size=batch_size)

            with self.lock:
                bounds = self.db.execute('SELECT min(stamp), max(stamp) FROM market_frames WHERE session=?', (sid,)).fetchone()
                del_mf = []
                if bounds and bounds[0] is not None:
                    del_mf = [r[0] for r in self.db.execute(
                        'SELECT rowid FROM market_frames WHERE session=? AND stamp!=? AND stamp!=?',
                        (sid, bounds[0], bounds[1]),
                    ).fetchall()]
            if del_mf:
                total_deleted['market_frames'] += self._delete_rowids('market_frames', del_mf, batch_size=batch_size)

            with self.lock:
                del_ev = [r[0] for r in self.db.execute(
                    "SELECT rowid FROM events WHERE session=? AND kind='diagnostic'", (sid,),
                ).fetchall()]
            if del_ev:
                total_deleted['events'] += self._delete_rowids('events', del_ev, batch_size=batch_size)

        if compact_running:
            for sid in running_ids:
                with self.lock:
                    bounds = self.db.execute('SELECT min(stamp), max(stamp) FROM market_frames WHERE session=?', (sid,)).fetchone()
                if not bounds or bounds[1] is None:
                    continue
                cutoff = int(bounds[1]) - int(running_window_ms)
                with self.lock:
                    del_mf = [r[0] for r in self.db.execute(
                        'SELECT rowid FROM market_frames WHERE session=? AND stamp<? AND stamp!=?',
                        (sid, cutoff, bounds[0]),
                    ).fetchall()]
                    keep_old_st = {r[0] for r in self.db.execute(
                        'SELECT rowid FROM states WHERE session=? AND stamp<? AND (strategy, day, stamp) IN '
                        '(SELECT strategy, day, max(stamp) FROM states WHERE session=? GROUP BY strategy, day)',
                        (sid, cutoff, sid),
                    ).fetchall()}
                    old_st = [r[0] for r in self.db.execute(
                        'SELECT rowid FROM states WHERE session=? AND stamp<?', (sid, cutoff),
                    ).fetchall()]
                if del_mf:
                    total_deleted['market_frames'] += self._delete_rowids('market_frames', del_mf, batch_size=batch_size)
                del_st = [rid for rid in old_st if rid not in keep_old_st]
                if del_st:
                    total_deleted['states'] += self._delete_rowids('states', del_st, batch_size=batch_size)

        if any(total_deleted.values()):
            try:
                with self.lock, self.db:
                    if self.db.execute('PRAGMA auto_vacuum').fetchone()[0] == 2:
                        self.db.execute('PRAGMA incremental_vacuum(200)')
            except sqlite3.DatabaseError:
                pass
        return total_deleted

    def save_frame(self, sid, stamp, rows, market=None, force=False):
        stamp = int(stamp)
        with self.lock, self.db:
            if market is not None:
                mkey = (
                    sid,
                    market.get('round_id'),
                    market.get('status'),
                    bool(market.get('connected')),
                )
                last_m_stamp = self._last_market_stamp.get(sid, -1)
                if force or self._last_market_key.get(sid) != mkey or (stamp - last_m_stamp >= 10000):
                    self.db.execute(
                        'INSERT OR REPLACE INTO market_frames VALUES(?,?,?)',
                        (sid, stamp, self.encode(market)),
                    )
                    self._last_market_key[sid] = mkey
                    self._last_market_stamp[sid] = stamp
            for row in rows:
                clean = self._sanitize_row(row)
                name = clean['strategy']
                key = (sid, name)
                pos = clean.get('position')
                pend = clean.get('pending')
                core = (
                    round(float(clean.get('realized_pnl') or 0.0), 6),
                    int(clean.get('closed_rounds') or 0),
                    int(clean.get('winning_rounds') or 0),
                    int(clean.get('losing_rounds') or 0),
                    clean.get('risk_status'),
                    clean.get('day'),
                    round(float(clean.get('day_fees') or 0.0), 6),
                    clean.get('entry_available'),
                    clean.get('risk_note'),
                    clean.get('position_text'),
                    pos.get('round_id') if isinstance(pos, dict) else None,
                    pos.get('side') if isinstance(pos, dict) else None,
                    pend.get('kind') if isinstance(pend, dict) else None,
                    round(float(clean.get('cash') or 0.0), 6),
                    round(float(clean.get('fees_usdt') or 0.0), 6),
                    int(clean.get('unresolved') or 0),
                )
                last_core = self._last_row_core.get(key)
                last_stamp = self._last_row_stamp.get(key, -1)
                core_changed = (last_core != core)
                doc = self.encode(clean)
                if not force:
                    if self._last_rows.get(key) == doc:
                        continue
                    if not core_changed and (stamp - last_stamp < 15000):
                        continue
                self.db.execute(
                    'INSERT OR REPLACE INTO states VALUES(?,?,?,?,?)',
                    (sid, name, stamp, clean['day'], doc),
                )
                self._last_rows[key] = doc
                self._last_row_core[key] = core
                self._last_row_stamp[key] = stamp
        if stamp - self._last_prune_ms >= 600000:
            self._last_prune_ms = stamp
            try:
                self.prune_history(compact_running=True)
            except sqlite3.DatabaseError:
                pass

    def flush(self):
        with self.lock:self.db.commit()

    def rows(self, sid, as_of=None):
        if not sid:return []
        as_of=int(as_of if as_of is not None else time.time()*1000)
        with self.lock:
            data=self.db.execute('''SELECT s.row_json FROM profiles p JOIN states s
                ON s.session=p.session AND s.strategy=p.strategy WHERE p.session=?
                AND s.stamp=(SELECT max(stamp) FROM states WHERE session=p.session
                             AND strategy=p.strategy AND stamp<=?)''',(sid,as_of)).fetchall()
        return [json.loads(row[0]) for row in data]

    def neighbour(self, sid, stamp, direction):
        op,aggregate=('<','max') if direction<0 else ('>','min')
        with self.lock:
            return self.db.execute(f'SELECT {aggregate}(stamp) FROM market_frames WHERE session=? AND stamp{op}?',(sid,stamp)).fetchone()[0]

    def bounds(self, sid):
        with self.lock:
            return self.db.execute('SELECT min(stamp),max(stamp) FROM market_frames WHERE session=?',(sid,)).fetchone()

    def performance(self, sid):
        with self.lock:
            row=self.db.execute('SELECT doc FROM market_frames WHERE session=? ORDER BY stamp DESC LIMIT 1',(sid,)).fetchone()
        return json.loads(row[0]).get('performance',{}) if row else {}

    def daily_rows(self, sid, name, as_of=None):
        end=int(as_of if as_of is not None else time.time()*1000)
        with self.lock:
            data=self.db.execute('''SELECT s.day,s.row_json FROM states s JOIN
                (SELECT day,max(stamp) stamp FROM states WHERE session=? AND strategy=? AND stamp<=? GROUP BY day) x
                ON s.day=x.day AND s.stamp=x.stamp WHERE s.session=? AND s.strategy=? ORDER BY s.day DESC''',
                (sid,name,end,sid,name)).fetchall()
            result=[]
            for day,doc in data:
                state=json.loads(doc)
                n,pnl,wins,losses=self.db.execute('''SELECT count(*),coalesce(sum(pnl),0),
                    coalesce(sum(pnl>0),0),coalesce(sum(pnl<0),0) FROM trades
                    WHERE session=? AND strategy=? AND day=? AND stamp<=?''',(sid,name,day,end)).fetchone()
                result.append(dict(day=day,known_net_profit=pnl,fees_usdt=state.get('day_fees',0.),
                                   closed_rounds=n,winning_rounds=wins,losing_rounds=losses,
                                   risk_status=state.get('risk_status','正常'),trades=[],
                                   risk_note=state.get('risk_note',''),
                                   uncertain_rounds=state.get('day_uncertain',0),
                                   liquidation_time=state.get('liquidation_time',''),liquidation_loss=state.get('liquidation_loss'),
                                   note='模拟开始至当前累计；逐笔记录分页从磁盘读取'))
            return result

    def trade_page(self, sid, name, day, offset=0, limit=100, as_of=None):
        end=int(as_of if as_of is not None else time.time()*1000)
        args=(sid,name,day,end)
        with self.lock:
            count=self.db.execute('SELECT count(*) FROM trades WHERE session=? AND strategy=? AND day=? AND stamp<=?',args).fetchone()[0]
            rows=self.db.execute('SELECT doc FROM trades WHERE session=? AND strategy=? AND day=? AND stamp<=? ORDER BY stamp,id LIMIT ? OFFSET ?',args+(limit,offset)).fetchall()
        return [json.loads(row[0]) for row in rows],count

    def event_page(self, sid, name, day, offset=0, limit=100, as_of=None):
        start=int(datetime.strptime(day,'%Y-%m-%d').replace(tzinfo=TZ).timestamp()*1000)
        end=min(start+86400000,int(as_of if as_of is not None else time.time()*1000)+1)
        args=(sid,name,start,end)
        with self.lock:
            count=self.db.execute('SELECT count(*) FROM events WHERE session=? AND strategy=? AND stamp>=? AND stamp<?',args).fetchone()[0]
            data=self.db.execute('SELECT stamp,kind,doc FROM events WHERE session=? AND strategy=? AND stamp>=? AND stamp<? ORDER BY stamp,id LIMIT ? OFFSET ?',args+(limit,offset)).fetchall()
        rows=[]
        for stamp,kind,doc in data:
            event=json.loads(doc)
            rows.append(dict(exit_ms=stamp,side=event.get('side'),pnl=event.get('pnl'),fees_usdt=event.get('fees_usdt'),
                             reason='[%s] %s'%(kind,event.get('text',''))))
        return rows,count

    def export(self, sid, path):
        # Stream trades: exporting a long session does not load every fill in RAM.
        self.flush()
        rows=self.rows(sid)
        with self.lock:
            session=self.db.execute('SELECT started_ms,ended_ms FROM sessions WHERE id=?',(sid,)).fetchone()
        path=Path(path);temp=path.with_suffix(path.suffix+'.tmp')
        with temp.open('w',encoding='utf-8') as output:
            output.write('{"mode":"multi_strategy","strategy":"多策略实时模拟","strategy_count":'+str(len(rows))+',"total_realized_pnl":'+self.encode(sum(r.get('realized_pnl',0.) for r in rows))+',"session_id":'+self.encode(sid)+',"strategies":[')
            for i,row in enumerate(rows):
                if i:output.write(',')
                payload=dict(row,strategy_profile=row.get('profile'),realized_pnl=row.get('realized_pnl',0),
                             closed_trades=row.get('closed_rounds',0),daily_rows=self.daily_rows(sid,row['strategy']),
                             ending_cash=row.get('cash'),wins=row.get('winning_rounds',0),losses=row.get('losing_rounds',0))
                if session:
                    start,end=session;end=end or int(time.time()*1000)
                    payload.update(started_at=datetime.fromtimestamp(start/1000,TZ).strftime('%Y-%m-%d %H:%M:%S'),
                                   ended_at=datetime.fromtimestamp(end/1000,TZ).strftime('%Y-%m-%d %H:%M:%S'),duration_seconds=(end-start)//1000)
                with self.lock:
                    profile=self.db.execute('SELECT doc FROM profiles WHERE session=? AND strategy=?',(sid,row['strategy'])).fetchone()
                if profile:payload['strategy_profile']=json.loads(profile[0])
                output.write(self.encode(payload)[:-1]+',"trades":[')
                for j,trade in enumerate(self.iter_trades(sid,row['strategy'])):
                    if j:output.write(',')
                    output.write(self.encode(trade))
                output.write(']}')
            output.write(']}')
        temp.replace(path)


class DiskTrades:
    def __init__(self, history, sid, strategy):
        self.history,self.sid,self.strategy=history,sid,strategy
        self.count=history.trade_count(sid,strategy)
        self.last=None
    def append(self, trade):
        self.history.record_trade(self.sid,self.strategy,trade)
        self.count+=1
        self.last=dict(trade)
    def __len__(self):return self.count
    def __iter__(self):return self.history.iter_trades(self.sid,self.strategy)
