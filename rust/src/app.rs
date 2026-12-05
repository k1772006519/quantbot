//! 앱 화면 — 첫 화면 4요소(모드/상태/시작·정지 · 자산 카드 3개 · 보유 종목 · 적립 그래프)
//! + 상단 탭(매매 이력 · 의사결정 로그 · 백테스트 · 설정)

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use eframe::egui;
use egui_plot::{Legend, Line, Plot, PlotPoints};

use crate::backtest::{self, BacktestResult};
use crate::config::{AppConfig, RiskProfile};
use crate::db::{self, Store};
use crate::engine::{Engine, SharedData};
use crate::market::MarketClient;
use crate::model::{BotStatus, Broker, Deposit, Ledger};
use crate::toss::TossClient;
use crate::ui::{self, palette, Palette};
use crate::util::{
    fmt_krw, fmt_krw_short, fmt_minutes_between, fmt_pct, fmt_shares, fmt_signed_usd, fmt_usd,
    human_age, now_utc, ts_now,
};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Tab {
    Home,
    Trades,
    Decisions,
    Backtest,
    Settings,
}

impl Tab {
    fn label(self) -> &'static str {
        match self {
            Tab::Home => "홈",
            Tab::Trades => "매매 이력",
            Tab::Decisions => "의사결정 로그",
            Tab::Backtest => "백테스트",
            Tab::Settings => "설정",
        }
    }
}

enum UiMsg {
    Toast(String),
    Log(String),
    Backtest(Box<BacktestResult>),
    TossStatus(bool, String),
    Done(&'static str),
}

pub struct QuantApp {
    shared: Arc<Mutex<SharedData>>,
    store: Arc<Mutex<Store>>,
    rt: tokio::runtime::Runtime,
    running: Arc<AtomicBool>,
    tx: std::sync::mpsc::Sender<UiMsg>,
    rx: std::sync::mpsc::Receiver<UiMsg>,
    cfg: AppConfig,
    tab: Tab,
    dark: bool,
    applied_dark: Option<bool>,
    toasts: Vec<(String, f64)>,
    universe_input: String,
    deposit_input: String,
    ai_key_input: String,
    backtest_symbol: String,
    backtest_result: Option<BacktestResult>,
    backtest_running: bool,
    unlock_confirm_open: bool,
    db_path: String,
    show_cycle_log: bool,
    refreshing: bool,
    /// 닫은 배너의 문구 묶음. 같은 경고면 다시 띄우지 않고, 새 경고가 생기면 다시 띄운다.
    banner_dismissed: Option<String>,
    selfcheck_text: Option<String>,
    /// 마지막 토스 연결 테스트 결과 (성공 여부, 문구).
    toss_status: Option<(bool, String)>,
}

impl QuantApp {
    pub fn new(cc: &eframe::CreationContext<'_>) -> QuantApp {
        ui::install_fonts(&cc.egui_ctx);
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .expect("tokio runtime");

        let db_path = db::default_db_path();
        let mut startup_note = String::new();
        let (store, cfg) = match Store::open(&db_path) {
            Ok((store, report)) => {
                if let Some(msg) = &report.recovered {
                    startup_note = msg.clone();
                } else if report.created {
                    startup_note = format!(
                        "새 데이터베이스를 만들었습니다 · {}",
                        db_path.display()
                    );
                }
                let cfg = store.load_config();
                (Arc::new(Mutex::new(store)), cfg)
            }
            Err(e) => {
                startup_note = format!("DB 를 열지 못해 임시 메모리 모드로 시작합니다: {e}");
                let store = Store::memory().expect("memory db");
                let cfg = AppConfig::default();
                (Arc::new(Mutex::new(store)), cfg)
            }
        };

        let mut shared = SharedData::new(cfg.clone());
        shared.startup_note = startup_note.clone();
        let (tx, rx) = std::sync::mpsc::channel();

        let mut app = QuantApp {
            shared: Arc::new(Mutex::new(shared)),
            store,
            rt,
            running: Arc::new(AtomicBool::new(false)),
            tx,
            rx,
            cfg: cfg.clone(),
            tab: Tab::Home,
            dark: cfg.theme_dark,
            applied_dark: None,
            toasts: Vec::new(),
            universe_input: String::new(),
            deposit_input: String::new(),
            ai_key_input: String::new(),
            backtest_symbol: "SPY".to_string(),
            backtest_result: None,
            backtest_running: false,
            unlock_confirm_open: false,
            db_path: db_path.display().to_string(),
            show_cycle_log: false,
            refreshing: false,
            banner_dismissed: None,
            selfcheck_text: None,
            toss_status: None,
        };
        app.spawn_refresh();
        if let Ok(store) = app.store.lock() {
            app.ai_key_input = store.get_setting("ai_api_key").unwrap_or_default();
        }
        let key = app.ai_key_input.clone();
        if let Ok(mut s) = app.shared.lock() {
            s.ai_api_key = key;
        }
        app
    }

    // ------------------------------------------------------------ 비동기 작업
    fn spawn_refresh(&mut self) {
        if self.refreshing {
            return;
        }
        self.refreshing = true;
        let store = self.store.clone();
        let shared = self.shared.clone();
        let cfg = self.cfg.clone();
        let tx = self.tx.clone();
        self.rt.spawn(async move {
            match Engine::new(store, &cfg) {
                Ok(mut engine) => {
                    if let Err(e) = engine.refresh_only(&cfg, &shared).await {
                        let _ = tx.send(UiMsg::Toast(format!("새로고침 실패: {e}")));
                    } else {
                        let _ = tx.send(UiMsg::Log("시세·자산을 새로고침했습니다".into()));
                    }
                }
                Err(e) => {
                    let _ = tx.send(UiMsg::Toast(format!("엔진 시작 실패: {e}")));
                }
            }
            let _ = tx.send(UiMsg::Done("refresh"));
        });
    }

    fn start_bot(&mut self) {
        if self.running.load(Ordering::SeqCst) {
            return;
        }
        self.save_config();
        self.running.store(true, Ordering::SeqCst);
        let store = self.store.clone();
        let shared = self.shared.clone();
        let flag = self.running.clone();
        let tx = self.tx.clone();
        let cfg = self.cfg.clone();
        if let Ok(mut s) = shared.lock() {
            s.status = BotStatus::Running;
            s.push_log(format!(
                "자동매매 시작 — {} 모드 · {}초 주기",
                cfg.mode.label(),
                cfg.cycle_seconds
            ));
        }
        self.rt.spawn(async move {
            let mut engine = match Engine::new(store, &cfg) {
                Ok(e) => e,
                Err(e) => {
                    let _ = tx.send(UiMsg::Toast(format!("엔진 생성 실패: {e}")));
                    if let Ok(mut s) = shared.lock() {
                        s.status = BotStatus::Error;
                    }
                    flag.store(false, Ordering::SeqCst);
                    return;
                }
            };
            while flag.load(Ordering::SeqCst) {
                let cfg = shared.lock().map(|s| s.config.clone()).unwrap_or(cfg.clone());
                engine.reload_clients(&cfg);
                let report = engine.run_cycle(&cfg, &shared).await;
                if let Some(err) = &report.error {
                    let _ = tx.send(UiMsg::Toast(err.clone()));
                }
                let cycle = cfg.cycle_seconds.max(30);
                if let Ok(mut s) = shared.lock() {
                    s.next_cycle_secs = cycle;
                }
                let mut waited = 0u64;
                while waited < cycle * 2 && flag.load(Ordering::SeqCst) {
                    tokio::time::sleep(Duration::from_millis(500)).await;
                    waited += 1;
                }
            }
            if let Ok(mut s) = shared.lock() {
                s.status = BotStatus::Stopped;
                s.push_log("자동매매 정지");
            }
            let _ = tx.send(UiMsg::Done("stop"));
        });
    }

    fn stop_bot(&mut self) {
        self.running.store(false, Ordering::SeqCst);
        if let Ok(mut s) = self.shared.lock() {
            s.push_log("정지 요청 — 진행 중인 사이클이 끝나면 멈춥니다");
        }
    }

