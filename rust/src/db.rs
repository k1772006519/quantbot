//! SQLite 저장소 — quant-bot/database.py 와 호환되는 스키마
//!
//! - 외부 DLL 없이 동작하도록 rusqlite `bundled` 사용
//! - 손상 DB 는 백업 후 자동 복구(원본은 `.corrupt-*` 로 보존)
//! - WAL + busy_timeout 으로 08:00 모의운용 스케줄과 동시 접근해도 안전

use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use chrono::NaiveDate;
use rusqlite::{params, Connection, OptionalExtension};

use crate::config::{AiProvider, AppConfig, RiskProfile, SafetyLimits, StrategyParams, TossConfig};
use crate::model::{
    Broker, DecisionLog, Deposit, Ledger, OrderRecord, Position, PositionSource, RiskState,
    SafetyEvent, Side, Snapshot, Trade,
};
use crate::util::{finite, parse_date, ts_now};

/// DB 열기 결과(복구 여부를 UI 에 알린다).
#[derive(Clone, Debug, Default)]
pub struct OpenReport {
    pub path: String,
    pub created: bool,
    pub recovered: Option<String>,
    pub integrity: String,
    pub migrated: Vec<String>,
}

/// 회계 항등식 점검 결과.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct AccountingCheck {
    pub broker: Broker,
    pub ok: bool,
    /// 토스 모드는 증권사 현금을 쓰므로 항등식 비교가 참고용이다.
    pub comparable: bool,
    pub diff: f64,
    pub cash: f64,
    pub stock_value: f64,
    pub base_capital: f64,
    pub deposits: f64,
    pub realized_pnl: f64,
    pub unrealized_pnl: f64,
    pub fees: f64,
    pub equity: f64,
    pub positions: usize,
}

/// 저장소.
pub struct Store {
    conn: Connection,
    path: PathBuf,
}

