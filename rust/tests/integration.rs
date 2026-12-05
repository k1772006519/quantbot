//! 통합 테스트 — DB·전략·안전장치·DCA 를 실제 앱과 같은 순서로 이어서 검증한다.
//!
//! 단위 테스트(각 모듈)와 달리 여기서는 "저장 → 계산 → 판정 → 기록" 흐름을 한 번에 확인한다.

use chrono::NaiveDate;
use quant_bot::config::{default_universe, AppConfig, RiskProfile, SafetyLimits};
use quant_bot::db::Store;
use quant_bot::dca;
use quant_bot::model::{
    Bar, Broker, Deposit, Ledger, Position, PositionSource, Side, Snapshot, Trade,
};
use quant_bot::safety::{
    check_order, market_status, OrderRequest, SafetyContext,
};
use quant_bot::strategy::{
    chandelier_stop, compute_indicators, evaluate_entry, evaluate_exit, position_target_usd,
    qty_for_target, trend_of, EntryInputs, Trend,
};
use quant_bot::util::ts_now;

fn bars_from(prices: &[f64]) -> Vec<Bar> {
    let base = NaiveDate::from_ymd_opt(2026, 1, 1).unwrap();
    prices
        .iter()
        .enumerate()
        .map(|(i, p)| Bar {
            date: base + chrono::Duration::days(i as i64),
            open: *p,
            high: p * 1.012,
            low: p * 0.988,
            close: *p,
            volume: 1_500.0,
        })
        .collect()
}

fn open_market() -> quant_bot::safety::MarketStatus {
    let m = market_status(chrono::Utc::now());
    // 테스트는 실행 시각과 무관해야 하므로 개장 상태를 직접 만든다.
    let _ = m;
    quant_bot::safety::MarketStatus {
        is_open: true,
        state: "정규장 운영 중".into(),
        kst_window: "KST 23:30~06:00".into(),
        fractional_window: true,
        dst: "서머타임(EDT)".into(),
        holiday: None,
    }
}

#[test]
fn strategy_pipeline_end_to_end() {
    let cfg = AppConfig::default();
    // 완만한 상승 90봉 → 지표 계산 → 진입 판정 → 사이징 → 수량
    let prices: Vec<f64> = (0..90).map(|i| 100.0 + i as f64 * 0.8).collect();
    let bars = bars_from(&prices);
    let ind = compute_indicators(&bars, &cfg.params).expect("지표 계산");
    assert!(ind.ema_fast > ind.ema_slow);
    assert!(ind.atr.unwrap() > 0.0);
    assert!(ind.rsi.unwrap() > 50.0);

    let price = *prices.last().unwrap();
    let entry = evaluate_entry(&EntryInputs {
        quote_price: price,
        prev_close: price * 0.995,
        quote_age_min: 1.0,
        ind: Some(&ind),
        params: &cfg.params,
        stale_max_age_min: cfg.limits.stale_max_age_min,
        max_gap_pct: cfg.limits.max_gap_pct,
        rsi_overbought: 100.0, // 단조 상승 시계열이라 RSI 가 100 까지 오른다(과매수 가드는 따로 단위테스트)
        vix_hot: false,
        regime_bear: false,
    });
    assert!(entry.allowed, "진입이 막혔다: {}", entry.reason);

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
    assert!(sizing.target_usd > 0.0, "사이징 실패: {}", sizing.blocked_reason);
    assert!(sizing.target_usd <= 50.0, "1회 한도(봇 예산) 이내여야 한다");
    let qty = qty_for_target(price, sizing.target_usd, 1.0, true);
    assert!(qty > 0.0);
    assert!((qty * price - sizing.target_usd).abs() < price * 0.001 + 0.01);

    // 스탑 설정 → 하락 시 청산
    let stop = chandelier_stop(price, price, ind.atr.unwrap(), cfg.params.atr_mult);
    assert!(stop < price && stop > 0.0);
    let exit = evaluate_exit(price, stop * 0.98, stop, Some(&ind), Some(10), &cfg.params);
    assert!(exit.should_sell);
    assert!(exit.reason.contains("ATR"));
    assert_eq!(trend_of(price, &ind), Trend::Bull);
}

