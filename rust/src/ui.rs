//! 화면 그리기 도우미 — 테마(다크/라이트), 카드, 칩, 표

use egui::{Color32, FontFamily, RichText, Ui};

use crate::util::{fmt_krw_short, group_int};

/// 색 팔레트.
pub struct Palette {
    pub bg: Color32,
    pub panel: Color32,
    pub card: Color32,
    pub text: Color32,
    pub dim: Color32,
    pub accent: Color32,
    pub up: Color32,
    pub down: Color32,
    pub warn: Color32,
    pub line: Color32,
}

pub fn palette(dark: bool) -> Palette {
    if dark {
        Palette {
            bg: Color32::from_rgb(0x10, 0x14, 0x19),
            panel: Color32::from_rgb(0x16, 0x1B, 0x22),
            card: Color32::from_rgb(0x1C, 0x22, 0x2B),
            text: Color32::from_rgb(0xE8, 0xEC, 0xF2),
            dim: Color32::from_rgb(0x92, 0x9C, 0xAB),
            accent: Color32::from_rgb(0x2E, 0xC8, 0x8A),
            up: Color32::from_rgb(0x38, 0xD9, 0x8A),
            down: Color32::from_rgb(0xF0, 0x66, 0x66),
            warn: Color32::from_rgb(0xF2, 0xB8, 0x4B),
            line: Color32::from_rgb(0x2A, 0x32, 0x3D),
        }
    } else {
        Palette {
            bg: Color32::from_rgb(0xF5, 0xF7, 0xFA),
            panel: Color32::from_rgb(0xFF, 0xFF, 0xFF),
            card: Color32::from_rgb(0xFF, 0xFF, 0xFF),
            text: Color32::from_rgb(0x18, 0x1D, 0x25),
            dim: Color32::from_rgb(0x5E, 0x68, 0x76),
            accent: Color32::from_rgb(0x12, 0x99, 0x6B),
            up: Color32::from_rgb(0x0E, 0x9F, 0x5E),
            down: Color32::from_rgb(0xD1, 0x3B, 0x3B),
            warn: Color32::from_rgb(0xB4, 0x7A, 0x0B),
            line: Color32::from_rgb(0xDC, 0xE2, 0xEA),
        }
    }
}

/// 한글 폰트를 앱에 내장한다(Windows 에 폰트가 없어도 깨지지 않는다).
pub fn install_fonts(ctx: &egui::Context) {
    let mut fonts = egui::FontDefinitions::default();
    fonts.font_data.insert(
        "nanum".to_owned(),
        std::sync::Arc::new(egui::FontData::from_static(include_bytes!(
            "../assets/NanumGothic-Regular.ttf"
        ))),
    );
    fonts
        .families
        .entry(FontFamily::Proportional)
        .or_default()
        .insert(0, "nanum".to_owned());
    fonts
        .families
        .entry(FontFamily::Monospace)
        .or_default()
        .push("nanum".to_owned());
    ctx.set_fonts(fonts);
}

/// 테마 적용(다크/라이트).
pub fn apply_theme(ctx: &egui::Context, dark: bool) {
    let p = palette(dark);
    let mut visuals = if dark { egui::Visuals::dark() } else { egui::Visuals::light() };
    visuals.panel_fill = p.bg;
    visuals.window_fill = p.panel;
    visuals.extreme_bg_color = p.panel;
    visuals.faint_bg_color = if dark {
        Color32::from_rgb(0x1A, 0x1F, 0x27)
    } else {
        Color32::from_rgb(0xF0, 0xF3, 0xF7)
    };
    visuals.override_text_color = Some(p.text);
    visuals.widgets.noninteractive.bg_stroke = egui::Stroke::new(1.0_f32, p.line);
    visuals.widgets.inactive.bg_fill = if dark {
        Color32::from_rgb(0x23, 0x2A, 0x34)
    } else {
        Color32::from_rgb(0xEC, 0xF0, 0xF5)
    };
    visuals.widgets.hovered.bg_fill = if dark {
        Color32::from_rgb(0x2C, 0x35, 0x41)
    } else {
        Color32::from_rgb(0xE2, 0xE8, 0xF0)
    };
    visuals.selection.bg_fill = p.accent.gamma_multiply(0.35);
    ctx.set_visuals(visuals);
    ctx.style_mut(|style| {
        style.spacing.item_spacing = egui::vec2(10.0, 8.0);
        style.spacing.button_padding = egui::vec2(12.0, 7.0);
        style.spacing.interact_size.y = 26.0;
        style
            .text_styles
            .insert(egui::TextStyle::Heading, egui::FontId::proportional(21.0));
        style
            .text_styles
            .insert(egui::TextStyle::Body, egui::FontId::proportional(14.5));
        style
            .text_styles
            .insert(egui::TextStyle::Monospace, egui::FontId::monospace(13.0));
        style
            .text_styles
            .insert(egui::TextStyle::Button, egui::FontId::proportional(15.0));
        style
            .text_styles
            .insert(egui::TextStyle::Small, egui::FontId::proportional(12.0));
    });
}

