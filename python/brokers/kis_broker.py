"""
한국투자증권(KIS) Open API 브로커 어댑터
---------------------------------------
- 실전 도메인: https://openapi.koreainvestment.com:9443
- 모의 도메인: https://openapivts.koreainvestment.com:29443
- 토큰: POST /oauth2/tokenP (24시간) → settings 테이블에 캐싱
- 해외 현재가: /uapi/overseas-price/v1/quotations/price (HHDFS00000300)
- 해외 잔고: /uapi/overseas-stock/v1/trading/inquire-balance (TTTS3012R / VTTS3012R)
- 해외 주문: /uapi/overseas-stock/v1/trading/order (TTTT1002U/1006U, 모의 VTTT1002U/1001U)
- 중요 제약: 해외주식 주문은 **1주 정수 단위 + 지정가(ORD_DVSN='00')만** 지원.
  소수점 수량은 주문 전에 명확히 차단하고, 1주 가격 > 예수금인 경우도 사전에 막는다.
"""

import json
import math
import threading
import time
from datetime import datetime, timedelta

import requests

import database as db
from brokers.base import BrokerBase, BrokerError, OrderUncertain

REAL_BASE = "https://openapi.koreainvestment.com:9443"
PAPER_BASE = "https://openapivts.koreainvestment.com:29443"

BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
PSAMOUNT_PATH = "/uapi/overseas-stock/v1/trading/inquire-psamount"
ORDER_PATH = "/uapi/overseas-stock/v1/trading/order"
RVSE_CNCL_PATH = "/uapi/overseas-stock/v1/trading/order-rvsecncl"   # v1.7 정정/취소
CCNL_PATH = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
PRICE_PATH = "/uapi/overseas-price/v1/quotations/price"

# 주문용 거래소 코드
ORDER_EXCHANGES = ("NASD", "NYSE", "AMEX")
# 시세용 거래소 코드(3자리)
EXCD_MAP = {"NASD": "NAS", "NYSE": "NYS", "AMEX": "AMS"}
ORDER_MAP_BY_EXCD = {v: k for k, v in EXCD_MAP.items()}

# 기본 거래소 매핑 (KRX/ETF 상장 거래소 기준). 필요 시 설정(kis_exchange_map)에서 수정 가능.
DEFAULT_EXCHANGE_MAP = {
    "SPY": "AMEX", "SCHD": "AMEX", "DIA": "AMEX", "VTI": "AMEX", "IVV": "AMEX",
    "QQQ": "NASD", "SOXX": "NASD", "AAPL": "NASD", "NVDA": "NASD", "MSFT": "NASD",
    "AMZN": "NASD", "GOOGL": "NASD", "META": "NASD", "TSLA": "NASD",
}

TR_IDS = {
    ("BUY", "real"): "TTTT1002U",
    ("SELL", "real"): "TTTT1006U",
    ("BUY", "paper"): "VTTT1002U",
    ("SELL", "paper"): "VTTT1001U",
}
# 모의 매도 tr_id 는 자료마다 VTTT1001U / VTTT1006U 로 엇갈린다.
# 서버가 "모의투자 TR이 아니다"로 거부할 때만 한 번 대체 코드로 재시도한다.
ALT_SELL_TR = {"VTTT1001U": "VTTT1006U", "VTTT1006U": "VTTT1001U"}
BALANCE_TR = {"real": "TTTS3012R", "paper": "VTTS3012R"}
PSAMOUNT_TR = {"real": "TTTS3007R", "paper": "VTTS3007R"}
CCNL_TR = {"real": "TTTS3035R", "paper": "VTTS3035R"}
# v1.7 해외주식 정정취소 TR (NASD/NYSE/AMEX 공통)
CANCEL_TR = {"real": "TTTT1004U", "paper": "VTTT1004U"}

# 토큰 발급 동시성 — KIS 는 재발급 시 이전 토큰을 무효화하고 1분 1회 제한이 있다.
_TOKEN_LOCK = threading.Lock()
# KIS 토큰 발급 한도 초과 오류코드(1분당 1회)
TOKEN_RATE_LIMIT_CODES = ("EGW00133", "EGW00134")
# 주문 POST 에서 '접수됐을 수도 있는' 4xx(408 요청 타임아웃·409 중복·425 Too Early)
AMBIGUOUS_MUTATING_CODES = (408, 409, 425)


