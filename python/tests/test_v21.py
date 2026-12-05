"""
v2.1 회귀 테스트 — 적립(DCA) 원금 vs 전략 순수익 분리
========================================================
1) 누적 원금 · 순수익 · 단순 ROI  — 원금 0 / 단일 시드 / 다회차 / 환율 변동 / 음수(출금)
2) TWR(시간가중)   — 입금 당일 왜곡 제거, 계단 입금, 기준자산 0, 스냅샷 1개
3) MWR(금액가중)   — 단일 입금·다회차 IRR 을 순현재가치(NPV)=0 으로 역검증, 해 없음 처리
4) 부가 도구       — 정규화(한쪽 통화만 기록), 주간 적립 상태, 스냅샷 없는 날 입금 귀속,
                     구버전 스키마(broker 컬럼 없음) 입금 조회
5) DB 연동         — TempDB 에 실제 입금·스냅샷을 넣어 계산, 입금은 순수익을 바꾸지 않는다,
                     브로커별 격리
6) 대시보드        — AppTest 6탭 예외 0건 + v2.1 섹션(카드 4종·차트·적립 버튼·이력) 렌더
"""

import os
import sys
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest  # noqa: E402

import database as db          # noqa: E402
import dca_metrics as dm       # noqa: E402


def snap(day, equity):
    return {"date": day, "total_equity": equity}


def dep(day, krw, usd=None, rate=1337.0, note="적립"):
    if usd is None:
        usd = krw / rate
    return {"timestamp": f"{day} 10:00:00", "amount_krw": krw, "amount_usd": usd,
            "exchange_rate": rate, "note": note, "broker": "PAPER"}


# ---------------------------------------------------------------------------
# 1) 원금·순수익·ROI
# ---------------------------------------------------------------------------
class PrincipalRoiTest(unittest.TestCase):
    def test_zero_principal_is_undefined_not_zero(self):
        m = dm.compute_metrics([], [snap("2026-11-13", 0.0)], current_equity_usd=0.0,
                               today="2026-11-13", rate=1337.0)
        self.assertEqual(m["principal_usd"], 0.0)
        self.assertIsNone(m["roi_pct"])                 # 0으로 나누지 않는다
        self.assertEqual(m["net_profit_usd"], 0.0)
        self.assertTrue(any("원금이 0" in w for w in m["warnings"]))

    def test_single_seed(self):
        flows = [dep("2026-11-13", 50000, 37.40, 1337.32)]
        m = dm.compute_metrics(flows, [snap("2026-11-13", 37.40), snap("2026-11-14", 37.43)],
                               current_equity_usd=37.43, today="2026-11-14", rate=1337.32)
        self.assertAlmostEqual(m["principal_krw"], 50000, places=0)
        self.assertAlmostEqual(m["principal_usd"], 37.40, places=2)
        self.assertAlmostEqual(m["net_profit_usd"], 0.03, places=4)
        self.assertAlmostEqual(m["roi_pct"], 0.03 / 37.40 * 100, places=3)
        self.assertAlmostEqual(m["twr_pct"], 0.03 / 37.40 * 100, places=3)   # 입금 1회 = TWR≈ROI
        self.assertEqual(m["deposit_count"], 1)

    def test_multi_deposit_roi_dilutes_but_twr_does_not(self):
        # 100원으로 시작, +1.6% 벌고, 100원 더 넣고, +0.8% 더 벌었다.
        flows = [dep("2026-01-01", 100, 100.0), dep("2026-01-03", 100, 100.0)]
        snaps = [snap("2026-01-01", 100.0), snap("2026-01-02", 101.60),
                 snap("2026-01-03", 201.60), snap("2026-01-04", 203.20)]
        m = dm.compute_metrics(flows, snaps, current_equity_usd=203.20, today="2026-01-04")
        self.assertAlmostEqual(m["principal_usd"], 200.0, places=2)
        self.assertAlmostEqual(m["net_profit_usd"], 3.20, places=2)
        self.assertAlmostEqual(m["roi_pct"], 1.60, places=2)          # 3.2/200
        self.assertAlmostEqual(m["twr_pct"], 1.016 * 1.0078740 * 100 - 100, delta=0.01)
        self.assertAlmostEqual(m["twr_pct"], 2.41, delta=0.02)
        self.assertGreater(m["twr_pct"], m["roi_pct"])                 # 희석되지 않는다
        self.assertAlmostEqual(m["roi_gap_pct"], m["twr_pct"] - m["roi_pct"], places=3)

    def test_fx_effect_is_separated_from_strategy_profit(self):
        # 50,000원을 1,337.32원에 넣어 $37.40 보유. 전략 손익 0인데 환율이 1,400원이 됐다.
        flows = [dep("2026-11-13", 50000, 37.40, 1337.32)]
        m = dm.compute_metrics(flows, [snap("2026-11-13", 37.40)], current_equity_usd=37.40,
                               today="2026-11-13", rate=1400.0)
        self.assertAlmostEqual(m["strategy_profit_krw"], 0, delta=1)
        self.assertAlmostEqual(m["net_profit_krw"], 37.40 * 1400 - 50000, delta=1)
        self.assertAlmostEqual(m["fx_effect_krw"], 37.40 * 1400 - 50000, delta=2)
        self.assertAlmostEqual(m["net_profit_krw"],
                               m["strategy_profit_krw"] + m["fx_effect_krw"], delta=2)

    def test_negative_flow_withdrawal_reduces_principal(self):
        flows = [dep("2026-01-01", 200, 200.0), dep("2026-01-05", -50, -50.0, note="출금")]
        m = dm.compute_metrics(flows, [snap("2026-01-01", 200.0), snap("2026-01-05", 150.0)],
                               current_equity_usd=150.0, today="2026-01-05")
        self.assertAlmostEqual(m["principal_usd"], 150.0, places=2)
        self.assertEqual(m["deposit_count"], 2)
        self.assertAlmostEqual(m["net_profit_usd"], 0.0, places=6)

    def test_seed_without_deposit_record_is_counted_as_principal(self):
        # KIS/TOSS 원장처럼 입금 기록 없이 초기자본만 있는 경우
        m = dm.compute_metrics([], [], current_equity_usd=37.40, today="2026-11-14",
                               seed_usd=37.40, seed_krw=50000)
        self.assertAlmostEqual(m["principal_usd"], 37.40, places=2)
        self.assertAlmostEqual(m["principal_krw"], 50000, places=0)
        self.assertAlmostEqual(m["net_profit_usd"], 0.0, places=6)
        self.assertTrue(any("초기자본" in w for w in m["warnings"]))


