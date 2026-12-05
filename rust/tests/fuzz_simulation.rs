//! 퍼징·시뮬레이션 테스트 — 무작위 입력에서도 안전장치·회계·표시가 무너지지 않는지 확인한다.
//!
//! 시드는 고정(20261125)이라 실패하면 같은 순서로 다시 재현된다.
//! Python v2.4 의 "무작위 퍼징 25사이클"·"주문 대조 20회" 검증을 Rust 쪽에서 다시 세운 것이다.

use std::collections::HashMap;
use std::path::PathBuf;

use chrono::NaiveDate;
use quant_bot::backtest;
use quant_bot::config::{AppConfig, SafetyLimits};
use quant_bot::db::Store;
use quant_bot::dca;
use quant_bot::engine::SharedData;
use quant_bot::model::{
    Bar, Broker, Ledger, Position, PositionSource, Side, Trade,
};
use quant_bot::report;
use quant_bot::safety::{check_order, market_status, OrderRequest, SafetyContext};
use quant_bot::strategy::compute_indicators;
use quant_bot::util::{fmt_krw, fmt_pct, fmt_shares, fmt_usd, kst_str_to_utc, parse_date, parse_ts, ts_now};

// ---------------------------------------------------------------- 결정론적 난수
struct Lcg(u64);

impl Lcg {
    fn new(seed: u64) -> Lcg {
        Lcg(seed)
    }
    fn next(&mut self) -> u64 {
        self.0 = self
            .0
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        self.0 >> 11
    }
    fn f(&mut self, lo: f64, hi: f64) -> f64 {
        let u = (self.next() % 1_000_001) as f64 / 1_000_000.0;
        lo + u * (hi - lo)
    }
    fn chance(&mut self, p: f64) -> bool {
        (self.next() % 10_000) as f64 / 10_000.0 < p
    }
    fn pick<'a, T>(&mut self, items: &'a [T]) -> &'a T {
        &items[(self.next() as usize) % items.len()]
    }
}

fn fee_of(qty: f64, price: f64) -> f64 {
    (qty * price * 0.0005 * 10_000.0).round() / 10_000.0
}

fn new_position(symbol: &str, qty: f64, price: f64) -> Position {
    Position {
        ticker: symbol.into(),
        broker: Broker::Paper,
        source: PositionSource::Bot,
        shares: qty,
        avg_price: price,
        current_price: price,
        unrealized_pnl: 0.0,
        peak_price: price,
        stop_price: price * 0.94,
        updated_at: ts_now(),
        opened_at: ts_now(),
    }
}

fn open_market() -> quant_bot::safety::MarketStatus {
    let _ = market_status(chrono::Utc::now());
    quant_bot::safety::MarketStatus {
        is_open: true,
        state: "정규장 운영 중".into(),
        kst_window: "KST 23:30~06:00".into(),
        fractional_window: true,
        dst: "EDT".into(),
        holiday: None,
    }
}