    fn run_backtest(&mut self) {
        let symbol = self.backtest_symbol.trim().to_uppercase();
        if symbol.is_empty() {
            self.toast("종목 코드를 입력하세요 (예: SPY)");
            return;
        }
        self.backtest_running = true;
        let tx = self.tx.clone();
        let params = self.cfg.params.clone();
        self.rt.spawn(async move {
            let client = match MarketClient::new() {
                Ok(c) => c,
                Err(e) => {
                    let _ = tx.send(UiMsg::Toast(format!("시세 클라이언트 오류: {e}")));
                    let _ = tx.send(UiMsg::Done("backtest"));
                    return;
                }
            };
            match client.bars(&symbol, "2y").await {
                Ok(bars) => {
                    let result = backtest::run(&symbol, &bars, &params, 1_000.0);
                    let _ = tx.send(UiMsg::Backtest(Box::new(result)));
                }
                Err(e) => {
                    let _ = tx.send(UiMsg::Toast(format!("{symbol} 시세를 가져오지 못했습니다: {e}")));
                }
            }
            let _ = tx.send(UiMsg::Done("backtest"));
        });
    }

    fn test_toss(&mut self) {
        let cfg = self.cfg.toss.clone();
        let tx = self.tx.clone();
        self.rt.spawn(async move {
            match TossClient::new(&cfg) {
                Ok(client) => {
                    if !client.is_configured() {
                        let _ = tx.send(UiMsg::Toast("Client ID/Secret 을 먼저 입력하세요".into()));
                    } else {
                        match client.buying_power().await {
                            Ok(cash) => {
                                let msg = format!("연결 성공 · 매수 가능 ${cash:.2}");
                                let _ = tx.send(UiMsg::Toast(format!("토스증권 {msg}")));
                                let _ = tx.send(UiMsg::TossStatus(true, msg));
                            }
                            Err(e) => {
                                let msg = format!("{e}");
                                let _ = tx.send(UiMsg::Toast(format!("토스증권 연결 실패: {msg}")));
                                let _ = tx.send(UiMsg::TossStatus(false, msg));
                            }
                        }
                    }
                }
                Err(e) => {
                    let _ = tx.send(UiMsg::Toast(format!("클라이언트 생성 실패: {e}")));
                }
            }
            let _ = tx.send(UiMsg::Done("toss"));
        });
    }

    // ------------------------------------------------------------ 상태
    fn toast(&mut self, text: impl Into<String>) {
        let expiry = SystemTimeSeconds::now() + 6.0;
        self.toasts.push((text.into(), expiry));
        if self.toasts.len() > 4 {
            self.toasts.remove(0);
        }
    }

    fn save_config(&self) {
        if let Ok(store) = self.store.lock() {
            let _ = store.save_config(&self.cfg);
        }
        if let Ok(mut s) = self.shared.lock() {
            s.config = self.cfg.clone();
        }
    }

    fn sync_config(&mut self) {
        let running_mode = self
            .shared
            .lock()
            .map(|s| s.config.clone())
            .unwrap_or_else(|_| self.cfg.clone());
        if running_mode != self.cfg {
            self.save_config();
        }
    }

    fn add_deposit(&mut self) {
        let krw: f64 = match self.deposit_input.trim().replace(',', "").parse() {
            Ok(v) if v > 0.0 => v,
            _ => {
                self.toast("입금 금액을 숫자로 입력하세요 (예: 50000)");
                return;
            }
        };
        let rate = {
            let s = self.shared.lock().map(|s| s.fx.rate).unwrap_or(self.cfg.usd_krw_rate);
            if rate_ok(s) {
                s
            } else {
                self.cfg.usd_krw_rate
            }
        };
        let usd = krw / rate;
        let mut ok = false;
        if let Ok(store) = self.store.lock() {
            let broker = self.cfg.mode;
            let total = store.deposited_krw(broker) + krw;
            let dep = Deposit {
                id: 0,
                timestamp: ts_now(),
                amount_krw: krw,
                amount_usd: usd,
                exchange_rate: rate,
                total_deposited_krw: total,
                note: "수동 입금".into(),
                broker,
            };
            if store.insert_deposit(&dep).is_ok() {
                if broker == Broker::Paper {
                    let mut ledger = store
                        .ledger(Broker::Paper)
                        .unwrap_or_else(|| Ledger::new_paper(self.cfg.initial_capital_usd));
                    ledger.cash_usd += usd;
                    ledger.initial_capital_usd += usd;
                    ledger.budget_cap_usd = ledger.budget_cap_usd.max(ledger.initial_capital_usd);
                    ledger.updated_at = ts_now();
                    let _ = store.save_ledger(&ledger);
                }
                ok = true;
            }
        }
        if ok {
            self.deposit_input.clear();
            self.toast(format!("{} 입금을 기록했습니다 (${usd:.2})", fmt_krw(krw)));
            self.spawn_refresh();
        } else {
            self.toast("입금 기록에 실패했습니다");
        }
    }

    fn export_csv(&mut self) {
        let dir = self.export_dir();
        let mut msg = None;
        if let Ok(store) = self.store.lock() {
            std::fs::create_dir_all(&dir).ok();
            let stamp = crate::util::now_kst().format("%Y%m%d_%H%M%S").to_string();
            let trades = dir.join(format!("매매이력_{stamp}.csv"));
            let decisions = dir.join(format!("의사결정로그_{stamp}.csv"));
            match store.export_trades_csv(&trades, None) {
                Ok(n) => {
                    let _ = store.export_decisions_csv(&decisions);
                    msg = Some(format!("CSV 내보내기 완료 — 매매 {n}건 · {}", dir.display()));
                }
                Err(e) => msg = Some(format!("내보내기 실패: {e}")),
            }
        }
        match msg {
            Some(m) => self.toast(m),
            None => self.toast("저장소를 사용할 수 없습니다"),
        }
    }

    fn export_dir(&self) -> PathBuf {
        let base = PathBuf::from(&self.db_path);
        base.parent().map(|p| p.join("exports")).unwrap_or_else(|| PathBuf::from("exports"))
    }

    fn check_integrity(&mut self) {
        let result = self
            .store
            .lock()
            .map(|s| s.integrity_check())
            .unwrap_or_else(|_| "unknown".into());
        self.toast(format!("DB 무결성: {result}"));
    }

