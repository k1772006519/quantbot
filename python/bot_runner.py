"""
상시 백그라운드 데몬 (bot_runner.py) — v1.6
------------------------------------------
Streamlit 대시보드와 별개로 돌아가며,
- 미국 정규장(서머타임 자동) 중에는 설정 주기로 손절/익절·트레일링·진입 신호를 감시하고
- 장 마감 후에는 일일 스냅샷을 남긴다.
- 실전 잠금 스위치가 OFF면 모든 주문은 드라이런으로만 기록된다.
- v1.2: 중복 실행 방지(락 파일), 로그 자동 순환(5MB), 오류 시 지수 백오프로 계속 동작.

사용 예
    python bot_runner.py                 # 설정된 브로커, 15분 주기
    python bot_runner.py --interval 30   # 30분 주기
    python bot_runner.py --once          # 1회만 점검하고 종료
    python bot_runner.py --broker TOSS --interval 15
"""

import argparse
import json
import os
import platform
import signal
import sys
import time
from datetime import datetime

import database as db
import engine
import live_status
import security
from brokers import get_broker
from safety import market_status_text, safety_snapshot, unresolved_orders

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# v1.9.2: 로그·락을 DB 와 같은 폴더에 둔다. QUANTBOT_DB 로 임시 DB를 쓰면 파일도 함께 격리된다.
DATA_DIR = os.path.dirname(os.path.abspath(db.DB_PATH))
LOG_PATH = os.path.join(DATA_DIR, "bot_runner.log")
LOCK_PATH = os.path.join(DATA_DIR, "bot_runner.lock")
MIRROR_LOG_PATH = os.path.join(DATA_DIR, "logs", "bot_runner.log")   # v1.9.2 로그 폴더 사본
MAX_LOG_BYTES = 5 * 1024 * 1024
# 하트비트(락 파일 수정 시각)가 이만큼 끊기면 종료된 데몬의 흔적으로 본다.
# 강제 종료·정전·재부팅 후 PID 가 다른 프로세스에 재사용돼 '영원히 시작 불가'가 되는 것을 막는다.
LOCK_STALE_SECONDS = 45 * 60
_last_skip_state = None


def rotate_log():
    """로그가 5MB를 넘으면 .1 로 옮기고 새로 쓴다(무한 증가 방지).

    v1.9.1: 윈도우에서는 다른 프로세스(이전 인스턴스·백신·탐색기)가 로그 파일을 잠시
    잡고 있으면 os.remove/os.replace 가 PermissionError(WinError 5/32)로 실패한다.
    짧은 백오프로 재시도하고, 끝내 실패하면 로그를 잃지 않도록 그대로 이어 쓴다.
    """
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            backup = LOG_PATH + ".1"
            db.remove_with_retry(backup)
            db.replace_with_retry(LOG_PATH, backup)
    except OSError as exc:
        print(f"[경고] 로그 순환 실패(계속 기록): {exc}", file=sys.stderr, flush=True)


