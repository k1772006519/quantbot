@echo off
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
setlocal EnableExtensions
rem =====================================================================
rem  AI 미국주식 퀀트 봇 - 대시보드 실행 (v2.5)
rem  사용법: 더블클릭 또는  2-AI_트레이딩봇_실행.bat 8600  (포트 지정)
rem  v2.2 수정: 지연 확장(!)을 쓰지 않아 폴더 이름에 ! 가 있어도 안전합니다.
rem =====================================================================
pushd "%~dp0" 2>nul
if errorlevel 1 goto :NO_FOLDER
cd /d "%~dp0" 2>nul

rem v2.2 핫픽스: .venv 가 없으면 설치기를 스스로 불러 설치까지 끝낸 뒤 대시보드를 연다.
rem (파일 하나만 실행하면 설치+실행이 한 번에 끝난다 — 화면 안내를 따라 여러 번 실행할 필요 없음)
if not exist ".venv\Scripts\python.exe" call :AUTO_INSTALL
if not exist ".venv\Scripts\python.exe" goto :NO_VENV
".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
if errorlevel 1 goto :BROKEN_VENV
rem v2.2 수정: 이전 버전은 streamlit 점검 실패 시에만 보낼 안내(goto :BROKEN_VENV) 뒤에
rem 오류 안내 블록이 그대로 붙어 있어서, streamlit 이 정상 설치된 환경에서도
rem "가상환경(.venv)이 손상되었습니다" 를 띄우고 exit /b 1 로 끝났다(대시보드가 열리지 않음).
rem 지금은 실패하면 :NO_STREAMLIT(설치 안내)으로 보내고, 정상이면 아래 포트 점검으로 넘어간다.
".venv\Scripts\python.exe" -c "import streamlit" >nul 2>&1
if errorlevel 1 goto :NO_STREAMLIT

rem v2.2: 포트 인자를 숫자만 받는다(글자를 넘기면 streamlit 이 그대로 실패한다)
rem v2.2 핫픽스: 포트 검증을 블록 밖 서브루틴으로 옮겼다.
rem   예전에는 if 블록 안 echo 문구에 괄호가 있어 cmd.exe 가 파싱 단계에서 문법 오류로
rem   즉시 종료했고, 화면에서는 창이 잠깐 떴다가 바로 닫히는 것처럼 보였다.
set "PORT="
set "PORT_ARG=%~1"
if defined PORT_ARG call :CHECK_PORT
if defined PORT goto :PORT_READY
for %%P in (8501 8502 8503 8504 8505 8506 8507 8508 8509 8510) do (
    if not defined PORT (
        netstat -ano | findstr ":%%P " >nul 2>&1
        if errorlevel 1 set "PORT=%%P"
    )
)
if not defined PORT set "PORT=8511"
goto :PORT_READY

rem ---------------------------------------------------------------
rem  서브루틴: 포트 인자 검증 — 괄호를 쓰지 않아 블록 파서를 건드리지 않는다
rem ---------------------------------------------------------------
:CHECK_PORT
set "PORT_TEST=%PORT_ARG:"=%"
if not "%PORT_TEST%"=="%PORT_ARG%" goto :CHECK_PORT_BAD
if not "%PORT_ARG:~5%"=="" goto :CHECK_PORT_BAD
for /f "delims=0123456789" %%A in ("%PORT_ARG%") do goto :CHECK_PORT_BAD
if %PORT_ARG% LSS 1 goto :CHECK_PORT_BAD
if %PORT_ARG% GTR 65535 goto :CHECK_PORT_BAD
netstat -ano | findstr ":%PORT_ARG% " >nul 2>&1
if not errorlevel 1 goto :CHECK_PORT_BUSY
set "PORT=%PORT_ARG%"
exit /b 0

:CHECK_PORT_BUSY
echo [알림] 포트 %PORT_ARG% 를 이미 다른 프로그램이 쓰고 있어 다른 포트를 찾습니다.
exit /b 0

:CHECK_PORT_BAD
echo [알림] 포트는 숫자로 넣어 주세요. 입력: %~1 - 빈 포트를 자동으로 찾습니다.
exit /b 0

:PORT_READY

echo ========================================================
echo   AI 미국주식 퀀트 봇 - 대시보드 실행
echo   주소: http://localhost:%PORT%
echo   이 창을 닫으면 대시보드가 종료됩니다.
echo ========================================================
echo.

start "QuantBotBrowser" /min cmd /c "timeout /t 6 >nul & explorer http://localhost:%PORT%"
".venv\Scripts\python.exe" -m streamlit run app.py --server.port %PORT% --server.address localhost --server.headless true --browser.gatherUsageStats false
if errorlevel 1 goto :RUN_FAIL

echo.
echo 대시보드가 종료되었습니다.
popd
pause
exit /b 0

:AUTO_INSTALL
echo [안내] 처음 실행이라 가상환경(.venv)이 없습니다. 자동 설치를 먼저 진행합니다.
echo        화면 안내를 따라가면 2~5분 뒤 대시보드가 자동으로 열립니다.
echo.
if not exist "1-클릭_자동설치.bat" goto :NO_INSTALLER
call "1-클릭_자동설치.bat" /auto
exit /b 0

:NO_INSTALLER
echo [오류] 1-클릭_자동설치.bat 이 같은 폴더에 없습니다.
echo        압축을 모두 푼 뒤 두 파일을 같은 폴더에 두고 다시 실행해 주세요.
exit /b 1

:NO_FOLDER
echo [오류] 설치 폴더로 이동하지 못했습니다.
echo        압축을 먼저 푼 뒤 그 폴더 안에서 실행해 주세요.
pause
exit /b 1

:NO_VENV
echo [오류] 먼저 1-클릭_자동설치.bat 을 실행해 주세요.
echo        .venv 폴더가 없습니다.
popd
pause
exit /b 1

:BROKEN_VENV
echo [오류] 가상환경(.venv)이 손상되었습니다.
echo        1-클릭_자동설치.bat 을 다시 실행하면 자동으로 복구합니다(기존 데이터는 유지).
popd
pause
exit /b 1

:NO_STREAMLIT
echo [오류] streamlit 이 설치되어 있지 않습니다.
echo        1-클릭_자동설치.bat 을 다시 실행하거나:
echo        ".venv\Scripts\python.exe" -m pip install -r requirements.txt
popd
pause
exit /b 1

:RUN_FAIL
echo.
echo [오류] 대시보드 실행에 실패했습니다.
echo        ".venv\Scripts\python.exe" -m streamlit run app.py --server.port %PORT% 로 직접 실행해 원인을 확인하세요.
echo        포트가 계속 잡혀 있으면 2-AI_트레이딩봇_실행.bat 8600 처럼 다른 번호를 넣으세요.
popd
pause
exit /b 1
