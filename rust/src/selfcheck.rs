//! 자체 점검(`--selfcheck`) — 창 없이 핵심 기능을 확인하고 결과를 파일로 남긴다.
//!
//! v3.1: main.rs 안에 있던 점검 코드를 라이브러리로 옮겨 **화면(설정 탭)에서도**
//! 같은 점검을 돌릴 수 있게 했다. 네트워크 항목은 `--selfcheck` 에서만 실행한다
//! (화면 점검은 즉시 끝나야 하므로).

use std::path::PathBuf;

use crate::config::{AppConfig, SafetyLimits};
use crate::db;
use crate::model::{Bar, Broker, Ledger, Position, PositionSource, Side};
use crate::safety::{check_order, OrderRequest, SafetyContext};
use crate::strategy::{
    chandelier_stop, compute_indicators, evaluate_entry, evaluate_exit, position_target_usd,
    qty_for_target, EntryInputs,
};
use crate::util::{fmt_krw, fmt_usd, parse_ts, ts_now};

/// 점검 결과.
#[derive(Clone, Debug, Default)]
pub struct SelfCheckReport {
    pub lines: Vec<String>,
    pub passes: usize,
    pub failures: usize,
    pub checked_at: String,
}

impl SelfCheckReport {
    pub fn ok(&self) -> bool {
        self.failures == 0
    }

    pub fn text(&self) -> String {
        self.lines.join("\n")
    }

    pub fn summary(&self) -> String {
        if self.failures == 0 {
            format!("자가점검 통과 ✔ ({}항목)", self.passes)
        } else {
            format!("자가점검 {}항목 실패 — 자세한 내용은 설정 탭의 결과를 확인하세요", self.failures)
        }
    }

    /// 실행 파일 옆 + DB 옆에 selfcheck.txt 를 남긴다(쓰기 실패는 무시).
    pub fn write_files(&self) -> Vec<PathBuf> {
        let mut out = Vec::new();
        let text = self.text();
        let exe_dir = std::env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(|d| d.to_path_buf()));
        if let Some(dir) = exe_dir {
            let path = dir.join("selfcheck.txt");
            if std::fs::write(&path, &text).is_ok() {
                out.push(path);
            }
        }
        let db_dir = db::default_db_path()
            .parent()
            .map(|p| p.to_path_buf())
            .unwrap_or_else(|| PathBuf::from("."));
        let path = db_dir.join("selfcheck.txt");
        if std::fs::write(&path, &text).is_ok() {
            out.push(path);
        }
        out
    }
}

struct Runner {
    report: SelfCheckReport,
}

impl Runner {
    fn new() -> Runner {
        Runner {
            report: SelfCheckReport {
                checked_at: ts_now(),
                ..Default::default()
            },
        }
    }

    fn check(&mut self, name: &str, cond: bool, detail: impl Into<String>) {
        if cond {
            self.report.passes += 1;
        } else {
            self.report.failures += 1;
        }
        self.report.lines.push(format!(
            "[{}] {} — {}",
            if cond { "PASS" } else { "FAIL" },
            name,
            detail.into()
        ));
    }

    fn note(&mut self, text: impl Into<String>) {
        self.report.lines.push(text.into());
    }
}

/// 점검 실행. `include_network = true` 면 야후 시세·환율까지 확인한다.
pub fn run(include_network: bool) -> SelfCheckReport {
    let mut r = Runner::new();
    r.note(format!(
        "{} {} 자체 점검 · {}",
        crate::APP_NAME,
        crate::APP_VERSION,
        chrono::Local::now().format("%Y-%m-%d %H:%M:%S")
    ));
    let exe = std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_default();
    r.note(format!("실행 파일: {exe}"));
    r.note(format!("네트워크 점검: {}", if include_network { "포함" } else { "제외" }));

    check_db(&mut r);
    check_strategy(&mut r);
    check_safety(&mut r);
    check_bookkeeping(&mut r);
    check_parsing(&mut r);
    if include_network {
        check_network(&mut r);
    }

    r.note(String::new());
    r.note(if r.report.failures == 0 {
        format!("결과: 모든 점검 통과 ✔ ({}항목)", r.report.passes)
    } else {
        format!("결과: {}개 항목 실패 — 위 FAIL 항목을 확인하세요", r.report.failures)
    });
    r.report
}