#[test]
fn three_layer_isolation_from_db_to_order() {
    let store = Store::memory().expect("db");
    let cfg = AppConfig { mode: Broker::Toss, ..Default::default() };
    store.save_config(&cfg).unwrap();

    // 봇이 산 1주 + 사용자가 직접 산 1주
    let bot = Position {
        ticker: "SPY".into(),
        broker: Broker::Toss,
        source: PositionSource::Bot,
        shares: 1.0,
        avg_price: 100.0,
        current_price: 101.0,
        unrealized_pnl: 1.0,
        peak_price: 101.0,
        stop_price: 95.0,
        updated_at: ts_now(),
        opened_at: ts_now(),
    };
    let manual = Position {
        ticker: "AAPL".into(),
        source: PositionSource::Manual,
        ..bot.clone()
    };
    store.upsert_position(&bot).unwrap();
    store.upsert_position(&manual).unwrap();

    let bot_positions = store.positions(Broker::Toss, true);
    assert_eq!(bot_positions.len(), 1, "봇 보유분만 조회돼야 한다");
    assert_eq!(bot_positions[0].ticker, "SPY");

    let market = open_market();
    let limits = SafetyLimits::default();
    let base_ctx = || SafetyContext {
        limits: &limits,
        rate: 1_300.0,
        fee_rate: 0.0005,
        cash_usd: 40.0,
        budget_remaining_usd: 38.0,
        pending_buy_commitment_usd: 0.0,
        bot_held_qty: 1.0,
        last_same_side_minutes: None,
        daily_loss_pct: 0.0,
        buy_pause_reason: None,
        unresolved_order: None,
        market: market.clone(),
        entry: None,
        ignore_market_hours: false,
        min_trade_usd: 1.0,
    };

    // ③ 실전 잠금: 잠금 상태에서는 토스 주문이 통과하지 않는다(드라이런).
    let live_buy = OrderRequest::new(Broker::Toss, "QQQ", Side::Buy, 0.2, 100.0);
    let r = check_order(&live_buy, &base_ctx());
    assert!(!r.allowed);
    assert!(r.failed_rules().contains(&"실전 잠금 스위치"));

    // 같은 주문을 모의 브로커로 내면 통과한다
    let paper_buy = OrderRequest::new(Broker::Paper, "QQQ", Side::Buy, 0.2, 100.0);
    assert!(check_order(&paper_buy, &base_ctx()).allowed);

    // ① 봇 보유분만 매도: 사용자가 직접 산 AAPL 은 봇이 팔 수 없다
    let manual_sell = OrderRequest::new(Broker::Toss, "AAPL", Side::Sell, 1.0, 200.0);
    let mut ctx = base_ctx();
    ctx.bot_held_qty = 0.0;
    let r = check_order(&manual_sell, &ctx);
    assert!(!r.allowed);
    assert!(r.failed_rules().contains(&"봇 보유분만 매도"));

    // ② 예산 상한: 봇 예산 남은 $38 보다 큰 $60 주문은 막는다
    let too_big = OrderRequest::new(Broker::Paper, "SPY", Side::Buy, 0.6, 100.0);
    let r = check_order(&too_big, &base_ctx());
    assert!(!r.allowed);
    assert!(r.failed_rules().contains(&"봇 예산 상한"));

    // 실전 잠금을 풀어도 예산·한도·장 시간은 그대로 적용된다
    let unlocked = SafetyLimits { live_unlock: true, ..Default::default() };
    let unlocked_ctx = SafetyContext { limits: &unlocked, ..base_ctx() };
    let r = check_order(&live_buy, &unlocked_ctx.clone_with_budget(38.0).with_market(open_market()));
    // live_buy 는 $20 이므로 예산/한도/시간을 모두 만족해야 한다
    assert!(r.allowed, "차단 사유: {:?}", r.blocked_reason());
}

trait CtxExt<'a> {
    fn clone_with_budget(&self, budget: f64) -> SafetyContext<'a>;
    fn with_market(&self, market: quant_bot::safety::MarketStatus) -> SafetyContext<'a>;
}

impl<'a> CtxExt<'a> for SafetyContext<'a> {
    fn clone_with_budget(&self, budget: f64) -> SafetyContext<'a> {
        SafetyContext {
            limits: self.limits,
            rate: self.rate,
            fee_rate: self.fee_rate,
            cash_usd: self.cash_usd,
            budget_remaining_usd: budget,
            pending_buy_commitment_usd: self.pending_buy_commitment_usd,
            bot_held_qty: self.bot_held_qty,
            last_same_side_minutes: self.last_same_side_minutes,
            daily_loss_pct: self.daily_loss_pct,
            buy_pause_reason: self.buy_pause_reason.clone(),
            unresolved_order: self.unresolved_order.clone(),
            market: self.market.clone(),
            entry: self.entry,
            ignore_market_hours: self.ignore_market_hours,
            min_trade_usd: self.min_trade_usd,
        }
    }

    fn with_market(&self, market: quant_bot::safety::MarketStatus) -> SafetyContext<'a> {
        let mut c = self.clone_with_budget(self.budget_remaining_usd);
        c.market = market;
        c
    }
}

