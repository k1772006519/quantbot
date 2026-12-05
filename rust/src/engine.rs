//! 매매 엔진 — 한 사이클(시세 → 포지션 갱신 → 청산 → 진입 → 기록)
//!
//! 모의(PAPER)는 내부 원장으로 즉시 체결하고, 실전(TOSS)은 안전 게이트를 모두 통과한
//! 주문만 전송한다. 실전 잠금이 풀리지 않았으면 **드라이런**으로 기록만 남긴다.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use anyhow::{anyhow, Result};
use chrono::{DateTime, Duration as ChronoDuration, Utc};

use crate::ai::{AiClient, AiText};
use crate::config::{correlation_group, AppConfig, AiProvider};
use crate::dca::{self, DcaMetrics};
use crate::db::Store;
use crate::market::{FxRate, MarketClient};
use crate::model::{
    BotStatus, Broker, BrokerHolding, CycleReport, DecisionLog, Ledger, OrderRecord, Position,
    PositionSource, RiskState, SafetyEvent, Side, Snapshot, Trade,
};
use crate::safety::{
    check_order, market_status_with_cutoff, pending_buy_commitment, MarketStatus, OrderRequest,
    SafetyContext,
};
use crate::strategy::{
    chandelier_stop, compute_indicators, evaluate_entry, evaluate_exit, open_risk_usd,
    position_target_usd, qty_for_target, regime_bear, trail_mult, EntryInputs, Indicators, Trend,
};
use crate::toss::TossClient;
use crate::util::{
    days_between, finite, fmt_krw, fmt_usd, parse_ts, safe_num, ts_now, ts_from_utc,
    valid_price,
};

/// UI 가 읽는 공유 상태.
#[derive(Clone)]
pub struct SharedData {
    pub config: AppConfig,
    pub ai_api_key: String,
    pub status: BotStatus,
    pub market: MarketStatus,
    pub fx: FxRate,
    pub equity_usd: f64,
    pub cash_usd: f64,
    pub today_pnl_usd: f64,
    pub total_pnl_usd: f64,
    pub positions: Vec<Position>,
    pub ai_views: HashMap<String, AiText>,
    pub dca: Option<DcaMetrics>,
    pub trades: Vec<Trade>,
    pub decisions: Vec<DecisionLog>,
    pub orders: Vec<OrderRecord>,
    pub safety_events: Vec<SafetyEvent>,
    pub broker_holdings: Vec<BrokerHolding>,
    pub report: Option<CycleReport>,
    pub regime_bear: bool,
    pub vix_level: Option<f64>,
    pub today_trade_count: usize,
    pub log: Vec<String>,
    pub last_update: Option<DateTime<Utc>>,
    pub startup_note: String,
    pub next_cycle_secs: u64,
    /// 입금(적립) 기록 건수 — 설정 화면 표시용.
    pub deposit_count: usize,
}

impl SharedData {
    pub fn new(config: AppConfig) -> SharedData {
        let market = market_status_with_cutoff(Utc::now(), config.limits.fractional_cutoff_min);
        let fx = FxRate::fallback(config.usd_krw_rate, "아직 조회 전");
        SharedData {
            config,
            ai_api_key: String::new(),
            status: BotStatus::Stopped,
            market,
            fx,
            equity_usd: 0.0,
            cash_usd: 0.0,
            today_pnl_usd: 0.0,
            total_pnl_usd: 0.0,
            positions: Vec::new(),
            ai_views: HashMap::new(),
            dca: None,
            trades: Vec::new(),
            decisions: Vec::new(),
            orders: Vec::new(),
            safety_events: Vec::new(),
            broker_holdings: Vec::new(),
            report: None,
            regime_bear: false,
            vix_level: None,
            today_trade_count: 0,
            log: Vec::new(),
            last_update: None,
            startup_note: String::new(),
            next_cycle_secs: 0,
            deposit_count: 0,
        }
    }

    pub fn push_log(&mut self, line: impl Into<String>) {
        let stamp = crate::util::now_kst().format("%H:%M:%S").to_string();
        self.log.push(format!("[{stamp}] {}", line.into()));
        if self.log.len() > 300 {
            let drop = self.log.len() - 300;
            self.log.drain(0..drop);
        }
    }

    pub fn equity_krw(&self) -> f64 {
        self.equity_usd * self.fx.rate
    }

    pub fn active_broker(&self) -> Broker {
        self.config.mode
    }
}

/// 대조로 발견된 체결(원장 반영 대기).
#[derive(Clone, Debug)]
struct ReconciledFill {
    broker: Broker,
    symbol: String,
    side: Side,
    qty: f64,
    price: f64,
    order_id: String,
}

/// 더 이상 변하지 않는 주문 상태인가.
fn is_terminal_status(status: &str) -> bool {
    matches!(
        status.trim().to_uppercase().as_str(),
        "FILLED" | "CANCELED" | "CANCELLED" | "REJECTED" | "EXPIRED" | "FAILED" | "DRY_RUN"
    )
}

/// 엔진.
pub struct Engine {    store: Arc<Mutex<Store>>,
    market: MarketClient,
    ai: AiClient,
    toss: Option<TossClient>,
    bars_cache: HashMap<String, (DateTime<Utc>, Vec<crate::model::Bar>)>,
    fx: FxRate,
    cached_spy: Option<Vec<crate::model::Bar>>,
    cached_spy_at: Option<DateTime<Utc>>,
    cached_vix: Option<f64>,
    cached_vix_at: Option<DateTime<Utc>>,
}

impl Engine {
    pub fn new(store: Arc<Mutex<Store>>, config: &AppConfig) -> Result<Engine> {
        let toss = if config.toss.is_configured() {
            TossClient::new(&config.toss).ok()
        } else {
            None
        };
        Ok(Engine {
            store,
            market: MarketClient::new()?,
            ai: AiClient::new()?,
            toss,
            bars_cache: HashMap::new(),
            fx: FxRate::fallback(config.usd_krw_rate, "아직 조회 전"),
            cached_spy: None,
            cached_spy_at: None,
            cached_vix: None,
            cached_vix_at: None,
        })
    }

    pub fn fx(&self) -> &FxRate {
        &self.fx
    }

    fn with_store<T>(&self, f: impl FnOnce(&Store) -> T) -> T {
        let guard = self.store.lock().unwrap_or_else(|e| e.into_inner());
        f(&guard)
    }

    // ------------------------------------------------------------ 시세
    async fn quote_for(&self, symbol: &str, broker: Broker, cfg: &AppConfig) -> Option<crate::model::Quote> {
        // 실전 모드에서 토스가 설정돼 있으면 토스 시세를 우선 사용한다(체결 기준과 동일).
        if broker == Broker::Toss {
            if let Some(toss) = &self.toss {
                if toss.is_configured() {
                    if let Ok(prices) = toss.prices(&[symbol.to_string()]).await {
                        if let Some(price) = prices.get(&symbol.to_uppercase()).copied() {
                            if valid_price(price).is_some() {
                                return Some(crate::model::Quote {
                                    symbol: symbol.to_uppercase(),
                                    price,
                                    prev_close: 0.0,
                                    as_of: Utc::now(),
                                    source: "Toss".to_string(),
                                });
                            }
                        }
                    }
                }
            }
        }
        let _ = cfg;
        self.market.quote(symbol).await.ok()
    }

    async fn bars_for(&mut self, symbol: &str) -> Option<Vec<crate::model::Bar>> {
        let key = symbol.to_uppercase();
        if let Some((at, bars)) = self.bars_cache.get(&key) {
            if (*at - Utc::now()).num_minutes().abs() < 30 && !bars.is_empty() {
                return Some(bars.clone());
            }
        }
        match self.market.bars(&key, "1y").await {
            Ok(bars) => {
                self.bars_cache.insert(key, (Utc::now(), bars.clone()));
                Some(bars)
            }
            Err(_) => self.bars_cache.get(&key).map(|(_, b)| b.clone()),
        }
    }

    async fn refresh_market_context(&mut self, cfg: &AppConfig) -> (bool, Option<f64>) {
        // SPY: 시장 레짐(약세장이면 트레일을 조인다)
        let need_spy = self
            .cached_spy_at
            .map(|t| (Utc::now() - t).num_minutes() > 60)
            .unwrap_or(true);
        if need_spy || self.cached_spy.is_none() {
            if let Ok(bars) = self.market.spy_bars().await {
                self.cached_spy = Some(bars);
                self.cached_spy_at = Some(Utc::now());
            }
        }
        let bear = self
            .cached_spy
            .as_ref()
            .map(|b| regime_bear(b, 200))
            .unwrap_or(false);

        let need_vix = self
            .cached_vix_at
            .map(|t| (Utc::now() - t).num_minutes() > 30)
            .unwrap_or(true);
        if need_vix || self.cached_vix.is_none() {
            if let Ok(bars) = self.market.vix_bars().await {
                self.cached_vix = bars.last().map(|b| b.close);
                self.cached_vix_at = Some(Utc::now());
            }
        }
        let _ = cfg;
        (bear, self.cached_vix)
    }

