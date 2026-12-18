"""原软件的动态看盘组件；没有自动启动行情或交易的入口。"""
from datetime import datetime, timezone, timedelta
import json
import copy
import math
import os
from realtime_core import lower_paper_priority, AccountExecutionLease
from pathlib import Path
import queue
import threading
import time
from collections import deque
<<<<<<< HEAD
=======
from calendar_views import ProfitCalendar
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)


def _number(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


class PerformanceBoard:
    """Strategy selection on the left, daily account and fills on the right."""
    def __init__(self, parent, tk, ttk, on_open=None, mode='history', on_select=None):
        self.tk, self.ttk, self.on_open, self.mode = tk, ttk, on_open, mode
        self.on_select = on_select
        self.on_day = None
<<<<<<< HEAD
=======
        self.on_date_open = None
        self._displayed = {}
        self._last_page = None
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        self.trade_offset = 0
        self._trade_key = None
        self.rows, self.days = {}, {}
        self.detail_strategy = None
        self.frame = ttk.Frame(parent, padding=6)
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        top = ttk.Frame(self.frame)
        top.grid(row=0, column=0, sticky='ew', pady=(0, 6))
        self.series = tk.StringVar(value='全部系列')
        if mode == 'history':
            ttk.Label(top, text='系列').pack(side='left')
            picker = ttk.Combobox(top, textvariable=self.series,
                values=['全部系列'], state='readonly', width=11)
            self.series_picker=picker
            picker.pack(side='left', padx=(4, 10))
            picker.bind('<<ComboboxSelected>>', lambda event: self._render())
        self.sort = tk.StringVar(value='净收益')
        self.record_kind=tk.StringVar(value='逐笔成交')
        if mode=='paper':
            records=ttk.Combobox(top,textvariable=self.record_kind,values=['逐笔成交','状态事件'],state='readonly',width=9)
            records.pack(side='right',padx=4)
            records.bind('<<ComboboxSelected>>',lambda event:self._day_selected())
        picker = ttk.Combobox(top, textvariable=self.sort, values=['净收益','胜率','回撤'], state='readonly', width=8)
        picker.pack(side='left', padx=(0, 10))
        picker.bind('<<ComboboxSelected>>', lambda event: self._render())
<<<<<<< HEAD
        self.info = tk.StringVar(value='单击策略查看每日状况')
=======
        self.info = tk.StringVar(value='选择策略查看收益日历')
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        ttk.Label(top, textvariable=self.info).pack(side='left', fill='x', expand=True)
        self.split = ttk.Panedwindow(self.frame, orient='horizontal')
        self.split.grid(row=1, column=0, sticky='nsew')
        listing = ttk.Frame(self.split)
        detail = ttk.Frame(self.split, padding=(10, 0, 0, 0))
        self.split.add(listing, weight=3)
        self.split.add(detail, weight=2)
        listing.rowconfigure(0, weight=1);listing.columnconfigure(0, weight=1)
        style = ttk.Style(self.frame)
        style.configure('Dashboard.Treeview', background='#ffffff', fieldbackground='#ffffff', foreground='#172033', rowheight=28)
        style.configure('Dashboard.Treeview.Heading', foreground='#172033', font=('Microsoft YaHei UI', 9, 'bold'))
        style.map('Dashboard.Treeview', background=[('selected','#dbeafe')], foreground=[('selected','#172033')])
        specs = [('rank','排名',48),('name','策略名称',225),('pnl','净收益(U)' if mode=='history' else '总盈亏(U)',100),('rate','胜率',65),('closed','平仓',60)]
        if mode == 'history':
            specs += [('drawdown','回撤(U)',85),('progress','进度',85)]
        else:
            specs += [('floating','浮盈亏(U)',95),('position','持仓',100),('risk','入场状态',100),('budget','可投入(U)',95)]
        self.tree = self._table(listing, specs)
        self.tree.bind('<<TreeviewSelect>>', self._selected)
        self.tree.bind('<Double-1>', self._open)
        detail.columnconfigure(0, weight=1)
<<<<<<< HEAD
        detail.rowconfigure(2, weight=2)
        detail.rowconfigure(5, weight=3)
        self.detail_title = tk.StringVar(value='选择左侧策略')
        ttk.Label(detail, textvariable=self.detail_title, font=('Microsoft YaHei UI',11,'bold'), wraplength=520).grid(row=0,column=0,sticky='w')
        ttk.Label(detail,text='每日状况 · 点击日期查看当日成交').grid(row=1,column=0,sticky='w',pady=(5,5))
        day_host=ttk.Frame(detail);day_host.grid(row=2,column=0,sticky='nsew')
        day_host.columnconfigure(0,weight=1);day_host.rowconfigure(0,weight=1)
        self.day_tree=self._table(day_host,[('day','日期',100),('pnl','净收益(U)',95),('fees','手续费(U)',95),('closed','平仓',55),('risk','单日风控',90)])
        self.day_tree.bind('<<TreeviewSelect>>',self._day_selected)
        self.day_note=tk.StringVar(value='净收益已扣交易手续费')
        ttk.Label(detail,textvariable=self.day_note,wraplength=520,justify='left').grid(row=3,column=0,sticky='ew',pady=6)
        ttk.Label(detail,text='当日逐笔记录').grid(row=4,column=0,sticky='w',pady=(2,5))
        trade_host=ttk.Frame(detail);trade_host.grid(row=5,column=0,sticky='nsew')
        trade_host.columnconfigure(0,weight=1);trade_host.rowconfigure(0,weight=1)
        self.day_trades=self._table(trade_host,[('time','时间',90),('side','方向',48),('pnl','净盈亏(U)',95),('fees','手续费(U)',95),('reason','状态/原因',170)])
=======
        detail.rowconfigure(1, weight=3)
        self.detail_title = tk.StringVar(value='选择左侧策略')
        ttk.Label(detail, textvariable=self.detail_title, font=('Microsoft YaHei UI', 10, 'bold')).grid(
            row=0, column=0, sticky='w')
        self.calendar = ProfitCalendar(detail, self._calendar_selected)
        self.calendar.grid(row=1, column=0, sticky='nsew')
        self.day_note = tk.StringVar(value='选择有数据的日期查看成交')
        self.note_label = ttk.Label(detail, textvariable=self.day_note, justify='left',
                                    font=('Microsoft YaHei UI', 9), wraplength=400)
        self.note_label.grid(row=2, column=0, sticky='ew', pady=4)
        detail.bind('<Configure>', lambda event: self.note_label.configure(wraplength=max(180,event.width-16)))
        if mode == 'paper':
            detail.rowconfigure(3, weight=1)
            trade_host = ttk.Frame(detail)
            trade_host.grid(row=3, column=0, sticky='nsew')
            trade_host.columnconfigure(0, weight=1)
            trade_host.rowconfigure(0, weight=1)
            self.day_trades = self._table(trade_host, [
                ('time','时间',90),('side','方向',48),('pnl','净盈亏(U)',95),
                ('fees','手续费(U)',95),('reason','状态/原因',170)])
        self.split.bind('<Map>', self._place_sash)

    def _place_sash(self, event):
        if event.widget == self.split and self.split.winfo_width() > 500:
            self.split.sashpos(0, int(self.split.winfo_width()*.57))
            self.split.unbind('<Map>')
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)

    def _table(self, parent, specs):
        tree=self.ttk.Treeview(parent, columns=[s[0] for s in specs],show='headings',style='Dashboard.Treeview',selectmode='browse',height=5)
        for key,title,width in specs:
            tree.heading(key,text=title);tree.column(key,width=width,minwidth=45,anchor='w' if key in ('name','reason') else 'center',stretch=key in ('name','reason'))
        tree.grid(row=0,column=0,sticky='nsew')
        vertical=self.ttk.Scrollbar(parent,orient='vertical',command=tree.yview);vertical.grid(row=0,column=1,sticky='ns')
        horizontal=self.ttk.Scrollbar(parent,orient='horizontal',command=tree.xview);horizontal.grid(row=1,column=0,sticky='ew')
        tree.configure(yscrollcommand=vertical.set,xscrollcommand=horizontal.set)
        for tag,color in [('positive','#059669'),('negative','#e11d48'),('locked','#c62828')]:tree.tag_configure(tag,foreground=color)
        return tree

    @staticmethod
    def _series(name):
        upper=name.upper()
        if upper.startswith('LGBM'):return 'LGBM系列'
        if len(upper)>1 and 'A'<=upper[0]<='Z' and (upper[1].isdigit() or upper[1]=='_'):return upper[0]+'系列'
        return '旧系列'

    @staticmethod
    def _fmt(value, signed=False):
        try:
            value=float(value)
            return ('%+.4f' if signed else '%.4f')%value if math.isfinite(value) else '—'
        except (ValueError,TypeError):return '—'

    def update(self, rows, description=''):
        self.rows={row['strategy']:dict(row) for row in rows}
        if hasattr(self,'series_picker'):
            choices=['全部系列']+sorted({self._series(name) for name in self.rows})
