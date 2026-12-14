#!/bin/bash
# 회사 랩탑(Mac)에서 더블클릭하면 전체 테스트를 차례로 돌린다. 결과는 local/ 폴더에만 생긴다.
cd "$(dirname "$0")" || exit 1
mkdir -p local
echo "=== 온보딩 검수 전체 테스트 ==="
echo
echo "1) engine 폴더가 들어 있는 폴더를 이 창에 끌어다 놓고 엔터:"
read -r ROOT
echo "2) 테스트셋 파일(.json, 작업자 정답 포함)을 끌어다 놓고 엔터:"
read -r INPUT
echo "3) 기존 엔진을 돌릴 때 쓰는 파이썬 (가상환경의 python 파일을 끌어다 놓거나, 그냥 엔터 = python3):"
read -r PY
echo "4) 몇 건만 먼저 볼까요? (숫자, 그냥 엔터 = 20, 전체는 0):"
read -r LIMIT
ROOT="${ROOT%/}"; ROOT="${ROOT//\\ / }"; INPUT="${INPUT//\\ / }"; PY="${PY//\\ / }"
PY="${PY:-python3}"; LIMIT="${LIMIT:-20}"
LOG="local/테스트로그.txt"
run() { echo; echo "----- $1"; shift; "$@" 2>&1 | tee -a "$LOG"; return "${PIPESTATUS[0]}"; }
: > "$LOG"
run "자가 테스트" "$PY" selftest.py || { echo "자가 테스트 실패. 여기서 멈춤."; read -r; exit 1; }
run "기존 트리 변환" "$PY" -m onboard_check convert "$ROOT/engine/judge/decision_tree_init.cypher" -o local/rules.json --patch rules/legacy_patch.json || { read -r; exit 1; }
run "기존 엔진으로 입력 만들기 (${LIMIT}건, 0은 전체)" "$PY" -m onboard_check legacy "$ROOT" "$INPUT" -o local/products.jsonl --limit "$LIMIT" || { read -r; exit 1; }
run "새 엔진 판정" "$PY" -m onboard_check run local/rules.json local/products.jsonl -o local/results.jsonl
if [ -f local/workers.csv ]; then
  run "작업자 결과와 대조" "$PY" -m onboard_check compare local/results.jsonl local/workers.csv --alias local/alias.json -o local/mismatches.csv
fi
echo
echo "끝. 화면 내용은 $LOG 에도 저장됨. 이 창을 사진으로 찍어 공유하면 됨 (상품명과 값은 나오지 않음)."
read -r
