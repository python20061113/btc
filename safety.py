# -*- coding: utf-8 -*-
"""统一安全规则文件：公共工具、模拟盘规则、真实盘规则分区负责。
规则集中管理，账户余额和盈亏账本仍独立。内置规则修改后须重新打包重启。
"""
import math

# 一、模拟盘（历史回放和实时模拟）
PAPER_SETTINGS = {
    "initial_cash": 100.0, "latency_ms": 1000,
    "signal_max_age_seconds": 2, "fee_bps_override": None,
    "slippage_bps": 200,
}
PAPER_LIMITS = {
    "max_order_usdt": 5.0, "max_round_gross_usdt": 5.0,
    "max_round_loss_usdt": None, "max_daily_loss_usdt": 5.0,
    "max_total_loss_usdt": None, "allow_flip": True, "allow_reentry": True,
}

# 二、真实盘（保留现用账户的单笔5、单局5、日亏损停盘5 USDT）
REAL_LIMITS = {
    "max_order_usdt": 5.0, "max_round_gross_usdt": 5.0,
    "max_round_loss_usdt": None, "max_daily_loss_usdt": 5.0,
    "max_total_loss_usdt": None, "allow_flip": True, "allow_reentry": True,
}
REAL_EXECUTION = {"slippage_bps": 200}

def entry_budget_status(profile, account):
    """Explain the strategy's admission budget before decide() can return None."""
    cash = max(0.0, float(account.get('available_cash') or 0.0))
    cap = account.get('max_order_usdt')
    usable = min(cash, float(cap)) if _finite(cap) else cash
    strategy_cap = profile.get('max_stake')
    if _finite(strategy_cap):usable = min(usable, strategy_cap)
    remaining = account.get('daily_remaining_risk')
    buffer = max(0.0, float(profile.get('daily_safety_buffer', 0.0)))
    if _finite(remaining):usable = min(usable, max(0.0, remaining-buffer))
    minimum = max(0.0, float(profile.get('min_stake', 0.0)))
    blocked = usable <= 1e-9 or usable+1e-9 < minimum
    reason = 'daily_budget' if blocked and _finite(remaining) and remaining-buffer <= usable+1e-9 else 'cash_budget' if blocked else ''
    text = '额度不足：可投入 %.4fU，最低 %.4fU' % (usable, minimum) if blocked else '可投入 %.4fU' % usable
    if _finite(remaining):text += '｜日剩余额度 %.4fU，安全余量 %.4fU' % (remaining, buffer)
    return dict(blocked=blocked, reason=reason, available=usable, minimum=minimum,
                daily_remaining=remaining, buffer=buffer, text=text)

# 原模拟引擎接口的兼容别名，只指向模拟盘规则。
SETTINGS = PAPER_SETTINGS
LIMITS = PAPER_LIMITS

# 三、公共工具（不保存任何账户状态）
def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def _check(context, limits, initial_cash=None):
    amount, cash = context.get("amount"), context.get("available_cash")
    spent, daily = context.get("round_gross_spent"), context.get("daily_realized_pnl")
    total = context.get("total_realized_pnl")
    if not all(_finite(v) for v in (amount, cash, spent, daily, total)) or amount <= 0:
        return "invalid_risk_state"
    if amount > cash + 1e-9:
        return "insufficient_cash"
    cap = limits["max_order_usdt"]
    if cap is not None and amount > cap + 1e-9:
        return "max_order_usdt"
    cap = limits["max_round_gross_usdt"]
    if cap is not None and spent + amount > cap + 1e-9:
        return "max_round_gross_usdt"
    if context.get("action") == "flip_buy" and not limits["allow_flip"]:
        return "flip_disabled"
    cap = limits["max_daily_loss_usdt"]
    if cap is not None and daily <= -cap + 1e-9:
        return "daily_loss_limit"
    cap = limits["max_total_loss_usdt"]
    if cap is not None and (total <= -cap + 1e-9 or
            (_finite(initial_cash) and cash <= initial_cash-cap+1e-9)):
        return "total_loss_limit"
    return None

def _exit(context, limits):
    cap, pnl = limits["max_round_loss_usdt"], context.get("net_profit")
    if cap is not None and _finite(pnl) and pnl <= -cap:
        return "safety_round_loss"
    return None

# 四、模拟盘入口
def check_order(context):
    return _check(context, PAPER_LIMITS, PAPER_SETTINGS["initial_cash"])

def force_exit(context):
    return _exit(context, PAPER_LIMITS)

# 五、真实盘入口
def real_execution_defaults():
    return {"max_order_usdt": REAL_LIMITS["max_order_usdt"],
            "max_round_usdt": REAL_LIMITS["max_round_gross_usdt"],
            "daily_loss_limit": REAL_LIMITS["max_daily_loss_usdt"],
            "slippage_bps": REAL_EXECUTION["slippage_bps"]}

def market_order_metadata_allows(market):
    from execution_model import market_status_allows_trading
    return (market_status_allows_trading(market.get('status'))
            and market_status_allows_trading(market.get('tradingStatus')))

def check_real_order(context):
    reason = _check(context, REAL_LIMITS)
    if reason:
        return reason
    return None if context.get("market_ready", False) else "market_data_unavailable"

def real_refusal_message(reason):
    messages = {
        "invalid_risk_state": "真实风控数据无效，拒绝买入",
        "insufficient_cash": "真实账户可用余额不足",
        "max_order_usdt": f"超过单笔{REAL_LIMITS['max_order_usdt']}U硬上限",
        "max_round_gross_usdt": f"超过单局{REAL_LIMITS['max_round_gross_usdt']}U硬上限",
        "daily_loss_limit": f"达到单日亏损{REAL_LIMITS['max_daily_loss_usdt']}U停盘线",
        "total_loss_limit": "达到真实账户累计亏损停盘线",
        "flip_disabled": "真实盘未开启换边",
        "market_data_unavailable": "行情或盘口不完整",
    }
    return messages.get(reason, reason)

class RealSignalSafety:
    """供共用信号引擎使用；真实风控始终读取真实账户和账本。"""
    LIMITS = REAL_LIMITS

    def __init__(self, account_provider):
        self.account_provider = account_provider

    def check_order(self, context):
        actual = dict(self.account_provider())
        actual.update(amount=context.get("amount"), action=context.get("action", "entry_buy"))
        return check_real_order(actual)

    def force_exit(self, context):
        return _exit(context, REAL_LIMITS)


class LivePaperSafety:
    """Live estimates use real order/round/daily caps, with their own account."""
    LIMITS = REAL_LIMITS

    def check_order(self, context):
        return _check(context, REAL_LIMITS)

    def force_exit(self, context):
        return _exit(context, REAL_LIMITS)
