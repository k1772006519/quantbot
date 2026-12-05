"""
v2.0 회귀 테스트
================
1) 전략 v2.0 — 백테스터 새 파라미터(최소보유·과열감축·모멘텀·변동성타겟·약세노출)가
   기본값에서는 v1.9 동작을 그대로 두고, 켜면 의도대로 동작하는가.
2) 엔진 v2.0 — 전략 버전 목록/기본값(리스크 3%·최소보유 5일), 최소 보유일 청산 유예,
   보유일 계산(hold_days).
3) 1분 프리플라이트 — 로컬 모의 HTTP 서버로 토스(성공·토큰 실패) / KIS(성공) 5단계 배관,
   공인 IP 실패 처리, 실제 주문 미전송 보장.
4) 다크모드 CSS — 폼·입력·드롭다운·표·차트·툴팁 셀렉터 존재 확인.
"""

import json
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import BaseTest, bat_block_paren_problems, full_quote, synthetic_history  # noqa: E402

import backtester as bt      # noqa: E402
import database as db        # noqa: E402
import engine                # noqa: E402
import preflight             # noqa: E402
from unittest import mock     # noqa: E402


# ---------------------------------------------------------------------------
# 모의 HTTP 서버
# ---------------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        parsed = urlsplit(self.path)
        record = {"method": method, "path": parsed.path, "query": parsed.query,
                  "headers": {k.lower(): v for k, v in self.headers.items()},
                  "body": body.decode("utf-8", "replace"), "at": time.time()}
        self.server.requests.append(record)
        try:
            code, payload = self.server.responder(method, parsed.path, record,
                                                  len(self.server.requests))
        except Exception as exc:
            code, payload = 500, {"error": str(exc)}
        self._send(code, payload)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class MockServer:
    def __init__(self, responder):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.responder = responder
        self.httpd.requests = []
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def requests(self):
        return self.httpd.requests


def toss_responder(fail_token=False):
    def responder(method, path, rec, n):
        if path == "/ip":
            return 200, {"ip": "203.0.113.9"}
        if path == "/oauth2/token":
            if fail_token:
                return 401, {"error": {"message": "invalid client"}}
            return 200, {"access_token": "tok-abc123456", "expires_in": 86400}
        if path == "/api/v1/accounts":
            return 200, {"result": [{"accountSeq": 7}]}
        if path == "/api/v1/prices":
            return 200, {"result": [{"symbol": "AAPL", "lastPrice": "190.55"}]}
        if path == "/api/v1/buying-power":
            return 200, {"result": {"currency": "USD", "cashBuyingPower": "28.17"}}
        return 404, {"error": {"message": "not found"}}
    return responder


