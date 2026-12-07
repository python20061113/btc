# -*- coding: utf-8 -*-
"""程序内置的通用资金、风险与模拟设置。
本文件与两个主程序一起打包，不属于用户选择的交易策略文件夹。
None表示关闭该限制；不会默认添加固定金额止损。
"""
SETTINGS = {
    "initial_cash": 100.0,               # 每个策略独立的初始资金，USDT
    "latency_ms": 1000,                  # 已按真实盘实测（orderbook + POST /orders）校准为 1000ms
    "signal_max_age_seconds": 2,         # 信号最多使用多旧的采样
    "fee_bps_override": None,            # None=使用记录费率；200=200bps，非固定本金2%
}

LIMITS = {
    "max_order_usdt": 5.0,               # 单次买入绝不超过5 USDT
    "max_round_gross_usdt": 10.0,        # 允许原仓最多5 + 一次换边最多5；仍禁止无限加仓
    "max_round_loss_usdt": None,         # 整仓即时净亏损达到此值，要求平仓
    "max_daily_loss_usdt": 7.0,          # 北京时间单日净亏损达到7 USDT(约人民币50元)即当日爆仓
    "max_total_loss_usdt": None,         # 不按整个回测累计亏损限制，只看每天
    "allow_flip": True,                  # 已开启：允许策略执行一次换边买入
    "allow_reentry": True,               # 安全总开关：是否允许策略单局平仓后再次进场（仍受单局/单日硬上限约束）
}

def check_order(context):
    """允许买入返回None；拒绝返回原因。context不含未来数据。"""
    amount = context["amount"]
    if amount > context["available_cash"] + 1e-9:
        return "insufficient_cash"
    cap = LIMITS["max_order_usdt"]
    if cap is not None and amount > cap:
        return "max_order_usdt"
    cap = LIMITS["max_round_gross_usdt"]
    if cap is not None and context["round_gross_spent"] + amount > cap:
        return "max_round_gross_usdt"
    if context["action"] == "flip_buy" and not LIMITS["allow_flip"]:
        return "flip_disabled"
    cap = LIMITS["max_daily_loss_usdt"]
    if cap is not None and context["daily_realized_pnl"] <= -cap + 1e-9:
        return "daily_loss_limit"
    cap = LIMITS["max_total_loss_usdt"]
    # Do not reserve a hypothetical full loss before entry. Once realized loss
    # or capital isolated by an unresolved position reaches the line, the
    # account is already liquidated and all later orders are rejected.
    if cap is not None and (context["total_realized_pnl"] <= -cap + 1e-9 or context["available_cash"] <= SETTINGS["initial_cash"] - cap + 1e-9):
        return "total_loss_limit"
    return None


def force_exit(context):
    """返回退出原因或None；只提出平仓要求，不假设缺失盘口能够成交。"""
    cap = LIMITS["max_round_loss_usdt"]
    if cap is not None and context["net_profit"] <= -cap:
        return "safety_round_loss"
    return None