    async fn refresh_fx(&mut self, cfg: &AppConfig) -> FxRate {
        let result = self.market.fx_usdkrw().await;
        match result {
            Ok(v) => {
                self.fx.update(Ok(v));
                self.with_store(|s| {
                    let _ = s.set_setting("usd_krw_rate", &format!("{:.4}", v));
                });
            }
            Err(e) => {
                if self.fx.rate <= 0.0 {
                    self.fx = FxRate::fallback(cfg.usd_krw_rate, e.to_string());
                } else {
                    self.fx.update(Err(e));
                }
            }
        }
        self.fx.clone()
    }

    // ------------------------------------------------------------ 원장
    fn ensure_ledger(&self, cfg: &AppConfig, broker: Broker) -> Ledger {
        let existing = self.with_store(|s| s.ledger(broker));
        if let Some(l) = existing {
            return l;
        }
        let l = match broker {
            Broker::Paper => Ledger::new_paper(cfg.initial_capital_usd),
            Broker::Toss => Ledger::new_toss(cfg.budget_cap_usd()),
        };
        self.with_store(|s| {
            let _ = s.save_ledger(&l);
        });
        l
    }

    fn equity_of(&self, ledger: &Ledger, positions: &[Position]) -> f64 {
        let stock: f64 = positions
            .iter()
            .map(|p| if p.current_price.is_finite() { p.shares * p.current_price } else { 0.0 })
            .sum();
        let cash = finite(ledger.cash_usd).unwrap_or(0.0);
        safe_num(cash + stock, 0.0)
    }

    /// 실시간 환율로 환산한 봇 예산 상한(달러).
    fn budget_cap_usd(&self, cfg: &AppConfig) -> f64 {
        cfg.limits.budget_cap_usd(self.fx.rate)
    }

    /// 봇 예산을 이미 얼마나 썼는지(달러).
    ///
    /// 모의: 원장 현금 감소분(수수료 포함).
    /// 실전: 봇이 보유한 BOT 포지션의 원가 합계 — 토스 원장의 cash 는 증권사 매수 가능 금액이라
    ///       쓸 수 없다(예전 구현이 이걸 써서 5만 원 상한이 누적되지 않았다).
    fn budget_used_usd(&self, broker: Broker, ledger: &Ledger) -> f64 {
        match broker {
            Broker::Paper => (ledger.initial_capital_usd - ledger.cash_usd).max(0.0),
            Broker::Toss => self.with_store(|s| s.bot_capital_deployed_usd(broker)),
        }
    }

    /// 남은 봇 예산(달러).
    fn budget_remaining_usd(&self, cfg: &AppConfig, broker: Broker, ledger: &Ledger) -> f64 {
        (self.budget_cap_usd(cfg) - self.budget_used_usd(broker, ledger)).max(0.0)
    }

