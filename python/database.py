"""
데이터베이스 계층 (SQLite)
--------------------------
- 기존 모의투자 데이터(portfolio, positions, trades, daily_snapshots, deposits,
  ai_reflections, strategy_versions)는 절대 지우지 않고 그대로 보존한다.
- 실전 브로커(KIS / TOSS)를 붙여도 봇이 직접 산 물량(source='BOT')과 사용자가
  증권사 앱에서 직접 보유한 물량을 DB에서 완전히 분리한다.
- 모든 자금/포지션은 broker 단위(PAPER / KIS / TOSS)로 격리된다.
"""

import functools
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime

# 테스트/검증 시에는 QUANTBOT_DB 환경변수로 임시 DB를 지정할 수 있다(운용 DB 보호).
DB_PATH = os.environ.get("QUANTBOT_DB") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "trading.db")

BROKERS = ("PAPER", "KIS", "TOSS")
DEFAULT_BOT_BUDGET_USD = 37.40   # 사용자가 정한 봇 운용 예산(약 5만 원)
DEFAULT_EXCHANGE_RATE = 1337.0
EPS = 1e-9                      # 부동소수점 잔여치 정리 기준
BUSY_TIMEOUT_MS = 30000         # bot_runner.py 와 app.py 동시 접근 대비
MAX_LIST_LIMIT = 5000           # v2.3: 목록 조회 상한(SQLite 는 LIMIT -1 을 '무제한'으로 본다)

# v2.3(ECC 코드리뷰): 주문 갱신에 쓸 수 있는 컬럼과 SQL 조각을 한 곳에 고정한다.
# 예전에는 필드 이름을 f-string 으로 붙였고, 오타 난 필드는 조용히 무시됐다.
ORDER_UPDATE_COLUMNS = {
    "status": "status=?",
    "filled_qty": "filled_qty=?",
    "avg_fill_price": "avg_fill_price=?",
    "message": "message=?",
    "order_id": "order_id=?",
}
_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _warn(message):
    """치명적이지 않지만 조용히 넘기면 안 되는 실패를 남긴다(v2.3 · 로그만, 예외 없음)."""
    try:
        logging.getLogger("quantbot").warning(_mask_text(message))
    except Exception:
        pass


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


def _retry_locked(func):
    """'database is locked' 발생 시 짧은 백오프로 다시 시도한다(다중 프로세스 안전)."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        delay = 0.05
        last = None
        for attempt in range(5):
            try:
                return func(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "locked" not in msg and "busy" not in msg:
                    raise
                last = exc
                time.sleep(delay)
                delay = min(delay * 2, 0.8)
        raise last
    return wrapper


def get_connection():
    """WAL 모드 + 넉넉한 busy_timeout. 봇 데몬과 대시보드가 동시에 써도 대기한다."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        # 읽기 전용 매체/이미 WAL 등 — 연결 자체는 계속 사용한다.
        pass
    return conn


def clean_float(value, digits=6, eps=EPS):
    """부동소수점 잔여치(1e-9 미만)를 0으로 정리하고 자릿수를 맞춘다.

    v1.9.1: NaN/Infinity 는 0.0 으로 정리한다. 예전에는 round(nan) 이 그대로
    돌아와 SQLite 에 NULL 로 저장되며 NOT NULL 제약 오류(원장 기록 실패)를 냈다.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(v):
        return 0.0
    if abs(v) < eps:
        return 0.0
    return round(v, digits)


def finite_or_none(value):
    """유한한 실수만 통과시키고 NaN/Inf/문자 쓰레기는 None 으로 돌려준다."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _clamp_limit(value, default, maximum=MAX_LIST_LIMIT):
    """목록 조회 limit 을 1..maximum 으로 보정한다.

    v2.3(ECC 코드리뷰: unbounded queries): SQLite 는 `LIMIT -1` 을 '제한 없음'으로
    해석한다. limit 에 음수·0·None·문자열이 들어오면 전 테이블을 읽거나 TypeError 로
    화면이 죽었으므로, 항상 기본값/상한으로 정리한다.
    """
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        n = int(default)
    if n <= 0:
        n = int(default)
    if n <= 0:
        n = 1
    return min(n, int(maximum))


def _mask_text(value):
    """원장에 저장하기 직전 비밀값을 지운다(브로커 오류 원문에 키가 섞일 수 있다)."""
    if not isinstance(value, str):
        return value
    try:
        import security

        return security.mask_text(value)
    except Exception:
        return value


# ---------------------------------------------------------------------------
# Windows 파일 잠금 대응 (WinError 5/32: 다른 프로세스·백신이 파일을 잡고 있음)
# ---------------------------------------------------------------------------
def retry_os(func, *args, attempts=6, delay=0.12, **kwargs):
    """os.replace/remove/copy 같은 파일 연산을 짧은 백오프로 재시도한다.

    윈도우에서는 백신 검사·탐색기 미리보기·이전 프로세스가 파일 핸들을 잡고 있는
    아주 짧은 순간에 PermissionError(WinError 5/32)가 흔히 난다. 리눅스에서도
    NFS·백업 데몬 때문에 같은 오류가 날 수 있어 플랫폼과 무관하게 감싼다.
    """
    last = None
    for attempt in range(max(1, int(attempts))):
        try:
            return func(*args, **kwargs)
        except (PermissionError, OSError) as exc:
            # 존재하지 않는 파일은 재시도해도 소용없다.
            if isinstance(exc, FileNotFoundError):
                raise
            last = exc
            if attempt + 1 < attempts:
                time.sleep(min(delay * (2 ** attempt), 1.2))
    raise last


def remove_with_retry(path, attempts=6):
    """파일이 있으면 지운다(윈도우 잠금 대비 재시도). 없으면 조용히 통과."""
    if not path or not os.path.exists(path):
        return False
    retry_os(os.remove, path, attempts=attempts)
    return True


def replace_with_retry(src, dst, attempts=6):
    """os.replace 를 재시도로 감싼다(같은 볼륨 내 원자적 교체)."""
    return retry_os(os.replace, src, dst, attempts=attempts)


# ---------------------------------------------------------------------------
# 프로세스 생존 확인 (v1.9.2) — 윈도우 os.kill(pid, 0) 은 TerminateProcess 로 동작한다.
# 데몬 락과 DB 복원 가드가 같은 판단을 쓰도록 여기에 모았다.
# ---------------------------------------------------------------------------
def process_alive(pid):
    """PID 가 살아 있는지. 판단 불가(PermissionError 등)는 '살아 있음'으로 본다(안전).

    윈도우: `os.kill(pid, 0)` 은 존재 확인이 아니라 **TerminateProcess(죽이기)** 로 동작하기
    때문에 절대 쓰지 않는다. OpenProcess 로 핸들을 얻어 종료 코드를 읽는다.
      - 핸들 실패 + WinError 87(잘못된 PID)/1168(없음) → 확실히 죽은 프로세스 → False
      - 핸들 실패 + WinError 5(액세스 거부) → 살아 있는 보호 프로세스 → True
      - GetExitCodeProcess == STILL_ACTIVE(259) → True
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def _windows_pid_alive(pid):
    """Win32 API 로 PID 생존 확인(윈도우 전용). 판단 불가는 True(안전)."""
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        ERROR_INVALID_PARAMETER = 87
        ERROR_NOT_FOUND = 1168
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = kernel32.GetLastError()
            if err == ERROR_ACCESS_DENIED:
                return True          # 있는데 우리 권한으로는 못 연다 = 살아 있음
            if err in (ERROR_INVALID_PARAMETER, ERROR_NOT_FOUND):
                return False
            # 1117(I/O 오류) 등 — 판단 불가
            return True
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:      # noqa: BLE001 — ctypes 불가/이상값: 죽었다고 단정하지 않는다
        return True


# ---------------------------------------------------------------------------
# .env → settings 복구 (v1.9.2)
# 재설치·DB 초기화·PC 재부팅 후에도 API 키를 잃지 않도록 .env(또는 환경변수)를
# **DB 에 값이 없을 때만** 채운다. DB 값이 항상 우선이다.
# ---------------------------------------------------------------------------
ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
ENV_SETTING_MAP = {
    "TOSS_CLIENT_ID": "toss_client_id",
    "TOSS_CLIENT_SECRET": "toss_client_secret",
    "TOSS_ACCOUNT_SEQ": "toss_account_seq",
    "KIS_APPKEY": "kis_appkey",
    "KIS_APPSECRET": "kis_appsecret",
    "KIS_CANO": "kis_cano",
    "KIS_PRDT_CD": "kis_prdt_cd",
    "KIS_ENV": "kis_env",
    "CLOUD_API_KEY": "cloud_api_key",
    "CLOUD_BASE_URL": "cloud_base_url",
    "CLOUD_MODEL": "cloud_model",
    "LOCAL_AI_URL": "local_ai_url",
    "LOCAL_MODEL": "local_model",
    "NAVER_APP_PASSWORD": "naver_app_password",
}
_ENV_SEEDED = False


def read_env_file(path=None):
    """KEY=VALUE 형식 .env 를 읽는다. 주석(#)·앞뒤 공백·따옴표 허용. 없으면 {}."""
    path = path or ENV_FILE
    values = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].strip()
                key, _sep, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'").strip()
                if key:
                    values[key] = value
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    return values


def seed_settings_from_env(path=None, force=False):
    """DB 에 없는 설정만 .env/환경변수 값으로 채운다(한 프로세스에 한 번).

    반환: 실제로 채운 {setting_key: 'env'} (값은 돌려주지 않는다 — 비밀값 노출 방지).
    """
    global _ENV_SEEDED
    if _ENV_SEEDED and not force:
        return {}
    _ENV_SEEDED = True
    file_values = read_env_file(path)
    filled = {}
    for env_key, setting_key in ENV_SETTING_MAP.items():
        value = os.environ.get(env_key) or file_values.get(env_key) or ""
        if not value:
            continue
        try:
            if str(get_setting(setting_key, "") or "").strip():
                continue          # 이미 DB 에 있는 값이 우선
            set_setting(setting_key, value)
            filled[setting_key] = "env"
        except sqlite3.Error:
            continue
    return filled


def _columns(cursor, table):
    return [r[1] for r in cursor.execute(f"PRAGMA table_info({table})").fetchall()]


def _table_exists(cursor, table):
    row = cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# 스키마 생성 및 마이그레이션 (기존 데이터 보존)
# ---------------------------------------------------------------------------
# v2.4 — 손상된 DB 파일(sqlite 가 'file is not a database'/'malformed' 로 거부) 발견 시
# 원본을 지우지 않고 옆에 보존한 뒤 새 스키마를 만든다. 마지막 복구 정보는 LAST_RECOVERY 와
# 설정(db_recovered_*)에 남아 대시보드가 사용자에게 알릴 수 있다.
LAST_RECOVERY = None
# 버전별 배포일 — 그 외 이력은 v1.x~v2.2 처럼 2026-11-14 배포.
STRATEGY_RELEASE_DATES = {"v2.3": "2026-11-15", "v2.4": "2026-11-16", "v2.5": "2026-11-23"}
CORRUPTION_MARKERS = (
    "file is not a database",
    "not a database",
    "malformed",
    "file is encrypted",
    "database disk image is malformed",
)


def _looks_corrupt(exc):
    """'손상'과 '일시적 잠금'을 구분한다. 잠금은 절대 손상으로 보지 않는다."""
    if isinstance(exc, sqlite3.OperationalError):
        return False        # locked/busy/오래된 파일 핸들 → 재시도 대상
    msg = str(exc).lower()
    return any(marker in msg for marker in CORRUPTION_MARKERS)


def _quarantine_corrupt_db():
    """손상된 DB 파일과 -wal/-shm 을 타임스탬프 이름으로 **옮겨 보존**한다.

    지우지 않는 이유: 사용자가 만든 매매 이력/입금 기록이 들어 있을 수 있고, 나중에
    복구 도구로 살릴 수 있다. 같은 폴더에 두면 dashboard/파일 탐색기에서 바로 보인다.
    반환: 보존된 파일 경로(실패 시 None).
    """
    path = DB_PATH
    if not path or not os.path.exists(path):
        return None
    directory = os.path.dirname(os.path.abspath(path)) or "."
    stem = os.path.basename(path)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = os.path.join(directory, f"{stem}.corrupt-{stamp}")
    n = 1
    while os.path.exists(target):
        n += 1
        target = os.path.join(directory, f"{stem}.corrupt-{stamp}-{n}")
    # 본 파일을 먼저 옮긴다(옮기지 못하면 새로 만들지 않는다 — 원본을 잃지 않는 것이 우선).
    replace_with_retry(path, target)
    for suffix in ("-wal", "-shm"):
        side = path + suffix
        if not os.path.exists(side):
            continue
        try:
            replace_with_retry(side, target + suffix)
        except OSError as exc:
            _warn(f"손상 DB 의 {suffix} 파일을 옮기지 못했습니다: {exc}")
    return target


