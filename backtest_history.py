"""Read and index one backtest window. All strategy workers share the immutable columns."""
import bisect
import math
import mmap
import os
import struct
import time
from contextlib import closing, contextmanager, nullcontext
from tempfile import TemporaryDirectory
from pathlib import Path

from market_data_quality import REFERENCE_QUARANTINES_MS
from strategy_runtime import DEFAULT_MAX_GAP_MS


# The recorder schema uses SQLite REAL (binary64), including millisecond stamps.
# SQLite returns NULL for NaN. Keep NULL distinct from 0 when exposing rows.
_SAMPLE = struct.Struct('=9d')
_FIELDS = ('ts', 'ms', 'rid', 'target', 'ref', 'event', 'received', 'connected',
           'spot', 'spot_event', 'spot_recv', 'imputed')


def _sample(row, ids):
    ts, ms, rid, target, ref, event, received, connected, imputed = row
    return (ts, ms, ids[int(rid)], None if math.isnan(target) else target,
            None if math.isnan(ref) else ref, None if math.isnan(event) else event,
            None if math.isnan(received) else received,
            None if math.isnan(connected) else connected, bool(imputed))


class Samples:
    """Decode just the active round. A round may occupy several disjoint spans."""
    def __init__(self, buffer, ids, spans):
        self.buffer, self.ids, self.spans = buffer, ids, spans
        self.start = self.stop = 0
        self.rows = []

    def __len__(self):
        return len(self.buffer) // _SAMPLE.size

    def __getitem__(self, i):
        if self.start <= i < self.stop:
            return self.rows[i - self.start]
        if i < 0:
            i += len(self)
        if not 0 <= i < len(self):
            raise IndexError(i)
        return _sample(_SAMPLE.unpack_from(self.buffer, i * _SAMPLE.size), self.ids)

    def for_round(self, key):
        spans = self.spans.get(key, ())
        if len(spans) == 1 and spans[0] == (self.start, self.stop):
            return self.rows
        rows = []
        for start, stop in spans:
            block = self.buffer[start * _SAMPLE.size:stop * _SAMPLE.size]
            rows.extend(_sample(row, self.ids) for row in _SAMPLE.iter_unpack(block))
        if len(spans) == 1:
            self.start, self.stop = spans[0]
            self.rows = rows
        return rows


class RoundSamples:
    def __init__(self, samples):
        self.samples = samples

    def __contains__(self, key):
        return key in self.samples.spans

    def __getitem__(self, key):
        if key not in self:
            raise KeyError(key)
        return self.samples.for_round(key)

    def get(self, key, default=None):
        return self[key] if key in self else default


def _read_samples(db, config, checkpoint, progress):
    import numpy as np
    start = config.get('_range_start_ms')
    end = config.get('_range_end_ms')
    where, params = [], []
    if start is not None:
        keys = ('stability_lookback_seconds', 'lookback', 'trend_lookback',
                'history_lookback_seconds', 'continuous_lookback_seconds')
        longest = max((float(p.get(k) or 0) for p in config['profiles'] for k in keys), default=0)
        where.append('ts>=?')
        params.append(start / 1000.0 - max(7200.0, longest + 600.0) - 60.0)
    if end is not None:
        where.append('ts<=?')
        params.append(end / 1000.0 + 600.0)
    cols = {r[1] for r in db.execute('PRAGMA table_info(samples)')}
    select = ['ts', 'sample_ms', 'round_id', 'target_price', 'reference_price',
              'reference_event_ms', 'reference_recv_ms', 'book_connected']
    select.extend(k if k in cols else 'NULL' for k in ('spot_price', 'spot_event_ms', 'spot_recv_ms'))
    # Index (ts, round_id) is already present on the long-running recorder.
    sql = 'SELECT ' + ','.join(select) + ' FROM samples'
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    with closing(db.cursor()) as cur:
        cur.row_factory = None
        cur.execute(sql + ' ORDER BY ts', params)
        dtype = np.dtype([(key, 'f8' if key != 'rid' else 'i8') for key in _FIELDS])
        codes, blocks = {}, []
        count, last = 0, 0
        while True:
            checkpoint()
            rows = cur.fetchmany(16384)
            if not rows:
                break
            # No Python object per tick survives the batch; in particular, don't
            # keep millions of duplicate round-name strings.
            def encoded():
                for ts, ms, rid, target, ref, event, received, connected, spot, se, sr in rows:
                    code = codes.setdefault(rid, len(codes))
                    yield ts, ms, code, target, ref, event, received, connected, spot, se, sr, 0
            blocks.append(np.fromiter(encoded(), dtype=dtype, count=len(rows)))
            count += len(rows)
            if time.monotonic() - last >= .25:
                progress('正在读取历史行情，已读 {:,} 条采样'.format(count))
                last = time.monotonic()
    if not count:
        raise ValueError('选定范围内没有采样，请扩大时间范围。')
    progress('正在校验 {:,} 条历史采样的时间顺序'.format(count))
    checkpoint()
    a = np.concatenate(blocks) if len(blocks) > 1 else blocks[0]
    blocks.clear()
    missing = np.isnan(a['ms'])
    if missing.any():
        a['ms'][missing] = a['ts'][missing] * 1000
    # Prior SQL ordered NULL first, then sample_ms and ts; its Python pass
    # stably sorted the effective stamp (including ts*1000 for NULL).
    if (a['ms'][1:] < a['ms'][:-1]).any() or missing.any():
        a = a[np.lexsort((a['ts'], ~missing, a['ms']))]
    return a, tuple(None if rid is None else str(rid) for rid in codes)