    // ------------------------------------------------------------ 사이클
    pub async fn run_cycle(&mut self, cfg: &AppConfig, shared: &Arc<Mutex<SharedData>>) -> CycleReport {
        let mut report = CycleReport {
            started_at: ts_now(),
            ..Default::default()
        };
        let broker = cfg.mode;
        let market = market_status_with_cutoff(Utc::now(), cfg.limits.fractional_cutoff_min);
        let (bear, vix) = self.refresh_market_context(cfg).await;
        let fx = self.refresh_fx(cfg).await;
        self.log(shared, format!("사이클 시작 · {} · 환율 {}", market.state, fx.label()));

        let mut ledger = self.ensure_ledger(cfg, broker);
        let mut positions = self.with_store(|s| s.positions(broker, false));
        let universe = cfg.universe.clone();

        // 0-1) 미확정 주문 대조·정리(실전만) — 현금 예약이 영원히 남지 않도록 한다.
        self.reconcile_open_orders(cfg, shared).await;

        // 1) 시세 갱신
        let mut symbols: Vec<String> = universe.clone();
        for p in &positions {
            if !symbols.contains(&p.ticker) {
                symbols.push(p.ticker.clone());
            }
        }
        let mut quotes: HashMap<String, (f64, f64, DateTime<Utc>)> = HashMap::new();
        for sym in &symbols {
            if let Some(q) = self.quote_for(sym, broker, cfg).await {
                if valid_price(q.price).is_some() {
                    quotes.insert(sym.to_uppercase(), (q.price, q.prev_close, q.as_of));
                }
            }
        }
        if quotes.is_empty() {
            report.error = Some("시세를 하나도 가져오지 못했습니다(네트워크 확인)".to_string());
            self.log(shared, "시세 조회 실패 — 주문 없이 이번 사이클을 건너뜁니다(마지막 시세로 화면 유지)");
            // 시세를 못 받아도 화면은 마지막 상태로 보여 준다(예전에는 아무것도 갱신하지 않았다).
            let equity_now = self.equity_of(&ledger, &positions);
            self.save_snapshot(cfg, broker, &ledger, &positions, equity_now);
            self.publish(cfg, &market, &fx, &ledger, &positions, bear, vix, Vec::new(), shared, &report);
            return self.finish_report(report, shared);
        }

        // 2) 실전 계좌 잔고/보유(읽기 전용)
        let mut broker_holdings: Vec<BrokerHolding> = Vec::new();
        if broker == Broker::Toss {
            if let Some(toss) = &self.toss {
                if toss.is_configured() && cfg.limits.live_unlock {
                    if let Ok(cash) = toss.buying_power().await {
                        ledger.cash_usd = cash;
                    }
                    if let Ok(h) = toss.holdings().await {
                        broker_holdings = h;
                    }
                }
            }
        }

        // 2-1) 당일 시작 자산 기록(일일 손실 킬스위치 기준)
        //      실전 잔고를 읽은 **뒤**에 잡는다 — 토스 현금은 위에서 덮어써지므로
        //      그 전에 기준을 잡으면 첫 사이클의 일일 변동률이 틀어진다.
        let today = crate::util::today_kst();
        let equity_before = self.equity_of(&ledger, &positions);
        if ledger.day_start_date != Some(today) {
            ledger.day_start_date = Some(today);
            ledger.day_start_equity_usd = equity_before;
            ledger.updated_at = ts_now();
            self.with_store(|s| {
                let _ = s.save_ledger(&ledger);
            });
        }

        // 3) 포지션 갱신(현재가·고점·샹들리에 스탑)
        for p in positions.iter_mut() {
            if let Some((price, _, _)) = quotes.get(&p.ticker.to_uppercase()).copied() {
                if valid_price(price).is_some() {
                    p.current_price = price;
                    p.peak_price = p.peak_price.max(price).max(p.avg_price);
                    p.unrealized_pnl = (price - p.avg_price) * p.shares;
                    p.updated_at = ts_now();
                }
            }
            if let Some(bars) = self.bars_for(&p.ticker).await {
                let params = &cfg.params;
                if let Some(ind) = compute_indicators(&bars, params) {
                    if let Some(atr) = ind.atr {
                        let mult = trail_mult(params, bear);
                        let stop = chandelier_stop(p.avg_price, p.peak_price, atr, mult);
                        if stop > 0.0 {
                            p.stop_price = stop.max(p.stop_price.min(stop * 1.02));
                        }
                    }
                }
            }
            self.with_store(|s| {
                let _ = s.upsert_position(p);
            });
        }
        report.notes.push(format!("보유 {}종목", positions.len()));

        // 4) 청산 판정
        let mut realized_today = 0.0;
        let held_tickers: Vec<String> = positions.iter().map(|p| p.ticker.clone()).collect();
        for p in positions.clone() {
            if p.source != PositionSource::Bot {
                continue; // 사용자가 직접 보유한 물량은 절대 건드리지 않는다
            }
            // 실전 매도는 신선한 시세로만 한다 — 오래된 시세로 제한가를 잡으면 체결되지 않거나
            // 엉뚱한 가격에 나간다. (모의는 장외에도 돌릴 수 있어야 하므로 제한하지 않는다.)
            let quote_age = quotes
                .get(&p.ticker.to_uppercase())
                .map(|(_, _, t)| (Utc::now() - *t).num_seconds().max(0) as f64 / 60.0)
                .unwrap_or(f64::MAX);
            if broker.is_external() && quote_age > cfg.limits.stale_max_age_min {
                report.notes.push(format!(
                    "{} 매도 보류 — 시세가 {}분 전(허용 {:.0}분)",
                    p.ticker,
                    quote_age.round(),
                    cfg.limits.stale_max_age_min
                ));
                self.log(
                    shared,
                    format!("{} 매도 보류 — 시세 지연({:.0}분)", p.ticker, quote_age),
                );
                continue;
            }
            let ind: Option<Indicators> = match self.bars_for(&p.ticker).await {
                Some(bars) => compute_detailed(&bars, cfg),
                None => None,
            };
            let hold_days = parse_ts(&p.opened_at)
                .map(|t| days_between(t.date(), today))
                .or_else(|| parse_ts(&p.updated_at).map(|t| days_between(t.date(), today)));
            let decision = evaluate_exit(
                p.avg_price,
                p.current_price,
                p.stop_price,
                ind.as_ref(),
                hold_days,
                &cfg.params,
            );
            if !decision.should_sell {
                continue;
            }
            match self
                .execute_sell(cfg, &mut ledger, &p, decision.reason.clone(), market.clone(), shared)
                .await
            {
                Ok(Some(trade)) => {
                    realized_today += trade.pnl;
                    report.sells += 1;
                    report.orders += 1;
                    self.log(shared, format!("매도 {} — {}", p.ticker, trade.reason));
                    self.with_store(|s| {
                        let _ = s.log_decision(&DecisionLog {
                            id: 0,
                            created_at: ts_now(),
                            broker,
                            symbol: p.ticker.clone(),
                            action: "SELL".into(),
                            decision: "SELL".into(),
                            reason: trade.reason.clone(),
                            price: Some(trade.price),
                            ema_fast: ind.as_ref().map(|i| i.ema_fast),
                            ema_slow: ind.as_ref().map(|i| i.ema_slow),
                            rsi14: ind.as_ref().and_then(|i| i.rsi),
                            gap_pct: None,
                            trend: ind
                                .as_ref()
                                .map(|i| crate::strategy::trend_of(trade.price, i).as_str().to_string())
                                .unwrap_or_else(|| "UNKNOWN".into()),
                            quote_time: Some(ts_now()),
                            data_age_min: None,
                            extra_json: None,
                        });
                    });
                    self.after_sell_risk(cfg, broker, trade.pnl - trade.fee);
                    positions.retain(|x| !(x.ticker == p.ticker && x.source == PositionSource::Bot));
                }
                Ok(None) => {
                    report.blocked += 1;
                }
                Err(e) => {
                    report.error = Some(format!("매도 실패: {e}"));
                    self.log(shared, format!("매도 실패 {} — {e}", p.ticker));
                }
            }
        }

        // 5) 진입 판정
        positions = self.with_store(|s| s.positions(broker, true));
        let equity = self.equity_of(&ledger, &positions);
        let mut remaining_budget = self.budget_remaining_usd(cfg, broker, &ledger);
        // 사용자가 직접 보유한 종목은 봇이 건드리지 않는다(사고도 팔지도 않는다).
        let manual_tickers: Vec<String> = self
            .with_store(|s| s.positions(broker, false))
            .into_iter()
            .filter(|p| p.source == PositionSource::Manual)
            .map(|p| p.ticker.to_uppercase())
            .collect();
        let orders = self.with_store(|s| s.orders(Some(broker), 200));
        let mut open_risk = open_risk_usd(&positions);
        let vix_level = vix.unwrap_or(0.0);
        let vix_hot_now = vix_level > 0.0 && vix_level >= cfg.params.vix_hot_level;

        for symbol in universe {
            let sym = symbol.to_uppercase();
            if positions.iter().any(|p| p.ticker.eq_ignore_ascii_case(&sym)) {
                continue;
            }
            if manual_tickers.iter().any(|t| t == &sym) {
                report.notes.push(format!("{sym} — 사용자가 직접 보유 중이라 봇은 사지 않습니다"));
                continue;
            }
            if positions.len() >= cfg.params.max_positions {
                break;
            }
            let (price, prev_close, as_of) = match quotes.get(&sym).copied() {
                Some(v) => v,
                None => {
                    report.notes.push(format!("{sym} — 이번 사이클 시세 없음(건너뜀)"));
                    continue;
                }
            };
            let bars = match self.bars_for(&sym).await {
                Some(b) => b,
                None => continue,
            };
            let ind = compute_indicators(&bars, &cfg.params);
            let age_min = (Utc::now() - as_of).num_seconds().max(0) as f64 / 60.0;
            let entry = evaluate_entry(&EntryInputs {
                quote_price: price,
                prev_close,
                quote_age_min: age_min,
                ind: ind.as_ref(),
                params: &cfg.params,
                stale_max_age_min: cfg.limits.stale_max_age_min,
                max_gap_pct: cfg.limits.max_gap_pct,
                rsi_overbought: cfg.limits.rsi_overbought,
                vix_hot: vix_hot_now,
                regime_bear: bear,
            });
            let trend = ind
                .as_ref()
                .map(|i| crate::strategy::trend_of(price, i))
                .unwrap_or(Trend::Unknown);

            if !entry.allowed {
                report.blocked += 1;
                self.log_decision(cfg, &sym, price, ind.as_ref(), prev_close, trend, "SKIP", &entry.reason);
                continue;
            }

            // 상관군 집계
            let group = correlation_group(&sym);
            let group_positions = positions
                .iter()
                .filter(|p| correlation_group(&p.ticker) == group)
                .count();
            let group_exposure: f64 = positions
                .iter()
                .filter(|p| correlation_group(&p.ticker) == group)
                .map(|p| p.market_value())
                .sum();
            let sizing = position_target_usd(
                price,
                ind.as_ref().and_then(|i| i.atr),
                equity,
                ledger.cash_usd,
                remaining_budget,
                &cfg.params,
                open_risk,
                group_positions,
                group_exposure,
                vix_hot_now,
                1.0,
            );
            if !sizing.allowed() {
                report.blocked += 1;
                self.log_decision(
                    cfg,
                    &sym,
                    price,
                    ind.as_ref(),
                    prev_close,
                    trend,
                    "SKIP",
                    &format!("수량 산정 불가 — {}", sizing.blocked_reason),
                );
                continue;
            }
            let qty = qty_for_target(price, sizing.target_usd, 1.0, true);
            if qty <= 0.0 {
                report.blocked += 1;
                continue;
            }
            match self
                .execute_buy(
                    cfg,
                    &mut ledger,
                    &sym,
                    qty,
                    price,
                    &entry,
                    &sizing.notes,
                    market.clone(),
                    &orders,
                    shared,
                    bear,
                )
                .await
            {
                Ok(Some(trade)) => {
                    report.buys += 1;
                    report.orders += 1;
                    self.log(shared, format!("매수 {} {}주 @ ${:.2}", sym, qty, trade.price));
                    self.log_decision(
                        cfg,
                        &sym,
                        price,
                        ind.as_ref(),
                        prev_close,
                        trend,
                        "BUY",
                        &entry.reason,
                    );
                    positions = self.with_store(|s| s.positions(broker, true));
                    // 한 사이클에서 여러 종목을 살 때 예산·리스크를 다시 계산한다.
                    // (예전에는 사이클 시작 값으로 계속 사이징해, 실전에서 남은 예산을
                    //  여러 종목이 나눠 쓰는 것처럼 계산될 수 있었다 — 파이썬 v2.4 와 동일 규칙.)
                    remaining_budget = self.budget_remaining_usd(cfg, broker, &ledger);
                    open_risk = open_risk_usd(&positions);
                }
                Ok(None) => report.blocked += 1,
                Err(e) => {
                    report.error = Some(format!("매수 실패: {e}"));
                    self.log(shared, format!("매수 실패 {sym} — {e}"));
                }
            }
        }

        // 6) 스냅샷/공유 상태 갱신
        positions = self.with_store(|s| s.positions(broker, false));
        let equity_now = self.equity_of(&ledger, &positions);
        ledger.day_start_equity_usd = if ledger.day_start_equity_usd > 0.0 {
            ledger.day_start_equity_usd
        } else {
            equity_now
        };
        ledger.updated_at = ts_now();
        self.with_store(|s| {
            let _ = s.save_ledger(&ledger);
        });
        self.save_snapshot(cfg, broker, &ledger, &positions, equity_now);
        self.refresh_ai_views(cfg, &positions, shared).await;

        let _ = held_tickers;
        let _ = realized_today;
        self.publish(cfg, &market, &fx, &ledger, &positions, bear, vix, broker_holdings, shared, &report);
        self.finish_report(report, shared)
    }