def _record_recovery(backup_path, exc):
    """복구 사실을 전역 변수·설정·안전장치 이력에 남긴다(대시보드 경고용)."""
    global LAST_RECOVERY
    info = {
        "at": now_str(),
        "backup": os.path.basename(backup_path) if backup_path else "",
        "reason": str(exc)[:300],
    }
    LAST_RECOVERY = info
    try:
        set_settings({
            "db_recovered_at": info["at"],
            "db_recovered_backup": info["backup"],
            "db_recovered_reason": info["reason"],
        })
    except Exception as setting_exc:
        _warn(f"복구 정보 저장 실패: {setting_exc}")
    try:
        log_safety_event(
            "WARN", "DB 손상 복구",
            f"손상된 DB 파일을 {info['backup'] or '(이름 없음)'} 로 보존하고 새 스키마를 만들었습니다 "
            f"({info['reason']})", None,
        )
    except Exception as event_exc:
        _warn(f"복구 이력 기록 실패: {event_exc}")


def init_db(initial_cash=None):
    """스키마 생성/마이그레이션 진입점 — 손상된 DB 는 보존 후 자동 복구한다(v2.4).

    v2.4 결함: 예전에는 sqlite3.DatabaseError('file is not a database') 가 그대로 올라와
    .bat 이 띄운 대시보드가 콘솔 없이 바로 꺼졌다(사용자는 원인을 볼 수 없음).
    """
    try:
        return _init_db_schema(initial_cash)
    except sqlite3.DatabaseError as exc:
        if not _looks_corrupt(exc):
            raise
        backup = _quarantine_corrupt_db()
        _init_db_schema(initial_cash)
        _record_recovery(backup, exc)
        return None