#[test]
#[allow(clippy::field_reassign_with_default)]
fn nan_and_infinity_never_reach_an_order() {
    let limits = SafetyLimits::default();
    let market = open_market();
    let ctx = SafetyContext {
        limits: &limits,
        rate: 1_300.0,
        fee_rate: 0.0005,
        cash_usd: 1_000.0,
        budget_remaining_usd: 50.0,
        pending_buy_commitment_usd: 0.0,
        bot_held_qty: 1.0,
        last_same_side_minutes: None,
        daily_loss_pct: 0.0,
        buy_pause_reason: None,
        unresolved_order: None,
        market,
        entry: None,
        ignore_market_hours: false,
        min_trade_usd: 1.0,
    };
    let bad_values = [
        (f64::NAN, 100.0),
        (1.0, f64::NAN),
        (f64::INFINITY, 100.0),
        (1.0, f64::NEG_INFINITY),
        (0.0, 100.0),
        (1.0, 0.0),
    ];
    for (qty, price) in bad_values {
        let req = OrderRequest::new(Broker::Toss, "SPY", Side::Buy, qty, price);
        let r = check_order(&req, &ctx);
        assert!(!r.allowed, "비정상 값이 통과했다: qty={qty}, price={price}");
        assert!(r.blocked_reason().contains("주문 파라미터") || r.blocked_reason().contains("실전"));
    }

    // 설정값에 NaN 이 들어와도 기본값으로 되돌아간다
    let mut cfg = AppConfig::default();
    cfg.params.atr_mult = f64::NAN;
    cfg.limits.bot_budget_krw = f64::INFINITY;
    cfg.usd_krw_rate = f64::NAN;
    let cfg = cfg.sanitized();
    assert_eq!(cfg.params.atr_mult, 3.0);
    assert_eq!(cfg.limits.bot_budget_krw, 50_000.0);
    assert_eq!(cfg.usd_krw_rate, 1_337.0);
}

#[test]
fn db_records_feed_dca_metrics() {
    let store = Store::memory().expect("db");
    let broker = Broker::Paper;
    // 주간 5만 원씩 두 번 입금
    for (date, krw) in [("2026-11-01 09:00:00", 50_000.0), ("2026-11-08 09:00:00", 50_000.0)] {
        let dep = Deposit {
            id: 0,
            timestamp: date.into(),
            amount_krw: krw,
            amount_usd: krw / 1_300.0,
            exchange_rate: 1_300.0,
            total_deposited_krw: krw,
            note: "주간 적립".into(),
            broker,
        };
        store.insert_deposit(&dep).unwrap();
    }
    assert!((store.deposited_krw(broker) - 100_000.0).abs() < 1e-6);

    for (date, equity) in [
        (NaiveDate::from_ymd_opt(2026, 11, 1).unwrap(), 38.46),
        (NaiveDate::from_ymd_opt(2026, 11, 8).unwrap(), 80.0),
    ] {
        let snap = Snapshot {
            date,
            total_equity: equity,
            cash: equity,
            stock_value: 0.0,
            daily_return_pct: 0.0,
            cumulative_return_pct: 0.0,
            holdings_summary: String::new(),
            notes: String::new(),
            broker,
        };
        store.upsert_snapshot(&snap).unwrap();
    }

    let deposits = store.deposits(broker);
    let snapshots = store.snapshots(broker, 100);
    let metrics = dca::compute(&deposits, &snapshots, 85.0, 1_300.0, 50_000.0);
    assert!((metrics.principal_usd - 76.92).abs() < 0.05, "principal={}", metrics.principal_usd);
    assert!(metrics.profit_usd > 0.0, "profit={}", metrics.profit_usd);
    assert!(metrics.roi_pct > 0.0);
    assert!(metrics.points.len() >= 2);
    assert!(metrics.progress_pct(1_300.0) > 0.0);
}

