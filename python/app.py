"""
AI 미국주식 퀀트 봇 — Streamlit 대시보드 (100% 한국어) · v1.3
탭1 운용 대시보드 / 탭2 의사결정 로그 / 탭3 증권사 연동·안전장치 /
탭4 백테스트 / 탭5 시스템 자가진단 / 탭6 AI·시스템 설정
"""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime


# ---------------------------------------------------------------------------
# v2.2 — 자동매매 시작/정지 (첫 화면 버튼)
#   3-자동매매_백그라운드_시작.bat 과 같은 일을 화면에서 한 번에 한다.
#   실전 주문은 여전히 '실전 잠금 해제 + 미국 정규장'일 때만 나간다(안전장치 그대로).
# ---------------------------------------------------------------------------
def daemon_pid():
    """살아 있는 봇 프로세스의 PID. 없으면 None."""
    try:
        path = db.daemon_lock_path()
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            raw = (f.read() or "").strip()
        if not raw:
            return None
        try:
            data = json.loads(raw)
            pid = int(data.get("pid") or 0) if isinstance(data, dict) else 0
        except ValueError:
            pid = int(raw.split()[0])
        return pid if pid > 0 and db.process_alive(pid) else None
    except (OSError, ValueError, IndexError):
        return None


def start_daemon(interval=15):
    """백그라운드 봇(bot_runner.py)을 이 창과 분리해 실행한다."""
    pid = daemon_pid()
    if pid:
        return False, f"이미 실행 중입니다(PID {pid})."
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_runner.py")
    if not os.path.exists(script):
        return False, "bot_runner.py 를 찾지 못했습니다(압축을 모두 풀었는지 확인)."
    log_path = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "bot_runner.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    try:
        with open(log_path, "ab") as fh:
            if os.name == "nt":
                flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                         | getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
                proc = subprocess.Popen([sys.executable, script, "--interval", str(interval)],
                                        cwd=os.path.dirname(script), stdout=fh, stderr=fh,
                                        stdin=subprocess.DEVNULL, creationflags=flags,
                                        close_fds=True)
            else:
                proc = subprocess.Popen([sys.executable, script, "--interval", str(interval)],
                                        cwd=os.path.dirname(script), stdout=fh, stderr=fh,
                                        stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        return False, f"봇을 시작하지 못했습니다: {exc}"
    time.sleep(1.2)
    if proc.poll() is not None:
        return False, (f"봇이 바로 종료되었습니다(코드 {proc.returncode}). "
                       f"로그를 확인해 주세요: {log_path}")
    try:                       # 종료할 때 wait() 로 회수(좀비)하기 위해 기억해 둔다
        st.session_state["_daemon_proc"] = proc
    except Exception:
        pass
    return True, f"자동매매를 시작했습니다(PID {proc.pid} · {interval}분마다 판단)."


def known_daemon_proc(pid):
    """이 화면 세션에서 직접 띄운 봇 프로세스 핸들(있으면)."""
    try:
        proc = st.session_state.get("_daemon_proc")
    except Exception:
        return None
    return proc if proc is not None and getattr(proc, "pid", None) == pid else None


def stop_daemon():
    """실행 중인 봇을 멈춘다. 락 파일도 정리한다."""
    pid = daemon_pid()
    if not pid:
        try:
            db.remove_with_retry(db.daemon_lock_path())
        except OSError:
            pass
        return False, "실행 중인 봇을 찾지 못했습니다(이미 정지 상태)."
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, text=True, timeout=15)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception as exc:      # noqa: BLE001 — 사용자에게 이유를 보여 준다
        return False, f"봇을 멈추지 못했습니다: {exc}"
    # 봇은 종료 신호를 받고 진행 중인 사이클을 마무리한 뒤 스스로 락을 정리하며 끝난다.
    # ① 우리가 띄운 프로세스면 wait() 로 회수(좀비 방지)하고
    # ② 아니면 PID 생존을 몇 초 기다린다 — 안 기다리면 멀쩡히 멈춘 것을 실패로 보여 줬다.
    proc = known_daemon_proc(pid)
    if proc is not None:
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
    for _ in range(100):                      # 최대 10초
        if not db.process_alive(pid):
            break
        time.sleep(0.1)
    if db.process_alive(pid):
        try:                                  # 그래도 살아 있으면 강제 종료
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                               capture_output=True, text=True, timeout=15)
            else:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        for _ in range(30):
            if not db.process_alive(pid):
                break
            time.sleep(0.1)
    if db.process_alive(pid):
        return False, f"PID {pid} 가 아직 살아 있습니다. 작업 관리자에서 python 을 끝내 주세요."
    try:
        db.remove_with_retry(db.daemon_lock_path())
    except OSError:
        pass
    return True, "자동매매를 멈췄습니다."


def one_line_judgement(position, log=None):
    """보유 종목 하나에 대한 '오늘의 한 줄 판단' — 금융 용어 없이."""
    try:
        cur = float(position["current_price"] or position["avg_price"] or 0)
        avg = float(position["avg_price"] or 0)
        stop = float(position.get("stop_price") or 0)
    except (TypeError, ValueError, KeyError):
        return "가격 정보가 없어 판단을 보류합니다."
    pnl = ((cur - avg) / avg * 100) if avg else 0.0
    reason = ((log or {}).get("reason") or "").strip()
    if stop > 0 and cur <= stop:
        return f"팔아야 합니다 — 스탑가 ${stop:,.2f} 에 닿았습니다"
    if pnl <= -3:
        return f"손실 {pnl:+.1f}% — 스탑가까지만 버티는 중" + (f" · {reason}" if reason else "")
    if pnl >= 5:
        return f"이익 {pnl:+.1f}% — 고점에서 밀리면 봇이 자동으로 팝니다"
    if reason:
        return f"보유 유지 · {reason}"
    return f"보유 유지 — 수익률 {pnl:+.1f}%, 지금은 팔 이유가 없습니다"


import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

import backtester
import database as db
import dca_metrics
import diagnostics
import engine
import live_status
import preflight
import safety
import security
import trading_loop
import ui_html
import ai_agent
from ai_agent import (
    analyze_news_sentiment,
    get_ai_system_status,
    get_llm_config,
    test_cloud_connection,
    test_local_connection,
)
from brokers import BROKER_LABELS, get_broker
from market_data import fetch_exchange_rate

APP_VERSION = "v2.5"

st.set_page_config(page_title="AI 미국주식 자동매매 대시보드", page_icon="📈", layout="wide")

db.init_db()

# v2.4: 손상된 데이터 파일을 자동 복구했다면 가장 먼저 알린다(예전에는 원인 없이 창이 닫혔다).
_DB_RECOVERY = getattr(db, "LAST_RECOVERY", None)
if _DB_RECOVERY:
    st.warning(
        "🛠️ 데이터 파일이 손상되어 **자동 복구**했습니다 — 새 원장으로 시작하며, "
        f"원본은 `{_DB_RECOVERY.get('backup') or 'data 폴더'}` 로 그대로 보존했습니다 "
        f"({_DB_RECOVERY.get('at', '')}). 이전 매매·입금 기록이 필요하면 그 파일을 보관하세요."
    )


# ---------------------------------------------------------------------------
# v1.9.2 UI 테마 — 라이트 / 다크
# ---------------------------------------------------------------------------
DEFAULT_THEME = "light"
THEME_KEY = "ui_theme"
THEME_LABELS = {"light": "라이트", "dark": "다크"}
THEME_PALETTE = {
    "light": {
        "bg": "#ffffff", "panel": "#f6f8fa", "card": "#f6f8fa", "soft": "#eef2f6",
        "text": "#1f2328", "muted": "#57606a", "border": "#d0d7de", "accent": "#0969da",
        "shadow": "0 1px 2px rgba(27,31,36,0.06)",
        "live_bg": "#ffebe9", "live_fg": "#cf222e",
        "safe_bg": "#dafbe1", "safe_fg": "#1a7f37",
        "warn_bg": "#fff8c5", "warn_fg": "#9a6700",
    },
    "dark": {
        "bg": "#0d1117", "panel": "#010409", "card": "#161b22", "soft": "#21262d",
        "text": "#e6edf3", "muted": "#8b949e", "border": "#30363d", "accent": "#58a6ff",
        "shadow": "0 1px 2px rgba(1,4,9,0.6)",
        "live_bg": "#3d1418", "live_fg": "#ff7b72",
        "safe_bg": "#12261a", "safe_fg": "#3fb950",
        "warn_bg": "#2b2411", "warn_fg": "#d29922",
    },
}

THEME_CSS = """
<style>
  :root {
    --qb-bg: $bg; --qb-panel: $panel; --qb-card: $card; --qb-soft: $soft;
    --qb-text: $text; --qb-muted: $muted; --qb-border: $border; --qb-accent: $accent;
  }
  html, body, .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] {
    background-color: var(--qb-bg) !important; color: var(--qb-text) !important;
  }
  [data-testid="stHeader"], [data-testid="stToolbar"] { background-color: var(--qb-bg) !important; }
  section[data-testid="stSidebar"], [data-testid="stSidebar"] > div,
  [data-testid="stSidebarContent"], [data-testid="stSidebar"] [data-testid="stVerticalBlock"] {
    background-color: var(--qb-panel) !important;
  }
  [data-testid="stSidebar"] * { color: var(--qb-text); }
  h1, h2, h3, h4, h5, h6, p, li, label, dt, dd,
  [data-testid="stMarkdownContainer"] { color: var(--qb-text) !important; }
  [data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] *,
  .stCaption, small { color: var(--qb-muted) !important; }
  a, a:visited { color: var(--qb-accent) !important; }
  hr, [data-testid="stDivider"] { border-color: var(--qb-border) !important; }
  [data-testid="stMetric"] {
    background: var(--qb-card) !important; border: 1px solid var(--qb-border) !important;
    border-radius: 10px; padding: 10px 14px; box-shadow: $shadow;
  }
  [data-testid="stMetricLabel"], [data-testid="stMetricLabel"] * { color: var(--qb-muted) !important; }
  [data-testid="stMetricValue"], [data-testid="stMetricValue"] * { color: var(--qb-text) !important; }
  [data-testid="stExpander"], [data-testid="stExpander"] details {
    background: var(--qb-card) !important; border: 1px solid var(--qb-border) !important;
    border-radius: 10px; box-shadow: $shadow;
  }
  [data-testid="stExpander"] summary, [data-testid="stExpander"] summary * {
    color: var(--qb-text) !important;
  }
  [data-testid="stDataFrame"], [data-testid="stDataFrame"] > div, [data-testid="stTable"] {
    border: 1px solid var(--qb-border) !important; border-radius: 8px;
  }
  .stButton > button, [data-testid="stBaseButton-secondary"], button[kind="secondary"] {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
    border: 1px solid var(--qb-border) !important;
  }
  .stButton > button:hover, [data-testid="stBaseButton-secondary"]:hover {
    border-color: var(--qb-accent) !important; color: var(--qb-accent) !important;
  }
  [data-testid="stBaseButton-primary"], button[kind="primary"] {
    background: var(--qb-accent) !important; color: #ffffff !important;
    border: 1px solid var(--qb-accent) !important;
  }
  [data-testid="stDownloadButton"] button {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
    border: 1px solid var(--qb-border) !important;
  }
  [data-testid="stAlert"], [data-testid="stAlertContainer"] {
    background: var(--qb-soft) !important; border: 1px solid var(--qb-border) !important;
    border-radius: 8px;
  }
  [data-testid="stAlert"] *, [data-testid="stAlertContainer"] * { color: var(--qb-text) !important; }
  button[data-baseweb="tab"] { color: var(--qb-muted) !important; }
  button[data-baseweb="tab"][aria-selected="true"] { color: var(--qb-text) !important; }
  [data-baseweb="tab-highlight"] { background-color: var(--qb-accent) !important; }
  [data-baseweb="tab-border"] { background-color: var(--qb-border) !important; }
  .stTextInput input, .stNumberInput input, .stTextArea textarea,
  div[data-baseweb="select"] > div, [data-testid="stFileUploaderDropzone"] {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
    border-color: var(--qb-border) !important;
  }
  div[data-baseweb="select"] svg { fill: var(--qb-muted) !important; }
  [data-baseweb="popover"], [data-baseweb="popover"] div, [role="listbox"], [role="option"] {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
  }
  [role="option"]:hover, [aria-selected="true"][role="option"] { background: var(--qb-soft) !important; }
  [data-testid="stProgress"] > div > div > div { background: var(--qb-accent) !important; }
  [data-testid="stProgress"] > div > div { background: var(--qb-soft) !important; }
  [data-baseweb="checkbox"] div[role="checkbox"], [data-baseweb="toggle"] div[role="checkbox"] {
    border-color: var(--qb-border) !important;
  }
  [data-baseweb="checkbox"] [aria-checked="true"], [data-baseweb="toggle"] [aria-checked="true"] {
    background-color: var(--qb-accent) !important; border-color: var(--qb-accent) !important;
  }
  [data-baseweb="slider"] [role="slider"] { background-color: var(--qb-accent) !important; }
  [data-testid="stToggle"] label, [data-testid="stCheckbox"] label { color: var(--qb-text) !important; }
  [data-testid="stCode"], pre, code { background: var(--qb-soft) !important; color: var(--qb-text) !important; }
  pre code { background: transparent !important; }
  [data-testid="stJson"], [data-testid="stJson"] * { color: var(--qb-text) !important; }
  .pill {display:inline-block;padding:4px 10px;border-radius:999px;font-size:0.8rem;font-weight:600;}
  .live  {background:$live_bg;color:$live_fg;border:1px solid $live_fg;}
  .safe  {background:$safe_bg;color:$safe_fg;border:1px solid $safe_fg;}
  .warn  {background:$warn_bg;color:$warn_fg;border:1px solid $warn_fg;}
  .card  {background:var(--qb-card);border:1px solid var(--qb-border);border-radius:10px;
          padding:14px 18px;margin-bottom:12px;box-shadow:$shadow;}
  .card h4 {margin:0 0 6px 0;font-size:0.95rem;color:var(--qb-text);}
  .muted {color:var(--qb-muted);font-size:0.82rem;}
  .small {font-size:0.8rem;}
  /* ---- v2.0 다크모드 보완: 폼·입력·드롭다운·표·차트·툴팁까지 전수 ---- */
  [data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] *,
  .stRadio label, .stCheckbox label, .stSelectbox label, .stMultiSelect label,
  [data-testid="stCaptionContainer"] a { color: var(--qb-text) !important; }
  input::placeholder, textarea::placeholder { color: var(--qb-muted) !important; opacity: 1; }
  [data-baseweb="input"], [data-baseweb="base-input"], [data-baseweb="textarea"],
  [data-baseweb="select"] > div, [data-baseweb="select"] div[role="button"] {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
    border-color: var(--qb-border) !important;
  }
  [data-baseweb="tag"] {
    background: var(--qb-soft) !important; color: var(--qb-text) !important;
    border: 1px solid var(--qb-border) !important;
  }
  [data-baseweb="tag"] span { color: var(--qb-text) !important; }
  [role="menu"], [data-baseweb="menu"], [data-baseweb="menu"] li,
  [role="menuitem"], [role="menuitemradio"], [role="menuitemcheckbox"] {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
  }
  [role="menuitem"]:hover, [role="menuitemradio"]:hover { background: var(--qb-soft) !important; }
  [data-testid="stForm"], [data-testid="stForm"] > div { background: transparent !important;
    border-color: var(--qb-border) !important; }
  [data-testid="stNotification"], [data-testid="stToast"], [data-testid="stToast"] *,
  [data-testid="stTooltipContent"], [data-testid="stTooltipContent"] * {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
    border: 1px solid var(--qb-border) !important;
  }
  [data-testid="stSlider"] [data-baseweb="slider"] [role="slider"] {
    background-color: var(--qb-accent) !important;
  }
  [data-testid="stSlider"] [data-baseweb="slider"] > div > div { background-color: var(--qb-soft) !important; }
  [data-testid="stFileUploaderDropzone"] button {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
  }
  [data-testid="stDataFrame"] [role="grid"], [data-testid="stDataFrame"] canvas,
  [data-testid="stTable"] table, [data-testid="stTable"] th, [data-testid="stTable"] td {
    background: var(--qb-card) !important; color: var(--qb-text) !important;
  }
  [data-testid="stTable"] th, [data-testid="stTable"] td { border-color: var(--qb-border) !important; }
  [data-testid="stPlotlyChart"], [data-testid="stPlotlyChart"] .js-plotly-plot,
  [data-testid="stPlotlyChart"] .main-svg { background: transparent !important; }
  [data-testid="stMetricDelta"] svg { fill: currentColor; }
  [data-testid="stSidebar"] [data-testid="stMetric"] { background: var(--qb-card) !important; }
  [data-testid="stSidebar"] hr { border-color: var(--qb-border) !important; }
</style>
"""


def _normalize_theme(value):
    return "dark" if str(value or "").strip().lower() == "dark" else "light"


def current_theme():
    """세션 → DB(settings) 순으로 현재 테마를 정한다. 기본은 라이트."""
    theme = st.session_state.get(THEME_KEY)
    if theme not in THEME_LABELS:
        theme = _normalize_theme(db.get_setting(THEME_KEY, DEFAULT_THEME))
        st.session_state[THEME_KEY] = theme
    return theme


def switch_theme():
    """토글 콜백 — 화면(session_state)과 DB(settings)에 함께 저장해 재시작 후에도 유지."""
    theme = "dark" if st.session_state.get("theme_toggle") else "light"
    st.session_state[THEME_KEY] = theme
    try:
        db.set_setting(THEME_KEY, theme)
    except Exception:
        # 설정 저장 실패가 화면을 막지 않는다(다음 실행에서 다시 시도).
        pass


def theme_css(theme):
    from string import Template

    palette = THEME_PALETTE[_normalize_theme(theme)]
    return Template(THEME_CSS).safe_substitute(palette)


def plotly_template():
    return "plotly_dark" if current_theme() == "dark" else "plotly_white"


THEME = current_theme()
# v2.0 버그수정: PLOTLY_TEMPLATE 가 정의되지 않아 자산곡선·차트 렌더에서 NameError 가 났다.
PLOTLY_TEMPLATE = plotly_template()
st.markdown(theme_css(THEME), unsafe_allow_html=True)
st.session_state.setdefault("theme_toggle", THEME == "dark")