def _init_db_schema(initial_cash=None):
    """DB 스키마 생성/마이그레이션. 새로 만드는 계정의 초기 시드는 봇 예산(기본 5만 원 상당)이다.

    v2.2: 맨 앞에서 쓰기 잠금(BEGIN IMMEDIATE)을 잡는다. 대시보드(app.py)와 데몬
    (bot_runner.py)이 동시에 시작해도 '테이블 확인 → rename → create → insert' 마이그레이션이
    겹치지 않고, 두 번째 프로세스는 이미 끝난 스키마를 보고 그대로 지나간다.
    (예전에는 검사와 변경 사이에 다른 프로세스가 끼어들어 positions_legacy 충돌이 날 수 있었다.)
    """
    if initial_cash is None:
        initial_cash = DEFAULT_BOT_BUDGET_USD
    with closing(get_connection()) as conn:
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise           # _retry_locked 가 백오프 후 다시 시도한다
        except sqlite3.Error:
            pass                # 이미 트랜잭션 중이면 그 상태로 진행

        # 1) 포트폴리오 현금 잔고 (PAPER 모의투자 원장 - 기존 데이터 보존)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS portfolio (
            id INTEGER PRIMARY KEY,
            cash REAL NOT NULL,
            initial_capital REAL NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        # 2) 보유 포지션 - broker / source 컬럼이 없으면 새 테이블로 옮겨 붙인다
        if not _table_exists(cur, "positions"):
            cur.execute("""
            CREATE TABLE positions (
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
                PRIMARY KEY (ticker, broker)
            )
            """)
        elif "broker" not in _columns(cur, "positions"):
            # 기존(ticker 단일 PK) 테이블 → 복합 PK 테이블로 안전 이관 (데이터 손실 없음)
            cur.execute("ALTER TABLE positions RENAME TO positions_legacy")
            cur.execute("""
            CREATE TABLE positions (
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
                PRIMARY KEY (ticker, broker)
            )
            """)
            cur.execute("""
            INSERT INTO positions (ticker, broker, source, shares, avg_price,
                                   current_price, unrealized_pnl, peak_price, updated_at)
            SELECT ticker, 'PAPER', 'BOT', shares, avg_price,
                   current_price, unrealized_pnl,
                   MAX(avg_price, current_price), updated_at
            FROM positions_legacy
            """)
            cur.execute("DROP TABLE positions_legacy")
        else:
            cols = _columns(cur, "positions")
            if "source" not in cols:
                cur.execute("ALTER TABLE positions ADD COLUMN source TEXT NOT NULL DEFAULT 'BOT'")
            if "peak_price" not in cols:
                # v1.2 트레일링 스탑용 고점 추적 컬럼(기존 행은 보유 고점으로 보정)
                cur.execute("ALTER TABLE positions ADD COLUMN peak_price REAL NOT NULL DEFAULT 0.0")
            if "stop_price" not in cols:
                # v1.3 ATR 샹들리에 스탑(0 = 미설정 → 다음 사이클에 자동 산정)
                cur.execute("ALTER TABLE positions ADD COLUMN stop_price REAL NOT NULL DEFAULT 0.0")

        # peak_price 미설정 행 보정 (0 이면 트레일링 스탑이 즉시 발동할 수 있으므로)
        cur.execute(
            "UPDATE positions SET peak_price = MAX(avg_price, current_price) "
            "WHERE peak_price IS NULL OR peak_price <= 0"
        )

        # 3) 매매 체결 이력
        cur.execute("""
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
            market_condition TEXT
        )
        """)
        trade_cols = _columns(cur, "trades")
        for col, ddl in (
            ("broker", "ALTER TABLE trades ADD COLUMN broker TEXT NOT NULL DEFAULT 'PAPER'"),
            ("source", "ALTER TABLE trades ADD COLUMN source TEXT NOT NULL DEFAULT 'BOT'"),
            ("order_id", "ALTER TABLE trades ADD COLUMN order_id TEXT"),
            ("status", "ALTER TABLE trades ADD COLUMN status TEXT NOT NULL DEFAULT 'FILLED'"),
            ("amount_usd", "ALTER TABLE trades ADD COLUMN amount_usd REAL DEFAULT 0.0"),
        ):
            if col not in trade_cols:
                cur.execute(ddl)

        # 4) 일일 자산 스냅샷
        cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_snapshots (
            date TEXT PRIMARY KEY,
            total_equity REAL NOT NULL,
            cash REAL NOT NULL,
            stock_value REAL NOT NULL,
            daily_return_pct REAL NOT NULL,
            cumulative_return_pct REAL NOT NULL,
            holdings_summary TEXT,
            notes TEXT
        )
        """)

        # v1.9 마이그레이션: 오래된 DB 의 daily_snapshots 는 holdings_summary/broker 컬럼이 없어
        # 스냅샷 저장이 실패했다(구버전 DB CLI 실행에서 발견) → 빠진 컬럼을 채운다.
        snap_cols = _columns(cur, "daily_snapshots")
        if "holdings_summary" not in snap_cols:
            cur.execute("ALTER TABLE daily_snapshots ADD COLUMN holdings_summary TEXT")
        if "broker" not in snap_cols:
            cur.execute("ALTER TABLE daily_snapshots ADD COLUMN broker TEXT NOT NULL DEFAULT 'PAPER'")

        # 5) 전략 버전 히스토리
        cur.execute("""
        CREATE TABLE IF NOT EXISTS strategy_versions (
            version TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            release_date TEXT NOT NULL,
            parameters_json TEXT NOT NULL,
            changelog TEXT NOT NULL
        )
        """)

        # 6) AI 회고록
        cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_reflections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            version TEXT NOT NULL,
            issue_identified TEXT NOT NULL,
            lesson_learned TEXT NOT NULL,
            rule_applied TEXT NOT NULL
        )
        """)

        # 7) 환경설정
        cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        # v1.9 마이그레이션: 아주 오래된 DB 의 settings 는 (key, value) 두 칸뿐이라
        # updated_at 이 없어 설정 저장이 실패했다(구버전 DB CLI 실행에서 발견) → 컬럼 추가.
        if "updated_at" not in _columns(cur, "settings"):
            cur.execute("ALTER TABLE settings ADD COLUMN updated_at TEXT")
            cur.execute("UPDATE settings SET updated_at=? WHERE updated_at IS NULL", (now_str(),))


        # 8) 입출금(DCA)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            amount_krw REAL NOT NULL,
            amount_usd REAL NOT NULL,
            exchange_rate REAL NOT NULL,
            total_deposited_krw REAL NOT NULL,
            note TEXT
        )
        """)
        # v1.9.1: 브로커 구분이 없어 KIS/TOSS 입금이 PAPER 누계에 합산되던 문제 수정
        if "broker" not in _columns(cur, "deposits"):
            cur.execute("ALTER TABLE deposits ADD COLUMN broker TEXT NOT NULL DEFAULT 'PAPER'")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_deposits_broker ON deposits(broker, id)")

        # 9) 브로커별 봇 전용 원장 (실계좌 자금과 섞이지 않는 봇 예산)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS bot_ledgers (
            broker TEXT PRIMARY KEY,
            cash_usd REAL NOT NULL,
            initial_capital_usd REAL NOT NULL,
            budget_cap_usd REAL NOT NULL,
            day_start_equity_usd REAL NOT NULL DEFAULT 0.0,
            day_start_date TEXT,
            updated_at TEXT NOT NULL
        )
        """)

        # 10) 실전 주문 접수/체결 추적
        cur.execute("""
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
        )
        """)

        # 11) 증권사 계좌 보유현황 스냅샷 (읽기 전용 - 봇은 절대 매도하지 않음)
        cur.execute("""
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
        )
        """)

        # 12) 브로커별 자산 곡선 (PAPER 포함, 일일 스냅샷과 별도 보관)
        cur.execute("""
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
        )
        """)

        # 13) 안전장치 차단/해제 이력
        cur.execute("""
        CREATE TABLE IF NOT EXISTS safety_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            broker TEXT,
            level TEXT NOT NULL,
            rule TEXT NOT NULL,
            detail TEXT
        )
        """)

        # 14) 의사결정 로그 (v1.2) — "전략이 나쁜 건지 파이프라인이 나쁜 건지" 추적용
        cur.execute("""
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
        )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_decision_logs_time ON decision_logs(created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_decision_logs_symbol ON decision_logs(symbol, id)")

        # 15) 봇 위험 상태 (v1.2) — 연속 손실 횟수 / 당일 매수 일시정지
        cur.execute("""
        CREATE TABLE IF NOT EXISTS bot_risk_state (
            broker TEXT PRIMARY KEY,
            consecutive_losses INTEGER NOT NULL DEFAULT 0,
            last_reset_date TEXT,
            paused INTEGER NOT NULL DEFAULT 0,
            pause_reason TEXT,
            updated_at TEXT NOT NULL
        )
        """)

        # --- v1.9.2 일회성 정합: 전역 실전 잠금 → 브로커별 잠금 ---
        # 예전에는 live_unlock 하나로 TOSS/KIS 가 함께 열렸다(브로커를 바꾸면 다른 계좌로
        # 실주문이 나갈 수 있었다). 현재 모드에만 승계하고 전역 값은 끈다.
        try:
            row = cur.execute("SELECT value FROM settings WHERE key='live_unlock'").fetchone()
            legacy = str(row[0]).strip().lower() in ("1", "true", "yes", "on", "y") if row else False
            if legacy:
                mode_row = cur.execute(
                    "SELECT value FROM settings WHERE key='broker_mode'").fetchone()
                mode = str(mode_row[0]).upper() if mode_row and mode_row[0] else "PAPER"
                if mode not in BROKERS:
                    mode = "PAPER"
                cur.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (f"live_unlock_{mode}", "true", now_str()),
                )
                cur.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES ('live_unlock', 'false', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value='false', updated_at=excluded.updated_at",
                    (now_str(),),
                )
        except sqlite3.Error:
            pass

        # --- v1.9.2: 운용 성향 기본값(balanced) — 다른 값은 건드리지 않는다(기존 동작 유지) ---
        try:
            exists = cur.execute("SELECT value FROM settings WHERE key='risk_profile'").fetchone()
            if exists is None:
                cur.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES ('risk_profile', ?, ?)",
                    ("balanced", now_str()),
                )
            theme = cur.execute("SELECT value FROM settings WHERE key='ui_theme'").fetchone()
            if theme is None:
                cur.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES ('ui_theme', ?, ?)",
                    ("light", now_str()),
                )
        except sqlite3.Error:
            pass

        # --- v1.9.1 일회성 데이터 정합 마이그레이션 ---
        # v1.9.0 까지는 매도 손익을 '수수료를 뺀 순액'으로 저장하면서 현금에서도 수수료를
        # 뻔다(이중 차감). 그대로 두면 새 회계 대조가 옛 기록 때문에 영원히 어깏나므로,
        # 과거 매도 행의 pnl 에 수수료를 **한 번만** 되돌려 총액 관례으로 맞춘다.
        try:
            done = cur.execute("SELECT value FROM settings WHERE key='accounting_pnl_v191'")
            if done.fetchone() is None:
                cur.execute(
                    """UPDATE trades SET pnl = ROUND(pnl + fee, 4)
                       WHERE UPPER(action)='SELL' AND broker IN ('PAPER','KIS','TOSS')
                         AND UPPER(COALESCE(status,'FILLED')) IN ('FILLED','PARTIAL_FILLED')
                         AND fee > 0 AND pnl != 0"""
                )
                fixed = cur.rowcount or 0
                # 같이: v1.9.0 이전 행은 amount_usd 가 0 으로 남아 CSV·리포트에서 금액이 빈칸이었다.
                cur.execute(
                    """UPDATE trades SET amount_usd = ROUND(price * qty, 4)
                       WHERE (amount_usd IS NULL OR amount_usd = 0) AND price > 0 AND qty > 0"""
                )
                filled = cur.rowcount or 0
                cur.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    ("accounting_pnl_v191", f"done:{fixed}/amount:{filled}", now_str()),
                )
        except sqlite3.Error:
            # 마이그레이션이 실패하면 그대로 두고 다음 실행에서 다시 시도한다.
            pass

        # --- 초기값 세팅 (없을 때만) ---
        if cur.execute("SELECT COUNT(*) FROM portfolio").fetchone()[0] == 0:
            cur.execute(
                "INSERT INTO portfolio (id, cash, initial_capital, updated_at) VALUES (1, ?, ?, ?)",
                (initial_cash, initial_cash, now_str()),
            )

        if cur.execute("SELECT COUNT(*) FROM strategy_versions WHERE version='v1.0'").fetchone()[0] == 0:
            v1_params = {
                "universe": ["SPY", "QQQ", "SCHD", "SOXX", "AAPL", "NVDA", "MSFT"],
                "max_positions": 4,
                "max_allocation_per_stock": 0.25,
                "trend_filter": "EMA_5 > EMA_20",
                "stop_loss_pct": -0.025,
                "take_profit_pct": 0.05,
                "trailing_stop_pct": -0.02,
            }
            cur.execute(
                """INSERT INTO strategy_versions (version, name, release_date, parameters_json, changelog)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    "v1.0",
                    "Core Trend-Following & Volatility Breakout",
                    "2026-11-13",
                    json.dumps(v1_params, ensure_ascii=False),
                    "초기 릴리즈: 5/20 이평선 추세 필터, 고정 손절 -2.5%, 목표 익절 +5.0%, 단일 종목 최대 25% 비중 제한",
                ),
            )

        cur.execute(
            "INSERT OR IGNORE INTO strategy_versions (version, name, release_date, parameters_json, changelog) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "v1.1",
                "Real-Broker Integration & Safety Guard",
                "2026-11-14",
                json.dumps(
                    {
                        "brokers": ["PAPER", "KIS", "TOSS"],
                        "safety": [
                            "실전 잠금 스위치",
                            "1회 최대 주문 한도",
                            "일일 손실 킬스위치",
                            "봇 전용 예산 상한",
                            "봇 보유분만 매도",
                            "동일 종목 중복 주문 방지",
                        ],
                    },
                    ensure_ascii=False,
                ),
                "실전 연동: 한국투자증권(KIS)·토스증권 어댑터, 실전 잠금 스위치, 봇 예산 상한, 기존 보유주식 보호(봇이 산 물량만 매도), 일일 손실 킬스위치",
            ),
        )

        cur.execute(
            "INSERT OR IGNORE INTO strategy_versions (version, name, release_date, parameters_json, changelog) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "v1.2",
                "Guarded Execution & Honest Backtest",
                "2026-11-14",
                json.dumps(
                    {
                        "decision_logs": "진입 스킵 사유·지표 스냅샷 기록",
                        "stale_data_guard": "시세 신선도 검증",
                        "gap_guard_pct": 4.5,
                        "rsi_overbought": 75,
                        "trailing_stop_pct": 2.0,
                        "trailing_activate_pct": 1.5,
                        "consecutive_loss_limit": 3,
                        "backtest": "IS/OOS 분리 + 수수료·슬리피지 + 벤치마크",
                    },
                    ensure_ascii=False,
                ),
                "v1.2: 의사결정 스냅샷 로깅, 시세 신선도·시가 갭·RSI 과열 가드, 고점 추적 트레일링 스탑, "
                "연속 손실 자동 휴식, 정직한 백테스터(IS 70/OOS 30·SPY 벤치마크·Sharpe/MDD), CSV 내보내기·공인 IP 확인",
            ),
        )

        cur.execute(
            "INSERT OR IGNORE INTO strategy_versions (version, name, release_date, parameters_json, changelog) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "v1.3",
                "Quality Trend & ATR Chandelier",
                "2026-11-14",
                json.dumps(
                    {
                        "entry": "EMA10 > EMA30 + 현재가 > EMA10 + 현재가 > SMA50",
                        "exit": "ATR(14)x3 샹들리에 스탑(고점 기준 상향) + EMA10<EMA30(평가손실 시)",
                        "take_profit": "고정 익절 없음(추세를 끝까지 보유)",
                        "guards": ["시세 신선도", "시가 갭 4.5%", "RSI 75", "연속 손실 3회"],
                        "backtest": "IS +16.89% / OOS +11.60% (v1.2 IS -15.15% / OOS +3.72%, SPY +14.28% / +9.73%)",
                        "params": {"fast": 10, "slow": 30, "confirm": 50,
                                   "atr_stop_mult": 3.0, "atr_trail_mult": 3.0},
                    },
                    ensure_ascii=False,
                ),
                "v1.3: 휩쏘 억제형 추세추종 — EMA10/30 교차 + SMA50 확인 필터, ATR(14)x3 샹들리에 스탑, "
                "고정 익절 폐지(수익 구간 조기 청산 제거). 거래 106→33회·거래비용 9.6%→3.8%(IS) 감소. "
                "IS/OOS 모두 v1.2 대비 수익률·Sharpe 개선(IS 파라미터 주변값 전 구간 양수로 과적합 완화 확인)",
            ),
        )

        cur.execute(
            "INSERT OR IGNORE INTO strategy_versions (version, name, release_date, parameters_json, changelog) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "v1.4",
                "Volatility Sizing & Regime Defense",
                "2026-11-14",
                json.dumps(
                    {
                        "entry": "EMA10 > EMA30 + 현재가 > EMA10 + 현재가 > SMA50 (v1.3과 동일)",
                        "sizing": "ATR 역비중 — 종목당 리스크 2.5% (손절거리 ATR×3 기준)",
                        "portfolio_heat": "모든 포지션 손절리스크 합계 ≤ 자산 5%",
                        "regime": "SPY < SMA200 이면 ATR 트레일 3.0→2.0 (신규매수 억제는 기본 꺼짐)",
                        "exit": "ATR 샹들리에 스탑(방어 모드 시 배수 축소) + EMA10<EMA30(평가손실 시)",
                        "guards": ["시세 신선도", "시가 갭 4.5%", "RSI 75", "연속 손실 3회", "소수점 최소 $1"],
                        "is_multi_year": "2021-01-04~2026-04-10 (IS 전용, 봉인 OOS 미사용)",
                    },
                    ensure_ascii=False,
                ),
                "v1.4: ATR 역비중 사이징(변동성 큰 종목은 작게) + 포트폴리오 열(heat) 상한 + 약세장 트레일 방어. "
                "IS 다년도(2021~2026-04, 2022 하락장 포함)에서 Sharpe 0.72→0.83, MDD 27.8%→23.2%, "
                "Calmar 0.43→0.57, 2022년 -17.3%→-13.7%. 약세장 신규매수 전면 억제는 IS에서 성과가 나빠져 기본 꺼짐",
            ),
        )

        cur.execute(
            "INSERT OR IGNORE INTO strategy_versions (version, name, release_date, parameters_json, changelog) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "v1.5",
                "Order Integrity & Broker Chaos Hardening",
                "2026-11-14",
                json.dumps(
                    {
                        "order_lifecycle": "DB 선기록(SENDING) → 브로커 전송 → 상태 동기화",
                        "unknown_state": "타임아웃·5xx = 결과 불명(UNKNOWN) — 재주문 금지, 체결 조회로만 확정",
                        "partial_fill": "누적 체결수량의 증분만 원장 반영(부분체결 잔량 누락 수정)",
                        "token": "Toss·KIS 토큰 재발급 동시성 잠금(연쇄 무효화 방지)",
                        "dust": "소수점 최소 $1 미만 잔돈은 매도 시도하지 않음(토스)",
                        "rate_defense": "환율 급변 시 보수적 환율로 원화 한도 계산",
                    },
                    ensure_ascii=False,
                ),
                "v1.5: 실전 브로커 카오스 대응 — 주문 전 DB 선기록으로 재시작 중복 매수 차단, "
                "결과 불명(UNKNOWN)과 거절(REJECTED) 구분, 부분체결 증분 반영, 미확정 주문 재주문 금지, "
                "토큰 재발급 동시성 잠금, 소수점 잔돈·환율 급변 방어",
            ),
        )

        cur.execute(
            "INSERT OR IGNORE INTO strategy_versions (version, name, release_date, parameters_json, changelog) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "v1.6",
                "Hybrid AI Pipeline & News Defense",
                "2026-11-14",
                json.dumps(
                    {
                        "chain": "로컬 Ollama 1차 → 클라우드(OpenRouter/Groq) 폴백",
                        "parsing": "마크다운 코드블록·잘린 JSON 복구",
                        "news": "시장 전체 기사 오탐 억제 + 손실 축소 구문 호재 처리 + 프롬프트 인젝션 무력화",
                        "usage": "로컬/클라우드 호출·토큰·지연 실제 집계(대시보드 배너)",
                    },
                    ensure_ascii=False,
                ),
                "v1.6: AI 하이브리드 파이프라인 — 로컬 우선·클라우드 폴백 체인, 401/429/502·빈 응답·"
                "코드블록·잘린 JSON 방어, 뉴스 오탐(시장 시황·손실 축소) 억제와 진짜 악재 차단, "
                "LLM 사용량·토큰·지연 실제 집계 및 오프라인 무크래시",
            ),
        )

        # --- v1.7 ~ v1.9 (2차 웨이브) ---
        for version, name, params, changelog in (
            ("v1.7", "Walk-Forward, Concentration Caps & Order Cancel",
             {"walk_forward": "롤링/앵커드 폴드 + 1,000회 블록 부트스트랩",
              "concentration": "같은 섹터·상관 군 비중 70% / 최대 3종목 (IS 채택)",
              "vix": "VIX 급등 시 신규 매수 중지 (IS 채택)",
              "cancel": "toss/kis/paper 주문 취소 API + 미체결 자동취소"},
             "v1.7: 워크포워드 검증 엔진·부트스트랩 신뢰구간, 섹터·상관 집중 제한(70%/3종목), "
             "VIX 변동성 필터, 주문 취소 API와 미체결 자동 정리"),
            ("v1.8", "Daemon Chaos, DB Backup & Cutover Rehearsal",
             {"chaos": "데몬 1,000회 루프·동시 DB 접근·락 누수 점검",
              "backup": "SQLite 온라인 백업/복원 1클릭(복원 전 자동 안전 사본)",
              "masking": "로그·회고·CSV 내 API 키 마스킹 가드",
              "cutover": "공인 IP→토큰→잔고→한도→드라이런 페이로드 리허설"},
             "v1.8: 데몬·DB 카오스 테스트, DB 1클릭 백업/복원, 비밀값 마스킹, "
             "실전 전환 체크리스트, 윈도우 .bat/CSV(BOM) 전수 보강"),
            ("v1.9", "Concentration Caps & VIX Filter Release",
             {"strategy": "v1.4 규칙 + 집중 제한(70%/3종목) + VIX 급등 필터",
              "oos": "봉인 OOS(2026-04-13~2026-11-13) 최종 1회 벤치마크",
              "tests": "295개 단위·회귀·카오스 테스트",
              "release": "원클릭 설치 ZIP + 네이버 메일 발송 패키지"},
             "v1.9: 최종 릴리즈 — 버전 정합화, 전 탭 스모크 검증, 봉인 OOS 1회 검증, "
             "배포 패키지 무결성 확인"),
            ("v1.9.1", "Accounting Invariant & Windows Hardening",
             {"accounting": "현금+평가액 = 초기자본+입금+실현+미실현-누적수수료 (1센트 이내) 검증 추가",
              "fees": "매도 수수료 이중 차감 수정(실현손익=총액, 수수료 별도)",
              "nan": "NaN/Inf 입력이 주문 게이트를 통과하던 구멍 차단",
              "windows": "파일 잠금 재시도, 윈도우 os.kill 자기 종료 버그 수정, UTF-8 명시",
              "deposits": "입금 이력 브로커별 분리(예산 드리프트 수정)",
              "stress": "IS 체결지연(익일시가)·비용 2배·3배·결측 스트레스 측정",
              "tests": "328개(신규 31개: 회계불변식·카오스·윈도우·퍼징)"},
             "v1.9.1: 회계 불변식 1센트 검증·매도 수수료 이중 차감 수정, NaN/Inf 퍼징 구멍 차단, "
             "윈도우 파일 잠금 재시도와 os.kill 데몬 사망 버그 수정, 입금 브로커 분리, "
             "IS 가혹 조건(익일시가·비용 3배·결측) 스트레스 측정"),
            ("v1.9.2", "Theme, Risk Profiles & Cold-Reboot Recovery",
             {"ui": "라이트/다크 테마 토글(ui_theme, DB 저장) · 6탭·알림·표·Plotly 색 일관",
              "profiles": "운용 성향 프리셋(risk_profile: 안정형/균형형/공격형 — 리스크·열·비중·ATR·VIX)",
              "broker": "토스/한투 HTTP 계약(429 Retry-After·409 멱등키 중복·비JSON 응답) 정밀 검증",
              "orders": "부분체결 후 취소 경합·취소 거절 재대조·알 수 없는 상태 보존",
              "daemon": "원자적 락(O_EXCL)+하트비트+PID 재사용 보호, SIGTERM 정리",
              "reboot": "콜드 리부트 영속성(설정·테마·성향·키·포지션·리스크·주문) 서브프로세스 검증",
              "locks": "실전 잠금 브로커별 분리(live_unlock_TOSS/KIS)"},
             "v1.9.2: 다크/라이트 테마, 운용 성향 프리셋, 브로커 HTTP·취소 경합 보강, "
             "데몬 원자 락·하트비트, 재부팅 영속성 검증, 실전 잠금 브로커별 분리"),
            ("v2.0", "Strategy v2.0 · Pre-Flight · UI Polish",
             {"strategy": "최소 보유 5일 · 포지션당 리스크 3.0% · 약세장 방어 트레일 1.75×ATR",
              "is": "IS 1323일: 수익률 +111.24%, Sharpe 0.92, Calmar 0.70, MDD 21.76% (v1.9 대비 전 지표 개선)",
              "wf": "워크포워드 6폴드: 폴드 승4·무1·패1, 평균 Sharpe 1.16→1.27, 최악 폴드 MDD 13.53%→12.60%",
              "oos": "봉인 OOS 151일 1회: +12.74%, Sharpe 1.30, MDD 9.72% (v1.9 +10.31%/1.09/11.38%)",
              "preflight": "브로커 탭 1분 프리플라이트 5단계(IP·토큰·시세·잔고·드라이런 페이로드) PASS/FAIL",
              "ui": "다크모드 전수 보완(폼·입력·드롭다운·표·차트·툴팁), 윈도우 .bat 3종 재검증",
              "portfolio": "PORTFOLIO_SUMMARY.md — 아키텍처·주문 상태머신·회계 불변식 정리"},
             "v2.0: 전략 v2.0(최소보유·리스크 3%·방어 트레일 1.75) IS·워크포워드 채택 후 봉인 OOS 1회 검증, "
             "1분 프리플라이트 마법사, 다크모드 전수 점검, 포트폴리오 요약 문서"),
            ("v2.1", "DCA Principal & Strategy PnL Split",
             {"dca": "적립 원금 vs 전략 순수익 분리(단순 ROI·TWR·MWR/IRR 역검증)",
              "fx": "입금 시점 환율로 원금 고정 — 환율 효과 별도 표시",
              "ui": "총자산 추이 2테마(원금/평가) 차트·적립 버튼",
              "tests": "453개(신규 32개: 원금·ROI·TWR·MWR·출금·브로커 격리·6탭 렌더)"},
             "v2.1: 적립(DCA) 원금과 전략 순수익을 분리하고 TWR/MWR을 함께 보여줌 — "
             "입금 때문에 수익률이 부풀려지던 표시 문제 해결"),
            ("v2.2", "Full Audit & Production Polish",
             {"bat": "윈도우 2-AI_트레이딩봇_실행.bat 폴스루 버그 수정(정상 설치에서도 대시보드가 열리지 않던 문제)",
              "db": "init_db 쓰기 잠금(BEGIN IMMEDIATE) — 대시보드·데몬 동시 시작 시 마이그레이션 경합 제거",
              "ai": "공급자 쿨다운(429 Retry-After·5xx·인증오류·연결실패) + 헤드라인 없으면 LLM 생략",
              "fx": "환율 출처(실시간/캐시/기본값)와 경과 시간을 화면·리포트에 명시",
              "preflight": "0원·음수·글자 금액과 잘못된 티커를 브로커 호출 전에 차단",
              "dst": "서머타임 판정을 DST 플래그+기준일 검증으로 교체(3월 초·11월 1일 오탐 제거)",
              "tests": "482개(신규 29개: .bat 흐름·쿨다운·환율 신선도·DST·입력검증·SQLite 동시성)"},
             "v2.2: 전반 감사·폴리싱 — 원클릭 .bat 폴스루와 init_db 동시성 수정, AI 쿨다운·환율 신선도·"
             "프리플라이트 입력검증·DST 판정 보강"),
            ("v2.3", "ECC Security & Stability Hardening",
             {"secrets": "주문·체결·안전장치 원장 저장 직전 비밀값(API 키·토큰) 마스킹 — 대시보드/CVS/DB 전 경로",
              "sql": "count_rows 테이블 식별자 검증(이름 규칙+sqlite_master 존재), update_order 허용 컬럼 화이트리스트 고정",
              "limit": "목록 조회 limit 검증(_clamp_limit) — 음수(전체 조회)·문자·None 방어, 최대 5,000",
              "xss": "대시보드 카드 HTML 이스케이프(security.escape_html · ui_html.ai_card_html 분리)",
              "broker": "토스 재시도 실패 원인 예외 연결(__cause__)+5xx raw[http_status] 보존",
              "tests": "532개(신규 28개: 시크릿 원장·식별자 화이트리스트·limit 가드·HTML 이스케이프·재시도 원인)"},
             "v2.3: ECC(everything-claude-code) 보안·테스트 규칙 적용 — 원장 비밀값 평문 저장 차단(HIGH), "
             "SQL 식별자·조회 limit 검증, 화면 HTML 이스케이프, 브로커 실패 원인 보존, 조용한 예외 삼킴 2곳 정리 "
             "(매매 로직 변경 없음 · 504개 기존 테스트 그대로 통과)"),
            ("v2.4", "Extreme Debugging & Fuzz Hardening",
             {"settings": "숫자 설정 NaN/∞ 오염 차단 — 일일 손실 킬스위치·원화 1회 한도가 조용히 꺼지던 구멍 수정",
              "rate": "환율 장애 시 마지막 정상 환율 유지(기본값 덮어쓰기 금지) · 비현실적 환율(1e6) 저장 거부",
              "cash": "미체결 매수 예약금 — 서로 다른 종목 대기 주문이 동시 체결돼 현금이 마이너스 되던 구멍 차단",
              "db": "손상 DB 자동 복구(.corrupt-<시각> 로 원본 보존) + 대시보드 경고 · ZIP 복원 실패 시 임시폴더 정리",
              "broker": "토스/한투 테스트 서버 주소를 인스턴스로 분리(모듈 전역 오염 제거) · 401 빈 오류 메시지 수정",
              "trace": "체결 반영 실패를 ERROR 체결 이력으로 남겨 사용자가 앱에서 확인할 수 있게",
              "tests": "604개(신규 72개: 퍼징 25회 사이클·HTTP 카오스·락 경합·한글 경로·KST 자정·AppTest)"},
             "v2.4: 극한 디버깅·퍼징 — 설정 오염(NaN)·환율 장애·미체결 현금 예약·손상 DB 자동 복구·"
             "브로커 전역 상태 오염·체결 반영 실패 추적까지 7건 수정, 무작위 퍼징 25사이클 불변식 검증"),
            ("v2.5", "AI Self-Improving Trading Loop",
             {"loop": "손실 거래 원인 분류(최대 손실 한도·VIX 진입·조기 트레일링·추세 역매수·횡보) → 규칙 하나만 변경(최대 5회)",
              "split": "앞 200일 예열 · 가운데 학습 창 · 마지막 252거래일은 봉인 OOS(고칠 때 미사용)",
              "guard": "봉인 OOS 1회 비교(수정 전 vs 수정 후 vs 단순 보유) — 나빠지면 과최적화 경고·채택 보류, 거래 3건 미만은 판단 보류",
              "bounds": "바꿀 수 있는 규칙·안전 범위 고정(손절 1.5~6% · VIX 20~40 · 최소보유 0~15일 · 확인선 0~150 · 장기이평 10~40)",
              "safety": "실전 잠금·주문·원장을 건드리지 않는 시뮬레이션(파라미터 자동 적용 없음)",
              "ui": "백테스트 탭 안 접이식 구역(첫 화면 4요소 유지) — 손실 원인 표·단계별 규칙 변경 표·OOS 3자 비교·CSV",
              "tests": "669개(신규 47개: 누수 차단·손실 분류·단일 변수·과적합 판정·앱 스모크)"},
             "v2.5: AI 자가개선 연습장(Trading Loop) — 손실 원인 분석 후 규칙을 하나씩 바꿔 학습 창에서 재시험하고, "
             "봉인 OOS 1년에서 1회 검증해 과최적화를 경고. 매매 로직·실전 안전장치는 그대로"),
        ):
            cur.execute(
                "INSERT OR IGNORE INTO strategy_versions (version, name, release_date, parameters_json, changelog) "
                "VALUES (?, ?, ?, ?, ?)",
                # v2.4: 배포일을 버전별 표로 관리한다(예전에는 특정 버전만 if 로 예외 처리했다).
                (version, name, STRATEGY_RELEASE_DATES.get(version, "2026-11-14"),
                 json.dumps(params, ensure_ascii=False), changelog),
            )

        conn.commit()
        conn.close()

    # v1.9.2: DB 에 없는 키만 .env/환경변수로 채운다(값이 있으면 덮어쓰지 않는다)
    try:
        seed_settings_from_env()
    except Exception as exc:      # v2.3: 조용히 넘기지 않는다(설정 미반영을 알 수 없게 된다)
        _warn(f"환경변수 설정 시딩 실패: {exc}")