<<<<<<< HEAD
            self.series_picker.configure(values=choices)
            if self.series.get() not in choices:self.series.set('全部系列')
        if description:self.info.set(description)
        self._render()

    def _render(self):
        def key(row):
            value=-(row.get('max_realized_drawdown') or 0.0) if self.sort.get()=='回撤' else row.get('win_rate') if self.sort.get()=='胜率' else row.get('known_net_profit')
            return value if _number(value) else float('-inf')
        rows=[row for row in self.rows.values() if self.mode!='history' or self.series.get()=='全部系列' or self._series(row['strategy'])==self.series.get()]
        names={row['strategy'] for row in rows}
        for iid in self.tree.get_children():
            if iid not in names:self.tree.delete(iid)
        for index,row in enumerate(sorted(rows,key=key,reverse=True)):
=======
            if choices != getattr(self, '_series_choices', None):
                self.series_picker.configure(values=choices)
                self._series_choices = choices
            if self.series.get() not in choices:self.series.set('全部系列')
        if description and description != self.info.get():self.info.set(description)
        self._render()

    def _render(self):
        sort, series = self.sort.get(), self.series.get()
        def key(row):
            value=-(row.get('max_realized_drawdown') or 0.0) if sort=='回撤' else row.get('win_rate') if sort=='胜率' else row.get('known_net_profit')
            return value if _number(value) else float('-inf')
        rows=[row for row in self.rows.values() if self.mode!='history' or series=='全部系列' or self._series(row['strategy'])==series]
        names={row['strategy'] for row in rows}
        for iid in self.tree.get_children():
            if iid not in names:
                self.tree.delete(iid)
                self._displayed.pop(iid, None)
        rows.sort(key=key, reverse=True)
        for index,row in enumerate(rows):
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
            name=row['strategy'];pnl=row.get('known_net_profit');rate=row.get('win_rate')
            values=['#%d'%(index+1),name,self._fmt(pnl,True),'%.1f%%'%(100*rate) if _number(rate) else '—',row.get('closed_rounds',0)]
            if self.mode=='history':values += [self._fmt(row.get('max_realized_drawdown')),'%s/%s'%(row.get('done_rounds',0),row['total_rounds']) if row.get('total_rounds') else '—']
            else:values += [self._fmt(row.get('unrealized_pnl'),True),row.get('position_text','—'),row.get('risk_status','—'),self._fmt(row.get('entry_available'))]
            tag='positive' if _number(pnl) and pnl>0 else 'negative' if _number(pnl) and pnl<0 else ''
