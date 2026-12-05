//! 공통 유틸 — 숫자 방어(NaN/∞), 시간대, 표시 형식
//!
//! v2.4 에서 발견된 문제: NaN/Infinity 는 모든 비교가 false 라서 안전 게이트를
//! 그대로 통과했다. 숫자가 들어오는 모든 경계에서 `finite()` 를 거치도록 한다.

use chrono::{DateTime, Datelike, NaiveDate, NaiveDateTime, TimeZone, Utc};

pub const TS_FMT: &str = "%Y-%m-%d %H:%M:%S";

/// 유한한 숫자만 통과시킨다(NaN/∞/None → None).
pub fn finite(value: f64) -> Option<f64> {
    if value.is_finite() {
        Some(value)
    } else {
        None
    }
}

/// 유한한 숫자면 그대로, 아니면 기본값.
pub fn safe_num(value: f64, fallback: f64) -> f64 {
    finite(value).unwrap_or(fallback)
}

/// 유효한 가격(0보다 큰 유한수)만 인정한다.
pub fn valid_price(value: f64) -> Option<f64> {
    finite(value).filter(|v| *v > 0.0)
}

pub fn finite_or(value: Option<f64>, fallback: f64) -> f64 {
    value.and_then(finite).unwrap_or(fallback)
}

pub fn now_utc() -> DateTime<Utc> {
    Utc::now()
}

pub fn now_kst() -> DateTime<chrono_tz::Tz> {
    Utc::now().with_timezone(&chrono_tz::Asia::Seoul)
}

pub fn now_ny() -> DateTime<chrono_tz::Tz> {
    Utc::now().with_timezone(&chrono_tz::America::New_York)
}

/// DB 타임스탬프 문자열(로컬 KST 벽시계) — 파이썬 버전과 같은 형식.
pub fn ts_now() -> String {
    now_kst().format(TS_FMT).to_string()
}

pub fn ts_from_utc(t: DateTime<Utc>) -> String {
    t.with_timezone(&chrono_tz::Asia::Seoul)
        .format(TS_FMT)
        .to_string()
}

/// 앞 10글자(날짜 부분)만 안전하게 잘라낸다.
///
/// v3.0 은 `&t[..t.len().min(10)]` 로 바이트를 잘랐는데, 한글이 섞인 값이면
/// UTF-8 문자 경계가 아니어서 **패닉**했다. DB·사용자 입력 어디서든 올 수 있으므로
/// 문자 단위로 자른다.
fn head_date_part(t: &str) -> String {
    t.chars().take(10).collect()
}

pub fn parse_ts(text: &str) -> Option<NaiveDateTime> {
    let t = text.trim();
    if t.is_empty() {
        return None;
    }
    if let Ok(v) = NaiveDateTime::parse_from_str(t, TS_FMT) {
        return Some(v);
    }
    if let Ok(v) = NaiveDateTime::parse_from_str(t, "%Y-%m-%dT%H:%M:%S") {
        return Some(v);
    }
    let head = head_date_part(t);
    if let Ok(d) = NaiveDate::parse_from_str(&head, "%Y-%m-%d") {
        return d.and_hms_opt(0, 0, 0);
    }
    None
}

pub fn parse_date(text: &str) -> Option<NaiveDate> {
    let t = text.trim();
    if t.is_empty() {
        return None;
    }
    NaiveDate::parse_from_str(&head_date_part(t), "%Y-%m-%d").ok()
}

pub fn today_kst() -> NaiveDate {
    now_kst().date_naive()
}

/// 1,234,567 형식(음수 포함).
pub fn group_int(value: i64) -> String {
    let neg = value < 0;
    let digits = value.unsigned_abs().to_string();
    let mut out = String::new();
    for (i, ch) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    if neg {
        format!("-{out}")
    } else {
        out
    }
}

pub fn fmt_krw(value: f64) -> String {
    if !value.is_finite() {
        return "-".to_string();
    }
    let rounded = value.round();
    if rounded.abs() < 0.5 {
        return "0원".to_string();
    }
    format!("{}원", group_int(rounded as i64))
}