# ---------------------------------------------------------------------------
# 설정 (민감정보는 마스킹 조회 지원)
def get_setting(key, default=None):
    with closing(get_connection()) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        conn.close()
        return row["value"] if row else default


@_retry_locked
def set_setting(key, value):
    with closing(get_connection()) as conn:
        conn.execute(
            """INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (key, str(value), now_str()),
        )
        conn.commit()
        conn.close()


@_retry_locked
def set_settings(mapping: dict):
    with closing(get_connection()) as conn:
        for k, v in mapping.items():
            conn.execute(
                """INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (k, str(v), now_str()),
            )
        conn.commit()
        conn.close()


def get_float_setting(key, default):
    """숫자 설정 조회. 저장값이 숫자가 아니거나 NaN/∞ 면 **기본값**을 쓴다(v2.4).

    v2.4 결함: 예전에는 float() 만 감싸서 "nan"/"inf" 문자열이 그대로 통과했다.
    그러면 모든 비교가 False 가 되어
      · `daily_loss_pct=inf` → 일일 손실 킬스위치가 영원히 꺼지고(당일 -90% 도 통과)
      · `max_order_krw=nan` → 원화 1회 한도가 뚫리고
      · `int(db.get_float_setting(...))` 는 ValueError 로 get_limits()/사이클을 죽였다.
    숫자가 깨진 설정은 '설정이 없는 것'과 같게 다루는 것이 가장 안전하다.
    """
    fallback = finite_or_none(default)
    if fallback is None:
        fallback = 0.0
    value = finite_or_none(get_setting(key, None))
    return fallback if value is None else value


def get_bool_setting(key, default=False):
    value = get_setting(key, "true" if default else "false")
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def mask_secret(value, visible=4):
    """API 키를 화면에 보여줄 때 뒤 4자리만 노출."""
    if not value:
        return ""
    value = str(value)
    if len(value) <= visible:
        return "*" * len(value)
    return "*" * max(4, len(value) - visible) + value[-visible:]


# ---------------------------------------------------------------------------
# 브로커별 봇 원장
# ---------------------------------------------------------------------------
def _ensure_ledger(cur, broker, budget_cap_usd):
    row = cur.execute("SELECT * FROM bot_ledgers WHERE broker=?", (broker,)).fetchone()
    if row:
        return row
    if broker == "PAPER":
        # 기존 모의투자 원장(portfolio)을 그대로 이어받는다.
        p = cur.execute("SELECT cash, initial_capital FROM portfolio WHERE id=1").fetchone()
        cash = float(p["cash"]) if p else 0.0
        initial = float(p["initial_capital"]) if p else 0.0
    else:
        cash = float(budget_cap_usd)
        initial = float(budget_cap_usd)
    cur.execute(
        """INSERT INTO bot_ledgers (broker, cash_usd, initial_capital_usd, budget_cap_usd,
                                    day_start_equity_usd, day_start_date, updated_at)
           VALUES (?, ?, ?, ?, 0.0, NULL, ?)""",
        (broker, cash, initial, float(budget_cap_usd), now_str()),
    )
    return cur.execute("SELECT * FROM bot_ledgers WHERE broker=?", (broker,)).fetchone()


def ensure_ledger(broker="PAPER", budget_cap_usd=DEFAULT_BOT_BUDGET_USD):
    with closing(get_connection()) as conn:
        cur = conn.cursor()
        _ensure_ledger(cur, broker, budget_cap_usd)
        conn.commit()
        conn.close()


def get_ledger(broker="PAPER"):
    with closing(get_connection()) as conn:
        cur = conn.cursor()
        row = _ensure_ledger(cur, broker, DEFAULT_BOT_BUDGET_USD)
        conn.commit()
        result = dict(row)
        conn.close()
        return result


def get_portfolio(broker="PAPER"):
    """기존 호출부 호환용: PAPER는 portfolio 테이블, 그 외는 bot_ledgers."""
    if broker == "PAPER":
        with closing(get_connection()) as conn:
            row = conn.execute("SELECT * FROM portfolio WHERE id=1").fetchone()
            conn.close()
            if row:
                d = dict(row)
                d["broker"] = "PAPER"
                return d
            return None
    led = get_ledger(broker)
    return {
        "id": 1,
        "cash": led["cash_usd"],
        "initial_capital": led["initial_capital_usd"],
        "updated_at": led["updated_at"],
        "broker": broker,
    }