#[test]
fn schema_matches_python_quant_bot() {
    // quant-bot/database.py 가 만드는 테이블 이름과 반드시 같아야 한다.
    let store = Store::memory().expect("db");
    let required = [
        "portfolio",
        "positions",
        "trades",
        "daily_snapshots",
        "strategy_versions",
        "ai_reflections",
        "settings",
        "deposits",
        "bot_ledgers",
        "orders",
        "broker_holdings",
        "broker_snapshots",
        "safety_events",
        "decision_logs",
        "bot_risk_state",
    ];
    let path = std::env::temp_dir().join(format!("quantbot_schema_{}.db", std::process::id()));
    drop(store);
    let (store, report) = Store::open(&path).expect("open");
    assert!(report.integrity == "ok");
    let conn = rusqlite::Connection::open(&path).expect("raw open");
    for table in required {
        let exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?1",
                [table],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(exists, 1, "테이블 누락: {table}");
    }
    // 핵심 컬럼(파이썬 v2.4 와 동일)
    let mut stmt = conn.prepare("PRAGMA table_info(trades)").unwrap();
    let cols: Vec<String> = stmt
        .query_map([], |r| r.get::<_, String>(1))
        .unwrap()
        .filter_map(|r| r.ok())
        .collect();
    for col in ["broker", "source", "order_id", "status", "amount_usd"] {
        assert!(cols.contains(&col.to_string()), "trades.{col} 누락");
    }
    drop(store);
    std::fs::remove_file(&path).ok();
}

#[test]
fn paper_ledger_accounting_is_consistent() {
    let store = Store::memory().expect("db");
    let broker = Broker::Paper;
    let mut ledger = Ledger::new_paper(1_000.0);
    store.save_ledger(&ledger).unwrap();

    // 매수 0.5주 @ $100 (수수료 0.05%)
    let fee = 0.5 * 100.0 * 0.0005;
    ledger.cash_usd -= 0.5 * 100.0 + fee;
    let pos = Position {
        ticker: "SPY".into(),
        broker,
        source: PositionSource::Bot,
        shares: 0.5,
        avg_price: 100.0,
        current_price: 100.0,
        unrealized_pnl: 0.0,
        peak_price: 100.0,
        stop_price: 94.0,
        updated_at: ts_now(),
        opened_at: ts_now(),
    };
    store.upsert_position(&pos).unwrap();
    store.save_ledger(&ledger).unwrap();

    let stored = store.ledger(broker).unwrap();
    let equity = stored.cash_usd + pos.shares * 100.0;
    assert!((equity - (1_000.0 - fee)).abs() < 1e-9, "equity={equity}");

    // 매도 0.5주 @ $110
    let sell_fee = 0.5 * 110.0 * 0.0005;
    let mut ledger = stored;
    ledger.cash_usd += 0.5 * 110.0 - sell_fee;
    let pnl = (110.0 - 100.0) * 0.5 - sell_fee;
    store.delete_position(broker, "SPY").unwrap();
    store.save_ledger(&ledger).unwrap();
    store
        .insert_trade(&Trade {
            id: 0,
            timestamp: ts_now(),
            ticker: "SPY".into(),
            action: Side::Sell,
            price: 110.0,
            qty: 0.5,
            fee: sell_fee,
            pnl,
            reason: "ATR 트레일링 스탑".into(),
            market_condition: Some("WIN".into()),
            broker,
            source: PositionSource::Bot,
            order_id: None,
            status: "FILLED".into(),
            amount_usd: 55.0,
        })
        .unwrap();

    let final_cash = store.ledger(broker).unwrap().cash_usd;
    // 최종 현금 = 시작현금 - 매수금액 - 매수수수료 + 매도대금 - 매도수수료
    assert!((final_cash - (1_000.0 + pnl - fee)).abs() < 1e-9, "final={final_cash}");
    assert!(store.positions(broker, false).is_empty());
    assert_eq!(store.trades(Some(broker), 10).len(), 1);
}

#[test]
fn risk_profiles_and_config_round_trip() {
    let store = Store::memory().expect("db");
    let mut cfg = AppConfig::default();
    cfg.profile = RiskProfile::Aggressive;
    cfg.params = cfg.profile.apply(&cfg.params);
    cfg.universe = default_universe();
    store.save_config(&cfg).unwrap();
    let loaded = store.load_config();
    assert_eq!(loaded.profile, RiskProfile::Aggressive);
    assert_eq!(loaded.params.max_positions, 6);
    assert_eq!(loaded.universe.len(), 7);
    assert!(!loaded.limits.live_unlock);
    assert_eq!(loaded.limits.bot_budget_krw, 50_000.0);
}
