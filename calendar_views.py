"""Display widgets shared by the history and paper views."""
import calendar
import math
from datetime import date, datetime, timedelta, timezone
from tkinter import Canvas, StringVar, ttk

BEIJING = timezone(timedelta(hours=8))


def week_start(day):
    current = date.fromisoformat(day)
    return (current - timedelta(days=current.weekday())).isoformat()


class ProfitCalendar(ttk.Frame):
    def __init__(self, parent, on_select):
        super().__init__(parent)
        self.on_select = on_select
        self.month = datetime.now(BEIJING).date().replace(day=1)
        self.selected = None
        self.days = {}
        self.follow_latest = True
        self.pending = None
        self.cells = {}
        self.heading = StringVar(self)
        self.total = StringVar(self)
        bar = ttk.Frame(self)
        bar.pack(fill='x', pady=(2, 4))
        for text, step in [('◀', -1), ('▶', 1)]:
            if step == 1:
                ttk.Label(bar, textvariable=self.heading, anchor='center',
                          font=('Microsoft YaHei UI', 10, 'bold')).pack(side='left', padx=6)
            ttk.Button(bar, text=text, width=3, style='Compact.TButton',
                       command=lambda n=step: self.move(n)).pack(side='left')
        ttk.Button(bar, text='最新', style='Compact.TButton', width=5,
                   command=self.latest).pack(side='left', padx=5)
        self.total_label = ttk.Label(bar, textvariable=self.total, font=('Microsoft YaHei UI', 9, 'bold'))
        self.total_label.pack(side='right')
        self.canvas = Canvas(self, width=350, height=200, highlightthickness=0, bg='#ffffff')
        self.canvas.pack(fill='both', expand=True)
        self.canvas.bind('<Configure>', self.schedule)
        self.canvas.bind('<Button-1>', self.click)
        self.canvas.bind('<Motion>', self.hover)
        self.canvas.bind('<Destroy>', self.cancel)
        self.update_header()

    def cancel(self, event=None):
        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending = None

    def schedule(self, event=None):
        if self.pending is None:
            self.pending = self.after(20, self.paint)

    def update_header(self):
        self.heading.set(self.month.strftime('%Y年%m月'))
        prefix = self.month.isoformat()[:7]
        amounts = [r.get('known_net_profit') for day, r in self.days.items() if day.startswith(prefix)]
        values = [v for v in amounts if isinstance(v, (float, int)) and math.isfinite(v)]
        net = sum(values)
        self.total.set(f'月净收益 {net:+.2f} U' if values else '暂无收益数据')
        self.total_label.configure(foreground='#087456' if net > 0 else '#be3147' if net < 0 else '#64748b')
        self.cells.clear()
        self.schedule()

    def set_days(self, days, reset=False):
        self.days = days
        if reset:
            self.follow_latest = True
            self.selected = None
        if self.follow_latest:
            self.selected = max(days, default=None)
            if self.selected:
                self.month = date.fromisoformat(self.selected).replace(day=1)
            elif reset:
                self.month = datetime.now(BEIJING).date().replace(day=1)
        elif self.selected not in days:
            self.selected = None
        self.update_header()

    def latest(self):
        self.set_days(self.days, reset=True)
        self.on_select(self.selected, False)

    def move(self, delta):
        year, month = divmod(self.month.year*12 + self.month.month-1 + delta, 12)
        if not 1 <= year <= 9999:
            return
        self.month = date(year, month+1, 1)
        self.follow_latest = False
        self.selected = max((d for d in self.days if d.startswith(self.month.isoformat()[:7])), default=None)
        self.update_header()
        self.on_select(self.selected, False)

    def day_at(self, event):
        return self.cells.get((int(self.canvas.canvasy(event.y) // self.row_height)-1,
                               int(event.x // self.col_width))) if self.cells else None

    def hover(self, event):
        cursor = 'hand2' if self.day_at(event) else ''
        if cursor != self.canvas['cursor']:
            self.canvas.configure(cursor=cursor)

    def click(self, event):
        day = self.day_at(event)
        if day:
            self.selected = day
            self.follow_latest = False
            self.schedule()
            self.on_select(day, True)

    def paint(self):
        self.pending = None
        c = self.canvas
        w, h = c.winfo_width(), c.winfo_height()
        if w < 40 or h < 30:
            return
        c.delete('all')
        self.cells.clear()
        weeks = calendar.Calendar(firstweekday=0).monthdayscalendar(self.month.year, self.month.month)
        self.col_width = cw = w/7
        self.row_height = rh = h/(len(weeks)+1)
        font = ('Microsoft YaHei UI', -max(9, min(13, int(rh*.4))))
        for i, title in enumerate('一二三四五六日'):
            c.create_text((i+.5)*cw, rh/2, text='周'+title, font=font,
                          fill='#2563eb' if i >= 5 else '#475569')
        for row, week in enumerate(weeks):
            for col, number in enumerate(week):
                if not number:
                    continue
                day = self.month.replace(day=number).isoformat()
                info = self.days.get(day)
                x, y = col*cw, (row+1)*rh
                bg, fg = '#f5f7fa', '#94a3b8'
                amount = ''
                if info is not None:
                    self.cells[row, col] = day
                    net = info.get('known_net_profit')
                    fg = '#475569'
                    bg = '#e8eef5'
                    amount = '—'
                    if isinstance(net, (int,float)) and math.isfinite(net):
                        if net > 0:
                            bg, fg = '#d8f5e9', '#056146'
                        elif net < 0:
                            bg, fg = '#ffe3e7', '#b42340'
                        amount = f'{net:+.2f}' if net else '0.00'
                active = self.selected == day
                c.create_rectangle(x+1, y+1, x+cw-2, y+rh-2, fill=bg,
                                   outline='#2563eb' if active else '', width=2 if active else 0)
                compact = rh < 28
                c.create_text(x+cw/2 if not compact else x+4, y+rh*(.50 if compact else .26),
                              text=str(number), font=font, anchor='w' if compact else 'center', fill=fg)
                if amount:
                    size = max(8, min(15, int((cw-(22 if compact else 6))/(.63*len(amount))), int(rh*.4)))
                    c.create_text(x+cw-4 if compact else x+cw/2, y+rh*(.5 if compact else .69),
                                  text=amount, anchor='e' if compact else 'center',
                                  font=('Consolas', -size, 'bold'), fill=fg)
                if info and (info.get('liquidation_time') or info.get('risk_status')=='单日爆仓'):
                    c.create_polygon(x+cw-11,y+2,x+cw-2,y+2,x+cw-2,y+11,fill='#d97706',outline='')


class PagedRows:
    """Keep only the current page of a long read-only record list in Tcl."""
    size = 150

    def __init__(self, tree, bar, formatter):
        self.tree = tree
        self.formatter = formatter
        self.rows = ()
        self.offset = 0
        self.label = StringVar(bar)
        self.next_button = ttk.Button(bar, text='下一页', style='Compact.TButton', command=lambda:self.show(self.offset+self.size))
        self.next_button.pack(side='right')
        ttk.Label(bar, textvariable=self.label).pack(side='right', padx=6)
        self.prev_button = ttk.Button(bar, text='上一页', style='Compact.TButton', command=lambda:self.show(self.offset-self.size))
        self.prev_button.pack(side='right')
        self.show(0)

    def set_rows(self, rows):
        if self.rows is not rows:
            self.rows = rows
            self.show(0)

    def show(self, index):
        count = len(self.rows)
        self.offset = max(0, min(index, count-1))//self.size*self.size
        stop = min(count, self.offset+self.size)
        self.label.set(f'{self.offset+1}–{stop} / {count}' if count else '0 条')
        self.prev_button.configure(state='normal' if self.offset else 'disabled')
        self.next_button.configure(state='normal' if stop<count else 'disabled')
        self.tree.delete(*self.tree.get_children())
        for i in range(self.offset, stop):
            self.tree.insert('', 'end', iid=str(i), values=self.formatter(self.rows[i]))
        self.tree.yview_moveto(0)

    def reveal(self, index):
        if not self.offset <= index < self.offset+self.size:
            self.show(index)
        self.tree.selection_set(str(index))
        self.tree.see(str(index))


def chart_lines(rows, times, start, end, pixels, keys, cancelled):
    """Reduce each continuous chart line to its first, last, low and high per pixel."""
    import bisect
    import numpy as np

    left = bisect.bisect_left(times, start)
    right = bisect.bisect_right(times, end)
    if right <= left:
        return {k: [] for k in keys}
    stamps = np.asarray(times[left:right], dtype=float)
    pixel = ((stamps-start)*pixels/max(end-start, 1)).astype(np.int64)
    breaks = np.diff(stamps)>2
    result = {}
    for key in keys:
        if cancelled.is_set():
            return None
        values = np.fromiter((rows[i].get(key) for i in range(left, right)),
                             dtype=float, count=right-left)
        valid = np.isfinite(values)
        if not valid.any():
            result[key] = []
            continue
        split = breaks | ~valid[:-1] | ~valid[1:]
        if key == 'target_price':
            split |= np.fromiter((rows[i]['round_id'] != rows[i-1]['round_id']
                                  for i in range(left+1,right)), bool, count=right-left-1)
        boundaries = np.flatnonzero(split | (pixel[1:] != pixel[:-1])) + 1
        starts = np.r_[0, boundaries]
        stops = np.r_[boundaries, len(values)]
        keep = valid[starts]
        starts, stops = starts[keep], stops[keep]
        lines = []
        current = None
        for a, b in zip(starts, stops):
            if not a or split[a-1]:
                current = []
                lines.append(current)
            if b-a <= 4:
                chosen = range(a, b)
            else:
                block = values[a:b]
                chosen = sorted({a, b-1, a+block.argmin(), a+block.argmax()})
            current.extend((float(stamps[j]),float(values[j])) for j in chosen)
        result[key] = lines
    return result