@_retry_locked
def update_cash(broker, cash):
    """현금 잔고 갱신. 소수점 4자리로 보관한다(2자리 반올림 드리프트 방지 — 표시는 2자리)."""
    value = finite_or_none(cash)
    if value is None:
        raise ValueError(f"현금 잔고가 유효한 숫자가 아닙니다({cash!r}).")
    with closing(get_connection()) as conn:
        if broker == "PAPER":
            conn.execute("UPDATE portfolio SET cash=?, updated_at=? WHERE id=1", (round(value, 4), now_str()))
        conn.execute(
            "UPDATE bot_ledgers SET cash_usd=?, updated_at=? WHERE broker=?",
            (round(value, 4), now_str(), broker),
        )
        conn.commit()
        conn.close()


@_retry_locked
def set_budget_cap(broker, cap_usd):
    with closing(get_connection()) as conn:
        cur = conn.cursor()
        _ensure_ledger(cur, broker, cap_usd)
        cur.execute(
            "UPDATE bot_ledgers SET budget_cap_usd=?, updated_at=? WHERE broker=?",
            (round(float(cap_usd), 2), now_str(), broker),
        )
        conn.commit()
        conn.close()


@_retry_locked
def set_day_start_equity(broker, equity_usd, date=None):
    with closing(get_connection()) as conn:
        cur = conn.cursor()
        _ensure_ledger(cur, broker, DEFAULT_BOT_BUDGET_USD)
        cur.execute(
            "UPDATE bot_ledgers SET day_start_equity_usd=?, day_start_date=?, updated_at=? WHERE broker=?",
            (round(float(equity_usd), 2), date or today_str(), now_str(), broker),
        )
        conn.commit()
        conn.close()


@_retry_locked
def add_deposit(amount_krw: float, rate: float, note: str = "정기 시드 충전", broker="PAPER"):
    """시드 충전 — 현금·초기자본·예산 상한을 같은 금액만큼 늘리고 입금 이력을 남긴다.

    v1.9.1: 입금 이력도 브로커별로 집계한다(예전에는 KIS/TOSS 입금이 PAPER 누계에 섞였다).
    """
    broker = (broker or "PAPER").upper()
    rate = finite_or_none(rate) or DEFAULT_EXCHANGE_RATE
    if rate <= 0:
        rate = DEFAULT_EXCHANGE_RATE
    amount_krw = finite_or_none(amount_krw)
    if amount_krw is None or amount_krw <= 0:
        raise ValueError("입금액은 0보다 큰 숫자여야 합니다.")
    with closing(get_connection()) as conn:
        cur = conn.cursor()
        ts = now_str()
        amount_usd = round(amount_krw / rate, 2)
        prev_sum = cur.execute("SELECT SUM(amount_krw) FROM deposits WHERE broker=?",
                               (broker,)).fetchone()[0] or 0.0
        total_deposited = prev_sum + amount_krw
        cur.execute(
            """INSERT INTO deposits (timestamp, amount_krw, amount_usd, exchange_rate,
                                     total_deposited_krw, note, broker)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (ts, amount_krw, amount_usd, rate, total_deposited, note, broker),
        )
        if broker == "PAPER":
            row = cur.execute("SELECT cash, initial_capital FROM portfolio WHERE id=1").fetchone()
            if row:
                cur.execute(
                    "UPDATE portfolio SET cash=?, initial_capital=?, updated_at=? WHERE id=1",
                    (round(row["cash"] + amount_usd, 2), round(row["initial_capital"] + amount_usd, 2), ts),
                )
        led = _ensure_ledger(cur, broker, DEFAULT_BOT_BUDGET_USD)
        cur.execute(
            """UPDATE bot_ledgers SET cash_usd=?, initial_capital_usd=?, budget_cap_usd=?, updated_at=?
               WHERE broker=?""",
            (
                round(led["cash_usd"] + amount_usd, 2),
                round(led["initial_capital_usd"] + amount_usd, 2),
                round(led["budget_cap_usd"] + amount_usd, 2),
                ts,
                broker,
            ),
        )
        conn.commit()
        conn.close()
        return round(total_deposited, 2)


# ---------------------------------------------------------------------------
# 포지션
# ---------------------------------------------------------------------------
def get_positions(broker="PAPER", source="BOT"):
    with closing(get_connection()) as conn:
        if source is None:
            rows = conn.execute(
                "SELECT * FROM positions WHERE broker=? AND shares > 1e-9 ORDER BY ticker", (broker,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM positions WHERE broker=? AND source=? AND shares > 1e-9 ORDER BY ticker",
                (broker, source),
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def get_all_positions(source="BOT"):
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT * FROM positions WHERE source=? AND shares > 1e-9 ORDER BY broker, ticker", (source,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


@_retry_locked
def upsert_position(broker, ticker, shares, avg_price, current_price=None, source="BOT",
                    stop_price=None):
    """보유 포지션 저장. 수량·가격이 NaN/Inf/음수면 저장하지 않고 거부한다.

    v1.9.1: round(nan) 이 SQLite 에 NULL 로 들어가 NOT NULL 오류(원장 기록 실패)를
    내던 문제를 막기 위해 모든 가격을 유한한 양수로 정규화한다.
    """
    ticker = str(ticker or "").strip().upper()
    if not ticker:
        raise ValueError("종목 코드가 비어 있습니다.")
    broker = (broker or "PAPER").upper()
    avg_val = finite_or_none(avg_price)
    cur_val = finite_or_none(current_price) if current_price is not None else avg_val
    if avg_val is None or avg_val <= 0:
        raise ValueError(f"평균단가가 유효하지 않습니다({avg_price!r}).")
    if cur_val is None or cur_val <= 0:
        cur_val = avg_val
    shares_val = finite_or_none(shares)
    if shares_val is None or shares_val < 0:
        shares_val = 0.0
    with closing(get_connection()) as conn:
        shares = clean_float(shares_val, 6)
        stop_val = finite_or_none(stop_price)
        new_stop = None if stop_val is None else round(stop_val, 4)
        # v2.4: 한 (종목, 브로커)에는 한 행만 있을 수 있다(PK). 이미 다른 source(예: 사용자가
        # 직접 등록한 MANUAL)로 쓰인 행을 봇 기록으로 덮어쓰면 '봇이 산 물량만 매도' 격리가
        # 깨지거나(수동 보유를 봇 것으로 오인) 봇 보유가 사라진다. 조용한 덮어쓰기 대신 거부한다.
        existing = conn.execute(
            "SELECT source FROM positions WHERE ticker=? AND broker=?", (ticker, broker)
        ).fetchone()
        if existing is not None and str(existing["source"] or "").upper() != str(source or "").upper():
            conn.close()
            raise ValueError(
                f"{ticker}({broker})는 이미 source='{existing['source']}' 로 기록되어 있습니다 — "
                f"'{source}' 기록으로 덮어쓸 수 없습니다(수동 보유분 격리)."
            )
        conn.execute(
            """INSERT INTO positions (ticker, broker, source, shares, avg_price, current_price,
                                      unrealized_pnl, peak_price, stop_price, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 0.0, ?, COALESCE(?, 0.0), ?)
               ON CONFLICT(ticker, broker) DO UPDATE SET
                 shares=excluded.shares, avg_price=excluded.avg_price,
                 current_price=excluded.current_price,
                 peak_price=MAX(positions.peak_price, excluded.current_price),
                 stop_price=CASE WHEN ? IS NULL THEN positions.stop_price ELSE ? END,
                 updated_at=excluded.updated_at""",
            (ticker, broker, source, shares, round(avg_val, 4),
             round(cur_val, 4), round(max(avg_val, cur_val), 4), new_stop, now_str(),
             new_stop, new_stop),
        )
        conn.commit()
        conn.close()


@_retry_locked
def update_position_price(broker, ticker, current_price, unrealized_pnl):
    with closing(get_connection()) as conn:
        price_val = finite_or_none(current_price)
        if price_val is None or price_val <= 0:
            return          # 깨진 시세로 평가액을 덮어쓰지 않는다
        pnl_val = finite_or_none(unrealized_pnl) or 0.0
        conn.execute(
            "UPDATE positions SET current_price=?, unrealized_pnl=?, updated_at=? WHERE ticker=? AND broker=?",
            (round(price_val, 4), round(pnl_val, 4), now_str(), ticker, broker),
        )
        conn.commit()
        conn.close()


@_retry_locked
def update_position_peak(broker, ticker, price):
    """보유 중 고점(peak_price)을 가격 변동에 맞춰 올린다(내려가지는 않음)."""
    with closing(get_connection()) as conn:
        value = finite_or_none(price)
        if value is None or value <= 0:
            return          # 깨진 시세로 고점을 덮어쓰지 않는다
        conn.execute(
            "UPDATE positions SET peak_price=MAX(COALESCE(peak_price, 0), ?), updated_at=? "
            "WHERE ticker=? AND broker=?",
            (round(value, 4), now_str(), ticker, broker),
        )
        conn.commit()
        conn.close()


@_retry_locked
def update_position_stop(broker, ticker, stop_price):
    """v1.3 ATR 샹들리에 스탑 가격을 갱신한다(0 이상, 내릴 수는 없다)."""
    with closing(get_connection()) as conn:
        value = finite_or_none(stop_price)
        if value is None:
            return
        conn.execute(
            "UPDATE positions SET stop_price=MAX(COALESCE(stop_price, 0), ?), updated_at=? "
            "WHERE ticker=? AND broker=?",
            (round(value, 4), now_str(), ticker, broker),
        )
        conn.commit()
        conn.close()


@_retry_locked
def delete_position(broker, ticker, source="BOT"):
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM positions WHERE ticker=? AND broker=? AND source=?", (ticker, broker, source))
        conn.commit()
        conn.close()


# ---------------------------------------------------------------------------
# 매매 / 스냅샷 / 회고 / 입금 조회
# ---------------------------------------------------------------------------
@_retry_locked
def add_trade(broker, ticker, action, price, qty, fee=0.0, pnl=0.0, reason="",
              market_condition=None, order_id=None, status="FILLED", amount_usd=None,
              source="BOT", timestamp=None):
    """체결·차단·주문기록 한 줄 저장. 숫자 필드는 유한한 값으로만 저장한다.

    v1.9.1: NaN/Inf 가 그대로 들어가면 SQLite NULL → NOT NULL 오류로 기록 자체가
    실패했다. 가격·수량은 clean_float(음수 포함 0), 손익·수수료는 유한값만 쓴다.
    """
    # v2.3(ECC 보안): 주문/시세 오류 원문이 그대로 남지 않게 저장 직전 마스킹한다.
    reason = _mask_text(reason)
    market_condition = _mask_text(market_condition)
    with closing(get_connection()) as conn:
        ts = timestamp or now_str()
        price_v = finite_or_none(price) or 0.0
        qty_v = finite_or_none(qty) or 0.0
        fee_v = finite_or_none(fee) or 0.0
        pnl_v = finite_or_none(pnl) or 0.0
        amount_v = finite_or_none(amount_usd)
        if amount_v is None:
            amount_v = price_v * qty_v
        cur = conn.execute(
            """INSERT INTO trades (timestamp, ticker, action, price, qty, fee, pnl, reason,
                                   market_condition, broker, source, order_id, status, amount_usd)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ts, str(ticker or "").upper(), str(action or "").upper(), round(price_v, 4),
             round(qty_v, 6), round(fee_v, 4), round(pnl_v, 4),
             reason, market_condition, broker, source, order_id, status, round(amount_v, 4)),
        )
        conn.commit()
        new_id = cur.lastrowid
        conn.close()
        return new_id


def get_trades(limit=200, broker=None, source=None):
    limit = _clamp_limit(limit, 200)
    with closing(get_connection()) as conn:
        sql = "SELECT * FROM trades WHERE 1=1"
        params = []
        if broker:
            sql += " AND broker=?"
            params.append(broker)
        if source:
            sql += " AND source=?"
            params.append(source)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def get_recent_trades(limit=10, broker=None):
    return get_trades(limit=limit, broker=broker)


def get_snapshots(limit=90, broker="PAPER"):
    """누적 자산 곡선용 일일 스냅샷 목록 (오래된 순). 브로커별 곡선을 우선 사용."""
    limit = _clamp_limit(limit, 90)
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT * FROM broker_snapshots WHERE broker=? ORDER BY date DESC LIMIT ?",
            (broker, int(limit)),
        ).fetchall()
        if not rows and broker == "PAPER":
            rows = conn.execute(
                "SELECT * FROM daily_snapshots ORDER BY date DESC LIMIT ?", (int(limit),)
            ).fetchall()
        conn.close()
        return [dict(r) for r in reversed(rows)]


def get_snapshot_before(broker="PAPER", date_str=None):
    """해당 날짜 **이전**의 가장 최근 일일 스냅샷(전일 대비 수익률 기준값, v1.9.3).

    같은 날 재실행해도 기준값이 흔들리지 않도록 '오늘'이 아닌 마지막 스냅샷을 쓴다.
    """
    broker = (broker or "PAPER").upper()
    day = str(date_str or "")[:10]
    if not day:
        return None
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM broker_snapshots WHERE broker=? AND date<? ORDER BY date DESC LIMIT 1",
            (broker, day),
        ).fetchone()
        if row is None and broker == "PAPER":
            row = conn.execute(
                "SELECT * FROM daily_snapshots WHERE date<? ORDER BY date DESC LIMIT 1", (day,)
            ).fetchone()
        conn.close()
    return dict(row) if row else None