pub fn fmt_krw_short(value: f64) -> String {
    if !value.is_finite() {
        return "-".to_string();
    }
    let abs = value.abs();
    if abs >= 100_000_000.0 {
        format!("{:.2}억원", value / 100_000_000.0)
    } else if abs >= 10_000.0 {
        format!("{:.1}만원", value / 10_000.0)
    } else {
        fmt_krw(value)
    }
}

pub fn fmt_usd(value: f64) -> String {
    if !value.is_finite() {
        return "-".to_string();
    }
    let sign = if value < 0.0 { "-" } else { "" };
    let abs = value.abs();
    // v3.0 은 frac>=100 인 경우 "$1,.00" 처럼 쉼표가 튀어나오는 버그가 있었다.
    // 센트 단위 정수로 반올림해 한 번에 포맷한다.
    if abs >= 1e15 {
        return format!("{sign}${abs:.2}");
    }
    let cents = (abs * 100.0).round() as i64;
    let whole = cents / 100;
    let frac = cents % 100;
    format!("{sign}${}.{:02}", group_int(whole), frac)
}

pub fn fmt_signed_usd(value: f64) -> String {
    if !value.is_finite() {
        return "-".to_string();
    }
    if value > 0.0 {
        format!("+{}", fmt_usd(value))
    } else {
        fmt_usd(value)
    }
}

pub fn fmt_pct(value: f64) -> String {
    if !value.is_finite() {
        return "-".to_string();
    }
    format!("{value:+.2}%")
}

pub fn fmt_shares(value: f64) -> String {
    if !value.is_finite() {
        return "-".to_string();
    }
    if (value - value.round()).abs() < 1e-6 {
        format!("{}", value.round() as i64)
    } else {
        format!("{value:.4}")
    }
}

/// 표에서 긴 문장을 자른다(유니코드 문자 단위 — 한글·이모지 안전).
pub fn ellipsize(text: &str, max_chars: usize) -> String {
    if max_chars == 0 {
        return String::new();
    }
    if text.chars().count() <= max_chars {
        return text.to_string();
    }
    let cut: String = text.chars().take(max_chars - 1).collect();
    format!("{cut}…")
}

/// 일일 변동률(%) — 그날 시작 자산 대비. 시작값이 0/비정상이면 0(나눗셈 사고 방지).
pub fn daily_return_pct(equity: f64, day_start_equity: f64) -> f64 {
    if !equity.is_finite() || !day_start_equity.is_finite() || day_start_equity <= 0.0 {
        return 0.0;
    }
    let pct = (equity / day_start_equity - 1.0) * 100.0;
    if pct.is_finite() { pct } else { 0.0 }
}

pub fn fmt_minutes_between(from: DateTime<Utc>, to: DateTime<Utc>) -> f64 {
    (to - from).num_seconds() as f64 / 60.0
}

/// 기간(일) — 음수면 0.
pub fn days_between(from: NaiveDate, to: NaiveDate) -> i64 {
    (to - from).num_days().max(0)
}

pub fn weekday_ko(d: NaiveDate) -> &'static str {
    match d.weekday().num_days_from_monday() {
        0 => "월",
        1 => "화",
        2 => "수",
        3 => "목",
        4 => "금",
        5 => "토",
        _ => "일",
    }
}

/// 사람이 읽기 쉬운 상대 시간("3분 전").
pub fn human_age(seconds: f64) -> String {
    let s = seconds.max(0.0);
    if s < 60.0 {
        format!("{}초 전", s.round() as i64)
    } else if s < 3600.0 {
        format!("{}분 전", (s / 60.0).round() as i64)
    } else if s < 86_400.0 {
        format!("{}시간 전", (s / 3600.0).round() as i64)
    } else {
        format!("{}일 전", (s / 86_400.0).round() as i64)
    }
}

