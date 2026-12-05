"""
토스증권(Toss) Open API 브로커 어댑터
------------------------------------
공식 스펙(openapi.json v1.2.28, 2026-11-06 확인) 기준.
- Base: https://openapi.tossinvest.com (REST only)
- 인증: POST /oauth2/token  (form-urlencoded: grant_type=client_credentials, client_id, client_secret)
        → access_token (새로 발급하면 이전 토큰은 즉시 무효화되므로 반드시 캐싱해서 재사용)
- 계좌: GET /api/v1/accounts → accountSeq (계좌·자산·주문 호출에는 X-Tossinvest-Account 헤더 필요)
- 보유: GET /api/v1/holdings / 시세: GET /api/v1/prices?symbols= / 매수가능: GET /api/v1/buying-power?currency=USD
- 주문: POST /api/v1/orders (clientOrderId 멱등키 10분)
- 체결: GET /api/v1/orders/{orderId} → status + execution.filledQuantity
- 소수점: 매수는 orderType=MARKET + orderAmount(금액, USD) / 매도는 MARKET + 소수점 quantity
- 주의: 토스증권에는 **모의투자 환경이 없다.** 모든 주문이 실계좌로 나간다.
"""

import math
import threading
import time
import uuid
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import requests

import database as db
from brokers.base import BrokerBase, BrokerError, OrderUncertain

BASE_URL = "https://openapi.tossinvest.com"
TOKEN_PATH = "/oauth2/token"
ACCOUNTS_PATH = "/api/v1/accounts"
HOLDINGS_PATH = "/api/v1/holdings"
PRICES_PATH = "/api/v1/prices"
BUYING_POWER_PATH = "/api/v1/buying-power"
ORDERS_PATH = "/api/v1/orders"

# 주문 상태 → 봇 내부 상태
STATUS_MAP = {
    "FILLED": "FILLED",
    "PARTIALLY_FILLED": "PARTIALLY_FILLED",
    "PARTIAL_FILLED": "PARTIALLY_FILLED",
    "PENDING": "PENDING",
    "PENDING_CANCEL": "PENDING",
    "PENDING_REPLACE": "PENDING",
    "CANCELED": "CANCELED",
    "CANCELLED": "CANCELED",
    "REJECTED": "REJECTED",
    "REPLACED": "REPLACED",
    "CANCEL_REJECTED": "CANCELED",
    "REPLACE_REJECTED": "PENDING",
}

# 같은 순간에 여러 스레드(봇 데몬+대시보드)가 토큰을 재발급하면 서로의 토큰을 무효화한다.
_TOKEN_LOCK = threading.Lock()

# 토큰 갱신 여유(v1.9.2) — 발급 응답의 expires_in 이 짧으면(테스트 서버·정책 변경) 고정 10분
# 기준으로는 '항상 만료'로 판정돼 호출마다 재발급 → 이전 토큰 무효화 → 401 연쇄가 났다.
TOKEN_REFRESH_MIN_SECONDS = 60
TOKEN_REFRESH_MAX_SECONDS = 600
# 429 Retry-After 를 그대로 믿고 오래 자면 사이클이 멈추므로 상한을 둔다.
RETRY_AFTER_MAX_SECONDS = 5.0
# 주문(POST) 응답 중 '접수됐을 수도 있는' 4xx — 멱등키 중복(409)·요청 타임아웃(408)·
# Too Early(425) 는 '처리되지 않음'으로 단정할 수 없다.
AMBIGUOUS_MUTATING_CODES = (408, 409, 425)


def _refresh_margin(ttl_seconds):
    """만료 몇 초 전에 갱신할지 — TTL 의 20%(60초~600초)."""
    ttl = db.finite_or_none(ttl_seconds)
    if not ttl or ttl <= 0:
        return TOKEN_REFRESH_MAX_SECONDS
    return max(TOKEN_REFRESH_MIN_SECONDS, min(TOKEN_REFRESH_MAX_SECONDS, ttl * 0.2))


def _raise_chained(exc, cause):
    """예외를 원인 예외와 연결해 던진다(v2.3 · 실패 원인 보존).

    예전에는 마지막 통신 실패(last_exc)를 만들어 두고도 연결하지 않아, 최종 메시지
    만 보이는 바람에 원인(타임아웃·DNS·TLS)이 사라졌다. `raise ... from` 으로 남긴다.
    """
    if cause is not None:
        raise exc from cause
    raise exc


