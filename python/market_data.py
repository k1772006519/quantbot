"""
시세·뉴스·환율 데이터 계층 (v1.2)
--------------------------------
- Yahoo Finance 호출에 **캐시(TTL)** 와 **재시도**를 넣어, 봇 데몬과 대시보드가
  동시에 돌아도 같은 종목을 반복 요청하지 않는다.
- 응답이 비었거나 일부 필드가 None이어도 절대 크래시하지 않고 None을 돌려준다.
- 각 시세에는 **신선도 정보**(market_time / data_age_min / bar_age_days)와
  **기술적 지표**(EMA5·EMA20·RSI14·시가 갭)가 함께 담긴다. 안전장치가 이 값으로
  낡은 데이터·과열 진입을 막는다.
"""

import copy
import json
import math
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote as urlquote

import requests

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
NEWS_URL = "https://query1.finance.yahoo.com/v1/finance/search"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; QuantBot/1.2)"}

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")

DEFAULT_QUOTE_TTL = 45        # 초 — 한 사이클 안에서 같은 종목 재요청 방지
DEFAULT_NEWS_TTL = 300
DEFAULT_RATE_TTL = 60
HISTORY_DISK_TTL = 60 * 60 * 6   # 백테스트용 일봉 파일 캐시 6시간

_cache = {}          # (kind, key) -> (timestamp, value)
_last_errors = {}    # key -> 마지막 오류 메시지
_CACHE_MAX_AGE = 24 * 60 * 60   # 오래된 캐시는 버린다(장기 무인 실행 메모리 보호)
_CACHE_SOFT_LIMIT = 400
_session = None      # 연결 재사용(장시간 데몬에서 소켓 누수·반복 핸드셰이크 방지)


def _http():
    """모듈 공용 requests.Session — 연결 풀을 재사용한다."""
    global _session
    if _session is None:
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update(HEADERS)
        _session = s
    return _session


def _prune_cache(now=None):
    """만료된 캐시 항목을 정리한다."""
    now = now or time.time()
    for key in [k for k, (ts, _v) in _cache.items() if now - ts > _CACHE_MAX_AGE]:
        _cache.pop(key, None)
    if len(_cache) > _CACHE_SOFT_LIMIT:
        for key, _v in sorted(_cache.items(), key=lambda kv: kv[1][0])[:len(_cache) - _CACHE_SOFT_LIMIT]:
            _cache.pop(key, None)


# ---------------------------------------------------------------------------
# 공통 HTTP
# ---------------------------------------------------------------------------
def _get_json(url, params=None, timeout=8, retries=2):
    """200이면 JSON, 실패하면 None. 429/5xx/통신오류는 지수 백오프로 재시도."""
    last = None
    for attempt in range(retries + 1):
        try:
            res = _http().get(url, params=params, timeout=timeout)
        except requests.RequestException as exc:
            last = f"통신 실패: {exc}"
        else:
            if res.status_code == 200:
                try:
                    return res.json()
                except ValueError:
                    last = "응답이 JSON이 아닙니다"
            else:
                last = f"HTTP {res.status_code}"
                if res.status_code not in (408, 425, 429, 500, 502, 503, 504):
                    break
        if attempt < retries:
            time.sleep(0.35 * (attempt + 1))
    _last_errors[url] = last
    return None


def last_error(key=None):
    if key is None:
        return dict(_last_errors)
    return _last_errors.get(key)


def clear_cache():
    _cache.clear()
    _last_errors.clear()


def _cache_get(kind, key, ttl):
    hit = _cache.get((kind, key))
    if not hit:
        return None
    ts, value = hit
    if time.time() - ts > ttl:
        return None
    return copy.deepcopy(value)


def _cache_put(kind, key, value):
    _cache[(kind, key)] = (time.time(), copy.deepcopy(value))
    _prune_cache()
    return value


def _num(value, default=None):
    """숫자 변환 — 콤마 허용. NaN/Infinity 는 숫자가 아니므로 default 로 돌려준다.

    (예전에는 float('nan') 이 그대로 통과해 지표 전체를 NaN 으로 오염시키고,
     주문 게이트의 `price <= 0` 같은 비교가 전부 False 가 되는 구멍이 있었다.)
    """
    try:
        if value is None or value == "":
            return default
        if isinstance(value, bool):
            return default
        v = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _finite_values(values):
    """None/NaN/Inf 를 제거한 리스트(지표 계산용)."""
    out = []
    for v in (values or []):
        f = _num(v)
        if f is not None:
            out.append(f)
    return out


