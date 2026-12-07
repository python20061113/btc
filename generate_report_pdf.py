# -*- coding: utf-8 -*-
"""Generate 3-hour 30-strategy live paper trading quantitative analysis charts & PDF report."""
from __future__ import annotations

import html
import json
import math
import subprocess
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.font_manager as fm
import matplotlib.pyplot as plt
import numpy as np

REPO_DIR = Path(__file__).resolve().parent
DATA_DIR = REPO_DIR / "arena_runs" / "3h_20261208"
CHART_DIR = DATA_DIR / "charts"
HTML_PATH = DATA_DIR / "report.html"
PDF_PATH = REPO_DIR / "BTC_5M_30策略_3小时实盘量化报告.pdf"
EDGE_EXE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")

# Configure Chinese font in matplotlib
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
]
for fp in FONT_CANDIDATES:
    if Path(fp).exists():
        fm.fontManager.addfont(fp)
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

SERIES_COLORS = {
    "X": "#2563EB",       # Gemini 4 Neon - Royal Blue
    "Y": "#E11D48",       # GPT-6.2 Astra - Rose
    "Z": "#059669",       # DeepSeek v4.1 Flash1017 - Emerald
    "W": "#D97706",       # Qwen4 Max - Amber
    "LEGACY": "#475569",  # 旧系列 - Slate
}

SERIES_SHORT = {
    "X": "X系列 (Gemini 4 Neon)",
    "Y": "Y系列 (GPT-6.2 Astra)",
    "Z": "Z系列 (DeepSeek v4.1 Flash1017)",
    "W": "W系列 (Qwen4 Max)",
    "LEGACY": "旧系列 (基线策略)",
}

SERIES_BADGE_BG = {
    "X": "#DBEAFE",
    "Y": "#FFE4E6",
    "Z": "#D1FAE5",
    "W": "#FEF3C7",
    "LEGACY": "#E2E8F0",
}


