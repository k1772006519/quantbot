"""
시스템 자가진단 (v1.9)
---------------------
대시보드 '🩺 시스템 자가진단' 탭에서 한 번에 확인하는 점검 목록.
각 항목은 PASS / WARN / FAIL 과 사람이 읽을 수 있는 근거를 돌려준다.

DB 무결성, WAL 모드, 스키마(v1.2~v1.9 컬럼), 원장 일치, 위험 상태, 안전장치 설정,
서머타임 판정, 로그 크기, 데이터 폴더 쓰기 권한을 점검하고
(선택) 실제 시세 신선도까지 확인한다.
"""

import os
from contextlib import closing
from datetime import datetime, timedelta

import database as db
import safety


def _check(name, status, detail, hint=""):
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def _ledger_checks():
    out = []
    try:
        db.ensure_ledger("PAPER", db.get_float_setting("bot_budget_usd", db.DEFAULT_BOT_BUDGET_USD))
        with closing(db.get_connection()) as conn:
            p = conn.execute("SELECT cash, initial_capital FROM portfolio WHERE id=1").fetchone()
            b = conn.execute("SELECT cash_usd, budget_cap_usd FROM bot_ledgers WHERE broker='PAPER'").fetchone()
            conn.close()
        if p and b:
            diff = abs(float(p["cash"]) - float(b["cash_usd"]))
            if diff <= 0.05:
                out.append(_check("PAPER 원장 일치", "PASS",
                                  f"portfolio ${float(p['cash']):,.2f} = bot_ledgers ${float(b['cash_usd']):,.2f}"))
            else:
                out.append(_check("PAPER 원장 일치", "WARN",
                                  f"portfolio ${float(p['cash']):,.2f} ≠ bot_ledgers ${float(b['cash_usd']):,.2f} (차이 ${diff:,.2f})",
                                  "봇 현금은 bot_ledgers 기준으로 표시됩니다. 초기화 전에 원인을 확인하세요."))
        else:
            out.append(_check("PAPER 원장 일치", "WARN", "portfolio 또는 PAPER 원장이 없습니다."))
    except Exception as exc:
        out.append(_check("PAPER 원장 일치", "FAIL", f"확인 실패: {exc}"))

    for broker in db.BROKERS:
        try:
            led = db.get_ledger(broker)
            cap = float(led["budget_cap_usd"])
            cash = float(led["cash_usd"])
            used = db.get_portfolio_summary(broker)["invested_cost_usd"]
            status = "PASS"
            detail = f"{broker}: 상한 ${cap:,.2f} / 현금 ${cash:,.2f} / 투입 ${used:,.2f}"
            if cap < 0 or cash < -0.01 or used > cap + 0.05:
                status = "FAIL"
                detail += " — 예산 상한 또는 현금이 음수/초과입니다."
            out.append(_check(f"{broker} 봇 예산", status, detail))
        except Exception as exc:
            out.append(_check(f"{broker} 봇 예산", "FAIL", f"확인 실패: {exc}"))
    return out


def _schema_checks():
    required = {
        "positions": ["peak_price", "stop_price", "broker", "source"],
        "trades": ["broker", "source", "status", "amount_usd"],
        "decision_logs": ["reason", "rsi14", "gap_pct", "data_age_min"],
        "bot_risk_state": ["consecutive_losses", "paused"],
        "bot_ledgers": ["cash_usd", "budget_cap_usd"],
        "orders": ["dry_run", "client_order_id"],
    }
    out = []
    for table, cols in required.items():
        have = db.table_columns(table)
        if not have:
            out.append(_check(f"스키마 {table}", "FAIL", "테이블이 없습니다."))
            continue
        missing = [c for c in cols if c not in have]
        if missing:
            out.append(_check(f"스키마 {table}", "FAIL", f"누락 컬럼: {', '.join(missing)}"))
        else:
            out.append(_check(f"스키마 {table}", "PASS", f"{len(have)}개 컬럼 정상"))
    return out


