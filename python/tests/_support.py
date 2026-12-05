"""신규 테스트(v1.4~v2.2) 공용 도구 — 임시 DB + 시세/일봉 모의 객체."""

import gc
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# v2.2: 테스트 프로세스가 실운용 DB(data/trading.db)를 가리키지 못하게 막는다.
# (예전에는 `import app` 이 db.init_db() 를 실행해 실제 DB 에 스키마 시딩이 날 수도 있었다.
#  이제 QUANTBOT_DB 가 없으면 테스트 전용 임시 DB 로 바꾸고, 이미 import 된 database 모듈의
#  DB_PATH 도 함께 돌려놓는다 — 테스트는 오직 임시/새 DB 만 쓴다.)
_LIVE_DB = os.path.join(ROOT, "data", "trading.db")
if not os.environ.get("QUANTBOT_DB"):
    _sandbox = tempfile.mkdtemp(prefix="qb_test_guard_")
    os.environ["QUANTBOT_DB"] = os.path.join(_sandbox, "guard.db")
    _loaded = sys.modules.get("database")
    if _loaded is not None and os.path.abspath(_loaded.DB_PATH) == os.path.abspath(_LIVE_DB):
        _loaded.DB_PATH = os.environ["QUANTBOT_DB"]

import database as db  # noqa: E402


# ---------------------------------------------------------------------------
# .bat 문법 검사 (v2.2 핫픽스) — "창이 잠깐 떴다가 바로 닫힘" 의 원인을 코드로 잡는다
#
# cmd.exe 는 `if ... (` / `for ... do (` 블록을 **실행前에 통째로 파싱**한다.
# 그래서 조건이 거짓이어도 블록 안에 이스케이프 안 된 괄호가 있으면 파일 전체가
# 문법 오류로 중단된다 — args 가 비었을 때도 창이 즉시 닫히던 이유다.
# ---------------------------------------------------------------------------
BAT_NAMES = ("1-클릭_자동설치.bat", "2-AI_트레이딩봇_실행.bat", "3-자동매매_백그라운드_시작.bat")


def _scan_unescaped(line):
    """따옴표 밖·^ 이스케이프 밖의 글자만 모아 돌려준다. (echo( 트릭은 무력화)"""
    line = re.sub(r"echo\(", "echo\x00", line, flags=re.I)
    out = []
    in_quote = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "^":            # ^( ^) ^| 처럼 이스케이프된 글자는 세지 않는다
            i += 1
            if i < len(line):
                out.append("\x00")
            i += 1
            continue
        if ch == '"':
            in_quote = not in_quote
            out.append("\x00")
            i += 1
            continue
        out.append("\x00" if in_quote else ch)
        i += 1
    return "".join(out)


def bat_block_paren_problems(text):
    """cmd 파싱을 깰 괄호 문제를 (줄번호, 설명) 목록으로 돌려준다. 깨끗하면 []"."""
    problems = []
    depth = 0
    lines = text.splitlines()
    for lineno, raw in enumerate(lines, 1):
        line = raw.rstrip("\r")
        stripped = line.strip()
        if not stripped or stripped.lower().startswith(("rem", "::")):
            continue
        depth_at_start = depth
        # ① 블록 안 echo 출력문에는 괄호를 쓰지 않는다(이스케이프 ^( ^) 도 피한다)
        if depth_at_start > 0 and stripped.lower().startswith("echo"):
            body = _scan_unescaped(line)
            if "(" in body or ")" in body:
                problems.append((lineno, "블록 안 echo 문구에 괄호 — 문구에서 괄호를 빼세요"))
        # ② 괄호 깊이 추적 (블록 시작/끝)
        for ch in _scan_unescaped(line):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    problems.append((lineno, "여는 괄호 없이 ')' 가 나왔습니다"))
                    depth = 0
    if depth != 0:
        problems.append((len(lines) or 1, f"괄호 불균형 — 남은 깊이 {depth}"))
    return problems