// ---------------------------------------------------------------- 1) 무작위 매매 · 회계
#[test]
fn random_trading_never_breaks_accounting_or_cash() {
    let store = Store::memory().expect("db");
    let mut ledger = Ledger::new_paper(1_000.0);
    store.save_ledger(&ledger).unwrap();
    let mut rng = Lcg::new(2026_1125);
    let symbols = ["SPY", "QQQ", "NVDA", "AAPL", "MSFT", "SCHD"];
    let mut positions: HashMap<String, Position> = HashMap::new();
    let mut last_price: HashMap<String, f64> = HashMap::new();
    let mut buys = 0usize;
    let mut sells = 0usize;

    for step in 0..600 {
        let symbol = rng.pick(&symbols).to_string();
        let price = rng.f(5.0, 400.0);
        last_price.insert(symbol.clone(), price);
        let want_buy = rng.chance(0.55);
        let qty = rng.f(0.01, 3.0);

        if want_buy {
            let cost = qty * price + fee_of(qty, price);
            if cost > ledger.cash_usd {
                continue; // 엔진과 같은 규칙 — 현금보다 큰 주문은 내지 않는다
            }
            ledger.cash_usd -= cost;
            let pos = match positions.get(&symbol).cloned() {
                Some(old) => {
                    let total = old.shares + qty;
                    let avg = (old.shares * old.avg_price + qty * price) / total;
                    Position {
                        shares: total,
                        avg_price: avg,
                        current_price: price,
                        unrealized_pnl: (price - avg) * total,
                        peak_price: old.peak_price.max(price).max(avg),
                        updated_at: ts_now(),
                        ..old
                    }
                }
                None => new_position(&symbol, qty, price),
            };
            let trade = Trade {
                id: 0,
                timestamp: ts_now(),
                ticker: symbol.clone(),
                action: Side::Buy,
                price,
                qty,
                fee: fee_of(qty, price),
                pnl: 0.0,
                reason: "퍼징 매수".into(),
                market_condition: None,
                broker: Broker::Paper,
                source: PositionSource::Bot,
                order_id: None,
                status: "FILLED".into(),
                amount_usd: qty * price,
            };
            store.apply_fill_atomic(&ledger, &trade, Some(&pos), None).unwrap();
            positions.insert(symbol, pos);
            buys += 1;
        } else if let Some(old) = positions.get(&symbol).cloned() {
            let sell_qty = qty.min(old.shares);
            if sell_qty <= 1e-9 {
                continue;
            }
            ledger.cash_usd += sell_qty * price - fee_of(sell_qty, price);
            let remaining = old.shares - sell_qty;
            let trade = Trade {
                id: 0,
                timestamp: ts_now(),
                ticker: symbol.clone(),
                action: Side::Sell,
                price,
                qty: sell_qty,
                fee: fee_of(sell_qty, price),
                pnl: (price - old.avg_price) * sell_qty,
                reason: "퍼징 매도".into(),
                market_condition: None,
                broker: Broker::Paper,
                source: PositionSource::Bot,
                order_id: None,
                status: "FILLED".into(),
                amount_usd: sell_qty * price,
            };
            if remaining > 1e-6 {
                let pos = Position {
                    shares: remaining,
                    current_price: price,
                    unrealized_pnl: (price - old.avg_price) * remaining,
                    updated_at: ts_now(),
                    ..old.clone()
                };
                store.apply_fill_atomic(&ledger, &trade, Some(&pos), None).unwrap();
                positions.insert(symbol, pos);
            } else {
                store
                    .apply_fill_atomic(&ledger, &trade, None, Some(old.ticker.as_str()))
                    .unwrap();
                positions.remove(&symbol);
            }
            sells += 1;
        }

        // 20걸음마다 회계 항등식·현금을 확인한다(항등식은 최신가 기준).
        if step % 20 == 0 {
            for (sym, p) in positions.iter_mut() {
                let price = last_price.get(sym).copied().unwrap_or(p.current_price);
                p.current_price = price;
                p.unrealized_pnl = (price - p.avg_price) * p.shares;
                store.upsert_position(p).unwrap();
            }
            let acct = store.accounting_check(Broker::Paper);
            let stored = store.ledger(Broker::Paper).unwrap();
            assert!(stored.cash_usd >= -1e-6, "현금이 음수가 됐다: {}", stored.cash_usd);
            assert!(stored.cash_usd.is_finite());
            assert!(acct.diff.is_finite(), "회계 차이가 NaN");
            assert!(
                acct.ok,
                "step {step} 회계 불일치 {:.6} (현금 {:.4} · 평가 {:.4} · 실현 {:.4} · 미실현 {:.4} · 수수료 {:.4})",
                acct.diff, acct.cash, acct.stock_value, acct.realized_pnl, acct.unrealized_pnl, acct.fees
            );
            assert_eq!(acct.positions, positions.len(), "DB 포지션 수가 메모리와 다르다");
        }
    }
    assert!(buys > 20 && sells > 10, "체결이 너무 적어 의미 없는 실행: buys={buys} sells={sells}");
    let trades = store.trades(Some(Broker::Paper), 10_000);
    assert_eq!(trades.len(), buys + sells);
    assert!(trades.iter().all(|t| t.qty.is_finite() && t.price.is_finite() && t.fee >= 0.0));
}

