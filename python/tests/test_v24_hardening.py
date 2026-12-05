"""
v2.4 Round 1 — 정적 감사에서 나온 실제 결함의 회귀 테스트
=========================================================

1) 숫자 설정 오염(NaN/∞) — `db.get_float_setting` 이 그대로 통과시켜
   · 일일 손실 킬스위치(`daily_loss_pct=inf`)가 **영구히 꺼지고**
   · 원화 1회 한도(`max_order_krw=nan`)가 **뚫리며**
   · `int(nan)` 이 `get_limits()` 에서 ValueError 로 **대시보드·엔진을 죽였다**.
2) 환율 장애 — 통신 실패 시 기본값(1,337)이 저장값을 덮어써 마지막 정상 환율을 잃고,
   비현실적 환율(1e6)도 그대로 저장됐다.
3) 손상된 DB — `init_db` 가 sqlite3.DatabaseError 를 그대로 올려 앱이 부팅에 실패했다
   (원인 문구 없이 창이 닫힘). 이제 손상 파일은 **보존**하고 새 스키마로 복구한다.
4) 체결 반영 실패가 trades 이력에 남지 않아 사용자가 이력에서 볼 수 없었다.
"""

import os
import sqlite3
import unittest
from unittest import mock

from _support import BaseTest, cleanup_temp_dir, make_temp_dir

import database as db
import engine
import market_data
import safety


# ---------------------------------------------------------------------------
# 1) 숫자 설정 오염
# ---------------------------------------------------------------------------
class TestNumericSettingSanity(BaseTest):
    def test_nan_setting_falls_back_to_default(self):
        db.set_setting("max_order_krw", "nan")
        db.set_setting("daily_loss_pct", "inf")
        db.set_setting("weird_number", "-inf")
        self.assertEqual(db.get_float_setting("max_order_krw", 70000.0), 70000.0)
        self.assertEqual(db.get_float_setting("daily_loss_pct", 3.0), 3.0)
        self.assertEqual(db.get_float_setting("weird_number", 1.5), 1.5)
        # 정상 숫자는 그대로
        db.set_setting("max_order_krw", "70000")
        self.assertEqual(db.get_float_setting("max_order_krw", 1.0), 70000.0)

    def test_inf_daily_loss_pct_does_not_disable_kill_switch(self):
        db.set_budget_cap("TOSS", 100.0)
        db.update_cash("TOSS", 100.0)
        db.set_day_start_equity("TOSS", 1000.0)       # 오늘 -90% 상태
        db.set_setting("daily_loss_pct", "inf")
        status = safety.daily_loss_status("TOSS")
        self.assertEqual(status["change_pct"], -90.0)
        self.assertTrue(status["blocked"], "∞ 손실 한도가 킬스위치를 꺼 버렸다")
        res = safety.check_order("TOSS", "AAPL", "BUY", 1, 10.0, ignore_market_hours=True,
                                 fractional=False)
        self.assertFalse(res.allowed)
        self.assertIn("일일 손실", res.reason_text)

    def test_nan_krw_limit_still_blocks(self):
        db.set_budget_cap("TOSS", 100.0)
        db.update_cash("TOSS", 100.0)
        db.set_setting("usd_krw_rate", 3000.0)        # $49 = 147,000원 > 70,000원
        db.set_setting("live_unlock_TOSS", "true")
        db.set_setting("max_order_krw", "nan")
        res = safety.check_order("TOSS", "AAPL", "BUY", 1, 49.0, ignore_market_hours=True,
                                 fractional=False)
        self.assertFalse(res.allowed, "max_order_krw=nan 이 원화 한도를 뚫었다")
        self.assertIn("원화", res.reason_text)

    def test_int_settings_never_crash_get_limits(self):
        db.set_setting("consec_loss_limit", "nan")
        db.set_setting("sector_max_positions", "inf")
        db.set_setting("regime_period", "nan")
        limits = safety.get_limits()          # 예전에는 ValueError 로 죽었다
        self.assertEqual(limits["consec_loss_limit"], safety.DEFAULT_CONSEC_LOSS_LIMIT)
        self.assertEqual(limits["sector_max_positions"], safety.DEFAULT_SECTOR_MAX_POSITIONS)
        self.assertEqual(limits["regime_period"], safety.DEFAULT_REGIME_PERIOD)
        params = engine.get_params()
        self.assertIsInstance(params["max_positions"], int)
        self.assertTrue(0.0 < params["max_alloc_ratio"] <= 1.0)

    def test_nan_max_alloc_ratio_does_not_shrink_to_minimum(self):
        db.set_setting("max_alloc_ratio", "nan")
        params = engine.get_params()
        self.assertEqual(params["max_alloc_ratio"], engine.MAX_ALLOC_RATIO)
        target, _note = engine.position_target_usd(
            "TOSS", 100.0, {"atr14": 2.0}, params, 100.0, 100.0, 100.0)
        self.assertGreater(target, 1.01, "비중 설정이 깨지면 최소 주문($1)으로 쪼그라들었다")


