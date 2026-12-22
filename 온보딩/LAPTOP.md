# 회사 랩탑에서 할 일

명령은 모두 `온보딩` 폴더에서 실행한다. 결과물은 `local/` 폴더에 생기고, 이 폴더는 git에 올라가지 않는다.
기존 엔진이 돌아가는 가상환경(venv)을 켠 상태에서 실행한다. 새 엔진 자체는 추가 설치가 필요 없다.

아래에서 `<엔진상위>`는 `engine` 폴더가 들어 있는 폴더(예: `.../모니터링 테스트`)를 뜻한다.

## 0. 받기와 자가 테스트

### 받을 때 지킬 것 — 랩탑에만 있는 파일을 지우지 않는다

랩탑에는 저장소에 없는 파일이 있다 (서버 연결 파일, 인증·조회 연결 코드 등). 이것들은 사내 내용이라 저장소에 올리지 않으며,
**받을 때마다 다시 만들면 안 된다.** 아래 규칙을 지킨다.

1. **`git reset --hard`, `git clean`, `git checkout -- .`, `git stash drop`을 쓰지 않는다.** 랩탑에서 만든 커밋과 파일이 사라진다.
2. 받는 방법은 이것 하나다 (랩탑에서 만든 커밋을 새로 받은 것 위에 다시 얹는다):
   ```
   git fetch origin onboard-test
   git rebase origin/onboard-test
   ```
   원격 브랜치는 받은 뒤 지워지고 다음에 다시 올라오지만, 이어지는 같은 이력이라 위 방법이 그대로 된다.
   충돌이 나면 멈추고 사람에게 알린다 (`git rebase --abort`로 받기 전 상태로 돌아간다). 임의로 한쪽을 버리지 않는다.
3. 받기 **전에** 랩탑에만 있는 파일을 저장소 밖 폴더에 복사해 둔다 (예: 서버 연결 파일). 잘못되면 그 복사본으로 되돌린다.
4. 랩탑에만 있는 파일은 이 저장소의 `onboard_check/`, `rules/` 안에 두지 않는다. 그 두 폴더는 받을 때마다 바뀐다.
   `온보딩/local/` 안이나 `web_server.py`라는 이름이면 저장소가 무시하므로 받기와 부딪히지 않는다.
5. 받은 뒤 서버를 다시 켠다. 켜져 있던 서버는 예전 코드를 쥐고 있다.
6. 받기 전후로 `git log --oneline -3`과 `git status --short`를 보여 주고, 랩탑에만 있는 파일이 그대로인지 확인한 뒤 끝낸다.

```
cd 온보딩
python3 selftest.py
```

마지막 줄이 `전부 통과`면 정상이다.

## 1. 기존 트리를 새 규칙으로 변환

```
python3 -m onboard_check convert <엔진상위>/engine/judge/decision_tree_init.cypher -o local/rules.json --patch rules/legacy_patch.json
```

- `local/rules.json`: 새 엔진 규칙 (트리 10개)
- `local/rules.report.txt`: 기존 트리의 구멍 목록
- `local/rules.facts.json`: 규칙이 읽는 값 목록
- `rules/legacy_patch.json`: 트리별 대상 신호. 기존 엔진의 진입 조건에 키워드 신호를 OR로 더한 제안값이다. 업무 기준에 맞게 고쳐 쓴다.

## 2. 기존 엔진으로 새 엔진 입력 만들기

```
python3 -m onboard_check legacy <엔진상위> <테스트셋.json> -o local/products.jsonl
```

- 입력은 기존 엔진과 같다: 테스트셋 JSON(작업자 정답 포함), VIID 목록(.txt), 엑셀.
- 기존 엔진의 함수를 그대로 불러 분류, 서류 검증을 하고 규칙이 읽는 값을 뽑는다.
- 기존 엔진과 다른 점: "못 찾음"을 "없음"으로 치지 않는다. 값을 구하는 데 쓴 출처가 실패했으면 비운다 (새 엔진에서 HOLD).
  화면 끝에 "못 구한 출처" 집계가 나온다. 뜻은 아래 표와 같다.