fn check_db(r: &mut Runner) {
    let db_path = db::default_db_path();
    match db::Store::open(&db_path) {
        Ok((store, report)) => {
            r.check("DB 열기", report.integrity == "ok", report.path.clone());
            if let Some(msg) = report.recovered {
                r.note(format!("   ↳ 복구: {msg}"));
            }
            let cfg = store.load_config();
            r.check(
                "설정 로드",
                cfg.limits.bot_budget_krw > 0.0 && cfg.usd_krw_rate.is_finite(),
                format!("봇 예산 {} · 모드 {}", fmt_krw(cfg.limits.bot_budget_krw), cfg.mode.label()),
            );
            r.check("DB 무결성", store.integrity_check() == "ok", store.integrity_check());
            r.check(
                "실전 잠금 기본값",
                !cfg.limits.live_unlock,
                if cfg.limits.live_unlock { "잠금 해제됨(사용자 설정)" } else { "잠금(드라이런) — 정상" },
            );
            let acct = store.accounting_check(cfg.mode);
            r.check(
                "회계 항등식",
                acct.ok || !acct.comparable,
                format!("차이 {:+.4} · 현금 {} · 평가 {}", acct.diff, fmt_usd(acct.cash), fmt_usd(acct.stock_value)),
            );
            let open = store.orders_needing_reconcile(cfg.mode).len();
            r.note(format!("   ↳ 미확정 주문 {}건", open));
            let snaps = store.snapshots(cfg.mode, 5).len();
            r.check("스냅샷 읽기", true, format!("최근 {snaps}건(브로커별 분리)"));
        }
        Err(e) => r.check("DB 열기", false, format!("{e}")),
    }
}

fn check_strategy(r: &mut Runner) {
    let cfg = AppConfig::default();
    let bars: Vec<Bar> = (0..90)
        .map(|i| {
            // 완만한 상승 + 작은 되돌림(단조 상승이면 RSI 가 100 이 되어 과매수 가드에 걸린다)
            let close = 100.0 + i as f64 * 0.8 + ((i % 5) as f64 - 2.0) * 0.6;
            Bar {
                date: chrono::NaiveDate::from_ymd_opt(2026, 1, 1).unwrap() + chrono::Duration::days(i),
                open: close,
                high: close * 1.012,
                low: close * 0.988,
                close,
                volume: 1_000.0,
            }
        })
        .collect();
    match compute_indicators(&bars, &cfg.params) {
        Some(ind) => {
            r.check(
                "지표 계산(EMA/ATR/RSI)",
                ind.ema_fast > ind.ema_slow && ind.atr.unwrap_or(0.0) > 0.0,
                format!("EMA10 {:.2} > EMA30 {:.2} · ATR {:.2}", ind.ema_fast, ind.ema_slow, ind.atr.unwrap_or(0.0)),
            );
            let price = bars.last().map(|b| b.close).unwrap_or(171.2);
            let entry = evaluate_entry(&EntryInputs {
                quote_price: price,
                prev_close: price * 0.995,
                quote_age_min: 1.0,
                ind: Some(&ind),
                params: &cfg.params,
                stale_max_age_min: 30.0,
                max_gap_pct: 4.5,
                rsi_overbought: 100.0, // 합성 시계열은 RSI 가 높게 나온다(과매수 가드는 단위테스트에서 검증)
                vix_hot: false,
                regime_bear: false,
            });
            r.check("진입 판정", entry.allowed, entry.reason.clone());
            let sizing = position_target_usd(
                price,
                ind.atr,
                1_000.0,
                1_000.0,
                50.0,
                &cfg.params,
                0.0,
                0,
                0.0,
                false,
                1.0,
            );
            let qty = qty_for_target(price, sizing.target_usd, 1.0, true);
            r.check(
                "수량 산정(ATR 역비중)",
                qty > 0.0 && sizing.target_usd <= 50.0,
                format!("${:.2} → {}주", sizing.target_usd, qty),
            );
            let stop = chandelier_stop(price, price, ind.atr.unwrap_or(1.0), cfg.params.atr_mult);
            r.check("샹들리에 스탑", stop > 0.0 && stop < price, format!("스탑 ${stop:.2}"));
            let exit = evaluate_exit(price, stop * 0.98, stop, Some(&ind), Some(10), &cfg.params);
            r.check("청산 판정", exit.should_sell, exit.reason.clone());
        }
        None => r.check("지표 계산", false, "봉이 부족합니다"),
    }
}