def _settings_checks(broker="PAPER"):
    limits = safety.get_limits()
    out = []
    bad = []
    if limits["budget_usd"] <= 0:
        bad.append("봇 예산")
    if limits["max_order_usd"] <= 0 or limits["max_order_krw"] <= 0:
        bad.append("1회 주문 한도")
    if limits["daily_loss_pct"] <= 0:
        bad.append("일일 손실 한도")
    if limits["stale_max_age_min"] <= 0:
        bad.append("시세 신선도 한도")
    if limits["rsi_overbought"] <= 50 or limits["rsi_overbought"] > 100:
        bad.append("RSI 임계치")
    if limits["trailing_stop_pct"] <= 0 or limits["trailing_activate_pct"] < 0:
        bad.append("트레일링 설정")
    if limits["consec_loss_limit"] < 0:
        bad.append("연속 손실 한도")
    if bad:
        out.append(_check("안전 설정값", "FAIL", "잘못된 값: " + ", ".join(bad)))
    else:
        out.append(_check(
            "안전 설정값", "PASS",
            f"예산 ${limits['budget_usd']:,.2f} · 1회 ${limits['max_order_usd']:,.0f} · "
            f"일일손실 -{limits['daily_loss_pct']:.1f}% · RSI {limits['rsi_overbought']:.0f} · "
            f"트레일링 {limits['trailing_stop_pct']:.1f}% / {limits['trailing_activate_pct']:.1f}%",
        ))
    out.append(_check(
        "매매 전략 버전",
        "PASS",
        f"{safety.db.get_setting('strategy_version', 'v1.4')} · "
        f"EMA{safety.db.get_setting('v13_ema_fast', 10)}/"
        f"{safety.db.get_setting('v13_ema_slow', 30)} · ATR×{safety.db.get_setting('v13_atr_mult', 3.0)}",
        "v1.4: v1.3 규칙 + ATR 역비중 사이징·포트폴리오 열 상한·약세장 트레일 방어",
    ))
    out.append(_check(
        "v1.4 사이징·레짐 설정",
        "PASS" if float(limits.get("regime_trail_mult") or 0) > 0 else "WARN",
        f"종목 리스크 {safety.db.get_setting('v14_risk_per_trade_pct', 2.5)}% · "
        f"열 상한 {safety.db.get_setting('v14_heat_pct', 5.0)}% · "
        f"레짐 SPY/SMA{limits['regime_period']} · 방어 "
        f"{'ON' if limits['regime_defensive'] else 'OFF'} "
        f"(트레일 {limits['regime_trail_mult']:g}×ATR) · 신규억제 "
        f"{'ON' if limits['regime_block_entries'] else 'OFF'}",
        "열 상한이 0이면 사이징이 고정 비중으로 돌아갑니다.",
    ))
    out.append(_check(
        "실전 잠금 상태",
        "PASS" if not safety.is_live_unlocked(broker) or limits["force_dry_run"] else "WARN",
        f"잠금 {'해제(실주문 가능)' if safety.is_live_unlocked(broker) else 'ON(드라이런)'}"
        f" · 강제 드라이런 {'ON' if limits['force_dry_run'] else 'OFF'}"
        f" · 킬스위치 {'ON' if limits['kill_switch'] else 'OFF'}",
        "실전 잠금이 해제돼 있으면 실제 주문이 나갑니다." if safety.is_live_unlocked(broker) else "",
    ))
    return out


def _dst_check(now=None):
    """서머타임 판정 검증 — (일관성, 대표일 검증, 상세문)。

    v2.2: 월(月)만 보던 예전 방식(`3~10월 = -0400`)은 **3월 1~7일(전환 전)** 과
    **11월 1일 새벽 2시 전(전환 전)** 에 실제 오프셋과 달라져 매일 거짓 WARN 을 냈다.
    지금은 ① 오프셋 == -5시간 + DST 플래그 로 내부 일관성을 보고
    ② 1월·7월 대표일로 tzdata 자체가 맞는지 확인한다.
    """
    t = safety.ny_now(now)
    actual = t.utcoffset()
    try:
        expected = -timedelta(hours=5) + (t.dst() or timedelta(0))
    except (TypeError, ValueError):
        expected = None
    consistent = actual is not None and expected is not None and actual == expected
    try:
        jan = safety.ny_now(datetime(2026, 1, 15, 12, 0)).strftime("%z")
        jul = safety.ny_now(datetime(2026, 7, 15, 12, 0)).strftime("%z")
    except Exception:
        jan, jul = "?", "?"
    anchors_ok = (jan, jul) == ("-0500", "-0400")
    return consistent, anchors_ok, f"1/15 {jan} · 7/15 {jul}"


