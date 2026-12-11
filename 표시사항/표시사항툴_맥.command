#!/bin/bash
cd "$(dirname "$0")"
if [ ! -x ".venv/bin/python" ]; then
  echo "[첫 실행] 필요한 프로그램을 설치합니다. 1~2분 걸릴 수 있어요..."
  if ! command -v python3 >/dev/null 2>&1; then
    echo "Python이 없어요. https://www.python.org 에서 설치한 뒤 다시 실행해 주세요."
    read -n 1 -s -r -p "아무 키나 누르면 닫혀요"
    exit 1
  fi
  python3 -m venv .venv && .venv/bin/python -m pip install -q -r requirements.txt
fi
echo "표시사항 툴을 엽니다. 이 창을 닫으면 툴이 꺼져요."
.venv/bin/python app.py
