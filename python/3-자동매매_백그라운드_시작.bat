@echo off
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
setlocal EnableExtensions
rem =====================================================================
rem  AI 미국주식 퀀트 봇 - 백그라운드 자동매매 (v2.5)
rem  v2.2 수정: 지연 확장(!) 제거, 감시 주기 입력이 비어도 오류 없이 기본값 사용.
rem =====================================================================
pushd "%~dp0" 2>nul
if errorlevel 1 goto :NO_VENV
cd /d "%~dp0" 2>nul

if not exist ".venv\Scripts\python.exe" goto :NO_VENV
".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
if errorlevel 1 goto :NO_VENV

echo ========================================================
echo   AI 미국주식 퀀트 봇 - 백그라운드 자동매매
echo   실전 주문은 '실전 잠금 해제 + 정규장' 일 때만 나갑니다.
echo ========================================================
echo.

set "INTERVAL=15"
set "INTERVAL_IN="
set /p "INTERVAL_IN=감시 주기(분, 기본 15): "
rem 입력에 따옴표가 섞여도 문법 오류로 창이 닫히지 않게 제거한다
set "INTERVAL_IN=%INTERVAL_IN:"=%"
rem v2.2 핫픽스: 입력값을 파이프로 흘려보내지 않고 숫자만 남는지 검사한다.
rem   예전의 echo 파이프 방식은 cmd 파서에 괄호를 하나 더 열어 블록과 섞이면 위험했다.
if not defined INTERVAL_IN goto :INTERVAL_OK
set "INTERVAL_TEST=%INTERVAL_IN%"
for /f "delims=0123456789" %%A in ("%INTERVAL_TEST%") do set "INTERVAL_TEST="
if not defined INTERVAL_TEST set "INTERVAL=%INTERVAL_IN%"
rem 4자리 이상이면 숫자 비교 전에 상한으로 잘라 안전하게 만든다
if not "%INTERVAL:~3%"=="" set "INTERVAL=240"
:INTERVAL_OK
if %INTERVAL% LSS 1 set "INTERVAL=15"
if %INTERVAL% GTR 240 set "INTERVAL=240"

if not exist "data" mkdir "data"
echo.
echo 봇을 시작합니다. 이 창을 닫으면 자동매매가 중단됩니다.
echo 로그: data\bot_runner.log  (5MB 마다 자동 순환)
echo.
".venv\Scripts\python.exe" bot_runner.py --interval %INTERVAL%
if errorlevel 1 goto :RUN_FAIL

echo.
echo 봇이 종료되었습니다.
popd
pause
exit /b 0

:NO_VENV
echo [오류] 먼저 1-클릭_자동설치.bat 을 실행해 주세요. (.venv 없음)
pause
exit /b 1

:RUN_FAIL
echo.
echo [오류] 봇 실행에 실패했습니다. 위 메시지와 data\bot_runner.log 를 확인하세요.
echo        이미 실행 중인 봇이 있으면 중복 실행이 차단됩니다(data\bot_runner.lock).
popd
pause
exit /b 1
