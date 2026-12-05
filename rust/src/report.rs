//! 일일 결산 리포트 — 파이썬 v2.4 `report.py` 의 한국어 리포트를 Rust 화면용으로 옮긴 것.
//!
//! 화면(리포트 탭)에서 그대로 보여 주고, 텍스트로 저장해 메모·메일에 붙여 넣을 수 있다.
//! 숫자는 모두 원화·달러 병기(사용자 확정 사양 1).

use crate::config::AppConfig;
use crate::db::{AccountingCheck, Store};
use crate::engine::SharedData;
use crate::model::{Broker, Side};
use crate::util::{fmt_krw, fmt_krw_short, fmt_pct, fmt_shares, fmt_signed_usd, fmt_usd, human_age};

/// 리포트 한 건.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct DailyReport {
    pub title: String,
    pub lines: Vec<String>,
    pub text: String,
}

/// 공유 상태 + DB 로 리포트를 만든다(네트워크 호출 없음 — 환율은 마지막 조회값).
pub fn build(cfg: &AppConfig, data: &SharedData, store: &Store) -> DailyReport {
    let broker = cfg.mode;
    let rate = if data.fx.rate.is_finite() && data.fx.rate > 0.0 {
        data.fx.rate
    } else {
        cfg.usd_krw_rate
    };
    let accounting = store.accounting_check(broker);
    let positions = store.positions(broker, true);
    let trades = store.trades(Some(broker), 8);
    let unresolved: Vec<_> = store
        .orders_needing_reconcile(broker)
        .into_iter()
        .filter(|o| matches!(o.status.to_uppercase().as_str(), "UNKNOWN" | "SENDING"))
        .collect();
    let stock: f64 = positions.iter().map(|p| p.market_value()).sum();
    let principal = data.dca.as_ref().map(|d| d.principal_usd).unwrap_or(0.0);
    let budget_cap = cfg.limits.budget_cap_usd(rate);
    let budget_used = match broker {
        Broker::Paper => store
            .ledger(broker)
            .map(|l| (l.initial_capital_usd - l.cash_usd).max(0.0))
            .unwrap_or(0.0),
        Broker::Toss => store.bot_capital_deployed_usd(broker),
    };
    let budget_pct = if budget_cap > 0.0 {
        (budget_used / budget_cap * 100.0).clamp(0.0, 999.0)
    } else {
        0.0
    };

    let mut lines: Vec<String> = Vec::new();
    lines.push(format!(
        "## {} 일일 리포트",
        crate::APP_NAME
    ));
    lines.push(format!(
        "{} · {}",
        broker.label(),
        chrono::Local::now().format("%Y-%m-%d %H:%M KST")
    ));
    lines.push(String::new());
    lines.push(format!(
        "총 자산  {}  ({})",
        fmt_krw(data.equity_usd * rate),
        fmt_usd(data.equity_usd)
    ));
    lines.push(format!(
        "예수금    {}  ({})",
        fmt_krw(data.cash_usd * rate),
        fmt_usd(data.cash_usd)
    ));
    lines.push(format!(
        "주식 평가  {}  ({})",
        fmt_krw(stock * rate),
        fmt_usd(stock)
    ));
    lines.push(format!(
        "오늘 손익  {}  ({})",
        fmt_signed_usd(data.today_pnl_usd),
        fmt_krw(data.today_pnl_usd * rate)
    ));
    lines.push(format!(
        "누적 손익  {}  ({}) · 적립 원금 {}",
        fmt_signed_usd(data.total_pnl_usd),
        fmt_krw(data.total_pnl_usd * rate),
        fmt_krw_short(principal * rate)
    ));
    lines.push(String::new());
    lines.push(format!(
        "환율  1달러 = {:.2}원 ({})",
        rate,
        if data.fx.stale { "지연·이전값" } else { "실시간" }
    ));
    lines.push(format!(
        "봇 예산  {} 중 {:.1}% 사용 (사용 ${:.2} / 상한 ${:.2})",
        fmt_krw(cfg.limits.bot_budget_krw),
        budget_pct,
        budget_used,
        budget_cap
    ));
    lines.push(format!(
        "안전장치  실전 {} · 일일 손실 한도 -{:.1}% · 1회 주문 ${:.2} / {}",
        if cfg.live_trading_enabled() { "잠금 해제(실주문)" } else { "잠금(드라이런)" },
        cfg.limits.daily_loss_pct,
        cfg.limits.max_order_usd,
        fmt_krw(cfg.limits.max_order_krw)
    ));
    lines.push(accounting_line(&accounting));
    lines.push(String::new());

    if positions.is_empty() {
        lines.push("봇 보유 종목  없음 (현금 100%)".to_string());
    } else {
        lines.push(format!("봇 보유 종목  {}종목", positions.len()));
        for p in &positions {
            let stop = if p.stop_price > 0.0 {
                format!(" · 스탑 {}", fmt_usd(p.stop_price))
            } else {
                String::new()
            };
            lines.push(format!(
                "  · {} {}주  평단 {} → 현재 {}  {} ({}){stop}",
                p.ticker,
                fmt_shares(p.shares),
                fmt_usd(p.avg_price),
                fmt_usd(p.current_price),
                fmt_signed_usd(p.unrealized_pnl),
                fmt_pct(p.pnl_pct())
            ));
        }
    }

    if let Some(t) = trades.first() {
        lines.push(format!(
            "최근 체결  {} {} {}주 @ {} — {}",
            t.action.label(),
            t.ticker,
            fmt_shares(t.qty),
            fmt_usd(t.price),
            t.reason
        ));
    } else {
        lines.push("최근 체결  없음".to_string());
    }
    if let Some(v) = data.vix_level {
        lines.push(format!(
            "시장  VIX {:.1} · {}",
            v,
            if data.regime_bear { "약세장(트레일 축소)" } else { "정상" }
        ));
    }
    if let Some(rep) = &data.report {
        lines.push(format!(
            "마지막 사이클  {} ~ {} · 매수 {} / 매도 {} / 차단 {}",
            rep.started_at, rep.finished_at, rep.buys, rep.sells, rep.blocked
        ));
    }
    if !unresolved.is_empty() {
        let names: Vec<String> = unresolved
            .iter()
            .take(3)
            .map(|o| format!("{} {} {}", o.symbol, o.side.as_str(), o.status))
            .collect();
        lines.push(format!(
            "⚠️ 미확정 주문 {}건 — {} · 증권사 앱에서 체결 여부를 확인해 주세요(확인 전 같은 종목 신규 주문 차단)",
            unresolved.len(),
            names.join(", ")
        ));
    }
    if let Some(d) = &data.dca {
        lines.push(format!(
            "적립  원금 ${:.2} 대비 순수익 ${:.2} ({:+.2}%) · TWR {:+.2}% · MWR(연) {:+.1}%",
            d.principal_usd, d.profit_usd, d.roi_pct, d.twr_pct, d.mwr_annual_pct
        ));
    }

    // 매도 손익 요약(총액 기준 · 수수료 별도)
    let sells: Vec<_> = store.trades(Some(broker), 100_000);
    let sell_count = sells.iter().filter(|t| t.action == Side::Sell).count();
    let fees: f64 = sells.iter().map(|t| t.fee).sum();
    let realized: f64 = sells.iter().filter(|t| t.action == Side::Sell).map(|t| t.pnl).sum();
    lines.push(format!(
        "누적 매매  매도 {}건 · 실현손익 {} · 수수료 {}",
        sell_count,
        fmt_signed_usd(realized),
        fmt_usd(fees)
    ));
    lines.push(String::new());
    lines.push(format!(
        "전략 {} · EMA{}/EMA{} + SMA{} 확인 + ATR×{:.1} 샌들리에 · 최소 보유 {}일",
        crate::STRATEGY_VERSION,
        cfg.params.ema_fast,
        cfg.params.ema_slow,
        cfg.params.sma_confirm,
        cfg.params.atr_mult,
        cfg.params.min_hold_days
    ));
    if let Some(at) = data.last_update {
        lines.push(format!(
            "갱신  {} ({})",
            crate::util::ts_from_utc(at),
            human_age((chrono::Utc::now() - at).num_seconds() as f64)
        ));
    }

    let text = lines.join("\n");
    DailyReport {
        title: format!(
            "{} {} 일일 리포트",
            broker.label(),
            chrono::Local::now().format("%Y-%m-%d")
        ),
        lines,
        text,
    }
}