# ---------------------------------------------------------------------------
# 2) 환율 장애
# ---------------------------------------------------------------------------
class TestExchangeRateSanity(BaseTest):
    def _patch_rate(self, payload):
        return mock.patch.object(market_data, "fetch_exchange_rate", return_value=payload)

    def test_network_failure_keeps_last_good_rate(self):
        db.set_setting("usd_krw_rate", 1420.0)
        with self._patch_rate({"rate": None, "source": "DEFAULT", "change": 0.0,
                               "change_pct": 0.0, "as_of": None, "age_min": None,
                               "stale": True}):
            rate, info = engine.current_rate()
        self.assertAlmostEqual(rate, 1420.0, places=2,
                               msg="통신 실패 시 기본값(1337)으로 마지막 정상 환율을 덮었다")
        self.assertAlmostEqual(db.get_float_setting("usd_krw_rate", 0.0), 1420.0, places=2)
        self.assertTrue(info.get("stale"))

    def test_absurd_or_invalid_rate_is_ignored(self):
        db.set_setting("usd_krw_rate", 1420.0)
        for bad in (1_000_000.0, 0.0, -5.0, float("nan"), float("inf")):
            with self._patch_rate({"rate": bad, "source": "YAHOO"}):
                rate, _info = engine.current_rate()
            self.assertAlmostEqual(rate, 1420.0, places=2, msg=f"이상 환율 {bad} 를 받아들였다")
            self.assertAlmostEqual(db.get_float_setting("usd_krw_rate", 0.0), 1420.0, places=2)

    def test_sane_rate_is_stored(self):
        with self._patch_rate({"rate": 1455.5, "source": "YAHOO"}):
            rate, _info = engine.current_rate()
        self.assertAlmostEqual(rate, 1455.5, places=2)
        self.assertAlmostEqual(db.get_float_setting("usd_krw_rate", 0.0), 1455.5, places=2)

    def test_portfolio_krw_never_absurd_from_poisoned_rate(self):
        db.set_setting("usd_krw_rate", "nan")
        summary = db.get_portfolio_summary("PAPER")
        self.assertEqual(summary["rate"], db.DEFAULT_EXCHANGE_RATE)
        self.assertLess(abs(summary["total_equity_krw"]), 10_000_000)