# ---------------------------------------------------------------------------
# 공통 유틸
# ---------------------------------------------------------------------------
@st.cache_data(ttl=60, show_spinner=False)
def cached_rate():
    data = fetch_exchange_rate()
    db.set_setting("usd_krw_rate", round(float(data["rate"]), 2))
    return data


@st.cache_data(ttl=30, show_spinner=False)
def cached_ai_status():
    return get_ai_system_status()


def _ver_tuple():
    try:
        parts = [int(x) for x in st.__version__.split(".")[:2]]
        return tuple(parts)
    except Exception:
        return (1, 30)


# Streamlit 1.44+ 는 width="stretch", 그 이전은 use_container_width 를 쓴다.
FW = {"width": "stretch"} if _ver_tuple() >= (1, 44) else {"use_container_width": True}


def money_usd(v):
    return f"${v:,.2f}"


def money_krw(v):
    return f"{int(v):,}원"


def clear_cache():
    cached_rate.clear()
    cached_ai_status.clear()
    cached_vix_state.clear()
    cached_groups.clear()


def broker_mode():
    return (db.get_setting("broker_mode", "PAPER") or "PAPER").upper()


def status_pill(unlocked, broker_name, force_dry):
    if broker_name == "PAPER":
        return "🟢 모의투자 (내장 시뮬레이터)"
    if unlocked and not force_dry:
        return "🔴 실거래 활성 — 실제 주문이 전송됩니다"
    return "🟡 실전 잠금 (드라이런 · 주문 미전송)"


@st.cache_data(ttl=300, show_spinner=False)
def cached_vix_state(mode, ma, mult, level):
    """대시보드 표시용 VIX 상태(5분 캐시) — 매 렌더마다 네트워크를 때리지 않는다."""
    limits = dict(safety.get_limits())
    limits.update({"vix_filter": mode, "vix_ma": ma, "vix_spike_mult": mult,
                   "vix_abs_level": level})
    return engine.get_vix_state(limits)


@st.cache_data(ttl=300, show_spinner=False)
def cached_groups(symbols, cluster, threshold, lookback):
    limits = dict(safety.get_limits())
    limits.update({"corr_cluster": cluster, "corr_threshold": threshold,
                   "corr_lookback": lookback})
    return engine.get_concentration_groups(list(symbols), limits)


def csv_bytes(df):
    """CSV 내보내기 — 한글은 항상 utf-8-sig(BOM, 윈도우 엑셀 호환).

    v1.8: 문자열 칸의 API 키·토큰을 저장 직전에 마스킹한다.
    """
    safe = df
    try:
        safe = df.copy()
        for col in safe.columns:
            series = safe[col]
            is_text = (series.dtype == object or str(series.dtype) in ("string", "str")
                       or pd.api.types.is_string_dtype(series))
            if is_text:
                safe[col] = series.map(
                    lambda v: security.mask_text(v) if isinstance(v, str) else v)
    except Exception:
        safe = df
    return safe.to_csv(index=False).encode("utf-8-sig")


def safe_len(value):
    return len(value) if value else 0


ex_data = cached_rate()
RATE = float(ex_data.get("rate") or db.DEFAULT_EXCHANGE_RATE)
RATE_CHG = float(ex_data.get("change_pct") or 0.0)
# v2.2: 환율이 실시간인지 캐시/기본값인지 화면에 정직하게 표시한다.
RATE_STALE = bool(ex_data.get("stale"))
RATE_SOURCE = str(ex_data.get("source") or "")
RATE_AGE_MIN = ex_data.get("age_min")
if not RATE_STALE:
    RATE_NOTE = "실시간(Yahoo)"
elif RATE_SOURCE == "CACHED" and RATE_AGE_MIN is not None:
    RATE_NOTE = f"캐시 {float(RATE_AGE_MIN):,.0f}분 전 값"
else:
    RATE_NOTE = "기본값(연결 실패 — 실제 환율과 다를 수 있음)"

# ---------------------------------------------------------------------------
# 사이드바
# ---------------------------------------------------------------------------
BROKER = broker_mode()
SNAP = safety.safety_snapshot(BROKER)
SUMMARY = db.get_portfolio_summary(BROKER, RATE)

with st.sidebar:
    st.title("🤖 AI 미국주식 퀀트")
    st.caption(f"{APP_VERSION} · 휩쏘 억제 전략 + 방어 가드 + 정직한 백테스트 + AI 자가개선 연습장")

    # v1.9.2: 화면 테마 전환(라이트 ↔ 다크). 선택은 session_state + settings(ui_theme)에 저장된다.
    st.toggle("🌙 다크 모드", key="theme_toggle", on_change=switch_theme,
              help="밝은 화면(라이트)과 어두운 화면(다크)을 바꿉니다. 선택은 저장되어 다시 열어도 유지됩니다.")
    st.caption(f"🎚️ 운용 성향: **{safety.RISK_PROFILES[safety.get_risk_profile()]['label']}**")

    st.markdown("---")
    st.markdown("**🧭 현재 브로커 모드**")
    st.markdown(f"### {BROKER_LABELS.get(BROKER, BROKER)}")
    pill_cls = ("safe" if BROKER == "PAPER"
                else ("live" if SNAP["unlocked"] and not SNAP["force_dry_run"] else "warn"))
    st.markdown(
        f'<span class="pill {pill_cls}">{status_pill(SNAP["unlocked"], BROKER, SNAP["force_dry_run"])}</span>',
        unsafe_allow_html=True,
    )
    if BROKER == "KIS":
        st.caption(f"KIS 서버: {'실전 계좌' if db.get_setting('kis_env', 'paper') == 'real' else '모의투자 계좌'}")
    if BROKER == "TOSS":
        st.caption("토스증권은 모의투자 환경이 없습니다 — 잠금 해제 시 실제 주문이 나갑니다.")

    st.markdown("---")
    st.markdown("**💱 기준 환율**")
    st.markdown(f"### 1달러 = **{RATE:,.1f}원** ({RATE_CHG:+.2f}%)")
    st.caption(f"환율 출처: {RATE_NOTE}")
    if RATE_STALE:
        st.caption("⚠️ 실시간 환율이 아니어서 원화 환산이 실제와 다를 수 있습니다.")
    mkt = SNAP["market"]
    st.caption(f"미국장 {mkt['state']} · {mkt['dst']}")
    st.caption(f"정규장 KST {mkt['kst_window'].replace('~', '-')} · "
               f"소수점 {mkt['fractional_kst_window'].replace('~', '-')}")

    st.markdown("---")
    st.markdown("**💰 봇 전용 예산**")
    budget = SNAP["budget"]
    st.progress(min(1.0, budget["deployed_pct"] / 100.0))
    st.caption(
        f"상한 {money_krw(budget['cap_usd'] * RATE)} (${budget['cap_usd']:,.2f}) · "
        f"투입 {money_krw(budget['used_usd'] * RATE)} · 남음 ${budget['remaining_usd']:,.2f}"
    )

    st.markdown("---")
    with st.expander("🛡️ 전략 · 방어 가드 (고급)", expanded=False):
        lim = SNAP["limits"]
        if engine.strategy_version() in ("v1.3", "v1.4", "v2.0", "v2.1"):
            p13 = engine.get_params()
            st.caption(f"전략 {engine.strategy_version()} · EMA{p13['v13_ema_fast']}>{p13['v13_ema_slow']} + SMA{p13['v13_confirm_ma']} 확인")
            st.caption(f"청산 ATR×{p13['v13_atr_mult']:g} 샹들리에 스탑 (고정 익절 없음)")
            if engine.strategy_version() in ("v1.4", "v2.0", "v2.1"):
                st.caption(f"사이징 리스크 {p13['v14_risk_per_trade_pct']:g}%/종목 · 열 상한 {p13['v14_heat_pct']:g}%")
                if lim["regime_defensive"]:
                    st.caption(f"레짐 방어 ON · SPY<SMA{lim['regime_period']} 이면 트레일 "
                               f"{lim['regime_trail_mult']:g}×ATR (신규매수 억제 "
                               f"{'ON' if lim['regime_block_entries'] else 'OFF'})")
            if engine.strategy_version() in ("v2.0", "v2.1"):
                st.caption(f"v2.0 휩쏘 억제 · 최소 보유 {p13.get('v20_min_hold_days', 5)}일 "
                           "(진입 직후 스탑·추세청산 유예)")
            if engine.strategy_version() == "v2.1":
                st.caption(f"v2.1 방어 믹스 · BEAR 과매도(RSI14 ≤ {p13['v21_oversold_rsi']:g}) "
                           f"분할매수 {p13['v21_dip_size_mult'] * 100:g}% · 방어 ETF TLT/GLD")
        else:
            st.caption(f"전략 v1.2 · 손절 -{abs(engine.STOP_LOSS_PCT) * 100:.1f}% / 익절 +{engine.TAKE_PROFIT_PCT * 100:.1f}%")
            st.caption(f"트레일링 {'ON' if lim['trailing_stop'] else 'OFF'} "
                       f"(-{lim['trailing_stop_pct']:.1f}% / 고점+{lim['trailing_activate_pct']:.1f}%부터)")
        st.caption(f"RSI 가드 {'ON' if lim['rsi_guard'] else 'OFF'} (> {lim['rsi_overbought']:.0f} 매수금지)")
        st.caption(f"갭 가드 {'ON' if lim['gap_guard'] else 'OFF'} (±{lim['max_gap_pct']:.1f}% 추격금지)")
        st.caption(f"연속 손실 {SNAP['consecutive_losses']}회"
                   + (" · ⏸ 신규매수 중지" if SNAP["paused"] else ""))

    st.markdown("---")
    with st.expander("🧪 수동 점검 · 1회 실행 (고급)", expanded=False):
        if st.button("🔍 1회 점검(주문 없이 판단만)", **FW):
            with st.spinner("시세 갱신 및 신호 판정 중..."):
                try:
                    st.session_state["quick_check"] = engine.quick_check(BROKER)
                except Exception as exc:
                    st.error(f"점검 실패: {exc}")
        if st.button("⚡ 매매 사이클 1회 실행", **FW):
            with st.spinner("안전장치 검사 후 사이클 실행 중..."):
                try:
                    st.session_state["cycle_result"] = engine.run_trading_cycle(BROKER)
                    st.success("사이클 완료")
                    clear_cache()
                    st.rerun()
                except Exception as exc:
                    st.error(f"사이클 실행 실패: {exc}")
    st.caption(f"🕒 {datetime.now():%Y-%m-%d %H:%M:%S} KST")

# ---------------------------------------------------------------------------
# 탭
# ---------------------------------------------------------------------------
tab_dash, tab_log, tab_broker, tab_back, tab_diag, tab_settings = st.tabs([
    "📊 실시간 운용 대시보드",
    "📜 의사결정 로그",
    "🏦 증권사 연동 · 안전장치",
    "🧪 백테스트",
    "🩺 시스템 자가진단",
    "⚙️ AI · 시스템 설정",
])