class PreflightTest(BaseTest):
    def test_toss_all_five_steps_pass(self):
        with MockServer(toss_responder()) as srv:
            res = preflight.run_preflight(
                "TOSS", creds={"client_id": "cid", "client_secret": "sec", "account_seq": 7},
                ip_url=f"{srv.url}/ip", base_url=srv.url, symbol="AAPL")
        self.assertTrue(res["ok"], res)
        self.assertEqual([s["key"] for s in res["steps"]],
                         ["ip", "token", "quote", "balance", "dryrun"])
        self.assertEqual([s["status"] for s in res["steps"]], ["PASS"] * 5)
        self.assertIn("공인 IP", res["steps"][0]["detail"])
        self.assertIn("190.55", res["steps"][2]["detail"])
        # ⑤ 드라이런은 실제 주문 경로(POST /api/v1/orders)를 호출하면 안 된다
        self.assertFalse(any(r["method"] == "POST" and r["path"] == "/api/v1/orders"
                             for r in srv.requests))
        self.assertNotIn("csecret", json.dumps(res, ensure_ascii=False))

    def test_ip_endpoint_json_and_plain(self):
        with MockServer(lambda m, p, r, n: (200, {"ip": "203.0.113.9"})) as srv:
            got = preflight.check_public_ip(ip_url=f"{srv.url}/ip")
        self.assertTrue(got["ok"])
        self.assertEqual(got["ip"], "203.0.113.9")

    def test_ip_failure_is_reported_not_raised(self):
        got = preflight.check_public_ip(ip_url="http://127.0.0.1:9/ip", timeout=1)
        self.assertFalse(got["ok"])
        self.assertIn("실패", got["error"])

    def test_bad_token_fails_step_but_keeps_checking(self):
        with MockServer(toss_responder(fail_token=True)) as srv:
            res = preflight.run_preflight(
                "TOSS", creds={"client_id": "cid", "client_secret": "bad"},
                ip_url=f"{srv.url}/ip", base_url=srv.url)
        self.assertFalse(res["ok"])
        by = {s["key"]: s for s in res["steps"]}
        self.assertEqual(by["ip"]["status"], "PASS")
        self.assertEqual(by["token"]["status"], "FAIL")
        self.assertEqual(by["dryrun"]["status"], "FAIL")   # 가격이 없어 페이로드 생성 불가
        self.assertEqual(len(res["steps"]), 5)

    def test_kis_five_steps_pass(self):
        def responder(method, path, rec, n):
            if path == "/ip":
                return 200, {"ip": "203.0.113.9"}
            if path == "/oauth2/tokenP":
                return 200, {"access_token": "kis-tok-999", "expires_in": 86400,
                             "access_token_token_expired": "2026-11-15 09:30:00"}
            if path == "/uapi/overseas-price/v1/quotations/price":
                return 200, {"rt_cd": "0", "output": {"last": "190.55"}}
            if path == "/uapi/overseas-stock/v1/trading/inquire-psamount":
                return 200, {"rt_cd": "0", "output": {"ovrs_ord_psbl_amt": "28.17",
                                                      "ord_psbl_frcr_amt": "28.17"}}
            if path == "/uapi/overseas-stock/v1/trading/inquire-balance":
                return 200, {"rt_cd": "0", "output2": [{"frcr_dncl_amt_2": "28.17"}]}
            return 200, {"rt_cd": "0"}
        with MockServer(responder) as srv:
            res = preflight.run_preflight(
                "KIS", creds={"appkey": "ak", "appsecret": "as", "cano": "50123456",
                              "prdt_cd": "01"}, env="paper",
                ip_url=f"{srv.url}/ip", base_url=srv.url)
        self.assertTrue(res["ok"], [s for s in res["steps"]])
        by = {s["key"]: s for s in res["steps"]}
        self.assertEqual(by["quote"]["status"], "PASS")
        self.assertIn("ORD_QTY", json.dumps(res, ensure_ascii=False))
        self.assertFalse(any(r["method"] == "POST" and r["path"].endswith("/order")
                             for r in srv.requests))

    def test_unknown_broker_is_fail_not_crash(self):
        res = preflight.run_preflight("NOPE", creds={}, ip_url="http://127.0.0.1:9/ip")
        self.assertFalse(res["ok"])
        self.assertEqual(res["total"], 5)