# ---------------------------------------------------------------------------
# 2) TWR
# ---------------------------------------------------------------------------
class TimeWeightedTest(unittest.TestCase):
    def test_pure_deposit_is_not_a_return(self):
        flows = [dep("2026-01-01", 100, 100.0), dep("2026-01-02", 100, 100.0)]
        m = dm.compute_metrics(flows, [snap("2026-01-01", 100.0), snap("2026-01-02", 200.0)],
                               current_equity_usd=200.0, today="2026-01-02")
        self.assertAlmostEqual(m["twr_pct"], 0.0, places=6)   # 자산 2배지만 수익은 0
        self.assertAlmostEqual(m["roi_pct"], 0.0, places=6)

    def test_withdrawal_is_not_a_loss(self):
        flows = [dep("2026-01-01", 100, 100.0), dep("2026-01-02", -50, -50.0, note="출금")]
        m = dm.compute_metrics(flows, [snap("2026-01-01", 100.0), snap("2026-01-02", 50.0)],
                               current_equity_usd=50.0, today="2026-01-02")
        self.assertAlmostEqual(m["twr_pct"], 0.0, places=6)

    def test_start_timing_charges_deposit_from_the_open(self):
        flows = [dep("2026-01-01", 100, 100.0), dep("2026-01-02", 100, 100.0)]
        snaps = [snap("2026-01-01", 100.0), snap("2026-01-02", 210.0)]
        end = dm.compute_metrics(flows, snaps, current_equity_usd=210.0, today="2026-01-02")
        start = dm.compute_metrics(flows, snaps, current_equity_usd=210.0, today="2026-01-02",
                                   flow_timing="start")
        self.assertAlmostEqual(end["twr_pct"], 10.0, places=4)      # 200 → 210
        self.assertAlmostEqual(start["twr_pct"], 5.0, places=4)     # 100+100 → 210

    def test_zero_base_period_is_skipped_safely(self):
        snaps = [snap("2026-01-01", 0.0), snap("2026-01-02", 0.0), snap("2026-01-03", 50.0)]
        m = dm.compute_metrics([dep("2026-01-03", 50, 50.0)], snaps,
                               current_equity_usd=50.0, today="2026-01-03")
        self.assertIsNone(m["twr_pct"])                              # 0으로 나누지 않는다
        self.assertTrue(all(p["return_pct"] is None for p in m["subperiods"]))

    def test_single_snapshot_cannot_make_twr(self):
        m = dm.compute_metrics([dep("2026-11-13", 50000, 37.40)], [snap("2026-11-13", 37.40)],
                               current_equity_usd=37.40, today="2026-11-13")
        self.assertIsNone(m["twr_pct"])
        self.assertTrue(any("TWR" in w for w in m["warnings"]))

    def test_late_deposit_flow_is_carried_to_the_next_period(self):
        """23:50 입금 + 23:00 스냅샷: 그 구간은 빼고 입금을 다음 구간으로 넘겨 '수익'으로 세지 않는다."""
        flows = [dep("2026-01-02", 100, 100.0)]                  # 01-02 는 스냅샷 이후 시각 입금
        snaps = [snap("2026-01-01", 100.0), snap("2026-01-02", 100.0),
                 snap("2026-01-03", 200.0)]                      # 입금은 01-03 평가액에 들어 있다
        m = dm.compute_metrics(flows, snaps, current_equity_usd=200.0, today="2026-01-03")
        self.assertEqual(m["twr_mismatched"], 1)
        self.assertAlmostEqual(m["twr_pct"], 0.0, places=6)      # 100 → 200 중 100은 입금
        carried = [p for p in m["subperiods"] if p.get("carry_usd")]
        self.assertEqual(len(carried), 1)
        self.assertAlmostEqual(carried[0]["carry_usd"], 100.0, places=2)

    def test_impossible_equity_below_flow_is_skipped_not_minus_100(self):
        """그 날 자산이 입금보다 작으면 기록 불일치 → 그 구간만 빼고 경고한다(연쇄 -100% 방지)."""
        flows = [dep("2026-01-01", 100, 100.0), dep("2026-01-02", 50, 50.0)]
        snaps = [snap("2026-01-01", 100.0), snap("2026-01-02", 30.0)]
        m = dm.compute_metrics(flows, snaps, current_equity_usd=30.0, today="2026-01-02")
        self.assertIsNone(m["twr_pct"])                     # -100%로 단정하지 않는다
        self.assertEqual(m["twr_mismatched"], 1)
        self.assertTrue(any("어긋난" in w for w in m["warnings"]))
        self.assertAlmostEqual(m["roi_pct"], (30 - 150) / 150 * 100, places=4)   # 원금·순수익은 그대로

    def test_total_wipeout_without_flow_is_still_minus_100(self):
        m = dm.compute_metrics([dep("2026-01-01", 100, 100.0)],
                               [snap("2026-01-01", 100.0), snap("2026-01-02", 0.0)],
                               current_equity_usd=0.0, today="2026-01-02")
        self.assertAlmostEqual(m["twr_pct"], -100.0, places=4)
        self.assertEqual(m["twr_mismatched"], 0)

    def test_weekend_deposit_lands_on_next_snapshot(self):
        flows = [dep("2026-01-03", 100, 100.0)]          # 토요일 입금
        snaps = [snap("2026-01-02", 100.0), snap("2026-01-05", 200.0)]   # 금·월
        m = dm.compute_metrics(flows, snaps, current_equity_usd=200.0, today="2026-01-05")
        self.assertAlmostEqual(m["series"][0]["principal_usd"], 0.0, places=6)
        self.assertAlmostEqual(m["series"][1]["principal_usd"], 100.0, places=6)
        self.assertAlmostEqual(m["twr_pct"], 0.0, places=6)           # 월요일 입금은 수익이 아니다


