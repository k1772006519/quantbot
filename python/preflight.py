"""실전 연결 1분 프리플라이트(Pre-Flight) — v2.0
------------------------------------------------------------
브로커(토스증권 / 한국투자증권) API 키를 넣고 **버튼 한 번**으로 실전 연결에 필요한
다섯 단계를 순서대로 점검하고 PASS/FAIL 로 보여준다.

  1) 공인 IP 확인        — 해외주식 API 는 등록된 IP 에서만 호출이 허용된다(증권사 정책).
  2) 토큰 발급           — OAuth 액세스 토큰을 실제로 받아 본다.
  3) 시세 조회           — 시세 API 로 현재가 1건을 받아 본다.
  4) 잔고 조회           — 계좌/매수가능금액을 받아 본다.
  5) 드라이런 주문 페이로드 — 주문을 **보내지 않고** 전송될 JSON 본문만 만든다(전송 없음).

설계 원칙
- 실제 주문은 절대 나가지 않는다. 5단계는 브로커의 dry_run 경로만 쓴다.
- 한 단계가 실패해도 다음 단계는 계속 점검한다(어디가 막혔는지 한 번에 보이도록).
- 비밀값은 어떤 단계에서도 반환값에 넣지 않는다(토큰은 마스킹).
- 테스트: ip_url/base_url 을 모의 HTTP 서버로 바꿔 전체 배관을 검증한다(tests/test_v20.py).
"""

import json
import math
import re
import time
from datetime import datetime

import requests

import database as db

IP_URL = "https://api.ipify.org?format=json"
# v2.2: 입력 검사 — 잘못된 금액·종목 코드는 브로커를 부르기 전에 한국어로 알려 준다.
MIN_ORDER_USD = 1.0                       # 토스 소수점 최소 주문 금액
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
STEP_LABELS = {
    "ip": "① 공인 IP 확인",
    "token": "② 토큰 발급",
    "quote": "③ 시세 조회",
    "balance": "④ 잔고 조회",
    "dryrun": "⑤ 드라이런 주문 페이로드",
}
PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


def check_public_ip(ip_url=None, timeout=6):
    """공인 IP 를 돌려준다. 실패해도 예외 대신 ok=False 로 돌려준다."""
    url = ip_url or IP_URL
    try:
        res = requests.get(url, timeout=timeout)
        if res.status_code != 200:
            return {"ok": False, "ip": None, "error": f"HTTP {res.status_code}"}
        try:
            data = res.json()
            ip = data.get("ip") if isinstance(data, dict) else str(data)
        except ValueError:
            ip = (res.text or "").strip()
        ip = (ip or "").strip()
        if not ip:
            return {"ok": False, "ip": None, "error": "응답이 비어 있습니다"}
        return {"ok": True, "ip": ip, "error": None}
    except requests.RequestException as exc:
        return {"ok": False, "ip": None, "error": f"통신 실패: {exc}"}


def _step(key, ok, detail, elapsed_ms=0, status=None):
    return {"key": key, "label": STEP_LABELS.get(key, key),
            "status": status or (PASS if ok else FAIL),
            "detail": detail, "elapsed_ms": round(elapsed_ms, 1)}


def validate_order_usd(order_usd, minimum=MIN_ORDER_USD):
    """드라이런 주문 금액 검증 — (금액, 오류문구).

    v2.2: 0원·음수·글자를 그대로 넣으면 수량이 0.001주로 계산되고 최소 주문 미달로
    토스가 400을 돌려줘 '왜 장았지'를 알 수 없었다. 지금은 브로커를 부르기 전에 막는다.
    """
    try:
        value = float(order_usd)
    except (TypeError, ValueError):
        return None, f"주문 금액이 숫자가 아닙니다({order_usd!r}). 예: 10"
    if not math.isfinite(value) or value <= 0:
        return None, f"주문 금액은 0보다 커야 합니다(현재 {value:g})."
    if value < float(minimum):
        return None, (f"주문 금액 ${value:,.2f} 는 최소 주문 ${float(minimum):,.0f} 미만이라 "
                      f"증권사가 거절합니다. ${float(minimum):,.0f} 이상으로 넣어 주세요.")
    return value, ""


def is_valid_symbol(symbol):
    """미국 티커 형식(AAPL, BRK-B, SPY) 검사 — 공백·한글·특수문자를 미리 걸러낸다."""
    return bool(SYMBOL_RE.match(str(symbol or "").strip().upper()))


def build_broker(broker_name, creds=None, base_url=None, env=None):
    """자격증명 dict 로 브로커를 만든다. base_url 을 주면 모의 서버로 붙는다(테스트용)."""
    creds = creds or {}
    name = (broker_name or "").upper()
    if name == "TOSS":
        from brokers import toss_broker
        # v2.4: base_url 은 인스턴스에만 전달한다 — 모듈 전역을 바꾸면 같은 프로세스의
        # 이후 실주문까지 테스트 서버로 나갈 수 있었다(상태 오염).
        return toss_broker.TossBroker(
            client_id=creds.get("client_id"), client_secret=creds.get("client_secret"),
            account_seq=creds.get("account_seq"), base_url=base_url)
    if name == "KIS":
        from brokers import kis_broker
        return kis_broker.KISBroker(
            appkey=creds.get("appkey"), appsecret=creds.get("appsecret"),
            cano=creds.get("cano"), prdt_cd=creds.get("prdt_cd"), env=env or creds.get("env"),
            base_url=base_url)
    raise ValueError(f"지원하지 않는 브로커입니다: {broker_name}")