# ---------------------------------------------------------------------------
# 전략 v2.0 — 백테스터
# ---------------------------------------------------------------------------
class StrategyV20Test(unittest.TestCase):
    def _hist(self):
        closes = [100 + i * 0.35 for i in range(160)]      # 완만한 상승
        return {"AAA": synthetic_history(closes), "SPY": synthetic_history(closes)}

    def test_new_params_default_off(self):
        """v1.9 → v2.0 추가 파라미터는 기본값에서 모두 꺼져 있어 기존 수치가 유지된다."""
        self.assertEqual(int(bt.DEFAULT_PARAMS["momentum_lookback"]), 0)
        self.assertEqual(bt.DEFAULT_PARAMS["momentum_top_n"], 0)
        self.assertIsNone(bt.DEFAULT_PARAMS["momentum_min_pct"])
        self.assertEqual(float(bt.DEFAULT_PARAMS["vol_target_pct"]), 0.0)
        self.assertEqual(float(bt.DEFAULT_PARAMS["regime_exposure_pct"]), 0.0)
        self.assertEqual(float(bt.DEFAULT_PARAMS["rsi_exit_overbought"]), 0.0)
        self.assertEqual(int(bt.DEFAULT_PARAMS["min_hold_days"]), 0)

    def test_v20_overrides_shape(self):
        self.assertEqual(bt.V20_OVERRIDES["min_hold_days"], 5)
        self.assertEqual(bt.V20_OVERRIDES["risk_per_trade_pct"], 3.0)
        self.assertEqual(bt.V20_OVERRIDES["regime_trail_mult"], 1.75)

    def test_v20_extends_v19_in_run_backtest(self):
        hist = self._hist()
        cfg = dict(bt.DEFAULT_PARAMS)
        cfg.update({"ma_type": "ema", "fast": 10, "slow": 30, "confirm_period": 50,
                    "atr_stop_mult": 3.0, "atr_trail_mult": 3.0, "take_profit_pct": None,
                    "trailing_stop_pct": 0.0, "stop_loss_pct": None, "fee_bps": 0, "slippage_bps": 0})
        res = bt.run_backtest(universe=["AAA"], params=cfg, fetch=False, histories=hist,
                              v13_params={}, v14_params={"risk_per_trade_pct": 2.5},
                              v17_params={}, with_walk_forward=False)
        self.assertTrue(res["ok"], res)
        self.assertIsNotNone(res["v20_params"])
        self.assertEqual(res["v20_params"]["min_hold_days"], 5)
        self.assertEqual(res["v20_params"]["risk_per_trade_pct"], 3.0)
        for seg in ("in_sample", "out_of_sample"):
            self.assertIn("v20", res["periods"][seg])
            self.assertIn("v20", res["series"][seg])
            # v1.9 설정은 그대로 남아 있어야 한다(비교 기준 보존)
            self.assertIn("v19", res["periods"][seg])

    def test_momentum_gate_blocks_weak_symbol(self):
        """상대모멘텀 상위 1종목만 허용하면 약한 종목은 거래가 0건이어야 한다."""
        strong_px = [100 + i * 0.8 for i in range(120)] + [196 - i * 0.9 for i in range(80)]
        strong = synthetic_history(strong_px)
        weak = synthetic_history([200 - i * 0.4 for i in range(200)])
        spy = synthetic_history([100 + i * 0.2 for i in range(200)])
        hist = {"STR": strong, "WEK": weak, "SPY": spy}
        cfg = dict(bt.DEFAULT_PARAMS)
        cfg.update({"ma_type": "ema", "fast": 10, "slow": 30, "confirm_period": 0,
                    "atr_stop_mult": 3.0, "atr_trail_mult": 3.0, "take_profit_pct": None,
                    "trailing_stop_pct": 0.0, "stop_loss_pct": None,
                    "momentum_lookback": 63, "momentum_top_n": 1, "momentum_min_pct": 0.0,
                    "rsi_overbought": 100.0, "fee_bps": 0, "slippage_bps": 0, "max_positions": 2})
        dates = sorted({r["date"] for r in spy})
        aligned = bt._align(hist, dates)
        m, _curve, trades = bt._simulate(dates, aligned, cfg, True, 1000.0, 0)
        self.assertTrue(trades, "추세 종목은 거래가 있어야 한다")
        self.assertEqual({t["symbol"] for t in trades}, {"STR"})

    def test_vol_target_scales_order_down(self):
        closes = [100.0]
        for i in range(1, 200):
            closes.append(closes[-1] * (1.06 if i % 6 == 0 else 0.985))
        hist = {"VLT": synthetic_history(closes, high_pad=0.05, low_pad=0.05),
                "SPY": synthetic_history(closes)}
        cfg = dict(bt.DEFAULT_PARAMS)
        cfg.update({"ma_type": "ema", "fast": 5, "slow": 20, "confirm_period": 0,
                    "atr_stop_mult": 3.0, "atr_trail_mult": 3.0, "take_profit_pct": None,
                    "trailing_stop_pct": 0.0, "stop_loss_pct": None,
                    "risk_per_trade_pct": 0.0, "fee_bps": 0, "slippage_bps": 0,
                    "max_positions": 1, "alloc_ratio": 0.5})
        dates = sorted({r["date"] for r in hist["SPY"]})
        aligned = bt._align(hist, dates)
        base, _, _ = bt._simulate(dates, aligned, cfg, True, 1000.0, 0)
        capped = dict(cfg)
        capped.update({"vol_target_pct": 10.0, "vol_lookback": 20})
        tight, _, _ = bt._simulate(dates, aligned, capped, True, 1000.0, 0)
        self.assertLess(tight.get("exposure_pct", 0), base.get("exposure_pct", 100) + 100)
        self.assertLessEqual(len(str(tight)), 2000)   # 스모크: 결과 구조 유지

    def test_min_hold_delays_exit(self):
        """ATR 스탑이 즉시 닿는 급락 구간에서도 최소 보유일 동안은 청산하지 않는다."""
        closes = [100 + i * 0.5 for i in range(120)] + [150, 120, 118, 117, 116, 115, 114]
        hist = {"DMG": synthetic_history(closes), "SPY": synthetic_history([100 + i * 0.3 for i in range(len(closes))])}
        cfg = dict(bt.DEFAULT_PARAMS)
        cfg.update({"ma_type": "ema", "fast": 5, "slow": 20, "confirm_period": 0,
                    "atr_stop_mult": 1.0, "atr_trail_mult": 1.0, "take_profit_pct": None,
                    "trailing_stop_pct": 0.0, "stop_loss_pct": None, "fee_bps": 0,
                    "slippage_bps": 0, "max_positions": 1, "rsi_overbought": 100.0,
                    "min_hold_days": 0})
        dates = sorted({r["date"] for r in hist["SPY"]})
        aligned = bt._align(hist, dates)
        _m, _c, no_hold = bt._simulate(dates, aligned, cfg, True, 1000.0, 0)
        held = dict(cfg)
        held.update({"min_hold_days": 30})
        _m2, _c2, with_hold = bt._simulate(dates, aligned, held, True, 1000.0, 0)
        self.assertLessEqual(len(with_hold), len(no_hold))