/// KST 문자열 → UTC (DB 는 로컬 벽시계로 저장한다).
pub fn kst_str_to_utc(text: &str) -> Option<DateTime<Utc>> {
    let naive = parse_ts(text)?;
    chrono_tz::Asia::Seoul
        .from_local_datetime(&naive)
        .single()
        .map(|v| v.with_timezone(&Utc))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nan_and_infinity_are_rejected() {
        assert!(finite(f64::NAN).is_none());
        assert!(finite(f64::INFINITY).is_none());
        assert!(finite(f64::NEG_INFINITY).is_none());
        assert_eq!(finite(3.5), Some(3.5));
    }

    #[test]
    fn invalid_prices_are_rejected() {
        assert!(valid_price(0.0).is_none());
        assert!(valid_price(-1.0).is_none());
        assert!(valid_price(f64::NAN).is_none());
        assert_eq!(valid_price(12.25), Some(12.25));
    }

    #[test]
    fn money_formatting() {
        assert_eq!(group_int(1234567), "1,234,567");
        assert_eq!(group_int(-1000), "-1,000");
        assert_eq!(fmt_usd(1234.5), "$1,234.50");
        assert_eq!(fmt_usd(-0.25), "-$0.25");
        assert_eq!(fmt_krw(50000.0), "50,000원");
        assert_eq!(fmt_pct(1.234), "+1.23%");
        assert_eq!(fmt_pct(-1.234), "-1.23%");
    }

    #[test]
    fn timestamps_round_trip_in_kst() {
        let ts = ts_now();
        let back = parse_ts(&ts).expect("parse");
        assert_eq!(back.format(TS_FMT).to_string(), ts);
        assert!(kst_str_to_utc(&ts).is_some());
    }

    #[test]
    fn age_is_human_readable() {
        assert_eq!(human_age(12.0), "12초 전");
        assert_eq!(human_age(600.0), "10분 전");
    }

    #[test]
    fn parsing_never_panics_on_multibyte_or_garbage() {
        // v3.0 은 바이트 슬라이싱(&t[..10]) 때문에 여기서 패닉했다.
        for bad in [
            "가나다라마바사아자차카타",
            "한글",
            "",
            "   ",
            "2026-11-25 오전",
            "2026-13-45 99:99:99",
            "\u{1F980}12345678901",
        ] {
            assert!(parse_ts(bad).is_none() || parse_ts(bad).is_some());
            assert!(parse_date(bad).is_none() || parse_date(bad).is_some());
        }
        assert!(parse_ts("").is_none());
        assert!(parse_date("").is_none());
        assert_eq!(parse_date("2026-11-25 09:00:00"), NaiveDate::from_ymd_opt(2026, 11, 25));
    }

    #[test]
    fn ellipsize_is_multibyte_safe() {
        assert_eq!(ellipsize("짧은 글", 10), "짧은 글");
        assert_eq!(ellipsize("가나다라마바사", 4), "가나다…");
        assert_eq!(ellipsize("abcde", 5), "abcde");
        assert_eq!(ellipsize("abcde", 3), "ab…");
        assert_eq!(ellipsize("아무거나", 0), "");
        // 한글 100자가 바이트로 잘리면 패닉이 났을 자리 — 문자 단위라 안전
        let long = "가".repeat(100);
        assert_eq!(ellipsize(&long, 10).chars().count(), 10);
    }

    #[test]
    fn daily_return_is_bounded_and_safe() {
        assert!((daily_return_pct(110.0, 100.0) - 10.0).abs() < 1e-9);
        assert!((daily_return_pct(90.0, 100.0) + 10.0).abs() < 1e-9);
        assert_eq!(daily_return_pct(100.0, 0.0), 0.0);
        assert_eq!(daily_return_pct(f64::NAN, 100.0), 0.0);
        assert_eq!(daily_return_pct(100.0, f64::INFINITY), 0.0);
        assert_eq!(daily_return_pct(1e308, 1e-308), 0.0); // ∞ 가 되면 0
    }

    #[test]
    fn fmt_usd_rounds_half_cent_correctly() {
        assert_eq!(fmt_usd(0.995), "$1.00");
        assert_eq!(fmt_usd(1234.999), "$1,235.00");
        assert_eq!(fmt_usd(-1234.999), "-$1,235.00");
        assert_eq!(fmt_usd(f64::NAN), "-");
        assert_eq!(fmt_krw(f64::INFINITY), "-");
        assert_eq!(fmt_krw(-0.4), "0원");
    }
}
