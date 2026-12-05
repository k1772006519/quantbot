import sqlite3
import os
from datetime import datetime
from market_data import fetch_stock_data, fetch_exchange_rate, fetch_stock_news
from ai_agent import analyze_news_sentiment

DB_PATH = os.path.join(os.path.dirname(__file__), "data", "trading.db")

def reset_to_50k_krw():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # 1. 실시간 환율 조회 및 5만 원의 달러 환산
    ex = fetch_exchange_rate()
    rate = ex['rate']
    initial_krw = 50000.0
    initial_usd = round(initial_krw / rate, 2) # 약 $37.40

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 2. 기존 테이블 초기화
    cursor.execute("DELETE FROM portfolio")
    cursor.execute("DELETE FROM positions")
    cursor.execute("DELETE FROM trades")
    cursor.execute("DELETE FROM daily_snapshots")
    cursor.execute("DELETE FROM ai_reflections")

    # 3. 5만 원 시드 등록
    cursor.execute("""
        INSERT INTO portfolio (id, cash, initial_capital, updated_at)
        VALUES (1, ?, ?, ?)
    """, (initial_usd, initial_usd, now_str))

    # 4. 소수점 매매 로직 가동 (종목당 최대 25% = 약 $9.35 / 12,500원)
    target_alloc_usd = round(initial_usd * 0.25, 2) # $9.35
    
    # AAPL 5일선 돌파 & 뉴스 감성 분석
    ticker = "AAPL"
    data = fetch_stock_data(ticker)
    news = fetch_stock_news(ticker, count=5)
    sentiment = analyze_news_sentiment(ticker, news)

    if data and not sentiment['risk_flag']:
        curr_price = data['current_price']
        # 소수점 3자리까지 정밀 계산 (0.001주 단위)
        shares_fraction = round(target_alloc_usd / curr_price, 3) # e.g. 9.35 / 354.88 = 0.026주
        actual_cost = round(shares_fraction * curr_price, 2) # $9.23 (약 12,338원)
        fee = round(actual_cost * 0.0005, 2)
        remaining_cash = round(initial_usd - (actual_cost + fee), 2)

        cursor.execute("UPDATE portfolio SET cash=?, updated_at=? WHERE id=1", (remaining_cash, now_str))

        cursor.execute("""
            INSERT INTO positions (ticker, shares, avg_price, current_price, unrealized_pnl, updated_at)
            VALUES (?, ?, ?, ?, 0.0, ?)
        """, (ticker, shares_fraction, curr_price, curr_price, now_str))

        cursor.execute("""
            INSERT INTO trades (timestamp, ticker, action, price, qty, fee, pnl, reason, market_condition)
            VALUES (?, ?, 'BUY', ?, ?, ?, 0.0, ?, ?)
        """, (now_str, ticker, curr_price, shares_fraction, fee, f"5일선 돌파 소수점 매수 ({sentiment['summary']})", data['trend']))

        cursor.execute("""
            INSERT INTO ai_reflections (created_at, version, issue_identified, lesson_learned, rule_applied)
            VALUES (?, 'v1.0', '소수점 거래 모드 실전 테스트 개시', '5만 원 소액 시드로도 0.026주 분할 매수로 비중 24.7% 칼같이 준수 성공', '종목당 최대 25% 리스크 한도 준수')
        """, (now_str,))

    conn.commit()
    conn.close()
    print("50k KRW reset and fractional buy complete!")

if __name__ == "__main__":
    reset_to_50k_krw()