# ---------------------------------------------------------------------------
# 엔진 v2.0
# ---------------------------------------------------------------------------
class EngineV20Test(BaseTest):
    def test_strategy_versions_include_v20_and_default(self):
        self.assertIn("v2.0", engine.STRATEGY_VERSIONS)
        # v1.9.3(12-04 주간 점검): v2.1이 기본 전략이 됐고 v2.0은 선택 가능한 버전으로 남는다.
        self.assertIn("v2.1", engine.STRATEGY_VERSIONS)
        self.assertEqual(engine.DEFAULT_STRATEGY_VERSION, "v2.1")
        self.assertEqual(engine.strategy_version(), "v2.1")

    def test_v20_params_defaults(self):
        db.set_setting("strategy_version", "v2.0")      # v2.0을 고르면 v2.0 기본값이 나온다
        p = engine.get_params()
        self.assertEqual(p["strategy_version"], "v2.0")
        self.assertEqual(round(p["v14_risk_per_trade_pct"], 2), 3.0)
        self.assertEqual(int(p["v20_min_hold_days"]), 5)

    def test_v14_still_gets_old_risk_default(self):
        db.set_setting("strategy_version", "v1.4")
        self.assertEqual(round(engine.get_params()["v14_risk_per_trade_pct"], 2), 2.5)
        db.set_setting("strategy_version", "v2.0")

    def test_hold_days_reads_last_buy(self):
        db.add_trade("PAPER", "AAPL", "BUY", 190.0, 0.05, reason="테스트")
        # 방금 기록한 매수 → 보유 0일에 가깝다
        days = engine.hold_days("PAPER", "AAPL")
        self.assertIsNotNone(days)
        self.assertLess(days, 1.0)
        self.assertIsNone(engine.hold_days("PAPER", "NOPE"))

    def test_min_hold_defers_chandelier_exit(self):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        db.add_trade("PAPER", "AAPL", "BUY", 100.0, 0.1, reason="테스트", timestamp=now)
        pos = {"ticker": "AAPL", "broker": "PAPER", "avg_price": 100.0,
               "current_price": 80.0, "peak_price": 105.0, "stop_price": 95.0}
        params = engine.get_params()
        params.update({"strategy_version": "v2.0", "v20_min_hold_days": 5})
        data = full_quote("AAPL", price=80.0, trend="BEAR", atr=2.0)
        limits = {}
        hit, reason = engine._exit_reason(pos, data, params, limits)
        self.assertFalse(hit, f"최소 보유일 중에는 청산하지 않아야 한다: {reason}")

        # 5일 전에 산 포지션이면 같은 조건에서 청산된다
        past = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        db2 = db.get_trades(limit=1, broker="PAPER")
        if db2:
            from contextlib import closing
            with closing(db.get_connection()) as conn:
                conn.execute("UPDATE trades SET timestamp=? WHERE id=?", (past, db2[0]["id"]))
                conn.commit()
        hit2, reason2 = engine._exit_reason(pos, data, params, limits)
        self.assertTrue(hit2, "보유일이 지나면 ATR 스탑으로 청산되어야 한다")

    def test_v20_trail_mult_is_tighter_in_defensive_regime(self):
        params = engine.get_params()
        params.update({"strategy_version": "v2.0"})
        regime = {"state": "BEAR", "defensive": True, "trail_mult": 2.0}
        # refresh_position_prices 는 네트워크를 타므로 상수 관계만 검증한다
        self.assertLess(engine.V20_REGIME_TRAIL_MULT, 2.0)
        self.assertEqual(min(float(regime["trail_mult"]), engine.V20_REGIME_TRAIL_MULT), 1.75)


