"""Predict.fun real-money execution panel.

Simulation and visual analysis live in ``live_simulator.py``.  This module is
deliberately limited to authenticated execution, hard risk controls, cancelling
orders and append-only audit records.  Secrets never enter those records.
"""
from __future__ import annotations

import json
import os
import queue
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from live_simulator import API_BASE, LiveFeed, PaperSession, TZ, finite, levels
from strategy_runtime import (SERIES_ORDER, SERIES_LABELS, CATEGORY_ORDER, filter_profiles,
                              parse_optional_positive_float, apply_manual_tp_sl)


API_CREDENTIAL = "BTC5M/Predict/Mainnet/APIKey"
KEY_CREDENTIAL = "BTC5M/Predict/Mainnet/WalletPrivateKey"
WEI = 10**18
DEFAULTS = {
    "max_order_usdt": 5.0,
    "max_round_usdt": 5.0,
    "daily_loss_limit": 7.0,
    "slippage_bps": 100,
    "tp_override": None,
    "stop_loss_override": None,
}


class RealAuditLog:
    """Thread-safe daily JSONL + readable log, with secret-shaped data removed."""

    SECRET_WORDS = ("api", "key", "jwt", "authorization", "signature", "private", "secret", "credential")

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()

    @classmethod
    def clean(cls, value, field=""):
        if any(word in str(field).lower() for word in cls.SECRET_WORDS):
            return "[REDACTED]"
        if isinstance(value, dict):
            return {str(k): cls.clean(v, k) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [cls.clean(v, field) for v in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)

    def write(self, category, message, level="INFO", **details):
        now = datetime.now(TZ)
        record = {
            "time": now.isoformat(), "level": str(level),
            "category": str(category), "message": str(message),
            "details": self.clean(details),
        }
        day = now.strftime("%Y-%m-%d")
        readable = "%s [%s] [%s] %s" % (now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], level, category, message)
        if details:
            readable += " | " + json.dumps(record["details"], ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            for path, line in (
                (self.folder / ("真实交易_%s.jsonl" % day), json.dumps(record, ensure_ascii=False, separators=(",", ":"))),
                (self.folder / ("真实交易_%s.log" % day), readable),
            ):
                with path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(line + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())


class CredentialStore:
    """Small wrapper around the current user's Windows Credential Manager."""

    FALLBACK_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "BTCReplay" / ".secure"

    @classmethod
    def _fallback_path(cls, target):
        import hashlib
        return cls.FALLBACK_DIR / (hashlib.sha256(target.encode("utf-8")).hexdigest() + ".dpapi")

    @classmethod
    def _write_fallback(cls, target, value):
        import win32crypt
        cls.FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
        protected = win32crypt.CryptProtectData(value.encode("utf-8"), "BTC5M real trading credential", None, None, None, 0)
        encrypted = protected[1] if isinstance(protected, tuple) else protected
        path = cls._fallback_path(target);temp = path.with_suffix(".tmp")
        temp.write_bytes(encrypted);temp.replace(path)

    @classmethod
    def _read_fallback(cls, target):
        import win32crypt
        path = cls._fallback_path(target)
        if not path.is_file():return ""
        try:return win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 0)[1].decode("utf-8")
        except Exception:return ""

    @staticmethod
    def _module():
        import win32cred
        return win32cred

    @classmethod
    def write(cls, target, value):
        value = str(value).strip()
        if not value:
            raise ValueError("凭据不能为空")
        win32cred = cls._module()
        win32cred.CredWrite({
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": target,
            "UserName": "BTC5M Real Trader",
            # pywin32's Unicode CredWrite wrapper accepts a Python string and
            # performs the UTF-16 conversion itself.
            "CredentialBlob": value,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            "Comment": "BTC5M real trader secret; never export with reports",
        }, 0)
        # PyInstaller/pywin32 combinations can occasionally fail to read a
        # generic credential even though writing succeeded.  Keep a second
        # copy protected with Windows DPAPI and bound to the same user account.
        # It is encrypted at rest and never included in reports or builds.
        cls._write_fallback(target, value)

    @classmethod
    def read(cls, target):
        # Prefer the DPAPI copy.  Microsoft Store Python and a packaged EXE can
        # see different virtualized Credential Manager values; DPAPI is tied
        # to the Windows user and has one unambiguous on-disk location for the
        # packaged application.
        fallback = cls._read_fallback(target)
        if fallback:
            return fallback
        win32cred = cls._module()
        try:
            item = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception:
            return cls._read_fallback(target)
        blob = item.get("CredentialBlob", b"")
        if isinstance(blob, str):
            return blob or cls._read_fallback(target)
        try:
            decoded = bytes(blob).decode("utf-16-le")
        except (UnicodeDecodeError, TypeError):
            decoded = bytes(blob).decode("utf-8", "ignore")
        if decoded:return decoded
        return cls._read_fallback(target)

    @classmethod
    def _credential_manager_value(cls, target):
        """Read one Windows credential without falling back or hiding errors."""
        win32cred = cls._module()
        try:
            item = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception:
            return ""
        blob = item.get("CredentialBlob", b"")
        if isinstance(blob, str):
            return blob
        try:
            return bytes(blob).decode("utf-16-le")
        except (UnicodeDecodeError, TypeError):
            return bytes(blob).decode("utf-8", "ignore")

    @classmethod
    def read_private_key(cls, target):
        """Return the first locally stored key that passes real key parsing.

        Both stores are checked independently.  This prevents an old wallet
        address or a damaged credential from masking a valid DPAPI copy.
        Import/packaging failures are reported separately from bad user data.
        """
        try:
            from eth_account import Account
        except Exception as error:
            raise RuntimeError("私钥验证组件未正确封装：%s: %s" %
                               (type(error).__name__, str(error)[:160])) from error
        candidates = (
            ("DPAPI", cls._read_fallback(target)),
            ("Windows凭据管理器", cls._credential_manager_value(target)),
        )
        seen = []
        for source, raw in candidates:
            value = "".join(str(raw or "").strip().split())
            if not value:
                continue
            seen.append("%s=%d字符" % (source, len(value)))
            try:
                Account.from_key(value)
                return value
            except (ValueError, TypeError, IndexError):
                continue
            except Exception as error:
                raise RuntimeError("私钥验证组件运行异常：%s: %s" %
                                   (type(error).__name__, str(error)[:160])) from error
        if not seen:
            raise ValueError("尚未保存Privy私钥")
        raise ValueError("本机保存的私钥均无法解析（%s）。请保存Privy导出的私钥，不要填写公开钱包地址。" %
                         "，".join(seen))

    @classmethod
    def delete(cls, target):
        win32cred = cls._module()
        try:
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception:
            pass
        try:cls._fallback_path(target).unlink(missing_ok=True)
        except OSError:pass


class PredictAPIError(RuntimeError):
    pass