// ---------------------------------------------------------------- 2) 안전 게이트 퍼징
#[test]
fn order_gate_never_lets_impossible_orders_through() {
    let limits = SafetyLimits::default();
    let market = open_market();
    let ctx = SafetyContext {
        limits: &limits,
        rate: 1_337.0,
        fee_rate: 0.0005,
        cash_usd: 45.0,
        budget_remaining_usd: 37.4,
        pending_buy_commitment_usd: 0.0,
        bot_held_qty: 0.5,
        last_same_side_minutes: None,
        daily_loss_pct: 0.0,
        buy_pause_reason: None,
        unresolved_order: None,
        market,
        entry: None,
        ignore_market_hours: true,
        min_trade_usd: 1.0,
    };
    let adversarial = [
        f64::NAN,
        f64::INFINITY,
        f64::NEG_INFINITY,
        -1.0,
        0.0,
        1e-9,
        1e-300,
        1e15,
        1e300,
        f64::MIN_POSITIVE,
    ];
    let mut rng = Lcg::new(77);
    let mut allowed = 0usize;
    for _ in 0..4_000 {
        let qty = if rng.chance(0.5) { *rng.pick(&adversarial) } else { rng.f(0.001, 5.0) };
        let price = if rng.chance(0.5) { *rng.pick(&adversarial) } else { rng.f(1.0, 500.0) };
        let side = if rng.chance(0.5) { Side::Buy } else { Side::Sell };
        let broker = if rng.chance(0.5) { Broker::Paper } else { Broker::Toss };
        let req = OrderRequest::new(broker, "SPY", side, qty, price);
        let r = check_order(&req, &ctx);
        let amount = req.amount_usd();
        if r.allowed {
            allowed += 1;
            assert!(qty.is_finite() && qty > 0.0, "통과한 주문의 수량이 비정상: {qty}");
            assert!(price.is_finite() && price > 0.0, "통과한 주문의 가격이 비정상: {price}");
            assert!(amount.is_finite() && amount > 0.0, "통과한 주문 금액이 비정상: {amount}");
            assert!(
                amount <= limits.max_order_usd + 1e-6,
                "1회 한도를 넘는 주문이 통과: {amount}"
            );
            if side == Side::Buy {
                assert!(
                    amount <= ctx.budget_remaining_usd + 1e-6,
                    "예산을 넘는 매수가 통과: {amount}"
                );
                assert!(amount + amount * 0.0005 <= ctx.cash_usd + 1e-6);
            } else {
                assert!(qty <= ctx.bot_held_qty + 1e-6, "봇 보유분보다 많은 매도가 통과");
            }
        }
    }
    assert!(allowed > 0, "정상 주문까지 모두 막혔다 — 퍼징 범위를 확인하세요");
}

// ---------------------------------------------------------------- 3) 미체결 예약 · 이중 지출
#[test]
fn pending_commitment_blocks_double_spend() {
    use quant_bot::model::OrderRecord;
    use quant_bot::safety::pending_buy_commitment;

    let open = |qty: f64, filled: f64, status: &str, symbol: &str| OrderRecord {
        id: 0,
        broker: Broker::Toss,
        client_order_id: None,
        order_id: None,
        symbol: symbol.into(),
        side: Side::Buy,
        qty,
        price: Some(10.0),
        order_type: "MARKET".into(),
        status: status.into(),
        filled_qty: filled,
        avg_fill_price: None,
        message: None,
        dry_run: false,
        created_at: ts_now(),
        updated_at: ts_now(),
    };
    let orders = vec![
        open(2.0, 0.5, "PARTIAL", "SPY"),
        open(1.0, 0.0, "UNKNOWN", "QQQ"),
        open(3.0, 0.0, "FILLED", "NVDA"),
        open(1.0, 0.0, "CANCELED", "AAPL"),
    ];
    // (2-0.5)*10 + 1*10 = $25, 체결·취소 건은 제외
    assert!((pending_buy_commitment(&orders, None) - 25.0).abs() < 1e-9);
    assert!((pending_buy_commitment(&orders, Some("SPY")) - 15.0).abs() < 1e-9);
    assert_eq!(pending_buy_commitment(&orders, Some("TSLA")), 0.0);

    // 현금 $40 에 예약 $25 가 있으면 $20 주문은 막힌다
    let limits = SafetyLimits::default();
    let market = open_market();
    let ctx = SafetyContext {
        limits: &limits,
        rate: 1_337.0,
        fee_rate: 0.0005,
        cash_usd: 40.0,
        budget_remaining_usd: 40.0,
        pending_buy_commitment_usd: 25.0,
        bot_held_qty: 0.0,
        last_same_side_minutes: None,
        daily_loss_pct: 0.0,
        buy_pause_reason: None,
        unresolved_order: None,
        market,
        entry: None,
        ignore_market_hours: false,
        min_trade_usd: 1.0,
    };
    let req = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.2, 100.0); // $20
    let r = check_order(&req, &ctx);
    assert!(!r.allowed);
    assert!(r.failed_rules().contains(&"봇 현금"), "{:?}", r.failed_rules());
}

