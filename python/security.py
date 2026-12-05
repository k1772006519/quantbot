"""
비밀값 마스킹 가드 (v1.8)
------------------------
API Secret / App Key / 클라우드 통합키(OpenRouter·Groq)·토큰이 로그 파일,
decision_logs, ai_reflections, CSV 내보내기, 오류 트레이스백에 평문으로 남지 않게 한다.

설계 원칙:
- **알려진 키 값**을 우선 지운다(설정에 저장된 실제 값과 정확히 일치하는 문자열).
- 그다음 **모양**으로 지운다(sk-…, gsk_…, 긴 영숫자 토큰, Bearer 헤더, JSON 의 key/secret 필드).
- 마스킹은 절대 예외를 던지지 않는다(로그가 매매를 막으면 안 된다).
- 화면 표시용 mask_secret(뒤 4자리만)과 달리, 로그에는 **식별 가능한 조각도 남기지 않는다**.
"""

import html
import re
import time

# 설정 읽기 캐시 — 로그 한 줄마다 DB 를 읽지 않도록 60초 캐시한다.
_CACHE = {"at": 0.0, "values": []}
_CACHE_TTL = 60.0

# 설정 키 이름 → 사람이 읽는 이름
SECRET_SETTING_KEYS = (
    "kis_appkey", "kis_appsecret", "toss_client_id", "toss_client_secret",
    "cloud_api_key", "toss_token", "kis_token_paper", "kis_token_real",
    "naver_app_password",
)

MASK = "***"
_MIN_SECRET_LEN = 6      # 이보다 짧은 값은 우연 일치 위험이 커서 값 기반 마스킹을 하지 않는다

# 모양 기반 패턴 (순서 중요: 더 구체적인 것 먼저)
PATTERNS = (
    # Authorization: Bearer xxx / Bearer xxx
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"), r"\1" + MASK),
    # OpenRouter / OpenAI 스타일
    (re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}"), "sk-" + MASK),
    # Groq
    (re.compile(r"\bgsk_[A-Za-z0-9._\-]{8,}"), "gsk_" + MASK),
    # JSON/쿼리 형태의 key·secret·token·password 필드
    (re.compile(r"(?i)([\"']?(?:\bkey|api[_-]?key|app[_-]?key|app[_-]?secret|client[_-]?secret|"
                r"access[_-]?token|refresh[_-]?token|secret|password|authorization)[\"']?\s*[:=]\s*)"
                r"[\"']?([^\s\"',}&]{6,})[\"']?"), r"\1" + MASK),
    # 쿼리스트링 형태 (?key=...&secret=...)
    (re.compile(r"(?i)([?&](?:key|secret|token|apikey)=)[^\s&]{6,}"), r"\1" + MASK),
)


def known_secrets(settings=None):
    """설정에 저장된 비밀값 목록(길이 6 이상만). settings 미지정 시 DB 설정을 읽는다."""
    cacheable = settings is None
    if cacheable and (time.time() - _CACHE["at"]) < _CACHE_TTL and _CACHE["values"]:
        return list(_CACHE["values"])
    if settings is None:
        try:
            import database as db

            settings = {k: db.get_setting(k, "") for k in SECRET_SETTING_KEYS}
        except Exception:
            settings = {}
    out = []
    for value in (settings or {}).values():
        text = str(value or "").strip()
        if len(text) >= _MIN_SECRET_LEN:
            out.append(text)
    # 긴 값부터 지워야 부분 문자열이 남지 않는다
    out = sorted(set(out), key=len, reverse=True)
    if cacheable:
        _CACHE["at"] = time.time()
        _CACHE["values"] = list(out)
    return out


def clear_cache():
    """테스트·설정 저장 직후 캐시를 비운다."""
    _CACHE["at"] = 0.0
    _CACHE["values"] = []


def mask_text(text, settings=None, extra_secrets=None):
    """문자열에서 비밀값을 지운다. 입력이 문자열이 아니면 그대로 돌려준다."""
    if text is None:
        return text
    if not isinstance(text, str):
        try:
            text = str(text)
        except Exception:
            return text
    out = text
    try:
        for secret in list(known_secrets(settings)) + list(extra_secrets or []):
            if secret and len(secret) >= _MIN_SECRET_LEN and secret in out:
                out = out.replace(secret, MASK)
        for pattern, repl in PATTERNS:
            out = pattern.sub(repl, out)
    except Exception:
        return text if out == text else out
    return out


def mask_mapping(row, fields=None, settings=None):
    """dict/행 하나에서 문자열 필드를 마스킹한 새 dict 를 돌려준다(원본 불변)."""
    if row is None:
        return row
    try:
        items = dict(row)
    except Exception:
        return row
    out = {}
    for key, value in items.items():
        if fields is not None and key not in fields:
            out[key] = value
        else:
            out[key] = mask_text(value, settings) if isinstance(value, str) else value
    return out


def mask_rows(rows, fields=None, settings=None):
    """행 목록을 마스킹한다(CSV 내보내기 직전 사용)."""
    return [mask_mapping(r, fields=fields, settings=settings) for r in (rows or [])]


def escape_html(value):
    """외부 문자열을 HTML 에 넣기 전에 이스케이프한다(v2.3 · XSS 방지).

    공급자 이름·오류 문구처럼 신뢰할 수 없는 값이 `unsafe_allow_html=True` 로 그려질 때
    태그·속성이 그대로 살아나지 않게 한다. None 은 빈 문자열로 본다.
    """
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def contains_secret(text, settings=None):
    """문자열에 알려진 비밀값/비밀 패턴이 남아 있는지(테스트·점검용)."""
    if text is None:
        return False
    text = str(text)
    for secret in known_secrets(settings):
        if secret in text:
            return True
    for pattern, _repl in PATTERNS:
        if pattern.search(text):
            return True
    return False
