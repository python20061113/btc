"""Predict.fun real-money execution panel.

Simulation and visual analysis live in ``live_simulator.py``.  This module is
deliberately limited to authenticated execution, hard risk controls, cancelling
orders and append-only audit records.  Secrets never enter those records.
"""
from __future__ import annotations

import json
import copy
import requests
import re
import uuid
from execution_accounting import actual_match_totals
from execution_model import resolved_payout_factors
import safety as central_safety
import os
import queue
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from realtime_core import SharedFeed, record_real_latency, AccountExecutionLease
from datetime import datetime
from pathlib import Path

from live_simulator import API_BASE, PaperSession, TZ, finite, levels


API_CREDENTIAL = "BTC5M/Predict/Mainnet/APIKey"
KEY_CREDENTIAL = "BTC5M/Predict/Mainnet/WalletPrivateKey"
WEI = 10**18
DEFAULTS = central_safety.real_execution_defaults()


class RealAuditLog:
    """Thread-safe daily JSONL + readable log, with secret-shaped data removed."""

    SECRET_WORDS = ("api", "key", "jwt", "authorization", "signature", "private", "secret", "credential")

    def __init__(self, folder):
        self.folder = Path(folder)
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            fallback = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local" / "share"))) / "BTCReplay" / "data" / "真实交易日志"
            fallback.mkdir(parents=True, exist_ok=True)
            self.folder = fallback
        self.lock = threading.RLock()
        self._secret_values = ()

    def register_secrets(self, *values):
        with self.lock:
            self._secret_values = tuple(set(self._secret_values).union(str(v) for v in values if v and len(str(v)) >= 8))

    def clean(self, value, field=""):
        if any(word in str(field).lower() for word in self.SECRET_WORDS):
            return "[REDACTED]"
        if isinstance(value, dict):
            return {str(k): self.clean(v, k) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.clean(v, field) for v in value]
        if isinstance(value, str):
            for secret in self._secret_values:value=value.replace(secret, '[REDACTED]')
            value=re.sub(r'(?i)Bearer\s+[^\s,;"<>]+', 'Bearer [REDACTED]', value)
            return value[:4000]
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return str(value)

    def write(self, category, message, level="INFO", **details):
        now = datetime.now(TZ)
        record = {
            "time": now.isoformat(), "level": str(level),
            "category": str(category), "message": self.clean(str(message)),
            "details": self.clean(details),
        }
        day = now.strftime("%Y-%m-%d")
        readable = "%s [%s] [%s] %s" % (now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], level, category, record["message"])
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
                    # Observation logs must not add two forced disk flushes
                    # before every decision/submission. Receipts/errors stay durable.
                    if category not in ('decision_timing','network','strategy','order_signal','order') or level in ('WARNING','ERROR','CRITICAL'):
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
    def __init__(self, message, *, http_status=None, api_error=None, safe_to_skip=False):
        super().__init__(message)
        self.http_status=http_status
        self.api_error=api_error
        self.safe_to_skip=bool(safe_to_skip)