# ===========================================================================
# 탭 1 — 운용 대시보드
# ===========================================================================
with tab_dash:

    # ===================================================================
    # v2.2 UX 간결화 — 첫 화면은 '핵심 4가지'만 보여 준다
    #   ① 한 줄 상태 + 큰 자동매매 시작/정지   ② 자산 요약 카드 3개
    #   ③ 보유 종목 + AI 오늘의 한 줄 판단     ④ 수익 그래프(아래 적립 곡선)
    #   나머지 지표·로그·진단·CSV 는 모두 아래 '자세히' 칸으로 접었다.
    # ===================================================================
    _live = live_status.snapshot()
    _bot_on = bool(_live.get("alive")) or bool(db.daemon_running())
    if BROKER == "PAPER":
        _mode_icon, _mode_txt = "🧪", "모의투자 — 내장 시뮬레이터 (실제 주문 없음)"
    elif SNAP["unlocked"] and not SNAP["force_dry_run"]:
        _mode_icon, _mode_txt = "🔴", "실전 — 실제 주문이 나갑니다"
    else:
        _mode_icon, _mode_txt = "🟡", "실전 계좌 · 격리 중 — 드라이런(주문 미전송)"

    _st1, _st2 = st.columns([3, 2])
    with _st1:
        st.markdown(f"#### {_mode_icon} {_mode_txt}")
        _pid_txt = f" · PID {_live.get('pid')}" if (_bot_on and _live.get("pid")) else ""
        st.caption(f"자동매매 **{'🟢 실행 중' if _bot_on else '⚪ 정지'}**{_pid_txt}"
                   f" · 미국장 {SNAP['market']['state']}")
    with _st2:
        if _bot_on:
            if st.button("⏹  자동매매 정지", key="bot_stop_btn", type="secondary", **FW):
                _ok, _msg = stop_daemon()
                if _ok:
                    clear_cache()
                    st.rerun()
                else:
                    st.error(_msg)
        else:
            if st.button("▶  자동매매 시작", key="bot_start_btn", type="primary", **FW):
                _ok, _msg = start_daemon()
                if _ok:
                    clear_cache()
                    st.rerun()
                else:
                    st.error(_msg)
    if SNAP["paused"]:
        st.warning(f"⏸ 연속 손실 자동 휴식 중 — {SNAP['pause_reason']}")
    st.caption("'자동매매 시작'은 3-자동매매_백그라운드_시작.bat 과 같은 동작입니다. "
               "실전 주문은 '실전 잠금 해제' + 미국 정규장일 때만 나갑니다.")

    _eq = SUMMARY["total_equity_usd"] or 0.0
    try:
        _today = (db.get_latest_snapshot(BROKER) or {}).get("daily_return_pct")
    except Exception:
        _today = None
    _m1, _m2, _m3 = st.columns(3)
    with _m1:
        st.metric("총 자산", money_krw(SUMMARY["total_equity_krw"]),
                  f"누적 {SUMMARY['cumulative_return_pct']:+.2f}%")
        st.caption(f"{money_usd(_eq)} · 주식 {money_krw(SUMMARY['stock_value_krw'])}")
    with _m2:
        st.metric("현금 (살 수 있는 돈)", money_krw(SUMMARY["cash_krw"]),
                  f"비중 {(SUMMARY['cash_usd'] / _eq * 100) if _eq else 0:.0f}%",
                  delta_color="off")
        st.caption(f"{money_usd(SUMMARY['cash_usd'])} · "
                   f"봇 예산 상한 {money_krw(SUMMARY['budget_cap_krw'])}")
    with _m3:
        st.metric("오늘 수익률", f"{_today:+.2f}%" if _today is not None else "—",
                  f"누적 {SUMMARY['cumulative_return_pct']:+.2f}%", delta_color="off")
        st.caption(f"평가손익 {money_usd(SUMMARY['unrealized_pnl_usd'])} · "
                   f"실현 {money_usd(SUMMARY['realized_net_usd'])}")

    st.markdown("---")
    st.subheader("💼 보유 종목 · AI 오늘의 한 줄 판단")
    _positions = db.get_positions(broker=BROKER, source="BOT")
    try:
        _logs_all = db.get_decision_logs(limit=80)
    except Exception:
        _logs_all = []
    _latest = {}
    for _lg in _logs_all:                      # 최신이 먼저 오므로 첫 값만 쓴다
        _latest.setdefault((_lg.get("symbol") or "").upper(), _lg)
    if _positions:
        _rows = []
        for _p in _positions[:8]:
            _cur = _p["current_price"] or _p["avg_price"]
            _pnl = ((_cur - _p["avg_price"]) / _p["avg_price"] * 100) if _p["avg_price"] else 0.0
            _rows.append({
                "종목": _p["ticker"],
                "평가액": money_krw(_p["shares"] * _cur * RATE),
                "수익률": f"{_pnl:+.1f}%",
                "오늘의 판단": one_line_judgement(_p, _latest.get((_p["ticker"] or "").upper())),
            })
        st.dataframe(pd.DataFrame(_rows), **FW, hide_index=True)
    else:
        st.info("지금은 보유 종목이 없습니다 — 전액 현금으로 기다리는 중입니다. "
                "'자동매매 시작'을 누르면 조건을 통과한 종목을 봇이 스스로 삽니다.")
    _held = {(_p["ticker"] or "").upper() for _p in _positions}
    _skips = [(s, (l.get("reason") or "조건 미충족"))
              for s, l in _latest.items()
              if s and s not in _held and (l.get("decision") or "").upper() == "SKIPPED"]
    if _skips:
        st.caption("👀 오늘 사지 않은 이유: " + " · ".join(f"{s}({r})" for s, r in _skips[:3]))
    elif not _latest:
        st.caption("아직 오늘의 판단 기록이 없습니다 — 봇을 시작하면 15분마다 새로 판단합니다.")

    if BROKER != "PAPER" and SNAP["unlocked"] and not SNAP["force_dry_run"]:
        st.error(
            f"🔴 실거래 활성 상태입니다. {BROKER_LABELS.get(BROKER)} 계좌로 실제 주문이 전송됩니다. "
            "즉시 멈추려면 '증권사 연동 · 안전장치' 탭에서 '실전 잠금'을 OFF로 바꾸세요."
        )
    elif BROKER != "PAPER":
        st.info("🟡 실전 잠금 상태입니다. 봇의 판단과 예상 주문은 기록되지만 실제 주문은 전송되지 않습니다(드라이런).")

    if SNAP["paused"]:
        st.warning(f"⏸ 연속 손실 자동 휴식 중 — {SNAP['pause_reason']}")

    # ===================================================================
    # v2.1 — 적립(DCA) 원금 vs 전략 순수익
    #   매주 5만 원을 넣으면 총자산은 늘지만 그게 번 돈은 아니다.
    #   누적 원금 / 평가자산 / 순수익 / TWR(시간가중)·ROI 를 분리해서 보여 준다.
    # ===================================================================
    st.markdown("---")
    st.subheader("💰 적립(DCA) 원금 vs 전략 순수익")
    _dca_flash = st.session_state.pop("dca_flash", None)
    if _dca_flash:
        st.success(_dca_flash)

    def _record_dca(amount_krw, note):
        """적립 기록 — 예수금·봇 예산을 같은 금액만큼 늘리고 deposits 에 남긴다."""
        total = db.add_deposit(float(amount_krw), RATE, note=note, broker=BROKER)
        st.session_state["dca_flash"] = (
            f"{float(amount_krw):,.0f}원 적립을 기록했습니다 — 누적 원금 {total:,.0f}원. "
            "예수금과 봇 예산이 같은 금액(환율 환산)만큼 늘어납니다.")
        clear_cache()
        st.rerun()

    try:
        DCA = dca_metrics.from_db(BROKER, rate=RATE,
                                 current_equity_usd=SUMMARY["total_equity_usd"],
                                 today=datetime.now().date())
    except Exception as _exc:      # 계산 실패가 화면 전체를 막지 않게
        DCA = None
        st.caption(f"적립 성과를 계산하지 못했습니다: {_exc}")

    if DCA:
        _roi = DCA["roi_pct"]
        _twr = DCA["twr_pct"]
        _pal = THEME_PALETTE[THEME]
        d1, d2, d3, d4 = st.columns(4)
        with d1:
            st.metric("누적 입금 원금", money_krw(DCA["principal_krw"]))
            st.caption(f"${DCA['principal_usd']:,.2f} · 입금 {DCA['deposit_count']}회"
                       + (f" · 첫 입금 {DCA['first_deposit_date']}" if DCA["first_deposit_date"] else ""))
        with d2:
            st.metric("현재 평가자산", money_krw(DCA["total_assets_krw"]))
            st.caption(f"${DCA['total_assets_usd']:,.2f} · 기준 환율 {DCA['rate']:,.1f}원")
        with d3:
            st.metric("전략 순수익", money_krw(DCA["net_profit_krw"]),
                      f"{DCA['net_profit_usd']:+,.2f}$", delta_color="off")
            st.caption("총자산 − 누적 원금"
                       + (f" · 환율효과 {DCA['fx_effect_krw']:+,}원"
                          if abs(DCA["fx_effect_krw"]) >= 1 else ""))
        with d4:
            st.metric("TWR (시간가중)",
                      f"{_twr:+.2f}%" if _twr is not None else "-",
                      f"단순 ROI {_roi:+.2f}%" if _roi is not None else "단순 ROI -",
                      delta_color="off")
            _mwr_txt = (f" · MWR {DCA['mwr_pct']:+.2f}%" if DCA.get("mwr_pct") is not None else "")
            st.caption(f"입금 효과를 걷어낸 순수 성과{_mwr_txt}")
        if DCA.get("warnings"):
            st.caption("⚠️ " + " · ".join(DCA["warnings"]))

        _dq1, _dq2 = st.columns([3, 2])
        with _dq1:
            _series = DCA.get("series") or []
            if _series:
                _x = [p["date"] for p in _series]
                _fig = go.Figure()
                _fig.add_trace(go.Scatter(
                    x=_x, y=[p["principal_krw"] for p in _series], name="누적 입금 원금",
                    mode="lines", line=dict(color=_pal["muted"], width=2, shape="hv", dash="dot"),
                    hovertemplate="%{x}<br>누적 원금 %{y:,.0f}원<extra></extra>"))
                _fig.add_trace(go.Scatter(
                    x=_x, y=[p["equity_krw"] for p in _series], name="총 평가자산",
                    mode="lines+markers", line=dict(color=_pal["accent"], width=2.5),
                    hovertemplate="%{x}<br>총자산 %{y:,.0f}원<extra></extra>"))
                _fig.update_layout(
                    template=PLOTLY_TEMPLATE, height=300,
                    margin=dict(l=10, r=10, t=48, b=10),
                    title="누적 원금(계단선) vs 총자산 곡선",
                    yaxis_title="원화 환산(원)", xaxis_title="",
                    legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0))
                _ticks = _x[::max(1, len(_x) // 8)]
                _fig.update_xaxes(type="category", tickmode="array", tickvals=_ticks,
                                  ticktext=[str(d)[5:].replace("-", "/") for d in _ticks])
                st.plotly_chart(_fig, **FW)
                st.caption("점선 계단 = 매주 넣은 원금 누계 · 실선 = 실제 평가자산. "
                           "두 선 사이 간격이 전략이 벌어준 몫입니다.")
            else:
                st.info("평가 스냅샷이 아직 없어 곡선을 그리지 못했습니다.")
        with _dq2:
            _wk = DCA.get("weekly") or {}
            _wk_amount = float(_wk.get("amount_krw") or dca_metrics.WEEKLY_AMOUNT_KRW)
            st.markdown("##### 🗓️ 주간 적립")
            st.caption(_wk.get("label", ""))
            if BROKER == "PAPER":
                _dca_confirm = True
            else:
                _dca_confirm = st.checkbox(
                    "증권사 계좌에 실제로 입금했습니다", key="dca_confirm_live",
                    help="실계좌 원장에 입금을 더하려면 실제 입금 사실을 확인해야 합니다. "
                         "확인 없이는 기록하지 않습니다.")
            if st.button(f"➕ {_wk_amount:,.0f}원 적립 기록", key="dca_add_weekly",
                         disabled=not _dca_confirm, type="primary", **FW):
                try:
                    _record_dca(_wk_amount, "주간 적립(DCA)")
                except Exception as _exc:
                    st.error(f"적립 기록 실패: {_exc}")
            with st.expander("다른 금액·메모로 기록"):
                _custom_krw = st.number_input("입금액(원)", min_value=1000, max_value=10000000,
                                              value=int(_wk_amount), step=10000,
                                              key="dca_custom_krw")
                _custom_note = st.text_input("메모", value="추가 적립", key="dca_custom_note")
                if st.button("기록", key="dca_add_custom", disabled=not _dca_confirm):
                    try:
                        _record_dca(_custom_krw, _custom_note or "추가 적립")
                    except Exception as _exc:
                        st.error(f"적립 기록 실패: {_exc}")
            st.caption(f"이번 주 적립 {_wk.get('count_last_7', 0)}회 · "
                       f"다음 예정 {_wk.get('next_due') if _wk.get('next_due') else '-'}")
        with st.expander("🧾 입금 이력 · 적립 기록 자세히", expanded=False):
            st.markdown("##### 🧾 입금 이력 (deposits)")
            _hist = dca_metrics.read_deposits(db, BROKER, 30)
            if _hist:
                _cum = 0.0
                _rows = []
                for _d in sorted(_hist, key=lambda r: str(r.get("timestamp"))):
                    _cum += float(_d.get("amount_krw") or 0.0)
                    _rows.append({
                        "시각": _d.get("timestamp"),
                        "원화": f"{float(_d.get('amount_krw') or 0):,.0f}원",
                        "달러": f"${float(_d.get('amount_usd') or 0):,.2f}",
                        "환율": f"{float(_d.get('exchange_rate') or 0):,.2f}",
                        "누적 원금(원)": f"{_cum:,.0f}",
                        "메모": _d.get("note") or "",
                    })
                st.dataframe(pd.DataFrame(list(reversed(_rows))), **FW, hide_index=True)
                st.caption(f"총 {len(_rows)}건 · 원금 {_cum:,.0f}원 · 매주 5만 원이면 1년에 260만 원이 쌓입니다.")
            else:
                st.caption("입금 기록이 없습니다 — 위 버튼으로 첫 적립을 기록하면 곡선이 시작됩니다.")

    st.markdown("---")
    with st.expander("🛰️ 봇 상태 · 실시간 로그 자세히", expanded=False):
        st.markdown("#### 🛰️ 실시간 작업 모니터")
        live = live_status.snapshot()
        lc1, lc2, lc3, lc4 = st.columns([1.1, 1.8, 0.8, 1.1])
        with lc1:
            st.metric("데몬 상태", live["state_label"])
        with lc2:
            st.metric("현재 단계", live.get("current_step") or "—")
        with lc3:
            st.metric("PID", str(live.get("pid") or "—"))
        with lc4:
            _age = live.get("age_seconds")
            st.metric("마지막 갱신", f"{int(_age)}초 전" if _age is not None else "—")
        _meta = []
        if live.get("started_at"):
            _meta.append(f"시작 {live['started_at']}")
        if live.get("next_run_at"):
            _meta.append(f"다음 예정 {live['next_run_at']}")
        if live.get("last_summary"):
            _meta.append(f"마지막 요약: {live['last_summary']}")
        st.caption(" · ".join(_meta) if _meta else "데몬을 한 번도 실행하지 않았습니다.")
        if live["present"] and not live["alive"]:
            st.warning("데몬이 실행 중이 아닙니다 — 아래 기록은 마지막으로 남긴 상태입니다. "
                       "`3-자동매매_백그라운드_시작.bat` 으로 다시 켤 수 있습니다.")
        elif live.get("stale"):
            st.warning("데몬 PID 는 살아 있지만 30분 넘게 상태 갱신이 없습니다. "
                       "멈춘 프로세스인지 확인하세요(작업 관리자 → python).")
        elif live["alive"] and live["state"] == "running_cycle":
            st.caption("🟢 지금 매매 사이클을 돌고 있습니다.")
        _auto_col, _btn_col, _info_col = st.columns([1.2, 1.0, 3.0])
        with _auto_col:
            live_auto = st.toggle("자동 새로고침(5초)", value=False, key="live_auto_refresh",
                                  help="켜 두면 5초마다 로그·상태를 다시 읽습니다(기본 꺼짐).")
        with _btn_col:
            if st.button("🔄 지금 새로고침", key="live_refresh"):
                st.rerun()
        with _info_col:
            st.caption(f"로그: `{live_status.log_path()}` · 최근 25줄(비밀값 마스킹)")

        def _render_live_log():
            _lines = live_status.tail_log(25)
            st.code("\n".join(_lines) if _lines else "(아직 로그가 없습니다 — 데몬을 실행하면 채워집니다)",
                    language="text")

        if live_auto and hasattr(st, "fragment"):
            st.fragment(run_every="5s")(_render_live_log)()
        else:
            _render_live_log()

    with st.expander("🤖 AI 엔진 상태 · 남은 사용량", expanded=False):
        ai = cached_ai_status()
        # v2.3(ECC · XSS): 공급자·오류 문구는 외부 문자열이다 — ui_html 에서 이스케이프해 그린다.
        st.markdown(ui_html.ai_card_html(ai), unsafe_allow_html=True)

    with st.expander("📊 자산·회계 상세 지표", expanded=False):
        c1, c2, c3, c4 = st.columns(4)
        eq = SUMMARY["total_equity_usd"] or 0.0
        with c1:
            st.metric("총 평가자산", money_usd(SUMMARY["total_equity_usd"]),
                      f"{SUMMARY['cumulative_return_pct']:+.2f}%")
            st.caption(f"약 **{money_krw(SUMMARY['total_equity_krw'])}**")
        with c2:
            st.metric("예수금(봇 현금)", money_usd(SUMMARY["cash_usd"]))
            st.caption(f"약 **{money_krw(SUMMARY['cash_krw'])}** · 비중 "
                       f"{(SUMMARY['cash_usd'] / eq * 100) if eq else 0:.1f}%")
        with c3:
            st.metric("주식 평가액", money_usd(SUMMARY["stock_value_usd"]),
                      f"{SUMMARY['unrealized_pnl_usd']:+,.2f}$")
            st.caption(f"약 **{money_krw(SUMMARY['stock_value_krw'])}** · 평가손익률 "
                       f"{SUMMARY['unrealized_pnl_pct']:+.2f}%")
        with c4:
            st.metric("보유 종목 수", f"{SUMMARY['position_count']} / {engine.get_params()['max_positions']}",
                      f"봇 예산 {SUMMARY['budget_used_pct']:.0f}% 사용")
            st.caption(f"봇 예산 상한 {money_krw(SUMMARY['budget_cap_krw'])}")

        # v1.9.1: 회계 대조 — 현금+평가액 = 자본+손익-수수료. 어기면 바로 보이게 한다.
        try:
            acct = db.accounting_check(BROKER)
        except Exception as exc:      # 점검이 화면을 막지 않게
            acct = None
            st.caption(f"회계 대조를 계산하지 못했습니다: {exc}")
        if acct is not None:
            if acct["ok"]:
                st.caption(
                    f"🧾 회계 대조 정상 · 현금 {money_usd(acct['cash'])} + 평가 {money_usd(acct['stock_value'])} "
                    f"= 자본+손익−수수료 (차이 ${acct['diff']:+.4f}, 누적 수수료 ${acct['fees']:,.4f})"
                )
            else:
                st.error(
                    f"🧾 회계 대조 불일치 **${acct['diff']:+.4f}** — 현금 {money_usd(acct['cash'])} + "
                    f"평가 {money_usd(acct['stock_value'])} 가 자본+실현+미실현−수수료와 다릅니다. "
                    "먼저 '💾 DB 백업' 후 아래 내역을 확인하세요."
                )
                with st.expander("불일치 내역 보기"):
                    st.json({k: acct[k] for k in
                             ("base_capital", "deposits", "realized_pnl", "unrealized_pnl",
                              "fees", "equity", "positions", "diff")})
                    st.caption("원인 후보: ① 미확정(UNKNOWN) 주문의 체결이 미반영 → '증권사 연동·안전장치' 탭에서 "
                               "실제 체결을 입력 ② 사용자가 증권사 앱에서 직접 매도 → 봇 기록과 대조 필요")

    with st.expander("🌪️ 변동성(VIX) · 섹터 집중도", expanded=False):
        # v1.7: VIX 필터 · 섹터/상관 집중도 한눈에
        if engine.strategy_version() in ("v1.3", "v1.4", "v2.0", "v2.1"):
            vcol, gcol = st.columns([2, 3])
            with vcol:
                vix_state = cached_vix_state(SNAP["limits"]["vix_filter"], SNAP["limits"]["vix_ma"],
                                             SNAP["limits"]["vix_spike_mult"],
                                             SNAP["limits"]["vix_abs_level"])
                if vix_state.get("level") is not None:
                    st.metric("VIX 변동성", f"{vix_state['level']:.2f}",
                              "급등/공포" if vix_state.get("hot") else "안정")
                    st.caption(f"{vix_state.get('reason', '')} · 필터 "
                               f"{SNAP['limits']['vix_filter']}"
                               + (" · 신규매수 중지" if vix_state.get("hot")
                                  and SNAP["limits"]["vix_filter"] == "block" else ""))
                else:
                    st.metric("VIX 변동성", "-")
                    st.caption(vix_state.get("reason", "VIX 조회 불가"))
            with gcol:
                try:
                    held = [p["ticker"] for p in db.get_positions(broker=BROKER, source="BOT")]
                    grp = cached_groups(tuple(dict.fromkeys(engine.get_universe() + held)),
                                        bool(SNAP["limits"]["corr_cluster"]),
                                        SNAP["limits"]["corr_threshold"],
                                        SNAP["limits"]["corr_lookback"])
                    state = engine.group_exposure(BROKER, grp)
                    rows = []
                    for key, value in sorted(state["value"].items(), key=lambda x: -x[1]):
                        pct = (value / SUMMARY["total_equity_usd"] * 100) if SUMMARY["total_equity_usd"] else 0
                        rows.append({"군": key, "평가금액($)": round(value, 2),
                                     "비중(%)": round(pct, 1),
                                     "종목수": state["count"].get(key, 0),
                                     "상한(%)": SNAP["limits"]["sector_cap_pct"]})
                    if rows:
                        st.caption(f"같은 섹터/상관 군 집중도 (상한 {SNAP['limits']['sector_cap_pct']:g}% · "
                                   f"최대 {SNAP['limits']['sector_max_positions']}종목)")
                        st.dataframe(pd.DataFrame(rows), **FW, hide_index=True)
                    else:
                        st.caption("보유 포지션이 없어 집중도 제한에 걸리지 않습니다.")
                except Exception as exc:
                    st.caption(f"집중도 계산 생략: {exc}")

    st.markdown("---")
    with st.expander("📈 자산 추이 · 1회 점검 결과 보기", expanded=False):
        st.subheader("📈 누적 자산 평가 곡선")
        snapshots = db.get_snapshots(limit=90, broker=BROKER)
        if snapshots:
            df = pd.DataFrame(snapshots)
            df = df[df["total_equity"].notna()].copy()
            df["총자산(원)"] = (df["total_equity"].astype(float) * RATE).astype(int)
            fig = px.line(df, x="date", y="총자산(원)", markers=True,
                          title=f"총 평가자산 추이 (기준 환율 {RATE:,.0f}원)")
            fig.update_layout(template=PLOTLY_TEMPLATE, height=320,
                              margin=dict(l=10, r=10, t=45, b=10),
                              yaxis_title="원화 환산 자산(원)", xaxis_title="")
            ticks = list(df["date"])[::max(1, len(df) // 8)]
            fig.update_xaxes(type="category", tickmode="array", tickvals=ticks,
                             ticktext=[str(d)[5:].replace("-", "/") for d in ticks])
            st.plotly_chart(fig, **FW)
            st.caption(f"최근 스냅샷 {len(df)}일 · 기준선은 봇 초기 자본 "
                       f"{money_krw(SUMMARY['initial_capital_usd'] * RATE)}")
        else:
            st.info("아직 일일 스냅샷이 없습니다. 사이드바의 '매매 사이클 1회 실행'을 눌러 첫 기록을 만드세요.")

        if "cycle_result" in st.session_state:
            res = st.session_state["cycle_result"]
            st.success(
                f"마지막 사이클 · 체결 {len(res['trades'])}건 / 차단 {len(res['blocked'])}건 · "
                f"총자산 ${res['summary']['total_equity_usd']:,.2f}"
            )
            if res["blocked"]:
                with st.expander(f"차단·스킵 사유 {len(res['blocked'])}건 보기"):
                    for b in res["blocked"]:
                        st.write(f"- **{b['ticker']}** {b.get('side', '')}: {b['reason']}")

        if "quick_check" in st.session_state:
            qc = st.session_state["quick_check"]
            st.markdown("##### 🔍 1회 점검 결과 (주문 없음)")
            st.caption(f"브로커 {qc['broker']} · 장 {qc['market']['state']} · "
                       f"남은 봇 예산 ${qc['budget']['remaining_usd']:,.2f}"
                       + (f" · ⏸ {qc['pause_reason']}" if qc.get("paused") else ""))
            if qc["decisions"]:
                st.dataframe(pd.DataFrame(qc["decisions"]).rename(columns={
                    "ticker": "종목", "qty": "수량", "pnl_pct": "수익률(%)",
                    "action": "판단", "reason": "근거", "rsi14": "RSI14"}), **FW, hide_index=True)
            else:
                st.write("보유 종목 없음")
            if qc["candidates"]:
                st.success("매수 후보: " + ", ".join(
                    f"{c['ticker']}(${c['price']:,.2f}, RSI {c['rsi14']})" for c in qc["candidates"]))
                if not qc.get("can_buy", True):
                    st.caption(f"⚠️ 지금은 주문할 수 없습니다 — {qc.get('can_buy_reason', '')}")
            else:
                st.caption("현재 진입 조건을 통과한 종목이 없습니다.")
            if qc.get("skipped"):
                with st.expander(f"진입 스킵 사유 {len(qc['skipped'])}건"):
                    for s in qc["skipped"]:
                        st.write(f"- **{s['ticker']}**: {s['reason']}")

    with st.expander("💼 보유 종목 상세 표 · 기타 보유분", expanded=False):
        st.subheader("💼 봇 보유 종목")
        positions = db.get_positions(broker=BROKER, source="BOT")
        if positions:
            rows = []
            for p in positions:
                cur = p["current_price"] or p["avg_price"]
                val = p["shares"] * cur
                pnl_pct = ((cur - p["avg_price"]) / p["avg_price"] * 100) if p["avg_price"] else 0.0
                peak = p.get("peak_price") or cur
                peak_pct = ((cur - peak) / peak * 100) if peak else 0.0
                stop = float(p.get("stop_price") or 0)
                rows.append({
                    "종목": p["ticker"],
                    "수량": f"{p['shares']:g}",
                    "평단가($)": f"{p['avg_price']:,.4f}",
                    "현재가($)": f"{cur:,.2f}",
                    "고점($)": f"{peak:,.2f}",
                    "고점대비(%)": f"{peak_pct:+.2f}",
                    "스탑가($)": f"{stop:,.2f}" if stop > 0 else "-",
                    "평가액(원)": f"{int(val * RATE):,}",
                    "수익률(%)": f"{pnl_pct:+.2f}",
                })
            st.dataframe(pd.DataFrame(rows), **FW, hide_index=True)
            st.caption("※ 여기 보이는 수량만 봇이 매도할 수 있습니다(봇 매수분). "
                       + ("ATR 샹들리에 스탑(현재가 ≤ 스탑가면 청산) 기준입니다"
                          if engine.strategy_version() in ("v1.3", "v1.4", "v2.0", "v2.1")
                          else f"고점 대비 -{SNAP['limits']['trailing_stop_pct']:.1f}%면 트레일링 스탑이 작동합니다."))
        else:
            st.write("봇이 보유한 종목이 없습니다 (현금 대기).")

        st.markdown("##### 🛡️ 기타 기존 보유분 — 봇 미간섭")
        if BROKER == "PAPER":
            st.caption("내장 시뮬레이터에는 계좌 개념이 없습니다. 실계좌 연동 시 이 영역에 사용자의 기존 보유 종목이 표시됩니다.")
        else:
            bot_qty = {p["ticker"].upper(): p["shares"] for p in positions}
            ext = db.get_broker_holdings(BROKER)
            if not ext:
                st.caption("계좌 보유현황을 아직 조회하지 않았습니다. '증권사 연동' 탭의 '연결 테스트'를 실행하면 표시됩니다.")
            else:
                rows, untouched_total = [], 0.0
                for h in ext:
                    sym = (h["symbol"] or "").upper()
                    bq = bot_qty.get(sym, 0.0)
                    manual = max(0.0, float(h["qty"]) - bq)
                    if manual <= 1e-9:
                        continue
                    val = manual * float(h["last_price"] or 0)
                    untouched_total += val
                    rows.append({"종목": sym, "계좌 보유": f"{float(h['qty']):g}",
                                 "봇 매수분": f"{bq:g}", "기존 보유(미간섭)": f"{manual:g}",
                                 "평가액($)": f"{val:,.2f}"})
                if rows:
                    st.dataframe(pd.DataFrame(rows), **FW, hide_index=True)
                    st.caption(f"합계 ${untouched_total:,.2f} — 봇은 이 물량을 사지도 팔지도 않습니다.")
                else:
                    st.caption("계좌의 모든 미국 주식이 봇 매수분입니다(기존 보유분 없음).")
                if st.button("↻ 계좌 보유현황 새로고침", key="refresh_holdings"):
                    try:
                        b = get_broker(BROKER)
                        holdings = b.get_positions()
                        db.replace_broker_holdings(BROKER, holdings)
                        st.success(f"계좌 보유 {len(holdings)}종목을 읽었습니다(읽기 전용).")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"조회 실패: {exc}")

    st.markdown("---")
    with st.expander("📝 최근 체결 내역 · AI 뉴스 감성", expanded=False):
        st.subheader("📝 최근 매매 체결 내역")
        all_trades = db.get_trades(limit=200, broker=BROKER)
        trades = [t for t in all_trades
                  if (t.get("status") or "FILLED") in ("FILLED", "PENDING", "PARTIAL_FILLED", "SENT")]
        if trades:
            rows = []
            for t in trades[:12]:
                amount = t.get("amount_usd") or (t["price"] * t["qty"])
                rows.append({
                    "체결시각": t["timestamp"],
                    "구분": "매수" if t["action"] == "BUY" else "매도",
                    "종목": t["ticker"],
                    "수량": f"{t['qty']:g}",
                    "단가($)": f"{t['price']:,.4f}",
                    "금액(원)": f"{int(amount * RATE):,}",
                    "상태": t.get("status") or "FILLED",
                    "사유": (t.get("reason") or "")[:60],
                })
            st.dataframe(pd.DataFrame(rows), **FW, hide_index=True)
            st.download_button(
                "⬇️ 체결 내역 CSV",
                data=csv_bytes(pd.DataFrame(all_trades)),
                file_name=f"quantbot_trades_{BROKER}_{datetime.now():%Y%m%d}.csv",
                mime="text/csv",
                key="dl_trades",
            )
        else:
            st.write("체결 내역이 없습니다.")

        blocked = [t for t in all_trades if (t.get("status") or "") in ("BLOCKED", "ERROR")]
        if blocked:
            with st.expander(f"🚫 차단/오류 기록 {len(blocked)}건 (주문 미전송)"):
                st.dataframe(pd.DataFrame([{
                    "시각": t["timestamp"], "구분": t["action"], "종목": t["ticker"],
                    "수량": t["qty"], "단가": t["price"], "사유": t["reason"],
                } for t in blocked[:15]]), **FW, hide_index=True)
    with st.expander("🧠 보유 종목 뉴스 감성 · 최근 회고록", expanded=False):
        st.subheader("🧠 AI 뉴스 감성 · 자기 회고")
        positions_now = db.get_positions(broker=BROKER, source="BOT")
        if positions_now:
            for p in positions_now[:3]:
                if st.button(f"🔎 {p['ticker']} 뉴스 감성 분석", key=f"sent_{p['ticker']}"):
                    with st.spinner("뉴스 수집·분석 중..."):
                        st.session_state[f"sent_res_{p['ticker']}"] = analyze_news_sentiment(p["ticker"])
                res = st.session_state.get(f"sent_res_{p['ticker']}")
                if res:
                    icon = {"POSITIVE": "🟢", "NEGATIVE": "🔴", "NEUTRAL": "⚪"}.get(res["label"], "⚪")
                    st.write(f"{icon} **{p['ticker']}** {res['summary']} "
                             f"(score {res['score']:+.2f}, {res.get('engine')})")
                    if res.get("risk_flag"):
                        st.warning("중대 리스크 플래그 — 신규 매수 차단 대상")
        st.markdown("###### 최근 회고록")
        reflections = db.get_reflections(limit=6)
        if reflections:
            for r in reflections:
                with st.expander(f"📌 {r['created_at']} · {r['issue_identified'][:40]}"):
                    st.write(f"**진단**: {r['issue_identified']}")
                    st.write(f"**교훈**: {r['lesson_learned']}")
                    st.write(f"**적용 규칙**: {r['rule_applied']}")
        else:
            st.info("회고록이 아직 없습니다. 첫 사이클이 돌면 기록됩니다.")

# ===========================================================================
# 탭 2 — 의사결정 로그
# ===========================================================================
with tab_log:
    st.subheader("📜 의사결정 로그 — '왜 안 샀는지'까지 남깁니다")
    st.caption(
        "레딧 r/algotrading 실전 경험담에서 가장 많이 나오는 조언: 성과가 나쁠 때 "
        "'전략이 나쁜지, 데이터·필터 파이프라인이 나쁜지' 구분할 수 있게 결정 시점의 지표를 남겨라. "
        "그래서 진입을 건너뛴 이유와 당시 EMA5/EMA20/RSI14/갭/가격을 모두 기록합니다."
    )
    f1, f2, f3, f4 = st.columns([2, 2, 3, 2])
    with f1:
        log_broker = st.selectbox("브로커", ["전체"] + list(db.BROKERS),
                                  index=(["전체"] + list(db.BROKERS)).index(BROKER)
                                  if BROKER in db.BROKERS else 0, key="log_broker")
    with f2:
        decision_sel = st.multiselect("결정", ["EXECUTED", "SKIPPED", "BLOCKED", "HOLD"],
                                      default=["EXECUTED", "SKIPPED", "BLOCKED"], key="log_decision")
    with f3:
        sym_text = st.text_input("종목 필터 (콤마, 비우면 전체)", value="", key="log_symbols")
    with f4:
        log_limit = st.number_input("최근 N건", min_value=20, max_value=2000, value=200, step=20)

    syms = [s.strip().upper() for s in sym_text.split(",") if s.strip()] or None
    rows = db.get_decision_logs(
        limit=int(log_limit),
        broker=None if log_broker == "전체" else log_broker,
        symbols=syms,
        decisions=decision_sel or None,
    )
    if rows:
        df_log = pd.DataFrame(rows)
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("기록", f"{len(df_log):,}건")
        m2.metric("체결 결정", f"{int((df_log['decision'] == 'EXECUTED').sum()):,}건")
        m3.metric("스킵/차단", f"{int(df_log['decision'].isin(['SKIPPED', 'BLOCKED']).sum()):,}건")
        reasons = df_log[df_log["decision"].isin(["SKIPPED", "BLOCKED"])]["reason"].astype(str)
        top_reason = reasons.str.split(":").str[0].value_counts().head(1)
        m4.metric("가장 잦은 스킵 사유", top_reason.index[0] if len(top_reason) else "-")

        show = df_log.copy()
        for col in ("price", "ema5", "ema20", "rsi14", "gap_pct", "data_age_min"):
            if col in show.columns:
                show[col] = show[col].apply(lambda v: "" if pd.isna(v) else v)
        st.dataframe(
            show[["created_at", "broker", "symbol", "action", "decision", "reason",
                  "price", "ema5", "ema20", "rsi14", "gap_pct", "quote_time"]].rename(columns={
                "created_at": "시각", "broker": "브로커", "symbol": "종목", "action": "방향",
                "decision": "결정", "reason": "사유", "price": "가격($)",
                "ema5": "EMA5", "ema20": "EMA20", "rsi14": "RSI14", "gap_pct": "갭%",
                "quote_time": "시세 시각"}),
            **FW, hide_index=True, height=420,
        )
        st.download_button(
            "⬇️ 의사결정 로그 CSV",
            data=csv_bytes(df_log),
            file_name=f"quantbot_decisions_{datetime.now():%Y%m%d}.csv",
            mime="text/csv",
            key="dl_decisions",
        )
        st.markdown("##### 스킵 사유 분포")
        if len(reasons):
            counts = reasons.str.split(":").str[0].value_counts().reset_index()
            counts.columns = ["사유", "건수"]
            fig_r = px.bar(counts, x="건수", y="사유", orientation="h", height=260,
                           title="진입을 건너뛴 이유 Top")
            fig_r.update_layout(template=PLOTLY_TEMPLATE, margin=dict(l=10, r=10, t=40, b=10))
            st.plotly_chart(fig_r, **FW)
        else:
            st.caption("스킵 기록이 없습니다. (모든 후보가 조건을 통과했거나 아직 사이클이 돌지 않음)")
    else:
        st.info("의사결정 로그가 아직 없습니다. 사이드바의 '매매 사이클 1회 실행'을 누르면 기록됩니다.")

# ===========================================================================
# 탭 3 — 증권사 연동 · 안전장치
# ===========================================================================
with tab_broker:
    st.subheader("🏦 브로커 연결")
    st.write(
        "내장 모의 시뮬레이터로 먼저 검증한 뒤 실제 계좌를 연결하세요. "
        "**실전 잠금 스위치는 기본 OFF**이며, 켜기 전까지 어떤 주문도 전송되지 않습니다(드라이런)."
    )

    # ------------------------------------------------------------------
    # v1.9.2 — 운용 성향 프리셋 (안정형 / 균형형 / 공격형)
    # ------------------------------------------------------------------
    st.markdown("#### 🎚️ 운용 성향 (리스크 프리셋)")
    st.caption("한 번에 고르면 아래 수치가 함께 바뀝니다. 개별 수치는 아래 '⚙️ 한도 설정'에서 더 세밀하게 고칠 수 있습니다.")
    profile_now = safety.get_risk_profile()
    profile_at = db.get_setting(safety.RISK_PROFILE_APPLIED_KEY, "") or ""
    prof_pick = st.radio(
        "운용 성향 선택", options=list(safety.RISK_PROFILE_ORDER),
        index=list(safety.RISK_PROFILE_ORDER).index(profile_now),
        format_func=lambda k: safety.RISK_PROFILES[k]["label"],
        horizontal=True, key="risk_profile_radio",
        help="안정형: 손실을 작게 / 균형형: v1.9 검증 기본값 / 공격형: 변동성·비중을 더 허용",
    )
    st.caption(safety.RISK_PROFILES[prof_pick]["desc"])
    _eff = safety.risk_profile_effective()
    _rows = []
    for _field, _label, _unit, _digits in safety.RISK_PROFILE_FIELDS:
        _row = {"지표": _label}
        for _key in safety.RISK_PROFILE_ORDER:
            _val = safety.RISK_PROFILES[_key]["settings"][_field]
            _row[safety.RISK_PROFILES[_key]["label"]] = (
                f"{float(_val) * 100:.0f}%" if _field == "max_alloc_ratio"
                else f"{float(_val):g}{_unit}")
        _cur = _eff.get(_field)
        _row["지금 적용"] = (
            f"{float(_cur) * 100:.0f}%" if _field == "max_alloc_ratio"
            else f"{float(_cur):g}{_unit}")
        _rows.append(_row)
    _vix_row = {"지표": "VIX 급등 시"}
    for _key in safety.RISK_PROFILE_ORDER:
        _vix_row[safety.RISK_PROFILES[_key]["label"]] = safety.VIX_MODE_LABELS.get(
            safety.RISK_PROFILES[_key]["settings"]["vix_filter"], "")
    _vix_row["지금 적용"] = safety.VIX_MODE_LABELS.get(_eff.get("vix_filter"), "")
    _rows.append(_vix_row)
    st.dataframe(pd.DataFrame(_rows), **FW, hide_index=True)
    st.caption(
        f"현재 성향: **{safety.RISK_PROFILES[profile_now]['label']}**"
        + (f" (적용 {profile_at})" if profile_at else " · 아직 프리셋을 적용하지 않았습니다(수동 설정값)")
    )
    _drift = safety.risk_profile_drift()
    if profile_at and _drift:
        st.warning("프리셋과 다른 수동 설정이 있습니다: " + ", ".join(
            f"{d['label']} {d['current']}{d['unit']} (프리셋 {d['preset']}{d['unit']})" for d in _drift))
    if prof_pick != profile_now or not profile_at:
        if st.button(f"✅ '{safety.RISK_PROFILES[prof_pick]['label']}' 성향 적용",
                     key="apply_risk_profile", type="primary"):
            try:
                out = safety.apply_risk_profile(prof_pick, BROKER)
                if out["changed"]:
                    st.success(f"{out['label']} 성향을 적용했습니다 — " + ", ".join(
                        c.get("text") or c["label"] for c in out["changed"]))
                else:
                    st.success(f"{out['label']} 성향을 적용했습니다(수치 변경 없음).")
                clear_cache()
                st.rerun()
            except Exception as exc:
                st.error(f"성향 적용 실패: {exc}")
    st.markdown("---")

    mode = st.radio(
        "브로커 모드 선택",
        options=["PAPER", "KIS", "TOSS"],
        index=["PAPER", "KIS", "TOSS"].index(BROKER),
        format_func=lambda x: BROKER_LABELS[x],
        horizontal=True,
        key="broker_mode_radio",
    )
    if mode != BROKER:
        db.set_setting("broker_mode", mode)
        db.ensure_ledger(mode, db.get_float_setting("bot_budget_usd", db.DEFAULT_BOT_BUDGET_USD))
        db.log_safety_event("MODE", "브로커 모드 변경", f"{BROKER} → {mode}", mode)
        st.rerun()

    col_a, col_b = st.columns(2)

    with col_a:
        st.markdown("#### 🇰🇷 한국투자증권 (KIS Open API)")
        kis_env = db.get_setting("kis_env", "paper")
        with st.form("kis_form"):
            kis_appkey = st.text_input("App Key", value="", type="password",
                                       placeholder="변경할 때만 입력 (비우면 기존 값 유지)")
            st.caption(f"저장된 키: `{db.mask_secret(db.get_setting('kis_appkey', '')) or '없음'}`")
            kis_secret = st.text_input("App Secret", value="", type="password",
                                       placeholder="변경할 때만 입력 (비우면 기존 값 유지)")
            st.caption(f"저장된 시크릿: `{db.mask_secret(db.get_setting('kis_appsecret', '')) or '없음'}`")
            kis_cano = st.text_input("계좌번호 앞 8자리 (CANO)", value=db.get_setting("kis_cano", ""),
                                     placeholder="예: 50123456")
            kis_prdt = st.text_input("계좌 상품코드 (뒤 2자리)", value=db.get_setting("kis_prdt_cd", "01"))
            kis_env_sel = st.selectbox(
                "서버 구분", ["paper", "real"],
                index=0 if kis_env != "real" else 1,
                format_func=lambda x: "모의투자 서버 (openapivts…:29443)" if x == "paper"
                else "실전 서버 (openapi…:9443)",
            )
            if st.form_submit_button("💾 KIS 설정 저장"):
                if kis_appkey.strip():
                    db.set_setting("kis_appkey", kis_appkey.strip())
                if kis_secret.strip():
                    db.set_setting("kis_appsecret", kis_secret.strip())
                db.set_setting("kis_cano", kis_cano.strip())
                db.set_setting("kis_prdt_cd", kis_prdt.strip() or "01")
                db.set_setting("kis_env", kis_env_sel)
                db.set_setting("kis_token_paper", "")
                db.set_setting("kis_token_real", "")
                st.success("KIS 설정을 저장했습니다. (키는 화면에 마스킹되어 표시됩니다)")
        if st.button("🔌 KIS 연결 테스트", key="kis_test"):
            with st.spinner("토큰 발급 → 시세 → 잔고 조회 확인 중..."):
                ok, msg, detail = get_broker("KIS").test_connection()
                (st.success if ok else st.error)(msg)
                if ok:
                    st.json(detail)
                else:
                    st.caption("체크리스트: ① 해외주식 서비스 신청 ② 앱키=서버 구분 일치 "
                               "③ 계좌번호 8자리 ④ KIS는 소수점 미지원(1주 정수·지정가)")
        st.caption("KIS 해외주식 주문은 1주 정수 + 지정가만 가능합니다. 소수점은 토스증권 또는 모의 모드를 쓰세요.")

    with col_b:
        st.markdown("#### 🇰🇷 토스증권 (Toss Open API)")
        st.caption("이미 쓰고 있는 토스증권 계좌를 그대로 연결합니다. 기존 보유분은 봇이 건드리지 않습니다.")
        with st.form("toss_form"):
            toss_id = st.text_input("Client ID", value="", type="password",
                                    placeholder="변경할 때만 입력 (비우면 기존 값 유지)")
            st.caption(f"저장된 Client ID: `{db.mask_secret(db.get_setting('toss_client_id', '')) or '없음'}`")
            toss_secret = st.text_input("Client Secret", value="", type="password",
                                        placeholder="변경할 때만 입력 (비우면 기존 값 유지)")
            st.caption(f"저장된 Secret: `{db.mask_secret(db.get_setting('toss_client_secret', '')) or '없음'}`")
            toss_seq = st.text_input("계좌 식별번호(accountSeq, 비우면 자동 조회)",
                                     value=db.get_setting("toss_account_seq", ""), placeholder="예: 1")
            if st.form_submit_button("💾 토스증권 설정 저장"):
                if toss_id.strip():
                    db.set_setting("toss_client_id", toss_id.strip())
                if toss_secret.strip():
                    db.set_setting("toss_client_secret", toss_secret.strip())
                db.set_setting("toss_account_seq", toss_seq.strip())
                db.set_setting("toss_token", "")
                st.success("토스증권 설정을 저장했습니다. (토큰은 자동 재발급됩니다)")

        if st.button("🌐 현재 PC 공인 IP 확인 (허용 IP 등록용)", key="toss_ip"):
            try:
                import requests

                res = requests.get("https://api.ipify.org", params={"format": "json"}, timeout=6)
                ip = (res.json() or {}).get("ip") if res.status_code == 200 else None
                if ip:
                    st.success(f"현재 공인 IP: **{ip}**")
                    st.code(ip, language=None)
                    st.caption("토스증권 개발자 콘솔 → 허용 IP 목록에 위 주소를 그대로 추가하세요. "
                               "공유기 재부팅 등으로 IP가 바뀌면 다시 등록해야 합니다.")
                else:
                    st.warning("IP를 확인하지 못했습니다. 브라우저에서 api.ipify.org 를 열어 확인해 주세요.")
            except Exception as exc:
                st.warning(f"IP 확인 실패: {exc}")

        if st.button("🔌 토스증권 연결 테스트", key="toss_test"):
            with st.spinner("토큰 발급 → 계좌 → 시세 → 매수가능금액 확인 중..."):
                ok, msg, detail = get_broker("TOSS").test_connection()
                (st.success if ok else st.error)(msg)
                if ok:
                    st.json(detail)
                    try:
                        holdings = get_broker("TOSS").get_positions()
                        db.replace_broker_holdings("TOSS", holdings)
                        st.caption(f"계좌 보유 {len(holdings)}종목을 읽기 전용으로 저장했습니다(봇 미간섭).")
                    except Exception as exc:
                        st.caption(f"보유현황 조회 참고: {exc}")
                else:
                    st.caption("체크리스트: ① Client ID/Secret 발급 ② **허용 IP 등록(미니 PC 공인 IP)** "
                               "③ 계좌 개설 상태")
        with st.expander("🔑 토스증권 API 3분 발급 가이드"):
            st.markdown(
                """
1. **토스증권 개발자 콘솔**에서 Open API 신청 → `Client ID` / `Client Secret` 발급
2. **허용 IP 등록**: 위의 '🌐 현재 PC 공인 IP 확인' 버튼으로 주소를 확인해 등록
   - IP가 바뀌면(공유기 재부팅 등) 403 오류가 납니다 → 다시 등록
3. Client ID/Secret 저장 → **연결 테스트**로 계좌(accountSeq) 자동 조회
4. 연결되면 **실전 잠금은 그대로 OFF** 상태에서 1-2일 드라이런으로 판단을 관찰
5. 준비되면 아래 '실전 주문 잠금 해제'를 켭니다 (동의 체크 필요)

**주의**: 토스증권은 모의투자 환경이 없어 잠금 해제 시 실제 주문이 나갑니다.
소수점 주문은 정규장 개장-마감 1시간 전까지만 접수됩니다.
"""
            )

    st.markdown("---")
    # ------------------------------------------------------------------
    # v2.0 — 1분 프리플라이트(Pre-Flight) 마법사
    # ------------------------------------------------------------------
    st.subheader("🚀 1분 프리플라이트 — 실전 연결 최종 점검")
    st.caption("API 키를 저장한 뒤 버튼 한 번으로 ① 공인 IP ② 토큰 발급 ③ 시세 ④ 잔고 "
               "⑤ 드라이런 주문 페이로드까지 한 번에 확인합니다. **실제 주문은 나가지 않습니다.**")
    pf1, pf2 = st.columns([1, 2])
    with pf1:
        pf_broker = st.selectbox("점검할 브로커", ["TOSS", "KIS"], key="pf_broker",
                                 format_func=lambda x: BROKER_LABELS.get(x, x))
        pf_symbol = st.text_input("점검 종목", value="AAPL", key="pf_symbol")
        pf_usd = st.number_input("드라이런 주문 금액($)", min_value=1.0, max_value=1000.0,
                                 value=10.0, step=1.0, key="pf_usd")
    with pf2:
        st.markdown("**점검 항목**")
        st.caption("① 공인 IP 확인 → 증권사 '허용 IP' 등록 여부 점검 · "
                   "② OAuth 토큰 발급 · ③ 시세 1건 조회 · ④ 계좌/매수가능금액 조회 · "
                   "⑤ 주문 JSON 본문 생성(전송 안 함)")
        if st.button("🚀 프리플라이트 실행 (5단계)", type="primary", key="pf_run"):
            env_sel = db.get_setting("kis_env", "paper")
            with st.spinner("공인 IP → 토큰 → 시세 → 잔고 → 드라이런 순서로 점검 중..."):
                result = preflight.run_preflight(
                    pf_broker,
                    creds={"client_id": db.get_setting("toss_client_id", ""),
                           "client_secret": db.get_setting("toss_client_secret", ""),
                           "account_seq": db.get_setting("toss_account_seq", ""),
                           "appkey": db.get_setting("kis_appkey", ""),
                           "appsecret": db.get_setting("kis_appsecret", ""),
                           "cano": db.get_setting("kis_cano", ""),
                           "prdt_cd": db.get_setting("kis_prdt_cd", "01"),
                           "env": env_sel},
                    env=env_sel, symbol=pf_symbol or "AAPL", order_usd=float(pf_usd))
            (st.success if result["ok"] else st.error)(result["summary"])
            st.dataframe(pd.DataFrame([{
                "단계": step["label"],
                "결과": "✅ PASS" if step["status"] == "PASS" else (
                    "⏭ SKIP" if step["status"] == "SKIP" else "❌ FAIL"),
                "상세": step["detail"],
                "소요(ms)": step["elapsed_ms"],
            } for step in result["steps"]]), hide_index=True, **FW)
            st.caption(f"점검 시각 {result['finished_at']} · 총 {result['elapsed_ms']:.0f}ms · "
                       "실제 주문은 전송되지 않았습니다(드라이런).")
            if not result["ok"]:
                st.caption("막힌 단계부터 다시 설정하세요 — IP: 증권사 콘솔의 허용 IP 등록 / "
                           "토큰: Client ID·Secret·앱키 구분(모의·실전) 확인 / "
                           "잔고: 계좌번호·해외주식 서비스 신청 확인")

    st.markdown("---")
    st.subheader("🛡️ 실전 안전장치")
    limits = safety.get_limits()
    budget_summary = safety.bot_budget_remaining_usd(BROKER, RATE)

    s1, s2, s3 = st.columns(3)
    with s1:
        st.metric("실전 잠금", "🔴 해제(실주문)" if SNAP["unlocked"] else "🟢 잠금(드라이런)")
        st.metric("일일 손익", f"{SNAP['daily']['change_pct']:+.2f}%",
                  f"한도 -{SNAP['daily']['limit_pct']:.1f}%")
    with s2:
        st.metric("봇 예산 상한", money_krw(budget_summary["cap_usd"] * RATE),
                  f"${budget_summary['cap_usd']:,.2f}")
        st.metric("봇 예산 남음", f"${budget_summary['remaining_usd']:,.2f}",
                  f"{budget_summary['deployed_pct']:.0f}% 사용")
    with s3:
        st.metric("1회 주문 한도", f"${limits['max_order_usd']:,.2f}",
                  f"{limits['max_order_krw']:,.0f}원")
        st.metric("연속 손실", f"{SNAP['consecutive_losses']}회",
                  "⏸ 신규매수 중지" if SNAP["paused"] else "정상")

    with st.form("safety_form"):
        st.markdown("##### ⚙️ 한도 설정")
        f1, f2 = st.columns(2)
        with f1:
            max_order_usd = st.number_input("1회 최대 주문 한도($)", min_value=1.0, max_value=100000.0,
                                            value=float(limits["max_order_usd"]), step=1.0)
            daily_loss = st.number_input("일일 최대 손실 킬스위치(%)", min_value=0.5, max_value=50.0,
                                         value=float(limits["daily_loss_pct"]), step=0.5,
                                         help="당일 시작 자산 대비 이 비율 이하로 떨어지면 신규 매수를 전면 차단합니다.")
            dup_min = st.number_input("동일 종목 중복 주문 방지(분)", min_value=1, max_value=240,
                                      value=int(limits["duplicate_minutes"]), step=1)
            stale_min = st.number_input("시세 신선도 허용 지연(분)", min_value=5, max_value=240,
                                        value=int(limits["stale_max_age_min"]), step=5,
                                        help="장중 시세가 이보다 오래되면 진입을 차단합니다.")
        with f2:
            budget_krw = st.number_input("봇 전용 운용 예산 상한(원)", min_value=1000, max_value=100_000_000,
                                         value=int(limits["budget_krw"]), step=10000,
                                         help="계좌 예수금이 더 많아도 이 금액까지만 매수합니다. 기본 5만 원.")
            max_order_krw = st.number_input("1회 최대 주문 한도(원)", min_value=1000, max_value=100_000_000,
                                            value=int(limits["max_order_krw"]), step=1000)
            force_dry = st.checkbox("강제 드라이런(잠금 해제 상태여도 주문 미전송)",
                                    value=bool(limits["force_dry_run"]))
            kill = st.checkbox("⏸️ 자동매매 일시정지 (킬스위치)", value=bool(limits["kill_switch"]))

        with st.expander("🧯 전략 엔진 · 진입 가드 · 연속 손실 설정", expanded=False):
            strat = st.radio(
                "매매 전략 버전", options=["v2.1", "v2.0", "v1.4", "v1.3", "v1.2"],
                index={"v2.1": 0, "v2.0": 1, "v1.4": 2, "v1.3": 3}.get(engine.strategy_version(), 4),
                horizontal=True,
                help="v2.1(권장): v2.0 + BEAR 하락장 과매도 분할매수·방어 ETF(TLT/GLD). "
                     "v2.0: v1.4 + 최소 보유 5일·리스크 3%·약세장 트레일 1.75×ATR "
                     "— IS·워크포워드에서 고르고 봉인 OOS 1회로 확인. "
                     "v1.4: ATR 역비중 사이징·포트폴리오 열 상한·약세장 트레일 방어. "
                     "v1.3: EMA10/30 교차 + SMA50 확인 + ATR 샹들리에 스탑(고정 익절 없음). "
                     "v1.2: EMA5/20 + 고정 손절 -2.5% / 익절 +5% / 2% 트레일링.")
            p14 = engine.get_params()
            # v1.4 입력값 기본값(버전이 v1.4가 아니어도 저장 시 현재값을 유지한다)
            v14_risk = float(p14["v14_risk_per_trade_pct"])
            v14_heat = float(p14["v14_heat_pct"])
            regime_def = bool(limits["regime_defensive"])
            regime_trail = float(limits["regime_trail_mult"])
            regime_block = bool(limits["regime_block_entries"])
            regime_period = int(limits["regime_period"])
            v20_min_hold = int(p14.get("v20_min_hold_days", 5))
            v21_rsi = float(p14.get("v21_oversold_rsi", engine.V21_OVERSOLD_RSI))
            v21_mult = int(round(float(p14.get("v21_dip_size_mult", engine.V21_DIP_SIZE_MULT)) * 100))
            if strat in ("v1.4", "v2.0", "v2.1"):
                st.markdown("**v1.4/v2.0/v2.1 변동성 역비중 · 레짐 방어**")
                r1, r2 = st.columns(2)
                with r1:
                    v14_risk = st.number_input("종목당 리스크(%)", min_value=0.5, max_value=10.0,
                                               value=float(p14["v14_risk_per_trade_pct"]), step=0.25,
                                               help="진입가에서 ATR×배수만큼 떨어진 손절까지 잃을 수 있는 금액을 "
                                                    "자산의 이 비율로 제한합니다(변동성 큰 종목은 자동으로 작게 삽니다).")
                with r2:
                    v14_heat = st.number_input("포트폴리오 열 상한(%)", min_value=0.0, max_value=30.0,
                                               value=float(p14["v14_heat_pct"]), step=0.5,
                                               help="모든 포지션의 손절까지 리스크 합계 상한. 0 이면 끔.")
                q1, q2 = st.columns(2)
                with q1:
                    regime_def = st.checkbox("약세장 트레일 방어 (SPY < SMA200이면 ATR 배수 축소)",
                                             value=bool(limits["regime_defensive"]))
                    regime_trail = st.number_input("약세장 트레일 배수", min_value=1.0, max_value=5.0,
                                                   value=float(limits["regime_trail_mult"]), step=0.25)
                with q2:
                    regime_block = st.checkbox("약세장 신규 매수 전면 억제(권장 꺼짐)",
                                               value=bool(limits["regime_block_entries"]),
                                               help="다년도 IS 평가에서 성과가 오히려 나빠져 기본값은 꺼짐입니다.")
                    regime_period = st.number_input("레짐 이평(일)", min_value=50, max_value=300,
                                                    value=int(limits["regime_period"]), step=10)
                if strat in ("v2.0", "v2.1"):
                    st.markdown("**v2.0 휩쏘 억제**")
                    v20_min_hold = st.number_input(
                        "최소 보유일(진입 후 이 기간에는 스탑·추세청산 유예)", min_value=0, max_value=30,
                        value=int(p14.get("v20_min_hold_days", 5)), step=1,
                        help="whipsaw 청산을 줄여 거래 수·비용을 낮춥니다. IS·워크포워드 채택값은 5일입니다.")
                if strat == "v2.1":
                    st.markdown("**v2.1 하락장 과매도 분할매수 · 방어 ETF**")
                    d1, d2 = st.columns(2)
                    with d1:
                        v21_rsi = st.number_input(
                            "과매도 RSI 임계치", min_value=10.0, max_value=50.0,
                            value=float(p14.get("v21_oversold_rsi", engine.V21_OVERSOLD_RSI)), step=1.0,
                            help="BEAR 레짐에서 RSI14가 이 값 이하인 종목만 소액 분할매수합니다(11-29 조정값 38).")
                    with d2:
                        v21_mult = st.number_input(
                            "분할매수 비중(정상 대비 %)", min_value=10, max_value=100,
                            value=int(round(float(p14.get("v21_dip_size_mult",
                                                       engine.V21_DIP_SIZE_MULT)) * 100)), step=5,
                            help="정상 진입 비중의 몇 %로 살지(11-29 조정값 70%).")
            s1, s2 = st.columns(2)
            with s1:
                v13_fast = st.number_input("v1.3 단기 EMA", min_value=2, max_value=60,
                                           value=int(engine.get_params()["v13_ema_fast"]), step=1)
                v13_slow = st.number_input("v1.3 장기 EMA", min_value=5, max_value=120,
                                           value=int(engine.get_params()["v13_ema_slow"]), step=1)
            with s2:
                v13_confirm = st.number_input("v1.3 확인 이평(SMA)", min_value=0, max_value=200,
                                              value=int(engine.get_params()["v13_confirm_ma"]), step=5,
                                              help="0 이면 확인 이평을 쓰지 않습니다.")
                v13_atr = st.number_input("v1.3 ATR 스탑 배수", min_value=0.5, max_value=10.0,
                                          value=float(engine.get_params()["v13_atr_mult"]), step=0.5,
                                          help="ATR(14) × 배수만큼 고점에서 떨어지면 청산합니다.")
            g1, g2 = st.columns(2)
            with g1:
                gap_guard = st.checkbox("시가 갭 추격 금지", value=bool(limits["gap_guard"]))
                max_gap = st.number_input("갭 한도(±%)", min_value=0.5, max_value=20.0,
                                          value=float(limits["max_gap_pct"]), step=0.5,
                                          help="당일 시가가 전일 종가 대비 이 이상 벌어지면 매수를 건너뜁니다.")
                rsi_guard = st.checkbox("RSI 과매X 구간 매수 금지", value=bool(limits["rsi_guard"]))
                rsi_over = st.number_input("RSI 과열 임계치", min_value=50.0, max_value=95.0,
                                           value=float(limits["rsi_overbought"]), step=1.0)
            with g2:
                trail_on = st.checkbox("고점 추적 트레일링 스탑", value=bool(limits["trailing_stop"]))
                trail_pct = st.number_input("고점 대비 하락 허용(%)", min_value=0.3, max_value=20.0,
                                            value=float(limits["trailing_stop_pct"]), step=0.1)
                trail_act = st.number_input("트레일링 활성 수익(%)", min_value=0.0, max_value=20.0,
                                            value=float(limits["trailing_activate_pct"]), step=0.1)
                consec_on = st.checkbox("연속 손실 시 당일 매수 중지", value=bool(limits["consec_loss_pause"]))
                consec_limit = st.number_input("연속 손실 한도(회)", min_value=1, max_value=20,
                                               value=int(limits["consec_loss_limit"]), step=1)

        unlock = st.checkbox("🔴 실전 주문 잠금 해제 (실제 주문 전송 허용)", value=bool(SNAP["unlocked"]),
                             help="켜면 선택한 브로커로 실제 주문이 나갑니다.")
        confirm = st.checkbox("위험을 이해했습니다. 실제 계좌로 주문이 전송될 수 있음에 동의합니다.",
                              value=False)
        if st.form_submit_button("💾 안전장치 저장"):
            db.set_settings({
                "strategy_version": strat,
                "v13_ema_fast": int(v13_fast),
                "v13_ema_slow": int(v13_slow),
                "v13_confirm_ma": int(v13_confirm),
                "v13_atr_mult": round(float(v13_atr), 2),
                "max_order_usd": round(float(max_order_usd), 2),
                "max_order_krw": int(max_order_krw),
                "daily_loss_pct": round(float(daily_loss), 2),
                "duplicate_minutes": int(dup_min),
                "stale_max_age_min": int(stale_min),
                "gap_guard": "true" if gap_guard else "false",
                "max_gap_pct": round(float(max_gap), 2),
                "rsi_guard": "true" if rsi_guard else "false",
                "rsi_overbought": round(float(rsi_over), 2),
                "trailing_stop": "true" if trail_on else "false",
                "trailing_stop_pct": round(float(trail_pct), 2),
                "trailing_activate_pct": round(float(trail_act), 2),
                "consec_loss_pause": "true" if consec_on else "false",
                "consec_loss_limit": int(consec_limit),
                "v14_risk_per_trade_pct": round(float(v14_risk), 2),
                "v14_heat_pct": round(float(v14_heat), 2),
                "regime_defensive": "true" if regime_def else "false",
                "regime_trail_mult": round(float(regime_trail), 2),
                "regime_block_entries": "true" if regime_block else "false",
                "regime_period": int(regime_period),
                "v20_min_hold_days": int(v20_min_hold),
                "v21_oversold_rsi": round(float(v21_rsi), 2),
                "v21_dip_size_mult": round(float(v21_mult) / 100.0, 2),
                "bot_budget_krw": int(budget_krw),
                "bot_budget_usd": round(int(budget_krw) / RATE, 2),
                "force_dry_run": "true" if force_dry else "false",
                "kill_switch": "true" if kill else "false",
            })
            db.set_budget_cap(BROKER, round(int(budget_krw) / RATE, 2))
            if unlock != bool(SNAP["unlocked"]):
                if unlock and not confirm:
                    st.error("잠금 해제에는 아래 동의 체크가 필요합니다. 나머지 항목만 반영했습니다.")
                else:
                    safety.set_live_unlock(unlock, BROKER)
                    st.warning(f"실전 잠금을 {'해제' if unlock else '잠금'}했습니다.")
            st.success(f"안전장치를 저장했습니다. 봇 예산 상한 {int(budget_krw):,}원 "
                       f"(${round(int(budget_krw) / RATE, 2):,.2f})")
            clear_cache()

    risk_state = db.get_risk_state(BROKER)
    if risk_state.get("paused") or int(risk_state.get("consecutive_losses") or 0):
        st.caption(f"연속 손실 {risk_state.get('consecutive_losses')}회 · "
                   f"일시정지 {'ON' if risk_state.get('paused') else 'OFF'} "
                   f"(날짜가 바뀌면 자동 리셋)")
        if st.button("↺ 연속 손실 기록 초기화", key="reset_risk"):
            db.set_risk_paused(BROKER, False, None)
            db.register_trade_result(BROKER, 0.01, limit=limits["consec_loss_limit"])
            st.success("연속 손실 기록을 초기화했습니다.")
            st.rerun()

    st.markdown("##### 📋 최근 주문/차단 기록")
    orders = db.get_orders(limit=15, broker=BROKER)
    if orders:
        st.dataframe(pd.DataFrame([{
            "시각": o["created_at"], "종목": o["symbol"], "구분": o["side"],
            "수량": f"{o['qty']:g}", "가격": o["price"], "상태": o["status"],
            "드라이런": "Y" if o["dry_run"] == "Y" else "N", "메시지": (o.get("message") or "")[:70],
        } for o in orders]), **FW, hide_index=True)
        st.download_button("⬇️ 주문 기록 CSV", data=csv_bytes(pd.DataFrame(orders)),
                           file_name=f"quantbot_orders_{datetime.now():%Y%m%d}.csv",
                           mime="text/csv", key="dl_orders")
    else:
        st.caption("주문 기록이 없습니다.")

    # v1.5: 결과가 확정되지 않은 주문 — 같은 종목 재주문이 자동으로 막힌다.
    unresolved = safety.unresolved_orders(BROKER)
    if unresolved:
        st.warning(
            f"⚠️ 미확정 주문 {len(unresolved)}건 — 체결 여부를 확인해야 합니다. "
            "확인 전에는 같은 종목 주문이 안전장치로 차단됩니다."
        )
        st.dataframe(pd.DataFrame([{
            "시각": o.get("created_at"), "종목": o.get("symbol"), "구분": o.get("side"),
            "수량": o.get("qty"), "가격": o.get("price"), "상태": o.get("status"),
            "주문번호": o.get("order_id") or "-", "멱등키": o.get("client_order_id") or "-",
        } for o in unresolved]), **FW, hide_index=True)
        if st.button("✅ 증권사 앱에서 확인 완료 (이 주문은 더 이상 추적하지 않음)",
                     key="resolve_unresolved"):
            for o in unresolved:
                db.update_order(o["id"], status="RESOLVED_MANUAL",
                                message="사용자가 증권사 앱에서 직접 확인 후 종결")
            st.success("미확정 주문을 종결 처리했습니다. 다음 사이클부터 주문이 재개됩니다.")
            st.rerun()

        # v1.9.1: 실제 체결을 원장에 반영 — 결과 불명 주문을 방치하면 봇 현금·보유가
        # 실제 계좌와 어기지므로, 사용자가 확인한 수량·가격으로만 맞춘다(재주문 없음).
        with st.expander("🧾 증권사 앱에서 확인한 실제 체결을 봇 원장에 반영"):
            st.caption("결과 불명 주문은 봇이 자동으로 확정할 수 없습니다. 앱의 체결 내역을 그대로 "
                       "입력하면 현금·보유가 계좌와 같아집니다. **주문은 다시 전송되지 않습니다.**")
            labels = {o["id"]: (f"{o['created_at']} · {o['symbol']} {o['side']} "
                                f"{float(o.get('qty') or 0):g}주 (상태 {o['status']})")
                      for o in unresolved}
            # v1.9.2: 인덱스(range) 대신 주문 행 id 를 쓴다 — 목록이 줄어들어도 이전 선택이
            # 범위를 벗어나 'selectbox 값 오류'로 탭이 죽지 않는다.
            pick = st.selectbox("대상 주문", options=list(labels.keys()),
                                format_func=lambda i: labels.get(i, str(i)), key="mf_pick")
            o = next((row for row in unresolved if row["id"] == pick), unresolved[0])
            f1, f2, f3 = st.columns(3)
            with f1:
                mf_qty = st.number_input("실제 체결 수량(주)", min_value=0.0,
                                         value=float(o.get("qty") or 0.0), step=0.001, key="mf_qty")
            with f2:
                mf_px = st.number_input("실제 체결 평균가($)", min_value=0.0,
                                        value=float(o.get("price") or 0.0), step=0.01, key="mf_px")
            with f3:
                mf_fee = st.number_input("수수료($, 0이면 자동 계산)", min_value=0.0,
                                         value=0.0, step=0.01, key="mf_fee")
            if mf_qty <= 0:
                st.caption("체결이 **없었다면** 위의 '확인 완료' 버튼으로 종결하세요(원장 변화 없음).")
            elif st.button("이 체결을 원장에 반영", key="mf_apply"):
                try:
                    out = engine.record_manual_fill(
                        BROKER, o["symbol"], o["side"], mf_qty, mf_px,
                        fee=(mf_fee if mf_fee > 0 else None),
                        note=f"{o.get('order_id') or o.get('client_order_id') or '주문'}",
                        order_row_id=o["id"],
                    )
                    st.success(f"반영 완료 — {o['symbol']} {o['side']} {mf_qty:g}주 @ "
                               f"${mf_px:,.2f} (실현손익 ${out.get('pnl', 0):+,.2f})")
                    clear_cache()
                    st.rerun()
                except Exception as exc:
                    st.error(f"반영 실패: {exc}")

    # v1.8: 실전 전환 준비 체크리스트 & 드라이런 리허설 (주문 전송 없음)
    st.markdown("---")
    st.markdown("#### 🚦 실전 전환 준비 체크리스트 (드라이런 리허설)")
    st.caption("공인 IP → OAuth 토큰 → 읽기 전용 잔고 → 격리 한도 → 주문 페이로드 순서로 점검합니다. "
               "**실제 주문은 전혀 전송되지 않습니다.**")
    c1, c2 = st.columns([1, 3])
    with c1:
        dry_symbol = st.text_input("리허설 종목", value="AAPL", key="cutover_symbol")
        dry_usd = st.number_input("리허설 금액($)", min_value=1.0, max_value=100.0,
                                  value=5.0, step=1.0, key="cutover_usd")
    with c2:
        st.write("")
        if st.button("🧪 실전 전환 리허설 실행", key="cutover_run"):
            with st.spinner("점검 중... (토큰 발급·잔고 조회 포함)"):
                st.session_state["cutover"] = diagnostics.cutover_readiness(
                    BROKER, symbol=dry_symbol.strip().upper() or "AAPL", notional_usd=float(dry_usd))
    cut = st.session_state.get("cutover")
    if cut:
        s2 = cut["summary"]
        st.caption(f"실행 {cut['generated_at']} · PASS {s2['PASS']} / WARN {s2['WARN']} / "
                   f"FAIL {s2['FAIL']} / SKIP {s2['SKIP']}")
        st.dataframe(pd.DataFrame([{
            "단계": c["name"], "상태": c["status"], "근거": c["detail"], "안내": c["hint"],
        } for c in cut["checks"]]), **FW, hide_index=True)
        if cut["ok"]:
            st.success("치명적 실패 없음 — 잠금을 해제하기 전에 실주문 1건(최소 금액)으로 최종 확인하세요.")
        else:
            st.error("실패 항목이 있습니다. 위 근거를 해결하기 전에는 실전 잠금을 해제하지 마세요.")
        st.caption(cut.get("next", ""))
        with st.expander("드라이런 주문 페이로드(전송 안 함)"):
            st.json(cut.get("detail", {}))

    events = db.get_safety_events(limit=8)
    if events:
        with st.expander("🛡️ 안전장치 이벤트 로그"):
            st.dataframe(pd.DataFrame([{
                "시각": e["created_at"], "브로커": e["broker"], "수준": e["level"],
                "규칙": e["rule"], "내용": e["detail"],
            } for e in events]), **FW, hide_index=True)

# ===========================================================================
# 탭 4 — 백테스트
# ===========================================================================
with tab_back:
    st.subheader("🧪 정직한 백테스트 — 수수료·슬리피지 차감, IS/OOS 분리, SPY 비교")
    st.caption(
        "v1.9(집중 제한 70%/3종목 + VIX 급등 필터) vs v1.4(ATR 역비중 사이징 + 열 상한 + 약세장 트레일) "
        "vs v1.3(EMA10/30+SMA50+ATR 샹들리에) vs v1.2 Guarded vs v1.2 Alpha vs SPY 보유를 같은 비용 조건에서 비교합니다. "
        "앞 70%는 In-Sample(규칙을 고르는 구간), 뒤 30%는 Out-of-Sample(검증 구간)이며 "
        "OOS 구간도 과거 봉으로 지표를 예열하고, 백테스트는 일봉 종가 기준입니다."
    )
    with st.form("backtest_form"):
        b1, b2, b3 = st.columns(3)
        with b1:
            bt_universe = st.text_input("백테스트 유니버스 (콤마)", value=",".join(engine.UNIVERSE))
            bt_cash = st.number_input("초기 자본($)", min_value=10.0, max_value=1_000_000.0,
                                      value=37.40, step=10.0)
        with b2:
            bt_fee = st.number_input("수수료(편도 bps)", min_value=0.0, max_value=200.0,
                                     value=10.0, step=1.0, help="10 bps = 0.10%")
            bt_slip = st.number_input("슬리피지(편도 bps)", min_value=0.0, max_value=500.0,
                                      value=10.0, step=1.0)
        with b3:
            bt_split = st.slider("In-Sample 비중(%)", min_value=50, max_value=85, value=70, step=5)
            bt_guards = st.checkbox("Guarded(방어 장치) 비교 포함", value=True)
        run_bt = st.form_submit_button("▶ 백테스트 실행 (네트워크 사용)")

    if run_bt:
        syms = [s.strip().upper() for s in bt_universe.split(",") if s.strip()]
        with st.spinner("일봉 데이터 수집 및 시뮬레이션 중... (첫 실행은 10-30초)"):
            try:
                st.session_state["bt_result"] = backtester.run_backtest(
                    universe=syms,
                    params={"fee_bps": float(bt_fee), "slippage_bps": float(bt_slip),
                            "split_ratio": float(bt_split) / 100.0},
                    initial_cash=float(bt_cash),
                    v13_params={"fee_bps": float(bt_fee), "slippage_bps": float(bt_slip),
                                "split_ratio": float(bt_split) / 100.0,
                                "ma_type": "ema", "fast": 10, "slow": 30,
                                "confirm_period": 50, "atr_stop_mult": 3.0,
                                "atr_trail_mult": 3.0, "take_profit_pct": None,
                                "trailing_stop_pct": 0.0, "trend_exit_requires_loss": True},
                    v14_params={"fee_bps": float(bt_fee), "slippage_bps": float(bt_slip),
                                "split_ratio": float(bt_split) / 100.0,
                                "risk_per_trade_pct": float(v14_risk),
                                "portfolio_heat_pct": float(v14_heat),
                                "regime_defensive": True,
                                "regime_trail_mult": float(regime_trail),
                                "regime_block_entries": bool(regime_block),
                                "regime_period": int(regime_period)},
                    v17_params={"fee_bps": float(bt_fee), "slippage_bps": float(bt_slip),
                                "split_ratio": float(bt_split) / 100.0,
                                "sector_cap_pct": float(db.get_float_setting(
                                    "sector_cap_pct", safety.DEFAULT_SECTOR_CAP_PCT)),
                                "sector_max_positions": int(db.get_float_setting(
                                    "sector_max_positions", safety.DEFAULT_SECTOR_MAX_POSITIONS)),
                                "corr_cluster": db.get_bool_setting(
                                    "corr_cluster", safety.DEFAULT_CORR_CLUSTER),
                                "vix_filter": db.get_setting("vix_filter", safety.DEFAULT_VIX_FILTER)},
                )
            except Exception as exc:
                st.error(f"백테스트 실패: {exc}")

    bt = st.session_state.get("bt_result")
    if bt:
        if not bt.get("ok"):
            st.error(bt.get("error") or "백테스트를 실행할 수 없습니다.")
            if bt.get("missing"):
                st.caption("데이터 없음: " + ", ".join(bt["missing"]))
        else:
            st.caption(f"실행 {bt['generated_at']} · 유니버스 {', '.join(bt['universe'])} · "
                       f"벤치마크 {bt['benchmark']} · 초기 ${bt['initial_cash']:,.2f}")
            if bt.get("missing"):
                st.warning("데이터를 못 받아 제외된 종목: " + ", ".join(bt["missing"]))

            rows = []
            labels = {"v19": "v1.9 (현행·집중제한+VIX)", "v14": "v1.4", "v13": "v1.3",
                      "guarded": "v1.2 Guarded", "alpha": "v1.2 Alpha", "spy": "SPY 보유"}
            for period, pname in (("in_sample", "In-Sample (앞 70%)"),
                                  ("out_of_sample", "Out-of-Sample (뒤 30%)")):
                block = bt["periods"].get(period) or {}
                for key in ("v19", "v14", "v13", "guarded", "alpha", "spy"):
                    if key not in block:
                        continue
                    m = block[key]
                    rows.append({
                        "구간": pname, "전략": labels[key],
                        "기간": f"{block['start']} ~ {block['end']}",
                        "수익률(%)": m["total_return_pct"],
                        "CAGR(%)": m["cagr_pct"],
                        "Sharpe": m["sharpe"],
                        "Sortino": m.get("sortino"),
                        "Calmar": m.get("calmar"),
                        "MDD(%)": m["mdd_pct"],
                        "Profit Factor": m["profit_factor"] if m["trades"] else None,
                        "승률(%)": m["win_rate_pct"] if m["trades"] else None,
                        "거래": m["trades"],
                        "보유일": m.get("avg_hold_days"),
                        "비용(%)": m.get("costs_pct"),
                        "최종자산($)": m["final_equity"],
                    })
            df_bt = pd.DataFrame(rows)
            st.dataframe(df_bt, **FW, hide_index=True)
            st.download_button("⬇️ 백테스트 결과 CSV", data=csv_bytes(df_bt),
                               file_name=f"quantbot_backtest_{datetime.now():%Y%m%d}.csv",
                               mime="text/csv", key="dl_backtest")

            for period, pname in (("in_sample", "In-Sample"), ("out_of_sample", "Out-of-Sample")):
                series = (bt.get("series") or {}).get(period)
                if not series:
                    continue
                sdf = pd.DataFrame({
                    "날짜": series["dates"],
                    "v1.9": series.get("v19") or series.get("v14") or series["guarded"],
                    "v1.4": series.get("v14") or series.get("v13") or series["guarded"],
                    "v1.3": series.get("v13") or series["guarded"],
                    "v1.2 Guarded": series["guarded"],
                    "v1.2 Alpha": series["alpha"],
                    "SPY 보유": series["spy"],
                })
                long_df = sdf.melt(id_vars="날짜", var_name="전략", value_name="자산($)")
                fig = px.line(long_df, x="날짜", y="자산($)", color="전략",
                              title=f"{pname} 자산 곡선 (수수료·슬리피지 반영)")
                fig.update_layout(template=PLOTLY_TEMPLATE, height=330,
                                  margin=dict(l=10, r=10, t=45, b=10))
                ticks = series["dates"][::max(1, len(series["dates"]) // 8)]
                fig.update_xaxes(type="category", tickmode="array", tickvals=ticks,
                                 ticktext=[d[2:7].replace("-", "/") for d in ticks])
                st.plotly_chart(fig, **FW)

            # v1.7: 워크포워드 검증(폴드별) + 블록 부트스트랩 신뢰구간
            wf = bt.get("walk_forward") or {}
            if wf.get("folds"):
                st.markdown("#### 🔁 워크포워드 검증 (In-Sample 구간만 · 미래 정보 없음)")
                summ = wf["summary"]
                base_s = summ.get("base") or {}
                w1, w2, w3, w4 = st.columns(4)
                w1.metric("검증 폴드", f"{summ.get('folds', 0)}개 · {summ.get('mode')}")
                w2.metric("폴드 평균 수익", f"{base_s.get('avg_return_pct', 0):+.2f}%")
                w3.metric("폴드 평균 Sharpe", f"{base_s.get('avg_sharpe', 0):.2f}")
                w4.metric("최악 폴드 MDD", f"{base_s.get('worst_mdd_pct', 0):.2f}%")
                st.caption(
                    f"학습 {summ.get('train_days')}일 → 검증 {summ.get('test_days')}일, "
                    f"{summ.get('step_days')}일씩 이동 · "
                    f"플러스 폴드 {base_s.get('positive_folds', 0)}/{base_s.get('folds', 0)} · "
                    f"폴드 평균 거래 {base_s.get('avg_trades', 0)}건"
                )
                fold_rows = []
                for f in wf["folds"]:
                    tm, vm = f["train_base"], f["test_base"]
                    fold_rows.append({
                        "폴드": f["fold"], "학습 구간": f"{f['train'][0]}~{f['train'][1]}",
                        "검증 구간": f"{f['test'][0]}~{f['test'][1]}",
                        "학습 수익(%)": tm["total_return_pct"], "검증 수익(%)": vm["total_return_pct"],
                        "검증 Sharpe": vm["sharpe"], "검증 MDD(%)": vm["mdd_pct"],
                        "검증 거래": vm["trades"], "검증 승률(%)": vm["win_rate_pct"],
                        "학습에서 고른 값": f.get("chosen") or "-",
                        "검증(WFE%)": f.get("wfe_chosen") if f.get("wfe_chosen") is not None else f.get("wfe_base"),
                    })
                df_wf = pd.DataFrame(fold_rows)
                st.dataframe(df_wf, **FW, hide_index=True)
                st.download_button("⬇️ 워크포워드 결과 CSV", data=csv_bytes(df_wf),
                                   file_name=f"quantbot_walkforward_{datetime.now():%Y%m%d}.csv",
                                   mime="text/csv", key="dl_walkforward")
                if summ.get("avg_wfe_pct") is not None:
                    st.caption(f"평균 워크포워드 효율(WFE) {summ['avg_wfe_pct']:+.1f}% — "
                               "100% 이상이면 학습에서 고른 값이 검증에서도 같은 폭으로 통했다는 뜻입니다. "
                               "음수 폴드는 그 구간에서 규칙이 통하지 않았다는 정직한 신호입니다.")
            elif wf.get("error"):
                st.caption(f"워크포워드 생략: {wf['error']}")

            boot = bt.get("bootstrap") or {}
            if boot.get("ok"):
                st.markdown("#### 🎲 블록 부트스트랩 (1,000회 재추출 — 성과가 우연인지)")
                p = boot["percentiles"]
                b1, b2, b3, b4 = st.columns(4)
                b1.metric("총수익 p5 ~ p95",
                          f"{p['total_return_pct']['p5']:+.1f}% ~ {p['total_return_pct']['p95']:+.1f}%")
                b2.metric("Sharpe p5 ~ p95",
                          f"{p['sharpe']['p5']:.2f} ~ {p['sharpe']['p95']:.2f}")
                b3.metric("MDD p95(악조건)", f"{p['mdd_pct']['p95']:.1f}%")
                b4.metric("손실 확률", f"{boot['total_return_pct']['prob_negative_pct']:.1f}%")
                st.caption(f"블록 {boot['block']}일 · seed {boot['seed']} · "
                           f"관측 {boot['observations']}일 · 재현 가능(같은 seed = 같은 결과)")
                dist = pd.DataFrame({
                    "총수익(%)": [p["total_return_pct"][k] for k in
                                  ("p5", "p25", "p50", "p75", "p95")],
                    "Sharpe": [p["sharpe"][k] for k in ("p5", "p25", "p50", "p75", "p95")],
                    "MDD(%)": [p["mdd_pct"][k] for k in ("p5", "p25", "p50", "p75", "p95")],
                }, index=["p5", "p25", "p50", "p75", "p95"])
                st.dataframe(dist, **FW)

            st.info(bt["disclaimer"])
            with st.expander("⚙️ 사용된 파라미터"):
                st.json(bt["params"])

    # ===================================================================
    # v2.5 — 🔁 AI 자가개선 연습장 (Trading Loop)
    #   ① 손실로 끝난 거래만 모아 원인별로 묶고
    #   ② 손실이 가장 큰 원인에 맞는 규칙 **하나만** 바꿔 학습 창에서 다시 시험(최대 5회)
    #   ③ 고칠 때 쓰지 않은 마지막 1년(봉인 OOS)에서 딱 1회 확인 — 나빠지면 '과적합 경고'
    #   실전 잠금·주문·원장과 무관한 시뮬레이션이다(첫 화면 4요소는 건드리지 않는다).
    # ===================================================================
    st.markdown("---")
    st.markdown("#### 🔁 AI 자가개선 연습장 (Trading Loop) · v2.5")
    st.caption(
        "잃은 거래만 모아 '왜 잃었는지'를 원인별로 묶고, 그 원인에 맞는 규칙 **하나만** 바꿔 학습 창에서 "
        "다시 시험합니다(최대 5회). 고칠 때 쓰지 않은 **마지막 1년(봉인 OOS)** 에서 딱 한 번 확인해 "
        "수정 전 · 수정 후 · 단순 보유를 나란히 보여 줍니다. 실제 주문은 나가지 않습니다."
    )
    with st.expander("연습장 열기 — 종목 고르고 실행", expanded=False):
        tl_c1, tl_c2, tl_c3 = st.columns([2, 2, 3])
        with tl_c1:
            tl_choice = st.selectbox(
                "실험 종목", ["QQQ", "SPY", "AAPL", "SCHD", "NVDA", "MSFT", "직접 입력"],
                index=0, key="tl_ticker_choice",
                help="이 종목 하나만 사고팔며 규칙을 시험합니다(SPY는 시장 기준으로만 사용).",
            )
        with tl_c2:
            tl_custom = st.text_input("직접 입력 티커", value="", placeholder="예: TSLA",
                                      key="tl_ticker_custom",
                                      disabled=tl_choice != "직접 입력")
        with tl_c3:
            st.caption(
                f"초기 자본은 위 백테스트와 같습니다(${bt_cash:,.2f} · 수수료 {bt_fee:g}bps · "
                f"슬리피지 {bt_slip:g}bps). 가운데 구간에서 규칙을 고치고, 마지막 1년은 검증용으로 남겨 둡니다."
            )
        st.caption("⏱️ 보통 10~40초 걸립니다(종목 일봉 5년 + VIX를 내려받습니다).")
        tl_run = st.button("▶ 연습장 실행 (네트워크 사용)", key="run_trading_loop",
                           type="primary", **FW)
        if tl_run:
            tl_pick = (tl_choice if tl_choice != "직접 입력"
                       else (tl_custom or "").strip().upper())
            with st.spinner("학습 창에서 손실 원인을 찾고 규칙을 하나씩 바꿔 보는 중..."):
                try:
                    st.session_state["tl_result"] = trading_loop.run_trading_loop(
                        [tl_pick], initial_cash=float(bt_cash),
                        fee_bps=float(bt_fee), slippage_bps=float(bt_slip))
                except Exception as exc:      # noqa: BLE001 — 화면에 이유를 보여 준다
                    st.session_state["tl_result"] = {"ok": False, "error": f"연습장 실행 실패: {exc}"}
        tl_res = st.session_state.get("tl_result")
        if tl_res:
            if not tl_res.get("ok"):
                st.error(tl_res.get("error") or "연습장을 실행할 수 없습니다.")
                if tl_res.get("missing"):
                    st.caption("데이터 없음: " + ", ".join(tl_res["missing"]))
            else:
                _win = tl_res["windows"]
                st.caption(
                    f"실행 {tl_res['generated_at']} · 종목 {tl_res['ticker']} · {tl_res['elapsed_sec']}초 · "
                    f"데이터 {_win['total_days']}일(예열 {_win['warmup_days']}일은 거래 안 함)"
                )
                _w1, _w2, _w3 = st.columns(3)
                _w1.metric("학습 창 (규칙을 고치는 구간)", f"{_win['train_days']}일",
                           f"{_win['train_start']} ~ {_win['train_end']}", delta_color="off")
                _w2.metric("봉인 OOS (고칠 때 안 씀)", f"{_win['oos_days']}일",
                           f"{_win['oos_start']} ~ {_win['oos_end']}", delta_color="off")
                _base, _tuned = tl_res["baseline"], tl_res["tuned"]
                _w3.metric("학습 창 수익률 (수정 전 → 수정 후)",
                           f"{_base['total_return_pct']:+.2f}% → {_tuned['total_return_pct']:+.2f}%",
                           f"거래 {_base['trades']}건 기준", delta_color="off")

                st.markdown("##### ① 잃은 이유 (학습 창 · 손실 거래만)")
                if not tl_res["loss_trades"]:
                    st.info("학습 창에서 손실로 끝난 거래가 없습니다 — 고칠 원인이 없습니다.")
                else:
                    st.caption(
                        f"손실 거래 {tl_res['loss_trades']}건 · 합계 {tl_res['total_loss_usd']:,.2f}달러 "
                        "— 손실이 큰 원인부터 순서대로 고칩니다."
                    )
                    _bucket_rows = []
                    for _b in tl_res["loss_buckets"]:
                        if not _b["count"]:
                            continue
                        _bucket_rows.append({
                            "잃은 이유": _b["bucket"],
                            "거래": _b["count"],
                            "손실($)": _b["loss_usd"],
                            "손실 비중(%)": _b["share_pct"],
                            "평균 손실률(%)": _b["avg_pnl_pct"],
                            "고칠 규칙": (_b.get("rule") or {}).get("label") or "-",
                        })
                    if _bucket_rows:
                        st.dataframe(pd.DataFrame(_bucket_rows), **FW, hide_index=True)
                    for _b in tl_res["loss_buckets"]:
                        if _b["count"] and _b["examples"]:
                            st.caption(f"· {_b['bucket']}: " + " | ".join(_b["examples"]))

                st.markdown("##### ② 규칙을 하나씩 바꿔 다시 시험 (최대 5회)")
                if tl_res["steps"]:
                    _step_rows = [{
                        "회차": _s["iteration"],
                        "바꾼 규칙 (하나만)": _s["changed_rule"],
                        "왜": _s["bucket"],
                        "학습 수익률(%)": _s["return_pct"],
                        "Sharpe": _s["sharpe"],
                        "MDD(%)": _s["mdd_pct"],
                        "거래": _s["trade_count"],
                        "채택": "✅ 채택" if _s["accepted"] else "❌ 기각",
                    } for _s in tl_res["steps"]]
                    st.dataframe(pd.DataFrame(_step_rows), **FW, hide_index=True)
                    st.caption(f"멈춘 이유: {tl_res['stop_reason']}")
                    st.download_button(
                        "⬇️ 연습장 기록 CSV",
                        data=csv_bytes(pd.DataFrame(_step_rows)),
                        file_name=f"quantbot_trading_loop_{datetime.now():%Y%m%d}.csv",
                        mime="text/csv", key="dl_trading_loop", **FW,
                    )
                else:
                    st.caption("규칙을 바꿔 볼 손실 거래가 없었습니다.")
                if tl_res["changed_rules"]:
                    st.markdown("**채택된 규칙 변경** — " + " · ".join(
                        f"{v['label']} ({k} {v['from']:g} → {v['to']:g})"
                        for k, v in tl_res["changed_rules"].items()))

                st.markdown("##### ③ 봉인 OOS 1년 검증 (수정 전 vs 수정 후 vs 단순 보유)")
                _oos = tl_res["oos"]
                _ob, _ot, _bh = _oos["baseline"], _oos["tuned"], _oos["buy_hold"]
                st.markdown(
                    f"**판정: {tl_res['verdict']}** — 수정 전 {_ob['total_return_pct']:+.2f}% · "
                    f"수정 후 {_ot['total_return_pct']:+.2f}% · 단순 보유 {_bh['total_return_pct']:+.2f}% "
                    f"({_oos['buy_hold_symbol']} 그냥 사서 들고 있기)"
                )
                if tl_res["overfit_warning"]:
                    st.warning(tl_res["verdict_reason"])
                elif tl_res["verdict"] == "OOS 검증 통과":
                    st.success(tl_res["verdict_reason"])
                else:
                    st.info(tl_res["verdict_reason"])
                _oos_rows = []
                for _label, _m, _n in (("수정 전 (기존 규칙)", _ob, _oos["baseline_trade_count"]),
                                       ("수정 후 (연습장 규칙)", _ot, _oos["tuned_trade_count"]),
                                       (f"단순 보유 ({_oos['buy_hold_symbol']})", _bh, 0)):
                    _oos_rows.append({
                        "구분": _label,
                        "수익률(%)": _m["total_return_pct"],
                        "Sharpe": _m["sharpe"],
                        "MDD(%)": _m["mdd_pct"],
                        "거래": _n if _n else _m["trades"],
                        "최종자산($)": _m["final_equity"],
                    })
                st.dataframe(pd.DataFrame(_oos_rows), **FW, hide_index=True)

                with st.expander("⚙️ 연습장이 제안한 파라미터 (자동 적용 안 됨)"):
                    st.json(tl_res["suggested_params"])
                    st.caption(tl_res["suggested_params"]["note"])
                    st.caption("학습 창에 쓰인 기준 파라미터: "
                               + ", ".join(f"{k}={v}" for k, v in tl_res["params_used"].items()))
                st.caption(tl_res["disclaimer"])

# ===========================================================================
# 탭 5 — 시스템 자가진단
# ===========================================================================
with tab_diag:
    st.subheader("🩺 시스템 자가진단")
    st.caption("DB 무결성·동시성 모드·스키마·원장 일치·안전 설정·서머타임 판정·로그 크기를 한 번에 점검합니다.")
    d1, d2 = st.columns([1, 3])
    with d1:
        net_check = st.checkbox("시세 신선도까지 확인(네트워크)", value=False)
        run_diag = st.button("▶ 자가진단 실행", key="run_diag", **FW)
    with d2:
        st.caption("▶ 를 누르면 현재 DB 상태를 읽기만 합니다(데이터 변경 없음).")
    if run_diag or "diag_result" in st.session_state:
        if run_diag:
            with st.spinner("점검 중..."):
                st.session_state["diag_result"] = diagnostics.run_self_check(
                    check_network=net_check, broker=BROKER)
        diag = st.session_state["diag_result"]
        sm = diag["summary"]
        k1, k2, k3 = st.columns(3)
        k1.metric("통과", f"{sm['PASS']}건")
        k2.metric("주의", f"{sm['WARN']}건")
        k3.metric("실패", f"{sm['FAIL']}건")
        icon = {"PASS": "✅", "WARN": "⚠️", "FAIL": "❌"}
        st.dataframe(pd.DataFrame([{
            "상태": icon.get(c["status"], c["status"]),
            "항목": c["name"],
            "결과": c["detail"],
            "조치": c["hint"],
        } for c in diag["checks"]]), **FW, hide_index=True, height=460)
        st.caption(f"점검 시각 {diag['generated_at']} · 이 점검은 읽기 전용입니다.")
    st.markdown("---")
    st.markdown("##### 📦 v1.2에서 자동으로 점검하는 항목")
    st.markdown(
        """
- **DB 무결성 / WAL 모드**: 봇 데몬과 대시보드가 동시에 써도 `database is locked`가 나지 않는지
- **스키마**: `positions.peak_price`, `decision_logs`, `bot_risk_state` 등 v1.2 컬럼 존재 여부
- **원장 일치**: `portfolio.cash` ↔ `bot_ledgers(PAPER).cash_usd`, 브로커별 예산 상한·투입액
- **안전 설정**: 예산·주문 한도·손실 한도·RSI/갭/트레일링 임계치가 유효한 값인지
- **서머타임 판정**: `zoneinfo(America/New_York)` 오프셋이 실제 날짜와 맞는지
- **로그·데이터 폴더**: 봇 로그 크기(5MB 순환), DB 폴더 쓰기 권한
"""
    )

# ===========================================================================
# 탭 6 — AI · 시스템 설정
# ===========================================================================
with tab_settings:
    st.subheader("⚙️ AI 모델 · 시스템 설정")
    st.write("클라우드 통합 키(OpenRouter/Groq) 또는 미니 PC 로컬 AI(Ollama)를 등록하면 "
             "뉴스 감성 분석과 매수 전 리스크 판정에 실제 LLM이 사용됩니다.")

    cloud_key_saved = db.get_setting("cloud_api_key", "")
    with st.form("ai_form"):
        st.markdown("### ☁️ 1. 클라우드 통합 AI")
        st.caption(f"저장된 키: `{db.mask_secret(cloud_key_saved) or '없음'}`")
        cloud_key = st.text_input("통합 API 키 (OpenRouter / Groq)", value="", type="password",
                                  placeholder="변경할 때만 입력 (비우면 기존 값 유지)")
        provider_options = ["OpenRouter", "Groq", "기타(OpenAI 호환)"]
        cur_provider = db.get_setting("cloud_provider", "OpenRouter")
        cloud_provider = st.selectbox("제공자 표기", provider_options,
                                      index=provider_options.index(cur_provider)
                                      if cur_provider in provider_options else 0)
        cloud_url = st.text_input("Base URL",
                                  value=db.get_setting("cloud_base_url", "https://openrouter.ai/api/v1"),
                                  help="Groq은 https://api.groq.com/openai/v1")
        model_options = [
            "meta-llama/llama-3.3-70b-instruct:free",
            "google/gemini-2.0-flash-exp:free",
            "qwen/qwen-2.5-72b-instruct:free",
            "llama-3.3-70b-versatile",
            "openai/gpt-4o-mini",
            "anthropic/claude-3.5-haiku",
        ]
        cur_model = db.get_setting("cloud_model", model_options[0])
        idx = model_options.index(cur_model) if cur_model in model_options else 0
        cloud_model = st.selectbox("분석 모델", model_options, index=idx)
        custom_model = st.text_input("직접 입력(선택)", value="", placeholder="위 목록에 없으면 모델 ID 입력")

        st.markdown("---")
        st.markdown("### 💻 2. 미니 PC 로컬 AI (Ollama)")
        use_local = st.checkbox("로컬 AI 사용 (1차 고속 필터, 비용 0원)",
                                value=db.get_bool_setting("use_local_ai", True))
        local_url = st.text_input("로컬 AI URL", value=db.get_setting("local_ai_url",
                                                                     "http://localhost:11434/v1"))
        local_model = st.text_input("로컬 모델명", value=db.get_setting("local_model", "qwen2.5:7b"))

        st.markdown("---")
        st.markdown("### 🔀 3. AI 호출 순서 (하이브리드 폴백)")
        chain_options = {"local_first": "로컬 우선 → 클라우드 폴백 (권장)",
                         "cloud_first": "클라우드 우선 → 로컬 폴백",
                         "off": "LLM 사용 안 함 (룰베이스만)"}
        cur_chain = db.get_setting("ai_chain", "local_first")
        chain_keys = list(chain_options.keys())
        ai_chain = st.radio("호출 체인", chain_keys,
                            index=chain_keys.index(cur_chain) if cur_chain in chain_keys else 0,
                            format_func=lambda k: chain_options[k],
                            help="로컬 Ollama가 느리거나 꺼져 있으면 자동으로 클라우드로 넘어갑니다. "
                                 "각 단계의 401/429/502·타임아웃도 다음 단계로 폴백합니다.")

        st.markdown("---")
        st.markdown("### 🧩 4. 집중 제한 · 변동성 필터 (v1.7)")
        st.caption("IS(2021-01~2026-04) 백테스트에서 채택한 기본값입니다. "
                   "같은 섹터/상관 군에 4종목이 몰리는 것을 막고, VIX 급등 구간에는 신규 매수만 멈춥니다.")
        cur_cap = db.get_float_setting("sector_cap_pct", safety.DEFAULT_SECTOR_CAP_PCT)
        cur_pos = int(db.get_float_setting("sector_max_positions", safety.DEFAULT_SECTOR_MAX_POSITIONS))
        cur_cluster = db.get_bool_setting("corr_cluster", safety.DEFAULT_CORR_CLUSTER)
        cur_thr = db.get_float_setting("corr_threshold", safety.DEFAULT_CORR_THRESHOLD)
        cur_vix = db.get_setting("vix_filter", safety.DEFAULT_VIX_FILTER) or "block"
        c1, c2 = st.columns(2)
        with c1:
            sector_cap = st.number_input("같은 군 합산 비중 상한(%) — 0이면 끔", min_value=0.0,
                                         max_value=100.0, value=float(cur_cap), step=5.0)
            sector_max = st.number_input("같은 군 최대 종목 수 — 0이면 끔", min_value=0,
                                         max_value=10, value=cur_pos, step=1)
        with c2:
            corr_cluster = st.checkbox("고상관 종목을 같은 군으로 묶기 (60일 상관)", value=cur_cluster)
            corr_thr = st.slider("상관 임계치", min_value=0.5, max_value=0.99,
                                 value=float(max(0.5, min(0.99, cur_thr))), step=0.01)
        vix_options = {"none": "끔", "block": "VIX 급등 시 신규 매수 중지 (채택값)",
                       "throttle": "VIX 급등 시 진입 리스크 절반", "trail": "VIX 급등 시 트레일 조임"}
        vix_keys = list(vix_options.keys())
        vix_filter = st.selectbox("VIX 필터", vix_keys,
                                  index=vix_keys.index(cur_vix) if cur_vix in vix_keys else 1,
                                  format_func=lambda k: vix_options[k])

        st.markdown("---")
        st.markdown("### ⚖️ 5. 매매 옵션")
        fractional = st.checkbox("소수점 매매 사용 (지원 브로커에서만)",
                                 value=db.get_bool_setting("fractional_trading", True))
        universe_text = st.text_input("감시 유니버스 (콤마 구분)",
                                      value=db.get_setting("universe", ",".join(engine.UNIVERSE)))
        interval_min = st.number_input("자동매매 루프 주기(분)", min_value=5, max_value=240,
                                       value=int(db.get_float_setting("cycle_interval_min", 15)), step=5)

        if st.form_submit_button("💾 설정 저장"):
            if cloud_key.strip():
                db.set_setting("cloud_api_key", cloud_key.strip())
            db.set_setting("cloud_provider", cloud_provider)
            db.set_setting("cloud_base_url", cloud_url.strip())
            db.set_setting("cloud_model", (custom_model.strip() or cloud_model))
            db.set_setting("use_local_ai", "true" if use_local else "false")
            db.set_setting("local_ai_url", local_url.strip())
            db.set_setting("local_model", local_model.strip())
            db.set_setting("ai_chain", ai_chain)
            db.set_setting("fractional_trading", "true" if fractional else "false")
            db.set_setting("universe", universe_text.strip())
            db.set_setting("cycle_interval_min", int(interval_min))
            db.set_setting("sector_cap_pct", float(sector_cap))
            db.set_setting("sector_max_positions", int(sector_max))
            db.set_setting("corr_cluster", "true" if corr_cluster else "false")
            db.set_setting("corr_threshold", round(float(corr_thr), 2))
            db.set_setting("vix_filter", vix_filter)
            # v2.2: 키·모델을 새로 저장했으니 공급자 쿨다운(429/인증오류)을 풀고 바로 재시도한다.
            ai_agent.clear_cooldowns()
            security.clear_cache()
            st.success("설정을 저장했습니다.")
            clear_cache()

    st.markdown("### 🔌 연결 테스트")
    tc1, tc2 = st.columns(2)
    with tc1:
        if st.button("⚡ 클라우드 키 테스트", key="cloud_test"):
            ok, msg = test_cloud_connection(
                db.get_setting("cloud_api_key", ""),
                db.get_setting("cloud_base_url", "https://openrouter.ai/api/v1"),
            )
            (st.success if ok else st.error)(msg)
    with tc2:
        if st.button("💻 로컬 AI(Ollama) 테스트", key="local_test"):
            ok, msg = test_local_connection(db.get_setting("local_ai_url", "http://localhost:11434/v1"))
            (st.success if ok else st.warning)(msg)

    cfg = get_llm_config()
    if cfg:
        st.caption(f"현재 1순위: {cfg['provider']} · {cfg['model']} · {cfg['base_url']}")
    else:
        st.caption("현재 LLM이 설정되지 않아 룰베이스 분석으로 동작합니다.")

    usage = db.get_ai_usage()
    u1, u2, u3, u4 = st.columns(4)
    u1.metric("오늘 LLM 호출", f"{usage['today_calls']}회")
    u2.metric("로컬 / 클라우드", f"{usage['calls_local']} / {usage['calls_cloud']}")
    u3.metric("누적 토큰", f"{usage['tokens_total']:,}")
    u4.metric("평균 응답", f"{usage['avg_latency_ms']:.0f}ms" if usage["calls_total"] else "-")
    if usage.get("last_error"):
        st.caption(f"마지막 LLM 오류: {usage['last_error']}")
    if st.button("↺ AI 사용량 집계 초기화", key="reset_ai_usage"):
        db.reset_ai_usage()
        st.success("AI 사용량 집계를 초기화했습니다.")
        st.rerun()

    st.markdown("---")
    st.subheader("🗂️ 데이터 · 이력")
    col_d1, col_d2 = st.columns(2)
    with col_d1:
        st.write("**전략 버전**")
        st.dataframe(pd.DataFrame([{
            "버전": v["version"], "이름": v["name"], "릴리즈": v["release_date"],
        } for v in db.get_strategy_versions()]), **FW, hide_index=True)
    with col_d2:
        st.write("**입금(DCA) 기록**")
        deposits = db.get_deposits(limit=10)
        if deposits:
            st.dataframe(pd.DataFrame([{
                "시각": d["timestamp"], "원화": f"{d['amount_krw']:,.0f}원",
                "달러": f"${d['amount_usd']:,.2f}", "환율": f"{d['exchange_rate']:,.2f}",
                "메모": d.get("note") or "",
            } for d in deposits]), **FW, hide_index=True)
        else:
            st.caption("입금 기록이 없습니다.")

    st.markdown("---")
    st.subheader("⬇️ 데이터 내보내기")
    e1, e2, e3 = st.columns(3)
    with e1:
        trade_rows = db.get_trades(limit=500, broker=BROKER)
        st.download_button("매매 이력 CSV", data=csv_bytes(pd.DataFrame(trade_rows)),
                           file_name=f"quantbot_trades_{datetime.now():%Y%m%d}.csv",
                           mime="text/csv", key="dl_settings_trades", **FW,
                           disabled=not trade_rows)
    with e2:
        log_rows = db.get_decision_logs(limit=1000, broker=BROKER)
        st.download_button("의사결정 로그 CSV", data=csv_bytes(pd.DataFrame(log_rows)),
                           file_name=f"quantbot_decisions_{datetime.now():%Y%m%d}.csv",
                           mime="text/csv", key="dl_settings_logs", **FW,
                           disabled=not log_rows)
    with e3:
        snap_rows = db.get_snapshots(limit=365, broker=BROKER)
        st.download_button("자산 추이 CSV", data=csv_bytes(pd.DataFrame(snap_rows)),
                           file_name=f"quantbot_equity_{datetime.now():%Y%m%d}.csv",
                           mime="text/csv", key="dl_settings_snaps", **FW,
                           disabled=not snap_rows)

    st.markdown("---")
    st.subheader("💾 DB 백업 · 복원")
    st.caption("체결·스냅샷·회고·설정이 모두 든 SQLite 파일 하나입니다. "
               "복원 전에 현재 DB를 `trading_backup_pre_restore_*.db`로 자동 보관하므로 되돌릴 수 있습니다.")
    bk1, bk2 = st.columns(2)
    with bk1:
        if st.button("🗄️ 지금 백업 파일 만들기", key="db_backup_make", **FW):
            st.session_state["db_backup"] = db.backup_database()
        made = st.session_state.get("db_backup")
        if made:
            if made["ok"]:
                st.success(f"백업 완료 · {made['bytes'] / 1024:.0f}KB · 무결성 {made['integrity'][0]}")
                with open(made["path"], "rb") as f:
                    st.download_button("⬇️ 백업 파일 다운로드(.db)", data=f.read(),
                                       file_name=os.path.basename(made["path"]),
                                       mime="application/octet-stream", key="db_backup_dl", **FW)
                st.caption(f"서버 경로: `{made['path']}`")
            else:
                st.error(f"백업 실패: {made['integrity']}")
    with bk2:
        st.write("**복원** — 백업 파일(.db)을 올리면 현재 DB를 교체합니다.")
        up = st.file_uploader("백업 파일 선택", type=["db", "zip"], key="db_restore_file")
        confirm_restore = st.checkbox("복원하면 현재 데이터가 백업본으로 바뀝니다 — 확인했습니다",
                                      key="db_restore_confirm")
        if up is not None and confirm_restore:
            if st.button("♻️ 복원 실행", key="db_restore_run", type="primary"):
                tmp_dir = os.path.join(os.path.dirname(db.DB_PATH), "_restore_upload")
                os.makedirs(tmp_dir, exist_ok=True)
                # v1.9.2: 업로드 파일명에 경로가 섮여 있어도(../ 등) 폴더 밖으로 나가지 않게 한다.
                safe_name = os.path.basename(str(getattr(up, "name", "") or "restore.db"))
                safe_name = safe_name.replace("\\", "_").replace("/", "_") or "restore.db"
                tmp_path = os.path.join(tmp_dir, safe_name)
                with open(tmp_path, "wb") as f:
                    f.write(up.getbuffer())
                res = db.restore_database(tmp_path)
                if res["ok"]:
                    st.success(f"복원 완료 · 안전 사본: {res.get('safety_copy')}")
                    clear_cache()
                    st.rerun()
                else:
                    st.error(f"복원 실패: {res.get('message')}")
    st.caption(f"DB 위치: {db.DB_PATH} · 기존 모의투자 기록(체결/스냅샷/회고/입금)은 그대로 보존됩니다. "
        "실전 브로커는 별도 원장(bot_ledgers)으로 분리되어 모의 기록과 섞이지 않습니다."
    )

    with st.expander(f"🗒️ {APP_VERSION} 업데이트 내역"):
        _recovered_at = db.get_setting("db_recovered_at", "")
        if _recovered_at:
            st.caption(
                f"🛠️ 마지막 DB 자동 복구: {_recovered_at} · 보존 파일 "
                f"`{db.get_setting('db_recovered_backup', '')}` · 사유 "
                f"{str(db.get_setting('db_recovered_reason', ''))[:120]}"
            )
        st.markdown(
            """
- **v2.5 AI 자가개선 연습장(Trading Loop)**: 손실 거래만 모아 원인별로 묶고(최대 손실 한도·VIX 진입·조기 트레일링·추세 역매수·횡보), 그 원인에 맞는 규칙 **하나만** 학습 창에서 바꿔 재시험(최대 5회)한 뒤, 고칠 때 쓰지 않은 **마지막 1년(봉인 OOS)** 에서 딱 1회 `수정 전 vs 수정 후 vs 단순 보유`를 비교 — 나빠지면 **과최적화 경고·채택 보류**, 거래 3건 미만이면 **판단 보류**. 실전 잠금·주문·원장과 무관한 시뮬레이션(파라미터 자동 적용 없음)
- **v2.4 극한 디버깅·퍼징**: 설정 NaN/∞ 오염(일일 손실 킬스위치·원화 한도가 조용히 꺼지던 문제), 환율 장애가 정상 환율을 덮어쓰던 문제, 미체결 매수 두 건이 동시 체결되면 현금이 마이너스 되던 문제, 손상 DB 자동 복구(`.corrupt-시각` 보존 + 화면 경고), 체결 반영 실패 이력 누락, 브로커 테스트 주소 전역 오염을 수정 — 무작위 퍼징 25사이클·HTTP 카오스·락 경합·한글 경로·KST 자정 검증 추가
- **v2.3 보안·안정성(ECC)**: 원장(주문·체결·안전장치) 비밀값 마스킹, SQL 식별자·조회 limit 검증, 화면 HTML 이스케이프, 브로커 실패 원인 보존
- **v2.2 감사·폴리싱**: 원클릭 .bat 폴스루(대시보드가 안 열리던 문제), DB 동시 시작 경합, AI 공급자 쿨다운, 환율 출처 표시, 서머타임 판정 교체
- **v2.1 적립(DCA) 원금·순수익 분리**: 누적 원금 / 평가자산 / 순수익 / TWR(시간가중)·단순 ROI·MWR 를 따로 계산 — 입금 때문에 늘어난 자산이 성과에 섞이지 않는다. 누적 원금 계단선 vs 총자산 곡선, 주간 5만 원 원클릭 적립 기록, 입금 이력 표 추가
- **v2.0 전략**: 최소 보유 5일(휩쏘 억제)·포지션당 리스크 3.0%·약세장 방어 트레일 1.75×ATR — IS·워크포워드에서 고르고 **봉인 OOS 1회**로 확인(+12.74%/Sharpe 1.30/MDD 9.72%)
- **v2.0 1분 프리플라이트**: 증권사 탭에서 버튼 한 번으로 공인 IP → 토큰 → 시세 → 잔고 → 드라이런 주문 페이로드 5단계 PASS/FAIL 점검(실주문 없음)
- **v2.0 다크모드 전수 보완**: 폼·입력창·드롭다운·태그·표·Plotly 차트·툴팁 알림까지 대비 점검
- **v1.7 워크포워드·부트스트랩**: 학습 504일 → 검증 126일 폴드 검증(WFE 포함), 일별 수익률 10일 블록 1,000회 부트스트랩(p5~p95·손실 확률)
- **v1.7 집중 제한**: 같은 섹터·상관 군(60일 상관 0.85↑) 합산 비중 70%·최대 3종목 — QQQ·SOXX·AAPL·NVDA·MSFT 동시 보유 방지
- **v1.7 VIX 필터**: VIX > 20일평균×1.3 또는 30 이면 신규 매수만 중지(보유 관리는 유지). 데이터 결측은 통과
- **v1.7 주문 취소**: 토스/한투/모의 취소 API + 20시간 미체결 자동 취소(부분체결분 선반영)
- **v1.8 DB 백업·복원**: SQLite 온라인 백업, 복원 전 자동 안전 사본, 무결성·스키마 검사
- **v1.8 비밀값 마스킹**: 로그·의사결정 로그·AI 회고·CSV 어디에도 API 키 평문 없음
- **v1.8 실전 전환 리허설**: 공인 IP → 토큰 → 잔고 → 한도 → 드라이런 페이로드 5단계
- **v1.9 릴리즈**: 버전 정합화(v1.9), 구버전 DB 마이그레이션 결함 2건 수정, 배포 패키지에 전체 테스트 포함
- **v1.4~v1.6 유지**: ATR 역비중 사이징·열 상한·약세장 트레일 / 주문 선기록·UNKNOWN 구분 / AI 폴백 체인
- **v1.2 유지**: 의사결정 로그, 시세 신선도·갭·RSI 가드, 트레일링 스탑, 연속 손실 휴식, CSV 내보내기
"""
        )