# ---------------------------------------------------------------------------
# 3) MWR (IRR)
# ---------------------------------------------------------------------------
def _npv(g, cashflows):
    return sum(a / (g ** t) if t > 0 else a for a, t in cashflows)


class MoneyWeightedTest(unittest.TestCase):
    def test_single_deposit_one_year_ten_percent(self):
        flows = [dep("2025-01-01", 100, 100.0)]
        m = dm.money_weighted_return(flows, 110.0, as_of="2026-01-01")
        self.assertAlmostEqual(m["annual_pct"], 10.0, delta=0.05)
        self.assertAlmostEqual(m["mwr_pct"], 10.0, delta=0.1)

    def test_multi_deposit_irr_satisfies_npv_zero(self):
        flows = [dep("2025-01-01", 100, 100.0), dep("2025-07-01", 100, 100.0)]
        m = dm.money_weighted_return(flows, 220.0, as_of="2026-01-01")
        self.assertIsNotNone(m["annual_pct"])
        g = 1.0 + m["annual_pct"] / 100.0
        cash = [(-100.0, 0.0), (-100.0, 181 / 365), (220.0, 365 / 365)]
        self.assertLess(abs(_npv(g, cash)), 1e-4)       # 스스로 푼 해를 다시 넣어 확인
        # 입금 시점 가중 덕분에 단순 수익률(220/200-1=10%)과 다르다
        self.assertNotAlmostEqual(m["annual_pct"], 10.0, places=2)

    def test_mwr_weighs_the_moment_money_enters(self):
        flows = [dep("2026-01-01", 100, 100.0), dep("2026-01-02", 100, 100.0)]
        m = dm.money_weighted_return(flows, 203.20, as_of="2026-01-04")
        self.assertIsNotNone(m["mwr_pct"])
        g = 1.0 + m["annual_pct"] / 100.0
        cash = [(-100.0, 0.0), (-100.0, 1 / 365), (203.20, 3 / 365)]
        self.assertLess(abs(_npv(g, cash)), 1e-4)            # 해를 다시 넣어 0 확인
        # 단순 수익률(3.2/200=1.6%)과 다른 값 — 돈이 들어온 시점을 가중했기 때문
        self.assertNotAlmostEqual(m["mwr_pct"], 1.6, places=2)

    def test_no_flows_and_total_loss(self):
        self.assertIsNone(dm.money_weighted_return([], 10.0)["mwr_pct"])
        flows = [dep("2025-01-01", 100, 100.0)]
        gone = dm.money_weighted_return(flows, 0.0, as_of="2026-01-01")
        self.assertIsNone(gone["mwr_pct"])
        self.assertTrue(gone["reason"])

    def test_zero_principal_is_reported(self):
        flows = [dep("2025-01-01", 0, 0.0)]
        m = dm.money_weighted_return(flows, 5.0, as_of="2026-01-01")
        self.assertIsNone(m["mwr_pct"])

    def test_same_day_flows_do_not_annualize(self):
        flows = [dep("2026-01-01", 100, 100.0)]
        m = dm.money_weighted_return(flows, 105.0, as_of="2026-01-01")
        self.assertAlmostEqual(m["mwr_pct"], 5.0, places=4)
        self.assertIsNone(m["annual_pct"])