def _spans(a, ids):
    import numpy as np
    cuts = np.flatnonzero(a['rid'][1:] != a['rid'][:-1]) + 1
    result = {}
    start = 0
    for end in cuts.tolist() + [len(a)]:
        result.setdefault(ids[a['rid'][start]], []).append((start, end))
        start = end
    return result


def _fill_tiny_gaps(a, ids, rounds, limit, checkpoint):
    import numpy as np
    spans = _spans(a, ids)
    extra = []
    for i, r in enumerate(rounds):
        if not i % 128:
            checkpoint()
        ranges = spans.get(r['id'])
        start, end = r['start'], r['end']
        if not ranges or abs(float(end) - float(start) - 300) > .01:
            continue
        seconds = {int(t) for lo, hi in ranges for t in a['ts'][lo:hi] if start <= t < end}
        missing = sorted(set(range(int(start), int(end))) - seconds)
        if not 0 < len(missing) <= limit:
            continue
        for second in missing:
            ms = second * 1000 + 999
            j = bisect.bisect_right(a['ms'], ms) - 1
            if j < 0 or ms - a['ms'][j] > 3000:
                continue
            # Only original observations can supply a fill, never another fill.
            row = a[j].copy()
            row['ts'], row['ms'] = second, ms
            row['rid'], row['target'], row['imputed'] = a['rid'][ranges[0][0]], r['target'], 1
            extra.append(row)
    if extra:
        a = np.concatenate((a, np.asarray(extra, dtype=a.dtype)))
        a = a[np.argsort(a['ms'], kind='stable')]
        spans = _spans(a, ids)
    return a, spans


def _prices(a, price, event, received):
    import numpy as np
    values, stamps, recvs = a[price], a[event], a[received]
    stamps = np.where(np.isnan(stamps) | (stamps == 0), a['ms'], stamps)
    valid = np.isfinite(values) & (stamps <= a['ms']) & (np.isnan(recvs) | (recvs <= a['ms']))
    for start, end in REFERENCE_QUARANTINES_MS:
        valid &= ~((start <= stamps) & (stamps < end))
    avail = np.where(np.isnan(recvs) | (recvs <= 0), np.maximum(stamps, a['ms']), np.maximum(stamps, recvs))
    stamps = stamps[valid].astype(np.int64)
    values = values[valid]
    avail = avail[valid].astype(np.int64)
    # The old append loop ignored out-of-order events and replaced equal
    # timestamps with the last accepted value, even across ignored rows.
    keep = stamps == np.maximum.accumulate(stamps)
    stamps, values, avail = stamps[keep], values[keep], avail[keep]
    if len(stamps):
        changed = np.r_[True, (stamps[1:] != stamps[:-1]) | (values[1:] != values[:-1])]
        stamps, values, avail = stamps[changed], values[changed], avail[changed]
        keep = np.r_[stamps[1:] != stamps[:-1], True]
        stamps, values, avail = stamps[keep], values[keep], avail[keep]
        avail = np.maximum.accumulate(avail)
    origins = np.zeros(len(stamps), dtype=np.uint32)
    gaps = np.flatnonzero(np.diff(stamps) > DEFAULT_MAX_GAP_MS) + 1
    origins[gaps] = gaps
    np.maximum.accumulate(origins, out=origins)
    return stamps, values, origins, avail