<<<<<<< HEAD
            if self.tree.exists(name):self.tree.item(name,values=values,tags=(tag,) if tag else ());self.tree.move(name,'',index)
            else:self.tree.insert('',index,iid=name,values=values,tags=(tag,) if tag else ())
        if not self.tree.selection() and self.tree.get_children():self.tree.selection_set(self.tree.get_children()[0])
=======
            previous = self._displayed.get(name)
            if previous == values:
                continue
            tags = (tag,) if tag else ()
            if previous is None:
                self.tree.insert('', index, iid=name, values=values, tags=tags)
            else:
                self.tree.item(name, values=values, tags=tags)
            self._displayed[name] = values
        order = [row['strategy'] for row in rows]
        if tuple(order) != self.tree.get_children():
            self.tree.set_children('', *order)
        if not self.tree.selection() and order:
            self.tree.selection_set(order[0])
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        self._selected()

    def _selected(self,event=None):
        selected=self.tree.selection()
<<<<<<< HEAD
=======
        if event is not None and selected and selected[0]==self.detail_strategy:
            return
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        if selected:
            if self.on_select:self.on_select(selected[0])
            else:self.update_days(selected[0],self.rows.get(selected[0],{}).get('daily_rows',[]))
        else:self.update_days(None,[])

<<<<<<< HEAD
    def update_days(self,name,rows):
        old=self.day_tree.selection();day=old[0] if old and name==self.detail_strategy else None
        self.detail_strategy=name;self.detail_title.set(name or '选择左侧策略')
        self.days={row['day']:row for row in rows}
        self.day_tree.delete(*self.day_tree.get_children())
        for row in sorted(rows,key=lambda row:row['day'],reverse=True):
            pnl=row.get('known_net_profit');risk=row.get('risk_status','正常')
            tag='locked' if risk=='单日爆仓' else 'positive' if _number(pnl) and pnl>0 else 'negative' if _number(pnl) and pnl<0 else ''
            self.day_tree.insert('','end',iid=row['day'],values=[row['day'],self._fmt(pnl,True),self._fmt(row.get('fees_usdt')),row.get('closed_rounds',0),risk],tags=(tag,) if tag else ())
        if self.days:self.day_tree.selection_set(day if day in self.days else sorted(self.days,reverse=True)[0])
        self._day_selected()

    def _day_selected(self,event=None):
        selected=self.day_tree.selection();row=self.days.get(selected[0]) if selected else None
        self.day_trades.delete(*self.day_trades.get_children())
        if row is None:self.day_note.set('暂无每日结果；计算中会持续刷新');return
=======
    def update_days(self, name, rows):
        reset = self.detail_strategy != name
        days = {row['day']:row for row in rows}
        if reset or days != self.days:
            self.detail_strategy = name
            self.detail_title.set(name or '选择左侧策略')
            self.days = days
            self.calendar.set_days(days, reset=reset)
            self._day_selected()
        elif self.mode == 'paper' and self.record_kind.get() == '状态事件':
            self._day_selected()

    def _calendar_selected(self, day, clicked):
        self._day_selected()
        if clicked and day and self.on_date_open and self.detail_strategy:
            self.on_date_open(self.detail_strategy, day)

    def _day_selected(self,event=None):
        row = self.days.get(self.calendar.selected)
        if row is None:
            self.day_note.set('本月暂无数据' if self.days else '暂无每日结果')
            if self.mode == 'paper':
                self.day_trades.delete(*self.day_trades.get_children())
                self._last_page = self._trade_key = None
            return
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        risk=row.get('risk_status','正常');note=row.get('note','')
        if row.get('risk_note'):note+='｜'+row['risk_note']
        if row.get('uncertain_rounds'):note+='｜不确定 %s 局'%row['uncertain_rounds']
        if row.get('liquidation_time'):note+='｜触发 %s，亏损 %s U'%(row['liquidation_time'],self._fmt(row.get('liquidation_loss')))