impl Store {
    /// 파일 DB 열기(손상 시 자동 백업·복구).
    pub fn open(path: impl AsRef<Path>) -> Result<(Store, OpenReport)> {
        let path = path.as_ref().to_path_buf();
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir).ok();
        }
        let mut report = OpenReport {
            path: path.display().to_string(),
            created: !path.exists(),
            ..Default::default()
        };

        // 1) 기존 파일 무결성 검사
        if path.exists() {
            if let Some(issue) = integrity_issue(&path) {
                let stamp = chrono::Local::now().format("%Y%m%d-%H%M%S");
                let corrupt = path.with_extension(format!("db.corrupt-{stamp}"));
                // WAL/SHM 사이드카를 함께 치운다. 남겨 두면 복구한 DB 에 예전 WAL 이
                // 재생되어 "복구했는데 또 손상"되는 일이 생긴다(Windows 에서 자주 발생).
                let sidecar = |p: &Path, suffix: &str| -> std::path::PathBuf {
                    let mut s = p.as_os_str().to_os_string();
                    s.push(suffix);
                    std::path::PathBuf::from(s)
                };
                for (src, suffix) in [(&path, "-wal"), (&path, "-shm")] {
                    let from = sidecar(src, suffix);
                    if from.exists() {
                        let mut to = corrupt.as_os_str().to_os_string();
                        to.push(suffix);
                        std::fs::rename(&from, std::path::PathBuf::from(to)).ok();
                    }
                }
                std::fs::rename(&path, &corrupt).ok();
                report.recovered = Some(format!(
                    "DB 손상 감지({issue}) — 원본을 {} 로 보존했습니다",
                    corrupt.file_name().map(|v| v.to_string_lossy().to_string()).unwrap_or_default()
                ));
                // 최신 백업 복구 시도
                match restore_latest_backup(&path) {
                    Some(backup) => {
                        report.recovered = Some(format!(
                            "{} · 최신 백업 {} 에서 복구했습니다",
                            report.recovered.unwrap_or_default(),
                            backup.display()
                        ));
                    }
                    None => {
                        report.created = true;
                    }
                }
            }
        }

        let conn = Connection::open(&path).context("DB 파일을 열 수 없습니다")?;
        conn.busy_timeout(std::time::Duration::from_millis(5_000))?;
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.pragma_update(None, "synchronous", "NORMAL")?;
        conn.pragma_update(None, "foreign_keys", "ON")?;

        let store = Store { conn, path };
        store.init_schema()?;
        report.integrity = "ok".to_string();
        // 2) 오늘 백업(하루 1회) — 실패해도 앱은 계속 쓴다
        store.daily_backup_if_needed();
        Ok((store, report))
    }

    /// 테스트용 메모리 DB.
    pub fn memory() -> Result<Store> {
        let conn = Connection::open_in_memory()?;
        conn.busy_timeout(std::time::Duration::from_millis(1_000))?;
        let store = Store { conn, path: PathBuf::from(":memory:") };
        store.init_schema()?;
        Ok(store)
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    fn init_schema(&self) -> Result<()> {
        self.conn.execute_batch(
            r#"
            CREATE TABLE IF NOT EXISTS portfolio (
                id INTEGER PRIMARY KEY,
                cash REAL NOT NULL,
                initial_capital REAL NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS positions (
                ticker TEXT NOT NULL,
                broker TEXT NOT NULL DEFAULT 'PAPER',
                source TEXT NOT NULL DEFAULT 'BOT',
                shares REAL NOT NULL,
                avg_price REAL NOT NULL,
                current_price REAL NOT NULL,
                unrealized_pnl REAL NOT NULL,
                peak_price REAL NOT NULL DEFAULT 0.0,
                stop_price REAL NOT NULL DEFAULT 0.0,
                updated_at TEXT NOT NULL,
                opened_at TEXT,
                PRIMARY KEY (ticker, broker)
            );
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                ticker TEXT NOT NULL,
                action TEXT NOT NULL,
                price REAL NOT NULL,
                qty REAL NOT NULL,
                fee REAL NOT NULL,
                pnl REAL DEFAULT 0.0,
                reason TEXT NOT NULL,
                market_condition TEXT,
                broker TEXT NOT NULL DEFAULT 'PAPER',
                source TEXT NOT NULL DEFAULT 'BOT',
                order_id TEXT,
                status TEXT NOT NULL DEFAULT 'FILLED',
                amount_usd REAL DEFAULT 0.0
            );
            CREATE TABLE IF NOT EXISTS daily_snapshots (
                date TEXT PRIMARY KEY,
                total_equity REAL NOT NULL,
                cash REAL NOT NULL,
                stock_value REAL NOT NULL,
                daily_return_pct REAL NOT NULL,
                cumulative_return_pct REAL NOT NULL,
                holdings_summary TEXT,
                notes TEXT,
                broker TEXT NOT NULL DEFAULT 'PAPER'
            );
            CREATE TABLE IF NOT EXISTS strategy_versions (
                version TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                release_date TEXT NOT NULL,
                parameters_json TEXT NOT NULL,
                changelog TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ai_reflections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                version TEXT NOT NULL,
                issue_identified TEXT NOT NULL,
                lesson_learned TEXT NOT NULL,
                rule_applied TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                amount_krw REAL NOT NULL,
                amount_usd REAL NOT NULL,
                exchange_rate REAL NOT NULL,
                total_deposited_krw REAL NOT NULL,
                note TEXT,
                broker TEXT NOT NULL DEFAULT 'PAPER'
            );
            CREATE INDEX IF NOT EXISTS idx_deposits_broker ON deposits(broker, id);
            CREATE TABLE IF NOT EXISTS bot_ledgers (
                broker TEXT PRIMARY KEY,
                cash_usd REAL NOT NULL,
                initial_capital_usd REAL NOT NULL,
                budget_cap_usd REAL NOT NULL,
                day_start_equity_usd REAL NOT NULL DEFAULT 0.0,
                day_start_date TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                broker TEXT NOT NULL,
                client_order_id TEXT,
                order_id TEXT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                qty REAL NOT NULL,
                price REAL,
                order_type TEXT,
                status TEXT NOT NULL,
                filled_qty REAL DEFAULT 0.0,
                avg_fill_price REAL,
                message TEXT,
                dry_run TEXT NOT NULL DEFAULT 'Y',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS broker_holdings (
                broker TEXT NOT NULL,
                symbol TEXT NOT NULL,
                name TEXT,
                qty REAL NOT NULL,
                avg_price REAL,
                last_price REAL,
                market_value REAL,
                currency TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (broker, symbol)
            );
            CREATE TABLE IF NOT EXISTS broker_snapshots (
                broker TEXT NOT NULL,
                date TEXT NOT NULL,
                total_equity REAL NOT NULL,
                cash REAL NOT NULL,
                stock_value REAL NOT NULL,
                daily_return_pct REAL NOT NULL,
                cumulative_return_pct REAL NOT NULL,
                holdings_summary TEXT,
                notes TEXT,
                PRIMARY KEY (broker, date)
            );
            CREATE TABLE IF NOT EXISTS safety_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                broker TEXT,
                level TEXT NOT NULL,
                rule TEXT NOT NULL,
                detail TEXT
            );
            CREATE TABLE IF NOT EXISTS decision_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                broker TEXT NOT NULL,
                symbol TEXT NOT NULL,
                action TEXT NOT NULL,
                decision TEXT NOT NULL,
                reason TEXT NOT NULL,
                price REAL,
                ema5 REAL,
                ema20 REAL,
                rsi14 REAL,
                gap_pct REAL,
                trend TEXT,
                quote_time TEXT,
                data_age_min REAL,
                extra_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_decision_logs_time ON decision_logs(created_at);
            CREATE INDEX IF NOT EXISTS idx_decision_logs_symbol ON decision_logs(symbol, id);
            CREATE TABLE IF NOT EXISTS bot_risk_state (
                broker TEXT PRIMARY KEY,
                consecutive_losses INTEGER NOT NULL DEFAULT 0,
                last_reset_date TEXT,
                paused INTEGER NOT NULL DEFAULT 0,
                pause_reason TEXT,
                updated_at TEXT NOT NULL
            );
            "#,
        )?;
        // 구버전 DB 호환 — 빠진 컬럼을 채운다(기존 데이터 보존)
        self.ensure_column("positions", "opened_at", "TEXT")?;
        self.ensure_column("positions", "source", "TEXT NOT NULL DEFAULT 'BOT'")?;
        self.ensure_column("positions", "peak_price", "REAL NOT NULL DEFAULT 0.0")?;
        self.ensure_column("positions", "stop_price", "REAL NOT NULL DEFAULT 0.0")?;
        self.ensure_column("trades", "broker", "TEXT NOT NULL DEFAULT 'PAPER'")?;
        self.ensure_column("trades", "source", "TEXT NOT NULL DEFAULT 'BOT'")?;
        self.ensure_column("trades", "order_id", "TEXT")?;
        self.ensure_column("trades", "status", "TEXT NOT NULL DEFAULT 'FILLED'")?;
        self.ensure_column("trades", "amount_usd", "REAL DEFAULT 0.0")?;
        self.ensure_column("daily_snapshots", "broker", "TEXT NOT NULL DEFAULT 'PAPER'")?;
        self.ensure_column("daily_snapshots", "holdings_summary", "TEXT")?;
        self.ensure_column("deposits", "broker", "TEXT NOT NULL DEFAULT 'PAPER'")?;
        self.conn.execute(
            "UPDATE positions SET peak_price = MAX(avg_price, current_price)
             WHERE peak_price IS NULL OR peak_price <= 0",
            [],
        )?;
        self.conn.execute(
            "UPDATE positions SET opened_at = updated_at WHERE opened_at IS NULL OR opened_at = ''",
            [],
        )?;
        // v3.1 마이그레이션 — v3.0 은 daily_snapshots(date PK)에만 썼다.
        // 기존 스냅샷을 브로커별 표로 한 번 옮겨 둔다(이미 있으면 그대로 둔다 — 멱등).
        self.conn.execute(
            "INSERT OR IGNORE INTO broker_snapshots
                (broker, date, total_equity, cash, stock_value, daily_return_pct,
                 cumulative_return_pct, holdings_summary, notes)
             SELECT COALESCE(NULLIF(UPPER(broker), ''), 'PAPER'), date, total_equity, cash, stock_value,
                    daily_return_pct, cumulative_return_pct, holdings_summary, notes
             FROM daily_snapshots",
            [],
        )?;
        Ok(())
    }

    fn ensure_column(&self, table: &str, column: &str, ddl: &str) -> Result<()> {
        let mut stmt = self.conn.prepare(&format!("PRAGMA table_info({table})"))?;
        let exists = stmt
            .query_map([], |row| row.get::<_, String>(1))?
            .filter_map(|r| r.ok())
            .any(|name| name.eq_ignore_ascii_case(column));
        drop(stmt);
        if !exists {
            self.conn
                .execute(&format!("ALTER TABLE {table} ADD COLUMN {column} {ddl}"), [])
                .with_context(|| format!("{table}.{column} 컬럼 추가 실패"))?;
        }
        Ok(())
    }

    // ---------------------------------------------------------------- 설정
    pub fn get_setting(&self, key: &str) -> Option<String> {
        self.conn
            .query_row("SELECT value FROM settings WHERE key = ?1", params![key], |row| {
                row.get::<_, String>(0)
            })
            .optional()
            .ok()
            .flatten()
    }

    pub fn set_setting(&self, key: &str, value: &str) -> Result<()> {
        self.conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?1, ?2, ?3)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            params![key, value, ts_now()],
        )?;
        Ok(())
    }

    /// 저장된 앱 설정(없거나 깨졌으면 기본값).
    pub fn load_config(&self) -> AppConfig {
        let mut cfg = match self.get_setting("app_config_v3") {
            Some(raw) => serde_json::from_str::<AppConfig>(&raw).unwrap_or_default(),
            None => AppConfig::default(),
        };
        // 구버전/파이썬 앱이 남긴 개별 설정도 반영(있으면 우선)
        if let Some(v) = self.get_setting("bot_budget_krw").and_then(|v| v.parse::<f64>().ok()) {
            cfg.limits.bot_budget_krw = v;
        }
        if let Some(v) = self.get_setting("live_unlock_toss") {
            cfg.limits.live_unlock = truthy(&v);
        }
        if let Some(v) = self.get_setting("usd_krw_rate").and_then(|v| v.parse::<f64>().ok()) {
            cfg.usd_krw_rate = v;
        }
        if let Some(v) = self.get_setting("universe") {
            let list: Vec<String> = v
                .split(',')
                .map(|s| s.trim().to_uppercase())
                .filter(|s| !s.is_empty())
                .collect();
            if !list.is_empty() {
                cfg.universe = list;
            }
        }
        if let Some(v) = self.get_setting("risk_profile") {
            cfg.profile = RiskProfile::from_key(&v);
        }
        cfg.sanitized()
    }

    pub fn save_config(&self, cfg: &AppConfig) -> Result<()> {
        let json = serde_json::to_string(cfg)?;
        self.set_setting("app_config_v3", &json)?;
        // 파이썬 버전과 호환되는 키도 함께 갱신한다.
        self.set_setting("bot_budget_krw", &format!("{:.0}", cfg.limits.bot_budget_krw))?;
        self.set_setting("live_unlock_toss", if cfg.limits.live_unlock { "1" } else { "0" })?;
        self.set_setting("usd_krw_rate", &format!("{:.4}", cfg.usd_krw_rate))?;
        self.set_setting("universe", &cfg.universe.join(","))?;
        self.set_setting("risk_profile", cfg.profile.key())?;
        self.set_setting("broker_mode", cfg.mode.as_str())?;
        Ok(())
    }

    pub fn load_params(&self) -> StrategyParams {
        match self.get_setting("strategy_params_v3").and_then(|v| serde_json::from_str(&v).ok()) {
            Some(p) => StrategyParams::sanitized(p),
            None => StrategyParams::default(),
        }
    }

    pub fn save_params(&self, params: &StrategyParams) -> Result<()> {
        self.set_setting("strategy_params_v3", &serde_json::to_string(params)?)
    }

    pub fn load_limits(&self) -> SafetyLimits {
        match self.get_setting("safety_limits_v3").and_then(|v| serde_json::from_str(&v).ok()) {
            Some(l) => SafetyLimits::sanitized(l),
            None => SafetyLimits::default(),
        }
    }

    pub fn save_limits(&self, limits: &SafetyLimits) -> Result<()> {
        self.set_setting("safety_limits_v3", &serde_json::to_string(limits)?)
    }

    // ---------------------------------------------------------------- 원장
    pub fn ledger(&self, broker: Broker) -> Option<Ledger> {
        self.conn
            .query_row(
                "SELECT broker, cash_usd, initial_capital_usd, budget_cap_usd, day_start_equity_usd,
                        day_start_date, updated_at FROM bot_ledgers WHERE broker = ?1",
                params![broker.as_str()],
                |row| {
                    Ok(Ledger {
                        broker,
                        cash_usd: row.get(1)?,
                        initial_capital_usd: row.get(2)?,
                        budget_cap_usd: row.get(3)?,
                        day_start_equity_usd: row.get(4)?,
                        day_start_date: row.get::<_, Option<String>>(5)?.and_then(|d| parse_date(&d)),
                        updated_at: row.get(6)?,
                    })
                },
            )
            .optional()
            .ok()
            .flatten()
    }

    pub fn save_ledger(&self, l: &Ledger) -> Result<()> {
        self.conn.execute(
            "INSERT INTO bot_ledgers (broker, cash_usd, initial_capital_usd, budget_cap_usd,
                                      day_start_equity_usd, day_start_date, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
             ON CONFLICT(broker) DO UPDATE SET
                cash_usd = excluded.cash_usd,
                initial_capital_usd = excluded.initial_capital_usd,
                budget_cap_usd = excluded.budget_cap_usd,
                day_start_equity_usd = excluded.day_start_equity_usd,
                day_start_date = excluded.day_start_date,
                updated_at = excluded.updated_at",
            params![
                l.broker.as_str(),
                finite(l.cash_usd).unwrap_or(0.0),
                finite(l.initial_capital_usd).unwrap_or(0.0),
                finite(l.budget_cap_usd).unwrap_or(0.0),
                finite(l.day_start_equity_usd).unwrap_or(0.0),
                l.day_start_date.map(|d| d.to_string()),
                l.updated_at
            ],
        )?;
        Ok(())
    }

    // ---------------------------------------------------------------- 포지션
    pub fn positions(&self, broker: Broker, bot_only: bool) -> Vec<Position> {
        let sql = if bot_only {
            "SELECT ticker, broker, source, shares, avg_price, current_price, unrealized_pnl,
                    peak_price, stop_price, updated_at, opened_at
             FROM positions WHERE broker = ?1 AND UPPER(source) = 'BOT' ORDER BY ticker"
        } else {
            "SELECT ticker, broker, source, shares, avg_price, current_price, unrealized_pnl,
                    peak_price, stop_price, updated_at, opened_at
             FROM positions WHERE broker = ?1 ORDER BY ticker"
        };
        let mut stmt = match self.conn.prepare(sql) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows = stmt.query_map(params![broker.as_str()], |row| {
            Ok(Position {
                ticker: row.get(0)?,
                broker,
                source: PositionSource::from_str(&row.get::<_, String>(2)?),
                shares: row.get(3)?,
                avg_price: row.get(4)?,
                current_price: row.get(5)?,
                unrealized_pnl: row.get(6)?,
                peak_price: row.get(7)?,
                stop_price: row.get(8)?,
                updated_at: row.get(9)?,
                opened_at: row.get::<_, Option<String>>(10)?.unwrap_or_default(),
            })
        });
        match rows {
            Ok(iter) => iter.filter_map(|r| r.ok()).collect(),
            Err(_) => Vec::new(),
        }
    }

    pub fn upsert_position(&self, p: &Position) -> Result<()> {
        // v2.4 파이썬에서 고친 결함과 동일: 다른 source 의 행을 조용히 덮어쓰지 않는다.
        // (수동 보유 행이 봇 기록으로 바뀌면 '봇 보유분만 매도' 가드가 무너진다.)
        let existing: Option<String> = self
            .conn
            .query_row(
                "SELECT source FROM positions WHERE ticker = ?1 AND broker = ?2",
                params![p.ticker, p.broker.as_str()],
                |row| row.get(0),
            )
            .optional()
            .ok()
            .flatten();
        if let Some(src) = existing {
            let old = PositionSource::from_str(&src);
            if old != p.source {
                return Err(anyhow::anyhow!(
                    "{} {} 포지션은 이미 {} 소유입니다 — {} 기록으로 덮어쓸 수 없습니다",
                    p.broker.as_str(),
                    p.ticker,
                    old.as_str(),
                    p.source.as_str()
                ));
            }
        }
        self.conn.execute(
            "INSERT INTO positions (ticker, broker, source, shares, avg_price, current_price,
                                    unrealized_pnl, peak_price, stop_price, updated_at, opened_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)
             ON CONFLICT(ticker, broker) DO UPDATE SET
                source = excluded.source,
                shares = excluded.shares,
                avg_price = excluded.avg_price,
                current_price = excluded.current_price,
                unrealized_pnl = excluded.unrealized_pnl,
                peak_price = excluded.peak_price,
                stop_price = excluded.stop_price,
                updated_at = excluded.updated_at,
                opened_at = COALESCE(positions.opened_at, excluded.opened_at)",
            params![
                p.ticker,
                p.broker.as_str(),
                p.source.as_str(),
                p.shares,
                p.avg_price,
                p.current_price,
                p.unrealized_pnl,
                p.peak_price,
                p.stop_price,
                p.updated_at,
                if p.opened_at.is_empty() { ts_now() } else { p.opened_at.clone() }
            ],
        )?;
        Ok(())
    }

    pub fn delete_position(&self, broker: Broker, ticker: &str) -> Result<()> {
        self.conn.execute(
            "DELETE FROM positions WHERE broker = ?1 AND UPPER(ticker) = UPPER(?2)",
            params![broker.as_str(), ticker],
        )?;
        Ok(())
    }

    // ---------------------------------------------------------------- 체결
    pub fn insert_trade(&self, t: &Trade) -> Result<i64> {
        self.conn.execute(
            "INSERT INTO trades (timestamp, ticker, action, price, qty, fee, pnl, reason,
                                 market_condition, broker, source, order_id, status, amount_usd)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14)",
            params![
                t.timestamp,
                t.ticker,
                t.action.as_str(),
                t.price,
                t.qty,
                t.fee,
                t.pnl,
                t.reason,
                t.market_condition,
                t.broker.as_str(),
                t.source.as_str(),
                t.order_id,
                t.status,
                t.amount()
            ],
        )?;
        Ok(self.conn.last_insert_rowid())
    }

    pub fn trades(&self, broker: Option<Broker>, limit: usize) -> Vec<Trade> {
        let sql = match broker {
            Some(_) => {
                "SELECT id, timestamp, ticker, action, price, qty, fee, pnl, reason, market_condition,
                        broker, source, order_id, status, amount_usd
                 FROM trades WHERE broker = ?1 ORDER BY id DESC LIMIT ?2"
            }
            None => {
                "SELECT id, timestamp, ticker, action, price, qty, fee, pnl, reason, market_condition,
                        broker, source, order_id, status, amount_usd
                 FROM trades ORDER BY id DESC LIMIT ?1"
            }
        };
        let mut stmt = match self.conn.prepare(sql) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let mapper = |row: &rusqlite::Row<'_>| -> rusqlite::Result<Trade> {
            let broker_str: String = row.get(10)?;
            Ok(Trade {
                id: row.get(0)?,
                timestamp: row.get(1)?,
                ticker: row.get(2)?,
                action: if row.get::<_, String>(3)?.eq_ignore_ascii_case("SELL") { Side::Sell } else { Side::Buy },
                price: row.get(4)?,
                qty: row.get(5)?,
                fee: row.get(6)?,
                pnl: row.get(7)?,
                reason: row.get(8)?,
                market_condition: row.get(9)?,
                broker: Broker::from_str(&broker_str).unwrap_or(Broker::Paper),
                source: PositionSource::from_str(&row.get::<_, String>(11)?),
                order_id: row.get(12)?,
                status: row.get(13)?,
                amount_usd: row.get::<_, Option<f64>>(14)?.unwrap_or(0.0),
            })
        };
        let rows = match broker {
            Some(b) => stmt.query_map(params![b.as_str(), limit as i64], mapper),
            None => stmt.query_map(params![limit as i64], mapper),
        };
        match rows {
            Ok(iter) => iter.filter_map(|r| r.ok()).collect(),
            Err(_) => Vec::new(),
        }
    }

    // ---------------------------------------------------------------- 스냅샷
    /// 일일 스냅샷 저장 — **브로커별로 분리**한다.
    ///
    /// v3.0 은 date PRIMARY KEY 인 `daily_snapshots` 에만 썼기 때문에 같은 날
    /// 모의와 실전을 번갈아 돌리면 한쪽 스냅샷이 다른 쪽으로 덮여 DCA·수익률 그래프가
    /// 망가졌다. 파이썬 v2.4 와 같이 `broker_snapshots(broker,date)` 에 항상 쓰고,
    /// 모의(PAPER)는 파이썬 엔진 호환을 위해 `daily_snapshots` 에도 미러링한다.
    pub fn upsert_snapshot(&self, s: &Snapshot) -> Result<()> {
        self.conn.execute(
            "INSERT OR REPLACE INTO broker_snapshots
                (broker, date, total_equity, cash, stock_value, daily_return_pct,
                 cumulative_return_pct, holdings_summary, notes)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params![
                s.broker.as_str(),
                s.date.to_string(),
                s.total_equity,
                s.cash,
                s.stock_value,
                s.daily_return_pct,
                s.cumulative_return_pct,
                s.holdings_summary,
                s.notes
            ],
        )?;
        if s.broker == Broker::Paper {
            self.conn.execute(
                "INSERT INTO daily_snapshots (date, total_equity, cash, stock_value, daily_return_pct,
                                              cumulative_return_pct, holdings_summary, notes, broker)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)
                 ON CONFLICT(date) DO UPDATE SET
                    total_equity = excluded.total_equity,
                    cash = excluded.cash,
                    stock_value = excluded.stock_value,
                    daily_return_pct = excluded.daily_return_pct,
                    cumulative_return_pct = excluded.cumulative_return_pct,
                    holdings_summary = excluded.holdings_summary,
                    notes = excluded.notes,
                    broker = excluded.broker",
                params![
                    s.date.to_string(),
                    s.total_equity,
                    s.cash,
                    s.stock_value,
                    s.daily_return_pct,
                    s.cumulative_return_pct,
                    s.holdings_summary,
                    s.notes,
                    s.broker.as_str()
                ],
            )?;
        }
        Ok(())
    }

    pub fn snapshots(&self, broker: Broker, limit: usize) -> Vec<Snapshot> {
        let mut out = self.snapshots_from("broker_snapshots", broker, limit);
        // 구버전 DB(파이썬 모의투자만 돌던 시절)는 broker_snapshots 가 비어 있을 수 있다.
        if out.is_empty() && broker == Broker::Paper {
            out = self.snapshots_from("daily_snapshots", broker, limit);
        }
        out
    }

    fn snapshots_from(&self, table: &str, broker: Broker, limit: usize) -> Vec<Snapshot> {
        let sql = format!(
            "SELECT date, total_equity, cash, stock_value, daily_return_pct, cumulative_return_pct,
                    holdings_summary, notes FROM {table}
             WHERE broker = ?1 ORDER BY date DESC LIMIT ?2"
        );
        let mut stmt = match self.conn.prepare(&sql) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows = stmt.query_map(params![broker.as_str(), limit as i64], |row| {
            Ok(Snapshot {
                date: NaiveDate::parse_from_str(&row.get::<_, String>(0)?, "%Y-%m-%d")
                    .unwrap_or_else(|_| crate::util::today_kst()),
                total_equity: row.get(1)?,
                cash: row.get(2)?,
                stock_value: row.get(3)?,
                daily_return_pct: row.get(4)?,
                cumulative_return_pct: row.get(5)?,
                holdings_summary: row.get::<_, Option<String>>(6)?.unwrap_or_default(),
                notes: row.get::<_, Option<String>>(7)?.unwrap_or_default(),
                broker,
            })
        });
        let mut out: Vec<Snapshot> = match rows {
            Ok(iter) => iter.filter_map(|r| r.ok()).collect(),
            Err(_) => Vec::new(),
        };
        out.reverse();
        out
    }

    // ---------------------------------------------------------------- 입금
    pub fn insert_deposit(&self, d: &Deposit) -> Result<i64> {
        self.conn.execute(
            "INSERT INTO deposits (timestamp, amount_krw, amount_usd, exchange_rate,
                                  total_deposited_krw, note, broker)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                d.timestamp,
                d.amount_krw,
                d.amount_usd,
                d.exchange_rate,
                d.total_deposited_krw,
                d.note,
                d.broker.as_str()
            ],
        )?;
        Ok(self.conn.last_insert_rowid())
    }

    pub fn deposits(&self, broker: Broker) -> Vec<Deposit> {
        let mut stmt = match self.conn.prepare(
            "SELECT id, timestamp, amount_krw, amount_usd, exchange_rate, total_deposited_krw,
                    COALESCE(note, '') FROM deposits WHERE broker = ?1 ORDER BY id",
        ) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows = stmt.query_map(params![broker.as_str()], |row| {
            Ok(Deposit {
                id: row.get(0)?,
                timestamp: row.get(1)?,
                amount_krw: row.get(2)?,
                amount_usd: row.get(3)?,
                exchange_rate: row.get(4)?,
                total_deposited_krw: row.get(5)?,
                note: row.get(6)?,
                broker,
            })
        });
        match rows {
            Ok(iter) => iter.filter_map(|r| r.ok()).collect(),
            Err(_) => Vec::new(),
        }
    }

    pub fn deposited_krw(&self, broker: Broker) -> f64 {
        self.conn
            .query_row(
                "SELECT COALESCE(SUM(amount_krw), 0) FROM deposits WHERE broker = ?1",
                params![broker.as_str()],
                |row| row.get::<_, f64>(0),
            )
            .unwrap_or(0.0)
    }

    // ---------------------------------------------------------------- 주문
    pub fn insert_order(&self, o: &OrderRecord) -> Result<i64> {
        self.conn.execute(
            "INSERT INTO orders (broker, client_order_id, order_id, symbol, side, qty, price,
                                order_type, status, filled_qty, avg_fill_price, message, dry_run,
                                created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15)",
            params![
                o.broker.as_str(),
                o.client_order_id,
                o.order_id,
                o.symbol,
                o.side.as_str(),
                o.qty,
                o.price,
                o.order_type,
                o.status,
                o.filled_qty,
                o.avg_fill_price,
                o.message,
                if o.dry_run { "Y" } else { "N" },
                o.created_at,
                o.updated_at
            ],
        )?;
        Ok(self.conn.last_insert_rowid())
    }

    pub fn update_order_status(
        &self,
        id: i64,
        order_id: Option<&str>,
        status: &str,
        filled_qty: f64,
        avg_fill_price: Option<f64>,
        message: Option<&str>,
    ) -> Result<()> {
        self.conn.execute(
            "UPDATE orders SET order_id = COALESCE(?2, order_id), status = ?3, filled_qty = ?4,
                               avg_fill_price = ?5, message = COALESCE(?6, message), updated_at = ?7
             WHERE id = ?1",
            params![id, order_id, status, filled_qty, avg_fill_price, message, ts_now()],
        )?;
        Ok(())
    }

    pub fn orders(&self, broker: Option<Broker>, limit: usize) -> Vec<OrderRecord> {
        let sql = match broker {
            Some(_) => "SELECT id, broker, client_order_id, order_id, symbol, side, qty, price,
                               order_type, status, filled_qty, avg_fill_price, message, dry_run,
                               created_at, updated_at
                        FROM orders WHERE broker = ?1 ORDER BY id DESC LIMIT ?2",
            None => "SELECT id, broker, client_order_id, order_id, symbol, side, qty, price,
                            order_type, status, filled_qty, avg_fill_price, message, dry_run,
                            created_at, updated_at
                     FROM orders ORDER BY id DESC LIMIT ?1",
        };
        let mut stmt = match self.conn.prepare(sql) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let mapper = |row: &rusqlite::Row<'_>| -> rusqlite::Result<OrderRecord> {
            let broker_str: String = row.get(1)?;
            Ok(OrderRecord {
                id: row.get(0)?,
                broker: Broker::from_str(&broker_str).unwrap_or(Broker::Paper),
                client_order_id: row.get(2)?,
                order_id: row.get(3)?,
                symbol: row.get(4)?,
                side: if row.get::<_, String>(5)?.eq_ignore_ascii_case("SELL") { Side::Sell } else { Side::Buy },
                qty: row.get(6)?,
                price: row.get(7)?,
                order_type: row.get::<_, Option<String>>(8)?.unwrap_or_else(|| "LIMIT".into()),
                status: row.get(9)?,
                filled_qty: row.get::<_, Option<f64>>(10)?.unwrap_or(0.0),
                avg_fill_price: row.get(11)?,
                message: row.get(12)?,
                dry_run: row.get::<_, String>(13).map(|v| v.eq_ignore_ascii_case("Y")).unwrap_or(true),
                created_at: row.get(14)?,
                updated_at: row.get(15)?,
            })
        };
        let rows = match broker {
            Some(b) => stmt.query_map(params![b.as_str(), limit as i64], mapper),
            None => stmt.query_map(params![limit as i64], mapper),
        };
        match rows {
            Ok(iter) => iter.filter_map(|r| r.ok()).collect(),
            Err(_) => Vec::new(),
        }
    }

    // ---------------------------------------------------------------- 로그
    pub fn log_decision(&self, d: &DecisionLog) -> Result<i64> {
        // 파이썬 호환: ema5/ema20 컬럼에 v2.0 의 ema_fast/ema_slow 를 넣는다.
        self.conn.execute(
            "INSERT INTO decision_logs (created_at, broker, symbol, action, decision, reason, price,
                                        ema5, ema20, rsi14, gap_pct, trend, quote_time, data_age_min, extra_json)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15)",
            params![
                d.created_at,
                d.broker.as_str(),
                d.symbol,
                d.action,
                d.decision,
                d.reason,
                d.price,
                d.ema_fast,
                d.ema_slow,
                d.rsi14,
                d.gap_pct,
                d.trend,
                d.quote_time,
                d.data_age_min,
                d.extra_json
            ],
        )?;
        Ok(self.conn.last_insert_rowid())
    }

    pub fn decisions(&self, limit: usize) -> Vec<DecisionLog> {
        let mut stmt = match self.conn.prepare(
            "SELECT id, created_at, broker, symbol, action, decision, reason, price, ema5, ema20,
                    rsi14, gap_pct, trend, quote_time, data_age_min, extra_json
             FROM decision_logs ORDER BY id DESC LIMIT ?1",
        ) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows = stmt.query_map(params![limit as i64], |row| {
            let broker_str: String = row.get(2)?;
            Ok(DecisionLog {
                id: row.get(0)?,
                created_at: row.get(1)?,
                broker: Broker::from_str(&broker_str).unwrap_or(Broker::Paper),
                symbol: row.get(3)?,
                action: row.get(4)?,
                decision: row.get(5)?,
                reason: row.get(6)?,
                price: row.get(7)?,
                ema_fast: row.get(8)?,
                ema_slow: row.get(9)?,
                rsi14: row.get(10)?,
                gap_pct: row.get(11)?,
                trend: row.get::<_, Option<String>>(12)?.unwrap_or_default(),
                quote_time: row.get(13)?,
                data_age_min: row.get(14)?,
                extra_json: row.get(15)?,
            })
        });
        match rows {
            Ok(iter) => iter.filter_map(|r| r.ok()).collect(),
            Err(_) => Vec::new(),
        }
    }

    pub fn log_safety(&self, level: &str, rule: &str, detail: &str, broker: Broker) -> Result<()> {
        self.conn.execute(
            "INSERT INTO safety_events (created_at, broker, level, rule, detail)
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![ts_now(), broker.as_str(), level, rule, detail],
        )?;
        Ok(())
    }

    pub fn safety_events(&self, limit: usize) -> Vec<SafetyEvent> {
        let mut stmt = match self.conn.prepare(
            "SELECT id, created_at, COALESCE(broker, 'PAPER'), level, rule, COALESCE(detail, '')
             FROM safety_events ORDER BY id DESC LIMIT ?1",
        ) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows = stmt.query_map(params![limit as i64], |row| {
            let broker_str: String = row.get(2)?;
            Ok(SafetyEvent {
                id: row.get(0)?,
                created_at: row.get(1)?,
                broker: Broker::from_str(&broker_str).unwrap_or(Broker::Paper),
                level: row.get(3)?,
                rule: row.get(4)?,
                detail: row.get(5)?,
            })
        });
        match rows {
            Ok(iter) => iter.filter_map(|r| r.ok()).collect(),
            Err(_) => Vec::new(),
        }
    }

    // ---------------------------------------------------------------- 위험 상태
    pub fn risk_state(&self, broker: Broker) -> RiskState {
        self.conn
            .query_row(
                "SELECT consecutive_losses, last_reset_date, paused, COALESCE(pause_reason, ''), updated_at
                 FROM bot_risk_state WHERE broker = ?1",
                params![broker.as_str()],
                |row| {
                    Ok(RiskState {
                        broker,
                        consecutive_losses: row.get(0)?,
                        last_reset_date: row.get::<_, Option<String>>(1)?.and_then(|d| parse_date(&d)),
                        paused: row.get::<_, i64>(2)? != 0,
                        pause_reason: row.get(3)?,
                        updated_at: row.get(4)?,
                    })
                },
            )
            .optional()
            .ok()
            .flatten()
            .unwrap_or_else(|| RiskState::fresh(broker))
    }

    pub fn save_risk_state(&self, s: &RiskState) -> Result<()> {
        self.conn.execute(
            "INSERT INTO bot_risk_state (broker, consecutive_losses, last_reset_date, paused,
                                         pause_reason, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)
             ON CONFLICT(broker) DO UPDATE SET
                consecutive_losses = excluded.consecutive_losses,
                last_reset_date = excluded.last_reset_date,
                paused = excluded.paused,
                pause_reason = excluded.pause_reason,
                updated_at = excluded.updated_at",
            params![
                s.broker.as_str(),
                s.consecutive_losses,
                s.last_reset_date.map(|d| d.to_string()),
                if s.paused { 1 } else { 0 },
                s.pause_reason,
                ts_now()
            ],
        )?;
        Ok(())
    }

    /// 오늘 시작 자산(일일 손실 킬스위치 기준).
    pub fn day_start_equity(&self, broker: Broker, today: NaiveDate) -> Option<f64> {
        let ledger = self.ledger(broker)?;
        match ledger.day_start_date {
            Some(d) if d == today => finite(ledger.day_start_equity_usd),
            _ => None,
        }
    }

    /// 봇이 지금 주식에 넣어 둔 원가(달러) — 토스 모드의 '봇 예산 사용량'.
    ///
    /// v3.0 은 토스 모드에서 `initial_capital - cash` 로 예산 사용량을 셌는데,
    /// 토스 원장의 cash 는 증권사 매수 가능 금액으로 덮어쓰이므로 항상 0 이 됐다
    /// (주문을 여러 번 해도 봇 예산 5만 원 상한이 누적되지 않았다).
    pub fn bot_capital_deployed_usd(&self, broker: Broker) -> f64 {
        let mut total = 0.0;
        for p in self.positions(broker, true) {
            let cost = p.shares * p.avg_price;
            if cost.is_finite() && cost > 0.0 {
                total += cost;
            }
        }
        finite(total).unwrap_or(0.0)
    }

    pub fn deposits_count(&self, broker: Broker) -> usize {
        self.conn
            .query_row(
                "SELECT COUNT(*) FROM deposits WHERE broker = ?1",
                params![broker.as_str()],
                |row| row.get::<_, i64>(0),
            )
            .map(|n| n.max(0) as usize)
            .unwrap_or(0)
    }

    /// 회계 항등식 요약 — `현금 + 평가액 == 최초자본 + 입금 + 실현 + 미실현 − 누적수수료`.
    ///
    /// 파이썬 v2.4 `database.accounting_check()` 와 같은 정의를 쓴다.
    /// (실현손익은 **수수료를 빼기 전 총액**으로 저장하고 수수료는 fee 컬럼에 따로 둔다.)
    pub fn accounting_check(&self, broker: Broker) -> AccountingCheck {
        let ledger = self.ledger(broker);
        let cash = ledger.as_ref().map(|l| finite(l.cash_usd).unwrap_or(0.0)).unwrap_or(0.0);
        let initial = ledger
            .as_ref()
            .map(|l| finite(l.initial_capital_usd).unwrap_or(0.0))
            .unwrap_or(0.0);
        let mut stock_value = 0.0;
        let mut unrealized = 0.0;
        let mut positions = 0usize;
        for p in self.positions(broker, true) {
            let shares = finite(p.shares).unwrap_or(0.0);
            let avg = finite(p.avg_price).unwrap_or(0.0);
            let price = finite(p.current_price).filter(|v| *v > 0.0).unwrap_or(avg);
            stock_value += shares * price;
            unrealized += shares * (price - avg);
            positions += 1;
        }
        let (realized, fees) = self
            .conn
            .query_row(
                "SELECT COALESCE(SUM(CASE WHEN action = 'SELL' THEN pnl ELSE 0 END), 0),
                        COALESCE(SUM(fee), 0)
                 FROM trades WHERE broker = ?1 AND UPPER(COALESCE(source, 'BOT')) = 'BOT'
                   AND UPPER(COALESCE(status, 'FILLED')) IN ('FILLED', 'PARTIAL_FILLED')",
                params![broker.as_str()],
                |row| Ok((row.get::<_, f64>(0)?, row.get::<_, f64>(1)?)),
            )
            .unwrap_or((0.0, 0.0));
        let deposits = self
            .conn
            .query_row(
                "SELECT COALESCE(SUM(amount_usd), 0) FROM deposits WHERE broker = ?1",
                params![broker.as_str()],
                |row| row.get::<_, f64>(0),
            )
            .unwrap_or(0.0);
        let deposits = finite(deposits).unwrap_or(0.0);
        let realized = finite(realized).unwrap_or(0.0);
        let fees = finite(fees).unwrap_or(0.0);
        let base_capital = initial - deposits;
        let equity = finite(cash + stock_value).unwrap_or(0.0);
        let rhs = base_capital + deposits + realized + unrealized - fees;
        let diff = finite(equity - rhs).unwrap_or(0.0);
        // 토스 모드는 현금을 증권사 '매수 가능 금액'으로 덮어쓰므로 차이가 나는 게 정상이다.
        let comparable = broker == Broker::Paper;
        AccountingCheck {
            broker,
            ok: diff.abs() <= 0.01,
            comparable,
            diff,
            cash,
            stock_value,
            base_capital,
            deposits,
            realized_pnl: realized,
            unrealized_pnl: unrealized,
            fees,
            equity,
            positions,
        }
    }

    /// 결과가 확정되지 않은 주문(대조·자동취소 대상).
    pub fn orders_needing_reconcile(&self, broker: Broker) -> Vec<OrderRecord> {
        self.orders(Some(broker), 200)
            .into_iter()
            .filter(|o| {
                matches!(
                    o.status.to_uppercase().as_str(),
                    "SENT" | "PENDING" | "UNKNOWN" | "SENDING" | "PARTIAL" | "PARTIALLY_FILLED"
                )
            })
            .collect()
    }

    /// 주문 상태를 직접 바꾼다(자동취소·만료 처리용).
    pub fn set_order_status(&self, id: i64, status: &str, message: Option<&str>) -> Result<()> {
        self.conn.execute(
            "UPDATE orders SET status = ?2, message = COALESCE(?3, message), updated_at = ?4
             WHERE id = ?1",
            params![id, status, message, ts_now()],
        )?;
        Ok(())
    }

    /// 특정 주문으로 이미 원장에 반영된 체결 수량 합(부분체결 재반영 방지).
    pub fn filled_qty_for_order(&self, order_id: &str) -> f64 {
        self.conn
            .query_row(
                "SELECT COALESCE(SUM(qty), 0) FROM trades WHERE order_id = ?1
                   AND UPPER(COALESCE(status, 'FILLED')) IN ('FILLED', 'PARTIAL_FILLED')",
                params![order_id],
                |row| row.get::<_, f64>(0),
            )
            .unwrap_or(0.0)
    }

    /// 체결 기록 1건 + 원장/포지션을 하나의 트랜잭션으로 반영한다.
    ///
    /// v3.0 은 저장 3단계(원장·포지션·체결)를 따로 커밋해서 중간에 앱이 죽으면
    /// 현금만 빠지고 체결 기록이 사라질 수 있었다.
    pub fn apply_fill_atomic(
        &self,
        ledger: &Ledger,
        trade: &Trade,
        position: Option<&Position>,
        delete_position: Option<&str>,
    ) -> Result<i64> {        let tx = self.conn.unchecked_transaction()?;
        tx.execute(
            "INSERT INTO bot_ledgers (broker, cash_usd, initial_capital_usd, budget_cap_usd,
                                      day_start_equity_usd, day_start_date, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
             ON CONFLICT(broker) DO UPDATE SET
                cash_usd = excluded.cash_usd,
                initial_capital_usd = excluded.initial_capital_usd,
                budget_cap_usd = excluded.budget_cap_usd,
                day_start_equity_usd = excluded.day_start_equity_usd,
                day_start_date = excluded.day_start_date,
                updated_at = excluded.updated_at",
            params![
                ledger.broker.as_str(),
                finite(ledger.cash_usd).unwrap_or(0.0),
                finite(ledger.initial_capital_usd).unwrap_or(0.0),
                finite(ledger.budget_cap_usd).unwrap_or(0.0),
                finite(ledger.day_start_equity_usd).unwrap_or(0.0),
                ledger.day_start_date.map(|d| d.to_string()),
                ledger.updated_at
            ],
        )?;
        tx.execute(
            "INSERT INTO trades (timestamp, ticker, action, price, qty, fee, pnl, reason,
                                 market_condition, broker, source, order_id, status, amount_usd)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14)",
            params![
                trade.timestamp,
                trade.ticker,
                trade.action.as_str(),
                trade.price,
                trade.qty,
                trade.fee,
                trade.pnl,
                trade.reason,
                trade.market_condition,
                trade.broker.as_str(),
                trade.source.as_str(),
                trade.order_id,
                trade.status,
                trade.amount()
            ],
        )?;
        let trade_id = tx.last_insert_rowid();
        if let Some(sym) = delete_position {
            tx.execute(
                "DELETE FROM positions WHERE broker = ?1 AND UPPER(ticker) = UPPER(?2)",
                params![ledger.broker.as_str(), sym],
            )?;
        } else if let Some(p) = position {
            tx.execute(
                "INSERT INTO positions (ticker, broker, source, shares, avg_price, current_price,
                                        unrealized_pnl, peak_price, stop_price, updated_at, opened_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)
                 ON CONFLICT(ticker, broker) DO UPDATE SET
                    shares = excluded.shares,
                    avg_price = excluded.avg_price,
                    current_price = excluded.current_price,
                    unrealized_pnl = excluded.unrealized_pnl,
                    peak_price = excluded.peak_price,
                    stop_price = excluded.stop_price,
                    updated_at = excluded.updated_at",
                params![
                    p.ticker,
                    p.broker.as_str(),
                    p.source.as_str(),
                    p.shares,
                    p.avg_price,
                    p.current_price,
                    p.unrealized_pnl,
                    p.peak_price,
                    p.stop_price,
                    p.updated_at,
                    if p.opened_at.is_empty() { ts_now() } else { p.opened_at.clone() }
                ],
            )?;
        }
        tx.commit()?;
        Ok(trade_id)
    }

    // ---------------------------------------------------------------- 내보내기
    pub fn export_trades_csv(&self, path: &Path, broker: Option<Broker>) -> Result<usize> {
        let trades = self.trades(broker, 100_000);
        let mut w = csv::Writer::from_path(path)?;
        w.write_record([
            "체결시각", "브로커", "종목", "구분", "가격(USD)", "수량", "금액(USD)", "수수료", "손익(USD)",
            "사유", "상태", "주문ID",
        ])?;
        for t in &trades {
            w.write_record([
                t.timestamp.clone(),
                t.broker.as_str().to_string(),
                t.ticker.clone(),
                t.action.label().to_string(),
                format!("{:.4}", t.price),
                format!("{:.4}", t.qty),
                format!("{:.2}", t.amount()),
                format!("{:.4}", t.fee),
                format!("{:.2}", t.pnl),
                t.reason.clone(),
                t.status.clone(),
                t.order_id.clone().unwrap_or_default(),
            ])?;
        }
        w.flush()?;
        Ok(trades.len())
    }

    pub fn export_decisions_csv(&self, path: &Path) -> Result<usize> {
        let logs = self.decisions(100_000);
        let mut w = csv::Writer::from_path(path)?;
        w.write_record(["시각", "브로커", "종목", "행동", "판정", "사유", "가격", "추세", "데이터나이(분)"])?;
        for d in &logs {
            w.write_record([
                d.created_at.clone(),
                d.broker.as_str().to_string(),
                d.symbol.clone(),
                d.action.clone(),
                d.decision.clone(),
                d.reason.clone(),
                d.price.map(|v| format!("{v:.4}")).unwrap_or_default(),
                d.trend.clone(),
                d.data_age_min.map(|v| format!("{v:.1}")).unwrap_or_default(),
            ])?;
        }
        w.flush()?;
        Ok(logs.len())
    }

    // ---------------------------------------------------------------- 백업
    pub fn backup_dir(&self) -> PathBuf {
        self.path
            .parent()
            .map(|p| p.join("backups"))
            .unwrap_or_else(|| PathBuf::from("backups"))
    }

    /// 오늘 백업이 없으면 만든다(`VACUUM INTO`). 실패는 조용히 무시.
    pub fn daily_backup_if_needed(&self) -> Option<PathBuf> {
        if self.path.to_string_lossy() == ":memory:" {
            return None;
        }
        let dir = self.backup_dir();
        std::fs::create_dir_all(&dir).ok()?;
        let name = format!("trading-{}.db", chrono::Local::now().format("%Y%m%d"));
        let target = dir.join(name);
        if target.exists() {
            return Some(target);
        }
        let sql = format!("VACUUM INTO '{}'", target.display().to_string().replace('\'', "''"));
        match self.conn.execute(&sql, []) {
            Ok(_) => Some(target),
            Err(_) => None,
        }
    }

    /// 사용자가 직접 누르는 백업 — `backups/trading-manual-YYYYMMDD-HHMMSS.db`.
    /// VACUUM INTO 라 실행 중에도 일관된 사본이 만들어진다.
    pub fn backup_now(&self) -> Result<PathBuf> {
        if self.path.to_string_lossy() == ":memory:" {
            return Err(anyhow::anyhow!("메모리 DB 는 백업할 수 없습니다"));
        }
        let dir = self.backup_dir();
        std::fs::create_dir_all(&dir).context("백업 폴더를 만들 수 없습니다")?;
        let target = dir.join(format!(
            "trading-manual-{}.db",
            chrono::Local::now().format("%Y%m%d-%H%M%S")
        ));
        let sql = format!("VACUUM INTO '{}'", target.display().to_string().replace('\'', "''"));
        self.conn.execute(&sql, []).context("백업 파일을 만들 수 없습니다")?;
        if !target.exists() {
            return Err(anyhow::anyhow!("백업 파일이 만들어지지 않았습니다"));
        }
        Ok(target)
    }

    /// 무결성 검사(테스트/진단용).
    pub fn integrity_check(&self) -> String {
        self.conn
            .query_row("PRAGMA integrity_check", [], |row| row.get::<_, String>(0))
            .unwrap_or_else(|_| "unknown".to_string())
    }
}

