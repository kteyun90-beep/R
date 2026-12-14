#!/bin/bash
# 회사 랩탑(Mac)에서 더블클릭하면 전체 테스트를 차례로 돌린다. 결과는 local/ 폴더에만 생긴다.
cd "$(dirname "$0")" || exit 1
mkdir -p local
echo "=== 온보딩 검수 전체 테스트 ==="
echo
echo "1) engine 폴더가 들어 있는 폴더를 이 창에 끌어다 놓고 엔터:"
read -r ROOT
echo "2) 검수할 목록 파일을 끌어다 놓고 엔터"
echo "   (기존 검수 도구의 배치 검수에 올리던 엑셀 그대로. 작업결과 열이 있으면 대조까지 함)"
read -r INPUT
echo "3) 몇 건만 먼저 볼까요? (숫자, 그냥 엔터 = 20, 전체는 0):"
read -r LIMIT
ROOT="${ROOT%/}"; ROOT="${ROOT//\\ / }"; INPUT="${INPUT//\\ / }"
ROOT="${ROOT%\'}"; ROOT="${ROOT#\'}"; INPUT="${INPUT%\'}"; INPUT="${INPUT#\'}"
LIMIT="${LIMIT:-20}"
# 기존 검수 도구가 쓰는 가상환경을 찾는다. 없으면 직접 묻는다.
PY=""
for cand in "$ROOT/../Knowledge Graph/.venv/bin/python" "$ROOT/.venv/bin/python" "$ROOT/venv/bin/python"; do
  [ -x "$cand" ] && PY="$cand" && break
done
if [ -z "$PY" ]; then
  echo "가상환경을 찾지 못함. 기존 검수 도구를 돌리는 python 파일을 끌어다 놓고 엔터 (그냥 엔터 = python3):"
  read -r PY; PY="${PY//\\ / }"; PY="${PY:-python3}"
fi
echo "파이썬: $PY"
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
run "결과표 만들기 (판정 이유 포함)" "$PY" -m onboard_check report local/results.jsonl --products local/products.jsonl --workers local/workers.csv -o local/검수결과
echo
echo "결과표: local/검수결과.xlsx (엑셀이 없으면 local/검수결과.csv). '판정 이유' 열에 왜 그렇게 판정했는지 나옴."
echo "지난 결과와 비교: 결과표의 '변화' 열(새로 틀림/새로 맞음…)과 '지난 결과와 비교' 시트. 처음 돌리면 이번 결과가 기준(local/golden.json)으로 저장됨."
echo "  비교 결과가 괜찮으면 기준 갱신: $PY -m onboard_check report local/results.jsonl --save-base"
echo "끝. 화면 내용은 $LOG 에도 저장됨. 이 창을 사진으로 찍어 공유하면 됨 (상품명과 값은 나오지 않음)."
read -r
