"""
섹터 · 상관 집중 제한 (v1.7)
---------------------------
유니버스가 QQQ·SOXX·AAPL·NVDA·MSFT 처럼 사실상 같은 '미국 기술/반도체 성장' 테마에
몰려 있으면, 4종목을 나눠 담아도 실질적으로 한 방향에 100% 노출된다.
이 모듈은 그 노출을 **군(group)** 단위로 묶어 상한을 계산하는 공통 규칙을 제공한다.

- 정적 섹터: 종목 코드 → 섹터(ETF·대형주 위주, 미등록 종목은 OTHER)
- 동적 상관: 일봉 수익률의 피어슨 상관이 임계치 이상이면 같은 군으로 합친다(union-find)
- 상한 적용: 같은 군의 (1) 합산 평가금액 비중 (2) 보유 종목 수

엔진(engine.position_target_usd)과 백테스터(backtester._simulate)가 같은 함수를 써서
"백테스트와 실운용이 같은 규칙"을 유지한다.
"""

SECTOR_LABELS = {
    "US_BROAD": "미국 광범위 지수",
    "US_TECH": "미국 기술·성장",
    "SEMI": "반도체",
    "US_DIVIDEND": "미국 배당",
    "US_FINANCE": "미국 금융",
    "US_HEALTH": "미국 헬스케어",
    "US_ENERGY": "미국 에너지",
    "DEFENSIVE_BOND": "채권·방어 ETF",
    "DEFENSIVE_GOLD": "금·원자재 ETF",
    "OTHER": "기타",
}

# ETF·대형주 중심의 정적 섹터 맵 (모르는 종목은 OTHER → 자기 자신만의 군)
SECTOR_MAP = {
    # 광범위 지수
    "SPY": "US_BROAD", "VOO": "US_BROAD", "IVV": "US_BROAD", "DIA": "US_BROAD",
    "VTI": "US_BROAD", "ITOT": "US_BROAD", "RSP": "US_BROAD",
    # 기술·성장
    "QQQ": "US_TECH", "QQQM": "US_TECH", "VGT": "US_TECH", "XLK": "US_TECH",
    "AAPL": "US_TECH", "MSFT": "US_TECH", "GOOGL": "US_TECH", "GOOG": "US_TECH",
    "META": "US_TECH", "AMZN": "US_TECH", "TSLA": "US_TECH", "NFLX": "US_TECH",
    "CRM": "US_TECH", "ORCL": "US_TECH", "ADBE": "US_TECH",
    # 반도체
    "SOXX": "SEMI", "SMH": "SEMI", "NVDA": "SEMI", "AMD": "SEMI", "TSM": "SEMI",
    "AVGO": "SEMI", "INTC": "SEMI", "QCOM": "SEMI", "MU": "SEMI", "ASML": "SEMI",
    "ARM": "SEMI", "TXN": "SEMI",
    # 배당·방어
    "SCHD": "US_DIVIDEND", "VYM": "US_DIVIDEND", "DVY": "US_DIVIDEND", "JEPI": "US_DIVIDEND",
    "KO": "US_DIVIDEND", "PG": "US_DIVIDEND", "JNJ": "US_HEALTH", "PEP": "US_DIVIDEND",
    # 금융
    "XLF": "US_FINANCE", "JPM": "US_FINANCE", "BAC": "US_FINANCE", "GS": "US_FINANCE",
    # 헬스케어
    "XLV": "US_HEALTH", "UNH": "US_HEALTH", "LLY": "US_HEALTH", "PFE": "US_HEALTH",
    # 에너지
    "XLE": "US_ENERGY", "XOM": "US_ENERGY", "CVX": "US_ENERGY",
    # 채권·방어 ETF (v2.1)
    "TLT": "DEFENSIVE_BOND", "IEF": "DEFENSIVE_BOND", "SHY": "DEFENSIVE_BOND",
    "SGOV": "DEFENSIVE_BOND", "BND": "DEFENSIVE_BOND", "AGG": "DEFENSIVE_BOND",
    # 금·원자재 ETF (v2.1)
    "GLD": "DEFENSIVE_GOLD", "IAU": "DEFENSIVE_GOLD", "SLV": "DEFENSIVE_GOLD",
}