    fn finish_report(&mut self, report: CycleReport, shared: &Arc<Mutex<SharedData>>) -> CycleReport {
        let mut done = report;
        done.finished_at = ts_now();
        if let Ok(mut s) = shared.lock() {
            s.report = Some(done.clone());
            s.last_update = Some(Utc::now());
        }
        done
    }

    #[allow(clippy::too_many_arguments)]
    fn publish(
        &self,
        cfg: &AppConfig,
        market: &MarketStatus,
        fx: &FxRate,
        ledger: &Ledger,
        positions: &[Position],
        bear: bool,
        vix: Option<f64>,
        broker_holdings: Vec<BrokerHolding>,
        shared: &Arc<Mutex<SharedData>>,
        _report: &CycleReport,
    ) {
        let broker = cfg.mode;
        let equity = self.equity_of(ledger, positions);
        let today = crate::util::today_kst();
        let snapshots = self.with_store(|s| s.snapshots(broker, 400));
        let deposits = self.with_store(|s| s.deposits(broker));
        let trades = self.with_store(|s| s.trades(Some(broker), 300));
        let decisions = self.with_store(|s| s.decisions(200));
        let orders = self.with_store(|s| s.orders(Some(broker), 100));
        let safety_events = self.with_store(|s| s.safety_events(100));
        let dca = dca::compute(&deposits, &snapshots, equity, fx.rate, cfg.dca_weekly_krw);

        let principal = dca.principal_usd;
        let total_pnl = if principal > 0.0 { equity - principal } else { equity - ledger.initial_capital_usd };
        let day_start = if ledger.day_start_date == Some(today) {
            ledger.day_start_equity_usd
        } else {
            snapshots
                .iter()
                .rev()
                .find(|s| s.date < today)
                .map(|s| s.total_equity)
                .unwrap_or(equity)
        };
        let today_pnl = equity - day_start;
        let today_trades = trades.iter().filter(|t| t.timestamp.starts_with(&today.to_string())).count();

        if let Ok(mut s) = shared.lock() {
            s.config = cfg.clone();
            s.market = market.clone();
            s.fx = fx.clone();
            s.equity_usd = equity;
            s.cash_usd = ledger.cash_usd;
            s.today_pnl_usd = safe_num(today_pnl, 0.0);
            s.total_pnl_usd = safe_num(total_pnl, 0.0);
            s.positions = positions.to_vec();
            s.dca = Some(dca);
            s.trades = trades;
            s.decisions = decisions;
            s.orders = orders;
            s.safety_events = safety_events;
            s.broker_holdings = broker_holdings;
            s.regime_bear = bear;
            s.vix_level = vix;
            s.today_trade_count = today_trades;
            s.deposit_count = deposits.len();
            s.last_update = Some(Utc::now());
        }
    }

    fn save_snapshot(&self, cfg: &AppConfig, broker: Broker, ledger: &Ledger, positions: &[Position], equity: f64) {
        let today = crate::util::today_kst();
        let stock: f64 = positions.iter().map(|p| p.market_value()).sum();
        let prev = self.with_store(|s| s.snapshots(broker, 2));
        let day_start = if ledger.day_start_date == Some(today) {
            ledger.day_start_equity_usd
        } else {
            prev.last().map(|p| p.total_equity).unwrap_or(equity)
        };
        let daily_pct = crate::util::daily_return_pct(equity, day_start);
        let base = if ledger.initial_capital_usd > 0.0 {
            ledger.initial_capital_usd
        } else {
            safe_num(ledger.cash_usd, 1.0)
        };
        let cumulative = if base > 0.0 { (equity / base - 1.0) * 100.0 } else { 0.0 };
        let summary = positions
            .iter()
            .map(|p| format!("{} {}주", p.ticker, p.shares))
            .collect::<Vec<_>>()
            .join(", ");
        let snap = Snapshot {
            date: today,
            total_equity: safe_num(equity, 0.0),
            cash: safe_num(ledger.cash_usd, 0.0),
            stock_value: safe_num(stock, 0.0),
            daily_return_pct: safe_num(daily_pct, 0.0),
            cumulative_return_pct: safe_num(cumulative, 0.0),
            holdings_summary: summary,
            notes: format!("{} · 환율 {:.2}", cfg.mode.label(), self.fx.rate),
            broker,
        };
        self.with_store(|s| {
            let _ = s.upsert_snapshot(&snap);
        });
    }

    async fn refresh_ai_views(&mut self, cfg: &AppConfig, positions: &[Position], shared: &Arc<Mutex<SharedData>>) {
        let mut views: HashMap<String, AiText> = HashMap::new();
        let provider = cfg.ai.clone();
        let api_key = shared.lock().ok().map(|s| s.ai_api_key.clone()).unwrap_or_default();
        for p in positions {
            if p.source != PositionSource::Bot {
                continue;
            }
            // 보유 종목의 추세는 스탑·평단과의 위치로 판정한다(사이클마다 봉을 다시 받지 않는다).
            let trend = if p.stop_price > 0.0 && p.current_price <= p.stop_price {
                Trend::Bear
            } else if p.current_price >= p.avg_price {
                Trend::Bull
            } else {
                Trend::Unknown
            };
            let view = if provider.is_enabled() {
                self.ai
                    .one_line(
                        &provider,
                        Some(api_key.as_str()),
                        &p.ticker,
                        p.current_price,
                        p.pnl_pct(),
                        trend.label(),
                        p.stop_price,
                    )
                    .await
            } else {
                crate::ai::rule_based_one_line(&p.ticker, p.pnl_pct(), trend.label(), p.stop_price)
            };
            views.insert(p.ticker.clone(), view);
        }
        if let Ok(mut s) = shared.lock() {
            s.ai_views = views;
        }
    }

