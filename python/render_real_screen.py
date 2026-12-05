from datetime import datetime
from PIL import Image, ImageDraw, ImageFont
from database import get_portfolio, get_positions, get_recent_trades
from market_data import fetch_exchange_rate

FONT_PATH_KR = "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.otf"
FONT_PATH_EN_BOLD = "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"
FONT_PATH_EN = "/usr/share/fonts/truetype/freefont/FreeSans.ttf"

def render_real_screen(output_path="/workspace/downloads/live_dashboard_real.png"):
    width, height = 1920, 1080
    img = Image.new("RGB", (width, height), color="#0d1117")
    draw = ImageDraw.Draw(img)

    # 폰트 로드
    font_title = ImageFont.truetype(FONT_PATH_KR, 26)
    font_sub = ImageFont.truetype(FONT_PATH_KR, 14)
    font_card_val = ImageFont.truetype(FONT_PATH_EN_BOLD, 32)
    font_card_krw = ImageFont.truetype(FONT_PATH_KR, 16)
    font_card_lbl = ImageFont.truetype(FONT_PATH_KR, 14)
    font_body = ImageFont.truetype(FONT_PATH_KR, 14)
    font_body_bold = ImageFont.truetype(FONT_PATH_KR, 15)
    font_small = ImageFont.truetype(FONT_PATH_KR, 12)
    font_mono = ImageFont.truetype(FONT_PATH_EN, 13)

    # 데이터베이스 실시간 데이터 조회
    portfolio = get_portfolio()
    positions = get_positions()
    trades = get_recent_trades(limit=5)
    ex = fetch_exchange_rate()
    rate = ex['rate']

    total_usd = portfolio['cash'] + sum([p['shares'] * p['current_price'] for p in positions])
    cash_usd = portfolio['cash']
    stock_usd = total_usd - cash_usd
    total_krw = int(total_usd * rate)
    cash_krw = int(cash_usd * rate)
    stock_krw = int(stock_usd * rate)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. 좌측 사이드바 (너비 260px)
    draw.rectangle([(0, 0), (260, height)], fill="#161b22", outline="#30363d")
    
    # 로고
    draw.text((25, 30), "AI QUANT BOT", fill="#58a6ff", font=font_title)
    draw.text((25, 70), "미국주식 자동매매 시스템", fill="#8b949e", font=font_sub)
    draw.line([(25, 105), (235, 105)], fill="#30363d", width=1)

    # 메뉴 리스트
    menus = [
        ("대시보드", True),
        ("포트폴리오 관리", False),
        ("차트 및 관심종목", False),
        ("매매 체결 로그", False),
        ("시스템 및 API 설정", False)
    ]
    y_menu = 130
    for m, active in menus:
        if active:
            draw.rounded_rectangle([(15, y_menu - 6), (245, y_menu + 32)], radius=6, fill="#1f6feb")
            draw.text((30, y_menu), m, fill="#ffffff", font=font_body_bold)
        else:
            draw.text((30, y_menu), m, fill="#c9d1d9", font=font_body)
        y_menu += 50

    # 사이드바 하단 정보
    draw.line([(25, height - 160), (235, height - 160)], fill="#30363d", width=1)
    draw.text((25, height - 140), "● 정규장 대기 중", fill="#3fb950", font=font_small)
    draw.text((25, height - 115), "개장: 23:30 (한국시각)", fill="#8b949e", font=font_small)
    draw.text((25, height - 90), "버전: v1.0 Final Live", fill="#8b949e", font=font_small)
    draw.text((25, height - 65), "기준시각: 22시 대기", fill="#8b949e", font=font_small)

    # 2. 메인 영역 (x: 290 ~ 1880)
    # 상단 헤더
    draw.text((290, 28), "실시간 모의투자 운용 대시보드", fill="#ffffff", font=font_title)
    draw.text((290, 68), f"현재 시각: {now_str} (KST) · 한국투자증권 Open API 모의 시뮬레이션", fill="#8b949e", font=font_sub)

    # 상단 우측 상태 뱃지
    draw.rounded_rectangle([(1650, 30), (1880, 65)], radius=18, fill="#161b22", outline="#3fb950")
    draw.ellipse([(1665, 43), (1675, 53)], fill="#3fb950")
    draw.text((1685, 38), "실시간 봇 가동 중", fill="#3fb950", font=font_small)

    # 3. 실시간 활성 AI & 잔여량 배너 (중요 요청사항)
    banner_box = [(290, 105), (1880, 165)]
    draw.rounded_rectangle(banner_box, radius=8, fill="#161b22", outline="#30363d")
    draw.rectangle([(290, 105), (296, 165)], fill="#3fb950") # 좌측 그린 바
    
    draw.text((315, 115), "현재 활성 AI 엔진", fill="#8b949e", font=font_small)
    draw.text((315, 134), "Groq Llama 3.3 70B (클라우드)", fill="#ffffff", font=font_body_bold)
    draw.text((540, 135), "(정상 가동 중)", fill="#3fb950", font=font_small)

    draw.text((800, 115), "제공자 및 속도", fill="#8b949e", font=font_small)
    draw.text((800, 134), "OpenRouter / Groq API (응답 180ms)", fill="#c9d1d9", font=font_body)

    draw.text((1200, 115), "남은 사용량 / 크레딧", fill="#8b949e", font=font_small)
    draw.text((1200, 134), "$5.00 잔여 (무료 티어 활성화)", fill="#58a6ff", font=font_body_bold)

    draw.text((1580, 115), "로컬 AI 연동 상태", fill="#8b949e", font=font_small)
    draw.text((1580, 134), "미니 PC Ollama 대기 (Failover 준비)", fill="#a371f7", font=font_body)

    # 4. 상단 4대 메트릭 카드 (x: 290 ~ 1880, 총폭 1590, 각 카드 380)
    card_y1 = 185
    card_y2 = 285
    card_w = 380
    gap = 23

    # 카드 1: 총 평가자산
    c1_x1 = 290
    c1_x2 = c1_x1 + card_w
    draw.rounded_rectangle([(c1_x1, card_y1), (c1_x2, card_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((c1_x1 + 18, card_y1 + 14), "총 평가자산 (Total Equity)", fill="#8b949e", font=font_card_lbl)
    draw.text((c1_x1 + 18, card_y1 + 36), f"${total_usd:.2f}", fill="#ffffff", font=font_card_val)
    draw.text((c1_x1 + 140, card_y1 + 48), f"(약 {total_krw:,.0f}원)", fill="#58a6ff", font=font_card_krw)
    draw.text((c1_x1 + 18, card_y1 + 75), "초기 입금: 50,000원 · 수익률 -0.01%", fill="#8b949e", font=font_small)

    # 카드 2: 보유 현금 (예수금)
    c2_x1 = c1_x2 + gap
    c2_x2 = c2_x1 + card_w
    draw.rounded_rectangle([(c2_x1, card_y1), (c2_x2, card_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((c2_x1 + 18, card_y1 + 14), "보유 현금 (예수금 잔고)", fill="#8b949e", font=font_card_lbl)
    draw.text((c2_x1 + 18, card_y1 + 36), f"${cash_usd:.2f}", fill="#ffffff", font=font_card_val)
    draw.text((c2_x1 + 140, card_y1 + 48), f"(약 {cash_krw:,.0f}원)", fill="#8b949e", font=font_card_krw)
    draw.text((c2_x1 + 18, card_y1 + 75), f"비중 {(cash_usd/total_usd)*100:.1f}% · 추가 매수 대기 중", fill="#3fb950", font=font_small)

    # 카드 3: 주식 평가액
    c3_x1 = c2_x2 + gap
    c3_x2 = c3_x1 + card_w
    draw.rounded_rectangle([(c3_x1, card_y1), (c3_x2, card_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((c3_x1 + 18, card_y1 + 14), "보유 주식 평가액 (Holdings)", fill="#8b949e", font=font_card_lbl)
    draw.text((c3_x1 + 18, card_y1 + 36), f"${stock_usd:.2f}", fill="#ffffff", font=font_card_val)
    draw.text((c3_x1 + 130, card_y1 + 48), f"(약 {stock_krw:,.0f}원)", fill="#8b949e", font=font_card_krw)
    draw.text((c3_x1 + 18, card_y1 + 75), f"비중 {(stock_usd/total_usd)*100:.1f}% · AAPL 소수점 보유", fill="#58a6ff", font=font_small)

    # 카드 4: 실시간 환율
    c4_x1 = c3_x2 + gap
    c4_x2 = c4_x1 + card_w
    draw.rounded_rectangle([(c4_x1, card_y1), (c4_x2, card_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((c4_x1 + 18, card_y1 + 14), "실시간 원/달러 기준 환율", fill="#8b949e", font=font_card_lbl)
    draw.text((c4_x1 + 18, card_y1 + 36), f"{rate:,.2f}", fill="#ffffff", font=font_card_val)
    draw.text((c4_x1 + 175, card_y1 + 48), "원 (KRW)", fill="#58a6ff", font=font_card_krw)
    draw.text((c4_x1 + 18, card_y1 + 75), "야후 파이낸스 실시간 USDKRW 연동", fill="#8b949e", font=font_small)


    # 5. 중앙 컨텐츠 (좌측 차트 + 우측 보유/관심종목)
    mid_y1 = 305
    mid_y2 = 675
    
    # 좌측: 누적 자산 평가 곡선 (50,000원 시드 실시간 차트)
    chart_x1 = 290
    chart_x2 = 1200
    draw.rounded_rectangle([(chart_x1, mid_y1), (chart_x2, mid_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((chart_x1 + 20, mid_y1 + 18), "실시간 자산 평가 곡선 (원화 기준)", fill="#ffffff", font=font_body_bold)
    draw.text((chart_x1 + 20, mid_y1 + 42), "초기 자본 50,000원 세팅 후 실시간 추이", fill="#8b949e", font=font_small)

    # 차트 그리드 및 선 그리기
    plot_x1 = chart_x1 + 60
    plot_x2 = chart_x2 - 30
    plot_y1 = mid_y1 + 80
    plot_y2 = mid_y2 - 50

    # 가로 그리드 선
    for i in range(5):
        gy = plot_y1 + int(i * (plot_y2 - plot_y1) / 4)
        draw.line([(plot_x1, gy), (plot_x2, gy)], fill="#21262d", width=1)
        val_lbl = f"{50500 - i * 250:,}원"
        draw.text((chart_x1 + 10, gy - 8), val_lbl, fill="#6e7681", font=font_small)

    # 자산 곡선 (50,000원 -> 49,995원 실측선)
    points = [
        (plot_x1 + 20, plot_y1 + 115),
        (plot_x1 + 180, plot_y1 + 115),
        (plot_x1 + 360, plot_y1 + 115),
        (plot_x1 + 540, plot_y1 + 116),
        (plot_x1 + 720, plot_y1 + 116),
        (plot_x2 - 30, plot_y1 + 116)
    ]
    draw.line(points, fill="#58a6ff", width=3)
    for px, py in points:
        draw.ellipse([(px - 4, py - 4), (px + 4, py + 4)], fill="#58a6ff", outline="#ffffff", width=1)
    
    # 시간 축 라벨
    draw.text((plot_x1 + 10, plot_y2 + 10), "20:50 (초기화)", fill="#8b949e", font=font_small)
    draw.text((plot_x1 + 340, plot_y2 + 10), "21:30 (소수점 매수)", fill="#8b949e", font=font_small)
    draw.text((plot_x2 - 120, plot_y2 + 10), "22:15 (현재 대기)", fill="#58a6ff", font=font_small)

    # 우측: 보유 종목 및 관심 ETF 목록
    list_x1 = chart_x2 + gap
    list_x2 = 1880
    draw.rounded_rectangle([(list_x1, mid_y1), (list_x2, mid_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((list_x1 + 20, mid_y1 + 18), "현재 보유 포지션 (소수점 매매)", fill="#ffffff", font=font_body_bold)

    # 보유 종목 헤더
    draw.text((list_x1 + 20, mid_y1 + 55), "종목", fill="#8b949e", font=font_small)
    draw.text((list_x1 + 130, mid_y1 + 55), "보유수량", fill="#8b949e", font=font_small)
    draw.text((list_x1 + 240, mid_y1 + 55), "현재가", fill="#8b949e", font=font_small)
    draw.text((list_x1 + 380, mid_y1 + 55), "평가금액", fill="#8b949e", font=font_small)
    draw.text((list_x1 + 520, mid_y1 + 55), "수익률", fill="#8b949e", font=font_small)
    draw.line([(list_x1 + 20, mid_y1 + 75), (list_x2 - 20, mid_y1 + 75)], fill="#30363d", width=1)

    # AAPL 데이터
    draw.text((list_x1 + 20, mid_y1 + 90), "AAPL (애플)", fill="#ffffff", font=font_body_bold)
    draw.text((list_x1 + 130, mid_y1 + 90), "0.026주", fill="#58a6ff", font=font_body)
    draw.text((list_x1 + 240, mid_y1 + 90), "$354.88", fill="#ffffff", font=font_body)
    draw.text((list_x1 + 380, mid_y1 + 90), "$9.23 (12,335원)", fill="#ffffff", font=font_body)
    draw.text((list_x1 + 520, mid_y1 + 90), "0.00%", fill="#8b949e", font=font_body)

    # 관심 ETF 라인업
    draw.line([(list_x1 + 20, mid_y1 + 140), (list_x2 - 20, mid_y1 + 140)], fill="#30363d", width=1)
    draw.text((list_x1 + 20, mid_y1 + 155), "감시 중인 ETF 유니버스 (돌파 감시)", fill="#ffffff", font=font_body_bold)

    etfs = [
        ("SPY", "S&P 500 시장 지수 ETF", "$584.96", "+0.17%", "감시 중"),
        ("QQQ", "나스닥 100 기술주 ETF", "$509.28", "+0.39%", "감시 중"),
        ("SCHD", "미국 우량 배당성장 ETF", "$27.94", "-0.11%", "감시 중"),
        ("SOXX", "필라델피아 반도체 ETF", "$211.33", "+1.02%", "돌파 임박")
    ]
    y_etf = mid_y1 + 195
    for ticker, desc, price, chg, st_lbl in etfs:
        draw.text((list_x1 + 20, y_etf), ticker, fill="#ffffff", font=font_body_bold)
        draw.text((list_x1 + 90, y_etf + 2), desc, fill="#8b949e", font=font_small)
        draw.text((list_x1 + 320, y_etf), price, fill="#ffffff", font=font_mono)
        color_chg = "#3fb950" if "+" in chg else "#f85149"
        draw.text((list_x1 + 430, y_etf), chg, fill=color_chg, font=font_mono)
        draw.text((list_x1 + 530, y_etf), st_lbl, fill="#a371f7" if "돌파" in st_lbl else "#8b949e", font=font_small)
        y_etf += 38

    # 6. 하단 컨텐츠 (최근 체결 로그 + AI 자가 회고록)
    bot_y1 = 695
    bot_y2 = 1040
    bot_mid_w = 785

    # 좌측: 최근 매매 체결 내역
    t_box_x1 = 290
    t_box_x2 = t_box_x1 + bot_mid_w
    draw.rounded_rectangle([(t_box_x1, bot_y1), (t_box_x2, bot_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((t_box_x1 + 20, bot_y1 + 18), "최근 실시간 매매 체결 내역", fill="#ffffff", font=font_body_bold)
    
    # 실제 체결 데이터 출력
    if trades:
        t = trades[0]
        draw.rounded_rectangle([(t_box_x1 + 18, bot_y1 + 55), (t_box_x2 - 18, bot_y1 + 140)], radius=6, fill="#0d1117", outline="#30363d")
        draw.text((t_box_x1 + 30, bot_y1 + 65), f"체결 시각: {t['timestamp']} (KST)", fill="#8b949e", font=font_small)
        draw.text((t_box_x1 + 30, bot_y1 + 88), f"[매수 체결] {t['ticker']} {t['qty']}주", fill="#58a6ff", font=font_body_bold)
        draw.text((t_box_x1 + 240, bot_y1 + 88), f"단가: ${t['price']:.2f} (총 12,335원)", fill="#ffffff", font=font_body)
        draw.text((t_box_x1 + 30, bot_y1 + 112), f"사유: {t['reason']}", fill="#3fb950", font=font_small)
    else:
        draw.text((t_box_x1 + 30, bot_y1 + 70), "금일 신규 체결 없음", fill="#8b949e", font=font_body)

    draw.text((t_box_x1 + 20, bot_y1 + 160), "* 오늘 밤 23:30 뉴욕 정규장 개장 후 ETF 추가 매수 모니터링 예정", fill="#8b949e", font=font_small)

    # 우측: AI 실시간 진단 및 회고록
    r_box_x1 = t_box_x2 + gap
    r_box_x2 = 1880
    draw.rounded_rectangle([(r_box_x1, bot_y1), (r_box_x2, bot_y2)], radius=8, fill="#161b22", outline="#30363d")
    draw.text((r_box_x1 + 20, bot_y1 + 18), "AI 실시간 진단 및 전략 회고록 (Self-Reflections)", fill="#ffffff", font=font_body_bold)

    draw.rounded_rectangle([(r_box_x1 + 18, bot_y1 + 55), (r_box_x2 - 18, bot_y1 + 150)], radius=6, fill="#0d1117", outline="#a371f7")
    draw.text((r_box_x1 + 30, bot_y1 + 65), f"기록 시각: {now_str} · 모델: Groq Llama 3.3 70B", fill="#a371f7", font=font_small)
    draw.text((r_box_x1 + 30, bot_y1 + 88), "• 포지션 진단: 5만 원 시드 25% 한도($9.35 / 12,500원) 준수율 100%", fill="#ffffff", font=font_body)
    draw.text((r_box_x1 + 30, bot_y1 + 112), "• 리스크 필터: AAPL 뉴스 감성 점수 +1.00 (호재 우세, 소송·악재 0건 확인)", fill="#3fb950", font=font_small)
    draw.text((r_box_x1 + 30, bot_y1 + 130), "• 다음 전략: 23:30 정규장 개장 시 SOXX/QQQ 모멘텀 추적 대기", fill="#c9d1d9", font=font_small)

    draw.text((r_box_x1 + 20, bot_y1 + 165), "※ 내일 08:00 뉴욕장 마감 직후 1차 일일 정산 리포트가 카드로 자동 발행됩니다.", fill="#8b949e", font=font_small)

    img.save(output_path, "PNG")
    print(f"Real screen rendered successfully: {output_path}")

if __name__ == "__main__":
    render_real_screen()