def get_latest_snapshot(broker="PAPER"):
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT * FROM broker_snapshots WHERE broker=? ORDER BY date DESC LIMIT 1", (broker,)
        ).fetchone()
        if row:
            conn.close()
            return dict(row)
        if broker != "PAPER":
            conn.close()
            return None
        row = conn.execute("SELECT * FROM daily_snapshots ORDER BY date DESC LIMIT 1").fetchone()
        conn.close()
        return dict(row) if row else None


@_retry_locked
def save_snapshot(date, total_equity, cash, stock_value, daily_return_pct,
                  cumulative_return_pct, holdings_summary, notes, broker="PAPER"):
    with closing(get_connection()) as conn:
        total_equity = finite_or_none(total_equity) or 0.0
        cash = finite_or_none(cash) or 0.0
        stock_value = finite_or_none(stock_value) or 0.0
        daily_return_pct = finite_or_none(daily_return_pct) or 0.0
        cumulative_return_pct = finite_or_none(cumulative_return_pct) or 0.0
        conn.execute(
            """INSERT OR REPLACE INTO broker_snapshots
               (broker, date, total_equity, cash, stock_value, daily_return_pct,
                cumulative_return_pct, holdings_summary, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (broker, date, round(total_equity, 2), round(cash, 2), round(stock_value, 2),
             round(daily_return_pct, 4), round(cumulative_return_pct, 4), holdings_summary, notes),
        )
        if broker != "PAPER":
            conn.commit()
            conn.close()
            return
        conn.execute(
            """INSERT OR REPLACE INTO daily_snapshots
               (date, total_equity, cash, stock_value, daily_return_pct, cumulative_return_pct,
                holdings_summary, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (date, round(total_equity, 2), round(cash, 2), round(stock_value, 2),
             round(daily_return_pct, 4), round(cumulative_return_pct, 4),
             holdings_summary, notes),
        )
        conn.commit()
        conn.close()


@_retry_locked
def add_reflection(created_at, issue, lesson, rule, version="v1.1"):
    # v1.8: 회고문에 API 키·토큰이 섞여 들어가지 않도록 저장 직전 마스킹한다.
    import security

    issue, lesson, rule = (security.mask_text(issue), security.mask_text(lesson),
                           security.mask_text(rule))
    with closing(get_connection()) as conn:
        conn.execute(
            """INSERT INTO ai_reflections (created_at, version, issue_identified, lesson_learned, rule_applied)
               VALUES (?, ?, ?, ?, ?)""",
            (created_at or now_str(), version, issue, lesson, rule),
        )
        conn.commit()
        conn.close()


def get_reflections(limit=10):
    limit = _clamp_limit(limit, 10)
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT * FROM ai_reflections ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def get_deposits(limit=50, broker=None):
    limit = _clamp_limit(limit, 50)
    with closing(get_connection()) as conn:
        if broker:
            rows = conn.execute("SELECT * FROM deposits WHERE broker=? ORDER BY id DESC LIMIT ?",
                                (str(broker).upper(), int(limit))).fetchall()
        else:
            rows = conn.execute("SELECT * FROM deposits ORDER BY id DESC LIMIT ?",
                                (int(limit),)).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def get_strategy_versions():
    with closing(get_connection()) as conn:
        rows = conn.execute("SELECT * FROM strategy_versions").fetchall()
        conn.close()

        def key(row):
            # 'v1.10' 이 'v1.9' 보다 뒤에 오도록 숫자로 정렬한다(문자열 정렬 오류 수정)
            parts = str(row["version"]).lstrip("vV").split(".")
            try:
                nums = tuple(int(p) for p in parts)
            except ValueError:
                nums = (0,)
            return (nums, str(row["release_date"]))

        return [dict(r) for r in sorted(rows, key=key, reverse=True)]


# ---------------------------------------------------------------------------
# 포트폴리오 요약 (현금 + 보유 평가액 + 수익률)
# ---------------------------------------------------------------------------
def _deposit_columns(conn):
    return {r[1] for r in conn.execute("PRAGMA table_info(deposits)").fetchall()}


def _deposit_total_usd(conn, broker=None):
    """입금 누계(달러). 구버전 DB(broker 컬럼 없음)도 읽을 수 있게 돈다."""
    cols = _deposit_columns(conn)
    if "broker" in cols and broker:
        row = conn.execute("SELECT COALESCE(SUM(amount_usd), 0) FROM deposits WHERE broker=?",
                           (broker,)).fetchone()
    else:
        row = conn.execute("SELECT COALESCE(SUM(amount_usd), 0) FROM deposits").fetchone()
    return finite_or_none(row[0]) if row else 0.0


def _deposit_count(conn, broker=None):
    cols = _deposit_columns(conn)
    if "broker" in cols and broker:
        row = conn.execute("SELECT COUNT(*) FROM deposits WHERE broker=?", (broker,)).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) FROM deposits").fetchone()
    return int(row[0] or 0) if row else 0


def deposits_usd_on(broker, date_str):
    """그날(로컬 날짜) 들어온 입금 누계(달러).

    v1.9.3: 일일 수익률에서 시드 충전액을 빼기 위한 헬퍼 — 입금은 수익이 아니다.
    구버전 DB(broker 컬럼 없음)도 읽을 수 있게 돈다.
    """
    day = str(date_str or "")[:10]
    if not day:
        return 0.0
    with closing(get_connection()) as conn:
        cols = _deposit_columns(conn)
        if "broker" in cols:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0) FROM deposits "
                "WHERE broker=? AND substr(timestamp, 1, 10)=?",
                ((broker or "PAPER").upper(), day),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0) FROM deposits "
                "WHERE substr(timestamp, 1, 10)=?",
                (day,),
            ).fetchone()
        conn.close()
    value = finite_or_none(row[0]) if row else 0.0
    return round(value or 0.0, 4)


def get_portfolio_summary(broker="PAPER", rate=DEFAULT_EXCHANGE_RATE):
    """현금 + 보유 평가액 + 손익 요약.

    v1.9.1: 실현손익은 **수수료를 빼기 전(총액)**으로 집계한다. 수수료는 따로
    `total_fees_usd` 로 보여 준다 — 예전에는 매도 손익에서 수수료를 뺀 값을
    '실현손익'으로 쓰면서 현금에서도 수수료를 빼, 회계 항등식이 매도 건마다
    수수료만큼(건당 약 1센트) 어긋났다.
    """
    broker = (broker or "PAPER").upper()
    rate = finite_or_none(rate) or DEFAULT_EXCHANGE_RATE
    positions = get_positions(broker=broker, source="BOT")
    ledger = get_ledger(broker)
    if broker == "PAPER":
        with closing(get_connection()) as conn:
            row = conn.execute("SELECT cash, initial_capital FROM portfolio WHERE id=1").fetchone()
            conn.close()
        cash = finite_or_none(row["cash"]) if row else 0.0
        initial = finite_or_none(row["initial_capital"]) if row else 0.0
    else:
        cash = finite_or_none(ledger["cash_usd"])
        initial = finite_or_none(ledger["initial_capital_usd"])
    cash = 0.0 if cash is None else cash
    initial = 0.0 if initial is None else initial

    stock_value = 0.0
    invested_cost = 0.0
    unrealized = 0.0
    for p in positions:
        shares = finite_or_none(p["shares"]) or 0.0
        avg = finite_or_none(p["avg_price"]) or 0.0
        price = finite_or_none(p.get("current_price"))
        price = avg if price is None or price <= 0 else price
        stock_value += shares * price
        invested_cost += shares * avg
        unrealized += shares * (price - avg)

    total_equity = cash + stock_value
    cum_return_pct = ((total_equity - initial) / initial * 100) if initial else 0.0
    unrealized_pct = (unrealized / invested_cost * 100) if invested_cost else 0.0

    with closing(get_connection()) as conn:
        row = conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN action='SELL' THEN pnl ELSE 0 END), 0) AS realized,
                      COALESCE(SUM(fee), 0) AS fees,
                      COALESCE(SUM(CASE WHEN action='SELL' THEN fee ELSE 0 END), 0) AS sell_fees
               FROM trades WHERE broker=? AND source='BOT'
                 AND UPPER(COALESCE(status,'FILLED')) IN ('FILLED','PARTIAL_FILLED')""",
            (broker,),
        ).fetchone()
        deposit_count = _deposit_count(conn, broker)
        conn.close()
    realized = finite_or_none(row["realized"]) or 0.0
    fees = finite_or_none(row["fees"]) or 0.0
    sell_fees = finite_or_none(row["sell_fees"]) or 0.0
    cap = finite_or_none(ledger["budget_cap_usd"]) or 0.0

    return {
        "broker": broker,
        "cash_usd": round(cash, 2),
        "cash_krw": int(cash * rate),
        "stock_value_usd": round(stock_value, 2),
        "stock_value_krw": int(stock_value * rate),
        "total_equity_usd": round(total_equity, 2),
        "total_equity_krw": int(total_equity * rate),
        "initial_capital_usd": round(initial, 2),
        "invested_cost_usd": round(invested_cost, 2),
        "unrealized_pnl_usd": round(unrealized, 2),
        "unrealized_pnl_pct": round(unrealized_pct, 2),
        "realized_pnl_usd": round(realized, 2),
        "realized_net_usd": round(realized - sell_fees, 2),
        "total_fees_usd": round(fees, 4),
        "deposit_count": deposit_count,
        "net_pnl_usd": round(unrealized + realized - fees, 2),
        "cumulative_return_pct": round(cum_return_pct, 2),
        "position_count": len(positions),
        "budget_cap_usd": round(cap, 2),
        "budget_cap_krw": int(cap * rate),
        "budget_used_usd": round(invested_cost, 2),
        "budget_used_pct": round((invested_cost / cap * 100) if cap else 0.0, 1),
        "rate": rate,
    }


def accounting_check(broker="PAPER", tolerance=0.01):
    """회계 항등식 검증 — 현금 + 평가액 == 초기자본 + 입금 + 실현 + 미실현 − 누적수수료.

    봇 원장(DB)만으로 계산한다. 브로커 대조(계좌 실제 잔고)와는 별개다.
    반환의 `diff` 가 tolerance(기본 1센트)보다 크면 어딘가에서 돈이 새거나 두 번 반영됐다.
    """
    broker = (broker or "PAPER").upper()
    ledger = get_ledger(broker)
    if broker == "PAPER":
        with closing(get_connection()) as conn:
            row = conn.execute("SELECT cash, initial_capital FROM portfolio WHERE id=1").fetchone()
            conn.close()
        cash = (finite_or_none(row["cash"]) or 0.0) if row else 0.0
        total_capital = (finite_or_none(row["initial_capital"]) or 0.0) if row else 0.0
    else:
        cash = finite_or_none(ledger["cash_usd"]) or 0.0
        total_capital = finite_or_none(ledger["initial_capital_usd"]) or 0.0

    positions = get_positions(broker=broker, source="BOT")
    stock_value = 0.0
    unrealized = 0.0
    for p in positions:
        shares = finite_or_none(p["shares"]) or 0.0
        avg = finite_or_none(p["avg_price"]) or 0.0
        price = finite_or_none(p.get("current_price"))
        price = avg if price is None or price <= 0 else price
        stock_value += shares * price
        unrealized += shares * (price - avg)

    with closing(get_connection()) as conn:
        row = conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN action='SELL' THEN pnl ELSE 0 END), 0) AS realized,
                      COALESCE(SUM(fee), 0) AS fees
               FROM trades WHERE broker=? AND source='BOT'
                 AND UPPER(COALESCE(status,'FILLED')) IN ('FILLED','PARTIAL_FILLED')""",
            (broker,),
        ).fetchone()
        deposits = _deposit_total_usd(conn, broker)
        conn.close()
    realized = finite_or_none(row["realized"]) or 0.0
    fees = finite_or_none(row["fees"]) or 0.0
    deposits = finite_or_none(deposits) or 0.0

    base_capital = round(total_capital - deposits, 6)   # 입금을 뺀 최초 시드
    lhs = cash + stock_value
    rhs = base_capital + deposits + realized + unrealized - fees
    diff = round(lhs - rhs, 6)
    return {
        "broker": broker,
        "ok": abs(diff) <= float(tolerance),
        "diff": diff,
        "tolerance": float(tolerance),
        "cash": round(cash, 4),
        "stock_value": round(stock_value, 4),
        "base_capital": round(base_capital, 4),
        "deposits": round(deposits, 4),
        "realized_pnl": round(realized, 4),
        "unrealized_pnl": round(unrealized, 4),
        "fees": round(fees, 4),
        "equity": round(lhs, 4),
        "positions": len(positions),
        "checked_at": now_str(),
    }