    // ------------------------------------------------------------ 주문 실행
    #[allow(clippy::too_many_arguments)]
    async fn execute_buy(
        &mut self,
        cfg: &AppConfig,
        ledger: &mut Ledger,
        symbol: &str,
        qty: f64,
        price: f64,
        entry: &crate::strategy::EntryDecision,
        notes: &[String],
        market: MarketStatus,
        open_orders: &[OrderRecord],
        shared: &Arc<Mutex<SharedData>>,
        bear: bool,
    ) -> Result<Option<Trade>> {
        let broker = cfg.mode;
        let positions = self.with_store(|s| s.positions(broker, true));
        let remaining_budget = self.budget_remaining_usd(cfg, broker, ledger);
        let pending = pending_buy_commitment(open_orders, Some(symbol));
        let last_same = self.last_same_side_minutes(broker, symbol, Side::Buy);
        let risk = self.with_store(|s| s.risk_state(broker));
        let daily_pct = if ledger.day_start_equity_usd > 0.0 {
            let equity = self.equity_of(ledger, &self.with_store(|s| s.positions(broker, false)));
            (equity / ledger.day_start_equity_usd - 1.0) * 100.0
        } else {
            0.0
        };
        let req = OrderRequest::new(broker, symbol, Side::Buy, qty, price);
        let ctx = SafetyContext {
            limits: &cfg.limits,
            rate: self.fx.rate,
            fee_rate: 0.0005,
            cash_usd: ledger.cash_usd,
            budget_remaining_usd: remaining_budget,
            pending_buy_commitment_usd: pending,
            bot_held_qty: positions.iter().find(|p| p.ticker.eq_ignore_ascii_case(symbol)).map(|p| p.shares).unwrap_or(0.0),
            last_same_side_minutes: last_same,
            daily_loss_pct: daily_pct,
            buy_pause_reason: if risk.paused { Some(risk.pause_reason.clone()) } else { None },
            unresolved_order: self.unresolved_order(broker, symbol, Side::Buy),
            market,
            entry: Some(entry),
            ignore_market_hours: !broker.is_external(),
            min_trade_usd: 1.0,
        };
        let verdict = check_order(&req, &ctx);
        if !verdict.allowed {
            let reason = verdict.blocked_reason();
            self.with_store(|s| {
                let _ = s.log_safety("BLOCK", "주문 차단", &format!("{symbol} 매수 — {reason}"), broker);
            });
            self.log(shared, format!("차단 {symbol} 매수 — {reason}"));
            return Ok(None);
        }

        let fee = (qty * price * 0.0005 * 10_000.0).round() / 10_000.0;
        if broker == Broker::Paper {
            // 사용자가 직접 보유한 종목은 절대 건드리지 않는다(이중 가드).
            if self
                .with_store(|s| s.positions(broker, false))
                .iter()
                .any(|p| p.ticker.eq_ignore_ascii_case(symbol) && p.source == PositionSource::Manual)
            {
                self.with_store(|s| {
                    let _ = s.log_safety(
                        "BLOCK",
                        "사용자 보유 종목",
                        &format!("{symbol} 은 수동 보유 종목입니다 — 봇이 매수하지 않습니다"),
                        broker,
                    );
                });
                return Ok(None);
            }
            let cost = qty * price + fee;
            if cost > ledger.cash_usd + 1e-6 {
                return Err(anyhow!("모의 원장 현금 부족(${:.2} < ${:.2})", ledger.cash_usd, cost));
            }
            ledger.cash_usd -= cost;
            ledger.updated_at = ts_now();
            let pos = self.upsert_bot_position(broker, symbol, qty, price, bear, cfg, &notes.join(" · ")).await;
            let trade = Trade {
                id: 0,
                timestamp: ts_now(),
                ticker: symbol.to_uppercase(),
                action: Side::Buy,
                price,
                qty,
                fee,
                pnl: 0.0,
                reason: format!("{} ({})", entry.reason, notes.join(" · ")),
                market_condition: Some(if bear { "BEAR".into() } else { "BULL".into() }),
                broker,
                source: PositionSource::Bot,
                order_id: None,
                status: "FILLED".into(),
                amount_usd: qty * price,
            };
            // 원장·포지션·체결을 한 트랜잭션으로 기록(중간에 죽어도 반쪽만 남지 않는다).
            let id = self.with_store(|s| {
                s.apply_fill_atomic(ledger, &trade, Some(&pos), None).unwrap_or(0)
            });
            let mut saved = trade;
            saved.id = id;
            return Ok(Some(saved));
        }

        // 실전(토스)
        let toss = match &self.toss {
            Some(t) if t.is_configured() => t,
            _ => return Err(anyhow!("토스증권 설정이 없습니다")),
        };
        let dry_run = !cfg.limits.live_unlock;
        let client_order_id = crate::toss::new_client_order_id();
        // 전송 전에 SENDING 으로 먼저 남긴다 — 응답을 받지 못해도 "결과 불명"으로 추적할 수 있다.
        let pending_row = OrderRecord {
            id: 0,
            broker,
            client_order_id: Some(client_order_id.clone()),
            order_id: None,
            symbol: symbol.to_uppercase(),
            side: Side::Buy,
            qty,
            price: Some(price),
            order_type: req.wire_order_type().as_str().to_string(),
            status: if dry_run { "DRY_PENDING" } else { "SENDING" }.to_string(),
            filled_qty: 0.0,
            avg_fill_price: None,
            message: None,
            dry_run,
            created_at: ts_now(),
            updated_at: ts_now(),
        };
        let pending_row_id = self.with_store(|s| s.insert_order(&pending_row).ok()).unwrap_or(0);
        let outcome = match toss.place_order_with_id(&req, dry_run, client_order_id).await {
            Ok(o) => o,
            Err(e) => {
                self.with_store(|s| {
                    let _ = s.set_order_status(
                        pending_row_id,
                        "UNKNOWN",
                        Some(&format!("주문 결과 불명: {e} — 증권사 앱에서 확인 필요")),
                    );
                    let _ = s.log_safety(
                        "ERROR",
                        "주문 결과 불명",
                        &format!("{symbol} 매수 {qty}주 — {e}"),
                        broker,
                    );
                });
                self.log(shared, format!("주문 결과 불명 {symbol} — 재주문을 막았습니다: {e}"));
                return Err(anyhow!("주문 결과 불명({symbol}) — 같은 종목 신규 주문을 막았습니다: {e}"));
            }
        };
        let record = OrderRecord {
            status: outcome.status.clone(),
            order_id: outcome.order_id.clone(),
            message: Some(outcome.message.clone()),
            ..pending_row.clone()
        };
        let order_row = if pending_row_id > 0 {
            self.with_store(|s| {
                let _ = s.update_order_status(
                    pending_row_id,
                    outcome.order_id.as_deref(),
                    &outcome.status,
                    0.0,
                    None,
                    Some(&outcome.message),
                );
            });
            pending_row_id
        } else {
            let _ = &record;
            self.with_store(|s| s.insert_order(&record).ok()).unwrap_or(0)
        };
        self.log(shared, outcome.message.clone());
        if outcome.dry_run {
            return Ok(None);
        }
        // 체결 확인(1회)
        if let Some(order_id) = &outcome.order_id {
            tokio::time::sleep(std::time::Duration::from_millis(800)).await;
            if let Ok((status, filled, avg)) = toss.order_status(order_id).await {
                self.with_store(|s| {
                    let _ = s.update_order_status(order_row, Some(order_id), &status, filled, avg, None);
                });
                if filled > 0.0 {
                    let fill_price = avg.unwrap_or(price);
                    let fee = (filled * fill_price * 0.0005 * 10_000.0).round() / 10_000.0;
                    ledger.cash_usd -= filled * fill_price + fee;
                    ledger.updated_at = ts_now();
                    let pos = self
                        .upsert_bot_position(broker, symbol, filled, fill_price, bear, cfg, "")
                        .await;
                    let trade = Trade {
                        id: 0,
                        timestamp: ts_now(),
                        ticker: symbol.to_uppercase(),
                        action: Side::Buy,
                        price: fill_price,
                        qty: filled,
                        fee,
                        pnl: 0.0,
                        reason: format!("{} ({})", entry.reason, notes.join(" · ")),
                        market_condition: Some(if bear { "BEAR".into() } else { "BULL".into() }),
                        broker,
                        source: PositionSource::Bot,
                        order_id: Some(order_id.clone()),
                        status: "FILLED".into(),
                        amount_usd: filled * fill_price,
                    };
                    let id = self.with_store(|s| {
                        s.apply_fill_atomic(ledger, &trade, Some(&pos), None).unwrap_or(0)
                    });
                    let mut saved = trade;
                    saved.id = id;
                    return Ok(Some(saved));
                }
            }
        }
        Ok(None)
    }

