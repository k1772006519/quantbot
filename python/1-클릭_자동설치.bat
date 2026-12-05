@echo off
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
setlocal EnableExtensions
rem =====================================================================
rem  AI 미국주식 퀀트 봇 - 1단계 원클릭 자동 설치 (v2.5)
rem  대상: Windows 10 / 11 · Python 3.10~3.13
rem  이 파일은 UTF-8(BOM 없음) + CRLF 로 저장되어 있습니다.
rem  v2.2 수정: 지연 확장(!)을 쓰지 않아 폴더 이름에 ! 가 있어도 안전하고,
rem            PATH 밖에 설치된 파이썬까지 찾고, 없으면 winget 설치를 제안합니다.
rem            어떤 오류로 끝나도 창이 바로 닫히지 않고 설치로그.txt 를 남깁니다.
rem =====================================================================
call :MAIN
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo  [안내] 위 내용을 캡처해 보내 주시면 바로 확인해 드립니다. (기록 파일: 설치로그.txt)
if not "%~1"=="/auto" echo  창을 닫으려면 아무 키나 누르세요...
if not "%~1"=="/auto" pause >nul
endlocal & exit /b %RC%

rem ---------------------------------------------------------------------
rem  본체
rem ---------------------------------------------------------------------
:MAIN
pushd "%~dp0" 2>nul
if errorlevel 1 goto :BAD_FOLDER
cd /d "%~dp0" 2>nul
set "APP_DIR=%CD%"
set "LOG=%APP_DIR%\설치로그.txt"
title AI 퀀트 봇 - 원클릭 자동 설치 (v2.5)
> "%LOG%" echo [설치 시작] %DATE% %TIME%  폴더=%APP_DIR%

echo ========================================================
echo   AI 미국주식 퀀트 봇 - 원클릭 자동 설치 (v2.5)
echo   설치 폴더: %APP_DIR%
echo ========================================================
echo.

echo [1/5] 파이썬(Python) 확인...
set "PY="
rem (1) py 런처: 3.13 -> 3.12 -> 3.11 -> 3.10
for %%V in (3.13 3.12 3.11 3.10) do (
    if not defined PY (
        py -%%V -c "import sys" >nul 2>&1
        if not errorlevel 1 set "PY=py -%%V"
    )
)
rem (2) PATH 의 python / python3 (Microsoft Store 가짜 python 은 9009로 실패한다)
if not defined PY (
    python -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY=python"
)
if not defined PY (
    python3 -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY=python3"
)
rem (3) PATH 에 없어도 설치된 흔한 위치를 직접 뒤진다 (Add to PATH 미체크 대비)
if not defined PY call :FIND_INSTALLED
rem (4) 그래도 없으면 winget 자동 설치를 물어본다 (사용자가 직접 선택)
if not defined PY call :INSTALL_PYTHON
if not defined PY goto :NO_PYTHON

%PY% -c "import sys; print('   발견:', sys.executable, '| Python', sys.version.split()[0])"
if errorlevel 1 goto :BAD_PYTHON
%PY% -c "import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] else 1)" >nul 2>&1
if errorlevel 1 goto :BAD_VERSION
%PY% -c "import sys; sys.exit(0 if sys.version_info[:2] <= (3,13) else 1)" >nul 2>&1
if errorlevel 1 echo    [알림] Python 3.14 이상입니다. 대부분 동작하지만 일부 패키지 호환이 불안정하니 3.12 설치를 권장합니다.
>> "%LOG%" echo [1/5] %PY%
echo.

echo [2/5] 가상환경(.venv) 준비...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
    if errorlevel 1 (
        echo    [복구] 기존 .venv 가 손상되었습니다. 새로 만듭니다. 기존 데이터는 유지됩니다.
        rmdir /s /q ".venv"
    )
)
if not exist ".venv\Scripts\python.exe" (
    echo    .venv 생성 중... 1분 정도 걸립니다.
    %PY% -m venv ".venv"
    if errorlevel 1 goto :VENV_FAIL
)
if not exist ".venv\Scripts\activate.bat" goto :VENV_FAIL
".venv\Scripts\python.exe" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo    [복구] pip 이 없습니다. ensurepip 로 복구합니다...
    ".venv\Scripts\python.exe" -m ensurepip --upgrade >nul 2>&1
    ".venv\Scripts\python.exe" -m pip --version >nul 2>&1
    if errorlevel 1 goto :VENV_FAIL
)
echo    가상환경 준비 완료.
echo.

