@echo off
chcp 65001 >nul
echo 미국주식 AI 퀀트 봇 v3.1 - 자체 점검을 시작합니다...
quant_bot.exe --selfcheck
echo.
if exist selfcheck.txt (
  type selfcheck.txt
) else (
  echo selfcheck.txt 가 만들어지지 않았습니다. quant_bot_crash.log 를 확인하세요.
)
echo.
pause