def _retry_after_seconds(res, default):
    """429 Retry-After(초 또는 HTTP 날짜) 를 읽는다. 없거나 이상하면 default."""
    raw = ""
    try:
        raw = str((res.headers or {}).get("Retry-After") or "").strip()
    except Exception:
        return default
    if not raw:
        return default
    try:
        return max(0.0, min(float(raw), RETRY_AFTER_MAX_SECONDS))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(raw)
        delta = (when - datetime.now(when.tzinfo)).total_seconds()
        return max(0.0, min(delta, RETRY_AFTER_MAX_SECONDS))
    except (TypeError, ValueError, OverflowError):
        return default


class TossBroker(BrokerBase):
    name = "TOSS"
    label = "토스증권 (Toss Open API)"
    currency = "USD"
    supports_fractional = True
    is_external = True
    enforce_budget_cap = True

    def __init__(self, client_id=None, client_secret=None, account_seq=None, budget_cap_usd=None,
                 base_url=None):
        # v2.4: 테스트/프리플라이트용 서버 주소는 **인스턴스**에만 둔다. 예전에는 프리플라이트가
        # 모듈 전역 BASE_URL 을 바꿔, 같은 프로세스의 이후 실주문까지 그 주소로 나갈 수 있었다.
        self._base_url = (str(base_url).rstrip("/") if base_url else "")
        self.client_id = client_id if client_id is not None else db.get_setting("toss_client_id", "")
        self.client_secret = (
            client_secret if client_secret is not None else db.get_setting("toss_client_secret", "")
        )
        seq = account_seq if account_seq is not None else db.get_setting("toss_account_seq", "")
        try:
            self.account_seq = int(seq) if str(seq).strip() else None
        except (TypeError, ValueError):
            self.account_seq = None
        self.budget_cap_usd = (
            float(budget_cap_usd) if budget_cap_usd is not None
            else db.get_float_setting("bot_budget_usd", db.DEFAULT_BOT_BUDGET_USD)
        )

    # ------------------------------------------------------------------ util
    @property
    def base_url(self):
        return self._base_url or BASE_URL

    @staticmethod
    def _short(res, limit=300):
        try:
            return str(res.json())[:limit]
        except ValueError:
            return (res.text or "")[:limit]

    def _check_config(self):
        missing = []
        if not self.client_id:
            missing.append("Client ID")
        if not self.client_secret:
            missing.append("Client Secret")
        if missing:
            raise BrokerError("토스증권 설정이 비어 있습니다: " + ", ".join(missing))

    def get_token(self, force=False, stale_token=None):
        """토큰 캐싱. force=True 는 'stale_token 이 만료됐다'는 신호이며,
        다른 스레드가 이미 새 토큰을 받아 두었다면 그것을 재사용한다(연쇄 무효화 방지).

        v1.9.2: 갱신 여유를 발급 TTL 의 20%(60초~600초)로 계산한다. 예전에는 10분 고정이라
        expires_in 이 10분 미만인 응답에서는 토큰이 늘 '만료'로 판정돼 호출마다 재발급했고,
        재발급은 이전 토큰을 즉시 무효화하므로 동시 요청이 401 로 무너졌다.
        """
        self._check_config()
        margin = _refresh_margin(db.get_float_setting("toss_token_ttl", 86400.0))
        with _TOKEN_LOCK:
            token = db.get_setting("toss_token", "")
            exp = db.get_setting("toss_token_exp", "")
            valid = False
            if token and exp:
                try:
                    valid = (datetime.strptime(exp, "%Y-%m-%d %H:%M:%S")
                             > datetime.now() + timedelta(seconds=margin))
                except ValueError:
                    valid = False
            if valid and not force:
                return token
            if valid and force and stale_token is not None and token != stale_token:
                return token      # 다른 스레드가 이미 갱신한 토큰
            return self._issue_token()

    def _issue_token(self):
        try:
            res = requests.post(
                f"{self.base_url}{TOKEN_PATH}",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                timeout=15,
            )
        except requests.RequestException as exc:
            raise BrokerError(f"토스증권 토큰 발급 통신 실패: {exc}")
        if res.status_code != 200:
            raise BrokerError(
                f"토스증권 토큰 발급 실패 (HTTP {res.status_code}). "
                "Client ID/Secret과 '허용 IP 등록' 여부를 확인하세요. "
                f"{self._short(res)}",
                code=str(res.status_code),
            )
        try:
            data = res.json()
        except ValueError:
            raise BrokerError(f"토스증권 토큰 응답이 JSON이 아닙니다: {self._short(res)}")
        if not isinstance(data, dict):
            raise BrokerError(f"토스증권 토큰 응답 형식이 올바르지 않습니다: {self._short(res)}")
        token = data.get("access_token")
        if not token:
            raise BrokerError(f"토스증권 토큰 응답에 access_token이 없습니다: {self._short(res)}")
        ttl = db.finite_or_none(data.get("expires_in")) or 86400.0
        ttl = max(30.0, float(ttl))
        margin = _refresh_margin(ttl)
        exp_dt = datetime.now() + timedelta(seconds=max(ttl - margin, 30.0))
        db.set_settings({
            "toss_token": token,
            "toss_token_exp": exp_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "toss_token_ttl": round(ttl, 1),
        })
        return token

    def _headers(self, account=True, token=None):
        headers = {"Authorization": f"Bearer {token or self.get_token()}",
                   "Accept": "application/json"}
        if account:
            headers["X-Tossinvest-Account"] = str(self._resolve_account_seq())
        return headers

    def _resolve_account_seq(self):
        if self.account_seq:
            return self.account_seq
        data = self._request("GET", ACCOUNTS_PATH, account=False)
        accounts = data.get("result") or []
        if not isinstance(accounts, list):
            raise BrokerError(f"토스증권 계좌 응답 형식이 올바르지 않습니다: {str(accounts)[:160]}")
        accounts = [a for a in accounts if isinstance(a, dict)]
        brokerage = [a for a in accounts if a.get("accountType") == "BROKERAGE"] or accounts
        if not brokerage:
            raise BrokerError("토스증권 계좌를 찾지 못했습니다. 앱에서 계좌 개설 상태를 확인하세요.")
        seq = db.finite_or_none(brokerage[0].get("accountSeq"))
        if seq is None:
            raise BrokerError(f"토스증권 계좌 응답에 accountSeq 가 없습니다: {str(brokerage[0])[:160]}")
        self.account_seq = int(seq)
        db.set_setting("toss_account_seq", self.account_seq)
        return self.account_seq

    def _request(self, method, path, params=None, json_body=None, account=True, retry=2,
                 mutating=False, allow_conflict=False):
        """REST 호출. mutating=True(주문 등 쓰기)면 '결과 불명'과 '거절'을 구분한다.

        - 4xx(429 포함)·인증 실패는 주문이 접수되지 않은 것이 확실 → BrokerError
        - 통신 실패·5xx·408·409(멱등키 중복)·425 는 접수 여부를 알 수 없다 → OrderUncertain
          (재주문 금지)
        멱등키(clientOrderId)는 호출부가 body 에 넣어 재시도에도 같은 값을 유지한다.
        429 는 Retry-After 헤더를 존중한다(최대 5초).
        """
        url = f"{self.base_url}{path}"
        last = ""
        last_exc = None
        last_status = None         # v2.3: 마지막 5xx HTTP 상태(재대조에 쓰는 단서)
        ambiguous = False          # 처리됐을 수도 있는 응답을 한 번이라도 받았는가
        for attempt in range(retry + 1):
            try:
                tok = self.get_token()
                res = requests.request(
                    method, url, headers=self._headers(account=account, token=tok),
                    params=params, json=json_body, timeout=20,
                )
            except BrokerError:
                raise                       # 인증/설정 오류는 그대로 알린다
            except requests.RequestException as exc:
                last = f"통신 실패: {exc}"
                last_exc = exc
                if mutating:
                    ambiguous = True        # 서버에 도달했을 수 있다
                if attempt < retry:
                    time.sleep(0.4 * (attempt + 1))
                continue
            if res.status_code == 200:
                try:
                    data = res.json()
                except ValueError:
                    if mutating:
                        raise OrderUncertain(
                            f"토스증권 주문 응답이 JSON이 아닙니다(접수 여부 불명): "
                            f"{(res.text or '')[:200]}")
                    raise BrokerError(f"토스증권 응답이 JSON이 아닙니다: {(res.text or '')[:200]}")
                if not isinstance(data, dict):
                    msg = (f"토스증권 응답 형식이 올바르지 않습니다({type(data).__name__}): "
                           f"{str(data)[:160]}")
                    if mutating:
                        raise OrderUncertain(msg + " — 접수 여부 불명")
                    raise BrokerError(msg)
                return data
            if res.status_code == 401 and attempt == 0:
                last = "인증 오류(401) — 토큰을 재발급합니다"
                self.get_token(force=True, stale_token=tok)
                continue
            if res.status_code == 401:
                # 재발급 후에도 401 → 설정(허용 IP·키)·권한 문제. 빈 메시지로 끝나지 않게 한다.
                last = "인증 오류(401) — Client ID/Secret·허용 IP 등록을 확인하세요"
                last_exc = BrokerError(last, code="401")
                break
            if res.status_code == 429:
                last = "호출 한도 초과(429)"
                # 429 는 처리되지 않았지만, 앞서 5xx/통신실패가 있었다면 그 시도는 여전히 불명이다.
                if attempt < retry:
                    time.sleep(_retry_after_seconds(res, 0.5 * (attempt + 1)))
                continue
            if res.status_code >= 500:
                last = f"서버 오류(HTTP {res.status_code})"
                last_status = res.status_code
                last_exc = BrokerError(last, code=str(res.status_code))
                if mutating:
                    ambiguous = True        # 서버가 처리했을 수 있다
                if attempt < retry:
                    time.sleep(0.35 * (attempt + 1))
                continue
            if (mutating and res.status_code in AMBIGUOUS_MUTATING_CODES
                    and not (allow_conflict and res.status_code == 409)):
                # 멱등키 중복(409) 등 — '거절'이 아니라 '이전 시도가 접수됐을 수 있음'이다.
                # (취소 호출은 allow_conflict=True 로 409 를 '취소 불가'로 명확히 본다)
                raise OrderUncertain(
                    f"토스증권 주문 응답이 모호합니다(HTTP {res.status_code}) — 접수 여부 불명: "
                    f"{self._short(res)}", code=str(res.status_code),
                    raw={"http_status": res.status_code},
                )
            try:
                err = res.json().get("error", {})
            except (ValueError, AttributeError):
                err = {}
            if not isinstance(err, dict):
                err = {}
            code = err.get("code") or str(res.status_code)
            msg = err.get("message") or self._short(res)
            # 5xx 를 제외한 4xx 는 주문이 처리되지 않았다고 볼 수 있다.
            raw = dict(err)
            raw["http_status"] = res.status_code     # 404/409 판단용(취소 경합)
            raise BrokerError(f"토스증권 오류 [{code}] {msg}", code=code, raw=raw)
        if mutating and ambiguous:
            raw = {"last_error": last}
            if last_status is not None:
                raw["http_status"] = last_status
            # v2.3(ECC): 마지막 실패 원인을 그대로 연결힜다(통신 실패 디버깅·재대조 단서).
            _raise_chained(
                OrderUncertain(
                    f"토스증권 주문 결과 불명 — {last}. 중복 주문 금지를 위해 상태 조회로만 확인합니다.",
                    code="UNKNOWN", raw=raw,
                ),
                last_exc,
            )
        _raise_chained(BrokerError(f"토스증권 요청 실패: {last}"), last_exc)

    # ------------------------------------------------------------------ 조회
    def test_connection(self):
        try:
            self._check_config()
            token = self.get_token(force=True)
            seq = self._resolve_account_seq()
            price = self.get_price("AAPL")
            balance = self.get_balance()
            detail = {
                "account_seq": seq,
                "token": db.mask_secret(token, 6),
                "AAPL_price": price,
                "cash_buying_power_usd": balance.get("buying_power_usd"),
            }
            msg = f"토스증권 연결 성공 · 계좌 seq {seq} · AAPL ${price:,.2f}"
            if balance.get("buying_power_usd") is not None:
                msg += f" · 계좌 매수가능 ${balance['buying_power_usd']:,.2f} (봇 예산 ${self.budget_cap_usd:,.2f}만 사용)"
            return True, msg, detail
        except BrokerError as exc:
            return False, exc.message, {"error": exc.message}

    def get_price(self, symbol):
        data = self._request("GET", PRICES_PATH, params={"symbols": symbol.upper()}, account=False)
        items = data.get("result") or []
        if not isinstance(items, list):
            raise BrokerError(f"{symbol} 시세 응답 형식이 올바르지 않습니다: {str(items)[:160]}")
        for it in items:
            if not isinstance(it, dict):
                continue
            if str(it.get("symbol", "")).upper() == symbol.upper():
                price = db.finite_or_none(it.get("lastPrice"))
                if price is not None and price > 0:
                    return float(price)
        raise BrokerError(f"{symbol} 시세 응답에 현재가가 없습니다: {items}")

    def get_prices(self, symbols):
        if not symbols:
            return {}
        data = self._request("GET", PRICES_PATH, params={"symbols": ",".join(s.upper() for s in symbols)},
                            account=False)
        out = {}
        for it in data.get("result") or []:
            if not isinstance(it, dict):
                continue
            price = db.finite_or_none(it.get("lastPrice"))
            if price is None or price <= 0:
                continue
            symbol = str(it.get("symbol") or "").upper()
            if symbol:
                out[symbol] = float(price)
        return out

    def get_balance(self):
        data = self._request("GET", BUYING_POWER_PATH, params={"currency": "USD"})
        result = data.get("result") or {}
        if not isinstance(result, dict):
            result = {}
        bp = db.finite_or_none(result.get("cashBuyingPower"))
        if bp is not None and bp < 0:
            bp = None
        return {"cash_usd": bp, "buying_power_usd": bp, "raw": result}

    def get_positions(self):
        """계좌의 실제 보유종목(읽기 전용). 봇은 이 목록으로 매도하지 않는다."""
        data = self._request("GET", HOLDINGS_PATH)
        result = data.get("result") or {}
        rows = []
        for it in (result.get("items") if isinstance(result, dict) else None) or []:
            if not isinstance(it, dict):
                continue
            if (it.get("currency") or "").upper() != "USD":
                continue  # 미국 주식만
            qty = _f(it.get("quantity"))
            if qty <= 0:
                continue
            mv = it.get("marketValue")
            if isinstance(mv, dict):
                mv = mv.get("amount") or mv.get("usd") or mv.get("krw")
            rows.append({
                "symbol": str(it.get("symbol", "")).upper(),
                "name": it.get("name") or it.get("symbol"),
                "qty": qty,
                "avg_price": _f(it.get("averagePurchasePrice")),
                "last_price": _f(it.get("lastPrice")),
                "market_value": _f(mv),
                "currency": "USD",
            })
        return rows

    # ------------------------------------------------------------------ 주문
    def validate_order(self, symbol, side, qty, price=None, order_type="LIMIT"):
        if side not in ("BUY", "SELL"):
            raise BrokerError("주문 구분은 BUY 또는 SELL 이어야 합니다.")
        qty_f = db.finite_or_none(qty)
        if qty_f is None:
            raise BrokerError("주문 수량이 숫자가 아닙니다(NaN/∞ 포함).")
        if qty_f <= 0:
            raise BrokerError("주문 수량은 0보다 커야 합니다.")
        is_fractional = abs(qty_f - round(qty_f)) > 1e-9
        if price is not None:
            price_f = db.finite_or_none(price)
            if price_f is None:
                raise BrokerError("주문 가격이 숫자가 아닙니다(NaN/∞ 포함).")
            if price_f <= 0:
                raise BrokerError("토스증권 지정가 주문 가격은 0보다 커야 합니다.")
            price = price_f
        if is_fractional and side == "SELL" and order_type != "MARKET":
            raise BrokerError("토스증권 소수점 매도는 시장가(MARKET)만 지원합니다.")
        if is_fractional and side == "BUY" and order_type == "LIMIT":
            raise BrokerError(
                "토스증권 소수점 매수는 시장가(MARKET)+금액(orderAmount) 방식만 지원합니다. "
                "지정가로 사려면 1주 이상 정수 수량으로 주문하세요."
            )
        if order_type == "LIMIT" and (price is None or float(price) <= 0):
            raise BrokerError("지정가 주문에는 0보다 큰 주문 가격이 필요합니다.")
        if side != "BUY" and order_type not in ("LIMIT", "MARKET"):
            raise BrokerError("주문 유형은 LIMIT 또는 MARKET 이어야 합니다.")
        if side == "BUY" and is_fractional and price is not None:
            # 소수점(금액) 매수 최소 주문금액 $1, 반올림 후 0원이 되지 않게 검증
            amount = round(qty_f * float(price), 2)
            if amount < 1.0:
                raise BrokerError(f"토스증권 소수점 매수 최소 금액은 $1.00 입니다 (요청 ${amount:.2f}).")
        return True

    def build_order_body(self, symbol, side, qty, price=None, order_type="LIMIT",
                         client_order_id=None):
        qty_f = float(qty)
        is_fractional = abs(qty_f - round(qty_f)) > 1e-9
        body = {
            "clientOrderId": client_order_id or f"qb{uuid.uuid4().hex[:20]}",
            "symbol": symbol.upper(),
            "side": side,
            "orderType": order_type,
            "timeInForce": "DAY",
        }
        if side == "BUY" and is_fractional:
            # 소수점 매수 = 금액 지정 시장가 (최소 $1, 소수점 2자리)
            body["orderType"] = "MARKET"
            amount = round(qty_f * float(price), 2)
            if amount < 1.0:
                amount = 1.00    # 잔돈 반올림으로 $1 미만이 되면 최소 주문금액으로 올린다
            body["orderAmount"] = f"{amount:.2f}"
        elif order_type == "MARKET":
            body["quantity"] = _qty_str(qty_f)
        else:
            body["quantity"] = _qty_str(qty_f)
            body["price"] = _tick_price(price)
        return body

    def place_order(self, symbol, side, qty, price=None, order_type="LIMIT",
                    client_order_id=None, dry_run=True, apply_in_broker=True):
        self._check_config()
        if price is None:
            price = self.get_price(symbol)
        price = float(price)
        # 소수점 매수는 지정가가 불가능하므로 시장가(금액) 주문으로 자동 전환한다(공식 스펙).
        if (side == "BUY" and abs(float(qty) - round(float(qty))) > 1e-9
                and order_type == "LIMIT"):
            order_type = "MARKET"
        self.validate_order(symbol, side, qty, price, order_type)
        # 멱등키는 주문 1건에 한 번만 생성해 재시도에도 같은 값을 쓴다(중복 주문 방지).
        client_order_id = client_order_id or f"qb{uuid.uuid4().hex[:20]}"
        body = self.build_order_body(symbol, side, qty, price, order_type, client_order_id)
        qty_f = float(qty)
        est = round(qty_f * price, 2)
        request = {"broker": "TOSS", "url": f"{self.base_url}{ORDERS_PATH}", "body": body}

        if dry_run:
            return {
                "ok": True, "order_id": None, "client_order_id": body["clientOrderId"],
                "status": "DRY_RUN", "filled_qty": 0.0, "avg_fill_price": None,
                "message": (
                    f"[드라이런] 토스증권 {side} {symbol.upper()} {qty_f:g}주 "
                    f"({'시장가' if body['orderType'] == 'MARKET' else f'지정가 ${price:,.2f}'}) "
                    f"예상 ${est:,.2f} — 전송 안 함"
                ),
                "dry_run": True, "request": request, "raw": {},
            }

        data = self._request("POST", ORDERS_PATH, json_body=body, mutating=True)
        result = data.get("result") or {}
        if not isinstance(result, dict):
            raise OrderUncertain(
                f"토스증권 주문 응답 형식이 올바르지 않습니다(접수 여부 불명): {str(data)[:200]}")
        order_id = result.get("orderId")
        if not order_id:
            raise OrderUncertain(
                f"토스증권 주문 응답에 orderId가 없습니다(접수 여부 불명): {data}")
        return {
            "ok": True, "order_id": order_id, "client_order_id": result.get("clientOrderId"),
            "status": "SENT", "filled_qty": 0.0, "avg_fill_price": None,
            "message": f"토스증권 주문 접수 완료 (orderId {order_id}) — 체결은 별도 조회 필요",
            "dry_run": False, "request": request, "raw": data,
        }

    def get_order_status(self, order_id, symbol=None, exchange=None):
        """주문 상태 조회. 엔진이 symbol 을 함께 넘겨도 안전하도록 인자를 받아 둔다."""
        data = self._request("GET", f"{ORDERS_PATH}/{order_id}")
        result = data.get("result") or {}
        if not isinstance(result, dict):
            raise BrokerError(f"토스증권 주문 조회 응답 형식이 올바르지 않습니다: {str(data)[:160]}")
        status_raw = (result.get("status") or "").upper()
        status = STATUS_MAP.get(status_raw, status_raw or "PENDING")
        execution = result.get("execution") or {}
        filled = _f(execution.get("filledQuantity"))
        avg = execution.get("averageFilledPrice")
        return {
            "status": status,
            "status_raw": status_raw,
            "filled_qty": filled,
            "avg_fill_price": _f(avg) if avg not in (None, "") else None,
            "raw": result,
        }

    def cancel_order(self, order_id, symbol=None, qty=None, exchange=None):
        """미체결 주문 취소 (POST /api/v1/orders/{orderId}/cancel, v1.7).

        취소 요청이 접수되면 Toss 는 **취소 주문번호**를 새로 돌려준다. 원주문의 최종
        상태는 다음 상태 조회에서 CANCELED 로 확정되므로, 호출부는 결과를 곧바로
        '취소 완료'로 단정하지 말고 상태를 재확인해야 한다.
        부분체결된 주문을 취소하면 잔량만 취소되고 체결분은 그대로 남는다.
        """
        self._check_config()
        if not order_id:
            raise BrokerError("취소할 주문번호(orderId)가 없습니다.")
        path = f"{ORDERS_PATH}/{order_id}/cancel"
        try:
            data = self._request("POST", path, json_body={}, mutating=True, allow_conflict=True)
        except OrderUncertain as exc:
            # 취소가 접수됐는지 모호 — 다음 사이클 상태 조회로 확정한다(중복 주문 위험은 없음).
            return {"ok": False, "uncertain": True, "status": "CANCEL_UNKNOWN",
                    "canceled_qty": 0.0, "message": f"취소 결과 불명: {exc}", "raw": {}}
        except BrokerError as exc:
            # 404(없는 주문)·409(이미 체결/취소) — 취소할 것이 남아 있지 않을 수 있다.
            # '실패'로 단정하지 않고 호출부가 상태를 다시 확인하도록 알린다.
            http_status = 0
            try:
                http_status = int((exc.raw or {}).get("http_status") or 0)
            except (TypeError, ValueError, AttributeError):
                http_status = 0
            if str(exc.code) in ("404", "409") or http_status in (404, 409):
                return {"ok": False, "uncertain": False, "already_done": True,
                        "status": "NOT_CANCELABLE", "canceled_qty": 0.0,
                        "message": f"취소 불가(이미 체결/취소됨): {exc.message}", "raw": {}}
            raise
        result = data.get("result") or {}
        status_raw = (result.get("status") or "").upper()
        return {
            "ok": True, "uncertain": False,
            "status": "CANCELED" if status_raw in ("", "CANCELED") else "CANCEL_REQUESTED",
            "status_raw": status_raw,
            "cancel_order_id": result.get("orderId"),
            "canceled_qty": float(qty or 0.0),
            "message": (f"토스증권 취소 접수 (원주문 {order_id} → 취소주문 "
                        f"{result.get('orderId')}) — 다음 조회에서 최종 상태 확인"),
            "raw": result,
        }


def _f(value, default=0.0):
    try:
        if value in (None, ""):
            return default
        v = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _qty_str(qty_f):
    """수량 문자열. 소수점 6자리까지만 허용(스펙)."""
    if abs(qty_f - round(qty_f)) < 1e-9:
        return str(int(round(qty_f)))
    return f"{qty_f:.6f}".rstrip("0").rstrip(".")


def _tick_price(price):
    """미국 주식 호가 단위: $1 이상은 0.01, $1 미만은 0.0001."""
    p = float(price)
    if p >= 1:
        return f"{round(p, 2):.2f}".rstrip("0").rstrip(".")
    return f"{round(p, 4):.4f}".rstrip("0").rstrip(".")