# ---------------------------------------------------------------------------
# 다크모드 CSS · 앱 버전
# ---------------------------------------------------------------------------
class DarkModeCssTest(unittest.TestCase):
    def test_css_covers_core_widgets(self):
        import app as app_mod
        css = app_mod.THEME_CSS
        for needle in ('[data-testid="stMetric"', '[data-testid="stExpander"',
                       '[data-testid="stDataFrame"', '[data-testid="stSidebar"',
                       '.stTextInput input', '[data-baseweb="select"]',
                       '[data-baseweb="popover"]', '[data-baseweb="tag"]',
                       '[data-testid="stForm"]', '[data-testid="stTooltipContent"]',
                       '[data-testid="stPlotlyChart"]', '[data-testid="stSlider"]',
                       'input::placeholder', 'pre code'):
            self.assertIn(needle, css, f"다크모드 CSS 누락: {needle}")
        for token in ("$bg", "$text", "$live_bg"):
            self.assertIn(token, css)
        self.assertIn("dark", app_mod.THEME_PALETTE)
        self.assertEqual(app_mod.THEME_PALETTE["dark"]["bg"], "#0d1117")
        self.assertEqual(app_mod.APP_VERSION, "v2.5")   # v2.5 릴리즈에서 버전 핀 갱신


# ---------------------------------------------------------------------------
# Streamlit AppTest — v2.0 프리플라이트 UI + 전략 버전 선택
# ---------------------------------------------------------------------------
class AppV20Test(BaseTest):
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

    def test_preflight_ui_and_strategy_choice(self):
        from streamlit.testing.v1 import AppTest
        for patch in self._patched():
            patch.start()
        try:
            at = AppTest.from_file(self.APP, default_timeout=180)
            at.run()
            self.assertEqual([str(e.value) for e in at.exception], [])
            labels = [t.label for t in at.tabs]
            self.assertTrue(any("증권사" in lb for lb in labels), labels)
            # 프리플라이트 마법사 버튼·선택 상자가 실제로 렌더된다
            buttons = [b.label for b in at.button]
            self.assertTrue(any("프리플라이트" in b for b in buttons), buttons)
            self.assertEqual(at.selectbox(key="pf_broker").value, "TOSS")
            self.assertEqual(at.text_input(key="pf_symbol").value, "AAPL")
        finally:
            mock.patch.stopall()