fn accounting_line(a: &AccountingCheck) -> String {
    if a.ok {
        format!(
            "회계 대조  정상 (차이 {:+.4}) · 수수료 누적 ${:.4}",
            a.diff, a.fees
        )
    } else if a.comparable {
        format!(
            "⚠️ 회계 대조 불일치 {:+.4} — 현금 {} + 평가 {} ≠ 최초자본 + 입금 + 실현 + 미실현 − 수수료. 백업 후 확인하세요.",
            a.diff,
            fmt_usd(a.cash),
            fmt_usd(a.stock_value)
        )
    } else {
        format!(
            "회계 대조  참고값 (차이 {:+.4}) — 실전 모드는 증권사 현금을 쓰므로 차이가 날 수 있습니다",
            a.diff
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{Ledger, Position, PositionSource, Trade};
    use crate::util::ts_now;

    fn store_with_round_trip() -> Store {
        let s = Store::memory().expect("db");
        let mut ledger = Ledger::new_paper(500.0);
        s.save_ledger(&ledger).unwrap();
        ledger.cash_usd -= 100.05;
        let pos = Position {
            ticker: "SPY".into(),
            broker: Broker::Paper,
            source: PositionSource::Bot,
            shares: 1.0,
            avg_price: 100.0,
            current_price: 105.0,
            unrealized_pnl: 5.0,
            peak_price: 105.0,
            stop_price: 94.0,
            updated_at: ts_now(),
            opened_at: ts_now(),
        };
        let trade = Trade {
            id: 0,
            timestamp: ts_now(),
            ticker: "SPY".into(),
            action: Side::Buy,
            price: 100.0,
            qty: 1.0,
            fee: 0.05,
            pnl: 0.0,
            reason: "테스트 매수".into(),
            market_condition: Some("BULL".into()),
            broker: Broker::Paper,
            source: PositionSource::Bot,
            order_id: None,
            status: "FILLED".into(),
            amount_usd: 100.0,
        };
        s.apply_fill_atomic(&ledger, &trade, Some(&pos), None).unwrap();
        s
    }

    #[test]
    fn report_contains_money_sections_and_both_currencies() {
        let store = store_with_round_trip();
        let cfg = AppConfig::default();
        let mut data = SharedData::new(cfg.clone());
        data.equity_usd = 505.0;
        data.cash_usd = 399.95;
        data.today_pnl_usd = 2.5;
        data.total_pnl_usd = 5.0;
        let r = build(&cfg, &data, &store);
        assert!(r.text.contains("총 자산"));
        assert!(r.text.contains('원'));
        assert!(r.text.contains('$'));
        assert!(r.text.contains("SPY"));
        assert!(r.text.contains("회계 대조"));
        assert!(r.text.contains("전략 v2.0"));
        assert!(r.lines.len() > 10);
    }

    #[test]
    fn report_flags_broken_accounting() {
        let store = Store::memory().expect("db");
        let mut ledger = Ledger::new_paper(500.0);
        ledger.cash_usd = 400.0; // 이유 없이 100달러가 사라짐
        store.save_ledger(&ledger).unwrap();
        let cfg = AppConfig::default();
        let data = SharedData::new(cfg.clone());
        let r = build(&cfg, &data, &store);
        assert!(r.text.contains("불일치"), "{}", r.text);
    }
}