def load_data():
    summary = json.loads((DATA_DIR / "summary.json").read_text(encoding="utf-8"))
    rounds = [json.loads(l) for l in (DATA_DIR / "rounds.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    tape = [json.loads(l) for l in (DATA_DIR / "market_tape.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    eq = [json.loads(l) for l in (DATA_DIR / "equity_curve.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    msgs = [json.loads(l) for l in (DATA_DIR / "messages.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    return summary, rounds, tape, eq, msgs


def short_name(name: str, max_len: int = 16) -> str:
    return name if len(name) <= max_len else name[:max_len - 1] + "…"


def identify_key_nodes(rounds: list[dict], summary: dict) -> list[dict]:
    """Identify key market moments across the 37 rounds with per-round strategy PnL attribution."""
    by_round = defaultdict(list)
    for row in summary["strategies"]:
        for tr in row["report"]["trades"]:
            by_round[tr["round_id"]].append((row["strategy"], row["series_code"], tr["side"], tr["cost"], tr["pnl"], tr["reason"]))

    enriched = []
    for rnd in rounds:
        rid = rnd["round_id"]
        trs = by_round.get(rid, [])
        net_all = sum(x[4] for x in trs)
        gross_abs = sum(abs(x[4]) for x in trs)
        best = max(trs, key=lambda x: x[4]) if trs else None
        worst = min(trs, key=lambda x: x[4]) if trs else None
        enriched.append({
            **rnd,
            "trades_count": len(trs),
            "net_all_pnl": net_all,
            "gross_abs_pnl": gross_abs,
            "best_trade": best,
            "worst_trade": worst,
            "trades_list": trs,
        })

    # Select distinct notable rounds by market & PnL criteria
    chosen = []
    used_ids = set()

    def pick(label: str, desc: str, candidates: list[dict], key_fn, reverse: bool = True):
        for item in sorted(candidates, key=key_fn, reverse=reverse):
            if item["round_id"] not in used_ids:
                used_ids.add(item["round_id"])
                chosen.append({"tag": label, "desc": desc, **item})
                return

    valid_chg = [r for r in enriched if r.get("price_change") is not None and r.get("samples", 0) >= 100]
    pick("K1 最大单边暴涨局", "单局正向涨幅最大且振幅居前", valid_chg, lambda r: r["price_change"], True)
    pick("K2 最大单边暴跌局", "单局负向跌幅最大", valid_chg, lambda r: r["price_change"], False)
    pick("K3 最大振幅与基差偏离局", "币安现货相对Chainlink预言机基差达全场峰值（101.85 USD）", valid_chg, lambda r: (r.get("max_abs_basis") or 0.0), True)
    pick("K4 极值反转盈利峰值局", "全场30策略合计净盈利最高（X5/Z3大赚）", valid_chg, lambda r: r["net_all_pnl"], True)
    pick("K5 全场最大回撤冲击局", "多策略尾盘集中翻车，全场30策略单局合计净亏损最大", valid_chg, lambda r: r["net_all_pnl"], False)
    pick("K6 极窄幅低波震荡局", "全3小时振幅最小（<80 USD）且收盘贴线", valid_chg, lambda r: (r.get("range_ref") or 9999.0), False)

    chosen.sort(key=lambda x: x["start"])
    for i, node in enumerate(chosen, 1):
        node["node_id"] = f"N{i}"
    return chosen


def make_charts(summary, rounds, tape, eq, msgs, key_nodes):
    CHART_DIR.mkdir(parents=True, exist_ok=True)
    strategies = summary["strategies"]

    # ------------------------------------------------------------
    # Figure 1: Overall 30-Strategy Ranking + 5-Series Comparison
    # ------------------------------------------------------------
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14.5, 9.2), gridspec_kw={"width_ratios": [1.55, 1.0]})
    fig.patch.set_facecolor("#FFFFFF")

    ordered = list(reversed(strategies))  # bottom to top
    y_pos = np.arange(len(ordered))
    pnls = [r["total_pnl"] for r in ordered]
    colors = [SERIES_COLORS[r["series_code"]] for r in ordered]
    labels = [f"#{r['rank']:02d} [{r['series_code'] if r['series_code']!='LEGACY' else '旧'}] {r['strategy']}" for r in ordered]

    bars = ax1.barh(y_pos, pnls, color=colors, height=0.72, alpha=0.92, edgecolor="none")
    ax1.axvline(0, color="#0F172A", linewidth=1.0)
    ax1.set_yticks(y_pos)
    ax1.set_yticklabels(labels, fontsize=8.5)
    ax1.set_xlabel("总净盈亏 (USDT)", fontsize=10, fontweight="bold")
    ax1.set_title("全部 30 个策略 3 小时实盘总净盈亏排名", fontsize=12, fontweight="bold", pad=10)
    ax1.grid(axis="x", linestyle="--", alpha=0.35)
    ax1.spines["top"].set_visible(False)
    ax1.spines["right"].set_visible(False)
    xmin, xmax = min(pnls) - 2.2, max(pnls) + 2.4
    ax1.set_xlim(xmin, xmax)

    for bar, r in zip(bars, ordered):
        val = r["total_pnl"]
        rep = r["report"]
        tr_txt = f"{val:+.2f} ({rep['closed_trades']}笔/{rep['win_rate']*100:.0f}%)" if rep["closed_trades"] else "0.00 (0笔)"
        ha = "left" if val >= 0 else "right"
        offset = 0.14 if val >= 0 else -0.14
        ax1.text(val + offset, bar.get_y() + bar.get_height() / 2, tr_txt, va="center", ha=ha, fontsize=7.6, color="#1E293B")

    # Legend for series
    handles = [plt.Rectangle((0, 0), 1, 1, color=SERIES_COLORS[k]) for k in ("X", "Z", "LEGACY", "Y", "W")]
    ax1.legend(handles, [SERIES_SHORT[k] for k in ("X", "Z", "LEGACY", "Y", "W")], loc="lower right", fontsize=8, frameon=True, facecolor="#F8FAFC")

    # Right panel: 5-Series Summary
    series_list = summary["series_summary"]
    short_tick = {
        "X": "X系列\n(Neon)",
        "Z": "Z系列\n(DS v4.1)",
        "LEGACY": "旧系列\n(基线)",
        "Y": "Y系列\n(Astra)",
        "W": "W系列\n(Qwen4)",
    }
    s_codes = []
    for g in series_list:
        code = next((k for k, v in SERIES_SHORT.items() if v == g["series"]), "LEGACY")
        s_codes.append(code)
    s_names = [short_tick[c] for c in s_codes]
    x_s = np.arange(len(series_list))
    tot_vals = [g["total_pnl"] for g in series_list]
    avg_vals = [g["avg_pnl_per_strategy"] for g in series_list]
    w = 0.36
    b1 = ax2.bar(x_s - w / 2, tot_vals, width=w, color=[SERIES_COLORS[c] for c in s_codes], alpha=0.92, label="系列总盈亏 (USDT)")
    b2 = ax2.bar(x_s + w / 2, avg_vals, width=w, color=[SERIES_COLORS[c] for c in s_codes], alpha=0.45, hatch="//", edgecolor="#1E293B", linewidth=0.6, label="单策略均盈亏 (USDT)")
    ax2.axhline(0, color="#0F172A", linewidth=1.0)
    ax2.set_xticks(x_s)
    ax2.set_xticklabels(s_names, fontsize=8.5)
    ax2.set_ylabel("净盈亏 (USDT)", fontsize=10, fontweight="bold")
    ax2.set_title("五大 AI 模型系列聚合盈亏对比", fontsize=12, fontweight="bold", pad=10)
    ax2.grid(axis="y", linestyle="--", alpha=0.35)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)
    ax2.legend(loc="upper right", fontsize=8.5)
    ax2.set_ylim(min(tot_vals) - 2.5, max(tot_vals) + 3.2)

    for bar, g in zip(b1, series_list):
        v = g["total_pnl"]
        va = "bottom" if v >= 0 else "top"
        dy = 0.25 if v >= 0 else -0.25
        ax2.text(bar.get_x() + bar.get_width() / 2, v + dy, f"{v:+.2f}\n(胜{g['win_rate']*100:.0f}%)", ha="center", va=va, fontsize=7.8, fontweight="bold")
    for bar, g in zip(b2, series_list):
        v = g["avg_pnl_per_strategy"]
        va = "bottom" if v >= 0 else "top"
        dy = 0.25 if v >= 0 else -0.25
        ax2.text(bar.get_x() + bar.get_width() / 2, v + dy, f"{v:+.2f}", ha="center", va=va, fontsize=7.6, color="#334155")

    plt.tight_layout()
    fig.savefig(CHART_DIR / "fig1_overall_ranking.png", dpi=300)
    plt.close(fig)

    # ------------------------------------------------------------
    # Figure 2: Top Strategies & 5-Series Average PnL Curves
    # ------------------------------------------------------------
    times = [datetime.strptime(row["time"], "%Y-%m-%d %H:%M:%S") for row in eq]
    strat_meta = {r["strategy"]: r for r in strategies}

    fig, (ax_top, ax_ser) = plt.subplots(2, 1, figsize=(13.5, 8.2), sharex=True)
    fig.patch.set_facecolor("#FFFFFF")

    # Top panel: Top 6 + Bottom 3 strategies
    pick_names = [r["strategy"] for r in strategies[:6]] + [r["strategy"] for r in strategies[-3:]]
    palette = ["#2563EB", "#0F766E", "#059669", "#7C3AED", "#0284C7", "#64748B", "#DC2626", "#D97706", "#991B1B"]
    for idx, name in enumerate(pick_names):
        ys = [row["s"].get(name, [0, 0, 0])[2] for row in eq]
        ls = "-" if idx < 6 else "--"
        lw = 2.0 if idx < 3 else 1.5
        ax_top.plot(times, ys, label=f"#{strat_meta[name]['rank']:02d} {short_name(name, 14)} ({ys[-1]:+.2f})", color=palette[idx % len(palette)], linestyle=ls, linewidth=lw)

    ax_top.axhline(0, color="#334155", linewidth=0.9, linestyle=":")
    ax_top.axvspan(datetime.strptime("2026-12-08 05:17:20", "%Y-%m-%d %H:%M:%S"), datetime.strptime("2026-12-08 05:19:20", "%Y-%m-%d %H:%M:%S"), color="#CBD5E1", alpha=0.45, label="服务重启衔接窗")
    ax_top.axvspan(datetime.strptime("2026-12-08 05:31:20", "%Y-%m-%d %H:%M:%S"), datetime.strptime("2026-12-08 05:32:17", "%Y-%m-%d %H:%M:%S"), color="#E2E8F0", alpha=0.45)
    ax_top.set_ylabel("累计净盈亏 (USDT)", fontsize=10, fontweight="bold")
    ax_top.set_title("头部盈利策略与尾部亏损策略 3 小时净值曲线对比", fontsize=12, fontweight="bold")
    ax_top.grid(True, linestyle="--", alpha=0.3)
    ax_top.legend(loc="upper left", ncol=3, fontsize=8, frameon=True, facecolor="#F8FAFC")
    ax_top.spines["top"].set_visible(False)
    ax_top.spines["right"].set_visible(False)

    # Bottom panel: 5 Series Average PnL Curves
    for code in ("X", "Z", "LEGACY", "Y", "W"):
        members = [r["strategy"] for r in strategies if r["series_code"] == code]
        ys = [float(np.mean([row["s"].get(m, [0, 0, 0])[2] for m in members])) for row in eq]
        ax_ser.plot(times, ys, label=f"{SERIES_SHORT[code]} (n={len(members)}, 终值={ys[-1]:+.2f})", color=SERIES_COLORS[code], linewidth=2.2)

    ax_ser.axhline(0, color="#334155", linewidth=0.9, linestyle=":")
    ax_ser.set_ylabel("单策略平均净盈亏 (USDT)", fontsize=10, fontweight="bold")
    ax_ser.set_xlabel("北京时间 (2026-12-08)", fontsize=10, fontweight="bold")
    ax_ser.set_title("五大模型系列单策略平均累计盈亏曲线", fontsize=12, fontweight="bold")
    ax_ser.grid(True, linestyle="--", alpha=0.3)
    ax_ser.legend(loc="lower left", ncol=2, fontsize=8.5, frameon=True, facecolor="#F8FAFC")
    ax_ser.spines["top"].set_visible(False)
    ax_ser.spines["right"].set_visible(False)
    ax_ser.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))

    plt.tight_layout()
    fig.savefig(CHART_DIR / "fig2_pnl_curves_overview.png", dpi=300)
    plt.close(fig)

    # ------------------------------------------------------------
    # Figure 3: 5-Series Small Multiples (All 30 Curves)
    # ------------------------------------------------------------
    fig, axes = plt.subplots(2, 3, figsize=(14.5, 7.8))
    fig.patch.set_facecolor("#FFFFFF")
    axes_flat = axes.flatten()
    series_order = ["X", "Y", "Z", "W", "LEGACY"]
    line_styles = ["-", "--", "-.", ":", "-", "--", "-.", ":"]
    sub_colors = ["#1D4ED8", "#059669", "#D97706", "#DC2626", "#7C3AED", "#0284C7", "#0F766E", "#475569"]

    for idx, code in enumerate(series_order):
        ax = axes_flat[idx]
        members = [r for r in strategies if r["series_code"] == code]
        for j, r in enumerate(members):
            name = r["strategy"]
            ys = [row["s"].get(name, [0, 0, 0])[2] for row in eq]
            ax.plot(times, ys, label=f"#{r['rank']} {short_name(name, 11)} ({r['total_pnl']:+.2f})", color=sub_colors[j % len(sub_colors)], linestyle=line_styles[j % len(line_styles)], linewidth=1.4)
        ax.axhline(0, color="#64748B", linewidth=0.8, linestyle=":")
        ax.set_title(SERIES_SHORT[code], fontsize=10.5, fontweight="bold", color=SERIES_COLORS[code])
        ax.grid(True, linestyle="--", alpha=0.28)
        ax.legend(loc="best", fontsize=6.8, frameon=True, facecolor="#FFFFFF", framealpha=0.88)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))

    # 6th panel: Final PnL Box/Strip Summary across Series
    ax6 = axes_flat[5]
    data_box = [[r["total_pnl"] for r in strategies if r["series_code"] == c] for c in series_order]
    bp = ax6.boxplot(data_box, patch_artist=True, widths=0.5, showmeans=True)
    for patch, code in zip(bp["boxes"], series_order):
        patch.set_facecolor(SERIES_COLORS[code])
        patch.set_alpha(0.55)
    for i, (vals, code) in enumerate(zip(data_box, series_order), 1):
        ax6.scatter([i] * len(vals), vals, color=SERIES_COLORS[code], s=22, zorder=4, alpha=0.9)
    ax6.axhline(0, color="#64748B", linewidth=0.8, linestyle=":")
    ax6.set_xticks(range(1, 6))
    ax6.set_xticklabels(["X(Neon)", "Y(Astra)", "Z(DS)", "W(Qwen)", "旧系列"], fontsize=8.5)
    ax6.set_title("各系列终值分布箱线图 (USDT)", fontsize=10.5, fontweight="bold")
    ax6.grid(axis="y", linestyle="--", alpha=0.28)
    ax6.spines["top"].set_visible(False)
    ax6.spines["right"].set_visible(False)

    plt.tight_layout()
    fig.savefig(CHART_DIR / "fig3_series_small_multiples.png", dpi=300)
    plt.close(fig)

    # ------------------------------------------------------------
    # Figure 4: 3-Hour Live Market Curve & Key Nodes
    # ------------------------------------------------------------
    tape_sub = tape[::2]  # 0.5 Hz downsampled for crisp plotting
    t_times = [datetime.strptime(row["time"], "%Y-%m-%d %H:%M:%S") for row in tape_sub]
    ref_arr = np.array([row["reference"] if row.get("reference") is not None else np.nan for row in tape_sub], dtype=float)
    spot_arr = np.array([row["spot"] if row.get("spot") is not None else np.nan for row in tape_sub], dtype=float)
    tgt_arr = np.array([row["target"] if row.get("target") is not None else np.nan for row in tape_sub], dtype=float)
    basis_arr = np.array([row["spot_basis"] if row.get("spot_basis") is not None else np.nan for row in tape_sub], dtype=float)

    fig, (ax_px, ax_bs, ax_rnd) = plt.subplots(3, 1, figsize=(14.0, 9.6), gridspec_kw={"height_ratios": [1.8, 0.9, 1.0]}, sharex=True)
    fig.patch.set_facecolor("#FFFFFF")

    ax_px.plot(t_times, spot_arr, color="#94A3B8", linewidth=0.9, alpha=0.85, label="币安 BTC/USDT 现货价")
    ax_px.plot(t_times, ref_arr, color="#059669", linewidth=1.35, label="Chainlink BTC 预言机参考价")
    ax_px.step(t_times, tgt_arr, where="post", color="#D97706", linewidth=1.1, linestyle="--", alpha=0.85, label="每局目标价 (Target K)")

    ax_px.set_ylim(min(np.nanmin(ref_arr), np.nanmin(spot_arr)) - 40, max(np.nanmax(ref_arr), np.nanmax(spot_arr)) + 95)
    offsets = [(-26, 14), (24, 34), (-22, 16), (22, 36), (-18, 14), (20, 32)]
    for idx_n, node in enumerate(key_nodes):
        t_mid = datetime.fromtimestamp((node["start"] + node["end"]) / 2.0)
        y_mark = node.get("high_ref") or node.get("target") or 47600.0
        ox, oy = offsets[idx_n % len(offsets)]
        ax_px.axvspan(datetime.fromtimestamp(node["start"]), datetime.fromtimestamp(node["end"]), color="#FEF08A", alpha=0.28)
        ax_px.annotate(
            f"{node['node_id']}({node['price_change']:+.0f}$)",
            xy=(t_mid, y_mark), xytext=(ox, oy), textcoords="offset points",
            ha="center", va="bottom", fontsize=7.6, fontweight="bold",
            bbox=dict(boxstyle="round,pad=0.24", fc="#1E293B", ec="none", alpha=0.88), color="#FFFFFF",
            arrowprops=dict(arrowstyle="-", color="#475569", lw=0.8),
        )

    ax_px.set_ylabel("BTC 价格 (USD)", fontsize=10, fontweight="bold")
    ax_px.set_title("3 小时实盘 BTC 价格走势、目标线与关键市场节点 (N1~N6)", fontsize=12, fontweight="bold")
    ax_px.grid(True, linestyle="--", alpha=0.3)
    ax_px.legend(loc="upper left", ncol=3, fontsize=8.5, frameon=True, facecolor="#F8FAFC")
    ax_px.spines["top"].set_visible(False)
    ax_px.spines["right"].set_visible(False)

    ax_bs.plot(t_times, basis_arr, color="#2563EB", linewidth=0.85, alpha=0.9)
    ax_bs.axhline(0, color="#0F172A", linewidth=0.8)
    ax_bs.axhline(30, color="#DC2626", linewidth=0.7, linestyle="--", alpha=0.5)
    ax_bs.axhline(-30, color="#DC2626", linewidth=0.7, linestyle="--", alpha=0.5)
    ax_bs.set_ylabel("基差 Spot-Ref ($)", fontsize=9.5, fontweight="bold")
    ax_bs.set_title("币安现货 vs Chainlink 预言机实时基差（虚线为 ±30 USD）", fontsize=10.5, fontweight="bold")
    ax_bs.grid(True, linestyle="--", alpha=0.3)
    ax_bs.spines["top"].set_visible(False)
    ax_bs.spines["right"].set_visible(False)

    # Bottom: per-round price change vs 30-strategy round aggregate PnL
    by_round_pnl = defaultdict(float)
    for row in strategies:
        for tr in row["report"]["trades"]:
            by_round_pnl[tr["round_id"]] += float(tr["pnl"])
    r_mids = [datetime.fromtimestamp((rnd["start"] + rnd["end"]) / 2.0) for rnd in rounds]
    r_chgs = [rnd.get("price_change") or 0.0 for rnd in rounds]
    r_pnls = [by_round_pnl.get(rnd["round_id"], 0.0) for rnd in rounds]
    bar_cols = ["#10B981" if c >= 0 else "#F43F5E" for c in r_chgs]
    ax_rnd.bar(r_mids, r_chgs, width=0.0024, color=bar_cols, alpha=0.65, label="单局 BTC 涨跌 (USD, 左轴)")
    ax_rnd.axhline(0, color="#0F172A", linewidth=0.8)
    ax_rnd.set_ylabel("单局涨跌 (USD)", fontsize=9.5, fontweight="bold")
    ax_rnd2 = ax_rnd.twinx()
    ax_rnd2.plot(r_mids, r_pnls, color="#1E293B", marker="o", markersize=3.5, linewidth=1.4, label="30策略单局总盈亏 (USDT, 右轴)")
    ax_rnd2.axhline(0, color="#64748B", linewidth=0.6, linestyle=":")
    ax_rnd2.set_ylabel("30策略单局净盈亏 (USDT)", fontsize=9.5, fontweight="bold")
    ax_rnd.set_title("逐局 BTC 涨跌幅度 vs 30 策略单局聚合净盈亏", fontsize=10.5, fontweight="bold")
    ax_rnd.grid(True, linestyle="--", alpha=0.28)
    ax_rnd.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax_rnd.set_xlabel("北京时间 (2026-12-08)", fontsize=10, fontweight="bold")

    plt.tight_layout()
    fig.savefig(CHART_DIR / "fig4_market_curve_nodes.png", dpi=300)
    plt.close(fig)

    # ------------------------------------------------------------
    # Figure 5: Category Performance & Series x Category Matrix
    # ------------------------------------------------------------
    fig, (ax_c1, ax_c2) = plt.subplots(1, 2, figsize=(14.0, 5.4), gridspec_kw={"width_ratios": [1.15, 1.0]})
    fig.patch.set_facecolor("#FFFFFF")

    cats = summary["category_summary"]
    cats_rev = list(reversed(cats))
    cy = np.arange(len(cats_rev))
    ctot = [c["total_pnl"] for c in cats_rev]
    cavg = [c["avg_pnl_per_strategy"] for c in cats_rev]
    clab = [f"#{c['rank']} {c['category']}\n({c['strategy_count']}策略/{c['total_trades']}笔/胜{c['win_rate']*100:.0f}%)" for c in cats_rev]
    ccol = ["#059669" if v >= 0 else "#E11D48" for v in ctot]
    bars_c = ax_c1.barh(cy, ctot, color=ccol, height=0.62, alpha=0.88)
    ax_c1.axvline(0, color="#0F172A", linewidth=1.0)
    ax_c1.set_yticks(cy)
    ax_c1.set_yticklabels(clab, fontsize=8.5)
    ax_c1.set_xlabel("分类总净盈亏 (USDT)", fontsize=10, fontweight="bold")
    ax_c1.set_title("6 大量化策略分类聚合盈亏排名", fontsize=11.5, fontweight="bold")
    ax_c1.grid(axis="x", linestyle="--", alpha=0.35)
    ax_c1.spines["top"].set_visible(False)
    ax_c1.spines["right"].set_visible(False)
    ax_c1.set_xlim(min(ctot) - 5.2, max(ctot) + 4.8)
    for b, c in zip(bars_c, cats_rev):
        v = c["total_pnl"]
        ha = "left" if v >= 0 else "right"
        dx = 0.2 if v >= 0 else -0.2
        ax_c1.text(v + dx, b.get_y() + b.get_height() / 2, f"{v:+.2f} (均{c['avg_pnl_per_strategy']:+.2f})", va="center", ha=ha, fontsize=8.2, fontweight="bold")

    # Heatmap: Category x Series Total PnL
    cat_order = [c["category"] for c in cats]
    ser_order = ["X", "Z", "LEGACY", "Y", "W"]
    mat = np.full((len(cat_order), len(ser_order)), np.nan)
    cnt_mat = np.zeros((len(cat_order), len(ser_order)), dtype=int)
    for i, cat_name in enumerate(cat_order):
        for j, sc in enumerate(ser_order):
            items = [r for r in strategies if r["category"] == cat_name and r["series_code"] == sc]
            if items:
                mat[i, j] = sum(r["total_pnl"] for r in items)
                cnt_mat[i, j] = len(items)

    masked = np.ma.masked_invalid(mat)
    cmap = plt.cm.RdYlGn.copy()
    cmap.set_bad(color="#F1F5F9")
    im = ax_c2.imshow(masked, cmap=cmap, vmin=-6.0, vmax=6.0, aspect="auto")
    ax_c2.set_xticks(np.arange(len(ser_order)))
    ax_c2.set_xticklabels(["X(Neon)", "Z(DS)", "旧系列", "Y(Astra)", "W(Qwen)"], fontsize=8.8)
    ax_c2.set_yticks(np.arange(len(cat_order)))
    ax_c2.set_yticklabels(cat_order, fontsize=8.5)
    ax_c2.set_title("模型系列 × 策略分类 盈亏矩阵 (USDT / 策略数)", fontsize=11.5, fontweight="bold")
    for i in range(len(cat_order)):
        for j in range(len(ser_order)):
            if cnt_mat[i, j] > 0:
                val = mat[i, j]
                txt_col = "#FFFFFF" if abs(val) > 3.8 else "#0F172A"
                ax_c2.text(j, i, f"{val:+.2f}\n(n={cnt_mat[i, j]})", ha="center", va="center", fontsize=8, fontweight="bold", color=txt_col)
            else:
                ax_c2.text(j, i, "—", ha="center", va="center", fontsize=9, color="#94A3B8")
    fig.colorbar(im, ax=ax_c2, shrink=0.82, label="系列类内净盈亏 (USDT)")

    plt.tight_layout()
    fig.savefig(CHART_DIR / "fig5_category_analysis.png", dpi=300)
    plt.close(fig)

    # ------------------------------------------------------------
    # Figure 6: Diagnostics & Payoff Asymmetry
    # ------------------------------------------------------------
    fig, (ax_d1, ax_d2) = plt.subplots(1, 2, figsize=(14.0, 5.4))
    fig.patch.set_facecolor("#FFFFFF")

    # Left: Exit breakdown (Profit vs Loss) for active high-trade or extreme strategies
    focus_names = [
        "W3_盘口压力_毒性过滤剥头皮",
        "W2_在线专家加权_自适应集成",
        "Y5_盘口错杀_报价弹性回补",
        "Y4_卖一耗竭_扫档前置",
        "Y7_尾盘挑战者_穿线时间差",
        "合并01_趋势与突破",
        "P3_V5_零爆仓重炮版",
        "X1_三层定价_现货领跑EV",
        "Z2_隐含波动率_方差溢价套利",
        "X5_无量纲反转_P3V6精修",
    ]
    rmap = {r["strategy"]: r for r in strategies}
    pos_sums, neg_sums, flabels = [], [], []
    for fn in reversed(focus_names):
        trs = rmap[fn]["report"]["trades"]
        pos_sums.append(sum(t["pnl"] for t in trs if t["pnl"] > 0))
        neg_sums.append(sum(t["pnl"] for t in trs if t["pnl"] < 0))
        flabels.append(f"{short_name(fn, 14)} ({len(trs)}笔)")
    fy = np.arange(len(focus_names))
    ax_d1.barh(fy, pos_sums, color="#10B981", height=0.62, label="总盈利单贡献 (+)")
    ax_d1.barh(fy, neg_sums, color="#EF4444", height=0.62, label="总亏损单拖累 (-)")
    ax_d1.axvline(0, color="#0F172A", linewidth=1.0)
    ax_d1.set_yticks(fy)
    ax_d1.set_yticklabels(flabels, fontsize=8.3)
    ax_d1.set_xlabel("盈利贡献 vs 亏损拖累 (USDT)", fontsize=9.8, fontweight="bold")
    ax_d1.set_title("典型策略正负单盈亏结构拆解（揭示盈亏比失衡）", fontsize=11.5, fontweight="bold")
    ax_d1.legend(loc="lower left", fontsize=8.2)
    ax_d1.grid(axis="x", linestyle="--", alpha=0.32)
    ax_d1.spines["top"].set_visible(False)
    ax_d1.spines["right"].set_visible(False)

    # Right: Trade Count vs Win Rate vs PnL bubble chart (25 traded strategies)
    traded = [r for r in strategies if r["report"]["closed_trades"] > 0]
    tx = [r["report"]["closed_trades"] for r in traded]
    ty = [r["report"]["win_rate"] * 100.0 for r in traded]
    tsize = [max(45.0, abs(r["total_pnl"]) * 55.0) for r in traded]
    tcol = [SERIES_COLORS[r["series_code"]] for r in traded]
    ax_d2.scatter(tx, ty, s=tsize, c=tcol, alpha=0.78, edgecolors="#0F172A", linewidths=0.7)
    ax_d2.axhline(50, color="#64748B", linestyle="--", linewidth=0.9)
    ax_d2.set_xlim(-5, 96)
    ax_d2.set_ylim(-14, 114)
    # Explicit non-overlapping label offsets for clustered points
    custom_offsets = {
        "Q1_期权隐含偏离套利": (12, -1),
        "Z3_时段体制钟_趋势回归双模": (12, -12),
        "Q4_Q1V2与v13高胜率双核": (12, -23),
        "Z1_经验概率曲面_相对错价": (12, -34),
        "Y8_静止领先_倒计时重定价": (18, 8),
        "T1_高频反复进出测试版": (8, 4),
        "X2_双幂跳跃过滤_厚尾定价": (8, 7),
        "X1_三层定价_现货领跑EV": (8, -5),
        "W1_结算感知_预言机时滞锁定": (8, -16),
        "X3_微观结构_OFI微价驱动": (8, -27),
        "Z2_隐含波动率_方差溢价套利": (-85, -14),
        "W2_在线专家加权_自适应集成": (-15, 11),
        "W3_盘口压力_毒性过滤剥头皮": (-88, -16),
        "Y5_盘口错杀_报价弹性回补": (8, -4),
        "X5_无量纲反转_P3V6精修": (10, 4),
        "Y4_卖一耗竭_扫档前置": (10, -2),
        "Y7_尾盘挑战者_穿线时间差": (10, 3),
        "合并01_趋势与突破": (10, 8),
        "P3_V5_零爆仓重炮版": (10, -4),
    }
    for r in traded:
        if r["strategy"] in custom_offsets:
            ox, oy = custom_offsets[r["strategy"]]
            ax_d2.annotate(
                f"{short_name(r['strategy'], 10)} ({r['total_pnl']:+.2f})",
                (r["report"]["closed_trades"], r["report"]["win_rate"] * 100.0),
                xytext=(ox, oy), textcoords="offset points", fontsize=7.2, color="#1E293B",
            )
    ax_d2.set_xlabel("已平仓交易笔数", fontsize=9.8, fontweight="bold")
    ax_d2.set_ylabel("胜率 (%)", fontsize=9.8, fontweight="bold")
    ax_d2.set_title("交易频率 × 胜率 × 净盈亏（气泡大小代表盈亏绝对值）", fontsize=11.5, fontweight="bold")
    ax_d2.grid(True, linestyle="--", alpha=0.32)
    ax_d2.spines["top"].set_visible(False)
    ax_d2.spines["right"].set_visible(False)

    plt.tight_layout()
    fig.savefig(CHART_DIR / "fig6_diagnostics_attribution.png", dpi=300)
    plt.close(fig)