# ---------------------------------------------------------------------------
# 3) 손상된 DB 복구
# ---------------------------------------------------------------------------
class TestCorruptDatabaseRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = make_temp_dir()
        self.addCleanup(lambda: cleanup_temp_dir(self.tmp))
        self.db_path = os.path.join(self.tmp.name, "trading.db")
        self._old = db.DB_PATH
        db.DB_PATH = self.db_path
        self.addCleanup(self._restore)

    def _restore(self):
        db.DB_PATH = self._old
        db.LAST_RECOVERY = None

    def _write_garbage(self, size=4096):
        with open(self.db_path, "wb") as f:
            f.write(b"this is not a sqlite database\x00" * (size // 32))

    def test_corrupt_file_is_preserved_and_schema_recreated(self):
        self._write_garbage()
        db.init_db(initial_cash=37.40)                  # 예전에는 DatabaseError 로 죽었다
        self.assertEqual(db.table_columns("positions") and True, True)
        backups = [n for n in os.listdir(self.tmp.name) if ".corrupt-" in n]
        self.assertEqual(len(backups), 1, backups)
        with open(os.path.join(self.tmp.name, backups[0]), "rb") as f:
            self.assertTrue(f.read().startswith(b"this is not a sqlite database"),
                            "손상 원본을 지우지 않고 그대로 보존해야 한다")
        self.assertTrue(db.get_setting("db_recovered_at"),
                        "복구 사실을 설정에 남겨 대시보드가 알릴 수 있어야 한다")
        events = db.get_safety_events(limit=5)
        self.assertTrue(any("복구" in (e.get("detail") or "") or "손상" in (e.get("rule") or "")
                            for e in events), events)
        # 새 스키마는 정상 동작
        db.set_setting("x", "1")
        self.assertEqual(db.get_setting("x"), "1")

    def test_second_boot_does_not_quarantine_again(self):
        self._write_garbage()
        db.init_db()
        db.LAST_RECOVERY = None
        db.init_db()                                     # 두 번째 부팅은 조용해야 한다
        backups = [n for n in os.listdir(self.tmp.name) if ".corrupt-" in n]
        self.assertEqual(len(backups), 1, backups)

    def test_healthy_db_is_not_touched(self):
        db.init_db(initial_cash=11.0)
        db.set_setting("keepme", "yes")
        db.init_db()
        backups = [n for n in os.listdir(self.tmp.name) if ".corrupt-" in n]
        self.assertEqual(backups, [])
        self.assertEqual(db.get_setting("keepme"), "yes")

    def test_locked_error_is_not_treated_as_corruption(self):
        db.init_db()
        real = db.get_connection

        def locked(*a, **k):
            raise sqlite3.OperationalError("database is locked")

        db.get_connection = locked
        try:
            with self.assertRaises(sqlite3.OperationalError):
                db.init_db()
        finally:
            db.get_connection = real
        backups = [n for n in os.listdir(self.tmp.name) if ".corrupt-" in n]
        self.assertEqual(backups, [], "일시적 잠금을 손상으로 오판해 DB 를 옮기면 안 된다")

    def test_wal_sidecars_move_with_corrupt_file(self):
        self._write_garbage()
        for suffix in ("-wal", "-shm"):
            with open(self.db_path + suffix, "wb") as f:
                f.write(b"stale")
        db.init_db()
        left = [n for n in os.listdir(self.tmp.name) if n.endswith(("-wal", "-shm"))
                and ".corrupt-" not in n]
        self.assertEqual(left, [], f"손상 DB 의 WAL/SHM 이 남아 새 DB 를 오염시킨다: {left}")


# ---------------------------------------------------------------------------
# 4) 체결 반영 실패 추적
# ---------------------------------------------------------------------------
class TestFillTraceability(BaseTest):
    class _Broker:
        is_external = True
        supports_fractional = True
        name = "TOSS"
        label = "가짜"
        currency = "USD"
        enforce_budget_cap = True

        def place_order(self, symbol, side, qty, price=None, order_type="LIMIT",
                        client_order_id=None, dry_run=True, apply_in_broker=True):
            if dry_run:
                return {"ok": True, "order_id": None, "status": "DRY_RUN", "filled_qty": 0.0,
                        "avg_fill_price": None, "message": "드라이런", "dry_run": True, "raw": {}}
            return {"ok": True, "order_id": "O-ERR", "status": "FILLED", "filled_qty": float(qty),
                    "avg_fill_price": float(price), "message": "체결", "dry_run": False, "raw": {}}

        def get_order_status(self, order_id, symbol=None, exchange=None):
            raise AssertionError("체결 반영 실패 경로에서는 조회하지 않는다")

    def test_unrecorded_fill_is_visible_in_trade_history(self):
        db.set_budget_cap("TOSS", 100.0)
        db.update_cash("TOSS", 100.0)
        db.set_settings({"live_unlock_TOSS": "true", "max_order_usd": 500.0,
                         "max_order_krw": 700000.0})
        engine.apply_fill("TOSS", "AAPL", "BUY", 0.5, 100.0, "시드")   # 회계적으로 일관된 보유
        self.assertTrue(db.accounting_check("TOSS")["ok"])
        # 원장 쓰기가 실패하는 상황(디스크 오류·잠금 등)을 흔하게 재현한다.
        with mock.patch.object(engine, "apply_order_fill",
                               side_effect=RuntimeError("DB write failed")):
            res = engine.execute_order("TOSS", self._Broker(), "AAPL", "SELL", 0.5, 100.0,
                                       "테스트", ignore_market_hours=True)
        self.assertFalse(res["ok"])
        self.assertIn("체결 반영 실패", res["message"])
        rows = [t for t in db.get_trades(limit=20, broker="TOSS")]
        self.assertTrue(any("체결 반영 실패" in (t.get("reason") or "") for t in rows),
                        f"체결 반영 실패가 이력에 남지 않았다: {rows}")
        self.assertTrue(any(t.get("status") == "ERROR" for t in rows), rows)
        orders = db.get_orders(limit=5, broker="TOSS")
        self.assertEqual(orders[0]["status"], "ERROR")
        # ERROR 행은 회계에 잠히지 않아야 한다(이중 계산 금지)
        self.assertTrue(db.accounting_check("TOSS")["ok"], db.accounting_check("TOSS"))


# ---------------------------------------------------------------------------
# 5) 백업 / 복원 견고성
# ---------------------------------------------------------------------------
class TestBackupRestoreRobustness(BaseTest):
    def test_backup_succeeds_and_is_valid(self):
        db.add_trade("PAPER", "AAPL", "BUY", 100.0, 0.1, reason="t")
        path = os.path.join(os.path.dirname(db.DB_PATH), "backup_test.db")
        out = db.backup_database(path, note="테스트")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["integrity"], ["ok"])
        self.assertTrue(os.path.exists(path))

    def test_backup_sqlite_error_is_reported_not_raised(self):
        import sqlite3 as _sql
        path = os.path.join(os.path.dirname(db.DB_PATH), "backup_fail.db")
        with mock.patch.object(sqlite3, "connect", side_effect=_sql.OperationalError("disk I/O error")):
            out = db.backup_database(path)
        self.assertFalse(out["ok"])
        self.assertIn("실패", out["error"])

    def test_restore_zip_without_db_cleans_temp(self):
        import tempfile
        import zipfile
        before = set(os.listdir(tempfile.gettempdir()))
        zip_path = os.path.join(os.path.dirname(db.DB_PATH), "nodb.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("readme.txt", "no db")
        out = db.restore_database(zip_path)
        self.assertFalse(out["ok"])
        after = set(os.listdir(tempfile.gettempdir()))
        leaked = [n for n in (after - before) if n.startswith("qb_restore_")]
        self.assertEqual(leaked, [], f"복원 실패 시 임시 폴더가 남았다: {leaked}")

    def test_restore_rejects_non_bot_db(self):
        import sqlite3 as _sql
        path = os.path.join(os.path.dirname(db.DB_PATH), "foreign.db")
        conn = _sql.connect(path)
        conn.execute("CREATE TABLE hello (x INTEGER)")
        conn.commit()
        conn.close()
        out = db.restore_database(path)
        self.assertFalse(out["ok"])
        self.assertIn("필수 테이블", out["message"])
        self.assertEqual(db.integrity_check(), ["ok"], "현재 DB 는 그대로살아 있어야 한다")


if __name__ == "__main__":
    unittest.main()