fn truthy(v: &str) -> bool {
    matches!(v.trim().to_lowercase().as_str(), "1" | "true" | "yes" | "on" | "y")
}

/// 파일 DB 무결성 검사 — 손상이면 사유 문자열.
fn integrity_issue(path: &Path) -> Option<String> {
    let conn = Connection::open(path).ok()?;
    let result: Result<String, _> = conn.query_row("PRAGMA integrity_check", [], |row| row.get(0));
    match result {
        Ok(s) if s.eq_ignore_ascii_case("ok") => None,
        Ok(s) => Some(s.chars().take(120).collect()),
        Err(e) => Some(e.to_string().chars().take(120).collect()),
    }
}

/// 최신 백업을 현재 DB 경로로 복사한다.
fn restore_latest_backup(db_path: &Path) -> Option<PathBuf> {
    let dir = db_path.parent()?.join("backups");
    let mut entries: Vec<PathBuf> = std::fs::read_dir(dir)
        .ok()?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().map(|e| e == "db").unwrap_or(false))
        .collect();
    entries.sort();
    let latest = entries.last()?.clone();
    std::fs::copy(&latest, db_path).ok()?;
    Some(latest)
}

/// 기본 저장 경로 — 실행 파일 옆 `data/trading.db`.
pub fn default_db_path() -> PathBuf {
    let base = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|v| v.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."));
    base.join("data").join("trading.db")
}