def sector_of(symbol):
    """종목의 정적 섹터 코드. 모르는 종목은 OTHER."""
    return SECTOR_MAP.get(str(symbol or "").strip().upper(), "OTHER")


def sector_label(code):
    return SECTOR_LABELS.get(code, code)


import math


def _finite(value, default=0.0):
    """유한한 실수만 통과(NaN/Inf/문자 → default)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _pearson(xs, ys):
    n = min(len(xs), len(ys))
    if n < 5:
        return None
    xs, ys = [_finite(v) for v in xs[-n:]], [_finite(v) for v in ys[-n:]]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 1e-15 or syy <= 1e-15:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / ((sxx ** 0.5) * (syy ** 0.5))


def daily_returns(closes, lookback=60):
    """종가 리스트 → 최근 lookback 구간의 일별 수익률(결측 구간은 건너뛴다)."""
    if not closes:
        return []
    tail = list(closes)[-(lookback + 1):]
    out = []
    for prev, cur in zip(tail[:-1], tail[1:]):
        prev_v, cur_v = _finite(prev), _finite(cur)
        if prev_v <= 0 or cur_v <= 0:
            continue
        out.append(cur_v / prev_v - 1.0)
    return out


def build_groups(symbols, closes_by_symbol=None, corr_threshold=0.0, lookback=60):
    """종목 → 군(group) 매핑을 만든다.

    corr_threshold > 0 이고 closes_by_symbol 이 주어지면, 상관 ≥ 임계치인 종목끼리
    같은 군으로 합친다(union-find). 아니면 정적 섹터만 쓴다.
    """
    symbols = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
    parent = {s: s for s in symbols}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    sector_groups = {}
    for s in symbols:
        sector_groups.setdefault(sector_of(s), []).append(s)
    for members in sector_groups.values():
        for other in members[1:]:
            union(members[0], other)

    if corr_threshold and corr_threshold > 0 and closes_by_symbol:
        rets = {s: daily_returns(closes_by_symbol.get(s) or [], lookback) for s in symbols}
        for i, a in enumerate(symbols):
            for b in symbols[i + 1:]:
                c = _pearson(rets.get(a) or [], rets.get(b) or [])
                if c is not None and c >= corr_threshold:
                    union(a, b)

    return {s: find(s) for s in symbols}


def group_key(symbol, groups=None):
    """군 식별자 — 상관 묶음이 있으면 그 대표, 없으면 정적 섹터."""
    s = str(symbol or "").strip().upper()
    if groups and s in groups:
        return groups[s]
    return f"SECTOR:{sector_of(s)}"


def group_exposure_usd(positions, groups=None, price_key="current_price",
                       avg_key="avg_price", qty_key="shares"):
    """보유 포지션을 군별 평가금액으로 합산한다."""
    out = {}
    for p in positions or []:
        sym = str(p.get("ticker") or p.get("symbol") or "").strip().upper()
        if not sym:
            continue
        qty = _finite(p.get(qty_key))
        px = _finite(p.get(price_key)) or _finite(p.get(avg_key))
        key = group_key(sym, groups)
        out[key] = out.get(key, 0.0) + qty * px
    return out


def group_count(positions, groups=None):
    out = {}
    for p in positions or []:
        sym = str(p.get("ticker") or p.get("symbol") or "").strip().upper()
        if not sym:
            continue
        key = group_key(sym, groups)
        out[key] = out.get(key, 0) + 1
    return out


def entry_room_usd(symbol, positions, equity, cap_pct, groups=None):
    """신규 진입에 허용되는 금액 — 같은 군 합산 비중 상한까지의 여유.

    cap_pct <= 0 이면 제한 없음(아주 큰 값 반환). 이미 상한을 넘었으면 0.
    """
    if not cap_pct or cap_pct <= 0:
        return float("inf")
    key = group_key(symbol, groups)
    exposure = group_exposure_usd(positions, groups).get(key, 0.0)
    room = _finite(equity) * float(cap_pct) / 100.0 - exposure
    return max(0.0, room)


def entry_allowed_count(symbol, positions, max_positions_in_group, groups=None):
    """같은 군 보유 종목 수 상한을 넘었는지."""
    if not max_positions_in_group or max_positions_in_group <= 0:
        return True
    key = group_key(symbol, groups)
    return group_count(positions, groups).get(key, 0) < int(max_positions_in_group)