def run_preflight(broker_name="TOSS", creds=None, env="paper", symbol="AAPL",
                  ip_url=None, base_url=None, order_usd=10.0, now=None):
    """다섯 단계를 차례로 점검한다. 반환: {'ok','steps','summary','finished_at','broker'}."""
    steps = []
    started = time.time()

    # ① 공인 IP -------------------------------------------------------------
    t0 = time.time()
    ip_info = check_public_ip(ip_url=ip_url)
    if ip_info["ok"]:
        steps.append(_step("ip", True,
                           f"공인 IP {ip_info['ip']} — 증권사 API '허용 IP'에 이 주소를 등록하세요.",
                           (time.time() - t0) * 1000))
    else:
        steps.append(_step("ip", False, f"공인 IP 확인 실패: {ip_info['error']}",
                           (time.time() - t0) * 1000))

    # 브로커 생성 ------------------------------------------------------------
    try:
        broker = build_broker(broker_name, creds, base_url=base_url, env=env)
    except Exception as exc:                     # 설정 오류도 FAIL 로 보여준다
        for key in ("token", "quote", "balance", "dryrun"):
            steps.append(_step(key, False, f"브로커 준비 실패: {exc}", 0, status=SKIP))
        return _finish(broker_name, steps, started, now)

    symbol = (symbol or "AAPL").strip().upper() or "AAPL"
    symbol_ok = is_valid_symbol(symbol)

    # ② 토큰 발급 -----------------------------------------------------------
    t0 = time.time()
    token = None
    try:
        token = broker.get_token(force=True) if hasattr(broker, "get_token") else broker.authenticate()
        steps.append(_step("token", bool(token),
                           f"토큰 발급 성공 ({db.mask_secret(token or '', 6)})",
                           (time.time() - t0) * 1000))
    except Exception as exc:
        steps.append(_step("token", False, f"토큰 발급 실패: {exc}", (time.time() - t0) * 1000))

    # ③ 시세 조회 -----------------------------------------------------------
    t0 = time.time()
    price = None
    if not symbol_ok:
        steps.append(_step("quote", False,
                           f"종목 코드 형식 오류: {symbol!r} — 영문 티커로 넣어 주세요(예: AAPL, BRK-B)",
                           (time.time() - t0) * 1000))
    else:
        try:
            price = broker.get_price(symbol)
            steps.append(_step("quote", price is not None,
                               f"{symbol} 현재가 ${float(price):,.2f}", (time.time() - t0) * 1000))
        except Exception as exc:
            steps.append(_step("quote", False, f"시세 조회 실패: {exc}", (time.time() - t0) * 1000))

    # ④ 잔고 조회 -----------------------------------------------------------
    t0 = time.time()
    try:
        bal = broker.get_balance() or {}
        cash = bal.get("buying_power_usd")
        steps.append(_step("balance", True,
                           (f"매수가능 ${float(cash):,.2f} · 예수금 ${float(bal.get('cash_usd') or 0):,.2f}"
                            if cash is not None else "잔고 응답 수신(매수가능 필드 없음)"),
                           (time.time() - t0) * 1000))
    except Exception as exc:
        steps.append(_step("balance", False, f"잔고 조회 실패: {exc}", (time.time() - t0) * 1000))

    # ⑤ 드라이런 주문 페이로드 -----------------------------------------------
    t0 = time.time()
    order_amount, order_error = validate_order_usd(order_usd)
    if order_error:
        steps.append(_step("dryrun", False, f"드라이런 생략 — {order_error}", 0))
    else:
        try:
            px = float(price) if price else None
            if px:
                qty = max(0.001, round(float(order_amount) / px, 3))
            else:
                qty = 1.0
            if broker_name.upper() == "KIS":
                res = broker.place_order(symbol, "BUY", max(1, int(round(qty))), px,
                                         exchange="NASD", dry_run=True)
            else:
                res = broker.place_order(symbol, "BUY", qty, px, dry_run=True)
            body = json.dumps((res.get("request") or {}).get("body") or {}, ensure_ascii=False)
            steps.append(_step("dryrun", bool(res.get("ok")),
                               f"전송 안 함 · {res.get('message', '')} · body {body[:180]}",
                               (time.time() - t0) * 1000))
        except Exception as exc:
            steps.append(_step("dryrun", False, f"드라이런 페이로드 생성 실패: {exc}",
                               (time.time() - t0) * 1000))

    return _finish(broker_name, steps, started, now)


def _finish(broker_name, steps, started, now=None):
    passed = sum(1 for s in steps if s["status"] == PASS)
    total = len(steps)
    ok = passed == total
    failed = [s["label"] for s in steps if s["status"] == FAIL]
    summary = (f"전체 {total}단계 중 {passed}단계 통과 — 실전 연결 준비 완료"
               if ok else f"전체 {total}단계 중 {passed}단계 통과 · 확인 필요: {', '.join(failed)}")
    return {
        "ok": ok,
        "broker": (broker_name or "").upper(),
        "steps": steps,
        "passed": passed,
        "total": total,
        "summary": summary,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
        "finished_at": (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S"),
    }