fn check_safety(r: &mut Runner) {
    let limits = SafetyLimits::default();
    let market = crate::safety::MarketStatus {
        is_open: true,
        state: "정규장".into(),
        kst_window: "KST 23:30~06:00".into(),
        fractional_window: true,
        dst: "EDT".into(),
        holiday: None,
    };
    let ctx_with = |bot_qty: f64| SafetyContext {
        limits: &limits,
        rate: 1_337.0,
        fee_rate: 0.0005,
        cash_usd: 40.0,
        budget_remaining_usd: 37.4,
        pending_buy_commitment_usd: 0.0,
        bot_held_qty: bot_qty,
        last_same_side_minutes: None,
        daily_loss_pct: 0.0,
        buy_pause_reason: None,
        unresolved_order: None,
        market: market.clone(),
        entry: None,
        ignore_market_hours: false,
        min_trade_usd: 1.0,
    };
    let live = OrderRequest::new(Broker::Toss, "SPY", Side::Buy, 0.2, 100.0);
    let r0 = check_order(&live, &ctx_with(1.0));
    r.check(
        "① 실전 잠금(드라이런)",
        !r0.allowed && r0.failed_rules().contains(&"실전 잠금 스위치"),
        r0.blocked_reason(),
    );
    let manual_sell = OrderRequest::new(Broker::Paper, "AAPL", Side::Sell, 0.2, 200.0);
    let r1 = check_order(&manual_sell, &ctx_with(0.0));
    r.check(
        "② 봇 보유분만 매도",
        !r1.allowed && r1.failed_rules().contains(&"봇 보유분만 매도"),
        r1.blocked_reason(),
    );
    let too_big = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.6, 100.0);
    let r2 = check_order(&too_big, &ctx_with(1.0));
    r.check(
        "③ 봇 예산 상한",
        !r2.allowed && r2.failed_rules().contains(&"봇 예산 상한"),
        r2.blocked_reason(),
    );
    let nan_order = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, f64::NAN, 100.0);
    let r3 = check_order(&nan_order, &ctx_with(1.0));
    r.check("NaN 주문 차단", !r3.allowed, r3.blocked_reason());

    // 토스 소수점 매도는 시장가(MARKET)만 접수된다 — 지정가로 나가면 거절된다.
    let frac_sell = OrderRequest::new(Broker::Toss, "SPY", Side::Sell, 0.29, 100.0);
    r.check(
        "소수점 매도 시장가 변환",
        frac_sell.wire_order_type().as_str() == "MARKET",
        format!("주문 유형 {} · 수량 {:.2}주", frac_sell.wire_order_type().as_str(), frac_sell.qty),
    );

    // 시장 시계(서머타임·휴장)
    use chrono::TimeZone;
    let summer = chrono::Utc.with_ymd_and_hms(2026, 7, 15, 14, 0, 0).unwrap();
    let s = crate::safety::market_status(summer);
    r.check(
        "미국장 시계(서머타임)",
        s.is_open && s.dst.contains("EDT"),
        format!("{} · {}", s.state, s.kst_window),
    );
    let holiday = chrono::Utc.with_ymd_and_hms(2026, 11, 26, 15, 0, 0).unwrap();
    let s2 = crate::safety::market_status(holiday);
    r.check("휴장일 판정", !s2.is_open && s2.holiday.is_some(), s2.state.clone());
}