def get_fills_for_order(broker, order_id):
    """그 주문으로 원장에 실제 반영된 체결 행(부분체결 포함)."""
    if not order_id:
        return []
    with closing(get_connection()) as conn:
        rows = conn.execute(
            """SELECT * FROM trades WHERE broker=? AND order_id=?
                 AND UPPER(COALESCE(status,'FILLED')) IN ('FILLED','PARTIAL_FILLED')
               ORDER BY id""",
            (broker, str(order_id)),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 주문 로그 / 증권사 보유현황 / 안전장치 이벤트
# ---------------------------------------------------------------------------
@_retry_locked
def log_order(broker, symbol, side, qty, price=None, order_type="LIMIT", status="SENT",
              order_id=None, client_order_id=None, filled_qty=0.0, avg_fill_price=None,
              message="", dry_run="Y"):
    # v2.3(ECC 보안): 브로커 오류 원문에는 API 키·토큰이 섞일 수 있다 — 저장 직전 마스킹.
    message = _mask_text(message)
    with closing(get_connection()) as conn:
        ts = now_str()
        cur = conn.execute(
            """INSERT INTO orders (broker, client_order_id, order_id, symbol, side, qty, price,
                                   order_type, status, filled_qty, avg_fill_price, message,
                                   dry_run, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (broker, client_order_id, order_id, symbol, side, round(qty, 6),
             None if price is None else round(price, 4), order_type, status,
             round(filled_qty, 6), avg_fill_price, message, dry_run, ts, ts),
        )
        conn.commit()
        new_id = cur.lastrowid
        conn.close()
        return new_id


@_retry_locked
def update_order(order_row_id, **fields):
    """주문 한 줄의 상태·체결 정보를 갱신한다.

    v2.3(ECC fail-fast): 허용되지 않은 필드 이름은 **오류로 알린다**. 예전에는 조용히
    무시해서, 오타 하나로 체결 수량 반영이 소리 없이 사라질 수 있었다.
    컬럼 이름은 ORDER_UPDATE_COLUMNS 의 고정 SQL 조각만 쓰고 값은 바인딩한다.
    """
    if not fields:
        return
    unknown = sorted(k for k in fields if k not in ORDER_UPDATE_COLUMNS)
    if unknown:
        raise ValueError(f"주문 갱신에 허용되지 않은 항목: {', '.join(unknown)}")
    sets, params = [], []
    for k, v in fields.items():
        sets.append(ORDER_UPDATE_COLUMNS[k])
        params.append(_mask_text(v))
    sets.append("updated_at=?")
    params.append(now_str())
    params.append(order_row_id)
    with closing(get_connection()) as conn:
        # sets 는 ORDER_UPDATE_COLUMNS 의 고정 SQL 조각만 담는다(사용자 입력 아님).
        conn.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id=?", params)  # nosec B608
        conn.commit()
        conn.close()


def get_orders(limit=50, broker=None):
    limit = _clamp_limit(limit, 50)
    with closing(get_connection()) as conn:
        if broker:
            rows = conn.execute(
                "SELECT * FROM orders WHERE broker=? ORDER BY id DESC LIMIT ?", (broker, int(limit))
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def get_unresolved_orders(broker, statuses=None, limit=200):
    """결과가 확정되지 않은 주문(오래된 것 포함).

    v1.9.1: 예전에는 '최근 50건' 안에서만 찾아서, 주문이 많은 날에는 오래된 미확정 주문이
    목록 밖으로 밀려나 같은 종목 중복 주문 차단과 체결 대조가 모두 건너뛰어졌다.
    """
    statuses = tuple(statuses or ("SENDING", "UNKNOWN", "SENT", "PENDING", "PARTIALLY_FILLED"))
    limit = _clamp_limit(limit, 200)
    marks = ",".join("?" for _ in statuses)
    with closing(get_connection()) as conn:
        # marks 는 값마다 만든 '?' 자리표시자뿐이다(값은 아래에서 바인딩).
        sql = (f"SELECT * FROM orders WHERE broker=? AND dry_run='N' "
               f"AND UPPER(COALESCE(status,'')) IN ({marks}) "
               f"ORDER BY id DESC LIMIT ?")  # nosec B608
        rows = conn.execute(sql, (broker, *[s.upper() for s in statuses], int(limit))).fetchall()
        conn.close()
        return [dict(r) for r in rows]


@_retry_locked
def replace_broker_holdings(broker, holdings):
    """증권사 계좌의 실제 보유현황(읽기 전용 사본). 봇은 이 데이터로 매도하지 않는다."""
    with closing(get_connection()) as conn:
        conn.execute("DELETE FROM broker_holdings WHERE broker=?", (broker,))
        ts = now_str()
        for h in holdings:
            conn.execute(
                """INSERT OR REPLACE INTO broker_holdings
                   (broker, symbol, name, qty, avg_price, last_price, market_value, currency, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    broker, h.get("symbol"), h.get("name"), round(float(h.get("qty") or 0), 6),
                    h.get("avg_price"), h.get("last_price"), h.get("market_value"),
                    h.get("currency"), ts,
                ),
            )
        conn.commit()
        conn.close()


def get_broker_holdings(broker):
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT * FROM broker_holdings WHERE broker=? ORDER BY symbol", (broker,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


@_retry_locked
def log_safety_event(level, rule, detail="", broker=None):
    # v2.3(ECC 보안): 차단 사유에는 브로커 응답 원문이 붙는다 — 저장 직전 마스킹.
    detail = _mask_text(detail)
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO safety_events (created_at, broker, level, rule, detail) VALUES (?, ?, ?, ?, ?)",
            (now_str(), broker, level, rule, detail),
        )
        conn.commit()
        conn.close()