// ---------------------------------------------------------------- 4) 손상 DB 복구
#[test]
fn corrupt_database_is_preserved_and_rebuilt() {
    let dir = std::env::temp_dir().join(format!("quantbot_fuzz_corrupt_{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("trading.db");
    // SQLite 헤더가 아닌 바이트 — 열면 "file is not a database" 가 난다.
    std::fs::write(&path, b"this is definitely not a sqlite database\n".repeat(64)).unwrap();
    let original = std::fs::read(&path).unwrap();

    let (store, report) = Store::open(&path).expect("손상 DB 는 백업 후 새로 열려야 한다");
    let msg = report.recovered.clone().expect("복구 사실이 보고돼야 한다");
    assert!(msg.contains("손상") || msg.contains("복구"), "{msg}");
    assert_eq!(report.integrity, "ok");
    // 백업 파일에 원본 바이트가 그대로 남아 있어야 한다
    let mut backups: Vec<PathBuf> = std::fs::read_dir(&dir)
        .unwrap()
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.file_name().map(|n| n.to_string_lossy().contains("corrupt")).unwrap_or(false))
        .collect();
    backups.sort();
    assert!(!backups.is_empty(), "원본 백업 파일이 없다");
    let saved = std::fs::read(&backups[0]).unwrap();
    assert_eq!(saved, original, "백업 내용이 원본과 다르다");
    // 새 DB 는 정상 동작
    store.set_setting("fuzz", "ok").unwrap();
    assert_eq!(store.get_setting("fuzz").as_deref(), Some("ok"));
    drop(store);
    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------- 5) 지표 · 백테스트 퍼징
#[test]
fn indicators_and_backtest_survive_garbage_prices() {
    let cfg = AppConfig::default();
    let base = NaiveDate::from_ymd_opt(2026, 1, 1).unwrap();
    let mut rng = Lcg::new(9_999);
    let nasty = [
        0.0,
        -5.0,
        f64::NAN,
        f64::INFINITY,
        1e300,
        1e-300,
        100.0,
    ];
    for _ in 0..200 {
        let len = (rng.next() % 120) as usize;
        let bars: Vec<Bar> = (0..len)
            .map(|i| {
                let close = if rng.chance(0.2) { *rng.pick(&nasty) } else { rng.f(1.0, 500.0) };
                Bar {
                    date: base + chrono::Duration::days(i as i64),
                    open: close,
                    high: if close.is_finite() { close * 1.01 } else { close },
                    low: if close.is_finite() { close * 0.99 } else { close },
                    close,
                    volume: rng.f(0.0, 1e9),
                }
            })
            .collect();
        // 패닉만 없으면 된다.
        let ind = compute_indicators(&bars, &cfg.params);
        if let Some(ind) = ind {
            if bars.iter().all(|b| b.close.is_finite() && b.close > 0.0) {
                assert!(ind.ema_fast.is_finite() && ind.ema_slow.is_finite());
                assert!(ind.sma_confirm.is_finite());
                if let Some(atr) = ind.atr {
                    assert!(atr.is_finite() && atr >= 0.0);
                }
                if let Some(rsi) = ind.rsi {
                    assert!((0.0..=100.0).contains(&rsi), "RSI 범위 이탈: {rsi}");
                }
            }
        }
        let result = backtest::run("FUZZ", &bars, &cfg.params, 100.0);
        assert!(result.end_equity.is_finite(), "백테스트 종료 자산이 NaN");
        assert!(result.max_drawdown_pct.is_finite() && result.max_drawdown_pct <= 0.0);
    }
}

// ---------------------------------------------------------------- 6) 설정값 오염
#[test]
fn random_config_values_are_sanitized_to_finite_defaults() {
    let mut rng = Lcg::new(31_415);
    let nasty = [f64::NAN, f64::INFINITY, f64::NEG_INFINITY, -1e18, 1e18, -0.0, 0.0];
    for _ in 0..300 {
        let mut cfg = AppConfig::default();
        cfg.params.atr_mult = *rng.pick(&nasty);
        cfg.params.risk_per_trade_pct = *rng.pick(&nasty);
        cfg.params.heat_pct = *rng.pick(&nasty);
        cfg.params.max_positions = (rng.next() % 100) as usize;
        cfg.limits.bot_budget_krw = *rng.pick(&nasty);
        cfg.limits.max_order_usd = *rng.pick(&nasty);
        cfg.limits.max_order_krw = *rng.pick(&nasty);
        cfg.limits.daily_loss_pct = *rng.pick(&nasty);
        cfg.limits.stale_max_age_min = *rng.pick(&nasty);
        cfg.usd_krw_rate = *rng.pick(&nasty);
        cfg.initial_capital_usd = *rng.pick(&nasty);
        let cfg = cfg.sanitized();
        assert!(cfg.params.atr_mult.is_finite() && cfg.params.atr_mult > 0.0);
        assert!(cfg.params.risk_per_trade_pct.is_finite() && cfg.params.risk_per_trade_pct > 0.0);
        assert!(cfg.params.heat_pct.is_finite() && cfg.params.heat_pct > 0.0);
        assert!(cfg.limits.bot_budget_krw.is_finite() && cfg.limits.bot_budget_krw >= 10_000.0);
        assert!(cfg.limits.max_order_usd.is_finite() && cfg.limits.max_order_usd > 0.0);
        assert!(cfg.limits.daily_loss_pct.is_finite() && cfg.limits.daily_loss_pct > 0.0);
        assert!(cfg.usd_krw_rate.is_finite() && cfg.usd_krw_rate >= 500.0);
        assert!(cfg.initial_capital_usd.is_finite() && cfg.initial_capital_usd > 0.0);
        assert!(!cfg.limits.live_unlock, "설정 정리 과정에서 실전 잠금이 풀리면 안 된다");
        assert!(cfg.budget_cap_usd().is_finite());
    }
}

// ---------------------------------------------------------------- 7) 표시·파싱
#[test]
fn display_and_parsing_never_panic_on_garbage() {
    let mut rng = Lcg::new(424_242);
    for _ in 0..2_000 {
        let len = (rng.next() % 40) as usize;
        let bytes: Vec<u8> = (0..len).map(|_| (rng.next() % 256) as u8).collect();
        let text = String::from_utf8_lossy(&bytes).to_string();
        let _ = parse_ts(&text);
        let _ = parse_date(&text);
        let _ = kst_str_to_utc(&text);
        let _ = fmt_usd(*rng.pick(&[f64::NAN, f64::INFINITY, -1e18, 0.0, 0.995, 1e15]));
        let _ = fmt_krw(*rng.pick(&[f64::NAN, f64::NEG_INFINITY, 1e18, -0.4]));
        let _ = fmt_pct(*rng.pick(&[f64::NAN, f64::INFINITY, -12.5]));
        let _ = fmt_shares(*rng.pick(&[f64::NAN, 1.0 / 3.0, -0.0]));
    }
    // 한글 멀티바이트에서 바이트 슬라이싱 패닉이 없어야 한다(v3.0 결함)
    for s in ["가", "가나다라마바사아자차카타파하", "2026-11-25 가나다", "🎉🎉🎉"] {
        let _ = parse_ts(s);
        let _ = parse_date(s);
    }
}

// ---------------------------------------------------------------- 8) 리포트 · DCA 극한값
#[test]
fn report_and_dca_survive_extreme_numbers() {
    let store = Store::memory().expect("db");
    let cfg = AppConfig::default();
    let mut data = SharedData::new(cfg.clone());
    data.equity_usd = f64::NAN;
    data.cash_usd = -1e12;
    data.today_pnl_usd = f64::INFINITY;
    data.total_pnl_usd = f64::NEG_INFINITY;
    data.fx.rate = f64::NAN;
    data.fx.stale = true;
    let r = report::build(&cfg, &data, &store);
    assert!(r.text.contains("총 자산"));
    assert!(!r.text.contains("NaN"), "리포트에 NaN 이 새어 나왔다: {}", r.text);
    assert!(!r.text.contains("inf"));

    let mut rng = Lcg::new(555);
    for _ in 0..300 {
        let random_equity = rng.f(1.0, 10_000.0);
        let equity = *rng.pick(&[f64::NAN, f64::INFINITY, -1e9, 0.0, random_equity]);
        let random_rate = rng.f(500.0, 3_000.0);
        let rate = *rng.pick(&[f64::NAN, 0.0, -1.0, random_rate]);
        let m = dca::compute(&[], &[], equity, rate, 50_000.0);
        assert!(m.equity_usd.is_finite() || m.equity_usd == 0.0);
        assert!(m.roi_pct.is_finite(), "ROI 가 NaN: equity={equity} rate={rate}");
        assert!(m.twr_pct.is_finite());
        assert!(m.mwr_annual_pct.is_finite());
        assert!(m.progress_pct(rate).is_finite());
        assert!(m.profit_krw(rate).is_finite());
    }
}

// ---------------------------------------------------------------- 9) 시장 시계 전수 확인
#[test]
fn market_clock_is_consistent_every_hour_of_two_years() {
    use chrono::{TimeZone, Utc};
    let start = Utc.with_ymd_and_hms(2025, 1, 1, 0, 0, 0).unwrap();
    let mut open_days = 0usize;
    let mut holiday_days = 0usize;
    for hour in 0..(24 * 730) {
        let t = start + chrono::Duration::hours(hour);
        let s = market_status(t);
        assert!(!s.state.is_empty());
        assert!(!s.kst_window.is_empty());
        assert!(s.dst.contains("EDT") || s.dst.contains("EST"), "dst={}", s.dst);
        if s.is_open {
            open_days += 1;
            assert!(s.holiday.is_none(), "휴장일인데 개장으로 판정: {t}");
        }
        if s.holiday.is_some() {
            holiday_days += 1;
        }
    }
    assert!(open_days > 0 && holiday_days > 0);
}

// ---------------------------------------------------------------- 10) 부분체결 잔여 보존
#[test]
fn partial_sell_keeps_the_remaining_shares() {
    let store = Store::memory().expect("db");
    let mut ledger = Ledger::new_paper(1_000.0);
    let mut pos = new_position("SPY", 1.0, 100.0);
    let buy_fee = fee_of(1.0, 100.0);
    ledger.cash_usd -= 100.0 + buy_fee;
    store.save_ledger(&ledger).unwrap();
    let buy = Trade {
        id: 0,
        timestamp: ts_now(),
        ticker: "SPY".into(),
        action: Side::Buy,
        price: 100.0,
        qty: 1.0,
        fee: buy_fee,
        pnl: 0.0,
        reason: "부분체결 테스트 매수".into(),
        market_condition: None,
        broker: Broker::Paper,
        source: PositionSource::Bot,
        order_id: None,
        status: "FILLED".into(),
        amount_usd: 100.0,
    };
    store.apply_fill_atomic(&ledger, &buy, Some(&pos), None).unwrap();

    // 0.4주만 체결된 매도 — 남은 0.6주가 사라지면 안 된다
    let sell_qty = 0.4;
    ledger.cash_usd += sell_qty * 110.0 - fee_of(sell_qty, 110.0);
    pos.shares -= sell_qty;
    pos.current_price = 110.0;
    pos.unrealized_pnl = (110.0 - 100.0) * pos.shares;
    let sell = Trade {
        id: 0,
        timestamp: ts_now(),
        ticker: "SPY".into(),
        action: Side::Sell,
        price: 110.0,
        qty: sell_qty,
        fee: fee_of(sell_qty, 110.0),
        pnl: (110.0 - 100.0) * sell_qty,
        reason: "부분체결".into(),
        market_condition: None,
        broker: Broker::Paper,
        source: PositionSource::Bot,
        order_id: Some("test-order".into()),
        status: "FILLED".into(),
        amount_usd: sell_qty * 110.0,
    };
    store.apply_fill_atomic(&ledger, &sell, Some(&pos), None).unwrap();

    let left = store.positions(Broker::Paper, true);
    assert_eq!(left.len(), 1);
    assert!((left[0].shares - 0.6).abs() < 1e-9, "남은 수량: {}", left[0].shares);
    assert_eq!(store.filled_qty_for_order("test-order"), sell_qty);
    let acct = store.accounting_check(Broker::Paper);
    assert!(acct.ok, "부분체결 후 회계 불일치 {:.6}", acct.diff);
}

// ---------------------------------------------------------------- 11) 소수점 매수 최소금액
#[test]
fn tiny_fractional_orders_are_blocked_before_the_broker() {
    let limits = SafetyLimits::default();
    let market = open_market();
    let ctx = SafetyContext {
        limits: &limits,
        rate: 1_337.0,
        fee_rate: 0.0005,
        cash_usd: 100.0,
        budget_remaining_usd: 50.0,
        pending_buy_commitment_usd: 0.0,
        bot_held_qty: 0.0,
        last_same_side_minutes: None,
        daily_loss_pct: 0.0,
        buy_pause_reason: None,
        unresolved_order: None,
        market,
        entry: None,
        ignore_market_hours: false,
        min_trade_usd: 1.0,
    };
    let tiny = OrderRequest::new(Broker::Toss, "SPY", Side::Buy, 0.0001, 100.0); // $0.01
    let r = check_order(&tiny, &ctx);
    assert!(!r.allowed);
    assert!(
        r.failed_rules().contains(&"최소 주문금액(토스)") || r.failed_rules().contains(&"1회 최대 주문 한도"),
        "{:?}",
        r.failed_rules()
    );
}
