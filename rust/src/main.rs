//! 앱 진입점 — 네이티브 창(콘솔 없음)으로 실행한다.
//!
//! `quant_bot.exe --selfcheck` 로 실행하면 창 없이 핵심 기능(DB·전략·안전장치·네트워크)을
//! 점검하고 결과를 `selfcheck.txt` 로 남긴다(설치 후 문제 확인용).
//! 점검 본체는 `quant_bot::selfcheck` 에 있고 화면(설정 탭)에서도 같은 점검을 돌릴 수 있다.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use quant_bot::app::QuantApp;

fn main() -> eframe::Result<()> {
    install_panic_log();
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--selfcheck") {
        let report = quant_bot::selfcheck::run(true);
        println!("{}", report.text());
        let files = report.write_files();
        for f in files {
            println!("저장: {}", f.display());
        }
        std::process::exit(if report.ok() { 0 } else { 1 });
    }
    if args.iter().any(|a| a == "--version" || a == "-v") {
        println!("quant_bot {} ({})", quant_bot::APP_VERSION, quant_bot::APP_NAME);
        return Ok(());
    }
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1200.0, 900.0])
            .with_min_inner_size([980.0, 680.0])
            .with_title(format!(
                "{} {}",
                quant_bot::APP_NAME,
                quant_bot::APP_VERSION.split('-').next().unwrap_or("")
            )),
        renderer: eframe::Renderer::Glow,
        ..Default::default()
    };
    eframe::run_native(
        quant_bot::APP_NAME,
        options,
        Box::new(|cc| Ok(Box::new(QuantApp::new(cc)) as Box<dyn eframe::App>)),
    )
}

fn install_panic_log() {
    let log_path = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.join("quant_bot_crash.log")))
        .unwrap_or_else(|| std::path::PathBuf::from("quant_bot_crash.log"));
    std::panic::set_hook(Box::new(move |info| {
        let text = format!(
            "[{}] 패닉: {info}\n",
            chrono::Local::now().format("%Y-%m-%d %H:%M:%S")
        );
        use std::io::Write;
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(&log_path) {
            let _ = f.write_all(text.as_bytes());
        }
    }));
}