def prepare_history(db, config, limit, checkpoint, progress):
    """Prepare all columns once, under the caller's read-only transaction."""
    checkpoint()
    progress('正在按时间索引读取历史行情')
    a, ids = _read_samples(db, config, checkpoint, progress)
    import numpy as np
    checkpoint()
    progress('正在核对五分钟窗口和采样断点')
    rounds = [dict(r) for r in db.execute('SELECT id,start,end,target FROM rounds ORDER BY start')]
    a, spans = _fill_tiny_gaps(a, ids, rounds, limit, checkpoint)
    del rounds
    checkpoint()
    progress('正在建立参考价、现货价和连续区间索引')
    rt, rv, ri, ra = _prices(a, 'ref', 'event', 'received')
    checkpoint()
    st, sv, si, sa = _prices(a, 'spot', 'spot_event', 'spot_recv')
    checkpoint()
    packed = np.empty((len(a), 9), dtype=np.float64)
    for j, key in enumerate(_FIELDS[:8] + ('imputed',)):
        packed[:, j] = a[key]
    times = a['ms'].copy()
    del a
    columns = dict(samples=packed, times=times, ref_times=rt, ref_values=rv, _ref_seg_starts=ri,
                   ref_available_ms=ra, spot_times=st, spot_values=sv, _spot_seg_starts=si,
                   spot_available_ms=sa)
    columns = {name: memoryview(col).cast('B').cast(
        'B' if name == 'samples' else 'q' if col.dtype == np.int64 else
        'I' if col.dtype == np.uint32 else 'd').toreadonly() for name, col in columns.items()}
    connections = [tuple(r) for r in db.execute(
        "SELECT recv_ms,connected FROM stream_events WHERE stream='prediction' ORDER BY recv_ms,id")]
    return columns, dict(ids=ids, spans=spans, conn=connections)


@contextmanager
def share_columns(columns, checkpoint):
    """Windows uses a named pagefile mapping. Its last open handle owns its lifetime."""
    offsets, size = {}, 16
    for name, col in columns.items():
        offsets[name] = (size, col.nbytes, col.format)
        size += col.nbytes
    token = os.urandom(16)
    storage = nullcontext() if os.name == 'nt' else TemporaryDirectory()
    with storage as folder:
        if os.name == 'nt':
            name = 'Local\\BTCReplay_' + token.hex()
            owner = mmap.mmap(-1, size, tagname=name)
        else:
            name = str(Path(folder) / 'history.bin')
            with open(name, 'w+b') as f:
                f.truncate(size)
                owner = mmap.mmap(f.fileno(), size)
        with owner:
            for key, col in columns.items():
                checkpoint()
                pos, length, _ = offsets[key]
                owner[pos:pos+length] = col.cast('B')
            del col
            owner[:16] = token
            yield (name, size, offsets, token)


def attach_columns(descriptor):
    name, size, offsets, token = descriptor
    if os.name == 'nt':
        mapped = mmap.mmap(-1, size, tagname=name, access=mmap.ACCESS_READ)
    else:
        with open(name, 'rb') as f:
            mapped = mmap.mmap(f.fileno(), size, access=mmap.ACCESS_READ)
    if mapped[:16] != token:
        mapped.close()
        raise RuntimeError('回测共享数据已失效，请重新开始回测。')
    view = memoryview(mapped)
    return {key: view[pos:pos+length].cast(fmt) for key, (pos, length, fmt) in offsets.items()}