    async fn execute_sell(
        &mut self,
        cfg: &AppConfig,
        ledger: &mut Ledger,
        position: &Position,
        reason: String,
        market: MarketStatus,
        shared: &Arc<Mutex<SharedData>>,
    ) -> Result<Option<Trade>> {
        let broker = cfg.mode;
        let req = OrderRequest::new(
            broker,
            &position.ticker,
            Side::Sell,
            position.shares,
            position.current_price,
        );
        let ctx = SafetyContext {
            limits: &cfg.limits,
            rate: self.fx.rate,
            fee_rate: 0.0005,
            cash_usd: ledger.cash_usd,
            budget_remaining_usd: self.budget_remaining_usd(cfg, broker, ledger),
            pending_buy_commitment_usd: 0.0,
            bot_held_qty: position.shares,
            last_same_side_minutes: self.last_same_side_minutes(broker, &position.ticker, Side::Sell),
            daily_loss_pct: 0.0,
            buy_pause_reason: None,
            unresolved_order: self.unresolved_order(broker, &position.ticker, Side::Sell),
            market,
            entry: None,
            ignore_market_hours: !broker.is_external(),
            min_trade_usd: 1.0,
        };
        let verdict = check_order(&req, &ctx);
        if !verdict.allowed {
            let why = verdict.blocked_reason();
            self.with_store(|s| {
                let _ = s.log_safety("BLOCK", "매도 차단", &format!("{} — {why}", position.ticker), broker);
            });
            self.log(shared, format!("차단 {} 매도 — {why}", position.ticker));
            return Ok(None);
        }
        let price = position.current_price;
        let qty = position.shares;
        let fee = (qty * price * 0.0005 * 10_000.0).round() / 10_000.0;
        // 파이썬 v2.4 와 같은 규칙: 실현손익은 **수수료 차감 전 총액**으로 저장하고
        // 수수료는 fee 컬럼에 따로 둔다(회계 항등식과 DB 호환성 유지).
        let pnl = (price - position.avg_price) * qty;

        if broker == Broker::Paper {
            ledger.cash_usd += qty * price - fee;
            ledger.updated_at = ts_now();
            let trade = Trade {
                id: 0,
                timestamp: ts_now(),
                ticker: position.ticker.clone(),
                action: Side::Sell,
                price,
                qty,
                fee,
                pnl,
                reason,
                market_condition: Some(if pnl >= 0.0 { "WIN".into() } else { "LOSS".into() }),
                broker,
                source: PositionSource::Bot,
                order_id: None,
                status: "FILLED".into(),
                amount_usd: qty * price,
            };
            let id = self.with_store(|s| {
                s.apply_fill_atomic(ledger, &trade, None, Some(&position.ticker))
                    .unwrap_or(0)
            });
            let mut saved = trade;
            saved.id = id;
            return Ok(Some(saved));
        }

        let toss = match &self.toss {
            Some(t) if t.is_configured() => t,
            _ => return Err(anyhow!("토스증권 설정이 없습니다")),
        };
        let dry_run = !cfg.limits.live_unlock;
        let client_order_id = crate::toss::new_client_order_id();
        let pending_row = OrderRecord {
            id: 0,
            broker,
            client_order_id: Some(client_order_id.clone()),
            order_id: None,
            symbol: position.ticker.clone(),
            side: Side::Sell,
            qty,
            price: Some(price),
            order_type: req.wire_order_type().as_str().to_string(),
            status: if dry_run { "DRY_PENDING" } else { "SENDING" }.to_string(),
            filled_qty: 0.0,
            avg_fill_price: None,
            message: None,
            dry_run,
            created_at: ts_now(),
            updated_at: ts_now(),
        };
        let pending_row_id = self.with_store(|s| s.insert_order(&pending_row).ok()).unwrap_or(0);
        let outcome = match toss.place_order_with_id(&req, dry_run, client_order_id).await {
            Ok(o) => o,
            Err(e) => {
                self.with_store(|s| {
                    let _ = s.set_order_status(
                        pending_row_id,
                        "UNKNOWN",
                        Some(&format!("주문 결과 불명: {e} — 증권사 앱에서 확인 필요")),
                    );
                    let _ = s.log_safety(
                        "ERROR",
                        "주문 결과 불명",
                        &format!("{} 매도 {qty}주 — {e}", position.ticker),
                        broker,
                    );
                });
                return Err(anyhow!(
                    "주문 결과 불명({}) — 같은 종목 주문을 막았습니다: {e}",
                    position.ticker
                ));
            }
        };
        let order_row = if pending_row_id > 0 {
            self.with_store(|s| {
                let _ = s.update_order_status(
                    pending_row_id,
                    outcome.order_id.as_deref(),
                    &outcome.status,
                    0.0,
                    None,
                    Some(&outcome.message),
                );
            });
            pending_row_id
        } else {
            let record = OrderRecord {
                status: outcome.status.clone(),
                order_id: outcome.order_id.clone(),
                message: Some(outcome.message.clone()),
                ..pending_row.clone()
            };
            self.with_store(|s| s.insert_order(&record).ok()).unwrap_or(0)
        };
        self.log(shared, outcome.message.clone());
        if outcome.dry_run {
            return Ok(None);
        }
        if let Some(order_id) = &outcome.order_id {
            tokio::time::sleep(std::time::Duration::from_millis(800)).await;
            if let Ok((status, filled, avg)) = toss.order_status(order_id).await {
                self.with_store(|s| {
                    let _ = s.update_order_status(order_row, Some(order_id), &status, filled, avg, None);
                });
                if filled > 0.0 {
                    let fill_price = avg.unwrap_or(price);
                    let fill_fee = (filled * fill_price * 0.0005 * 10_000.0).round() / 10_000.0;
                    ledger.cash_usd += filled * fill_price - fill_fee;
                    ledger.updated_at = ts_now();
                    // 부분체결이면 남은 수량을 유지한다(예전에는 전량 삭제해서 잔여 주식을 잃었다).
                    let remaining = (position.shares - filled).max(0.0);
                    let leftover = if remaining > 1e-6 {
                        Some(Position { shares: remaining, ..position.clone() })
                    } else {
                        None
                    };
                    let trade = Trade {
                        id: 0,
                        timestamp: ts_now(),
                        ticker: position.ticker.clone(),
                        action: Side::Sell,
                        price: fill_price,
                        qty: filled,
                        fee: fill_fee,
                        pnl: (fill_price - position.avg_price) * filled,
                        reason,
                        market_condition: Some("EXIT".into()),
                        broker,
                        source: PositionSource::Bot,
                        order_id: Some(order_id.clone()),
                        status: "FILLED".into(),
                        amount_usd: filled * fill_price,
                    };
                    // 부분체결이면 남은 수량을 유지하고, 원장·포지션·체결을 한 트랜잭션으로 반영한다.
                    let delete = if leftover.is_none() { Some(position.ticker.as_str()) } else { None };
                    let id = self.with_store(|s| {
                        s.apply_fill_atomic(ledger, &trade, leftover.as_ref(), delete)
                            .unwrap_or(0)
                    });
                    let mut saved = trade;
                    saved.id = id;
                    return Ok(Some(saved));
                }
            }
        }
        Ok(None)
    }

    #[allow(clippy::too_many_arguments)]
    async fn upsert_bot_position(
        &mut self,
        broker: Broker,
        symbol: &str,
        qty: f64,
        price: f64,
        bear: bool,
        cfg: &AppConfig,
        note: &str,
    ) -> Position {
        let existing = self
            .with_store(|s| s.positions(broker, true))
            .into_iter()
            .find(|p| p.ticker.eq_ignore_ascii_case(symbol));
        let mut atr = None;
        if let Some(bars) = self.bars_for(symbol).await {
            if let Some(ind) = compute_indicators(&bars, &cfg.params) {
                atr = ind.atr;
            }
        }
        let stop = match atr {
            Some(a) => chandelier_stop(price, price, a, trail_mult(&cfg.params, bear)),
            None => {
                if cfg.params.fallback_stop_pct < 0.0 {
                    price * (1.0 + cfg.params.fallback_stop_pct / 100.0)
                } else {
                    0.0
                }
            }
        };
        let pos = match existing {
            Some(old) => {
                let total_shares = old.shares + qty;
                let avg = if total_shares > 0.0 {
                    (old.shares * old.avg_price + qty * price) / total_shares
                } else {
                    price
                };
                Position {
                    ticker: symbol.to_uppercase(),
                    broker,
                    source: PositionSource::Bot,
                    shares: total_shares,
                    avg_price: avg,
                    current_price: price,
                    unrealized_pnl: (price - avg) * total_shares,
                    peak_price: old.peak_price.max(price).max(avg),
                    stop_price: if old.stop_price > 0.0 { old.stop_price } else { stop },
                    updated_at: ts_now(),
                    opened_at: old.opened_at,
                }
            }
            None => Position {
                ticker: symbol.to_uppercase(),
                broker,
                source: PositionSource::Bot,
                shares: qty,
                avg_price: price,
                current_price: price,
                unrealized_pnl: 0.0,
                peak_price: price,
                stop_price: stop,
                updated_at: ts_now(),
                opened_at: ts_now(),
            },
        };
        self.with_store(|s| {
            let _ = s.upsert_position(&pos);
        });
        if !note.is_empty() {
            let _ = note;
        }
        pos
    }

    /// 체결 반영용 포지션 계산 — 봉 조회 없이(대조 경로에서도 쓸 수 있게) 평단만 합산한다.
    fn merge_bot_position(
        &self,
        broker: Broker,
        symbol: &str,
        qty: f64,
        price: f64,
        cfg: &AppConfig,
    ) -> Position {
        let existing = self
            .with_store(|s| s.positions(broker, true))
            .into_iter()
            .find(|p| p.ticker.eq_ignore_ascii_case(symbol));
        let fallback_stop = if cfg.params.fallback_stop_pct < 0.0 {
            price * (1.0 + cfg.params.fallback_stop_pct / 100.0)
        } else {
            0.0
        };
        match existing {
            Some(old) => {
                let total = old.shares + qty;
                let avg = if total > 0.0 {
                    (old.shares * old.avg_price + qty * price) / total
                } else {
                    price
                };
                Position {
                    ticker: symbol.to_uppercase(),
                    broker,
                    source: PositionSource::Bot,
                    shares: total,
                    avg_price: avg,
                    current_price: price,
                    unrealized_pnl: (price - avg) * total,
                    peak_price: old.peak_price.max(price).max(avg),
                    stop_price: if old.stop_price > 0.0 { old.stop_price } else { fallback_stop },
                    updated_at: ts_now(),
                    opened_at: old.opened_at,
                }
            }
            None => Position {
                ticker: symbol.to_uppercase(),
                broker,
                source: PositionSource::Bot,
                shares: qty,
                avg_price: price,
                current_price: price,
                unrealized_pnl: 0.0,
                peak_price: price,
                stop_price: fallback_stop,
                updated_at: ts_now(),
                opened_at: ts_now(),
            },
        }
    }

    fn last_same_side_minutes(&self, broker: Broker, symbol: &str, side: Side) -> Option<f64> {
        let trades = self.with_store(|s| s.trades(Some(broker), 200));
        let now = Utc::now();
        trades
            .iter()
            .find(|t| t.ticker.eq_ignore_ascii_case(symbol) && t.action == side && !matches!(t.status.as_str(), "BLOCKED" | "ERROR"))
            .and_then(|t| crate::util::kst_str_to_utc(&t.timestamp))
            .map(|at| (now - at).num_seconds().max(0) as f64 / 60.0)
    }