    // ------------------------------------------------------------ 화면
    fn header(&mut self, ctx: &egui::Context, p: &Palette) {
        egui::TopBottomPanel::top("header")
            .frame(egui::Frame::new().fill(p.panel).inner_margin(egui::Margin::symmetric(16, 10)))
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    ui.label(egui::RichText::new("🦀 미국주식 AI 퀀트 봇").size(19.0).strong());
                    ui.label(
                        egui::RichText::new(format!(
                            "v{} · Rust 네이티브",
                            crate::APP_VERSION.split('-').next().unwrap_or(crate::APP_VERSION)
                        ))
                        .size(12.0)
                        .color(p.dim),
                    );
                    ui.add_space(14.0);
                    for tab in [Tab::Home, Tab::Trades, Tab::Decisions, Tab::Backtest, Tab::Settings] {
                        let selected = self.tab == tab;
                        if ui
                            .selectable_label(selected, egui::RichText::new(tab.label()).size(14.0))
                            .clicked()
                        {
                            self.tab = tab;
                        }
                    }
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        let theme_label = if self.dark { "☀ 라이트" } else { "🌙 다크" };
                        if ui.button(theme_label).clicked() {
                            self.dark = !self.dark;
                            self.cfg.theme_dark = self.dark;
                        }
                        let updated = self
                            .shared
                            .lock()
                            .ok()
                            .and_then(|s| s.last_update)
                            .map(|t| human_age((now_utc() - t).num_seconds() as f64))
                            .unwrap_or_else(|| "없음".into());
                        ui.label(egui::RichText::new(format!("업데이트 {updated}")).size(12.0).color(p.dim));
                    });
                });
            });
    }

    fn bottom_bar(&mut self, ctx: &egui::Context, p: &Palette) {
        egui::TopBottomPanel::bottom("bottom")
            .frame(egui::Frame::new().fill(p.panel).inner_margin(egui::Margin::symmetric(16, 8)))
            .show(ctx, |ui| {
                let stale: Vec<String> = self
                    .toasts
                    .iter()
                    .filter(|(_, e)| *e > SystemTimeSeconds::now())
                    .map(|(m, _)| m.clone())
                    .collect();
                if let Some(msg) = stale.last() {
                    ui.label(egui::RichText::new(msg).size(13.0).color(p.warn));
                } else {
                    let s = self
                        .shared
                        .lock()
                        .map(|s| s.startup_note.clone())
                        .unwrap_or_default();
                    ui.label(
                        egui::RichText::new(if s.is_empty() {
                            "모의투자 기본값입니다 — 실전 주문은 설정에서 잠금을 풀기 전까지 나가지 않습니다."
                                .to_string()
                        } else {
                            s
                        })
                        .size(12.0)
                        .color(p.dim),
                    );
                }
            });
    }

    /// 첫 화면 맨 위 경고 배너 — 무슨 일인지·무엇을 하면 되는지 한국어 한 줄로 보여 준다.
    /// (DB 복구/손상 · 미확정 주문 · 환율·시세 지연 · 토스 미연동)
    fn health_banner(&mut self, ui: &mut egui::Ui, p: &Palette, data: &SharedData) {
        let alerts = health_alerts(&self.cfg, data, now_utc());
        if alerts.is_empty() {
            self.banner_dismissed = None;
            return;
        }
        let signature = alerts.iter().map(|a| a.text.as_str()).collect::<Vec<_>>().join("|");
        if self.banner_dismissed.as_deref() == Some(signature.as_str()) {
            return;
        }
        let critical = alerts.iter().any(|a| a.critical);
        let accent = if critical { p.down } else { p.warn };
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(2.0_f32, accent))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 10))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        egui::RichText::new(if critical { "⚠ 확인이 필요합니다" } else { "ℹ 참고" })
                            .size(14.0)
                            .strong()
                            .color(accent),
                    );
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if ui.small_button("닫기").clicked() {
                            self.banner_dismissed = Some(signature.clone());
                        }
                    });
                });
                for a in &alerts {
                    ui.label(egui::RichText::new(format!("· {}", a.text)).size(12.5).color(p.text));
                }
            });
        ui.add_space(10.0);
    }

    fn home(&mut self, ui: &mut egui::Ui, p: &Palette, data: SharedData) {
        // ⓪ 데이터·연결 경고 (DB 복구 · 환율/시세 지연 · 미확정 주문 · 토스 미연동)
        self.health_banner(ui, p, &data);
        // ① 모드 / 상태 / 시작·정지
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(egui::RichText::new("모드").size(13.0).color(p.dim));
                    let mut mode = self.cfg.mode;
                    if ui.selectable_label(mode == Broker::Paper, "모의투자").clicked() {
                        mode = Broker::Paper;
                    }
                    if ui.selectable_label(mode == Broker::Toss, "실전(토스)").clicked() {
                        mode = Broker::Toss;
                        if !self.cfg.limits.live_unlock {
                            self.toast("실전 잠금이 걸려 있습니다 — 주문은 드라이런으로만 기록됩니다");
                        }
                    }
                    if mode != self.cfg.mode {
                        self.cfg.mode = mode;
                        self.save_config();
                    }
                    ui.add_space(10.0);
                    let (label, color) = match data.status {
                        BotStatus::Running => ("● 가동 중".to_string(), p.up),
                        BotStatus::Stopped => ("● 정지".to_string(), p.dim),
                        BotStatus::Error => ("● 오류".to_string(), p.down),
                    };
                    ui::chip(ui, p, &label, color);
                    ui.add_space(6.0);
                    ui.label(
                        egui::RichText::new(format!("미국장 {}", data.market.state))
                            .size(12.5)
                            .color(if data.market.is_open { p.up } else { p.dim }),
                    );
                    ui.label(
                        egui::RichText::new(&data.market.kst_window)
                            .size(12.0)
                            .color(p.dim),
                    );
                    if self.cfg.mode == Broker::Toss {
                        if self.cfg.toss.is_configured() {
                            ui::chip(
                                ui,
                                p,
                                if self.cfg.limits.live_unlock { "토스 연동 · 실주문 가능" } else { "토스 연동 · 드라이런" },
                                if self.cfg.limits.live_unlock { p.down } else { p.dim },
                            );
                        } else {
                            ui::chip(ui, p, "토스 미연동(설정 필요)", p.warn);
                        }
                    }
                    if data.fx.stale {
                        ui::chip(ui, p, "환율 지연·이전값", p.warn);
                    }
                    if let Some(age) = data.last_update {
                        let mins = (now_utc() - age).num_seconds().max(0) as f64 / 60.0;
                        if mins >= 10.0 {
                            ui::chip(ui, p, &format!("시세 {}분 전", mins.round()), p.warn);
                        }
                    }

                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if self.running.load(Ordering::SeqCst) {
                            if ui
                                .add(
                                    egui::Button::new(
                                        egui::RichText::new("■ 정지").size(15.0).color(egui::Color32::WHITE),
                                    )
                                    .fill(p.down),
                                )
                                .clicked()
                            {
                                self.stop_bot();
                            }
                        } else if ui
                            .add(
                                egui::Button::new(
                                    egui::RichText::new("▶ 자동매매 시작").size(15.0).color(egui::Color32::BLACK),
                                )
                                .fill(p.up),
                            )
                            .clicked()
                        {
                            self.start_bot();
                        }
                        if ui.button("↻ 새로고침").clicked() {
                            self.spawn_refresh();
                        }
                    });
                });
                if data.status == BotStatus::Running {
                    // 당일 변동률 → 일일 손실 한도 대비 사용률(초보자가 "지금 위험한가"를 바로 알게)
                    let day_pct = crate::util::daily_return_pct(
                        data.equity_usd,
                        data.equity_usd - data.today_pnl_usd,
                    );
                    let used = crate::safety::daily_loss_used_pct(day_pct, self.cfg.limits.daily_loss_pct);
                    ui.label(
                        egui::RichText::new(format!(
                            "다음 사이클까지 최대 {}초 · 환율 {} · {} · 오늘 {day_pct:+.2}% (손실 한도 -{:.1}% 중 {used:.0}% 사용)",
                            data.next_cycle_secs,
                            data.fx.label(),
                            data.config.ai.label(),
                            self.cfg.limits.daily_loss_pct
                        ))
                        .size(12.0)
                        .color(if used >= 100.0 { p.down } else { p.dim }),
                    );
                }
            });
        ui.add_space(10.0);

        // ② 자산 카드 3개
        let rate = if rate_ok(data.fx.rate) { data.fx.rate } else { self.cfg.usd_krw_rate };
        let today_pct = crate::util::daily_return_pct(
            data.equity_usd,
            data.equity_usd - data.today_pnl_usd,
        );
        let principal = data.dca.as_ref().map(|d| d.principal_usd).unwrap_or(0.0);
        let total_pct = if principal > 0.0 { data.total_pnl_usd / principal * 100.0 } else { 0.0 };
        ui.columns(3, |cols| {
            ui::card(
                &mut cols[0],
                p,
                "총 자산",
                &fmt_krw(data.equity_usd * rate),
                &format!("{} · 현금 {}", fmt_usd(data.equity_usd), fmt_usd(data.cash_usd)),
                p.text,
            );
            ui::card(
                &mut cols[1],
                p,
                "오늘 수익",
                &fmt_krw(data.today_pnl_usd * rate),
                &format!("{} ({})", fmt_signed_usd(data.today_pnl_usd), fmt_pct(today_pct)),
                if data.today_pnl_usd >= 0.0 { p.up } else { p.down },
            );
            ui::card(
                &mut cols[2],
                p,
                "누적 수익 (적립 원금 대비)",
                &fmt_krw(data.total_pnl_usd * rate),
                &format!(
                    "{} ({}) · 원금 {}",
                    fmt_signed_usd(data.total_pnl_usd),
                    fmt_pct(total_pct),
                    fmt_krw_short(principal * rate)
                ),
                if data.total_pnl_usd >= 0.0 { p.up } else { p.down },
            );
        });
        ui.add_space(10.0);

        // ③ 보유 종목 + AI 한 줄
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui::section_title(ui, p, "보유 종목", "봇이 산 물량만 표시됩니다");
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if data.regime_bear {
                            ui::chip(ui, p, "약세장 방어 중", p.warn);
                        }
                        if let Some(v) = data.vix_level {
                            ui::chip(
                                ui,
                                p,
                                &format!("VIX {v:.1}"),
                                if v >= self.cfg.params.vix_hot_level { p.down } else { p.dim },
                            );
                        }
                    });
                });
                ui.add_space(4.0);
                if data.positions.is_empty() {
                    ui.label(
                        egui::RichText::new(
                            "아직 보유 종목이 없습니다. 자동매매를 시작하면 추세 조건을 통과할 때만 소액으로 삽니다.",
                        )
                        .size(13.0)
                        .color(p.dim),
                    );
                } else {
                    egui::Grid::new("positions_grid")
                        .num_columns(7)
                        .spacing([14.0, 6.0])
                        .striped(true)
                        .show(ui, |ui| {
                            ui::table_header(ui, p, &["종목", "수량", "평단", "현재가", "평가손익", "스탑", "AI 한 줄"]);
                            for pos in &data.positions {
                                ui.label(egui::RichText::new(&pos.ticker).strong());
                                ui.label(fmt_shares(pos.shares));
                                ui.label(fmt_usd(pos.avg_price));
                                ui.label(fmt_usd(pos.current_price));
                                let color = if pos.unrealized_pnl >= 0.0 { p.up } else { p.down };
                                ui.label(
                                    egui::RichText::new(format!(
                                        "{} ({})",
                                        fmt_signed_usd(pos.unrealized_pnl),
                                        fmt_pct(pos.pnl_pct())
                                    ))
                                    .color(color),
                                );
                                let stop_text = match crate::strategy::stop_distance_pct(
                                    pos.current_price,
                                    pos.stop_price,
                                ) {
                                    Some(gap) => format!("{} ({gap:+.1}%)", fmt_usd(pos.stop_price)),
                                    None => "-".to_string(),
                                };
                                ui.label(egui::RichText::new(stop_text).color(p.dim));
                                let view = data
                                    .ai_views
                                    .get(&pos.ticker)
                                    .map(|v| v.text.clone())
                                    .unwrap_or_else(|| "-".to_string());
                                ui.label(
                                    egui::RichText::new(crate::util::ellipsize(&view, 28))
                                        .size(12.5)
                                        .color(p.dim),
                                )
                                .on_hover_text(&view);
                                ui.end_row();
                            }
                        });
                }
                if !data.broker_holdings.is_empty() {
                    ui.add_space(6.0);
                    ui.label(
                        egui::RichText::new(format!(
                            "증권사 계좌 보유 {}종목은 읽기 전용입니다 — 봇은 이 물량을 매도하지 않습니다.",
                            data.broker_holdings.len()
                        ))
                        .size(12.0)
                        .color(p.dim),
                    );
                }
            });
        ui.add_space(10.0);

        // ④ 적립 원금 vs 전략 수익 그래프
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui::section_title(ui, p, "적립 원금 vs 전략 수익", "입금은 늘지만 번 돈은 따로 봐야 합니다");
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if let Some(dca) = &data.dca {
                            ui.label(
                                egui::RichText::new(format!(
                                    "순수익 {} · TWR {}",
                                    fmt_signed_usd(dca.profit_usd),
                                    fmt_pct(dca.twr_pct)
                                ))
                                .size(12.5)
                                .color(if dca.profit_usd >= 0.0 { p.up } else { p.down }),
                            );
                        }
                    });
                });
                let points = data.dca.as_ref().map(|d| d.points.clone()).unwrap_or_default();
                if points.len() < 2 {
                    ui.label(
                        egui::RichText::new(
                            "그래프는 2일 이상 지나야 그려집니다. 지금은 숫자 카드로 확인하세요.",
                        )
                        .size(13.0)
                        .color(p.dim),
                    );
                } else {
                    let base = points[0].date;
                    let equity: Vec<[f64; 2]> = points
                        .iter()
                        .map(|pt| [(pt.date - base).num_days() as f64, pt.equity_usd])
                        .collect();
                    let principal_line: Vec<[f64; 2]> = points
                        .iter()
                        .map(|pt| [(pt.date - base).num_days() as f64, pt.principal_usd])
                        .collect();
                    Plot::new("dca_plot")
                        .height(200.0)
                        .legend(Legend::default())
                        .allow_drag(false)
                        .allow_zoom(false)
                        .allow_scroll(false)
                        .show(ui, |plot_ui| {
                            plot_ui.line(
                                Line::new("총 자산", PlotPoints::from(equity))
                                    .color(p.up)
                                    .width(2.0_f32),
                            );
                            plot_ui.line(
                                Line::new("적립 원금", PlotPoints::from(principal_line))
                                    .color(p.dim)
                                    .width(1.5_f32),
                            );
                        });
                    ui.label(
                        egui::RichText::new(format!(
                            "{} ~ {} ({}일)",
                            points[0].date,
                            points[points.len() - 1].date,
                            (points[points.len() - 1].date - base).num_days()
                        ))
                        .size(12.0)
                        .color(p.dim),
                    );
                }
                if let Some(dca) = &data.dca {
                    ui.label(egui::RichText::new(&dca.note).size(12.0).color(p.dim));
                }
            });
        ui.add_space(10.0);

        // 사이클 로그(접이식)
        egui::CollapsingHeader::new(egui::RichText::new("이번 사이클 기록").size(14.0))
            .default_open(self.show_cycle_log)
            .show(ui, |ui| {
                if let Some(report) = &data.report {
                    ui.label(
                        egui::RichText::new(format!(
                            "{} ~ {} · {}",
                            report.started_at,
                            report.finished_at,
                            report.summary()
                        ))
                        .size(12.5)
                        .color(p.dim),
                    );
                }
                let logs: Vec<String> = data.log.iter().rev().take(40).cloned().collect();
                if logs.is_empty() {
                    ui.label(egui::RichText::new("기록 없음").size(12.0).color(p.dim));
                } else {
                    for line in logs {
                        ui.label(egui::RichText::new(line).size(12.0).color(p.dim));
                    }
                }
            });
    }
}