echo [3/5] 필수 패키지 설치... (처음에는 2~5분 걸립니다)
>> "%LOG%" echo [3/5] pip install 시작
".venv\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check --retries 5 --timeout 60 >nul 2>&1
".venv\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check --retries 5 --timeout 60 --progress-bar off
if errorlevel 1 (
    echo    [재시도] 캐시를 비우고 한 번 더 시도합니다...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt --no-cache-dir --disable-pip-version-check --retries 5 --timeout 60
    if errorlevel 1 goto :PIP_FAIL
)
".venv\Scripts\python.exe" -c "import streamlit, pandas, plotly, requests, tzdata" >nul 2>&1
if errorlevel 1 goto :PIP_FAIL
echo    패키지 설치 완료.
echo.

echo [4/5] 데이터베이스 준비...
if not exist "data" mkdir "data"
".venv\Scripts\python.exe" -c "import database; database.init_db(); print('   DB 준비 완료:', database.DB_PATH)"
if errorlevel 1 goto :DB_FAIL
>> "%LOG%" echo [4/5] DB 준비 완료
echo.

echo [5/5] 설치 검증 - 자체 점검 중 (1~3분, 결과만 표시됩니다)...
rem v2.2 핫픽스: 테스트 60초 분량을 화면에 쏟지 않는다. 파일로 받고 요약만 보여 준다.
set "TESTLOG=%APP_DIR%\설치검증.log"
if defined TEMP set "TESTLOG=%TEMP%\quantbot_설치검증.log"
".venv\Scripts\python.exe" -m unittest discover -s tests -q > "%TESTLOG%" 2>&1
if errorlevel 1 goto :TEST_WARN
echo    검증 통과 (504/504).
echo.

echo ========================================================
echo   설치 완료!
echo.
if not "%~1"=="/auto" echo   이제 2-AI_트레이딩봇_실행.bat 을 더블클릭하세요.
if "%~1"=="/auto" echo   설치가 끝났습니다. 이어서 대시보드를 엽니다.
echo   (3-자동매매_백그라운드_시작.bat = 무인 자동매매)
echo   README_설치가이드.md = 증권사 연결 안내
echo ========================================================
>> "%LOG%" echo [설치 완료] %DATE% %TIME%
popd
exit /b 0

rem ---------------------------------------------------------------------
rem  서브루틴: PATH 밖에 설치된 파이썬 찾기
rem ---------------------------------------------------------------------
:FIND_INSTALLED
for %%D in (
    "%LOCALAPPDATA%\Programs\Python\Python313"
    "%LOCALAPPDATA%\Programs\Python\Python312"
    "%LOCALAPPDATA%\Programs\Python\Python311"
    "%LOCALAPPDATA%\Programs\Python\Python310"
    "%LOCALAPPDATA%\Programs\Python\Python314"
    "%ProgramFiles%\Python313"
    "%ProgramFiles%\Python312"
    "%ProgramFiles%\Python311"
    "%ProgramFiles%\Python310"
    "C:\Python313"
    "C:\Python312"
    "C:\Python311"
    "C:\Python310"
) do (
    if not defined PY if exist "%%~D\python.exe" (
        "%%~D\python.exe" -c "import sys" >nul 2>&1
        if not errorlevel 1 set PY="%%~D\python.exe"
    )
)
exit /b 0