- 기존 엔진에 계산 코드가 없던 값(입점취소 문구, SDP 부족, 위험물 유별 표기, 꽃불류, 원산지, 가변정보, 유해물질 1%, 압력 기준)은
  기존 엔진이 이미 만든 자료로 채운다. 새 외부 호출은 없다.
- 상품 이해(LLM) 결과는 `local/understand/`에 저장해서 다음 실행 때 다시 부르지 않는다.
- 처음에는 `--limit 20`으로 20건만 돌려 보고, 외부 호출 없이 캐시만 쓰려면 `--no-api`를 붙인다.
- 입력에 작업자 정답(result, rg_cat)이 있으면 `local/workers.csv`, `local/alias.json`도 생긴다.

## 3. 판정과 작업자 대조

```
python3 -m onboard_check run local/rules.json local/products.jsonl -o local/results.jsonl
python3 -m onboard_check compare local/results.jsonl local/workers.csv --alias local/alias.json -o local/mismatches.csv
```

**공유할 화면:** 2번 끝의 집계, 3번 compare의 요약 화면. 값이나 상품명은 나오지 않는다.

`products.jsonl`의 각 줄 `legacy` 항목에 기존 엔진의 판정(verdict, dt)이 같이 들어 있어서, 기존 엔진과 새 엔진을 제품별로 비교할 수 있다.

## 공개 페이지 자료만으로 한 건씩 보기

```
python3 -m onboard_check web
```

브라우저에 입력 화면이 열린다. 상품명, 필수 표기정보, 상세 이미지 글자를 넣고 "판정하기"를 누르면
"공개 자료만으로 확정 / 셀러 서류가 있어야 판단 / 자료 부족 / 대상 아님"으로 나눠 보여 준다.
이 PC 안에서만 열리고 입력 내용은 저장하지 않는다. 먼저 1번(convert)으로 `local/rules.json`을 만들어 둬야 한다.

## "못 구한 출처"의 뜻

| 이름 | 뜻 | 기존 엔진의 처리 |
|---|---|---|
| understand | 상품 이해(LLM) 실패 | 빈 값으로 두고 비대상(통과) |
| graph | 그래프 DB 조회 실패 | REJECT로 가정하고 진행 |
| vision | 이미지 일부가 분석되지 않음 | 건너뛰고 "표시 없음" |
| docs | 첨부 서류가 있는데 파싱 결과가 없음 | "서류 없음" |
| storage | 보관방법 대조 실패 | 비식품이면 "등록가능" |
| product | 상품 데이터를 못 가져옴 | 비대상(통과) |

이 숫자가 크면 HOLD가 많이 나온다. graph나 understand가 대부분이면 접속(VPN, 인증) 문제일 가능성이 높다.

## 알아 둘 점

- 유해물질(TG) 트리는 MSDS가 없으면 HOLD다. CAS 번호를 볼 서류가 없어서다.
- 상품명에 증정/사은품/구성품이 있으면 의료기기 트리에서 HOLD다 (구성품에 의료기기가 있는지는 사람이 확인).
- 보완 계산에 쓰는 문구(입점취소, 위험물 유별 표기 등)는 `onboard_check/legacy_bridge.py` 위쪽에 모여 있다.
- 캐시 구조만 보고 싶으면: `python3 -m onboard_check schema <캐시폴더>` (값은 출력하지 않음)

## 구멍 보완하는 법

원본 사이퍼 파일은 고치지 않는다. 보완 내용을 patch 파일에 적고 변환할 때 붙인다.

```json
{
  "checks": {
    "트리ID": {"triggers": [{"label": "신호 이름", "when": {"true": "facts.gate_XX"}}]}
  },
  "nodes": {
    "노드ID_1": {"replace": {"verdict": "APPROVE", "rule_id": "규칙이름", "message": "사유"}},
    "노드ID_2": {"default": {"verdict": "APPROVE", "rule_id": "규칙이름", "message": "사유"}},
    "노드ID_3": {"cases": {"새로운값": {"verdict": "REJECT", "rule_id": "규칙이름", "message": "사유"}}}
  }
}
```

- `checks.triggers`: 트리 대상 신호 (여러 개면 하나라도 맞으면 검사)
- `replace`: 노드를 통째로 바꾼다 (끊긴 노드용)
- `default`: 정해진 값이 아닐 때의 판정
- `cases`: 값 하나를 추가한다