    fn unresolved_order(&self, broker: Broker, symbol: &str, side: Side) -> Option<String> {
        let orders = self.with_store(|s| s.orders(Some(broker), 200));
        let cutoff = Utc::now() - ChronoDuration::hours(24);
        orders
            .into_iter()
            .find(|o| {
                o.symbol.eq_ignore_ascii_case(symbol)
                    && o.side == side
                    && matches!(o.status.as_str(), "UNKNOWN" | "SENDING")
                    && crate::util::kst_str_to_utc(&o.created_at).map(|t| t > cutoff).unwrap_or(false)
            })
            .map(|o| format!("{} 결과가 확정되지 않은 주문이 있습니다({})", o.symbol, o.status))
    }

    /// 미확정 주문 대조(실전 전용).
    ///
    /// - 증권사 주문 상태를 다시 조회해 DB 행을 실제 상태로 맞춘다.
    /// - 새로 체결된 수량(이미 원장에 반영된 수량과의 차이)만 반영한다.
    /// - 12시간 넘은 미체결 주문은 취소한다(잠금 해제 상태에서만).
    /// - 24시간이 지나도 결과를 모르는 주문은 EXPIRED 로 정리해 영원한 차단을 막는다.
    async fn reconcile_open_orders(&mut self, cfg: &AppConfig, shared: &Arc<Mutex<SharedData>>) {
        const CANCEL_AFTER_HOURS: f64 = 12.0;
        const EXPIRE_AFTER_HOURS: f64 = 24.0;
        if cfg.mode != Broker::Toss {
            return;
        }
        if !self.toss.as_ref().map(|t| t.is_configured()).unwrap_or(false) {
            return;
        }
        let open = self.with_store(|s| s.orders_needing_reconcile(Broker::Toss));
        if open.is_empty() {
            return;
        }
        let mut fills: Vec<ReconciledFill> = Vec::new();
        let mut cleaned = 0usize;
        for o in open {
            let age_hours = crate::util::kst_str_to_utc(&o.created_at)
                .map(|t| (Utc::now() - t).num_minutes().max(0) as f64 / 60.0)
                .unwrap_or(0.0);
            let order_id = match o.order_id.clone() {
                Some(id) => id,
                None => {
                    if age_hours >= EXPIRE_AFTER_HOURS {
                        self.with_store(|s| {
                            let _ = s.set_order_status(
                                o.id,
                                "EXPIRED",
                                Some("24시간 넘게 결과 미확인 — 만료 처리(증권사 앱에서 직접 확인)"),
                            );
                        });
                        cleaned += 1;
                    }
                    continue;
                }
            };
            let looked = {
                let toss = self.toss.as_ref().expect("toss");
                toss.order_status(&order_id).await
            };
            match looked {
                Ok((status, filled, avg)) => {
                    let already = self.with_store(|s| s.filled_qty_for_order(&order_id));
                    self.with_store(|s| {
                        let _ = s.update_order_status(o.id, Some(&order_id), &status, filled, avg, None);
                    });
                    let delta = filled - already;
                    if delta > 1e-9 {
                        if let Some(price) = avg.filter(|p| *p > 0.0) {
                            fills.push(ReconciledFill {
                                broker: Broker::Toss,
                                symbol: o.symbol.clone(),
                                side: o.side,
                                qty: delta,
                                price,
                                order_id: order_id.clone(),
                            });
                        }
                    } else if is_terminal_status(&status) {
                        cleaned += 1;
                    }
                }
                Err(_) => {
                    if age_hours >= EXPIRE_AFTER_HOURS {
                        self.with_store(|s| {
                            let _ = s.set_order_status(
                                o.id,
                                "EXPIRED",
                                Some("상태 조회 실패가 계속되어 만료 처리 — 증권사 앱에서 직접 확인"),
                            );
                        });
                        cleaned += 1;
                    }
                }
            }
        }

        // 오래된 미체결 주문 취소 — 잠금이 해제된 상태에서만(잠금 중엔 외부로 아무것도 보내지 않는다).
        if cfg.limits.live_unlock {
            let still_open = self.with_store(|s| s.orders_needing_reconcile(Broker::Toss));
            for o in still_open {
                let age_hours = crate::util::kst_str_to_utc(&o.created_at)
                    .map(|t| (Utc::now() - t).num_minutes().max(0) as f64 / 60.0)
                    .unwrap_or(0.0);
                if age_hours < CANCEL_AFTER_HOURS {
                    continue;
                }
                if let Some(order_id) = o.order_id.as_deref() {
                    let cancelled = {
                        let toss = self.toss.as_ref().expect("toss");
                        toss.cancel_order(order_id).await
                    };
                    if cancelled.is_ok() {
                        self.with_store(|s| {
                            let _ = s.set_order_status(o.id, "CANCELED", Some("12시간 미체결 자동취소"));
                            let _ = s.log_safety(
                                "INFO",
                                "미체결 자동취소",
                                &format!("{} {} {}주 — 12시간 경과", o.symbol, o.side.as_str(), o.qty),
                                Broker::Toss,
                            );
                        });
                        cleaned += 1;
                    }
                }
            }
        }

        for f in &fills {
            if let Err(e) = self.apply_external_fill(cfg, f) {
                self.with_store(|s| {
                    let _ = s.log_safety(
                        "ERROR",
                        "체결 반영 실패",
                        &format!("{} {} {}주 @ ${:.2} — {e}", f.symbol, f.side.as_str(), f.qty, f.price),
                        Broker::Toss,
                    );
                });
                self.log(shared, format!("대조 체결 반영 실패 {} — {e}", f.symbol));
            } else {
                self.log(
                    shared,
                    format!("늦은 체결 반영 {} {} {}주 @ ${:.2}", f.symbol, f.side.as_str(), f.qty, f.price),
                );
            }
        }
        if cleaned > 0 {
            self.log(shared, format!("미확정 주문 {cleaned}건 정리"));
        }
    }

    /// 대조로 발견된 체결을 원장·포지션·체결 이력에 반영한다.
    fn apply_external_fill(&mut self, cfg: &AppConfig, f: &ReconciledFill) -> Result<()> {
        let broker = f.broker;
        let mut ledger = self.ensure_ledger(cfg, broker);
        let fee = (f.qty * f.price * 0.0005 * 10_000.0).round() / 10_000.0;
        let mut delete: Option<String> = None;
        let (position, pnl) = if f.side == Side::Buy {
            ledger.cash_usd -= f.qty * f.price + fee;
            (Some(self.merge_bot_position(broker, &f.symbol, f.qty, f.price, cfg)), 0.0)
        } else {
            ledger.cash_usd += f.qty * f.price - fee;
            let existing = self
                .with_store(|s| s.positions(broker, true))
                .into_iter()
                .find(|p| p.ticker.eq_ignore_ascii_case(&f.symbol));
            match existing {
                Some(old) => {
                    let remaining = (old.shares - f.qty).max(0.0);
                    if remaining <= 1e-6 {
                        delete = Some(old.ticker.clone());
                        (None, (f.price - old.avg_price) * f.qty)
                    } else {
                        let mut p = old.clone();
                        p.shares = remaining;
                        p.current_price = f.price;
                        p.updated_at = ts_now();
                        (Some(p), (f.price - old.avg_price) * f.qty)
                    }
                }
                None => (None, 0.0),
            }
        };
        ledger.updated_at = ts_now();
        let trade = Trade {
            id: 0,
            timestamp: ts_now(),
            ticker: f.symbol.to_uppercase(),
            action: f.side,
            price: f.price,
            qty: f.qty,
            fee,
            pnl,
            reason: "증권사 체결 대조 반영".to_string(),
            market_condition: None,
            broker,
            source: PositionSource::Bot,
            order_id: Some(f.order_id.clone()),
            status: "FILLED".into(),
            amount_usd: f.qty * f.price,
        };
        let id = self.with_store(|s| {
            s.apply_fill_atomic(&ledger, &trade, position.as_ref(), delete.as_deref())
        })?;
        let _ = id;
        if f.side == Side::Sell {
            self.after_sell_risk(cfg, broker, trade.pnl - trade.fee);
        }
        Ok(())
    }

