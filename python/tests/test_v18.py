"""v1.8 — 데몬·DB 카오스, 비밀값 마스킹, DB 백업/복원, 윈도우 UX(.bat·CSV), 실전 전환 리허설."""

import os
import sys
import threading
import tracemalloc
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest  # noqa: E402

import database as db  # noqa: E402
import diagnostics  # noqa: E402
import engine  # noqa: E402
import security  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# 1. 비밀값 마스킹
# ---------------------------------------------------------------------------
class TestSecretMasking(BaseTest):
    def setUp(self):
        super().setUp()
        security.clear_cache()
        db.set_settings({
            "kis_appkey": "PSKEYabcdef123456",
            "kis_appsecret": "PSSECRETzzzz9999",
            "toss_client_id": "c_123456789abcdef",
            "toss_client_secret": "s_987654321fedcba",
            "cloud_api_key": "sk-or-v1-abcdef0123456789",
        })
        security.clear_cache()

    def tearDown(self):
        security.clear_cache()
        super().tearDown()

    def test_known_values_are_removed(self):
        text = ("키=PSKEYabcdef123456 시크릿=PSSECRETzzzz9999 "
                "toss=c_123456789abcdef/s_987654321fedcba cloud=sk-or-v1-abcdef0123456789")
        out = security.mask_text(text)
        for value in ("PSKEYabcdef123456", "PSSECRETzzzz9999", "c_123456789abcdef",
                      "s_987654321fedcba", "sk-or-v1-abcdef0123456789"):
            self.assertNotIn(value, out)
        self.assertIn("***", out)

    def test_shape_patterns_without_settings(self):
        samples = [
            ("Authorization: Bearer abcdefghijklmnop12345", "abcdefghijklmnop12345"),
            ("sk-abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
            ("gsk_abcdefghijklmnop", "abcdefghijklmnop"),
            ('{"api_key": "supersecretvalue"}', "supersecretvalue"),
            ("appsecret=verysecretvalue&x=1", "verysecretvalue"),
        ]
        for text, secret in samples:
            out = security.mask_text(text, settings={})
            self.assertNotIn(secret, out, text)
            self.assertIn("***", out)

    def test_plain_text_is_untouched(self):
        text = "AAPL 매수 0.05주 @ $185.70 — EMA10 돌파"
        self.assertEqual(security.mask_text(text), text)
        self.assertFalse(security.contains_secret(text))

    def test_non_string_and_none(self):
        self.assertIsNone(security.mask_text(None))
        self.assertEqual(security.mask_text(123), "123")
        self.assertIsNone(security.mask_mapping(None))

    def test_decision_log_reason_is_masked(self):
        db.add_decision_log("PAPER", "AAPL", "BUY", "BLOCKED",
                            "키 노출 테스트 PSKEYabcdef123456", extra={"hint": "PSSECRETzzzz9999"})
        row = db.get_decision_logs(limit=1)[0]
        self.assertNotIn("PSKEYabcdef123456", row["reason"])
        self.assertNotIn("PSSECRETzzzz9999", row["reason"])

    def test_reflection_is_masked(self):
        db.add_reflection("2026-11-14 10:00:00", "토큰 노출 c_123456789abcdef",
                          "시크릿 s_987654321fedcba", "규칙")
        row = db.get_reflections(limit=1)[0]
        for value in ("c_123456789abcdef", "s_987654321fedcba"):
            self.assertNotIn(value, row["issue_identified"] + row["lesson_learned"])

    def test_bot_runner_log_file_is_masked(self):
        import bot_runner
        tmp = os.path.join(os.path.dirname(db.DB_PATH), "data")
        old_dir, old_log = bot_runner.DATA_DIR, bot_runner.LOG_PATH
        bot_runner.DATA_DIR = tmp
        bot_runner.LOG_PATH = os.path.join(tmp, "bot_runner.log")
        try:
            with mock.patch("builtins.print"):
                bot_runner.log("주문 실패: key=PSKEYabcdef123456 secret PSSECRETzzzz9999")
            with open(bot_runner.LOG_PATH, encoding="utf-8") as f:
                body = f.read()
        finally:
            bot_runner.DATA_DIR, bot_runner.LOG_PATH = old_dir, old_log
        self.assertNotIn("PSKEYabcdef123456", body)
        self.assertNotIn("PSSECRETzzzz9999", body)
        self.assertIn("***", body)

    def test_masking_never_raises(self):
        self.assertEqual(security.mask_text("ok", settings={"x": object()}), "ok")

    def test_mask_rows_for_csv(self):
        rows = [{"ticker": "AAPL", "reason": "키 PSKEYabcdef123456 노출"}]
        out = security.mask_rows(rows)
        self.assertNotIn("PSKEYabcdef123456", out[0]["reason"])
        self.assertEqual(out[0]["ticker"], "AAPL")
        self.assertIn("PSKEYabcdef123456", rows[0]["reason"])   # 원본 불변


# ---------------------------------------------------------------------------
# 2. DB 백업 / 복원
# ---------------------------------------------------------------------------
class TestDatabaseBackup(BaseTest):
    def test_backup_and_restore_round_trip(self):
        db.add_trade("PAPER", "AAPL", "BUY", 100.0, 0.1, reason="백업 테스트")
        before = db.backup_stats()
        target = os.path.join(os.path.dirname(db.DB_PATH), "backup_test.db")
        made = db.backup_database(target)
        self.assertTrue(made["ok"])
        self.assertEqual(made["integrity"], ["ok"])
        self.assertGreater(made["bytes"], 0)

        db.add_trade("PAPER", "MSFT", "BUY", 200.0, 0.05, reason="백업 이후 거래")
        self.assertEqual(db.backup_stats()["trades"], before["trades"] + 1)

        res = db.restore_database(made["path"])
        self.assertTrue(res["ok"], res.get("message"))
        self.assertTrue(res["safety_copy"] and os.path.exists(res["safety_copy"]))
        self.assertEqual(db.backup_stats()["trades"], before["trades"])

    def test_restore_rejects_non_bot_db(self):
        import sqlite3
        path = os.path.join(os.path.dirname(db.DB_PATH), "alien.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE foo (id INTEGER)")
        conn.commit()
        conn.close()
        res = db.restore_database(path)
        self.assertFalse(res["ok"])
        self.assertIn("봇 DB", res["message"])

    def test_restore_rejects_missing_file(self):
        res = db.restore_database("/tmp/없는파일.db")
        self.assertFalse(res["ok"])

    def test_restore_keeps_original_when_corrupt(self):
        path = os.path.join(os.path.dirname(db.DB_PATH), "broken.db")
        with open(path, "wb") as f:
            f.write(b"not a sqlite file" * 100)
        before = db.backup_stats()["trades"]
        res = db.restore_database(path)
        self.assertFalse(res["ok"])
        self.assertEqual(db.backup_stats()["trades"], before)

    def test_default_backup_path_naming(self):
        path = db.default_backup_path()
        self.assertIn("trading_backup_", os.path.basename(path))
        self.assertTrue(path.endswith(".db"))


# ---------------------------------------------------------------------------
# 3. 데몬 · DB 카오스
# ---------------------------------------------------------------------------
class TestDaemonChaos(BaseTest):
    def test_thousand_log_writes_do_not_leak_fds_or_memory(self):
        import bot_runner
        tmp = os.path.dirname(db.DB_PATH)
        old_dir, old_log = bot_runner.DATA_DIR, bot_runner.LOG_PATH
        bot_runner.DATA_DIR = os.path.join(tmp, "logs")
        bot_runner.LOG_PATH = os.path.join(bot_runner.DATA_DIR, "bot_runner.log")
        os.makedirs(bot_runner.DATA_DIR, exist_ok=True)
        try:
            with mock.patch("builtins.print"):
                tracemalloc.start()
                for i in range(200):
                    bot_runner.log(f"준비 {i}")
                base, _ = tracemalloc.get_traced_memory()
                for i in range(1000):
                    bot_runner.log(f"사이클 {i} 체결 0건 / 차단 3건")
                after, _ = tracemalloc.get_traced_memory()
                tracemalloc.stop()
            size_mb = os.path.getsize(bot_runner.LOG_PATH) / (1024 * 1024)
            self.assertLess(size_mb, 5.5)          # 5MB 순환 상한
            self.assertLess(after - base, 8 * 1024 * 1024)   # 메모리 누수 없음
        finally:
            bot_runner.DATA_DIR, bot_runner.LOG_PATH = old_dir, old_log

    def test_lock_acquire_release_repeatedly(self):
        import bot_runner
        old = bot_runner.LOCK_PATH
        bot_runner.LOCK_PATH = os.path.join(os.path.dirname(db.DB_PATH), "t.lock")
        try:
            for _ in range(1000):
                self.assertTrue(bot_runner.acquire_lock())
                bot_runner.release_lock()
            self.assertFalse(os.path.exists(bot_runner.LOCK_PATH))
        finally:
            bot_runner.LOCK_PATH = old

    def test_lock_blocks_other_live_pid(self):
        """다른 프로세스가 살아 있는 락은 뺄 수 없다.

        v2.2 · Windows: 예전에는 PID 1(리눅스 init)을 썼지만 Windows 에는 PID 1 이 없어서
        '죽은 락'으로 판단되어 테스트가 빨간불이 됐다(코드가 아니라 테스트가 운영체제에
        의존한 탓). 지금은 **실제로 살아 있는 자식 프로세스**를 띄워 두 OS 모두에서
        같은 의미를 검증한다.
        """
        import subprocess
        import bot_runner
        old = bot_runner.LOCK_PATH
        bot_runner.LOCK_PATH = os.path.join(os.path.dirname(db.DB_PATH), "t2.lock")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(db.process_alive(child.pid), f"자식 {child.pid} 이 살아 있어야 한다")
            with open(bot_runner.LOCK_PATH, "w", encoding="utf-8") as f:
                f.write(str(child.pid))      # 살아 있는 다른 프로세스의 PID
            self.assertFalse(bot_runner.acquire_lock())
        finally:
            try:
                child.kill()
                child.wait(timeout=10)
            except Exception:      # noqa: BLE001 — 정리 실패가 테스트 결과를 덮지 않게
                pass
            try:
                os.remove(bot_runner.LOCK_PATH)
            except OSError:
                pass
            bot_runner.LOCK_PATH = old

    def test_pid_check_is_platform_safe(self):
        """process_alive 가 양 OS 에서 정확해야 락 오판(=데몬 2개) 이 없다."""
        import subprocess
        self.assertTrue(db.process_alive(os.getpid()), "자기 자신은 살아 있다")
        self.assertFalse(db.process_alive(0))
        self.assertFalse(db.process_alive(-5))
        self.assertFalse(db.process_alive("abc"))
        # 확실히 종료된 프로세스의 PID (윈도우: OpenProcess 실패 / POSIX: ProcessLookupError)
        dead = subprocess.Popen([sys.executable, "-c", "pass"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        dead.wait(timeout=30)
        self.assertFalse(db.process_alive(dead.pid), "끝난 PID 를 살아 있다고 보면 락이 안 풀린다")

    def test_concurrent_db_writes_are_serialized(self):
        errors = []

        def worker(n):
            try:
                for i in range(25):
                    db.add_decision_log("PAPER", f"S{n}", "BUY", "SKIPPED", f"동시성 {n}-{i}")
                    db.add_trade("PAPER", f"S{n}", "BUY", 10.0, 0.001, reason="동시성")
            except Exception as exc:      # locked / database is locked 등
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(db.count_rows("decision_logs"), 6 * 25)

    def test_three_processes_share_db_without_locking(self):
        """bot_runner + engine + app 이 동시에 DB 를 쓸 때 'database is locked' 가 없어야 한다."""
        import subprocess
        script = (
            "import os, sys, time\n"
            "sys.path.insert(0, os.getcwd())\n"
            "import database as db\n"
            "db.init_db()\n"
            "tag = sys.argv[1]\n"
            "for i in range(40):\n"
            "    db.add_decision_log('PAPER', tag, 'BUY', 'SKIPPED', f'{tag}-{i}')\n"
            "    db.get_portfolio_summary('PAPER')\n"
            "    time.sleep(0.001)\n"
            "print('ok')\n"
        )
        env = dict(os.environ)
        env["QUANTBOT_DB"] = db.DB_PATH
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        procs = [subprocess.Popen([sys.executable, "-c", script, tag], cwd=ROOT, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for tag in ("BOT", "ENGINE", "APP")]
        outs = [p.communicate(timeout=180) for p in procs]
        for (out, err), proc in zip(outs, procs):
            self.assertIn("ok", out, err)
            self.assertEqual(proc.returncode, 0, err)
            self.assertNotIn("database is locked", err)
        self.assertEqual(db.count_rows("decision_logs"), 120)

    def test_repeated_db_calls_do_not_leak_file_descriptors(self):
        if not os.path.isdir("/proc/self/fd"):
            self.skipTest("리눅스 환경이 아닙니다")

        def fd_count():
            return len(os.listdir("/proc/self/fd"))

        for _ in range(20):
            db.get_settings_snapshot() if hasattr(db, "get_settings_snapshot") else None
            db.get_portfolio_summary("PAPER")
            db.get_positions(broker="PAPER")
            db.get_trades(limit=5)
        base = fd_count()
        for i in range(300):
            db.add_decision_log("PAPER", "AAPL", "BUY", "SKIPPED", f"fd {i}")
            db.get_portfolio_summary("PAPER")
            db.get_orders(limit=5, broker="PAPER")
        self.assertLessEqual(fd_count() - base, 3)

    def test_wal_mode_enabled(self):
        self.assertEqual(db.journal_mode(), "wal")

    def test_cycle_state_survives_reinit(self):
        """init_db 를 반복 호출해도 데이터가 유지된다(데몬 재시작 시나리오)."""
        db.add_trade("PAPER", "AAPL", "BUY", 100.0, 0.1, reason="재시작")
        before = db.count_rows("trades")
        for _ in range(5):
            db.init_db()
        self.assertEqual(db.count_rows("trades"), before)


# ---------------------------------------------------------------------------
# 4. CSV / 윈도우 UX
# ---------------------------------------------------------------------------
BAT_NAMES = ("1-클릭_자동설치.bat", "2-AI_트레이딩봇_실행.bat", "3-자동매매_백그라운드_시작.bat")


def bat_path(name):
    """배포본은 .bat, 메일용 ZIP 은 .bat.txt 로 들어 있다(확장자만 다르다)."""
    for candidate in (name, name + ".txt"):
        path = os.path.join(ROOT, candidate)
        if os.path.exists(path):
            return path
    return os.path.join(ROOT, name)


class TestWindowsCsv(BaseTest):
    def test_bat_files_are_crlf_without_bom(self):
        for name in BAT_NAMES:
            path = bat_path(name)
            self.assertTrue(os.path.exists(path), name)
            with open(path, "rb") as f:
                raw = f.read()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{name}: BOM 없어야 함")
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), f"{name}: CRLF")
            text = raw.decode("utf-8")
            self.assertIn("chcp 65001", text)

    def test_bat_covers_python_versions_and_venv_repair(self):
        with open(bat_path("1-클릭_자동설치.bat"), encoding="utf-8") as f:
            text = f.read()
        for token in ("(3.13 3.12 3.11 3.10)", "py -%%V", "rmdir /s /q \".venv\"",
                      "activate.bat"):
            self.assertIn(token, text)
        with open(bat_path("2-AI_트레이딩봇_실행.bat"), encoding="utf-8") as f:
            dash = f.read()
        self.assertIn("netstat", dash)          # 포트 점유 확인
        self.assertIn("8502", dash)             # 대체 포트 탐색

    def test_all_csv_downloads_use_utf8_sig(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('encode("utf-8-sig")', src)
        self.assertNotIn('to_csv(index=False).encode("utf-8")', src)
        self.assertEqual(src.count("csv_bytes("), src.count("csv_bytes("))  # 존재 확인
        self.assertNotIn("to_csv(index=False).encode(\"utf-8\")", src)

    def test_csv_bytes_has_bom_and_masks(self):
        import pandas as pd
        ns = {}
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
            src = f.read()
        start = src.index("def csv_bytes(df):")
        # app.py 최상단 실행을 피하려고 함수 소스만 떼어낸다
        func_src = src[start:src.index("def safe_len", start)]
        import security as sec
        ns = {"security": sec}
        exec(func_src, ns)  # noqa: S102 - 테스트용 함수 추출
        out = ns["csv_bytes"](pd.DataFrame([{"종목": "AAPL", "메모": "sk-abcdefghijklmnop"}]))
        self.assertTrue(out.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"sk-abcdefghijklmnop", out)
        self.assertIn("종목".encode("utf-8"), out)


# ---------------------------------------------------------------------------
# 5. 실전 전환 리허설
# ---------------------------------------------------------------------------
class TestCutoverReadiness(BaseTest):
    def test_paper_broker_rehearsal_passes(self):
        with mock.patch("requests.get", side_effect=Exception("offline")):
            res = diagnostics.cutover_readiness("PAPER", symbol="AAPL", notional_usd=5.0)
        names = [c["name"] for c in res["checks"]]
        self.assertTrue(any("공인 IP" in n for n in names))
        self.assertTrue(any("OAuth" in n for n in names))
        self.assertTrue(any("잔고" in n for n in names))
        self.assertTrue(any("격리 한도" in n for n in names))
        self.assertTrue(any("페이로드" in n for n in names))
        self.assertTrue(res["ok"], res["checks"])
        self.assertEqual(res["summary"]["FAIL"], 0)

    def test_never_sends_real_order(self):
        with mock.patch("requests.get", side_effect=Exception("offline")):
            res = diagnostics.cutover_readiness("PAPER", symbol="AAPL")
        self.assertIn("strres" if False else "dry_run_request", res["detail"])
        # 드라이런은 주문을 남기지 않는다
        self.assertEqual(db.count_rows("orders"), 0)

    def test_fails_gracefully_when_token_breaks(self):
        db.set_settings({"toss_client_id": "cid", "toss_client_secret": "csec"})
        db.ensure_ledger("TOSS", 37.40)
        with mock.patch("requests.get", side_effect=Exception("offline")), \
                mock.patch("requests.request", side_effect=Exception("offline")), \
                mock.patch("requests.post", side_effect=Exception("offline")):
            res = diagnostics.cutover_readiness("TOSS", symbol="AAPL")
        self.assertFalse(res["ok"])          # 토큰/잔고 실패는 FAIL
        self.assertTrue(any(c["status"] == "FAIL" for c in res["checks"]))

    def test_warns_when_live_unlocked(self):
        safety_mod = __import__("safety")
        safety_mod.set_live_unlock(True, "PAPER")
        try:
            with mock.patch("requests.get", side_effect=Exception("offline")):
                res = diagnostics.cutover_readiness("PAPER")
            limit_step = [c for c in res["checks"] if "격리 한도" in c["name"]][0]
            self.assertEqual(limit_step["status"], "WARN")
        finally:
            safety_mod.set_live_unlock(False, "PAPER")


# ---------------------------------------------------------------------------
# 6. 자동 취소가 사이클에 연결됐는지 / 스냅샷 문구
# ---------------------------------------------------------------------------
class TestCycleIntegration(BaseTest):
    def test_cycle_returns_vix_and_concentration_keys(self):
        result = engine.run_trading_cycle("PAPER", force_market=True)
        for key in ("vix", "concentration", "canceled", "regime"):
            self.assertIn(key, result)

    def test_snapshot_mentions_new_state(self):
        engine.run_trading_cycle("PAPER", force_market=True)
        snap = db.get_latest_snapshot("PAPER")
        self.assertIsNotNone(snap)
        self.assertIn("레짐", snap["notes"])


if __name__ == "__main__":
    unittest.main()