# ---------------------------------------------------------------------------
# 4) 부가 도구
# ---------------------------------------------------------------------------
class HelperTest(unittest.TestCase):
    def test_normalize_fills_missing_currency(self):
        rows = [
            {"timestamp": "2026-01-01 09:00:00", "amount_krw": 50000, "amount_usd": 0,
             "exchange_rate": 0},
            {"timestamp": "2026-01-02 09:00:00", "amount_krw": 0, "amount_usd": 40.0,
             "exchange_rate": 1250.0},
            {"timestamp": "깨진 값", "amount_krw": 1, "amount_usd": 1},
        ]
        flows = dm.normalize_flows(rows, rate=1350.0)
        self.assertEqual(len(flows), 2)                       # 날짜 없는 행은 버린다
        self.assertAlmostEqual(flows[0]["amount_usd"], 50000 / 1350.0, places=4)
        self.assertAlmostEqual(flows[0]["amount_krw"], 50000, places=2)
        self.assertAlmostEqual(flows[1]["amount_krw"], 40.0 * 1250.0, places=2)

    def test_weekly_status_cadence_from_last_deposit(self):
        flows = [dep("2026-11-13", 50000, 37.40)]
        done = dm.weekly_deposit_status(flows, today="2026-11-14")
        self.assertTrue(done["done"])
        self.assertEqual(done["last_date"], date(2026, 11, 13))
        self.assertEqual(done["next_due"], date(2026, 11, 20))
        self.assertEqual(done["count_last_7"], 1)
        due = dm.weekly_deposit_status(flows, today="2026-11-21")
        self.assertTrue(due["due"])
        self.assertFalse(due["done"])
        empty = dm.weekly_deposit_status([], today="2026-11-14")
        self.assertTrue(empty["due"])
        self.assertIn("입금 기록", empty["label"])

    def test_read_deposits_tolerates_pre_broker_schema(self):
        class FakeDB:
            @staticmethod
            def get_deposits(limit=50):
                return [{"id": 1, "amount_krw": 50000, "amount_usd": 37.4},      # broker 컬럼 없음
                        {"id": 2, "amount_krw": 50000, "amount_usd": 37.4, "broker": "KIS"}]

        paper = dm.read_deposits(FakeDB, "PAPER", 10)
        self.assertEqual([r["id"] for r in paper], [1])       # 구버전 행은 PAPER 로 본다
        kis = dm.read_deposits(FakeDB, "KIS", 10)
        self.assertEqual([r["id"] for r in kis], [2])

    def test_parse_date_variants(self):
        self.assertEqual(dm.parse_date("2026-11-14 19:05:42"), date(2026, 11, 14))
        self.assertEqual(dm.parse_date("2026-11-14"), date(2026, 11, 14))
        self.assertEqual(dm.parse_date(date(2026, 1, 2)), date(2026, 1, 2))
        self.assertIsNone(dm.parse_date(""))