class PredictRealClient:
    """Authenticated Predict account client using the official Python SDK."""

    def __init__(self, api_key, private_key, predict_account, audit=None):
        from predict_sdk import ChainId, OrderBuilder, OrderBuilderOptions
        self.api_key = api_key.strip()
        self.predict_account = predict_account.strip()
        self.jwt = ""
        self.audit = audit
        if audit:audit.register_secrets(api_key.strip(), private_key.strip())
        self._market_cache = {}
        self.builder = OrderBuilder.make(
            ChainId.BNB_MAINNET,
            private_key.strip(),
            OrderBuilderOptions(predict_account=self.predict_account, log_level="WARN"),
        )
        signer = getattr(self.builder, "_signer", None)
        self.signer_address = getattr(signer, "address", "")

        self._http_local=threading.local()
        self._metadata_cache={}
        self.market_source=None
        self.market_restriction=None
        self.execution_allowed=None
        self._diagnostic_gate=threading.Lock()

    def request(self, method, path, body=None, auth=False, allow_not_found=False):
        started=time.monotonic()
        headers={'x-api-key':self.api_key,'User-Agent':'BTC5MRealTrader/1.0'}
        if auth:
            if not self.jwt:raise PredictAPIError('尚未取得钱包JWT')
            headers['Authorization']='Bearer '+self.jwt
        session=getattr(self._http_local,'session',None)
        if session is None:
            session=requests.Session()
            # Preserve environment proxies, reuse TLS connections per worker,
            # and never automatically retry an order POST.
            session.trust_env=True
            self._http_local.session=session
        try:
            response=session.request(method,API_BASE+'/v1'+path,json=body,headers=headers,timeout=(4,12))
            if allow_not_found and response.status_code==404:
                if self.audit:self.audit.write('network','订单状态暂未可见',method=method,path=path,status=404,attempt_id=getattr(self._http_local,'attempt_id',None))
                return None
            try:result=response.json()
            except ValueError:
                if self.audit:self.audit.write('network_error','Predict返回非JSON',level='ERROR',method=method,path=path,status=response.status_code,attempt_id=getattr(self._http_local,'attempt_id',None))
                raise PredictAPIError('Predict API返回非JSON，HTTP %s'%response.status_code)
            if self.audit:self.audit.write('network','Predict API请求完成',method=method,path=path,status=response.status_code,elapsed_ms=round((time.monotonic()-started)*1000),attempt_id=getattr(self._http_local,'attempt_id',None))
            if not response.ok or not result.get('success',False):
                if self.audit:self.audit.write('network_error','Predict拒绝请求',level='ERROR',method=method,path=path,status=response.status_code,attempt_id=getattr(self._http_local,'attempt_id',None),server=self.server_summary(result))
                raise PredictAPIError('%s: %s'%(result.get('error',response.status_code),str(result.get('message',''))[:250]),http_status=response.status_code,api_error=result.get('error'))
            return result
        except requests.RequestException as error:
            if self.audit:self.audit.write('network','Predict请求异常',level='ERROR',method=method,path=path,error_type=type(error).__name__,elapsed_ms=round((time.monotonic()-started)*1000),attempt_id=getattr(self._http_local,'attempt_id',None))
            raise PredictAPIError('Predict网络请求失败：'+type(error).__name__) from error

    def authenticate(self):
        message = self.request("GET", "/auth/message")["data"]["message"]
        signature = self.builder.sign_predict_account_message(message)
        result = self.request("POST", "/auth", {
            "signer": self.predict_account,
            "message": message,
            "signature": signature,
        })
        self.jwt = result["data"]["token"]
        if self.audit:self.audit.register_secrets(self.jwt)
        return True

    @staticmethod
    def server_summary(value, depth=0):
        # Never persist signed orders, headers or arbitrary response bodies.
        allowed={'success','status','code','error','message','reason','cancelReason','cancellationReason',
                 'failureReason','rejectionReason','errorCode','errorMessage','type','detail','description','cancellationReasonCode','trace','timestamp',
                 'orderHash','orderId','amountFilled','createdAt','updatedAt','cancelledAt','executedAt'}
        if depth>4:return '[TRUNCATED]'
        if isinstance(value,dict):
            return {str(k):PredictRealClient.server_summary(v,depth+1) for k,v in value.items()
                    if k in allowed or k in ('data','errors','details') and isinstance(v,(dict,list))}
        if isinstance(value,list):return [PredictRealClient.server_summary(v,depth+1) for v in value[:20]]
        return value[:2000] if isinstance(value,str) else value if isinstance(value,(int,float,bool,type(None))) else str(value)[:200]

    def diagnose_rejected_order(self, order_hash, market_id, logical_side, action, attempt_id):
        # Read-only follow-up runs off the real order queue, never delays submission.
        if not self.audit:return
        if not self._diagnostic_gate.acquire(blocking=False):
            self.audit.write('order_diagnostic','撤单补查未启动：已有补查进行中',order_hash=order_hash,attempt_id=attempt_id)
            return
        def run():
            self._http_local.attempt_id=attempt_id
            def capture(stage, operation):
                started=time.monotonic()
                try:
                    value=operation()
                    self.audit.write('order_diagnostic','撤单后只读核对',order_hash=order_hash,attempt_id=attempt_id,stage=stage,
                                     observed_ms=int(time.time()*1000),elapsed_ms=round((time.monotonic()-started)*1000),result=value,
                                     note='事后观测，不能倒推下单时的余额、授权或盘口')
                    return value
                except Exception as error:
                    self.audit.write('order_diagnostic','撤单补查失败',level='WARNING',order_hash=order_hash,attempt_id=attempt_id,stage=stage,error_type=type(error).__name__,error=str(error))
            try:
                if order_hash:capture('order_detail',lambda:self.server_summary(self.request('GET','/orders/'+urllib.parse.quote(order_hash,safe=''),auth=True)))
                capture('wallet_balance',lambda:{'available_usdt':self.builder.balance_of('USDT',self.predict_account)/WEI})
                def approvals():
                    market=self.request('GET','/markets/%s'%int(market_id))['data']
                    return [{'step_id':str(c.step.id),'satisfied':bool(c.satisfied)} for c in self.approval_status(market)]
                capture('approval_read_only',approvals)
            finally:
                session=getattr(self._http_local,'session',None)
                if session:session.close()
                self._diagnostic_gate.release()
        thread=threading.Thread(target=run,name='BTC-order-diagnostic',daemon=True)
        try:thread.start()
        except Exception:
            self._diagnostic_gate.release()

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
            raise PredictAPIError('insufficient_shares_balance: 无法确认实际净份额，稍后重试')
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

    def _prepare_market_order(self, market_id, logical_side, action, value_or_shares, slippage_bps, max_price=None):
        from predict_sdk import (BuildOrderInput, MarketHelperInput, MarketHelperValueInput, Side)
        prepare_started=time.monotonic()
        snapshot=self.market_source(market_id) if self.market_source else None
        metadata_source='shared_market'
        info=(snapshot or {}).get('round') or {}
        market=copy.deepcopy(info.get('market_details'))
        if not market:
            metadata_source='metadata_cache'
            cached=self._metadata_cache.get(int(market_id))
            market=copy.deepcopy(cached[1]) if cached and time.monotonic()-cached[0]<5 else None
        if market is None:
            metadata_source='REST'
            market=self.request('GET','/markets/%s'%int(market_id))['data']
        self._metadata_cache[int(market_id)]=(time.monotonic(),copy.deepcopy(market))
        if snapshot and snapshot.get('connected') and snapshot.get('book'):
            raw_book=snapshot['book']
        else:raw_book=self.request('GET','/markets/%s/orderbook'%int(market_id))['data']
        book_source='shared_market' if snapshot and snapshot.get('connected') and snapshot.get('book') else 'REST'
        outcomes = market.get("outcomes") or []
        yes = next((item for item in outcomes if int(item.get("indexSet", 0)) == 1), None)
        no = next((item for item in outcomes if int(item.get("indexSet", 0)) == 2), None)
        if not yes or not no or not yes.get("onChainId") or not no.get("onChainId"):
            raise PredictAPIError("市场结果代币信息不完整")
        yes_name = str(yes.get("name", "")).strip().lower()
        yes_up = yes_name in ("up", "涨", "上涨")
        wants_yes = (logical_side == "up") == yes_up
        outcome = yes if wants_yes else no
        if snapshot and not snapshot.get('tradable',True):
            raise PredictAPIError('market_order_unavailable: 当前市场暂停撮合或禁止市价成交')
        if not central_safety.market_order_metadata_allows(market):
            raise PredictAPIError('market_order_unavailable: 市场状态不接受市价成交')
        book = self._side_book(raw_book, wants_yes, market.get("decimalPrecision", 4))
        if (action == "buy" and not book.asks) or (action == "sell" and not book.bids):
            raise PredictAPIError("真实盘口深度不足")
        if action == "buy" and max_price is not None:
            best_ask_now = float(book.asks[0][0])
            if best_ask_now > float(max_price) + 1e-9:
                raise PredictAPIError(
                    "真实盘口卖一已涨超信号限价(%.4f > %.4f)，放弃追高" % (best_ask_now, float(max_price)),
                    safe_to_skip=True,
                )
        metadata_ms=round((time.monotonic()-prepare_started)*1000)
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
        signing_started=time.monotonic()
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
        # Signed amount ratio is the enforceable minimum-output ratio, not a promised fill.
        maker=int(amounts.maker_amount);taker=int(amounts.taker_amount)
        ratio=(maker/taker if action=='buy' and taker else taker/maker if maker else None)
        if action == "buy" and max_price is not None and ratio is not None and ratio > float(max_price) + 1e-9:
            raise PredictAPIError(
                "真实盘口含滑点成交价已超信号限价(%.4f > %.4f)，放弃追高" % (ratio, float(max_price)),
                safe_to_skip=True,
            )
        side_levels=book.asks if action=='buy' else book.bids
        within=[(float(price),float(qty)) for price,qty in side_levels
                if ratio is not None and (float(price)<=ratio if action=='buy' else float(price)>=ratio)]
        diagnostic=dict(market_id=int(market_id),side=logical_side,action=action,requested=float(value_or_shares),
                        metadata_source=metadata_source,book_source=book_source,book_timestamp_ms=raw_book.get('updateTimestampMs'),
                        snapshot_id=(snapshot or {}).get('_snapshot_id'),observed_ms=int(time.time()*1000),
                        best_ask=float(book.asks[0][0]) if book.asks else None,best_bid=float(book.bids[0][0]) if book.bids else None,
                        signed_amount_ratio=ratio,maker_amount_wei=str(maker),taker_amount_wei=str(taker),
                        price_per_share_raw=str(amounts.price_per_share),slippage_bps=int(slippage_bps),is_fill_or_kill=True,
                        limit_depth_shares=sum(q for _,q in within),limit_depth_usdt=sum(p*q for p,q in within),
                        levels=[{'price':float(p),'shares':float(q)} for p,q in side_levels[:10]],
                        metadata_and_book_ms=metadata_ms,signing_ms=round((time.monotonic()-signing_started)*1000),
                        prepare_ms=round((time.monotonic()-prepare_started)*1000),note='盘口为观测值，不保证到达撮合时仍可成交')
        self._http_local.order_diagnostic=diagnostic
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

    def place_market_order(self, market_id, logical_side, action, value_or_shares, slippage_bps, round_end=None, signal_ms=None, max_signal_age_ms=None, max_price=None):
        attempt_id=uuid.uuid4().hex
        started=time.monotonic()
        self._http_local.attempt_id=attempt_id
        self._http_local.order_diagnostic={}
        self._http_local.order_hash=None
        self._http_local.order_stage='authentication'
        try:
            return self._place_market_order(market_id,logical_side,action,value_or_shares,slippage_bps,round_end,signal_ms,max_signal_age_ms,max_price=max_price)
        except Exception as error:
            # Only this exact explicit 400 rejection proves no order was accepted.
            # Network timeouts/unknown responses must retain the existing lock-stop.
            if isinstance(error,PredictAPIError) and self._http_local.order_stage in ('authentication','preparation','pre_submit_checks'):
                error.safe_to_skip=True
            if (isinstance(error,PredictAPIError) and error.http_status==400
                    and error.api_error=='create_order_market_orders_disabled'):
                if self.market_restriction:self.market_restriction(market_id,error.api_error)
                self._http_local.order_stage='market_order_rejected'
            if self._http_local.order_stage=='submission' and not self._http_local.order_hash:
                self.diagnose_rejected_order(None,market_id,logical_side,action,attempt_id)
            if self.audit:self.audit.write('order_failure','真实下单未完成',level='WARNING' if isinstance(error,PredictAPIError) else 'ERROR',attempt_id=attempt_id,
                                           order_hash=self._http_local.order_hash,market_id=int(market_id),side=logical_side,action=action,
                                           source_ms=signal_ms,elapsed_ms=round((time.monotonic()-started)*1000),error_type=type(error).__name__,error=str(error),
                                           preparation=self._http_local.order_diagnostic,stage=self._http_local.order_stage,account_context=getattr(self._http_local,'account_context',None))
            raise
        finally:self._http_local.attempt_id=None

    def _place_market_order(self, market_id, logical_side, action, value_or_shares, slippage_bps, round_end=None, signal_ms=None, max_signal_age_ms=None, max_price=None):
        if not self.jwt:
            self.authenticate()
        self._http_local.order_stage='preparation'
        data, amounts, market = self._prepare_market_order(market_id, logical_side, action, value_or_shares, slippage_bps, max_price=max_price)
        if self.audit:
            self.audit.write("order", "准备提交真实市价单", market_id=int(market_id), side=logical_side,
                             action=action, requested=float(value_or_shares), slippage_bps=int(slippage_bps))
        self._http_local.order_stage='pre_submit_checks'
        delay_ms = self.speed_bump_ms(market)
        if action == "buy" and round_end is not None and time.time() + delay_ms / 1000 + 10 >= float(round_end):
            raise PredictAPIError("距离关盘不足以覆盖%d秒真实撮合延迟" % round(delay_ms / 1000))
        if action=='buy' and signal_ms is not None and max_signal_age_ms is not None and int(time.time()*1000)-int(signal_ms)>max_signal_age_ms:
            raise PredictAPIError('信号已过期，真实指令未提交')
        if self.execution_allowed is not None and not self.execution_allowed():
            raise PredictAPIError('真实执行已停止，未提交指令')
        self._http_local.order_stage='submission'
        submit_started=time.monotonic()
        submit_ms=int(time.time()*1000)
        created = self.request("POST", "/orders", {"data": data}, auth=True)["data"]
        order_hash = created["orderHash"]
        self._http_local.order_hash=order_hash
        post_ms=round((time.monotonic()-submit_started)*1000)
        if self.audit:self.audit.write('order_submission','真实订单已接收',attempt_id=self._http_local.attempt_id,order_hash=order_hash,
                                       submit_ms=submit_ms,source_ms=signal_ms,signal_to_submit_ms=submit_ms-int(signal_ms) if signal_ms is not None else None,
                                       post_ms=post_ms,speed_bump_ms=delay_ms,preparation=self._http_local.order_diagnostic,account_context=getattr(self._http_local,'account_context',None),server=self.server_summary(created))
        final = None
        poll_count=0;last_status=None
        self._http_local.order_stage='status_confirmation'
        # BTC up/down markets can impose a long taker speed bump.  A fixed
        # 10-second poll would incorrectly cancel perfectly healthy orders.
        wait_seconds = min(90, max(15, delay_ms / 1000 + 20))
        status_deadline=time.monotonic()+wait_seconds
        while time.monotonic()<status_deadline:
            time.sleep(0.2)
            result = self.request("GET", "/orders/%s" % urllib.parse.quote(order_hash, safe=""), auth=True, allow_not_found=True)
            if result is None:
                continue
            final = result.get("data", result)
            poll_count+=1
            current_status=str(final.get('status','')).upper()
            if current_status!=last_status:
                if self.audit:self.audit.write('order_status','订单状态变更',attempt_id=self._http_local.attempt_id,order_hash=order_hash,
                                               previous=last_status,current=current_status,poll_count=poll_count,server=self.server_summary(final))
                last_status=current_status
            if str(final.get("status", "")).upper() in ("FILLED", "CANCELLED", "EXPIRED", "INVALIDATED"):
                break
        if final is None or str(final.get("status", "")).upper() not in ("FILLED", "CANCELLED", "EXPIRED", "INVALIDATED"):
            self.request("POST", "/orders/remove-by-hash", {"data": {"hashes": [order_hash]}}, auth=True)
            raise PredictAPIError("订单状态超时，已请求撤单；必须重新核对账户")
        status = str(final.get("status", "")).upper()
        if self.audit:self.audit.write('order_terminal','订单最终状态',attempt_id=self._http_local.attempt_id,order_hash=order_hash,
                                       market_id=int(market_id),status=status,poll_count=poll_count,
                                       submit_to_terminal_ms=round((time.monotonic()-submit_started)*1000),server=self.server_summary(final))
        filled = int(final.get("amountFilled", 0) or 0) / WEI
        if filled <= 0:
            if self.audit:
                self.audit.write("liquidity", "真实订单未成交", level="WARNING", market_id=int(market_id),
                                 side=logical_side, action=action, status=status, filled=filled, order_hash=order_hash,server_reason=final.get('reason') or final.get('cancelReason') or final.get('error'))
            reason=final.get('reason') or final.get('cancelReason') or final.get('cancellationReason') or final.get('failureReason') or final.get('error') or '交易所未返回具体原因'
            self.diagnose_rejected_order(order_hash,market_id,logical_side,action,self._http_local.attempt_id)
            raise PredictAPIError("真实订单未成交：%s；%s；订单%s" % (status,str(reason)[:250],order_hash),safe_to_skip=True)
        # FILLED is not a receipt for net shares or net collateral.
        # Reconcile after execution, never add this query to the submit path.
        self._http_local.order_stage='receipt_reconciliation'
        reconcile_started=time.monotonic()
        totals=self._matched_amounts(order_hash,action,int(final.get('amountFilled',0) or 0))
        if self.audit:self.audit.write('order_timing','订单与回执阶段耗时',attempt_id=self._http_local.attempt_id,order_hash=order_hash,
                                       post_ms=post_ms,submit_to_terminal_ms=round((reconcile_started-submit_started)*1000),
                                       receipt_ms=round((time.monotonic()-reconcile_started)*1000),source_ms=signal_ms,executed_ms=totals.get('executed_ms'))
        return dict(totals,order_id=created.get('orderId'),order_hash=order_hash,status=status,
                    market_id=int(market_id),logical_side=logical_side,action=action)