# ---------------------------------------------------------------------------
# 기술적 지표
# ---------------------------------------------------------------------------
def ema(values, period):
    """지수이동평균(EMA). 값이 부족하면 None."""
    vals = _finite_values(values)
    if not vals:
        return None
    if len(vals) < 2:
        return vals[0]
    period = max(1, int(_num(period, 1) or 1))
    k = 2.0 / (period + 1.0)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes, period=14):
    """Wilder RSI. 봉이 부족하면 None(신호 없음) — 0으로 대체하지 않는다."""
    vals = _finite_values(closes)
    period = max(1, int(_num(period, 14) or 14))
    if len(vals) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(vals)):
        diff = vals[i] - vals[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - 100.0 / (1.0 + rs), 2)


def sma(values, period):
    vals = _finite_values(values)
    if not vals:
        return None
    period = max(1, int(_num(period, len(vals)) or len(vals)))
    window = vals[-period:]
    return sum(window) / len(window)


def _atr_from_bars(bars, period=14):
    """일봉 리스트에서 ATR(단순 평균 TR)을 계산한다. 봉이 부족하면 None."""
    rows = [b for b in (bars or []) if _num(b.get("c")) is not None]
    period = max(1, int(_num(period, 14) or 14))
    if len(rows) < period + 1:
        return None
    trs = []
    for i in range(len(rows) - period, len(rows)):
        cur, prev = rows[i], rows[i - 1]
        high = _num(cur.get("h"))
        low = _num(cur.get("l"))
        cur_close = _num(cur["c"])
        prev_close = _num(prev["c"])
        if prev_close is None or cur_close is None:
            continue
        if high is None or low is None:
            high, low = cur_close, cur_close
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    if not trs:
        return None
    return sum(trs) / len(trs)