<<<<<<< HEAD
        self.day_note.set('%s｜%s胜 / %s负｜%s'%(risk,row.get('winning_rounds',0),row.get('losing_rounds',0),note or '净收益已扣手续费'))
        trades=row.get('trades',[])
=======
        self.day_note.set(
            f"{row['day']}  净收益 {self._fmt(row.get('known_net_profit'), True)} U  "
            f"手续费 {self._fmt(row.get('fees_usdt'))} U\n"
            f"平仓 {row.get('closed_rounds',0)}  ·  {row.get('winning_rounds',0)}胜 / "
            f"{row.get('losing_rounds',0)}负  ·  {risk}  {note}")
        if self.mode == 'history':
            return
        trades = row.get('trades', [])
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        if self.on_day and self.detail_strategy:
            key=(self.detail_strategy,row['day'],self.record_kind.get())
            if key!=self._trade_key:self.trade_offset=0;self._trade_key=key
            trades,total=self.on_day(self.detail_strategy,row['day'],self.trade_offset)
            if total and self.trade_offset>=total:
                self.trade_offset=(total-1)//100*100
                trades,total=self.on_day(self.detail_strategy,row['day'],self.trade_offset)
            self.day_note.set(self.day_note.get()+'｜%s %d 条，第 %d 页'%(self.record_kind.get(),total,self.trade_offset//100+1))
<<<<<<< HEAD
=======
        page = (self._trade_key, self.trade_offset, trades)
        if page == self._last_page:
            return
        self._last_page = page
        self.day_trades.delete(*self.day_trades.get_children())
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        for trade in trades:
            stamp=trade.get('exit_time') or trade.get('entry_time') or trade.get('start','')
            if not stamp and trade.get('exit_ms') is not None:stamp=datetime.fromtimestamp(trade['exit_ms']/1000, timezone(timedelta(hours=8))).strftime('%H:%M:%S')
            try:value=float(trade.get('pnl'))
            except (ValueError,TypeError):value=0.0
            tag='positive' if value>0 else 'negative' if value<0 else ''
            self.day_trades.insert('','end',values=[str(stamp)[-8:],'涨' if trade.get('side')=='up' else '跌' if trade.get('side')=='down' else '—',self._fmt(trade.get('pnl'),True),self._fmt(trade.get('fees_usdt')),trade.get('reason') or trade.get('status','')],tags=(tag,))

    def _open(self,event=None):
        selected=self.tree.selection()
        if selected and self.on_open:self.on_open(selected[0])




def make_live_panel(Base, PaperSession, timezone):
    from live_paper_store import PaperHistory, DiskTrades

    class MultiStrategyPanel(Base):
        def __init__(self, *args, **kwargs):
            self.accounts, self.chosen = {}, []
            self.strategy_checks={};self.selector=None
            self._selection_initialized=False
            self._account_lock=threading.RLock()
            self._paper_worker_stop=threading.Event()
            self._paper_lease=self._board_lease=None
            self.pending_runtimes=[];self.latest_preload=[]
            self.last_board_refresh=self._last_store_second=0
            self.board_window=self.board=None
            self.paper_session_id=self.view_session_id=None
            self.store=None
            self.last_paper_metrics={}
            self._paper_loop_costs=deque(maxlen=600)
            self._paper_loop_peak=0.0
            super().__init__(*args, **kwargs)
            self.choose_button=self.tk.Button(self.strategy_controls,text='选择策略',command=self.open_strategy_selector,
                relief='flat',padx=14,pady=6)
            self.choose_button.pack(side='left',padx=(0,8))
            self.tk.Button(self.strategy_controls,text='实时看盘',command=self.open_board,relief='flat',padx=10,pady=5).pack(side='left')
            self._store_path=Path(self.cb['report_path']()).parent/'live_watch.sqlite'
            self.refresh_profiles()
            self._paper_thread=threading.Thread(target=self._paper_loop,name='BTC-paper-low-priority',daemon=True)
            self._paper_thread.start()

        def _ensure_store(self):
            if self.store is not None:return True
            try:
                self.store=PaperHistory(self._store_path)
                saved=self.store.sessions()
                if saved:self.view_session_id=saved[0][0]
                return True
            except Exception as error:
                self.store=None
                from tkinter import messagebox
                messagebox.showerror('模拟记录不可用','无法打开模拟账本：%s。真实盘不受影响。'%error)
                return False

        def refresh_profiles(self):
            if getattr(self,'locked',False):return
            profiles=self.cb['profiles']()
            names=[p['name'] for p in profiles]
            if not self._selection_initialized:
                chosen=set(self.cb.get('get_selection',lambda:[])())
                self._selection_initialized=True
            else:
                chosen={name for name,var in self.strategy_checks.items() if var.get()}
            self.strategy_checks={name:self.tk.BooleanVar(master=self.parent,value=name in chosen) for name in names}
            self.chosen=[name for name in names if self.strategy_checks[name].get()]
            self.strategy_var.set(self.chosen[0] if self.chosen else '')
            if self.selector is not None and self.selector.exists():
                self.selector.replace_profiles(profiles,self.strategy_checks)

        def selection_changed(self,name=None):
            self.chosen=[n for n,v in self.strategy_checks.items() if v.get()]
            self.strategy_var.set(self.chosen[0] if self.chosen else '')
            self.cb.get('save_selection',lambda names:None)(self.chosen)

        def open_strategy_selector(self):
            if self.selector is not None and self.selector.exists():self.selector.lift();return
            from strategy_selector import StrategySelector
            self.selector=StrategySelector(self.parent,self.cb['profiles'](),self.strategy_checks,
                on_change=self.selection_changed,title='实时模拟 · 选择策略',
                on_close=lambda:setattr(self,'selector',None),editable=not self.locked)

        def open_board(self):
            if not self.parent.winfo_ismapped() or not self._ensure_store():return
            if self.board_window is None or not self.board_window.winfo_exists():
                from tkinter import messagebox
                try:self._board_lease=AccountExecutionLease('paper-view:'+str(self.store.path.resolve()))
                except RuntimeError:
                    messagebox.showinfo('实时看盘已打开','已有实时看盘窗口，不能重复打开。');return
                self.board_window=self.tk.Toplevel(self.parent)
                self.board_window.title('实时模拟看盘｜完整会话记录')
                self.board_window.geometry('1380x850');self.board_window.minsize(1000,650)
                self.board_window.protocol('WM_DELETE_WINDOW',self.hide_board)
                controls=self.ttk.Frame(self.board_window,padding=6);controls.pack(fill='x')
                self.session_choice=self.tk.StringVar()
                self.session_picker=self.ttk.Combobox(controls,textvariable=self.session_choice,state='readonly',width=33)
                self.session_picker.pack(side='left',padx=4);self.session_picker.bind('<<ComboboxSelected>>',self.select_saved_session)
                self.view_note=self.tk.StringVar()
                self.ttk.Label(self.board_window,textvariable=self.view_note,padding=6).pack(fill='x')
                self.board=PerformanceBoard(self.board_window,self.tk,self.ttk,mode='paper',on_select=self.show_account_days)
                self.board.on_day=self.load_trade_page
                self.board.frame.pack(fill='both',expand=True)
                pages=self.ttk.Frame(self.board_window,padding=4);pages.pack(fill='x')
                self.ttk.Button(pages,text='记录上一页',command=lambda:self.trade_page(-1)).pack(side='right')
                self.ttk.Button(pages,text='记录下一页',command=lambda:self.trade_page(1)).pack(side='right',padx=4)
            self.board_window.deiconify();self.board_window.lift()
            self.update_session_choices();self.refresh_board(force=True)

        def hide_board(self):
            if self.board_window:self.board_window.withdraw()

        def update_session_choices(self):
            self.session_ids={}
            for sid,start,end,status in self.store.sessions():
                label='%s｜%s'%(datetime.fromtimestamp(start/1000,timezone).strftime('%Y-%m-%d %H:%M:%S'),{'running':'运行中','paused':'已暂停','ended':'已结束','interrupted':'曾中断'}.get(status,status))
                if label in self.session_ids:label+='（%d）'%(len(self.session_ids)+1)
                self.session_ids[label]=sid
<<<<<<< HEAD
            self.session_picker.configure(values=list(self.session_ids))
            for label,sid in self.session_ids.items():
                if sid==self.view_session_id:self.session_choice.set(label);break

        def select_saved_session(self,event=None):
            self.view_session_id=self.session_ids.get(self.session_choice.get())
=======
            choices = list(self.session_ids)
            if choices != getattr(self,'_session_labels',None):
                self.session_picker.configure(values=choices)
                self._session_labels = choices
            for label,sid in self.session_ids.items():
                if sid==self.view_session_id:
                    if self.session_choice.get()!=label:self.session_choice.set(label)
                    break

        def select_saved_session(self,event=None):
            self.view_session_id=self.session_ids.get(self.session_choice.get())
            self.board.detail_strategy = self.board._trade_key = None
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
            self.refresh_board(force=True)

        def trade_page(self,direction):
            if not self.board:return
            self.board.trade_offset=max(0,getattr(self.board,'trade_offset',0)+direction*100)
            self.board._day_selected()

        def load_trade_page(self,name,day,offset):
            if self.board.record_kind.get()=='状态事件':
                return self.store.event_page(self.view_session_id,name,day,offset,100)
            return self.store.trade_page(self.view_session_id,name,day,offset,100)
        def preload(self, seconds):
            for runtime in self.pending_runtimes:
                profile = runtime['profile']
                seconds = max(seconds, *(float(profile.get(key, 0) or 0) + 15 for key in
                              ('lookback', 'trend_lookback', 'continuous_lookback_seconds', 'history_lookback_seconds', 'stability_lookback_seconds')))
            self.latest_preload = super().preload(seconds)
            return self.latest_preload

        def _risk_map(self):
            today = datetime.now(timezone).strftime('%Y-%m-%d')
            try:
                data = json.loads(Path(self.cb['risk_path']()).read_text(encoding='utf-8'))
                if data.get('date') == today:
                    mapping = {str(k): float(v) for k, v in (data.get('by_strategy') or {}).items() if _number(v)}
                    if not mapping and _number(data.get('realized_pnl')):
                        mapping['__legacy__'] = float(data['realized_pnl'])
                    return today, mapping
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            return today, {}

        def read_daily_risk(self):
            day, mapping = self._risk_map()
            return day, mapping.get(self.strategy_var.get(), mapping.get('__legacy__', 0.0))

        def save_daily_risk(self):
            accounts = self.accounts or ({self.session.profile['name']: self.session} if self.session else {})
            if not accounts:
                return
            primary = self.session or next(iter(accounts.values()))
            values = {name: round(session.daily_realized, 10) for name, session in accounts.items()}
            key = (primary.daily_key, tuple(sorted(values.items())))
            if key == self.saved_daily:
                return
            day, existing = self._risk_map()
            if day != primary.daily_key:
                existing = {}
            existing.update(values)
            payload = {'date': primary.daily_key, 'realized_pnl': primary.daily_realized, 'by_strategy': existing}
            try:
                path = Path(self.cb['risk_path']())
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_suffix(path.suffix + '.tmp')
                temp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
                temp.replace(path)
                self.saved_daily = key
            except OSError:
                self.add_log('警告：模拟风控记录未能保存')


        def start(self):
            if not self.locked:
                self.refresh_profiles()
                if not self.chosen:
                    from tkinter import messagebox
                    messagebox.showinfo('未选择策略','请先在“选择策略”窗口中勾选需要运行的策略。')
                    self.open_strategy_selector();return
                if self.selector is not None and self.selector.exists():self.selector.close()
            if not self._ensure_store():return
            with self._account_lock:
                if self.running:return
                continuing=bool(self.locked and self.accounts)
                if not continuing:
                    self.refresh_profiles()
                    self.pending_runtimes=[self.cb['runtime'](name) for name in self.chosen]
                    if not self.pending_runtimes:return
                try:
                    if self._paper_lease:self._paper_lease.release()
                    self._paper_lease=AccountExecutionLease('paper:'+str(self.cb['risk_path']()))
                except RuntimeError:
                    from tkinter import messagebox
                    messagebox.showerror('实时模拟进程冲突','同一模拟账本已有运行进程，不能重复启动。');return
                try:
                    super().start()
                    if not self.running:
                        self._paper_lease.release();return
                    if not continuing:
                        self._paper_loop_costs.clear();self._paper_loop_peak=0.0;self.last_paper_metrics={}
                        day,risk=self._risk_map()
                        self.accounts={self.session.profile['name']:self.session}
                        for runtime in self.pending_runtimes:
                            name=runtime['profile']['name']
                            if name in self.accounts:continue
                            session=PaperSession(runtime,self.latest_preload,risk.get(name,risk.get('__legacy__',0.)),day)
                            session.history_db_path=self.cb['history_db']();self.accounts[name]=session
                        self.paper_session_id=self.store.begin(int(self.started_at*1000))
                        for name,session in self.accounts.items():
                            self.store.save_profile(self.paper_session_id,name,session.profile)
                            session.closed_trades=DiskTrades(self.store,self.paper_session_id,name)
                        self.latest_preload=[];self.saved_daily=None
                    else:self.store.set_status(self.paper_session_id,'running')
                    self.view_session_id=self.paper_session_id
                    self._persist_frame(int(time.time()*1000),force=True)
                    self.save_daily_risk()
                except Exception as error:
                    self.running=False
                    if self.feed:self.feed.stop();self.feed=None
                    if self._paper_lease:self._paper_lease.release()
                    self.start_btn.configure(state='normal');self.stop_btn.configure(state='disabled')
                    self.live_status.set('启动失败；未发送真实订单')
                    self.add_log('模拟启动失败：%s'%error)
                    return
                self.open_board()
                self.live_status.set('运行中｜完整记录持续保存到模拟账本')

        def _rows(self):
            rows=[]
            for name,session in self.accounts.items():
                floating=session.last_mark if session.position else 0.
                total=session.realized+floating if _number(floating) else None
                limit=(getattr(session.safety,'LIMITS',{}) if session.safety else {}).get('max_daily_loss_usdt')
                status='单日爆仓' if _number(limit) and session.daily_realized<=-limit+1e-9 else '运行中' if self.running else '已暂停'
                if status=='运行中' and self.last_snapshot:
                    info=self.last_snapshot.get('round') or {}
                    if not session.warmup_status(self.last_snapshot['now_ms'],info.get('start'))[4]:status='预热'
                budget=session.entry_status or {}
                if budget.get('blocked') and status=='运行中':status='额度不足'
                count=len(session.closed_trades)
                triggers=getattr(session,'_day_liquidations',{})
                last=getattr(session.closed_trades,'last',None)
                if status=='单日爆仓' and session.daily_key not in triggers and last:
                    triggers[session.daily_key]=(datetime.fromtimestamp(last['exit_ms']/1000,timezone).strftime('%H:%M:%S'),-session.daily_realized)
                    session._day_liquidations=triggers
                trigger,loss=triggers.get(session.daily_key,('',None))
                rows.append(dict(strategy=name,known_net_profit=total,realized_pnl=session.realized,
                                 unrealized_pnl=floating,closed_rounds=count,winning_rounds=session.wins,losing_rounds=session.losses,
                                 win_rate=session.wins/count if count else None,max_realized_drawdown=session.max_drawdown,
                                 risk_status=status,day=session.daily_key,day_fees=session.fees_by_day.get(session.daily_key,0.),
                                 entry_available=budget.get('available'),risk_note=budget.get('text',''),
                                 day_uncertain=session.unresolved_by_day.get(session.daily_key,0),liquidation_time=trigger,liquidation_loss=loss,
                                 daily_realized=session.daily_realized,cash=session.cash,fees_usdt=session.fees_usdt,unresolved=session.unresolved_count,
                                 position=copy.deepcopy(session.position),pending=copy.deepcopy(session.pending),
                                 position_text=('涨' if session.position['side']=='up' else '跌')+' %.2fU'%session.position['cost'] if session.position else '—'))
            return rows

        def _persist_frame(self,stamp,force=False):
            if not self.paper_session_id:return
            second=stamp//1000
            if not force and second==self._last_store_second:return
            self._last_store_second=second
            snap=self.last_snapshot or {};info=snap.get('round') or {}
            market=dict(reference=(snap.get('reference') or {}).get('price'),spot=(snap.get('spot') or {}).get('price'),
                        target=info.get('target'),round_id=info.get('id'),status=snap.get('market_status'),connected=snap.get('connected',False))
            market['performance']=dict(self.last_paper_metrics)
            if self._paper_loop_costs:
                ordered=sorted(self._paper_loop_costs)
                market['performance']['recent_loop_p99_ms']=ordered[min(len(ordered)-1,int(len(ordered)*.99))]
                market['performance']['session_peak_loop_ms']=self._paper_loop_peak
                market['performance']['sample_count']=len(ordered)
            self.store.save_frame(self.paper_session_id,stamp,self._rows(),market,force=force)

        def _paper_loop(self):
            lower_paper_priority()
            while not self._paper_worker_stop.wait(0.15):
                if not self.running or not self.feed or not self.accounts:continue
                try:
                    started=time.perf_counter()
                    snapshot=self.feed.snapshot()
                    snapshot['_frame_view_cache']={}
                    with self._account_lock:
                        if not self.running:continue
                        self.last_snapshot=snapshot
                        slowest_name='';slowest_ms=0.0
                        for name,session in tuple(self.accounts.items()):
                            strategy_started=time.perf_counter()
                            for event in session.update(snapshot):
                                self.store.record_event(self.paper_session_id,name,event)
<<<<<<< HEAD
                                if event.get('kind') in ('buy','sell','settlement','blocked','error','unresolved','risk_status','cancel','limit_place','limit_cancel'):
=======
                                if event.get('kind') in ('buy','sell','settlement','blocked','error','unresolved','risk_status','cancel'):
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
                                    self.messages.put(('paper_event','[%s] %s'%(name,event['text'])))
                            # Only current-round reentry guards belong in RAM.
                            current=(snapshot.get('round') or {}).get('id')
                            if current:session.traded_rounds.intersection_update({current})
                            elapsed_ms=(time.perf_counter()-strategy_started)*1000
                            if elapsed_ms>slowest_ms:slowest_name,slowest_ms=name,elapsed_ms
                        self.last_paper_metrics=dict(strategy_count=len(self.accounts),
                            compute_ms=(time.perf_counter()-started)*1000,
                            source_lag_ms=max(0,int(time.time()*1000)-snapshot['now_ms']),
                            slowest_strategy=slowest_name,slowest_ms=slowest_ms,
                            aligned_to_real=snapshot.get('_clock_source')=='real')
                        self._persist_frame(snapshot['now_ms'])
                    loop_ms=(time.perf_counter()-started)*1000
                    self._paper_loop_costs.append(loop_ms)
                    self._paper_loop_peak=max(self._paper_loop_peak,loop_ms)
                except Exception as error:
                    self.running=False
                    try:self.store.flush()
                    except Exception:pass
                    old,self.feed=self.feed,None
                    if old:old.stop()
                    self.messages.put(('paper_error','模拟计算暂停：%s：%s'%(type(error).__name__,error)))

        def stop(self):
            with self._account_lock:
                if self.running and self.last_snapshot:
                    for session in self.accounts.values():
                        if session is not self.session:session.force_close(self.last_snapshot)
                super().stop()
                self._persist_frame(int(time.time()*1000),force=True)
                self.store.set_status(self.paper_session_id,'paused')
                if self._paper_lease:self._paper_lease.release()
            self.refresh_board(force=True)

        def reset_daily_risk(self):
            with self._account_lock:
                if not self.accounts:super().reset_daily_risk();return
                today=datetime.now(timezone).strftime('%Y-%m-%d')
                for session in self.accounts.values():
                    session.daily_key=today;session.daily_realized=0.
                    getattr(session,'_day_liquidations',{}).pop(today,None)
                self.saved_daily=None;self.save_daily_risk()
                self._persist_frame(int(time.time()*1000),force=True)
                self.add_log('已重置今日模拟额度；原会话记录保留')

        def tick(self):
            try:
                while True:
                    try:kind,message=self.messages.get_nowait()
                    except queue.Empty:break
                    if kind in ('fatal','paper_error'):self.add_log(message);self.stop()
                    elif kind in ('paper_event','warning'):self.add_log(message)
                if self.accounts and self.last_snapshot and self._account_lock.acquire(blocking=False):
                    try:self.save_daily_risk();self.update_display(self.last_snapshot)
                    finally:self._account_lock.release()
                self.refresh_board()
            except Exception as error:
                self.add_log('看盘显示异常（计算记录仍保留）：%s'%error)
            finally:self.parent.after(500,self.tick)

        def show_account_days(self,name):
            if self.board:self.board.update_days(name,self.store.daily_rows(self.view_session_id,name))

        def refresh_board(self,force=False):
            if not self.board_window or not self.board_window.winfo_exists() or not self.board_window.winfo_ismapped():return
            now=time.monotonic()
            if not force and now-self.last_board_refresh<1:return
            self.last_board_refresh=now
            self.update_session_choices()
            rows=self.store.rows(self.view_session_id)
            low,high=self.store.bounds(self.view_session_id)
            fmt=lambda v:datetime.fromtimestamp(v/1000,timezone).strftime('%Y-%m-%d %H:%M:%S') if v is not None else '—'
            self.view_note.set('模拟记录：%s 至 %s｜从启动累计，运行中每秒自动更新｜记录已保存到磁盘'%(fmt(low),fmt(high)))
            metrics=self.store.performance(self.view_session_id)
            if metrics:
                self.view_note.set(self.view_note.get()+'\n整轮P99 %.0fms｜行情落后 %.0fms｜最慢策略 %s %.0fms｜%s'%(
                    metrics.get('recent_loop_p99_ms',0),metrics.get('source_lag_ms',0),
                    metrics.get('slowest_strategy','—'),metrics.get('slowest_ms',0),
                    '处理落后，成交仍按过期规则过滤' if metrics.get('source_lag_ms',0)>1000 else '当前处理未落后1秒'))
<<<<<<< HEAD
=======
            if getattr(self, '_rendered_session', None) != self.view_session_id:
                self.board.detail_strategy = self.board._trade_key = None
                self._rendered_session = self.view_session_id
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
            self.board.update(rows,'%d个策略｜从模拟开始累计｜独立模拟成交'%len(rows))

        def end_session(self):
            with self._account_lock:
                if not self.accounts:return
                if self.running:self.stop()
                self._persist_frame(int(time.time()*1000),force=True)
                self.store.set_status(self.paper_session_id,'ended',ended=True)
                self.store.export(self.paper_session_id,self.cb['report_path']())
                for session in self.accounts.values():session.purge_market_data()
                self.accounts={};self.session=self.feed=self.last_snapshot=None
                self.paper_session_id=None
                self.locked=False;self.started_at=None
                self.pending_runtimes=[];self.price_points.clear()
                self.start_btn.configure(state='normal',text='开始实时模拟');self.stop_btn.configure(state='disabled')
                self.choose_button.configure(state='normal')
                self.live_status.set('本次模拟已结束；完整看盘记录仍可按策略和日期查看')
                self.account_text.set('已保存：'+str(self.store.path))
                self.refresh_profiles()
            self.refresh_board(force=True)

        def close(self):
            self._paper_worker_stop.set()
            with self._account_lock:
                self.running=False
                if self.accounts:
                    self._persist_frame(int(time.time()*1000),force=True)
                    self.save_daily_risk()
                if self.paper_session_id:self.store.set_status(self.paper_session_id,'paused')
                if self.store:self.store.flush()
            feed,self.feed=self.feed,None
            if feed:threading.Thread(target=feed.stop,daemon=True).start()
            if self._paper_lease:self._paper_lease.release()
            if self._board_lease:self._board_lease.release()
    return MultiStrategyPanel