def _market_checks(now=None):
    mkt = safety.market_status_text(now)
    consistent, anchors_ok, anchor_detail = _dst_check(now)
    status = "PASS" if (consistent and anchors_ok) else "WARN"
    return [_check(
        "서머타임(DST) 판정", status,
        f"뉴욕 {mkt['ny_time']} ({mkt['ny_offset']}, {mkt['dst']}) · "
        f"KST 정규장 {mkt['kst_window']} · 현재 {mkt['state']} · 기준일 {anchor_detail}",
        "" if status == "PASS" else "tzdata 설치/버전을 확인하세요(zoneinfo America/New_York).",
    )]


def db_path_dir():
    return os.path.dirname(os.path.abspath(db.DB_PATH))


def live_log_path():
    return os.path.join(db_path_dir(), "logs", "bot_runner.log")


def _file_checks(broker="PAPER"):
    out = []
    # v1.9.2: 데몬 로그는 data/logs/ 와 data/ 두 곳에 남는다(모니터는 logs/ 를 읽는다).
    _candidates = [live_log_path(), os.path.join(db_path_dir(), "bot_runner.log")]
    log_path = next((c for c in _candidates if os.path.exists(c)), _candidates[0])
    if os.path.exists(log_path):
        size_mb = os.path.getsize(log_path) / (1024 * 1024)
        out.append(_check("봇 로그 크기", "WARN" if size_mb > 5 else "PASS",
                          f"{size_mb:.2f} MB", "5MB를 넘으면 자동으로 정리됩니다." if size_mb > 5 else ""))
    else:
        out.append(_check("봇 로그 크기", "PASS", "아직 로그 파일이 없습니다(데몬 미실행)."))
    try:
        probe = os.path.join(os.path.dirname(db.DB_PATH), ".write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        db.remove_with_retry(probe)
        out.append(_check("데이터 폴더 쓰기", "PASS", os.path.dirname(db.DB_PATH)))
    except OSError as exc:
        out.append(_check("데이터 폴더 쓰기", "FAIL", f"쓰기 실패: {exc}",
                          "백신·권한 문제일 수 있습니다. 폴더를 문서 폴더 안으로 옮기거나 "
                          "관리자 권한으로 다시 실행해 보세요."))
    # v1.9.1: 회계 항등식 점검 — 현금+평가액 = 초기자본+입금+실현+미실현-수수료
    try:
        chk = db.accounting_check(broker or "PAPER")
        out.append(_check(
            "회계 항등식",
            "PASS" if chk["ok"] else "FAIL",
            f"차이 ${chk['diff']:+.4f} (현금 ${chk['cash']:,.2f} + 평가 ${chk['stock_value']:,.2f} = "
            f"${chk['equity']:,.2f})",
            "" if chk["ok"] else "백업 후 진단 탭의 '증권사 잔고 대조'로 실제 계좌와 비교하세요.",
        ))
    except Exception as exc:
        out.append(_check("회계 항등식", "WARN", f"점검 실패: {exc}"))
    return out


def _holding_checks(broker="PAPER"):
    """봇 기록 vs 증권사 보유현황 대조(v1.9.1).

    증권사 계좌에는 사용자가 직접 산 물량도 있으므로 '봇 보유 ≤ 계좌 보유'이면 정상이다.
    봇이 계좌보다 많이 들고 있다고 나오면 체결 누락(UNKNOWN)·수동 매도 등으로 원장이
    어깏난 것이므로 바로 알려야 한다.
    """
    out = []
    try:
        holdings = {h["symbol"].upper(): float(h.get("qty") or 0.0)
                    for h in db.get_broker_holdings(broker)}
        bot = {p["ticker"].upper(): float(p["shares"])
               for p in db.get_positions(broker=broker, source="BOT")}
        if not bot:
            return [_check("증권사 보유 대조", "PASS", "봇 보유 없음 — 대조할 항목이 없습니다.")]
        if not holdings:
            return [_check("증권사 보유 대조", "SKIP",
                          "증권사 보유현황 스냅샷이 없습니다(연결 테스트를 한 번 실행하면 갱신).")]
        over = {s: (q, holdings.get(s, 0.0)) for s, q in bot.items()
                if q > holdings.get(s, 0.0) + 1e-6}
        if over:
            detail = ", ".join(f"{s} 봇 {q:g}주 > 계좌 {h:g}주" for s, (q, h) in over.items())
            out.append(_check("증권사 보유 대조", "WARN", detail,
                              "미확정 주문의 실제 체결을 원장에 반영하거나, 증권사 앱에서 직접 매도했는지 확인하세요."))
        else:
            out.append(_check("증권사 보유 대조", "PASS",
                              f"봇 보유 {len(bot)}종목 모두 계좌 보유 범위 안"))
    except Exception as exc:
        out.append(_check("증권사 보유 대조", "WARN", f"대조 실패: {exc}"))
    return out


def run_self_check(check_network=False, broker="PAPER"):
    """점검 결과 목록을 돌려준다. check_network=True면 시세 신선도까지 확인."""
    checks = []
    if not db.table_columns("settings"):
        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "checks": [_check("DB 초기화", "FAIL", "settings 테이블이 없습니다.",
                              "python -c \"import database; database.init_db()\" 를 먼저 실행하세요.")],
            "summary": {"PASS": 0, "WARN": 0, "FAIL": 1},
            "ok": False,
        }
    try:
        integrity = db.integrity_check()
        ok = integrity == ["ok"]
        checks.append(_check("DB 무결성", "PASS" if ok else "FAIL",
                             "integrity_check: ok" if ok else f"integrity_check: {integrity[:2]}"))
    except Exception as exc:
        checks.append(_check("DB 무결성", "FAIL", str(exc)))

    try:
        mode = db.journal_mode()
        checks.append(_check("WAL 동시성 모드", "PASS" if mode == "wal" else "WARN",
                             f"journal_mode = {mode}",
                             "" if mode == "wal" else "WAL이 아니면 데몬+대시보드 동시 쓰기에서 잠금이 생길 수 있습니다."))
    except Exception as exc:
        checks.append(_check("WAL 동시성 모드", "FAIL", str(exc)))

    checks.extend(_schema_checks())
    checks.extend(_ledger_checks())
    checks.extend(_settings_checks(broker))
    checks.extend(_market_checks())
    checks.extend(_holding_checks(broker))
    checks.extend(_file_checks(broker))

    try:
        state = db.get_risk_state(broker)
        checks.append(_check(
            "연속 손실 상태", "WARN" if state.get("paused") else "PASS",
            f"{broker}: 연속 손실 {int(state.get('consecutive_losses') or 0)}회"
            + (f" · 일시정지: {state.get('pause_reason')}" if state.get("paused") else ""),
            "날짜가 바뀌면 자동으로 리셋됩니다." if state.get("paused") else "",
        ))
    except Exception as exc:
        checks.append(_check("연속 손실 상태", "FAIL", str(exc)))

    if check_network:
        try:
            import market_data

            quote = market_data.fetch_stock_data("SPY", force=True)
            ok, why, age = safety.quote_freshness(quote, limits=safety.get_limits())
            checks.append(_check("시세 신선도(SPY)", "PASS" if ok else "WARN", why))
            if quote:
                checks.append(_check(
                    "기술적 지표(SPY)", "PASS",
                    f"현재가 ${quote.get('current_price', 0):,.2f} · RSI14 {quote.get('rsi14')} · "
                    f"EMA5 {quote.get('ema5')} / EMA20 {quote.get('ema20')} · 갭 {quote.get('gap_pct')}%",
                ))
        except Exception as exc:
            checks.append(_check("시세 신선도(SPY)", "WARN", f"확인 실패: {exc}"))

    summary = {k: sum(1 for c in checks if c["status"] == k) for k in ("PASS", "WARN", "FAIL", "SKIP")}
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "checks": checks,
        "summary": summary,
        "ok": summary["FAIL"] == 0,
    }