class KISBroker(BrokerBase):
    name = "KIS"
    label = "한국투자증권 (KIS Open API)"
    currency = "USD"
    supports_fractional = False      # 1주 정수 단위만
    is_external = True
    enforce_budget_cap = True

    def __init__(self, appkey=None, appsecret=None, cano=None, prdt_cd=None, env=None,
                 budget_cap_usd=None, base_url=None):
        self._base_url = (str(base_url).rstrip("/") if base_url else "")
        self.appkey = appkey if appkey is not None else db.get_setting("kis_appkey", "")
        self.appsecret = appsecret if appsecret is not None else db.get_setting("kis_appsecret", "")
        self.cano = cano if cano is not None else db.get_setting("kis_cano", "")
        self.prdt_cd = (prdt_cd if prdt_cd is not None else db.get_setting("kis_prdt_cd", "01")) or "01"
        self.env = (env if env is not None else db.get_setting("kis_env", "paper")) or "paper"
        if self.env not in ("real", "paper"):
            self.env = "paper"
        self.budget_cap_usd = (
            float(budget_cap_usd) if budget_cap_usd is not None
            else db.get_float_setting("bot_budget_usd", db.DEFAULT_BOT_BUDGET_USD)
        )
        self._exchange_cache = self._load_exchange_map()

    # ------------------------------------------------------------------ util
    @property
    def base_url(self):
        # v2.4: 프리플라이트/테스트용 주소는 인스턴스에만 — 모듈 전역을 바꾸면
        # 같은 프로세스의 이후 실주문까지 그 주소로 나간다.
        if getattr(self, "_base_url", ""):
            return self._base_url
        return REAL_BASE if self.env == "real" else PAPER_BASE

    def _load_exchange_map(self):
        raw = db.get_setting("kis_exchange_map", "")
        mapping = dict(DEFAULT_EXCHANGE_MAP)
        if raw:
            try:
                mapping.update({str(k).upper(): str(v).upper() for k, v in json.loads(raw).items()})
            except (ValueError, TypeError):
                pass
        return mapping

    def _save_exchange_map(self):
        db.set_setting("kis_exchange_map", json.dumps(self._exchange_cache, ensure_ascii=False))

    def exchange_of(self, symbol):
        return self._exchange_cache.get(symbol.upper())

    def _token_key(self):
        return f"kis_token_{self.env}", f"kis_token_exp_{self.env}"

    def _headers(self, tr_id, include_auth=True, token=None):
        headers = {
            "content-type": "application/json; charset=utf-8",
            "appkey": self.appkey,
            "appsecret": self.appsecret,
            "tr_id": tr_id,
            "custtype": "P",
        }
        if include_auth:
            headers["authorization"] = f"Bearer {token or self.get_token()}"
        return headers

    def _check_config(self):
        missing = []
        if not self.appkey:
            missing.append("App Key")
        if not self.appsecret:
            missing.append("App Secret")
        if not self.cano:
            missing.append("계좌번호(CANO)")
        if missing:
            raise BrokerError("KIS 설정이 비어 있습니다: " + ", ".join(missing))
        if len(str(self.cano)) < 8:
            raise BrokerError("계좌번호는 앞 8자리(CANO)여야 합니다. 예: 50123456")

    # ------------------------------------------------------------- auth/token
    def get_token(self, force=False, stale_token=None):
        """토큰 캐싱 + 동시성 보호.

        force=True 는 "stale_token 이 401 을 받았으니 재발급"이라는 신호다. 다른 스레드가
        이미 새 토큰을 받아 두었다면 그것을 그대로 쓴다(연쇄 무효화·발급 한도 소진 방지).
        """
        self._check_config()
        key, exp_key = self._token_key()

        def cached(require_minutes=30):
            tok = db.get_setting(key, "")
            exp = db.get_setting(exp_key, "")
            if not tok or not exp:
                return None
            try:
                if datetime.strptime(exp, "%Y-%m-%d %H:%M:%S") > datetime.now() + timedelta(minutes=require_minutes):
                    return tok
            except ValueError:
                return None
            return None

        tok = cached()
        if tok and not force:
            return tok
        with _TOKEN_LOCK:
            tok = cached()
            if tok and not force:
                return tok          # 다른 스레드가 먼저 발급해 둔 토큰
            if force and stale_token is not None:
                newer = db.get_setting(key, "")
                if newer and newer != stale_token:
                    return newer    # 다른 스레드가 이미 갱신함
            return self._issue_token(key, exp_key)

    def _issue_token(self, key, exp_key):
        url = f"{self.base_url}/oauth2/tokenP"
        body = {"grant_type": "client_credentials", "appkey": self.appkey, "appsecret": self.appsecret}
        try:
            res = requests.post(url, data=json.dumps(body), headers={"content-type": "application/json"},
                                timeout=15)
        except requests.RequestException as exc:
            raise BrokerError(f"KIS 토큰 발급 통신 실패: {exc}")
        if res.status_code == 200:
            try:
                if not isinstance(res.json(), dict):
                    raise ValueError("dict 아님")
            except ValueError:
                raise BrokerError(f"KIS 토큰 응답이 JSON이 아닙니다: {self._short(res)}")
        if res.status_code != 200:
            detail = self._short(res)
            cached = db.get_setting(key, "")
            if any(code in detail for code in TOKEN_RATE_LIMIT_CODES) and cached:
                # 발급 한대 초과 → 기존 토큰으로 계속 동작(있다면)
                raise BrokerError(
                    "KIS 토큰 재발급 한도(1분 1회)에 걸렸습니다. 기존 토큰으로 재시도하세요.",
                    code="TOKEN_RATE_LIMIT", raw=detail)
            raise BrokerError(
                f"KIS 토큰 발급 실패 (HTTP {res.status_code}). 앱키/시크릿과 실전·모의 구분을 확인하세요. "
                f"{detail}",
                code=str(res.status_code),
            )
        data = res.json()
        if not isinstance(data, dict):
            raise BrokerError(f"KIS 토큰 응답 형식이 올바르지 않습니다: {self._short(res)}")
        token = data.get("access_token")
        if not token:
            raise BrokerError(f"KIS 토큰 응답에 access_token이 없습니다: {self._short(res)}")
        # access_token_token_expired 는 "2026-11-15 09:30:00" 형식
        exp_raw = data.get("access_token_token_expired", "")
        try:
            exp_dt = datetime.strptime(exp_raw, "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            exp_dt = datetime.now() + timedelta(hours=23)
        db.set_settings({key: token, exp_key: exp_dt.strftime("%Y-%m-%d %H:%M:%S")})
        return token

    def authenticate(self):
        self.get_token(force=False)
        return True

    @staticmethod
    def _short(res, limit=300):
        try:
            return json.dumps(res.json(), ensure_ascii=False)[:limit]
        except ValueError:
            return (res.text or "")[:limit]

    def _get(self, path, tr_id, params, retry=2):
        url = f"{self.base_url}{path}"
        last = None
        for attempt in range(retry + 1):
            try:
                tok = self.get_token()
                res = requests.get(url, headers=self._headers(tr_id, token=tok),
                                   params=params, timeout=15)
            except requests.RequestException as exc:
                last = f"통신 실패: {exc}"
                time.sleep(0.6 * (attempt + 1))
                continue
            if res.status_code == 200:
                try:
                    data = res.json()
                except ValueError:
                    raise BrokerError(f"KIS 조회 응답이 JSON이 아닙니다: {(res.text or '')[:200]}")
                if not isinstance(data, dict):
                    raise BrokerError(f"KIS 조회 응답 형식이 올바르지 않습니다: {str(data)[:160]}")
                if str(data.get("rt_cd", "0")) != "0":
                    raise BrokerError(
                        f"KIS 조회 오류 [{data.get('msg_cd')}] {data.get('msg1')}", raw=data
                    )
                return data
            if res.status_code == 401 and attempt == 0:
                self.get_token(force=True, stale_token=tok)   # 토큰 만료 → 1회 재발급
                continue
            last = f"HTTP {res.status_code} {self._short(res)}"
            if res.status_code == 429:
                time.sleep(1.2 * (attempt + 1))
                continue
        raise BrokerError(f"KIS 조회 실패: {last}")

    def _post(self, path, tr_id, body, retry=1, mutating=False):
        """POST. mutating=True(주문)면 '결과 불명'과 '거절'을 구분한다.

        KIS 주문 API 에는 멱등키가 없으므로 **불명 상태에서 재주문하면 중복 매수**가 된다.
        그래서 주문 POST 는 401(인증 거절 — 확실히 미접수)만 재시도하고,
        타임아웃·5xx 는 즉시 OrderUncertain 으로 올린다.
        """
        url = f"{self.base_url}{path}"
        last = None
        for attempt in range(retry + 1):
            try:
                tok = self.get_token()
                res = requests.post(url, headers=self._headers(tr_id, token=tok),
                                    data=json.dumps(body), timeout=15)
            except requests.RequestException as exc:
                if mutating:
                    raise OrderUncertain(
                        f"KIS 주문 결과 불명(통신 실패) — 중복 주문 금지: {exc}")
                last = f"통신 실패: {exc}"
                break
            try:
                data = res.json()
            except ValueError:
                if mutating and res.status_code >= 500:
                    raise OrderUncertain(
                        f"KIS 주문 결과 불명(HTTP {res.status_code}, 응답 파싱 실패)")
                last = f"HTTP {res.status_code} {(res.text or '')[:200]}"
                break
            if res.status_code == 401 and attempt == 0:
                self.get_token(force=True, stale_token=tok)
                continue
            if res.status_code >= 500:
                if mutating:
                    raise OrderUncertain(
                        f"KIS 주문 결과 불명(HTTP {res.status_code}): {(res.text or '')[:160]}")
                last = f"HTTP {res.status_code} {(res.text or '')[:200]}"
                time.sleep(0.8 * (attempt + 1))
                continue
            if mutating and res.status_code in AMBIGUOUS_MUTATING_CODES:
                # 주문은 멱등키가 없다. 408/409/425 는 '이미 접수됐을 수 있음'이므로
                # 거절로 단정하지 않고 불명으로 올린다(재주문 = 중복 매수 방지).
                raise OrderUncertain(
                    f"KIS 주문 응답이 모호합니다(HTTP {res.status_code}) — 접수 여부 불명: "
                    f"{(res.text or '')[:160]}", code=str(res.status_code),
                    raw={"http_status": res.status_code},
                )
            if res.status_code == 200 or isinstance(data, dict):
                # 주문 거절(rt_cd != 0)도 호출부가 사유를 볼 수 있도록 그대로 돌려준다.
                data["_http_status"] = res.status_code
                return data
            last = f"HTTP {res.status_code} {(res.text or '')[:200]}"
            break
        raise BrokerError(f"KIS 주문 요청 실패: {last}")

    # ------------------------------------------------------------------ 조회
    def test_connection(self):
        try:
            self._check_config()
            token = self.get_token(force=True)
            detail = {"env": self.env, "base_url": self.base_url, "token": db.mask_secret(token, 6)}
            price = self.get_price("AAPL")
            detail["AAPL_price"] = price
            balance = self.get_balance()
            detail.update(balance)
            msg = (
                f"KIS({'실전' if self.env == 'real' else '모의'}) 연결 성공 · AAPL ${price:,.2f}"
            )
            if balance.get("buying_power_usd") is not None:
                msg += f" · 매수가능 ${balance['buying_power_usd']:,.2f}"
            if balance.get("note"):
                msg += f" ({balance['note']})"
            return True, msg, detail
        except BrokerError as exc:
            return False, exc.message, {"error": exc.message}

    def _resolve_exchange(self, symbol, excd_hint=None):
        """티커의 거래소 코드를 찾는다. 모르면 시세 API로 순차 탐색 후 캐시한다."""
        symbol = symbol.upper()
        if excd_hint:
            code = ORDER_MAP_BY_EXCD.get(excd_hint.upper(), excd_hint.upper())
            if code in ORDER_EXCHANGES:
                return code
        known = self.exchange_of(symbol)
        if known:
            return known
        for code in ORDER_EXCHANGES:
            try:
                data = self._get(PRICE_PATH, "HHDFS00000300",
                                 {"AUTH": "", "EXCD": EXCD_MAP[code], "SYMB": symbol})
                out = data.get("output") or {}
                if out.get("last"):
                    self._exchange_cache[symbol] = code
                    self._save_exchange_map()
                    return code
            except BrokerError:
                continue
        raise BrokerError(
            f"{symbol}의 미국 거래소(NASD/NYSE/AMEX)를 확인하지 못했습니다. "
            "설정의 거래소 매핑(kis_exchange_map)에 직접 지정해 주세요."
        )

    def get_price(self, symbol, excd=None):
        code = self._resolve_exchange(symbol, excd)
        data = self._get(PRICE_PATH, "HHDFS00000300",
                         {"AUTH": "", "EXCD": EXCD_MAP[code], "SYMB": symbol.upper()})
        out = data.get("output") or {}
        if not isinstance(out, dict):
            out = {}
        last = out.get("last") or out.get("last_price") or "0"
        price = db.finite_or_none(str(last).replace(",", ""))
        if price is None or price <= 0:
            raise BrokerError(f"{symbol} 시세 응답에 현재가가 없습니다: {out}")
        return price

    def get_balance(self):
        """외화 예수금/매수가능금액. psamount(실전) 우선, 모의는 잔고 응답에서 추출 시도."""
        result = {"cash_usd": None, "buying_power_usd": None, "note": "", "raw": {}}
        try:
            data = self._get(PSAMOUNT_PATH, PSAMOUNT_TR[self.env], {
                "CANO": self.cano, "ACNT_PRDT_CD": self.prdt_cd,
                "OVRS_EXCG_CD": "NASD", "OVRS_ORD_UNPR": "1.0", "ITEM_CD": "AAPL",
            })
            out = data.get("output") or {}
            result["raw"]["psamount"] = out
            for key in ("ovrs_ord_psbl_amt", "ord_psbl_frcr_amt", "frcr_ord_psbl_amt1",
                        "echm_af_ord_psbl_amt"):
                if out.get(key) not in (None, ""):
                    result["buying_power_usd"] = _f(out[key])
                    break
            for key in ("ord_psbl_frcr_amt", "frcr_ord_psbl_amt1"):
                if out.get(key) not in (None, ""):
                    result["cash_usd"] = _f(out[key])
                    break
            if result["cash_usd"] is None:
                result["cash_usd"] = result["buying_power_usd"]
        except BrokerError as exc:
            result["note"] = "매수가능금액 조회 불가(모의투자 미지원): " + exc.message

        if result.get("raw", {}).get("psamount") is None:
            try:
                bal = self._get(BALANCE_PATH, BALANCE_TR[self.env], {
                    "CANO": self.cano, "ACNT_PRDT_CD": self.prdt_cd,
                    "OVRS_EXCG_CD": "NASD", "TR_CRCY_CD": "USD",
                    "CTX_AREA_FK200": "", "CTX_AREA_NK200": "",
                })
                out2 = (bal.get("output2") or [{}])
                out2 = out2[0] if isinstance(out2, list) and out2 else (out2 or {})
                result["raw"]["balance_summary"] = out2
                for key in ("frcr_dncl_amt_2", "frcr_dncl_amt1", "frcr_ord_psbl_amt"):
                    if out2.get(key) not in (None, ""):
                        val = _f(out2[key])
                        result["cash_usd"] = result["cash_usd"] if result["cash_usd"] is not None else val
                        break
            except BrokerError as exc:
                # 잔고 요약(out2)은 부가 정보 — 실패해도 보유·현금 조회는 계속한다.
                result["raw"]["balance_summary_error"] = str(exc)
        if result["buying_power_usd"] is None:
            result["buying_power_usd"] = result["cash_usd"]
        return result

    def get_positions(self):
        """계좌 보유 종목. 거래소를 하나만 지정하면 다른 거래소(AMEX/NYSE) 종목이
        누락되므로 NASD·NYSE·AMEX 를 모두 순회해 합친다(중복은 심볼 기준 병합)."""
        merged = {}
        errors = []
        for excg in ORDER_EXCHANGES:
            fk, nk = "", ""
            try:
                for _ in range(5):  # 연속조회 최대 5페이지
                    data = self._get(BALANCE_PATH, BALANCE_TR[self.env], {
                        "CANO": self.cano, "ACNT_PRDT_CD": self.prdt_cd,
                        "OVRS_EXCG_CD": excg, "TR_CRCY_CD": "USD",
                        "CTX_AREA_FK200": fk, "CTX_AREA_NK200": nk,
                    })
                    for item in data.get("output1") or []:
                        qty = _f(item.get("ovrs_cblc_qty"))
                        if qty <= 0:
                            continue
                        sym = (item.get("ovrs_pdno") or "").upper()
                        if not sym:
                            continue
                        merged[sym] = {
                            "symbol": sym,
                            "name": item.get("ovrs_item_name") or sym,
                            "qty": qty,
                            "avg_price": _f(item.get("pchs_avg_pric")),
                            "last_price": _f(item.get("now_pric2")),
                            "market_value": _f(item.get("ovrs_stck_evlu_amt")),
                            "currency": "USD",
                            "exchange": item.get("ovrs_excg_cd") or excg,
                        }
                    fk = data.get("ctx_area_fk200") or ""
                    nk = data.get("ctx_area_nk200") or ""
                    if not (fk or nk):
                        break
            except BrokerError as exc:
                errors.append(f"{excg}: {exc.message}")
        if errors and not merged:
            raise BrokerError("KIS 잔고 조회 실패 — " + " / ".join(errors))
        return list(merged.values())

    # ------------------------------------------------------------------ 주문
    def validate_order(self, symbol, side, qty, price=None, order_type="LIMIT"):
        if side not in ("BUY", "SELL"):
            raise BrokerError("주문 구분은 BUY 또는 SELL 이어야 합니다.")
        qty_f = db.finite_or_none(qty)
        if qty_f is None:
            raise BrokerError("주문 수량이 숫자가 아닙니다(NaN/∞ 포함).")
        if qty_f <= 0:
            raise BrokerError("주문 수량은 0보다 커야 합니다.")
        if abs(qty_f - round(qty_f)) > 1e-9:
            raise BrokerError(
                "한국투자증권 해외주식 주문은 1주 정수 단위만 가능합니다(소수점 미지원). "
                f"요청 수량 {qty_f}주 → 1주 이상 정수로 주문하거나, 소수점 매매는 토스증권 또는 내장 모의 모드를 사용하세요."
            )
        if order_type != "LIMIT":
            raise BrokerError("KIS 해외주식 주문은 지정가(LIMIT)만 지원합니다. (모의투자도 지정가만 가능)")
        price_f = db.finite_or_none(price)
        if price_f is None or price_f <= 0:
            raise BrokerError("지정가 주문에는 0보다 큰 주문 가격이 필요합니다(NaN/∞ 불가).")
        return True

    def build_order_body(self, symbol, side, qty, price, exchange):
        return {
            "CANO": str(self.cano),
            "ACNT_PRDT_CD": str(self.prdt_cd),
            "OVRS_EXCG_CD": exchange,
            "PDNO": symbol.upper(),
            "ORD_QTY": str(int(round(float(qty)))),
            "OVRS_ORD_UNPR": f"{float(price):.2f}",
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": "00",
        }

    def place_order(self, symbol, side, qty, price=None, order_type="LIMIT",
                    client_order_id=None, dry_run=True, exchange=None, apply_in_broker=True):
        self._check_config()
        self.validate_order(symbol, side, qty, price, order_type)
        excg = self._resolve_exchange(symbol, exchange)
        body = self.build_order_body(symbol, side, qty, price, excg)
        request = {
            "broker": "KIS", "env": self.env, "url": f"{self.base_url}{ORDER_PATH}",
            "tr_id": TR_IDS[(side, self.env)], "body": body,
        }
        est = round(float(qty) * float(price), 2)
        if dry_run:
            return {
                "ok": True, "order_id": None, "client_order_id": client_order_id,
                "status": "DRY_RUN", "filled_qty": 0.0, "avg_fill_price": None,
                "message": (
                    f"[드라이런] KIS({'실전' if self.env == 'real' else '모의'}) {side} "
                    f"{symbol} {int(round(float(qty)))}주 지정가 ${float(price):,.2f} (예상 ${est:,.2f}) — 전송 안 함"
                ),
                "dry_run": True, "request": request, "raw": {},
            }

        tr_id = TR_IDS[(side, self.env)]
        tried = []
        while True:
            tried.append(tr_id)
            data = self._post(ORDER_PATH, tr_id, body, mutating=True)
            rt_cd = str(data.get("rt_cd", ""))
            if rt_cd == "0":
                output = data.get("output") or {}
                return {
                    "ok": True, "order_id": output.get("ODNO"), "client_order_id": client_order_id,
                    "status": "SENT", "filled_qty": 0.0, "avg_fill_price": None,
                    "message": f"KIS 주문 접수 완료 (주문번호 {output.get('ODNO')}) — 체결은 별도 조회 필요",
                    "dry_run": False, "request": request, "raw": data,
                }
            msg = f"[{data.get('msg_cd')}] {data.get('msg1')}"
            # 모의 매도 TR 코드 불일치 시 1회만 대체 코드로 재시도
            if (side == "SELL" and "TR" in msg and tr_id in ALT_SELL_TR
                    and ALT_SELL_TR[tr_id] not in tried):
                tr_id = ALT_SELL_TR[tr_id]
                request["tr_id"] = tr_id
                continue
            raise BrokerError(f"KIS 주문 거부: {msg}", code=data.get("msg_cd"), raw=data)

    def cancel_order(self, order_id, symbol=None, qty=None, exchange=None):
        """해외주식 미체결 주문 취소 (order-rvsecncl, RVSE_CNCL_DVSN_CD=02, v1.7).

        KIS 는 취소도 POST 이지만 멱등키가 없다. 응답을 못 받으면(타임아웃·5xx) 취소가
        접수됐는지 알 수 없으므로 '불명'으로 돌려주고, 다음 사이클의 상태 조회로 확정한다.
        이미 체결된 수량은 건드리지 않고 남은 수량만 취소된다.
        """
        self._check_config()
        if not order_id:
            raise BrokerError("취소할 주문번호(ODNO)가 없습니다.")
        if not symbol:
            raise BrokerError("KIS 취소에는 종목코드(symbol)가 필요합니다.")
        excg = self._resolve_exchange(symbol, exchange)
        remaining = db.finite_or_none(qty)
        if remaining is None or remaining <= 0:
            # v1.9.2: 취소 수량이 없으면 0 을 보내지 않는다(0 은 '전량'이 아니라 수량 없음).
            # 주문 조회로 잔량을 계산해 본 뒤, 잡히지 않으면 명확히 거절한다.
            st = self.get_order_status(order_id, symbol=symbol, exchange=excg)
            ordered = db.finite_or_none((st.get("raw") or {}).get("ord_qty")) or 0.0
            filled = db.finite_or_none(st.get("filled_qty")) or 0.0
            remaining = round(ordered - filled, 6)
            if remaining <= 0:
                raise BrokerError(
                    f"KIS 취소 잔량을 확인하지 못했습니다(주문 {order_id}, 주문수량 {ordered:g}, "
                    f"체결 {filled:g}). 취소 수량을 직접 지정해 주세요.")
        remaining = int(round(remaining))
        body = {
            "CANO": str(self.cano),
            "ACNT_PRDT_CD": str(self.prdt_cd),
            "OVRS_EXCG_CD": excg,
            "PDNO": str(symbol).upper(),
            "ORGN_ODNO": str(order_id),
            "RVSE_CNCL_DVSN_CD": "02",      # 02 = 취소
            "ORD_QTY": str(remaining),
            "OVRS_ORD_UNPR": "0",            # 취소 시 단가는 0
            "MGCO_APTM_ODNO": "",
        }
        request = {"broker": "KIS", "env": self.env, "url": f"{self.base_url}{RVSE_CNCL_PATH}",
                   "tr_id": CANCEL_TR[self.env], "body": body}
        try:
            data = self._post(RVSE_CNCL_PATH, CANCEL_TR[self.env], body, mutating=True)
        except OrderUncertain as exc:
            return {"ok": False, "uncertain": True, "status": "CANCEL_UNKNOWN",
                    "canceled_qty": 0.0, "message": f"취소 결과 불명: {exc}", "raw": {}}
        rt_cd = str(data.get("rt_cd", ""))
        if rt_cd != "0":
            msg = f"[{data.get('msg_cd')}] {data.get('msg1')}"
            raise BrokerError(f"KIS 취소 거부: {msg}", code=data.get("msg_cd"), raw=data)
        output = data.get("output") or {}
        return {
            "ok": True, "uncertain": False, "status": "CANCEL_REQUESTED",
            "cancel_order_id": output.get("ODNO"),
            "canceled_qty": float(remaining),
            "message": (f"KIS 취소 접수 (원주문 {order_id} → {output.get('ODNO')}) — "
                        f"다음 조회에서 최종 상태 확인"),
            "request": request, "raw": data,
        }

    def get_order_status(self, order_id, symbol=None, exchange=None):
        """주문 체결 조회.

        v1.2 버그: OVRS_EXCG_CD 를 무조건 NASD 로 보내서 AMEX(SPY/SCHD)·NYSE 주문은
        체결을 영구히 찾지 못했다 → 미체결로 남아 잔고/현금이 갱신되지 않았다.
        종목의 거래소를 우선 조회하고, 못 찾으면 전체 거래소를 순회한다.
        또한 체결 조회 기간을 당일에만 두면 한국 아침(미국 전일 세션) 주문을 놓치므로 7일로 넓힌다.
        """
        if not order_id:
            return {"status": "PENDING", "filled_qty": 0.0, "avg_fill_price": None, "raw": {}}
        end_dt = datetime.now()
        start_dt = end_dt - timedelta(days=7)
        candidates = []
        if exchange:
            code = ORDER_MAP_BY_EXCD.get(str(exchange).upper(), str(exchange).upper())
            candidates.append(code if code in ORDER_EXCHANGES else ORDER_EXCHANGES[0])
        elif symbol:
            known = self.exchange_of(symbol)
            if known in ORDER_EXCHANGES:
                candidates.append(known)
        for excg in ORDER_EXCHANGES:
            if excg not in candidates:
                candidates.append(excg)
        last_error = None
        for excg in candidates:
            params = {
                "CANO": self.cano, "ACNT_PRDT_CD": self.prdt_cd,
                "PDNO": (symbol or "%"), "ORD_STRT_DT": start_dt.strftime("%Y%m%d"),
                "ORD_END_DT": end_dt.strftime("%Y%m%d"),
                "SLL_BUY_DVSN": "00", "CCLD_NCCS_DVSN": "00",
                "OVRS_EXCG_CD": excg, "SORT_SQN": "DS",
                "ORD_DT": "", "ORD_GNO_BRNO": "", "ODNO": str(order_id),
                "CTX_AREA_NK200": "", "CTX_AREA_FK200": "",
            }
            try:
                data = self._get(CCNL_PATH, CCNL_TR[self.env], params)
            except BrokerError as exc:
                last_error = exc
                continue
            for it in (data.get("output") if isinstance(data.get("output"), list) else []):
                if not isinstance(it, dict):
                    continue
                if str(it.get("odno")) == str(order_id):
                    filled = _f(it.get("tot_ccld_qty") or it.get("ccld_qty"))
                    avg = _f(it.get("avg_prvs") or it.get("avg_ccld_pric") or it.get("ccld_avg_unpr"))
                    qty = _f(it.get("ord_qty"))
                    cncl = _f(it.get("rvse_cncl_qty"))
                    if cncl > 0 and filled <= 0:
                        status = "CANCELED"
                    elif filled >= qty > 0:
                        status = "FILLED"
                    elif filled > 0:
                        status = "PARTIAL_FILLED"
                    else:
                        status = "PENDING"
                    return {"status": status, "filled_qty": filled,
                            "avg_fill_price": avg or None, "raw": it}
        if last_error is not None and not symbol:
            raise last_error
        return {"status": "PENDING", "filled_qty": 0.0, "avg_fill_price": None, "raw": {}}


def _f(value, default=0.0):
    try:
        if value in (None, ""):
            return default
        v = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default