def render_html(summary, rounds, tape, eq, msgs, key_nodes) -> str:
    strategies = summary["strategies"]
    total_trades = sum(r["report"]["closed_trades"] for r in strategies)
    total_wins = sum(r["report"]["wins"] for r in strategies)
    pos_count = sum(1 for r in strategies if r["total_pnl"] > 1e-9)
    neg_count = sum(1 for r in strategies if r["total_pnl"] < -1e-9)
    zero_count = len(strategies) - pos_count - neg_count
    all_net_pnl = sum(r["total_pnl"] for r in strategies)
    best_strat = strategies[0]
    best_series = summary["series_summary"][0]

    # Market statistics
    refs = [t["reference"] for t in tape if t.get("reference") is not None]
    bases = [t["spot_basis"] for t in tape if t.get("spot_basis") is not None]
    spreads = [t["up_ask"] - t["up_bid"] for t in tape if t.get("up_ask") is not None and t.get("up_bid") is not None]
    up_wins = sum(1 for r in rounds if r.get("winner") == "up")
    dn_wins = sum(1 for r in rounds if r.get("winner") == "down")

    # Series pill helper
    def pill(code: str, text: str | None = None) -> str:
        col = SERIES_COLORS.get(code, "#475569")
        bg = SERIES_BADGE_BG.get(code, "#E2E8F0")
        lbl = text or (code + "系列" if code != "LEGACY" else "旧系列")
        return f'<span class="pill" style="background:{bg};color:{col};border:1px solid {col}33;">{html.escape(lbl)}</span>'

    def fmt_pnl(val: float) -> str:
        cls = "pos" if val > 1e-9 else "neg" if val < -1e-9 else "zero"
        return f'<span class="{cls}">{val:+.4f}</span>'

    short_model_badge = {
        "X": "X · Neon",
        "Y": "Y · Astra",
        "Z": "Z · DS v4.1",
        "W": "W · Qwen4",
        "LEGACY": "旧 · 基线",
    }

    # 30-strategy rows
    all_rows_html = []
    for r in strategies:
        rep = r["report"]
        ec = r["event_counts"]
        wr_str = f"{rep['win_rate']*100:.1f}%" if rep["closed_trades"] else "—"
        avg_str = f"{rep['average_pnl']:+.4f}" if rep["closed_trades"] else "—"
        unrl = r["open_position"]["unrealized_pnl"] if r.get("open_position") else 0.0
        unrl_str = f"{unrl:+.4f}" if r.get("open_position") else "—"
        ev_str = f"信{ec.get('signal',0)}/撤{ec.get('cancel',0)}/拦{ec.get('blocked',0)}"
        all_rows_html.append(f"""
        <tr>
          <td class="tc fw">#{r['rank']:02d}</td>
          <td class="fw">{html.escape(r['strategy'])}<div class="sub">{html.escape(r['source_file'])}</div></td>
          <td class="tc">{pill(r['series_code'], short_model_badge[r['series_code']])}</td>
          <td>{html.escape(r['category'])} <span class="sub">(#{r['category_rank']})</span></td>
          <td class="tc">{rep['closed_trades']} ({rep['wins']}/{rep['losses']})</td>
          <td class="tc">{wr_str}</td>
          <td class="tr">{fmt_pnl(rep['realized_pnl'])}</td>
          <td class="tr">{unrl_str}</td>
          <td class="tr fw">{fmt_pnl(r['total_pnl'])}</td>
          <td class="tr">{rep['max_realized_drawdown']:.4f}</td>
          <td class="tr">{avg_str}</td>
          <td class="tc sub">{ev_str}</td>
        </tr>""")

    # Series summary table rows
    ser_rows_html = []
    for g in summary["series_summary"]:
        code = next((k for k, v in SERIES_SHORT.items() if v == g["series"]), "LEGACY")
        ser_rows_html.append(f"""
        <tr>
          <td class="tc fw">#{g['rank']}</td>
          <td>{pill(code, g['series'])}</td>
          <td class="tc">{g['strategy_count']} / {g['traded_strategies']} / {g['positive_strategies']}</td>
          <td class="tc">{g['total_trades']} ({g['total_wins']}/{g['total_losses']})</td>
          <td class="tc">{g['win_rate']*100:.1f}%</td>
          <td class="tr fw">{fmt_pnl(g['total_pnl'])}</td>
          <td class="tr">{fmt_pnl(g['avg_pnl_per_strategy'])}</td>
          <td>{html.escape(g['best_strategy'])} ({g['best_strategy_pnl']:+.4f})</td>
        </tr>""")

    # Key nodes table rows
    node_rows_html = []
    for nd in key_nodes:
        best_t = f"{short_name(nd['best_trade'][0], 14)} ({nd['best_trade'][4]:+.2f})" if nd["best_trade"] else "—"
        worst_t = f"{short_name(nd['worst_trade'][0], 14)} ({nd['worst_trade'][4]:+.2f})" if nd["worst_trade"] else "—"
        win_lbl = "涨 (Up)" if nd["winner"] == "up" else "跌 (Down)"
        node_rows_html.append(f"""
        <tr>
          <td class="tc fw">{nd['node_id']}</td>
          <td><b>{html.escape(nd['tag'])}</b><div class="sub">{html.escape(nd['desc'])}</div></td>
          <td class="tc">{nd['start_time'][11:]} ~ {nd['end_time'][11:]}<div class="sub">{nd['round_id'][-10:]}</div></td>
          <td class="tc">{win_lbl}</td>
          <td class="tr">{nd['price_change']:+.2f}$</td>
          <td class="tr">{nd['range_ref']:.2f}$</td>
          <td class="tr">{nd['max_abs_basis']:.2f}$</td>
          <td class="tc">{nd['trades_count']}</td>
          <td class="tr fw">{fmt_pnl(nd['net_all_pnl'])}</td>
          <td class="sub">最佳: {html.escape(best_t)}<br/>最差: {html.escape(worst_t)}</td>
        </tr>""")

    # Category summary + Intra-category rankings
    cat_sum_rows = []
    for c in summary["category_summary"]:
        cat_sum_rows.append(f"""
        <tr>
          <td class="tc fw">#{c['rank']}</td>
          <td class="fw">{html.escape(c['category'])}</td>
          <td class="tc">{c['strategy_count']} / {c['traded_strategies']} / {c['positive_strategies']}</td>
          <td class="tc">{c['total_trades']} ({c['total_wins']}/{c['total_losses']})</td>
          <td class="tc">{c['win_rate']*100:.1f}%</td>
          <td class="tr fw">{fmt_pnl(c['total_pnl'])}</td>
          <td class="tr">{fmt_pnl(c['avg_pnl_per_strategy'])}</td>
          <td>{html.escape(c['best_strategy'])} ({c['best_strategy_pnl']:+.4f})</td>
        </tr>""")

    cat_detail_blocks = []
    for c in summary["category_summary"]:
        cname = c["category"]
        members = [r for r in strategies if r["category"] == cname]
        m_rows = []
        for m in members:
            rep = m["report"]
            wr = f"{rep['win_rate']*100:.1f}%" if rep["closed_trades"] else "—"
            exit_top = ", ".join(f"{k}({v})" for k, v in list(rep["exit_reasons"].items())[:2]) or "—"
            m_rows.append(f"""
            <tr>
              <td class="tc fw">类内 #{m['category_rank']}</td>
              <td class="tc">全榜 #{m['rank']:02d}</td>
              <td class="fw">{html.escape(m['strategy'])}</td>
              <td class="tc">{pill(m['series_code'])}</td>
              <td class="tc">{rep['closed_trades']} ({rep['wins']}/{rep['losses']})</td>
              <td class="tc">{wr}</td>
              <td class="tr fw">{fmt_pnl(m['total_pnl'])}</td>
              <td class="tr">{rep['max_realized_drawdown']:.4f}</td>
              <td class="sub">{html.escape(exit_top)}</td>
            </tr>""")
        cat_detail_blocks.append(f"""
        <div class="cat-card">
          <div class="cat-head">
            <span><b>#{c['rank']} {html.escape(cname)}</b>（共 {c['strategy_count']} 个策略｜类合计净盈亏：{c['total_pnl']:+.4f} USDT｜类平均：{c['avg_pnl_per_strategy']:+.4f} USDT）</span>
          </div>
          <table>
            <thead><tr><th>类内排名</th><th>总榜</th><th>策略名称</th><th>系列</th><th>交易(胜/负)</th><th>胜率</th><th>总净盈亏</th><th>最大回撤</th><th>主要退出方式</th></tr></thead>
            <tbody>{''.join(m_rows)}</tbody>
          </table>
        </div>""")

    fig1_uri = (CHART_DIR / "fig1_overall_ranking.png").resolve().as_uri()
    fig2_uri = (CHART_DIR / "fig2_pnl_curves_overview.png").resolve().as_uri()
    fig3_uri = (CHART_DIR / "fig3_series_small_multiples.png").resolve().as_uri()
    fig4_uri = (CHART_DIR / "fig4_market_curve_nodes.png").resolve().as_uri()
    fig5_uri = (CHART_DIR / "fig5_category_analysis.png").resolve().as_uri()
    fig6_uri = (CHART_DIR / "fig6_diagnostics_attribution.png").resolve().as_uri()

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>BTC 5M 30策略 3小时实盘量化报告</title>
<style>
  @page {{
    size: A4;
    margin: 12mm 12mm 13mm 12mm;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: "Microsoft YaHei", "PingFang SC", "SimHei", sans-serif;
    color: #0F172A;
    font-size: 9.2pt;
    line-height: 1.48;
    margin: 0;
    background: #FFFFFF;
  }}
  .cover-banner {{
    background: linear-gradient(135deg, #0F172A 0%, #1E3A8A 65%, #1D4ED8 100%);
    color: #FFFFFF;
    padding: 20px 24px;
    border-radius: 10px;
    margin-bottom: 14px;
  }}
  .cover-banner h1 {{
    margin: 0 0 6px 0;
    font-size: 18pt;
    letter-spacing: 0.4px;
  }}
  .cover-sub {{
    font-size: 9.5pt;
    color: #CBD5E1;
    margin: 0;
  }}
  .legend-bar {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 10px 0 14px 0;
    padding: 9px 12px;
    background: #F8FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    align-items: center;
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(6, 1fr);
    gap: 8px;
    margin-bottom: 14px;
  }}
  .kpi-card {{
    background: #F8FAFC;
    border: 1px solid #CBD5E1;
    border-top: 3px solid #2563EB;
    border-radius: 6px;
    padding: 8px 10px;
  }}
  .kpi-label {{ font-size: 7.8pt; color: #475569; }}
  .kpi-val {{ font-size: 12pt; font-weight: bold; color: #0F172A; margin-top: 2px; }}
  .kpi-sub {{ font-size: 7.4pt; color: #64748B; margin-top: 2px; }}
  h2 {{
    font-size: 12.5pt;
    color: #1E3A8A;
    border-left: 4px solid #2563EB;
    padding-left: 9px;
    margin: 16px 0 8px 0;
    page-break-after: avoid;
  }}
  h3 {{
    font-size: 10.5pt;
    color: #0F172A;
    margin: 10px 0 6px 0;
    page-break-after: avoid;
  }}
  .note-box {{
    background: #EFF6FF;
    border-left: 3.5px solid #2563EB;
    padding: 8px 12px;
    border-radius: 0 6px 6px 0;
    margin: 8px 0 12px 0;
    font-size: 8.6pt;
    break-inside: avoid;
  }}
  .warn-box {{
    background: #FFFBEB;
    border-left: 3.5px solid #D97706;
    padding: 8px 12px;
    border-radius: 0 6px 6px 0;
    margin: 8px 0 12px 0;
    font-size: 8.6pt;
    break-inside: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin: 6px 0 12px 0;
    font-size: 7.8pt;
  }}
  thead {{ display: table-header-group; }}
  tr {{ break-inside: avoid; }}
  th {{
    background: #1E293B;
    color: #FFFFFF;
    font-weight: bold;
    padding: 5px 5px;
    text-align: center;
    border: 1px solid #334155;
  }}
  td {{
    padding: 4px 5px;
    border: 1px solid #E2E8F0;
    vertical-align: middle;
  }}
  tbody tr:nth-child(even) {{ background: #F8FAFC; }}
  .tc {{ text-align: center; }}
  .tr {{ text-align: right; }}
  .fw {{ font-weight: bold; }}
  .pos {{ color: #059669; font-weight: bold; }}
  .neg {{ color: #DC2626; font-weight: bold; }}
  .zero {{ color: #64748B; }}
  .sub {{ font-size: 7pt; color: #64748B; font-weight: normal; }}
  .pill {{
    display: inline-block;
    padding: 1px 6px;
    border-radius: 10px;
    font-size: 7.2pt;
    font-weight: bold;
    white-space: nowrap;
  }}
  .fig-box {{
    text-align: center;
    margin: 8px 0 12px 0;
    break-inside: avoid;
  }}
  .fig-box img {{
    max-width: 100%;
    height: auto;
    border: 1px solid #E2E8F0;
    border-radius: 6px;
  }}
  .fig-cap {{
    font-size: 8pt;
    color: #475569;
    margin-top: 4px;
  }}
  .cat-card {{
    margin-bottom: 10px;
    break-inside: avoid;
  }}
  .cat-head {{
    background: #F1F5F9;
    border-left: 3.5px solid #0F172A;
    padding: 5px 9px;
    font-size: 8.8pt;
    margin-bottom: 3px;
  }}
  .mod-card {{
    border: 1px solid #CBD5E1;
    border-left: 4px solid #DC2626;
    border-radius: 6px;
    padding: 8px 11px;
    margin-bottom: 8px;
    background: #FFFFFF;
    break-inside: avoid;
  }}
  .mod-card.opt {{ border-left-color: #2563EB; }}
  .mod-title {{ font-weight: bold; font-size: 9.2pt; color: #0F172A; margin-bottom: 3px; }}
  .page-break {{ page-break-before: always; }}
  code {{
    background: #F1F5F9;
    padding: 0.5px 3.5px;
    border-radius: 3px;
    font-family: Consolas, "Courier New", monospace;
    font-size: 8pt;
    color: #0F172A;
  }}
  table.compact {{
    font-size: 7.2pt;
  }}
  table.compact th {{
    padding: 4px 3px;
  }}
  table.compact td {{
    padding: 2.5px 3.5px;
  }}
  ul {{ margin: 4px 0 6px 18px; padding: 0; }}
  li {{ margin-bottom: 3px; }}
</style>
</head>
<body>

<div class="cover-banner">
  <h1>Predict.fun BTC 5分钟预测市场 · 30策略 3小时实盘量化分析报告</h1>
  <p class="cover-sub">
    实盘时间：{html.escape(summary['started_at'])} ~ {html.escape(summary.get('ended_at', summary['updated_at']))}（北京时间） ｜
    有效时长：{summary['elapsed_seconds']:.1f} 秒（37 个 5 分钟局次） ｜
    撮合模型：FOK 盘口深度撮合 · 延迟 1000 ms · 费率 200 bps
  </p>
</div>

<div class="legend-bar">
  <span class="fw" style="font-size:8.5pt;">系列模型归属图例：</span>
  {pill("X", "X系列 = Gemini 4 Neon (8策略)")}
  {pill("Y", "Y系列 = GPT-6.2 Astra (8策略)")}
  {pill("Z", "Z系列 = DeepSeek v4.1 Flash1017 (3策略)")}
  {pill("W", "W系列 = Qwen4 Max (3策略)")}
  {pill("LEGACY", "旧系列 = 原始基线策略 (8策略)")}
</div>

<div class="kpi-grid">
  <div class="kpi-card">
    <div class="kpi-label">参战策略 / 出手数</div>
    <div class="kpi-val">30 / 25</div>
    <div class="kpi-sub">盈利 {pos_count} · 亏损 {neg_count} · 空仓 {zero_count}</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">3小时总成交笔数</div>
    <div class="kpi-val">{total_trades} 笔</div>
    <div class="kpi-sub">总胜 {total_wins} 笔（整体胜率 {total_wins/total_trades*100:.1f}%）</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">全场总冠军策略</div>
    <div class="kpi-val pos">{best_strat['total_pnl']:+.4f} U</div>
    <div class="kpi-sub">{html.escape(best_strat['strategy'])} (X系列)</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">五大系列第一名</div>
    <div class="kpi-val pos">{best_series['total_pnl']:+.4f} U</div>
    <div class="kpi-sub">X系列 (均+{best_series['avg_pnl_per_strategy']:.2f} U/策略)</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">单策略最高均值系列</div>
    <div class="kpi-val pos">+1.3754 U</div>
    <div class="kpi-sub">Z系列 DeepSeek (3/3全盈利)</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-label">实盘 BTC 区间 / 胜率</div>
    <div class="kpi-val">{min(refs):.0f}~{max(refs):.0f}</div>
    <div class="kpi-sub">涨局 {up_wins} / 跌局 {dn_wins}（37局）</div>
  </div>
</div>

<div class="note-box">
  <b>实验口径与工程稳定性说明：</b>全部 30 个策略在统一 <code>PaperSession</code> + <code>LiveFeed</code> 下共享同一条 Predict.fun 盘口/Chainlink 预言机 + 币安现货实时流（每策略独立初始资金 100 USDT，严格执行 <code>safety.py</code> 单笔 5U / 单局 10U / 单日亏损 7U 硬护栏）。运行期间在 <code>05:17</code> 与 <code>05:31</code> 曾分别因宿主服务重启及单次磁盘锁中断，系统自动无缝断点续跑（均在 0 持仓/极短空档期恢复，合计 37 局、10,817 条 1Hz 行情带、1,631 条事件日志完整保留）。
</div>

<h2>一、整体盈亏排名（30 策略与五大 AI 模型系列对比）</h2>

<div class="fig-box">
  <img src="{fig1_uri}" alt="整体盈亏排名图" />
  <div class="fig-cap">图 1：全部 30 个策略 3 小时实盘总净盈亏排行（左）与五大模型系列总盈亏/均盈亏对比（右）</div>
</div>

<h3>1.1 五大 AI 模型系列聚合表现</h3>
<table>
  <thead>
    <tr><th>系列排名</th><th>AI 模型系列</th><th>策略数 / 出手 / 盈利</th><th>总交易(胜/负)</th><th>整体胜率</th><th>系列总净盈亏(U)</th><th>单策略均盈亏(U)</th><th>系列最佳策略</th></tr>
  </thead>
  <tbody>{''.join(ser_rows_html)}</tbody>
</table>

<p><b>核心结论：</b>① <b>X 系列（Gemini 4 Neon）</b>以 <b>+10.1686 USDT</b> 夺得系列总冠军，5 个出手策略 <b>100% 收正</b>，综合胜率 67.6%；② <b>Z 系列（DeepSeek v4.1 Flash1017）</b>表现最为稳健，3 个策略<b>全部出手且 3/3 全盈利</b>，单策略平均净盈亏 <b>+1.3754 USDT</b> 位列全系列第一；③ <b>Y 系列（GPT-6.2 Astra）</b>虽 8/8 全部出手，但受高频短线止损拖累，仅 <code>Y8</code> 收正；④ <b>W 系列（Qwen4 Max）</b>中 <code>W1</code> 获利 +1.18U，但 <code>W2</code>/<code>W3</code> 高频反复进出（142 笔）在 200bps 费率 + 1000ms 延迟下严重失血，拖累系列垫底。</p>

<h3>1.2 全部 30 策略完整实盘排名表</h3>
<table class="compact">
  <colgroup>
    <col style="width:4.5%;" />
    <col style="width:22%;" />
    <col style="width:10.5%;" />
    <col style="width:16%;" />
    <col style="width:7.5%;" />
    <col style="width:5.5%;" />
    <col style="width:7%;" />
    <col style="width:5%;" />
    <col style="width:7%;" />
    <col style="width:5.5%;" />
    <col style="width:6%;" />
    <col style="width:9.5%;" />
  </colgroup>
  <thead>
    <tr>
      <th>排名</th><th>策略名称 / 源文件</th><th>系列·模型</th><th>策略分类(类内)</th>
      <th>成交(胜/负)</th><th>胜率</th><th>已实现</th><th>浮盈</th>
      <th>总净盈亏</th><th>回撤</th><th>均笔</th><th>事件统计</th>
    </tr>
  </thead>
  <tbody>{''.join(all_rows_html)}</tbody>
</table>

<div class="page-break"></div>
<h2>二、3 小时实盘盈亏曲线分析</h2>

<div class="fig-box">
  <img src="{fig2_uri}" alt="3小时盈亏曲线总图" />
  <div class="fig-cap">图 2：头部盈利策略与尾部亏损策略净值曲线（上）及五大 AI 系列单策略平均净值轨迹（下）</div>
</div>

<div class="fig-box">
  <img src="{fig3_uri}" alt="五大系列小倍数曲线" />
  <div class="fig-cap">图 3：按系列拆分的 30 策略净值曲线分面图（X/Y/Z/W/旧系列）与终值分布箱线图</div>
</div>

<div class="note-box">
  <b>曲线结构解读：</b>
  <ul>
    <li><b>低频稳态脉冲型（X5、Q1、Z3、Q4）</b>：绝大多数时间保持空仓观望，在关键反转或强错价局一击命中（如 <code>X5</code> 在 <code>03:25</code> 一局斩获 +5.54U），曲线呈阶梯式跃升。</li>
    <li><b>中频持续套利型（X1、Z2、X2、W1）</b>：3 小时出手 16~19 笔，依靠 64.7%~76.5% 的胜率与正向赔率预期，净值沿斜上方稳步爬坡，是实盘最具备长期可复制性的结构。</li>
    <li><b>高频摩擦失血型（W3、W2、Y4、Y5）</b>：交易 32~86 笔、部分胜率甚至高达 59%~66%，但单笔盈利被 200bps 费率 + 1000ms 延迟锁死在 +0.05~0.17U，而单笔止损高达 -0.25~-0.46U，曲线呈持续“锯齿下行”。</li>
    <li><b>旧系列趋势孤注型（合并01_趋势与突破）</b>：3 笔全负（-2.40U × 3 = -7.20U）直接击穿 <code>safety.py</code> 的单日亏损红线（7.0U），第 4 次信号被风控强行拦截（<code>blocked=1</code>）。</li>
  </ul>
</div>

<div class="page-break"></div>
<h2>三、3 小时实盘市场曲线与关键节点分析</h2>

<div class="fig-box">
  <img src="{fig4_uri}" alt="实盘市场曲线与关键节点" />
  <div class="fig-cap">图 4：Chainlink 参考价 / 币安现货价 / Target K 走势（上）、实时基差 Spot-Ref（中）、逐局涨跌 vs 30策略聚合净盈亏（下）</div>
</div>

<h3>3.1 市场运行特征与相关性发现</h3>
<ul>
  <li><b>高振幅震荡市特征明显</b>：3 小时共 37 局中涨局 18 次、跌局 19 次，BTC 在 <code>47,427 ~ 47,826 USD</code> 区间宽幅震荡（均局振幅约 153 USD），单局超过 140 USD 的急涨急跌多达 9 局，盘口平均点差稳定在 <code>0.0103</code>（99.4% 采样点差 ≤ 0.02）。</li>
  <li><b>基差领先与预言机阶梯滞后</b>：币安现货 vs Chainlink 基差绝对值中位数仅 <code>2.33 USD</code>，90 分位 <code>11.84 USD</code>，但在剧烈突破局（如 <code>04:30</code> N2 局）瞬间拉阔至 <b>101.85 USD</b>——这正是 <code>X1</code>、<code>X2</code>、<code>W1</code>、<code>Z2</code> 持续稳定获利的 Alpha 源泉。</li>
  <li><b>行情振幅与策略表现的相关性</b>：在中小幅反转或单边后稳态局（如 N1 <code>04:25</code>、<code>03:25</code>、<code>05:35</code>、<code>05:45</code>），定价与反转策略合计净赚 +1.9~+4.7U；而在 <b>V 型深反转或末段翻盘局</b>（如 N6 <code>06:00</code> 振幅 165.6$ 尾盘反拉收涨 +80.8$、以及 <code>03:15</code> 急拉），持有到期空头或逆势重仓策略集中暴亏（N6 单局 30 策略合计亏 <b>-8.011 USDT</b>）。</li>
</ul>

<h3>3.2 自动识别的 6 大关键市场节点逐一复盘</h3>
<table class="compact">
  <thead>
    <tr><th>节点</th><th>节点类型与特征</th><th>时间 / 局次</th><th>结算</th><th>涨跌($)</th><th>振幅($)</th><th>峰值基差</th><th>成交数</th><th>30策略合计</th><th>局内极值表现</th></tr>
  </thead>
  <tbody>{''.join(node_rows_html)}</tbody>
</table>

<div class="page-break"></div>
<h2>四、策略分类与类内排名</h2>

<div class="fig-box">
  <img src="{fig5_uri}" alt="策略分类与模型矩阵" />
  <div class="fig-cap">图 5：6 大量化逻辑分类聚合盈亏排名（左）与 AI 模型系列 × 策略分类热力矩阵（右）</div>
</div>

<h3>4.1 六大量化逻辑范式汇总对比</h3>
<table>
  <thead>
    <tr><th>类排名</th><th>策略分类</th><th>策略数 / 出手 / 盈利</th><th>总交易(胜/负)</th><th>类胜率</th><th>类总净盈亏(U)</th><th>单策略均盈亏(U)</th><th>类内最佳策略</th></tr>
  </thead>
  <tbody>{''.join(cat_sum_rows)}</tbody>
</table>

<p><b>范式洞察：</b><b>「现货领跑与期权定价套利」</b>一枝独秀（+8.3790U，7 策略全出手且 6/7 盈利），说明在 Predict.fun 的 200bps 费率 + 1000ms 延迟结构下，利用<b>币安现货领先 + 概率校准</b>获取正期望持有到期（或较宽利润目标）是目前唯一经过实盘验证的正期望赛道；相反，<b>「盘口微观结构与剥头皮」</b>（194 笔合计 -8.3618U）与<b>「趋势突破与体制自适应」</b>（17.6% 胜率合计 -7.2300U）在震荡市与 1 秒延迟下劣势明显。</p>

<h3>4.2 各类别内部完整排名</h3>
{''.join(cat_detail_blocks)}

<div class="page-break"></div>
<h2>五、执行诊断与明显的策略修改点</h2>

<div class="fig-box">
  <img src="{fig6_uri}" alt="执行诊断与盈亏结构拆解" />
  <div class="fig-cap">图 6：典型策略正负单盈亏拆解（左）与交易笔数 × 胜率 × 净盈亏气泡分布（右）</div>
</div>

<h3>5.1 执行与风控事件诊断</h3>
<ul>
  <li><b>冷启动与数据完整门控</b>：各策略共记录 <code>data_incomplete</code> 诊断 150 次（主要是开机前 3 分钟连续序列预热，以及 <code>01_顺势合并</code> / <code>02_反转尾盘合并</code> 需 3 个完整历史局预热，约 17 分钟后全员 30/30 就绪）。</li>
  <li><b>滑点撤单与硬风控拦截极少</b>：全场仅发生 1 次 <code>cancel</code>（<code>W2</code> 入场盘口深度/状态取消）与 1 次 <code>blocked</code>（<code>合并01_趋势与突破</code> 3 连亏 -7.20U 触发 <code>daily_loss_limit = 7.0U</code> 被平台安全熔断），证明底层 FOK 深度与流状态整体健康。</li>
  <li><b>核心病灶在“高胜率负盈亏比”与“过严死参数过滤”</b>：详见下方逐策略修改建议。</li>
</ul>

<h3>5.2 明显的策略修改点清单（可直接落地到代码与参数）</h3>

<div class="mod-card">
  <div class="mod-title">1. 高频剥头皮失血组（W3_盘口压力_毒性过滤剥头皮 [-5.52U] · Y4 [-1.59U] · Y5 [-2.07U]）</div>
  <ul>
    <li><b>实盘病灶</b>：三者共交易 <b>153 笔</b>（<code>W3</code> 86 笔 / <code>Y4</code> 35 笔 / <code>Y5</code> 32 笔），其中 <code>W3</code> 胜率 52.3%、<code>Y5</code> 胜率 59.4%，但平均止盈仅 <code>+0.05~+0.19U</code>，而止损/超时（如 <code>W3_adverse_spot_abort</code> 22 笔均亏 <code>-0.355U</code>、<code>Y5_informed_flow_abort</code> 9 笔均亏 <code>-0.463U</code>、<code>Y4_bid_retreat_abort</code> 17 笔均亏 <code>-0.129U</code>）远大于止盈。在 <code>1000ms</code> 延迟 + <code>200bps</code> 费率下，盘口瞬时挂单变化在下单到达前已被对手撤单或吃光。</li>
    <li><b>明确修改点</b>：① 关闭或收紧 <code>W3</code> 的 <code>allow_reentry</code>（设 <code>max_trades_per_round=1</code>、冷却 ≥ 60s），避免连续在同一局被逆向流反复止损；② 提高入场最小期望利润门槛（由 0.05~0.08U 提高到能覆盖 2 倍往返滑点+费率的 <code>&gt;= 0.18U</code> 或 <code>edge &gt;= 0.045</code>）；③ <code>Y4</code> 须增加“卖一耗竭持续 ≥ 2.5s 且币安现货同向脉冲 ≥ 0.8σ”过滤，剔除做市商假撤单诱多。</li>
  </ul>
</div>

<div class="mod-card">
  <div class="mod-title">2. 双引擎混跑内耗组（W2_在线专家加权_自适应集成 [-4.50U]）</div>
  <ul>
    <li><b>实盘病灶</b>：<code>W2</code> 的 Stage 1 剥头皮胜率高达 <b>68.8%</b>（33 胜 15 负），但止盈均赚 <code>+0.111U</code> vs <code>W2_scalp_fast_stop</code> 均亏 <code>-0.259U</code>（Stage 1 净亏 <code>-0.221U</code>）；更致命的是 Stage 2 持有到期 5 笔全部集中在大反转局，单笔亏损高达 <code>-2.15U</code> / <code>-2.32U</code>（Stage 2 净亏 <b>-4.275U</b>）。</li>
    <li><b>明确修改点</b>：① 在 <code>W2_在线专家加权自适应集成旗舰.py</code> 中收窄 Stage 1 止损 <code>scalp_stop_pnl</code>（由 <code>-0.18</code> 收紧或结合延时确认，同时将 <code>scalp_tp_min</code> 由 <code>0.08</code> 提至 <code>0.15</code> 改善盈亏比）；② Stage 2 的 <code>hold_min_edge</code> 由 <code>0.035</code> 提高至 <code>0.055</code>，且在剩余 &lt; 45s 出现现货反向突破时允许提前止损而非死扛至结算归零。</li>
  </ul>
</div>

<div class="mod-card">
  <div class="mod-title">3. 尾盘追线滞后组（Y7_尾盘挑战者_穿线时间差 [-2.00U]）</div>
  <ul>
    <li><b>实盘病灶</b>：7 笔交易 <b>100% 触发 <code>Y7_approach_stalled_abort</code></b>（7/7 全部被动停滞止损，总亏 <code>-1.996U</code>），证明 235~280s 尾盘买入 <code>ask ∈ [0.18, 0.42]</code> 的劣势方期望逼近穿线时，90% 以上情况速度很快衰减，盘口未给任何逃生买盘溢价。</li>
    <li><b>明确修改点</b>：缩短停滞止损判定或提高启动斜率阈值（要求现货已领先过线或距目标价 &lt; <code>0.6σ</code> 且 5s 加速放大），否则建议直接停用该追劣势方子策略。</li>
  </ul>
</div>

<div class="mod-card">
  <div class="mod-title">4. 趋势/反转旧基线爆仓风险组（合并01_趋势与突破 [-7.20U] · P3_V5_零爆仓重炮版 [-4.20U]）</div>
  <ul>
    <li><b>实盘病灶</b>：<code>合并01</code> 3 笔全输触发 <code>daily_loss_limit=7.0U</code> 熔断；<code>P3_V5</code> 采用固定美元绝对阈值 <code>|dist| ∈ [34, 75]</code>，在当前 BTC 47,600 美元、单局均值振幅 153 USD 的高波动盘面下，34~75 USD 仅仅是常态噪音而非极值衰竭（相比之下，采用无量纲波动率归一化的同源升级版 <b><code>X5_无量纲反转_P3V6精修</code> 拿下全场第 1 名 +5.5745U</b>！）。</li>
    <li><b>明确修改点</b>：淘汰 <code>P3_V5</code> 的固定美元区间，全面切换为 <code>X5</code> 的 <code>sigma_eff</code> 无量纲口径；为 <code>合并01</code> 增加 <code>X4/Z3</code> 的体制过滤（仅在方差比 <code>VR &gt; 1.15</code> 时允许趋势入场）与主动平仓退出，避免 <code>hold_to_settlement</code> 在震荡市硬扛归零。</li>
  </ul>
</div>

<div class="mod-card opt">
  <div class="mod-title">5. 零出手“过拟合死门槛”组（X4 · X6 · X7 · 合并02 · 07_v13）</div>
  <ul>
    <li><b>实盘病灶</b>：3 小时 37 局中这 5 个策略均为 <b>0 笔交易</b>。具体代码级原因：① <b><code>X4</code></b>（<code>X4_赫斯特与方差比体制自适应.py</code>）<code>trend_vr_min=1.25 / trend_er_min=0.35</code> 与 <code>mr_vr_max=0.82 / mr_er_max=0.22</code> 之间存在巨大的机制盲区（<code>0.82≤VR≤1.25</code> 全部观望）；② <b><code>X7</code></b> 要求 <code>min_z_lead=1.55</code> 同时 <code>max_entry_ask=0.86</code> 与 <code>min_edge=0.035</code>，实盘达到 1.55σ 时卖一通常已 ≥0.88 被拦截；③ <b><code>X6</code> / <code>07_v13</code></b> 入场窗仅 5~20s 且 <code>max_danger_1=3 / min_itm_ratio=0.85</code> 在 150 USD 高波动震荡市过严，且 <code>07_v13</code> 存在 <code>hold_to_settlement=True</code> 导致 <code>should_exit()</code> 永不触发的已知死代码。</li>
    <li><b>明确修改点</b>：将 <code>X4</code> 盲区收窄至 <code>VR &gt; 1.10 / VR &lt; 0.90</code>；将 <code>X7</code> 的 <code>max_entry_ask</code> 放宽至 <code>0.90</code> 或将 <code>min_z_lead</code> 调降至 <code>1.25</code>；将 <code>07_v13</code> 彻底合并升级为 <code>X6</code> 并适当放宽 <code>min_itm_ratio</code> 至 <code>0.75</code>、入场窗扩至 <code>165~205s</code>。</li>
  </ul>
</div>

</body>
</html>
"""


def main():
    summary, rounds, tape, eq, msgs = load_data()
    key_nodes = identify_key_nodes(rounds, summary)
    make_charts(summary, rounds, tape, eq, msgs, key_nodes)
    html_text = render_html(summary, rounds, tape, eq, msgs, key_nodes)
    HTML_PATH.write_text(html_text, encoding="utf-8")

    cmd = [
        str(EDGE_EXE),
        "--headless",
        "--disable-gpu",
        "--no-pdf-header-footer",
        f"--print-to-pdf={PDF_PATH}",
        HTML_PATH.resolve().as_uri(),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0 or not PDF_PATH.exists():
        raise RuntimeError(f"Edge PDF export failed (rc={res.returncode}): {res.stderr}")
    print(f"PDF generated: {PDF_PATH} ({PDF_PATH.stat().st_size} bytes), key_nodes={len(key_nodes)}")


if __name__ == "__main__":
    main()
