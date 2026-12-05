//! 실네트워크 검증(기본 실행에서는 건너뛴다).
//!
//! 실행: `cargo test --test live_network -- --ignored --nocapture`
//! 네이버/야후 등 외부 응답 형식이 바뀌면 여기서 먼저 드러난다.

use quant_bot::config::StrategyParams;
use quant_bot::market::{MarketClient, FxRate};
use quant_bot::strategy::{compute_indicators, regime_bear};

#[tokio::test]
#[ignore]
async fn yahoo_returns_real_bars_and_quote() {
    let client = MarketClient::new().expect("client");
    let bars = client.bars("SPY", "6mo").await.expect("SPY bars");
    assert!(bars.len() > 100, "봉 개수 {}", bars.len());
    let last = bars.last().unwrap();
    assert!(last.close > 50.0 && last.close.is_finite());
    assert!(last.high >= last.low);

    let quote = client.quote("SPY").await.expect("SPY quote");
    assert!(quote.price > 0.0);
    println!("SPY 현재가 ${:.2} (전일 ${:.2})", quote.price, quote.prev_close);

    let ind = compute_indicators(&bars, &StrategyParams::default());
    // 6개월치는 SMA50 까지 계산된다
    let ind = ind.expect("indicators");
    println!(
        "EMA10 {:.2} / EMA30 {:.2} / SMA50 {:.2} / ATR {:.2} / RSI {:.1}",
        ind.ema_fast,
        ind.ema_slow,
        ind.sma_confirm,
        ind.atr.unwrap_or(0.0),
        ind.rsi.unwrap_or(0.0)
    );
    assert!(ind.sma_confirm > 0.0);
    assert!(regime_bear(&bars, 100) == (bars.last().unwrap().close < quant_bot::strategy::sma_last(&bars.iter().map(|b| b.close).collect::<Vec<_>>(), 100).unwrap()));
}

#[tokio::test]
#[ignore]
async fn yahoo_gives_usdkrw_and_vix() {
    let client = MarketClient::new().expect("client");
    let rate = client.fx_usdkrw().await.expect("fx");
    println!("USD/KRW = {rate:.2}");
    assert!(rate > 800.0 && rate < 2_000.0, "rate={rate}");

    let vix = client.vix_bars().await.expect("vix");
    let last = vix.last().unwrap().close;
    println!("VIX = {last:.2}");
    assert!(last > 5.0 && last < 100.0);

    let mut fx = FxRate::default();
    fx.update(Ok(rate));
    assert!(!fx.stale);
}

#[tokio::test]
#[ignore]
async fn fx_tracker_keeps_last_good_value_when_network_fails() {
    let client = MarketClient::with_base("https://invalid.invalid").expect("client");
    let mut fx = FxRate::default();
    fx.update(Ok(1_337.5));
    let err = client.fx_usdkrw().await;
    assert!(err.is_err(), "없는 주소는 실패해야 한다");
    fx.update(err);
    assert_eq!(fx.rate, 1_337.5, "실패해도 이전 정상값 유지");
    assert!(fx.stale, "stale 표시가 켜져야 한다");
}

#[tokio::test]
#[ignore]
async fn toss_without_credentials_fails_clearly() {
    use quant_bot::config::TossConfig;
    let client = quant_bot::toss::TossClient::new(&TossConfig::default()).expect("client");
    assert!(!client.is_configured());
    let err = client.buying_power().await.expect_err("자격증명 없으면 실패");
    let msg = err.to_string();
    println!("토스 오류 메시지: {msg}");
    assert!(msg.contains("Client ID"));
}

#[tokio::test]
#[ignore]
#[allow(clippy::field_reassign_with_default)]
async fn paper_cycle_runs_end_to_end_against_live_market() {
    // 엔진 한 사이클(시세 → 포지션 → 청산 → 진입 → 스냅샷)을 임시 DB 로 실제 실행한다.
    // 주문은 모의(PAPER) 원장에서만 일어나고, 실전 설정·외부 주문은 건드리지 않는다.
    use std::sync::{Arc, Mutex};

    use quant_bot::db::Store;
    use quant_bot::engine::{Engine, SharedData};
    use quant_bot::model::Broker;

    let dir = std::env::temp_dir().join(format!("qb_cycle_{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("trading.db");
    let (store, report) = Store::open(&path).expect("temp db");
    assert_eq!(report.integrity, "ok");

    let mut cfg = quant_bot::config::AppConfig::default();
    cfg.mode = Broker::Paper;
    cfg.universe = vec!["SPY".into()];
    cfg.initial_capital_usd = 100.0;
    cfg.limits.live_unlock = false;
    store.save_config(&cfg).unwrap();
    let store = Arc::new(Mutex::new(store));
    let shared = Arc::new(Mutex::new(SharedData::new(cfg.clone())));

    let mut engine = Engine::new(store.clone(), &cfg).expect("engine");
    let cycle = engine.run_cycle(&cfg, &shared).await;
    println!(
        "사이클: 매수 {} / 매도 {} / 차단 {} / 메모 {:?} / 오류 {:?}",
        cycle.buys, cycle.sells, cycle.blocked, cycle.notes, cycle.error
    );
    assert!(cycle.error.is_none(), "사이클 오류: {:?}", cycle.error);
    assert!(!cycle.finished_at.is_empty());

    {
        let s = shared.lock().unwrap();
        assert!(s.equity_usd > 0.0 && s.equity_usd.is_finite(), "equity={}", s.equity_usd);
        assert!(s.fx.rate > 800.0 && s.fx.rate < 2_000.0, "fx={}", s.fx.rate);
        assert!(s.last_update.is_some());
        assert!(s.dca.is_some(), "적립 지표가 계산돼야 한다");
        println!(
            "자산 ${:.2} · 현금 ${:.2} · 환율 {:.2} · 보유 {}종목",
            s.equity_usd,
            s.cash_usd,
            s.fx.rate,
            s.positions.len()
        );
    }
    {
        let st = store.lock().unwrap();
        assert!(st.ledger(Broker::Paper).is_some(), "원장이 만들어져야 한다");
        assert!(!st.snapshots(Broker::Paper, 5).is_empty(), "스냅샷이 남아야 한다");
        let acct = st.accounting_check(Broker::Paper);
        assert!(acct.ok, "회계 불일치 {:.6}", acct.diff);
        // 실전 잠금은 그대로여야 한다
        assert!(!st.load_config().limits.live_unlock);
    }
    std::fs::remove_dir_all(&dir).ok();
}