impl eframe::App for QuantApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        ctx.request_repaint_after(Duration::from_millis(700));
        if self.applied_dark != Some(self.dark) {
            ui::apply_theme(ctx, self.dark);
            self.applied_dark = Some(self.dark);
        }
        // 비동기 메시지 처리
        let now = SystemTimeSeconds::now();
        while let Ok(msg) = self.rx.try_recv() {
            match msg {
                UiMsg::Toast(t) => self.toast(t),
                UiMsg::Log(l) => {
                    if let Ok(mut s) = self.shared.lock() {
                        s.push_log(l);
                    }
                }
                UiMsg::Backtest(r) => {
                    self.backtest_result = Some(*r);
                }
                UiMsg::TossStatus(ok, text) => {
                    self.toss_status = Some((ok, text));
                }
                UiMsg::Done(kind) => {
                    if kind == "refresh" {
                        self.refreshing = false;
                    } else if kind == "backtest" {
                        self.backtest_running = false;
                    }
                }
            }
        }
        self.toasts.retain(|(_, e)| *e > now);
        if self.dark != self.cfg.theme_dark {
            self.cfg.theme_dark = self.dark;
        }
        // AI 키는 공유 상태로 넘기고 DB 에도 저장(내 PC 밖으로 나가지 않는다)
        {
            let needs = self.shared.lock().map(|s| s.ai_api_key != self.ai_key_input).unwrap_or(false);
            if needs {
                if let Ok(mut s) = self.shared.lock() {
                    s.ai_api_key = self.ai_key_input.clone();
                }
                if let Ok(store) = self.store.lock() {
                    let _ = store.set_setting("ai_api_key", &self.ai_key_input);
                }
            }
        }

        let p = palette(self.dark);
        let data = self
            .shared
            .lock()
            .map(|s| s.clone())
            .unwrap_or_else(|_| SharedData::new(self.cfg.clone()));

        self.header(ctx, &p);
        self.bottom_bar(ctx, &p);

        egui::CentralPanel::default()
            .frame(egui::Frame::new().fill(p.bg).inner_margin(egui::Margin::symmetric(16, 12)))
            .show(ctx, |ui| {
                egui::ScrollArea::vertical()
                    .auto_shrink([false, false])
                    .show(ui, |ui| match self.tab {
                        Tab::Home => self.home(ui, &p, data.clone()),
                        Tab::Trades => self.trades_tab(ui, &p, &data),
                        Tab::Decisions => self.decisions_tab(ui, &p, &data),
                        Tab::Backtest => self.backtest_tab(ui, &p),
                        Tab::Settings => self.settings_tab(ui, &p, &data),
                    });
            });

        self.sync_config();
    }
}