    fn after_sell_risk(&self, cfg: &AppConfig, broker: Broker, pnl: f64) {
        let today = crate::util::today_kst();
        let mut state = self.with_store(|s| s.risk_state(broker));
        if state.last_reset_date != Some(today) {
            state.consecutive_losses = 0;
            state.paused = false;
            state.pause_reason.clear();
            state.last_reset_date = Some(today);
        }
        if pnl < 0.0 {
            state.consecutive_losses += 1;
            if state.consecutive_losses >= cfg.limits.consec_loss_limit {
                state.paused = true;
                state.pause_reason = format!(
                    "연속 {}회 손실 — 오늘 신규 매수 중지",
                    state.consecutive_losses
                );
            }
        } else {
            state.consecutive_losses = 0;
        }
        self.with_store(|s| {
            let _ = s.save_risk_state(&state);
        });
    }

    #[allow(clippy::too_many_arguments)]
    fn log_decision(
        &self,
        cfg: &AppConfig,
        symbol: &str,
        price: f64,
        ind: Option<&Indicators>,
        prev_close: f64,
        trend: Trend,
        decision: &str,
        reason: &str,
    ) {
        let gap = if prev_close > 0.0 { Some((price / prev_close - 1.0) * 100.0) } else { None };
        let entry = DecisionLog {
            id: 0,
            created_at: ts_now(),
            broker: cfg.mode,
            symbol: symbol.to_string(),
            action: "BUY".to_string(),
            decision: decision.to_string(),
            reason: reason.to_string(),
            price: Some(price),
            ema_fast: ind.map(|i| i.ema_fast),
            ema_slow: ind.map(|i| i.ema_slow),
            rsi14: ind.and_then(|i| i.rsi),
            gap_pct: gap,
            trend: trend.as_str().to_string(),
            quote_time: Some(ts_from_utc(Utc::now())),
            data_age_min: Some(0.0),
            extra_json: None,
        };
        self.with_store(|s| {
            let _ = s.log_decision(&entry);
        });
    }

    fn log(&self, shared: &Arc<Mutex<SharedData>>, line: impl Into<String>) {
        if let Ok(mut s) = shared.lock() {
            s.push_log(line);
        }
    }

    // ------------------------------------------------------------ 온디맨드
    /// UI "새로고침" — 네트워크 조회 후 공유 상태만 갱신한다(주문 없음).
    pub async fn refresh_only(&mut self, cfg: &AppConfig, shared: &Arc<Mutex<SharedData>>) -> Result<()> {
        let broker = cfg.mode;
        let market = market_status_with_cutoff(Utc::now(), cfg.limits.fractional_cutoff_min);
        let (bear, vix) = self.refresh_market_context(cfg).await;
        let fx = self.refresh_fx(cfg).await;
        let mut ledger = self.ensure_ledger(cfg, broker);
        let mut positions = self.with_store(|s| s.positions(broker, false));
        let mut symbols: Vec<String> = cfg.universe.clone();
        for p in &positions {
            if !symbols.contains(&p.ticker) {
                symbols.push(p.ticker.clone());
            }
        }
        let mut any = false;
        for sym in &symbols {
            if let Some(q) = self.quote_for(sym, broker, cfg).await {
                if let Some(p) = positions.iter_mut().find(|p| p.ticker.eq_ignore_ascii_case(sym)) {
                    if valid_price(q.price).is_some() {
                        p.current_price = q.price;
                        p.peak_price = p.peak_price.max(q.price).max(p.avg_price);
                        p.unrealized_pnl = (q.price - p.avg_price) * p.shares;
                        p.updated_at = ts_now();
                        self.with_store(|s| {
                            let _ = s.upsert_position(p);
                        });
                        any = true;
                    }
                }
            }
        }
        let _ = any;
        let mut broker_holdings = Vec::new();
        if broker == Broker::Toss {
            if let Some(toss) = &self.toss {
                if toss.is_configured() && cfg.limits.live_unlock {
                    if let Ok(cash) = toss.buying_power().await {
                        ledger.cash_usd = cash;
                    }
                    if let Ok(h) = toss.holdings().await {
                        broker_holdings = h;
                    }
                }
            }
        }
        positions = self.with_store(|s| s.positions(broker, false));
        let equity = self.equity_of(&ledger, &positions);
        self.save_snapshot(cfg, broker, &ledger, &positions, equity);
        self.refresh_ai_views(cfg, &positions, shared).await;
        let report = CycleReport { started_at: ts_now(), finished_at: ts_now(), ..Default::default() };
        self.publish(cfg, &market, &fx, &ledger, &positions, bear, vix, broker_holdings, shared, &report);
        Ok(())
    }

    /// 수동 설정 저장(모드·한도·프리셋 변경 시 호출).
    pub fn reload_clients(&mut self, cfg: &AppConfig) {
        if cfg.toss.is_configured() {
            self.toss = TossClient::new(&cfg.toss).ok();
        } else {
            self.toss = None;
        }
    }

    /// CSV 내보내기.
    pub fn export_csv(&self, dir: &std::path::Path) -> Result<(std::path::PathBuf, std::path::PathBuf)> {
        std::fs::create_dir_all(dir).ok();
        let stamp = crate::util::now_kst().format("%Y%m%d_%H%M%S").to_string();
        let trades = dir.join(format!("매매이력_{stamp}.csv"));
        let decisions = dir.join(format!("의사결정로그_{stamp}.csv"));
        let n1 = self.with_store(|s| s.export_trades_csv(&trades, None))?;
        let n2 = self.with_store(|s| s.export_decisions_csv(&decisions))?;
        if n1 == 0 && n2 == 0 {
            return Err(anyhow!("내보낼 기록이 없습니다"));
        }
        Ok((trades, decisions))
    }

    /// 보유 종목 요약(UI 표시).
    pub fn position_summary(&self, broker: Broker) -> Vec<Position> {
        self.with_store(|s| s.positions(broker, false))
    }

    pub fn store(&self) -> Arc<Mutex<Store>> {
        self.store.clone()
    }

    pub fn market_status_now(&self, cfg: &AppConfig) -> MarketStatus {
        market_status_with_cutoff(Utc::now(), cfg.limits.fractional_cutoff_min)
    }

    pub fn risk_state(&self, broker: Broker) -> RiskState {
        self.with_store(|s| s.risk_state(broker))
    }

    pub fn ai_provider_label(cfg: &AppConfig) -> String {
        cfg.ai.label()
    }

    pub fn summary_text(&self, shared: &Arc<Mutex<SharedData>>) -> String {
        match shared.lock() {
            Ok(s) => format!(
                "자산 {} · 오늘 {} · 누적 {}",
                fmt_krw(s.equity_krw()),
                fmt_usd(s.today_pnl_usd),
                fmt_usd(s.total_pnl_usd)
            ),
            Err(_) => String::new(),
        }
    }
}

/// 봉 + 파라미터로 지표 계산(내부 헬퍼).
fn compute_detailed(bars: &[crate::model::Bar], cfg: &AppConfig) -> Option<Indicators> {
    compute_indicators(bars, &cfg.params)
}

/// AI 제공자 표시(설정 화면).
pub fn provider_hint(p: &AiProvider) -> String {
    match p {
        AiProvider::None => "외부 AI 없이 규칙 기반으로만 판단합니다(가장 안전·무료)".to_string(),
        AiProvider::Ollama { url, model } => format!("로컬 Ollama {url} · 모델 {model}"),
        AiProvider::Cloud { url, model } => format!("클라우드 {url} · 모델 {model} (키 필요)"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::SafetyLimits;

    #[test]
    fn shared_data_defaults_are_safe() {
        let cfg = AppConfig::default();
        let s = SharedData::new(cfg);
        assert_eq!(s.status, BotStatus::Stopped);
        assert_eq!(s.positions.len(), 0);
        assert!(s.equity_usd == 0.0);
    }

    #[test]
    fn log_is_bounded() {
        let mut s = SharedData::new(AppConfig::default());
        for i in 0..400 {
            s.push_log(format!("line {i}"));
        }
        assert_eq!(s.log.len(), 300);
        assert!(s.log.last().unwrap().contains("line 399"));
    }

    #[test]
    fn equity_krw_uses_fx() {
        let mut s = SharedData::new(AppConfig::default());
        s.equity_usd = 100.0;
        s.fx.rate = 1_300.0;
        assert!((s.equity_krw() - 130_000.0).abs() < 1e-9);
    }

    #[test]
    fn provider_hint_mentions_mode() {
        assert!(provider_hint(&AiProvider::None).contains("규칙"));
        assert!(provider_hint(&AiProvider::Ollama { url: "http://x".into(), model: "llama".into() }).contains("llama"));
    }

    #[test]
    fn limits_budget_cap_default() {
        let l = SafetyLimits::default();
        assert!((l.budget_cap_usd(1_337.0) - 37.4).abs() < 0.1);
    }
}
