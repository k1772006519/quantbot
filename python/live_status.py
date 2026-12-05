"""
실시간 작업 상태 (live_status.json) — v1.9.2
-------------------------------------------
"지금 데몬이 무엇을 하고 있는지"를 대시보드에서 볼 수 있게, 데몬·엔진이 현재 단계를
작은 JSON 파일에 원자적으로 남긴다.

- 상태: starting / running_cycle / sleeping / stopped
- PID 는 살아 있는지 **호출하는 쪽에서 검증**한다(죽은 PID 를 '실행 중'으로 보이게 하지 않는다).
- 쓰기는 임시 파일 → os.replace (원자적) 이라 반쯤 쓰인 JSON 이 남지 않는다.
- DB 와 같은 폴더에 두므로 QUANTBOT_DB 로 임시 DB를 쓰면 상태 파일도 함께 격리된다.
"""

import json
import os
from datetime import datetime

import database as db

STATES = ("starting", "running_cycle", "sleeping", "stopped")
STATE_LABELS = {
    "starting": "🟡 시작 중",
    "running_cycle": "🟢 작업 중",
    "sleeping": "🔵 대기 중",
    "stopped": "⚪ 중지됨",
    "unknown": "⚪ 알 수 없음",
}
STEP_EXAMPLES = ("시세 수집 중", "종목별 신호/뉴스 분석", "주문 체결 대조", "다음 사이클 대기 중")

# 같은 내용을 짧은 간격으로 반복 기록하지 않는다(디스크·바이러스 백신 부담 방지).
_LAST = {"at": 0.0, "fingerprint": None}
MIN_WRITE_INTERVAL = 1.0


def data_dir():
    return os.path.dirname(os.path.abspath(db.DB_PATH))


def status_path():
    return os.path.join(data_dir(), "live_status.json")


def log_dir():
    return os.path.join(data_dir(), "logs")


def log_path():
    return os.path.join(log_dir(), "bot_runner.log")


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write(state="running_cycle", step=None, pid=None, next_run_at=None, last_summary=None,
          broker=None, force=False, **extra):
    """현재 상태를 원자적으로 기록한다. 실패해도 매매를 막지 않는다(상태 파일은 부가 정보다)."""
    state = state if state in STATES else "running_cycle"
    payload = {
        "state": state,
        "pid": int(pid) if pid is not None else os.getpid(),
        "current_step": (step or "")[:120],
        "started_at": extra.pop("started_at", None),
        "updated_at": now_str(),
        "next_run_at": next_run_at or "",
        "last_summary": (last_summary or "")[:300],
        "broker": (broker or "")[:20],
    }
    payload.update({k: v for k, v in extra.items() if isinstance(v, (str, int, float, bool, type(None)))})
    fingerprint = json.dumps({k: payload[k] for k in ("state", "current_step", "next_run_at",
                                                      "last_summary", "broker")}, ensure_ascii=False)
    import time
    if not force and fingerprint == _LAST["fingerprint"] and (time.time() - _LAST["at"]) < MIN_WRITE_INTERVAL:
        return False
    path = status_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        db.replace_with_retry(tmp, path)
        _LAST["at"] = time.time()
        _LAST["fingerprint"] = fingerprint
        return True
    except (OSError, TypeError, ValueError):
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def read(path=None):
    """상태 파일을 읽는다. 없거나 깨졌으면 {}."""
    path = path or status_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_running(status=None):
    """PID 가 실제로 살아 있고 상태가 stopped 가 아닌지."""
    status = status if status is not None else read()
    if not status:
        return False
    pid = status.get("pid")
    if not pid:
        return False
    try:
        alive = db.process_alive(int(pid))
    except (TypeError, ValueError):
        return False
    return alive and str(status.get("state") or "") != "stopped"


def snapshot():
    """대시보드 표시용 — PID 생존을 검증해 '죽은 PID = 중지됨'으로 정직하게 돌려준다."""
    raw = read()
    if not raw:
        return {"state": "stopped", "state_label": STATE_LABELS["stopped"], "pid": None,
                "current_step": "", "started_at": "", "updated_at": "", "next_run_at": "",
                "last_summary": "", "broker": "", "alive": False, "stale": False,
                "age_seconds": None, "present": False}
    alive = is_running(raw)
    state = str(raw.get("state") or "").strip()
    if state not in STATES:
        state = "unknown" if alive else "stopped"
    if not alive:
        state = "stopped"
    age = None
    try:
        updated = datetime.strptime(str(raw.get("updated_at") or ""), "%Y-%m-%d %H:%M:%S")
        age = max(0.0, (datetime.now() - updated).total_seconds())
    except (TypeError, ValueError):
        age = None
    out = dict(raw)
    out.update({
        "state": state,
        "state_label": STATE_LABELS.get(state, STATE_LABELS["unknown"]),
        "alive": alive,
        "stale": bool(alive and age is not None and age > 60 * 30),
        "age_seconds": age,
        "present": True,
    })
    return out


def mark_stopped(reason=""):
    raw = read()
    write(state="stopped", step=reason or "데몬 종료", pid=raw.get("pid") or os.getpid(),
          started_at=raw.get("started_at"), last_summary=raw.get("last_summary"),
          broker=raw.get("broker"), force=True)


def tail_log(lines=25, path=None):
    """로그 마지막 N줄(비밀값 마스킹). 파일이 크면 끝부분만 읽는다."""
    import security

    path = path or log_path()
    if not os.path.exists(path):
        return []
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > 128 * 1024:
                f.seek(-128 * 1024, os.SEEK_END)
                f.readline()          # 잘린 첫 줄은 버린다
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    rows = [security.mask_text(line.rstrip("\n")) for line in text.splitlines() if line.strip()]
    return rows[-int(lines):]