class PredictRealClient:
    """Authenticated Predict account client using the official Python SDK."""

    def __init__(self, api_key, private_key, predict_account, audit=None):
        from predict_sdk import ChainId, OrderBuilder, OrderBuilderOptions
        self.api_key = api_key.strip()
        self.predict_account = predict_account.strip()
        self.jwt = ""
        self.audit = audit
        self._market_cache = {}
        self.builder = OrderBuilder.make(
            ChainId.BNB_MAINNET,
            private_key.strip(),
            OrderBuilderOptions(predict_account=self.predict_account, log_level="WARN"),
        )
        signer = getattr(self.builder, "_signer", None)
        self.signer_address = getattr(signer, "address", "")

    def request(self, method, path, body=None, auth=False, allow_not_found=False):
        started = time.monotonic()
        headers = {"x-api-key": self.api_key, "User-Agent": "BTC5MRealTrader/1.0"}
        if auth:
            if not self.jwt:
                raise PredictAPIError("尚未取得钱包JWT")
            headers["Authorization"] = "Bearer " + self.jwt
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(API_BASE + "/v1" + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                result = json.load(response)
                status = getattr(response, "status", 200)
            if self.audit:
                self.audit.write("network", "Predict API请求完成", method=method, path=path,
                                 status=status, elapsed_ms=round((time.monotonic()-started)*1000))
        except urllib.error.HTTPError as error:
            if allow_not_found and error.code == 404:
                return None
            try:
                result = json.loads(error.read().decode("utf-8", "replace"))
                message = "%s: %s" % (result.get("error", error.code), result.get("message", "请求失败"))
            except Exception:
                message = "HTTP %s" % error.code
            category = "region_or_permission" if error.code == 403 else "authentication" if error.code == 401 else "rate_limit" if error.code == 429 else "http"
            if self.audit:
                self.audit.write(category, "Predict API请求失败", level="ERROR", method=method, path=path,
                                 status=error.code, error=message, elapsed_ms=round((time.monotonic()-started)*1000))
            hint = "（可能是地区、账户或接口权限限制）" if error.code == 403 else ""
            raise PredictAPIError(message + hint) from None
        except Exception as error:
            message = "网络请求失败：%s: %s" % (type(error).__name__, str(error)[:180])
            if self.audit:
                self.audit.write("network", message, level="ERROR", method=method, path=path,
                                 elapsed_ms=round((time.monotonic()-started)*1000))
            raise PredictAPIError(message) from None
        if isinstance(result, dict) and result.get("success") is False:
            message = "%s: %s" % (result.get("error", "API错误"), result.get("message", "请求失败"))
            if self.audit:
                self.audit.write("api", "Predict API返回失败", level="ERROR", method=method, path=path, error=message)
            raise PredictAPIError(message)
        return result

    def authenticate(self):
        message = self.request("GET", "/auth/message")["data"]["message"]
        signature = self.builder.sign_predict_account_message(message)
        result = self.request("POST", "/auth", {
            "signer": self.predict_account,
            "message": message,
            "signature": signature,
        })
        self.jwt = result["data"]["token"]
        return True

    def sync_account(self):
        if not self.jwt:
            self.authenticate()
        balance = self.builder.balance_of("USDT", self.predict_account) / WEI
        open_orders = self.request("GET", "/orders?status=OPEN&first=100", auth=True).get("data", [])
        positions = self.request("GET", "/positions?isResolved=false&includeLost=false&first=100", auth=True).get("data", [])
        active_positions = []
        for position in positions:
            try:
                if int(position.get("amount", 0)) > 0:
                    active_positions.append(position)
            except (TypeError, ValueError):
                continue
        return {"balance": balance, "open_orders": open_orders, "positions": active_positions,
                "signer_address": self.signer_address, "account": self.predict_account}

    def market(self, market_id):
        key = int(market_id)
        if key not in self._market_cache:
            self._market_cache[key] = self.request("GET", "/markets/%s" % key)["data"]
            if len(self._market_cache) > 64:
                self._market_cache.pop(next(iter(self._market_cache)))
        return self._market_cache[key]

    @staticmethod
    def _side_book(raw, wants_yes, precision):
        from predict_sdk import Book
        asks = [(float(p), float(q)) for p, q in raw.get("asks", []) if float(q) > 0]
        bids = [(float(p), float(q)) for p, q in raw.get("bids", []) if float(q) > 0]
        if not wants_yes:
            factor = 10 ** int(precision)
            complement = lambda p: (factor - round(float(p) * factor)) / factor
            asks, bids = [(complement(p), q) for p, q in bids], [(complement(p), q) for p, q in asks]
        asks.sort(key=lambda item: item[0])
        bids.sort(key=lambda item: item[0], reverse=True)
        return Book(market_id=int(raw["marketId"]), update_timestamp_ms=int(raw.get("updateTimestampMs", 0)),
                    asks=asks, bids=bids)

    @staticmethod
    def _order_payload(signed, order_hash):
        return {
            "hash": order_hash,
            "salt": str(signed.salt), "maker": signed.maker, "signer": signed.signer,
            "taker": signed.taker, "tokenId": str(signed.token_id),
            "makerAmount": str(signed.maker_amount), "takerAmount": str(signed.taker_amount),
            "expiration": str(signed.expiration), "nonce": str(signed.nonce),
            "feeRateBps": str(signed.fee_rate_bps), "side": int(signed.side),
            "signatureType": int(signed.signature_type), "signature": signed.signature,
        }

    def _sellable_shares_wei(self, market_id, token_id, requested_wei):
        try:
            positions = self.request("GET", "/positions?isResolved=false&includeLost=false&first=100", auth=True).get("data", [])
        except Exception:
            return max(0, int(requested_wei * 0.995))
        tid = str(token_id)
        for pos in positions:
            try:
                p_tid = str((pos.get("outcome") or {}).get("onChainId") or pos.get("tokenId") or "")
                p_mid = (pos.get("market") or {}).get("id") or pos.get("marketId")
                if p_tid == tid or (p_mid is not None and int(p_mid) == int(market_id) and not p_tid):
                    bal = int(pos.get("amount", 0) or 0)
                    if bal > 0:
                        # Floor to 1e12 dust so rounding never exceeds wallet balance by 1 wei.
                        qty = min(int(requested_wei), bal)
                        return (qty // 10**12) * 10**12
            except (TypeError, ValueError):
                continue
        raise PredictAPIError("insufficient_shares_balance: 链上份额同步中，稍后自动重卖")

    def _prepare_market_order(self, market_id, logical_side, action, value_or_shares, slippage_bps):
        from predict_sdk import (BuildOrderInput, MarketHelperInput, MarketHelperValueInput, Side)
        market = self.market(market_id)
        raw_book = self.request("GET", "/markets/%s/orderbook" % int(market_id))["data"]
        outcomes = market.get("outcomes") or []
        yes = next((item for item in outcomes if int(item.get("indexSet", 0)) == 1), None)
        no = next((item for item in outcomes if int(item.get("indexSet", 0)) == 2), None)
        if not yes or not no or not yes.get("onChainId") or not no.get("onChainId"):
            raise PredictAPIError("市场结果代币信息不完整")
        yes_name = str(yes.get("name", "")).strip().lower()
        yes_up = yes_name in ("up", "涨", "上涨")
        wants_yes = (logical_side == "up") == yes_up
        outcome = yes if wants_yes else no
        book = self._side_book(raw_book, wants_yes, market.get("decimalPrecision", 4))
        if (action == "buy" and not book.asks) or (action == "sell" and not book.bids):
            raise PredictAPIError("真实盘口深度不足")
        sdk_side = Side.BUY if action == "buy" else Side.SELL
        if action == "buy":
            helper = MarketHelperValueInput(side=Side.BUY, value_wei=int(round(float(value_or_shares) * WEI)),
                                            slippage_bps=int(slippage_bps), is_min_amount_out=True)
        else:
            req_wei = int(round(float(value_or_shares) * WEI))
            qty_wei = self._sellable_shares_wei(market_id, outcome["onChainId"], req_wei)
            if qty_wei <= 0:
                raise PredictAPIError("insufficient_shares_balance: 可卖份额不足")
            helper = MarketHelperInput(side=Side.SELL, quantity_wei=qty_wei,
                                       slippage_bps=int(slippage_bps), is_min_amount_out=False)
        try:
            amounts = self.builder.get_market_order_amounts(helper, book)
        except Exception as exc:
            raise PredictAPIError("真实盘口深度不足：%s" % exc) from exc
        order = self.builder.build_order("MARKET", BuildOrderInput(
            side=sdk_side, token_id=outcome["onChainId"], maker_amount=amounts.maker_amount,
            taker_amount=amounts.taker_amount, fee_rate_bps=market["feeRateBps"],
        ))
        typed = self.builder.build_typed_data(order, is_neg_risk=bool(market.get("isNegRisk")),
                                              is_yield_bearing=bool(market.get("isYieldBearing")))
        signed = self.builder.sign_typed_data_order(typed)
        order_hash = self.builder.build_typed_data_hash(typed)
        data = {"order": self._order_payload(signed, order_hash),
                "pricePerShare": str(amounts.price_per_share), "strategy": "MARKET",
                "slippageBps": str(amounts.slippage_bps), "isMinAmountOut": bool(amounts.is_min_amount_out),
                "isFillOrKill": True, "selfTradePrevention": "CANCEL_TAKER"}
        return data, amounts, market

    @staticmethod
    def speed_bump_ms(market):
        speed = market.get("speedBump") or {}
        delay = speed.get("delayMs") or 0
        live_from = speed.get("liveFrom")
        if live_from and speed.get("liveDelayMs") is not None:
            try:
                if time.time() >= datetime.fromisoformat(str(live_from).replace("Z", "+00:00")).timestamp():
                    delay = speed.get("liveDelayMs") or 0
            except (TypeError, ValueError):
                pass
        return max(0, int(delay))

    def place_market_order(self, market_id, logical_side, action, value_or_shares, slippage_bps, round_end=None):
        if not self.jwt:
            self.authenticate()
        data, amounts, market = self._prepare_market_order(market_id, logical_side, action, value_or_shares, slippage_bps)
        if self.audit:
            self.audit.write("order", "准备提交真实市价单", market_id=int(market_id), side=logical_side,
                             action=action, requested=float(value_or_shares), slippage_bps=int(slippage_bps))
        delay_ms = self.speed_bump_ms(market)
        if action == "buy" and round_end is not None and time.time() + delay_ms / 1000 + 10 >= float(round_end):
            raise PredictAPIError("距离关盘不足以覆盖%d秒真实撮合延迟" % round(delay_ms / 1000))
        created = self.request("POST", "/orders", {"data": data}, auth=True)["data"]
        order_hash = created["orderHash"]
        final = None
        # BTC up/down markets can impose a long taker speed bump.  A fixed
        # 10-second poll would incorrectly cancel perfectly healthy orders.
        wait_seconds = min(90, max(15, delay_ms / 1000 + 20))
        for _ in range(int(wait_seconds * 2)):
            time.sleep(0.5)
            result = self.request("GET", "/orders/%s" % urllib.parse.quote(order_hash, safe=""), auth=True, allow_not_found=True)
            if result is None:
                continue
            final = result.get("data", result)
            if str(final.get("status", "")).upper() in ("FILLED", "CANCELLED", "EXPIRED", "INVALIDATED"):
                break
        if final is None or str(final.get("status", "")).upper() not in ("FILLED", "CANCELLED", "EXPIRED", "INVALIDATED"):
            self.request("POST", "/orders/remove-by-hash", {"data": {"hashes": [order_hash]}}, auth=True)
            raise PredictAPIError("订单状态超时，已请求撤单；必须重新核对账户")
        status = str(final.get("status", "")).upper()
        filled = int(final.get("amountFilled", 0) or 0) / WEI
        if status != "FILLED" or filled <= 0:
            if self.audit:
                self.audit.write("liquidity", "真实订单未成交", level="WARNING", market_id=int(market_id),
                                 side=logical_side, action=action, status=status, filled=filled, order_hash=order_hash)
            raise PredictAPIError("真实订单未成交：%s" % status)
        return {
            "order_id": created.get("orderId"), "order_hash": order_hash, "status": status,
            "filled_shares": filled, "market_id": int(market_id), "logical_side": logical_side,
            "action": action, "maker_amount": int(amounts.maker_amount) / WEI,
            "taker_amount": int(amounts.taker_amount) / WEI,
        }

    def approval_status(self, market):
        from predict_sdk import ApprovalScope, Side
        steps = []
        for side in (Side.BUY, Side.SELL):
            steps.extend(self.builder.get_approval_steps(ApprovalScope(
                operation="TRADE", is_neg_risk=bool(market.get("isNegRisk")),
                is_yield_bearing=bool(market.get("isYieldBearing")), side=side)))
        unique = {step.id: step for step in steps}
        checks = self.builder.check_approvals(list(unique.values()))
        return checks

    def run_approvals(self, market, progress=None):
        checks = self.approval_status(market)
        missing = [check.step for check in checks if not check.satisfied]
        if not missing:
            return True, []
        report = self.builder.run_approvals(missing, on_progress=progress)
        # predict-sdk 0.0.22 returns ApprovalRunReport(success, steps), while
        # older result types exposed a top-level transactions list.  Keep only
        # non-sensitive status/hash details and support both SDK shapes.
        details = []
        for item in getattr(report, "steps", []) or []:
            tx = getattr(item, "transaction", None)
            details.append({
                "step": getattr(getattr(item, "step", None), "label", "approval"),
                "status": str(getattr(item, "status", "unknown")),
                "transaction_hash": str(getattr(tx, "transaction_hash", "") or getattr(tx, "hash", "")),
            })
        if not details:
            details = list(getattr(report, "transactions", []) or [])
        return bool(report.success), details

    def remove_open_orders(self):
        orders = self.request("GET", "/orders?status=OPEN&first=100", auth=True).get("data", [])
        ids = [str(item["id"]) for item in orders if item.get("id")]
        if not ids:
            return {"removed": [], "noop": [], "rejected": []}
        return self.request("POST", "/orders/remove", {"data": {"ids": ids}}, auth=True)

    def remove_open_orders_until_clear(self, timeout=75):
        deadline = time.time() + timeout
        last = {"removed": [], "noop": [], "rejected": []}
        while time.time() < deadline:
            orders = self.request("GET", "/orders?status=OPEN&first=100", auth=True).get("data", [])
            ids = [str(item["id"]) for item in orders if item.get("id")]
            if not ids:
                return last
            last = self.request("POST", "/orders/remove", {"data": {"ids": ids}}, auth=True)
            if not last.get("rejected"):
                return last
            time.sleep(2)
        return last


class RealLedger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = self.connect()
        try:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS real_orders(
              id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, round_id TEXT, market_id INTEGER,
              logical_side TEXT, action TEXT, requested REAL, order_id TEXT, order_hash TEXT,
              status TEXT NOT NULL, filled_shares REAL, maker_amount REAL, taker_amount REAL, error TEXT
            );
            CREATE TABLE IF NOT EXISTS daily_risk(day TEXT PRIMARY KEY, realized_pnl REAL NOT NULL DEFAULT 0);
            """)
            db.commit()
        finally:
            db.close()

    def connect(self):
        return sqlite3.connect(str(self.path), timeout=10)

    def add(self, round_id, market_id, side, action, requested, result=None, error=None):
        result = result or {}
        db = self.connect()
        try:
            db.execute("""INSERT INTO real_orders(created_at,round_id,market_id,logical_side,action,requested,
              order_id,order_hash,status,filled_shares,maker_amount,taker_amount,error)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                datetime.now(TZ).isoformat(), str(round_id), int(market_id), side, action, float(requested),
                result.get("order_id"), result.get("order_hash"), result.get("status", "ERROR" if error else "UNKNOWN"),
                result.get("filled_shares"), result.get("maker_amount"), result.get("taker_amount"), str(error or "")[:500]))
            db.commit()
        finally:
            db.close()

    def daily_pnl(self):
        day = datetime.now(TZ).strftime("%Y-%m-%d")
        db = self.connect()
        try:
            row = db.execute("SELECT realized_pnl FROM daily_risk WHERE day=?", (day,)).fetchone()
        finally:
            db.close()
        return float(row[0]) if row else 0.0

    def add_pnl(self, pnl):
        day = datetime.now(TZ).strftime("%Y-%m-%d")
        db = self.connect()
        try:
            db.execute("""INSERT INTO daily_risk(day,realized_pnl) VALUES(?,?)
              ON CONFLICT(day) DO UPDATE SET realized_pnl=realized_pnl+excluded.realized_pnl""", (day, float(pnl)))
            db.commit()
        finally:
            db.close()
        return self.daily_pnl()


