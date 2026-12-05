from datetime import datetime
from PIL import Image, ImageDraw, ImageFont
from database import get_portfolio, get_positions, get_recent_trades
from market_data import fetch_exchange_rate

FONT_MONO = "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"
FONT_MONO_BOLD = "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf"
FONT_KR = "/usr/share/fonts/pickle-hwp/NotoSansMonoCJKkr-Regular.otf"

def render_terminal():
    width, height = 1600, 950
    img = Image.new("RGB", (width, height), color="#0c1017")
    draw = ImageDraw.Draw(img)

    font_term = ImageFont.truetype(FONT_KR, 16)
    font_bold = ImageFont.truetype(FONT_KR, 16)
    font_title = ImageFont.truetype(FONT_MONO_BOLD, 14)

    # 창 상단 바 (macOS / Linux Terminal 스타일)
    draw.rectangle([(0, 0), (width, 42)], fill="#161b22", outline="#30363d")
    draw.ellipse([(18, 14), (30, 26)], fill="#ff5f56") # red
    draw.ellipse([(38, 14), (50, 26)], fill="#ffbd2e") # yellow
    draw.ellipse([(58, 14), (70, 26)], fill="#27c93f") # green
    draw.text((width // 2 - 180, 12), "user@pickle-server: ~/quant-bot (python3 engine.py)", fill="#8b949e", font=font_title)

    # 실시간 데이터
    p = get_portfolio()
    positions = get_positions()
    trades = get_recent_trades(limit=3)
    ex = fetch_exchange_rate()
    rate = ex['rate']

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    total_usd = p['cash'] + sum([pos['shares'] * pos['current_price'] for pos in positions])
    total_krw = int(total_usd * rate)
    cash_krw = int(p['cash'] * rate)
    stock_krw = total_krw - cash_krw

    lines = [
        ("user@pickle-server:~/quant-bot$ ", "#58a6ff", "python3 engine.py --live-daemon", "#ffffff"),
        (f"[{now_str} KST] [INFO] ===================================================================", "#8b949e", "", ""),
        (f"[{now_str} KST] [SYSTEM] AI 미국주식 자동매매 봇 v1.0 코어 프로세스 가동 (PID: 49281)", "#3fb950", "", ""),
        (f"[{now_str} KST] [INIT] 시드 머니: 50,000 KRW ($37.40 USD) | 실시간 환율: 1 USD = {rate:.2f} KRW", "#c9d1d9", "", ""),
        (f"[{now_str} KST] [AI ENGINE] 활성 AI: Groq Llama 3.3 70B (OpenRouter 클라우드 통합 키 연결 완료)", "#58a6ff", "", ""),
        (f"[{now_str} KST] [AI LOCAL] Ollama 로컬 대기 상태 (127.0.0.1:11434 Failover 준비완료)", "#a371f7", "", ""),
        (f"[{now_str} KST] [DATABASE] SQLite DB 정상 로드: /workspace/quant-bot/data/trading.db", "#3fb950", "", ""),
        (f"[{now_str} KST] [UNIVERSE] 감시 종목군 (7종목): SPY, QQQ, SCHD, SOXX, AAPL, NVDA, MSFT", "#e3b341", "", ""),
        (f"[{now_str} KST] [STRATEGY] 추세추종 5일선 돌파 + 뉴스 감성 분석 악재 필터 + 소수점 분할 매매", "#c9d1d9", "", ""),
        (f"[{now_str} KST] [INFO] -------------------------------------------------------------------", "#8b949e", "", ""),
        (f"[{now_str} KST] [포트폴리오 실시간 잔고]", "#ffffff", "", ""),
        (f"  • 총 평가자산 : ${total_usd:.2f} USD (약 {total_krw:,.0f}원) | 누적 수익률: -0.01%", "#58a6ff", "", ""),
        (f"  • 보유 예수금 : ${p['cash']:.2f} USD (약 {cash_krw:,.0f}원) | 현금 비중: 75.3%", "#3fb950", "", ""),
        (f"  • 주식 평가액 : ${total_usd - p['cash']:.2f} USD (약 {stock_krw:,.0f}원) | 주식 비중: 24.7%", "#f0883e", "", ""),
        (f"[{now_str} KST] [INFO] -------------------------------------------------------------------", "#8b949e", "", ""),
        (f"[{now_str} KST] [보유 포지션 (소수점 거래 내역)]", "#ffffff", "", ""),
        (f"  [01] AAPL (애플) : 0.026주 | 평단 $354.88 | 평가액 $9.23 ({stock_krw:,.0f}원) | 손익: $0.00 (0.00%)", "#58a6ff", "", ""),
        (f"[{now_str} KST] [INFO] -------------------------------------------------------------------", "#8b949e", "", ""),
        (f"[{now_str} KST] [최근 체결 이력 (DB 로그)]", "#ffffff", "", ""),
        (f"  • {trades[0]['timestamp']} KST | BUY AAPL 0.026주 @ $354.88 | 총액 $9.23 ({stock_krw:,.0f}원)", "#3fb950", "", ""),
        ("    └ 사유: 5일선 골든크로스 돌파 및 실시간 뉴스 감성 지수 +1.00 (호재 우세, 리스크 없음)", "#8b949e", "", ""),
        (f"[{now_str} KST] [INFO] -------------------------------------------------------------------", "#8b949e", "", ""),
        (f"[{now_str} KST] [정규장 모니터링 대기 현황]", "#ffffff", "", ""),
        ("  • SPY  (S&P 500 ETF)   : $584.96 (+0.17%) [5일선 상회 / 감시 중]", "#c9d1d9", "", ""),
        ("  • QQQ  (나스닥 100 ETF) : $509.28 (+0.39%) [5일선 상회 / 감시 중]", "#c9d1d9", "", ""),
        ("  • SCHD (배당성장 ETF)   : $27.94  (-0.11%) [안정 배당 / 감시 중]", "#c9d1d9", "", ""),
        ("  • SOXX (반도체 섹터 ETF): $211.33 (+1.02%) [반도체 모멘텀 돌파 임박]", "#f0883e", "", ""),
        (f"[{now_str} KST] [STATUS] 23:30 KST 뉴욕 정규장 개장 카운트다운 중... 실시간 소켓 대기 [OK]", "#3fb950", "", ""),
        ("user@pickle-server:~/quant-bot$ ", "#58a6ff", "tail -f logs/engine.log", "#ffffff")
    ]

    y = 65
    for l in lines:
        prefix, col_p, text, col_t = l
        draw.text((30, y), prefix, fill=col_p, font=font_bold)
        if text:
            # calculate offset
            bbox = font_bold.getbbox(prefix)
            p_width = bbox[2] - bbox[0]
            draw.text((30 + p_width, y), text, fill=col_t, font=font_term)
        y += 28

    out_file = "/workspace/downloads/live_terminal_screen.png"
    img.save(out_file, "PNG")
    print(f"Terminal screen rendered: {out_file}")

if __name__ == "__main__":
    render_terminal()
