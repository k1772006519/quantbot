"""v2.1 — 적립(DCA) 원금 vs 전략 순수익 분리 계산 모듈.

매주 5만 원씩 입금하면 **총자산은 늘어나지만 그게 번 돈은 아니다**.
이 모듈은 입금(외부 현금흐름)을 걷어내고 "전략이 실제로 벌어준 몫"만 남긴다.

용어
----
- 누적 원금(principal) : `deposits` 의 amount_usd / amount_krw 합계(출금은 음수 행).
  입금 기록 없이 원장 초기자본에만 있는 금액(seed)도 원금으로 인정한다.
- 현재 총자산          : 최신 스냅샷(또는 방금 계산한 평가액) + 현금.
- 순수익               : 총자산 − 누적 원금.
- 단순 ROI             : 순수익 / 누적 원금. 입금이 반복되면 원금이 커지며 0 쪽으로 희석된다.
- TWR(시간가중)        : 구간 수익률 r_t = (V_t − F_t) / V_{t-1} − 1 을 곱으로 연결.
  F_t(그 구간의 입금)를 빼므로 "입금 때문에 늘어난 자산"이 성과에 섞이지 않는다.
- MWR(금액가중, IRR)   : 입금 시점·금액을 가중한 **내 돈 기준** 수익률.
  TWR 과 MWR 이 크게 벌어지면 "입금 타이밍"이 성과를 갈랐다는 뜻이다.

가정(문서화된 한계)
------------------
1. 입금은 **그 구간의 끝(종가 시점)** 에 들어온 것으로 본다 → 입금 당일 하루치 수익은 0.
   (봇은 입금 즉시 매수하지 않고 다음 사이클에 사므로 이 가정이 실제와 가깝다.
    시작 시점 가정이 필요하면 `flow_timing="start"` 로 바꿀 수 있다.)
2. 스냅샷이 없는 날의 입금은 **그 다음 스냅샷 날짜**에 귀속된다(주말 입금 → 월요일 평가).
3. MWR 의 연환산은 365일 기준이며, 기간이 짧으면 연환산 값은 참고용이다(총수익률을 함께 본다).

이 모듈은 DB 를 직접 건드리지 않는다(읽기 전용). 실운용 DB 보호를 위해
`from_db()` 는 `database` 모듈의 조회 함수만 사용한다.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta

WEEKLY_AMOUNT_KRW = 50000.0     # 사용자가 정한 주간 적립액
DAYS_PER_YEAR = 365.0
MIN_BASE_USD = 1e-6             # 이보다 작은 기준자산은 수익률 계산 불가(0 나눗셈)
GRID_STEPS = 600                # IRR 탐색 격자 수


# ---------------------------------------------------------------------------
# 작은 도구들
# ---------------------------------------------------------------------------
def _num(value, default=0.0):
    """숫자로 바꾼다. None/빈값/NaN/∞ 는 default."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(out):
        return default
    return out


