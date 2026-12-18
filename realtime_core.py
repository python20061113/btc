"""Shared read-only market transport; real execution never waits for paper work.

Importing this module opens no connections and starts no workers.
"""
import copy
import threading
import time
from collections import deque

_lock = threading.RLock()
_transport = None
_clients = {}
_real_frame = None
_real_account = None
_sequence = 0
_latencies = deque(maxlen=64)
_leases = {}


def _clone(frame):
    # History tuples are append-only snapshots. Sessions copy newly consumed rows.
    history = {k: v for k, v in frame.items() if k.startswith('_shared_')}
    result = copy.deepcopy({k: v for k, v in frame.items() if not k.startswith('_shared_')})
    result.update(history)
    return result


def _emit(kind, text):
    with _lock:
        listeners = list(_clients.values())
    for client in listeners:
        try:client.emit(kind, text)
        except Exception:pass


class SharedFeed:
    def __init__(self, key, emit, role='paper'):
        self.key, self.emit, self.role = key, emit, role
        self.started = False

    def start(self):
        global _transport
        with _lock:
            if self.started:return
            if self.role == 'real' and any(c.role == 'real' for c in _clients.values()):
                raise RuntimeError('已有真实执行引擎，拒绝重复启动')
            if _transport is None:
                from live_simulator import LiveFeed
                _transport = LiveFeed(self.key, _emit)
                _transport.start()
            _clients[id(self)] = self
            self.started = True
        self.emit('status', '使用应用内共用行情；真实执行独立，模拟不占用下单队列')

    def stop(self):
        global _transport, _real_frame, _real_account
        old = None
        with _lock:
            _clients.pop(id(self), None)
            self.started = False
            if self.role == 'real':_real_frame = _real_account = None
            if not _clients:
                old, _transport = _transport, None
        if old is not None:old.stop()

    def snapshot(self, signal_max_age_seconds=2):
        global _real_frame, _sequence
        with _lock:
            raw = _transport
            real_active = any(c.role == 'real' for c in _clients.values())
            frame = _real_frame
        if raw is None:raise RuntimeError('行情连接尚未启动')
        if self.role == 'paper' and real_active:
            # Never delay real to obtain consensus with a paper consumer.
            if frame is not None and int(time.time()*1000)-frame['now_ms'] <= 1500:
                result = _clone(frame)
                with _lock:
                    account = dict(_real_account) if _real_account is not None else None
                if account is not None:
                    result['_real_account'] = account
                    return result
            return dict(now_ms=int(time.time()*1000), round=None, book=None, reference=None,
                        spot=None, quotes={}, connected=False, tradable=False,
                        _alignment_wait=True)
        frame = raw.snapshot(signal_max_age_seconds)
        with _lock:
            _sequence += 1
            frame['_snapshot_id'] = _sequence
            frame['_clock_source'] = 'real' if self.role == 'real' else 'shared_market'
            if _latencies:
                ordered=sorted(_latencies)
                frame['_real_execution_delay_ms']=ordered[min(len(ordered)-1,int(len(ordered)*0.9))]
            elif self.role=='real':frame['_execution_calibrating']=True
            if self.role == 'real':_real_frame = _clone(frame)
        return frame

    def publish_account(self, context, slippage_bps):
        # In-process copy only; real execution never waits for a paper account.
        global _real_account
        if self.role != 'real':return
        data = {key:context[key] for key in ('available_cash','daily_realized_pnl','total_realized_pnl')}
        data['slippage_bps'] = slippage_bps
        with _lock:_real_account = data

    def chart_snapshot(self):
        """Small read-only price view; does not run strategies or copy books."""
        with _lock:raw = _transport
        return raw.chart_snapshot() if raw is not None else None

    def mark_market_restricted(self, market_id, reason):
        with _lock:raw = _transport
        if raw is not None:raw.mark_market_restricted(market_id,reason)

    def execution_snapshot(self, market_id):
        # Execution uses the freshest available book, independent of paper clock.
        with _lock:raw = _transport
        if raw is None:return None
        frame = raw.snapshot()
        info = frame.get('round') or {}
        if int(info.get('market_id', -1)) != int(market_id):return None
        return frame


def lower_paper_priority():
    try:
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.windll.kernel32
        kernel.GetCurrentThread.restype=wintypes.HANDLE
        kernel.SetThreadPriority.argtypes=(wintypes.HANDLE,ctypes.c_int)
        kernel.SetThreadPriority(kernel.GetCurrentThread(), -1)
    except (AttributeError,OSError):pass


def record_real_latency(source_ms, executed_ms):
    if source_ms is None or executed_ms is None:return
    delay=int(executed_ms)-int(source_ms)
    if not 0<=delay<=90000:return
    with _lock:_latencies.append(delay)


class AccountExecutionLease:
    """One real executor per verified account, including other app processes."""
    def __init__(self, account):
        import os
        import hashlib
        self.tag=hashlib.sha256(str(account).strip().lower().encode()).hexdigest()[:24]
        self.handle=None;self.owner=threading.get_ident();self.released=False
        with _lock:
            if self.tag in _leases:raise RuntimeError('该账户已有真实执行进程，拒绝重复启动')
            if os.name=='nt':
                import ctypes
                from ctypes import wintypes
                self.kernel=ctypes.WinDLL('kernel32',use_last_error=True)
                self.kernel.CreateMutexW.argtypes=(ctypes.c_void_p,wintypes.BOOL,wintypes.LPCWSTR)
                self.kernel.CreateMutexW.restype=wintypes.HANDLE
                self.kernel.WaitForSingleObject.argtypes=(wintypes.HANDLE,wintypes.DWORD)
                self.kernel.ReleaseMutex.argtypes=(wintypes.HANDLE,)
                self.kernel.CloseHandle.argtypes=(wintypes.HANDLE,)
                self.handle=self.kernel.CreateMutexW(None,False,'Local\\BTC5M_RealExecutor_'+self.tag)
                if not self.handle:raise OSError('无法创建真实账户执行锁')
                status=self.kernel.WaitForSingleObject(self.handle,0)
                if status not in (0,0x80):
                    self.kernel.CloseHandle(self.handle);self.handle=None
                    raise RuntimeError('另一个进程正在使用该账户真实交易，拒绝重复启动')
            _leases[self.tag]=self

    def release(self):
        with _lock:
            if self.released:return
            if self.handle:
                if threading.get_ident()!=self.owner:return
                self.kernel.ReleaseMutex(self.handle);self.kernel.CloseHandle(self.handle)
                self.handle=None
            self.released=True;_leases.pop(self.tag,None)
