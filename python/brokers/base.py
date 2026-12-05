"""브로커 공통 인터페이스."""


class BrokerError(Exception):
    """브로커 호출 실패(인증/주문/조회)."""

    def __init__(self, message, code=None, raw=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.raw = raw


class OrderUncertain(BrokerError):
    """주문이 서버에 도달했는지 알 수 없는 상태(타임아웃·5xx·응답 유실).

    이 상태에서는 **절대 재주문하지 않는다**. 같은 주문을 다시 보내면 중복 매수가
    될 수 있으므로, 엔진은 주문을 UNKNOWN 으로 기록하고 체결 조회로만 확정한다.
    """

    def __init__(self, message, code="UNKNOWN", raw=None):
        super().__init__(message, code=code, raw=raw)


class BrokerBase:
    name = "BASE"
    label = "공통"
    currency = "USD"
    #: 소수점 수량 주문 지원 여부
    supports_fractional = False
    #: 실제 주문이 외부로 나가는 브로커인지 (PAPER=False)
    is_external = False
    #: 봇 예산 상한을 강제하는지
    enforce_budget_cap = False

    # --- 인증 ---
    def authenticate(self):
        raise NotImplementedError

    def test_connection(self):
        """(성공여부, 사람이 읽는 메시지, 상세 dict)"""
        raise NotImplementedError

    # --- 조회 ---
    def get_balance(self):
        """{'cash_usd': float, 'buying_power_usd': float, 'raw': dict}"""
        raise NotImplementedError

    def get_positions(self):
        """[{'symbol','name','qty','avg_price','last_price','market_value','currency'}]"""
        raise NotImplementedError

    def get_price(self, symbol):
        raise NotImplementedError

    # --- 주문 ---
    def place_order(self, symbol, side, qty, price=None, order_type="LIMIT",
                    client_order_id=None, dry_run=True, apply_in_broker=True):
        """
        반환: {'ok': bool, 'order_id', 'client_order_id', 'status', 'filled_qty',
               'avg_fill_price', 'message', 'dry_run': bool, 'request': dict, 'raw': dict}
        apply_in_broker=False: 모의 브로커가 DB(포지션/현금/체결)를 직접 고치지 않고
        체결 결과만 돌려준다(엔진이 단일 경로로 반영하기 위함).
        """
        raise NotImplementedError

    def get_order_status(self, order_id):
        raise NotImplementedError

    def cancel_order(self, order_id, symbol=None, qty=None, exchange=None):
        """미체결 주문 취소(v1.7).

        반환: {'ok': bool, 'canceled_qty': float, 'status': 'CANCELED'|..., 'message': str, 'raw': dict}
        부분체결 후 잔량 취소도 같은 API로 처리한다(이미 체결된 수량은 건드리지 않는다).
        """
        raise NotImplementedError("이 브로커는 주문 취소를 지원하지 않습니다.")

    def find_order_by_client_id(self, client_order_id, symbol=None):
        """멱등키로 주문을 찾을 수 있는 브로커만 구현한다(불가능하면 None)."""
        return None

    def validate_order(self, symbol, side, qty, price=None, order_type="LIMIT"):
        """브로커 고유 제약(정수 수량/지정가 등). 문제 있으면 BrokerError 발생."""
        return True