class RealTradingPanel:
    BG, CARD, BORDER, TEXT, MUTED = "#0b1220", "#111c2d", "#1e293b", "#f1f5f9", "#94a3b8"
    GREEN, RED, ACCENT = "#10b981", "#f43f5e", "#38bdf8"

    def __init__(self, parent, tk, ttk, callbacks):
        self.parent, self.tk, self.ttk, self.cb = parent, tk, ttk, callbacks
        self.feed = self.session = self.client = None
        self.running = False
        self.connected = False
        self.approvals_ready = False
        self.execution_busy = False
        self.last_snapshot = None
        self.last_market_state = None
        self._market_issue_since = None
        self._market_issue_reported = None
        self._market_ever_ok = False
        self.actual_positions = {}
        self.pending_retry_sell = None
        self.round_spend = {}
        self.remote_balance = 0.0
        self.messages = queue.Queue()
        self.config = self.load_config()
        default_log_dir = Path(self.cb["ledger_path"]()).parent / "logs"
        self.audit = RealAuditLog(self.cb.get("log_dir", lambda: default_log_dir)())
        self.ledger = RealLedger(self.cb["ledger_path"]())
        self.build()
        self.audit.write("lifecycle", "真实交易模块已打开", log_folder=str(self.audit.folder))
        self.refresh_profiles()
        self.refresh_credential_state()
        parent.after(250, self.tick)

    def load_config(self):
        try:
            data = json.loads(Path(self.cb["config_path"]()).read_text(encoding="utf-8"))
        except Exception:
            data = {}
        out = dict(DEFAULTS)
        out.update({key: data[key] for key in DEFAULTS if key in data})
        out["predict_account"] = str(data.get("predict_account", ""))
        return out

    def save_config(self):
        path = Path(self.cb["config_path"]());path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)

    def label(self, parent, text="", variable=None, size=11, color=None, bold=False, **pack):
        widget = self.tk.Label(parent, text=text, textvariable=variable, bg=parent.cget("bg"), fg=color or self.TEXT,
                               font=("Microsoft YaHei", size, "bold" if bold else "normal"), anchor=pack.pop("anchor", "w"))
        widget.pack(**pack);return widget

    def build(self):
        tk, ttk = self.tk, self.ttk
        self.parent.configure(bg=self.BG)
        header = tk.Frame(self.parent, bg=self.BG, padx=22, pady=14);header.pack(fill="x")
        self.label(header, "真实交易盘", size=23, bold=True, side="left")
        self.status = tk.StringVar(value="锁定 · 尚未验证账户")
        self.label(header, variable=self.status, size=11, color=self.RED, side="right")

        control = tk.Frame(self.parent, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=16, pady=11);control.pack(fill="x", padx=22, pady=(0, 10))
        left_pick = tk.Frame(control, bg=self.CARD);left_pick.pack(side="left")
        filter_row = tk.Frame(left_pick, bg=self.CARD);filter_row.pack(fill="x", pady=(0, 4))
        self.label(filter_row, "按系列", size=9, color=self.MUTED, side="left")
        self.filter_series_var = tk.StringVar(value="全部系列")
        self.filter_series_box = ttk.Combobox(filter_row, textvariable=self.filter_series_var,
                                              values=["全部系列"] + [SERIES_LABELS[c] for c in SERIES_ORDER],
                                              state="readonly", width=18)
        self.filter_series_box.pack(side="left", padx=(4, 8))
        self.filter_series_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh_profiles())
        self.label(filter_row, "按类型", size=9, color=self.MUTED, side="left")
        self.filter_category_var = tk.StringVar(value="全部类型")
        self.filter_category_box = ttk.Combobox(filter_row, textvariable=self.filter_category_var,
                                                values=["全部类型"] + list(CATEGORY_ORDER),
                                                state="readonly", width=18)
        self.filter_category_box.pack(side="left", padx=(4, 0))
        self.filter_category_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh_profiles())
        self.strategy_var = tk.StringVar()
        self.strategy_box = ttk.Combobox(left_pick, textvariable=self.strategy_var, state="readonly", width=34, height=10)
        self.strategy_box.pack(side="left", padx=(0, 8))
        tpsl_row = tk.Frame(left_pick, bg=self.CARD);tpsl_row.pack(fill="x", pady=(5, 0))
        self.label(tpsl_row, "自定义止盈(U)", size=9, color=self.MUTED, side="left")
        _tp0 = self.config.get("tp_override")
        _sl0 = self.config.get("stop_loss_override")
        self.tp_override_var = tk.StringVar(value="" if _tp0 is None else ("%g" % float(_tp0)))
        self.tp_override_entry = tk.Entry(tpsl_row, textvariable=self.tp_override_var, width=7, bg="#0b1322", fg=self.TEXT,
                                          insertbackground=self.TEXT, relief="flat", highlightthickness=1, highlightbackground=self.BORDER,
                                          font=("Microsoft YaHei UI", 9))
        self.tp_override_entry.pack(side="left", padx=(4, 8))
        self.label(tpsl_row, "自定义止损(U)", size=9, color=self.MUTED, side="left")
        self.sl_override_var = tk.StringVar(value="" if _sl0 is None else ("%g" % float(_sl0)))
        self.sl_override_entry = tk.Entry(tpsl_row, textvariable=self.sl_override_var, width=7, bg="#0b1322", fg=self.TEXT,
                                          insertbackground=self.TEXT, relief="flat", highlightthickness=1, highlightbackground=self.BORDER,
                                          font=("Microsoft YaHei UI", 9))
        self.sl_override_entry.pack(side="left", padx=(4, 6))
        self.clear_tpsl_btn = tk.Button(tpsl_row, text="清空", command=lambda: (self.tp_override_var.set(""), self.sl_override_var.set("")),
                                        bg="#1e293b", fg=self.MUTED, font=("Microsoft YaHei UI", 8), relief="flat", cursor="hand2", padx=7, pady=2)
        self.clear_tpsl_btn.pack(side="left")
        self.label(tpsl_row, "留空=策略默认", size=8, color=self.MUTED, side="left", padx=(6, 0))
        for text, command in (("凭据设置", self.credentials_dialog), ("验证账户", self.test_connection),
                              ("检查授权", self.check_approvals), ("执行授权", self.execute_approvals)):
            ttk.Button(control, text=text, command=command).pack(side="left", padx=3)
        self.start_btn = tk.Button(control, text="▶ 开始真实交易", command=self.start, bg=self.GREEN, fg="#04140f", relief="flat", cursor="hand2",
                                   font=("Microsoft YaHei UI", 10, "bold"), padx=14, pady=7);self.start_btn.pack(side="right", padx=4)
        self.stop_btn = tk.Button(control, text="安全停止", command=self.stop, state="disabled", bg="#f59e0b", fg="#1a1104",
                                  relief="flat", cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=7);self.stop_btn.pack(side="right", padx=4)
        self.kill_btn = tk.Button(control, text="紧急撤单", command=self.emergency_stop, bg=self.RED, fg="white", relief="flat", cursor="hand2",
                                  font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=7);self.kill_btn.pack(side="right", padx=4)

        warmup_card = tk.Frame(self.parent, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=16, pady=9);warmup_card.pack(fill="x", padx=22, pady=(0, 10))
        self.warmup_announced = False
        self.warmup_var = tk.StringVar(value="等待开始 · 启动后自动预热 180 秒（3分钟）")
        self.warmup_label = self.label(warmup_card, variable=self.warmup_var, size=10, color=self.MUTED, bold=True, side="left")
        self.warmup_pct = tk.StringVar(value="0%")
        self.label(warmup_card, variable=self.warmup_pct, size=10, color=self.MUTED, side="right", padx=(8, 0))
        self.warmup_bar = ttk.Progressbar(warmup_card, style="Real.Horizontal.TProgressbar", orient="horizontal", length=280, mode="determinate", maximum=100)
        self.warmup_bar.pack(side="right", padx=(12, 0))

        body = tk.Frame(self.parent, bg=self.BG);body.pack(fill="both", expand=True, padx=22, pady=(0, 16))
        body.columnconfigure(0, weight=1);body.columnconfigure(1, weight=2);body.rowconfigure(0, weight=1)
        info = tk.Frame(body, bg=self.CARD, highlightthickness=1, highlightbackground="#3b1d2a", padx=18, pady=15);info.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        self.label(info, "账户与硬风控", size=13, bold=True, fill="x")
        self.account_text = tk.StringVar(value="尚未验证")
        self.label(info, variable=self.account_text, size=11, fill="x", pady=(10, 8))
        self.risk_text = tk.StringVar()
        self.label(info, variable=self.risk_text, size=11, color=self.MUTED, fill="x")
        self.credential_text = tk.StringVar()
        self.label(info, variable=self.credential_text, size=10, color=self.MUTED, fill="x", pady=(12, 0))
        self.label(info, text="完整日志：%s" % self.audit.folder, size=9, color=self.MUTED, fill="x", pady=(8, 0))

        logs = tk.Frame(body, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER, padx=16, pady=13);logs.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        self.label(logs, "真实盘事件记录", size=13, bold=True, fill="x")
        self.log = tk.Listbox(logs, bg="#08101c", fg=self.TEXT, selectbackground="#1e3a5f", borderwidth=0,
                              highlightthickness=1, highlightbackground="#172538", font=("Microsoft YaHei UI", 10));self.log.pack(fill="both", expand=True, pady=(8, 0))
        self.update_risk_text()

    def update_risk_text(self):
        tp_s = "默认" if self.config.get("tp_override") is None else ("%gU" % float(self.config["tp_override"]))
        sl_s = "默认" if self.config.get("stop_loss_override") is None else ("%gU" % float(self.config["stop_loss_override"]))
        self.risk_text.set("单笔 ≤ %.2f U\n单局累计 ≤ %.2f U\n单日亏损停盘 %.2f U\n最大滑点 %.2f%%\n止盈/止损：止盈 %s｜止损 %s\n今日真实已实现 %+.4f U" %
            (self.config["max_order_usdt"], self.config["max_round_usdt"], self.config["daily_loss_limit"],
             self.config["slippage_bps"] / 100, tp_s, sl_s, self.ledger.daily_pnl()))

    def refresh_profiles(self):
        profiles = self.cb["profiles"]()
        s_val = self.filter_series_var.get() if hasattr(self, "filter_series_var") else "全部系列"
        c_val = self.filter_category_var.get() if hasattr(self, "filter_category_var") else "全部类型"
        names = [p["name"] for p in filter_profiles(profiles, s_val, c_val)]
        self.strategy_box["values"] = names
        if names and self.strategy_var.get() not in names:
            self.strategy_var.set(names[0])
        elif not names:
            self.strategy_var.set("")

    def refresh_credential_state(self):
        has_api = bool(CredentialStore.read(API_CREDENTIAL))
        try:
            CredentialStore.read_private_key(KEY_CREDENTIAL);key_state = "已验证保存"
        except ValueError:
            key_state = "未设置或无效"
        except RuntimeError:
            key_state = "验证组件异常"
        account = self.config.get("predict_account", "")
        self.credential_text.set("Predict账户：%s\nAPI Key：%s｜Privy私钥：%s" %
            ((account[:8] + "…" + account[-6:]) if len(account) > 18 else "未设置", "已安全保存" if has_api else "未设置",
             key_state))

    def credentials_dialog(self):
        from tkinter import messagebox
        self.refresh_credential_state()
        win = self.tk.Toplevel(self.parent);win.title("真实盘凭据设置");win.resizable(False, False);win.transient(self.parent.winfo_toplevel());win.grab_set()
        frame = self.ttk.Frame(win, padding=16);frame.pack(fill="both", expand=True)
        self.ttk.Label(frame, text="Predict Account公开地址").grid(row=0, column=0, sticky="w", pady=5)
        account = self.tk.StringVar(value=self.config.get("predict_account", ""));self.ttk.Entry(frame, textvariable=account, width=58).grid(row=0, column=1, pady=5)
        self.ttk.Label(frame, text="真实交易API Key").grid(row=1, column=0, sticky="w", pady=5)
        api = self.tk.StringVar();self.ttk.Entry(frame, textvariable=api, show="●", width=58).grid(row=1, column=1, pady=5)
        self.ttk.Label(frame, text="Privy钱包私钥").grid(row=2, column=0, sticky="w", pady=5)
        key = self.tk.StringVar();self.ttk.Entry(frame, textvariable=key, show="●", width=58).grid(row=2, column=1, pady=5)
        self.ttk.Label(frame, text="留空表示保留已有秘密；秘密进入Windows凭据管理器，不写配置文件。",
                       foreground="#555").grid(row=3, column=0, columnspan=2, sticky="w", pady=(5, 12))
        def save():
            value = account.get().strip()
            if not (value.startswith("0x") and len(value) == 42):
                messagebox.showerror("地址无效", "请输入Portfolio页面复制的完整Predict Account地址", parent=win);return
            try:
                candidate="".join(key.get().strip().split())
                # Validate every field before writing any of them, so a typo in
                # one secret cannot partially replace an otherwise good pair.
                if key.get().strip():
                    try:
                        from eth_account import Account
                        Account.from_key(candidate)
                    except Exception:
                        messagebox.showerror("私钥无效", "这里需要Privy私钥，不是钱包地址、助记词或API Key。\n有效私钥通常是64个十六进制字符，带0x时共66字符。\n本次检测到%d字符。"%len(candidate), parent=win);return
                if api.get().strip():CredentialStore.write(API_CREDENTIAL, api.get())
                if candidate:CredentialStore.write(KEY_CREDENTIAL, candidate)
                missing=[]
                if not CredentialStore.read(API_CREDENTIAL):missing.append("真实交易API Key")
                try:CredentialStore.read_private_key(KEY_CREDENTIAL)
                except Exception as error:
                    messagebox.showerror("私钥保存校验失败", str(error), parent=win);return
                if missing:
                    messagebox.showerror("凭据未填完整", "本次还缺少："+"、".join(missing)+"。\n请从你自己的密码管理器粘贴，内容不会写入配置文件。", parent=win);return
                self.config["predict_account"] = value;self.save_config();self.connected=False;self.approvals_ready=False
                try:win.clipboard_clear()
                except Exception:pass
            except Exception as error:
                messagebox.showerror("保存失败", str(error), parent=win);return
            api.set("");key.set("");self.refresh_credential_state();win.destroy();self.add_log("凭据已保存；请点击验证账户")
        self.ttk.Button(frame, text="保存", command=save).grid(row=4, column=1, sticky="e")
        self.ttk.Button(frame, text="删除全部凭据", command=lambda:self.delete_credentials(win)).grid(row=4, column=0, sticky="w")

    def delete_credentials(self, win=None):
        from tkinter import messagebox
        if not messagebox.askyesno("删除凭据", "删除本机保存的真实交易API Key和Privy私钥？", parent=win or self.parent):return
        CredentialStore.delete(API_CREDENTIAL);CredentialStore.delete(KEY_CREDENTIAL)
        self.client=None;self.connected=False;self.approvals_ready=False;self.refresh_credential_state();self.status.set("锁定 · 凭据已删除")

    def make_client(self):
        api = CredentialStore.read(API_CREDENTIAL)
        account = self.config.get("predict_account", "")
        missing=[]
        if not account:missing.append("Predict Account公开地址")
        if not api:missing.append("真实交易API Key")
        if missing:raise ValueError("缺少"+"、".join(missing))
        key = CredentialStore.read_private_key(KEY_CREDENTIAL)
        return PredictRealClient(api, key, account, audit=self.audit)

    def worker(self, name, func):
        def run():
            try:self.messages.put((name, True, func()))
            except Exception as error:self.messages.put((name, False, "%s：%s" % (type(error).__name__, str(error)[:300])))
        threading.Thread(target=run, daemon=True).start()

    def test_connection(self):
        if self.running:return
        self.status.set("正在验证账户…");self.add_log("开始只读验证：地址、签名、JWT、余额、挂单和持仓")
        def task():
            client=self.make_client();client.authenticate();state=client.sync_account();return client,state
        self.worker("connection", task)

    def current_market(self):
        if self.last_snapshot and self.last_snapshot.get("round"):
            return self.client.market(self.last_snapshot["round"]["market_id"])
        rounds = self.client.request("GET", "/series/btc-updown-5m/rounds?status=ACTIVE&first=20")["data"]
        now=time.time()
        for category in rounds:
            start=datetime.fromisoformat(str(category["startsAt"]).replace("Z", "+00:00")).timestamp()
            end=datetime.fromisoformat(str(category["endsAt"]).replace("Z", "+00:00")).timestamp()
            if start <= now < end:
                markets=category.get("markets") or []
                if markets:return self.client.market(markets[0]["id"])
        raise PredictAPIError("当前五分钟市场尚未发现")

    def check_approvals(self):
        if not self.connected or not self.client:self.add_log("请先验证账户");return
        self.status.set("正在检查授权…")
        self.worker("approval_check", lambda:(self.current_market(), self.client.approval_status(self.current_market())))

    def execute_approvals(self):
        from tkinter import messagebox
        if not self.connected or not self.client:self.add_log("请先验证账户");return
        if not messagebox.askyesno("执行链上授权", "将只补齐当前市场交易所缺失的授权。此操作可能消耗Privy签名钱包中的BNB。确认继续？"):return
        self.status.set("正在执行授权…")
        self.worker("approval_run", lambda:self.client.run_approvals(self.current_market()))

    def preload(self, seconds):
        path=self.cb["history_db"]()
        if not path or not str(path).lower().endswith((".sqlite", ".sqlite3", ".db")):return []
        try:
            db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=3);cutoff=time.time()-seconds
            rows=db.execute("SELECT COALESCE(reference_event_ms,sample_ms,ts*1000),reference_price FROM samples WHERE ts>=? AND reference_price IS NOT NULL ORDER BY ts",(cutoff,)).fetchall();db.close()
            return [(int(stamp),float(price)) for stamp,price in rows]
        except Exception:return []

    def start(self):
        from tkinter import messagebox, simpledialog
        if self.running:return
        if not self.connected or not self.client:
            messagebox.showinfo("账户未验证", "请先完成凭据设置并点击“验证账户”。");return
        try:
            tp_ov = parse_optional_positive_float(self.tp_override_var.get() if hasattr(self, "tp_override_var") else "", "自定义止盈")
            sl_ov = parse_optional_positive_float(self.sl_override_var.get() if hasattr(self, "sl_override_var") else "", "自定义止损")
        except ValueError as error:
            messagebox.showerror("止盈止损无效", str(error));return
        self.config["tp_override"] = tp_ov
        self.config["stop_loss_override"] = sl_ov
        self.save_config()
        self.update_risk_text()
        self.refresh_profiles();name=self.strategy_var.get()
        if not name:return
        if not self.approvals_ready:
            messagebox.showinfo("授权未确认", "请先点击“检查授权”，确认当前市场全部授权已完成。") ;return
        state=self.client.sync_account();self.remote_balance=float(state["balance"])
        if state["open_orders"] or state["positions"]:
            messagebox.showerror("账户不是空仓", "检测到真实挂单或未结算持仓。为防止重复交易，当前版本拒绝启动，请先在Predict网页处理。") ;return
        tpsl_note = ""
        if tp_ov is not None or sl_ov is not None:
            tpsl_note = "\n自定义覆盖：止盈 %s｜止损 %s" % ("策略默认" if tp_ov is None else f"{tp_ov:g}U", "策略默认" if sl_ov is None else f"{sl_ov:g}U")
        phrase=simpledialog.askstring("确认真实下单", "本次将使用真实资金。%s\n请输入：真实下单" % tpsl_note, show="●")
        if phrase!="真实下单":return
        runtime=self.cb["runtime"](name)
        runtime["profile"] = apply_manual_tp_sl(runtime["profile"], tp_ov, sl_ov)
        runtime["settings"]["tp_override"] = tp_ov
        runtime["settings"]["stop_loss_override"] = sl_ov
        # Keep strategy sizing and the paper state used for signal generation
        # bounded by the verified real balance rather than the simulator's
        # default 100 USDT account.
        runtime["settings"]["initial_cash"] = max(0.0, self.remote_balance)
        runtime["settings"]["latency_ms"] = 0
        lookback=max(runtime["profile"]["trend_lookback"],runtime["profile"]["lookback"],runtime["profile"].get("stability_lookback_seconds",0))+15
        self.session=PaperSession(runtime,self.preload(lookback),self.ledger.daily_pnl(),datetime.now(TZ).strftime("%Y-%m-%d"))
        self.session.history_db_path = self.cb["history_db"]()
        api=CredentialStore.read(API_CREDENTIAL);self.feed=LiveFeed(api,self.feed_emit);self.feed.start()
        self.running=True;self.actual_positions.clear();self.round_spend.clear();self.last_market_state=None;self._market_issue_since=None;self._market_issue_reported=None;self._market_ever_ok=False
        self.strategy_box.configure(state="disabled")
        self.filter_series_box.configure(state="disabled");self.filter_category_box.configure(state="disabled")
        if hasattr(self, "tp_override_entry"):
            self.tp_override_entry.configure(state="disabled")
            self.sl_override_entry.configure(state="disabled")
            self.clear_tpsl_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled");self.stop_btn.configure(state="normal")
        self.status.set("真实小额运行中 · "+name)
        self.add_log("开始真实小额交易：%s" % name, category="lifecycle", strategy=name)
        if tp_ov is not None or sl_ov is not None:
            self.add_log("真实盘自定义止盈/止损：止盈 %s｜止损 %s" % ("策略默认" if tp_ov is None else f"{tp_ov:g}U", "策略默认" if sl_ov is None else f"{sl_ov:g}U"), category="lifecycle")

    def feed_emit(self, kind, text):
        self.messages.put(("feed", kind not in ("fatal", "warning"), (kind, text)))

    def stop(self):
        if not self.running:return
        self.running=False
        self.pending_retry_sell=None
        if self.feed:
            feed=self.feed;self.feed=None;threading.Thread(target=feed.stop,daemon=True).start()
        self.strategy_box.configure(state="readonly")
        self.filter_series_box.configure(state="readonly");self.filter_category_box.configure(state="readonly")
        if hasattr(self, "tp_override_entry"):
            self.tp_override_entry.configure(state="normal")
            self.sl_override_entry.configure(state="normal")
            self.clear_tpsl_btn.configure(state="normal")
        self.start_btn.configure(state="normal");self.stop_btn.configure(state="disabled")
        self.warmup_announced = False
        if hasattr(self, "warmup_bar"):
            self.warmup_bar["value"] = 0;self.warmup_pct.set("0%")
            self.warmup_var.set("已停止 · 再次启动将重新预热 180 秒（3分钟）");self.warmup_label.configure(fg=self.MUTED)
        self.status.set("已停止 · 再次启动前会重新核对账户")
        self.add_log("安全停止：已停止生成新信号；真实挂单需以账户核对结果为准")
        if self.connected and self.client:
            self.add_log("正在核对并撤销尚未成交的真实订单…")
            self.worker("stop_remove", self.client.remove_open_orders_until_clear)

    def emergency_stop(self):
        from tkinter import messagebox
        self.stop()
        if not self.connected or not self.client:
            messagebox.showinfo("已停止", "策略已停止；账户未连接，无法请求撤单。请同时检查Predict网页。") ;return
        if not messagebox.askyesno("紧急撤单", "立即请求撤销账户全部真实挂单？现有持仓不会自动卖出。") :return
        self.worker("emergency", self.client.remove_open_orders_until_clear)

    def actual_risk_refusal(self, event, round_info):
        amount=float(event.get("amount",0) or 0);rid=str(round_info["id"])
        if amount<=0 or amount>float(self.config["max_order_usdt"])+1e-9:return "超过单笔%.2fU硬上限"%self.config["max_order_usdt"]
        if amount>self.remote_balance+1e-9:return "真实账户可用余额不足"
        if self.round_spend.get(rid,0)+amount>float(self.config["max_round_usdt"])+1e-9:return "超过单局%.2fU硬上限"%self.config["max_round_usdt"]
        if self.ledger.daily_pnl()<=-float(self.config["daily_loss_limit"]):return "达到单日亏损%.2fU停盘线"%self.config["daily_loss_limit"]
        if not self.last_snapshot or not self.last_snapshot.get("connected") or not self.last_snapshot.get("book") or not self.last_snapshot.get("reference"):return "行情或盘口不完整"
        return None

    def execute_real_event(self, event, round_info):
        action=event.get("kind") or event.get("event");rid=str(round_info["id"]);mid=int(round_info["market_id"]);slip=int(self.config["slippage_bps"])
        try:
            if action=="buy":
                refusal=self.actual_risk_refusal(event,round_info)
                if refusal:raise PredictAPIError(refusal)
                side=event["side"];amount=float(event["amount"])
                result=self.client.place_market_order(mid,side,"buy",amount,slip,round_info["end"])
                self.ledger.add(rid,mid,side,"buy",amount,result=result)
                return {"kind":"buy","side":side,"cost":result["maker_amount"],"shares":result["filled_shares"],"round_id":rid,"end":round_info.get("end"),"target":round_info.get("target"),"result":result}
            if action=="sell":
                side=event["side"];position=self.actual_positions.get(side)
                if not position:raise PredictAPIError("没有可卖出的真实%s仓"%("涨" if side=="up" else "跌"))
                result=self.client.place_market_order(mid,side,"sell",position["shares"],slip,round_info["end"])
                self.ledger.add(rid,mid,side,"sell",position["shares"],result=result)
                proceeds=result["taker_amount"];pnl=proceeds-position["cost"]
                return {"kind":"sell","side":side,"proceeds":proceeds,"pnl":pnl,"result":result}
            if action=="flip":
                new_side,old_side=event["new_side"],event["old_side"];amount=float(event["amount"])
                refusal=self.actual_risk_refusal({"amount":amount},round_info)
                if refusal:raise PredictAPIError(refusal)
                old=self.actual_positions.get(old_side)
                if not old:raise PredictAPIError("换边时没有原真实仓位")
                bought=self.client.place_market_order(mid,new_side,"buy",amount,slip,round_info["end"]);self.ledger.add(rid,mid,new_side,"flip_buy",amount,result=bought)
                sold=self.client.place_market_order(mid,old_side,"sell",old["shares"],slip,round_info["end"]);self.ledger.add(rid,mid,old_side,"flip_sell",old["shares"],result=sold)
                return {"kind":"flip","old_side":old_side,"new_side":new_side,"cost":bought["maker_amount"],"shares":bought["filled_shares"],
                        "round_id":rid,"end":round_info.get("end"),"target":round_info.get("target"),
                        "pnl":sold["taker_amount"]-old["cost"],"buy":bought,"sell":sold}
            raise PredictAPIError("不支持的真实执行事件")
        except Exception as error:
            self.ledger.add(rid,mid,event.get("side",event.get("new_side","")),action,event.get("amount",0),error=error)
            msg = str(error)
            soft_keys = ("真实盘口深度不足", "真实订单未成交", "距离关盘不足以覆盖", "行情或盘口不完整", "超过单局", "超过单笔", "没有可卖出的真实", "FOK", "CANCELLED", "EXPIRED", "INVALIDATED", "insufficient liquidity", "no liquidity", "not filled", "orderbook", "insufficient_shares_balance", "insufficient shares", "token balance")
            if action in ("buy", "sell") and any(k.lower() in msg.lower() for k in soft_keys):
                return {"kind": "skipped", "action": action, "side": event.get("side"), "round_id": rid, "market_id": mid, "end": round_info.get("end"), "reason": msg}
            raise

    def dispatch_real_event(self,event,round_info):
        action=event.get("kind") or event.get("event")
        self.execution_busy=True;self.add_log("提交真实%s指令…"%action, category="order_signal",
                                              event=action, round_id=round_info.get("id"), market_id=round_info.get("market_id"),
                                              side=event.get("side", event.get("new_side")), amount=event.get("amount"))
        self.worker("execution",lambda:self.execute_real_event(event,round_info))

    def apply_execution_result(self,result):
        kind=result["kind"]
        if kind=="buy":
            self.actual_positions[result["side"]]={"shares":result["shares"],"cost":result["cost"],"round_id":result.get("round_id"),"end":result.get("end"),"target":result.get("target")}
            self.remote_balance=max(0.0,self.remote_balance-result["cost"])
            self.round_spend[result["round_id"]]=self.round_spend.get(result["round_id"],0)+result["cost"]
            self.add_log("真实买入成交：%s %.4f份，成本%.4fU"%("涨" if result["side"]=="up" else "跌",result["shares"],result["cost"]))
        elif kind=="sell":
            self.actual_positions.pop(result["side"],None);self.pending_retry_sell=None;daily=self.ledger.add_pnl(result["pnl"])
            self.remote_balance+=result["proceeds"]
            self.add_log("真实卖出成交：回收%.4fU，净盈亏%+.4fU，今日%+.4fU"%(result["proceeds"],result["pnl"],daily))
        elif kind=="skipped":
            act = result.get("action")
            if act == "buy" and self.session and not self.actual_positions:
                self.session.position = None; self.session.pending = None
                self.add_log("跳过本次真实买入（继续运行）：%s" % result.get("reason", ""), level="WARNING", category="execution")
            elif act == "sell":
                side = result.get("side")
                if side and side in self.actual_positions:
                    self.pending_retry_sell = {"side": side, "round_id": result.get("round_id"), "market_id": result.get("market_id"), "end": result.get("end"), "next_try_ms": int(time.time() * 1000) + 1500}
                    self.add_log("卖出暂未成交（1.5秒后自动重试，不锁停）：%s" % result.get("reason", ""), level="WARNING", category="execution")
                else:
                    self.add_log("跳过本次真实卖出（无持仓，继续运行）：%s" % result.get("reason", ""), level="WARNING", category="execution")
        elif kind=="flip":
            self.actual_positions.pop(result["old_side"],None);self.actual_positions[result["new_side"]]={"shares":result["shares"],"cost":result["cost"],"round_id":result.get("round_id"),"end":result.get("end"),"target":result.get("target")}
            self.remote_balance=max(0.0,self.remote_balance-result["cost"]+result["sell"]["taker_amount"])
            daily=self.ledger.add_pnl(result["pnl"]);self.add_log("真实换边完成：旧仓盈亏%+.4fU，今日%+.4fU"%(result["pnl"],daily))
        self.update_risk_text()

    def add_log(self,text, level="INFO", category="ui", **details):
        self.audit.write(category, str(text), level=level, **details)
        self.log.insert("end",datetime.now(TZ).strftime("%H:%M:%S  ")+str(text));
        if self.log.size()>200:self.log.delete(0)
        self.log.yview_moveto(1)

    def handle_message(self,name,ok,payload):
        from tkinter import messagebox
        if name=="feed":
            kind,text=payload
            self.add_log(text, level="ERROR" if kind=="fatal" else "WARNING" if kind=="warning" else "INFO",
                         category="market_feed", feed_kind=kind)
            return
        if name=="connection":
            if ok:
                self.client,state=payload;self.connected=True;self.approvals_ready=False
                self.remote_balance=float(state["balance"])
                self.status.set("账户已验证 · 等待授权检查")
                self.account_text.set("余额 %.4f U\nPredict账户 %s…%s\nPrivy签名钱包 %s…%s\n真实挂单 %d｜未结算持仓 %d" %
                    (state["balance"],state["account"][:8],state["account"][-6:],state["signer_address"][:8],state["signer_address"][-6:],len(state["open_orders"]),len(state["positions"])))
                self.add_log("只读验证成功：余额%.4fU，挂单%d，持仓%d"%(state["balance"],len(state["open_orders"]),len(state["positions"])))
            else:self.connected=False;self.client=None;self.status.set("锁定 · 验证失败");self.add_log(payload, level="ERROR", category="account_verification")
        elif name=="approval_check":
            if ok:
                _,checks=payload;missing=[check.step.label for check in checks if not check.satisfied];self.approvals_ready=not missing
                self.status.set("授权已完成" if not missing else "授权不完整 · 禁止真实下单")
                self.add_log("授权检查："+("全部完成" if not missing else "缺少 "+"、".join(missing)))
            else:self.approvals_ready=False;self.add_log(payload, level="ERROR", category="approval")
        elif name=="approval_run":
            self.approvals_ready=bool(ok and payload[0]);self.add_log("授权执行完成" if self.approvals_ready else "授权执行失败："+str(payload));self.status.set("授权已完成" if self.approvals_ready else "授权失败")
        elif name=="execution":
            self.execution_busy=False
            if ok:self.apply_execution_result(payload)
            else:
                self.add_log("真实执行失败，已锁停："+str(payload), level="ERROR", category="execution");self.stop();self.status.set("锁停 · 必须核对Predict网页")
                messagebox.showerror("真实执行失败", str(payload)+"\n\n程序已停止产生新信号。请核对Predict网页的挂单、持仓和余额。")
        elif name=="emergency":
            self.add_log("紧急撤单结果："+str(payload));messagebox.showinfo("撤单请求完成", str(payload))
        elif name=="stop_remove":
            self.add_log("安全停止撤单结果："+str(payload))

    def tick(self):
        try:
            while True:self.handle_message(*self.messages.get_nowait())
        except queue.Empty:pass
        if self.running and self.feed and self.session:
            snapshot=self.feed.snapshot(self.session.settings.get("signal_max_age_seconds",2));self.last_snapshot=snapshot
            self.audit_market_state(snapshot)
            # Always keep reference & spot series fed even while an order is in flight,
            # otherwise a >8s order confirmation creates an artificial gap and resets warmup.
            if snapshot.get("reference"):
                ev_ms = snapshot["reference"]["event_ms"]
                if self.session.live_start_ms is None and ev_ms is not None:
                    self.session.live_start_ms = int(ev_ms)
                self.session.add_reference(ev_ms, snapshot["reference"]["price"])
            if snapshot.get("spot") and snapshot["spot"].get("price") is not None:
                s_ms = snapshot["spot"].get("event_ms") or snapshot["spot"].get("recv_ms") or snapshot["now_ms"]
                self.session.add_spot(s_ms, snapshot["spot"]["price"])
            if not self.execution_busy:
                if self.pending_retry_sell:
                    rs = self.pending_retry_sell
                    if rs["side"] not in self.actual_positions or (rs.get("end") and snapshot["now_ms"] / 1000.0 >= float(rs["end"]) - 2.0):
                        self.pending_retry_sell = None
                    elif snapshot["now_ms"] >= rs["next_try_ms"]:
                        self.pending_retry_sell = None
                        self.dispatch_real_event({"kind": "sell", "side": rs["side"]}, {"id": rs["round_id"], "market_id": rs["market_id"], "end": rs["end"]})
                        self.parent.after(250, self.tick); return
                events=self.session.update(snapshot)
                for event in events:
                    event_kind=event.get("kind") or event.get("event")
                    event_details={key:value for key,value in event.items() if key not in ("text","time","kind")}
                    self.add_log("信号："+event["text"], category="strategy", event_kind=event_kind, event_data=event_details)
                    if event_kind=="buy" and self.actual_positions:
                        self.add_log("存在未平真实持仓，暂跳过新买入", level="WARNING", category="execution")
                        if self.session: self.session.position=None; self.session.pending=None
                        continue
                    if event_kind in ("buy","sell","flip"):
                        self.dispatch_real_event(event,snapshot["round"]);break
                    if event_kind=="settlement" and self.actual_positions:
                        self.settle_expired_real_positions(snapshot, settlement_event=event)
            self.settle_expired_real_positions(snapshot)
            round_info=snapshot.get("round");ref=snapshot.get("reference")
            rstart = round_info.get("start") if round_info else None
            cont, req_s, c_r, r_r, ready, stitched = self.session.warmup_status(snapshot["now_ms"], rstart)
            p_sec = min(1.0, cont / req_s) if req_s > 0 else 1.0
            p_rnd = min(1.0, c_r / r_r) if r_r > 0 else 1.0
            pct = min(100.0, min(p_sec, p_rnd) * 100.0)
            self.warmup_bar["value"] = pct; self.warmup_pct.set("%.0f%%" % pct)
            if ready:
                tag = "历史库已无缝对接" if stitched else "已满足策略所需窗口"
                self.warmup_var.set("✓ 数据已完整对接（%s）· 真实策略正式运行中（已连续 %d 秒）" % (tag, int(cont)))
                self.warmup_label.configure(fg=self.GREEN)
                if not self.warmup_announced:
                    self.warmup_announced = True
                    self.status.set("运行中 · 数据已完整对接")
                    self.add_log("✓ %s，数据已完整对接，真实交易策略正式开始运行！" % tag, category="market_state")
            else:
                import math as _m
                rem_s = max(0, int(_m.ceil(req_s - cont)))
                if r_r > 0 and c_r < r_r:
                    self.warmup_var.set("数据预热中：已连续 %d/%d 秒｜完整局 %d/%d（等待历史库重合对接…）" % (int(cont), int(req_s), c_r, r_r))
                else:
                    self.warmup_var.set("数据预热中：已连续 %d / %d 秒（还需约 %d 秒｜同步检测历史库重合…）" % (int(cont), int(req_s), rem_s))
                self.warmup_label.configure(fg="#fbbf24")
                if self.warmup_announced:
                    self.warmup_announced = False
                    self.status.set("重新预热中…")
            if round_info:
                remain=max(0,round_info["end"]-snapshot["now_ms"]/1000)
                self.account_text.set((self.account_text.get().split("\n当前局",1)[0])+"\n当前局 %02d:%02d｜参考 %s｜真实仓位 %d"%
                    (remain//60,remain%60,"—" if not ref else "%.2f"%ref["price"],len(self.actual_positions)))
        self.parent.after(250,self.tick)

    def settle_expired_real_positions(self, snapshot, settlement_event=None):
        if not self.actual_positions:
            return
        now_s = snapshot["now_ms"] / 1000.0
        for side in list(self.actual_positions.keys()):
            pos = self.actual_positions.get(side)
            if not pos:
                continue
            end_s = pos.get("end")
            expired = (settlement_event is not None) or (end_s is not None and now_s >= float(end_s) + 2.0)
            if not expired:
                continue
            shares = float(pos.get("shares") or 0.0)
            cost = float(pos.get("cost") or 0.0)
            proceeds = None
            if settlement_event is not None and settlement_event.get("pnl") is not None:
                ev_pnl = float(settlement_event.get("pnl") or 0.0)
                proceeds = shares if ev_pnl > 0 else 0.0
            elif end_s is not None and pos.get("target") is not None and self.session:
                final = self.session.ref_at(int(float(end_s) * 1000), max_age_ms=15000)
                if final is not None:
                    tgt = float(pos["target"])
                    if final == tgt:
                        proceeds = shares * 0.5
                    else:
                        winner = "up" if final > tgt else "down"
                        proceeds = shares if side == winner else 0.0
            if proceeds is None:
                if end_s is not None and now_s < float(end_s) + 12.0 and settlement_event is None:
                    continue
                proceeds = 0.0
            pnl = proceeds - cost
            self.actual_positions.pop(side, None)
            if self.pending_retry_sell and self.pending_retry_sell.get("side") == side:
                self.pending_retry_sell = None
            daily = self.ledger.add_pnl(pnl)
            self.remote_balance += proceeds
            self.update_risk_text()
            self.add_log("真实仓位到期自动结算（继续运行）：%s，回收%.4fU，净盈亏%+.4fU，今日%+.4fU" %
                         ("涨" if side == "up" else "跌", proceeds, pnl, daily), category="execution")

    def audit_market_state(self, snapshot):
        round_info = snapshot.get("round")
        rid = str((round_info or {}).get("id", ""))
        connected = bool(snapshot.get("connected"))
        has_book = bool(snapshot.get("book"))
        has_ref = bool(snapshot.get("reference"))
        tradable = bool(snapshot.get("tradable", True))
        mstatus = str(snapshot.get("market_status", ""))
        details = dict(round_id=rid, connected=connected, has_book=has_book, has_reference=has_ref,
                       tradable=tradable, trading_status=mstatus)
        if not rid:
            issue = ("no_round", "WARNING", "market_state", "尚未发现当前五分钟市场")
        elif not connected:
            issue = ("disconnected", "ERROR", "network", "Predict实时连接中断")
        elif not has_book or not has_ref:
            issue = ("missing_data", "WARNING", "market_data", "市场数据持续缺失：盘口或参考价超过8秒未更新")
        elif not tradable:
            issue = ("not_tradable", "WARNING", "market_restriction", "当前市场不可交易")
        else:
            issue = None

        if issue is None:
            self._market_issue_since = None
            if not self._market_ever_ok or self._market_issue_reported is not None:
                self._market_ever_ok = True
                self._market_issue_reported = None
                self.add_log("当前市场数据与交易状态正常", category="market_state", **details)
            return

        now_m = time.monotonic()
        if self._market_issue_since is None:
            self._market_issue_since = now_m
            return
        # Suppress transient <8s round-switch / orderbook-lull blips; only report real outages.
        if now_m - self._market_issue_since < 8.0:
            return
        code, level, category, text = issue
        if self._market_issue_reported != code:
            self._market_issue_reported = code
            self.add_log(text, level=level, category=category, **details)

    def close(self):
        was_real=self.running
        self.stop()
        if was_real and self.client:
            try:self.client.remove_open_orders_until_clear(timeout=15)
            except Exception:pass
        self.audit.write("lifecycle", "真实交易模块已关闭", was_running=was_real)
        self.client=None


def selftest():
    """Offline safety checks; never reads production credentials."""
    assert PredictRealClient._side_book({"marketId":1,"updateTimestampMs":1,"asks":[[0.6,2]],"bids":[[0.4,3]]},False,2).asks[0][0]==0.6
    assert DEFAULTS["max_order_usdt"] <= DEFAULTS["max_round_usdt"] < DEFAULTS["daily_loss_limit"]
    return True

