"""일일 결산 리포트 생성 (아침 브리핑/메일용)."""

import database as db
import engine
import safety
from market_data import fetch_exchange_rate


def safe_unlocked(broker):
    """브로커별 실전 잠금 상태(v1.9.2). 예전 전역 live_unlock 은 참고하지 않는다."""
    return safety.is_live_unlocked(broker)


def generate_daily_report(broker=None):
    broker = (broker or db.get_setting("broker_mode", "PAPER") or "PAPER").upper()
    ex_data = fetch_exchange_rate()
    rate = float(ex_data["rate"])
    rate_change = float(ex_data["change_pct"])

    summary = db.get_portfolio_summary(broker, rate)
    positions = db.get_positions(broker=broker, source="BOT")
    snapshot = db.get_latest_snapshot(broker)
    recent_trades = [t for t in db.get_trades(limit=8, broker=broker)
                     if (t.get("status") or "FILLED") == "FILLED"]
    versions = db.get_strategy_versions()
    latest_version = versions[0] if versions else {
        "version": "v1.9", "name": "Concentration Caps & VIX Filter Release"}
    strat = engine.strategy_version()
    vparams = engine.get_params()
    unlocked = safe_unlocked(broker)
    mode_label = {"PAPER": "내장 모의 시뮬레이터", "KIS": "한국투자증권", "TOSS": "토스증권"}.get(broker, broker)

    daily_return = snapshot["daily_return_pct"] if snapshot else 0.0
    lines = []
    lines.append("```card")
    lines.append("## 📈 미국주식 AI 퀀트 일일 리포트")
    lines.append(
        f"### {mode_label} · 총 자산 ${summary['total_equity_usd']:,.2f}"
        f" (약 {summary['total_equity_krw']:,.0f}원)"
    )
    lines.append("")
    lines.append("| 항목 | 달러 ($) | 원화 환산 (₩) |")
    lines.append("| --- | ---: | ---: |")
    lines.append(f"| 총 평가자산 | ${summary['total_equity_usd']:,.2f} | {summary['total_equity_krw']:,.0f}원 |")
    lines.append(f"| 예수금 (봇 현금) | ${summary['cash_usd']:,.2f} | {summary['cash_krw']:,.0f}원 |")
    lines.append(f"| 주식 평가액 | ${summary['stock_value_usd']:,.2f} | {summary['stock_value_krw']:,.0f}원 |")
    lines.append(f"| 일일 변동률 | {daily_return:+.2f}% | - |")
    lines.append(f"| **누적 수익률** | **{summary['cumulative_return_pct']:+.2f}%** | - |")
    lines.append("")
    rate_note = "실시간 환율"
    if ex_data.get("stale"):
        if ex_data.get("source") == "CACHED" and ex_data.get("age_min") is not None:
            rate_note = f"환율(캐시 {float(ex_data['age_min']):,.0f}분 전 값)"
        else:
            rate_note = "환율(기본값 — 실시간 연결 실패)"
    lines.append(f"- **{rate_note}** 1달러 = **{rate:,.2f}원** ({rate_change:+.2f}%)")
    lines.append(
        f"- **봇 예산** 상한 ${summary['budget_cap_usd']:,.2f} (약 {summary['budget_cap_krw']:,.0f}원) 중 "
        f"{summary['budget_used_pct']:.1f}% 사용"
    )
    lines.append(
        f"- **안전장치** 실전 {'해제(실주문)' if unlocked and broker != 'PAPER' else '잠금(드라이런)'} · "
        f"일일 손실 한도 -{db.get_float_setting('daily_loss_pct', 3.0):.1f}%"
    )
    # v1.9.1: 회계 항등식(현금+평가액 = 자본+손익-수수료) 요약 — 어긏나면 바로 보이게
    try:
        acct = db.accounting_check(broker)
        fee_txt = f" · 수수료 누적 ${acct['fees']:,.4f}"
        if acct["ok"]:
            lines.append(f"- **회계 대조** 정상 (차이 ${acct['diff']:+.4f}){fee_txt}")
        else:
            lines.append(
                f"- ⚠️ **회계 대조 불일치 ${acct['diff']:+.4f}** — 현금 ${acct['cash']:,.2f} + "
                f"평가 ${acct['stock_value']:,.2f} ≠ 자본+손익-수수료. 백업 후 자가진단 탭을 확인하세요.{fee_txt}"
            )
    except Exception as exc:
        lines.append(f"- **회계 대조** 점검 실패: {exc}")

    if positions:
        pos_strs = []
        for p in positions:
            val_usd = p["shares"] * (p["current_price"] or p["avg_price"])
            pnl_pct = (((p["current_price"] or p["avg_price"]) - p["avg_price"]) / p["avg_price"] * 100
                       if p["avg_price"] else 0.0)
            stop = float(p.get("stop_price") or 0)
            stop_txt = f" / 스탑 ${stop:,.2f}" if stop > 0 else ""
            pos_strs.append(
                f"{p['ticker']} {p['shares']:g}주 (평가 ${val_usd:,.2f} / {int(val_usd * rate):,}원, "
                f"{pnl_pct:+.2f}%{stop_txt})"
            )
        lines.append("- **봇 보유 종목** " + " · ".join(pos_strs))
    else:
        lines.append("- **봇 보유 종목** 없음 (현금 100% 보유)")

    if recent_trades:
        last = recent_trades[0]
        lines.append(
            f"- **최근 체결** {last['action']} {last['ticker']} {last['qty']:g}주 "
            f"(${last['price']:,.2f} / 약 {int(last['price'] * last['qty'] * rate):,}원) — {last.get('reason', '')}"
        )
    else:
        lines.append("- **최근 체결** 신규 체결 없음")

    try:
        unresolved = safety.unresolved_orders(broker)
    except Exception:
        unresolved = []
    if unresolved:
        lines.append(
            f"- ⚠️ **미확정 주문 {len(unresolved)}건** — "
            + ", ".join(f"{o.get('symbol')} {o.get('side')} {o.get('status')}" for o in unresolved[:3])
            + " · 증권사 앱에서 체결 여부를 확인해 주세요(확인 전 신규 주문 차단)"
        )

    reflections = db.get_reflections(limit=1)
    if reflections:
        r = reflections[0]
        lines.append(f"- **AI 회고** {r['lesson_learned']}")

    lines.append("")
    lines.append(f"> **엔진 버전** {latest_version['version']} ({latest_version['name']}) · 원화 실시간 연동")
    if strat in ("v1.3", "v1.4", "v2.0", "v2.1"):
        lines.append(
            f"> **매매 전략** {strat} · EMA{vparams['v13_ema_fast']}/{vparams['v13_ema_slow']} 교차 + "
            f"SMA{vparams['v13_confirm_ma']} 확인 + ATR×{vparams['v13_atr_mult']:g} 샹들리에 스탑"
        )
        if strat in ("v1.4", "v2.0", "v2.1"):
            lines.append(
                f"> **사이징** 종목당 리스크 {vparams['v14_risk_per_trade_pct']:g}% · "
                f"포트폴리오 열 상한 {vparams['v14_heat_pct']:g}% · "
                f"약세장 트레일 방어 {'ON' if db.get_bool_setting('regime_defensive', True) else 'OFF'}"
            )
            if strat in ("v2.0", "v2.1"):
                lines.append(
                    f"> **v2.0 휩쏘 억제** 최소 보유 {int(vparams.get('v20_min_hold_days', 5))}일 "
                    "(진입 직후 스탑·추세청산 유예) · 방어 트레일 1.75×ATR 상한"
                )
            if strat == "v2.1":
                lines.append(
                    f"> **v2.1 방어 믹스** 하락장(BEAR) 과매도(RSI14 ≤ {vparams['v21_oversold_rsi']:g}) "
                    f"저점 분할매수 {vparams['v21_dip_size_mult'] * 100:g}% 비중 · "
                    "방어 ETF TLT(채권)/GLD(금) 유니버스 포함"
                )
            limits = safety.get_limits()
            vix_note = {"none": "OFF", "block": "급등 시 신규매수 중지",
                        "throttle": "급등 시 진입 축소", "trail": "급등 시 트레일 조임"}.get(
                            limits["vix_filter"], limits["vix_filter"])
            lines.append(
                f"> **v1.7 방어** 같은 섹터·상관 군 상한 {limits['sector_cap_pct']:g}% / "
                f"{limits['sector_max_positions']}종목 · VIX 필터 {vix_note} · "
                f"미체결 자동취소 {limits['order_cancel_after_hours']:g}시간"
            )
    else:
        lines.append("> **매매 전략** v1.2 · EMA5/20 + 고정 손절·익절·트레일링")
    lines.append("```")
    return "\n".join(lines)


if __name__ == "__main__":
    print(generate_daily_report())
