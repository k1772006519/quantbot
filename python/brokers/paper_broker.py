"""내장 모의 시뮬레이터 브로커 (SQLite 기반, 외부 주문 없음)."""

import uuid

import database as db
import market_data
from brokers.base import BrokerBase, BrokerError

PAPER_FEE_RATE = 0.0005  # 모의 수수료 0.05%


class PaperBroker(BrokerBase):
    name = "PAPER"
    label = "모의 시뮬레이터(내장)"
    currency = "USD"
    supports_fractional = True
    is_external = False
    enforce_budget_cap = False

    def __init__(self, budget_cap_usd=None):
        if budget_cap_usd is None:
            budget_cap_usd = db.get_float_setting("bot_budget_usd", db.DEFAULT_BOT_BUDGET_USD)
        self.budget_cap_usd = float(budget_cap_usd)
        db.init_db()
        db.ensure_ledger("PAPER", self.budget_cap_usd)

    # --- 인증/조회 ---
    def authenticate(self):
        return True

    def test_connection(self):
        summary = db.get_portfolio_summary("PAPER")
        msg = (
            f"내장 시뮬레이터 정상 · 예수금 ${summary['cash_usd']:,.2f} · "
            f"보유 {summary['position_count']}종목 · 총자산 ${summary['total_equity_usd']:,.2f}"
        )
        return True, msg, summary

    def get_balance(self):
        summary = db.get_portfolio_summary("PAPER")
        return {
            "cash_usd": summary["cash_usd"],
            "buying_power_usd": summary["cash_usd"],
            "total_equity_usd": summary["total_equity_usd"],
            "raw": summary,
        }

    def get_positions(self):
        return [
            {
                "symbol": p["ticker"],
                "name": p["ticker"],
                "qty": p["shares"],
                "avg_price": p["avg_price"],
                "last_price": p["current_price"],
                "market_value": round(p["shares"] * p["current_price"], 4),
                "currency": "USD",
            }
            for p in db.get_positions(broker="PAPER", source="BOT")
        ]

    def get_price(self, symbol):
        data = market_data.fetch_stock_data(symbol)
        if not data:
            raise BrokerError(f"{symbol} 현재가를 가져오지 못했습니다.")
        return float(data["current_price"])

    # --- 주문 ---
    def validate_order(self, symbol, side, qty, price=None, order_type="LIMIT"):
        if side not in ("BUY", "SELL"):
            raise BrokerError("주문 구분은 BUY 또는 SELL 이어야 합니다.")
        try:
            qty_f = float(qty)
        except (TypeError, ValueError):
            raise BrokerError("주문 수량이 숫자가 아닙니다.")
        if qty_f <= 0:
            raise BrokerError("주문 수량은 0보다 커야 합니다.")
        if price is not None:
            try:
                price_f = float(price)
            except (TypeError, ValueError):
                raise BrokerError("주문 가격이 숫자가 아닙니다.")
            if price_f <= 0:
                raise BrokerError("주문 가격은 0보다 커야 합니다.")
        return True

    def place_order(self, symbol, side, qty, price=None, order_type="LIMIT",
                    client_order_id=None, dry_run=True, apply_in_broker=True):
        qty = float(qty)
        self.validate_order(symbol, side, qty, price, order_type)
        client_order_id = client_order_id or f"paper-{uuid.uuid4().hex[:12]}"

        if price is None:
            price = self.get_price(symbol)
        price = float(price)
        amount = round(qty * price, 4)
        fee = round(amount * PAPER_FEE_RATE, 4)
        request = {
            "broker": "PAPER", "symbol": symbol, "side": side, "qty": qty,
            "price": price, "order_type": order_type, "client_order_id": client_order_id,
        }

        if dry_run:
            return {
                "ok": True, "order_id": None, "client_order_id": client_order_id,
                "status": "DRY_RUN", "filled_qty": qty, "avg_fill_price": price,
                "message": f"[드라이런] {side} {symbol} {qty}주 @ ${price:,.2f} (예상 ${amount:,.2f})",
                "dry_run": True, "request": request, "raw": {},
            }

        ledger = db.get_ledger("PAPER")
        cash = float(ledger["cash_usd"])

        if side == "BUY":
            if amount + fee > cash + 1e-9:
                raise BrokerError(
                    f"예수금 부족: 필요 ${amount + fee:,.2f} / 보유 ${cash:,.2f}"
                )
            if apply_in_broker:
                positions = {p["ticker"]: p for p in db.get_positions(broker="PAPER")}
                prev = positions.get(symbol)
                if prev:
                    new_shares = prev["shares"] + qty
                    new_avg = (prev["shares"] * prev["avg_price"] + amount) / new_shares
                else:
                    new_shares, new_avg = qty, price
                db.upsert_position("PAPER", symbol, new_shares, new_avg, price)
                db.update_cash("PAPER", cash - amount - fee)
                db.add_trade(
                    "PAPER", symbol, "BUY", price, qty, fee=fee, pnl=0.0,
                    reason="모의 시뮬레이터 체결", order_id=client_order_id,
                    status="FILLED", amount_usd=amount,
                )
            return {
                "ok": True, "order_id": client_order_id, "client_order_id": client_order_id,
                "status": "FILLED", "filled_qty": qty, "avg_fill_price": price,
                "message": f"모의 매수 체결 {symbol} {qty}주 @ ${price:,.2f}",
                "dry_run": False, "request": request, "raw": {},
            }

        # SELL — 봇이 보유한 물량만 매도한다.
        positions = {p["ticker"]: p for p in db.get_positions(broker="PAPER")}
        prev = positions.get(symbol)
        if not prev:
            raise BrokerError(f"{symbol} 봇 보유 물량이 없어 매도할 수 없습니다.")
        if qty > prev["shares"] + 1e-9:
            raise BrokerError(
                f"매도 수량 초과: 봇 보유 {prev['shares']:.6f}주 / 요청 {qty:.6f}주"
            )
        realized = round((price - prev["avg_price"]) * qty, 4)
        if apply_in_broker:
            remaining = db.clean_float(prev["shares"] - qty, 6)
            if remaining <= 1e-6:
                db.delete_position("PAPER", symbol)
            else:
                db.upsert_position("PAPER", symbol, remaining, prev["avg_price"], price)
            db.update_cash("PAPER", cash + amount - fee)
            db.add_trade(
                "PAPER", symbol, "SELL", price, qty, fee=fee, pnl=realized,
                reason="모의 시뮬레이터 체결", order_id=client_order_id,
                status="FILLED", amount_usd=amount,
            )
        return {
            "ok": True, "order_id": client_order_id, "client_order_id": client_order_id,
            "status": "FILLED", "filled_qty": qty, "avg_fill_price": price,
            "message": f"모의 매도 체결 {symbol} {qty}주 @ ${price:,.2f} (실현손익 ${realized:+,.2f})",
            "dry_run": False, "request": request, "raw": {},
        }

    def get_order_status(self, order_id, symbol=None):
        """모의 브로커는 주문이 즉시 체결되지만, 시그니처는 외부 브로커와 동일하게 유지한다."""
        for t in db.get_trades(limit=200, broker="PAPER"):
            if t.get("order_id") == order_id:
                return {
                    "status": "FILLED" if t["status"] == "FILLED" else t["status"],
                    "filled_qty": t["qty"],
                    "avg_fill_price": t["price"],
                    "raw": t,
                }
        return {"status": "UNKNOWN", "filled_qty": 0.0, "avg_fill_price": None, "raw": {}}

    def cancel_order(self, order_id, symbol=None, qty=None, exchange=None):
        """모의 브로커 취소 — 실제 주문이 없으므로 주문 기록만 CANCELED 로 정리한다.

        모의 모드는 주문이 즉시 체결되기 때문에 미체결 주문이 남지 않는다.
        이미 체결된 주문을 취소하면 체결을 되돌리지 않고 거절한다(현금·포지션 불변).
        """
        for row in db.get_orders(limit=200, broker="PAPER"):
            if str(row.get("order_id")) != str(order_id):
                continue
            status = (row.get("status") or "").upper()
            if status == "FILLED":
                raise BrokerError("이미 체결된 주문은 취소할 수 없습니다(모의 모드).")
            db.update_order(row["id"], status="CANCELED", message="모의 브로커 주문 취소")
            return {"ok": True, "uncertain": False, "status": "CANCELED",
                    "canceled_qty": float(qty or row.get("qty") or 0.0),
                    "message": f"모의 주문 {order_id} 취소", "raw": {}}
        return {"ok": False, "uncertain": False, "status": "NOT_FOUND",
                "canceled_qty": 0.0, "message": f"모의 주문 {order_id} 를 찾지 못했습니다.",
                "raw": {}}