def parse_date(value):
    """'YYYY-MM-DD HH:MM:SS' · 'YYYY-MM-DD' · date · datetime → date. 실패하면 None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        pass
    for fmt in ("%Y%m%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text[:10] if fmt != "%Y%m%d" else text[:8], fmt).date()
        except ValueError:
            continue
    return None


def normalize_flows(deposits, rate=None, default_rate=1350.0):
    """deposits 행 목록 → 정규화된 현금흐름 목록(날짜 오름차순).

    한쪽 통화만 기록된 행(예: 구버전 amount_usd=0)은 입금 당시 환율(없으면 기준 환율)로 메운다.
    음수 금액(출금)은 그대로 둔다.
    """
    base_rate = _num(rate, None)
    if base_rate is None or base_rate <= 0:
        base_rate = _num(default_rate) or 1350.0
    flows = []
    for row in deposits or []:
        if not isinstance(row, dict):
            try:
                row = dict(row)
            except Exception:
                continue
        day = parse_date(row.get("timestamp") or row.get("date"))
        if day is None:
            continue
        krw = _num(row.get("amount_krw"))
        usd = _num(row.get("amount_usd"))
        fx = _num(row.get("exchange_rate"))
        conv = fx if fx > 0 else base_rate
        if usd == 0.0 and krw != 0.0:
            usd = krw / conv
        elif krw == 0.0 and usd != 0.0:
            krw = usd * conv
        flows.append({
            "date": day,
            "timestamp": row.get("timestamp") or day.isoformat(),
            "amount_usd": usd,
            "amount_krw": krw,
            "exchange_rate": fx,
            "note": row.get("note") or "",
            "broker": row.get("broker") or "",
        })
    flows.sort(key=lambda f: (f["date"], str(f["timestamp"])))
    return flows


def weekly_deposit_status(deposits, today=None, amount_krw=WEEKLY_AMOUNT_KRW, cadence_days=7):
    """이번 주 적립이 끝났는지 / 다음 적립일이 언제인지.

    '주 1회'의 기준은 달력 주(월~Sun)가 아니라 **마지막 입금일 + 7일**이다.
    (사용자가 금요일에 넣기 시작하면 다음 적립도 금요일이지 월요일이 아니다.)
    """
    today = parse_date(today) or date.today()
    flows = [f for f in normalize_flows(deposits) if f["amount_usd"] > 0]
    if not flows:
        return {
            "done": False, "due": True, "last_date": None, "days_since": None,
            "next_due": today, "amount_krw": amount_krw, "count_last_7": 0,
            "label": "아직 입금 기록이 없습니다 — 첫 적립을 기록하세요.",
        }
    last = max(f["date"] for f in flows)
    days_since = (today - last).days
    due_date = last + timedelta(days=int(cadence_days))
    done = days_since < int(cadence_days)
    count_7 = sum(1 for f in flows if 0 <= (today - f["date"]).days < 7)
    if done:
        label = (f"이번 주 적립 완료 · 마지막 {last.isoformat()} ({days_since}일 전) · "
                 f"다음 적립 {due_date.isoformat()}")
    else:
        label = (f"적립할 차례입니다 · 마지막 {last.isoformat()} ({days_since}일 전) · "
                 f"예정일 {due_date.isoformat()} 지남")
    return {
        "done": done, "due": not done, "last_date": last, "days_since": days_since,
        "next_due": due_date, "amount_krw": amount_krw, "count_last_7": count_7,
        "label": label,
    }


# ---------------------------------------------------------------------------
# 타임라인 — 스냅샷(자산) + 입금(현금흐름)을 한 줄로 맞춘다
# ---------------------------------------------------------------------------
def build_timeline(flows, snapshots, current_equity_usd=None, today=None,
                   seed_usd=0.0, seed_krw=0.0, flow_timing="end"):
    """[{date, equity_usd, flow_usd, flow_krw, principal_usd, principal_krw}] (날짜 오름차순).

    - 스냅샷이 없는 날의 입금은 다음 스냅샷 날짜로 귀속(마지막보다 뒤면 마지막 날짜).
    - `current_equity_usd` 를 주면 오늘(또는 마지막 스냅샷 이후) 점을 덧붙이거나 갱신한다.
    - `seed_usd` 는 입금 기록 없이 원장에만 있는 초기자본 → 첫 구간의 기저 원금.
    """
    flow_timing = "start" if str(flow_timing).lower().startswith("s") else "end"
    points = []
    seen = {}
    for snap in sorted(snapshots or [], key=lambda r: str(r.get("date") if isinstance(r, dict) else r[0])):
        if not isinstance(snap, dict):
            try:
                snap = dict(snap)
            except Exception:
                continue
        day = parse_date(snap.get("date"))
        eq = _num(snap.get("total_equity"), None)
        if day is None or eq is None:
            continue
        row = {"date": day, "equity_usd": eq, "flow_usd": 0.0, "flow_krw": 0.0,
               "deposit_count": 0, "flow_timing": flow_timing}
        if day in seen:                     # 같은 날짜 중복 → 마지막 값
            points[seen[day]] = row
        else:
            seen[day] = len(points)
            points.append(row)

    current = _num(current_equity_usd, None)
    if current is not None and current >= 0:
        when = parse_date(today) or date.today()
        if points and points[-1]["date"] >= when:
            # 같은 날이면 방금 계산한 평가액으로 덮어쓴다(더 신선한 값).
            if points[-1]["date"] == when:
                points[-1]["equity_usd"] = current
        else:
            points.append({"date": when, "equity_usd": current, "flow_usd": 0.0,
                           "flow_krw": 0.0, "deposit_count": 0, "flow_timing": flow_timing})
            seen[when] = len(points) - 1

    if not points:
        # 스냅샷도 평가액도 없다 → 입금만으로 최소 한 점을 만든다(자산 0).
        day = parse_date(today) or (flows[-1]["date"] if flows else date.today())
        points.append({"date": day, "equity_usd": _num(current_equity_usd, 0.0), "flow_usd": 0.0,
                       "flow_krw": 0.0, "deposit_count": 0, "flow_timing": flow_timing})

    dates = [p["date"] for p in points]
    for flow in flows or []:
        day = flow["date"]
        idx = 0 if day <= dates[0] else len(points) - 1
        for i, d in enumerate(dates):
            if d >= day:
                idx = i
                break
        points[idx]["flow_usd"] += _num(flow["amount_usd"])
        points[idx]["flow_krw"] += _num(flow["amount_krw"])
        points[idx]["deposit_count"] += 1

    cum_usd, cum_krw = _num(seed_usd), _num(seed_krw)
    for p in points:
        cum_usd += p["flow_usd"]
        cum_krw += p["flow_krw"]
        p["principal_usd"] = cum_usd
        p["principal_krw"] = cum_krw
    return points


# ---------------------------------------------------------------------------
# 수익률 세 가지
# ---------------------------------------------------------------------------
def time_weighted_return(points):
    """구간 수익률을 연결한 TWR(퍼센트) 과 구간별 내역.

    r_t = (V_t − F_t) / V_{t-1} − 1   (F_t = 그 구간 입금, 끝시점 가정)
    - V_{t-1} 이 0이면 그 구간은 계산 불가 → 기저만 갱신하고 넘어간다.
    - 기록이 모순인 구간(자산 < 입금, -100% 이하)은 **빼고** 그 입금을 **다음 구간으로 넘긴다**.
      넘기지 않으면 다음 구간이 그 입금을 '수익'으로 착각한다(예: 23:50 입금 + 23:00 스냅샷).
    """
    gross = 1.0
    subperiods = []
    prev = None
    carry = 0.0
    for p in points or []:
        v = _num(p.get("equity_usd"))
        own = _num(p.get("flow_usd"))
        f = own + carry
        when = p.get("date")
        timing = p.get("flow_timing") or "end"
        sub = {"date": str(when), "equity_usd": round(v, 4), "flow_usd": round(own, 4),
               "carry_usd": round(carry, 4)}
        if prev is None:
            sub.update({"return_pct": None, "reason": "첫 구간(기준자산 없음)"})
            subperiods.append(sub)
            prev, carry = v, 0.0
            continue
        base = (prev + f) if str(timing).lower().startswith("s") else prev
        net = (v - f) if str(timing).lower().startswith("s") else (v - f)
        if base <= MIN_BASE_USD:
            sub.update({"return_pct": None, "reason": "기준자산 0"})
            subperiods.append(sub)
            prev, carry = v, f
            continue
        r = (v / base - 1.0) if str(timing).lower().startswith("s") else (net / prev - 1.0)
        if net < -MIN_BASE_USD:
            # 자산이 입금보다 작다 = 입금이 두 번 반영됐거나 스냅샷이 낡았다.
            sub.update({"return_pct": None, "reason": "자산이 입금보다 작음(기록 불일치)"})
            subperiods.append(sub)
            prev, carry = v, f
            continue
        if abs(f) > MIN_BASE_USD and (1.0 + r) <= MIN_BASE_USD:
            # 입금이 그 날 스냅샷에 이미 포함된 경우 -100%로 튄다 → 그 구간은 빼고
            # 입금은 다음 구간으로 넘긴다(진짜 전액 손실은 입금 0일 때만 -100%).
            sub.update({"return_pct": None, "reason": "수익률 -100% 이하(입금·스냅샷 불일치 의심)"})
            subperiods.append(sub)
            prev, carry = v, f
            continue
        gross *= (1.0 + r)
        sub.update({"return_pct": round(r * 100.0, 6), "base_usd": round(base, 4)})
        subperiods.append(sub)
        prev, carry = v, 0.0
    measured = [s for s in subperiods if s.get("return_pct") is not None]
    mismatched = [s for s in subperiods
                  if s.get("return_pct") is None and "불일치" in str(s.get("reason") or "")]
    return {
        "twr_pct": round((gross - 1.0) * 100.0, 4) if measured else None,
        "periods": len(measured),
        "subperiods": subperiods,
        "mismatched_periods": len(mismatched),
    }


def _npv(g, cashflows):
    """g = 1+r 기준 순현재가치. cashflows: [(금액, 연 단위 시점)] — 입금은 음수."""
    total = 0.0
    for amount, t in cashflows:
        if t <= 0:
            total += amount
        else:
            total += amount / (g ** t)
    return total


def money_weighted_return(flows, final_value_usd, as_of=None, seed_usd=0.0, seed_date=None):
    """금액가중수익률(MWR=XIRR 근사). 입금 시점·금액을 가중한 '내 돈' 기준 수익률.

    반환: mwr_pct(기간 전체) · annual_pct(연환산) · basis(해 계산에 쓴 현금흐름 수)
    해가 없으면(모두 잃었거나 계산 불가) None 을 채운다.
    """
    rows = []
    for f in flows or []:
        if abs(_num(f.get("amount_usd"))) <= 1e-9:
            continue
        day = parse_date(f.get("date") or f.get("timestamp"))
        if day is None:
            continue
        rows.append({"date": day, "amount_usd": _num(f.get("amount_usd"))})
    seed = _num(seed_usd)
    dates = [f["date"] for f in rows]
    if seed > 1e-9:
        start = parse_date(seed_date) or (min(dates) if dates else None)
        if start is not None:
            rows = [{"date": start, "amount_usd": seed}] + rows
            dates = [r["date"] for r in rows]
    if not rows:
        return {"mwr_pct": None, "annual_pct": None, "basis": 0, "reason": "입금 기록 없음"}
    start = min(r["date"] for r in rows)
    end = parse_date(as_of) or max(r["date"] for r in rows)
    if end < max(r["date"] for r in rows):
        end = max(r["date"] for r in rows)
    years = (end - start).days / DAYS_PER_YEAR
    total_in = sum(_num(r["amount_usd"]) for r in rows)
    final = _num(final_value_usd)
    if total_in <= 1e-9:
        return {"mwr_pct": None, "annual_pct": None, "basis": len(rows), "reason": "투입 원금 0"}
    if years <= 1e-9:
        return {"mwr_pct": round((final - total_in) / total_in * 100.0, 4),
                "annual_pct": None, "basis": len(rows), "reason": "기간 0일(연환산 불가)"}

    cash = [(-_num(r["amount_usd"]), (r["date"] - start).days / DAYS_PER_YEAR) for r in rows]
    cash.append((final, years))
    lo, hi = math.log(1e-3), math.log(1e3)          # 1+r 을 로그격자로 훑는다
    grid = [math.exp(lo + (hi - lo) * i / GRID_STEPS) for i in range(GRID_STEPS + 1)]
    root = None
    prev_g, prev_v = grid[0], _npv(grid[0], cash)
    for g in grid[1:]:
        val = _npv(g, cash)
        if prev_v == 0:
            root = prev_g
            break
        if prev_v * val < 0:
            a, b, fa = prev_g, g, prev_v
            for _ in range(200):                     # 이분법
                mid = math.sqrt(a * b)
                fm = _npv(mid, cash)
                if fa * fm <= 0:
                    b = mid
                else:
                    a, fa = mid, fm
                if abs(b - a) <= 1e-12 * max(1.0, a):
                    break
            root = math.sqrt(a * b)
            break
        prev_g, prev_v = g, val
    if root is None:
        return {"mwr_pct": None, "annual_pct": None, "basis": len(rows),
                "reason": "해 없음(손실이 원금을 넘었거나 흐름 부호가 단조)"}
    total = (root ** years - 1.0) * 100.0
    return {
        "mwr_pct": round(total, 4),
        "annual_pct": round((root - 1.0) * 100.0, 4),
        "basis": len(rows),
        "years": round(years, 4),
        "reason": "",
    }


# ---------------------------------------------------------------------------
# 종합
# ---------------------------------------------------------------------------
def compute_metrics(deposits, snapshots, current_equity_usd=None, today=None,
                    rate=1350.0, seed_usd=0.0, seed_krw=None, flow_timing="end"):
    """DCA 원금·순수익·수익률 3종을 한 번에 계산한다.

    deposits        : deposits 테이블 행 목록(dict)
    snapshots       : [{date, total_equity}] 일별 평가 스냅샷
    current_equity  : 지금 평가한 총자산(달러). 없으면 마지막 스냅샷을 쓴다.
    seed_usd        : 입금 기록 없이 원장 초기자본에만 있는 금액(달러)
    """
    rate = _num(rate, 0.0)
    if rate <= 0:
        rate = 1350.0
    flows = normalize_flows(deposits, rate=rate)
    seed = max(0.0, _num(seed_usd))
    if seed_krw is None:
        seed_krw = seed * rate
    seed_krw = _num(seed_krw)

    points = build_timeline(flows, snapshots, current_equity_usd, today,
                            seed_usd=seed, seed_krw=seed_krw, flow_timing=flow_timing)
    recorded_usd = sum(f["amount_usd"] for f in flows)
    recorded_krw = sum(f["amount_krw"] for f in flows)
    principal_usd = recorded_usd + seed
    principal_krw = recorded_krw + seed_krw

    equity_usd = _num(points[-1]["equity_usd"]) if points else _num(current_equity_usd)
    equity_krw = equity_usd * rate
    net_usd = equity_usd - principal_usd
    net_krw = equity_krw - principal_krw
    strategy_krw = net_usd * rate
    fx_krw = net_krw - strategy_krw

    if principal_usd > 1e-9:
        roi_pct = net_usd / principal_usd * 100.0
    else:
        roi_pct = None

    twr = time_weighted_return(points)
    mwr = money_weighted_return(flows, equity_usd,
                                as_of=(points[-1]["date"].isoformat() if points else None),
                                seed_usd=seed,
                                seed_date=(points[0]["date"].isoformat() if points else None))

    warnings = []
    if principal_usd <= 1e-9:
        warnings.append("누적 원금이 0입니다 — 수익률(ROI/TWR)을 계산할 수 없습니다.")
    if seed > 0.005:
        warnings.append(f"입금 기록 없이 원장에만 있는 초기자본 ${seed:,.2f}을 원금으로 포함했습니다.")
    if twr["twr_pct"] is None and len(points) < 2:
        warnings.append("평가 스냅샷이 1개뿐이라 TWR을 계산할 수 없습니다(하루 이상 쌓이면 계산됩니다).")
    if twr.get("mismatched_periods"):
        warnings.append(f"입금 기록과 평가 스냅샷 시각이 어긋난 구간 {twr['mismatched_periods']}개는 "
                        "TWR에서 제외했습니다(그날 입금 전에 스냅샷이 이미 저장돼 있으면 생기는 "
                        "정상적인 경우이고, 그 입금은 다음 구간에서 빼고 계산합니다).")

    series = [{
        "date": p["date"].isoformat(),
        "equity_usd": round(_num(p["equity_usd"]), 4),
        "equity_krw": int(round(_num(p["equity_usd"]) * rate)),
        "principal_usd": round(_num(p["principal_usd"]), 4),
        "principal_krw": int(round(_num(p["principal_krw"]))),
        "flow_usd": round(_num(p["flow_usd"]), 4),
        "flow_krw": int(round(_num(p["flow_krw"]))),
        "deposit_count": int(p.get("deposit_count") or 0),
    } for p in points]

    return {
        "as_of": points[-1]["date"].isoformat() if points else None,
        "rate": rate,
        "flow_timing": flow_timing,
        "deposit_count": len(flows),
        "first_deposit_date": flows[0]["date"].isoformat() if flows else None,
        "last_deposit_date": flows[-1]["date"].isoformat() if flows else None,
        "principal_usd": round(principal_usd, 4),
        "principal_krw": int(round(principal_krw)),
        "principal_recorded_usd": round(recorded_usd, 4),
        "principal_recorded_krw": int(round(recorded_krw)),
        "seed_usd": round(seed, 4),
        "seed_krw": int(round(seed_krw)),
        "total_assets_usd": round(equity_usd, 4),
        "total_assets_krw": int(round(equity_krw)),
        "net_profit_usd": round(net_usd, 4),
        "net_profit_krw": int(round(net_krw)),
        "strategy_profit_krw": int(round(strategy_krw)),
        "fx_effect_krw": int(round(fx_krw)),
        "roi_pct": None if roi_pct is None else round(roi_pct, 4),
        "twr_pct": twr["twr_pct"],
        "twr_periods": twr["periods"],
        "mwr_pct": mwr["mwr_pct"],
        "mwr_annual_pct": mwr["annual_pct"],
        "mwr_reason": mwr.get("reason") or "",
        "roi_gap_pct": (None if roi_pct is None or twr["twr_pct"] is None
                        else round(twr["twr_pct"] - roi_pct, 4)),
        "series": series,
        "subperiods": twr["subperiods"],
        "twr_mismatched": twr.get("mismatched_periods", 0),
        "warnings": warnings,
    }


def read_deposits(db, broker, limit):
    """브로커별 입금 목록 — 구버전 스키마(broker 컬럼 없음)도 읽는다.

    `deposits` 에 broker 컬럼이 없는 DB(예: 실운용 DB 원본)에서 broker 로 바로
    조회하면 OperationalError 가 난다. 컬럼이 생기기 전 기록은 PAPER 로 본다.
    """
    rows = db.get_deposits(limit=max(int(limit), 1) * 3)
    out = []
    for row in rows or []:
        try:
            row = row if isinstance(row, dict) else dict(row)
        except Exception:
            continue
        if str(row.get("broker") or "PAPER").upper() == broker:
            out.append(row)
    return out[:int(limit)]


def from_db(broker="PAPER", rate=None, current_equity_usd=None, today=None,
            limit=730, flow_timing="end"):
    """DB 에서 입금·스냅샷을 읽어 compute_metrics 를 돌린다(읽기 전용).

    실운용 DB 를 열기만 하고 쓰지 않는다. `QUANTBOT_DB` 로 임시 DB를 지정하면 그 DB를 읽는다.
    """
    import database as db

    broker = (broker or "PAPER").upper()
    rate = _num(rate, None)
    if rate is None or rate <= 0:
        rate = _num(db.get_setting("usd_krw_rate"), None) or db.DEFAULT_EXCHANGE_RATE

    deposits = read_deposits(db, broker, limit)
    snapshots = db.get_snapshots(limit=limit, broker=broker)
    flows = normalize_flows(deposits, rate=rate)
    recorded_usd = sum(f["amount_usd"] for f in flows)

    try:
        summary = db.get_portfolio_summary(broker, rate)
        initial = _num(summary.get("initial_capital_usd"))
        if current_equity_usd is None:
            current_equity_usd = _num(summary.get("total_equity_usd"), None)
    except Exception:
        initial = 0.0
    seed = max(0.0, initial - recorded_usd)

    result = compute_metrics(deposits, snapshots, current_equity_usd=current_equity_usd,
                             today=today, rate=rate, seed_usd=seed,
                             seed_krw=seed * rate, flow_timing=flow_timing)
    result["broker"] = broker
    result["weekly"] = weekly_deposit_status(deposits, today=today)
    return result