# ---------------------------------------------------------------------------
# 5) DB 연동
# ---------------------------------------------------------------------------
class DcaDbTest(BaseTest):
    def test_from_db_reads_deposits_and_snapshots(self):
        db.add_deposit(50000, 1337.0, note="초기 시드", broker="PAPER")        # 현금 37.40 → 74.80
        db.save_snapshot("2026-11-13", 37.40, 37.40, 0.0, 0.0, 0.0, "현금 대기", "입금 전")
        db.add_deposit(50000, 1337.0, note="주간 적립", broker="PAPER")        # 112.20
        db.save_snapshot("2026-11-14", 112.20, 102.0, 10.20, 0.0, 0.0, "AAPL 0.026주", "적립일")
        r = dm.from_db("PAPER", rate=1337.0, today="2026-11-14")
        self.assertEqual(r["deposit_count"], 2)
        self.assertAlmostEqual(r["principal_recorded_krw"], 100000, places=0)
        self.assertAlmostEqual(r["principal_recorded_usd"], 74.80, places=1)
        # TempDB 초기자본(37.40)은 입금 기록이 없으므로 seed 로 잡힌다
        self.assertAlmostEqual(r["seed_usd"], 37.40, places=2)
        self.assertAlmostEqual(r["principal_usd"], 112.20, places=1)
        self.assertAlmostEqual(r["total_assets_usd"], 112.20, places=2)
        self.assertAlmostEqual(r["net_profit_usd"], 0.0, places=4)
        self.assertAlmostEqual(r["twr_pct"], 0.0, places=4)      # 입금만으로 늘어난 자산은 수익이 아니다
        self.assertEqual(len(r["series"]), 2)
        self.assertAlmostEqual(r["series"][0]["principal_usd"], 37.40, places=2)
        self.assertAlmostEqual(r["series"][1]["principal_usd"], 112.20, places=2)
        self.assertEqual(r["weekly"]["last_date"], date.today())
        self.assertTrue(r["weekly"]["done"])

    def test_deposit_does_not_change_net_profit(self):
        db.add_deposit(50000, 1337.0, broker="PAPER")
        db.save_snapshot("2026-11-14", 74.80, 74.80, 0.0, 0.0, 0.0, None, None)
        before = dm.from_db("PAPER", rate=1337.0, today="2026-11-14")
        db.add_deposit(50000, 1337.0, note="주간 적립", broker="PAPER")
        db.save_snapshot("2026-11-14", 112.20, 112.20, 0.0, 0.0, 0.0, None, None)
        after = dm.from_db("PAPER", rate=1337.0, today="2026-11-14")
        self.assertAlmostEqual(before["net_profit_usd"], after["net_profit_usd"], places=4)
        self.assertAlmostEqual(after["principal_usd"] - before["principal_usd"], 37.40, delta=0.02)
        self.assertTrue(db.accounting_check("PAPER")["ok"])      # 회계 불변식 유지

    def test_broker_isolation_and_seed(self):
        db.add_deposit(50000, 1337.0, broker="PAPER")
        kis = dm.from_db("KIS", rate=1337.0, today="2026-11-14")
        self.assertEqual(kis["deposit_count"], 0)                # PAPER 입금이 새지 않는다
        self.assertAlmostEqual(kis["principal_usd"], 37.40, places=2)   # 원장 초기자본 = 원금
        self.assertGreater(kis["seed_usd"], 0)

    def test_empty_db_reports_cleanly(self):
        r = dm.from_db("PAPER", rate=1337.0, today="2026-11-14")
        self.assertEqual(r["deposit_count"], 0)
        self.assertEqual(r["principal_recorded_krw"], 0)
        self.assertAlmostEqual(r["seed_usd"], 37.40, places=2)     # 원장 초기자본만 있음
        self.assertAlmostEqual(r["roi_pct"], 0.0, places=4)
        self.assertIsNone(r["twr_pct"])                            # 스냅샷 1개
        self.assertEqual(len(r["series"]), 1)