def get_safety_events(limit=20):
    limit = _clamp_limit(limit, 20)
    with closing(get_connection()) as conn:
        rows = conn.execute("SELECT * FROM safety_events ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        conn.close()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 의사결정 로그 (v1.2)
# ---------------------------------------------------------------------------
@_retry_locked
def add_decision_log(broker, symbol, action, decision, reason, price=None,
                     ema5=None, ema20=None, rsi14=None, gap_pct=None, trend=None,
                     quote_time=None, data_age_min=None, extra=None, created_at=None):
    """매수/매도를 '하지 않은 이유'까지 지표 스냅샷과 함께 남긴다.

    v1.8: 사유·부가정보에 비밀값이 섞이지 않도록 저장 전에 마스킹한다.
    """
    import security

    reason = security.mask_text(reason)
    if extra:
        extra = {k: (security.mask_text(v) if isinstance(v, str) else v) for k, v in dict(extra).items()}
    with closing(get_connection()) as conn:
        conn.execute(
            """INSERT INTO decision_logs (created_at, broker, symbol, action, decision, reason,
                                          price, ema5, ema20, rsi14, gap_pct, trend,
                                          quote_time, data_age_min, extra_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                created_at or now_str(), broker, (symbol or "").upper(), action, decision,
                reason, None if price is None else round(float(price), 4),
                None if ema5 is None else round(float(ema5), 4),
                None if ema20 is None else round(float(ema20), 4),
                None if rsi14 is None else round(float(rsi14), 2),
                None if gap_pct is None else round(float(gap_pct), 2),
                trend, quote_time,
                None if data_age_min is None else round(float(data_age_min), 1),
                json.dumps(extra, ensure_ascii=False) if extra else None,
            ),
        )
        conn.commit()
        new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.close()
        return new_id


def get_decision_logs(limit=100, broker=None, symbols=None, decisions=None, actions=None):
    limit = _clamp_limit(limit, 100)
    with closing(get_connection()) as conn:
        sql = "SELECT * FROM decision_logs WHERE 1=1"
        params = []
        if broker:
            sql += " AND broker=?"
            params.append(broker)
        if symbols:
            sql += " AND symbol IN (" + ",".join("?" * len(symbols)) + ")"
            params.extend([s.upper() for s in symbols])
        if decisions:
            sql += " AND decision IN (" + ",".join("?" * len(decisions)) + ")"
            params.extend(decisions)
        if actions:
            sql += " AND action IN (" + ",".join("?" * len(actions)) + ")"
            params.extend(actions)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 봇 위험 상태 — 연속 손실 / 당일 매수 일시정지 (v1.2)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# AI 사용량 집계 (v1.6) — 로컬/클라우드 호출·토큰·지연을 실제로 센다
# ---------------------------------------------------------------------------
AI_USAGE_KEYS = (
    "ai_calls_total", "ai_calls_local", "ai_calls_cloud", "ai_calls_failed",
    "ai_tokens_total", "ai_latency_ms_total", "ai_latency_samples",
    "ai_last_latency_ms", "ai_last_error", "ai_last_call_at",
)


def bump_ai_usage(provider_type, tokens=0, latency_ms=0, ok=True, error=None, date=None):
    """LLM 호출 1건을 집계한다. provider_type: LOCAL | CLOUD."""
    date = date or today_str()
    ptype = str(provider_type or "").upper()
    try:
        tokens = int(tokens or 0)
        latency_ms = int(latency_ms or 0)
    except (TypeError, ValueError):
        tokens, latency_ms = 0, 0
    inc = {
        "ai_calls_total": 1,
        f"ai_calls_{date}": 1,
        f"ai_{'local' if ptype == 'LOCAL' else 'cloud'}_calls_{date}": 1,
        "ai_tokens_total": tokens,
    }
    if ok:
        # 지연 평균은 성공 호출만 센다(타임아웃 대기 시간이 섞이면 실제 응답 속도를 왜곡한다)
        inc["ai_latency_ms_total"] = latency_ms
        inc["ai_latency_samples"] = 1
    if ptype == "LOCAL":
        inc["ai_calls_local"] = 1
    else:
        inc["ai_calls_cloud"] = 1
    if not ok:
        inc["ai_calls_failed"] = 1
    with closing(get_connection()) as conn:
        try:
            for key, value in inc.items():
                _incr_setting(conn, key, value)
            _set_setting_conn(conn, "ai_last_latency_ms", latency_ms)
            _set_setting_conn(conn, "ai_last_call_at", now_str())
            if error:
                _set_setting_conn(conn, "ai_last_error", str(error)[:300])
            conn.commit()
        finally:
            conn.close()


def _incr_setting(conn, key, amount):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    try:
        cur = float(row["value"]) if row and row["value"] not in (None, "") else 0.0
    except (TypeError, ValueError):
        cur = 0.0
    new_val = cur + float(amount)
    if float(new_val).is_integer():
        new_val = int(new_val)
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, str(new_val), now_str()),
    )


def _set_setting_conn(conn, key, value):
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, str(value), now_str()),
    )


def get_ai_usage(date=None):
    """대시보드 배너용 사용량 요약 — 값이 없으면 0(크래시 없음)."""
    date = date or today_str()
    with closing(get_connection()) as conn:
        try:
            rows = conn.execute("SELECT key, value FROM settings WHERE key LIKE 'ai_%'").fetchall()
        finally:
            conn.close()
        raw = {r["key"]: r["value"] for r in rows}

        def num(key):
            try:
                return float(raw.get(key) or 0)
            except (TypeError, ValueError):
                return 0.0

        samples = int(num("ai_latency_samples"))
        today = num(f"ai_calls_{date}")
        return {
            "date": date,
            "calls_total": int(num("ai_calls_total")),
            "calls_local": int(num("ai_calls_local")),
            "calls_cloud": int(num("ai_calls_cloud")),
            "calls_failed": int(num("ai_calls_failed")),
            "tokens_total": int(num("ai_tokens_total")),
            "today_calls": int(today),
            "today_local": int(num(f"ai_local_calls_{date}")),
            "today_cloud": int(num(f"ai_cloud_calls_{date}")),
            "avg_latency_ms": (num("ai_latency_ms_total") / samples) if samples else 0.0,
            "last_latency_ms": num("ai_last_latency_ms"),
            "last_error": raw.get("ai_last_error"),
            "last_call_at": raw.get("ai_last_call_at"),
        }


def reset_ai_usage():
    with closing(get_connection()) as conn:
        try:
            conn.execute("DELETE FROM settings WHERE key LIKE 'ai_%'")
            conn.commit()
        finally:
            conn.close()


def _empty_risk_state(broker):
    return {
        "broker": broker, "consecutive_losses": 0, "last_reset_date": today_str(),
        "paused": 0, "pause_reason": None, "updated_at": now_str(),
    }


def get_risk_state(broker="PAPER", date=None):
    """날짜가 바뀌면 연속 손실·일시정지를 자동 리셋한 상태를 돌려준다."""
    date = date or today_str()
    with closing(get_connection()) as conn:
        row = conn.execute("SELECT * FROM bot_risk_state WHERE broker=?", (broker,)).fetchone()
        if not row:
            conn.execute(
                "INSERT OR IGNORE INTO bot_risk_state (broker, consecutive_losses, last_reset_date, "
                "paused, pause_reason, updated_at) VALUES (?, 0, ?, 0, NULL, ?)",
                (broker, date, now_str()),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM bot_risk_state WHERE broker=?", (broker,)).fetchone()
        state = dict(row)
        if state.get("last_reset_date") != date:
            conn.execute(
                "UPDATE bot_risk_state SET consecutive_losses=0, last_reset_date=?, paused=0, "
                "pause_reason=NULL, updated_at=? WHERE broker=?",
                (date, now_str(), broker),
            )
            conn.commit()
            state = dict(conn.execute("SELECT * FROM bot_risk_state WHERE broker=?", (broker,)).fetchone())
        conn.close()
        return state


@_retry_locked
def register_trade_result(broker, pnl, limit=3, date=None):
    """매도 체결 손익을 기록한다. 손실이면 연속 손실 +1, 이익이면 0으로 리셋.

    연속 손실이 limit 이상이면 당일 신규 매수를 일시정지(paused=1).
    """
    date = date or today_str()
    state = get_risk_state(broker, date)
    losses = int(state.get("consecutive_losses") or 0)
    paused = 0
    reason = None
    if float(pnl) < 0:
        losses += 1
    else:
        losses = 0
    if limit and losses >= int(limit):
        paused = 1
        reason = f"연속 손실 {losses}회 (한도 {int(limit)}회) — 당일 신규 매수 중지"
    with closing(get_connection()) as conn:
        conn.execute(
            "UPDATE bot_risk_state SET consecutive_losses=?, paused=?, pause_reason=?, "
            "last_reset_date=?, updated_at=? WHERE broker=?",
            (losses, paused, reason, date, now_str(), broker),
        )
        conn.commit()
        conn.close()
        return {"consecutive_losses": losses, "paused": bool(paused), "pause_reason": reason}


@_retry_locked
def set_risk_paused(broker, paused, reason=None, date=None):
    date = date or today_str()
    get_risk_state(broker, date)
    with closing(get_connection()) as conn:
        conn.execute(
            "UPDATE bot_risk_state SET paused=?, pause_reason=?, updated_at=? WHERE broker=?",
            (1 if paused else 0, reason, now_str(), broker),
        )
        conn.commit()
        conn.close()


# ---------------------------------------------------------------------------
# 자가진단 보조
# ---------------------------------------------------------------------------
def table_columns(table):
    with closing(get_connection()) as conn:
        try:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        except sqlite3.Error:
            cols = []
        conn.close()
        return cols


def journal_mode():
    with closing(get_connection()) as conn:
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        except sqlite3.Error:
            mode = "unknown"
        conn.close()
        return str(mode).lower()


def integrity_check():
    with closing(get_connection()) as conn:
        try:
            rows = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        except sqlite3.Error as exc:
            rows = [f"error: {exc}"]
        conn.close()
        return rows


def count_rows(table):
    """일반 테이블(table)의 행 수. 없는 이름·내부 테이블·이상한 문자열은 0.

    v2.3(ECC·bandit B608): 예전에는 테이블 이름을 f-string 으로 그대로 붙여 SQL 식별자
    주입 표면이었다. 지금은 ①이름 모양 검사 ②sqlite_master 존재 확인을 모두 통과한
    이름만 큰따옴표로 감싸 조회한다.
    """
    name = str(table or "").strip()
    if not name or not _TABLE_NAME_RE.match(name):
        return 0
    with closing(get_connection()) as conn:
        try:
            found = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? COLLATE NOCASE",
                (name,),
            ).fetchone()
            if not found:
                conn.close()
                return 0
            # name 은 정규식 검사 + sqlite_master 존재 확인을 통과한 이름만 들어온다.
            n = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]  # nosec B608
        except sqlite3.Error:
            n = 0
        conn.close()
        return int(n)


if __name__ == "__main__":
    init_db()
    print("DB 초기화 완료:", DB_PATH)
    print(json.dumps(get_portfolio_summary("PAPER"), ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# v1.8 — DB 백업 / 복원 (대시보드 1클릭)
# ---------------------------------------------------------------------------
BACKUP_PREFIX = "trading_backup_"


def backup_database(target_path=None, note=""):
    """실행 중인 DB 를 안전하게 백업한다(SQLite 온라인 백업 API).

    - WAL 모드에서도 일관된 스냅샷을 만든다(파일 복사와 달리 쓰기 중에도 안전).
    - **임시 파일에 먼저 쓰고 검사한 뒤** 최종 경로로 원자적 교체한다(윈도우 잠금·부분 쓰기 방어).
    - 백업본에 대해 integrity_check 를 돌려 깨진 백업을 돌려주지 않는다.
    반환: {'ok','path','bytes','integrity','note','error'}
    """
    target_path = os.path.abspath(target_path or default_backup_path())
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    tmp_path = f"{target_path}.tmp{int(time.time() * 1000) % 100000}"
    integrity = ["not_written"]
    error = ""
    try:
        with closing(get_connection()) as src:
            dst = sqlite3.connect(tmp_path)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")   # 백업본은 단일 파일로 보관
                dst.commit()
            finally:
                dst.close()
        with closing(sqlite3.connect(tmp_path)) as check:
            integrity = [r[0] for r in check.execute("PRAGMA integrity_check").fetchall()]
        if integrity != ["ok"]:
            remove_with_retry(tmp_path)
            return {"ok": False, "path": None, "bytes": 0, "integrity": integrity,
                    "note": note, "created_at": now_str(),
                    "error": "백업본 무결성 검사 실패 — 기존 백업을 덮어쓰지 않았습니다"}
        replace_with_retry(tmp_path, target_path)
    except (OSError, sqlite3.Error) as exc:   # 윈도우 파일 잠금·권한·디스크 가득·잠금
        # v2.4: sqlite3.Error 도 잡는다. 예전에는 디스크 가득/잠금 시 예외가 화면까지 올라와
        # '1클릭 백업' 버튼이 Streamlit 스택트레이스를 띄웠다.
        error = f"백업 파일 쓰기 실패: {exc}"
        try:
            remove_with_retry(tmp_path)
        except OSError:
            pass
        return {"ok": False, "path": None, "bytes": 0, "integrity": integrity,
                "note": note, "created_at": now_str(), "error": error}
    ok = integrity == ["ok"]
    return {"ok": ok, "path": target_path,
            "bytes": os.path.getsize(target_path) if os.path.exists(target_path) else 0,
            "integrity": integrity, "note": note, "error": error,
            "created_at": now_str()}


def default_backup_path(directory=None):
    directory = directory or os.path.dirname(os.path.abspath(DB_PATH))
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(directory, f"{BACKUP_PREFIX}{stamp}.db")


def daemon_lock_path():
    """데몬 락 파일 경로(DB와 같은 폴더). bot_runner 와 복원 가드가 함께 쓴다."""
    return os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "bot_runner.lock")


def daemon_running():
    """자동매매 데몬이 살아 있는지(락 파일의 PID 기준). 없거나 깨졌으면 False."""
    try:
        path = daemon_lock_path()
        if not os.path.exists(path):
            return False
        with open(path, "r", encoding="utf-8") as f:
            raw = (f.read() or "").strip()
        pid = 0
        if raw:
            try:
                payload = json.loads(raw)
                pid = int(payload.get("pid") or 0) if isinstance(payload, dict) else 0
            except (ValueError, TypeError, AttributeError):
                try:
                    pid = int(raw.split()[0])
                except (ValueError, IndexError):
                    pid = 0
        return process_alive(pid) if pid else False
    except (OSError, ValueError, IndexError):
        return False


def restore_database(source_path, safety_copy=True, force=False):
    """백업 파일로 현재 DB 를 교체한다.

    **먼저 현재 DB 를 trading_backup_pre_restore_*.db 로 복사**한 뒤 교체하므로 되돌릴 수 있다.
    백업본의 무결성/필수 테이블을 확인한 뒤에만 교체하고, 교체 후 같은 확인을 다시 한다.

    v1.9.2: ① 데몬이 살아 있으면 복원을 거부한다(WAL 을 지우고 파일을 바꾸면 데몬 원장이 깨진다).
            ② 안전 사본은 SQLite 백업 API 로 떠서 WAL 에 있던 최신 체결까지 보존한다.
            ③ 임시 파일에 복사·검증한 뒤 원자적으로 교체한다(반쯤 덮어쓰지 않음).
    반환: {'ok','restored_from','safety_copy','tables','integrity','message'}
    """
    import shutil
    import zipfile

    source_path = str(source_path or "")
    if not source_path or not os.path.exists(source_path):
        return {"ok": False, "message": f"백업 파일이 없습니다: {source_path}"}
    if not force and daemon_running():
        return {"ok": False,
                "message": ("자동매매 데몬이 실행 중입니다. 복원하면 데몬이 쓰는 원장이 깨질 수 "
                            "있으니, 데몬을 먼저 종료한 뒤 다시 시도해 주세요.")}
    probe_path = source_path
    tmp_extract = None
    if zipfile.is_zipfile(source_path):
        # ZIP(패키지 백업) 이면 안의 .db 를 임시로 풀어 검사한다.
        import tempfile

        tmp_extract = tempfile.mkdtemp(prefix="qb_restore_")
        with zipfile.ZipFile(source_path) as zf:
            members = [m for m in zf.namelist() if m.lower().endswith(".db")]
            if not members:
                # v2.4: 여기서 바로 돌아가면 임시 폴더가 남는다(반복 시도 시 디스크 누수).
                shutil.rmtree(tmp_extract, ignore_errors=True)
                tmp_extract = None
                return {"ok": False, "message": "ZIP 안에 .db 파일이 없습니다."}
            probe_path = os.path.join(tmp_extract, os.path.basename(members[0]))
            with zf.open(members[0]) as src, open(probe_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
    try:
        try:
            probe = sqlite3.connect(probe_path)
            try:
                integrity = [r[0] for r in probe.execute("PRAGMA integrity_check").fetchall()]
                tables = {r[0] for r in probe.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            finally:
                probe.close()
        except sqlite3.DatabaseError as exc:
            return {"ok": False, "message": f"백업 파일을 읽을 수 없습니다(손상/형식 오류): {exc}"}
        if integrity != ["ok"]:
            return {"ok": False, "message": f"백업 파일이 손상되었습니다: {integrity[:2]}"}
        missing = {"portfolio", "positions", "trades", "settings"} - tables
        if missing:
            return {"ok": False, "message": "봇 DB 가 아닙니다(필수 테이블 누락: "
                                            + ", ".join(sorted(missing)) + ")"}
        safety_path = None
        if safety_copy and os.path.exists(DB_PATH):
            safety_path = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)),
                                       f"trading_backup_pre_restore_"
                                       f"{datetime.now():%Y%m%d_%H%M%S}.db")
            # v1.9.2: 파일 복사(copy2)는 WAL 에 남은 최신 체결을 놓친다 → 온라인 백업 API 사용.
            made = backup_database(safety_path, note="복원 전 자동 안전 사본")
            if not made.get("ok"):
                return {"ok": False,
                        "message": f"복원 전 안전 사본을 만들지 못했습니다: {made.get('error')}",
                        "safety_copy": None}
        # WAL/SHM 잔여 파일이 있으면 새 파일과 섞이지 않게 정리한다(윈도우 잠금은 재시도).
        for suffix in ("-wal", "-shm"):
            leftover = DB_PATH + suffix
            try:
                remove_with_retry(leftover)
            except OSError as exc:
                # 지우지 못하면 복원을 중단한다 — WAL 이 섞이면 원장이 깨진다.
                return {"ok": False, "message": f"WAL 잔여 파일을 지울 수 없습니다({leftover}): {exc}",
                        "safety_copy": safety_path}
        # v1.9.2: 임시 파일에 먼저 쓰고 검증한 뒤 원자적으로 교체한다(반쯤 덮어쓰기 방지).
        staged = f"{DB_PATH}.restore_tmp"
        try:
            retry_os(shutil.copy2, probe_path, staged)
            with closing(sqlite3.connect(staged)) as chk:
                staged_integrity = [r[0] for r in chk.execute("PRAGMA integrity_check").fetchall()]
            if staged_integrity != ["ok"]:
                remove_with_retry(staged)
                return {"ok": False, "message": f"복원 파일 검증 실패: {staged_integrity[:2]}",
                        "safety_copy": safety_path}
            replace_with_retry(staged, DB_PATH)
        except (OSError, sqlite3.Error) as exc:
            try:
                remove_with_retry(staged)
            except OSError:
                pass
            return {"ok": False,
                    "message": (f"복원 중 DB 파일을 교체하지 못했습니다(다른 창에서 대시보드/봇이 "
                                f"실행 중이면 모두 종료 후 다시 시도): {exc}"),
                    "safety_copy": safety_path}
        init_db()          # 스키마 마이그레이션(구버전 백업도 최신 스키마로)
        integrity_after = integrity_check()
        return {"ok": integrity_after == ["ok"], "restored_from": source_path,
                "safety_copy": safety_path, "integrity": integrity_after,
                "tables": sorted(tables),
                "message": "복원 완료" if integrity_after == ["ok"] else "복원 후 무결성 오류"}
    finally:
        if tmp_extract:
            shutil.rmtree(tmp_extract, ignore_errors=True)


def backup_stats():
    """현재 DB 요약(백업 전후 비교용)."""
    return {
        "path": DB_PATH,
        "bytes": os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0,
        "trades": count_rows("trades"),
        "positions": count_rows("positions"),
        # v1.9.1: 존재하지 않는 'snapshots' 테이블을 조회해 늘 0 이 나오던 버그 수정
        "snapshots": count_rows("broker_snapshots") + count_rows("daily_snapshots"),
        "reflections": count_rows("ai_reflections"),
        "orders": count_rows("orders"),
        "decision_logs": count_rows("decision_logs"),
        "integrity": integrity_check(),
        "journal_mode": journal_mode(),
    }