impl QuantApp {
    fn trades_tab(&mut self, ui: &mut egui::Ui, p: &Palette, data: &SharedData) {
        ui.horizontal(|ui| {
            ui::section_title(ui, p, "매매 이력", "봇이 실제로 사고판 기록입니다");
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui.button("CSV 내보내기").clicked() {
                    self.export_csv();
                }
            });
        });
        ui.add_space(6.0);
        if data.trades.is_empty() {
            ui.label(
                egui::RichText::new("아직 매매 기록이 없습니다. 조건이 맞지 않으면 봇은 아무것도 사지 않습니다.")
                    .size(13.0)
                    .color(p.dim),
            );
            return;
        }
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(12, 10))
            .show(ui, |ui| {
                egui::Grid::new("trades_grid")
                    .num_columns(8)
                    .spacing([12.0, 6.0])
                    .striped(true)
                    .show(ui, |ui| {
                        ui::table_header(
                            ui,
                            p,
                            &["시각", "종목", "구분", "가격", "수량", "금액", "손익", "사유"],
                        );
                        for t in &data.trades {
                            ui.label(egui::RichText::new(&t.timestamp).size(12.0));
                            ui.label(egui::RichText::new(&t.ticker).strong());
                            let color = if t.action == crate::model::Side::Buy { p.accent } else { p.warn };
                            ui.label(egui::RichText::new(t.action.label()).color(color).size(12.5));
                            ui.label(fmt_usd(t.price));
                            ui.label(fmt_shares(t.qty));
                            ui.label(fmt_usd(t.amount()));
                            let pc = if t.pnl > 0.0 { p.up } else if t.pnl < 0.0 { p.down } else { p.dim };
                            ui.label(
                                egui::RichText::new(if t.action == crate::model::Side::Sell {
                                    fmt_signed_usd(t.pnl)
                                } else {
                                    "-".to_string()
                                })
                                .color(pc),
                            );
                            ui.label(
                                egui::RichText::new(crate::util::ellipsize(&t.reason, 40))
                                    .size(12.0)
                                    .color(p.dim),
                            )
                            .on_hover_text(&t.reason);
                            ui.end_row();
                        }
                    });
            });
    }

    fn decisions_tab(&mut self, ui: &mut egui::Ui, p: &Palette, data: &SharedData) {
        ui::section_title(ui, p, "의사결정 로그", "왜 샀는지·왜 안 샀는지까지 남깁니다");
        ui.add_space(6.0);
        if data.decisions.is_empty() {
            ui.label(
                egui::RichText::new("사이클이 한 번 돌면 여기에 판단 근거가 쌓입니다.")
                    .size(13.0)
                    .color(p.dim),
            );
            return;
        }
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(12, 10))
            .show(ui, |ui| {
                egui::Grid::new("decision_grid")
                    .num_columns(7)
                    .spacing([12.0, 6.0])
                    .striped(true)
                    .show(ui, |ui| {
                        ui::table_header(ui, p, &["시각", "종목", "판정", "사유", "가격", "추세", "RSI"]);
                        for d in &data.decisions {
                            ui.label(egui::RichText::new(&d.created_at).size(12.0));
                            ui.label(egui::RichText::new(&d.symbol).strong());
                            let (label, color) = match d.decision.as_str() {
                                "BUY" => ("매수", p.up),
                                "SELL" => ("매도", p.warn),
                                _ => ("건너뜀", p.dim),
                            };
                            ui.label(egui::RichText::new(label).color(color).size(12.5));
                            ui.label(
                                egui::RichText::new(crate::util::ellipsize(&d.reason, 50))
                                    .size(12.0)
                                    .color(p.dim),
                            )
                            .on_hover_text(&d.reason);
                            ui.label(
                                d.price
                                    .map(fmt_usd)
                                    .unwrap_or_else(|| "-".to_string()),
                            );
                            ui.label(egui::RichText::new(&d.trend).size(12.0).color(p.dim));
                            ui.label(
                                d.rsi14
                                    .map(|v| format!("{v:.1}"))
                                    .unwrap_or_else(|| "-".to_string()),
                            );
                            ui.end_row();
                        }
                    });
            });
    }

    fn backtest_tab(&mut self, ui: &mut egui::Ui, p: &Palette) {
        ui::section_title(ui, p, "백테스트", "같은 규칙을 과거 2년에 적용해 봅니다(매수·매도 판단 참고용)");
        ui.add_space(6.0);
        ui.horizontal(|ui| {
            ui.label("종목");
            ui.add(
                egui::TextEdit::singleline(&mut self.backtest_symbol)
                    .desired_width(90.0)
                    .hint_text("SPY"),
            );
            if ui.button("실행").clicked() {
                self.run_backtest();
            }
            if self.backtest_running {
                ui.spinner();
                ui.label(egui::RichText::new("계산 중…").size(12.0).color(p.dim));
            }
        });
        ui.add_space(8.0);
        if let Some(r) = &self.backtest_result {
            egui::Frame::new()
                .fill(p.card)
                .stroke(egui::Stroke::new(1.0_f32, p.line))
                .corner_radius(egui::CornerRadius::same(10))
                .inner_margin(egui::Margin::symmetric(14, 12))
                .show(ui, |ui| {
                    ui.label(egui::RichText::new(r.summary()).size(13.5).strong());
                    ui.label(
                        egui::RichText::new(format!(
                            "{} → {} · 최대낙폭 {:.1}% · 거래 {}회",
                            fmt_usd(r.start_equity),
                            fmt_usd(r.end_equity),
                            r.max_drawdown_pct,
                            r.trades.len()
                        ))
                        .size(12.5)
                        .color(p.dim),
                    );
                    if r.equity_curve.len() > 2 {
                        let curve: Vec<[f64; 2]> = r
                            .equity_curve
                            .iter()
                            .enumerate()
                            .map(|(i, (_, v))| [i as f64, *v])
                            .collect();
                        Plot::new("backtest_plot")
                            .height(190.0)
                            .allow_drag(false)
                            .allow_zoom(false)
                            .allow_scroll(false)
                            .show(ui, |plot_ui| {
                                plot_ui.line(
                                    Line::new("자산", PlotPoints::from(curve)).color(p.up).width(2.0_f32),
                                );
                            });
                    }
                    if !r.trades.is_empty() {
                        egui::Grid::new("bt_trades")
                            .num_columns(5)
                            .spacing([12.0, 5.0])
                            .striped(true)
                            .show(ui, |ui| {
                                ui::table_header(ui, p, &["진입", "청산", "수익률", "보유일", "사유"]);
                                for t in r.trades.iter().rev().take(20) {
                                    ui.label(egui::RichText::new(&t.entry_date).size(12.0));
                                    ui.label(egui::RichText::new(&t.exit_date).size(12.0));
                                    ui.label(
                                        egui::RichText::new(fmt_pct(t.pnl_pct))
                                            .color(if t.pnl_pct >= 0.0 { p.up } else { p.down }),
                                    );
                                    ui.label(format!("{}일", t.hold_days));
                                    ui.label(
                                egui::RichText::new(crate::util::ellipsize(&t.reason, 40))
                                    .size(12.0)
                                    .color(p.dim),
                            )
                            .on_hover_text(&t.reason);
                                    ui.end_row();
                                }
                            });
                    }
                    ui.label(egui::RichText::new(&r.note).size(12.0).color(p.dim));
                });
        } else {
            ui.label(
                egui::RichText::new("종목을 넣고 실행을 누르면 과거 성적을 보여줍니다.")
                    .size(13.0)
                    .color(p.dim),
            );
        }
    }
}

