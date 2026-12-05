"""
실전 안전장치 (Safety Guard) — v1.2
-----------------------------------
봇이 주문을 내기 전에 반드시 통과해야 하는 게이트. 하나라도 실패하면 주문은
전송되지 않는다(드라이런/차단 기록만 남는다).

게이트 목록
1) 실전 잠금 스위치        — 기본 OFF. OFF면 어떤 외부 주문도 전송하지 않는다(드라이런).
2) 봇 전용 예산 상한       — 계좌에 돈이 더 있어도 bot_budget_usd(기본 5만 원)까지만 쓴다.
3) 1회 최대 주문 한도      — 원화/달러 한도를 넘는 단일 주문 차단.
4) 일일 손실 킬스위치      — 당일 시작 자산 대비 -3% 이하면 신규 매수 전면 차단.
5) 미국 정규장 시간        — zoneinfo(America/New_York) 기반 서머타임 자동 반영.
6) 봇 보유분만 매도        — 사용자가 직접 보유한 물량은 절대 매도 불가(이중 가드).
7) 동일 종목 중복 주문     — 짧은 시간 내 같은 종목·같은 방향 재주문 차단.
8) 소수점 주문 시간대      — 토스 소수점/금액 주문은 정규장 개장~마감 1시간 전까지만.
9) 시세 신선도(stale)      — v1.2. 시세가 없거나 오래됐으면 진입 차단.
10) 시가 갭 과열           — v1.2. ±4.5% 이상 갭 추격 매수 차단(설정 가능).
11) RSI 과매수             — v1.2. RSI14 > 75 추격 매수 차단(설정 가능).
12) 연속 손실 자동 휴식    — v1.2. 연속 손실 3회면 당일 신규 매수 중지(날짜 변경 시 자동 리셋).
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import logging
import math

import database as db

try:  # 서머타임 자동 판정 — 하드코딩하지 않는다.
    from zoneinfo import ZoneInfo

    NY_TZ = ZoneInfo("America/New_York")
    KST_TZ = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover - tzdata 없는 환경
    NY_TZ = None
    KST_TZ = None

# 봇은 사용자 PC(KST)에서 돌고, DB 타임스탬프·datetime.now() 는 모두 로컬 벽시계다.
# naive datetime 을 받았을 때 UTC 로 해석하면 장 시간 판정이 9시간 어긋나므로
# 'naive = 로컬(KST)' 로 본다.
LOCAL_TZ = KST_TZ or datetime.now().astimezone().tzinfo or timezone.utc

# 미국 정규장 (뉴욕 현지 시각)
US_OPEN = time(9, 30)
US_CLOSE = time(16, 0)
# 조기 폐장(Half-day)일의 폐장 시각
US_EARLY_CLOSE = time(13, 0)
# 소수점/금액 주문 접수 마감 (정규장 종료 1시간 전)
FRACTIONAL_CUTOFF_BEFORE_CLOSE = timedelta(hours=1)

# ---------------------------------------------------------------------------
# 미국 증시 휴장일 / 조기 폐장일 (NYSE·NASDAQ 공통)
# 출처: NYSE 2025~2027 휴장 일정. 크리스마스·독립기념일이 주말이면 직전 금요일 휴장.
# ---------------------------------------------------------------------------
US_MARKET_HOLIDAYS = {
    # 2025
    date(2025, 1, 1): "신정",
    date(2025, 1, 20): "마틴 루터 킹 데이",
    date(2025, 2, 17): "워싱턴 생일",
    date(2025, 4, 18): "성금요일",
    date(2025, 5, 26): "메모리얼 데이",
    date(2025, 6, 19): "준틴스",
    date(2025, 7, 4): "독립기념일",
    date(2025, 9, 1): "노동절",
    date(2025, 11, 27): "추수감사절",
    date(2025, 12, 25): "크리스마스",
    # 2026
    date(2026, 1, 1): "신정",
    date(2026, 1, 19): "마틴 루터 킹 데이",
    date(2026, 2, 16): "워싱턴 생일",
    date(2026, 4, 3): "성금요일",
    date(2026, 5, 25): "메모리얼 데이",
    date(2026, 6, 19): "준틴스",
    date(2026, 7, 3): "독립기념일(대체휴장)",
    date(2026, 9, 7): "노동절",
    date(2026, 11, 26): "추수감사절",
    date(2026, 12, 25): "크리스마스",
    # 2027
    date(2027, 1, 1): "신정",
    date(2027, 1, 18): "마틴 루터 킹 데이",
    date(2027, 2, 15): "워싱턴 생일",
    date(2027, 3, 26): "성금요일",
    date(2027, 5, 31): "메모리얼 데이",
    date(2027, 6, 18): "준틴스(대체휴장)",
    date(2027, 7, 5): "독립기념일(대체휴장)",
    date(2027, 9, 6): "노동절",
    date(2027, 11, 25): "추수감사절",
    date(2027, 12, 24): "크리스마스(대체휴장)",
}

# 조기 폐장(13:00 ET) — 추수감사절 다음 날, 크리스마스 이브 등
US_EARLY_CLOSE_DAYS = {
    date(2025, 7, 3): "독립기념일 전날",
    date(2025, 11, 28): "추수감사절 다음 날",
    date(2025, 12, 24): "크리스마스 이브",
    date(2026, 11, 27): "추수감사절 다음 날",
    date(2026, 12, 24): "크리스마스 이브",
    date(2027, 11, 26): "추수감사절 다음 날",
}

DEFAULT_MAX_ORDER_USD = 50.0
DEFAULT_MAX_ORDER_KRW = 70000.0
DEFAULT_DAILY_LOSS_PCT = 3.0
DEFAULT_DUPLICATE_MINUTES = 10
DEFAULT_BUDGET_KRW = 50000.0

# v1.2 기본값
DEFAULT_STALE_MAX_AGE_MIN = 30      # 장중 시세 지연 허용(분)
DEFAULT_STALE_MAX_BAR_DAYS = 5      # 마지막 봉이 이보다 오래되면 차단
DEFAULT_GAP_GUARD = True
DEFAULT_MAX_GAP_PCT = 4.5           # 시가 갭 추격 금지(%)
DEFAULT_RSI_GUARD = True
DEFAULT_RSI_OVERBOUGHT = 75.0
DEFAULT_TRAILING_ENABLED = True
DEFAULT_TRAILING_PCT = 2.0          # 고점 대비 하락 %
DEFAULT_TRAILING_ACTIVATE_PCT = 1.5  # 평가수익이 이 이상일 때 트레일링 활성
DEFAULT_CONSEC_LOSS_LIMIT = 3
DEFAULT_CONSEC_LOSS_PAUSE = True

# v1.4 시장 레짐(방어) 기본값 — IS 다년도 평가로 정한 값
DEFAULT_REGIME_PERIOD = 200
DEFAULT_REGIME_DEFENSIVE = True      # 약세장에서 ATR 트레일을 조인다
DEFAULT_REGIME_TRAIL_MULT = 2.0
DEFAULT_REGIME_BLOCK_ENTRIES = False  # 약세장 신규 매수 전면 억제(기본 꺼짐 — IS에서 성과 악화)
DEFAULT_REGIME_ENTRY_MULT = 1.0       # 약세장 신규 진입 리스크 배수

# 결과가 확정되지 않은 주문 상태 — 이 주문이 남아 있는 종목은 재주문하지 않는다(중복 매수 방지).
# SENT/PENDING/PARTIALLY_FILLED 도 '아직 살아 있는 주문'이므로 같은 종목 추가 주문은 중복 위험이 있다.
UNRESOLVED_ORDER_STATUSES = ("SENDING", "UNKNOWN", "SENT", "PENDING", "PARTIALLY_FILLED")

# v1.7 — 섹터·상관 집중 제한 기본값(IS 검증 채택값)과 VIX 필터, 미체결 자동취소
DEFAULT_SECTOR_CAP_PCT = 70.0        # 같은 섹터/상관 군 합산 비중 상한(자산 대비 %)
DEFAULT_SECTOR_MAX_POSITIONS = 3     # 같은 군 최대 보유 종목 수
DEFAULT_CORR_CLUSTER = True          # 상관 0.85 이상을 같은 군으로 묶는다
DEFAULT_CORR_THRESHOLD = 0.85
DEFAULT_CORR_LOOKBACK = 60
DEFAULT_VIX_FILTER = "block"         # none | block | throttle | trail
DEFAULT_VIX_MA = 20
DEFAULT_VIX_SPIKE_MULT = 1.3
DEFAULT_VIX_ABS_LEVEL = 30.0
DEFAULT_VIX_THROTTLE_MULT = 0.5

# ---------------------------------------------------------------------------
# v1.9.2 — 운용 성향 프리셋 (risk_profile)
# ---------------------------------------------------------------------------
# 사용자가 "공격적인지 안정적인지"를 한 번에 고르는 단위. 개별 설정 키(v14_risk_per_trade_pct 등)도
# 그대로 쓰이므로 기존 동작은 변하지 않고, 프리셋을 "적용"할 때 관련 값을 한 번에 맞춘다.
# 균형형(balanced)이 기본값이며, 적용 버튼을 누르기 전에는 DB 에 아무 값도 쓰지 않는다(하위 호환).
RISK_PROFILES = {
    "conservative": {
        "label": "안정형",
        "desc": "손실을 작게 제한하고 진입을 보수적으로 — 자본 보존 우선",
        "settings": {
            "v14_risk_per_trade_pct": 1.5,
            "v14_heat_pct": 3.5,
            "max_alloc_ratio": 0.25,
            "v13_atr_mult": 2.5,
            "regime_trail_mult": 1.8,
            "daily_loss_pct": 2.0,
            "vix_filter": "block",
        },
    },
    "balanced": {
        "label": "균형형",
        "desc": "v1.9 검증 기본값 — 수익과 손실의 균형",
        "settings": {
            "v14_risk_per_trade_pct": 2.5,
            "v14_heat_pct": 5.0,
            "max_alloc_ratio": 0.35,
            "v13_atr_mult": 3.0,
            "regime_trail_mult": 2.0,
            "daily_loss_pct": 3.0,
            "vix_filter": "block",
        },
    },
    "aggressive": {
        "label": "공격형",
        "desc": "변동성을 더 허용하고 비중을 키움 — VIX 급등 시에도 비중만 줄임",
        "settings": {
            "v14_risk_per_trade_pct": 3.5,
            "v14_heat_pct": 7.5,
            "max_alloc_ratio": 0.45,
            "v13_atr_mult": 3.5,
            "regime_trail_mult": 2.5,
            "daily_loss_pct": 5.0,
            "vix_filter": "throttle",      # 차단 대신 비중 축소(vix_throttle_mult 배)
        },
    },
}
RISK_PROFILE_ORDER = ("conservative", "balanced", "aggressive")
DEFAULT_RISK_PROFILE = "balanced"
RISK_PROFILE_APPLIED_KEY = "risk_profile_applied_at"
# 화면·리포트에 보여줄 지표 이름 (설정 키 → 표시명, 단위, 소수 자릿수)
RISK_PROFILE_FIELDS = (
    ("v14_risk_per_trade_pct", "1트레이드 리스크", "%", 2),
    ("v14_heat_pct", "포트폴리오 열 상한", "%", 2),
    ("max_alloc_ratio", "종목당 최대 비중", "%", 0),
    ("v13_atr_mult", "ATR 트레일 배수", "배", 2),
    ("regime_trail_mult", "약세장 트레일 배수", "배", 2),
    ("daily_loss_pct", "일일 손실 킬스위치", "%", 2),
)
VIX_MODE_LABELS = {"none": "끔", "block": "신규 매수 차단", "throttle": "비중 축소",
                  "trail": "트레일 조임", "reduce": "비중 축소"}

DEFAULT_ORDER_CANCEL_AFTER_HOURS = 20.0   # 이 시간 넘게 미체결이면 자동 취소
DEFAULT_CANCEL_BEFORE_CLOSE_MIN = 0.0     # >0 이면 장 마감 N분 전에 미체결 취소
# 환율 방어: 이상치·급변 시 더 보수적인(높은) 환율로 원화 한도를 계산한다.
RATE_SANITY_MIN = 700.0
RATE_SANITY_MAX = 3000.0
RATE_SURGE_MARGIN = 1.05


@dataclass
class SafetyResult:
    allowed: bool = True
    reasons: list = field(default_factory=list)
    checks: dict = field(default_factory=dict)

    def block(self, rule, detail):
        self.allowed = False
        self.reasons.append(f"{rule}: {detail}")
        self.checks[rule] = False
        return self

    def ok(self, rule, detail=""):
        self.checks[rule] = True
        return self

    @property
    def reason_text(self):
        return " / ".join(self.reasons) if self.reasons else "통과"


# ---------------------------------------------------------------------------
# 기본 조회 헬퍼
# ---------------------------------------------------------------------------
def is_live_unlocked(broker=None):
    """실전 잠금 스위치 — **브로커별**로 분리(v1.9.2).

    예전에는 전역 `live_unlock` 하나였다. 토스증권을 쓰려고 잠금을 해제한 뒤 대시보드에서
    브로커를 한국투자증권으로 바꾸면, 한투에도 아무 확인 없이 **실주문**이 나갈 수 있었다.
    이제 `live_unlock_TOSS` / `live_unlock_KIS` / `live_unlock_PAPER` 로 따로 둔다.
    broker 를 주지 않으면(구버전 호출) 전역 값만 읽는다(마이그레이션 후 항상 False).
    """
    if broker:
        return db.get_bool_setting(f"live_unlock_{str(broker).upper()}", False)
    return db.get_bool_setting("live_unlock", False)


def set_live_unlock(enabled: bool, broker=None):
    """잠금 해제/잠금. broker 를 주면 그 브로커에만 적용된다."""
    name = str(broker or "").upper()
    key = f"live_unlock_{name}" if name else "live_unlock"
    db.set_setting(key, "true" if enabled else "false")
    db.log_safety_event(
        "UNLOCK" if enabled else "LOCK",
        "실전 잠금 스위치",
        f"{'해제(실주문 가능)' if enabled else '잠금(드라이런)'}"
        + (f" · {name} 전용" if name else " · 전역"),
        broker,
    )


def get_risk_profile():
    """현재 운용 성향 키(conservative / balanced / aggressive). 모르는 값이면 기본(균형형)."""
    name = str(db.get_setting("risk_profile", DEFAULT_RISK_PROFILE) or "").strip().lower()
    return name if name in RISK_PROFILES else DEFAULT_RISK_PROFILE


def risk_profile_spec(name=None):
    """프리셋 정의(label/desc/settings) + key. 없는 이름이면 기본값으로 돌아간다."""
    key = get_risk_profile() if name is None else str(name or "").strip().lower()
    if key not in RISK_PROFILES:
        key = DEFAULT_RISK_PROFILE
    spec = dict(RISK_PROFILES[key])
    spec["key"] = key
    spec["settings"] = dict(RISK_PROFILES[key]["settings"])
    return spec


# 설정 키별 기본값 — 프리셋 적용 전(수동 설정) 상태의 기본값과 같다.
_PROFILE_FIELD_DEFAULTS = {
    "v14_risk_per_trade_pct": 2.5,
    "v14_heat_pct": 5.0,
    "max_alloc_ratio": 0.25,
    "v13_atr_mult": 3.0,
    "regime_trail_mult": DEFAULT_REGIME_TRAIL_MULT,
    "daily_loss_pct": DEFAULT_DAILY_LOSS_PCT,
    "vix_filter": DEFAULT_VIX_FILTER,
}


def _current_profile_setting(field):
    default = _PROFILE_FIELD_DEFAULTS.get(field)
    if field == "vix_filter":
        return (db.get_setting(field, default) or "none").lower()
    return db.get_float_setting(field, default)


def risk_profile_effective():
    """지금 실제로 돌아가는 값(엔진·안전장치가 읽는 설정값 그 자체)."""
    out = {field: _current_profile_setting(field) for field, *_rest in RISK_PROFILE_FIELDS}
    out["vix_filter"] = _current_profile_setting("vix_filter")
    return out


def risk_profile_drift(profile=None):
    """프리셋 값과 실제 설정값의 차이([{'field','label','preset','current','unit'}])"""
    spec = risk_profile_spec(profile)
    wanted = spec["settings"]
    out = []
    for name, label, unit, _digits in RISK_PROFILE_FIELDS:
        if name not in wanted:
            continue
        cur = _current_profile_setting(name)
        try:
            differs = abs(float(cur) - float(wanted[name])) > 1e-9
        except (TypeError, ValueError):
            differs = True
        if differs:
            out.append({"field": name, "label": label, "preset": wanted[name],
                        "current": cur, "unit": unit})
    cur_vix = _current_profile_setting("vix_filter")
    if wanted.get("vix_filter") and cur_vix != wanted["vix_filter"]:
        out.append({"field": "vix_filter", "label": "VIX 급등 시",
                    "preset": VIX_MODE_LABELS.get(wanted["vix_filter"], wanted["vix_filter"]),
                    "current": VIX_MODE_LABELS.get(cur_vix, cur_vix), "unit": ""})
    return out


def _format_profile_change(item):
    """변경 내역을 사람이 읽는 문자열로(비중은 0.35 → 35%로 표시)."""
    if item.get("field") == "max_alloc_ratio":
        return (f"{item['label']} {float(item['before']) * 100:.0f}%"
                f"→{float(item['after']) * 100:.0f}%")
    return (f"{item['label']} {item['before']}{item['unit']}"
            f"→{item['after']}{item['unit']}")


def apply_risk_profile(profile, broker=None):
    """선택한 성향의 값을 한 번에 저장한다(엔진·안전장치가 즉시 반영).

    반환: {'profile','label','changed':[{label,before,after,unit}],'applied_at'}
    개별 수동 설정은 이 호출로 덮어써진다(값이 바뀐 항목을 결과로 보여준다).
    """
    key = str(profile or "").strip().lower()
    if key not in RISK_PROFILES:
        raise ValueError(f"알 수 없는 운용 성향입니다: {profile}")
    wanted = RISK_PROFILES[key]["settings"]
    before = risk_profile_effective()
    payload = {}
    for name, value in wanted.items():
        if name == "vix_filter":
            payload[name] = value
        elif name == "max_alloc_ratio":
            payload[name] = round(float(value), 4)
        else:
            payload[name] = round(float(value), 2)
    db.set_settings(payload)
    db.set_setting("risk_profile", key)
    applied_at = db.now_str()
    db.set_setting(RISK_PROFILE_APPLIED_KEY, applied_at)
    after = risk_profile_effective()
    changed = []
    for name, label, unit, _digits in RISK_PROFILE_FIELDS:
        if name in before and name in after and abs(float(before[name]) - float(after[name])) > 1e-9:
            item = {"field": name, "label": label, "before": before[name],
                    "after": after[name], "unit": unit}
            item["text"] = _format_profile_change(item)
            changed.append(item)
    if before.get("vix_filter") != after.get("vix_filter"):
        item = {"field": "vix_filter", "label": "VIX 급등 시",
                "before": VIX_MODE_LABELS.get(before.get("vix_filter"), ""),
                "after": VIX_MODE_LABELS.get(after.get("vix_filter"), ""), "unit": ""}
        item["text"] = f"VIX 급등 시 {item['before']}→{item['after']}"
        changed.append(item)
    try:
        db.log_safety_event(
            "PROFILE", "운용 성향 변경",
            f"{RISK_PROFILES[key]['label']}({key})" +
            (" · 변경 " + ", ".join(c["text"] for c in changed) if changed else " · 값 변경 없음"),
            broker,
        )
    except Exception as exc:      # v2.3: 성향 변경 기록 실패를 조용히 감추지 않는다
        logging.getLogger("quantbot").warning(
            "운용 성향 변경 이벤트 기록 실패: %s", db._mask_text(str(exc)))
    return {"profile": key, "label": RISK_PROFILES[key]["label"],
            "changed": changed, "applied_at": applied_at}


def get_limits():
    profile = risk_profile_spec()["settings"]
    return {
        "max_order_usd": db.get_float_setting("max_order_usd", DEFAULT_MAX_ORDER_USD),
        "max_order_krw": db.get_float_setting("max_order_krw", DEFAULT_MAX_ORDER_KRW),
        "daily_loss_pct": db.get_float_setting("daily_loss_pct", profile["daily_loss_pct"]),
        "duplicate_minutes": db.get_float_setting("duplicate_minutes", DEFAULT_DUPLICATE_MINUTES),
        "budget_usd": db.get_float_setting("bot_budget_usd", db.DEFAULT_BOT_BUDGET_USD),
        "budget_krw": db.get_float_setting("bot_budget_krw", DEFAULT_BUDGET_KRW),
        "force_dry_run": db.get_bool_setting("force_dry_run", False),
        "kill_switch": db.get_bool_setting("kill_switch", False),
        # v1.2
        "stale_max_age_min": db.get_float_setting("stale_max_age_min", DEFAULT_STALE_MAX_AGE_MIN),
        "stale_max_bar_days": db.get_float_setting("stale_max_bar_days", DEFAULT_STALE_MAX_BAR_DAYS),
        "gap_guard": db.get_bool_setting("gap_guard", DEFAULT_GAP_GUARD),
        "max_gap_pct": db.get_float_setting("max_gap_pct", DEFAULT_MAX_GAP_PCT),
        "rsi_guard": db.get_bool_setting("rsi_guard", DEFAULT_RSI_GUARD),
        "rsi_overbought": db.get_float_setting("rsi_overbought", DEFAULT_RSI_OVERBOUGHT),
        "trailing_stop": db.get_bool_setting("trailing_stop", DEFAULT_TRAILING_ENABLED),
        "trailing_stop_pct": db.get_float_setting("trailing_stop_pct", DEFAULT_TRAILING_PCT),
        "trailing_activate_pct": db.get_float_setting(
            "trailing_activate_pct", DEFAULT_TRAILING_ACTIVATE_PCT),
        "consec_loss_limit": int(db.get_float_setting("consec_loss_limit", DEFAULT_CONSEC_LOSS_LIMIT)),
        "consec_loss_pause": db.get_bool_setting("consec_loss_pause", DEFAULT_CONSEC_LOSS_PAUSE),
        # v1.4 레짐
        "regime_period": int(db.get_float_setting("regime_period", DEFAULT_REGIME_PERIOD)),
        "regime_defensive": db.get_bool_setting("regime_defensive", DEFAULT_REGIME_DEFENSIVE),
        "regime_trail_mult": db.get_float_setting("regime_trail_mult", profile["regime_trail_mult"]),
        "regime_block_entries": db.get_bool_setting("regime_block_entries", DEFAULT_REGIME_BLOCK_ENTRIES),
        "regime_entry_mult": db.get_float_setting("regime_entry_mult", DEFAULT_REGIME_ENTRY_MULT),
        # v1.7 집중 제한·VIX 필터·미체결 취소
        "sector_cap_pct": db.get_float_setting("sector_cap_pct", DEFAULT_SECTOR_CAP_PCT),
        "sector_max_positions": int(db.get_float_setting(
            "sector_max_positions", DEFAULT_SECTOR_MAX_POSITIONS)),
        "corr_cluster": db.get_bool_setting("corr_cluster", DEFAULT_CORR_CLUSTER),
        "corr_threshold": db.get_float_setting("corr_threshold", DEFAULT_CORR_THRESHOLD),
        "corr_lookback": int(db.get_float_setting("corr_lookback", DEFAULT_CORR_LOOKBACK)),
        "vix_filter": (db.get_setting("vix_filter", profile["vix_filter"]) or "none").lower(),
        "vix_ma": int(db.get_float_setting("vix_ma", DEFAULT_VIX_MA)),
        "vix_spike_mult": db.get_float_setting("vix_spike_mult", DEFAULT_VIX_SPIKE_MULT),
        "vix_abs_level": db.get_float_setting("vix_abs_level", DEFAULT_VIX_ABS_LEVEL),
        "vix_throttle_mult": db.get_float_setting("vix_throttle_mult", DEFAULT_VIX_THROTTLE_MULT),
        "auto_cancel_unfilled": db.get_bool_setting("auto_cancel_unfilled", True),
        "order_cancel_after_hours": db.get_float_setting(
            "order_cancel_after_hours", DEFAULT_ORDER_CANCEL_AFTER_HOURS),
        "cancel_before_close_min": db.get_float_setting(
            "cancel_before_close_min", DEFAULT_CANCEL_BEFORE_CLOSE_MIN),
        "risk_profile": get_risk_profile(),
    }


# ---------------------------------------------------------------------------
# 미국 정규장 시간 (타임존 정규화 포함)
# ---------------------------------------------------------------------------
def as_aware(now=None):
    """aware/naive datetime 을 모두 aware 로 정규화한다.

    naive 값은 **로컬(KST) 벽시계**로 해석한다. 봇은 KST PC 에서 돌고 DB 의 모든
    타임스탬프도 로컬 기준이므로, naive 를 UTC 로 보면 장 시간·쿨다운 판정이
    9시간 어긋난다(과거 v1.2 버그).
    """
    if now is None:
        return datetime.now(LOCAL_TZ)
    if now.tzinfo is not None:
        return now
    return now.replace(tzinfo=LOCAL_TZ)


def ny_now(now=None):
    now = as_aware(now)
    if NY_TZ is None:  # pragma: no cover
        return now.astimezone(timezone.utc)
    return now.astimezone(NY_TZ)


def kst_now(now=None):
    now = as_aware(now)
    tz = KST_TZ if KST_TZ else LOCAL_TZ
    return now.astimezone(tz)


def us_holiday_name(day):
    """그 뉴욕 날짜가 휴장일이면 이름, 아니면 None."""
    return US_MARKET_HOLIDAYS.get(day)


def us_session_close(day):
    """그 뉴욕 날짜의 폐장 시각(조기 폐장일은 13:00 ET)."""
    return US_EARLY_CLOSE if day in US_EARLY_CLOSE_DAYS else US_CLOSE


def is_us_market_open(now=None):
    """미국 정규장 여부 (월~금, 휴장일 제외, 조기 폐장일 13:00 마감, 서머타임 자동)."""
    t = ny_now(now)
    if t.weekday() >= 5:
        return False
    if us_holiday_name(t.date()):
        return False
    return US_OPEN <= t.time() < us_session_close(t.date())


def is_fractional_window(now=None):
    """소수점/금액 주문 접수 창(개장 ~ 폐장 1시간 전, 조기 폐장일은 12:00 까지)."""
    t = ny_now(now)
    if t.weekday() >= 5 or us_holiday_name(t.date()):
        return False
    close = us_session_close(t.date())
    cutoff = (datetime.combine(t.date(), close) - FRACTIONAL_CUTOFF_BEFORE_CLOSE).time()
    return US_OPEN <= t.time() < cutoff


def dst_name(now=None):
    t_ny = ny_now(now)
    return "서머타임(EDT)" if t_ny.strftime("%z") == "-0400" else "표준시(EST)"


def market_status_text(now=None):
    t_ny = ny_now(now)
    t_kst = kst_now(now)
    holiday = us_holiday_name(t_ny.date())
    early = t_ny.date() in US_EARLY_CLOSE_DAYS
    is_open = is_us_market_open(now)
    if holiday:
        state = f"휴장({holiday})"
    elif is_open:
        state = "정규장 운영 중" + (" · 조기 폐장일" if early else "")
    else:
        state = "정규장 마감"
    base = t_ny.replace(hour=0, minute=0, second=0, microsecond=0)
    tz_kst = KST_TZ if KST_TZ else LOCAL_TZ
    open_kst = (base + timedelta(hours=9, minutes=30)).astimezone(tz_kst)
    close_kst = (base + timedelta(
        hours=us_session_close(t_ny.date()).hour,
        minutes=us_session_close(t_ny.date()).minute)).astimezone(tz_kst)
    frac_close = datetime.combine(t_ny.date(), us_session_close(t_ny.date())) \
        - FRACTIONAL_CUTOFF_BEFORE_CLOSE
    frac_kst = frac_close.replace(tzinfo=t_ny.tzinfo).astimezone(tz_kst)
    return {
        "is_open": is_open,
        "fractional_open": is_fractional_window(now),
        "state": state,
        "holiday": holiday,
        "early_close": early,
        "dst": dst_name(now),
        "ny_time": t_ny.strftime("%Y-%m-%d %H:%M"),
        "kst_time": t_kst.strftime("%Y-%m-%d %H:%M"),
        "ny_date": t_ny.strftime("%Y-%m-%d"),
        "kst_window": f"{open_kst:%H:%M}~{close_kst:%H:%M}",
        "fractional_kst_window": f"{open_kst:%H:%M}~{frac_kst:%H:%M}",
        "session_close_ny": f"{us_session_close(t_ny.date()):%H:%M}",
        "ny_offset": t_ny.strftime("%z"),
    }


# ---------------------------------------------------------------------------
# 봇 보유분 계산 (증권사 계좌 전체 잔고와 무관)
# ---------------------------------------------------------------------------
def bot_managed_qty(broker, symbol):
    """봇이 직접 산 수량 = positions(봇 기록) 값. 계좌 전체 보유량이 아니다."""
    for p in db.get_positions(broker=broker, source="BOT"):
        if p["ticker"].upper() == str(symbol).upper():
            return float(p["shares"])
    return 0.0


def bot_managed_symbols(broker):
    return {p["ticker"].upper(): float(p["shares"]) for p in db.get_positions(broker=broker, source="BOT")}


def bot_budget_remaining_usd(broker, rate=None):
    """봇 예산 상한 − 봇 투입 원금. 봇이 추가로 쓸 수 있는 금액."""
    summary = db.get_portfolio_summary(broker)
    ledger = db.get_ledger(broker)
    cap = float(ledger["budget_cap_usd"])
    used = summary["invested_cost_usd"]
    cash = summary["cash_usd"]
    return {
        "cap_usd": round(cap, 2),
        "used_usd": round(used, 2),
        "cash_usd": round(cash, 2),
        "remaining_usd": round(max(0.0, cap - used), 2),
        "deployed_pct": round((used / cap * 100) if cap else 0.0, 1),
    }


# ---------------------------------------------------------------------------
# v1.2 게이트: 시세 신선도 / 시가 갭 / RSI / 연속 손실 / 트레일링
# ---------------------------------------------------------------------------
def quote_freshness(quote, now=None, limits=None):
    """(통과여부, 사람이 읽는 사유, 지연분) — 빈 시세는 실패로 본다."""
    limits = limits or get_limits()
    if not quote:
        return False, "시세 데이터 없음(수집 실패)", None
    age = db.finite_or_none(quote.get("data_age_min"))
    bar_age_days = db.finite_or_none(quote.get("bar_age_days"))
    if bar_age_days is not None and bar_age_days > limits["stale_max_bar_days"]:
        return (False,
                f"시세 정체: 마지막 봉 {bar_age_days:.1f}일 전 (한도 {limits['stale_max_bar_days']:.0f}일)",
                age)
    if age is None and bar_age_days is None:
        # 가격은 있는데 시각 메타데이터만 없는 경우 — 차단하지 않고 통과시키되 표시한다.
        return True, "시세 시각 정보 없음(가격 존재)", None
    if is_us_market_open(now) and age is not None and age > limits["stale_max_age_min"]:
        return (False,
                f"시세 지연 {age:.0f}분 (장중 한도 {limits['stale_max_age_min']:.0f}분)", age)
    return True, f"시세 최신 (지연 {age:.0f}분)" if age is not None else "시세 최신", age


def entry_guards(quote, now=None, limits=None):
    """신규 매수 전 점검 목록 [(규칙, 통과, 사유)]. 엔진과 주문 게이트가 함께 쓴다."""
    limits = limits or get_limits()
    checks = []
    ok, why, _age = quote_freshness(quote, now=now, limits=limits)
    checks.append(("시세 신선도", ok, why))
    if not quote:
        return checks
    gap = db.finite_or_none(quote.get("gap_pct"))
    if limits["gap_guard"]:
        if gap is None:
            checks.append(("시가 갭 가드", True, "갭 정보 없음(점검 생략)"))
        elif abs(float(gap)) >= limits["max_gap_pct"]:
            direction = "갭상승" if float(gap) > 0 else "갭하락"
            checks.append(("시가 갭 가드", False,
                           f"{direction} {float(gap):+.2f}% (한도 ±{limits['max_gap_pct']:.1f}%) 추격 금지"))
        else:
            checks.append(("시가 갭 가드", True, f"갭 {float(gap):+.2f}%"))
    rsi_val = db.finite_or_none(quote.get("rsi14"))
    if limits["rsi_guard"]:
        if rsi_val is None:
            checks.append(("RSI 과열 가드", True, "RSI 계산 불가(봉 부족) — 점검 생략"))
        elif float(rsi_val) > limits["rsi_overbought"]:
            checks.append(("RSI 과열 가드", False,
                           f"RSI14 {float(rsi_val):.1f} > {limits['rsi_overbought']:.0f} 과매수 구간"))
        else:
            checks.append(("RSI 과열 가드", True, f"RSI14 {float(rsi_val):.1f}"))
    return checks


def buy_paused(broker="PAPER", now=None):
    """연속 손실 자동 휴식 상태. (paused, 사유) — 날짜가 바뀌면 db 단에서 자동 리셋.

    기준 날짜는 DB 관례대로 로컬(KST) 날짜를 쓴다(now 는 장 시간 판정용으로만 쓰임).
    """
    date = db.today_str()
    state = db.get_risk_state(broker, date)
    if state.get("paused"):
        return True, state.get("pause_reason") or "연속 손실로 당일 신규 매수 중지"
    return False, f"연속 손실 {int(state.get('consecutive_losses') or 0)}회"


def effective_order_rate(rate=None):
    """원화 한도 계산용 환율 — 이상치는 저장된 값으로 대체하고, 급변 시 높은 쪽을 쓴다.

    원화가 약세로 급변(예: 1,337 → 1,420)할 때 현재 환율만 쓰면 1회 원화 한도를
    넘기는 주문이 통과한다. 더 보수적인(큰) 환율로 계산해 방어한다.
    """
    stored = float(db.get_float_setting("usd_krw_rate", db.DEFAULT_EXCHANGE_RATE) or
                   db.DEFAULT_EXCHANGE_RATE)
    try:
        cur = float(rate) if rate is not None else stored
    except (TypeError, ValueError):
        cur = stored
    if not (RATE_SANITY_MIN <= cur <= RATE_SANITY_MAX):
        cur = stored
    if not (RATE_SANITY_MIN <= stored <= RATE_SANITY_MAX):
        stored = db.DEFAULT_EXCHANGE_RATE
    if cur > stored:
        return max(cur, stored * RATE_SURGE_MARGIN)
    return stored


def unresolved_orders(broker, symbol=None, limit=200):
    """결과가 확정되지 않은 주문 목록(최신순). symbol 을 주면 그 종목만.

    v1.9.1: DB 에서 상태로 직접 찾는다(최근 50건 제한으로 오래된 미확정 주문을 놓치던 문제).
    """
    try:
        rows = db.get_unresolved_orders(broker, UNRESOLVED_ORDER_STATUSES, limit=limit)
    except Exception:
        # 구버전 DB 등으로 실패하면 예전 방식(최근 50건)으로 되돌아간다.
        rows = [o for o in db.get_orders(limit=limit, broker=broker)
                if (o.get("status") or "").upper() in UNRESOLVED_ORDER_STATUSES]
    if symbol:
        want = str(symbol).upper()
        rows = [o for o in rows if (o.get("symbol") or "").upper() == want]
    return rows


def unresolved_order_guard(broker, symbol, side):
    """(통과여부, 사유) — 같은 종목에 미확정 주문이 있으면 새 주문을 막는다."""
    rows = unresolved_orders(broker, symbol)
    if not rows:
        return True, "미확정 주문 없음"
    o = rows[0]
    return False, (
        f"{symbol} 미확정 주문 {len(rows)}건({o['status']}, {o.get('created_at', '')}) — "
        f"중복 {side} 금지, 체결 조회로 확정한 뒤 주문하세요"
    )


def pending_buy_commitment(broker, symbol=None):
    """아직 결과가 확정되지 않은 **매수** 주문의 잔여 금액 합(달러) — 현금 예약분.

    v2.4 결함: 각 주문은 단독으로 현금 게이트를 통과하지만, 서로 다른 종목의 미체결
    매수 두 건이 **동시에 체결**되면 현금이 음수가 될 수 있었다(예: 현금 $40 에
    $30짜리 대기 주문 두 건). 이제 대기 중인 매수 금액을 현금에서 미리 빼고 본다.
    같은 종목은 미확정 주문 가드가 이미 막으므로 중복 계산하지 않는다.
    """
    total = 0.0
    try:
        rows = db.get_unresolved_orders(broker, UNRESOLVED_ORDER_STATUSES, limit=200)
    except Exception:
        return 0.0       # 조회 실패가 주문을 막지 않게(기존 동작 유지)
    want = str(symbol).upper() if symbol else None
    for o in rows:
        if str(o.get("side") or "").upper() != "BUY":
            continue
        if want and str(o.get("symbol") or "").upper() == want:
            continue
        qty = db.finite_or_none(o.get("qty")) or 0.0
        filled = db.finite_or_none(o.get("filled_qty")) or 0.0
        price = db.finite_or_none(o.get("price")) or 0.0
        if qty > 0 and price > 0:
            total += max(0.0, qty - filled) * price
    return round(total, 4)


def classify_regime(info):
    """market_data.market_regime() 결과를 방어 모드 판단으로 바꾼다.

    반환: {'state','defensive','allow_entries','entry_mult','trail_mult','reason'}
    UNKNOWN(데이터 부족)은 방어를 켜지 않고 진입도 막지 않는다.
    """
    limits = get_limits()
    state = str((info or {}).get("state") or "UNKNOWN").upper()
    if state not in ("BULL", "BEAR"):
        return {"state": "UNKNOWN", "defensive": False, "allow_entries": True,
                "entry_mult": 1.0, "trail_mult": None,
                "reason": f"레짐 판정 불가 — {(info or {}).get('reason') or '데이터 없음'}"}
    bear = state == "BEAR"
    defensive = bool(bear and limits["regime_defensive"])
    allow = not (bear and limits["regime_block_entries"])
    entry_mult = float(limits["regime_entry_mult"]) if bear else 1.0
    if bear and limits["regime_block_entries"]:
        entry_mult = 0.0
    sma = (info or {}).get("sma")
    price = (info or {}).get("price")
    dist = (info or {}).get("distance_pct")
    reason = (f"{state} — SPY ${price:,.2f} {'>' if not bear else '≤'} "
              f"SMA{limits['regime_period']} ${sma:,.2f} ({dist:+.2f}%)"
              if (price and sma) else state)
    if defensive:
        reason += f" · 방어 모드(트레일 {limits['regime_trail_mult']:g}×ATR)"
    return {"state": state, "defensive": defensive, "allow_entries": allow,
            "entry_mult": entry_mult if allow else 0.0,
            "trail_mult": limits["regime_trail_mult"] if defensive else None,
            "reason": reason}


def trailing_stop_status(pos, limits=None):
    """보유 포지션의 트레일링 스탑 상태.

    반환: None(비활성/데이터 없음) 또는 {'hit','peak','drop_pct','peak_gain_pct','reason'}
    """
    limits = limits or get_limits()
    if not limits["trailing_stop"]:
        return None
    try:
        avg = float(pos.get("avg_price") or 0)
        cur = float(pos.get("current_price") or 0)
        peak = float(pos.get("peak_price") or 0)
    except (TypeError, ValueError):
        return None
    if avg <= 0 or cur <= 0 or peak <= 0:
        return None
    peak = max(peak, cur, avg)
    peak_gain_pct = (peak - avg) / avg * 100
    drop_pct = (peak - cur) / peak * 100 if peak else 0.0
    hit = (peak_gain_pct >= limits["trailing_activate_pct"]
           and drop_pct >= limits["trailing_stop_pct"])
    return {
        "hit": hit,
        "peak": round(peak, 4),
        "drop_pct": round(drop_pct, 2),
        "peak_gain_pct": round(peak_gain_pct, 2),
        "reason": (f"트레일링 스탑: 고점 ${peak:,.2f} 대비 {drop_pct:.2f}% 하락 "
                   f"(고점 수익 {peak_gain_pct:+.2f}%, 한도 -{limits['trailing_stop_pct']:.1f}%)")
        if hit else "",
    }


# ---------------------------------------------------------------------------
# 메인 게이트
# ---------------------------------------------------------------------------
def check_order(broker_name, symbol, side, qty, price, order_type="LIMIT", rate=None,
                now=None, fractional=None, bot_qty=None, ignore_market_hours=False,
                quote=None, entry=False, regime=None):
    """
    주문 직전 종합 검사. 반환: SafetyResult(allowed, reasons, checks)
    entry=True(신규 매수)면 quote 를 받아 신선도·갭·RSI 까지 검사한다.
    """
    res = SafetyResult()
    limits = get_limits()
    rate = float(rate or db.get_float_setting("usd_krw_rate", db.DEFAULT_EXCHANGE_RATE))
    rate_for_krw = effective_order_rate(rate)
    # v1.9.1: NaN/Infinity 는 어떤 비교도 통과할 수 있어(모든 비교가 False) 게이트를
    # 그대로 빠져나갔다. 더욱이 round(nan) 은 ValueError 를 내 사이클을 죽였다.
    # 숫자가 아닌 수량·가격은 가장 먼저 막고, 게이트는 유한한 값으로만 돌린다.
    if isinstance(qty, bool) or isinstance(price, bool):
        return res.block("주문 파라미터", "수량/가격이 논리값(True/False)입니다")
    try:
        qty = float(qty or 0)
        price = float(price or 0)
    except (TypeError, ValueError):
        return res.block("주문 파라미터", "수량/가격이 숫자가 아닙니다")
    if not math.isfinite(qty) or not math.isfinite(price):
        return res.block("주문 파라미터",
                         f"수량/가격이 유한한 숫자가 아닙니다(수량 {qty!r}, 가격 {price!r})")
    if not math.isfinite(rate) or rate <= 0:
        rate = db.DEFAULT_EXCHANGE_RATE
        rate_for_krw = db.DEFAULT_EXCHANGE_RATE

    # 0) 파라미터 자체 검증 — 0주/0원/음수 주문은 어떤 경우에도 통과하지 않는다.
    if qty <= 0:
        return res.block("주문 파라미터", f"수량 {qty:g}주는 주문할 수 없습니다")
    if price <= 0:
        return res.block("주문 파라미터", f"가격 ${price:,.4f}는 주문할 수 없습니다")

    amount_usd = round(qty * price, 4)
    if amount_usd > 1e12 or amount_usd != amount_usd:      # 1조 달러 초과는 어떤 경우에도 거부
        return res.block("주문 파라미터", f"주문 금액이 비현실적입니다(${amount_usd:,.2f})")
    amount_krw = int(amount_usd * rate_for_krw)
    is_external = broker_name in ("KIS", "TOSS")
    if fractional is None:
        fractional = abs(qty - round(qty)) > db.EPS

    # 1) 실전 잠금 스위치 — 외부 주문은 잠금 해제 전까지 절대 전송 금지
    if is_external:
        if is_live_unlocked(broker_name) and not limits["force_dry_run"]:
            res.ok("실전 잠금 스위치", "해제됨")
        else:
            why = "강제 드라이런" if limits["force_dry_run"] else "잠금 상태(OFF)"
            res.block("실전 잠금 스위치", f"{why} — 외부 주문은 드라이런으로만 실행")

    # 2) 봇 전용 예산 상한
    budget = bot_budget_remaining_usd(broker_name, rate)
    if side == "BUY":
        if amount_usd > budget["remaining_usd"] + 1e-6:
            res.block(
                "봇 예산 상한",
                f"이번 주문 ${amount_usd:,.2f} > 남은 봇 예산 ${budget['remaining_usd']:,.2f} "
                f"(상한 ${budget['cap_usd']:,.2f})",
            )
        else:
            res.ok("봇 예산 상한", f"남은 ${budget['remaining_usd']:,.2f}")
        # v1.9.1: 수수료까지 포함해 봇 현금을 넘지 않는지 확인한다(원장 마이너스 방지).
        # v2.4: 결과가 확정되지 않은 **다른 종목** 매수 주문의 잔여 금액도 미리 예약한다.
        fee_rate = db.get_float_setting("fee_rate", 0.0005)
        fee_est = round(amount_usd * max(0.0, float(fee_rate or 0.0)), 4)
        cash = db.finite_or_none(budget.get("cash_usd")) or 0.0
        committed = pending_buy_commitment(broker_name, symbol)
        if amount_usd + fee_est + committed > cash + 1e-6:
            reserved = f" + 미체결 예약 ${committed:,.2f}" if committed else ""
            res.block("봇 현금",
                      f"주문 ${amount_usd:,.2f} + 수수료 ${fee_est:,.2f}{reserved} > "
                      f"봇 현금 ${cash:,.2f}")
        else:
            res.ok("봇 현금", f"주문 후 잔액 ${cash - amount_usd - fee_est - committed:,.2f}")
    else:
        res.ok("봇 예산 상한", "매도는 예산과 무관")

    # 3) 1회 최대 주문 한도
    if amount_usd > limits["max_order_usd"] + 1e-6:
        res.block("1회 최대 주문 한도(달러)", f"${amount_usd:,.2f} > ${limits['max_order_usd']:,.2f}")
    elif amount_krw > limits["max_order_krw"] + 1:
        res.block("1회 최대 주문 한도(원화)", f"{amount_krw:,}원 > {limits['max_order_krw']:,.0f}원")
    else:
        res.ok("1회 최대 주문 한도", f"${amount_usd:,.2f} / {amount_krw:,}원")

    # 3-1) 브로커 최소 주문금액(v1.9.2) — 토스 소수점 매수는 $1 미만이면 거절된다.
    #      잔돈을 금액으로 반올림해 보내기 전에 여기서 멈춰야 '거절 주문 로그'가 쌓이지 않는다.
    if broker_name == "TOSS" and side == "BUY" and fractional and amount_usd < 1.0 - 1e-9:
        res.block("최소 주문금액(토스)",
                  f"소수점 매수는 $1.00 이상이어야 합니다(요청 ${amount_usd:,.4f})")

    # 4) 일일 손실 킬스위치 (신규 매수만 차단)
    if limits["kill_switch"]:
        res.block("수동 킬스위치", "사용자가 자동매매를 정지했습니다")
    if side == "BUY":
        daily = daily_loss_status(broker_name, rate=rate, now=now)
        if daily["blocked"]:
            res.block("일일 손실 킬스위치", daily["message"])
        else:
            res.ok("일일 손실 킬스위치", daily["message"])
        if limits["consec_loss_pause"]:
            paused, why = buy_paused(broker_name, now)
            if paused:
                res.block("연속 손실 자동 휴식", why)
            else:
                res.ok("연속 손실 자동 휴식", why)
    else:
        res.ok("일일 손실 킬스위치", "매도는 허용")

    # 5) 미국 정규장 시간
    mkt = market_status_text(now)
    if ignore_market_hours:
        res.ok("미국 정규장 시간", f"{mkt['state']} — 테스트용 강제 허용")
    elif mkt["is_open"]:
        res.ok("미국 정규장 시간", f"운영 중 ({mkt['dst']}, KST {mkt['kst_window']})")
    else:
        res.block("미국 정규장 시간", f"정규장 아님 ({mkt['state']}, KST {mkt['kst_window']})")

    # 6) 봇 보유분만 매도 (이중 가드)
    if side == "SELL":
        held = bot_managed_qty(broker_name, symbol) if bot_qty is None else float(bot_qty)
        if held <= db.EPS:
            res.block(
                "봇 보유분만 매도",
                f"{symbol} 봇 매수 기록 0주 — 계좌에 보유 중이어도 봇은 매도할 수 없습니다",
            )
        elif qty > held + 1e-6:
            res.block("봇 보유분만 매도", f"요청 {qty:g}주 > 봇 보유 {held:g}주")
        else:
            res.ok("봇 보유분만 매도", f"봇 보유 {held:g}주 이내")
    else:
        res.ok("봇 보유분만 매도", "매수")

    # 7) 동일 종목 중복 주문
    dup_min = limits["duplicate_minutes"]
    recent = db.get_trades(limit=200, broker=broker_name)
    cutoff = (as_aware(now) - timedelta(minutes=dup_min)).astimezone(LOCAL_TZ).replace(tzinfo=None)
    duplicate = None
    for t in recent:
        if (t["ticker"] or "").upper() != str(symbol).upper() or t["action"] != side:
            continue
        if (t.get("status") or "FILLED") in ("BLOCKED", "ERROR"):
            continue  # 차단/오류 기록은 중복 주문 판정에서 제외
        try:
            ts = datetime.strptime(t["timestamp"], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            continue
        if ts >= cutoff:
            duplicate = t["timestamp"]
            break
    if duplicate:
        res.block("중복 주문 방지",
                  f"{symbol} {side} 주문이 {dup_min:g}분 이내({duplicate})에 이미 체결됨")
    else:
        res.ok("중복 주문 방지", f"{dup_min:g}분 내 동일 주문 없음")

    # 8) 소수점 주문 가능 시간대
    if fractional:
        if broker_name == "PAPER":
            res.ok("소수점 주문 시간대", "모의 모드 — 시간 제약 없음")
        elif broker_name == "TOSS":
            if is_fractional_window(now) or ignore_market_hours:
                res.ok("소수점 주문 시간대", f"접수 가능 (KST {mkt['fractional_kst_window']})")
            else:
                res.block(
                    "소수점 주문 시간대",
                    f"토스 소수점/금액 주문은 정규장 개장~마감 1시간 전까지만 접수됩니다 "
                    f"(KST {mkt['fractional_kst_window']})",
                )
        elif broker_name == "KIS":
            res.block("소수점 주문 시간대", "한국투자증권은 소수점 주문 미지원(1주 정수 단위)")

    # 9~11) v1.2 진입 가드 — 매수에만 적용(청산을 막으면 손실이 커진다)
    if side == "BUY" and entry and quote is not None:
        for rule, ok, why in entry_guards(quote, now=now, limits=limits):
            if ok:
                res.ok(rule, why)
            else:
                res.block(rule, why)

    # 12) v1.4 시장 레짐 억제(설정 시) — 약세장 신규 매수 전면 차단
    if side == "BUY" and entry and regime and not regime.get("allow_entries", True):
        res.block("시장 레짐 방어", f"{regime.get('reason', '약세 레짐')} — 신규 매수 억제")

    # 13) v1.5 미확정 주문 차단 — 결과 불명 주문이 있으면 같은 종목 재주문 금지
    ok_unresolved, why_unresolved = unresolved_order_guard(broker_name, symbol, side)
    if ok_unresolved:
        res.ok("미확정 주문 차단", why_unresolved)
    else:
        res.block("미확정 주문 차단", why_unresolved)

    if not res.allowed:
        db.log_safety_event("BLOCK", "주문 차단", res.reason_text, broker_name)
    return res


def daily_loss_status(broker, rate=None, now=None):
    """당일 시작 자산 대비 손실률. -daily_loss_pct 이하면 신규 매수 차단."""
    rate = float(rate or db.get_float_setting("usd_krw_rate", db.DEFAULT_EXCHANGE_RATE))
    ledger = db.get_ledger(broker)
    summary = db.get_portfolio_summary(broker, rate=rate)
    equity = summary["total_equity_usd"]
    # 일일 기준 자산은 DB 관례대로 로컬(KST) 날짜로 묶는다 — now 는 장 시간 판정에만 쓴다.
    today = db.today_str()
    start_equity = float(ledger.get("day_start_equity_usd") or 0.0)
    if not math.isfinite(start_equity) or start_equity < 0:
        start_equity = 0.0
    if not math.isfinite(float(equity or 0.0)):
        # 평가액이 깨졌으면(원장 오염) 손실률을 만들지 않고 차단하지 않는다.
        equity = start_equity
    if not start_equity or ledger.get("day_start_date") != today:
        # 당일 기준 자산이 없으면 지금 자산을 기준으로 고정한다.
        db.set_day_start_equity(broker, equity, today)
        start_equity = equity
    limit_pct = db.get_float_setting("daily_loss_pct", DEFAULT_DAILY_LOSS_PCT)
    change_pct = ((equity - start_equity) / start_equity * 100) if start_equity else 0.0
    blocked = change_pct <= -abs(limit_pct)
    msg = (
        f"오늘 {change_pct:+.2f}% (기준 ${start_equity:,.2f} → 현재 ${equity:,.2f}, "
        f"한도 -{abs(limit_pct):.1f}%)"
    )
    if blocked:
        msg += " — 신규 매수 차단"
    return {
        "blocked": blocked,
        "change_pct": round(change_pct, 2),
        "start_equity_usd": round(start_equity, 2),
        "equity_usd": round(equity, 2),
        "limit_pct": limit_pct,
        "message": msg,
    }


def safety_snapshot(broker="PAPER", now=None):
    """대시보드 표시용 안전 상태 요약."""
    limits = get_limits()
    mkt = market_status_text(now)
    daily = daily_loss_status(broker, now=now)
    paused, pause_reason = buy_paused(broker, now)
    risk = db.get_risk_state(broker)
    return {
        "unlocked": is_live_unlocked(broker),
        "force_dry_run": limits["force_dry_run"],
        "kill_switch": limits["kill_switch"],
        "limits": limits,
        "market": mkt,
        "daily": daily,
        "budget": bot_budget_remaining_usd(broker),
        "paused": paused,
        "pause_reason": pause_reason,
        "consecutive_losses": int(risk.get("consecutive_losses") or 0),
    }


if __name__ == "__main__":
    import json

    print(json.dumps(safety_snapshot("PAPER"), ensure_ascii=False, indent=2, default=str))