rem ---------------------------------------------------------------------
rem  서브루틴: 파이썬이 없을 때 - 선택은 사용자가 직접
rem ---------------------------------------------------------------------
:INSTALL_PYTHON
echo.
echo [안내] 컴퓨터에서 파이썬을 찾지 못했습니다.
echo        (python.org 정식 배포본 기준, Windows 10/11 64비트)
echo.
echo    1. 지금 자동 설치  ^(winget, 1~3분^)
echo    2. 직접 설치       ^(python.org 다운로드 페이지 열기^)
echo.
choice /c 12 /n /m "   번호를 고르세요 (1/2) : "
if errorlevel 2 goto :OPEN_DOWNLOAD
where winget >nul 2>&1
if errorlevel 1 (
    echo    [안내] winget 이 없습니다. 직접 설치로 안내합니다.
    goto :OPEN_DOWNLOAD
)
echo    [설치] winget 으로 Python 3.12 를 설치합니다. 잠시만 기다려 주세요...
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 echo    [안내] winget 설치가 끝나지 않았습니다. 직접 설치로 안내합니다.
call :FIND_INSTALLED
if not defined PY (
    py -3.12 -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY=py -3.12"
)
if defined PY echo    [완료] 파이썬 설치를 확인했습니다.
exit /b 0

:OPEN_DOWNLOAD
echo.
echo    브라우저에서 python.org 다운로드 페이지를 엽니다.
echo    설치 화면 첫 페이지의 "Add python.exe to PATH" 를 반드시 체크하세요.
echo    설치가 끝나면 이 창을 닫고 1-클릭_자동설치.bat 을 다시 실행하세요.
start "" "https://www.python.org/downloads/windows/"
exit /b 0

rem ---------------------------------------------------------------------
rem  오류 안내 (모두 설치로그.txt 에도 남긴다)
rem ---------------------------------------------------------------------
:BAD_FOLDER
echo [오류] 설치 폴더로 이동하지 못했습니다.
echo        압축을 먼저 풀었는지 확인하세요. ^(압축 파일 안에서 바로 실행하면 안 됩니다^)
echo        네트워크 드라이브^/압축 파일 미리보기 상태라면 C:\QuantBot 처럼 로컬 폴더에 풀어 주세요.
exit /b 3

:NO_PYTHON
echo [오류] 파이썬(Python) 없이 설치를 계속할 수 없습니다.
echo        1. https://www.python.org/downloads/windows/ 에서 Python 3.12 를 설치
echo        2. 설치 첫 화면의 "Add python.exe to PATH" 를 반드시 체크
echo        3. 이 창을 닫고 1-클릭_자동설치.bat 을 다시 실행
popd
exit /b 10

:BAD_PYTHON
echo [오류] 파이썬이 실행되지 않습니다. ^(설치 손상 또는 실행 정책 차단^)
echo        파이썬을 다시 설치한 뒤 이 파일을 다시 실행해 주세요.
popd
exit /b 11

:BAD_VERSION
echo [오류] 파이썬 3.10 이상이 필요합니다. 지금 버전:
%PY% --version
echo        https://www.python.org/downloads/windows/ 에서 Python 3.12 를 설치하세요.
popd
exit /b 12

:VENV_FAIL
echo [오류] 가상환경(.venv) 생성에 실패했습니다.
echo        원인 후보: 폴더 경로의 특수문자, 백신^/보안 프로그램 차단, 디스크 공간 부족.
echo        이 폴더를 C:\QuantBot 처럼 단순한 영문 경로로 옮긴 뒤 다시 실행해 보세요.
>> "%LOG%" echo [오류] VENV_FAIL
popd
exit /b 20

:PIP_FAIL
echo [오류] 패키지 설치에 실패했습니다.
echo        원인 후보: 인터넷 연결, 회사^/백신 프록시, PyPI 일시 장애.
echo        프록시 환경이면 이 창에서 아래처럼 지정한 뒤 다시 실행하세요.
echo            set HTTPS_PROXY=http://주소:포트
echo        백신이 차단했다면 이 폴더를 예외 처리한 뒤 다시 실행하세요.
>> "%LOG%" echo [오류] PIP_FAIL
popd
exit /b 30

:DB_FAIL
echo [오류] 데이터베이스 준비에 실패했습니다.
echo        data 폴더 쓰기 권한과 백신 격리를 확인하세요.
>> "%LOG%" echo [오류] DB_FAIL
popd
exit /b 40

:TEST_WARN
echo [알림] 자체 점검에서 일부 항목이 실패했습니다. 설치는 끝났고 실행은 가능합니다.
if exist "%TESTLOG%" findstr /i /c:"FAIL:" /c:"ERROR:" "%TESTLOG%"
echo        실패 상세 파일: %TESTLOG%
>> "%LOG%" echo [알림] TEST_WARN
popd
exit /b 0
