# -*- coding: utf-8 -*-
"""F1.2_八模型融合亚欧抗毒版
基于 F1.1_尾盘八模型融合动态版（_ml_20261214）的实盘护栏增强版：
1. 仅跑北京时间 08:00-21:00 亚欧盘，屏蔽美盘逆转噪音；
2. 剔除 0.48 以下冷门陷阱与 0.78 以上高价低赔率区，锁定 [0.48, 0.78]；
3. 叠加短长波比 <= 2.0 防插针与 3 秒现货防逆向选择，并将仓位从 1-5U 压缩到 1.0-2.0U 适配小资金。
"""
import math
from hashlib import sha256
from pathlib import Path

_dir = Path(__file__).resolve().parent / "_ml_20261214"
_runtime = _dir / "runtime.py"
_src = _runtime.read_bytes()
if sha256(_src).hexdigest() != "872d81e8d8275c9eccf167b6f8af3410ed72ef42859de7d4ee48764da899a8f9":
    raise ValueError("F 系列动态版推理代码校验失败")
_env = {"__name__": "_ml_dynamic_20261214", "__file__": str(_runtime)}
exec(compile(_src, str(_runtime), "exec"), _env)

ENABLED = True
STRATEGY, _base_decide, should_exit = _env["setup"](
    _dir,
    "F1.1",
    [
        "988af8f015536f2159228921416ef6e4e83cb25689da748f535a6afdeaa24078",
        "479a8782658cb9b8fa9b2a287bd64d1d155d8ced46a923362df6fcb145a60214",
        "dad2911c0033062085f23053b3c476ce454783bc2898edc2f86c82c1fd676783",
    ],
)
STRATEGY["name"] = "F1.2_八模型融合亚欧抗毒版"
STRATEGY["version"] = "1.2"
STRATEGY["min_entry_ask"] = 0.48
STRATEGY["max_entry_ask"] = 0.78
STRATEGY["min_stake"] = 1.0
STRATEGY["max_stake"] = 2.0
STRATEGY["depth_multiplier"] = 1.2
STRATEGY["validation_status"] = "亚欧盘+热门区+防逆向小资金改版"
STRATEGY["engine_revision"] = "F1.2/AE-Guard"


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _bjt_hour(context):
    st = (context.get("round") or {}).get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else None


def _vol_ratio(pv, short_w=15, long_w=180):
    if pv is None:
        return None
    if hasattr(pv, "volatility_ratio"):
        return pv.volatility_ratio(short_window=short_w, long_window=long_w, short_min_samples=5, long_min_samples=20)
    rs = pv.realized_volatility(window_seconds=short_w, min_samples=5)
    rl = pv.realized_volatility(window_seconds=long_w, min_samples=20)
    return (float(rs) / float(rl)) if _finite(rs) and _finite(rl) and rl > 0 else None


def decide(context):
    hour = _bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None
    el = context.get("elapsed")
    if not _finite(el) or int(el) not in (180, 195, 210, 225, 240, 255):
        return None
    if not any(0.48 <= float(context.get(k + "_ask") or 0.0) <= 0.78 for k in ("up", "down")):
        return None
    vr = _vol_ratio(context.get("price"), 15, 180)
    if _finite(vr) and float(vr) > 2.0:
        return None

    plan = _base_decide(context)
    if not plan:
        return None

    side = plan["side"]
    direction = 1.0 if side == "up" else -1.0
    ask = context.get(side + "_ask")
    depth = context.get(side + "_ask_size")
    if not _finite(ask) or not 0.48 <= float(ask) <= 0.78 or not _finite(depth):
        return None

    sp = context.get("spot")
    if sp is not None and sp.has_continuous(10):
        chg3 = sp.change(3)
        if _finite(chg3) and float(chg3) * direction < 0.0:
            return None

    raw_amt = float(plan.get("amount", 1.0))
    scaled = min(2.0, max(1.0, raw_amt))
    acct = context.get("account") or {}
    limits = [scaled, 2.0]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - 0.5))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < 1.0 or float(depth) * float(ask) < 1.2 * amount:
        return None

    plan["amount"] = amount
    plan["reason"] = f"F1.2_ae_ask={float(ask):.2f}"
    return plan