# ---------------------------------------------------------------------------
# 임시 폴더 정리 (v2.2 · Windows WinError 32 대응)
# 윈도우에서는 SQLite 커넥션이 아직 GC 되지 않았거나 -wal/-shm 파일을 잡고 있으면
# TemporaryDirectory.cleanup() 이 PermissionError(WinError 32)로 터진다.
# 리눅스에서는 같은 순간에도 삭제가 되기 때문에 이 문제가 드러나지 않았다.
#  ① gc.collect() 로 닫히지 않은 커넥션을 먼저 회수하고
#  ② 삭제를 짧은 백오프로 재시도하고
#  ③ 끝내 남는 파일은 조용히 넘긴다(임시 폴더이므로 테스트 결과에 영향 없음).
# ---------------------------------------------------------------------------
def make_temp_dir(prefix="qb_test_"):
    """테스트용 임시 폴더. 정리 실패가 테스트 실패로 번지지 않게 만든다."""
    try:
        return tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    except TypeError:            # Python 3.9 이하(ignore_cleanup_errors 없음)
        return tempfile.TemporaryDirectory(prefix=prefix)


def cleanup_temp_dir(tmp, attempts=5):
    """임시 폴더를 지운다. 윈도우 잠금이면 잠시 기다렸다 다시 시도한다."""
    path = getattr(tmp, "name", None)
    ok = False
    gc.collect()
    for i in range(max(1, attempts)):
        try:
            if path and os.path.isdir(path):
                shutil.rmtree(path)
            ok = True
            break
        except OSError:
            gc.collect()
            time.sleep(0.05 * (2 ** i))
    try:
        tmp.cleanup()            # 내부 상태 정리(이미 지웠으면 조용히 통과)
    except OSError:
        pass
    return ok


class TempDBMixin:
    """실운용 trading.db 를 건드리지 않는 임시 DB."""

    def setUp(self):
        self._tmp = make_temp_dir()
        db.DB_PATH = os.path.join(self._tmp.name, "test.db")
        db.init_db(initial_cash=37.40)
        db.set_settings({
            "bot_budget_usd": 37.40,
            "bot_budget_krw": 50000,
            "max_order_usd": 50.0,
            "max_order_krw": 70000,
            "daily_loss_pct": 3.0,
            "duplicate_minutes": 10,
            "live_unlock": "false",
            "force_dry_run": "false",
            "kill_switch": "false",
            "usd_krw_rate": 1337.0,
        })
        db.set_budget_cap("PAPER", 37.40)

    def tearDown(self):
        cleanup_temp_dir(self._tmp)


def full_quote(ticker, price=100.0, trend="BULL", rsi=55.0, gap=0.2, age=5.0, bar_age=0.1,
               atr=None, sma50=None, ema10=None, ema30=None, atr_pct=None):
    bull = str(trend).upper() == "BULL"
    e10 = price * (0.99 if bull else 1.03) if ema10 is None else ema10
    e30 = price * (0.97 if bull else 1.01) if ema30 is None else ema30
    s50 = price * (0.96 if bull else 1.02) if sma50 is None else sma50
    atr_v = round(price * 0.02, 3) if atr is None else atr
    return {
        "ticker": ticker, "current_price": price, "prev_close": price, "change_pct": 0.3,
        "ema5": price * 0.98, "ema20": price * 0.95, "sma5": price * 0.98, "sma20": price * 0.95,
        "ema10": round(e10, 2), "ema30": round(e30, 2), "sma50": round(s50, 2),
        "atr14": atr_v,
        "atr_pct": atr_pct if atr_pct is not None else round((atr_v / price) * 100, 2),
        "rsi14": rsi, "gap_pct": gap, "trend": trend,
        "trend_v13": "BULL" if float(e10) > float(e30) else "BEAR",
        "closes": [price] * 20, "bars": 60,
        "market_time": 1, "quote_time": "2026-11-14 14:00:00 UTC",
        "data_age_min": age, "last_bar_date": "2026-11-13", "bar_age_days": bar_age,
    }


def regime_info(state="BULL", price=600.0, sma=560.0):
    return {
        "ticker": "SPY", "period": 200, "state": state,
        "price": price, "sma": sma,
        "distance_pct": round((price - sma) / sma * 100, 2) if sma else None,
        "slope_pct": None, "as_of": "2026-11-13", "bars": 500, "reason": "",
    }


def synthetic_history(closes, start="2021-01-04", high_pad=0.01, low_pad=0.01, volume=1_000_000):
    """종가 리스트 → 일봉 리스트(영업일 기준). ATR 계산이 가능하도록 고/저를 만든다."""
    rows = []
    d = date.fromisoformat(start)
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        rows.append({
            "date": d.isoformat(),
            "o": round(c, 4),
            "h": round(c * (1 + high_pad), 4),
            "l": round(c * (1 - low_pad), 4),
            "c": round(c, 4),
            "v": volume,
        })
        d += timedelta(days=1)
    return rows


class BaseTest(TempDBMixin, unittest.TestCase):
    pass
