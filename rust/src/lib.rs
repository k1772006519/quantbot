//! 미국주식 AI 퀀트 봇 v3.0 — Rust 네이티브 데스크톱
//!
//! 브라우저/WebView 없이 Windows 네이티브 창으로 도는 자동매매 앱.
//! 기존 파이썬 v2.4 의 전략(v2.0)·3중 안전 격리·DCA 지표 계산을 그대로 옮기고,
//! DB 스키마는 quant-bot/database.py 와 호환되게 유지했다.

pub mod ai;
pub mod app;
pub mod backtest;
pub mod config;
pub mod db;
pub mod dca;
pub mod engine;
pub mod market;
pub mod model;
pub mod report;
pub mod safety;
pub mod selfcheck;
pub mod strategy;
pub mod toss;
pub mod ui;
pub mod util;

pub const APP_NAME: &str = "미국주식 AI 퀀트 봇";
pub const APP_VERSION: &str = "3.1.0-rust";
pub const STRATEGY_VERSION: &str = "v2.0";