# ---------------------------------------------------------------------------
# 6) 대시보드 (AppTest)
# ---------------------------------------------------------------------------
class AppV21Test(BaseTest):
    APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")

    def _patched(self):
        import market_data
        return [
            mock.patch.object(market_data, "fetch_exchange_rate",
                              return_value={"rate": 1337.0, "change": 0.0,
                                            "change_pct": 0.0, "source": "TEST"}),
            mock.patch.object(market_data, "fetch_stock_data", return_value=None),
            mock.patch.object(market_data, "fetch_history", return_value=[]),
            mock.patch.object(market_data, "vix_snapshot",
                              return_value={"ok": False, "hot": False, "level": None,
                                            "sma": None, "reason": "테스트"}),
        ]

    def test_six_tabs_and_dca_section(self):
        from streamlit.testing.v1 import AppTest
        for patch in self._patched():
            patch.start()
        try:
            db.add_deposit(50000, 1337.0, note="초기 시드", broker="PAPER")
            db.save_snapshot("2026-11-13", 37.40, 28.17, 9.23, 0.0, 0.0, None, None)
            at = AppTest.from_file(self.APP, default_timeout=180)
            at.run()
            self.assertEqual([str(e.value) for e in at.exception], [])
            self.assertEqual(len(at.tabs), 6)
            text = " ".join(str(m.value) for m in at.markdown)
            self.assertIn("v2.1", text)
            labels = [m.label for m in at.metric]
            for need in ("누적 입금 원금", "현재 평가자산", "전략 순수익", "TWR (시간가중)"):
                self.assertIn(need, labels)
            buttons = [b.label for b in at.button]
            # 주간 적립 원클릭 버튼(기본 5만 원)
            self.assertTrue(any("50,000원 적립 기록" in b for b in buttons), buttons)
            # 입금 이력 표 + 차트가 실제로 그려진다
            heads = ([str(s.value) for s in at.subheader]
                     + [str(m.value) for m in at.markdown])
            self.assertTrue(any("입금 이력" in h for h in heads), heads)
            self.assertGreaterEqual(len(at.get("plotly_chart")), 1)
        finally:
            mock.patch.stopall()

    def test_chart_traces_follow_light_and_dark_theme(self):
        """라이트·다크 모드 모두에서 원금 계단선/총자산 곡선이 그려지는지(가독성 근거)."""
        import json

        from streamlit.testing.v1 import AppTest

        expected = {"light": ("#57606a", "#0969da", ("white", "rgb(255,255,255)", "rgb(255, 255, 255)")),
                    "dark": ("#8b949e", "#58a6ff", ("rgb(17,17,17)", "rgb(17, 17, 17)"))}
        for theme, (muted, accent, paper) in expected.items():
            db.set_setting("ui_theme", theme)
            for patch in self._patched():
                patch.start()
            try:
                at = AppTest.from_file(self.APP, default_timeout=180)
                at.run()
                self.assertEqual([str(e.value) for e in at.exception], [], theme)
                specs = [json.loads(c.spec) for c in at.get("plotly_chart")]
                dca_spec = [s for s in specs if "원금" in str(s["layout"].get("title"))]
                self.assertEqual(len(dca_spec), 1, [str(s["layout"].get("title")) for s in specs])
                traces = dca_spec[0]["data"]
                self.assertEqual(len(traces), 2)
                self.assertEqual(traces[0]["line"]["shape"], "hv")          # 원금 계단선
                self.assertEqual(traces[0]["line"]["color"], muted)
                self.assertEqual(traces[1]["line"]["color"], accent)
                self.assertIn(dca_spec[0]["layout"]["template"]["layout"]["paper_bgcolor"], paper)
                self.assertIn(dca_spec[0]["layout"]["template"]["layout"]["font"]["color"],
                              ("#2a3f5f", "rgb(42, 63, 95)") if theme == "light" else ("#f2f5fa",))
            finally:
                mock.patch.stopall()

    def test_weekly_button_records_deposit(self):
        from streamlit.testing.v1 import AppTest
        for patch in self._patched():
            patch.start()
        try:
            at = AppTest.from_file(self.APP, default_timeout=180)
            at.run()
            self.assertEqual([str(e.value) for e in at.exception], [])
            before = len(db.get_deposits(limit=50))
            btn = [b for b in at.button if "적립 기록" in b.label and "50,000" in b.label][0]
            btn.click()
            at.run()
            self.assertEqual([str(e.value) for e in at.exception], [])
            self.assertEqual(len(db.get_deposits(limit=50)), before + 1)
            deposits = db.get_deposits(limit=1)
            self.assertAlmostEqual(deposits[0]["amount_krw"], 50000, places=0)
            self.assertTrue(db.accounting_check("PAPER")["ok"])
        finally:
            mock.patch.stopall()