def log(msg):
    # v1.8: API 키·시크릿이 로그 파일에 남지 않도록 쓰기 직전에 마스킹한다.
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {security.mask_text(msg)}"
    print(line, flush=True)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        rotate_log()
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        _mirror_log(line)
    except PermissionError as exc:
        # 순간 잠금: 한 번만 짧게 재시도(로그 때문에 매매 루프를 멈추지 않는다)
        try:
            time.sleep(0.2)
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            print(f"[경고] 로그 파일 기록 실패: {exc}", file=sys.stderr, flush=True)
    except OSError as exc:
        print(f"[경고] 로그 파일 기록 실패: {exc}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# 중복 실행 방지
# ---------------------------------------------------------------------------
def _mirror_log(line):
    """data/logs/bot_runner.log 에도 같은 줄을 남긴다(실시간 모니터·외부 도구용)."""
    try:
        os.makedirs(os.path.dirname(MIRROR_LOG_PATH), exist_ok=True)
        if (os.path.exists(MIRROR_LOG_PATH)
                and os.path.getsize(MIRROR_LOG_PATH) > MAX_LOG_BYTES):
            db.remove_with_retry(MIRROR_LOG_PATH + ".1")
            db.replace_with_retry(MIRROR_LOG_PATH, MIRROR_LOG_PATH + ".1")
        with open(MIRROR_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        # 사본 기록 실패는 데몬을 멈추지 않는다(원본 로그는 이미 남았다).
        pass


def _pid_alive(pid):
    """PID 생존 확인. v1.9.2: 판단은 database.process_alive 에 모았다(윈도우 os.kill 금지).

    v2.2: 판단이 불가능한 순간(ctypes 오류·권한)은 '살아 있음'으로 본다 —
    잘못 락을 뺄면 데몬이 두 개 돌아 주문이 중복되기 때문이다.
    """
    try:
        return db.process_alive(pid)
    except Exception:      # noqa: BLE001 — 생존 판단 실패는 보수적으로
        return True


def _lock_info():
    """락 파일 내용 → {'pid': int, ...} / None. 구버전(숫자만) 형식도 읽는다."""
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as f:
            raw = (f.read() or "").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    try:
        return {"pid": int(raw.split()[0])}
    except (ValueError, IndexError):
        return None


def _lock_age_seconds():
    try:
        return time.time() - os.path.getmtime(LOCK_PATH)
    except OSError:
        return None


def touch_lock():
    """하트비트 — 살아 있는 데몬이 주기적으로 락 파일 시각을 갱신한다."""
    try:
        if not _lock_owner_is_us():
            return False
        os.utime(LOCK_PATH, None)
        return True
    except OSError:
        return False


def _lock_owner_is_us():
    info = _lock_info()
    try:
        return bool(info) and int(info.get("pid") or 0) == os.getpid()
    except (TypeError, ValueError):
        return False


def acquire_lock():
    """중복 실행 방지 락. 획득하지 못하면 False(데몬 시작 금지).

    v1.9.2: ① **O_CREAT|O_EXCL 원자적 생성** — 예전에는 '확인 후 쓰기'라서 두 데몬이
    동시에 시작하면 둘 다 락을 잡을 수 있었다(주문 중복).
    ② 락 파일에 PID·시작시각·호스트를 JSON 으로 쓰고, 살아 있는 데몬은 사이클마다
    수정 시각을 갱신(하트비트)한다. ③ PID 가 죽었거나, 살아있어도 45분째 하트비트가 없으면
    (재부팅 후 PID 재사용 등) 넘겨받는다. ④ 쥐가 만진 직후 빈 파일(10초 이내)은 양보한다.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    payload = json.dumps({
        "pid": os.getpid(),
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "host": platform.node()[:40],
    }, ensure_ascii=False)
    for _attempt in range(4):
        if os.path.exists(LOCK_PATH):
            info = _lock_info()
            age = _lock_age_seconds()
            if info is None:
                # 누군가 쓰는 중일 수 있다 → 짧은 시간은 양보한다.
                if age is not None and age < 10:
                    return False
                try:
                    db.remove_with_retry(LOCK_PATH)
                except OSError as exc:
                    print(f"[경고] 오래된 락 파일을 지우지 못했습니다({exc}) — 새로 시작하지 않습니다.",
                          file=sys.stderr, flush=True)
                    return False
                continue
            try:
                pid = int(info.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            alive = pid > 0 and _pid_alive(pid)
            stale = (not alive) or (age is not None and age > LOCK_STALE_SECONDS)
            if alive and not stale:
                return False
            if pid and alive and stale:
                print(f"[경고] PID {pid} 는 살아 있지만 하트비트가 {int(age or 0)}초째 없습니다 "
                      f"— 종료된 데몬의 흔적으로 보고 넘겨받습니다.", file=sys.stderr, flush=True)
            try:
                db.remove_with_retry(LOCK_PATH)
            except OSError as exc:
                print(f"[경고] 락 파일을 지우지 못했습니다({exc}) — 새로 시작하지 않습니다.",
                      file=sys.stderr, flush=True)
                return False
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            time.sleep(0.05)
            continue
        except OSError as exc:
            print(f"[경고] 락 파일을 쓰지 못했습니다({exc}) — 중복 실행 위험이 있어 데몬을 시작하지 않습니다.",
                  file=sys.stderr, flush=True)
            return False
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return True
    return False


def release_lock():
    try:
        if _lock_owner_is_us():
            db.remove_with_retry(LOCK_PATH)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 1회 점검
# ---------------------------------------------------------------------------
_SESSION = {"started_at": None}


def _session_started():
    if not _SESSION["started_at"]:
        _SESSION["started_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return _SESSION["started_at"]


def _live(state="running_cycle", step=None, broker=None, next_run_at=None,
          last_summary=None, force=False):
    """실시간 모니터용 상태 기록(실패해도 매매에 영향 없음)."""
    try:
        live_status.write(state=state, step=step, broker=broker, next_run_at=next_run_at,
                          last_summary=last_summary, started_at=_session_started(), force=force)
    except Exception:
        pass


def run_once(broker_name, force_market=False):
    db.init_db()
    touch_lock()
    _live("running_cycle", "주문 체결 대조", broker_name, force=True)
    market = market_status_text()
    snap = safety_snapshot(broker_name)
    log(
        f"점검 시작 · 브로커 {broker_name} · 장 {market['state']} ({market['dst']}, "
        f"KST {market['kst_window']}) · 잠금 {'해제' if snap['unlocked'] else 'ON(드라이런)'} · "
        f"일일손익 {snap['daily']['change_pct']:+.2f}% · 연속손실 {snap['consecutive_losses']}회"
    )
    try:
        reconciled = engine.reconcile_orders(broker_name)
        if reconciled:
            log(f"미체결 주문 확인: {reconciled}")
    except Exception as exc:
        log(f"주문 재확인 실패: {exc}")

    # v1.9.2: 재부팅·강제종료 후에도 남는 '결과 불명' 주문을 시작할 때 알린다.
    try:
        pending = unresolved_orders(broker_name)
        if pending:
            log(f"미확정 주문 {len(pending)}건 — 대시보드 '증권사 연동' 탭에서 실제 체결을 확인하세요 "
                f"({', '.join(sorted({str(o.get('symbol')) for o in pending}))})")
    except Exception as exc:
        log(f"미확정 주문 점검 실패: {exc}")

    if snap["kill_switch"]:
        log("수동 킬스위치가 켜져 있어 자동매매를 건너뜁니다.")
        _live("sleeping", "수동 킬스위치 — 자동매매 정지", broker_name,
              last_summary="킬스위치 ON: 주문을 보내지 않습니다", force=True)
        return None

    # 장 마감·휴장·조기 폐장 후에는 외부 브로커 주문이 어차피 전부 차단된다.
    # 사이클을 돌리면 차단 로그만 쌓이고 판단 근거도 낡은 시세이므로 건너뛴다.
    # (내장 모의투자는 일봉 종가 기준 검증이 목적이라 종전처럼 계속 돌린다)
    if not market["is_open"] and not force_market and broker_name != "PAPER":
        global _last_skip_state
        if _last_skip_state != market["state"]:
            _last_skip_state = market["state"]
            extra = f" (휴장: {market['holiday']})" if market.get("holiday") else ""
            log(f"{market['state']}{extra} — 외부 브로커 {broker_name} 신규 사이클 생략(주문 불가 시간대)")
        _live("sleeping", f"{market['state']} — 신규 사이클 생략(주문 불가 시간대)", broker_name,
              last_summary="장 마감/휴장: 시세·주문 판단을 건너뜁니다", force=True)
        return None
    _last_skip_state = None

    try:
        result = engine.run_trading_cycle(broker_name, force_market=force_market)
    except Exception as exc:
        log(f"사이클 오류: {exc}")
        raise

    log(
        f"사이클 완료 · 체결 {len(result['trades'])}건 / 차단 {len(result['blocked'])}건 · "
        f"총자산 ${result['summary']['total_equity_usd']:,.2f} "
        f"(누적 {result['summary']['cumulative_return_pct']:+.2f}%)"
    )
    for t in result["trades"]:
        log(f"  체결 {t['action']} {t['ticker']} {t['qty']:g}주 @ ${t['price']:,.2f} — {t['reason']}")
    for b in result["blocked"][:6]:
        log(f"  차단 {b.get('side', '')} {b['ticker']} — {b['reason']}")
    _live("sleeping", "다음 사이클 대기 중", broker_name, force=True,
          last_summary=(f"체결 {len(result['trades'])}건 / 차단 {len(result['blocked'])}건 · "
                        f"총자산 ${result['summary']['total_equity_usd']:,.2f} "
                        f"({result['summary']['cumulative_return_pct']:+.2f}%)"))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="AI 퀀트 봇 백그라운드 감시 데몬")
    parser.add_argument("--broker", default=None, help="PAPER / KIS / TOSS (기본: 설정값)")
    parser.add_argument("--interval", type=int, default=15, help="감시 주기(분), 기본 15분")
    parser.add_argument("--once", action="store_true", help="1회만 실행하고 종료")
    parser.add_argument("--force-market", action="store_true", help="장 시간이 아니어도 강제 실행(테스트)")
    args = parser.parse_args(argv)

    db.init_db()
    broker_name = (args.broker or db.get_setting("broker_mode", "PAPER") or "PAPER").upper()
    interval = max(1, args.interval) * 60

    if not args.once and not acquire_lock():
        log("이미 다른 자동매매 데몬이 실행 중입니다. 중복 실행을 막기 위해 종료합니다.")
        return 1

    # 실전 브로커 설정을 미리 점검해서 잘못된 키로 무한 재시도하지 않게 한다.
    broker = get_broker(broker_name)
    if broker.is_external:
        ok, msg, _ = broker.test_connection()
        log(f"실전 브로커 연결 점검({broker_name}): {'성공' if ok else '실패'} — {msg}")
        if not ok:
            log("연결 실패 상태로 데몬을 시작합니다. 주문은 모두 드라이런/차단으로 처리됩니다.")

    log(f"데몬 시작 · 브로커 {broker_name} · 주기 {args.interval}분 · 강제실행 {args.force_market} "
        f"· PID {os.getpid()}")
    _live("starting", "데몬 시작 — 설정 확인 중", broker_name, force=True)

    def _on_term(signum, _frame):
        # v1.9.2: taskkill(정상 종료 요청)·SIGTERM 에도 락을 남기지 않는다.
        log(f"종료 신호({signum}) — 락을 정리하고 종료합니다.")
        release_lock()
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (AttributeError, ValueError):
        pass
    errors = 0
    try:
        while True:
            try:
                run_once(broker_name, force_market=args.force_market)
                touch_lock()
                errors = 0
            except KeyboardInterrupt:
                log("사용자 중단")
                return 0
            except Exception as exc:
                errors += 1
                backoff = min(interval, 30 * (2 ** min(errors, 4)))
                log(f"루프 오류 {errors}회: {exc} — {backoff}초 후 재시도")
                if args.once:
                    return 1
                time.sleep(backoff)
                continue
            if args.once:
                return 0

            market = market_status_text()
            if market["is_open"] or args.force_market:
                sleep_s = interval
            else:
                # 장 마감 시에는 5분 단위로만 깨어나 장 개장을 확인한다(자원 절약).
                sleep_s = min(interval, 300)
            next_at = datetime.fromtimestamp(time.time() + sleep_s).strftime("%H:%M:%S")
            log(f"대기 {sleep_s // 60}분 · 다음 점검 {next_at} (장 {market['state']})")
            _live("sleeping", "다음 사이클 대기 중", broker_name, next_run_at=next_at, force=True)
            try:
                time.sleep(sleep_s)
            except KeyboardInterrupt:
                log("사용자 중단")
                return 0
    finally:
        if not args.once:
            try:
                live_status.mark_stopped("데몬 종료")
            except Exception:
                pass
            release_lock()


if __name__ == "__main__":
    sys.exit(main())