if __name__ == "__main__":
    import json

    print(json.dumps(run_self_check(), ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# v1.8 — 실전 전환 준비 체크리스트 & 드라이런 리허설
# ---------------------------------------------------------------------------
def _step(name, status, detail, hint=""):
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def cutover_readiness(broker_name="TOSS", symbol="AAPL", notional_usd=5.0):
    """실계좌 연결 직전 1클릭 점검(주문은 절대 보내지 않는다).

    순서: 공인 IP → OAuth 토큰 → 읽기 전용 잔고 조회 → 격리 한도(봇 예산·1회 한도) →
    모의 주문 페이로드 검증(드라이런). 각 단계는 실패해도 다음 단계로 넘어가며,
    결과는 PASS / WARN / FAIL / SKIP 과 근거 문구로 돌려준다.
    """
    from brokers import get_broker   # 순환 임포트 방지

    broker_name = str(broker_name or "TOSS").upper()
    steps = []
    detail = {"broker": broker_name, "symbol": symbol, "notional_usd": notional_usd}

    # 1) 공인 IP — 토스는 허용 IP 등록이 필수
    ip = None
    try:
        import requests

        res = requests.get("https://api.ipify.org", params={"format": "json"}, timeout=6)
        ip = (res.json() or {}).get("ip") if res.status_code == 200 else None
    except Exception as exc:
        steps.append(_step("1. 공인 IP 조회", "WARN", f"조회 실패: {exc}",
                           "미니 PC 브라우저에서 api.ipify.org 로 확인해 직접 등록하세요."))
    else:
        if ip:
            detail["public_ip"] = ip
            steps.append(_step("1. 공인 IP 조회", "PASS", f"{ip}",
                               "토스증권 개발자 콘솔 → 허용 IP 에 이 주소가 등록돼 있어야 합니다."
                               if broker_name == "TOSS" else ""))
        else:
            steps.append(_step("1. 공인 IP 조회", "WARN", "응답에 IP 없음",
                               "브라우저에서 api.ipify.org 를 열어 확인하세요."))

    # 2) OAuth 토큰
    try:
        broker = get_broker(broker_name)
    except Exception as exc:
        return {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "checks": steps + [_step("2. 브로커 생성", "FAIL", str(exc))],
                "summary": {"PASS": sum(1 for s in steps if s["status"] == "PASS"),
                            "WARN": 0, "FAIL": 1, "SKIP": 0},
                "ok": False, "detail": detail}
    if not getattr(broker, "is_external", False):
        steps.append(_step("2. OAuth 토큰", "SKIP", "내장 모의 브로커는 토큰이 없습니다."))
    else:
        try:
            token = broker.get_token(force=True) if hasattr(broker, "get_token") else None
            if token:
                steps.append(_step("2. OAuth 토큰", "PASS",
                                   f"발급 성공(길이 {len(str(token))})"))
                detail["token_ok"] = True
            else:
                steps.append(_step("2. OAuth 토큰", "FAIL", "토큰이 비어 있습니다."))
        except Exception as exc:
            steps.append(_step("2. OAuth 토큰", "FAIL", str(exc),
                               "Client ID/Secret, 서버 구분(모의/실전), 허용 IP 를 확인하세요."))

    # 3) 읽기 전용 잔고 조회
    try:
        bal = broker.get_balance()
        detail["balance"] = {k: bal.get(k) for k in ("cash_usd", "buying_power_usd")
                             if k in bal}
        steps.append(_step("3. 읽기 전용 잔고", "PASS",
                           f"예수금 ${float(bal.get('cash_usd') or 0):,.2f} / "
                           f"매수가능 ${float(bal.get('buying_power_usd') or 0):,.2f}"))
    except Exception as exc:
        steps.append(_step("3. 읽기 전용 잔고", "FAIL", str(exc),
                           "해외주식 서비스 신청 여부와 계좌번호(CANO 8자리)를 확인하세요."))

    # 4) 격리 한도 — 봇 예산이 계좌 잔고와 분리돼 있는지
    try:
        limits = safety.get_limits()
        led = db.get_ledger(broker_name)
        cap = float(led["budget_cap_usd"])
        rate = float(db.get_float_setting("usd_krw_rate", db.DEFAULT_EXCHANGE_RATE))
        problems = []
        if cap <= 0:
            problems.append("봇 예산 상한이 0")
        if limits["max_order_usd"] <= 0 or limits["max_order_krw"] <= 0:
            problems.append("1회 주문 한도가 0")
        if limits["max_order_usd"] > cap + 1e-6:
            problems.append(f"1회 한도 ${limits['max_order_usd']:,.0f} > 봇 예산 ${cap:,.2f}")
        if safety.is_live_unlocked(broker_name) and not limits["force_dry_run"]:
            problems.append("실전 잠금이 이미 해제됨(점검 중 실주문 위험)")
        status = "WARN" if problems else "PASS"
        detail["limits"] = {"cap_usd": cap, "max_order_usd": limits["max_order_usd"],
                            "max_order_krw": limits["max_order_krw"], "rate": rate,
                            "live_unlocked": safety.is_live_unlocked(broker_name)}
        steps.append(_step(
            "4. 격리 한도(봇 예산 분리)", status,
            (f"봇 예산 ${cap:,.2f}({cap * rate:,.0f}원) · 1회 ${limits['max_order_usd']:,.0f}"
             + ("" if not problems else " · " + ", ".join(problems))),
            "점검 중에는 실전 잠금을 유지하고, 리허설이 끝난 뒤에만 해제하세요."
            if problems else ""))
    except Exception as exc:
        steps.append(_step("4. 격리 한도(봇 예산 분리)", "FAIL", str(exc)))

    # 5) 모의 주문 페이로드 검증 (dry_run — 전송하지 않는다)
    try:
        price = None
        try:
            price = float(broker.get_price(symbol))
        except Exception:
            quote = __import__("market_data").fetch_stock_data(symbol)
            price = float(quote["current_price"]) if quote else None
        if not price or price <= 0:
            steps.append(_step("5. 주문 페이로드(드라이런)", "WARN",
                               f"{symbol} 가격을 구하지 못해 페이로드만 검증합니다."))
        qty = (float(notional_usd) / price) if price else 0.05
        if getattr(broker, "supports_fractional", False) is False:
            qty = max(1.0, float(int(qty) or 1))
        preview = broker.place_order(symbol, "BUY", qty, price or 100.0, "LIMIT", dry_run=True)
        req = preview.get("request") or {}
        steps.append(_step("5. 주문 페이로드(드라이런)", "PASS",
                           f"{symbol} {qty:g}주 @ ${(price or 100.0):,.2f} — "
                           f"{preview.get('message', '')[:80]}"))
        detail["dry_run_request"] = req
    except Exception as exc:
        steps.append(_step("5. 주문 페이로드(드라이런)", "FAIL", str(exc),
                           "브로커 제약(정수 수량/지정가/최소 $1)과 종목 코드를 확인하세요."))

    summary = {k: sum(1 for s in steps if s["status"] == k)
               for k in ("PASS", "WARN", "FAIL", "SKIP")}
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "checks": steps, "summary": summary,
        "ok": summary["FAIL"] == 0,
        "detail": detail,
        "next": ("실전 잠금은 대시보드 '증권사 연동' 탭에서만 해제하세요. "
                 "리허설 → 실주문 1건(최소 금액) → 체결·잔고 대조 순서를 권장합니다."),
    }


if __name__ == "__main__":
    # 주의: 이 블록은 실운용 DB(data/trading.db)를 건드리지 않는다.
    # PaperBroker 생성은 DB 마이그레이션(init_db)을 유발하므로 여기서 만들지 않는다.
    import json as _json

    print(_json.dumps(run_self_check(check_network=False), ensure_ascii=False, indent=2))