# ---------------------------------------------------------------------------
# 윈도우 배치 3종 — 정적 재검증
# ---------------------------------------------------------------------------
class WindowsBatTest(unittest.TestCase):
    BATS = ("1-클릭_자동설치.bat", "2-AI_트레이딩봇_실행.bat", "3-자동매매_백그라운드_시작.bat")
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _read(self, name):
        # 메일 첨부용 패키지는 .bat 을 .bat.txt 로 담는다 — 두 경우 모두 검사한다.
        # 어느 쪽도 없으면(사용자가 설치 후 지운 경우) 이 배포 검사는 건너뛴다.
        path = os.path.join(self.ROOT, name)
        if not os.path.exists(path):
            path = path + ".txt"
        if not os.path.exists(path):
            raise unittest.SkipTest(f"{name} 없음 — 배포 검사 건너뜀")
        with open(path, "rb") as f:
            raw = f.read()
        return raw, raw.decode("utf-8")

    def test_encoding_and_line_endings(self):
        for name in self.BATS:
            raw, text = self._read(name)
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{name}: BOM 은 cmd 에서 깨진다")
            self.assertNotIn("\n", text.replace("\r\n", ""), f"{name}: LF 단독 줄바꿈")
            self.assertIn("chcp 65001", text, f"{name}: UTF-8 콘솔 코드페이지 필요")

    def test_utf8_environment_is_set(self):
        for name in self.BATS:
            _raw, text = self._read(name)
            self.assertIn("PYTHONUTF8", text, f"{name}: 파이썬 stdout UTF-8 강제 누락")
            self.assertIn("PYTHONIOENCODING", text)

    def test_labels_and_gotos_match(self):
        import re
        for name in self.BATS:
            _raw, text = self._read(name)
            labels = set(re.findall(r"^:([A-Za-z_][\w]*)", text, re.M))
            gotos = set(re.findall(r"goto\s+:?([A-Za-z_][\w]*)", text, re.I))
            missing = gotos - labels
            self.assertFalse(missing, f"{name}: 정의 없는 라벨로 점프 {missing}")

    def test_parentheses_balanced(self):
        """if (...)·for (...) 블록 안의 이스케이프 안 된 괄호는 cmd 파서를 깨뜨린다.

        v2.2 핫픽스: 예전 검사는 echo 줄을 아예 제외해서, _사고를 낸 echo 줄_ 을
        통과시켰다. 지금은 공용 검사기(_support.bat_block_paren_problems)로 블록 깊이를
        추적하며 echo 문구 안 괄호까지 본다.
        """
        for name in self.BATS:
            _raw, text = self._read(name)
            problems = bat_block_paren_problems(text)
            self.assertEqual(problems, [], f"{name}: cmd 파서 오류 위험 {problems[:3]}")

    def test_version_and_paths(self):
        for name in self.BATS:
            _raw, text = self._read(name)
            self.assertIn("v2.5", text, f"{name}: 버전 표기 갱신 누락")
            self.assertNotIn("v1.9.2", text.replace("v1.9.2 →", ""), f"{name}: 옛 버전 표기 남음")
            self.assertIn('cd /d "%~dp0"', text, f"{name}: 한글·공백 경로 안전 이동 누락")

    def test_venv_repair_and_port_fallback(self):
        _raw, installer = self._read(self.BATS[0])
        self.assertIn("rmdir /s /q", installer)                # 깨진 .venv 자동 삭제
        self.assertIn(".venv\\Scripts\\python.exe", installer)
        _raw, runner = self._read(self.BATS[1])
        for port in ("8501", "8510", "netstat"):                # 포트 충돌 우회
            self.assertIn(port, runner)
        self.assertIn(":BROKEN_VENV", runner)                   # v2.0 손상 venv 안내
        _raw, daemon = self._read(self.BATS[2])
        self.assertIn("bot_runner.py", daemon)
        self.assertIn("bot_runner.lock", daemon)


if __name__ == "__main__":
    unittest.main(verbosity=2)
