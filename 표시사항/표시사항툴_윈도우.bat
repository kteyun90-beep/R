@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [첫 실행] 필요한 프로그램을 설치합니다. 1~2분 걸릴 수 있어요...
  py -m venv .venv || python -m venv .venv
  if not exist ".venv\Scripts\python.exe" (
    echo Python이 없어요. https://www.python.org 에서 설치한 뒤 다시 실행해 주세요.
    pause
    exit /b 1
  )
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
)
echo 표시사항 툴을 엽니다. 이 창을 닫으면 툴이 꺼져요.
".venv\Scripts\python.exe" app.py
pause