impl QuantApp {
    fn settings_tab(&mut self, ui: &mut egui::Ui, p: &Palette, data: &SharedData) {
        ui::section_title(ui, p, "설정", "바꾼 값은 바로 저장되고 다음 사이클부터 적용됩니다");
        ui.add_space(6.0);

        // 1) 성향 프리셋 3단계
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui::section_title(ui, p, "투자 성향", "같은 전략을 리스크 크기만 바꿔 운용합니다");
                ui.add_space(4.0);
                ui.horizontal_wrapped(|ui| {
                    for profile in RiskProfile::all() {
                        let selected = self.cfg.profile == profile;
                        if ui
                            .add(egui::Button::new(
                                egui::RichText::new(profile.label())
                                    .size(14.5)
                                    .color(if selected { egui::Color32::BLACK } else { p.text }),
                            )
                            .fill(if selected { p.accent } else { p.panel }))
                            .clicked()
                        {
                            self.cfg.profile = profile;
                            self.cfg.params = profile.apply(&crate::config::StrategyParams::default());
                        }
                        ui.label(
                            egui::RichText::new(profile.description())
                                .size(12.0)
                                .color(if selected { p.text } else { p.dim }),
                        );
                        ui.add_space(6.0);
                    }
                });
                let drift = self.cfg.profile_drift();
                if !drift.is_empty() {
                    ui.label(
                        egui::RichText::new(format!(
                            "프리셋과 다른 값이 있습니다: {} — 직접 조정한 상태입니다(다시 프리셋을 누르면 초기화).",
                            drift.join(", ")
                        ))
                        .size(12.0)
                        .color(p.warn),
                    );
                }
                ui.label(
                    egui::RichText::new(format!(
                        "현재: 종목당 리스크 {:.1}% · 최대 {}종목 · ATR 배수 {:.2} · 최소 보유 {}일 · heat {:.1}%",
                        self.cfg.params.risk_per_trade_pct,
                        self.cfg.params.max_positions,
                        self.cfg.params.atr_mult,
                        self.cfg.params.min_hold_days,
                        self.cfg.params.heat_pct
                    ))
                    .size(12.5)
                    .color(p.dim),
                );
            });
        ui.add_space(10.0);

        // 2) 안전 한도 + 실전 잠금
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui::section_title(ui, p, "안전 한도 (3중 분리)", "봇은 이 한도를 넘는 주문을 절대 내지 않습니다");
                ui.add_space(4.0);
                egui::Grid::new("limits_grid")
                    .num_columns(2)
                    .spacing([16.0, 8.0])
                    .show(ui, |ui| {
                        ui.label("봇 예산 상한 (원)");
                        ui.horizontal(|ui| {
                            ui.add(
                                egui::DragValue::new(&mut self.cfg.limits.bot_budget_krw)
                                    .speed(1_000.0)
                                    .range(10_000.0..=10_000_000.0),
                            );
                            ui.label(
                                egui::RichText::new(format!("≈ ${:.2}", self.cfg.budget_cap_usd()))
                                    .size(12.0)
                                    .color(p.dim),
                            );
                        });
                        ui.end_row();
                        ui.label("1회 최대 주문 (달러)");
                        ui.add(egui::DragValue::new(&mut self.cfg.limits.max_order_usd).speed(1.0).range(1.0..=10_000.0));
                        ui.end_row();
                        ui.label("1회 최대 주문 (원화)");
                        ui.add(egui::DragValue::new(&mut self.cfg.limits.max_order_krw).speed(1_000.0).range(1_000.0..=10_000_000.0));
                        ui.end_row();
                        ui.label("일일 손실 한도 (%)");
                        ui.add(egui::Slider::new(&mut self.cfg.limits.daily_loss_pct, 0.5..=20.0).suffix("%"));
                        ui.end_row();
                        ui.label("시세 신선도 허용 (분)");
                        ui.add(egui::Slider::new(&mut self.cfg.limits.stale_max_age_min, 1.0..=120.0).suffix("분"));
                        ui.end_row();
                        ui.label("시가 갭 추격 금지 (%)");
                        ui.add(egui::Slider::new(&mut self.cfg.limits.max_gap_pct, 1.0..=20.0).suffix("%"));
                        ui.end_row();
                        ui.label("RSI 과매수 차단");
                        ui.add(egui::Slider::new(&mut self.cfg.limits.rsi_overbought, 60.0..=95.0));
                        ui.end_row();
                        ui.label("연속 손실 자동 휴식");
                        ui.add(egui::DragValue::new(&mut self.cfg.limits.consec_loss_limit).range(1..=10).suffix("회"));
                        ui.end_row();
                    });
                ui.add_space(6.0);
                ui.separator();
                let mut unlock = self.cfg.limits.live_unlock;
                if ui
                    .checkbox(&mut unlock, "실전 주문 허용 (잠금 해제)")
                    .changed()
                {
                    if unlock {
                        self.unlock_confirm_open = true;
                        self.cfg.limits.live_unlock = false;
                    } else {
                        self.cfg.limits.live_unlock = false;
                        self.unlock_confirm_open = false;
                        self.toast("실전 잠금을 다시 걸었습니다 — 모든 주문은 드라이런입니다");
                    }
                }
                if self.unlock_confirm_open {
                    ui.label(
                        egui::RichText::new(
                            "잠금을 풀면 봇이 실제 돈으로 주문합니다. 위 한도(예산 상한·1회 한도)는 그대로 적용됩니다.",
                        )
                        .size(12.5)
                        .color(p.warn),
                    );
                    ui.horizontal(|ui| {
                        if ui
                            .add(egui::Button::new("위험을 이해했습니다 — 잠금 해제").fill(p.down))
                            .clicked()
                        {
                            self.cfg.limits.live_unlock = true;
                            self.unlock_confirm_open = false;
                            self.toast("실전 잠금을 해제했습니다 — 주문 전 안전 게이트는 그대로 동작합니다");
                        }
                        if ui.button("취소").clicked() {
                            self.unlock_confirm_open = false;
                        }
                    });
                }
                let mut kill = self.cfg.limits.kill_switch;
                if ui.checkbox(&mut kill, "수동 킬스위치 (모든 신규 주문 중지)").changed() {
                    self.cfg.limits.kill_switch = kill;
                }
                if self.cfg.limits.live_unlock {
                    ui::chip(ui, p, "실전 잠금 해제됨", p.down);
                } else {
                    ui::chip(ui, p, "실전 잠금(드라이런)", p.dim);
                }
            });
        ui.add_space(10.0);

        // 3) 브로커(토스)
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui::section_title(ui, p, "토스증권 Open API", "Client ID/Secret 은 내 PC 의 DB 에만 저장됩니다");
                ui.add_space(4.0);
                egui::Grid::new("toss_grid")
                    .num_columns(2)
                    .spacing([14.0, 8.0])
                    .show(ui, |ui| {
                        ui.label("주소");
                        ui.add(
                            egui::TextEdit::singleline(&mut self.cfg.toss.base_url)
                                .desired_width(320.0)
                                .hint_text("https://openapi.tossinvest.com"),
                        );
                        ui.end_row();
                        ui.label("Client ID");
                        ui.add(egui::TextEdit::singleline(&mut self.cfg.toss.client_id).desired_width(320.0));
                        ui.end_row();
                        ui.label("Client Secret");
                        ui.add(
                            egui::TextEdit::singleline(&mut self.cfg.toss.client_secret)
                                .desired_width(320.0)
                                .password(true),
                        );
                        ui.end_row();
                        ui.label("계좌 일련번호(선택)");
                        ui.add(egui::TextEdit::singleline(&mut self.cfg.toss.account_seq).desired_width(320.0));
                        ui.end_row();
                    });
                ui.horizontal(|ui| {
                    if ui.button("연결 테스트").clicked() {
                        self.test_toss();
                    }
                    ui.label(
                        egui::RichText::new("토스증권은 '허용 IP 등록'이 필요합니다 — 이 PC 의 공인 IP 를 등록하세요")
                            .size(12.0)
                            .color(p.dim),
                    );
                });
                if let Some((ok, text)) = &self.toss_status {
                    ui.label(
                        egui::RichText::new(format!(
                            "마지막 연결 테스트: {}{}",
                            if *ok { "성공 — " } else { "실패 — " },
                            text
                        ))
                        .size(12.0)
                        .color(if *ok { p.up } else { p.down }),
                    );
                }
            });
        ui.add_space(10.0);

        // 4) AI
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui::section_title(ui, p, "AI 한 줄 판단", "비워두면 규칙 기반으로만 판단합니다(무료·안전)");
                ui.add_space(4.0);
                let mut kind = match self.cfg.ai {
                    crate::config::AiProvider::None => 0,
                    crate::config::AiProvider::Ollama { .. } => 1,
                    crate::config::AiProvider::Cloud { .. } => 2,
                };
                ui.horizontal(|ui| {
                    ui.label("제공자");
                    egui::ComboBox::from_id_salt("ai_provider")
                        .selected_text(match kind {
                            0 => "사용 안 함(규칙 기반)",
                            1 => "로컬 Ollama",
                            _ => "클라우드 AI",
                        })
                        .show_ui(ui, |ui| {
                            ui.selectable_value(&mut kind, 0, "사용 안 함(규칙 기반)");
                            ui.selectable_value(&mut kind, 1, "로컬 Ollama");
                            ui.selectable_value(&mut kind, 2, "클라우드 AI");
                        });
                });
                match kind {
                    0 => {
                        if !matches!(self.cfg.ai, crate::config::AiProvider::None) {
                            self.cfg.ai = crate::config::AiProvider::None;
                        }
                    }
                    1 => {
                        if !matches!(self.cfg.ai, crate::config::AiProvider::Ollama { .. }) {
                            self.cfg.ai = crate::config::AiProvider::Ollama {
                                url: self.cfg.ollama_url.clone(),
                                model: "llama3.1".to_string(),
                            };
                        }
                        if let crate::config::AiProvider::Ollama { url, model } = &mut self.cfg.ai {
                            egui::Grid::new("ollama_grid").num_columns(2).show(ui, |ui| {
                                ui.label("Ollama 주소");
                                ui.add(egui::TextEdit::singleline(url).desired_width(320.0));
                                ui.end_row();
                                ui.label("모델");
                                ui.add(egui::TextEdit::singleline(model).desired_width(320.0));
                                ui.end_row();
                            });
                        }
                    }
                    _ => {
                        if !matches!(self.cfg.ai, crate::config::AiProvider::Cloud { .. }) {
                            self.cfg.ai = crate::config::AiProvider::Cloud {
                                url: self.cfg.cloud_url.clone(),
                                model: "gpt-4o-mini".to_string(),
                            };
                        }
                        if let crate::config::AiProvider::Cloud { url, model } = &mut self.cfg.ai {
                            egui::Grid::new("cloud_grid").num_columns(2).show(ui, |ui| {
                                ui.label("엔드포인트");
                                ui.add(egui::TextEdit::singleline(url).desired_width(320.0));
                                ui.end_row();
                                ui.label("모델");
                                ui.add(egui::TextEdit::singleline(model).desired_width(320.0));
                                ui.end_row();
                            });
                            ui.label("API 키");
                            ui.add(
                                egui::TextEdit::singleline(&mut self.ai_key_input)
                                    .desired_width(320.0)
                                    .password(true)
                                    .hint_text("sk-…"),
                            );
                        }
                    }
                }
                ui.label(egui::RichText::new(crate::engine::provider_hint(&self.cfg.ai)).size(12.0).color(p.dim));
            });
        ui.add_space(10.0);

        // 5) 유니버스 + 주기
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui::section_title(ui, p, "감시 종목", "최대 20개 · 조건을 통과한 종목만 삽니다");
                ui.horizontal_wrapped(|ui| {
                    let mut remove: Option<String> = None;
                    for sym in &self.cfg.universe {
                        if ui.button(format!("{sym}  ✕")).clicked() {
                            remove = Some(sym.clone());
                        }
                    }
                    if let Some(sym) = remove {
                        self.cfg.universe.retain(|s| *s != sym);
                    }
                });
                ui.horizontal(|ui| {
                    ui.add(
                        egui::TextEdit::singleline(&mut self.universe_input)
                            .desired_width(100.0)
                            .hint_text("예: TSLA"),
                    );
                    if ui.button("추가").clicked() {
                        let sym = self.universe_input.trim().to_uppercase();
                        if sym.is_empty() || sym.len() > 8 {
                            self.toast("종목 코드를 1~8자로 입력하세요");
                        } else if self.cfg.universe.contains(&sym) {
                            self.toast("이미 감시 중인 종목입니다");
                        } else if self.cfg.universe.len() >= 20 {
                            self.toast("감시 종목은 최대 20개입니다");
                        } else {
                            self.cfg.universe.push(sym);
                            self.universe_input.clear();
                        }
                    }
                    ui.add_space(16.0);
                    ui.label("사이클 주기 (초)");
                    ui.add(egui::DragValue::new(&mut self.cfg.cycle_seconds).range(30..=3_600));
                });
            });
        ui.add_space(10.0);

        // 6) 입금·내보내기·데이터
        egui::Frame::new()
            .fill(p.card)
            .stroke(egui::Stroke::new(1.0_f32, p.line))
            .corner_radius(egui::CornerRadius::same(10))
            .inner_margin(egui::Margin::symmetric(14, 12))
            .show(ui, |ui| {
                ui::section_title(ui, p, "적립·기록", "주 5만 원 적립 원금과 전략 수익을 분리해 계산합니다");
                ui.horizontal(|ui| {
                    ui.label("입금액 (원)");
                    ui.add(
                        egui::TextEdit::singleline(&mut self.deposit_input)
                            .desired_width(110.0)
                            .hint_text("50000"),
                    );
                    if ui.button("입금 기록").clicked() {
                        self.add_deposit();
                    }
                    ui.label(
                        egui::RichText::new(format!(
                            "주간 목표 {}",
                            fmt_krw(self.cfg.dca_weekly_krw)
                        ))
                        .size(12.0)
                        .color(p.dim),
                    );
                });
                ui.horizontal(|ui| {
                    if ui.button("CSV 내보내기").clicked() {
                        self.export_csv();
                    }
                    if ui.button("DB 무결성 검사").clicked() {
                        self.check_integrity();
                    }
                    if ui.button("자가점검 실행").clicked() {
                        let report = crate::selfcheck::run(false);
                        self.selfcheck_text = Some(report.text());
                        self.toast(report.summary());
                    }
                    if ui.button("지금 백업").clicked() {
                        let result = self
                            .store
                            .lock()
                            .map(|s| s.backup_now())
                            .unwrap_or_else(|_| Err(anyhow::anyhow!("DB 잠금을 얻지 못했습니다")));
                        match result {
                            Ok(path) => self.toast(format!("백업 저장: {}", path.display())),
                            Err(e) => self.toast(format!("백업 실패: {e}")),
                        }
                    }
                    ui.label(
                        egui::RichText::new(format!("DB: {}", self.db_path))
                            .size(12.0)
                            .color(p.dim),
                    );
                });
                ui.label(
                    egui::RichText::new(format!(
                        "보관된 입금 {}건 · 매매 {}건 · 의사결정 {}건",
                        data.deposit_count,
                        data.trades.len(),
                        data.decisions.len()
                    ))
                    .size(12.0)
                    .color(p.dim),
                );
            });
        ui.add_space(10.0);

        if let Some(text) = self.selfcheck_text.clone() {
            let mut clear = false;
            egui::CollapsingHeader::new(egui::RichText::new("자가점검 결과").size(14.0))
                .default_open(true)
                .show(ui, |ui| {
                    ui.label(
                        egui::RichText::new(&text)
                            .size(12.0)
                            .monospace()
                            .color(p.dim),
                    );
                    if ui.button("결과 지우기").clicked() {
                        clear = true;
                    }
                });
            if clear {
                self.selfcheck_text = None;
            }
            ui.add_space(10.0);
        }

        ui.horizontal(|ui| {
            if ui.button("지금 저장").clicked() {
                self.save_config();
                self.toast("설정을 저장했습니다");
            }
            ui.label(
                egui::RichText::new(format!(
                    "모드 {} · 실전 잠금 {} · 환율 {:.2}",
                    self.cfg.mode.label(),
                    if self.cfg.limits.live_unlock { "해제" } else { "잠금" },
                    data.fx.rate
                ))
                .size(12.0)
                .color(p.dim),
            );
        });
    }
}

