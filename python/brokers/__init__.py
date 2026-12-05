"""브로커 팩토리."""

import database as db
from brokers.base import BrokerBase, BrokerError  # noqa: F401  (하위 호환 재export)
from brokers.kis_broker import KISBroker
from brokers.paper_broker import PaperBroker
from brokers.toss_broker import TossBroker

BROKER_LABELS = {
    "PAPER": "모의 시뮬레이터(내장)",
    "KIS": "한국투자증권 (KIS Open API)",
    "TOSS": "토스증권 (Toss Open API)",
}


def get_broker(name=None, **kwargs):
    """설정된 브로커를 생성한다. name 미지정 시 settings.broker_mode."""
    name = (name or db.get_setting("broker_mode", "PAPER") or "PAPER").upper()
    if name == "KIS":
        return KISBroker(**kwargs)
    if name == "TOSS":
        return TossBroker(**kwargs)
    return PaperBroker(**kwargs)


def current_broker_mode():
    return (db.get_setting("broker_mode", "PAPER") or "PAPER").upper()


__all__ = [
    "BrokerBase", "BrokerError", "PaperBroker", "KISBroker", "TossBroker",
    "get_broker", "current_broker_mode", "BROKER_LABELS",
]