# ---------------------------------------------------------------------------
# 시세
# ---------------------------------------------------------------------------
def _parse_chart(payload, ticker):
    chart = (payload or {}).get("chart") or {}
    results = chart.get("result") or []
    if not results or not results[0]:
        return None
    result = results[0]
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    quote_list = indicators.get("quote") or [{}]
    q = quote_list[0] or {}

    def series(name):
        raw = q.get(name) or []
        return list(raw)

    opens, highs, lows, closes, volumes = (series("open"), series("high"),
                                           series("low"), series("close"), series("volume"))
    bars = []
    for i, ts in enumerate(stamps):
        close = _num(closes[i]) if i < len(closes) else None
        if close is None or close <= 0:
            continue    # NaN·Inf·0·음수 봉은 버린다(지표 오염·주문 게이트 우회 방지)
        stamped = _num(ts)
        if stamped is None:
            continue
        bars.append({
            "t": int(stamped),
            "o": _num(opens[i]) if i < len(opens) else None,
            "h": _num(highs[i]) if i < len(highs) else None,
            "l": _num(lows[i]) if i < len(lows) else None,
            "c": close,
            "v": _num(volumes[i], 0.0) if i < len(volumes) else 0.0,
        })
    if not bars:
        return None
    close_list = [b["c"] for b in bars]
    current = _num(meta.get("regularMarketPrice"), close_list[-1])
    if not current or current <= 0:
        current = close_list[-1]
    prev_close = _num(meta.get("previousClose"),
                      close_list[-2] if len(close_list) > 1 else current)
    if not prev_close or prev_close <= 0:
        prev_close = current
    change_pct = ((current - prev_close) / prev_close * 100) if prev_close else 0.0

    ema5 = ema(close_list[-5:], 5)
    ema20 = ema(close_list[-20:], 20)
    # v1.3: 전 구간(3개월) 기반 이평 — 백테스터와 동일한 방식으로 계산한다.
    ema10_full = ema(close_list, 10)
    ema30_full = ema(close_list, 30)
    sma50_full = sma(close_list, 50) if len(close_list) >= 50 else None
    atr14 = _atr_from_bars(bars, 14)

    # 시가 갭: 마지막 봉의 시가 vs 그 전 봉 종가 (당일 갭)
    gap_pct = None
    if len(bars) >= 2 and bars[-1].get("o"):
        base = bars[-2]["c"]
        if base:
            gap_pct = round((bars[-1]["o"] - base) / base * 100, 2)

    market_ts = _num(meta.get("regularMarketTime"))
    if market_ts is None:
        market_ts = bars[-1]["t"]
    now = time.time()
    age_min = round((now - float(market_ts)) / 60.0, 1) if market_ts else None
    bar_date = datetime.fromtimestamp(bars[-1]["t"], tz=timezone.utc)
    bar_age_days = round((now - float(bars[-1]["t"])) / 86400.0, 2)
    quote_time = datetime.fromtimestamp(float(market_ts), tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC") if market_ts else None

    return {
        "ticker": ticker,
        "current_price": round(float(current), 2),
        "prev_close": round(float(prev_close), 2),
        "change_pct": round(change_pct, 2),
        "ema5": round(ema5, 2) if ema5 is not None else None,
        "ema20": round(ema20, 2) if ema20 is not None else None,
        "ema10": round(ema10_full, 2) if ema10_full is not None else None,
        "ema30": round(ema30_full, 2) if ema30_full is not None else None,
        "sma50": round(sma50_full, 2) if sma50_full is not None else None,
        "atr14": round(atr14, 3) if atr14 is not None else None,
        "atr_pct": round(atr14 / float(current) * 100, 2) if (atr14 and current) else None,
        "sma5": round(sma(close_list[-5:], 5), 2),
        "sma20": round(sma(close_list[-20:], 20), 2),
        "rsi14": rsi(close_list, 14),
        "gap_pct": gap_pct,
        "trend": "BULL" if (ema5 is not None and ema20 is not None and ema5 > ema20) else "BEAR",
        "trend_v13": ("BULL" if (ema10_full is not None and ema30_full is not None
                                and ema10_full > ema30_full) else "BEAR"),
        "closes": [round(c, 4) for c in close_list[-20:]],
        "bars": len(bars),
        "market_time": int(market_ts) if market_ts else None,
        "quote_time": quote_time,
        "data_age_min": age_min,
        "last_bar_date": bar_date.strftime("%Y-%m-%d"),
        "bar_age_days": bar_age_days,
        "source": "YAHOO",
    }


def fetch_stock_data(ticker, use_cache=True, force=False, cache_ttl=None):
    """일봉 + 실시간 현재가. 실패 시 None(호출부는 매매를 건너뛴다)."""
    if not ticker:
        return None
    ticker = str(ticker).strip().upper()
    ttl = cache_ttl if cache_ttl is not None else DEFAULT_QUOTE_TTL
    if use_cache and not force:
        cached = _cache_get("quote", ticker, ttl)
        if cached is not None:
            return cached
    payload = _get_json(
        CHART_URL.format(ticker=urlquote(ticker, safe="=^.-")),
        {"interval": "1d", "range": "3mo"}, timeout=8,
    )
    if not payload:
        return None
    try:
        data = _parse_chart(payload, ticker)
    except Exception as exc:  # 예상치 못한 구조 변경도 크래시 없이 None
        _last_errors[f"parse:{ticker}"] = str(exc)
        return None
    if not data:
        return None
    return _cache_put("quote", ticker, data)


# ---------------------------------------------------------------------------
# v1.4 시장 레짐 (SPY vs SMA200)
# ---------------------------------------------------------------------------
REGIME_TICKER = "SPY"


def market_regime(ticker=REGIME_TICKER, period=200, slope_lookback=0, use_cache=True):
    """시장 레짐 판정용 지표 — 일봉 종가와 SMA(기본 200).

    반환: {'state': 'BULL'|'BEAR'|'UNKNOWN', 'price', 'sma', 'period',
           'distance_pct', 'slope_pct', 'as_of', 'bars', 'reason'}
    데이터가 모자르면 UNKNOWN(방어 모드를 켜지 않는다 — 잘못된 조이기 방지).
    """
    period = int(period or 200)
    rows = fetch_history(ticker, range_="2y", use_cache=use_cache)
    base = {"ticker": str(ticker).upper(), "period": period, "state": "UNKNOWN",
            "price": None, "sma": None, "distance_pct": None, "slope_pct": None,
            "as_of": None, "bars": 0, "reason": ""}
    if not rows:
        base["reason"] = "일봉 데이터 없음"
        return base
    closes = [r["c"] for r in rows if r.get("c")]
    base["bars"] = len(closes)
    base["as_of"] = rows[-1].get("date")
    if len(closes) < period + 1:
        base["reason"] = f"봉 부족({len(closes)} < {period + 1})"
        return base
    sma_now = sum(closes[-period:]) / period
    price = closes[-1]
    base.update({"price": round(price, 4), "sma": round(sma_now, 4),
                 "distance_pct": round((price - sma_now) / sma_now * 100, 2)})
    look = int(slope_lookback or 0)
    if look > 0 and len(closes) >= period + look:
        sma_prev = sum(closes[-period - look:-look]) / period
        if sma_prev:
            base["slope_pct"] = round((sma_now - sma_prev) / sma_prev * 100, 2)
    base["state"] = "BULL" if price > sma_now else "BEAR"
    return base


def fetch_history(ticker, range_="2y", use_cache=True, ttl=HISTORY_DISK_TTL):
    """백테스트용 일봉 시계열 [{date,o,h,l,c,v}] — 메모리 + 디스크 캐시."""
    ticker = str(ticker).strip().upper()
    if use_cache:
        cached = _cache_get("history", ticker, ttl)
        if cached is not None:
            return cached
        path = os.path.join(CACHE_DIR, f"hist_{ticker.replace('.', '_')}.json")
        try:
            if os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data:
                    return _cache_put("history", ticker, data)
        except (OSError, ValueError) as exc:
            # 캐시가 깨졌거나 다른 프로세스가 잡고 있음 — 네트워크에서 새로 받는다.
            _last_errors[f"cache_read:{ticker}"] = str(exc)
    payload = _get_json(
        CHART_URL.format(ticker=urlquote(ticker, safe="=^.-")),
        {"interval": "1d", "range": range_}, timeout=12,
    )
    if not payload:
        return None
    rows = []
    try:
        result = (payload.get("chart") or {}).get("result") or []
        if not result or not result[0]:
            return None
        res = result[0]
        stamps = res.get("timestamp") or []
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
        closes, opens = q.get("close") or [], q.get("open") or []
        highs, lows, vols = q.get("high") or [], q.get("low") or [], q.get("volume") or []
        for i, ts in enumerate(stamps):
            c = _num(closes[i]) if i < len(closes) else None
            if c is None or c <= 0:
                continue
            stamped = _num(ts)
            if stamped is None:
                continue
            rows.append({
                "date": datetime.fromtimestamp(int(stamped), tz=timezone.utc).strftime("%Y-%m-%d"),
                "o": _num(opens[i]) if i < len(opens) else None,
                "h": _num(highs[i]) if i < len(highs) else None,
                "l": _num(lows[i]) if i < len(lows) else None,
                "c": round(c, 4),
                "v": _num(vols[i], 0.0) if i < len(vols) else 0.0,
            })
    except Exception as exc:
        _last_errors[f"history:{ticker}"] = str(exc)
        return None
    if not rows:
        return None
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        # v1.9.1: 임시 파일에 쓰고 교체한다(윈도우에서 백신·다른 프로세스가 캐시 파일을 잡고
        # 있을 때 반쯤 쓰인 JSON 이 남아 다음 실행이 캐시를 못 읽는 문제 방지).
        path = os.path.join(CACHE_DIR, f"hist_{ticker.replace('.', '_')}.json")
        tmp_path = f"{path}.tmp{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(rows, f)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp_path, path)
        except OSError:
            # 캐시는 없어도 동작에 지장이 없다 — 교체 실패 시 임시 파일만 정리하고 넘어간다.
            try:
                os.remove(tmp_path)
            except OSError as exc:
                _last_errors[f"cache_tmp:{ticker}"] = str(exc)
    except OSError as exc:
        _last_errors[f"cache:{ticker}"] = str(exc)
    return _cache_put("history", ticker, rows)


# ---------------------------------------------------------------------------
# v1.7 — VIX 변동성 지표
# ---------------------------------------------------------------------------
VIX_TICKER = "^VIX"


def vix_snapshot(ma_period=20, spike_mult=1.3, abs_level=30.0, use_cache=True):
    """^VIX 현재 수준과 이동평균 대비 급등 여부(v1.7 변동성 필터용).

    반환: {'ok','level','sma','spike','fear','hot','reason'} — 데이터가 없으면 ok=False,
    hot=False(필터를 켜지 않는다: 데이터 없음은 매수를 막는 이유가 되지 않는다).
    """
    rows = fetch_history(VIX_TICKER, range_="6mo", use_cache=use_cache, ttl=60 * 60 * 2)
    closes = [r.get("c") for r in (rows or []) if r.get("c") is not None]
    if len(closes) < 5:
        return {"ok": False, "level": None, "sma": None, "spike": False, "fear": False,
                "hot": False, "reason": f"VIX 데이터 없음({last_error('history:^VIX') or '수집 실패'})"}
    level = float(closes[-1])
    window = closes[-int(max(2, ma_period)):] if ma_period else closes
    sma = sum(window) / len(window)
    spike = bool(sma > 0 and level > sma * float(spike_mult or 1.3))
    fear = bool(level > float(abs_level or 30.0))
    reason = (f"VIX {level:.2f} (MA{int(ma_period)} {sma:.2f}"
              f"{', 급등' if spike else ''}{', 공포' if fear else ''})")
    return {"ok": True, "level": round(level, 2), "sma": round(sma, 2), "spike": spike,
            "fear": fear, "hot": bool(spike or fear), "reason": reason}


# ---------------------------------------------------------------------------
# 환율
# ---------------------------------------------------------------------------
def _rate_stamp(age_min=None, stale=False, as_of=None):
    """환율 응답에 신선도 정보를 붙인다(v2.2).

    화면·보고서가 '실시간 환율'과 '멈춘 환율(캐시/기본값)'을 구분해 보여줄 수 있도록
    as_of(마지막 성공 시각) · age_min(경과 분) · stale(실시간 아님)을 함께 돌려준다.
    """
    return {"as_of": as_of, "age_min": age_min, "stale": bool(stale)}


def fetch_exchange_rate(use_cache=True, ttl=DEFAULT_RATE_TTL):
    """USD/KRW 환율. 실패 시 마지막 성공값 → 기본값 순으로 폴백한다.

    v2.2: 어느 경로로 채워졌든 source(YAHOO/CACHED/DEFAULT)와 as_of·age_min·stale 을
    함께 남긴다. 환율이 오래되면 원화 표시(예산·손익)가 조용히 어긋나기 때문이다.
    """
    now = time.time()
    if use_cache:
        cached = _cache_get("rate", "USDKRW", ttl)
        if cached is not None:
            return cached
    payload = _get_json(CHART_URL.format(ticker="USDKRW=X"),
                        {"interval": "1d", "range": "5d"}, timeout=6)
    if payload:
        try:
            result = (payload.get("chart") or {}).get("result") or []
            meta = (result[0] or {}).get("meta") or {}
            rate = _num(meta.get("regularMarketPrice"))
            prev = _num(meta.get("previousClose"), rate)
            if rate and rate > 0:
                change = round(rate - prev, 2) if prev else 0.0
                as_of = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                data = {
                    "rate": round(rate, 2),
                    "change": change,
                    "change_pct": round((change / prev) * 100, 2) if prev else 0.0,
                    "source": "YAHOO",
                    **_rate_stamp(0.0, False, as_of),
                }
                return _cache_put("rate", "USDKRW", data)
        except Exception as exc:
            _last_errors["rate"] = str(exc)
    fallback = _cache.get(("rate", "USDKRW"))
    if fallback:
        data = copy.deepcopy(fallback[1])
        data["source"] = "CACHED"
        age_min = round(max(0.0, now - float(fallback[0] or now)) / 60.0, 1)
        data.update(_rate_stamp(age_min, True, data.get("as_of")))
        return data
    return {"rate": 1337.00, "change": 0.0, "change_pct": 0.0, "source": "DEFAULT",
            **_rate_stamp(None, True, None)}


# ---------------------------------------------------------------------------
# 뉴스
# ---------------------------------------------------------------------------
def fetch_stock_news(ticker, count=5, use_cache=True, ttl=DEFAULT_NEWS_TTL):
    """Yahoo Finance 뉴스 헤드라인. 실패 시 빈 목록(중립 처리)."""
    ticker = str(ticker or "").strip().upper()
    if not ticker:
        return []
    if use_cache:
        cached = _cache_get("news", ticker, ttl)
        if cached is not None:
            return cached
    payload = _get_json(NEWS_URL, {"q": ticker, "newsCount": count, "quotesCount": 0}, timeout=6)
    news = []
    if payload:
        for n in (payload.get("news") or [])[:count]:
            if not isinstance(n, dict):
                continue
            news.append({
                "title": n.get("title") or "",
                "publisher": n.get("publisher") or "",
                "link": n.get("link") or "",
                "provider_time": n.get("providerPublishTime"),
            })
    return _cache_put("news", ticker, news)