# ---------------------------------------------------------------------------
# 7) v1.9.3 주간 점검 — 입금일 일일 변동률 왜곡·리포트 전략 표기
# ---------------------------------------------------------------------------
class DepositDayReturnTest(BaseTest):
    def test_deposit_day_daily_return_excludes_inflow(self):
        import engine
        from _support import full_quote

        # 시작 현금은 TempDB 시드 37.40 — 어제 스냅샷도 37.40(현금 100%)이다.
        db.save_snapshot("2026-12-03", 37.40, 37.40, 0.0, 0.0, 0.0, "현금 100%", "전일")
        db.add_deposit(50000, 1337.0, note="3주차 금요일 정기 시드 충전 (+50,000원)")

        def fake(ticker):
            return full_quote(ticker, price=100.0, trend="BEAR")

        with mock.patch("engine.market_data.fetch_stock_data", side_effect=fake), \
                mock.patch("engine.market_data.fetch_exchange_rate",
                           return_value={"rate": 1337.0, "change": 0.0, "change_pct": 0.0}), \
                mock.patch("engine.market_data.fetch_stock_news", return_value=[]):
            res = engine.run_trading_cycle("PAPER")
        # 37.40 + 37.40(입금) = 74.80 — 입금은 수익이 아니므로 일일 변동률은 0% 근처
        self.assertAlmostEqual(res["summary"]["cash_usd"], 74.80, places=2)
        self.assertLess(abs(res["daily_return_pct"]), 0.5, res["daily_return_pct"])

    def test_deposits_usd_on_date(self):
        self.assertEqual(db.deposits_usd_on("PAPER", "2099-01-01"), 0.0)
        self.assertEqual(db.deposits_usd_on("PAPER", ""), 0.0)
        db.add_deposit(50000, 1337.0, broker="PAPER")
        self.assertAlmostEqual(db.deposits_usd_on("PAPER", db.today_str()), 37.40, places=2)
        self.assertAlmostEqual(db.deposits_usd_on("TOSS", db.today_str()), 0.0, places=4)

    def test_report_labels_v21_not_old_v12(self):
        import report

        db.set_setting("strategy_version", "v2.1")
        with mock.patch("report.fetch_exchange_rate",
                        return_value={"rate": 1337.0, "change_pct": 0.0}), \
                mock.patch("report.engine.get_regime", return_value={"state": "BULL"}):
            text = report.generate_daily_report("PAPER")
        self.assertIn("매매 전략** v2.1", text)
        self.assertIn("v2.1 방어 믹스", text)
        self.assertNotIn("매매 전략** v1.2", text)


if __name__ == "__main__":
    unittest.main()