/// AI 설정을 사람이 읽는 문자열로(설정 화면 저장용).
pub fn ai_to_setting(ai: &AiProvider) -> String {
    match ai {
        AiProvider::None => "none".to_string(),
        AiProvider::Ollama { url, model } => format!("ollama|{url}|{model}"),
        AiProvider::Cloud { url, model } => format!("cloud|{url}|{model}"),
    }
}

pub fn ai_from_setting(raw: &str) -> AiProvider {
    let parts: Vec<&str> = raw.split('|').collect();
    match parts.as_slice() {
        ["ollama", url, model] => AiProvider::Ollama { url: url.to_string(), model: model.to_string() },
        ["cloud", url, model] => AiProvider::Cloud { url: url.to_string(), model: model.to_string() },
        _ => AiProvider::None,
    }
}

/// 토스 설정 문자열화(비밀값은 DB settings 에 저장).
pub fn toss_to_setting(t: &TossConfig) -> String {
    serde_json::to_string(t).unwrap_or_default()
}

pub fn toss_from_setting(raw: &str) -> TossConfig {
    serde_json::from_str(raw).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store() -> Store {
        Store::memory().expect("memory store")
    }

    #[test]
    fn schema_created_and_settings_round_trip() {
        let s = store();
        assert_eq!(s.integrity_check(), "ok");
        assert!(s.get_setting("nope").is_none());
        s.set_setting("hello", "world").unwrap();
        assert_eq!(s.get_setting("hello").as_deref(), Some("world"));
    }

    #[test]
    fn config_round_trip_and_legacy_keys() {
        let s = store();
        let mut cfg = AppConfig::default();
        cfg.limits.bot_budget_krw = 75_000.0;
        cfg.limits.live_unlock = false;
        cfg.universe = vec!["SPY".into(), "QQQ".into()];
        s.save_config(&cfg).unwrap();
        let back = s.load_config();
        assert_eq!(back.limits.bot_budget_krw, 75_000.0);
        assert_eq!(back.universe, vec!["SPY".to_string(), "QQQ".to_string()]);
        // 파이썬 앱이 읽는 키
        assert_eq!(s.get_setting("bot_budget_krw").as_deref(), Some("75000"));
        assert_eq!(s.get_setting("live_unlock_toss").as_deref(), Some("0"));
    }

    #[test]
    fn position_crud() {
        let s = store();
        let pos = Position {
            ticker: "SPY".into(),
            broker: Broker::Paper,
            source: PositionSource::Bot,
            shares: 0.5,
            avg_price: 100.0,
            current_price: 105.0,
            unrealized_pnl: 2.5,
            peak_price: 105.0,
            stop_price: 94.0,
            updated_at: ts_now(),
            opened_at: ts_now(),
        };
        s.upsert_position(&pos).unwrap();
        let rows = s.positions(Broker::Paper, true);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].shares, 0.5);

        let mut updated = pos.clone();
        updated.shares = 1.0;
        s.upsert_position(&updated).unwrap();
        assert_eq!(s.positions(Broker::Paper, true)[0].shares, 1.0);

        s.delete_position(Broker::Paper, "spy").unwrap();
        assert!(s.positions(Broker::Paper, true).is_empty());
    }

    #[test]
    fn manual_positions_are_separated_from_bot() {
        let s = store();
        let mk = |src: PositionSource| Position {
            ticker: if src == PositionSource::Bot { "SPY".into() } else { "AAPL".into() },
            broker: Broker::Toss,
            source: src,
            shares: 1.0,
            avg_price: 100.0,
            current_price: 100.0,
            unrealized_pnl: 0.0,
            peak_price: 100.0,
            stop_price: 0.0,
            updated_at: ts_now(),
            opened_at: ts_now(),
        };
        s.upsert_position(&mk(PositionSource::Bot)).unwrap();
        s.upsert_position(&mk(PositionSource::Manual)).unwrap();
        assert_eq!(s.positions(Broker::Toss, false).len(), 2);
        let bot = s.positions(Broker::Toss, true);
        assert_eq!(bot.len(), 1);
        assert_eq!(bot[0].ticker, "SPY");
    }

    #[test]
    fn trade_and_snapshot_records() {
        let s = store();
        let t = Trade {
            id: 0,
            timestamp: ts_now(),
            ticker: "QQQ".into(),
            action: Side::Buy,
            price: 400.0,
            qty: 0.1,
            fee: 0.02,
            pnl: 0.0,
            reason: "추세 돌파".into(),
            market_condition: Some("BULL".into()),
            broker: Broker::Paper,
            source: PositionSource::Bot,
            order_id: None,
            status: "FILLED".into(),
            amount_usd: 0.0,
        };
        let id = s.insert_trade(&t).unwrap();
        assert!(id > 0);
        let rows = s.trades(Some(Broker::Paper), 10);
        assert_eq!(rows.len(), 1);
        assert!((rows[0].amount() - 40.0).abs() < 1e-9);

        let snap = Snapshot {
            date: crate::util::today_kst(),
            total_equity: 1_040.0,
            cash: 1_000.0,
            stock_value: 40.0,
            daily_return_pct: 0.0,
            cumulative_return_pct: 4.0,
            holdings_summary: "QQQ 0.1".into(),
            notes: String::new(),
            broker: Broker::Paper,
        };
        s.upsert_snapshot(&snap).unwrap();
        s.upsert_snapshot(&snap).unwrap(); // 같은 날 두 번 → 덮어쓰기
        assert_eq!(s.snapshots(Broker::Paper, 10).len(), 1);
    }

    #[test]
    fn deposits_and_ledger() {
        let s = store();
        let d = Deposit {
            id: 0,
            timestamp: ts_now(),
            amount_krw: 50_000.0,
            amount_usd: 37.0,
            exchange_rate: 1_350.0,
            total_deposited_krw: 50_000.0,
            note: "주간 적립".into(),
            broker: Broker::Paper,
        };
        s.insert_deposit(&d).unwrap();
        assert_eq!(s.deposits(Broker::Paper).len(), 1);
        assert_eq!(s.deposited_krw(Broker::Paper), 50_000.0);
        assert_eq!(s.deposited_krw(Broker::Toss), 0.0);

        let mut l = Ledger::new_paper(1_000.0);
        l.cash_usd = 900.0;
        s.save_ledger(&l).unwrap();
        assert_eq!(s.ledger(Broker::Paper).unwrap().cash_usd, 900.0);
    }

    #[test]
    fn orders_and_pending_commitment() {
        let s = store();
        let o = OrderRecord {
            id: 0,
            broker: Broker::Toss,
            client_order_id: Some("qb1".into()),
            order_id: None,
            symbol: "SPY".into(),
            side: Side::Buy,
            qty: 0.3,
            price: Some(100.0),
            order_type: "LIMIT".into(),
            status: "SENT".into(),
            filled_qty: 0.0,
            avg_fill_price: None,
            message: Some("전송".into()),
            dry_run: false,
            created_at: ts_now(),
            updated_at: ts_now(),
        };
        let id = s.insert_order(&o).unwrap();
        s.update_order_status(id, Some("ord-1"), "FILLED", 0.3, Some(100.0), Some("체결"))
            .unwrap();
        let rows = s.orders(Some(Broker::Toss), 10);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].status, "FILLED");
        assert_eq!(rows[0].order_id.as_deref(), Some("ord-1"));
        assert_eq!(rows[0].filled_qty, 0.3);
    }

    #[test]
    fn decision_and_safety_logs() {
        let s = store();
        let d = DecisionLog {
            id: 0,
            created_at: ts_now(),
            broker: Broker::Paper,
            symbol: "AAPL".into(),
            action: "BUY".into(),
            decision: "SKIP".into(),
            reason: "RSI 과매수".into(),
            price: Some(210.0),
            ema_fast: Some(205.0),
            ema_slow: Some(200.0),
            rsi14: Some(82.0),
            gap_pct: Some(0.5),
            trend: "BULL".into(),
            quote_time: Some(ts_now()),
            data_age_min: Some(1.2),
            extra_json: None,
        };
        s.log_decision(&d).unwrap();
        let logs = s.decisions(10);
        assert_eq!(logs.len(), 1);
        assert_eq!(logs[0].decision, "SKIP");

        s.log_safety("BLOCK", "봇 예산 상한", "초과", Broker::Toss).unwrap();
        assert_eq!(s.safety_events(10).len(), 1);
    }

    #[test]
    fn risk_state_defaults_and_persistence() {
        let s = store();
        let fresh = s.risk_state(Broker::Paper);
        assert_eq!(fresh.consecutive_losses, 0);
        let mut st = fresh.clone();
        st.consecutive_losses = 2;
        st.paused = true;
        st.pause_reason = "연속 손실".into();
        s.save_risk_state(&st).unwrap();
        let back = s.risk_state(Broker::Paper);
        assert_eq!(back.consecutive_losses, 2);
        assert!(back.paused);
    }

    #[test]
    fn csv_export_writes_rows() {
        let s = store();
        let t = Trade {
            id: 0,
            timestamp: "2026-11-22 10:00:00".into(),
            ticker: "SPY".into(),
            action: Side::Sell,
            price: 500.0,
            qty: 0.2,
            fee: 0.05,
            pnl: 3.5,
            reason: "ATR 트레일링 스탑".into(),
            market_condition: Some("BULL".into()),
            broker: Broker::Paper,
            source: PositionSource::Bot,
            order_id: None,
            status: "FILLED".into(),
            amount_usd: 100.0,
        };
        s.insert_trade(&t).unwrap();
        let dir = std::env::temp_dir();
        let path = dir.join("quantbot_test_trades.csv");
        let n = s.export_trades_csv(&path, None).unwrap();
        assert_eq!(n, 1);
        let body = std::fs::read_to_string(&path).unwrap();
        assert!(body.contains("SPY"));
        assert!(body.contains("ATR 트레일링 스탑"));
        std::fs::remove_file(path).ok();
    }

    #[test]
    fn snapshots_are_separated_per_broker_on_the_same_day() {
        let s = store();
        let day = crate::util::today_kst();
        let mk = |broker, equity: f64| Snapshot {
            date: day,
            total_equity: equity,
            cash: equity,
            stock_value: 0.0,
            daily_return_pct: 0.0,
            cumulative_return_pct: 0.0,
            holdings_summary: String::new(),
            notes: String::new(),
            broker,
        };
        // v3.0 은 date PK 탓에 뒤에 쓴 쪽이 앞쪽을 덮어썼다.
        s.upsert_snapshot(&mk(Broker::Paper, 100.0)).unwrap();
        s.upsert_snapshot(&mk(Broker::Toss, 50.0)).unwrap();
        assert_eq!(s.snapshots(Broker::Paper, 10)[0].total_equity, 100.0);
        assert_eq!(s.snapshots(Broker::Toss, 10)[0].total_equity, 50.0);
        // 모의 스냅샷은 파이썬 엔진 호환을 위해 daily_snapshots 에도 있어야 한다.
        assert_eq!(s.snapshots_from("daily_snapshots", Broker::Paper, 10).len(), 1);
    }

    #[test]
    fn legacy_daily_snapshots_are_migrated_into_broker_snapshots() {
        let dir = std::env::temp_dir().join(format!("quantbot_mig_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("trading.db");
        {
            let conn = rusqlite::Connection::open(&path).unwrap();
            conn.execute_batch(
                "CREATE TABLE daily_snapshots (date TEXT PRIMARY KEY, total_equity REAL NOT NULL,
                    cash REAL NOT NULL, stock_value REAL NOT NULL, daily_return_pct REAL NOT NULL,
                    cumulative_return_pct REAL NOT NULL, holdings_summary TEXT, notes TEXT,
                    broker TEXT NOT NULL DEFAULT 'PAPER');
                 INSERT INTO daily_snapshots VALUES ('2026-11-01', 123.0, 123.0, 0, 0, 0, '', '', 'PAPER');",
            )
            .unwrap();
        }
        let (store, report) = Store::open(&path).expect("open");
        assert_eq!(report.integrity, "ok");
        let rows = store.snapshots(Broker::Paper, 10);
        assert_eq!(rows.len(), 1, "기존 스냅샷이 broker_snapshots 로 옮겨져야 한다");
        assert_eq!(rows[0].total_equity, 123.0);
        drop(store);
        std::fs::remove_file(&path).ok();
    }

    #[test]
    fn position_source_cannot_be_overwritten_silently() {
        let s = store();
        let mk = |src| Position {
            ticker: "AAPL".into(),
            broker: Broker::Toss,
            source: src,
            shares: 1.0,
            avg_price: 100.0,
            current_price: 100.0,
            unrealized_pnl: 0.0,
            peak_price: 100.0,
            stop_price: 0.0,
            updated_at: ts_now(),
            opened_at: ts_now(),
        };
        s.upsert_position(&mk(PositionSource::Manual)).unwrap();
        // v3.0 은 이 경우 조용히 source 를 BOT 으로 바꿔 '봇 보유분만 매도' 가드를 무력화했다.
        assert!(s.upsert_position(&mk(PositionSource::Bot)).is_err());
        assert_eq!(s.positions(Broker::Toss, true).len(), 0);
        assert_eq!(s.positions(Broker::Toss, false)[0].source, PositionSource::Manual);
    }

    #[test]
    fn accounting_identity_holds_for_paper_ledger() {
        let s = store();
        let mut ledger = Ledger::new_paper(500.0);
        s.save_ledger(&ledger).unwrap();
        // 매수 $100 + 수수료
        let fee_buy = 0.05;
        ledger.cash_usd -= 100.0 + fee_buy;
        let pos = Position {
            ticker: "SPY".into(),
            broker: Broker::Paper,
            source: PositionSource::Bot,
            shares: 1.0,
            avg_price: 100.0,
            current_price: 110.0,
            unrealized_pnl: 10.0,
            peak_price: 110.0,
            stop_price: 94.0,
            updated_at: ts_now(),
            opened_at: ts_now(),
        };
        let buy = Trade {
            id: 0,
            timestamp: ts_now(),
            ticker: "SPY".into(),
            action: Side::Buy,
            price: 100.0,
            qty: 1.0,
            fee: fee_buy,
            pnl: 0.0,
            reason: "테스트".into(),
            market_condition: None,
            broker: Broker::Paper,
            source: PositionSource::Bot,
            order_id: None,
            status: "FILLED".into(),
            amount_usd: 100.0,
        };
        s.apply_fill_atomic(&ledger, &buy, Some(&pos), None).unwrap();
        let check = s.accounting_check(Broker::Paper);
        assert!(check.ok, "회계 불일치: diff={} {:?}", check.diff, check);

        // 매도 — 실현손익은 수수료 차감 전 총액, 수수료는 따로.
        let fee_sell = 0.055;
        ledger.cash_usd += 55.0 - fee_sell;
        let sell = Trade {
            action: Side::Sell,
            price: 110.0,
            qty: 0.5,
            fee: fee_sell,
            pnl: (110.0 - 100.0) * 0.5,
            ..buy.clone()
        };
        let mut left = pos.clone();
        left.shares = 0.5;
        left.current_price = 110.0;
        s.apply_fill_atomic(&ledger, &sell, Some(&left), None).unwrap();
        let check = s.accounting_check(Broker::Paper);
        assert!(check.ok, "매도 후 회계 불일치: diff={} {:?}", check.diff, check);
        assert_eq!(check.positions, 1);
    }

    #[test]
    fn bot_capital_deployed_tracks_budget_across_buys() {
        let s = store();
        let mk = |ticker: &str, shares: f64, avg: f64| Position {
            ticker: ticker.into(),
            broker: Broker::Toss,
            source: PositionSource::Bot,
            shares,
            avg_price: avg,
            current_price: avg,
            unrealized_pnl: 0.0,
            peak_price: avg,
            stop_price: 0.0,
            updated_at: ts_now(),
            opened_at: ts_now(),
        };
        s.upsert_position(&mk("SPY", 0.2, 100.0)).unwrap();
        s.upsert_position(&mk("QQQ", 0.1, 100.0)).unwrap();
        assert!((s.bot_capital_deployed_usd(Broker::Toss) - 30.0).abs() < 1e-9);
    }

    #[test]
    fn manual_backup_creates_a_valid_copy() {
        let store = Store::memory().expect("db");
        assert!(store.backup_now().is_err(), "메모리 DB 는 백업 불가");
        drop(store);

        let dir = std::env::temp_dir().join(format!("quantbot_backup_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("trading.db");
        let (store, _) = Store::open(&path).expect("open");
        store.set_setting("marker", "backup-test").unwrap();
        let backup = store.backup_now().expect("backup");
        assert!(backup.exists(), "백업 파일이 없다");
        assert!(backup.file_name().unwrap().to_string_lossy().contains("manual"));
        drop(store);
        let (copy, report) = Store::open(&backup).expect("백업본 열기");
        assert_eq!(report.integrity, "ok");
        assert_eq!(copy.get_setting("marker").as_deref(), Some("backup-test"));
        drop(copy);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn corrupt_db_is_backed_up_and_replaced() {        let dir = std::env::temp_dir().join(format!("quantbot_corrupt_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("trading.db");
        std::fs::write(&path, b"this is definitely not a sqlite database").unwrap();
        let (_store, report) = Store::open(&path).expect("open after corruption");
        assert!(report.recovered.is_some(), "손상 복구 보고가 있어야 한다");
        assert!(std::fs::read_dir(&dir).unwrap().any(|e| {
            e.ok()
                .map(|e| e.file_name().to_string_lossy().contains("corrupt"))
                .unwrap_or(false)
        }));
        std::fs::remove_dir_all(&dir).ok();
    }
}