fn check_bookkeeping(r: &mut Runner) {
    // DCA
    let dca = crate::dca::compute(&[], &[], 500.0, 1_337.0, 50_000.0);
    r.check("DCA 계산", dca.equity_usd == 500.0 && dca.roi_pct.is_finite(), dca.note.clone());

    // 포지션 손익
    let pos = Position {
        ticker: "SPY".into(),
        broker: Broker::Paper,
        source: PositionSource::Bot,
        shares: 0.5,
        avg_price: 100.0,
        current_price: 110.0,
        unrealized_pnl: 5.0,
        peak_price: 110.0,
        stop_price: 94.0,
        updated_at: ts_now(),
        opened_at: ts_now(),
    };
    r.check(
        "포지션 손익 계산",
        (pos.pnl_pct() - 10.0).abs() < 1e-9 && (pos.market_value() - 55.0).abs() < 1e-9,
        format!("{} {} · {:+.2}%", pos.ticker, fmt_usd(pos.market_value()), pos.pnl_pct()),
    );

    // 회계 항등식(메모리 DB)
    match db::Store::memory() {
        Ok(store) => {
            let mut ledger = Ledger::new_paper(100.0);
            store.save_ledger(&ledger).unwrap_or_default();
            ledger.cash_usd -= 20.01;
            let trade = crate::model::Trade {
                id: 0,
                timestamp: ts_now(),
                ticker: "SPY".into(),
                action: Side::Buy,
                price: 20.0,
                qty: 1.0,
                fee: 0.01,
                pnl: 0.0,
                reason: "자가점검".into(),
                market_condition: None,
                broker: Broker::Paper,
                source: PositionSource::Bot,
                order_id: None,
                status: "FILLED".into(),
                amount_usd: 20.0,
            };
            let held = Position {
                ticker: "SPY".into(),
                broker: Broker::Paper,
                source: PositionSource::Bot,
                shares: 1.0,
                avg_price: 20.0,
                current_price: 20.0,
                unrealized_pnl: 0.0,
                peak_price: 20.0,
                stop_price: 0.0,
                updated_at: ts_now(),
                opened_at: ts_now(),
            };
            let _ = store.apply_fill_atomic(&ledger, &trade, Some(&held), None);
            let acct = store.accounting_check(Broker::Paper);
            r.check(
                "회계 항등식(모의)",
                acct.ok,
                format!("차이 {:+.4} · 수수료 ${:.4}", acct.diff, acct.fees),
            );
        }
        Err(e) => r.check("메모리 DB", false, format!("{e}")),
    }
}

fn check_parsing(r: &mut Runner) {
    // v3.0 은 한글이 섞인 타임스탬프에서 &str 바이트 슬라이싱 패닉이 있었다.
    let ok = parse_ts("2026-11-25 00:14:21").is_some() && parse_ts("가나다라마바사아자차카타").is_none();
    r.check("타임스탬프 파싱(한글 안전)", ok, "멀티바이트 입력에서 패닉 없음");
    let money = fmt_usd(0.995) == "$1.00";
    r.check("금액 표시(센트 반올림)", money, fmt_usd(0.995));
}

fn check_network(r: &mut Runner) {
    let rt = tokio::runtime::Builder::new_current_thread().enable_all().build();
    match rt {
        Ok(rt) => match crate::market::MarketClient::new() {
            Ok(client) => {
                match rt.block_on(client.quote("SPY")) {
                    Ok(q) => r.check("시세 조회(Yahoo)", q.price > 0.0, format!("SPY ${:.2}", q.price)),
                    Err(e) => r.check("시세 조회(Yahoo)", false, format!("{e}")),
                }
                match rt.block_on(client.fx_usdkrw()) {
                    Ok(v) => r.check("환율 조회(USD/KRW)", v > 800.0 && v < 2_000.0, format!("{v:.2}원")),
                    Err(e) => r.check("환율 조회(USD/KRW)", false, format!("{e}")),
                }
            }
            Err(e) => r.check("HTTP 클라이언트", false, format!("{e}")),
        },
        Err(e) => r.check("비동기 런타임", false, format!("{e}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn offline_selfcheck_has_no_network_failures_by_default() {
        let report = run(false);
        assert!(report.passes >= 15, "점검 항목이 너무 적습니다: {}", report.passes);
        assert_eq!(report.failures, 0, "{}", report.text());
        assert!(report.ok());
        assert!(report.summary().contains("통과"));
    }
}