<<<<<<< HEAD
    def _prepare_limit_order(self, market_id, logical_side, action, value_or_shares, limit_price, post_only=True):
        from predict_sdk import BuildOrderInput, LimitHelperInput, Side
        market = self.market(market_id)
        outcomes = market.get("outcomes") or []
        yes = next((item for item in outcomes if int(item.get("indexSet", 0)) == 1), None)
        no = next((item for item in outcomes if int(item.get("indexSet", 0)) == 2), None)
        if not yes or not no or not yes.get("onChainId") or not no.get("onChainId"):
            raise PredictAPIError("市场结果代币信息不完整", safe_to_skip=True)
        yes_name = str(yes.get("name", "")).strip().lower()
        yes_up = yes_name in ("up", "涨", "上涨")
        wants_yes = (logical_side == "up") == yes_up
        outcome = yes if wants_yes else no
        lp = round(max(0.01, min(0.99, float(limit_price))), 4)
        price_wei = int(round(lp * WEI))
        sdk_side = Side.BUY if action == "buy" else Side.SELL
        if action == "buy":
            # Floor quantity to 1e14 (0.0001 share) so (price_wei * qty_wei) / 1e18 is always an exact integer
            raw_qty_wei = int((float(value_or_shares) / lp) * WEI)
            qty_wei = max(10**16, (raw_qty_wei // 10**14) * 10**14)
        else:
            req_wei = int(round(float(value_or_shares) * WEI))
            qty_wei = self._sellable_shares_wei(market_id, outcome["onChainId"], req_wei)
            if qty_wei <= 0:
                raise PredictAPIError("insufficient_shares_balance: 可卖份额不足", safe_to_skip=True)
            qty_wei = (qty_wei // 10**14) * 10**14
        helper = LimitHelperInput(side=sdk_side, price_per_share_wei=price_wei, quantity_wei=qty_wei)
        amounts = self.builder.get_limit_order_amounts(helper)
        order = self.builder.build_order("LIMIT", BuildOrderInput(
            side=sdk_side, token_id=outcome["onChainId"], maker_amount=amounts.maker_amount,
            taker_amount=amounts.taker_amount, fee_rate_bps=market.get("feeRateBps", 0),
        ))
        typed = self.builder.build_typed_data(order, is_neg_risk=bool(market.get("isNegRisk")),
                                              is_yield_bearing=bool(market.get("isYieldBearing")))
        signed = self.builder.sign_typed_data_order(typed)
        order_hash = self.builder.build_typed_data_hash(typed)
        data = {
            "order": self._order_payload(signed, order_hash),
            "pricePerShare": str(amounts.price_per_share),
            "strategy": "LIMIT",
            "isPostOnly": bool(post_only),
            "isFillOrKill": False,
            "selfTradePrevention": "CANCEL_TAKER",
        }
        return data, amounts, market

    def place_limit_order(self, market_id, logical_side, action, value_or_shares, limit_price, round_end=None, ttl_seconds=12.0, cancel_remaining=20.0, post_only=True, cancel_on_spot_shock_sigma=None, place_spot=None, place_sigma=None):
        if not self.jwt:
            self.authenticate()
        if round_end is not None and time.time() + float(cancel_remaining) >= float(round_end):
            raise PredictAPIError("距离关盘不足以覆盖Maker限价挂单保护期", safe_to_skip=True)
        if self.execution_allowed is not None and not self.execution_allowed():
            raise PredictAPIError("真实执行已停止，未提交Maker挂单", safe_to_skip=True)
        data, amounts, market = self._prepare_limit_order(market_id, logical_side, action, value_or_shares, limit_price, post_only=post_only)
        if self.audit:
            self.audit.write("order", "准备提交Maker限价单(Post-Only)", market_id=int(market_id), side=logical_side,
                             action=action, requested=float(value_or_shares), limit_price=float(limit_price))
        created = self.request("POST", "/orders", {"data": data}, auth=True)["data"]
        order_hash = created["orderHash"]
        started_t = time.time()
        deadline = started_t + max(2.0, float(ttl_seconds))
        if round_end is not None:
            deadline = min(deadline, float(round_end) - max(5.0, float(cancel_remaining)))
        final = None
        cancel_reason = None
        while time.time() < deadline:
            if self.execution_allowed is not None and not self.execution_allowed():
                cancel_reason = "STOPPED"
                break
            # Real-time Binance spot shock check (adverse-selection protection while resting)
            if cancel_on_spot_shock_sigma and place_spot is not None and place_sigma and self.market_source is not None:
                try:
                    snap = self.market_source(market_id)
                    sp_now = ((snap or {}).get("spot") or {}).get("price")
                    if sp_now is not None:
                        d_sign = 1.0 if logical_side == "up" else -1.0
                        age_s = max(1.0, time.time() - started_t)
                        adv = -(float(sp_now) - float(place_spot)) * d_sign
                        if adv >= float(cancel_on_spot_shock_sigma) * float(place_sigma) * (age_s ** 0.5):
                            cancel_reason = "ADVERSE_SPOT_SHOCK"
                            break
                except Exception:
                    pass
            time.sleep(0.30)
            result = self.request("GET", "/orders/%s" % urllib.parse.quote(order_hash, safe=""), auth=True, allow_not_found=True)
            if result is None:
                continue
            final = result.get("data", result)
            status = str(final.get("status", "")).upper()
            if status in ("FILLED", "CANCELLED", "EXPIRED", "INVALIDATED"):
                break
        status = str((final or {}).get("status", "")).upper()
        if status not in ("FILLED", "CANCELLED", "EXPIRED", "INVALIDATED"):
            try:
                self.request("POST", "/orders/remove-by-hash", {"data": {"hashes": [order_hash]}}, auth=True)
            except Exception:
                pass
            time.sleep(0.35)
            recheck = self.request("GET", "/orders/%s" % urllib.parse.quote(order_hash, safe=""), auth=True, allow_not_found=True)
            if recheck is not None:
                final = recheck.get("data", recheck)
                status = str(final.get("status", "")).upper()
        filled_wei = int((final or {}).get("amountFilled", 0) or 0)
        filled = filled_wei / WEI
        if filled <= 0:
            tag = cancel_reason or status or "LIMIT_TTL_CANCELLED"
            if self.audit:
                self.audit.write("liquidity", "Maker限价单未成交并已撤回", level="INFO", market_id=int(market_id),
                                 side=logical_side, action=action, status=tag, order_hash=order_hash)
            raise PredictAPIError("真实订单未成交：%s" % tag, safe_to_skip=True)
        try:
            totals = self._matched_amounts(order_hash, action, filled_wei)
            return dict(totals, order_id=created.get("orderId"), order_hash=order_hash, status=status or "PARTIAL_FILLED",
                        market_id=int(market_id), logical_side=logical_side, action=action)
        except Exception:
            actual_cost = filled * (int(amounts.price_per_share) / WEI) if action == "buy" else int(amounts.maker_amount) / WEI
            return {
                "order_id": created.get("orderId"), "order_hash": order_hash, "status": status or "PARTIAL_FILLED",
                "filled_shares": filled, "gross_filled_shares": filled, "market_id": int(market_id),
                "logical_side": logical_side, "action": action, "maker_amount": actual_cost,
                "taker_amount": filled, "fees_usdt": 0.0, "executed_ms": int(time.time() * 1000),
            }

=======
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
    def _matched_amounts(self,order_hash,action,filled_wei):
        deadline=time.monotonic()+10
        while True:
            rows=[];cursor=None;seen=set()
            while True:
                if time.monotonic()>=deadline:
                    raise PredictAPIError('成交明细查询超时；必须核对账户后再继续')
                params={'orderHashes':order_hash,'first':150}
                if cursor:params['after']=cursor
                page=self.request('GET','/orders/matches?'+urllib.parse.urlencode(params))
                rows.extend(page.get('data') or [])
                cursor=page.get('cursor')
                if not cursor:break
                if cursor in seen:
                    raise PredictAPIError('成交明细分页游标重复；必须核对账户后再继续')
                seen.add(cursor)
            totals=actual_match_totals(rows,order_hash,action)
            if totals and totals['gross_filled_wei']>=filled_wei:
                if self.audit:self.audit.write('fill_receipt','真实撮合净额已核对',order_hash=order_hash,**totals)
                return totals
            if time.monotonic()>=deadline:
                if self.audit:self.audit.write('reconciliation','订单已成交，净份额与费用尚未核对；暂停新指令',level='ERROR',order_hash=order_hash,filled_wei=str(filled_wei))
                raise PredictAPIError('订单已成交但明细未齐，必须核对净份额和手续费后再继续')
            time.sleep(0.3)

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
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            fallback = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local" / "share"))) / "BTCReplay" / "data" / "真实盘账本" / self.path.name
            fallback.parent.mkdir(parents=True, exist_ok=True)
            self.path = fallback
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


    def risk_snapshot(self):
        day = datetime.now(TZ).strftime("%Y-%m-%d")
        db = self.connect()
        try:
            row = db.execute("SELECT COALESCE(SUM(CASE WHEN day=? THEN realized_pnl ELSE 0 END),0), COALESCE(SUM(realized_pnl),0) FROM daily_risk", (day,)).fetchone()
            return {"daily_realized_pnl": float(row[0]), "total_realized_pnl": float(row[1])}
        finally:
            db.close()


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
        self._main_thread = threading.get_ident()
        self._ui_warning_lock=threading.Lock()
        self._ui_warning_times={}
        self._state_lock = threading.RLock()
        self._engine_stop = threading.Event()
        self._engine_thread = None
        self._account_version=0
        self._settlement_busy=False
        self._cancellation_busy=False
        self._start_pending=False
        self._start_cancelled=False
        self._decision_metrics={'count':0,'sum_us':0,'max_us':0,'last_log':time.monotonic()}
        self._last_display_error=None
        self._execution_queue=queue.Queue()
        self._execution_thread=None
        self._settlement_queue=queue.Queue()
        self._settlement_thread=None
        self._closing=threading.Event()
        self._execution_lease=None
        self.last_snapshot = None
        self.last_market_state = None
        self._market_issue_since = None
        self._market_issue_reported = None
        self._market_ever_ok = False
        self.actual_positions = {}
        self.pending_retry_sell = None
        self.round_spend = {}
        self.remote_balance = 0.0
        self._last_balance_refresh_at = 0.0
        self._balance_refresh_busy = False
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
        except (OSError, ValueError):
            data = {}
        # 限额唯一来源为safety.py，不接受旧账户JSON里过期的风险字段覆盖。
        out = central_safety.real_execution_defaults()
        out["predict_account"] = str(data.get("predict_account", ""))
        return out

    def save_config(self):
        path = Path(self.cb["config_path"]());path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps({k: v for k, v in self.config.items() if k not in DEFAULTS}, ensure_ascii=False, indent=2), encoding="utf-8")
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
        self.strategy_var = tk.StringVar()
        self.strategy_box = ttk.Combobox(control, textvariable=self.strategy_var, state="readonly", width=30, height=10)
        self.strategy_box.pack(side="left", padx=(0, 8))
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

    def _sync_account_balance_text(self):
        cur = self.account_text.get()
        if cur.startswith("余额 "):
            rest = cur.split("\n", 1)[1] if "\n" in cur else ""
            updated = ("余额 %.4f U\n" % self.remote_balance) + rest if rest else ("余额 %.4f U" % self.remote_balance)
            if updated != cur:
                self.account_text.set(updated)

    def update_risk_text(self):
        if threading.get_ident()!=self._main_thread:
            self.messages.put(('refresh_risk',True,None));return
<<<<<<< HEAD
=======
        self._sync_account_balance_text()
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        self.risk_text.set("单笔 ≤ %.2f U\n单局累计 ≤ %.2f U\n单日亏损停盘 %.2f U\n最大滑点 %.2f%%\n今日真实已实现 %+.4f U" %
            (self.config["max_order_usdt"], self.config["max_round_usdt"], self.config["daily_loss_limit"],
             self.config["slippage_bps"] / 100, self.ledger.daily_pnl()))

    def refresh_profiles(self):
        names = [p["name"] for p in self.cb["profiles"]()]
        self.strategy_box["values"] = names
        if names and self.strategy_var.get() not in names:self.strategy_var.set(names[0])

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
        cancellation=name in ('stop_remove','emergency')
        if cancellation:
            with self._state_lock:
                if self._cancellation_busy:
                    self.add_log('撤单核对已在进行，不重复提交撤单任务');return
                self._cancellation_busy=True
        def run():
            try:
                result=func()
                if name=='execution':
                    with self._state_lock:
                        self.apply_execution_result(result)
                        self.execution_busy=False
                    self.messages.put(('execution_done',True,None))
                elif name=='balance_refresh':
                    version,value=result
                    with self._state_lock:
<<<<<<< HEAD
                        if version==self._account_version:self.remote_balance=float(value)
=======
                        self._balance_refresh_busy=False
                        if version==self._account_version:
                            self.remote_balance=float(value)
                            if self.session:self.session.cash=self.remote_balance
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
                    self.messages.put(('refresh_risk',True,None))
                elif name=='settlement':
                    side,pos,client,market=result
                    with self._state_lock:
                        if self.actual_positions.get(side) is pos:
                            self._apply_official_settlement(side,pos,client,market)
                        self._settlement_busy=False
                else:self.messages.put((name,True,result))
            except Exception as error:
                # Keep execution blocked until the main thread handles the error;
                # never discard an accepted order or automatically submit it again.
                if name=='execution':self._engine_stop.set()
<<<<<<< HEAD
=======
                if name=='balance_refresh':
                    with self._state_lock:self._balance_refresh_busy=False
                    return
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
                if name=='settlement':
                    with self._state_lock:self._settlement_busy=False
                    self.add_log('真实结算等待核对：'+type(error).__name__,level='WARNING',category='reconciliation')
                    return
                self.messages.put((name,False,'%s：%s'%(type(error).__name__,str(error)[:300])))
            finally:
                if cancellation:
                    with self._state_lock:self._cancellation_busy=False
        try:
            if name in ('execution','settlement'):
                attr='_execution_thread' if name=='execution' else '_settlement_thread'
                jobs=self._execution_queue if name=='execution' else self._settlement_queue
                thread=getattr(self,attr)
                if thread is None or not thread.is_alive():
                    thread=threading.Thread(target=self._job_loop,args=(jobs,),name='BTC-real-'+name,daemon=True)
                    setattr(self,attr,thread);thread.start()
                jobs.put(run)
            else:threading.Thread(target=run,name='BTC-real-'+name,daemon=True).start()
        except Exception:
            if cancellation:self._cancellation_busy=False
            if name=='execution':self.execution_busy=False
            if name=='settlement':self._settlement_busy=False
            raise

    def _job_loop(self, jobs):
        while not self._closing.is_set():
            try:job=jobs.get(timeout=0.5)
            except queue.Empty:continue
            job()

    def test_connection(self):
        if self.running:return
        if self._start_pending:return
        if self._cancellation_busy:
            self.add_log('撤单核对尚未完成，暂不重新验证账户');return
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
        if self.running or self._start_pending:return
        if self._cancellation_busy:
            messagebox.showinfo('撤单核对中','上一轮撤单核对尚未完成，完成前不能启动新交易。');return
        if self._settlement_busy:
            messagebox.showinfo('结算核对中','上一轮结算核对尚未完成，请稍后再启动。');return
        if self.execution_busy:
            messagebox.showinfo('执行核对中','上一笔真实指令仍在核对，完成前不能重新启动。');return
        if self._engine_thread and self._engine_thread.is_alive():
            self._engine_thread.join(timeout=0.2)
            if self._engine_thread.is_alive():
                messagebox.showinfo('引擎停止中','上一轮真实引擎尚未退出，请稍后再启动。');return
        if not self.connected or not self.client:
            messagebox.showinfo("账户未验证", "请先完成凭据设置并点击“验证账户”。");return
        self.refresh_profiles();name=self.strategy_var.get()
        if not name:return
        if not self.approvals_ready:
            messagebox.showinfo("授权未确认", "请先点击“检查授权”，确认当前市场全部授权已完成。") ;return
        phrase=simpledialog.askstring("确认真实下单", "本次将使用真实资金。请输入：真实下单", show="●")
        if phrase!="真实下单":return
        if self._execution_lease and not self.running and not self.execution_busy:self._execution_lease.release()
        try:
            self._execution_lease=AccountExecutionLease(self.client.predict_account)
            self._start_pending=True;self._start_cancelled=False
            self.start_btn.configure(state='disabled');self.stop_btn.configure(state='normal')
            self.strategy_box.configure(state='disabled')
            self.status.set('正在后台核对账户 · 核对完成前不会生成交易')
            client=self.client
            self.worker('start_verified',lambda c=client,n=name:(c,n,c.sync_account()))
        except Exception as error:
            self._start_pending=False
            if self._execution_lease:self._execution_lease.release()
            self.start_btn.configure(state='normal');self.stop_btn.configure(state='disabled');self.strategy_box.configure(state='readonly')
            messagebox.showerror('无法启动真实执行',str(error))

    def _handle_start_verified(self, ok, payload):
        from tkinter import messagebox
        self._start_pending=False
        try:
            if self._start_cancelled or self._closing.is_set():
                self.status.set('已取消启动');return
            if not ok:raise PredictAPIError(str(payload))
            client,name,state=payload
            if client is not self.client or not self.connected or not self.approvals_ready:
                raise PredictAPIError('账户或授权状态已变化，本次未启动')
            if state['open_orders'] or state['positions']:
                raise PredictAPIError('账户存在挂单或未结算持仓，本次未启动；请核对Predict账户')
            self.remote_balance=float(state['balance']);self._account_version+=1
<<<<<<< HEAD
=======
            self._last_balance_refresh_at = time.monotonic()
            self.update_risk_text()
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
            self._activate_real_session(name)
        except Exception as error:
            self.running=False;self._engine_stop.set()
            if self.feed:
                feed=self.feed;self.feed=None;threading.Thread(target=feed.stop,daemon=True).start()
            self.status.set('启动未完成 · 未继续生成交易')
            messagebox.showerror('无法启动真实执行',str(error))
        finally:
            if not self.running:
                if self._execution_lease:self._execution_lease.release()
                self.start_btn.configure(state='normal');self.stop_btn.configure(state='disabled');self.strategy_box.configure(state='readonly')

    def _activate_real_session(self, name):
        runtime=self.cb["runtime"](name)
        runtime["safety"] = central_safety.RealSignalSafety(self.real_risk_context)
        runtime["account_provider"] = self.real_risk_context
        # Keep strategy sizing and the paper state used for signal generation
        # bounded by the verified real balance rather than the simulator's
        # default 100 USDT account.
        runtime["settings"]["initial_cash"] = max(0.0, self.remote_balance)
        runtime["settings"]["latency_ms"] = 0
        runtime["settings"]["real_limit_direct"] = True
        lookback=max(runtime["profile"]["trend_lookback"],runtime["profile"]["lookback"],runtime["profile"].get("stability_lookback_seconds",0))+15
        self.session=PaperSession(runtime,self.preload(lookback),self.ledger.daily_pnl(),datetime.now(TZ).strftime("%Y-%m-%d"))
        self.session.history_db_path = self.cb["history_db"]()
        api=CredentialStore.read(API_CREDENTIAL);self.feed=SharedFeed(api,self.feed_emit,role="real");self.feed.start()
        self.running=True;self.actual_positions.clear();self.round_spend.clear();self.last_market_state=None;self._market_issue_since=None;self._market_issue_reported=None;self._market_ever_ok=False;self.strategy_box.configure(state="disabled")
        self.start_btn.configure(state="disabled");self.stop_btn.configure(state="normal")
        self.status.set("真实小额运行中 · "+name)
        self.add_log("开始真实小额交易：%s" % name, category="lifecycle", strategy=name)

        self.client.market_source = self.feed.execution_snapshot
        self.client.market_restriction = self.feed.mark_market_restricted
        self.client.execution_allowed = lambda: self.running
        self._engine_stop = threading.Event()
        self._engine_thread = threading.Thread(target=self._real_engine_loop,args=(self._engine_stop,),name='BTC-real-priority',daemon=True)
        self._engine_thread.start()

    def feed_emit(self, kind, text):
        self.messages.put(("feed", kind not in ("fatal", "warning"), (kind, text)))

    def stop(self):
        if self._start_pending and not self.running:
            self._start_cancelled=True
            self.status.set('已取消启动 · 等待后台核对结束，不会生成交易')
            return
        if not self.running:return
        self.running=False
        self._engine_stop.set()
        self.pending_retry_sell=None
        if self.feed:
            feed=self.feed;self.feed=None;threading.Thread(target=feed.stop,daemon=True).start()
        self.strategy_box.configure(state="readonly");self.start_btn.configure(state="normal");self.stop_btn.configure(state="disabled")
        self.warmup_announced = False
        if hasattr(self, "warmup_bar"):
            self.warmup_bar["value"] = 0;self.warmup_pct.set("0%")
            self.warmup_var.set("已停止 · 再次启动将重新预热 180 秒（3分钟）");self.warmup_label.configure(fg=self.MUTED)
        self.status.set("已停止 · 再次启动前会重新核对账户")
        self.add_log("安全停止：已停止生成新信号；真实挂单需以账户核对结果为准")
        if self.connected and self.client:
            self.add_log("正在核对并撤销尚未成交的真实订单…")
            self.worker("stop_remove", self.client.remove_open_orders_until_clear)
        if not self.execution_busy and not self._cancellation_busy and self._execution_lease:self._execution_lease.release()

    def emergency_stop(self):
        from tkinter import messagebox
        self.stop()
        if not self.connected or not self.client:
            messagebox.showinfo("已停止", "策略已停止；账户未连接，无法请求撤单。请同时检查Predict网页。") ;return
        if not messagebox.askyesno("紧急撤单", "立即请求撤销账户全部真实挂单？现有持仓不会自动卖出。") :return
        self.worker("emergency", self.client.remove_open_orders_until_clear)

    def actual_risk_refusal(self, event, round_info):
        context = self.real_risk_context(round_info)
        context.update(amount=float(event.get("amount", 0) or 0),
                       action="flip_buy" if (event.get("kind") or event.get("event")) == "flip" else "entry_buy")
        reason = central_safety.check_real_order(context)
        return central_safety.real_refusal_message(reason) if reason else None

    def execute_real_event(self, event, round_info):
        action=event.get("kind") or event.get("event");rid=str(round_info["id"]);mid=int(round_info["market_id"]);slip=int(self.config["slippage_bps"])
        try:
            self.client._http_local.account_context=dict(round_id=rid,market_id=mid,action=action,
                             snapshot_id=event.get('snapshot_id'),source_ms=event.get('source_ms'),observed_ms=int(time.time()*1000),
                             context=self.real_risk_context(round_info),approval_previously_verified=bool(self.approvals_ready),
                             note='本地账户与先前授权状态；失败后异步只读补查链上状态，不增加下单前网络请求')
<<<<<<< HEAD
            if action=="limit_buy":
                refusal=self.actual_risk_refusal(event,round_info)
                if refusal:raise PredictAPIError(refusal,safe_to_skip=True)
                side=event["side"];amount=float(event["amount"]);lp=float(event["limit_price"])
                result=self.client.place_limit_order(
                    mid,side,"buy",amount,lp,round_info["end"],
                    ttl_seconds=float(event.get("ttl_seconds",12.0)),
                    cancel_remaining=float(event.get("cancel_remaining",20.0)),post_only=True,
                    cancel_on_spot_shock_sigma=event.get("cancel_on_spot_shock_sigma"),
                    place_spot=event.get("place_spot"),place_sigma=event.get("place_sigma"))
                self.ledger.add(rid,mid,side,"limit_buy",amount,result=result)
                return {"kind":"buy","order_type":"limit_post_only","side":side,"cost":result["maker_amount"],"shares":result["filled_shares"],"round_id":rid,"end":round_info.get("end"),"target":round_info.get("target"),"market_id":mid,"fees_usdt":result.get("fees_usdt",0.0),"executed_ms":result.get("executed_ms"),"result":result}
=======
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
            if action=="buy":
                refusal=self.actual_risk_refusal(event,round_info)
                if refusal:raise PredictAPIError(refusal,safe_to_skip=True)
                side=event["side"];amount=float(event["amount"])
                result=self.client.place_market_order(mid,side,"buy",amount,slip,round_info["end"],signal_ms=event.get("source_ms"),max_signal_age_ms=int(self.session.settings.get("signal_max_age_seconds",2)*1000),max_price=event.get("limit_price"))
                record_real_latency(event.get('source_ms'),result.get('executed_ms'))
                self.ledger.add(rid,mid,side,"buy",amount,result=result)
                return {"kind":"buy","side":side,"cost":result["maker_amount"],"shares":result["filled_shares"],"round_id":rid,"end":round_info.get("end"),"target":round_info.get("target"),"market_id":mid,"fees_usdt":result.get("fees_usdt"),"executed_ms":result.get("executed_ms"),"result":result}
            if action=="sell":
                side=event["side"];position=self.actual_positions.get(side)
                if not position:raise PredictAPIError("没有可卖出的真实%s仓"%("涨" if side=="up" else "跌"))
                result=self.client.place_market_order(mid,side,"sell",position["shares"],slip,round_info["end"])
                self.ledger.add(rid,mid,side,"sell",position["shares"],result=result)
                sold=min(float(position['shares']),float(result['gross_filled_shares']))
                ratio=sold/float(position['shares'])
                remaining_shares=max(0.,float(position['shares'])-sold)
                remaining_cost=float(position['cost'])*(1-ratio)
                proceeds=result["taker_amount"];pnl=proceeds-float(position['cost'])*ratio
                return {"kind":"sell","side":side,"proceeds":proceeds,"pnl":pnl,"remaining_shares":remaining_shares,"remaining_cost":remaining_cost,"round_id":rid,"market_id":mid,"end":round_info.get("end"),"fees_usdt":result.get("fees_usdt"),"executed_ms":result.get("executed_ms"),"result":result}
            if action=="flip":
                new_side,old_side=event["new_side"],event["old_side"];amount=float(event["amount"])
                refusal=self.actual_risk_refusal({"kind":"flip","amount":amount},round_info)
                if refusal:raise PredictAPIError(refusal)
                old=self.actual_positions.get(old_side)
                if not old:raise PredictAPIError("换边时没有原真实仓位")
                bought=self.client.place_market_order(mid,new_side,"buy",amount,slip,round_info["end"],signal_ms=event.get("source_ms"),max_signal_age_ms=int(self.session.settings.get("signal_max_age_seconds",2)*1000),max_price=event.get("buy_limit_price"));self.ledger.add(rid,mid,new_side,"flip_buy",amount,result=bought)
                sold=self.client.place_market_order(mid,old_side,"sell",old["shares"],slip,round_info["end"]);self.ledger.add(rid,mid,old_side,"flip_sell",old["shares"],result=sold)
                sold_quantity=min(float(old['shares']),float(sold['gross_filled_shares']))
                ratio=sold_quantity/float(old['shares'])
                return {"kind":"flip","remaining_shares":max(0.,float(old['shares'])-sold_quantity),"remaining_cost":float(old['cost'])*(1-ratio),"market_id":mid,"executed_ms":max(bought['executed_ms'],sold['executed_ms']),"old_side":old_side,"new_side":new_side,"cost":bought["maker_amount"],"shares":bought["filled_shares"],
                        "round_id":rid,"end":round_info.get("end"),"target":round_info.get("target"),
                        "pnl":sold["taker_amount"]-float(old["cost"])*ratio,"buy":bought,"sell":sold}
            raise PredictAPIError("不支持的真实执行事件")
        except Exception as error:
            self.ledger.add(rid,mid,event.get("side",event.get("new_side","")),action,event.get("amount",0),error=error)
            msg = str(error)
            market_rejected=(isinstance(error,PredictAPIError) and error.http_status==400
                             and error.api_error=='create_order_market_orders_disabled')
            pre_submit_restricted=msg.startswith('market_order_unavailable:')
            if action=='buy' and not self.actual_positions and (market_rejected or pre_submit_restricted):
                return dict(kind='skipped',action='buy',side=event.get('side'),round_id=rid,market_id=mid,
                            end=round_info.get('end'),reason='交易所当前不接受市价成交；跳过当前市场，继续看盘',
                            rejection_code=getattr(error,'api_error',None),market_restricted=True)
            soft_keys = ("放弃追高", "信号限价", "信号已过期", "真实执行已停止", "真实盘口深度不足", "真实订单未成交", "距离关盘不足以覆盖", "行情或盘口不完整", "超过单局", "超过单笔", "可用余额不足", "停盘线", "没有可卖出的真实", "FOK", "CANCELLED", "EXPIRED", "INVALIDATED", "insufficient liquidity", "no liquidity", "not filled", "orderbook", "insufficient_shares_balance", "insufficient shares", "token balance")
<<<<<<< HEAD
            if (action in ("buy", "limit_buy", "sell") and isinstance(error,PredictAPIError) and error.safe_to_skip
                    and any(k.lower() in msg.lower() for k in soft_keys)):
                return {"kind": "skipped", "action": "buy" if action == "limit_buy" else action, "side": event.get("side"), "round_id": rid, "market_id": mid, "end": round_info.get("end"), "reason": msg}
=======
            if (action in ("buy", "sell") and isinstance(error,PredictAPIError) and error.safe_to_skip
                    and any(k.lower() in msg.lower() for k in soft_keys)):
                return {"kind": "skipped", "action": action, "side": event.get("side"), "round_id": rid, "market_id": mid, "end": round_info.get("end"), "reason": msg}
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
            raise

    def dispatch_real_event(self,event,round_info):
        event=dict(event)
        event['snapshot_id']=(self.last_snapshot or {}).get('_snapshot_id')
        event['source_ms']=(self.last_snapshot or {}).get('now_ms')
        event['strategy_hash']=self.session.profile.get('_source_sha256') if self.session else None
        action=event.get("kind") or event.get("event")
        self.execution_busy=True;self._execution_started_at=time.monotonic()
        self.add_log("提交真实%s指令…"%action, category="order_signal",
                                              event=action, round_id=round_info.get("id"), market_id=round_info.get("market_id"),
                                              side=event.get("side", event.get("new_side")), amount=event.get("amount"),snapshot_id=event.get("snapshot_id"),source_ms=event.get("source_ms"),strategy_hash=event.get("strategy_hash"))
        self.worker("execution",lambda:self.execute_real_event(event,round_info))

    def apply_execution_result(self,result):
        kind=result["kind"]
        if kind in ("buy","sell","flip"):self._account_version+=1
        if kind=="buy":
            self.actual_positions[result["side"]]={"shares":result["shares"],"cost":result["cost"],"round_id":result.get("round_id"),"end":result.get("end"),"target":result.get("target"),"market_id":result.get("market_id") or result.get("result",{}).get("market_id"),"fees_usdt":result.get("fees_usdt"),"paper_state":copy.deepcopy(self.session.position) if self.session else None}
<<<<<<< HEAD
            if self.session and result.get("order_type")=="limit_post_only":
                rid=result.get("round_id")
                safety_reentry = bool((getattr(self.session.safety, "LIMITS", None) or {}).get("allow_reentry", False))
                if rid and not (safety_reentry and self.session.profile.get("allow_reentry")):
                    self.session.traded_rounds.add(rid)
                self.session.position={"fees_usdt":result.get("fees_usdt",0.0),"round_id":rid,"side":result["side"],"shares":result["shares"],"cost":result["cost"],"proceeds":0.0,"flipped":False,"entry_ms":result.get("executed_ms") or int(time.time()*1000),"target":result.get("target"),"end_ms":int(float(result["end"])*1000) if result.get("end") else 0,"hold_to_settlement":True,"metadata":{"order_type":"limit_post_only"}}
=======
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
            self.remote_balance=max(0.0,self.remote_balance-result["cost"])
            self.round_spend[result["round_id"]]=self.round_spend.get(result["round_id"],0)+result["cost"]
            self.add_log("真实买入成交：%s %.4f份，成本%.4fU"%("涨" if result["side"]=="up" else "跌",result["shares"],result["cost"]))
        elif kind=="sell":
            prior=self.actual_positions.get(result['side'],{})
            if result.get('remaining_shares',0)>1e-10:
                prior.update(shares=result['remaining_shares'],cost=result['remaining_cost'])
                self.actual_positions[result['side']]=prior
                self.pending_retry_sell=dict(side=result['side'],round_id=result.get('round_id'),market_id=result.get('market_id'),end=result.get('end'),next_try_ms=int(time.time()*1000)+1500)
                if self.session and (self.session.position is None or self.session.position.get('side')==result['side']):
                    restored=copy.deepcopy(prior.get('paper_state'))
                    if restored:
                        restored.update(shares=prior['shares'],cost=prior['cost'])
                        self.session.position=restored
            else:
                self.actual_positions.pop(result['side'],None);self.pending_retry_sell=None
            daily=self.ledger.add_pnl(result['pnl'])
            self.remote_balance+=result["proceeds"]
            self.add_log("真实卖出成交：回收%.4fU，净盈亏%+.4fU，今日%+.4fU"%(result["proceeds"],result["pnl"],daily))
        elif kind=="skipped":
            act = result.get("action")
            if act == "buy" and self.session and not self.actual_positions:
                self.session.position = None; self.session.pending = None
                self.add_log("跳过本次真实买入（继续运行）：%s" % result.get("reason", ""), level="WARNING", category="market_restriction" if result.get('market_restricted') else "execution",market_id=result.get('market_id'),rejection_code=result.get('rejection_code'))
            elif act == "sell":
                side = result.get("side")
                if side and side in self.actual_positions:
                    self.pending_retry_sell = {"side": side, "round_id": result.get("round_id"), "market_id": result.get("market_id"), "end": result.get("end"), "next_try_ms": int(time.time() * 1000) + 1500}
                    self.add_log("卖出暂未成交（1.5秒后自动重试，不锁停）：%s" % result.get("reason", ""), level="WARNING", category="execution")
                else:
                    self.add_log("跳过本次真实卖出（无持仓，继续运行）：%s" % result.get("reason", ""), level="WARNING", category="execution")
        elif kind=="flip":
            old=self.actual_positions.get(result['old_side'],{})
            if result.get('remaining_shares',0)>1e-10:
                old.update(shares=result['remaining_shares'],cost=result['remaining_cost'])
                self.actual_positions[result['old_side']]=old
                self.pending_retry_sell=dict(side=result['old_side'],round_id=result.get('round_id'),market_id=result.get('market_id'),end=result.get('end'),next_try_ms=int(time.time()*1000)+1500)
            else:self.actual_positions.pop(result['old_side'],None)
            self.actual_positions[result["new_side"]]={"shares":result["shares"],"cost":result["cost"],"round_id":result.get("round_id"),"end":result.get("end"),"target":result.get("target"),"market_id":result.get("buy",{}).get("market_id"),"fees_usdt":result.get("buy",{}).get("fees_usdt")}
            self.remote_balance=max(0.0,self.remote_balance-result["cost"]+result["sell"]["taker_amount"])
            daily=self.ledger.add_pnl(result["pnl"]);self.add_log("真实换边完成：旧仓盈亏%+.4fU，今日%+.4fU"%(result["pnl"],daily))
        if self.session:
            self.session.cash=self.remote_balance
            if kind in ('buy','flip') and self.session.position:
                self.session.position.update(shares=result['shares'],cost=result['cost'],fees_usdt=result.get('fees_usdt'),entry_ms=result.get('executed_ms') or int(time.time()*1000))
                side=result.get('side',result.get('new_side'))
                if side in self.actual_positions:self.actual_positions[side]['paper_state']=copy.deepcopy(self.session.position)
        self.update_risk_text()

    def add_log(self,text, level="INFO", category="ui", **details):
        self.audit.write(category, str(text), level=level, **details)
        # Detailed diagnostics stay on disk; UI only reports outcomes and actionable state.
        if category in ('strategy','order_signal','network','order','order_status','order_submission','order_timing',
                        'order_account_context','order_diagnostic','decision_timing','fill_receipt') and level not in ('WARNING','ERROR','CRITICAL'):
            return
        text=self.audit.clean(str(text))
        text=re.sub(r'；订单0x[0-9a-fA-F]{64}', '', text)
        if level=='WARNING' or category=='market_feed':
            key=(category,re.sub(r'0x[0-9a-fA-F]{64}', '[order]', text))
            now=time.monotonic()
            with self._ui_warning_lock:
                previous=self._ui_warning_times.get(key)
                if previous is not None and now-previous<30:return
                self._ui_warning_times={k:v for k,v in self._ui_warning_times.items() if now-v<30}
                self._ui_warning_times[key]=now
        if threading.get_ident()!=self._main_thread:
            self.messages.put(('ui_log',True,str(text)))
            return
        self.log.insert("end",datetime.now(TZ).strftime("%H:%M:%S  ")+str(text));
        if self.log.size()>200:self.log.delete(0)
        self.log.yview_moveto(1)

    def handle_message(self,name,ok,payload):
        from tkinter import messagebox
        if name=='start_verified':
            self._handle_start_verified(ok,payload);return
        if name=='ui_log':
            self.log.insert('end',datetime.now(TZ).strftime('%H:%M:%S  ')+str(payload))
            if self.log.size()>200:self.log.delete(0)
            self.log.yview_moveto(1);return
        if name in ('refresh_risk','execution_done'):
            if name=='execution_done' and not self.running and not self._cancellation_busy and self._execution_lease:self._execution_lease.release()
            self.update_risk_text();return
        if name=='engine_error':
            try:self.stop()
            finally:self.status.set('真实计算已停止 · 等待核对')
            self.add_log('真实计算异常，已停止新信号：'+str(payload),level='ERROR',category='engine')
            return
        if name=="feed":
            kind,text=payload
            self.add_log(text, level="ERROR" if kind=="fatal" else "WARNING" if kind=="warning" else "INFO",
                         category="market_feed", feed_kind=kind)
            return
        if name=="connection":
            if ok:
                self.client,state=payload;self.connected=True;self.approvals_ready=False
                self.remote_balance=float(state["balance"])
                self._last_balance_refresh_at = time.monotonic()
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
                try:self.stop()
                finally:self.status.set("锁停 · 必须核对Predict网页")
                self.add_log("真实执行失败，已锁停："+str(payload), level="ERROR", category="execution")
                messagebox.showerror("真实执行失败", str(payload)+"\n\n程序已停止产生新信号。请核对Predict网页的挂单、持仓和余额。")
        elif name=="emergency":
            self.add_log("紧急撤单结果："+str(payload));messagebox.showinfo("撤单请求完成", str(payload))
        elif name=="stop_remove":
            self.add_log("安全停止撤单结果："+str(payload))
            if not self.running and not self.execution_busy and self._execution_lease:self._execution_lease.release()

    def _real_engine_loop(self,stop_event):
        while not stop_event.wait(0.05):
            if not self.running or not self.feed:break
            try:
                snapshot=self.feed.snapshot(self.session.settings.get('signal_max_age_seconds',2))
                with self._state_lock:
                    if not self.running:break
                    self.last_snapshot=snapshot
                    self._real_cycle(snapshot)
            except Exception as error:
                self.messages.put(('engine_error',False,str(error)[:300]))
                stop_event.set()
                try:self.audit.write('engine','真实计算已暂停，等待核对',level='ERROR',error_type=type(error).__name__,message_text=str(error)[:300])
                except Exception:pass

    def _real_cycle(self,snapshot):
        self.audit_market_state(snapshot)
        self.session.ingest_market(snapshot)
        if not self.execution_busy:
            self.settle_expired_real_positions(snapshot)
            if any(pos.get('end') is not None and snapshot['now_ms']>=float(pos['end'])*1000 for pos in self.actual_positions.values()):return
        if not self.execution_busy:
            if self.pending_retry_sell:
                rs = self.pending_retry_sell
                if rs["side"] not in self.actual_positions or (rs.get("end") and snapshot["now_ms"] / 1000.0 >= float(rs["end"]) - 2.0):
                    self.pending_retry_sell = None
                elif snapshot["now_ms"] >= rs["next_try_ms"]:
                    self.pending_retry_sell = None
                    self.dispatch_real_event({"kind": "sell", "side": rs["side"]}, {"id": rs["round_id"], "market_id": rs["market_id"], "end": rs["end"]})
                    return
                elif snapshot['now_ms']<rs['next_try_ms']:return
            started=time.perf_counter_ns()
            previous_second=self.session.last_strategy_second
            events=self.session.update(snapshot)
            pending=self.session.pending
            if pending and pending['due_ms']<=snapshot['now_ms']:
                events.extend(self.session.execute_pending(snapshot))
            if previous_second!=self.session.last_strategy_second or events:
                elapsed_us=(time.perf_counter_ns()-started)//1000
                metrics=self._decision_metrics
                metrics['count']+=1;metrics['sum_us']+=elapsed_us;metrics['max_us']=max(metrics['max_us'],elapsed_us)
            if time.monotonic()-self._decision_metrics['last_log']>=30 or events:
                metrics=self._decision_metrics
                self.audit.write('decision_timing','真实策略计算耗时',strategy=self.session.profile['name'],snapshot_id=snapshot.get('_snapshot_id'),
                                 market_ms=snapshot['now_ms'],count=metrics['count'],
                                 mean_us=metrics['sum_us']/max(1,metrics['count']),max_us=metrics['max_us'])
                self._decision_metrics={'count':0,'sum_us':0,'max_us':0,'last_log':time.monotonic()}
            for event in events:
                event_kind=event.get("kind") or event.get("event")
                event_details={key:value for key,value in event.items() if key not in ("text","time","kind")}
                self.add_log(event['text'] if event_kind=='risk_status' else "信号："+event["text"],
                             category='risk_status' if event_kind=='risk_status' else 'strategy',
                             level='WARNING' if event_kind=='risk_status' and event.get('blocked') else 'INFO',
                             event_kind=event_kind, event_data=event_details)
<<<<<<< HEAD
                if event_kind in ("buy","limit_buy") and self.actual_positions:
                    self.add_log("存在未平真实持仓，暂跳过新买入", level="WARNING", category="execution")
                    if self.session: self.session.position=None; self.session.pending=None; self.session.resting_order=None
                    continue
                if event_kind in ("buy","limit_buy","sell","flip"):
=======
                if event_kind=="buy" and self.actual_positions:
                    self.add_log("存在未平真实持仓，暂跳过新买入", level="WARNING", category="execution")
                    if self.session: self.session.position=None; self.session.pending=None
                    continue
                if event_kind in ("buy","sell","flip"):
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
                    self.dispatch_real_event(event,snapshot["round"]);break
                if event_kind=="settlement" and self.actual_positions:
                    self.settle_expired_real_positions(snapshot, settlement_event=event)
        if not self.execution_busy:self.settle_expired_real_positions(snapshot)

    def tick(self):
        try:self._tick_body()
        except Exception as error:
            key=(type(error).__name__,str(error)[:200])
            if key!=self._last_display_error:
                self._last_display_error=key
                try:self.add_log('真实界面刷新异常，后台状态保留：%s：%s'%key,level='WARNING',category='display')
                except Exception:pass
        finally:
            if not self._closing.is_set():
                self.parent.after(250,self.tick)

    def _tick_body(self):
        try:
            for _ in range(100):self.handle_message(*self.messages.get_nowait())
        except queue.Empty:pass
        if (self.connected and self.client and not self.execution_busy and not self._settlement_busy
                and not self._balance_refresh_busy and time.monotonic() - self._last_balance_refresh_at >= 60.0):
            self._last_balance_refresh_at = time.monotonic()
            self._balance_refresh_busy = True
            v = self._account_version
            c = self.client
            self.worker('balance_refresh', lambda v=v, c=c: (v, c.builder.balance_of('USDT', c.predict_account)/WEI))
        if self.running and self.feed and self.session:
            snapshot=self.last_snapshot
            if snapshot is None:
                return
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
            budget = self.session.entry_status
            if ready and budget:
                self.status.set(('额度不足 · 暂停新买入｜' if budget['blocked'] else '运行中｜')+budget['text'])
            if self.execution_busy:
                self.status.set('真实订单处理中 · 已等待 %.1f秒；确认完成前不重复下单' %
                                max(0,time.monotonic()-getattr(self,'_execution_started_at',time.monotonic())))
            elif self._settlement_busy:
                self.status.set('到期结算核对中 · 行情继续更新，确认前不重复买入')
            if round_info:
                remain=max(0,round_info["end"]-snapshot["now_ms"]/1000)
                self.account_text.set((self.account_text.get().split("\n当前局",1)[0])+"\n当前局 %02d:%02d｜参考 %s｜真实仓位 %d"%
                    (remain//60,remain%60,"—" if not ref else "%.2f"%ref["price"],len(self.actual_positions)))

    def settle_expired_real_positions(self, snapshot, settlement_event=None):
        # Never perform HTTP under the strategy/state lock. One lookup at a time.
        if self._settlement_busy or not self.client:return
        now_ms=snapshot['now_ms']
        for side,pos in list(self.actual_positions.items()):
            if pos.get('end') is None or now_ms<float(pos['end'])*1000:continue
            if now_ms-pos.get('_resolution_check_ms',0)<1500:continue
            pos['_resolution_check_ms']=now_ms
            mid=pos.get('market_id')
            if mid is None:
                self.add_log('真实结算待核对：仓位缺少市场编号',level='ERROR',category='reconciliation');continue
            client=self.client
            self._settlement_busy=True
            def lookup(s=side,p=pos,c=client,m=mid):
                return s,p,c,c.request('GET','/markets/%s'%int(m))['data']
            try:self.worker('settlement',lookup)
            except Exception:
                self._settlement_busy=False
                raise
            return

    def _apply_official_settlement(self, side, pos, client, market):
        # Caller holds state lock; position identity was verified before applying.
        if str(market.get('status','')).upper()!='RESOLVED':return
        yes=next((o for o in market.get('outcomes',[]) if int(o.get('indexSet',0))==1),None)
        payouts=resolved_payout_factors(market)
        if yes is None or payouts is None:return
        yes_up=str(yes.get('name','')).lower() in ('up','涨','上涨')
        own_index=1 if (side=='up')==yes_up else 2
        proceeds=float(pos['shares'])*payouts[own_index-1]
        self.audit.write('settlement_receipt','官方完整兑付向量已核对',market_id=pos['market_id'],condition_id=market.get('conditionId'),
                         payout_factors=list(payouts),own_index=own_index,net_shares=float(pos['shares']),
                         returned_usdt=proceeds,cost_usdt=float(pos['cost']),source='RESOLVED_OUTCOME_STATUSES')
        pnl=proceeds-float(pos['cost'])
        daily=self.ledger.add_pnl(pnl)
        self.actual_positions.pop(side,None)
        if self.session and self.session.position and self.session.position.get('round_id')==pos.get('round_id'):
            self.session.position=None;self.session.pending=None
        if self.pending_retry_sell and self.pending_retry_sell.get('side')==side:self.pending_retry_sell=None
        self._account_version+=1
        self.update_risk_text()
        self.add_log('交易所已确认结算：%s，兑付应收%.4fU，净盈亏%+.4fU，今日%+.4fU；可用余额另按账户核对'%('涨' if side=='up' else '跌',proceeds,pnl,daily),category='execution')
        version=self._account_version
<<<<<<< HEAD
=======
        self._last_balance_refresh_at = time.monotonic()
        self._balance_refresh_busy = True
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档)
        self.worker('balance_refresh',lambda v=version,c=client:(v,c.builder.balance_of('USDT',c.predict_account)/WEI))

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
        # stop() already schedules the cancellation worker; do not repeat HTTP
        # cancellation on the UI thread or compete with an in-flight order.
        self.audit.write("lifecycle", "真实交易模块已关闭", was_running=was_real)
        self._closing.set()
        if self._execution_lease and not self.execution_busy and not self._cancellation_busy:self._execution_lease.release()


    def real_risk_context(self, round_info=None):
        info = round_info or ((self.last_snapshot or {}).get("round") or {})
        context = self.ledger.risk_snapshot()
        context.update(available_cash=self.remote_balance,
                       round_gross_spent=self.round_spend.get(str(info.get("id", "")), 0.0),
                       market_ready=bool(self.last_snapshot and self.last_snapshot.get("connected")
                                         and self.last_snapshot.get("book") and self.last_snapshot.get("reference")))
        feed = getattr(self,'feed',None)
        if feed:feed.publish_account(context,self.config['slippage_bps'])
        return context


def selftest():
    """Offline safety checks; never reads production credentials."""
    assert PredictRealClient._side_book({"marketId":1,"updateTimestampMs":1,"asks":[[0.6,2]],"bids":[[0.4,3]]},False,2).asks[0][0]==0.6
    assert DEFAULTS["max_order_usdt"] <= DEFAULTS["max_round_usdt"] < DEFAULTS["daily_loss_limit"]
    return True

