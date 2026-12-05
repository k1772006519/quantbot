"""대시보드 HTML 조각 (v2.3)
================================
`st.markdown(..., unsafe_allow_html=True)` 로 그리는 카드처럼 **문자열을 직접 만드는**
화면 조각을 한 곳에 모은다.

왜 분리했나 (ECC security.md · XSS prevention):
    공급자 이름·응답 지연·오류 문구는 외부(LLM API·브로커)에서 오는 값이다.
    이 값을 f-string 으로 HTML 에 그대로 끼워 넣으면, 응답 본문에 태그가 섞였을 때
    화면이 그대로 렌더한다. 여기서는 신뢰할 수 없는 값만 `escape_html` 로 감싼다.
    (레이아웃을 만드는 우리 쪽 마크업은 그대로 둔다.)
"""

from security import escape_html


def ai_card_html(ai):
    """AI 엔진 상태 카드 한 장. ai 는 active_model·provider·latency·status·remaining_quota."""
    ai = dict(ai or {})
    model = escape_html(ai.get("active_model"))
    provider = escape_html(ai.get("provider"))
    latency = escape_html(ai.get("latency"))
    status = escape_html(ai.get("status"))
    quota = escape_html(ai.get("remaining_quota"))
    return f"""
        <div class="card">
          <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px;">
            <div>
              <div class="muted">현재 활성 AI 엔진</div>
              <div style="font-size:1.1rem;font-weight:700;color:#fff;">{model}</div>
              <div class="muted">제공: {provider} · 응답 {latency} · {status}</div>
            </div>
            <div style="text-align:right;">
              <div class="muted">남은 사용량 / 크레딧</div>
              <div style="font-size:1.05rem;font-weight:700;color:#58a6ff;">{quota}</div>
              <div class="muted">LLM 실패 시 룰베이스로 자동 폴백</div>
            </div>
          </div>
        </div>
        """