/// 카드(제목 + 큰 값 + 보조 설명).
pub fn card(ui: &mut Ui, p: &Palette, title: &str, value: &str, sub: &str, color: Color32) {
    egui::Frame::new()
        .fill(p.card)
        .stroke(egui::Stroke::new(1.0_f32, p.line))
        .corner_radius(egui::CornerRadius::same(10))
        .inner_margin(egui::Margin::symmetric(14, 12))
        .show(ui, |ui| {
            ui.set_width(ui.available_width());
            ui.label(RichText::new(title).size(13.0).color(p.dim));
            ui.add_space(2.0);
            ui.label(RichText::new(value).size(24.0).strong().color(color));
            if !sub.is_empty() {
                ui.add_space(1.0);
                ui.label(RichText::new(sub).size(12.5).color(p.dim));
            }
        });
}

/// 작은 상태 칩.
pub fn chip(ui: &mut Ui, _p: &Palette, text: &str, color: Color32) {
    egui::Frame::new()
        .fill(color.gamma_multiply(0.18))
        .stroke(egui::Stroke::new(1.0_f32, color.gamma_multiply(0.55)))
        .corner_radius(egui::CornerRadius::same(255))
        .inner_margin(egui::Margin::symmetric(10, 4))
        .show(ui, |ui| {
            ui.label(RichText::new(text).size(12.5).color(color).strong());
        });
}

/// 섹션 제목.
pub fn section_title(ui: &mut Ui, p: &Palette, text: &str, sub: &str) {
    ui.label(RichText::new(text).size(16.0).strong().color(p.text));
    if !sub.is_empty() {
        ui.label(RichText::new(sub).size(12.5).color(p.dim));
    }
}

/// 금액을 색과 함께 표시.
pub fn money_label(ui: &mut Ui, p: &Palette, usd: f64, krw_equivalent: f64) {
    let color = if usd > 0.0 { p.up } else if usd < 0.0 { p.down } else { p.text };
    ui.label(RichText::new(fmt_krw_short(krw_equivalent)).color(color).strong());
}

/// 표 헤더.
pub fn table_header(ui: &mut Ui, p: &Palette, cols: &[&str]) {
    for c in cols {
        ui.label(RichText::new(*c).size(12.0).color(p.dim).strong());
    }
    ui.end_row();
}

/// 숫자를 원화/달러로 함께 보여주는 문자열.
pub fn krw_usd(krw: f64, usd: f64) -> String {
    format!("{} · ${:.2}", fmt_krw_short(krw), usd)
}

/// 개수 포맷.
pub fn count(n: usize) -> String {
    group_int(n as i64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn palettes_differ_between_themes() {
        assert_ne!(palette(true).bg, palette(false).bg);
        assert_eq!(palette(true).up, Color32::from_rgb(0x38, 0xD9, 0x8A));
    }

    #[test]
    fn headless_render_of_shared_widgets_does_not_panic() {
        // 창·GPU 없이 egui 컨텍스트만으로 실제 위젯 코드를 한 번 그려 본다.
        // (폰트 파싱·레이아웃·텍스트 배치까지 실행되어, 화면 코드가 패닉하지 않음을 확인)
        let ctx = egui::Context::default();
        install_fonts(&ctx);
        let p = palette(true);
        let mut rendered = false;
        let output = ctx.run(egui::RawInput::default(), |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                card(ui, &p, "총 자산", "1,000원", "$0.75 · 현금 $0.75", p.text);
                chip(ui, &p, "가동 중", p.up);
                section_title(ui, &p, "보유 종목", "봇이 산 물량만 표시됩니다");
                table_header(ui, &p, &["종목", "수량", "스탑"]);
                money_label(ui, &p, 0.75, 1_000.0);
                ui.label(krw_usd(1_000.0, 0.75));
                ui.label(count(3));
                rendered = true;
            });
        });
        assert!(rendered);
        assert!(!output.shapes.is_empty(), "그리기 출력이 비어 있다");
        // 라이트 테마도 같은 경로를 한 번 더
        let light = palette(false);
        let _ = ctx.run(egui::RawInput::default(), |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                card(ui, &light, "오늘 수익", "-120원", "-$0.09 (-1.20%)", light.down);
            });
        });
    }

    #[test]
    fn krw_usd_formats_both_currencies() {
        let s = krw_usd(50_000.0, 37.5);
        assert!(s.contains('원'));
        assert!(s.contains("$37.50"));
    }
}