fn rate_ok(rate: f64) -> bool {
    rate.is_finite() && rate > 100.0
}

/// 초 단위 시각(토스트 만료용).
struct SystemTimeSeconds;

impl SystemTimeSeconds {
    fn now() -> f64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0)
    }
}

#[allow(dead_code)]
fn _unused_imports_guard(_a: &Arc<Mutex<Store>>, _b: fn(f64) -> String, _c: fn(f64) -> String) {
    let _ = fmt_minutes_between;
    let _ = RiskProfile::Balanced;
}


/// 화면 경고 한 건.
#[derive(Clone, Debug, PartialEq)]
pub struct HealthAlert {
    /// true 면 빨간 테두리(사용자가 반드시 확인해야 함).
    pub critical: bool,
    pub text: String,
}

/// 첫 화면에 띄울 경고 목록을 만든다(순수 함수 — 테스트 가능).
///
/// - DB 복구·손상·메모리 모드 → 심각
/// - 결과 불명 주문(UNKNOWN/SENDING) → 심각
/// - 환율 stale → 참고
/// - 실행 중인데 시세가 15분 넘게 안 갱신 → 참고
/// - 실전 모드인데 토스 ID/Secret 없음 → 참고
pub fn health_alerts(
    cfg: &AppConfig,
    data: &SharedData,
    now: chrono::DateTime<chrono::Utc>,
) -> Vec<HealthAlert> {
    let mut alerts: Vec<HealthAlert> = Vec::new();
    let note = data.startup_note.trim();
    if !note.is_empty() && (note.contains("복구") || note.contains("손상") || note.contains("메모리")) {
        alerts.push(HealthAlert {
            critical: true,
            text: format!("{note} — 원본은 같은 폴더에 .corrupt-<시각> 이름으로 보관했습니다. 매매 기록을 확인해 주세요."),
        });
    }
    let unresolved = data
        .orders
        .iter()
        .filter(|o| matches!(o.status.to_uppercase().as_str(), "UNKNOWN" | "SENDING"))
        .count();
    if unresolved > 0 {
        alerts.push(HealthAlert {
            critical: true,
            text: format!(
                "결과가 확정되지 않은 주문 {unresolved}건 — 증권사 앱에서 체결 여부를 확인하기 전까지 같은 종목 신규 주문을 막습니다."
            ),
        });
    }
    if data.fx.stale && data.fx.rate > 0.0 {
        let age = data
            .fx
            .age_minutes()
            .map(|m| format!("{m:.0}분 전 값"))
            .unwrap_or_else(|| "이전 값".to_string());
        alerts.push(HealthAlert {
            critical: false,
            text: format!("환율이 {age}입니다 — 마지막 정상값으로 원화 환산만 하고, 새 값이 들어오면 자동으로 풀립니다."),
        });
    }
    if let Some(age) = data.last_update {
        let mins = (now - age).num_seconds().max(0) as f64 / 60.0;
        if data.status == BotStatus::Running && mins >= 15.0 {
            alerts.push(HealthAlert {
                critical: false,
                text: format!("시세가 {mins:.0}분째 갱신되지 않았습니다 — 네트워크를 확인하고 ↻ 새로고침을 눌러 주세요."),
            });
        }
    }
    if cfg.mode == Broker::Toss && !cfg.toss.is_configured() {
        alerts.push(HealthAlert {
            critical: false,
            text: "토스증권 Client ID/Secret 이 없습니다 — 실전 모드지만 주문은 나가지 않고 드라이런으로만 기록됩니다. 설정에서 입력하세요.".to_string(),
        });
    }
    alerts
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Duration as ChronoDuration;

    fn data_with(cfg: &AppConfig) -> SharedData {
        SharedData::new(cfg.clone())
    }

    #[test]
    fn db_recovery_note_is_a_critical_alert() {
        let cfg = AppConfig::default();
        let mut data = data_with(&cfg);
        data.startup_note = "DB 손상 감지(integrity) — 원본을 trading.db.corrupt-20261125-003000 로 보존했습니다".into();
        let alerts = health_alerts(&cfg, &data, now_utc());
        assert!(alerts.iter().any(|a| a.critical && a.text.contains("손상")));
        assert!(alerts.iter().any(|a| a.text.contains("corrupt")));
    }

    #[test]
    fn unresolved_orders_are_critical() {
        use crate::model::{OrderRecord, Side};
        let cfg = AppConfig::default();
        let mut data = data_with(&cfg);
        data.orders = vec![OrderRecord {
            id: 1,
            broker: Broker::Toss,
            client_order_id: Some("qb-1".into()),
            order_id: None,
            symbol: "SPY".into(),
            side: Side::Buy,
            qty: 0.2,
            price: Some(100.0),
            order_type: "MARKET".into(),
            status: "UNKNOWN".into(),
            filled_qty: 0.0,
            avg_fill_price: None,
            message: None,
            dry_run: false,
            created_at: ts_now(),
            updated_at: ts_now(),
        }];
        let alerts = health_alerts(&cfg, &data, now_utc());
        assert!(alerts.iter().any(|a| a.critical && a.text.contains("확정되지 않은")));
    }

    #[test]
    fn stale_fx_and_old_quotes_are_warnings() {
        let cfg = AppConfig::default();
        let mut data = data_with(&cfg);
        data.fx.stale = true;
        data.fx.rate = 1_340.0;
        data.status = BotStatus::Running;
        data.last_update = Some(now_utc() - ChronoDuration::minutes(40));
        let alerts = health_alerts(&cfg, &data, now_utc());
        assert!(alerts.iter().any(|a| !a.critical && a.text.contains("환율")));
        assert!(alerts.iter().any(|a| !a.critical && a.text.contains("갱신되지 않았습니다")));
    }

    #[test]
    fn clean_state_has_no_banner() {
        let cfg = AppConfig::default();
        let mut data = data_with(&cfg);
        data.fx.stale = false;
        data.fx.rate = 1_340.0;
        data.last_update = Some(now_utc());
        assert!(health_alerts(&cfg, &data, now_utc()).is_empty());
    }

    #[test]
    fn toss_mode_without_credentials_warns_but_is_not_critical() {
        let mut cfg = AppConfig { mode: Broker::Toss, ..Default::default() };
        cfg.toss.client_id.clear();
        cfg.toss.client_secret.clear();
        let data = data_with(&cfg);
        let alerts = health_alerts(&cfg, &data, now_utc());
        assert!(alerts.iter().any(|a| !a.critical && a.text.contains("Client ID")));
    }
}
