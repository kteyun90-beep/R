"""누락 방지 성질 자가 테스트.  실행: python selftest.py  (온보딩 폴더에서)"""
import csv
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["ONBOARD_FOREST"] = "off"   # 신규 방식(숲 보기)은 맨 아래 180번 시험에서만 켠다

from onboard_check import Engine, RuleError, validate_rules  # noqa: E402
from onboard_check import compare as cmp  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ENG = Engine.from_file(os.path.join(HERE, "rules", "example_rules.json"))
fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"))
    if not cond:
        fails.append(name)


def by(res, cid):
    return next(c for c in res["checks"] if c["check"] == cid)


CLEAN = {
    "id": "clean",
    "fields": {"name": "면 티셔츠", "notice": "섬유 제품", "tags": "의류", "origin": "대한민국", "detail": ""},
    "llm": {"dg_tg_match": None, "is_aerosol": False, "medical_device": False, "medical_claim": False,
            "storage_cold": False, "is_cosmetics": False},
    "vision": {"hazard_mark": False, "ghs04": False, "storage_text": "", "firework": False},
    "docs": {},
}

# 1. 깨끗한 제품: 6개 유형 모두 결과가 있고 해당없음 근거가 남는다
r = ENG.run(CLEAN)
check("1 전수 검사 6/6", r["coverage"] == "6/6", r["coverage"])
check("1 깨끗한 제품 APPROVE", r["final"] == "APPROVE", r["final"])
check("1 해당없음에도 근거", all(c["why_not"] for c in r["checks"] if c["verdict"] == "NA"))

# 2. 중복 저촉: 앞 유형에서 걸려도 뒤 유형을 계속 본다
p = json.loads(json.dumps(CLEAN))
p.update(id="multi")
p["fields"].update(name="가스 디퓨저 스프레이", origin="이란")
p["llm"].update(dg_tg_match="디퓨저", is_aerosol=True)
p["vision"]["ghs04"] = True
p["docs"]["msds_class"] = "위험물"
r = ENG.run(p)
hit = {v["check"] for v in r["violations"]}
check("2 DG·HPG·SC 모두 잡힘", {"DG", "HPG", "SC"} <= hit, hit)
check("2 최종 DROP", r["final"] == "DROP", r["final"])

# 3. LLM이 null을 줘도 키워드가 걸리면 검사한다 (신호 OR)
#    수집 규약: 찾아봤는데 없으면 null, 아예 안 찾아봤으면 키를 넣지 않는다.
p = json.loads(json.dumps(CLEAN))
p["fields"]["name"] = "차량용 방향제"
p["docs"]["msds_class"] = None
dg = by(ENG.run(p), "DG")
check("3 LLM null이어도 DG 검사 → MSDS 미첨부 REJECT", dg["applicable"] == "YES" and dg["verdict"] == "REJECT", dg)
del p["docs"]["msds_class"]
dg = by(ENG.run(p), "DG")
check("3 서류를 안 찾아봤으면 HOLD", dg["verdict"] == "HOLD" and dg["degraded"], dg)

# 4. 수집 실패는 APPROVE가 아니라 HOLD
p = json.loads(json.dumps(CLEAN))
p["llm"]["storage_cold"] = True
p["sources"] = {"vision": "FAILED"}
r = ENG.run(p)
cf = by(r, "CF")
check("4 vision 실패 → CF HOLD", cf["verdict"] == "HOLD" and cf["degraded"], cf)
check("4 최종 APPROVE 아님", r["final"] != "APPROVE", r["final"])

# 5. 키 자체가 없으면 해당없음으로 단정하지 않는다
p = json.loads(json.dumps(CLEAN))
del p["fields"]["origin"]
r = ENG.run(p)
sc = by(r, "SC")
check("5 원산지 없음 → SC UNKNOWN/HOLD", sc["applicable"] == "UNKNOWN" and sc["verdict"] == "HOLD", sc)

# 6. 면제 조건을 모르면 면제하지 않는다
p = json.loads(json.dumps(CLEAN))
p["fields"]["name"] = "디퓨저"
del p["llm"]["is_cosmetics"]
r = ENG.run(p)
dg = by(r, "DG")
check("6 면제 불확실 → 검사 진행", not dg["exempt"] and dg["verdict"] != "NA", dg)
p["llm"]["is_cosmetics"] = True
dg = by(ENG.run(p), "DG")
check("6 면제 확실 → 면제 기록", dg["exempt"] and dg["findings"][0]["rule_id"] == "DG-EX1", dg)

# 7. 한 유형 안에서 통과가 다른 위반을 덮지 않는다 (each)
p = json.loads(json.dumps(CLEAN))
p["llm"].update(medical_device=True, medical_claim=True)
p["docs"]["permit_no"] = "잘못된번호"
md = by(ENG.run(p), "MD")
check("7 MD 하위 항목 모두 평가", {f["rule_id"] for f in md["findings"]} >= {"MD-03", "MD-04"}, md["findings"])

# 8. 잘못된 규칙은 시작 전에 막는다
bad = {"checks": [{"id": "X", "triggers": [{"when": {"true": "a.b"}}], "start": "N",
                   "nodes": {"N": {"if": {"true": "a.b"}, "then": "없는노드", "else": {"verdict": "APPROVE"}}}}]}
try:
    validate_rules(bad)
    check("8 잘못된 노드 참조 거부", False, "통과해버림")
except RuleError:
    check("8 잘못된 노드 참조 거부", True)
bad2 = {"checks": [{"id": "X", "triggers": [], "start": "N", "nodes": {}}]}
try:
    validate_rules(bad2)
    check("8 신호 없는 유형 거부", False, "통과해버림")
except RuleError:
    check("8 신호 없는 유형 거부", True)

# 9. 작업자 결과 대조: 놓침을 센다
with tempfile.TemporaryDirectory() as d:
    res_path, w_path = os.path.join(d, "r.jsonl"), os.path.join(d, "w.csv")
    p = json.loads(json.dumps(CLEAN))
    p["id"] = "P1"
    with open(res_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(ENG.run(p), ensure_ascii=False) + "\n")
    with open(w_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["제품ID", "판정", "걸린유형"])
        w.writerow(["P1", "등록불가", "제재국가"])
        w.writerow(["P2", "통과", ""])
    alias = cmp.load_alias()
    alias["columns"] = {"id": "제품ID", "verdict": "판정", "checks": "걸린유형"}
    alias["verdicts"] = {"등록불가": "DROP", "통과": "APPROVE"}
    alias["checks"] = {"제재국가": "SC"}
    rep = cmp.compare(cmp.load_results(res_path), cmp.load_workers(w_path, alias),
                      [c["id"] for c in ENG.checks])
    check("9 놓침 1건", rep["per_check"]["SC"].get("놓침") == 1, rep["per_check"]["SC"])
    check("9 엔진 결과 없는 제품 표시", rep["missing_in_engine"] == ["P2"], rep["missing_in_engine"])

# 10. 값별 분기: 규칙에 없는 값과 알 수 없는 값은 HOLD
from onboard_check import cypher_convert as cc  # noqa: E402
from onboard_check import schema_dump as sd  # noqa: E402

with open(os.path.join(HERE, "tests", "example_tree.cypher"), encoding="utf-8") as f:
    CY = f.read()
rules, rep, facts = cc.convert(CY)
ids = [c["id"] for c in rules["checks"]]
check("10 트리 3개, 우선순위 순", ids == ["C_ROOT", "A_ROOT", "B_ROOT"], ids)
check("10 읽지 못한 문장 없음", rep["unparsed"] == 0 and not rep["problems"], (rep["unparsed"], rep["problems"]))
check("10 끊긴 노드 찾음", len(rep["dead_ends"]) == 1 and rep["dead_ends"][0].startswith("C_CROSS"), rep["dead_ends"])
check("10 그 외 없는 분기 찾음", sorted(x.split()[0] for x in rep["no_else"]) == ["A_GRADE", "C_ROOT"], rep["no_else"])
check("10 안 쓰이는 정의 찾음", rep["unused"] == ["판정 ACT_ORPHAN", "체크항목 CHK_B_UNUSED"], rep["unused"])
check("10 문자열 안 // 보존", "주석이 아님" in json.dumps(rules, ensure_ascii=False))
check("10 이름 없는 노드는 data로", len(rules["data"].get("Keyword", [])) == 2, rules["data"])
check("10 fact 목록", facts["switch"]["a_grade"]["values"] == ["서류없음", "안전", "위험"]
      and set(facts["checks"]) == {"CHK_B_TEXT", "CHK_B_IMG"} and set(facts["exceptions"]) == {"EXC_A_BANNED", "EXC_A_FREE"}, facts)

E2 = Engine(rules)
F = {"a_match": "해당품목", "a_grade": "안전", "EXC_A_BANNED": False, "EXC_A_FREE": False,
     "CHK_B_TEXT": False, "CHK_B_IMG": False, "c_cancel": "정상", "c_cross": "x"}


def run2(**over):
    f = dict(F)
    for k, v in over.items():
        if v is KeyError:
            f.pop(k)
        else:
            f[k] = v
    return E2.run({"id": "x", "facts": f})


r = run2()
check("11 정해진 값 → 해당 판정", by(r, "A_ROOT")["verdict"] == "APPROVE", by(r, "A_ROOT"))
check("11 끊긴 노드는 통과가 아니라 HOLD", by(r, "C_ROOT")["verdict"] == "HOLD", by(r, "C_ROOT"))
check("11 그 외 값(c_cancel=정상)도 기록", any("정상" in f["message"] for f in by(r, "C_ROOT")["findings"]), by(r, "C_ROOT"))
check("11 null 관문 리포트", len(rep["null_pass"]) == 1 and rep["null_pass"][0].startswith("A_ROOT"), rep["null_pass"])
r = run2(a_match=None)
check("11 원본대로 null → 통과 (리포트에 경고됨)", by(r, "A_ROOT")["verdict"] == "APPROVE", by(r, "A_ROOT"))
r = run2(a_match=KeyError)
check("11 관문 값을 못 구함 → HOLD", by(r, "A_ROOT")["verdict"] == "HOLD", by(r, "A_ROOT"))
r = run2(a_grade="판정불가")
check("11 규칙에 없는 값 → HOLD, 값 표시", by(r, "A_ROOT")["verdict"] == "HOLD"
      and "판정불가" in by(r, "A_ROOT")["findings"][0]["message"], by(r, "A_ROOT"))
r = run2(a_grade=KeyError)
check("11 값 없음 → HOLD", by(r, "A_ROOT")["verdict"] == "HOLD", by(r, "A_ROOT"))
r = run2(a_grade="위험", CHK_B_IMG=True)
check("11 중복 저촉 모두 표시, 반려와 등록불가가 같이 있으면 최종은 등록불가 (업무 기준)", by(r, "A_ROOT")["verdict"] == "DROP" and by(r, "B_ROOT")["verdict"] == "REJECT"
      and r["final"] == "DROP", r["final"])
r = run2(CHK_B_TEXT=KeyError)
check("11 체크항목 하나 모름 → HOLD", by(r, "B_ROOT")["verdict"] == "HOLD", by(r, "B_ROOT"))
r = run2(CHK_B_TEXT=KeyError, CHK_B_IMG=True)
check("11 하나 모르지만 다른 하나 참 → REJECT", by(r, "B_ROOT")["verdict"] == "REJECT", by(r, "B_ROOT"))

# 12. 예외: 확실할 때만 적용
r = run2(a_grade="안전", EXC_A_BANNED=True)
check("12 DROP 예외 확실 → DROP", by(r, "A_ROOT")["verdict"] == "DROP", by(r, "A_ROOT"))
r = run2(a_grade="안전", EXC_A_BANNED=KeyError)
check("12 DROP 예외 확인 불가 → HOLD (통과 아님)", by(r, "A_ROOT")["verdict"] == "HOLD", by(r, "A_ROOT"))
r = run2(a_grade="위험", EXC_A_FREE=KeyError)
check("12 면제 예외 확인 불가 → 원래 판정 유지", by(r, "A_ROOT")["verdict"] == "DROP", by(r, "A_ROOT"))
r = run2(a_grade="위험", EXC_A_FREE=True)
check("12 면제 예외 확실 → APPROVE", by(r, "A_ROOT")["verdict"] == "APPROVE", by(r, "A_ROOT"))

# 13. patch로 구멍 보완
rules2, rep2, _ = cc.convert(CY, {"nodes": {
    "C_CROSS": {"replace": {"verdict": "APPROVE", "rule_id": "C-교차", "message": "교차 확인은 전수 검사로 대체"}},
    "C_ROOT": {"default": {"verdict": "APPROVE", "rule_id": "C-정상", "message": "취소 아님"}},
    "A_GRADE": {"cases": {"판정불가": {"verdict": "REJECT", "rule_id": "A-재시험", "message": "재시험 필요"}}},
}})
check("13 보완 후 리포트에서 빠짐", not rep2["dead_ends"] and [x.split()[0] for x in rep2["no_else"]] == ["A_GRADE"]
      and not rep2["problems"], rep2)
r = Engine(rules2).run({"id": "x", "facts": dict(F, a_grade="판정불가")})
check("13 보완한 값 적용", by(r, "A_ROOT")["verdict"] == "REJECT" and by(r, "C_ROOT")["verdict"] == "APPROVE", r["final"])
try:
    validate_rules({"version": "x", "checks": [{"id": "S", "name": "s", "triggers": [{"label": "t", "when": {"always": True}}],
                    "start": "n", "nodes": {"n": {"switch": "facts.a", "cases": {"x": {"verdict": "DROP", "rule_id": "r", "message": "m"}}}}}]})
    check("13 그 외 없는 switch 거부", False, "통과됨")
except RuleError:
    check("13 그 외 없는 switch 거부", True)

# 13b. IF_FALSE는 "그 외 모든 값" (기존 엔진과 같은 뜻), 기존 엔진의 건너뛰는 경로 리포트
CY2 = """
CREATE (ok:ActionNode {id:"OK", verdict:"APPROVE", reason:"통과"})
CREATE (no:ActionNode {id:"NO", verdict:"DROP", reason:"불가"})
CREATE (r:DecisionNode {id:"R_ROOT", category:"R", priority:1, condition:"서류 결과?", field:"doc"})
CREATE (n:DecisionNode {id:"R_NEXT", category:"R", priority:1, condition:"추가 확인?", field:"more"})
CREATE (r)-[:IF_TRUE {value:"위험"}]->(no)
CREATE (r)-[:IF_FALSE {value:"서류없음"}]->(ok)
CREATE (r)-[:NEXT_CHECK]->(n)
CREATE (n)-[:IF_TRUE {value:"예"}]->(no)
CREATE (n)-[:IF_FALSE {value:"아니오"}]->(ok)
"""
rules3, rep3, _ = cc.convert(CY2)
E3 = Engine(rules3)
r = E3.run({"id": "x", "facts": {"doc": "판독불가", "more": "아니오"}})
check("13b 그 외 값 → IF_FALSE 길", by(r, "R_ROOT")["verdict"] == "APPROVE", by(r, "R_ROOT"))
r = E3.run({"id": "x", "facts": {"doc": "서류없음", "more": "예"}})
check("13b NEXT_CHECK도 검사 (기존 엔진은 건너뜀)", by(r, "R_ROOT")["verdict"] == "DROP", by(r, "R_ROOT"))
r = E3.run({"id": "x", "facts": {"more": "아니오"}})
check("13b 값 없음은 여전히 HOLD", by(r, "R_ROOT")["verdict"] == "HOLD", by(r, "R_ROOT"))
check("13b 통과로 새는 분기 리포트", any(x.startswith("R_ROOT") for x in rep3["else_pass"]), rep3["else_pass"])
check("13b 기존 엔진 건너뜀 리포트", any(x.startswith("R_ROOT") and "R_NEXT" in x for x in rep3["legacy_skip"]), rep3["legacy_skip"])

# 15. 기존 엔진 연결: 실패한 출처에 기대는 값은 비우고, 상품 이해는 성공한 것만 저장
from onboard_check import legacy_bridge as lb  # noqa: E402

SPEC = {"present": {"dg_tg_match": {}},
        "switch": {"dg_verdict": {"nodes": ["DG_VERDICT_CHECK"]}, "msds_section15": {"nodes": ["DG_S2_MSDS15"]},
                   "cate5_origin": {"nodes": ["SC_ORIGIN_CHECK"]}, "no_code": {"nodes": ["NO_SUCH_NODE"]},
                   "seller_cancel": {"nodes": ["ALL_CANCEL_CHECK"]}, "label_hazard_mark": {"nodes": ["DG_LABEL_HAZARD"]}},
        "checks": {"CHK_SOLEMN_DOC": {}, "CHK_UNKNOWN": {}},
        "exceptions": {"EXC_SC_CATE5": {"condition": "x"}, "EXC_CAS_NONE": {"condition": "넘버없음"}}}
with tempfile.TemporaryDirectory() as d:
    leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    p1, p2, p3 = (leg.product({"viid": v}, SPEC) for v in ("1", "2", "3"))
    check("15 정상: 값 채움", p1["facts"].get("dg_tg_match") == "방향제" and p1["facts"].get("msds_section15") == "석유류"
          and p1["facts"].get("gate_DG") is True and p1["facts"].get("dg_verdict") == "REJECT", p1)
    check("15 계산 코드 없는 노드는 비움", "no_code" in p1["unknown"] and "CHK_UNKNOWN" in p1["unknown"]
          and "EXC_SC_CATE5" in p1["unknown"], p1["unknown"])
    check("15 서류 첨부됐는데 파싱 없음 → 서류 값 비움", "docs" in p2["failed_sources"]
          and "msds_section15" in p2["unknown"] and "EXC_CAS_NONE" in p2["unknown"]
          and p2["facts"].get("dg_tg_match") == "방향제", (p2["failed_sources"], p2["unknown"]))
    check("15 상품 이해 실패 → DG 비대상이 아니라 확인 불가", "understand" in p3["failed_sources"]
          and "dg_tg_match" in p3["unknown"] and "gate_DG" in p3["unknown"], p3)
    check("15 서류 없는 상품은 '서류없음'으로 확인됨", p3["facts"].get("msds_section15") == "서류없음"
          and "docs" not in p3["failed_sources"], p3)
    saved = len(os.listdir(os.path.join(d, "understand")))
    check("15 성공한 상품 이해만 저장", saved == 2, saved)
    leg2 = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=False)
    q1 = leg2.product({"viid": "1"}, SPEC)
    check("15 외부 호출 없이 저장된 상품 이해 재사용", q1["facts"].get("dg_tg_match") == "방향제"
          and "understand" not in q1["failed_sources"], q1["failed_sources"])
    check("15 보완 계산: 입점취소 문구, 원산지", p1["facts"].get("seller_cancel") == "정상"
          and leg.product({"viid": "4"}, SPEC)["facts"].get("seller_cancel") == "취소문구 있음"
          and p1["facts"].get("cate5_origin") == "확인불가" and p1["facts"].get("gate_SC") is False, p1["facts"])
    p5 = leg.product({"viid": "5"}, SPEC)
    check("15 이미지 분석 누락 → 이미지에 기대는 값은 '없음'이 아니라 확인 불가", "vision" in p5["failed_sources"]
          and "gate_CF" in p5["unknown"] and "gate_TF" in p5["unknown"], (p5["failed_sources"], p5["unknown"]))
    check("15 이미지를 다 못 읽었어도 첨부 서류가 없으면 위험물 표시는 '없음'으로 두고 먼저 필수서류 요청",
          p5["facts"].get("label_hazard_mark") == "위험물표시 없음" and "dg_doc_first" in p5.get("legacy", {}), p5["facts"])
    p6 = leg.product({"viid": "6"}, SPEC)
    check("15 이미지의 위험물 유별 표기를 찾음", p6["facts"].get("label_hazard_mark") == "위험물표시 있음", p6["facts"])
    eng = Engine({"version": "t", "checks": [{"id": "A", "triggers": [{"label": "항상", "when": {"always": True}}],
                  "start": "n", "nodes": {"n": {"switch": "facts.gate_CF", "cases": {"x": {"verdict": "APPROVE", "rule_id": "r", "message": "m"}},
                                               "default": {"verdict": "APPROVE", "rule_id": "r", "message": "m"}}}}]})
    r5 = eng.run(p5)
    check("15 비운 이유가 HOLD 사유에 실림", r5["final"] == "HOLD" and "분석 안 됨" in json.dumps(r5, ensure_ascii=False), r5)
    n = lb.write_workers([{"viid": "1", "result": "reject", "rg_cat": "DG/TG"}, {"viid": "2", "result": "APPROVE", "rg_cat": "DG/TG"},
                          {"viid": "3"}], os.path.join(d, "w.csv"))
    alias = cmp.load_alias(None)
    alias.update(json.loads(json.dumps(lb.WORKER_ALIAS)))
    ws = cmp.load_workers(os.path.join(d, "w.csv"), alias)
    check("15 작업자 정답 CSV", n == 2 and (ws["1"]["verdict"], ws["1"]["checks"]) == ("REJECT", {"DG_ROOT"})
          and ws["2"]["checks"] == set(), ws)

# 16. 공개 페이지 입력: 서류 값은 비우고, 덜 읽은 이미지는 '없음'으로 치지 않는다
from onboard_check import page_input as pi  # noqa: E402


def _page(n):
    with open(os.path.join(HERE, "tests", "pages", n + ".json"), encoding="utf-8") as f:
        return pi.build(json.load(f))


pg_spray, pg_plain, pg_part = _page("spray"), _page("plain"), _page("partial")
check("16 서류 값은 전부 비움", all(k in pg_spray["unknown"] for k in pi.DOC_FACTS)
      and not any(k in pg_spray["facts"] for k in pi.DOC_FACTS), pg_spray["unknown"])
check("16 대상 판별", pg_spray["facts"].get("gate_HPG") is True and pg_spray["facts"].get("gate_DG") is True
      and pg_plain["facts"].get("gate_HPG") is False and pg_plain["facts"].get("dg_tg_match", 0) is None, pg_plain["facts"])
check("16 이미지를 덜 읽었으면 '표시 없음'이 아니라 확인 불가", "label_hazard_mark" in pg_part["unknown"]
      and "gate_DG" in pg_part["unknown"] and pg_plain["facts"].get("label_hazard_mark") == "위험물표시 없음", pg_part["unknown"])

# 17. 화면용 결과 묶음
_r = Engine({"version": "t", "checks": [
    {"id": "A", "name": "가", "triggers": [{"label": "t", "when": {"true": "facts.gate_HPG"}}], "start": "n",
     "nodes": {"n": {"each": [{"verdict": "DROP", "rule_id": "r", "message": "걸림"}]}}},
    {"id": "B", "name": "나", "triggers": [{"label": "t", "when": {"always": True}}], "start": "n",
     "nodes": {"n": {"switch": "facts.msds_section15", "cases": {"x": {"verdict": "APPROVE", "rule_id": "r", "message": "m"}},
                     "default": {"verdict": "APPROVE", "rule_id": "r", "message": "m"}}}}]}).run(pg_spray)
_g = pi.groups(_r)
check("17 확정과 서류 필요를 나눔", _g["level"] == "DROP" and _g["decided"][0]["check"] == "가"
      and _g["need_docs"] and _g["need_docs"][0]["check"] == "나" and "facts." not in _g["need_docs"][0]["message"], _g)

# 18. 엑셀 표 읽기: 기존 서버의 배치 업로드와 같은 열 이름
_t = lb._rows_from_table(["No", "Vendor Item ID", "1차 작업결과", "2차 작업결과", "2차 사유", "카테고리"],
                         [[1, 1234567890.0, "Approve", "Not Approve", "서류 미비", "DG"], [2, None, "", "", "", ""],
                          [3, "987", "Drop", None, None, "HPG"]])
check("18 VIID와 작업결과 열 인식 (2차 우선)", _t == [
    {"viid": "1234567890", "result": "Not Approve", "reason": "서류 미비", "rg_cat": "DG"},
    {"viid": "987", "rg_cat": "HPG"}], _t)
with tempfile.TemporaryDirectory() as d:
    lb.write_workers(_t, os.path.join(d, "w.csv"))
    _al = cmp.load_alias(None)
    _al.update(json.loads(json.dumps(lb.WORKER_ALIAS)))
    _w = cmp.load_workers(os.path.join(d, "w.csv"), _al)
check("18 작업자 표기 통일", list(_w) == ["1234567890"] and (_w["1234567890"]["verdict"], _w["1234567890"]["checks"]) == ("REJECT", {"DG_ROOT"}), _w)

# 19. 유해물질(TG)은 품목표의 TG 지정 품목만. '검수 불필요' 품목은 MSDS가 없다고 HOLD하지 않는다
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _p7, _p1 = _leg.product({"viid": "7"}, SPEC), _leg.product({"viid": "1"}, SPEC)
check("19 검수 불필요 품목: DG 신호는 있고 TG 대상은 아님", _p7["facts"].get("gate_DG") is True
      and _p7["facts"].get("gate_TG") is False and _p7["facts"].get("dg_verdict") == "APPROVE", _p7["facts"])
check("19 방향제는 DG 검수 대상이지만 TG 지정 품목이 아님 (품목표)", _p1["facts"].get("gate_DG") is True and _p1["facts"].get("gate_TG") is False, _p1["facts"])

# 20. 도장 도구: LLM이 도료로 잘못 잡아도 도구로 걸러 낸다. 내용물이 함께 오면 걸러 내지 않는다
_oos = {r["id"]: r for r in lb.load_out_of_scope()}
_ts = lambda *a: lb.oos_status(_oos["TOOL"], *a)
_el = lambda *a: lb.oos_status(_oos["ELECTRIC_LIGHTER"], *a)
check("20 도구 판별: 확인된 도구만 면제", _ts("경량 에어 스프레이건 자동차도장용", "노즐 1.3mm", False)[0] is True
      and _ts("수성 페인트 1L", "", False)[0] is False)
check("20 구성품에 화학제품이 있을 수 있으면 면제하지 않음", _ts("스프레이건 + 락카 페인트 세트", "", False)[0] is None
      and _ts("에어 스프레이건", "구성품: 본체, 전용 세척제", False)[0] is None and _ts("에어 스프레이건", "", True)[0] is None
      and _ts("에어 스프레이건", "", False, "이미지 5장 중 2장만 읽음")[0] is None)
check("20 도구+세척제 구성: 면제 안 됨, 이유 남김", "세척제" in _page("tool_with_chem")["unknown"].get("oos_TOOL", ""))
check("20 도구는 DG 대상 신호가 있어도 도구로 표시", _page("tool")["facts"].get("oos_TOOL") is True
      and _page("tool")["facts"].get("gate_DG") is True and _page("spray")["facts"].get("oos_TOOL") is False)
# 21. 대상이 아닌 유형 표: 전기식 라이터는 면제, 가스·오일 라이터는 면제하지 않음
check("21 전기식 라이터만 면제", _el("USB 충전식 플라즈마 라이터", "리튬 배터리", False)[0] is True
      and _el("가스 라이터 5개", "", False)[0] is False and _el("플라즈마 라이터 가스 겸용", "", False)[0] is None
      and _el("전기 라이터", "부탄가스 충전", False)[0] is None)
if True:
    _rep = cc.convert(open(os.path.join(HERE, "tests", "example_tree.cypher"), encoding="utf-8").read(),
                              {"out_of_scope": [{"id": "X", "checks": ["없는트리"], "reason": "r"}]})[1]
check("21 표에 없는 트리를 적으면 변환기가 알려 줌", any("없는 트리" in p for p in _rep["problems"]), _rep["problems"])

# 22. 고압가스: 약한 근거로 잡힌 상품은 등록불가 / 통과 / 사람 확인 세 갈래
_hp = lb.hpg_recheck
_img = lambda dev=None, can=False, gas=False, conf="high": dict({"aerosol_can": can}, **(
    {"spray_device": dev, "gas_marking": gas, "spray_confidence": conf} if dev else {}))
_W = ["gemini_aerosol:x"]
check("22 트리거·펌프 + 가스 근거 없음 → 통과", _hp(_W, [_img("trigger"), _img("none")], "섬유탈취 스프레이 500ml", "")[0] == "pass"
      and _hp(_W, [_img("finger_pump")], "미스트", "")[0] == "pass")
check("22 에어로졸 모양 + 가스 근거 → 등록불가 유지", _hp(_W, [_img("aerosol_valve", True, True)], "스프레이", "")[0] == "drop"
      and _hp(_W, [_img("aerosol_valve")], "스프레이", "분사제: LPG")[0] == "drop"
      and _hp(_W, [_img("none", True)], "스프레이", "", "", {"gas_cylinder"})[0] == "drop")
_h = _hp(_W, [_img("finger_pump", True)], "호신용 스프레이", "리필 가능")
check("22 금속 원통인데 펌프 머리, 가스 표기 없음 → 사람 확인", _h[0] == "hold" and "가스·분사제 표기가 없음" in _h[1], _h)
check("22 엇갈리거나 확인 못 하면 사람 확인", _hp(_W, [_img("trigger")], "스프레이", "LPG")[0] == "hold"
      and _hp(_W, [_img("none")], "스프레이", "")[0] == "hold"
      and _hp(_W, [_img("trigger", conf="low")], "스프레이", "")[0] == "hold"
      and _hp(_W, [_img("trigger"), _img()], "스프레이", "")[0] == "hold"
      and _hp(_W, [_img("trigger")], "스프레이", "", "5장 중 2장")[0] == "hold" and _hp(_W, [], "스프레이", "")[0] == "hold")
check("22 확실한 근거·라이터·비대상은 재확인하지 않음", _hp(["keyword:에어로졸"], [_img("trigger")], "스프레이", "")[0] == "skip"
      and _hp(_W + ["vision_ghs+aerosol"], [_img("trigger")], "스프레이", "")[0] == "skip"
      and _hp(_W, [_img("trigger")], "가스 라이터", "")[0] == "skip" and _hp([], [_img("trigger")], "스프레이", "")[0] == "skip")

# 23. 그림문자 종류는 이미지 분석 AI에게 묻는다
_q = lb.add_ghs_question('{\n  "ghs": true/false,\n  "summary": "x"\n}\nJSON만 답변하세요.')
check("23 질문에 그림문자 종류 항목 추가, 두 번 넣지 않음", '"ghs_types"' in _q and "gas_cylinder" in _q
      and _q.index('"ghs_types"') < _q.index('"summary"') and _q.endswith("JSON만 답변하세요.") and lb.add_ghs_question(_q) == _q)
check("23 답 정리: 모르는 값은 버리고, 형식이 틀리면 확인 불가", lb.clean_ghs_types(["Flame", "x"]) == ["flame"]
      and lb.clean_ghs_types([]) == [] and lb.clean_ghs_types("flame") is None)
check("23 OpenCV 가스실린더 근거: AI가 느낌표라고 하면 통과, 가스실린더면 사람 확인, 못 물었으면 사람 확인",
      _hp(["opencv_ghs04:x"], [_img("trigger")], "섬유탈취 스프레이", "", "", {"exclamation"})[0] == "pass"
      and _hp(["opencv_ghs04:x"], [_img("trigger")], "스프레이", "", "", {"gas_cylinder"})[0] == "hold"
      and _hp(["opencv_ghs04:x"], [_img("trigger")], "스프레이", "", "", None)[0] == "hold")
_q2 = lb.add_image_questions('{\n  "ghs": true/false,\n  "summary": "x"\n}\nJSON만 답변하세요.')
check("23 질문에 분사 장치·가스 표기 항목도 추가", all(k in _q2 for k in ('"spray_device"', '"gas_marking"', "finger_pump"))
      and lb.add_image_questions(_q2) == _q2 and _q2.endswith("JSON만 답변하세요."))
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _fv = _leg.vision
    _old = {"cdn_path": "old.jpg", "hash": "h1"}
    _r = [_leg.ghs_types_of(_old, {"ghs": True}), _leg.ghs_types_of(_old, {"ghs": True}),
          _leg.ghs_types_of({"cdn_path": "n.jpg"}, {"ghs": True, "ghs_types": ["flame"]}),
          _leg.ghs_types_of({"cdn_path": "p.jpg"}, {"ghs": False})]
    _noapi = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), os.path.join(d, "x"), allow_api=False)
    _r.append(_noapi.ghs_types_of({"cdn_path": "q.jpg"}, {"ghs": True}))
check("23 엔진의 이미지 질문이 실행 중에 바뀜", "ghs_types" in _fv.VISION_PROMPT)
check("23 예전 분석 이미지는 그림문자 있는 장만 한 번 묻고 저장", _r[0] == ["exclamation"] and _r[1] == ["exclamation"]
      and len(_fv.ASKED) == 1 and _r[2] == ["flame"] and _r[3] == [] and _r[4] is None, (_r, len(_fv.ASKED)))
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _x1, _x2 = {"aerosol_can": False}, {"aerosol_can": False, "spray_device": "trigger"}
    _n0 = len(_leg.vision.ASKED)
    _leg.fill_spray([({"cdn_path": "s1.jpg"}, _x1), ({"cdn_path": "s2.jpg"}, _x2)])
    _leg.fill_spray([({"cdn_path": "s1.jpg"}, {"aerosol_can": False})])
check("23 예전 분석 이미지는 분사 장치를 한 번만 다시 묻고 채움", _x1.get("spray_device") == "finger_pump"
      and _x2["spray_device"] == "trigger" and len(_leg.vision.ASKED) - _n0 == 1, (_x1, len(_leg.vision.ASKED) - _n0))

# 24. 미리 읽기: 이미지 단위 동시 처리, 같은 주소는 한 번만, 실패한 것만 재시도
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _calls, _docs, _s3calls = [], [], []
    _data = {"A": {"notices": [1], "images": [{"cdnPath": "a.jpg"}, {"cdnPath": "shared.jpg"}], "main_image": "flaky.jpg"},
             "B": {"notices": [1], "images": [{"cdnPath": "shared.jpg"}, {"cdnPath": "dead.jpg"}, {"cdnPath": "cached.jpg"}]}}

    def _one(viid, paths):
        _calls.append(paths[0])
        if paths[0] == "dead.jpg" or (paths[0] == "flaky.jpg" and _calls.count("flaky.jpg") == 1):
            return []
        return [{"cdn_path": paths[0]}]
    _leg.vision.analyze_and_cache = _one
    _leg._image_cached = lambda p: p == "cached.jpg"
    _leg._load_s3_orig, _leg.index = _leg._load_s3, _data
    _leg.docp.ensure_doc_parsed = lambda v, s, fn: _docs.append(v)
    _leg.prewarm([{"viid": "A"}, {"viid": "B"}, {"viid": "A"}], workers=2, image_workers=4, wait=(0, 0))
    _t = _leg.timing
check("24 같은 주소는 한 번만, 캐시된 것은 건너뜀", _calls.count("shared.jpg") == 1 and _calls.count("a.jpg") == 1
      and "cached.jpg" not in _calls and _t["이미지 신규"] == 4 and _t["이미지 캐시"] == 1, (_calls, _t))
check("24 실패한 이미지만 재시도, 끝내 실패는 기록", _calls.count("flaky.jpg") == 2 and _calls.count("dead.jpg") == 3
      and _t["이미지 실패"] == 1 and _t["이미지 재시도"] == 3, (_calls, _t))
check("24 서류는 상품마다 한 번, 자료는 다시 조회하지 않게 보관", sorted(_docs) == ["A", "B"] and set(_leg._s3_memo) == {"A", "B"})

# 25. 작업자 결과표: N차 열은 가장 높은 차수를 읽고, 반려 유형은 사유에서 찾는다
_tb = lb._rows_from_table(["#", "Vendor Item Id", "Product Name", "Category", "1차 작업결과", "3차 작업결과", "2차 작업결과", "3차 사유", "3차 승인Detail"],
                          [[1, 111, "가", "고압가스", "Approve", "Reject", "Drop", "상세페이지 정보부족", "해당없음"]])
check("25 3차 열을 읽음 (1·2차보다 우선)", _tb == [{"viid": "111", "result": "Reject", "reason": "상세페이지 정보부족",
                                                "detail": "해당없음", "rg_cat": "고압가스", "name": "가"}], _tb)
check("25 반려 유형은 사유에서, 없으면 Category", lb.worker_check("상세페이지 정보부족", "고압가스") == ("공통", True)
      and lb.worker_check("등록불가 안내 (고압가스)", "DG/TG") == ("고압가스", True)
      and lb.worker_check("제품의 보관방법 확인 요청", "고압가스") == ("냉장냉동", True)
      and lb.worker_check("상품정보제공고시 변경 요청", "의료기기") == ("의료기기", True)
      and lb.worker_check("상품정보제공고시 변경 요청", "고압가스") == ("고압가스", False))

_tb2 = lb._rows_from_table(["#", "VIID", "상품명", "RG카테고리", "Display Category", "KANBAN판정", "KANBAN사유"],
                           [[3, 222, "나", "DG/TG", "생활용품>세제", "Reject", "확약서 보완 요청"]])
check("25 'RG카테고리' 열도 대기열 유형으로 읽음 (Display Category와 혼동하지 않음)", _tb2[0].get("rg_cat") == "DG/TG" and _tb2[0].get("result") == "Reject", _tb2)

# 25-3. 결과표: 짧은 판정 이유와 대상 근거
from onboard_check import report as rp  # noqa: E402
_res1 = {"id": "1", "final": "HOLD", "checks": [
    {"check": "ALL_ROOT", "name": "공통 검수", "verdict": "APPROVE", "findings": [{"verdict": "APPROVE", "message": "통과"}], "signals": []},
    {"check": "TG_ROOT", "name": "유해화학물질 (TG)", "verdict": "HOLD",
     "findings": [{"verdict": "HOLD", "message": "판단 불가(MSDS §3 CAS번호 조회?): facts.cas_tg_result MSDS 없음", "unknown": True}], "signals": ["신호"]}]}
_why, _basis = rp.summarize(_res1, {"legacy": {"categories": ["DG/TG(vision_dg:접착제(SDP텍스트))"]}})
check("25 결과표: 이유는 짧은 문장, 근거는 기존 엔진 분류", _why == "유해화학물질 (TG): MSDS §3 CAS번호 조회 확인 필요 (MSDS 없음)"
      and "vision_dg:접착제" in _basis, (_why, _basis))
_f, _rows = rp.build_rows({"1": _res1}, {}, {"1": {"verdict": "APPROVE", "reason": "대상아님"}})
_f2, _rows2 = rp.build_rows({"1": _res1}, {"1": {"legacy": {"verdict": ["APPROVE", "비대상", "PASS"]}}}, {"1": {"verdict": "APPROVE"}})
check("25 결과표: 기존 엔진 판정과 일치", _rows2[0]["기존 엔진"] == "APPROVE" and _rows2[0]["기존 일치"] == "O" and _f2[-3:] == ["기존 엔진", "기존 엔진 사유", "기존 일치"], _rows2)
check("25 결과표: 열 구성과 일치 표시", _f[:8] == ["VIID", "상품명", "새엔진", "판정 이유", "근거 문구", "판정 메모", "못 읽은 자료", "대상 근거"] and _rows[0]["일치"] == "X"
      and _rows[0]["TG_ROOT"] == "HOLD", _rows)

# 25-4. 의료기기 품목: 후보 찾기, 세 갈래 판단, 불일치 원인 집계
_off, _al = lb.load_md_items()
_names = {i[1] for i in json.load(open(os.path.join(HERE, "rules", "md_items.json"), encoding="utf-8"))["items"]}
check("25 품목 목록을 읽고, 일상 단어가 가리키는 품목명이 모두 목록에 있음", len(_names) > 2000 and _al
      and not [n for v in _al.values() for n in v if not n.startswith("(") and n not in _names], len(_names))
check("25 품목 후보: 일상 단어·품목명 그대로·무관한 상품", lb.md_item_hits("아기 콧물흡입기 1P")[0].startswith("콧물흡입기(")
      and lb.md_item_hits("가정용 전자 체온계") and lb.md_item_hits("여성 니트 가디건") == [], lb.md_item_hits("가정용 전자 체온계"))
check("25 품목 판단: 오인 문구가 없으면 통과", lb.md_item_status([], False, None, False) == ("품목아님", "")
      and lb.md_item_status(["보호대"], False, "MEDICAL", False)[0] == "품목아님"
      and lb.md_item_status(["보호대"], False, None, False)[0] == "품목아님"
      and lb.md_item_status(["보호대"], True, "MEDICAL", False)[0] == "품목_표시없음"
      and lb.md_item_status(["보호대"], True, "MEDICAL", True)[0] == "품목_표시있음"
      and lb.md_item_status([], True, "MEDICAL", False)[0] == "품목_표시없음"  # 품목표에 없어도 AI가 의료기기로 보면 확인 요청 (작업자 대조)
      and lb.md_item_status([], True, "UNSURE", False)[0] == "품목아님" and lb.parse_md_answer(" medical. ") == "MEDICAL")
# 33. 의료기기 유사 품목 + 오인 문구 → AI 답과 상관없이 증빙 요청. 오인 문구가 없으면 AI 답대로
check("33 유사 품목에 오인 문구가 있으면 증빙 요청", lb.md_item_status(["보호대"], True, "OTHER", False)[0] == "품목_오인문구"
      and lb.md_item_status(["보호대"], True, None, False)[0] == "품목_오인문구"
      and lb.md_item_status(["보호대"], True, "OTHER", True)[0] == "품목_표시있음"
      and lb.md_item_status(["보호대"], False, "OTHER", False)[0] == "품목아님"
      and lb.md_item_status([], True, "OTHER", False)[0] == "품목아님"
      and lb.md_mislead_words("무릎 통증 완화 보호대") == ["통증", "완화"] and lb.md_mislead_words("운동용 보호대") == [])
_mc = rp.mismatch_causes({"1": _res1, "2": dict(_res1, id="2")}, {"1": {"verdict": "APPROVE"}, "2": {"verdict": "APPROVE"}})
check("25 불일치 원인별 집계", _mc and _mc[0][0] == 2 and "유해화학물질" in _mc[0][1] and "확인 필요" in _mc[0][1], _mc)
_cl = pi.build({"name": "여성 니트 가디건", "notices": {"소재": "면"}, "image_texts": ["How to use: apply a small amount to clean hands", "Keep out of reach of children and store in a cool place"], "images_total": 1, "images_read": 1,
                "understand": {"product_type": "가디건"}})
_dt = pi.build({"name": "주방 세정제", "notices": {"품명": "세정제"}, "image_texts": ["CLEANER 500ML"], "images_total": 1, "images_read": 1,
                "understand": {"product_type": "세정제", "dg_tg_match": "세정제"}})
_ph = pi.build({"name": "여성 니트 가디건", "notices": {"소재": "면"}, "image_texts": ["2", "S M L"], "images_total": 1, "images_read": 1,
                "understand": {"product_type": "가디건"}})
check("25 한글 상세가 없을 때: 외국어 설명 문장만 있으면 반려(정보부족), 상표·짧은 문구('CLEANER 500ML')·사진뿐이면 대상이어도 통과 (수정 53)",
      _cl["facts"].get("sdp_quality") == "SDP부족" and _dt["facts"].get("sdp_quality") == "정상" and _ph["facts"].get("sdp_quality") == "정상",
      (_cl["facts"].get("sdp_quality"), _dt["facts"].get("sdp_quality"), _ph["facts"].get("sdp_quality")))

# 25-5. DG/TG 품목표
_L = lb.dgtg_lookup
check("25 품목표: 검수 대상 품목은 DG, TG 지정 품목만 TG", _L("방향제", "차량용 방향제")["kind"] == "DG" and not _L("방향제", "차량용 방향제")["tg"]
      and _L("유성페인트", "유성페인트 1L")["tg"] and _L(None, "자동차 배터리 80Ah")["tg"] and not _L(None, "자동차 배터리 AGM 70Ah")["tg"])
check("25 품목표: 승인·등록불가·조건부", _L("슬라임", "말랑이 슬라임")["kind"] == "APPROVE" and _L("니코틴", "니코틴 액상 30ml")["kind"] == "DROP"
      and _L("무니코틴", "무니코틴 전자담배")["kind"] == "DG" and _L("석고방향제", "석고방향제", "아로마 오일 증정")["kind"] == "DG"
      and _L("과탄산소다", "과탄산소다 1kg")["kind"] == "HOLD" and _L("과탄산소다", "과탄산소다 100% 1kg")["kind"] == "APPROVE"
      and _L("끈끈이", "바퀴 끈끈이 유인제")["kind"] == "DG" and _L("수성페인트", "수성 페인트")["kind"] == "APPROVE",
      [_L("과탄산소다", "과탄산소다 1kg"), _L("석고방향제", "석고방향제", "아로마 오일 증정")])
check("25 품목표: '스테인리스'·'테니스'는 스테인·니스로 보지 않음", not _L(None, "스테인리스 냄비")["tg"] and _L("니스", "테니스공 니스")["kind"] == "DG")
_dg_page = pi.build({"name": "차량용 방향제", "notices": {"품명": "방향제"}, "image_texts": ["방향제 사용법"], "images_total": 1, "images_read": 1,
                     "understand": {"product_type": "방향제", "dg_tg_match": "방향제"}})
check("25 품목표: 방향제는 TG 검사 안 함", _dg_page["facts"].get("gate_TG") is False and _dg_page["facts"].get("dg_verdict") == "REJECT", _dg_page["facts"].get("gate_TG"))

# 25-6. 사용법·금지문 문구, 화장품 향 제품, 소화기 부속품
_nr = lb.storage_not_rule
check("25 보관방법: 사용법·금지문·개봉 후는 보관방법 아님", _nr("냉동실에 넣으면 더 재미있게 놀 수 있어요") and _nr("냉장보관하지 마세요")
      and _nr("개봉 후 냉장보관") and not _nr("-18℃ 이하 냉동 보관") and not _nr("냉장고에 넣어 보관하세요"))
_toy = pi.build({"name": "말랑이 슬라임", "notices": {"품명": "완구"}, "image_texts": ["냉동실에 넣으면 더 재미있게 놀 수 있어요"],
                 "images_total": 1, "images_read": 1, "understand": {"product_type": "완구"}})
check("25 말랑이: 사용법 문구로 냉장냉동 대상이 되지 않음", _toy["facts"].get("gate_CF") is False, _toy["facts"].get("gate_CF"))
_cos = {"name": "탄력 세럼", "notices": {"화장품책임판매업자": "상세참조"}, "image_texts": ["세럼"], "images_total": 1, "images_read": 1,
        "understand": {"product_type": "세럼", "dg_tg_match": "세정제"}}
_dif = dict(_cos, name="퍼퓸 카 디퓨저", understand={"product_type": "차량용 디퓨저", "dg_tg_match": "디퓨저"})
check("25 화장품 고시: 일반 화장품은 위험물 제외, 향 제품(디퓨저)은 위험물 검수",
      pi.build(_cos)["facts"].get("gate_DG") is False and pi.build(_dif)["facts"].get("gate_DG") is True)
_acc = [r for r in lb.load_out_of_scope() if r["id"] == "FIRE_EXT_ACCESSORY"][0]
check("25 소화기 부속품: 거치대는 고압가스 면제, 소화기 세트는 면제 안 함",
      lb.oos_status(_acc, "차량용 소화기 고정 브라켓", "브라켓 12x22cm", False, "")[0] is True
      and lb.oos_status(_acc, "소화기 거치대 + 소화기 세트", "분말 소화약제 0.5kg", False, "")[0] is not True)

_qn = {"name": "모기기피제 스프레이", "notices": {"품목": "의약외품"}, "image_texts": ["모기기피제 6개월 이상"], "images_total": 1, "images_read": 1,
       "understand": {"product_type": "모기기피제", "dg_tg_match": "벌레기피제"}}
check("25 의약외품: 고시에만 있으면 위험물 제외 안 함", pi.build(_qn)["facts"].get("gate_DG") is True)
_qd = {"name": "모기기피제 스프레이", "notices": {"품목": "상세참조"}, "image_texts": ["의약외품 모기기피제"], "images_total": 1, "images_read": 1,
       "understand": {"product_type": "모기기피제", "dg_tg_match": "벌레기피제"}}
_hs = dict(_qd, name="손소독제 500ml", understand={"product_type": "손소독제", "dg_tg_match": "손소독제"})
check("25 의약외품 상세페이지 표시: 위험물 제외, 손소독제는 의약외품이어도 위험물 검수",
      pi.build(_qd)["facts"].get("gate_DG") is False and pi.build(_hs)["facts"].get("gate_DG") is True)

_nd = lb.NOT_DEVICE_RE
check("25 의료기기 아님 소명 표현", all(_nd.search(t) for t in ("본 제품은 의료기기가 아니다", "의료기기가 아닙니다", "의료기기 아님", "의료용이 아닌 공산품"))
      and not _nd.search("식약처 인증 의료기기"))

# 25-7. 상세 한글 정보 부족, 닦개 도구, 의료기기 후보 단어
_sp = pi.build({"name": "탄력 크림", "notices": {"품명": "크림"}, "image_texts": ["탄력 크림", "50ml"], "images_total": 2, "images_read": 2,
                "understand": {"product_type": "크림"}})
check("25 상세에 한글이 거의 없어도 외국어 설명이 아니면 통과 (수정 53: 사진 위주 상세는 정보부족 아님)", _sp["facts"].get("sdp_quality") == "정상", _sp["facts"].get("sdp_quality"))
_tl = [r for r in lb.load_out_of_scope() if r["id"] == "TOOL"][0]
check("25 닦개: 상품명이 '클리너'여도 상품 종류가 유리닦개면 도구, 워셔액이 있으면 면제 안 함",
      lb.oos_status(_tl, "자동차 유리 클리너 앞유리 세차용품", "실리콘 고무 날", False, "", ptype="유리닦개")[0] is True
      and lb.oos_status(_tl, "자동차 유리 클리너", "워셔액 500ml 증정", False, "", ptype="유리닦개")[0] is not True)
check("25 의료기기 후보: 자석 파스, 임테기, 관절 보호 패치", lb.md_item_hits("한일 동전 자석 자기 파스 100패치") and lb.md_item_hits("임신 알리기 임테기")
      and lb.md_item_hits("Allilo 손가락 관절 보호 패치"))

_kn = pi.build({"name": "수입 핸드크림", "notices": {"용량": "50ml", "제조국": "프랑스", "사용방법": "적당량을 손에 덜어 펴 바릅니다", "제조업자": "상세페이지 참조"},
                "image_texts": ["HAND CREAM SHEA BUTTER NOURISHING"], "images_total": 1, "images_read": 1, "understand": {"product_type": "핸드크림"}})
_kp = pi.build({"name": "수입 핸드크림", "notices": {"용량": "상품 상세페이지 참조", "제조국": "상세참조", "사용방법": "컨텐츠 참조"},
                "image_texts": ["How to use: apply a small amount to clean hands", "Keep out of reach of children and store in a cool place"], "images_total": 1, "images_read": 1, "understand": {"product_type": "핸드크림"}})
check("25 영문 상표·제품 이름뿐인 상세는 통과, 외국어 설명만 있으면 반려 (고시 한글과 상관없음: 수정 145)",
      _kn["facts"].get("sdp_quality") == "정상" and _kp["facts"].get("sdp_quality") == "SDP부족", (_kn["facts"].get("sdp_quality"), _kp["facts"].get("sdp_quality")))

# 25-8. 입점취소 문구, 위험물 표시 부정 문맥, 보관 온도·찬 곳
check("25 입점취소·판매종료 문구", lb.CANCEL_RE.search("[입점취소] 텀블러") and lb.CANCEL_RE.search("판매종료 상품") and not lb.CANCEL_RE.search("텀블러 500ml"))
check("25 위험물 표시: '해당없음·아님·비위험물'이 붙으면 표시로 보지 않음", lb.HAZARD_RE.search("제4류 제2석유류")
      and not lb.HAZARD_RE.search("위험물안전관리법: 제4류 해당없음") and not lb.HAZARD_RE.search("비위험물 (제4류 아님)"))
_tr = lb.storage_temp_rule
check("25 보관 온도: 상한 15℃ 이하·찬 곳은 냉장 보관, 0~30℃를 다 품지 못하는 범위는 등록불가, 사용법·개봉 후는 아님",
      _tr("2~10℃ 냉장 보관") and _tr("10℃ 이하에서 보관") and _tr("서늘하고 찬 곳에 보관") and _tr("영하 18도 이하 보관")
      and _tr("1~30℃ 실온 보관") and _tr("직사광선을 피하여 실온(1~35℃)에 보관") and not _tr("-1~30℃ 보관") and not _tr("0~30℃ 실온 보관") and not _tr("-10~50℃ 보관") and not _tr("25℃ 이하 보관") and not _tr("물 온도 10℃ 이하로 세탁") and not _tr("개봉 후 5℃ 이하 보관"))
_tp = pi.build({"name": "수제 쿠키", "notices": {"보관방법": "10℃ 이하에서 보관하세요"}, "image_texts": ["수제 쿠키 선물세트 정성으로 구운 쿠키입니다 맛있게 드세요 촉촉하고 고소한 맛"],
                "images_total": 1, "images_read": 1, "understand": {"product_type": "쿠키", "is_food": True}})
check("25 보관 온도 숫자로 냉장냉동 대상·보관방법 판단", _tp["facts"].get("gate_CF") is True and _tp["facts"].get("storage_class") == "DROP",
      (_tp["facts"].get("gate_CF"), _tp["facts"].get("storage_class")))

# 26. 반려동물용은 식품이 아니다 (사람이 먹는 것만 식품). 애매하면 고치지 않고 사람 확인
_ps = lambda *a: lb.pet_status(*a)[0]
check("26 반려동물용으로 확정", _ps("멍심환 150g", "반려동물 영양제") == "pet" and _ps("스프레이 밀렛 햄스터 간식", "건조 곡물") == "pet"
      and _ps("프리미엄 영양제", "영양제", "반려동물용품 > 강아지") == "pet" and _ps("연어 사료 2kg", "사료") == "pet")
check("26 동물 이름만 들어간 사람 식품은 식품 그대로", _ps("강아지 모양 쿠키 10개입", "쿠키") == "human"
      and _ps("고양이 캐릭터 초콜릿", "초콜릿") == "human" and _ps("고양이 발바닥 젤리", "젤리") == "human"
      and _ps("토끼 모양 과자", "강아지 모양 과자") == "human" and _ps("고기만두 1kg", "냉동만두") == "human")
check("26 알 수 없으면 불확실", _ps("고양이 혀 초콜릿", "초콜릿") == "unsure" and _ps("강아지 쿠키", "쿠키") == "unsure")
_fx = lb.fix_pet_food
check("26 확정일 때만 비식품으로 고침", _fx({"is_food": True, "product_type": "반려동물 영양제"}, "멍심환")["is_food"] is False
      and _fx({"is_food": True, "product_type": "쿠키"}, "강아지 모양 쿠키") == {"is_food": True, "product_type": "쿠키"}
      and _fx({"is_food": True, "product_type": "쿠키"}, "강아지 쿠키")["is_food"] is True
      and "_pet_unsure" in _fx({"is_food": True, "product_type": "쿠키"}, "강아지 쿠키")
      and _fx({"is_food": False, "product_type": "강아지 장난감"}, "강아지 공") == {"is_food": False, "product_type": "강아지 장난감"})
def _pp(name, ptype, texts, cat="", **kw):
    return pi.build(dict({"name": name, "category": cat, "notices": {"품명": ptype}, "image_texts": texts,
                          "images_total": 1, "images_read": 1, "understand": {"product_type": ptype, "is_food": True}}, **kw))
_p1, _p2, _p3, _p4 = (_pp("강아지 영양제 150g", "영양제", ["면역 영양제"]), _pp("강아지 영양제 150g", "영양제", ["직사광선을 피해 실온 보관"]),
                      _pp("강아지 모양 쿠키", "쿠키", ["버터 쿠키"]), _pp("강아지 쿠키", "쿠키", ["쿠키"]))
check("26 먹는 반려동물용: 비식품이지만 냉장냉동 대상", _p1["facts"].get("is_food") == "Non-food" and _p1["facts"].get("gate_CF") is True
      and _p1["facts"].get("gate_food") is False)
check("26 먹는 반려동물용: 보관방법이 없으면 통과 안 됨", _p1["facts"].get("nonfood_storage_class") == "조건부", _p1["facts"].get("nonfood_storage_class"))
check("26 먹는 반려동물용: 보관방법이 확인되면 통과", _p2["facts"].get("nonfood_storage_class") == "등록가능", _p2["facts"].get("nonfood_storage_class"))
check("26 사람 식품은 식품 그대로", _p3["facts"].get("is_food") == "Food" and _p3["facts"].get("gate_food") is True)
check("26 불확실하면 식품 여부를 확정하지 않음", "is_food" not in _p4["facts"] and "반려동물용인지" in _p4["unknown"].get("is_food", ""), _p4["unknown"])

# 27. 세트 상품은 이름만으로 막지 않고 구성품을 본다
check("27 구성품에 화학제품이 없는 세트는 면제", _ts("고압분사기 스프레이건 세트", "물 호스 연결 분사기 노즐 3종", False) == (True, ""))
check("27 구성품에 오일·세척제가 있으면 면제 안 함", _ts("에어건 세트", "에어건 본체 윤활 오일 1병 구성", False)[0] is None
      and "오일" in _ts("에어건 세트", "에어건 본체 윤활 오일 1병 구성", False)[1]
      and _ts("스프레이건 + 락카 페인트 세트", "", False)[0] is None)
check("27 세트인데 자료를 다 못 읽었으면 면제 안 함", _ts("스프레이건 세트", "", False, "이미지 3장 중 1장 분석 안 됨")[0] is None)

# 27-2. 세트·증정 상품은 구성품이 다른 유형의 대상인지도 살핀다 (판정은 그대로, 사람 확인만 추가)
_cw = {"set_words": ["세트", "증정"], "gates": {"gate_MD": {"label": "의료기기", "words": ["체온계"], "checks": ["MD_ROOT"]},
                                               "gate_HPG": {"label": "고압가스", "words": ["부탄"], "checks": ["HPG_ROOT"]}}}
_h = lb.component_watch("육아용품 세트", "체온계 1개 손수건 3장", {"gate_MD": False, "gate_HPG": False}, _cw)
check("27 세트 구성품에 의료기기 단어가 있으면 의료기기를 사람 확인으로", list(_h) == ["MD_ROOT"] and "체온계" in _h["MD_ROOT"], _h)
check("27 세트가 아니거나 이미 대상이면 추가하지 않음", lb.component_watch("체온계", "체온계", {"gate_MD": False}, _cw) == {}
      and lb.component_watch("캠핑 세트", "부탄 가스", {"gate_MD": False, "gate_HPG": True}, _cw) == {})
_set = pi.build({"name": "캠핑 버너 세트", "notices": {"품명": "버너"}, "image_texts": ["버너 본체", "구성품: 락카 스프레이 1개"],
                 "images_total": 2, "images_read": 2, "understand": {"product_type": "버너"}})
_noset = pi.build({"name": "캠핑 버너", "notices": {"품명": "버너"}, "image_texts": ["버너 본체", "락카 도장 마감"],
                   "images_total": 2, "images_read": 2, "understand": {"product_type": "버너"}})
check("27 실제 규칙표: 세트 구성품 단어로 위험물 확인 요청", "락카" in _set["holds"].get("DG_ROOT", "") and _noset["holds"] == {}, _set["holds"])
_mk = pi.build({"name": "녹 제거제 + 브러쉬 SET", "notices": {"품목": "녹제거제", "수입자, 제조국 및 제조사": "에어졸플러스, 대한민국"},
                "image_texts": ["트리거 스프레이", "브러쉬 증정"], "images_total": 2, "images_read": 2, "understand": {"product_type": "녹 제거제"}})
_mk2 = pi.build({"name": "녹 제거제 + 브러쉬 SET", "notices": {"품목": "녹제거제", "구성": "에어졸 윤활제 1캔 포함"},
                 "image_texts": ["트리거 스프레이"], "images_total": 1, "images_read": 1, "understand": {"product_type": "녹 제거제"}})
check("27 회사 이름에 든 단어는 구성품으로 보지 않음", "HPG_ROOT" not in _mk["holds"] and "에어졸" in _mk2["holds"].get("HPG_ROOT", ""), (_mk["holds"], _mk2["holds"]))
_er = Engine({"version": "t", "checks": [{"id": "A", "name": "가", "triggers": [{"label": "신호", "when": {"true": "facts.g"}}], "start": "n",
                                          "nodes": {"n": {"if": {"always": True}, "then": {"verdict": "DROP", "rule_id": "r", "message": "등록불가"},
                                                          "else": {"verdict": "APPROVE", "rule_id": "r2", "message": "통과"}}}}]})
_r1 = _er.run({"id": "1", "facts": {"g": False}, "holds": {"A": "구성품 확인 필요"}})
_r2 = _er.run({"id": "2", "facts": {"g": True}, "holds": {"A": "구성품 확인 필요"}})
_r3 = _er.run({"id": "3", "facts": {"g": False}})
check("27 엔진: 사람 확인 요청은 통과만 HOLD로 올리고 등록불가는 그대로", _r1["final"] == "HOLD" and "구성품 확인 필요" in _r1["violations"][0]["message"]
      and _r2["final"] == "DROP" and _r3["final"] == "APPROVE", (_r1["final"], _r2["final"], _r3["final"]))

# 28. 비교: 대상 여부를 먼저 보고, 엔진이 더 잡은 건은 '작업자확인'으로 센다
check("28 작업자가 본 대상 범위", lb.worker_scope("APPROVE", "대상아님(SDP)", "담배 갑", "고압가스", "") == ("", "고압가스")
      and lb.worker_scope("APPROVE", "증빙검수후판매가능", "확약서+라벨", "DG/TG", "") == ("DG/TG", "")
      and lb.worker_scope("REJECT", "상세페이지 정보부족", "해당없음", "고압가스", "공통") == ("공통", ""))
def _cr(v, app=True): return {"verdict": v, "applicable": app, "findings": [], "degraded": False, "why_not": ""}
_res = {"1": {"id": "1", "final": "HOLD", "checks": [dict(_cr("APPROVE"), check="ALL_ROOT"), dict(_cr("HOLD"), check="DG_ROOT"), dict(_cr("NA", False), check="HPG_ROOT")]},
        "2": {"id": "2", "final": "HOLD", "checks": [dict(_cr("APPROVE"), check="ALL_ROOT"), dict(_cr("HOLD"), check="DG_ROOT"), dict(_cr("NA", False), check="HPG_ROOT")]},
        "3": {"id": "3", "final": "APPROVE", "checks": [dict(_cr("APPROVE"), check="ALL_ROOT"), dict(_cr("NA", False), check="DG_ROOT"), dict(_cr("NA", False), check="HPG_ROOT")]}}
_wk = {"1": {"verdict": "APPROVE", "checks": set(), "applicable": {"DG_ROOT"}, "not_applicable": set()},
       "2": {"verdict": "APPROVE", "checks": set(), "applicable": set(), "not_applicable": {"DG_ROOT"}},
       "3": {"verdict": "DROP", "checks": {"HPG_ROOT"}, "applicable": {"HPG_ROOT"}, "not_applicable": set()}}
_rp = cmp.compare(_res, _wk, ["ALL_ROOT", "DG_ROOT", "HPG_ROOT"])
check("28 대상일치·작업자확인·대상놓침을 나눠 셈", _rp["scope"]["DG_ROOT"] == {"대상일치": 1, "작업자확인": 1}
      and _rp["scope"]["HPG_ROOT"] == {"대상놓침": 1} and _rp["per_check"]["HPG_ROOT"].get("놓침") == 1, _rp["scope"])
_rp2 = cmp.compare({"1": _res["1"]}, {"1": {"verdict": "REJECT", "checks": {"ALL_ROOT"}, "applicable": {"ALL_ROOT"}, "not_applicable": set()}}, ["ALL_ROOT", "DG_ROOT", "HPG_ROOT"])
check("28 작업자 정보부족 ↔ 엔진 자료 부족 보류는 같은 방향", _rp2["per_check"]["ALL_ROOT"] == {"보류": 1}, _rp2["per_check"])
check("28 요약에 대상 여부 표가 나옴", "대상 여부" in cmp.summary_text(_rp) and "작업자확인" in cmp.summary_text(_rp))

# 14. 구조 추출: 값이 새어 나가지 않는다
with tempfile.TemporaryDirectory() as d:
    for i in range(3):
        with open(os.path.join(d, f"비밀파일{i}.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "비밀상품명", "price": 12345, "kind": "gas", "imgs": [{"url": "http://secret.example/a"}],
                       "by_id": {"1000001": {"ok": True}, "1000002": {"ok": False}, "1000003": {"ok": None}}}, f)
    out = sd.dump(d, show=["kind"])
    leaked = [w for w in ("비밀상품명", "12345", "secret.example", "1000001", "비밀파일") if w in out]
    check("14 값, 파일명, ID 키가 안 나옴", not leaked, leaked)
    check("14 키와 타입은 나옴", "name: str" in out and "imgs[].url: str" in out and "by_id.<키 3개>.ok: bool | null" in out, out)
    check("14 지정한 키만 값 종류 표시", "kind = 'gas'" in out, out)

# 34. 서류 항목별 기준 (doc_rules): 확약서 요소, MSDS 15번·9번, 동일제품확약서, 고압가스확인서, 공문, 문구
from onboard_check import doc_rules as dr  # noqa: E402

def _d(**k):
    return dr.clean_detail(dict({"kind": "other"}, **k))

_pl = _d(kind="chem_pledge", seal="stamp", ids=["111", "222"], maker="가나화학", pages_complete="yes")
_lb = _d(kind="label", maker="가나화학")
check("34 화학물질첨부확약서: 도장+상품번호+제조사+라벨이면 완전", dr.chem_pledge_state([_pl, _lb], ["222"])[0] == "완전")
check("34 확약서: 자필 서명만 있으면 불완전", dr.chem_pledge_state([_d(kind="chem_pledge", seal="signature", ids=["222"], maker="가"), _lb], ["222"])[0] == "불완전")
check("34 확약서: 상품 번호가 없으면 불완전, 다른 번호만 있어도 불완전(보완 요청)",
      "상품목록" in dr.chem_pledge_state([_d(kind="chem_pledge", seal="stamp", maker="가"), _lb], ["222"])[1]
      and dr.chem_pledge_state([_d(kind="chem_pledge", seal="stamp", maker="가", ids=["999"]), _lb], ["222"])[0] == "불완전"
      and "상품목록에 없음" in dr.chem_pledge_state([_d(kind="chem_pledge", seal="stamp", maker="가", ids=["999"]), _lb], ["222"])[1])
check("34 동일제품확약서: 다른 번호만 있으면 누락(보완 요청), 직인 불명은 확인 불가",
      dr.same_pledge_state([_d(kind="same_pledge", seal="stamp", ids=["999"], product_names=["가"], seller="나")], ["222"])[0] == "bad"
      and dr.same_pledge_state([_d(kind="same_pledge", seal="unclear", ids=["222"], product_names=["가"], seller="나")], ["222"])[0] == "unsure")
check("34 확약서: 일부 쪽만·제조사 없음·라벨 없음은 불완전",
      dr.chem_pledge_state([_d(kind="chem_pledge", seal="stamp", ids=["222"], maker="가", pages_complete="no"), _lb], ["222"])[0] == "불완전"
      and dr.chem_pledge_state([_d(kind="chem_pledge", seal="stamp", ids=["222"]), _lb], ["222"])[0] == "불완전"
      and dr.chem_pledge_state([_pl], ["222"])[0] == "불완전")
check("34 라벨에 그림문자가 있는데 MSDS 없음 → MSDS 요청", dr.chem_pledge_state([_pl, _d(kind="label", maker="가", label_ghs=True)], ["222"])[0] == "MSDS요청")
check("34 MSDS 15번: 제품 전체 유별은 석유류, 성분별 표시는 석유류 아님",
      dr.msds_state([_d(kind="msds", msds15_dg="class", msds15_dg_text="제4류 제2석유류")])[0] == "석유류"
      and dr.msds_state([_d(kind="msds", msds15_dg="substance_only", msds15_dg_text="에탄올: 제4류 알코올류")])[0] == "자료없음"
      and dr.msds_state([_d(kind="msds", msds15_dg="class", msds15_dg_text="제4류 제2석유류 해당없음")])[0] != "석유류")
check("34 MSDS 9번: 15번이 자료없음일 때 인화점 250도 미만이면 등록불가, 이상이면 비위험물",
      dr.msds_state([_d(kind="msds", msds15_dg="no_data", flash_c=61)])[0] == "인화점위험"
      and dr.msds_state([_d(kind="msds", msds15_dg="blank", flash_text="인화점: 260 ℃")])[0] == "비위험물"
      and dr.msds_state([_d(kind="msds", msds15_dg="no_data", flash_text="자료없음")])[0] == "자료없음"
      and dr.msds_state([_d(kind="msds", msds15_dg="not_applicable", msds15_dg_text="해당없음")])[0] == "비위험물"
      and dr.msds_state([_lb])[0] is None)
_sp = _d(kind="same_pledge", seal="stamp", ids=["222"], product_names=["세정제"], seller="나다상사")
check("34 동일제품확약서: 없음·요소 누락·완전", dr.same_pledge_state([_lb], ["222"])[0] == "missing"
      and dr.same_pledge_state([_d(kind="same_pledge", seal="none", ids=["222"], product_names=["a"], seller="b")], ["222"])[0] == "bad"
      and dr.same_pledge_state([_sp], ["222"])[0] == "ok")
check("34 MSDS 15번 화학물질관리법에 유독물질 해당이면 TG", dr.tg_stated([_d(kind="msds", chem_law_toxic="yes", chem_law_text="유독물질 해당")])
      and not dr.tg_stated([_d(kind="msds", chem_law_toxic="no", chem_law_text="해당없음")]))
_gc = dict(kind="gas_cert", issuer="가나", ids=["222"], pressure_mpa=0.1, pressure_text="0.1MPa", gas_type="compressed", gas_reason="펌프식")
check("34 고압가스확인서: 압력초과·요소 누락·정상", dr.gas_cert_state(_d(**dict(_gc, pressure_mpa=1.2)), ["222"])[0] == "압력초과"
      and dr.gas_cert_state(_d(**dict(_gc, gas_reason="")), ["222"])[0] == "보완필요"
      and dr.gas_cert_state(_d(**dict(_gc, ids=[])), ["222"])[0] == "보완필요"
      and dr.gas_cert_state(_d(**_gc), ["222"])[0] == "비고압가스")
_lt = dict(kind="letter", issuer="가나식품", issuer_role="manufacturer", room_temp_quote="실온 보관 가능", ids=["222"])
check("34 실온보관 공문: 판매자 발행·번호 불일치는 불완전, 보고서 또는 '보고서 없음' 문구가 있어야 완전",
      dr.food_doc_state([_d(**dict(_lt, issuer_role="seller"))], ["222"])[0] == "서류 불완전"
      and dr.food_doc_state([_d(**dict(_lt, ids=["9"]))], ["222"])[0] == "서류 불완전"
      and dr.food_doc_state([_d(**_lt)], ["222"])[0] == "서류 불완전"
      and dr.food_doc_state([_d(**dict(_lt, no_report_phrase=True))], ["222"])[0] == "서류 완전"
      and dr.food_doc_state([_d(**_lt), _d(kind="mfg_report")], ["222"])[0] == "서류 완전")
check("34 허가번호 전체 형식", dr.find_license("품목허가번호 제허 12-345 호") and not dr.find_license("제허 12345") and not dr.find_license("KC 인증번호 12-345"))
check("34 고압가스 문구 6종", dr.hpg_phrases("용기제조자: 가나 / 충전가스명: LPG / 자체검사필") == ["용기제조자", "충전가스명", "자체검사필"]
      and dr.hpg_phrases("고압가스 아님, 펌프식 분무기") == [])
_ex = dr.ext_label("제조자: 가나소방 ABC 분말소화기 형식승인번호: 소19-12 약제중량 0.5kg")
check("34 소화기 라벨 4요소", all(_ex.values()) and not dr.ext_label("소화기 스티커")["형식승인번호"], _ex)
check("34 인용 확인과 이어 쓴 보관 문구", dr.quote_in("통증 완화에 도움", "무릎 통증완화에 도움을 줍니다") and not dr.quote_in("관절염 치료", "편안한 착용감")
      and lb.STORAGE_ALT_RE.search("냉장 또는 실온 보관") and not lb.STORAGE_ALT_RE.search("실온 보관. 개봉 후 냉장"))

# 35. 도구 면제: 상품명이 '클리너·세척'처럼 애매해도 도구 근거가 있으면 도구로 보고, 약품·액체 근거가 있으면 면제하지 않는다
_tool = next(r for r in lb.load_out_of_scope() if r["id"] == "TOOL")
_nm = "자동차 유리 클리너 앞유리 세척 차량 세차용품"
check("35 이름이 애매한 도구: 극세사 패드·손잡이 근거로 면제, '워셔액 없이도'는 막지 않음",
      lb.oos_status(_tool, _nm, "극세사 패드로 닦아요 손잡이 각도 조절 워셔액 없이도 깨끗하게", False, ptype="차량용 앞유리 클리너")[0] is True
      and lb.oos_status(_tool, _nm, "앞유리 닦기", False, ptype="자동차 유리 청소 브러시")[0] is True)
check("35 액체·약품이 든 것은 면제 안 함 (용량, 세정제, 발수코팅 앰플)",
      lb.oos_status(_tool, _nm, "유리 세정제 500ml 뿌리고 닦아내세요 패드", False)[0] is None
      and lb.oos_status(_tool, _nm, "Sealed glass ampoule See box and/or MSDS 펠트 패드 발수 코팅", False)[0] is None
      and lb.oos_status(_tool, _nm, "패드 1000ml", False)[0] is None
      and lb.oos_status(_tool, "에어 스프레이건", "컵 용량 600ml", False)[0] is True
      and lb.oos_status(_tool, _nm, "깨끗한 유리", False, ptype="유리 세정제")[0] is False)
check("35 '없이·별도'가 붙으면 들어 있지 않은 것으로 봄", not lb._mentioned("세정제", "세정제 별도 구매") and lb._mentioned("세정제", "세정제 포함"))

# 36. 상세 이미지에만 의료기기 품목·허가번호가 있는 상품 (상품명 '자기발생파스', 고시는 일반 양식)
_mt = "의료용 자기 발생기 근육 통증완화 제품명 영구자석 자기발생기 제조업허가번호 633호 품목허가번호 제호 97-4호 사용목적 혈액순환개선"
check("36 품목 후보를 상세 글자에서도 찾고, 의료기기 맥락의 허가번호 문구만 인정",
      lb.md_item_hits("영구 자석 자기발생파스 100개입", _mt) and dr.LICENSE_PHRASE_RE.search(_mt)
      and not dr.LICENSE_PHRASE_RE.search("KC 인증번호 R-R-abc-123 통신판매업 신고번호 2020-서울"))

# 37. 의료기기 라벨 기준 (가이드 Q&A): 상세는 실물 라벨 사진만, 기재사항 글자·도안은 구비서류가 있어야 인정
_pj = json.load(open(os.path.join(HERE, "rules", "legacy_patch.json"), encoding="utf-8"))
check("37 의료기기 라벨: AI가 실물·도안·기재사항 글자를 구분하고, 실물 라벨 없음/라벨 미확인은 반려",
      '"md_label": "real|design|text|none|unclear"' in lb.MD_LABEL_ONLY_PROMPT
      and {"도안 라벨만", "라벨 미확인"} <= set(_pj["nodes"]["MD_LABEL_CHECK"]["cases"]))

# 38. 이미지 일부를 못 읽어도 근거 단어가 없으면 CF·HPG·TF 대상 아님 (스포이드 세럼 사례)
_se = "샴페인세럼 모공 탄력 케어 40ml 스포이드로 적당량을 덜어 바릅니다"
check("38 근거 단어: 세럼은 냉장·가스·화약 단어 없음, 미스트·폭죽·냉장보관은 걸림",
      not lb.COLD_WORD_RE.search(_se) and not lb.GAS_WORD_RE.search(_se) and not lb.FIRE_WORD_RE.search(_se)
      and lb.GAS_WORD_RE.search("샴페인 미스트") and lb.FIRE_WORD_RE.search("파티 폭죽") and lb.COLD_WORD_RE.search("개봉 후 냉장보관"))

# 39. '신나'(시너)는 '신나는', '신나게'로 쓰이면 위험물 단어로 보지 않음
check("39 신나: '신나는 여름' 무시, '신나 희석제'는 걸림",
      not lb.has_word("신나", "신나는 여름 물놀이 선크림") and lb.has_word("신나", "신나 희석제 1L")
      and not lb.component_watch("선크림 2종 세트", "신나게 놀아도 지워지지 않는", {"gate_DG": False}))

# 40. 스포이드 용기는 미스트·스프레이 단어가 있어도 고압가스 면제 (가스·분사제 표기, 에어로졸 캔이면 아님)
_im = [{"spray_device": "none", "aerosol_can": False}]
check("40 스포이드: 미스트 단어가 있어도 고압가스 면제, 분사제 표기가 있으면 면제 아님",
      lb.hpg_recheck(["gemini_aerosol"], _im, "샴페인 미스트 세럼", "스포이드로 덜어 쓰세요 미스트처럼 산뜻")[0] == "pass"
      and lb.hpg_recheck(["gemini_aerosol"], _im, "샴페인 미스트 세럼", "스포이드 분사제 LPG")[0] != "pass")

# 41. 단어로 걸린 것을 AI가 문맥으로 다시 판단 (word_judge): 근거 문장이 원문에 있고 그 단어가 들어 있을 때만 취소
from onboard_check import word_judge as wj
_wt = "선크림 2종 세트 비타민과 시너지 효과로 촉촉하게 그리스 산 올리브 추출물"
_wa = wj.clean_answer({"words": {"시너": {"use": "other", "quote": "비타민과 시너지 효과로"},
                                  "그리스": {"use": "other", "quote": "원문에 없는 문장 그리스"},
                                  "본드": {"use": "real", "quote": "본드"}}}, ["시너", "그리스", "본드"], _wt)
check("41 단어 문맥 판단: 근거가 확인된 '시너'만 취소, 지어낸 근거·real은 취소 안 함",
      wj.cancelled(_wa) == {"시너"} and "시너지" in wj.build_prompt("선크림", "화장품", "x", ["시너"], _wt)
      and wj.clean_answer("이상한 답", ["시너"], _wt) == {})
_fake = lambda words, meaning, text: wj.cancelled(wj.clean_answer(
    {"words": {w: {"use": "other", "quote": "비타민과 시너지 효과로"} for w in words}}, words, text))
check("41 구성품 확인: AI가 '시너지'로 확인하면 보류 안 함, AI가 없으면 지금처럼 보류",
      not lb.component_watch("선크림 2종 세트", _wt[:30], {"gate_DG": False, "gate_TG": False}, judge=_fake)
      and lb.component_watch("선크림 2종 세트", _wt[:30], {"gate_DG": False, "gate_TG": False})
      and lb.component_watch("선크림 2종 세트", _wt, {"gate_DG": False, "gate_TG": False}, judge=_fake))  # '그리스'는 근거가 없어 남는다
_tool = next(r for r in lb.load_out_of_scope() if any("브러시" in w for w in r.get("type_any", [])))
_tt = "극세사 패드 유리닦이 논슬립 코팅 손잡이로 편하게"
_fake2 = lambda words, meaning, text: wj.cancelled(wj.clean_answer(
    {"words": {"코팅": {"use": "other", "quote": "논슬립 코팅 손잡이로"}}}, words, text))
check("41 도구 면제: '코팅 손잡이'는 AI 확인 후 면제, AI가 없으면 확정 안 함",
      lb.oos_status(_tool, "자동차 유리 클리너 세차용품", _tt, False, judge=_fake2)[0] is True
      and lb.oos_status(_tool, "자동차 유리 클리너 세차용품", _tt, False)[0] is None)

# 42. 스포이드 용기를 이미지에서 본 경우에도 고압가스 면제
check("42 이미지의 스포이드 답으로 고압가스 면제",
      "dropper" in lb.SPRAY_ONLY_PROMPT
      and lb.hpg_recheck(["gemini_aerosol"], [{"spray_device": "dropper", "aerosol_can": False}], "미스트 세럼", "산뜻한 미스트 제형")[0] == "pass")

# 43. 정답 세트: 기준과 비교해 새로 맞은 것·새로 틀린 것을 가른다
from onboard_check import regress as rg
_res = lambda f, dg: {"final": f, "checks": [{"check": "DG_ROOT", "verdict": dg}]}
_base = rg.snapshot({"1": _res("HOLD", "HOLD"), "2": _res("APPROVE", "NA"), "3": _res("REJECT", "REJECT")},
                    {"1": {"verdict": "approve"}, "2": {"verdict": "APPROVE"}, "3": {"verdict": "REJECT"}})
_now = rg.snapshot({"1": _res("APPROVE", "NA"), "2": _res("REJECT", "REJECT"), "3": _res("REJECT", "REJECT"), "4": _res("DROP", "DROP")})
_rep = rg.diff(_base, _now)
check("43 정답 세트 비교: 일치 2/3 → 2/3, 새로 맞음 1, 새로 틀림 1, 새 상품 1",
      _rep["before"] == (2, 3) and _rep["after"] == (2, 3)
      and [(r["구분"], r["id"]) for r in _rep["rows"]] == [("새로 틀림", "2"), ("새로 맞음", "1"), ("새 상품", "4")]
      and "DG_ROOT HOLD→NA" in _rep["rows"][1]["바뀐 유형"] and "새로 틀림" in rg.summary_text(_rep))
from onboard_check import report as rpt
_gf = ["VIID", "상품명", "새엔진", "판정 이유"]
_gr = [{"VIID": k, "새엔진": v["final"]} for k, v in _now.items()]
_gf = rpt.add_golden(_gf, _gr, _rep)
check("43 결과표에 '지난 판정'·'변화' 열이 새엔진 옆에 붙음",
      _gf == ["VIID", "상품명", "새엔진", "지난 판정", "변화", "판정 이유"]
      and [(r["VIID"], r["지난 판정"], r["변화"]) for r in _gr]
      == [("1", "HOLD", "새로 맞음"), ("2", "APPROVE", "새로 틀림"), ("3", "REJECT", ""), ("4", "", "새 상품")])

# 44. 구성품 확인은 구성품 표시 가까이 또는 수량과 함께 나열된 단어만 (기능 설명 제외)
_cw2 = {"set_words": ["세트", "+"], "gates": {"gate_DG": {"label": "위험물", "words": ["접착제", "연료", "세정제"], "checks": ["DG_ROOT"]}}}
check("44 구성품: 기능 설명의 단어는 보류 안 함, 구성품 표시 가까이·수량 나열은 보류",
      lb.component_watch("다용도 수건 거치대 세트", "벽에 붙이는 방식 별도의 강력 접착제 없이도 단단히 고정됩니다 욕실 주방 어디든", {"gate_DG": False}, _cw2) == {}
      and lb.component_watch("캠핑 버너 세트", "구성: 버너 본체, 고체 연료 2개, 받침대", {"gate_DG": False}, _cw2) != {}
      and lb.component_watch("붓 세트", "유화 붓 5자루 세정제 1병", {"gate_DG": False}, _cw2) != {})

# 45. 의료기기 아님 소명 표현을 넓게 인정
check("45 소명 표현: '의료기기로 허가받은 제품이 아닙니다', '공산품', '치료 목적이 아닌'",
      all(lb.NOT_DEVICE_RE.search(x) for x in ["본 제품은 의료기기로 허가받은 제품이 아닙니다", "본 제품은 공산품으로", "질병 치료를 목적으로 하지 않습니다",
                                              "의학적 효능을 보장하지 않습니다", "의료기기가 아닙니다"])
      and not any(lb.NOT_DEVICE_RE.search(x) for x in ["의료기기 허가 제인 12-345호", "의료용 실리콘 소재"]))

# 46. 피해야 할 온도를 적은 문장은 보관방법이 아님 (비식품 탈취제 등록불가 오판 사례)
check("46 '저온(0℃ 이하)을 피하여'는 보관 지시 아님, '0~10℃ 냉장 보관'은 그대로",
      lb.storage_not_rule("직사광선, 고온(30℃ 이상) 및 저온(0℃ 이하)을 피하여 보관하십시오") == "피해야 할 온도 문구"
      and lb.storage_temp_rule("직사광선, 고온(30℃ 이상) 및 저온(0℃ 이하)을 피하여 보관하십시오") == ""
      and lb.storage_not_rule("0~10℃ 냉장 보관, 직사광선을 피해 주세요") == ""
      and lb.storage_temp_rule("0~10℃ 냉장 보관") != "")

# 47. 세트 수량('3세트')은 세트 상품이 아니고, 상품명의 본품 단어는 구성품이 아님
_cw3 = {"set_words": ["세트", "+", "증정"], "gates": {"gate_DG": {"label": "위험물", "words": ["탈취제", "락카", "오일"], "checks": ["DG_ROOT"]}}}
check("47 '신발 탈취제 80g, 3세트'는 보류 안 함, '스프레이건 + 락카 세트'·'에어건 세트(구성: 오일 1병)'는 보류",
      lb.component_watch("신발장 탈취제, 80g, 3세트", "탈취제 습기 제거제 사용상 주의사항", {"gate_DG": False}, _cw3) == {}
      and lb.component_watch("신발장 탈취제 10팩 세트", "탈취제", {"gate_DG": False}, _cw3) == {}
      and lb.component_watch("스프레이건 + 락카 페인트 세트", "", {"gate_DG": False}, _cw3) != {}
      and lb.component_watch("에어건 세트", "구성: 에어건 본체, 윤활 오일 1병", {"gate_DG": False}, _cw3) != {})

# 48. 공개 페이지: 이미지 일부를 못 읽어도 근거 단어가 없으면 냉장냉동·꽃불류 보류 안 함
_pp = pi.build({"name": "리필 향수공병 5ml", "notices": {"품명": "공병"}, "image_texts": ["고운 분사력으로 미스트를 뿌리듯이", "손쉬운 충전 방법"],
                "images_total": 5, "images_read": 4, "understand": {"product_type": "빈 용기"}})
_pc = pi.build({"name": "아이스 젤리", "notices": {"품명": "젤리"}, "image_texts": ["냉동 보관"], "images_total": 5, "images_read": 4,
                "understand": {"product_type": "간식"}})
check("48 일부 미판독: 냉장·불꽃 단어가 없으면 대상 아님 확정, 냉동 단어가 있으면 그대로",
      _pp["facts"].get("gate_CF") is False and _pp["facts"].get("tf_status") == "비화약류" and _pp["facts"].get("nonfood_storage_class") == "등록가능"
      and _pc["facts"].get("gate_CF") is True, (_pp["facts"].get("gate_CF"), _pp["facts"].get("tf_status"), _pp["facts"].get("nonfood_storage_class")))

# 49. 승인 품목(제습제)이어도 상품명이 DG 품목(탈취제)이기도 하면 DG 검수
check("49 '신발장 탈취제'를 AI가 '제습제'로 골라도 DG 검수, 그냥 제습제는 승인",
      lb.dgtg_lookup("제습제", "발냄새 제거 신발장 탈취제 10팩 세트")["kind"] == "DG"
      and lb.dgtg_lookup("제습제", "옷장 제습제 대용량 10개")["kind"] == "APPROVE")

# 50. 상세 설명 글(HTML)에서 보관방법 문장 찾기 (가이드: 대표·추가 이미지, 상세페이지, 라벨에서 확인되면 서류 요청 안 함)
check("50 상세 글의 보관방법 문장", lb.storage_sentence("<p>국내산 쌀 100%</p><p>개봉 전후 직사광선을 피해 실온에서 보관하세요</p>") == "개봉 전후 직사광선을 피해 실온에서 보관하세요"
      and lb.storage_sentence("<p>보관이 편리한 지퍼백</p>") == "")

# 51. 성인용품의 '마사지기·진동' 광고와 '의료용 실리콘' 재질 설명은 의료기기 오인 근거가 아님
check("51 딜도 '진동 마사지기'는 품목 후보 아님, 윤활제는 그대로, '의료용 실리콘'은 효능 문구 아님",
      lb.md_item_hits("리얼 딜도 진동 마사지기") == [] and lb.md_item_hits("진동 마사지기 어깨 안마")
      and lb.md_item_hits("딜도 세트 마사지젤 윤활제") and lb.md_mislead_words("의료용 실리콘 소재로 안전") == []
      and lb.md_mislead_words("의료용 등급 실리콘") == [] and lb.md_mislead_words("근육통 완화 의료용 패치") != [])

# 52. '실온보관 / 개봉후 냉장보관'은 실온, 배송 안내의 '냉동된 제품…아이스박스'는 보관방법 아님
check("52 개봉 후 냉장 문구는 앞의 실온으로, 배송 안내는 보관방법 아님",
      lb.storage_before_open("실온보관 / 개봉후 냉장보관") == "실온보관"
      and lb.storage_before_open("냉장보관 / 개봉후 빨리 드세요") == ""
      and lb.storage_not_rule("냉동된 제품이 아이스팩과 함께 아이스박스에 담겨 배송") == "배송 안내 문구"
      and lb.storage_not_rule("냉동 보관 (아이스박스 배송)") == ""
      and lb.storage_not_rule("-18℃ 이하 냉동보관") == "")

# 53. 원재료 줄의 'OO산' 원산지 (주재료 석류 등)
check("53 원재료 줄 'OO산'을 원산지로 읽고 구연산·수입산은 제외",
      lb.ingredient_origins("올리브오일 60%(스페인산), 석류착즙액 40%(튀르키예산, 석류 100%)", "석류") == ["튀르키예"]
      and lb.ingredient_origins("석류농축액(이란산), 구연산", "석류") == ["이란"]
      and lb.ingredient_origins("석류추출물(수입산), 구연산, 엽산", "석류") == [])

# 54. '주사기 물총'처럼 모양·놀이 말 앞의 의료기기 단어는 품목 후보·구성품 아님
check("54 '주사기 물총'은 의료기기 품목 후보 아님, '일회용 주사기 10개'는 그대로",
      lb.md_item_hits("회오리 분수 주사기 물총 1+1") == [] and lb.md_item_hits("일회용 주사기 10개")
      and lb.md_lookalike("주사기", "주사기 물총 주사기형 장난감") and not lb.md_lookalike("주사기", "주사기 물총 + 주사기 1개")
      and lb.md_item_hits("청진기 장난감 병원놀이") == [] if lb.md_item_hits("청진기") else True)

# 55. 시트세제는 고체세제처럼 승인 품목 (캡슐 표기가 있으면 DG 검수)
check("55 시트세제 승인, 캡슐 표기 시 DG",
      lb.dgtg_lookup("세탁세제", "독일 과학 시트세제 140매")["kind"] == "APPROVE"
      and lb.dgtg_lookup("세탁세제", "캡슐세제 시트세제 겸용")["kind"] == "DG")

# 56. 사진 소품·배경 장식 영문(종이봉투 프랑스어, 타이포 문구)은 외국어 설명으로 세지 않음
_deco = pi.build({"name": "여성 프렌치 원피스", "notices": {"소재": "상세페이지 참조"},
                  "image_texts": ["Le sac en papier Ce sac est fabriqué à partir de papier végétal 100% naturel. Ne le jetez pas. Il peut servir plus",
                                  "Have a nice day with my lovely friends"], "images_total": 3, "images_read": 3, "understand": {"product_type": "원피스"}})
check("56 배경 장식 영문은 정보부족 아님, 사용법·주의 영문은 정보부족",
      _deco["facts"].get("sdp_quality") == "정상" and _cl["facts"].get("sdp_quality") == "SDP부족", _deco["facts"].get("sdp_quality"))

# 57. 첨부 서류: 실패한 서류만 다시 읽음, 기존 엔진 저장본에 빠진 서류도 다시 읽음
class _FakeDocp:
    def __init__(self):
        self.calls = {}
    def ensure_doc_parsed(self, viid, s3, dp):
        return dp.get(viid) or {}
    def _auto_parse_one(self, path, label):
        self.calls[path] = self.calls.get(path, 0) + 1
        if path == "b.pdf" and self.calls[path] < 2:
            return None  # 첫 번째는 실패, 두 번째에 성공
        return {"label": label, "path": path, "parse": {"summary": "ok"}}
_lg = lb.Legacy.__new__(lb.Legacy)
_lg.docp, _lg.allow_api, _lg._docs_tried, _lg._doc_why = _FakeDocp(), True, set(), {}
import tempfile as _tf
_lg.detail_dir = _tf.mkdtemp()
_lg._doc_bytes = lambda p: (b"%PDF-1", "application/pdf")
_lg.doc_ask = lambda data, mime, prompt: '{"kind": "msds"}'
_lg.doc_parse = {"9": {"viid": "9", "docs": [{"path": "a.pdf", "parse": {"detail": {"kind": "label"}}}], "count": 1}}
_s3 = {"required_docs": [{"documentPath": "a.pdf", "templateName": "라벨"}, {"documentPath": "b.pdf", "templateName": "MSDS"}]}
_ok = _lg.parse_docs("9", _s3, tries=3, wait=(0, 0))
check("57 서류 다시 읽기: 저장본에 없는 서류를 읽고, 실패하면 다시 시도",
      _ok and _lg.docp.calls == {"b.pdf": 2} and [d["path"] for d in _lg.doc_parse["9"]["docs"]] == ["a.pdf", "b.pdf"], (_ok, _lg.docp.calls))

# 58. 압박스타킹 '하지정맥류' 문구는 오인 문구
check("58 하지정맥류·정맥류는 오인 문구 (붓기는 아님)",
      lb.md_mislead_words("압박스타킹 하지정맥류 예방") == ["정맥류"] and lb.md_mislead_words("압박스타킹 붓기 케어") == []
      and lb.md_item_status(lb.md_item_hits("압박스타킹 하지정맥류 예방"), True, "OTHER", False)[0] == "품목_오인문구")

# 59. '보완 필요' 같은 뭉뚱그린 서류 판정에 제출 서류와 빠진 서류를 붙임
_gres = {"final": "REJECT", "checks": [{"check": "DG_ROOT", "name": "위험물", "verdict": "REJECT",
         "findings": [{"rule_id": "DG-S3-불완전", "verdict": "REJECT", "message": "화학물질첨부확약서 불완전 → 보완 필요"}]}]}
_g0 = rp.summarize(_gres, {"legacy": {}})[0]
_g1 = rp.summarize(_gres, {"legacy": {"doc_kinds": ["MSDS", "라벨"]}})[0]
check("59 서류 보완 판정에 빠진 서류 표시",
      "제출 없음 → 세트 중 하나 필요" in _g0 and "3) 화학물질첨부확약서 + 라벨(제조·수입사)" in _g0
      and "2) MSDS + 동일제품확약서 + 라벨 세트 기준 빠진 서류: 동일제품확약서" in _g1, (_g0, _g1))

# 60. 의료기기 유사 품목: 빠진 단어(착유기·함몰유두·요실금) 추가, 품목별 구분 기준을 메모로
check("60 유사 품목 단어 추가와 구분 기준 메모",
      lb.md_item_hits("전동 모유착유기") and lb.md_item_hits("함몰유두 교정") and lb.md_item_hits("요실금 방지 밴드")
      and lb.md_hints(lb.md_item_hits("목쿠션 경추 베개"))[0].startswith("수동식 정형용 견인장치: 단순 목쿠션은 공산품")
      and lb.md_hints(["임피던스체지방측정기"]) and lb.md_hints(["없는단어"]) == [])

# 61. 고시 자리 채움 말('상품상세 이미지 참조', '판매자 문의')은 한글 정보로 세지 않음
check("61 고시 자리 채움 말 제외",
      lb.notice_hangul([("a", "상품상세 이미지 참조"), ("b", "상세페이지에 별도 표기"), ("c", "판매자 문의")]) == 0
      and lb.notice_hangul([("소재", "폴리에스터 85% 스판덱스 15%")]) >= 9
      and lb.notice_hangul([("a", "라벨 참조"), ("b", "제품 포장에 표기"), ("c", "제조사 문의"), ("d", "상세 설명에 있습니다")]) == 0)
# 62. 의료기기 유사 품목: 상품 파악 AI의 상품 유형으로도 찾고, 코골이 기구 다른 표현(입벌림, 콧구멍 확장) 추가
_pt = pi.build({"name": "다리를 강하게 조여주는 슬림 스타킹", "notices": {"소재": "나일론"}, "image_texts": ["다리 부종 완화"], "images_total": 1, "images_read": 1,
                "understand": {"product_type": "압박스타킹", "medical_claim": True, "md_item": "OTHER"}})
check("62 상품 유형으로 유사 품목, 입벌림·콧구멍 확장",
      _pt["facts"].get("gate_MDI") is True and lb.md_item_hits("수면 입벌림 방지 테이프") and lb.md_item_hits("콧구멍 확장 클립"), _pt["facts"].get("md_item_status"))

# 63. 어느 서류·이미지가 문제인지 표시 (서류 2번 파일명, 상세 이미지 3번째)
from onboard_check import doc_rules as _dr
_lab = dict(_dr.clean_detail({"kind": "label", "label_ghs": True}), _no=2, _name="label.pdf")
check("63 문제 서류 위치 표시",
      "(서류 2번 label.pdf)" in _dr.label_issue([_lab], need_maker=False, has_msds=False)
      and lb._image_labels({"images": [{"cdnPath": "a/rep1.jpg"}], "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": "b/d1.jpg"}]},
                                                                             {"contentDetails": [{"detailType": "IMAGE", "content": "b/d2.jpg"}]}]}).get(lb._tail("b/d2.jpg")) == "상세 이미지 2번째")

# 64. 이미지 판독 확인 화면: 판정에 쓰인 답만 골라 보여주고, 서버 주소는 설정에서 받은 값만 씀
import tempfile as _tf
from onboard_check import imgcheck as _ic
_vd = _tf.mkdtemp()
for _i, (_r, _v) in enumerate([({"texts": ["실온 보관"], "ghs": False, "storage": "실온"}, "1"), ({"texts": ["컵"], "ghs": False, "storage": ""}, "1"), ("깨진 답", "2")]):
    json.dump({"cdn_path": f"a/{_i}.jpg", "viid": _v, "hash": f"h{_i}", "result": _r if isinstance(_r, str) else "```json\n" + json.dumps(_r, ensure_ascii=False) + "\n```"},
              open(os.path.join(_vd, f"h{_i}.json"), "w", encoding="utf-8"), ensure_ascii=False)
_g = _ic.collect(_vd, os.path.join(_vd, "x"), None, None, True, 50)
_html = _ic.render(_g, "BASE/")
check("64 이미지 판독 확인 화면",
      sorted((x["viid"], len(x["images"])) for x in _g) == [("1", 1), ("2", 1)] and _g[0]["images"][0]["key"] == ["storage"]
      and '"base": "BASE/"' in _html and "</script>" not in _html.split("const D = ")[1].split(";\nconst KEY")[0])

# 65. 이미지 분석 보강: 조각 합치기, 다시 시도, JSON 답, 같은 파일 재사용, 비슷한 이미지 답 비교
import types as _types
from onboard_check import vision_plus as _vp
_m = _vp.merge_answers([{"texts": ["윗부분"], "ghs": False, "storage": "", "lighter_type": "none"},
                        {"texts": ["실온 보관"], "ghs": True, "storage": "실온 보관", "lighter_type": "none"}])
_boxes = _vp.tile_boxes(6000, 800)
_calls = []
def _fake_ask(prompt, b, mime, as_json):
    _calls.append(as_json)
    if len(_calls) == 1:
        return "답 아님"          # 첫 번째는 형식이 깨진 답 → 다시 시도
    return json.dumps({"texts": ["실온 보관"], "storage": "실온"})
_fv = _types.SimpleNamespace(VISION_PROMPT="JSON으로 답하세요", _saved=[])
_fv._save_vision_cache = lambda cdn, viid, result, *a, **k: (_fv._saved.append(result), "H1")[1]
_fv._analyze_image = lambda b, m="image/jpeg": None
_vd2 = _tf.mkdtemp()
_plus = _vp.VisionPlus(_fv, _vd2, ask=_fake_ask, sleep=lambda s: None).install()
_r1 = _fv._analyze_image(b"same-bytes")
_fv._save_vision_cache("a/1.jpg", "7", _r1["raw"])
_r2 = _fv._analyze_image(b"same-bytes")        # 같은 파일 → 다시 묻지 않음
_d = _vp.answer_diff({"storage": "실온", "ghs": False}, {"storage": "냉장", "ghs": False})
_plus.note("s2", 0b1011, "H2", "8", {"storage": "실온"})
_plus.note("s3", 0b1010, "H3", "9", {"storage": "냉장"})   # 지문 1비트 차이 + 보관방법 다름 → 기록
_mis = _vp.load_mismatch(_vd2)
check("65 이미지 분석 보강",
      _m["texts"] == ["윗부분", "실온 보관"] and _m["ghs"] is True and _m["storage"] == "실온 보관" and _m["_tiles"] == 2
      and len(_boxes) >= 4 and _boxes[0][0] == 0 and _boxes[-1][1] == 6000 and all(b[0] < a[1] for a, b in zip(_boxes, _boxes[1:]))
      and _vp.tile_boxes(1200, 800) == []
      and _calls == [True, True] and _plus.stats["다시시도"] == 1 and _r2["raw"] == _r1["raw"] and _plus.stats["재사용"] == 1
      and _d == {"storage": ["실온", "냉장"]} and "H3" in _mis and _mis["H3"][0]["fields"] == {"storage": ["실온", "냉장"]}
      and _fv._vision_plus is _plus, (_m, _boxes, _calls, _plus.stats, _mis))

# 66. 결과표 2차 불일치: 본품 단어·붙이는 접착제는 구성품 아님, 항상 의료기기, 교정·보정, 냉장 권장·여름철 냉장, 도구 면제 막기
_hw = "건전지 포함 양면 접착제로 원하는 곳에 간편하게 부착할 수 있습니다. 뒷면 양면 접착제"
check("66 결과표 2차 수정",
      lb.component_watch("미니 디지털 온습도계 아기방 1+1", _hw, {"gate_TG": False, "gate_DG": False}) == {}
      and lb.main_product_word("방향제", "플라워 꽃 석고방향제") and not lb.main_product_word("방향제", "디퓨저 + 방향제 증정")
      and not lb.attach_only("접착제", "순간접착제 1개 증정")
      and lb.always_device("손가락 콘돔 2p") == "콘돔" and lb.always_device("콘돔 모양 지우개") == ""
      and lb.md_mislead_words("어깨 교정 벨트 몸매 보정") == ["교정", "보정"] and lb.md_mislead_words("온도 보정 기능 온습도계") == []
      and lb.md_item_hits("어깨 교정 벨트")
      and lb.STORAGE_SEASON_RE.search("여름철에는 냉장 보관하세요") and lb.STORAGE_RECOMMEND_RE.search("냉장 보관을 권장합니다")
      and lb.GRAIN_BANNER_RE.search("보관 방법을 확인하세요! 상품을 받은 즉시 개봉하여, 밀폐 가능한 용기에 옮겨 보관하세요.")
      and lb.COLD_PACK_RE.search("발목 냉찜질팩") and "구두약" in [r for r in json.load(open(lb.OOS_PATH, encoding="utf-8"))["out_of_scope"] if r.get("id") == "TOOL"][0]["name_block"]
      and lb.short_error(ValueError("bad https://x.y/z projects/abc/locations")) .startswith("ValueError"))

# 67. 오인 문구를 잡은 자리 표시, 피지흡입기·신발 쿠션·허리 스트레칭기는 유사 품목
_q = lb.md_mislead_quotes([("상품명", "어깨 교정 벨트"), ("상세 이미지", "자세 교정 효과! 혈액순환 개선")])
check("67 오인 문구 자리·유사 품목 추가",
      _q[0].startswith('상품명 "어깨 교정 벨트"') and any("혈액순환" in x for x in _q) and not any("'교정 효과'" in x for x in _q)
      and lb.md_item_hits("전동 피지흡입기") and lb.md_item_hits("신발 쿠션 패드") and lb.md_item_hits("허리 트위스트 스트레칭기")
      and not lb.md_item_hits("의자 쿠션 패드") and lb.md_mislead_words("족저근막염 예방") == ["족저근막염"]
      and lb.md_mislead_words("여드름 아토피 피부", extra=lb.md_item_words(lb.md_item_hits("블랙헤드 흡입기"))) == ["여드름", "아토피"]
      and lb.md_mislead_words("여드름 피부용 클렌저") == [])

# 68. 곡물이 원료인 가공식품(찹쌀 약과 등)은 쌀·잡곡이 아님
check("68 곡물 가공식품은 쌀·잡곡 아님",
      lb.grain_processed("수제 찹쌀 약과 선물세트") == "약과" and lb.grain_processed("쌀국수 10인분")
      and not lb.grain_processed("국산 찹쌀 4kg") and not lb.grain_processed("떡쌀 10kg") and not lb.grain_processed("찹쌀가루 1kg")
      and not lb.grain_processed("유기농 현미 10kg 앞면 포장"))

# 69. 이미지 실패 원인 기록, 형식 바로잡기 (기존 엔진은 실패한 이미지를 말없이 건너뜀)
import base64 as _b64, tempfile as _tf69
_d69 = _tf69.mkdtemp()
_fv69 = _types.SimpleNamespace(VISION_PROMPT="JSON", CDN_BASE="", _download_cdn_image=lambda p: None,
                               _analyze_image=None, _analyze_image_with_prompt=None, _save_vision_cache=lambda *a, **k: "h")
def _bad_ask(prompt, b, mime, as_json):
    raise RuntimeError("429 Resource exhausted")
_p69 = _vp.VisionPlus(_fv69, _d69, ask=_bad_ask, tiles=False, sleep=lambda s: None).install()
_dl = _fv69._download_cdn_image("detail/abc.jpg")
_an = _fv69._analyze_image(_b64.b64decode("iVBORw0KGgo=") + b"x" * 20, "image/jpeg")
_fails = [json.loads(x) for x in open(os.path.join(_d69, "image_fp", "fail.jsonl"), encoding="utf-8")]
_gif = _b64.b64decode("R0lGODlhAQABAIAAAP///wAAACwAAAAAAQABAAACAkQBADs=")
check("69 이미지 실패 원인·형식",
      _dl is None and _an is None and [f["stage"] for f in _fails] == ["다운로드", "분석"]
      and _fails[0]["file"] == "abc.jpg" and "429" in _fails[1]["why"] and "image/png" in _fails[1]["file"]
      and _p69.stats["실패"] == 2 and _vp.sniff_mime(_gif) == "image/gif"
      and _vp.to_model_image(b"\xff\xd8abc", "image/png")[1] == "image/jpeg")

# 70. '고온다습한 곳과 직사광선을 피하여 건조한 곳에 보관'은 보관 지시 (피해야 할 온도 문구로 빼지 않음)
check("70 고온다습 회피 문장은 보관 지시",
      lb.storage_not_rule("고온다습한 곳과 직사광선을 피하여 습기가 적고 건조한 곳에 보관하십시오.") == ""
      and lb.storage_not_rule("고온을 피해 서늘한 곳에 보관") == ""
      and lb.storage_not_rule("직사광선, 고온(30℃ 이상) 및 저온(0℃ 이하)을 피하여 보관하십시오") == "피해야 할 온도 문구"
      and lb.storage_not_rule("영하의 장소는 피해 주세요") == "피해야 할 온도 문구")

# 71. 상세 블록의 두 번째 이후 이미지·HTML 안 이미지도 분석 대상 (기존 엔진은 블록마다 첫 번째만)
_s71 = {"images": [{"cdnPath": "a/main.jpg"}],
        "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": "d/1.jpg"}, {"detailType": "IMAGE", "content": "d/label.jpg"}]},
                     {"contentDetails": [{"detailType": "TEXT", "content": "소개"}, {"detailType": "HTML", "content": '<p>표시사항</p><img src="//x.y/d/2.jpg">'}]}]}
_vi71 = lb._vision_input(_s71)
check("71 상세 블록의 모든 이미지",
      lb._sdp_paths(_s71) == ["d/1.jpg", "d/label.jpg", "https://x.y/d/2.jpg"]
      and lb._image_paths(_s71) == ["a/main.jpg", "d/1.jpg", "d/label.jpg", "https://x.y/d/2.jpg"]
      and [c["contentDetails"][0]["content"] for c in _vi71["contents"][2:]] == ["d/label.jpg", "https://x.y/d/2.jpg"]
      and len(_s71["contents"]) == 2 and lb._vision_input({"contents": []}) == {"contents": []}
      and "표시사항" in " ".join(lb._sdp_texts(_s71)))

# 72. 원재료 줄의 '나라 이름 + 비율' 원산지 (커피 블렌드), 제재국가도 같은 방식으로
check("72 나라 이름+비율 원산지",
      lb.ingredient_origins("커피원두 100% (콜롬비아 50%, 에티오피아 25%, 브라질 25%)", "원두") == ["콜롬비아", "에티오피아", "브라질"]
      and lb.ingredient_origins("원두 100%(쿠바 100%)", "원두") == ["쿠바"]
      and lb.ingredient_origins("원두의 깊은 풍미 인도네시아 만델링", "원두") == []
      and lb.ingredient_origins("구연산 2%, 엽산 1%") == [])

# 73. 라벨 먼저(생활화학제품 표시면 화장품 위험물 예외 취소), 자동차 보수용 붓펜만 위험물 검수
R = lb.LIVING_CHEM_RE
class P:  # 상품명 품목 규칙(name_dg_items)으로 확인
    @staticmethod
    def search(n):
        return lb.name_dg_item(n)
check("73 라벨 생활화학제품·자동차 붓펜",
      bool(R.search("안전확인대상생활화학제품 신고번호 제HB21-12-3456호")) and not R.search("본 제품은 생활화학제품이 아닙니다")
      and bool(P.search("자동차 컬러 붓펜 흠집 제거")) and bool(P.search("붓펜 차량용 터치업 페인트"))
      and not P.search("캘리그라피 붓펜 12색 세트") and not P.search("서예 붓펜 중필") and not P.search("카키 붓펜 세트")
      and lb.dgtg_lookup("붓펜", "자동차 붓펜", "")["kind"] == "DG")

# 74. 단어 목록 파일: 형식 검사, 단어 추가가 바로 반영됨, 목록이 없으면 조용히 넘어가지 않고 오류
import copy as _copy
from onboard_check import word_lists as _wl
_d = _copy.deepcopy(_wl.data())
_d["name_dg_items"]["rows"].append({"품목": "시험품목", "words": ["시험 단어"], "with": ["자동차"]})
_d2 = _copy.deepcopy(_d); del _d2["sanctioned"]
try:
    _wl.words("sanctioned", _d2); _missing_raises = False
except _wl.WordListError:
    _missing_raises = True
check("74 단어 목록 파일",
      _wl.check() == [] and any(i == "시험품목" and rx.search("자동차 시험단어") for i, rx, _ in _wl.name_rules("name_dg_items", _d))
      and _missing_raises and bool(_wl.mark_re("living_chem_marks").search("안전확인 대상")))

# 75. 확인된 정답으로 채점: 확인 칸이 빈 줄·기준 없음은 빼고, 놓침·과잉·보류를 나눠 세고, 지난번 대비 새로 틀린 상품을 보여준다
import tempfile as _tf
from onboard_check import score as _sc
_dir = _tf.mkdtemp()
_truth = os.path.join(_dir, "정답.csv")
_sc.init(_truth, {"1": {"verdict": "REJECT"}, "2": {"verdict": "APPROVE"}, "3": {"verdict": "DROP"}, "4": {"verdict": "APPROVE"},
                  "5": {"verdict": "REJECT"}, "6": {"verdict": "APPROVE"}})
_rows = _sc.load_truth(_truth)
for _r in _rows:
    _r["확인"] = "" if _r["id"] == "6" else "검토자"
    if _r["id"] == "5":
        _r["구분"] = "기준 없음"
    if _r["id"] == "4":
        _r["정답"], _r["구분"], _r["유형정답"] = "반려", "작업자 오류", "DG=REJECT"
_res = {"1": {"final": "APPROVE", "checks": []}, "2": {"final": "REJECT", "checks": []}, "3": {"final": "HOLD", "checks": []},
        "4": {"final": "REJECT", "checks": [{"check": "DG_ROOT", "verdict": "REJECT"}]}, "5": {"final": "APPROVE", "checks": []}}
_rep = _sc.score(_res, _rows)
_hist = os.path.join(_dir, "점수기록.csv")
_sc.append_history(_hist, _rep, "전")
_prev_items = dict(_rep["items"])
_res2 = dict(_res, **{"1": {"final": "REJECT", "checks": []}, "4": {"final": "APPROVE", "checks": [{"check": "DG_ROOT", "verdict": "NA"}]}})
_rep2 = _sc.score(_res2, _rows)
_txt = _sc.summary_text(_rep2, _sc.last_history(_hist), _prev_items)
check("75 확인된 정답 채점",
      _rep["n"] == 4 and _rep["per"]["놓침"] == 1 and _rep["per"]["과잉"] == 1 and _rep["per"]["보류"] == 1 and _rep["per"]["맞음"] == 1
      and _rep["skipped"]["확인 안 됨"] == 1 and _rep["skipped"]["기준 없음"] == 1 and _rep["by_type"]["DG"]["맞음"] == 1
      and _rep2["by_type"]["DG"]["놓침"] == 1 and "새로 틀림: 1건" in _txt and "새로 맞음: 1건" in _txt and "대비 +0.0%p" in _txt,
      _txt)

# 76. 실온과 냉장이 섞인 보관 문장만 AI 분류. 판정은 규칙 파일 표, 보기 밖 답·원문에 없는 근거는 사람 확인, 결과 저장
_PRO = "직사광선 및 고온다습한 곳을 피해 서늘하고 통풍이 잘 되는 실온에 보관하십시오. 본 제품은 생유산균 제품이므로 냉장(5℃ 이하)보관 하고 섭취하시면 더욱 좋습니다."
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _asked = []
    _answers = iter(['{"label": "room_cold_recommended", "quote": "냉장(5℃ 이하)보관 하고 섭취하시면 더욱 좋습니다"}',
                     '{"label": "cold_required", "quote": "냉장 필수라고 지어낸 말"}',
                     '{"label": "아무거나", "quote": ""}'])
    _leg.md_ask = lambda prompt: (_asked.append(prompt), next(_answers))[1]
    _a1 = _leg.storage_ai(_PRO, "건강기능식품")
    _a1b = _leg.storage_ai(_PRO, "건강기능식품")  # 저장된 결과
    _a2 = _leg.storage_ai("실온 보관. 냉장 보관 가능", "과자")
    _a3 = _leg.storage_ai("상온 보관, 냉동 시 해동 후 섭취", "빵")
    _noapi = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), os.path.join(d, "x"), allow_api=False)
    _a4 = _noapi.storage_ai("실온 보관. 냉장 보관 가능", "과자")
check("76 섞인 보관 문장 AI 분류",
      lb.storage_mixed(_PRO) and lb.storage_not_rule(_PRO) == "피해야 할 온도 문구"  # 규칙만으로는 버려지던 문장 → AI로 넘김
      and not lb.storage_mixed("실온 보관. 냉장 보관하지 마세요") and not lb.storage_mixed("냉장 보관")
      and not lb.storage_mixed("직사광선을 피해 실온 보관")
      and _a1["verdict"] == "CONDITIONAL" and _a1b == _a1 and len(_asked) == 3
      and _a2["label"] == "unclear" and _a2["verdict"] == "HOLD" and "원문에 없음" in _a2["why"]
      and _a3["label"] == "unclear" and "보기에 없는 답" in _a3["why"] and _a4 is None
      and "room_cold_recommended" in _asked[0] and "건강기능식품" in _asked[0],
      (_a1, _a2, _a3, len(_asked)))

# 77. 한글 설명이 많고 외국어는 상표 나열·디자인 문구뿐이면 '외국어 표시사항'인지 AI에게 묻지 않음 (정보부족 반려 방지)
_kor = "정성 담은 수제 찹쌀 약과 두 가지 구성을 준비했습니다 같은 정성을 담아 10구와 15구로 준비했습니다 약과 수량에 따라 판매가가 달라집니다 " * 3
_ph = ["TWO SIZES, SAME CARE", "SHINSEGAE, SAMSUNG, Stray Kids, LA MER, kt, iv", "KORAIL, FANFAN, DUTY FREE"]
check("77 한글 위주 상세의 상표 나열은 외국어 표시사항 아님",
      lb.korean_dominant(len(lb.HANGUL_RE.findall(_kor)), _ph)
      and not lb.korean_dominant(len(lb.HANGUL_RE.findall(_kor)), _ph + ["How to use: apply to clean skin twice daily"])
      and not lb.korean_dominant(20, _ph) and lb.SDP_KOREAN_ENOUGH == 100)

# 78. 판정 메모·못 읽은 자료가 결과표 열과 결과 파일에 들어감 (판정 이유 칸에 섞여 잘리지 않게)
_p78 = {"legacy": {"sdp_note": "상세 한글 230자로 한글 설명이 충분함 → 통과", "storage_ai": "보관 문장 AI 분류: room → APPROVE", "verdict": ["APPROVE"]},
        "failed_sources": {"vision": "이미지 9장 중 7장 분석 안 됨"}}
_f78, _r78 = rp.build_rows({"1": _res1}, {"1": _p78}, {})
check("78 판정 메모·못 읽은 자료 열",
      "상세 한글 230자" in _r78[0]["판정 메모"] and "보관 문장 AI 분류" in _r78[0]["판정 메모"]
      and "9장 중 7장" in _r78[0]["못 읽은 자료"] and "상세 한글" not in _r78[0]["판정 이유"]
      and rp.product_notes(_p78) == ["상세 한글 230자로 한글 설명이 충분함 → 통과", "보관 문장 AI 분류: room → APPROVE"],
      _r78)

# 79. 체외진단의료기기 자가검사 품목(갱년기·코로나·케톤 등)은 그 자체가 의료기기. 비슷한 생활용품·장난감은 아님
_ivd = json.load(open(os.path.join(HERE, "rules", "ivd_items.json"), encoding="utf-8"))["items"]
check("79 체외진단 자가검사 품목",
      lb.always_device("갱년기 테스트기 5회분") and lb.always_device("코로나 자가검사키트 2입") and lb.always_device("케톤 검사지 100매")
      and lb.always_device("폐경테스트기") and not lb.always_device("어항 수질 테스트기") and not lb.always_device("장난감 임신 테스트기 모양 볼펜")
      and len(_ivd) > 200 and any(x[0] == "J14030.01" for x in _ivd))

# 80. 근거 문구 찾기: 띄어쓰기·기호가 달라도 찾고, 원문 그대로(빼기 기호 포함) 돌려준다. 못 찾으면 None
from onboard_check import explain as ex  # noqa: E402
_src80 = [("name", "상품명", "냉동 만두"), ("image", "상세 이미지 3번째", "보관방법: -18도 이하, 냉동 보관\n\n다른 칸")]
_l80 = ex.locate("-18도이하 냉동보관", _src80)
check("80 근거 문구 위치 찾기",
      _l80 and _l80["q"] == "-18도 이하, 냉동 보관" and _l80["where"] == "상세 이미지 3번째" and "다른 칸" not in _l80["ctx"]
      and ex.locate("실온 보관", _src80) is None and ex.locate("만두", _src80, only=("image",)) is None, _l80)

# 81. 판정 이유 나누기: 이유·조치가 따로, 맞는 근거만, 노란색 문구에는 위치를 찾은 것만
_ev81 = {"CF_ROOT": [dict(_l80, why="보관 문구", rules=["CF-보관"]), {"q": "도정일자", "where": "상세 이미지 1번째", "ctx": "도정일자", "why": "", "rules": ["CF-가변정보"]},
                     {"q": "AI가 정리한 말", "where": ex.NOT_FOUND, "ctx": "AI가 정리한 말", "why": "", "rules": []}]}
_r81 = {"id": "1", "final": "DROP", "checks": [
    {"check": "CF_ROOT", "name": "냉장냉동", "verdict": "DROP", "findings": [{"rule_id": "CF-보관DROP", "verdict": "DROP", "message": "냉장/냉동 보관방법 → 등록불가"}]},
    {"check": "ALL_ROOT", "name": "공통 검수", "verdict": "HOLD", "findings": [
        {"rule_id": "ALL_ROOT:ALL_SDP_CHECK", "verdict": "HOLD", "message": "판단 불가(SDP 부족 or 외국어만?): facts.sdp_quality 이미지 2장 중 1장 분석 안 됨"}]}]}
_x81 = ex.build(_r81, {"evidence": _ev81})
check("81 판정 이유 나누기",
      [i["type"] for i in _x81["items"]] == ["냉장냉동", "공통 검수"] and _x81["items"][0]["action"] == "등록불가"
      and "→" not in _x81["items"][0]["reason"] and "facts." not in _x81["items"][1]["reason"] and "2장 중 1장" in _x81["items"][1]["reason"]
      and _x81["marks"] == ["-18도 이하, 냉동 보관"] and ex.build(_r81)["items"][0]["quotes"] == [], _x81)
check("81 이유 문장 파일", all(t.get("이유") and t.get("조치") for t in json.load(open(ex.TEXT_PATH, encoding="utf-8"))["rules"].values()))

# 82. 엑셀 첫 시트: 상품 하나가 한 줄. 자료를 못 읽어 생긴 보류는 이유가 아니라 '사람이 확인할 것'에. 승인은 짧게
_k82 = rp.key_row({"VIID": "1", "새엔진": "DROP", "_explain": _x81, "못 읽은 자료": "이미지 2장 중 1장 분석 안 됨, 0장 결과 못 읽음"})
_a82 = rp.key_row({"VIID": "2", "새엔진": "APPROVE", "_explain": {"items": [], "passed": []}, "_ptype": "의류"})
check("82 엑셀 첫 시트",
      _k82["판정"] == "등록불가" and _k82["유형"] == "냉장냉동" and len(_k82["이유와 근거"]) == 1 and _k82["이유와 근거"][0][2][0][1] == ["-18도 이하, 냉동 보관"]
      and _k82["셀러에게 요청"] == "" and _k82["사람이 확인할 것"].split("\n")[0] == "이미지 2장 중 1장을 못 읽음" and "공통 검수: " in _k82["사람이 확인할 것"]
      and _k82["사람이 확인할 것"].count("이미지 2장") == 1 and _a82["유형"] == "해당 없음" and _a82["_제품군"] == "의류" and _a82["셀러에게 요청"] == ""
      and "작업자" not in rp.key_fields([{"작업자": ""}]), _k82)
try:
    import openpyxl as _ox
    import tempfile as _tf
    import zipfile as _zf
    with _tf.TemporaryDirectory() as _d:
        _q = {"q": "통증", "where": "상세 이미지 1번째", "ctx": "무릎 통증 완화에", "why": "", "src": "image"}
        _rx = dict(_r81, explain={"items": [dict(_x81["items"][0], quotes=[_q, dict(_q, q="완화")])], "passed": [], "marks": []})
        rp.write_results(os.path.join(_d, "t.xlsx"), [_rx])
        _xml = _zf.ZipFile(os.path.join(_d, "t.xlsx")).read("xl/worksheets/sheet1.xml").decode("utf-8")
        _names = _ox.load_workbook(os.path.join(_d, "t.xlsx")).sheetnames
    # 빈칸뿐인 조각이 있으면 엑셀이 '손상된 파일'로 보고 열지 못한다
    check("82 엑셀 파일", _names == ["검수결과", "요약"] and not re.search(r"<t>\s+</t>", _xml), _names)
except ImportError:
    pass

# 83. 뿌리는 제품은 용기로 고압가스를 가른다: 점수 없이 사실 조합. 손잡이 모양이나 '미스트·안개' 말에 속지 않는다
_hc = lambda img, text="", attrs="", doc="": lb.hpg_container([img], text, attrs, doc)[0]
_can83 = {"spray_device": "trigger", "container_body": "metal", "aerosol_can": False}
_pl83 = {"spray_device": "finger_pump", "container_body": "unknown", "aerosol_can": False}
check("83 금속 캔 + 가스 근거 → 등록불가", _hc(_can83, "정제수, 이소부탄, 프로판") == "drop" and _hc(_can83, "", "용기형태 캔 스프레이형") == "drop"
      and _hc(dict(_can83, gas_marking=True)) == "drop")
check("83 금속 캔인데 가스 근거도 펌프 증거도 없음 → 확인 요청 (안개 분사 문구는 증거 아님)",
      _hc(_can83) == "request" and _hc(_can83, "미세 미스트 노즐 안개처럼 퍼집니다 부탄다이올 프로판올 프로판 FREE") == "request")
check("83 펌프 증거·플라스틱 병 → 통과, 용기를 모르면 사람 확인",
      _hc(dict(_can83, pump_proof="screw")) == "pass" and _hc(_can83, "펌프식 용기") == "pass" and _hc(_can83, "", "", "가스 미충전 제품임") == "pass"
      and _hc(dict(_pl83, container_body="plastic")) == "pass" and _hc(_pl83) == "hold" and _hc(_pl83, "LPG") == "hold"
      and _hc(_can83, "일반 펌프식과 달리 오래 분사") == "request")
check("83 가스 이름 찾기", all(lb.gas_text(t) for t in ("부탄", "이소부탄, 정제수", "분사제: LPG", "디메틸에테르", "Isobutane"))
      and not any(lb.gas_text(t) for t in ("1,3-부탄다이올", "프로판디올", "이소프로판올", "부탄 FREE", "가스 충전 없음", "논에어로졸", "butanediol")))
check("83 용기를 확인할 상품 고르기",
      lb.hpg_suspect("유아 버블클렌저 200ml", {}, []) and lb.hpg_suspect("구강스프레이 15ml", {"contains_hazardous": False}, [])
      and lb.hpg_suspect("탈취제", {"product_type": "섬유탈취 스프레이"}, []) and lb.hpg_suspect("바디워시", {}, [_can83])
      and not lb.hpg_suspect("스프레이 공병 100ml", {"product_type": "스프레이 용기"}, []) and not lb.hpg_suspect("스프레이 밀대", {"product_type": "스프레이 밀대", "contains_hazardous": False}, [])
      and not lb.hpg_suspect("참치 통조림", {}, [{"aerosol_can": True, "spray_device": "none"}]) and not lb.hpg_suspect("면 티셔츠", {"product_type": "의류"}, []))
check("83 이미지 질문에 용기 몸통 항목", '"container_body"' in _q2 and '"pump_proof"' in _q2)

# 84. 용기 재질: 분리배출 표시·재질 글자가 먼저, 사진 모양은 그다음. 뚜껑·펌프·포장의 재질과 주의 문구는 세지 않는다
_mt = lb.material_text
check("84 재질 글자 찾기",
      all(set(_mt(t)) == {"metal"} for t in ("용기: 알루미늄, 뚜껑: PP", "알루미늄 용기", "캔류(알루미늄)", "용기재질 알루미늄", "금속 캔"))
      and all(set(_mt(t)) == {"plastic"} for t in ("용기 : PET / 펌프 : PP", "PET 용기", "본체(플라스틱 HDPE)", "유리 용기", "용기 재질: 플라스틱"))
      and not any(_mt(t) for t in ("뚜껑: PP", "포장 상자 PP 용기", "금속 용기에 보관하지 마세요", "플라스틱 용기에 옮겨 담지 마세요", "알루미늄 호일", "PPURE 용기", "철저한 용기 관리")),
      [(t, _mt(t)) for t in ("용기: 알루미늄, 뚜껑: PP", "캔류(알루미늄)", "용기 : PET / 펌프 : PP", "본체(플라스틱 HDPE)", "뚜껑: PP", "포장 상자 PP 용기", "금속 용기에 보관하지 마세요", "플라스틱 용기에 옮겨 담지 마세요", "철저한 용기 관리")])
check("84 글자가 먼저: 모양을 몰라도 재질로 판정",
      _hc(_pl83, "용기: 알루미늄") == "request" and _hc(_pl83, "용기: 알루미늄 성분 부탄") == "drop" and _hc(_pl83, "용기: PET") == "pass"
      and _hc(dict(_pl83, container_mark="metal")) == "request" and _hc(dict(_pl83, container_mark="plastic")) == "pass" and _hc(_pl83, "", "용기재질 알루미늄") == "request")
check("84 글자와 모양이 다르거나 표시가 서로 다르면 사람 확인",
      _hc(_can83, "용기: PET") == "hold" and _hc(dict(_pl83, container_body="clear"), "용기: 알루미늄") == "hold"
      and _hc(_pl83, "알루미늄 용기 PET 용기") == "hold" and _hc(_can83, "용기: PET, 부탄") == "hold" and _hc(_can83, "용기: PET 펌프식") == "pass")
check("84 모양으로 봤으면 무엇을 봤는지 남김", "목의 금속 테" in lb.hpg_container([dict(_can83, container_why="목의 금속 테")], "")[1])

# 85. AI 모델 설정: 기존 엔진 값을 실행 중에만 바꾸고, 글자 질문은 설정한 위치로 보낸다 (가짜 SDK로 확인)
import types as _ty  # noqa: E402
from onboard_check import ai_model as am  # noqa: E402
_saved85 = {k: v for k, v in sys.modules.items() if k.split(".")[0] in ("google", "vertexai")}
_env85 = {k: os.environ.pop(k, None) for k in ("ONBOARD_AI_MODEL", "ONBOARD_AI_LOCATION")}
_calls85 = []


class _Cli85:
    def __init__(self, **k):
        self.k = k
        self.models = self

    def generate_content(self, **k):
        _calls85.append(dict(self.k, **k))
        return _ty.SimpleNamespace(text="YES", usage_metadata=None)


try:
    for _k in _saved85:
        sys.modules.pop(_k)
    _g, _gg, _va, _vg = (_ty.ModuleType(x) for x in ("google", "google.genai", "vertexai", "vertexai.generative_models"))
    _gg.Client, _g.genai, _va.generative_models, _vg.GenerativeModel = _Cli85, _gg, _vg, object
    sys.modules.update({"google": _g, "google.genai": _gg, "vertexai": _va, "vertexai.generative_models": _vg})
    _set85 = {"model": "new-model", "location": "global", "prices": {"new-model": [{"from": "2026-01-01", "in": 1, "out": 2}, {"from": "2027-01-01", "in": 2, "out": 4}]}}
    _cfg = _ty.SimpleNamespace(GEMINI_MODEL="old-model", GCP_PROJECT="p")
    _m1, _m2 = _ty.SimpleNamespace(GEMINI_MODEL="old-model"), _ty.SimpleNamespace()
    check("85 설정이 비었거나 같으면 그대로", am.apply(_cfg, (_m1,), dict(_set85, model="")) == "old-model" and am.apply(_cfg, (_m1,), dict(_set85, model="old-model", location="us-central1")) == "old-model"
          and _m1.GEMINI_MODEL == "old-model" and _vg.GenerativeModel is object)
    # 수정 103: 기존 엔진 설정이 이미 같은 모델이어도 글자 질문은 설정한 위치로 돌린다
    check("85 같은 모델이어도 위치는 돌림", am.apply(_cfg, (_m1,), dict(_set85, model="old-model")) == "old-model"
          and _m1.GEMINI_MODEL == "old-model" and _vg.GenerativeModel is not object)
    _vg.GenerativeModel = object
    check("85 모델 바꾸기", am.apply(_cfg, (_m1, _m2), _set85) == "new-model" and _cfg.GEMINI_MODEL == _m1.GEMINI_MODEL == "new-model" and not hasattr(_m2, "GEMINI_MODEL"))
    _m3 = _ty.SimpleNamespace(GEMINI_MODEL="old-model", GenerativeModel=object)
    am.apply(_ty.SimpleNamespace(GEMINI_MODEL="old-model", GCP_PROJECT="p"), (_m3,), _set85)
    check("85 모듈이 미리 가져다 둔 것도 바꿈", _m3.GenerativeModel is not object and _m3.GenerativeModel("new-model").generate_content("q").text == "YES")
    _calls85.clear()
    from vertexai.generative_models import GenerativeModel as _GM85
    check("85 글자 질문은 설정한 위치로", _GM85(_cfg.GEMINI_MODEL).generate_content("q").text == "YES"
          and _calls85 == [{"vertexai": True, "project": "p", "location": "global", "model": "new-model", "contents": "q"}], _calls85)
    _sum85 = {"total_tokens_in": 1000000, "total_tokens_out": 1000000, "total_cost": 0.75}
    check("85 비용 단가는 날짜별, 모르면 모름", am.reprice(_sum85, "new-model", _set85, "2026-12-31")["total_cost"] == 3 and am.reprice(_sum85, "new-model", _set85, "2027-01-01")["total_cost"] == 6
          and am.reprice(_sum85, "x", _set85)["total_cost"] is None)
    check("85 설정 파일", am.load()["model"] == "gemini-2.5-flash" and am.load()["location"] == "global" and bool(am.load()["prices"].get(am.load()["model"])))
finally:
    for _k in [k for k in sys.modules if k.split(".")[0] in ("google", "vertexai")]:
        sys.modules.pop(_k)
    sys.modules.update(_saved85)
    os.environ.update({k: v for k, v in _env85.items() if v is not None})

# 86. 공식 보관방법 배너: 상품 자체의 보관방법으로 세지 않고, 쌀·잡곡·콩에는 있어야 한다
_bn = ["보관 방법을 확인하세요!", "신선식품은 보관 방법에 따라 신선도가 달라집니다.", "상품을 받은 즉시 개봉하여, 밀폐 가능한 용기에 옮겨 보관하세요.", "서늘한 곳에 보관하세요", "냉장 보관을 권장합니다", "습기를 피하세요", "직사광선을 피하세요"]
_sb = lambda texts, st="": lb.strip_banner({"texts": texts, "storage": st})
check("86 배너만 있으면 남는 보관방법 없음", _sb(_bn, "서늘한 곳에 보관, 냉장 보관 권장") == ({"texts": [], "storage": ""}, True) and _sb([" ".join(_bn)], "서늘한 곳에 보관하세요")[0]["storage"] == "", _sb([" ".join(_bn)]))
check("86 같은 이미지의 상품 자체 문구는 남김", "서늘한" in _sb(_bn + ["보관방법: 직사광선을 피하고 서늘한 곳에 보관하세요"])[0]["storage"]
      and "실온" in _sb(_bn + ["실온 보관"], "실온 보관")[0]["storage"], _sb(_bn + ["보관방법: 직사광선을 피하고 서늘한 곳에 보관하세요"]))
_own86 = {"texts": ["직사광선을 피하고 서늘한 곳에 보관하세요"], "storage": "서늘한 곳에 보관하세요"}
check("86 배너가 아닌 글은 그대로", lb.strip_banner(_own86) == (_own86, False) and not lb.is_banner_text("서늘한 곳에 보관하세요. 습기를 피하세요"))
check("86 배너가 필요한 품목", all(lb.banner_grain(n) for n in ("국산 햇팥 1kg", "병아리콩 2kg", "햅쌀 10kg", "바스마티 라이스", "쥐눈이콩 500g", "현미 5kg", "떡쌀 4kg"))
      and not any(lb.banner_grain(n) for n in ("볶음 땅콩", "국산 콩나물 300g", "현미 누룽지", "쌀과자", "찹쌀가루 1kg", "자른 미역", "구운 아몬드", "보리차", "콩국수", "쌀통 10kg")))

# 87. 단건 화면의 구비서류 칸: 번호는 판정 이유의 '구비서류 N번'과 같고, 못 읽은 서류도 원본은 보이게, 저장소 경로는 화면에 안 넘김
_docs87 = [{"path": "a/b/msds.pdf", "parse": {"doc_type": "MSDS", "summary": "세정제 MSDS", "key_findings": ["인화점 23도"]}},
           {"path": "a/b/label.JPG", "parse": {"parse_error": "시간 초과"}}]
_want87 = [("a/b/msds.pdf", "물질안전보건자료"), ("a/b/label.JPG", "라벨"), ("a/b/pledge.hwp", "확약서")]
_v87 = lb.doc_view_rows(_docs87, _want87, {1: dr.clean_detail({"kind": "msds", "seal": "stamp", "ids": ["222"], "flash_text": "23℃"})})
check("87 직인을 보지 않는 서류에는 '직인 확인 못 함'을 적지 않음",
      not any(f[0] == "직인" for f in lb.doc_view_rows(_docs87[:1], _want87[:1], {1: dr.clean_detail({"kind": "msds"})})[0]["fields"])
      and ["직인", "확인 못 함"] in lb.doc_view_rows(_docs87[:1], _want87[:1], {1: dr.clean_detail({"kind": "chem_pledge"})})[0]["fields"])
check("87 서류 보기 목록",
      [(r["no"], r["type"], r["read"]) for r in _v87] == [(1, "pdf", True), (2, "image", False), (3, "file", False)]
      and _v87[0]["kind"] == "MSDS" and ["요약", "세정제 MSDS"] in _v87[0]["fields"] and ["주요 내용", "- 인화점 23도"] in _v87[0]["fields"]
      and ["직인", "도장 있음"] in _v87[0]["fields"] and ["서류에 적힌 상품 번호", "222"] in _v87[0]["fields"] and ["MSDS 9번 인화점", "23℃"] in _v87[0]["fields"]
      and "시간 초과" in _v87[1]["note"] and _v87[2]["label"] == "확약서" and not _v87[2]["fields"], _v87)
_r87 = ex.attach({"id": "1", "final": "APPROVE", "checks": []}, {"doc_view": _v87})
check("87 결과에는 경로 없이", len(_r87["docs_view"]) == 3 and all("path" not in r and r["name"] for r in _r87["docs_view"])
      and ex.attach({"id": "1", "final": "APPROVE", "checks": []}, {})["docs_view"] == [])
check("87 화면 부품에 서류 카드와 확대 보기", "function obDocs(" in ex.view_js() and "obZoomInstall" in ex.view_js())

# 88. 판정 결과에 판정 이유가 항상 들어가고(따로 부르지 않아도), 화면 부품이 스스로 붙는다
_r88 = ENG.run(CLEAN)
check("88 판정 결과에 판정 이유가 자동으로 들어감", isinstance(_r88.get("explain"), dict) and "items" in _r88["explain"] and "explain_error" not in _r88, _r88.get("explain_error"))
check("88 화면 부품이 스스로 붙음", "obAutoInstall" in ex.view_js() and "data-ob-reason" in ex.view_js())

# 89. 서류를 못 읽었을 때 어떤 파일인지와 오류의 핵심 말을 남긴다
class _CE89(Exception):
    pass
check("89 API 오류는 message 값만 뽑음", lb.short_error(_CE89("400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': 'Request contains an invalid argument.', 'status': 'INVALID_ARGUMENT'}}")) == "_CE89 (400 INVALID_ARGUMENT: Request contains an invalid argument.)")
check("89 서류 실제 형식", lb.doc_kind(b"%PDF-1.4 x", "pdf")[1] is True and lb.doc_kind(b"\xd0\xcf\x11\xe0 x", "pdf")[1] is False and "열 수 없는" in lb.doc_kind(b"PK\x03\x04", "xlsx")[2]
      and lb.doc_kind(b"", "pdf")[0] == "빈 파일" and lb.doc_kind(b"RIFF0000WEBPxx", "webp")[1] is True)

# 90. 품목표 단어가 걸리면 사진으로 실제 그 물건인지 확인하고, 컴프레션 의류는 의료기기 품목이 아니다
_h90 = ["MTS(의약품 흡수 유도 피부 자극기)", "인바디(임피던스 체지방 측정기)"]
check("90 걸린 단어의 모양은 참고로만", len(lb.md_hit_hints(_h90, "컴프레션 MTS1008 디자인 바디를")) == 2
      and lb.md_hit_hints(_h90, "MTS 롤러와 인바디 체중계") == [] and lb.md_item_hits("컴프레션 반팔 MTS1008"), lb.md_hit_hints(_h90, "컴프레션 MTS1008 디자인 바디를"))
check("90 사진 확인 답 읽기", lb.parse_md_word_answer('```json\n{"words": {"MTS": "NO"}, "device": "other", "why": "티셔츠"}\n```', _h90)
      == ({"MTS": "no", "인바디": "unsure"}, "OTHER", "티셔츠") and lb.parse_md_word_answer("모르겠음", _h90) is None
      and lb.parse_md_word_answer({"words": {"MTS": "아마"}, "device": "?"}, _h90[:1]) == ({"MTS": "unsure"}, None, ""))
check("90 컴프레션 의류만 품목 아님", lb.not_device_wear("남성용 스포츠 컴프레션 기능성 베이직 반팔 언더레이어") == "컴프레션 의류"
      and lb.not_device_wear("남성 컴프레션 타이즈") and not lb.not_device_wear("컴프레션 압박스타킹") and not lb.not_device_wear("컴프레션 종아리 슬리브")
      and not lb.not_device_wear("무릎 보호대 컴프레션 타이즈") and not lb.not_device_wear("여성 니트 가디건") and not lb.not_device_wear("컴프레션 삭스"))
import tempfile as _tf90
_L90 = lb.Legacy.__new__(lb.Legacy)
_L90.md_dir, _L90.allow_api, _calls90 = _tf90.mkdtemp(), True, []
_L90.md_img_ask = lambda cdn, q: (_calls90.append(cdn), '{"words": {"MTS": "no"}, "device": "OTHER", "why": "반팔 티셔츠"}')[1]
_s90 = {"images": [{"cdnPath": "a/main.jpg"}], "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": "a/d1.jpg"}]}]}
_a90 = _L90.md_item_confirm("컴프레션 반팔 MTS1008", "", _h90[:1], _s90, "컴프레션 반팔 MTS1008")
check("90 대표 이미지로 한 번만 묻고 저장", _a90 == ({"MTS": "no"}, "OTHER", "반팔 티셔츠") and _calls90 == ["a/main.jpg"]
      and _L90.md_item_confirm("컴프레션 반팔 MTS1008", "", _h90[:1], _s90) == _a90 and len(_calls90) == 1, (_a90, _calls90))
_L90.md_img_ask = lambda cdn, q: (_ for _ in ()).throw(RuntimeError("x"))
_L90.allow_api = False
check("90 물을 수 없으면 None, 실패하면 fail(→보류)", _L90.md_item_confirm("다른 상품 MTS", "", _h90[:1], _s90) is None
      and setattr(_L90, "allow_api", True) is None and _L90.md_item_confirm("다른 상품 MTS", "", _h90[:1], _s90) == "fail"
      and _L90.md_item_confirm("다른 상품 MTS", "", _h90[:1], {}) == "fail")

# 91. 압박 양말은 압박스타킹처럼 품목 후보로 보되, 운동용 양말은 의료기기 품목이 아니다
check("91 압박 양말은 품목 후보", lb.md_item_hits("하지정맥류 압박 양말 2켤레") and lb.md_item_hits("부종 압박양말") and lb.md_item_hits("스포츠양말 두꺼운양말 러닝양말") == [])
check("91 운동용 양말만 품목 아님", lb.not_device_wear("스포츠양말 두꺼운양말 러닝양말 운동양말") == "운동용 양말"
      and lb.not_device_wear("컴프레션 러닝 삭스 압박 스포츠 양말", covers=True) == ("운동용 양말", ["압박양말", "압박 양말"])
      and not lb.not_device_wear("하지정맥류 압박 양말") and not lb.not_device_wear("스포츠 무지외반 교정 양말") and not lb.not_device_wear("여성 수면 양말")
      and not lb.not_device_wear("스포츠 압박스타킹") and lb.not_device_wear("여성 니트 가디건", covers=True) == ("", []))

# 92. 보완 파일의 새 규칙이 판정 규칙에 빠져 있으면(convert를 다시 안 돌림) 결과마다 알린다
from onboard_check import engine as _eg92
import copy as _cp92
import tempfile as _tf92
_p92 = os.path.join(_tf92.mkdtemp(), "patch.json")
with open(_p92, "w", encoding="utf-8") as _f92:
    json.dump({"x": [{"id": "EXC_NEW_92", "fact": "facts.EXC_NEW_92"}, {"rule_id": "CF-새규칙"}]}, _f92, ensure_ascii=False)
_new92 = dict(ENG.rules, version="from-cypher", data={"k": ["EXM_EXC_NEW_92", "CF-새규칙"]})
_old92 = dict(ENG.rules, version="from-cypher")
check("92 규칙이 최신이면 조용함", _eg92.stale_rules(_new92, _p92) == [] and _eg92.stale_rules(ENG.rules, _p92) == []
      and "rules_warning" not in ENG.run(CLEAN) and _eg92.stale_rules(_old92, os.path.join(_tf92.mkdtemp(), "none.json")) == [])
_e92 = Engine(_old92)
_e92.stale = _eg92.stale_rules(_old92, _p92)
_r92 = _e92.run(CLEAN)
check("92 빠진 규칙을 결과마다 알림", _e92.stale == ["CF-새규칙", "EXC_NEW_92"] and "EXC_NEW_92" in _r92.get("rules_warning", "")
      and _r92["notes"][0] == _r92["rules_warning"] and _r92["final"] == ENG.run(CLEAN)["final"], (_e92.stale, _r92.get("notes")))

# 93. 근거 문구를 엑셀·화면에 읽기 쉽게: 칸 안에서 줄을 나누고, 문구마다 위치·까닭을 붙이고, 문구가 없으면 그 까닭을 적는다
_t93 = _x81["text"].split("\n")
check("93 판정 이유 글자(줄 나눔)", _t93[0].startswith("1. [등록불가] 냉장냉동:") and any('근거 "-18도 이하, 냉동 보관" ←' in x and "보관 문구" in x for x in _t93)
      and any(x.strip() == ex.NO_QUOTE_HOLD for x in _t93) and any(x.strip().startswith("조치 ") for x in _t93), _t93)
check("93 칠할 문구와 까닭", _x81["mark_info"] == [{"q": "-18도 이하, 냉동 보관", "why": "보관 문구", "type": "냉장냉동", "verdict": "DROP", "where": _l80["where"]}]
      and _x81["items"][1]["no_quote"] == ex.NO_QUOTE_HOLD and _x81["items"][0]["no_quote"] == "", _x81["mark_info"])
_p93 = ex.build({"id": "2", "final": "APPROVE", "checks": [{"check": "CF_ROOT", "name": "냉장냉동", "verdict": "APPROVE", "findings": [
    {"rule_id": "CF-보관OK", "verdict": "APPROVE", "message": "실온/상온 보관방법 확인 → 등록가능"}]}]},
    {"evidence": {"CF_ROOT": [{"q": "실온 보관", "where": "상세 이미지 1번째", "ctx": "실온 보관", "why": "판정에 쓴 보관 문구", "rules": ["CF-보관"]}]}})
check("93 통과 근거도 칠한다", _p93["marks"] == [] and [m["verdict"] for m in _p93["mark_info"]] == ["APPROVE"] and "실온 보관" in _p93["text"], _p93)
check("93 여러 항목은 줄마다", rp._bullets(["가", "나", "가"]) == "• 가\n• 나" and rp._bullets(["가"]) == "가" and rp._bullets([]) == ""
      and rp._bullets(["가" * 30, "나" * 30, "다" * 30], 70).endswith("… 외 1개"))
_f93, _rows93 = rp.build_rows({"1": dict(_r81, explain=_x81, notes=["메모 하나", "메모 둘"])})
check("93 결과표 근거 문구 열", _rows93[0]["근거 문구"].split("\n")[0] == '[냉장냉동] "-18도 이하, 냉동 보관" ← ' + _l80["where"] + " · 보관 문구"
      and "[공통 검수] " + ex.NO_QUOTE_HOLD in _rows93[0]["근거 문구"] and _rows93[0]["판정 메모"] == "• 메모 하나\n• 메모 둘"
      and "\n" in _rows93[0]["판정 이유"], _rows93[0])
_k93 = rp.key_row({"VIID": "1", "새엔진": "DROP", "_explain": _x81})["이유와 근거"]
_p93b = rp._reason_parts(_k93)
check("93 첫 시트 근거 칸", ("-18도 이하, 냉동 보관", "h") in _p93b and _p93b[-1][0].endswith(_l80["where"] + " · 보관 문구") and _p93b[0][1] == "b"
      and all(t.strip() for t, _ in _p93b), _p93b)
_js93 = ex.view_js()
check("93 화면: 칠한 글자에 까닭", all(w in _js93 for w in ("data-ob-why", "mark_info", "obNoQuote", "{0,12}")))

# 94. 오인 문구는 단어만이 아니라 그 문장째 보여 주고, 무엇 때문에 걸렸는지 한 줄로 모아 적는다
_s94 = [("image", "상세 이미지 1번째", "편안한 착용감\n무릎 통증 완화에 도움을 주는 보호대 입니다\n사이즈 안내")]
_q94 = [dict(ex.locate(w, _s94, line=True), why=y) for w, y in (("보호대", "의료기기 품목표의 단어 (의료기기 품목: 부목)"), ("통증", ex.WHY_MISLEAD), ("완화", ex.WHY_MISLEAD))]
check("94 문장째 보여 주기", all(q["ctx"] == "무릎 통증 완화에 도움을 주는 보호대 입니다" for q in _q94) and "편안한 착용감" in ex.locate("통증", _s94)["ctx"], _q94)
_m94 = ex.merged(_q94)
check("94 같은 문장은 한 줄", len(_m94) == 1 and _m94[0]["qs"] == ["보호대", "통증", "완화"] and len(_m94[0]["whys"]) == 2
      and ex.quote_line(_m94[0]).startswith('"무릎 통증 완화에 도움을 주는 보호대 입니다" 에서 \'보호대\', \'통증\', \'완화\' ← 상세 이미지 1번째'), _m94)
check("94 걸린 문구 한 줄", ex.point_of(_q94) == "의료기기 품목표의 단어 (의료기기 품목: 부목): '보호대' + " + ex.WHY_MISLEAD + ": '통증', '완화'", ex.point_of(_q94))
_x94 = ex.build({"id": "3", "final": "REJECT", "checks": [{"check": "ML_ROOT", "name": "의료기기 오인광고", "verdict": "REJECT", "findings": [
    {"rule_id": "MD-오인문구증빙", "verdict": "REJECT", "message": "오인 문구 → 증빙 요청"}]}]}, {"evidence": {"ML_ROOT": [dict(q, rules=[]) for q in _q94]}})
_k94 = rp.key_row({"VIID": "3", "새엔진": "REJECT", "_explain": _x94})["이유와 근거"][0][2]
check("94 엑셀·글자에 걸린 문구", "걸린 문구 " in _x94["text"] and len(_k94) == 1
      and _k94[0][1] == ["보호대", "통증", "완화"] and all(w in ex.view_js() for w in ("obMerge", "it.point")), (_x94["text"], _k94))

# 95. 비식품 보관방법은 가이드 기준(0~30℃ 범위, 냉장·냉동·냉소·냉암, 권장·개봉 후·사용방법, 함께 적힌 경우, 저온보관)으로 본다
_c95 = {"-5℃ ~ 20℃ 보관": "DROP", "20℃ ~ 40℃ 보관": "DROP", "냉소에 보관": "DROP", "냉암소에 보관": "DROP", "냉장 보관": "DROP",
        "2~8℃에서 보관": "DROP", "25℃ 이하 보관": "DROP", "35℃ 이상 보관": "DROP",
        "5℃ ~ 30℃ 보관": "DROP", "1~30℃ 보관": "DROP", "-1~30℃ 보관": "APPROVE", "0~30℃ 보관": "APPROVE",
        "-10℃ ~ 50℃ 보관": "APPROVE", "실온 보관": "APPROVE", "30℃ 이하 보관": "APPROVE",
        "5℃ 이상 30℃ 이하 보관": "DROP", "1~30℃ 실온 보관": "CONDITIONAL", "개봉 후 냉장보관": "APPROVE", "냉장보관 권장": "APPROVE",
        "냉동실에 최소 2시간 이상 보관 후 팩에 넣어 사용하세요": "APPROVE",
        "보관 환경 -10~70℃, 10~80% RH(No Condensation), 50~106kPa": "APPROVE",
        "냉장보관 또는 실온보관": "CONDITIONAL", "냉암소 또는 서늘한 곳에 보관": "CONDITIONAL",
        "-5℃ ~ 20℃ 보관 혹은 실온(상온)보관": "CONDITIONAL", "저온창고에서 보관한 상품입니다": "CONDITIONAL"}
_g95 = {t: (lb.nonfood_storage_line(t) or ("",))[0] for t in _c95}
check("95 비식품 보관 문장 분류", _g95 == _c95, {t: v for t, v in _g95.items() if v != _c95[t]})
check("95 보관 문장이 아니면 안 본다", all(lb.nonfood_storage_line(t) is None for t in (
    "동작 환경 10~40℃", "고온(30℃ 이상)·저온(0℃ 이하)을 피하여 보관", "냉장 보관하지 마세요", "편안하게 쓰는 생활용품"))
      and lb.nonfood_storage_line("2~8℃", True)[0] == "DROP" and lb.nonfood_storage_line("냉동실에 넣으면 더 재미있게 놀 수 있어요", True)[0] == "APPROVE")
check("95 온도 표", not lb.temp_in_room(5, 30) and not lb.temp_in_room(1, 30) and lb.temp_in_room(-1, 30) and lb.temp_in_room(-10, 50) and lb.temp_in_room(0, 30)
      and not lb.temp_in_room(-5, 20) and not lb.temp_in_room(20, 40))
_n95 = lb.nonfood_storage(["실온 보관", "냉암소에 보관"])
check("95 여러 문장은 무거운 쪽", _n95[0] == "DROP" and _n95[1] == "냉암소에 보관" and lb.nonfood_storage(["사이즈 안내"]) is None, _n95)
check("95 소명이 있으면 조건부가 풀린다",
      lb.nonfood_storage(["냉장보관 또는 실온보관", "판매상품은 실온보관 가능한 제품입니다"])[0] == "APPROVE"
      and lb.nonfood_storage(["냉암소 또는 서늘한 곳에 보관", "판매상품은 -10 ~ 40 ℃ 에 보관 가능한 제품입니다."])[0] == "APPROVE"
      and lb.nonfood_storage(["저온창고에서 보관한 상품입니다"], doc_ok=True)[0] == "APPROVE"
      and lb.nonfood_storage(["냉장보관 또는 실온보관"])[0] == "CONDITIONAL"
      and lb.nonfood_storage(["냉장보관", "판매상품은 실온보관 가능한 제품입니다"], doc_ok=True)[0] == "DROP")

# 96. '의료 기기가 아닙니다'처럼 띄어 읽힌 글자도 의료기기가 아니라는 설명으로 본다
check("96 띄어 읽힌 의료기기 아님", all(lb.NOT_DEVICE_RE.search(t) for t in (
    "본 제품은 의료 기기가 아닙니다", "본 제품은 의료기기가 아닙니다", "본제품은의료기기가아닙니다", "의료기기 아님"))
      and not lb.NOT_DEVICE_RE.search("의료기기 1등급 신고 제품") and not lb.NOT_DEVICE_RE.search("의료 서비스가 아닌 운동 프로그램"))

# 97. 작업자 결과를 넘기면 첫 시트에 작업자·일치 열이, 요약 시트에 일치율과 다른 이유가 생긴다 (값이 글자만 와도, 목록으로 와도 받는다)
_r97 = {"1": {"id": "1", "final": "APPROVE", "checks": []}, "2": {"id": "2", "final": "REJECT", "checks": [
    {"check": "CF_ROOT", "name": "냉장냉동", "verdict": "REJECT", "findings": [{"rule_id": "CF-서류요청", "verdict": "REJECT", "message": "서류 요청"}]}]},
        "3": {"id": "3", "final": "APPROVE", "checks": []}}
_w97 = rp._workers({"1": "approve", "2": {"verdict": "APPROVE", "reason": "실온 확인"}})
_f97, _rows97 = rp.build_rows(_r97, None, _w97)
_s97 = rp.summary_data(_r97, _rows97, _w97)
check("97 요약의 일치율과 다른 이유", _s97["work"] == (2, 1) and _s97["causes"][0][0] == 1 and "엔진 REJECT / 작업자 APPROVE" in _s97["causes"][0][1], _s97)
check("97 작업자 결과가 없으면 없음", rp.summary_data(_r97, rp.build_rows(_r97)[1], {})["work"] == (0, 0)
      and rp._workers([{"VIID": "5", "판정": "DROP", "사유": "냉장"}]) == {"5": {"VIID": "5", "판정": "DROP", "사유": "냉장", "verdict": "DROP", "reason": "냉장"}})
try:
    import openpyxl as _ox97
    with tempfile.TemporaryDirectory() as _d97:
        rp.write_results(os.path.join(_d97, "r.xlsx"), _r97, None, {"1": "APPROVE", "2": "APPROVE"})
        _wb97 = _ox97.load_workbook(os.path.join(_d97, "r.xlsx"))
        _h97 = [c.value for c in _wb97["검수결과"][2]]
        check("97 엑셀에 시트와 열", _wb97.sheetnames == ["검수결과", "요약"] and "작업자" in _h97 and "일치" in _h97, (_wb97.sheetnames, _h97))
        rp.write_results(os.path.join(_d97, "n.xlsx"), _r97)
        check("97 작업자 결과 없으면 열 없음(엑셀)", "작업자" not in [c.value for c in _ox97.load_workbook(os.path.join(_d97, "n.xlsx"))["검수결과"][2]])
except ImportError:
    pass

# 98. 판정 규칙에 예외 규칙이 빠져 있으면(convert를 다시 안 돌린 상태) 보완 파일에서 바로 채워 판정한다
from onboard_check import engine as _eg98
import copy as _copy98
_patch98 = {"nodes": {"N_ROOT": {"replace": {"each": ["A"], "exceptions": [
    {"id": "EXC_T", "fact": "facts.EXC_T", "verdict": "REJECT", "message": "배너 없음"}]}}, "N_NEW": {"new": {"verdict": "APPROVE"}}}}
_rules98 = {"version": "from-cypher-x", "checks": [{"id": "N_ROOT", "name": "시험", "nodes": {"N_ROOT": {"each": ["A"]}, "A": {"verdict": "APPROVE"}}}]}
with tempfile.TemporaryDirectory() as _d98:
    _pp98 = os.path.join(_d98, "p.json")
    with open(_pp98, "w", encoding="utf-8") as _f98:
        json.dump(_patch98, _f98, ensure_ascii=False)
    _a98 = _copy98.deepcopy(_rules98)
    _h98 = _eg98.heal_rules(_a98, _pp98)
    check("98 빠진 예외를 채운다", _h98 == ["EXC_T"] and _a98["checks"][0]["nodes"]["N_ROOT"]["exceptions"][0]["verdict"] == "REJECT"
          and _a98["checks"][0]["nodes"]["N_ROOT"]["each"] == ["A"], (_h98, _a98))
    check("98 이미 있으면 그대로", _eg98.heal_rules(_a98, _pp98) == [] and len(_a98["checks"][0]["nodes"]["N_ROOT"]["exceptions"]) == 1)
    _b98 = dict(_copy98.deepcopy(_rules98), version="example")
    check("98 convert로 만든 규칙만", _eg98.heal_rules(_b98, _pp98) == [] and "exceptions" not in _b98["checks"][0]["nodes"]["N_ROOT"])
    check("98 보완 파일이 없어도 멈추지 않음", _eg98.heal_rules(_copy98.deepcopy(_rules98), os.path.join(_d98, "none.json")) == [])

# 99. 판정에 쓴 이미지 글자를 결과에 싣는다 (화면이 일부 이미지만 그려도 글자와 음영이 보이게)
_env99 = {"s3": None, "vision_pairs": [({"hash": "h1"}, {"texts": ["보관 방법", "직사광선을 피해 서늘한 곳에 보관"], "storage": "서늘한 곳"}),
                                       ({"hash": "h2"}, {"texts": "한 줄 글자"}), ({"hash": "h3"}, {"texts": ["가" * 7000]})]}
_iv99 = lb.image_view_rows(_env99)
check("99 이미지 글자 목록", _iv99["total"] == 3 and [r["label"] for r in _iv99["rows"]] == ["이미지"] * 3
      and _iv99["rows"][0]["text"] == "보관 방법\n직사광선을 피해 서늘한 곳에 보관" and _iv99["rows"][0]["storage"] == "서늘한 곳"
      and _iv99["rows"][1]["text"] == "한 줄 글자" and "줄임" in _iv99["rows"][2]["text"] and len(_iv99["rows"][2]["text"]) < 6100, _iv99)
_res99 = ex.attach({"final": "APPROVE", "checks": []}, {"image_view": _iv99})
check("99 결과에 실림", _res99.get("images_view") == _iv99 and "images_view" not in ex.attach({"final": "APPROVE", "checks": []}, {}))
_js99 = ex.view_js()
check("99 화면 함수", "function obImages(" in _js99 and 'data-ob-part="images"' in _js99)

# 100. 그 자체가 의료기기인 구성품(부항기·채혈기·랜싯)은 구성품마다 허가·인증·신고번호를 따로 찾는다
_cfg100 = {"수동식 부항기": ["부항기", "부항컵"], "채혈기": ["란셋 디바이스", "채혈기", "사혈기"], "랜싯·채혈침": ["일회용수동랜싯", "랜싯", "란셋", "사혈침", "채혈침"]}
_n100 = "부항기 12컵+사혈기+사혈침100개+알콜솜100매"
_nt100 = [("품명 및 모델명", "부항기 12컵, 일회용수동랜싯, 알콜솜, 채혈기"), ("인증/허가 사항", "일회용수동랜싯:수인14-2455호, 알콜솜:의약외품 그 외 공산품")]
_im100 = ["스마트 한방 부항컵 본 제품은 의료기기가 아닙니다.", "란셋 디바이스 플라스틱 채혈기 본 제품은 의료기기가 아닌 공산품 입니다.",
          "제품명 일회용수동랜싯 품목허가번호 수인 14-2455호", "의약외품 알콜스왑 100매"]
_m100, _f100 = lb.md_parts_check(_n100, _nt100, _im100, "", _cfg100)
check("100 구성품마다 따로", _m100 == ["수동식 부항기", "채혈기"] and list(_f100) == ["랜싯·채혈침"] and "14-2455" in _f100["랜싯·채혈침"], (_m100, _f100))
check("100 다른 구성품의 번호를 빌리지 않는다",
      lb.md_parts_check(_n100, [], ["부항컵 12개 구성 채혈기 포함 일회용수동랜싯 품목허가번호 수인 14-2455호"], "", _cfg100)[0] == ["수동식 부항기", "채혈기"]
      and lb.md_parts_check(_n100, [], ["부항컵 인증번호 제인 20-1234호", "채혈기 신고번호 수신 21-55호", "랜싯 수인 14-2455호"], "", _cfg100)[0] == [])
check("100 구성품이 하나면 상품 어디에 있든 그 번호",
      lb.md_parts_check("수동식 부항기 12컵", [("인증/허가 사항", "제인 20-1234호")], [], "", _cfg100) == ([], {"수동식 부항기": "제인 20-1234"})
      and lb.md_parts_check("수동식 부항기 12컵", [], ["본 제품은 의료기기가 아닙니다"], "", _cfg100)[0] == ["수동식 부항기"])
check("100 해당 구성품이 없으면 보지 않는다",
      lb.md_parts_check("온열 찜질기 저주파 마사지기", [], ["의료기기가 아닙니다"], "", _cfg100) == ([], {})
      and lb.md_parts_check("부항기 모양 지우개", [], [], "", _cfg100) == ([], {})
      and lb.md_parts_check("란셋 디바이스 채혈기", [], [], "", _cfg100)[0] == ["채혈기"])
check("100 보완 파일에 목록과 예외", "부항기" in lb.load_md_parts().get("수동식 부항기", [])
      and "온열" not in json.dumps(lb.load_md_parts(), ensure_ascii=False) and "저주파" not in json.dumps(lb.load_md_parts(), ensure_ascii=False))

# 101. 냉장·냉동·저온 문장이 상품 보관에 대한 말인지 AI가 먼저 가른다 (원료·제조 관리 설명은 보관방법 판단에서 뺀다)
_p101 = "생산되는 대부분의 식품들은 원료 특성에 따라 일반창고와 저온창고에 보관하여 꼼꼼히 관리 후 상품으로 제조합니다"
_c101 = lb.scope_candidates(["고소한 맛", _p101, "보관방법  냉동보관(-18℃ 이하)", _p101, "서늘한 곳에 보관"])
check("101 냉장·냉동·저온 문장만 묻는다", _c101 == [_p101, "보관방법 냉동보관(-18℃ 이하)"], _c101)
_s101 = lb.scope_strip({"texts": ["고소한 맛", _p101, "서늘한 곳에 보관"], "storage": "저온창고에 보관하여 꼼꼼히 관리"}, [_p101])
check("101 설명 문장만 뺀다", _s101["texts"] == ["고소한 맛", "서늘한 곳에 보관"] and _s101["storage"] == "", _s101)


class _L101:
    allow_api = True
    storage_ai_dir = tempfile.mkdtemp()
    asked = 0

    def md_ask(self, prompt):
        _L101.asked += 1
        return _L101.reply


_L101.reply = '{"answers": [{"n": 1, "label": "process"}, {"n": 2, "label": "product"}, {"n": 9, "label": "process"}]}'
_l101 = _L101()
check("101 AI가 설명이라고 한 문장만", lb.Legacy.storage_scope_ai(_l101, _c101, "조미김") == [_p101]
      and lb.Legacy.storage_scope_ai(_l101, _c101, "조미김") == [_p101] and _L101.asked == 1, _L101.asked)
_L101.reply = "UNSURE"
check("101 답을 못 받으면 그대로 둔다", lb.Legacy.storage_scope_ai(_l101, ["냉장 보관하세요"], "") == [] and lb.Legacy.storage_scope_ai(_l101, [], "") == [])

# 102. 확약서의 제조사·판매자명·상품명을 상품 정보와 대조 (확실히 다르면 보완 요청, 애매하면 사람 확인, 상품명은 메모만)
check("102 이름 비교", dr.name_match("(주)한빛무역상사", "한빛무역상사(HANBIT TRADE)") == "same"
      and dr.name_match("Hanbit Trade Co., Ltd.", "한빛무역상사(HANBIT TRADE)") == "same"
      and dr.name_match("가나화학", "다라마바산업") == "diff" and dr.name_match("한빛무역상사", "한빛무억상사") == "unsure"
      and dr.name_match("가나화학", "상품 상세페이지 참조") == "" and dr.name_match("", "가나화학") == "")
_d102 = lambda **k: dr.clean_detail(dict({"kind": "other"}, **k))
_lb102 = _d102(kind="label", maker="가나화학")
_i102 = {"names": ["가나 다목적 세정제 500ml"], "maker": "가나화학", "seller": "한빛무역상사(HANBIT TRADE)"}
_c102 = lambda **k: [_d102(**dict(dict(kind="chem_pledge", seal="stamp", ids=["222"], maker="(주)가나화학", seller="한빛무역상사"), **k)), _lb102]
check("102 화학물질첨부확약서: 제조사 같으면 그대로, 다르면 보완, 비슷하면 사람 확인",
      dr.chem_pledge_state(_c102(), ["222"], _i102)[0] == "완전"
      and dr.chem_pledge_state(_c102(maker="다라마바산업"), ["222"], _i102)[0] == "불완전"
      and "제조사(수입사)명이 상품 정보와 다름" in dr.chem_pledge_state(_c102(maker="다라마바산업"), ["222"], _i102)[1]
      and dr.chem_pledge_state(_c102(maker="가니화학"), ["222"], _i102)[0] is None
      and dr.chem_pledge_state(_c102(maker="다라마바산업"), ["222"])[0] == "완전"
      and dr.chem_pledge_state(_c102(maker="다라마바산업"), ["222"], dict(_i102, maker="상세페이지 참조"))[0] == "완전",
      dr.chem_pledge_state(_c102(maker="가니화학"), ["222"], _i102))
_s102 = lambda **k: [_d102(**dict(dict(kind="same_pledge", seal="stamp", ids=["222"], product_names=["가나 세정제"], seller="한빛무역상사"), **k))]
check("102 동일제품확약서: 판매자명 대조",
      dr.same_pledge_state(_s102(), ["222"], _i102)[0] == "ok"
      and dr.same_pledge_state(_s102(seller="전혀다른상사"), ["222"], _i102)[0] == "bad"
      and dr.same_pledge_state(_s102(seller="", issuer="전혀다른상사"), ["222"], _i102)[0] == "unsure"
      and dr.same_pledge_state(_s102(seller="전혀다른상사"), ["222"])[0] == "ok")
_n102 = dr.pledge_name_notes(_s102(product_names=["전혀 다른 윤활유"]) + [_d102(kind="msds", product_names=["GN-500 Cleaner"])], _i102)
check("102 상품명은 메모만", len(_n102) == 2 and "반려하지 않음" in _n102[0] and "GN-500" in _n102[1]
      and dr.same_pledge_state(_s102(product_names=["전혀 다른 윤활유"]), ["222"], _i102)[0] == "ok"
      and dr.pledge_name_notes(_s102(product_names=["가나 다목적 세정제", "GN-500 Cleaner"]) + [_d102(kind="msds", product_names=["GN-500 Cleaner"])], _i102) == [], _n102)

# 103. 화학물질 목록에서 CAS 번호로 물질 표시와 물질별 함량기준을 찾는다 (1% 고정이 아님)
from onboard_check import chem_lookup as cl  # noqa: E402
check("103 번호 다듬기", cl.norm_cas("CAS No. 64 - 17 - 5") == "64-17-5" and cl.norm_cas("7439‑92‑1") == "7439-92-1" and cl.norm_cas("영업비밀") == "")
check("103 함량기준 읽기",
      cl.parse_limits("유독물질 : 인체급성유해성 : 25%, 인체만성유해성 : 0.1%, 생태유해성 : 25% / 제한물질 : 납[Lead; 7439-92-1] 및 이 를0.009% 초과 함유한 혼합물")
      == [("유독물질", 0.1, "이상"), ("제한물질", 0.009, "초과")]
      and cl.parse_limits("사고대비물질 : 염화 메틸 및 이를 1% 이상 함유한 혼합물") == [("사고대비물질", 1.0, "이상")] and cl.parse_limits("") == [])
_x103 = cl.build([["NO", "CAS번호", "영문명", "국문명", "기존", "급성·만성·생태", "사고대비", "제한/금지/허가", "중점", "잔류",
                   "유해특성분류 및 혼합물 함량기준(%)", "등록대상기존화학물질", "기존물질여부"],
                  ["1", "11-11-1", "A", "가", "KE-1", "", "", "", "별표-1", "", "유독물질 : 인체만성유해성 : 0.1%", "", "Y"],
                  ["2", "22-22-2", "B", "", "KE-2", "", "", "", "", "", "", "", "Y"],
                  ["3", "-", "C", "", "", "", "", "", "", "", "유독물질 : 생태유해성 : 25%", "", "N"],
                  ["4", "33-33-3", "D", "", "", "", "", "", "", "", "", "", ""]], "시험")
check("103 목록 변환", _x103["items"] == {"11-11-1": {"n": "가", "k": "Y", "l": [["유독물질", 0.1, "이상"]], "m": ["중점관리물질"]}}
      and _x103["existing_Y"] == ["22-22-2"] and _x103["skipped_no_cas"] == 1, _x103)
_i103 = cl.lookup("7646-79-9")
check("103 실제 목록 조회", _i103 and _i103["existing"] == "Y" and ("유독물질", 0.1, "이상") in _i103["limits"] and cl.lookup("999-99-9") is None
      and cl.describe(cl.lookup("64-17-5")) == "64-17-5: 기존화학물질" and cl.describe(None) == "", _i103)
check("103 기준 비교", cl.over_limit(0.5, ("유독물질", 0.1, "이상")) is True and cl.over_limit(0.05, ("유독물질", 0.1, "이상")) is False
      and cl.over_limit(0.009, ("제한물질", 0.009, "초과")) is False and cl.over_limit(None, ("유독물질", 0.1, "이상")) is None
      and lb._percent_of("100 ppm") == 0.01 and lb._percent_of("5~10%") == 10 and lb._percent_of("영업비밀") is None)
_lim103 = ("유독물질", 25.0, "이상")
check("103 미만과 이하", cl.over_limit(lb._percent_of("25% 미만"), _lim103) is False and cl.over_limit(lb._percent_of("25% 이하"), _lim103) is True
      and cl.over_limit(lb._percent_of("< 25 %"), _lim103) is False and cl.over_limit(lb._percent_of("≤25%"), _lim103) is True
      and cl.over_limit(lb._percent_of("<=25%"), _lim103) is True and cl.over_limit(lb._percent_of("10% 이상 25% 미만"), _lim103) is False
      and cl.over_limit(lb._percent_of("0.009% 이하"), ("제한물질", 0.009, "초과")) is False
      and cl.over_limit(lb._percent_of("0.1% 미만"), ("유독물질", 0.1, "이상")) is False)
check("103 서류 질문에 성분 함량", '"components"' in dr.DOC_PROMPT
      and dr.clean_detail({"kind": "msds", "components": [{"cas": "64-17-5", "percent": "10%"}, {"percent": "x"}, "y"]})["components"]
      == [{"cas": "64-17-5", "percent": "10%"}, {"cas": "", "percent": "x"}])  # 번호 칸이 빈 성분도 남긴다 (수정 136)

# 104. 판단 전용 AI(디시전 2) 비교 모드: 판정에는 쓰지 않고 답과 확률만 나란히 적는다
import io  # noqa: E402
import tempfile as _tf104  # noqa: E402
from onboard_check import decision2 as d2m  # noqa: E402
_dir104 = _tf104.mkdtemp()
_w104 = lambda d: (io.open(os.path.join(_dir104, "c.json"), "w", encoding="utf-8").write(json.dumps(d)), os.path.join(_dir104, "c.json"))[1]
check("104 설정이 없거나 꺼져 있으면 안 함", d2m.load(os.path.join(_dir104, "없음.json")) is None and d2m.load(_w104({"enabled": False, "project": "p"})) is None
      and d2m.load(_w104({"enabled": True, "project": "<프로젝트 이름>"})) is None)
_c104 = d2m.load(_w104({"enabled": True, "project": "p1"}))
check("104 설정과 주소", _c104 and _c104["model"] == "gemini-decision-2" and d2m.url_of(_c104).endswith("/v1beta1/projects/p1/locations/global/decisions"), _c104)
_q104 = d2m.questions(True, ["가 문장", "나 문장"])
check("104 질문 묶음", list(_q104) == ["medical_claim", "not_device_statement", "storage_scope_1", "storage_scope_2"]
      and _q104["medical_claim"]["type"] == "noul" and set(_q104["storage_scope_1"]["criteria"]) == {"product", "process", "other", "unclear"}
      and list(d2m.questions()) == ["medical_claim"])
_b104 = d2m.body_of(_c104, d2m.input_text("상품", "", "고시", "글" * 9000), _q104)
check("104 글자만 보냄", [x["type"] for x in _b104["input"]] == ["text"] and len(_b104["input"][0]["text"]) <= d2m.MAX_TEXT)
_r104 = {"answers": {"medical_claim": {"noul": 0.0044, "confidence": 0.9956, "type": "noul"},
                     "not_device_statement": {"noul": 0.93, "type": "noul"},
                     "storage_scope_1": {"choice": "process", "probabilities": {"process": 0.8, "product": 0.1, "unclear": 0.1}, "confidence": 0.8},
                     "storage_scope_2": {"choice": "엉뚱한 답"}}, "usage": {"total_input_tokens": 157, "total_output_tokens": 0}}
_g104 = d2m.read_answers(_r104, _q104)
check("104 응답 읽기", _g104 == {"medical_claim": {"answer": "아니오", "p": 0.9956, "p_yes": 0.0044},
                               "not_device_statement": {"answer": "예", "p": 0.93, "p_yes": 0.93},
                               "storage_scope_1": {"answer": "process", "p": 0.8}} and d2m.read_answers({"error": "x"}, _q104) == {}, _g104)
_cmp104 = d2m.compare(_g104, True, None, ["가 문장", "나 문장"], {"가 문장": "process"})
check("104 나란히 적기", [(x["question"], x["ours"], x["d2"], x["same"]) for x in _cmp104]
      == [("의료 효능 표방", "예", "아니오", "X"), ("의료기기 아님 소명 문장", "", "예", ""), ("보관 문장 구분", "원료·제조 설명", "원료·제조 설명", "O")], _cmp104)
_n104, _post104 = [], d2m.post
d2m.post = lambda cfg, body: (_n104.append(1), _r104)[1]
_a104 = d2m.ask(_c104, "글", _q104, _dir104)
_a104b = d2m.ask(_c104, "글", _q104, _dir104)
d2m.post = lambda cfg, body: (_ for _ in ()).throw(TimeoutError("늦음"))
_a104c = d2m.ask(_c104, "다른 글", _q104, _dir104)
d2m.post = _post104
check("104 저장해 둔 답과 실패", _a104 == (_g104, "") and _a104b == (_g104, "") and len(_n104) == 1 and _a104c[0] == {} and "호출 실패" in _a104c[1]
      and d2m.ask(_c104, "또 다른 글", _q104, _dir104, allow_api=False)[0] == {}, (_a104c, len(_n104)))
_res104 = {"1": {"final": "REJECT", "explain": {"decision2": _cmp104}}, "2": {"final": "APPROVE", "explain": {}}}
_sh104 = d2m.sheet(_res104, {"1": {"text": {"name": "가 상품"}}}, {"1": {"verdict": "reject"}})
check("104 엑셀 시트", _sh104 and _sh104[0] == "디시전2 비교" and len(_sh104[3]) == 3 and _sh104[3][0]["일치"] == "X" and _sh104[3][0]["작업자"] == "REJECT"
      and any("99% 이상: 1개 중 0개 같음" in x for x in _sh104[1]) and d2m.sheet({"2": _res104["2"]}) is None, _sh104 and _sh104[1])
check("104 확률 구간", [d2m.band(x) for x in (0.995, 0.96, 0.91, 0.85, 0.5, None)] == ["99% 이상", "95~99%", "90~95%", "80~90%", "80% 미만", "확률 없음"])
check("104 엔진에 연결", "decision2_compare" in io.open(os.path.join(os.path.dirname(os.path.abspath(lb.__file__)), "legacy_bridge.py"), encoding="utf-8").read()
      and not os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules", "decision2.json")))

# 105. 확약서 같은 서류 파일 안에 라벨이 함께 들어 있으면 라벨 제출로 본다
_p105 = dr.clean_detail({"kind": "chem_pledge", "seal": "stamp", "ids": ["222"], "maker": "가나화학", "pages_complete": "yes",
                         "has_label": True, "label_maker": "가나화학"})
_n105 = dr.clean_detail({"kind": "chem_pledge", "seal": "stamp", "ids": ["222"], "maker": "가나화학", "pages_complete": "yes"})
check("105 질문에 함께 든 라벨", '"has_label"' in dr.DOC_PROMPT and '"label_maker"' in dr.DOC_PROMPT and _p105["has_label"] is True and _n105["has_label"] is False)
check("105 함께 든 라벨 인정", dr.label_issue([_p105], True, False) == "" and dr.chem_pledge_state([_p105], ["222"])[0] == "완전", dr.chem_pledge_state([_p105], ["222"]))
check("105 라벨이 없으면 그대로 요청", dr.label_issue([_n105], True, False) == "라벨 미제출 → 라벨 요청" and dr.chem_pledge_state([_n105], ["222"])[0] == "불완전")
check("105 확약서 본문의 제조사는 라벨 것으로 치지 않음", "제조·수입사 확인 불가" in dr.label_issue([dict(_p105, label_maker="")], True, False)
      and dr.label_issue([dict(_p105, label_maker="")], False, False) == "")
check("105 함께 든 라벨의 그림문자", "MSDS 요청" in dr.label_issue([dict(_p105, label_ghs=True)], True, False))
check("105 라벨 파일은 예전대로", [d["maker"] for d in dr.labels_of([dr.clean_detail({"kind": "label", "maker": "다라"}), _p105, _n105])] == ["다라", "가나화학"])

# 106. 위험물·유해물질을 살펴본 상품은 무엇으로 보고 어떻게 결론 냈는지 한 줄로 남긴다
_t106 = lb.load_dgtg()
_b106 = lambda item, ptype, cats, name, out=False: lb.dg_basis_note(item, ptype, cats, lb.dgtg_lookup(item, name, "", _t106), out)
check("106 품목 판단으로 통과", _b106("수성페인트", "수성 페인트", [("_dg_approve", "x")], "친환경 수성페인트 1L")
      == "위험물·유해물질(DG/TG) 확인: 상품을 '수성페인트'(으)로 판단 → 품목표 '검수 없이 승인' (페인트류: 수성페인트) → 서류 없이 통과 / 유해물질(TG) 지정 품목 아님",
      _b106("수성페인트", "수성 페인트", [("_dg_approve", "x")], "친환경 수성페인트 1L"))
_u106 = _b106("유성페인트", "유성 페인트", [("DG/TG", "x")], "유성페인트 1L")
check("106 서류 검수와 TG 지정", "→ 서류로 검수 / 유해물질(TG 지정 품목 (페인트류: 유성페인트)) → MSDS 성분 확인" in _u106 and _u106.count("TG 지정 품목") == 1, _u106)
check("106 대상 아님", "AI가 위험물이 들어 있지 않은 상품으로 판단 → 검수 대상 아님(통과)" in _b106(None, "페인트 붓", [("_dg_no_hazard", "x")], "페인트 붓 세트", True))
check("106 살펴볼 것이 없던 상품은 없음", _b106(None, "수면 밴드", [("냉장냉동", "x")], "수면 밴드") == "")

# 107. 확약서와 상품 정보 대조 결과 한 줄, 어떤 제품군이라 검수유형에 해당하지 않는지
_i107 = {"maker": "가나화학", "seller": "나다상사"}
_c107 = dr.clean_detail({"kind": "chem_pledge", "seal": "stamp", "ids": ["222"], "maker": "(주)가나화학", "seller": "나다상사"})
_s107 = dr.clean_detail({"kind": "same_pledge", "seal": "stamp", "ids": ["999"], "product_names": ["세정제"], "issuer": "가나화학"})
_m107 = dr.pledge_match_notes([_c107, _s107], ["222"], _i107)
check("107 확약서 대조 한 줄", _m107 == ["화학물질첨부확약서와 상품 정보 대조: 상품 번호 일치, 제조사 일치 100%, 판매자명 일치 100%",
                                    "동일제품확약서와 상품 정보 대조: 이 상품 번호가 목록에 없음, 판매자명 다름 25% (확약서 '가나화학', 상품 정보 '나다상사')"], _m107)
check("107 일치 정도", dr.name_score("(주)가나화학", "가나화학") == 100 and dr.name_score("가나화학", "") is None
      and 50 <= dr.name_score("가나화학공업", "가니화학") < 100, dr.name_score("가나화학공업", "가니화학"))
check("107 상품 정보가 없으면 대조 안 함", dr.pledge_match_notes([_c107], ["222"], {}) == ["화학물질첨부확약서와 상품 정보 대조: 상품 번호 일치, 제조사 대조 안 함(상품 정보에 값 없음), 판매자명 대조 안 함(상품 정보에 값 없음)"]
      and dr.pledge_match_notes([], ["222"], _i107) == [])
_r107 = {"final": "APPROVE", "checks": [{"check": "ALL_ROOT", "name": "공통 검수", "verdict": "APPROVE", "findings": []},
                                       {"check": "DG_ROOT", "name": "위험물 (DG)", "verdict": "NA", "findings": []},
                                       {"check": "CF_ROOT", "name": "냉장냉동", "verdict": "NA", "findings": []}]}
_p107 = {"legacy": {"product_type": "의류(티셔츠)"}}
check("107 제품군 표시", ex.scope_note(_r107, _p107) == "제품군: '의류(티셔츠)'(으)로 판단 → 검수유형에 해당하지 않음 (위험물 (DG), 냉장냉동)"
      and ex.scope_note(_r107, {}) == "" and "제품군 '의류(티셔츠)' → 검수유형에 해당하지 않음" in rp.summarize(_r107, _p107)[0])
_r107b = dict(_r107, checks=_r107["checks"][:2] + [dict(_r107["checks"][2], verdict="APPROVE")])
check("107 해당하는 유형이 있으면", ex.scope_note(_r107b, _p107) == "제품군: '의류(티셔츠)'(으)로 판단 → 검수유형 냉장냉동에 해당 (그 밖의 검수유형에는 해당하지 않음)")
_a107 = ex.attach(dict(_r107), _p107)
check("107 결과에 붙음", _a107["notes"][0].startswith("제품군: ") and _a107["explain"]["text"].startswith("제품군: ") and _a107["explain"]["scope"])

# 108. 엑셀·화면 정리: 셀러에게 요청할 것은 구체적으로, 요약 시트 숫자(일치율), 상세 시트의 내부 표기 정리, 화면 맨 위 정보
_it108 = {"type": "위험물 (DG)", "verdict": "REJECT", "reason": "필수서류가 없거나 항목이 빠짐", "quotes": [], "action": "빠진 서류 요청",
          "detail": ["화학물질첨부확약서 누락: 직인(자필 서명은 안 됨, 도장 필요) (서류 1번)", "위험물 (DG) 서류: 제출 없음 → 세트 중 하나 필요: 1) 가 / 2) 나", "참고 한 줄"]}
_k108 = rp.key_row({"VIID": "9", "새엔진": "REJECT", "_explain": {"items": [_it108], "passed": []}})
check("108 셀러에게 요청은 구체적으로", _k108["셀러에게 요청"] == "화학물질첨부확약서 보완: 직인(자필 서명은 안 됨, 도장 필요) (서류 1번)\n서류 세트 중 하나 제출\n1) 가\n2) 나"
      and _k108["참고"] == "", _k108)
_res108 = {"1": {"final": "REJECT", "checks": [{"check": "DG_ROOT", "name": "위험물 (DG)", "verdict": "REJECT"}, {"check": "ALL_ROOT", "name": "공통", "verdict": "APPROVE"}],
                 "explain": {"items": [_it108]}},
           "2": {"final": "APPROVE", "checks": [{"check": "DG_ROOT", "name": "위험물 (DG)", "verdict": "NA"}], "explain": {"items": []}}}
_d108 = rp.summary_data(_res108, [{"새엔진": "REJECT", "작업자": "REJECT", "일치": "O", "못 읽은 자료": "이미지"}, {"새엔진": "APPROVE", "작업자": "REJECT", "일치": "X"}])
check("108 요약 숫자", _d108["finals"]["REJECT"] == 1 and _d108["missing"] == 1 and _d108["work"] == (2, 1)
      and _d108["by_final"] == {"REJECT": [1, 1], "APPROVE": [1, 0]} and _d108["types"] == [("위험물 (DG)", {"REJECT": 1, "NA": 1})]
      and _d108["top"][0][0] == ("위험물 (DG)", "필수서류가 없거나 항목이 빠짐", "REJECT"), _d108)
_a108 = ex.attach({"id": "5", "final": "APPROVE", "checks": [{"check": "DG_ROOT", "name": "위험물 (DG)", "verdict": "NA"}, {"check": "ALL_ROOT", "name": "공통", "verdict": "APPROVE"}]},
                  {"text": {"name": "가 상품"}})
check("108 화면 맨 위 정보", _a108["explain"]["name"] == "가 상품" and _a108["explain"]["types_na"] == ["위험물 (DG)"])
_js108 = ex.view_js()
check("108 화면 부품", all(w in _js108 for w in ("function obAsks(", "셀러에게 요청할 것", "사람이 확인할 것", "function obMatch(", "docTags(", "obCopy(", "해당 없는 유형")))

# 109. 단건 화면에서 AI가 제대로 읽고 판별했는지 검증: 이미지 원본과 읽은 글자를 나란히, 읽지 못한 이미지도 목록에, 상세 글·고시, 근거에서 자료로 이동
_s3_109 = {"images": [{"cdnPath": "a/rep1.jpg"}], "contents": [{"contentDetails": [{"content": '<img src="http://x/sdp1.jpg"><img src="http://x/sdp2.jpg"><p>상세 글 본문</p>'}]}],
           "notices": [{"noticeCategoryDetailName": "보관방법", "content": "실온 보관"}]}
_iv109 = lb.image_view_rows({"s3": _s3_109, "vision_pairs": [({"cdn_path": "http://x/sdp1.jpg"}, {"texts": ["냉동 보관"]}), ({"cdn_path": "a/rep1.jpg"}, {"texts": "대표 글"})]}, "https://img.example/")
_rows109 = {r["label"]: r for r in _iv109["rows"]}
check("109 이미지 원본과 읽은 글자", _iv109["total"] == 3 and len(_iv109["rows"]) == 3
      and _rows109["대표·추가 이미지 1번째"]["src"] == "https://img.example/a/rep1.jpg" and _rows109["대표·추가 이미지 1번째"]["text"] == "대표 글"
      and _rows109["상세 이미지 1번째"]["read"] and _rows109["상세 이미지 1번째"]["src"] == "http://x/sdp1.jpg"
      and _rows109["상세 이미지 2번째"]["read"] is False and _rows109["상세 이미지 2번째"]["text"] == "", _iv109)
check("109 상세 글·고시", any(t["label"] == "고시정보 '보관방법'" and t["text"] == "실온 보관" for t in _iv109["texts"])
      and any(t["label"] == "상세페이지 글" and "상세 글 본문" in t["text"] for t in _iv109["texts"]), _iv109["texts"])
check("109 주소 앞부분이 없으면 비움", lb.image_view_rows({"s3": _s3_109, "vision_pairs": []})["rows"][0]["src"] == "")
_js109 = ex.view_js()
check("109 화면 검증 부품", all(w in _js109 for w in ("function obGo(", "AI가 읽은 글자", "읽지 못함", "열어 봄", "상품정보제공고시", "크게 보기", "docInfo(")))

# 110. 탭이 있는 단건 검수 화면: 살펴본 문구 전부와 사유, 상품 정보, 이미지에서 본 것
_r110 = {"id": "7", "final": "REJECT", "checks": [
    {"check": "DG_ROOT", "name": "위험물 (DG)", "verdict": "REJECT", "findings": [{"rule_id": "DG-S3-불완전", "verdict": "REJECT", "message": "확약서 불완전 → 보완 필요"}]},
    {"check": "TG_ROOT", "name": "유해화학물질 (TG)", "verdict": "NA", "findings": []},
    {"check": "ML_ROOT", "name": "의료기기 오인광고", "verdict": "APPROVE", "findings": [{"rule_id": "MD-품목아님", "verdict": "APPROVE", "message": "품목 아님 → 통과"}]}]}
_e110 = lambda q, why: {"q": q, "where": "상품명", "ctx": q, "src": "name", "why": why, "rules": []}
_a110 = ex.attach(_r110, {"evidence": {"DG_ROOT": [_e110("세정제", "위험물 검수 품목"), _e110("자료없음", "MSDS 9번 인화점")], "TG_ROOT": [_e110("세정제", "위험물 검수 품목")],
                                       "ML_ROOT": [_e110("완화", "효능")]}, "legacy": {"doc_note": ["가 (서류 1번)"]}})
check("110 살펴본 문구와 역할", [(p["q"], p["type"], p["role"], p["verdict"]) for p in _a110["explain"]["phrases"]]
      == [("세정제", "위험물 (DG)", "hit", "REJECT"), ("완화", "의료기기 오인광고", "pass", "APPROVE"), ("세정제", "유해화학물질 (TG)", "seen", "NA")]
      and _a110["explain"]["doc_lines"] == ["가 (서류 1번)"], _a110["explain"]["phrases"])
_iv110 = lb.image_view_rows({"name": "가", "s3": dict(_s3_109, attrs=[{"attributeName": "용량", "attributeValue": "1L"}]), "tags": "태그", "ours": ["1", "1", "2"],
                             "doc_info": {"names": ["가", "나"], "maker": "제조", "seller": ""},
                             "vision_pairs": [({"cdn_path": "a/rep1.jpg"}, {"texts": "글", "ghs_types": ["flame"], "spray_device": "none", "container_body": "metal", "container_why": "목의 테"})]})
check("110 상품 정보와 그림에서 본 것", _iv110["info"] == [["상품명", "가"], ["판매자가 등록한 상품명", "나"], ["제조사", "제조"], ["상품 번호 (서류 대조에 쓴 것)", "1, 2"]]
      and {"label": "상품 속성", "text": "용량: 1L"} in _iv110["texts"] and {"label": "검색 태그", "text": "태그"} in _iv110["texts"]
      and next(r for r in _iv110["rows"] if r["read"])["seen"] == [["위험 그림문자(GHS)", "불꽃"], ["용기 몸통", "금속 용기 (목의 테)"]], _iv110)
_js110 = ex.view_js()
check("110 탭 화면", all(w in _js110 for w in ('customElements.define("ob-review"', "attachShadow", '["docs", "구비서류"]', '["types", "검수유형"]', "글자 옆에 사유 표시",
                                              "전체 화면으로 보기", "obZoomOpen", "복사하지 못함")) and "innerHTML = t.text" not in _js110)

# 130. 엑셀은 시트 두 개, 긴 말은 짧게
check("130 못 읽은 자료를 짧게", rp.plain_missing("첨부 서류 4건 중 3건만 파싱됨 / 상품 이해(LLM) 실패 (호출 오류 기록 없음: 답을 못 읽음)") == "첨부 서류 4건 중 1건을 못 읽음 / AI가 상품을 파악하지 못함"
      and rp._split_hold("원산지를 확인하지 못함 (이미지 2장 중 1장 분석 안 됨, 1장 결과 못 읽음)") == ("원산지를 확인하지 못함", "이미지 2장 중 2장을 못 읽음"))
check("130 참고 칸", rp._memo([{"detail": ["화학물질첨부확약서 (서류 2번 a.pdf)와 상품 정보 대조: 상품 번호 일치, 제조사 다름 0% (확약서 '가, 나(주)', 상품 정보 '다(HS)'), 판매자명 대조 안 함(상품 정보에 값 없음)",
                                        "위험물·유해물질(DG/TG) 확인: 상품을 '수성페인트'(으)로 판단 → 품목표 '검수 없이 승인' (페인트류: 수성페인트) → 서류 없이 통과 / 유해물질(TG) 지정 품목 아님"]}])
      == ["화학물질첨부확약서 대조: 상품 번호 일치 · 제조사 다름 0%", "위험물: '수성페인트' → 품목표에서 검수 없이 승인"])
check("130 긴 문장은 근거 앞뒤만", rp._short_quote("가" * 100 + "통증 완화" + "나" * 100, ["통증"]).startswith("…" + "가" * 14 + "통증") and len(rp._short_quote("가" * 200, ["가"])) <= 62)

# 131. '재활용'(분리배출)은 의료 효능 문구가 아니고, '재활'과 '재활용 보호대'(재활에 쓰는)는 그대로 잡는다
check("131 재활용과 재활", lb.md_mislead_words("포장재 재활용: 비닐류, 재활용품으로 배출, 재활용 가능") == []
      and all("재활" in lb.md_mislead_words(t) for t in ("수술 후 재활 운동", "재활용 보호대", "무릎 재활에 좋은", "재활치료", "재활용: 비닐류 / 재활 기구")))

# 133. 이미지·서류를 끝까지 읽기: 원인 구분, 주소 맞추기, 깨진 답 나눠 읽기, 실패로 저장된 서류 다시 읽기, 워드·엑셀·zip
from onboard_check import read_help as rh  # noqa: E402
import zipfile as _zf133
check("133 실패 원인", [rh.why_ko(w) for w in ("ClientError (429 RESOURCE_EXHAUSTED)", "RefreshError (Reauthentication is needed)", "HTTPError (HTTP Error 404: Not Found)",
                                           "TimeoutError (timed out)", "답 형식 오류", "ClientError (400 INVALID_ARGUMENT)", "이상한 오류")]
      == ["AI 호출 한도 초과", "로그인(인증) 만료", "파일이 없음", "시간 초과", "AI 답이 깨져서 옴", "AI가 열 수 없는 파일", "이상한 오류"]
      and rh.is_transient("429 x") and rh.is_transient("ServerError (503 UNAVAILABLE)") and not rh.is_transient("RefreshError") and not rh.is_transient("답 형식 오류")
      and rh.is_hopeless("파일을 받지 못함: 파일이 없음") and not rh.is_hopeless("429 x") and rh.cause_text(["429 a", "429 b", "404 c"]) == "AI 호출 한도 초과 2장, 파일이 없음 1장")
check("133 이미지 주소", _vp.fix_url("a/한글 이름.jpg", "https://img.example/") == "https://img.example/a/%ED%95%9C%EA%B8%80%20%EC%9D%B4%EB%A6%84.jpg"
      and _vp.fix_url("//img.example/a.jpg?x=1&amp;y=2") == "https://img.example/a.jpg?x=1&y=2" and _vp.fix_url("https://a.b/%ED%95%9C.jpg") == "https://a.b/%ED%95%9C.jpg"
      and _vp.fix_url("a.jpg") == "")
_w133 = []
def _vp133(ask, **k):
    v = _types.SimpleNamespace(VISION_PROMPT="JSON", CDN_BASE="", _analyze_image=None)
    return _vp.VisionPlus(v, _tf.mkdtemp(), ask=ask, sleep=_w133.append, **k)
_n133 = []
def _quota133(prompt, b, mime, as_json):
    _n133.append(1)
    if len(_n133) < 5:
        raise RuntimeError("429 RESOURCE_EXHAUSTED")
    return '{"texts": ["끝내 읽음"]}'
check("133 호출 한도는 오래 기다려 다시", _vp133(_quota133)._ask_retry("p", b"x", "image/jpeg", True) and len(_n133) == 5 and any(w >= 30 for w in _w133), _w133)
_n133b = []
def _auth133(*a):
    _n133b.append(1)
    raise RuntimeError("RefreshError: Reauthentication is needed")
check("133 인증 만료는 바로 그만", _vp133(_auth133)._ask_retry("p", b"x", "image/jpeg", True) is None and len(_n133b) == 1)
if _vp.cv2 is not None:
    import numpy as _np133
    _big133 = _vp.cv2.imencode(".jpg", _np133.full((1000, 800, 3), 200, _np133.uint8))[1].tobytes()
    def _long133(prompt, b, mime, as_json):  # 통째로는 답이 깨지고, 나눠 보내면 읽는다
        h = _vp.cv2.imdecode(_np133.frombuffer(b, _np133.uint8), 1).shape[0]
        return '{"texts": ["깨진' if h > 700 else json.dumps({"texts": [f"조각 {h}"]})
    _r133 = _vp133(_long133).analyze(_big133)
    check("133 깨진 답은 나눠 읽기", _r133 and json.loads(_r133["raw"])["texts"] == ["조각 560"], _r133)
    _noise = _np133.random.default_rng(0).integers(0, 255, (3000, 3000, 3), _np133.uint8)
    _png133 = _vp.cv2.imencode(".png", _noise)[1].tobytes()
    _fit133 = _vp.fit_size(_png133, "image/png")
    check("133 큰 이미지는 줄여서", len(_png133) > _vp.MAX_BYTES >= len(_fit133[0]) and _fit133[1] == "image/jpeg")
check("133 여러 장을 목록으로 답한 서류", rh.load_json('```json\n[{"doc_type": "MSDS", "summary": "가", "key_findings": ["1"]}, {"doc_type": "라벨", "summary": "나", "key_findings": ["1", "2"]}]\n```')
      == {"doc_type": "MSDS", "summary": "가 / 나", "key_findings": ["1", "2"]} and rh.load_json("깨짐") is None and rh.load_json("[]") is None)
def _zip133(files):
    b = io.BytesIO()
    with _zf133.ZipFile(b, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()
_docx133 = _zip133({"word/document.xml": "<w:p><w:t>화학물질첨부확약서</w:t></w:p><w:p><w:t>제조사 가 &amp; 나</w:t></w:p>"})
_xlsx133 = _zip133({"xl/sharedStrings.xml": "<si><t>품목제조보고서</t></si>", "xl/worksheets/sheet1.xml": '<row><c r="A1" t="s"><v>0</v></c><c r="B1"><v>123</v></c></row>'})
check("133 워드·엑셀 글자", rh.office_text(_docx133) == "화학물질첨부확약서\n제조사 가 & 나" and "품목제조보고서" in rh.office_text(_xlsx133) and rh.office_text(b"PK\x03\x04junk") == ""
      and rh.inner_files(_zip133({"a/확약서.pdf": b"%PDF-1", "readme.txt": "x"})) == [("a/확약서.pdf", b"%PDF-1")] and rh.inner_files(_docx133) == [], rh.office_text(_xlsx133))
class _Docp133:
    PROMPT_PDF = "문서"
    def ensure_doc_parsed(self, viid, s3, dp):
        return dp.get(viid) or {}
    def _auto_parse_one(self, path, label):
        return {"path": path, "label": label, "parse": {"parse_error": "예전 실패"}} if path == "bad.pdf" else None  # 기존 엔진은 실패를 그대로 돌려준다
_files133 = {"ok.pdf": b"%PDF-1", "bad.pdf": b"%PDF-1", "list.pdf": b"%PDF-2", "w.docx": _docx133, "old.hwp": b"\xd0\xcf\x11\xe0" + b"0" * 2000}
_l133 = lb.Legacy.__new__(lb.Legacy)
_l133.docp, _l133.allow_api, _l133._doc_why, _l133._doc_fail_note = _Docp133(), True, {}, {}
_l133.detail_dir, _l133.doc_retry_dir = _tf.mkdtemp(), _tf.mkdtemp()
_l133._doc_bytes = lambda p: (_files133[p], "application/pdf")
_l133.doc_ask = lambda data, mime, prompt: '{"kind": "msds"}' if prompt == dr.DOC_PROMPT else '[{"doc_type": "MSDS"}, {"doc_type": "라벨"}]' if data == b"%PDF-2" else '{"doc_type": "확약서"}'
_l133.md_ask = lambda prompt: '{"kind": "chem_pledge"}' if prompt.startswith(dr.DOC_PROMPT[:20]) else '{"doc_type": "확약서", "summary": "글자로 읽음"}'
_l133.doc_parse = {"9": {"viid": "9", "docs": [{"path": "ok.pdf", "parse": {"summary": "ok"}}, {"path": "bad.pdf", "parse": {"parse_error": "예전 실패"}}]}}
_s3_133 = {"required_docs": [{"documentPath": p, "templateName": "t"} for p in ("bad.pdf", "ok.pdf", "list.pdf", "w.docx", "old.hwp")]}
_ok133 = _l133.parse_docs("9", _s3_133, tries=2, wait=(0, 0))
_d133 = _l133.doc_parse["9"]["docs"]
check("133 못 읽은 서류 다시 읽기", not _ok133 and [d["path"] for d in _d133] == ["bad.pdf", "ok.pdf", "list.pdf", "w.docx"] and all(lb._doc_ok(d) for d in _d133)
      and _d133[3]["parse"]["text"].startswith("화학물질첨부확약서") and "옛 오피스 형식" in _l133._doc_why["old.hwp"], (_d133, _l133._doc_why))
check("133 못 읽은 서류의 원인 표시", _l133._doc_cause(_s3_133, _d133).startswith(" — 원인: 구비서류 5번(.hwp")
      and "옛 오피스" in lb.doc_view_rows(_d133, lb._doc_path_list(_s3_133), {}, _l133._doc_why)[-1]["note"], _l133._doc_cause(_s3_133, _d133))
_l133b = lb.Legacy.__new__(lb.Legacy)
_l133b.config, _l133b.doc_retry_dir, _l133b.doc_parse = _types.SimpleNamespace(PATH_CACHE_DIR=_tf.mkdtemp()), _l133.doc_retry_dir, {}
_l133b._saved_docs("9", _s3_133)
check("133 저장본만 쓰는 실행도 서류별 저장본을 찾는다", sorted(d["path"] for d in _l133b.doc_parse["9"]["docs"]) == ["bad.pdf", "list.pdf", "w.docx"], _l133b.doc_parse)
# 이미지: 다른 상품 번호로 저장된 같은 이미지도 찾고, 저장본이 깨졌으면 다시 읽는다
import pathlib as _pl133
_vc133, _read133 = _pl133.Path(_tf.mkdtemp()), []
_h133 = lambda p: hashlib.md5(p.encode()).hexdigest()
def _save133(p, viid, raw, **k):
    (_vc133 / f"{_h133(p)}.json").write_text(json.dumps({"cdn": p, "result": raw, "viid": viid, "hash": _h133(p)}), encoding="utf-8")
def _aac133(viid, paths):
    for p in paths:
        _read133.append(p)
        if p != "x.jpg":
            _save133(p, viid, '{"texts": ["새로"]}')
_save133("a.jpg", "다른상품", '{"texts": ["저장본"]}')
_save133("b.jpg", "다른상품", "깨진 답")
_l133c = lb.Legacy.__new__(lb.Legacy)
_l133c.config, _l133c.vplus = _types.SimpleNamespace(VISION_CACHE=_vc133), None
_l133c.vision = _types.SimpleNamespace(_cdn_hash=_h133, analyze_and_cache=_aac133, _save_vision_cache=_save133, _download_cdn_image=lambda p: b"img",
                                       _analyze_image=lambda b, m: {"raw": '{"texts": ["다시"]}'})
_l133c.read_images("1", ["a.jpg", "b.jpg", "c.jpg", "x.jpg"])
check("133 이미지 저장본 찾기와 다시 읽기", sorted(_read133) == ["c.jpg", "x.jpg"]
      and [lb._parse_vision(v)["texts"][0] for v in _l133c._load_vision(["a.jpg", "b.jpg", "c.jpg", "x.jpg"])] == ["저장본", "다시", "새로"], _read133)
check("133 그래프 DB는 부르지 않음", "그래프DB" not in io.open(lb.__file__, encoding="utf-8").read() and "그래프 DB 조회 실패" not in io.open(lb.__file__, encoding="utf-8").read())
check("133 엑셀의 못 읽은 원인", rp.plain_missing("이미지 13장 중 12장 분석 안 됨, 0장 결과 못 읽음 — 원인: AI 호출 한도 초과 12장") == "이미지 13장 중 12장을 못 읽음\n원인: AI 호출 한도 초과 12장")

# 134. 확약서 읽기: 여러 서류가 한 파일, 번호가 아주 많은 확약서, 아이폰 사진·TIFF 스캔
_pl134 = {"kind": "chem_pledge", "seal": "none", "ids": ["1001"], "maker": "가나화학", "pages_complete": "yes"}
_m134 = lb._detail_from(json.dumps([_pl134, {"kind": "chem_pledge", "seal": "stamp", "ids": ["1001", "1002"]}, {"kind": "label", "maker": "가나화학", "label_kind": "real"},
                                    {"kind": "msds", "msds15_dg": "not_applicable", "msds15_dg_text": "해당없음"}]))
check("134 한 파일에 확약서·라벨·MSDS", _m134["kind"] == "chem_pledge" and _m134["seal"] == "stamp" and _m134["ids"] == ["1001", "1002"] and _m134["maker"] == "가나화학"
      and [x["kind"] for x in _m134["_more"]] == ["msds", "label"] and dr.clean_detail(json.loads(json.dumps(_m134))) == _m134
      and dr.chem_pledge_state([_m134] + _m134["_more"], ["1002"])[0] == "완전", _m134)
check("134 하나로 온 답은 그대로", "_more" not in lb._detail_from(json.dumps(_pl134)) and lb._detail_from("[]") is None and lb._detail_from('[{"x": 1}]') is None)
_asked134 = []
def _many134(data, mime, prompt):  # 번호까지 한꺼번에 물으면 답이 잘린다
    _asked134.append(prompt)
    if prompt == dr.DOC_PROMPT:
        return '{"kind": "chem_pledge", "seal": "stamp", "ids": ["100000001", "10000'
    if prompt == dr.DOC_IDS_PROMPT:
        return '["100000001", "100000002", "100000003", "1000'
    return json.dumps(dict(_pl134, seal="stamp", ids=[]))
_l134 = lb.Legacy.__new__(lb.Legacy)
_l134.allow_api, _l134._doc_why, _l134.detail_dir, _l134.doc_ask = True, {}, _tf.mkdtemp(), _many134
_l134._doc_bytes = lambda p: (b"%PDF-1", "application/pdf")
_d134 = _l134.doc_detail({"path": "many.pdf", "parse": {"summary": "확약서"}})
check("134 번호가 많은 확약서", _d134["seal"] == "stamp" and _d134["maker"] == "가나화학" and _d134["ids"] == ["100000001", "100000002", "100000003"] and len(_asked134) == 3, (_d134, len(_asked134)))
_heic134 = b"\0\0\0\x18ftypheic" + b"0" * 2000
check("134 아이폰 사진은 그대로 보낸다", _l134._doc_parts(_heic134, "application/pdf") == [(_heic134, "image/heic")] and lb.doc_kind(_heic134, "heic")[1] is True)
check("134 zip 안의 PDF", _l134._doc_parts(_zip133({"a.pdf": b"%PDF-1", "b.pdf": b"%PDF-2"}), "") == [(b"%PDF-1", "application/pdf"), (b"%PDF-2", "application/pdf")] and _l134._doc_parts(b"????", "") == []
      and _l134._doc_parts(b"\r\n%PDF-1", "") == [(b"%PDF-1", "application/pdf")])
if _vp.cv2 is not None:
    _tif134 = _vp.cv2.imencodemulti(".tiff", [_np133.full((300, 200, 3), c, _np133.uint8) for c in (50, 200)])[1].tobytes()
    check("134 TIFF 스캔은 쪽마다", [m for _, m in _l134._doc_parts(_tif134, "image/tiff")] == ["image/png"] * 2)
_busy134 = []
def _quota134(data, mime, prompt):
    _busy134.append(1)
    raise RuntimeError("429 RESOURCE_EXHAUSTED")
_sleep134, time.sleep = time.sleep, lambda s: None
_l134.doc_ask, _l134.md_ask = _quota134, lambda p: json.dumps(_pl134)
_q134 = _l134.doc_detail({"path": "busy.pdf", "parse": {"summary": "확약서 " * 30}})
_saved134 = os.path.exists(os.path.join(_l134.detail_dir, hashlib.md5(b"busy.pdf").hexdigest() + ".json"))
_l134.doc_ask = lambda *a: json.dumps(dict(_pl134, seal="stamp"))
_q134b = _l134.doc_detail({"path": "busy.pdf", "parse": {"summary": "확약서 " * 30}})
time.sleep = _sleep134
check("134 한도에 걸려 글자로만 읽은 답은 저장하지 않고 다음에 다시", len(_busy134) == 4 and _q134["seal"] == "unclear" and not _saved134 and _q134b["seal"] == "stamp", (len(_busy134), _q134, _saved134))

# 136·137. 업무 가이드 원본과 하나씩 맞춰 본 뒤 고친 것
check("136 위험물 표기는 '제'가 없어도 찾고, 소화기·보관함 글은 뺀다", lb.product_hazard_mark("4류 알코올류 위험물", "가나 세정제") and lb.product_hazard_mark("제4류 제3석유류", "가나 세정제")
      and not lb.product_hazard_mark("제4류 위험물 화재용", "ABC 분말 소화기"))
check("136 CAS 칸이 '영업비밀'·빈칸뿐이면 규제물질 없음으로", all(lb.CAS_NONE_RE.fullmatch(x) for x in ("", "영업비밀", "-", "CAS 번호 없음")) and not lb.CAS_NONE_RE.fullmatch("64-17-5"))
_i136 = {"maker": "가나화학", "seller": "다라상사", "names": ["가나 세정제"]}
check("136 판매자와 제조사가 다른데 확약서에 판매자명이 없으면 보완", "판매자명" in dr.chem_pledge_state([_pl, _lb], ["222"], dict(_i136, maker=_pl["maker"]))[1]
      and dr.chem_pledge_state([_pl, _lb], ["222"], {})[0] == "완전", dr.chem_pledge_state([_pl, _lb], ["222"], dict(_i136, maker=_pl["maker"])))
_f137 = {"냉장 및 그늘진 곳 보관": "DROP", "직사광선을 피하여 냉암소에서 보관": "DROP", "건조한 냉소에서 보관": "DROP", "상품 수령 즉시 냉장보관": "DROP",
         "실온보관 시 신맛이 발생할 수 있어 냉동보관": "DROP", "냉장보관 하세요. 개봉 후 빠른 섭취를 권장합니다": "DROP", "수령 즉시 밀폐용기에 담아 냉장보관": "DROP",
         "개봉후 냉장보관을 권장합니다.": "APPROVE", "밀폐용기에 담아 냉장고에 보관하시오.": "APPROVE", "실온보관, 개봉 후 냉장보관": "APPROVE",
         "냉암소 또는 서늘한곳 보관": None, "건냉소 및 서늘한곳 보관": None, "냉장보관 이거나 실온보관": None, "냉장보관을 추천합니다": None, "여름철에는 냉장 보관": None,
         "직사광선을 피하고 냉장보관하지 마세요": None, "실온 보관": None, "냉장고에 1시간 보관 후 드시면 맛있어요": None, "아이스박스에 냉동 상태로 배송": None}
_g137 = {t: (lb.food_storage_line(t) or (None,))[0] for t in _f137}
check("137 식품 보관 문장", _g137 == _f137, {t: v for t, v in _g137.items() if v != _f137[t]})
check("137 다른 줄에 냉장보관이 따로 있으면 '개봉 후'만 보고 통과시키지 않는다", lb.food_cold_elsewhere(["개봉 후 냉장보관", "보관방법: 0~10℃ 냉장보관"]) and not lb.food_cold_elsewhere(["개봉 후 냉장보관", "실온 보관"]))
check("137 '냉장보관을 추천'은 금지문이 아님", not lb.storage_not_rule("냉장보관을 추천합니다") and lb.storage_not_rule("냉장보관은 피해 주세요") and lb.nonfood_storage_line("냉장보관을 추천합니다")[0] == "APPROVE")
check("137 증정품 의료기기", lb.gift_device("손수건 5장 체온계 1개 증정") and lb.gift_device("이갈이 패치 주문시\n마우스 피스1개 무료증정")
      and not any(lb.gift_device(x) for x in ("체온계 케이스 증정", "권투 마우스피스 증정", "병원놀이 체온계 증정", "파우치 증정")))
check("137 상품명의 제재국가 원산지", lb.SANCTION_NAME_RE.search("쿠바산 원두") and lb.SANCTION_NAME_RE.search("이란산 석류") and not any(lb.SANCTION_NAME_RE.search(x) for x in ("사랑이란 산책", "북한산 등산 양말", "쿠바샌드위치")))
check("137 오인 문구가 있어도 진행하는 생활용품", "자세 교정" in lb.not_device_wear("가나 요가매트", covers=True)[1] and lb.not_device_wear("초극세모 칫솔") and not lb.not_device_wear("온열 요가매트") and not lb.not_device_wear("저주파 마사지 면도기"))
check("137 축압식 소화기 말 찾기", all(lb.AXIAL_RE.search(x) for x in ("ABC 소화기", "축압식", "분말 소화기")) and not lb.AXIAL_RE.search("이산화탄소 소화기"))

# 138. 고쳐 만든 보관방법 배너, 라벨과 옵션·제품 라인
from onboard_check import banner as _bn138, label_match as _lm138
_full138 = " ".join(_bn) + " 2. 여름철 기간 또는 장기 보관 시에는 냉장 또는 냉동 보관하세요."
_same138 = {str(i): "same" for i in range(1, 8)}
_ans138 = lambda **k: dict({"banner": "yes", "cut": False, "pieces": dict(_same138, **k)})
check("138 배너 문구가 다 있으면 AI에게 묻지 않는다", _bn138.missing(_full138) == [] and _bn138.missing(_full138.replace("직사광선을 피하세요", "햅쌀")) == [6], _bn138.missing(_full138))
check("138 배너: 글자와 AI가 모두 바뀌었다고 할 때만 고친 배너", _bn138.judge(_ans138(**{"6": "changed"}), [6])[0] == "edited" and _bn138.judge(_ans138(**{"6": "changed"}), [5])[0] == "hold"
      and _bn138.judge(_ans138(), [6])[0] == "ok" and _bn138.judge(_ans138(**{"6": "unreadable"}), [6])[0] == "hold" and _bn138.judge(None, [6])[0] == "hold"
      and _bn138.judge(dict(_ans138(**{"6": "missing"}), cut=True), [6])[0] == "hold" and _bn138.judge({"banner": "no"}, [1, 2])[0] == "none")
check("138 배너가 여러 장이면 온전한 것이 우선", _bn138.combine([("edited", "x"), ("ok", "")])[0] == "ok" and _bn138.combine([("edited", "x"), ("hold", "y")])[0] == "hold" and _bn138.combine([("none", ""), ("edited", "x")])[0] == "edited")
if _vp.cv2 is not None:
    _tall138 = _vp.cv2.imencode(".jpg", _np133.full((4000, 400, 3), 90, _np133.uint8))[1].tobytes()
    _cut138 = _vp.cv2.imdecode(_np133.frombuffer(_vp.crop_band(_tall138, 0.9), _np133.uint8), 1)
    check("138 긴 이미지는 배너 자리만 자른다", _cut138.shape[:2] == (1040, 400) and _vp.crop_band(b"x", 0.5) == b"x", _cut138.shape)
_at138 = lambda k, v: [{"attributeName": k, "attributeValue": v}, {"attributeName": "용량", "attributeValue": "200ml"}, {"attributeName": "수량", "attributeValue": "1개"}]
check("138 옵션 찾기", _lm138.my_options("가나 디퓨저, 1개, 200ml", _at138("향", "라일락")) == [("kind", "라일락")] and _lm138.my_options("가나 디퓨저, 라일락, 1개, 200ml", []) == [("type", "라일락")]
      and _lm138.my_options("가나 디퓨저, 1개, 200ml", []) == [] and _lm138.my_options("가나", _at138("색상", "빨강")) == [] and _lm138.my_options("가나", _at138("색상", "빨강"), color=True) == [("color", "빨강")]
      and _lm138.my_options("가나", _at138("향", "무향")) == [])
check("138 모든 옵션에 같은 값은 옵션이 아니다", _lm138.real_options([("type", "스틱형")], ["스틱형 1개", "스틱형 2개"]) == [] and _lm138.real_options([("type", "라일락")], ["라일락", "장미"]) == [("kind", "라일락")]
      and _lm138.family_names([{"itemName": "라일락"}, {"itemName": ""}]) is None and _lm138.family_names([]) is None)
check("138 글자로 확실한 라벨만 바로 인정", _lm138.same_text([("kind", "라일락")], ["가나 디퓨저 라일락 200ml"], "가나 디퓨저") and not _lm138.same_text([("kind", "바질")], ["가나 디퓨저 바질 만다린"], "가나 디퓨저")
      and not _lm138.same_text([("kind", "바질 만다린")], ["바질"], "가나 디퓨저"))
_o138, _f2 = [("kind", "프리미엄 라일락")], ["프리미엄 라일락", "프리미엄 장미", "실속 라벤더"]
_j138 = lambda m, f=_f2, o=_o138: _lm138.judge({"label": 1, "match": m}, o, f, ["라벨"])[0]
check("138 라벨 매칭 판정", [_j138(m) for m in _lm138.MATCHES] == ["ok", "ok", "reject", "reject", "reject", "hold"]
      and [_j138(m, None) for m in _lm138.MATCHES] == ["ok", "hold", "hold", "hold", "hold", "hold"]
      and _j138("no_option", ["라일락"]) == "ok" and _j138("no_option", _f2, [("color", "빨강")]) == "hold" and _lm138.judge(None, _o138, _f2, ["라벨"])[0] == "hold")
check("138 확약서에 함께 든 라벨은 라벨 이름만", dr.label_names([dr.clean_detail({"kind": "chem_pledge", "has_label": True, "product_names": ["확약서 상품"], "label_product": "라일락 / 장미"}),
      dr.clean_detail({"kind": "label", "product_names": ["바다"]}), dr.clean_detail({"kind": "chem_pledge", "has_label": True, "product_names": ["확약서 상품"]})]) == ["라일락", "장미", "바다"])

# 139. AI 라이브러리가 없을 때, 보통명사만 겹치는 업체명
check("139 보통명사만 겹치는 업체명은 다른 업체", dr.name_match("주식회사 아로마가나", "다라마아로마") == "diff" and dr.name_score("주식회사 아로마가나", "다라마아로마") < 50
      and dr.name_match("가나코스메틱", "다라코스메틱") == "diff" and dr.name_match("한빛케미칼", "한빛화학") == "unsure"
      and dr.name_match("한빛무역상사", "한빛무억상사") == "unsure" and dr.name_match("(주)아로마가나", "아로마가나 코리아") == "same"
      and dr.name_match("아로마가나", "아로마가니") == "unsure", (dr.name_score("주식회사 아로마가나", "다라마아로마"), dr.name_match("한빛케미칼", "한빛화학"), dr.name_match("아로마가나", "아로마가니")))
_m139, _u139 = [], []
dr._name_problem("제조사(수입사)명", "주식회사 아로마가나", "다라마아로마", _m139, _u139)
check("139 보통명사만 겹치면 확인 필요가 아니라 보완 요청", len(_m139) == 1 and not _u139, (_m139, _u139))
from onboard_check import read_help as _rh139, ai_model as _am139
_e139 = "ImportError (cannot import name 'genai' from 'google' (unknown location))"
check("139 라이브러리 없음은 원인을 알려 주고 다시 시도하지 않는다", "google-genai" in _rh139.why_ko(_e139) and _rh139.is_hopeless(_e139) and not _rh139.is_transient(_e139)
      and "google-genai" in _rh139.why_ko("ModuleNotFoundError (No module named 'google')"))
import sys as _sys139, types as _ty139
_keep139 = {k: _sys139.modules.get(k) for k in ("google", "google.genai", "google.genai.types", "vertexai", "vertexai.generative_models")}
try:
    for _k in _keep139:
        _sys139.modules.pop(_k, None)
    _sys139.modules["google"] = _ty139.ModuleType("google")
    _seen139 = {}
    class _Model139:
        def __init__(self, name): _seen139["model"] = name
        def generate_content(self, contents, **k):
            _seen139.update(contents=contents, k=k); return _ty139.SimpleNamespace(text="{}", usage_metadata=None)
    _gm139 = _ty139.ModuleType("vertexai.generative_models")
    _gm139.GenerativeModel = _Model139
    _gm139.Part = _ty139.SimpleNamespace(from_text=lambda t: ("t", t), from_data=lambda data, mime_type: ("d", mime_type))
    _gm139.Content = lambda role, parts: (role, parts)
    _vx139 = _ty139.ModuleType("vertexai"); _vx139.init = lambda **k: _seen139.update(init=k); _vx139.generative_models = _gm139
    _sys139.modules["vertexai"], _sys139.modules["vertexai.generative_models"] = _vx139, _gm139
    _st139 = _am139.ensure_genai()
    from google import genai as _g139
    from google.genai import types as _t139
    _r139 = _g139.Client(vertexai=True, project="p", location="global").models.generate_content(
        model="m", contents=[_t139.Content(role="user", parts=[_t139.Part.from_text(text="q"), _t139.Part.from_bytes(data=b"x", mime_type="image/png")])],
        config=_t139.GenerateContentConfig(temperature=0, response_mime_type="application/json"))
    check("139 google-genai가 없으면 예전 SDK로 같은 질문을 보낸다", _st139 == "old_sdk" and _am139.ensure_genai() == "old_sdk" and _r139.text == "{}" and _seen139["model"] == "m"
          and _seen139["init"] == {"project": "p", "location": "global"} and _seen139["contents"] == [("user", [("t", "q"), ("d", "image/png")])]
          and _seen139["k"] == {"generation_config": {"temperature": 0, "response_mime_type": "application/json"}}, _seen139)
    for _k in ("google.genai", "google.genai.types", "vertexai", "vertexai.generative_models"):
        _sys139.modules.pop(_k, None)
    _sys139.modules["google"] = _ty139.ModuleType("google")
    _sys139.modules["vertexai"] = None
    check("139 둘 다 없으면 없다고 알린다", _am139.ensure_genai() == "none")
finally:
    for _k, _v in _keep139.items():
        _sys139.modules.pop(_k, None)
        if _v is not None:
            _sys139.modules[_k] = _v

# 140. 동물 전용 상품은 의료기기·오인광고 검수 대상이 아니다
check("140 동물 전용 상품", all(lb.pet_only(n, t) for n, t in (("반려견 혈당측정기", ""), ("강아지 온열 찜질기 관절 통증 완화", ""), ("강아지와 고양이 전용 체온계", ""), ("동물용 체온계", ""), ("체온계", "반려동물 체온계"), ("펫 넥카라", "")))
      and not any(lb.pet_only(n, t) for n, t in (("비접촉 체온계 온가족 강아지도 사용 가능", ""), ("고양이 캐릭터 체온계", ""), ("사람 반려동물 겸용 체온계", ""), ("체온계", "체온계"), ("펫트병 뚜껑", ""), ("강아지 인형 찜질팩", ""))))
_g140 = lambda t: lb.gift_owner(t, lb.gift_device(t))
check("140 증정품이 누구 것인지", _g140("반려동물 전용 혈압계 구매 시 강아지용 체온계 증정") == "pet" and _g140("반려동물 전용 혈압계 구매 시 사람용 체온계 증정") == "human"
      and _g140("반려동물 전용 혈압계 구매 시 체온계 증정") == "" and _g140("동물용 체온계 증정") == "pet")

# 142. 페인트: 수성·유성 표시로 품목을 정하고, 표시가 없으면 위험물 검수
_p142 = lambda n, i=None, at="", t="": lb.paint_item(n, i, at, t)[0]
check("142 페인트 품목", _p142("가나 아크릴 레더 페인트 black") == "페인트" and _p142("가나 핑거페인트 4색", None, "수성/유성 타입: 수성") == "수성페인트"
      and _p142("가나 수성 페인트 1L") == "수성페인트" and _p142("가나 유성 페인트 1L") == "유성페인트" and _p142("가나 페인트", "도료", "수성/유성 타입: 수성") == "수성페인트"
      and _p142("가나 페인트", "유성페인트", "수성/유성 타입: 수성") == "페인트" and _p142("가나 페인트", None, "수성/유성 타입: 유성") == "유성페인트"
      and _p142("가나 페인트", None, "", "친환경 수성 페인트입니다") == "수성페인트")
check("142 페인트가 아닌 것은 그대로", _p142("페인트 붓 3종") is None and _p142("페인트 롤러 세트") is None and _p142("바디 페인트 스틱") is None and _p142("페인트 마커 12색") is None
      and _p142("가나 방향제", "방향제") == "방향제" and _p142("가나 페인트 제거제", "제거제") == "제거제" and _p142("스프레이 페인트로 마감된 유리 구슬") is None and lb.paint_item("가나 페인트 장식 구슬", None, "", "", "유리 구슬")[0] is None
      and lb.paint_item("가나 레더 페인트", None, "", "", "가죽용 아크릴 페인트")[0] == "페인트" and _p142("유아 미술 가운") is None and lb.paint_item("가나 수성 페인트", "수성페인트")[1] == "")

# 143. 옵션 목록을 어디서 읽었는지, 못 읽었으면 왜인지 남긴다
_fn143 = _lm138.family_note
check("143 옵션 목록 출처와 사유", _fn143("상품 파일", [{"itemName": "라일락"}, {"itemName": "장미"}, {"itemName": "바다"}]) == "옵션 목록 3개 (상품 파일): 라일락, 장미, 바다"
      and "2개 가운데 1개에 이름이 없음" in _fn143("상품 파일", [{"itemName": "라일락"}, {"itemName": ""}]) and "옵션이 들어 있지 않음" in _fn143("상품 파일", [])
      and _fn143("상품 파일", None, "연결 실패") == "옵션 목록을 읽지 못함 (상품 파일: 연결 실패)" and _fn143("상품 자료", ["가1", "나1", "다1", "라1", "마1", "바1", "사1"]).endswith("외 2개"),
      _fn143("상품 파일", [{"itemName": "라일락"}, {"itemName": ""}]))


class _S143:
    def __init__(self, data):
        self.data = data

    def _fetch_product_json(self, fname):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


_L143 = lb.Legacy.__new__(lb.Legacy)
_L143.index, _L143.s3 = {}, _S143(None)
_r143 = [_L143.option_family("1", {})]
_n143 = [_L143._family_notes["1"]]
_L143.index = {"1": {"file": "a.json"}}
for _d in (None, RuntimeError("boom"), {"oSellerProduct": {"items": []}},
           {"oSellerProduct": {"items": [{"vendorItemId": "1", "itemName": "라일락"}, {"vendorItemId": "2", "itemName": "장미"}]}},
           {"oSellerProduct": {"items": [{"vendorItemId": "9", "itemName": "라일락"}, {"vendorItemId": "2", "itemName": "장미"}]}}):
    _L143.s3 = _S143(_d)
    _r143.append(_L143.option_family("1", {}))
    _n143.append(_L143._family_notes["1"])
_r143.append(_L143.option_family("1", {"option_names": ["라일락", "장미"], "option_name": "라일락"}))
_n143.append(_L143._family_notes["1"])
check("143 옵션 목록을 못 읽은 까닭이 남는다", [r[0] for r in _r143[:4]] == [None] * 4 and "색인에" in _n143[0] and "받지 못했거나" in _n143[1]
      and _n143[2].startswith("옵션 목록을 읽지 못함 (상품 파일: ") and "옵션이 들어 있지 않음" in _n143[3], _n143[:4])
check("143 읽은 옵션 목록이 남는다", _r143[4] == (["라일락", "장미"], "라일락") and _n143[4] == "옵션 목록 2개 (상품 파일): 라일락, 장미"
      and _r143[5][1] == "" and _n143[5].endswith("이 상품 번호가 목록에 없음") and _r143[6] == (["라일락", "장미"], "라일락") and "(상품 자료)" in _n143[6], (_r143[4:], _n143[4:]))

_L143.s3, _L143.extra_dir, _L143.allow_api = _S143(RuntimeError("boom")), os.path.join(tempfile.gettempdir(), "onboard_selftest_143_none"), False
_e143 = {"details": [dr.clean_detail({"kind": "label", "product_names": ["다라 폼드레싱"]})], "s3": {"attrs": [{"attributeName": "종류", "attributeValue": "습윤"}]}, "name": "가나 폼드레싱 15x20cm"}
_v143 = _L143.label_match(_e143, "1", False)
check("143 옵션 목록을 몰라 보류하면 까닭이 사유에 붙는다", _v143[0] is None and "옵션 목록을 읽지 못함 (상품 파일: " in _v143[1], _v143)

# 144. 설명용 속성만 옵션으로 잡혔고 라벨 제품명이 상품명에 그대로 들어 있으면 맞는 라벨
_a144 = [{"attributeName": "종류", "attributeValue": "습윤"}, {"attributeName": "타입", "attributeValue": "재생"}]
_o144 = _lm138.my_options("가나폼 보더 플렉스 15x20cm (5매/세트) [대]", _a144)
_in144 = lambda labels, name="가나폼 보더 플렉스 15x20cm (5매/세트) [대]", o=_o144, a=_a144: _lm138.label_in_name(o, a, labels, name)
check("144 라벨 제품명이 상품명에 들어 있으면 인정", _o144 == [("type", "습윤"), ("type", "재생")] and _in144(["2차치유폼제창상피복제/가나폼보더플렉스"]) == "2차치유폼제창상피복제/가나폼보더플렉스"
      and _in144(["가나폼 보더 플렉스"]) and _in144(["드레싱 (가나폼 보더)"]), _o144)
check("144 다른 제품·흔한 말·확실한 옵션은 전처럼", not _in144(["다라폼보더플렉스"]) and not _in144(["보더 플렉스"]) and not _in144(["가나"]) and not _in144(["2차치유폼제창상피복제"])
      and not _in144(["가나폼 보더 플렉스 라이트"]) and not _in144(["가나 디퓨저"], "가나 디퓨저, 라일락, 1개", _lm138.my_options("가나 디퓨저, 라일락, 1개", []), [])
      and not _in144(["가나 디퓨저"], "가나 디퓨저 200ml", [("kind", "라일락")], [{"attributeName": "향", "attributeValue": "라일락"}])
      and not _in144(["가나 디퓨저"], "가나 디퓨저 200ml", [("type", "스틱형"), ("color", "빨강")], [{"attributeName": "종류", "attributeValue": "스틱형"}]))
_e144 = {"details": [dr.clean_detail({"kind": "label", "product_names": ["2차치유폼제창상피복제/가나폼보더플렉스"]})], "s3": {"attrs": _a144}, "name": "가나폼 보더 플렉스 15x20cm (5매/세트) [대]"}
_v144 = _L143.label_match(_e144, "1", False)
_e144b = dict(_e144, details=[dr.clean_detail({"kind": "label", "product_names": ["다라폼보더플렉스"]})])
check("144 옵션 목록을 몰라도 맞는 라벨은 보류하지 않는다", _v144[0] is False and "상품명에 그대로" in _v144[1] and _L143.label_match(_e144b, "1", False)[0] is None, _v144)

# 145. 상세가 외국어 설명으로만 되어 있으면 고시에 한글이 있어도 정보부족. 규칙이 못 세는 외국어는 AI에게 묻는다
_de145 = ["#AbsolutRepair", "77% Weniger Schädigung der Haaroberfläche", "7x Mehr Glanz", "Schwereloses Haargefühl", "Vorher"]
_zh145 = ["耐脏底部", "内层加厚羊羔绒"]
_kr145 = {"용량": "50ml", "제조국": "독일", "사용방법": "적당량을 덜어 모발에 펴 바릅니다"}
check("145 AI에게 물어볼 만한 외국어", lb.foreign_worth_asking(" ".join(_de145)) and lb.foreign_worth_asking(" ".join(_zh145)) and lb.foreign_amount("Schädigung 耐脏") == (10, 2)
      and lb.foreign_quote_in("内层加厚 羊羔绒", "耐脏底部 内层加厚羊羔绒") and not lb.foreign_quote_in("防水面料", "耐脏底部 内层加厚羊羔绒") and lb.foreign_quote_in("Weniger Schädigung", "77% Weniger Schädigung der")
      and not lb.foreign_worth_asking("NIKE AIR 2024") and not lb.foreign_worth_asking("탄력 크림 50ml") and not lb.foreign_described(lb.foreign_phrases(_de145 + _zh145)))
_b145 = lambda texts, notices=_kr145, **u: pi.build({"name": "수입 헤어 트리트먼트", "notices": notices, "image_texts": texts, "images_total": 2, "images_read": 2,
                                                   "understand": dict({"product_type": "트리트먼트"}, **u)})["facts"].get("sdp_quality")
check("145 고시에 한글이 있어도 외국어 설명만 있는 상세는 정보부족",
      _b145(["How to use: apply a small amount to clean hands", "Keep out of reach of children and store in a cool place"]) == "SDP부족"
      and _b145(_de145, foreign_label=True) == "SDP부족" and _b145(_zh145, foreign_label=True) == "SDP부족")
check("145 상표·배경 글자·사진뿐인 상세는 전처럼 통과", _b145(["HAND CREAM SHEA BUTTER NOURISHING"]) == "정상" and _b145(_de145) == "정상" and _b145(["NIKE"], foreign_label=True) == "정상"
      and _b145(["2", "S M L"]) == "정상" and _b145(_de145 + ["모발 손상을 줄여 주고 윤기를 더해 주는 헤어 트리트먼트입니다. 젖은 모발에 바르고 헹궈 주세요"], foreign_label=True) == "정상")
_fs145, _fv145 = sys.modules.get("engine.collect.s3_fetcher"), sys.modules.get("engine.analyze.vision")
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _n145 = [{"noticeCategoryDetailName": k, "content": v} for k, v in _kr145.items()]
    for _id, _t in (("145a", _de145), ("145b", _de145), ("145c", ["NIKE"]), ("145d", _zh145)):
        _leg.s3.DATA[_id] = {"product_name": f"수입 헤어 트리트먼트 {_id}", "notices": _n145, "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": f"x/image/{_id}.jpg"}]}]}
        _leg.vision.DATA[_id] = [{"cdn_path": f"{_id}.jpg", "result": json.dumps({"texts": _t}, ensure_ascii=False)}]
    _leg.index = _leg.s3.build_viid_index()
    _asked145 = []
    _ans145 = {"v": '{"kind": "foreign_label", "quote": "Weniger Schädigung der Haaroberfläche"}'}

    def _ask145(q):
        _asked145.append(q)
        return _ans145["v"]
    _leg.md_ask = _ask145
    _S145 = {"switch": {"sdp_quality": {"nodes": ["ALL_SDP_CHECK"]}}, "checks": {}, "exceptions": {}}
    _pa = _leg.product({"viid": "145a"}, _S145)
    _n_a = len([q for q in _asked145 if "상세 글자" in q])
    _ans145["v"] = '{"kind": "brand_only", "quote": ""}'
    _pb = _leg.product({"viid": "145b"}, _S145)
    _pc = _leg.product({"viid": "145c"}, _S145)
    _n_c = len([q for q in _asked145 if "상세 글자" in q])
    _ans145["v"] = '{"kind": "foreign_label", "quote": "内层加厚羊羔绒"}'
    _pd = _leg.product({"viid": "145d"}, _S145)
    for _id in ("145a", "145b", "145c", "145d"):
        _leg.s3.DATA.pop(_id, None)
        _leg.vision.DATA.pop(_id, None)
check("145 독일어·짧은 한자 상세: AI가 외국어 설명이라고 하면 고시에 한글이 있어도 정보부족", _pa["facts"].get("sdp_quality") == "SDP부족" and _n_a == 1
      and "AI 판단" in _pa["legacy"].get("sdp_note", "") and _pd["facts"].get("sdp_quality") == "SDP부족", (_pa["facts"].get("sdp_quality"), _pa["legacy"].get("sdp_note"), _n_a, _pd["facts"].get("sdp_quality"), _pd["legacy"].get("sdp_note"), _pd.get("unknown", {}).get("sdp_quality")))
check("145 AI가 상표·배경 글자라고 하면 통과, 짧은 상표뿐이면 묻지 않음", _pb["facts"].get("sdp_quality") == "정상" and "상표·배경" in _pb["legacy"].get("sdp_note", "")
      and _pc["facts"].get("sdp_quality") == "정상" and _n_c == _n_a + 1, (_pb["facts"].get("sdp_quality"), _pb["legacy"].get("sdp_note"), _pc["facts"].get("sdp_quality"), _n_c))

# 146. 의료기기 구성품이 여러 개인 세트는 구성품마다 라벨이 있어야 한다 (2개면 2개, 3개면 3개. 의약외품은 세지 않음)
_n146 = "미드미 혈당측정기+시험지100매+ 침100개+솜100매"
_i146 = ["제품상세정보 제조품목허가번호 | 체외제허10-94호 품목명 | 개인용혈당측정기 혈당측정검사지 보관온도 2~30 이 제품은 의료기기이며",
         "바른케어 채혈침 30G [제품명] 일회용수동랜싯 [품목허가번호] 수인 14-2455호 [수입허가번호] 제 1401호 케어센스 채혈침 30G [제조인증번호] 제인 15-4094호 본품은 일회용 멸균 의료기기",
         "알코올솜 의약외품 분류번호 46000 바른케어 스왑"]
_c146 = lambda labs, name=_n146, imgs=_i146: lb.md_label_count(name, imgs, labs)
check("146 상품명에서 의료기기 구성품을 센다 (의약외품·들어 있지 않은 것은 뺌)",
      [x for x, _ in lb.md_label_parts(_n146)] == ["혈당측정기", "혈당시험지", "랜싯·채혈침"]
      and [x for x, _ in lb.md_label_parts("미드미 혈당 측정기 체크기 시험지 100매 + 채혈침")] == ["혈당측정기", "혈당시험지", "랜싯·채혈침"]
      and [x for x, _ in lb.md_label_parts("케어센스 혈당측정기 전용 시험지 50매")] == ["혈당시험지"]
      and lb.md_label_parts("침대 프레임 1200") == [] and lb.md_label_parts("알콜솜 100매 소독솜") == []
      and _c146([], "혈당측정기 단품") is None and _c146([], "혈당시험지 50매 2박스") is None)
_r146 = _c146([])
check("146 같은 구성품이 두 제품(허가번호 2개)이면 라벨도 2개", _r146["need"] == 4 and _r146["have"] == 0
      and _r146["missing"] == ["혈당측정기", "혈당시험지", "랜싯·채혈침"] and _r146["rows"][2][3] == ["수인14-2455", "제인15-4094"], _r146)
_r146 = _c146(["CareSens Lancets 제인15-4094호 의료기기"])
check("146 구성품 하나의 라벨로 다른 구성품까지 인정하지 않는다", _r146["have"] == 1 and _r146["missing"] == ["혈당측정기", "혈당시험지", "랜싯·채혈침"]
      and "랜싯·채혈침 1/2" in lb.md_label_count_note(_r146), _r146)
check("146 구성품 수만큼 라벨이 있으면 통과 (어느 구성품 것인지 못 맞춘 라벨은 모자란 자리에 채움)",
      _c146(["케어센스 란셋 제인 15-4094", "바른케어 랜싯 수인14-2455호", "미드미 혈당측정기 체외제허 10-94호", "미드미 혈당측정검사지"])["missing"] == []
      and _c146(["라벨1", "라벨2", "라벨3", "라벨4"])["missing"] == [] and _c146(["라벨1", "라벨2", "라벨3"])["missing"] == ["랜싯·채혈침"])
_lp146 = lambda n: [x for x, _ in lb.md_label_parts(n)]
check("146 콜레스테롤·당화혈색소·케톤·혈액응고 세트도 구성품마다 센다",
      _lp146("콜레스테롤 측정기 + 콜레스테롤 검사지 25매 + 채혈침") == ["콜레스테롤 측정기", "콜레스테롤 검사지", "랜싯·채혈침"]
      and _lp146("혈당측정기+혈당시험지50매+케톤시험지10매") == ["케톤 검사지", "혈당측정기", "혈당시험지"]
      and _lp146("당화혈색소측정기 세트 당화혈색소 검사지 10T") == ["당화혈색소 측정기", "당화혈색소 검사지"]
      and _lp146("혈액응고 측정기+검사지") == ["혈액응고 측정기", "혈액응고 검사지"]
      and _lp146("혈당 케톤 겸용 측정기 + 혈당시험지 + 케톤스트립") == ["케톤 검사지", "혈당측정기", "혈당시험지"]
      and _lp146("콜레스테롤 측정기 전용 검사지") == ["콜레스테롤 검사지"] and _lp146("케톤 다이어트 식단 도시락") == []
      and _c146([], "콜레스테롤 검사지 25매") is None and _c146([], "혈액응고 측정기+검사지", [])["need"] == 2)
check("146 보완 파일에 목록과 예외", "혈당측정기" in lb.load_md_label_parts() and "알콜솜" not in json.dumps(lb.load_md_label_parts(), ensure_ascii=False)
      and "EXC_MD_LABEL_COUNT" in open(os.path.join(HERE, "rules", "legacy_patch.json"), encoding="utf-8").read())
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=False)
    _mk146 = lambda kind: [{"cdn_path": f"146_{i}.jpg", "result": json.dumps(dict({"texts": [t]}, **({"medical_mark": True, "md_label": kind} if "의료기기" in t and "의약외품" not in t else {})), ensure_ascii=False)}
                           for i, t in enumerate(_i146)]
    _real146 = _mk146("text") + [{"cdn_path": f"146_r{i}.jpg", "result": json.dumps({"texts": [t], "medical_mark": True, "md_label": "real"}, ensure_ascii=False)}
                                 for i, t in enumerate(["혈당측정기 의료기기 체외제허10-94호", "혈당측정검사지 체외진단의료기기", "바른케어 랜싯 의료기기 수인 14-2455호", "CareSens Lancets 의료기기 제인 15-4094호"])]
    for _id, _v in (("146a", _mk146("text")), ("146b", _real146), ("146c", _real146[:-1]), ("146d", _mk146("unclear"))):
        _leg.s3.DATA[_id] = {"product_name": _n146, "notices": [{"noticeCategoryDetailName": "품명 및 모델명", "content": "상품 상세페이지 참조"}],
                             "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": f"x/image/{_id}_{i}.jpg"} for i in range(len(_v))]}]}
        _leg.vision.DATA[_id] = [dict(x, cdn_path=f"{_id}_{i}.jpg") for i, x in enumerate(_v)]
    _leg.index = _leg.s3.build_viid_index()
    _S146 = {"switch": {}, "checks": {}, "exceptions": {"EXC_MD_LABEL_COUNT": {}}}
    _q146 = {k: _leg.product({"viid": "146" + k}, _S146) for k in "abcd"}
    for _id in ("146a", "146b", "146c", "146d"):
        _leg.s3.DATA.pop(_id, None)
        _leg.vision.DATA.pop(_id, None)
_f146 = {k: (v["facts"].get("EXC_MD_LABEL_COUNT"), v.get("legacy", {}).get("md_labels", ""), v.get("unknown", {}).get("EXC_MD_LABEL_COUNT", "")) for k, v in _q146.items()}
check("146 글자 표로만 적힌 세트는 반려, 어느 구성품 라벨이 없는지 적는다", _f146["a"][0] is True and "4개가 필요한데 0개만" in _f146["a"][1] and "혈당시험지" in _f146["a"][1], _f146["a"])
check("146 실물 라벨 사진이 구성품 수만큼 있으면 통과, 하나 모자라면 반려", _f146["b"][0] is False and "랜싯·채혈침 2/2" in _f146["b"][1]
      and _f146["c"][0] is True and "라벨이 없는 구성품: 랜싯·채혈침" in _f146["c"][1], (_f146["b"], _f146["c"]))
check("146 실물 사진인지 구분하지 못하면 반려하지 않고 사람 확인", _f146["d"][0] is None and "확인하지 못함" in _f146["d"][2], _f146["d"])

# 147. '냉장고에 착!', '냉장고 옆면에 부착'의 냉장고는 붙이는 곳이지 보관 온도가 아니다 (자석 수납홀더가 냉장 보관으로 잡히던 것)
_nl147 = lb.nonfood_storage_line
check("147 붙이는 곳으로 쓴 '냉장고'는 냉장 보관이 아니다",
      _nl147("자석 수납함으로 냉장고에 착!! 보관 걱정 끝 물로도, 주방세제로도 깨끗하게") is None and _nl147("냉장고 옆면에 부착해 키친타올을 보관하세요") is None
      and _nl147("냉장고 문에 붙여 메모를 보관") is None and _nl147("강력 자석이라 냉장고에 보관함을 붙일 수 있어요") is None
      and lb.nonfood_storage(["자석 수납함으로 냉장고에 착!! 보관 걱정 끝", "실온 보관"])[0] == "APPROVE")
check("147 냉장고에 넣어 보관하라는 문장은 그대로 등록불가",
      all(_nl147(x)[0] == "DROP" for x in ("냉장고에 보관하세요", "냉장고에 넣어 보관하세요", "개봉 전 냉장고 보관 필수", "냉장 보관", "자석 홀더, 내용물은 냉장 보관")))

# 148. 냉장·냉동 문장이 보관 방법이 아닌 말(냉장고에 붙이는 물건 등)이면 AI 답 'other'로 보관방법 판단에서 뺀다
_c148 = lb.scope_candidates(["자석 수납함으로 냉장고에 착!! 보관 걱정 끝", "개봉 후 냉장 보관하세요"])
_L101.reply = '{"answers": [{"n": 1, "label": "other"}, {"n": 2, "label": "product"}]}'
_l148 = _L101()
_d148 = lb.Legacy.storage_scope_ai(_l148, _c148, "자석 수납홀더")
check("148 AI가 보관 방법이 아니라고 한 문장만 뺀다", _d148 == [_c148[0]] and _l148.scope_last == {_c148[0]: "other", _c148[1]: "product"}
      and "other" in lb.SCOPE_AI_PROMPT and "냉장고" in lb.SCOPE_AI_PROMPT, (_d148, _l148.scope_last))

# 149. 품목표 26.12.11 기준: 과학시험교구 등록불가, 불꽃색변환제·나프탈렌 TG, 황·질산염 외 비료 승인, 수처리제는 살균소독제만 등록불가
_k149 = lambda t: (lambda r: (r["kind"], r["tg"]))(lb.dgtg_lookup(t, t, t))
check("149 품목표 새 기준", _k149("과학시험교구") == ("DROP", False) and _k149("과학실험 키트 시약") == ("DG", False)
      and _k149("불꽃색 변환제") == ("DG", True) and _k149("오로라가루 불멍") == ("DG", True) and _k149("매직 파우더") == ("DG", True)
      and _k149("나프탈렌 좀약") == ("DG", True) and _k149("복합비료 20kg") == ("APPROVE", False) and _k149("유황비료")[0] == "DROP"
      and _k149("질산칼슘 비료")[0] == "DROP" and _k149("살충제 겸용 비료")[0] == "DG"
      and _k149("수처리제 살균소독제")[0] == "DROP" and _k149("수영장 수처리제 pH 조절")[0] == "DG" and _k149("황산구리 수처리")[0] == "DROP",
      [_k149(t) for t in ("과학시험교구", "불꽃색 변환제", "나프탈렌 좀약", "복합비료 20kg", "수처리제 살균소독제", "수영장 수처리제 pH 조절")])
_s149 = lambda t: [(x[1], x[2]) for x in lb.naphthalene_stated([("x", t)])]
check("149 나프탈렌 함량을 글에서 읽는다 (다른 것의 %는 읽지 않음)", _s149("나프탈렌 99%") == [("99%", True)] and _s149("나프탈렌(91-20-3) 20~24%") == [("20~24%", False)]
      and _s149("나프탈렌 25% 미만") == [("25% 미만", False)] and _s149("99.9% 나프탈렌") == [("99.9%", True)] and _s149("나프탈렌 함량: 99.5% 이상")[0][1] is True
      and _s149("나프탈렌 무첨가 100% 천연") == [] and _s149("나프탈렌 대신 100% 편백") == [] and _s149("파라디클로로벤젠 99%, 나프탈렌 없음") == [])
_w149 = json.load(open(os.path.join(HERE, "rules", "legacy_patch.json"), encoding="utf-8"))["checks"]["HPG_ROOT"]["triggers"][1]["when"]["text_any"]["words"]
_h149 = lambda n: any(w.lower() in n.lower() for w in _w149)
check("149 자동팽창식 구조제품(CO2 카트리지·봄베)은 고압가스 확인 대상", _h149("자동팽창식 구명조끼 성인용") and _h149("구명조끼 교체용 CO2 카트리지 33g") and _h149("CO2 봄베 리필")
      and not _h149("자동팽창 캠핑 매트") and not _h149("봄베이 원목 서랍장") and not _h149("프린터 잉크 카트리지"))
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=False)
    _t149 = {"149a": ("나프탈렌 좀약 옷장 방충제", "성분 나프탈렌 99%"), "149b": ("나프탈렌 좀약 옷장 방충제", "성분 나프탈렌 10%"),
             "149c": ("나프탈렌 좀약 옷장 방충제", "옷장에 넣어 두세요"), "149d": ("유성페인트 1L", "나프탈렌 0.1% 미만")}
    for _id, (_n, _t) in _t149.items():
        _leg.s3.DATA[_id] = {"product_name": _n, "notices": [{"noticeCategoryDetailName": "품명 및 모델명", "content": "상품 상세페이지 참조"}],
                             "contents": [{"contentDetails": [{"detailType": "IMAGE", "content": f"x/image/{_id}_0.jpg"}]}]}
        _leg.vision.DATA[_id] = [{"cdn_path": f"{_id}_0.jpg", "result": json.dumps({"texts": [_t]}, ensure_ascii=False)}]
    _leg.index = _leg.s3.build_viid_index()
    _q149 = {k[-1]: _leg.product({"viid": k}, {"switch": {"cas_tg_result": {}}, "checks": {}, "exceptions": {}}) for k in _t149}
    for _id in _t149:
        _leg.s3.DATA.pop(_id, None)
        _leg.vision.DATA.pop(_id, None)
_f149 = {k: v["facts"].get("cas_tg_result") for k, v in _q149.items()}
check("149 상세·서류에 적힌 나프탈렌 함량으로 판단 (25% 이상 유해, 미만 비해당, 안 적혔으면 MSDS 요청, 다른 TG 품목은 MSDS 필요)",
      _f149 == {"a": "유해1%이상", "b": "비해당", "c": "MSDS없음", "d": "MSDS없음"} and "나프탈렌 함량 확인" in json.dumps(_q149["a"].get("legacy", {}), ensure_ascii=False), _f149)

# 150. 락스·베이킹소다·구연산이 세정제 이름과 같이 있으면: 단일 품목 근거가 있으면 승인, 없으면 서류로 검수
_k150 = lambda item, text="": lb.dgtg_lookup(item, item, text)
check("150 단일 품목인지 알면 승인, 모르면 DG 검수", _k150("유한락스 레귤러 3.5L")["kind"] == "DG"  # 수정 161: 근거 없는 일반 락스도 검수
      and _k150("락스 세정제 3L")["kind"] == "DG" and "단일 품목인지 확인하지 못함" in _k150("락스 세정제 3L")["why"]
      and _k150("락스 세정제 3L", "락스 원액 차아염소산나트륨")["kind"] == "APPROVE" and "단일 품목 근거" in _k150("락스 세정제 3L", "락스 원액")["why"]
      and _k150("구연산 세정제 1kg", "구연산 100%")["kind"] == "APPROVE" and _k150("베이킹소다 세정제", "100% 베이킹소다")["kind"] == "APPROVE"
      and _k150("욕실 세정제 락스 스프레이", "락스 원액에 계면활성제 첨가")["kind"] == "DG" and _k150("구연산 세정제 1kg", "천연 100% 유래")["kind"] == "DG"
      and _k150("락스 세정제 3L", "락스 원액에 효소를 넣은 세정제")["kind"] == "DG" and _k150("락스 세정제", "락스 원액 + 단백질 분해 효소")["kind"] == "DG"
      and _k150("쥐덫 끈끈이")["kind"] == "DG", [_k150("락스 세정제 3L"), _k150("락스 세정제 3L", "락스 원액")])

# 151. 단일 품목인지는 AI에게 먼저 묻고, 못 물으면 단어 규칙으로 정한다
_j151 = lambda lab, q="": (lambda w: {"label": lab, "quote": q})
_k151 = lambda text, judge: lb.dgtg_lookup("락스 세정제 3L", "락스 세정제 3L", text, single_judge=judge)
check("151 AI 답에 따라 승인·서류 요청", _k151("락스 원액", _j151("single", "락스 원액"))["kind"] == "APPROVE" and "AI가 단일 품목으로 확인" in _k151("", _j151("single"))["why"]
      and _k151("락스 원액", _j151("mixed", "효소 배합"))["kind"] == "DG" and "혼합 제품" in _k151("락스 원액", _j151("mixed"))["why"]
      and _k151("락스 원액", _j151("unclear"))["kind"] == "DG" and _k151("락스 원액", lambda w: None)["kind"] == "APPROVE"
      and _k151("", lambda w: None)["kind"] == "DG" and lb.dgtg_lookup("쥐덫 끈끈이", "쥐덫 끈끈이", "", single_judge=_j151("single"))["kind"] == "DG")
_l151 = _L101()
_L101.reply, _n151 = '{"label": "mixed", "quote": "효소"}', _L101.asked
_a151 = [lb.Legacy.single_item_ai(_l151, "락스 세정제", "락스", "락스 원액에 효소를 넣은") for _ in range(2)]
_L101.reply = '{"label": "single", "quote": "원문에 없는 말"}'
_b151 = lb.Legacy.single_item_ai(_l151, "락스 세정제 B", "락스", "깨끗한 세정")
_L101.reply = "모르겠음"
check("151 AI 질문: 같은 상품은 한 번만 묻고, 근거가 원문에 없는 single은 믿지 않으며, 답이 이상하면 None", _a151[0] == _a151[1] == {"label": "mixed", "quote": "효소"}
      and _L101.asked == _n151 + 2 and _b151["label"] == "unclear" and lb.Legacy.single_item_ai(_l151, "락스 세정제 C", "락스", "x") is None, (_a151, _b151))

# 152. '자가검사번호'(생활화학제품 신고번호)는 의료기기 자가검사가 아니다
check("152 자가검사번호는 의료기기 품목 후보가 아니다", lb.md_item_hits("유한락스 거품세정제 600ml", "세정제 자가검사번호 : F-A01B-H002005-A15 자가검사 번호 E-A01B") == []
      and lb.md_item_hits("코로나 자가검사키트 2개입", "자가검사번호 없음") != [] and lb.md_item_hits("임신 자가검사", "") != [])

# 153. 석고·종이방향제: 향료(오일)가 같이 들어 있거나 이미 향이 입혀져 있는지 AI에게 먼저 묻고, 못 물으면 단어로 정한다
_j153 = lambda lab, q="": (lambda w: {"label": lab, "quote": q})
_k153 = lambda item, name, text="", judge=None: lb.dgtg_lookup(item, name, text, scent_judge=judge)
_t153 = "플라워 석고 방향제 오일을 몇방울 떨궈주면 *오일은 제품 구성에 포함되지 않습니다. 디퓨저입니다."
check("153 AI 답에 따라 승인·서류 요청", _k153("석고방향제", "석고꽃 오너먼트", _t153, _j153("none", "오일은 제품 구성에 포함되지"))["kind"] == "APPROVE"
      and _k153("디퓨저", "석고꽃 오너먼트", _t153, _j153("none"))["kind"] == "APPROVE" and "들어 있지 않다고 확인" in _k153("디퓨저", "석고꽃 오너먼트", _t153, _j153("none"))["why"]
      and _k153("석고방향제", "석고방향제", "", _j153("included", "오일 10ml"))["kind"] == "DG" and "구성에 들어 있음" in _k153("석고방향제", "석고방향제", "", _j153("included"))["why"]
      and _k153("석고방향제", "석고방향제 블랙체리향", "", _j153("scented"))["kind"] == "DG" and _k153("석고방향제", "석고방향제", "", _j153("unclear"))["kind"] == "DG"
      and _k153("디퓨저", "리드 디퓨저 200ml", "석고방향제 증정", _j153("other"))["kind"] == "DG" and "품목표 'DG 검수'" in _k153("디퓨저", "리드 디퓨저 200ml", "석고방향제 증정", _j153("other"))["why"])
check("153 AI에게 못 물으면 단어 규칙", _k153("석고방향제", "석고방향제 (오일 미포함)", "", lambda w: None)["kind"] == "APPROVE" and _k153("디퓨저", "석고꽃 오너먼트", _t153, lambda w: None)["kind"] == "DG"
      and _k153("석고방향제", "석고방향제 + 프래그런스 오일 10ml 세트")["kind"] == "DG" and _k153("석고방향제", "향이 스며든 석고방향제")["kind"] == "DG"
      and _k153("석고방향제", "석고방향제 발향 오일 함께 드려요")["kind"] == "DG" and _k153("석고방향제", "석고방향제 2개")["kind"] == "APPROVE")
_l153 = _L101()
_L101.reply, _n153 = '{"label": "none", "quote": "오일은 제품 구성에 포함되지 않습니다"}', _L101.asked
_a153 = [lb.Legacy.scent_item_ai(_l153, "석고꽃 오너먼트", "석고 방향제", _t153) for _ in range(2)]
_L101.reply = '{"label": "none", "quote": "원문에 없는 말"}'
check("153 AI 질문: 같은 상품은 한 번만, 근거가 원문에 없는 '향료 없음'은 믿지 않는다", _a153[0] == _a153[1] and _a153[0]["label"] == "none" and _L101.asked == _n153 + 1
      and lb.Legacy.scent_item_ai(_l153, "석고방향제 B", "석고방향제", "예쁜 석고")["label"] == "unclear", _a153)

# 154. 라벨 대조: "4개+케이스"처럼 수량에 딸린 물건만 붙은 값은 옵션이 아니다 (향·맛 이름이 있으면 그대로 옵션)
from onboard_check import label_match as _lm154  # noqa: E402
_n154 = "슬림 이갈이 방지 마우스가드 수면용"
check("154 수량+케이스는 옵션에서 뺌", all(_lm154.qty_only(x) for x in ("2개", "4개+케이스", "4개 + 케이스 1개", "2개 (파우치 증정)", "4개+휴대용 케이스"))
      and not any(_lm154.qty_only(x) for x in ("케이스", "라벤더+케이스", "4개+리필", "블랙 케이스", "민트 2개+케이스", ""))
      and _lm154.my_options(_n154 + ", 4개+케이스", [], "") == [] and _lm154.my_options(_n154, [], "4개+케이스") == []
      and _lm154.my_options(_n154 + ", 라벤더+케이스", [], "") == [("type", "라벤더+케이스")]
      and _lm154.my_options(_n154, [{"attributeName": "향", "attributeValue": "4개+케이스"}], "") == [])

# 155. 시험결과서·MSDS가 비위험물인데 동일제품확약서가 없을 때: 화학물질첨부확약서 + 라벨(제조·수입사) 세트가 완전하면 통과
_M155 = {"kind": "msds", "msds15_dg": "not_applicable", "msds15_dg_text": "해당없음"}
_T155 = {"kind": "dg_test", "test_result": "non_dangerous"}
_L155 = {"kind": "label", "maker": "가나화학"}
_C155 = lambda i: {"kind": "chem_pledge", "seal": "stamp", "ids": [i], "maker": "가나화학", "pages_complete": "yes"}
_c155 = {"155a": ("실내 탈취제 500ml", [_M155, "C", _L155]), "155b": ("실내 탈취제 500ml", [_M155, _L155]), "155c": ("실내 탈취제 500ml", [_T155, "C", _L155]),
         "155d": ("유성페인트 1L", [_T155, "C", _L155]), "155e": ("착화제 500g", [_M155, "C", _L155]), "155f": ("실내 탈취제 500ml", [_M155, "C", {"kind": "label"}])}
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=False)
    _leg.doc_parse = {}
    for _id, (_n, _ds) in _c155.items():
        _leg.s3.DATA[_id] = {"product_name": _n, "notices": [{"noticeCategoryDetailName": "품명 및 모델명", "content": _n}], "contents": []}
        _leg.vision.DATA[_id] = []
        _docs = [{"path": f"{_id}_{_k}.pdf", "parse": {"detail": _C155(_id) if _x == "C" else _x}} for _k, _x in enumerate(_ds)]
        _leg.doc_parse[_id] = {"viid": _id, "docs": _docs, "count": len(_docs)}
    _leg.index = _leg.s3.build_viid_index()
    _q155 = {k[-1]: _leg.product({"viid": k}, {"switch": {"hazard_test_result": {}, "msds_section15": {}}, "checks": {}, "exceptions": {}}) for k in _c155}
    for _id in _c155:
        _leg.s3.DATA.pop(_id, None)
        _leg.vision.DATA.pop(_id, None)
_f155 = {k: (v["facts"].get("hazard_test_result") if k in "cd" else v["facts"].get("msds_section15")) for k, v in _q155.items()}
check("155 동일제품확약서가 없어도 화학물질첨부확약서 세트가 완전하면 통과 (TG 품목·착화제·제조사 없는 라벨·확약서 없음은 요청)",
      _f155 == {"a": "비위험물", "b": "동일확약서요청", "c": "비위험물", "d": "동일확약서요청", "e": "동일확약서요청", "f": "동일확약서요청"}
      and "위험물에 해당하지 않는 것으로 처리" in dr.chem_set_instead([dr.clean_detail(_C155("1")), dr.clean_detail(_L155)], ["1"])
      and dr.chem_set_instead([dr.clean_detail(_C155("1")), dr.clean_detail(_L155)], ["1"], None, "유해물질(TG) 지정 품목") == "", _f155)

# 156. 상품 파악 AI가 상품 종류를 초로 보고도 위험물 품목명을 비워 두면 양초로 보고 위험물 검수 (전자초·워머·토퍼는 그대로)
_c156 = lambda i, t, n="": lb.candle_item(i, t, n)[0]
check("156 초류 판단", _c156(None, "케이크용 생일초") == "양초" and _c156("", "아로마 캔들") == "양초" and _c156(None, "숫자초 세트") == "양초"
      and _c156("방향제", "향초") == "" and _c156(None, "LED 캔들 무드등") == "" and _c156(None, "캔들 워머") == ""
      and _c156(None, "촛대") == "" and _c156(None, "캔들 몰드") == "" and _c156(None, "캔들 심지 100개") == "" and _c156(None, "케이크 토퍼") == ""
      and _c156(None, "기초 화장품") == "" and _c156(None, "식초") == "")
check("158 캔들 만들기 키트는 양초로 봄", _c156(None, "캔들 만들기 DIY 키트") == "양초" and _c156(None, "소이캔들 만들기 키트") == "양초"
      and _c156(None, "LED 캔들 만들기 키트") == "" and _c156("캔들", "캔들 만들기 키트") == "")
check("157 초가 구성에 들어 있는 상품도 양초로 봄", _c156(None, "케이크 반지(초 포함)") == "양초" and _c156(None, "파티용품", "케이크 반지 생일파티, 1개, 실크 화이트 (초 포함)") == "양초"
      and _c156(None, "케이크 토퍼", "생일 토퍼 세트 생일초 증정") == "양초" and _c156(None, "촛대", "황동 촛대 캔들 포함") == "양초"
      and _c156(None, "파티용품", "케이크 반지 (초 미포함)") == "" and _c156(None, "화장품", "기초 포함 3종 세트") == "" and _c156(None, "무드등", "LED초 포함 랜턴") == ""
      and _c156(None, "조미료", "식초 포함 양념 세트") == "" and _c156(None, "타이머", "30초 포함 모래시계") == "" and _c156("방향제", "디퓨저", "(초 포함)") == ""
      and "초 포함" in lb.candle_item(None, "케이크 반지(초 포함)")[1])
_t156 = {"156a": "케이크용 생일초", "156b": "LED 캔들 무드등", "156c": "케이크 토퍼", "156d": "향초"}
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _old156 = _leg.classify.understand_product
    _leg.classify.understand_product = _leg.ucache.wrap(lambda name, text: {"dg_tg_match": None, "is_food": False, "contains_hazardous": False, "product_type": _t156[name[:4]]})
    try:
        for _id in _t156:
            _leg.s3.DATA[_id] = {"product_name": _id + " 케이크 반지 생일 파티용품", "notices": [{"noticeCategoryDetailName": "품목", "content": "상세페이지 참조"}], "contents": []}
            _leg.vision.DATA[_id] = []
        _leg.index = _leg.s3.build_viid_index()
        _q156 = {k[-1]: _leg.product({"viid": k}, {"switch": {}, "checks": {}, "exceptions": {}}) for k in _t156}
    finally:
        _leg.classify.understand_product = _old156
        for _id in _t156:
            _leg.s3.DATA.pop(_id, None)
            _leg.vision.DATA.pop(_id, None)
_f156 = {k: v["facts"].get("gate_DG") for k, v in _q156.items()}
check("156 초로 파악했는데 품목명이 비어 있으면 위험물 검수 대상", _f156 == {"a": True, "b": False, "c": False, "d": True}
      and "양초" in _q156["a"].get("legacy", {}).get("candle_note", "") and "candle_note" not in _q156["b"].get("legacy", {}), _f156)

# 159. 가스버너에 올려 쓰는 불판·구이판은 고압가스 대상이 아니다 (가스버너 본체, 부탄가스가 같이 오는 상품은 그대로)
_b159 = lb.burner_cookware
check("159 가스버너용 조리도구 판단", _b159("삼겹살 곱창 오리 원형 가스버너 가정용고기", "고기 불판") == "불판" and _b159("가스버너 전용 구이판 33cm") == "구이판"
      and _b159("원형 가스버너 가정용고기", "", "구이판/불판") == "구이판" and _b159("휴대용 가스버너", "가스버너") == "" and _b159("삼겹살 원형 불판 35cm", "고기 불판") == ""
      and _b159("가스버너 전용 구이판", "구이판", "", "부탄가스 2개 증정") == "" and _b159("가스버너 불판", "불판", "", "", [{"gas_marking": True}]) == ""
      and _b159("가스버너 불판", "불판", "", "", (), True) == "")
_t159 = {"159a": ("삼겹살 곱창 오리 원형 가스버너 가정용고기", "고기 불판", ""), "159b": ("휴대용 가스버너 캠핑 버너", "휴대용 가스버너", ""),
         "159c": ("가스버너 전용 구이판 부탄가스 2개 증정", "구이판", "부탄가스 포함")}
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _ou159, _oc159 = _leg.classify.understand_product, _leg.classify.classify_product
    _leg.classify.understand_product = _leg.ucache.wrap(lambda name, text: {"dg_tg_match": None, "is_food": False, "product_type": _t159[name[:4]][1]})
    _leg.classify.classify_product = lambda name, s3, vision, cfg, md: [("_understand", name), ("고압가스", "keyword:가스버너")]
    try:
        for _id, (_n, _p, _x) in _t159.items():
            _leg.s3.DATA[_id] = {"product_name": _id + " " + _n, "notices": [{"noticeCategoryDetailName": "구성품", "content": "불판 본체 " + _x}], "contents": []}
            _leg.vision.DATA[_id] = []
        _leg.index = _leg.s3.build_viid_index()
        _q159 = {k[-1]: _leg.product({"viid": k}, {"switch": {}, "checks": {}, "exceptions": {}}) for k in _t159}
    finally:
        _leg.classify.understand_product, _leg.classify.classify_product = _ou159, _oc159
        for _id in _t159:
            _leg.s3.DATA.pop(_id, None)
            _leg.vision.DATA.pop(_id, None)
_f159 = {k: v["facts"].get("gate_HPG") for k, v in _q159.items()}
check("159 불판은 고압가스 대상에서 빠지고 기존 엔진의 근거를 메모에 남김", _f159 == {"a": False, "b": True, "c": True}
      and "keyword:가스버너" in _q159["a"].get("legacy", {}).get("hpg_note", ""), _f159)
_p159 = lambda n, t: pi.build({"name": n, "notices": {"구성품": "불판 본체"}, "image_texts": ["사용법 휴대용 버너"], "images_total": 1, "understand": {"product_type": t}})["facts"].get("gate_HPG")
check("159 공개 페이지 경로도 같음", _p159("삼겹살 원형 가스버너 가정용고기", "고기 불판") is False and _p159("휴대용 가스버너", "가스버너") is True)

# 160. 승인 단어(락스)는 상품명에 있고 AI가 고른 품목이 DG 검수 품목(세정제)이면 단일 품목 확인을 거친다
_d160 = lambda i, n, t="", j=None: lb.dgtg_lookup(i, n, t, single_judge=j)
_r160 = _d160("세정제", "○○락스 욕실청소용 대용량 스프레이형 900ml")
check("160 AI가 세정제로 고른 락스 스프레이는 승인하지 않고 DG 검수", _r160["kind"] == "DG" and "단일 품목인지 확인하지 못함" in _r160["why"], _r160)
check("160 원액·AI 단일 확인이면 승인", _d160("세정제", "○○락스 원액 3.5L")["kind"] == "APPROVE"
      and _d160("세정제", "○○락스 욕실용", "", lambda w: {"label": "single"})["kind"] == "APPROVE"
      and _d160("세정제", "○○락스 욕실용", "", lambda w: {"label": "mixed"})["kind"] == "DG"
      and _d160("락스", "○○락스 원액 3.5L")["kind"] == "APPROVE")

# 161. 락스는 단일 품목 근거(원액·100% 등)가 글자로 있을 때만 승인. 근거가 없으면 일반 락스도 DG 검수 (베이킹소다·구연산은 그대로)
_r161 = _d160("락스", "○○락스 레귤러 3.5L")
check("161 근거 없는 일반 락스는 DG 검수, 이유를 남김", _r161["kind"] == "DG" and "근거를 찾지 못함" in _r161["why"] and "품목표에 없는" not in _r161["why"]
      and _d160("표백제", "○○락스 레귤러")["kind"] == "DG" and _d160("락스", "○○락스 욕실청소용 스프레이형")["kind"] == "DG", _r161)
check("161 원액·100% 근거가 있으면 승인, 다른 성분 표기가 있으면 검수", _d160("락스", "○○락스 레귤러", "차아염소산나트륨 락스 100%")["kind"] == "APPROVE"
      and _d160("표백제", "○○락스 원액 3.5L")["kind"] == "APPROVE" and _d160("락스", "락스 원액", "계면활성제 함유")["kind"] == "DG"
      and _d160("베이킹소다", "베이킹소다 1kg")["kind"] == "APPROVE" and _d160("구연산", "구연산 1kg")["kind"] == "APPROVE")

# 162·163. 비식품의 냉장·냉동 문장이 전부 '보관 방법이 아님'이면 냉장냉동 대상에서 뺀다 / 마카·마커는 수성·유성 표시로 품목을 정한다
_m163 = lambda n, t="", i=None: lb.marker_item(n, i, t, False)[0]
check("163 마카·마커 품목 판단", _m163("키친마카 펜 자석수납홀더 세트", "마카: 플라스틱, 잉크") == "마커" and _m163("수성 보드마카 12색") == "수성마커"
      and _m163("유성매직 네임펜") == "유성마커" and _m163("화이트보드 마커", "수성 잉크 사용") == "수성마커" and _m163("페인트 마커 3mm") == "마커"
      and _m163("마카롱 12개입") is None and _m163("페루산 마카 분말") is None and _m163("골프 볼마커") is None and _m163("마카 펜 세트", "", "방향제") == "방향제"
      and lb.marker_item("마카 젤리", None, "", True)[0] is None)
_k163 = lambda n: (lambda m: lb.dgtg_lookup(m, n, "")["kind"] if m else None)(_m163(n))
check("163 품목표: 표시 없으면 DG 검수, 수성은 승인, 유성은 DG+TG", _k163("키친마카 세트") == "DG" and _k163("수성 보드마카 12색") == "APPROVE"
      and lb.dgtg_lookup("유성마커", "유성매직", "")["tg"] is True and lb.dgtg_lookup("유성마카", "유성마카", "")["tg"] is True)
_cold162 = ["자석 수납함으로 냉장고에 착! 보관 걱정 끝"] + [f"냉장고 메모 {i}번 활용 예시" for i in range(11)]
_t162 = {"162a": ("키친마카 펜 자석수납홀더 세트", "자석 수납홀더", _cold162), "162b": ("밀폐 보관용기 세트", "보관용기", _cold162 + ["개봉 후 냉장 보관하세요"]),
         "162c": ("자석 수납홀더", "자석 수납홀더", _cold162 + [f"냉동실 붙임 {i}" for i in range(25)])}


def _ask162(prompt):
    if "냉장·냉동·저온 말이 무엇에 대한" not in prompt:
        return ""
    return json.dumps({"answers": [{"n": int(n), "label": "product" if "냉장 보관하세요" in t else "other"}
                                   for n, t in re.findall(r"^(\d+)\. (.*)$", prompt, re.M)]}, ensure_ascii=False)


with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _ou162, _oc162, _om162 = _leg.classify.understand_product, _leg.classify.classify_product, _leg.md_ask
    _leg.classify.understand_product = _leg.ucache.wrap(lambda name, text: {"dg_tg_match": None, "is_food": False, "product_type": _t162[name[:4]][1], "storage_cold": True})
    _leg.classify.classify_product = lambda name, s3, vision, cfg, md: list(_oc162(name, s3, vision, cfg, md)) + [("냉장냉동", "keyword:냉장")]
    _leg.md_ask = _ask162
    try:
        for _id, (_n, _p, _ls) in _t162.items():
            _leg.s3.DATA[_id] = {"product_name": _id + " " + _n, "notices": [{"noticeCategoryDetailName": "구성품", "content": "본체"}],
                                 "contents": [{"contentDetails": [{"detailType": "TEXT", "content": "<br>".join(_ls)}]}]}
            _leg.vision.DATA[_id] = []
        _leg.index = _leg.s3.build_viid_index()
        _q162 = {k[-1]: _leg.product({"viid": k}, {"switch": {}, "checks": {}, "exceptions": {}}) for k in _t162}
    finally:
        _leg.classify.understand_product, _leg.classify.classify_product, _leg.md_ask = _ou162, _oc162, _om162
        for _id in _t162:
            _leg.s3.DATA.pop(_id, None)
            _leg.vision.DATA.pop(_id, None)
_g162 = {k: (v["facts"].get("gate_CF"), v["facts"].get("gate_DG")) for k, v in _q162.items()}
check("162 냉장·냉동 문장이 전부 보관 방법이 아니면 냉장냉동 대상 아님, 진짜 보관 문장이 있거나 다 못 물었으면 그대로",
      _g162 == {"a": (False, True), "b": (True, False), "c": (True, False)} and "storage_scope_clear" in _q162["a"].get("legacy", {})
      and "37개 중 30개만" in _q162["c"].get("legacy", {}).get("storage_scope_cut", "") and "'마커'" in _q162["a"].get("legacy", {}).get("marker_note", ""), _g162)

# 164. AI에 보낼 글: 앞에서 자르지 않고 근거 단어 주변을 보낸다. 다 담지 못하면 메모
_t164 = "소개 " * 400 + " 여기서 화약을 사용합니다 " + "끝 " * 300
_f164, _n164 = lb.ai_focus(_t164, lb.FIRE_WORD_RE, 1500)
check("164 긴 글 뒤쪽의 근거도 AI에 보낸다", "화약을 사용합니다" in _f164 and len(_f164) <= 1500 + 20 and _n164 == "" and _t164[:800] .count("화약") == 0, (len(_f164), _n164))
_f164b, _n164b = lb.ai_focus(" ".join(f"성분{i} 혼합" + "ㅁ" * 200 for i in range(30)), ["혼합"], 1000)
check("164 근거 자리를 다 담지 못하면 메모, 짧은 글은 그대로", "30곳 중" in _n164b and lb.ai_focus("짧은 글", ["x"], 100) == ("짧은 글", "")
      and "근거 단어가 없음" in lb.ai_focus("가" * 3000, ["없는말"], 500)[1] and wj.MAX_WORDS >= 20 and lb.SCOPE_MAX >= 30, _n164b)

# 165. 캔들 만들기 키트는 몰드·심지가 같이 들어 있어도 양초로 본다 (몰드·심지만 파는 상품, LED·홀더 키트는 그대로 제외)
_c165 = lambda t: lb.candle_item(None, t, "")[0]
check("165 몰드·심지가 든 캔들 키트도 양초", _c165("캔들 만들기 키트(몰드·심지 포함)") == "양초" and _c165("캔들 DIY 키트 심지 몰드 왁스") == "양초"
      and _c165("실리콘 캔들 몰드") == "" and _c165("캔들 심지 100개") == "" and _c165("LED 캔들 만들기 키트") == "" and _c165("캔들 홀더 만들기 키트") == "")

# 166. 기존 엔진처럼 분류가 상품 이해를 자기 캐시에서 먼저 꺼내도, 바로잡은 품목(초·마카·페인트)이 분류까지 전달된다
_t166 = {"166a": ("케이크 반지 초 포함", "케이크용 생일초"), "166b": ("키친마카 펜 세트", "주방용 마커"), "166c": ("실리콘 주걱", "주방 도구")}
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _ou166, _oc166 = _leg.classify.understand_product, _leg.classify.classify_product
    _cache166 = _leg.classify._understand_cache

    def _orig166(name, text):  # 기존 엔진처럼 AI 원래 답을 자기 캐시에 넣는다
        u = {"dg_tg_match": None, "is_food": False, "contains_hazardous": False, "product_type": _t166[name[:4]][1]}
        _cache166[name] = u
        return u

    def _cls166(name, s3, vision, cfg, md):  # 기존 엔진처럼 캐시를 먼저 본다
        u = _cache166.get(name) or _leg.classify.understand_product(name, name)
        cats = [("_understand", name)]
        if u.get("dg_tg_match"):
            cats.append(("DG/TG", "dg_match:" + u["dg_tg_match"]))
        elif u.get("contains_hazardous") is False:
            cats.append(("_dg_no_hazard", "위험물 없음"))
        return cats

    _leg.classify.understand_product = _leg.ucache.wrap(_orig166)
    _leg.classify.classify_product = _cls166
    try:
        for _id, (_n, _p) in _t166.items():
            _leg.s3.DATA[_id] = {"product_name": _id + " " + _n, "notices": [{"noticeCategoryDetailName": "구성품", "content": "본체"}], "contents": []}
            _leg.vision.DATA[_id] = []
        _leg.index = _leg.s3.build_viid_index()
        _q166 = {k[-1]: _leg.product({"viid": k}, {"switch": {}, "checks": {}, "exceptions": {}}) for k in _t166}
        _w166 = _cls166("166a 케이크 반지 초 포함", None, None, None, None)  # 캐시에 바로잡은 상품 이해가 들어갔는지
    finally:
        _leg.classify.understand_product, _leg.classify.classify_product = _ou166, _oc166
        _cache166.clear()
        for _id in _t166:
            _leg.s3.DATA.pop(_id, None)
            _leg.vision.DATA.pop(_id, None)
_g166 = {k: v["facts"].get("gate_DG") for k, v in _q166.items()}
check("166 캐시를 먼저 보는 분류에도 바로잡은 품목이 전달됨 (초·마카는 위험물 검수, 도구는 그대로)",
      _g166 == {"a": True, "b": True, "c": False} and ("DG/TG", "dg_match:양초") in _w166 and "candle_note" in _q166["a"].get("legacy", {}), (_g166, _w166))

# 167. 위험물 품목 판단 새 방식: AI 품목명 + 상품 종류 + 상품명을 품목표와 맞추고, 엇갈리면 후보 목록에서 AI가 고른다
check("167 품목표 단어 찾기·위험물 근거", lb.table_hits("차량용 방향제") == [("dg", "방향제")] and lb.table_hits("미장용 시멘트 몰탈") == []
      and ("check", "락스") in lb.table_hits("락스 세정제") and lb.hazard_evidence("비가연성 안전", "x", set()) == ""
      and lb.hazard_evidence("비 가연성", "x", set()) == "" and "인화성" in lb.hazard_evidence("인화성 액체", "x", set())
      and "불꽃" in lb.hazard_evidence("", "x", {"flame"}) and "제4류" in lb.hazard_evidence("제4류 제2석유류", "x", set()))
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _r167 = {}
    _leg.md_ask = lambda prompt: _r167.get("r", "")

    def _m167(u, name, text="", ghs=None, r="", fixed=False):
        _r167["r"] = r
        u2, note = _leg.item_match(u, name, text, ghs, fixed)
        return u2.get("dg_tg_match"), note

    _a167 = _m167({"dg_tg_match": "시멘트", "product_type": "미장용 몰탈"}, "레미탈 시멘트 몰탈 25kg", "비가연성 안전")
    _b167 = _m167({"dg_tg_match": "시멘트", "product_type": "미장용 몰탈"}, "급결 시멘트", "인화성 액체 포함")
    _c167 = _m167({"dg_tg_match": None, "product_type": "차량용 방향제"}, "차량용 방향제 송풍구", "", None, '{"item": "방향제", "quote": "차량용 방향제"}')
    _d167 = _m167({"dg_tg_match": None, "product_type": "방향제 케이스"}, "방향제 공병 케이스", "빈 용기입니다", None, '{"item": "해당 없음", "quote": "빈 용기입니다"}')
    _e167 = _m167({"dg_tg_match": None, "product_type": "방향제 케이스"}, "방향제 공병 케이스", "", None, '{"item": "해당 없음", "quote": "원문에 없는 말"}')
    _f167 = _m167({"dg_tg_match": None, "product_type": "접착 후크"}, "접착제 없이 붙이는 후크")
    _g167 = _m167({"dg_tg_match": None, "product_type": "LED 캔들 무드등"}, "LED 캔들")
    _h167 = _m167({"dg_tg_match": None, "product_type": "주방 도구"}, "베이킹소다 1kg")
    _i167 = _m167({"dg_tg_match": "페인트", "product_type": "페인트"}, "페인트", "", None, "", True)
    _tb167 = lb.load_dgtg()
    _tb167["match_mode"] = "old"
    try:
        _j167 = _m167({"dg_tg_match": "시멘트", "product_type": "미장용 몰탈"}, "레미탈 시멘트 몰탈", "")
    finally:
        _tb167["match_mode"] = "new"
check("167 품목표에 없는 품목명은 위험물 근거가 있을 때만 검수", _a167[0] is None and "품목표에 없고" in _a167[1] and _b167[0] == "시멘트" and "인화성" in _b167[1], (_a167, _b167))
check("167 AI가 비운 품목은 후보 목록에서 고르게 함 (해당 없음은 근거 구절이 원문에 있어야, 못 물으면 검수)", _c167[0] == "방향제" and _d167[0] is None
      and _e167[0] == "방향제" and _f167[0] == "접착제" and "확인하지 못함" in _f167[1], (_c167, _d167, _e167, _f167))
check("167 초 규칙의 제외(LED)·승인 품목뿐·규칙으로 이미 정한 품목은 그대로, old면 예전 방식", _g167 == (None, "") and _h167 == (None, "") and _i167 == ("페인트", "")
      and _j167 == ("시멘트", ""), (_g167, _h167, _i167, _j167))

# 168. 검수 도구 화면(5050)에 새 엔진을 붙이는 연결 서버: 첫 화면에 검수 화면 부품, 단건 판정 응답에 새 엔진 결과(onboard)
from onboard_check import server as srv  # noqa: E402
_p168 = srv.inject("<html><body><h3>최종 판정</h3></body></html>", "var a = '</div>';")
check("168 첫 화면에 부품을 한 번만 넣고, 스크립트 안의 '</'를 깨지지 않게", _p168.count("data-onboard-view") == 1 and "<\\/div>" in _p168
      and _p168.index("data-onboard-view") < _p168.index("</body>") and srv.inject(_p168, "x") == _p168)
try:
    import flask  # noqa: F401  (회사 랩탑의 서버 환경에는 있다)
except ImportError:
    flask = None
if flask:
    with tempfile.TemporaryDirectory() as d:
        shutil.copytree(os.path.join(HERE, "tests", "fake_engine", "engine"), os.path.join(d, "engine"))
        _app168 = flask.Flask("fake_web")
        _app168.add_url_rule("/", "index", lambda: "<html><body><h3>최종 판정</h3></body></html>")
        _app168.add_url_rule("/api/step/verdict", "api_verdict", lambda: flask.jsonify({"final": "REJECT"}), methods=["POST"])
        _j168 = srv.Judge(d, os.path.join(HERE, "local", "rules.json"), os.path.join(HERE, "local", "rules.facts.json"), d, allow_api=False) \
            if os.path.isfile(os.path.join(HERE, "local", "rules.json")) else (lambda v: {"final": "HOLD", "explain": {"items": []}})
        srv.attach_to(_app168, _j168, "/* view */")
        _c168 = _app168.test_client()
        _v168 = _c168.post("/api/step/verdict", json={"viid": "1"}).get_json()
        _j169 = _c168.post("/api/onboard/judge", json={"viid": "1"}).get_json()
        _home169 = _c168.get("/").get_data(as_text=True)
        check("168 연결 서버: 옛 화면(/old)에 부품, 판정 응답에 새 엔진 결과와 판정 이유", "data-onboard-view" in _c168.get("/old").get_data(as_text=True)
              and _v168.get("final") == "REJECT" and isinstance((_v168.get("onboard") or {}).get("explain"), dict), _v168)
        check("169 첫 화면은 새 검수 화면, 판정 경로·서류 경로", "온보딩 검수 도구" in _home169 and "obReason" in _home169 and "<\\/" not in _home169[:200]
              and isinstance(((_j169 or {}).get("result") or {}).get("explain"), dict) and _c168.get("/ob/doc?viid=1&no=1").status_code == 404, _j169)
else:
    print("SKIP 168 연결 서버 (이 PC에 flask 없음)")

# 170. AI 질문에는 읽은 글자 전체를 보낸다 (한도 AI_TEXT_MAX를 넘을 때만 근거 주변으로)
_t170 = "차량용 방향제 공병 케이스입니다. " + "내용물 없는 빈 용기, 리필은 별도 구매. " * 60
_v170, _n170 = lb.ai_focus(_t170, ["방향제"])
check("170 보통 길이의 상세 글은 자르지 않고 전체를 보냄", lb.AI_TEXT_MAX >= 10000 and _v170 == re.sub(r"\s+", " ", _t170).strip() and _n170 == ""
      and len(lb.ai_focus("가" * 20000, ["없는말"])[0]) == lb.AI_TEXT_MAX, (len(_t170), len(_v170)))

# 171. 원산지: 상세 글(HTML)의 '원산지:' 줄과 라벨 아닌 서류의 원산지도 본다 (라벨 원산지가 있으면 라벨 우선)
_SDP171 = lambda txt: [{"contentDetails": [{"detailType": "TEXT", "content": txt}]}]
_c171 = {"171a": (_SDP171("<table><tr><td>원산지: 이란</td></tr></table>"), []),
         "171b": ([], [{"kind": "chem_pledge", "doc_origin": "이란"}]),
         "171c": (_SDP171("<p>원산지: 이란</p>"), [{"kind": "label", "label_origin": "대한민국"}]),
         "171d": (_SDP171("<p>원산지: 베트남</p>"), [])}
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=False)
    _leg.doc_parse = {}
    for _id, (_ct, _ds) in _c171.items():
        _leg.s3.DATA[_id] = {"product_name": "시험용 건과일 500g", "notices": [{"noticeCategoryDetailName": "품명", "content": "건과일"}], "contents": _ct}
        _leg.vision.DATA[_id] = []
        _docs = [{"path": f"{_id}_{_k}.pdf", "parse": {"detail": _x}} for _k, _x in enumerate(_ds)]
        if _docs:
            _leg.doc_parse[_id] = {"viid": _id, "docs": _docs, "count": len(_docs)}
    _leg.index = _leg.s3.build_viid_index()
    _q171 = {k[-1]: _leg.product({"viid": k}, {"switch": {"cate5_origin": {}}, "checks": {}, "exceptions": {}}) for k in _c171}
    for _id in _c171:
        _leg.s3.DATA.pop(_id, None)
        _leg.vision.DATA.pop(_id, None)
_f171 = {k: v["facts"].get("cate5_origin") for k, v in _q171.items()}
check("171 상세 글·다른 서류의 원산지도 보고, 라벨 원산지가 우선", _f171 == {"a": "제재국가", "b": "제재국가", "c": "비제재국가", "d": "비제재국가"}
      and "doc_origin" in dr.clean_detail({"kind": "chem_pledge", "doc_origin": "베트남"}) and bool(lb.ORIGIN_HINT_RE.search("Made in Vietnam")), _f171)

# 172. 우레탄폼(발포 폴리우레탄 충진제)은 분사제(가스)로 뿜는 캔 제품 → 고압가스. 폼건·커터·2액형·원액·폼 보드·스펀지는 제외
_fc172 = lb.foam_can
check("172 우레탄폼 이름 판단", bool(_fc172("가나 폼 폴리우레탄 단열 충진제 1BOX (15ea)")) and bool(_fc172("다라폼 건용 750ml 폴리우레탄폼"))
      and bool(_fc172("마바 우레탄 폼본드 건타입 750ml")) and bool(_fc172("단열재", "우레탄 폼")) and _fc172("우레탄폼건 보급형") == ""
      and _fc172("폼 건 벨브 폼건용 무세척") == "" and _fc172("2액형 발포 우레탄 원액 세트") == "" and _fc172("우레탄 폼 보드 50T 단열재") == ""
      and _fc172("우레탄 폼 스펀지 매트") == "")
_n172 = {"172a": "시험용 폼 폴리우레탄 단열 충진제 1BOX (15ea)", "172b": "시험용 우레탄폼건 보급형"}
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=False)
    for _id, _n in _n172.items():
        _leg.s3.DATA[_id] = {"product_name": _n, "notices": [{"noticeCategoryDetailName": "품명", "content": _n}], "contents": []}
        _leg.vision.DATA[_id] = []
    _leg.index = _leg.s3.build_viid_index()
    _q172 = {k[-1]: _leg.product({"viid": k}, {"switch": {}, "checks": {}, "exceptions": {}}) for k in _n172}
    for _id in _n172:
        _leg.s3.DATA.pop(_id, None)
        _leg.vision.DATA.pop(_id, None)
_f172 = {k: (v["facts"].get("gate_HPG"), v["facts"].get("hpg_status")) for k, v in _q172.items()}
check("172 우레탄폼은 고압가스 대상(등록불가 쪽), 폼건은 아님", _f172["a"] == (True, "에어로졸/라이터/가스") and _f172["b"][0] is not True
      and "우레탄폼" in _q172["a"].get("legacy", {}).get("hpg_note", ""), _f172)

# 173. AI 전체 점검(기록 모드): 상품마다 모든 검수유형을 한 번에 묻고, 규칙이 놓친 것을 기록만 한다 (판정은 그대로)
from onboard_check import ai_review as air  # noqa: E402
_it173 = air.item_list(lb.load_dgtg())
_a173 = air.clean({"dg_item": "방향제", "dg_quote": "차량용 방향제", "gas": "yes", "gas_quote": "원문에 없는 말", "cold": "no", "medical": "maybe"}, _it173, "차량용 방향제 송풍구")
check("173 답 검사: 목록 밖 품목·근거 없는 yes는 모름으로", _a173["dg_item"][0] == "방향제" and _a173["gas"][0] == "unclear" and _a173["medical"][0] == "unclear"
      and "방향제" in _it173 and "베이킹소다" not in _it173 and air.mode() in ("record", "off"), _a173)
_m173, _o173 = air.compare({"dg_item": ("방향제", "방향제"), "gas": ("yes", "캔"), "cold": ("no", ""), "medical": ("yes", "통증")},
                           {"gate_DG": False, "gate_HPG": False, "gate_CF": True}, {"gate_ML": "이미지 못 읽음"})
check("173 대조: 규칙이 놓친 것만 기록, 규칙이 보류(모름)인 유형은 빼고, 반대 방향은 따로", len(_m173) == 2 and "위험물" in _m173[0] and "고압가스" in _m173[1]
      and _o173 == ["AI 점검 — 냉장냉동: 규칙은 대상, AI는 대상 아님"], (_m173, _o173))
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _leg.md_ask = lambda prompt: ('{"dg_item": "해당 없음", "gas": "yes", "gas_quote": "750ml 캔", "cold": "no", "medical": "no", "firework": "no", "sanction": "no"}'
                                  if "상품 입점 검수 중입니다" in prompt else "")
    _leg.s3.DATA["173a"] = {"product_name": "시험용 틈새 충진재 750ml 캔", "notices": [{"noticeCategoryDetailName": "품명", "content": "충진재"}], "contents": []}
    _leg.vision.DATA["173a"] = []
    _leg.index = _leg.s3.build_viid_index()
    _mode173, air.mode = air.mode, (lambda path=None: "record")  # 설정에서는 꺼 두었다(수정 200). 켰을 때의 동작을 본다
    try:
        _q173 = _leg.product({"viid": "173a"}, {"switch": {}, "checks": {}, "exceptions": {}})
    finally:
        air.mode = _mode173
    _leg.s3.DATA.pop("173a", None)
    _leg.vision.DATA.pop("173a", None)
_l173 = _q173.get("legacy", {})
check("173 판정 흐름: 규칙이 고압가스로 안 본 상품을 AI가 근거와 함께 고압가스로 보면 기록, 판정 값은 그대로",
      any("고압가스" in x and "750ml 캔" in x for x in _l173.get("ai_missed", [])) and _q173["facts"].get("gate_HPG") is not True
      and _l173.get("ai_review", {}).get("gas", {}).get("answer") == "yes", (_l173.get("ai_missed"), _l173.get("ai_review_error"), _q173["facts"].get("gate_HPG")))

# 174. 디시전 2에도 AI 전체 점검 6가지를 같은 호출로 묻고, 확률을 기록에 붙인다 (판정은 그대로)
from onboard_check import decision2 as _d2_174  # noqa: E402
_rq174 = _d2_174.review_questions(["방향제", "양초"])
_rows174 = _d2_174.compare({"review_gas": {"answer": "예", "p": 0.93, "p_yes": 0.93}, "review_cold": {"answer": "아니오", "p": 0.9, "p_yes": 0.1}},
                            ours_review={"gas": False, "cold": None})
check("174 디시전 2 질문 6가지와 비교 줄 (엔진이 모름이면 일치 칸 비움)", len(_rq174) == 6 and all(q["type"] == "noul" for q in _rq174.values())
      and "방향제" in _rq174["review_dg_item"]["instructions"] and [r["same"] for r in _rows174] == ["X", ""]
      and _rows174[0]["question"] == "AI 점검: 고압가스", _rows174)
_m174a, _ = air.compare({"gas": ("yes", "750ml 캔")}, {"gate_HPG": False}, {}, {"gas": 0.93})
_m174b, _ = air.compare({"gas": ("no", ""), "cold": ("unclear", "")}, {"gate_HPG": False, "gate_CF": False}, {}, {"gas": 0.9, "cold": 0.5})
check("174 전체 점검 지적에 디시전 2 확률을 붙이고, 디시전 2만 0.8 이상으로 본 것은 따로 적음",
      _m174a == ["AI 점검 — 고압가스: 규칙은 대상 아님, AI는 대상 — 근거 \"750ml 캔\" (디시전 2 확률 0.93)"]
      and _m174b == ["AI 점검(디시전 2만) — 고압가스: 규칙은 대상 아님, 디시전 2 확률 0.90"], (_m174a, _m174b))

# 176. 적용 상태: 수정 번호·커밋·규칙 파일이 최신인지 한 줄로, 규칙 파일이 오래된 까닭 알아내기
import tempfile as _tf176  # noqa: E402
from onboard_check import applied as ap  # noqa: E402
with _tf176.TemporaryDirectory() as _d176:
    _p1, _p2, _n176 = os.path.join(_d176, "a.json"), os.path.join(_d176, "b.json"), os.path.join(_d176, "n.md")
    with open(_p1, "wb") as _f:
        _f.write(b'{"nodes": {}}\r\n')
    with open(_p2, "wb") as _f:
        _f.write(b'{"nodes": {}}\n')
    with open(_n176, "w", encoding="utf-8") as _f:
        _f.write("# 변경 내용 (176가지 수정)\n")
    _r176 = ap.stamp({"version": "from-cypher", "checks": []}, "", _p1)
    _old176 = (ap.why_old({"version": "from-cypher"}, _p1), ap.why_old(_r176, _p2), ap.why_old({"version": "example"}, _p1))
    with open(_p2, "wb") as _f:
        _f.write(b'{"nodes": {"X": 1}}\n')
    _old176 += (ap.why_old(_r176, _p2),)
    _fix176 = ap.fix_count(_n176)
check("176 규칙 파일이 오래된 까닭: 만든 기록 없음 / 줄바꿈만 다르면 최신 / 예제 규칙은 안 봄 / 보완 파일이 바뀌면 오래됨",
      _old176 == ("만든 때 기록이 없는 예전 규칙 파일", "", "", "규칙 보완 파일이 바뀜") and _fix176 == 176 and ap.fix_count() >= 176, (_old176, _fix176))
_l176 = (ap.line({"fix": 176, "commit": "abc1234", "rules": "최신", "built": "12-21 19:40", "why": ""}),
         ap.line({"fix": 176, "commit": "", "rules": "오래됨", "built": "", "why": "규칙 보완 파일이 바뀜. 다시 만들지 못함: 파일 없음"}),
         ap.line({"fix": 0, "commit": "", "rules": "", "built": "", "why": ""}))
check("176 적용 상태 한 줄", _l176 == ("적용 상태: 수정 176까지 · 커밋 abc1234 · 판정 규칙 최신 (12-21 19:40 생성)",
                                 "적용 상태: 수정 176까지 · 판정 규칙 오래됨 (규칙 보완 파일이 바뀜. 다시 만들지 못함: 파일 없음)", "적용 상태: 수정 번호 모름"), _l176)
# 179. 확약서를 여러 파일로 나눠 낸 경우: 앞쪽(상품목록, 도장 없음) + 뒤쪽(도장) → 한 통으로 합쳐 판단
_d179 = lambda **k: dr.clean_detail(dict({"kind": "other"}, **k))
_lb179 = _d179(kind="label", maker="가나화학")
_pl179 = _d179(kind="chem_pledge", seal="stamp", ids=["111", "222"], maker="가나화학", pages_complete="yes")
_a179 = dict(_d179(kind="chem_pledge", seal="none", ids=["222"], maker="가나화학", pages_complete="no"), _no=3, _name="a.pdf")
_b179 = dict(_d179(kind="chem_pledge", seal="stamp", maker="가나화학", issuer="가나화학", pages_complete="no"), _no=4, _name="b.pdf")
_s179 = dr.chem_pledge_state([_a179, _b179, _lb179], ["222"])
check("179 나눠 낸 화학물질첨부확약서: 합치면 완전, 근거에 '서류 3·4번'", _s179[0] == "완전" and "(서류 3·4번)" in _s179[1], _s179)
check("179 조각 하나만 있으면 그대로 불완전", dr.chem_pledge_state([_a179, _lb179], ["222"])[0] == "불완전"
      and "양식 전체 페이지" in dr.chem_pledge_state([_b179, _lb179], ["222"])[1])
check("179 합쳐도 도장이 없으면 불완전 (똑같은 조각 둘은 여전히 일부 쪽)",
      "직인" in dr.chem_pledge_state([_a179, dict(_a179, _no=4), _lb179], ["222"])[1] and "양식 전체 페이지" in dr.chem_pledge_state([_a179, dict(_a179, _no=4), _lb179], ["222"])[1])
check("179 업체 이름이 다른 조각은 합치지 않음", dr.chem_pledge_state([_a179, dict(_b179, maker="다라상사", issuer="다라상사"), _lb179], ["222"])[0] == "불완전")
check("179 온전한 파일이 따로 있으면 그것을 그대로 씀", "(서류 5번" in dr.chem_pledge_state([_a179, _b179, dict(_pl179, _no=5), _lb179], ["222"])[1])
_n179 = dr.pledge_match_notes([_a179, _b179], ["222"], {"maker": "가나화학"})
check("179 메모: 합쳐 판단했다는 줄에 조각 파일 번호를 하나씩", "화학물질첨부확약서를 여러 파일로 나눠 낸 것으로 보고 한 통으로 합쳐 판단: 서류 3번 + 서류 4번" in _n179, _n179)
_c179 = dict(_d179(kind="same_pledge", seal="none", ids=["222"], product_names=["가"], seller="나", pages_complete="no"), _no=1)
_e179 = dict(_d179(kind="same_pledge", seal="stamp", seller="나", pages_complete="no"), _no=2)
check("179 동일제품확약서도 같은 방식", dr.same_pledge_state([_c179, _e179], ["222"])[0] == "ok" and dr.same_pledge_state([_c179], ["222"])[0] == "bad")

with _tf176.TemporaryDirectory() as _d178:   # 178. 기존 엔진 폴더 모양이 달라도 트리 파일을 찾는다
    os.makedirs(os.path.join(_d178, "engine", "judge"))
    _c178 = os.path.join(_d178, "engine", "judge", "decision_tree_init.cypher")
    open(_c178, "w").close()
    _f178 = [bool(x) and os.path.samefile(x, _c178) for x in (ap.find_cypher({}, _d178), ap.find_cypher({"built": {"cypher": _c178}}, None), ap.find_cypher({}, os.path.join(_d178, "engine")))]
check("178 트리 파일 찾기: <엔진 폴더>/engine/judge, 지난번 위치, <엔진 폴더>/judge", all(_f178), _f178)
_no176 = "applied" in ENG.run(CLEAN)
ENG.applied = _l176[0]
_yes176 = ENG.run(CLEAN).get("applied")
ENG.applied = ""
check("176 엔진: 적용 상태를 채우면 결과에 들어가고, 안 채우면 없다", _no176 is False and _yes176 == _l176[0], (_no176, _yes176))

# ---- 180. 신규 방식(숲 보기): 기존 판정 옆에서 따로 판정, 비용 장부, 창고 ----
from onboard_check import cost_book as cb180, forest as fr180, warehouse as wh180, report as rp180  # noqa: E402
os.environ.pop("ONBOARD_FOREST", None)
_cfg180 = fr180.load(os.path.join(HERE, "rules", "forest.json"))
_crit180 = fr180.criteria()
check("180 설정: 단계 넷이 모두 있고 기준 요약에 검수유형 아홉 개", set(_cfg180["stages"]) == set(fr180.STAGE_KEYS) and tuple(_crit180["types"]) == fr180.TYPES, (_cfg180 and list(_cfg180["stages"]), list(_crit180["types"])))
os.environ["ONBOARD_FOREST"] = "off"
check("180 설정: 환경 변수로 끄면 None", fr180.load() is None)
_P180 = {"id": "9001", "text": {"name": "가나 디퓨저 200ml"}, "legacy": {},
         "image_view": {"rows": [{"label": "상세 이미지 1번째", "text": "은은한 향기 가나 디퓨저\n직사광선을 피해 실온 보관", "read": True},
                                 {"label": "상세 이미지 2번째", "text": "", "read": False, "why": "이미지를 열지 못함"}],
                        "texts": [{"label": "고시정보 '품명'", "text": "디퓨저"}]},
         "doc_view": [{"no": 1, "name": "a.pdf", "label": "확약서", "kind": "화학물질첨부확약서", "read": True, "note": "", "fields": [["페이지", "일부만 들어옴"], ["제조·수입사", "다라화학"]]},
                      {"no": 2, "name": "b.pdf", "label": "확약서", "kind": "화학물질첨부확약서", "read": True, "note": "", "fields": [["직인", "도장 있음"], ["서류에 적힌 상품 번호", "9001"]]}]}
_src180 = fr180.sources_of(_P180)
_b180, _cut180 = fr180.bundle(_src180)
check("180 묶음: 자료마다 이름표, 서류는 종류와 파일 이름, 못 읽은 자료는 그렇게 적는다",
      "[상품명]" in _b180 and "[구비서류 2번 | 화학물질첨부확약서 · 확약서 · b.pdf]" in _b180 and "(읽지 못함: 이미지를 열지 못함)" in _b180 and not _cut180, _b180)
_seen180 = fr180.bundle(fr180.sources_of(dict(_P180, image_view={"rows": [{"label": "상세 이미지 1번째", "text": "뿌리는 세정제", "read": True, "seen": [["에어로졸 캔", "예"], ["위험 그림문자(GHS)", "인화성"]]}], "texts": []})))[0]
check("180 묶음: 이미지에서 글자 말고 그림으로 본 것(캔, 그림문자)도 넣는다", "(그림에서 본 것) 에어로졸 캔: 예 / 위험 그림문자(GHS): 인화성" in _seen180, _seen180)
_long180 = dict(_P180, image_view={"rows": [{"label": "상세 이미지 1번째", "text": "가" * 9000, "read": True}], "texts": []})
_bl180, _cl180 = fr180.bundle(fr180.sources_of(_long180), 3000)
check("180 묶음: 길면 이미지 글자 뒤를 줄이고 무엇을 줄였는지 알린다 (서류는 줄이지 않음)", _cl180 == ["상세 이미지 1번째"] and "자 줄임)" in _bl180 and "도장 있음" in _bl180, (_cl180, len(_bl180)))
check("180 품목표: 상품 글에 나온 단어가 걸린 줄만", fr180.item_rows({"dg": [{"group": "방향제류", "words": ["디퓨저", "향초"]}], "approve": [{"group": "수건", "words": ["수건"]}]}, "가나 디퓨저")
      == ["[위험물 검수 품목] 방향제류: 디퓨저"])


def _ans180(dg="APPROVE", quote="은은한  향기", target="yes", drop=()):
    t = [{"type": k, "target": "no", "verdict": "NA", "reason": "대상 아님"} for k in fr180.TYPES if k not in drop]
    for x in t:
        if x["type"] == "ALL":
            x.update(target="yes", verdict="APPROVE", reason="한글 설명 있음")
        if x["type"] == "DG":
            x.update(target=target, verdict=dg, reason="디퓨저. 확약서 두 파일을 한 통으로 보면 완전", ask="서류 보완", ref="기준 요약",
                     quotes=[{"src": "구비서류 2번", "text": quote}, {"src": "구비서류 2번", "text": "자료에 없는 문구"}],
                     checks=[{"item": "도장", "state": "ok", "note": "서류 2번"}])
    return json.dumps({"product": "실내용 디퓨저", "parts": [], "doc_sets": [{"kind": "화학물질첨부확약서", "files": [1, 2], "note": "합침"}], "types": t}, ensure_ascii=False)


_v180 = fr180.verify(json.loads(_ans180()), _src180, _crit180)
_dg180 = next(t for t in _v180["types"] if t["type"] == "DG")
check("180 검산: 근거 문구는 자료에 있는 것만 남기고, AI가 적은 자료가 틀리면 실제로 있는 자료로 바로잡는다",
      _v180["final"] == "APPROVE" and _dg180["quotes"] == [{"q": "은은한 향기", "where": "상세 이미지 1번째"}] and any("자료에 없어 뺌" in n for n in _v180["notes"]), (_dg180["quotes"], _v180["notes"]))
_v180b = fr180.verify(json.loads(_ans180("REJECT", "없는 말").replace('"state": "ok"', '"state": "unknown"')), _src180, _crit180)
check("180 검산: 근거가 자료에 없는 반려는 보류로 내린다", _v180b["final"] == "HOLD" and "근거 문구를 자료에서 확인하지 못함" in next(t for t in _v180b["types"] if t["type"] == "DG")["reason"], _v180b["notes"])
_v180c = fr180.verify(json.loads(_ans180("REJECT", "없는 말").replace('"state": "ok"', '"state": "bad"')), _src180, _crit180)
check("180 검산: 서류 점검에서 문제가 나온 반려는 문구가 없어도 반려 (서류가 없어서 반려하는 경우)", _v180c["final"] == "REJECT" and next(t for t in _v180c["types"] if t["type"] == "DG")["ask"] == "서류 보완")
check("180 검산: 대상 아님이라면서 반려면 보류, 답이 빠진 유형도 보류",
      fr180.verify(json.loads(_ans180("REJECT", target="no")), _src180, _crit180)["final"] == "HOLD" and fr180.verify(json.loads(_ans180(drop=("SC",))), _src180, _crit180)["final"] == "HOLD")
check("180 답 읽기: 코드 울타리나 앞뒤 말이 붙어도 읽고, JSON이 아니면 None", fr180.parse("```json\n{\"a\": 1}\n```") == {"a": 1} and fr180.parse("답: {\"a\": 2} 입니다") == {"a": 2} and fr180.parse("모르겠음") is None)


def _run180(ps, relook_ans=None, fresh=True, judge_ans=None, book=None, find=None):
    calls, it = [], iter(ps or [])
    os.environ.pop("ONBOARD_FOREST", None)
    cfg = fr180.load(os.path.join(HERE, "rules", "forest.json"))
    os.environ["ONBOARD_FOREST"] = "off"
    cfg["stages"]["judge"]["model"] = cfg["stages"]["relook"]["model"] = "m"

    def judge(p):
        calls.append(("judge", p))
        if judge_ans is Exception:
            raise RuntimeError("연결 안 됨")
        return judge_ans or _ans180(), 9000, 700, False, fresh

    def sure(text, q):
        if q == fr180.EXTRA_Q:  # 항목 밖 검사(수정 195)는 여기서는 늘 '아니오'
            return 0.1, 0, 0, False, False, ""
        calls.append(("sure", text))
        return next(it), 3000, 0, False, fresh, ""

    def relook(p, nos):
        calls.append(("relook", nos))
        return relook_ans or _ans180(), 12000, 700, False, fresh
    r = fr180.run(_P180, cfg, _crit180, judge, sure if ps is not None else None, find, relook, book, {"dg": [{"group": "방향제류", "words": ["디퓨저"]}]})
    return r, calls


_bk180 = cb180.Book({"m": [{"from": "2026-01-01", "in": 0.75, "out": 3.75}], "gemini-decision-2": [{"from": "2025-01-01", "in": 0.1}]}, 1400)
_r180, _c180 = _run180([0.92], book=_bk180)
check("180 흐름: 확신이 높으면 한 번에 끝 (판정 1번, 확신 1번)", _r180["final"] == "APPROVE" and _r180["route"] == fr180.SURE and [c[0] for c in _c180] == ["judge", "sure"] and not _r180["need_human"], (_r180["route"], [c[0] for c in _c180]))
check("180 흐름: AI에 준 글에 기준·품목표 줄·자료 묶음이 모두 들어간다", all(x in _c180[0][1] for x in ("■ DG 위험물", "[위험물 검수 품목] 방향제류: 디퓨저", "[구비서류 1번 |", "나눠 냈으면")), _c180[0][1][:300])
check("180 비용: 새로 부른 호출만 단계별로 적힌다", set(_r180["cost"]) == {"judge", "sure"} and abs(cb180.item_cost(_r180["cost"]) - (9000 * 0.75 + 700 * 3.75 + 3000 * 0.1) / 1e6) < 1e-9, _r180["cost"])
_r180b, _c180b = _run180([0.5, 0.9])
check("180 흐름: 확신이 낮으면 서류 원본으로 다시 보고, 다시 재서 높으면 확정", _r180b["route"] == fr180.AGAIN_SURE and [c[0] for c in _c180b] == ["judge", "sure", "relook", "sure"]
      and _c180b[2][1] == [1, 2] and _r180b["first"] == {"final": "APPROVE", "confidence": 0.5} and _r180b["confidence"] == 0.9, (_r180b["route"], [c[0] for c in _c180b]))
_r180c, _ = _run180([0.5, 0.6], relook_ans=_ans180("REJECT").replace('"state": "ok"', '"state": "bad"'))
check("180 흐름: 다시 봐도 애매하면 사람 확인으로 넘기고, 판정이 바뀐 것을 적는다", _r180c["route"] == fr180.HUMAN and _r180c["need_human"] and _r180c["final"] == "REJECT"
      and any("판정이 바뀜: 승인 → 반려" in n for n in _r180c["notes"]), (_r180c["route"], _r180c["notes"]))
_r180d, _c180d = _run180(None)
check("180 흐름: 판단 전용 AI가 꺼져 있으면 확신 없이 판정만", _r180d["final"] == "APPROVE" and _r180d["confidence"] is None and _r180d["route"].startswith(fr180.NO_SCORE) and len(_c180d) == 1)
_r180e, _ = _run180([0.9], judge_ans=Exception)
check("180 흐름: AI를 못 불러도 예외 없이 까닭만 남긴다", _r180e["final"] == "" and "연결 안 됨" in _r180e["error"])
_r180f, _ = _run180([0.9], judge_ans="죄송하지만 답할 수 없습니다")
check("180 흐름: 답이 JSON이 아니면 판정하지 못함으로", _r180f["final"] == "" and "형식" in _r180f["error"])
_bk180b = cb180.Book({"m": [{"from": "2026-01-01", "in": 1, "out": 1}]}, 1400)
_r180g, _ = _run180([0.9], fresh=False, book=_bk180b)
check("180 비용: 저장해 둔 답을 다시 쓰면 0원", _r180g["final"] == "APPROVE" and _r180g["cost"] == {} and _bk180b.total() == 0)
_f180 = lambda text, pid: ({"guide": [{"title": "p62 서류 세트", "text": "세트 중 하나", "score": 0.81}], "case": [{"id": "77", "text": "다른 디퓨저", "verdict": "REJECT", "reason": "직인 없음", "score": 0.7}]}, 400, False, True)
_r180h, _c180h = _run180([0.9], find=_f180)
check("180 참고자료: 찾은 가이드 구절과 지난 사례가 AI에 준 글과 결과에 들어간다",
      "〈p62 서류 세트〉" in _c180h[0][1] and "작업자: 반려 (직인 없음)" in _c180h[0][1] and len(_r180h["refs"]) == 2, _r180h["refs"])

# 비용 장부
with tempfile.TemporaryDirectory() as _d180:
    _lp180 = os.path.join(_d180, "f", "cost.json")
    _b1 = cb180.Book({"m": [{"from": "2026-01-01", "in": 1, "out": 2}, {"from": "2999-01-01", "in": 100, "out": 100}], "d": {"call": 0.001}}, 1000, _lp180)
    _it = {}
    _b1.add("judge", "m", 1_000_000, 500_000, item=_it)
    _b1.add("sure", "d", 10, 0, item=_it)
    _b1.add("find", "모르는모델", 10, 0, approx=True)
    _b1.items = 2
    _s1 = _b1.summary({"calls": 5, "in": 100, "out": 10, "usd": 0.5, "model": "m"})
    check("180 장부: 날짜에 맞는 단가로 계산, 부를 때마다 얼마인 모델, 단가 모르는 모델은 금액에서 빼고 알림",
          abs(cb180.item_cost(_it) - 2.001) < 1e-9 and abs(_s1["run"] - 2.501) < 1e-9 and ["참고자료 찾기", "모르는모델", 1, "단가 모름"] in _s1["rows"]
          and any("단가를 모르는" in n for n in _s1["notes"]) and any("어림" in n for n in _s1["notes"]), _s1)
    check("180 장부: 읽기 비용이 첫 줄, 합계·건당·누적을 원으로", _s1["rows"][0][:3] == ["읽기·기존 도구 질문", "m", 5] and _s1["text"]["run"] == "2,501원" and _s1["text"]["per_item"] == "1,250원" and _s1["text"]["all"] == "2,501원", _s1["text"])
    _s1b = _b1.summary({"calls": 7, "in": 100, "out": 10, "usd": 0.7, "model": "m"})
    check("180 장부: 읽기 비용은 늘어난 만큼만 더한다 (요약을 여러 번 내도 두 번 세지 않음)", abs(_s1b["run"] - 2.701) < 1e-9 and _s1b["rows"][0][2] == 7 and abs(_b1.summary({"calls": 7, "in": 100, "out": 10, "usd": 0.7})["run"] - 2.701) < 1e-9)
    _b2 = cb180.Book({"m": [{"from": "2026-01-01", "in": 1, "out": 2}]}, 1000, _lp180)
    _b2.add("judge", "m", 1_000_000, 0)
    _t2 = _b2.totals()
    check("180 장부: 누적은 파일에 쌓여 다음 실행에서도 이어진다", abs(_b2.total() - 1.0) < 1e-9 and abs(_t2["all"] - 3.701) < 1e-9 and abs(_t2["today"] - 3.701) < 1e-9, _t2)
    check("180 장부: 다른 날·다른 달은 따로", abs(_b2.totals("2099-01-01")["today"]) < 1e-9 and abs(_b2.totals("2099-01-01")["month"]) < 1e-9 and abs(_b2.totals("2099-01-01")["all"] - 3.701) < 1e-9)

    # 창고
    _wp180 = os.path.join(_d180, "w", "warehouse.json")
    _n180 = []

    def _emb180(text):
        _n180.append(text)
        return [1.0 if "디퓨저" in text else 0.0, 1.0 if "냉장" in text else 0.0, 0.1]
    _g180 = "# 가이드\n\n## p1 위험물\n디퓨저는 서류 세트\n\n## p2 냉장냉동\n냉장 보관은 등록불가\n"
    check("180 창고: 가이드를 제목으로 나눈다", [t for t, _ in wh180.split_guide(_g180, "g")] == ["p1 위험물", "p2 냉장냉동"], wh180.split_guide(_g180, "g"))
    check("180 창고: 제목이 없으면 쪽 나눔으로, 긴 글은 길이로", len(wh180.split_guide("가\f나\f다", "x")) == 3 and len(wh180.split_guide(("가" * 700 + "\n\n") * 8, "x")) >= 3)
    _fw1 = wh180.build([("g", _g180)], _emb180, _wp180, log=None)
    _fw2 = wh180.build([("g", _g180 + "\n## p3 꽃불류\n화약\n")], _emb180, _wp180, log=None)
    check("180 창고: 다시 만들 때 같은 구절은 임베딩을 다시 하지 않는다", _fw1 == (2, 2) and _fw2 == (1, 3), (_fw1, _fw2))
    wh180.add_cases([{"id": "9001", "text": "가나 디퓨저", "verdict": "APPROVE", "reason": ""}, {"id": "77", "text": "다라 디퓨저 세트", "verdict": "REJECT", "reason": "직인 없음"},
                     {"id": "78", "text": "판정 없는 것", "verdict": ""}], _emb180, _wp180)
    _hit180 = wh180.search([1.0, 0.0, 0.1], "guide", 1, path=_wp180)
    _case180 = wh180.search([1.0, 0.0, 0.1], "case", 5, skip_id="9001", path=_wp180)
    check("180 창고: 가까운 구절을 찾고, 지난 사례에서 자기 상품은 뺀다 (답을 보고 채점하지 않게)",
          _hit180[0]["title"] == "p1 위험물" and "vec" not in _hit180[0] and [c["id"] for c in _case180] == ["77"] and wh180.counts(_wp180) == {"guide": 3, "case": 2}, (_hit180, _case180))

# 결과표
_P180["legacy"]["forest"] = dict(_r180b, cost_usd=0.01, cost_text="14.0원")
_res180 = {"9001": {"id": "9001", "final": "REJECT", "checks": [{"check": "DG_ROOT", "name": "위험물 (DG)", "verdict": "REJECT", "findings": [{"verdict": "REJECT", "reason": "확약서 직인 없음", "action": "반려"}]}]},
           "9002": {"id": "9002", "final": "APPROVE", "checks": []}, "9003": {"id": "9003", "final": "APPROVE", "checks": []}}
_pr180 = {"9001": _P180, "9002": {"id": "9002", "text": {"name": "마바 수건"}, "legacy": {"forest": {"error": "연결 안 됨"}}}, "9003": {"id": "9003", "text": {"name": "사아 컵"}, "legacy": {}}}
_wk180 = rp180._workers({"9001": "APPROVE", "9002": "APPROVE", "9003": {"verdict": "REJECT", "내 판단": "작업자 틀림"}})
_fl180, _rw180 = rp180.build_rows(_res180, _pr180, _wk180)
_fr180 = rp180.forest_rows(_rw180)
_k180 = rp180.key_row(_fr180[0])
check("180 결과표: 신규 방식 줄은 기존 줄과 같은 칸에 판정·이유·근거만 신규 것으로",
      _k180["판정"] == "승인" and _k180["일치"] == "O" and _k180["확신"] == "0.90" and "한 통으로" in _k180["참고"] and "다시 봄 → 확실" in _k180["참고"]
      and any("은은한 향기" in str(q) for _, _, qs in _k180["이유와 근거"] for q in qs), _k180)
check("180 결과표: 신규 방식이 판정하지 못한 상품은 판정을 비우고 까닭을 적는다 (일치율에서 빠짐)",
      rp180.key_row(_fr180[1])["판정"] == "" and "연결 안 됨" in rp180.key_row(_fr180[1])["이유와 근거"][0][1] and _fr180[1]["일치"] == "")
_sm180 = rp180.forest_summary(_rw180, cost={"rows": [], "text": {}, "items": 0})
check("180 요약: 사람-신규, 사람-기존 일치율을 따로 내고 '내 판단'을 적은 상품은 뺀다", _sm180["new"] == (1, 1) and _sm180["old"] == (2, 1) and _sm180["held"] == 1 and _sm180["failed"] == 2 and _sm180["again"] == 1, _sm180)
check("180 결과표: 열 이름 — 신규 시트에만 '확신', 두 시트 모두 '내 판단'", rp180.key_fields(_fr180)[-2:] == ["확신", "내 판단"] and rp180.key_fields(_rw180)[-1] == "내 판단" and "확신" not in rp180.key_fields(_rw180))
check("180 결과표: 신규 방식 결과가 없으면 예전 그대로 (시트·열이 늘지 않음)", rp180.forest_rows(rp180.build_rows({"9003": _res180["9003"]}, {"9003": _pr180["9003"]}, {})[1]) == []
      and "신규 방식" not in rp180.build_rows({"9003": _res180["9003"]}, {"9003": _pr180["9003"]}, {})[0])
try:
    import openpyxl as _ox180
except ImportError:
    _ox180 = None
if _ox180:
    with tempfile.TemporaryDirectory() as _d180:
        cb180.current.update(book=_bk180, read=None, saved=None)
        _bk180.items = 1
        _wb180 = _ox180.load_workbook(rp180.write_results(os.path.join(_d180, "r.csv"), _res180, _pr180, _wk180)[1])
        _sum180 = [[v for v in row if v is not None] for row in _wb180["요약"].iter_rows(values_only=True)]
        check("221 엑셀: 탭은 사람-신규와 요약 둘뿐 (기존 도구 판정은 CSV에)", _wb180.sheetnames == ["사람-신규", "요약"], _wb180.sheetnames)
        check("208 엑셀 요약: 다음 수정을 정하는 데 쓰는 것만 — 사람-신규 일치율, 살필 것 한 줄, 확신 구간, 유형별 일치, 비용. 기존 일치율과 건수 표는 없다",
              not any(r and r[0] in ("사람 - 기존", "판정", "검수유형별 판정", "자주 나온 이유", "판정 (신규 · 기존 · 작업자)") for r in _sum180)
              and any(r and str(r[0]).startswith("자료를 다 읽지 못한 상품") for r in _sum180) and ["확신 구간별 일치"] in _sum180
              and ["유형별 일치 (신규 방식이 붙인 첫 유형 기준)"] in _sum180, _sum180)
        check("180 엑셀: 요약에 일치율과 AI 비용(단계별·이번 실행·누적)", ["사람 - 신규", 1, 1, "100%"] in _sum180
              and ["AI 비용"] in _sum180 and any(r and r[0] == "숲 보기 + 판정" for r in _sum180) and any(r and r[0] == "이번 실행 합계" for r in _sum180) and any(r and r[0] == "누적" for r in _sum180), _sum180[:14])
        check("180 엑셀: 사람-신규 첫 줄에 일치율", "신규 방식" in _wb180["사람-신규"]["A1"].value and "작업자와 일치 1/1" in _wb180["사람-신규"]["A1"].value, _wb180["사람-신규"]["A1"].value)
        os.environ["ONBOARD_EXCEL_TABS"] = "all"
        _wb221 = _ox180.load_workbook(rp180.write_results(os.path.join(_d180, "r3.csv"), _res180, _pr180, _wk180)[1])
        os.environ.pop("ONBOARD_EXCEL_TABS")
        check("221 엑셀: 설정을 바꾸면 예전처럼 사람-기존 탭도 나온다", _wb221.sheetnames[:3] == ["사람-신규", "사람-기존", "요약"]
              and "기존 도구" in _wb221["사람-기존"]["A1"].value, _wb221.sheetnames)
        _wb180b = _ox180.load_workbook(rp180.write_results(os.path.join(_d180, "r2.csv"), {"9003": _res180["9003"]}, {"9003": _pr180["9003"]}, None)[1])
        check("180 엑셀: 신규 방식을 안 돌렸으면 예전처럼 '검수결과' 시트 하나", _wb180b.sheetnames[0] == "검수결과" and "사람-신규" not in _wb180b.sheetnames, _wb180b.sheetnames)
        cb180.current.update(book=None, read=None, saved=None)

# 기존 도구에 붙이기: 판정은 그대로 두고 옆에 기록만
os.environ.pop("ONBOARD_FOREST", None)
with tempfile.TemporaryDirectory() as _d180:
    _new222 = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), os.path.join(_d180, "n"), allow_api=True)
    os.environ["ONBOARD_OLD_AI"] = "on"   # 기존 판정만 쓰는 AI 질문도 부르게 해야 두 쪽의 값이 같다 (수정 222)
    _lg180 = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), _d180, allow_api=True)
    os.environ.pop("ONBOARD_OLD_AI")
    _asked180 = []

    def _gen180(stage, prompt, files=()):
        _asked180.append((stage, len(files)))
        return _ans180(quote="방향제"), 5000, 400, False, True
    _lg180.forest_gen = _gen180
    _on180 = _lg180.product({"viid": "1"}, SPEC)
    _fo180 = _on180["legacy"].get("forest") or {}
    os.environ["ONBOARD_FOREST"] = "off"
    _off180 = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), os.path.join(_d180, "x"), allow_api=True).product({"viid": "1"}, SPEC)
    check("180 연결: 신규 방식이 같은 상품을 따로 판정해 기록한다", _fo180.get("final") in ("APPROVE", "HOLD", "REJECT", "DROP") and _asked180 and _asked180[0][0] == "judge" and "cost_text" in _fo180, _fo180)
    check("180 연결: 기존 판정에 쓰는 값은 신규 방식을 켜도 꺼도 같다 (기존 AI 질문을 켰을 때)", _on180["facts"] == _off180["facts"] and _on180["unknown"] == _off180["unknown"] and "forest" not in _off180["legacy"])
    _off222 = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), os.path.join(_d180, "y"), allow_api=True)
    check("222 기존 판정만 쓰는 AI 질문: 신규 방식을 쓰면 새로 부르지 않고, 신규 방식을 끄거나 설정으로 켜면 부른다",
          _new222.old_ai is False and _new222.ucache.ask is False and _lg180.old_ai is True and _off222.old_ai is True, (_new222.old_ai, _lg180.old_ai, _off222.old_ai))
    _n222 = []
    _new222.md_ask = lambda p: _n222.append(p) or "{}"
    check("222 기존 판정만 쓰는 AI 질문: 꺼져 있으면 품목·보관·단일 품목 물음이 AI를 부르지 않고 '못 물음'으로 돌아온다",
          _new222.single_item_ai("가나 세정제", "세정제", "글") is None and _new222.item_pick_ai("가나", "", ["방향제"], "글") is None
          and _new222.storage_scope_ai(["냉장 보관한 원료"], "") == [] and _new222.ucache._path and not _n222, _n222)
    _js222 = open(os.path.join(HERE, "onboard_check", "explain_view.js"), encoding="utf-8").read()
    check("222 화면: 신규 방식의 판정이 있으면 그것만 보여 준다 (기존 도구 단추와 판정 비교 칸이 없다)",
          "판정 비교" not in _js222 and '${b("old", "기존 도구")}' not in _js222 and 'this.onlyNew() ? "forest" : "old"' in _js222, "")
    _fc180 = _lg180.forest_cost()
    check("180 연결: 비용 요약에 이번 실행의 신규 방식 단계가 잡힌다", _fc180 and _fc180["items"] == 1 and any(r[0] == "숲 보기 + 판정" for r in _fc180["rows"]), _fc180)
    check("180 연결: 모델 칸을 비워 둬도 실제 모델 이름으로 단가를 찾는다 (단가 모름이 아님)", _lg180.forest_cfg["stages"]["judge"]["model"] and not _fo180["cost"]["judge"]["unknown"] and _fo180["cost_usd"] > 0, (_lg180.forest_cfg["stages"]["judge"], _fo180.get("cost")))
    cb180.current.update(book=None, read=None, saved=None)

# ---- 181. 코드 지문: 이 컴퓨터의 코드가 올린 것과 같은지 스스로 알린다 ----
with tempfile.TemporaryDirectory() as _d181:
    for _f, _t in (("onboard_check/a.py", "x = 1\n"), ("onboard_check/v.js", "let a;\n"), ("rules/r.json", "{}\n"), ("rules/forest.json", '{"on": true}\n'), ("onboard_check/메모.txt", "무시")):
        os.makedirs(os.path.dirname(os.path.join(_d181, _f)), exist_ok=True)
        with open(os.path.join(_d181, _f), "w", encoding="utf-8", newline="\n") as _h:
            _h.write(_t)
    _m181 = ap.write_manifest(_d181)
    check("181 지문: 판정에 쓰는 파일(.py, .js, rules의 .json)만 담는다", sorted(_m181["files"]) == ["onboard_check/a.py", "onboard_check/v.js", "rules/forest.json", "rules/r.json"], sorted(_m181["files"]))
    _s181 = ap.code_state(_d181)
    check("181 지문: 올린 그대로면 같음", _s181["same"] is True and _s181["sig"] == _m181["sig"] and "올린 것과 같음" in ap.line({"fix": 181, "code": _s181}), _s181)
    with open(os.path.join(_d181, "onboard_check/a.py"), "w", encoding="utf-8", newline="\r\n") as _h:
        _h.write("x = 1\n")
    check("181 지문: 줄바꿈만 다른 것(윈도우·맥)은 같은 것으로", ap.code_state(_d181)["same"] is True)
    with open(os.path.join(_d181, "rules/forest.json"), "w", encoding="utf-8") as _h:
        _h.write('{"on": false}\n')
    _s181b = ap.code_state(_d181)
    check("181 지문: 설정 파일을 바꾼 것은 '코드 다름'이 아니라 따로 알린다", _s181b["same"] is True and _s181b["settings"] == ["forest.json"] and "이 컴퓨터에서 바꾼 설정: forest.json" in ap.line({"fix": 181, "code": _s181b}), _s181b)
    with open(os.path.join(_d181, "onboard_check/a.py"), "w", encoding="utf-8") as _h:
        _h.write("x = 2\n")
    os.remove(os.path.join(_d181, "onboard_check/v.js"))
    open(os.path.join(_d181, "onboard_check/extra.py"), "w").close()
    _s181c = ap.code_state(_d181)
    check("181 지문: 내용이 바뀐 파일, 없어진 파일, 새로 생긴 파일을 이름으로 알린다",
          _s181c["same"] is False and _s181c["diff"] == ["a.py", "extra.py (새 파일)", "v.js (없음)"] and "코드 다름 (올린 것과 다른 파일: a.py, extra.py (새 파일), v.js (없음))" in ap.line({"fix": 181, "code": _s181c}), _s181c)
    os.remove(os.path.join(_d181, "code_manifest.json"))
    check("181 지문: 지문 파일이 없으면 같다·다르다를 말하지 않는다", ap.code_state(_d181)["same"] is None and "비교할 지문 파일 없음" in ap.line({"fix": 181, "code": ap.code_state(_d181)}))
_here181 = ap.code_state()
check("181 지문: 이 폴더의 코드가 지문 파일(code_manifest.json)과 같다 — 다르면 코드가 올린 것과 달라진 것 (올리는 쪽이면 manifest를 다시 만들 것)",
      _here181["same"] is True, _here181["diff"])

# ---- 183. 서류를 받다가 실패하면(인증 만료 등) 연결을 새로 만들어 한 번만 다시 받는다 ----
class _Body183:
    def read(self):
        return b"%PDF-1.4 x"
class _Cli183:
    def __init__(self, ok):
        self.ok, self.n = ok, 0
    def get_object(self, **kw):
        self.n += 1
        if not self.ok:
            raise RuntimeError("ExpiredToken")
        return {"Body": _Body183()}
class _Docp183:   # 새로 만들기 인자가 없는 엔진: 쥐고 있던 연결을 비우면 새로 만든다
    def __init__(self):
        self._s3_client, self.made = _Cli183(False), 0
    def _get_s3_client(self):
        if self._s3_client is None:
            self.made += 1
            self._s3_client = _Cli183(True)
        return self._s3_client
class _Docp183f:  # 새로 만들기 인자를 받는 엔진
    def __init__(self):
        self.forced = 0
    def _get_s3_client(self, force=False):
        self.forced += bool(force)
        return _Cli183(bool(force))
class _Docp183x:  # 다시 해도 실패
    def _get_s3_client(self, force=False):
        return _Cli183(False)
def _leg183(docp):
    o = lb.Legacy.__new__(lb.Legacy)
    o.docp, o.config = docp, type("C", (), {"S3_BUCKET": "b", "S3_PREFIX": ""})()
    return o
_d183, _d183f = _Docp183(), _Docp183f()
check("183 서류 받기: 실패하면 연결을 새로 만들어 다시 받는다 (연결을 비우는 엔진)", _leg183(_d183)._doc_bytes("a.pdf") == (b"%PDF-1.4 x", "application/pdf") and _d183.made == 1)
check("183 서류 받기: 엔진이 새로 만들기 인자를 받으면 그것을 쓴다", _leg183(_d183f)._doc_bytes("a.pdf")[0] == b"%PDF-1.4 x" and _d183f.forced == 1)
try:
    _leg183(_Docp183x())._doc_bytes("a.pdf"); _e183 = ""
except Exception as e:
    _e183 = str(e)
check("183 서류 받기: 다시 해도 실패하면 한 번만 하고 실패를 그대로 알린다", _e183 == "ExpiredToken", _e183)

# ---- 184. 일괄 화면의 표: 상품이 하나 끝날 때마다 한 줄, 지금까지의 일치율 ----
from onboard_check import batch_view as bv184
def _f184(final, conf=0.9, human=False):
    return {"final": final, "confidence": conf, "route": "사람 확인" if human else "확실", "need_human": human,
            "types": [{"type": "DG", "name": "위험물", "verdict": final, "reason": "신규 이유", "quotes": [], "checks": [], "ask": "", "ref": ""}]}
def _r184(pid, final, why=""):
    return {"id": pid, "final": final, "checks": [], "explain": {"verdict": final, "items": [{"type": "위험물 (DG)", "check": "DG_ROOT", "verdict": final, "reason": why, "quotes": [], "detail": []}] if why else [], "passed": []}}
def _p184(pid, name, f=None):
    return {"id": pid, "text": {"name": name}, "legacy": {"forest": f} if f else {}}
_b184 = bv184.Board(total=5, workers={"1": "APPROVE", "2": {"verdict": "REJECT", "reason": "서류 요청"}, "3": {"verdict": "REJECT", "내 판단": "보류"}, "9": "DROP"})
_s0 = _b184.state(phase="상품 파악 중")
check("184 진행판: 아직 끝난 것이 없으면 줄도 일치율도 비어 있다", _s0["done"] == 0 and _s0["total"] == 5 and _s0["rows"] == [] and _s0["rate_new"] == [0, 0] and _s0["phase"] == "상품 파악 중" and _s0["running"] is True, _s0)
_w1 = _b184.add("1", _r184("1", "REJECT", "직인 없음"), _p184("1", "가나 디퓨저", _f184("APPROVE")))
check("184 한 줄: 작업자·기존·신규 판정과 일치 여부, 확신, 짧은 근거가 들어 있다",
      (_w1["no"], _w1["worker_ko"], _w1["old_ko"], _w1["old_match"], _w1["new_ko"], _w1["new_match"], _w1["conf"]) == (1, "승인", "반려", "X", "승인", "O", "0.90")
      and _w1["old_why"] == "위험물 (DG): 직인 없음" and "신규 이유" in _w1["new_why"], _w1)
_s1 = _b184.state()
_b184.add("2", _r184("2", "REJECT", "서류 없음"), _p184("2", "다라 세정제", _f184("HOLD", 0.5, True)))
_b184.add("3", _r184("3", "REJECT", "서류 없음"), _p184("3", "마바 페인트", _f184("REJECT")))
_b184.fail("9", "사아 방향제", "상품 정보를 가져오지 못함")
_b184.add("5", _r184("5", "APPROVE"), _p184("5", "자차 수건"))
_s2 = _b184.state(running=False)
check("184 진행판: 먼저 내준 상태에는 나중에 쌓인 줄이 섞이지 않는다", len(_s1["rows"]) == 1 and len(_s2["rows"]) == 5)
check("184 일치율: 엑셀 요약과 같은 법으로 센다 ('내 판단'을 적은 상품과 판정이 없는 상품은 뺀다)",
      _s2["rate_new"] == [1, 2] and _s2["rate_old"] == [1, 2] and _s2["held"] == 1 and _s2["rows"][2]["new_match"] == _s2["rows"][2]["old_match"] == bv184.SKIP, (_s2["rate_new"], _s2["rate_old"], _s2["held"]))
check("184 진행판: 실패한 상품도 한 줄로 남고 오류로 센다. 작업자 판정이 없는 상품은 일치 칸이 빈다",
      _s2["errors"] == 1 and _s2["rows"][3]["error"] == "상품 정보를 가져오지 못함" and _s2["rows"][3]["worker_ko"] == "등록불가" and _s2["rows"][4]["old_match"] == "" and _s2["rows"][4]["has_new"] is False
      and _s2["rows"][4]["old_why"] == "검수유형에 해당하지 않음" and _s2["humans"] == 1 and _s2["has_new"] and _s2["has_worker"] and _s2["running"] is False, _s2["rows"][3:])
check("184 진행판: 화면에 그대로 보낼 수 있는 값이다 (글자·숫자만)", json.loads(json.dumps(_s2, ensure_ascii=False))["done"] == 5)
check("184 화면 부품: <ob-batch>를 정의하고, 상품 번호를 누르면 알리는 이벤트를 낸다", 'customElements.define("ob-batch"' in bv184.view_js() and '"ob-open"' in bv184.view_js())

# ---- 185. 확신 재기: 자료 앞부분이 아니라 판정에 쓰인 자료와 기준을 준다 ----
_src185 = fr180.sources_of({"text": {"name": "가나 세정제 2L"},
    "image_view": {"rows": [{"label": f"상세 이미지 {i}번째", "text": "광고 문구 " * 700, "read": True} for i in range(1, 6)], "texts": [{"label": "고시정보 '품명'", "text": "세정제"}]},
    "doc_view": [{"no": 1, "name": "a.pdf", "label": "확약서", "kind": "화학물질첨부확약서", "read": True, "note": "", "fields": [["직인", "도장 있음"], ["제조사", "다라화학"]]}]})
_res185 = {"product": "세정제", "final": "APPROVE", "doc_sets": [{"kind": "화학물질첨부확약서", "files": [1], "note": "한 통으로 완전"}],
           "types": [{"type": "DG", "name": "위험물", "verdict": "APPROVE", "reason": "확약서와 라벨 세트 충족", "quotes": [{"q": "광고 문구", "where": "상세 이미지 4번째"}],
                      "checks": [{"item": "도장", "state": "ok", "note": "서류 1번"}]},
                     {"type": "CF", "name": "냉장냉동", "verdict": "NA", "reason": "대상 아님", "quotes": [], "checks": []}]}
_t185 = fr180.sure_text(_res185, _src185, fr180.criteria(), 9000)
check("185 확신 재기: 묶음 맨 뒤에 있는 서류도 판정에 쓰였으면 들어간다 (앞부분만 주면 잘리던 것)", "[구비서류 1번" in _t185 and "직인: 도장 있음" in _t185 and len(_t185) <= 9000, len(_t185))
check("185 확신 재기: 근거가 나온 자료가 다른 이미지보다 먼저 온다", 0 < _t185.find("[상세 이미지 4번째]") < (_t185.find("[상세 이미지 1번째]") if "[상세 이미지 1번째]" in _t185 else 10**9))
check("185 확신 재기: 그 유형의 기준, 서류 점검표, 대상 아닌 유형과 그 대상 기준이 들어간다",
      "판정 기준:" in _t185 and "- 위험물" in _t185 and "점검 도장: 맞음 (서류 1번)" in _t185 and "대상이 아니라고 본 유형: 냉장냉동" in _t185 and "- 냉장냉동 대상:" in _t185 and "서류 묶음(화학물질첨부확약서): 한 통으로 완전" in _t185, _t185[:700])
check("185 확신 재기: 질문이 '놓친 것이 있으면 아니오'를 묻지 않는다 (자료 일부만 받으므로)", "놓쳤으면" not in fr180.SURE_Q and "기준" in fr180.SURE_Q)
check("185 설정: 확신을 잴 때 보내는 글자 수를 설정에서 바꿀 수 있다", json.load(open(os.path.join(HERE, "rules", "forest.json"), encoding="utf-8"))["stages"]["sure"].get("max_text") == 16000)

# ---- 187. 단계표: 사용자가 물었던 사례를 답대로 걸으면 기대한 판정이 나온다 ----
from onboard_check import forest_steps as fs187
check("187 단계표: 없는 단계로 가는 길, 어디서도 오지 않는 단계가 없다", fs187.problems() == [], fs187.problems())
_cases187 = json.load(open(os.path.join(HERE, "tests", "forest_cases.json"), encoding="utf-8"))["cases"]
_bad187 = []
for _c in _cases187:
    _w = fs187.walk(_c["type"], _c["answers"])
    if _w["verdict"] != _c["verdict"] or _w["error"] or set(_c["answers"]) - {s for s, _ in _w["path"]}:
        _bad187.append((_c["id"], _c["what"], _w["verdict"], _w["error"]))
check("187 단계표: 시험 문제 %d개를 답대로 걸으면 전부 기대한 판정이 나오고, 쓰지 않은 답이 없다" % len(_cases187), len(_cases187) >= 50 and not _bad187, _bad187[:5])
check("187 단계표: 답이 빠지면 판정하지 않고 어느 단계인지 알린다", fs187.walk("DG", {"D1": "no"})["verdict"] == "HOLD" and "D2" in fs187.walk("DG", {"D1": "no"})["error"])
check("187 단계표: 판정에 요청할 것이 같이 나온다", fs187.walk("CF", {"C0": "yes", "F1": "no", "F1d": "no"})["ask"] == "보관방법 확인 서류 요청")
check("187 단계표: 한 세트가 부족하면 다른 세트로 넘어가 본다",
      fs187.path_text(fs187.walk("DG", {"D1": "no", "D2": "no", "D3": "yes", "D4": "yes", "D5": "no", "D6": "MSDS", "D9": "yes", "D10": "no", "D14": "확약서", "D13": "no", "D13b": "yes"})["path"]).endswith("D14 확약서 → D13 아니오 → D13b 예"))
check("187 단계표: 여러 판정 중 무거운 것이 최종", fs187.heaviest(["APPROVE", "REJECT", "NA"]) == "REJECT" and fs187.heaviest(["REJECT", "DROP"]) == "DROP" and fs187.heaviest([]) == "NA")

# ---- 수정 188: 공유용 요약 (결과 엑셀 → 이름 없는 숫자 요약) ----
from onboard_check import share as sh188  # noqa: E402
try:
    import openpyxl as _ox188  # noqa: F401
except ImportError:
    _ox188 = None
if _ox188:
    def _mk188(spec, path):
        res, pr, wk = {}, {}, {}
        for i, (name, legacy, new, tname, reason, conf, worker) in enumerate(spec):
            pid = str(96500000100 + i * 37)
            res[pid] = {"id": pid, "final": legacy, "checks": []}
            types = [{"type": "X", "name": tname, "target": "yes", "verdict": new, "reason": reason, "quotes": [], "checks": [], "ask": "", "human": ""}] if tname else []
            pr[pid] = {"id": pid, "text": {"name": name}, "legacy": {"forest": {"final": new, "types": types, "notes": [], "refs": [], "confidence": conf, "route": "사람 확인", "need_human": True, "cost": {}}}}
            wk[pid] = worker
        rp180.write_results(path, res, pr, wk)
    _sp188 = [("가나상사 디퓨저", "REJECT", "REJECT", "위험물", "확약서가 나뉘어 있고 작성일자가 미래", .38, "APPROVE"), ("다라 찜질기", "APPROVE", "APPROVE", "오인광고", "소명 문구 있음", .44, "APPROVE"),
              ("마바 수건", "HOLD", "APPROVE", "", "", .85, "APPROVE"), ("사아 마스크팩", "APPROVE", "DROP", "냉장냉동", "라벨에 건냉암소만 있음", .40, {"verdict": "APPROVE", "reason": "사아 업체 문의함"})]
    with tempfile.TemporaryDirectory() as _d188:
        _mk188(_sp188, os.path.join(_d188, "now.xlsx"))
        _mk188([_sp188[0], ("다라 찜질기", "APPROVE", "REJECT", "오인광고", "효능 문구", .38, "APPROVE"), _sp188[2], ("사아 마스크팩", "APPROVE", "APPROVE", "냉장냉동", "0~30도", .45, "APPROVE")], os.path.join(_d188, "old.xlsx"))
        _t188 = "\n".join(sh188.summary(os.path.join(_d188, "now.xlsx"), os.path.join(_d188, "old.xlsx"), "abc123"))
    check("188 공유용 요약: 일치율·불일치 방향·확신·지문이 나온다", all(x in _t188 for x in ("코드 지문 abc123", "2/4 (50%)", "사람-신규 불일치 2건", "0.8 이상 1건")) and
          any("냉장냉동" in ln and "등록불가" in ln and "승인" in ln and ln.rstrip().endswith("1") for ln in _t188.split("\n")), _t188)
    check("188 공유용 요약: 상품명·업체명·작업자 사유 같은 글자 칸은 나오지 않는다", not any(x in _t188 for x in ("가나상사", "디퓨저", "찜질기", "마스크팩", "문의함", "작성일자가 미래")) and "…0100" in _t188, _t188)
    check("188 공유용 요약: 정해 둔 낱말만 센다", "확약서 1" in _t188 and "건냉암소 1" in _t188 and "작성일 1" in _t188, _t188)
    check("188 공유용 요약: 지난 결과와 견줘 고쳐진 것과 새로 틀어진 것을 센다", "불일치 → 일치 1건: …0137 오인광고" in _t188 and "일치 → 불일치 1건: …0211 냉장냉동 (등록불가/승인)" in _t188, _t188)

# ---- 수정 189: 일괄 진행 표에 가로 스크롤이 생기지 않게 ----
_js189 = bv184.view_js()
check("189 진행 표: 칸 너비를 정해 두고 가로로 넘치지 않게 한다", "table-layout:fixed" in _js189 and "overflow-x:hidden" in _js189 and "min-width:260px" not in _js189, "")
check("189 진행 표: 좁으면 근거를 아랫줄로 내린다", "OBB_NARROW" in _js189 and 'class="sub"' in _js189 and "ResizeObserver" in _js189, "")

# ---- 수정 193: 구성품·증정품마다 본다 ----
_a193 = json.loads(_ans180())
_a193["parts"] = ["디퓨저", "향초"]
next(t for t in _a193["types"] if t["type"] == "DG")["by_part"] = [{"part": "디퓨저", "verdict": "APPROVE", "why": "확약서 있음"}, {"part": "향초", "verdict": "REJECT", "why": "서류 없음"}]
_v193 = fr180.verify(_a193, _src180, _crit180)
_d193 = next(t for t in _v193["types"] if t["type"] == "DG")
check("193 구성품: 구성품 판정이 더 무거우면 그쪽을 따르고 어느 구성품인지 이유에 적는다", _d193["verdict"] in ("REJECT", "HOLD") and "향초" in _d193["reason"] and any("향초" in n for n in _v193["notes"]) and len(_d193["by_part"]) == 2, (_d193["verdict"], _d193["reason"], _v193["notes"]))
next(t for t in _a193["types"] if t["type"] == "DG")["by_part"] = [{"part": "디퓨저", "verdict": "APPROVE", "why": "확약서 있음"}]
_v193b = fr180.verify(_a193, _src180, _crit180)
check("193 구성품: 구성품이 여럿인데 일부만 보았으면 알린다", any("구성품 2개 가운데 1개만" in n for n in _v193b["notes"]), _v193b["notes"])
check("193 구성품: 구성품이 하나뿐이면 예전과 같다", not any("구성품" in n for n in _v180["notes"]) and _dg180.get("by_part") == [], _v180["notes"])
check("193 구성품: 기준과 질문 글에 구성품마다 보라는 말이 있고, 단계표의 모든 유형이 구성품마다 답한다",
      any("구성품을 하나씩 본다" in x for x in _crit180["common"]) and "by_part" in fr180.PROMPT and all(t.get("per_part") for k, t in fs187.table()["types"].items() if k != "ALL"), "")

# ---- 수정 194~196: 오늘 날짜, 합친 통, 볼 것 목록, 항목 밖 검사, 재시도 ----
_p194 = fr180.prompt_of(_crit180, "[상품명]\n가나", "", "2026-12-23")
check("194 질문 글: 오늘 날짜와 '작성일자는 보지 않는다'가 들어가고, 서류에서 볼 것은 '이것만 본다'로 적힌다",
      "오늘 날짜: 2026-12-23" in _p194 and "작성일자는 보지 않습니다" in _p194 and "서류에서 볼 것 (이것만 본다)" in _p194
      and "오늘 날짜" not in fr180.prompt_of(_crit180, "x"), "")
check("194 기준: 작성일자·나눠 낸 것·서식은 사유가 아니라고 적혀 있고, '서류 전체가 다 들어왔는가'는 없다",
      any("작성일자" in x and "반려 사유가 아니다" in x for x in _crit180["common"]) and not any("서류 전체가 다 들어왔는가" in x for x in _crit180["types"]["DG"]["docs"]), "")
_s194 = fr180.sources_of({"text": {"name": "가나"}, "doc_view": [{"no": 1, "kind": "화학물질첨부확약서", "read": True, "note": "",
        "fields": [["서류 글자", "확약합니다 is_complete: false, 상호 가나"], ["페이지", "일부 쪽만 있음"], ["직인", "없음"]]}]})
_t194 = _s194[-1]["text"]
check("194 합친 통: 파일 하나만 보고 붙인 '일부 쪽만 있음'·미완성 꼬리표는 판정 자료에 넣지 않는다 (직인 같은 다른 항목은 그대로)",
      "is_complete" not in _t194 and "일부 쪽만" not in _t194 and "확약합니다" in _t194 and "상호 가나" in _t194 and "직인: 없음" in _t194, _t194)
check("194 글 정리: 판정 코드와 기준의 지시문이 이유·참고에 그대로 나오지 않는다",
      fr180.plain("서류가 없어 REJECT(무엇이 빠졌는지 적는다) 처리") == "서류가 없어 반려 처리" and fr180.plain("DROP") == "등록불가", fr180.plain("서류가 없어 REJECT(무엇이 빠졌는지 적는다) 처리"))
check("195 항목 밖: 반려 이유에 작성일자·분할이 있으면 잡고, 도장이 없다는 이유나 승인은 잡지 않는다",
      fr180.off_list({"verdict": "REJECT", "reason": "앞뒤 페이지로 분할되어 있고 작성일자가 미래 일자임", "checks": []})
      and not fr180.off_list({"verdict": "REJECT", "reason": "확약서에 도장이 없음", "checks": []})
      and not fr180.off_list({"verdict": "APPROVE", "reason": "작성일자와 무관하게 적합", "checks": []}), "")


def _run195(first, second, extra_p):
    """first·second: 첫 판정과 다시 본 판정의 DG 답. extra_p: '기준에 없는 것을 사유로 삼았는가'의 예일 확률."""
    asked = {"relook": 0, "extra": 0, "prompt": ""}
    judge = lambda p: (first, 10, 5, False, True)

    def sure(text, q):
        if q == fr180.EXTRA_Q:
            asked["extra"] += 1
            return extra_p, 5, 0, False, True, ""
        return 0.9, 5, 0, False, True, ""

    def relook(p, nos):
        asked["relook"] += 1
        asked["prompt"] = p
        return second, 10, 5, False, True
    os.environ.pop("ONBOARD_FOREST", None)
    cfg = fr180.load(os.path.join(HERE, "rules", "forest.json"))
    os.environ["ONBOARD_FOREST"] = "off"
    cfg["stages"]["find"]["on"] = False
    return fr180.run(_P180, cfg, _crit180, judge, sure, None, relook, None, None, today="2026-12-23"), asked


_bad195 = json.loads(_ans180(dg="REJECT"))
next(t for t in _bad195["types"] if t["type"] == "DG")["reason"] = "확약서가 앞뒤로 분할되어 있고 작성일자가 미래 일자임"
_r195, _a195 = _run195(json.dumps(_bad195, ensure_ascii=False), _ans180(), 0.1)
check("195 항목 밖: 확신이 높아도 기준 밖의 사유로 반려했으면 '기준에 적힌 항목만'으로 다시 보고, 다시 본 판정을 따른다",
      _a195["relook"] == 1 and "적힌 항목만으로 다시 판단" in _a195["prompt"] and _r195["final"] == "APPROVE" and _r195["route"] == fr180.AGAIN_SURE
      and any("기준에 없는 것을 사유로 삼음" in n for n in _r195["notes"]), (_r195.get("final"), _r195.get("route"), _r195.get("notes"), _r195.get("error")))
_r195b, _a195b = _run195(json.dumps(_bad195, ensure_ascii=False), json.dumps(_bad195, ensure_ascii=False), 0.1)
check("195 항목 밖: 다시 보아도 기준 밖의 사유면 사람 확인으로 보낸다", _r195b["route"] == fr180.HUMAN and _r195b["need_human"], (_r195b.get("route"), _r195b.get("notes")))
_r195c, _a195c = _run195(_ans180(dg="REJECT"), _ans180(), 0.9)
check("195 항목 밖: 글자로 안 잡혀도 판단 전용 AI가 '기준 밖'이라고 하면 다시 본다", _a195c["extra"] >= 1 and _a195c["relook"] == 1, (_a195c, _r195c.get("notes")))
_r195d, _a195d = _run195(_ans180(dg="REJECT"), _ans180(), 0.1)
check("195 항목 밖: 기준대로 반려했고 확신이 높으면 다시 보지 않는다. 승인이면 묻지도 않는다",
      _a195d["relook"] == 0 and _r195d["route"] == fr180.SURE and _run195(_ans180(), _ans180(), 0.9)[1]["extra"] == 0, (_a195d, _r195d.get("route")))
_n196 = {"n": 0}


def _flaky196():
    _n196["n"] += 1
    if _n196["n"] < 3:
        raise OSError("[Errno 54] Connection reset by peer")
    return "ok"


def _bad196():
    _n196["n"] += 1
    raise ValueError("형식 오류")


_ok196 = lb.net_retry(_flaky196, sleep=lambda s: None)
_n196b = _n196["n"]
_n196["n"] = 0
try:
    lb.net_retry(_bad196, sleep=lambda s: None)
    _e196 = False
except ValueError:
    _e196 = _n196["n"] == 1
check("196 재시도: 연결이 끊긴 오류는 쉬었다가 다시 부르고(세 번까지), 다른 오류는 바로 올린다", _ok196 == "ok" and _n196b == 3 and _e196, (_ok196, _n196b, _e196))

check("197 기준: 보관방법이 고시정보에만 있으면 확인된 것으로 치지 않는다 (냉장·냉동은 고시에 있어도 그대로 본다)",
      any("고시정보에만" in x and "확인된 것으로 치지 않는다" in x and "냉장·냉동 보관이 적혀 있으면" in x for x in _crit180["types"]["CF"]["verdict"]), "")

_s198 = fr180.sources_of({"text": {"name": "가나 손목보호대"}, "image_view": {"texts": [{"label": "검색 태그", "text": "손목보호대 의료용손목보호대"}], "rows": []}})
check("198 검색 태그: 신규 방식의 자료에 '검색 태그'로 들어가고, 오인광고·의료기기·위험물·고압가스·꽃불류 기준은 보라고 하고 냉장냉동·제재국가 기준은 근거로 쓰지 말라고 한다",
      any(x["src"] == "검색 태그" and "의료용" in x["text"] for x in _s198)
      and all(any("검색 태그" in v for v in _crit180["types"][k]["verdict"]) for k in ("ML", "MD", "DG", "HPG", "TF", "CF", "SC"))
      and any("보관 지시가 아니다" in v for v in _crit180["types"]["CF"]["verdict"]) and any("원산지 근거가 아니다" in v for v in _crit180["types"]["SC"]["verdict"]), "")

check("199 기준: 향을 입혀 쓰는 소품은 향이 들었는지로 판단하고, 알 수 없으면 서류 요청",
      any("향을 입혀 쓰는 소품" in x and "알 수 없으면 REJECT" in x for x in _crit180["types"]["DG"]["verdict"]), "")
_c200 = os.path.join(tempfile.mkdtemp(), "m.json")
io.open(_c200, "w", encoding="utf-8").write('{"d2_compare": "on"}')
check("200 끄기: AI 전체 점검과 디시전2 비교는 설정에서 꺼져 있고, 설정이 없거나 on이면 비교는 켜진다 (신규 방식의 확신 재기와는 따로)",
      air.mode() == "off" and air.d2_compare_on() is False and air.d2_compare_on(_c200) is True and air.d2_compare_on(_c200 + ".none") is True
      and "air.d2_compare_on()" in io.open(os.path.join(HERE, "onboard_check", "legacy_bridge.py"), encoding="utf-8").read(), (air.mode(), air.d2_compare_on()))

# ---- 수정 202~203 ----
_fc202 = json.load(io.open(os.path.join(HERE, "rules", "forest.json"), encoding="utf-8"))["stages"]
check("202 모델: 읽기와 기존 도구 질문은 2.5 Flash, 숲 보기 판정과 다시 보기는 3.8 Flash, 두 모델 모두 단가가 있다",
      am.load()["model"] == "gemini-2.5-flash" and _fc202["judge"]["model"] == _fc202["relook"]["model"] == "gemini-3.8-flash"
      and all(am.load()["prices"].get(m) for m in ("gemini-2.5-flash", "gemini-3.8-flash")), "")
_v203 = {t: " ".join(_crit180["types"][t]["verdict"]) for t in ("CF", "SC", "HPG", "DG")}
check("203 기준: 의료기기도 비식품 온도 규칙 / 고시정보에만 있는 원산지는 인정 안 함 / 토치는 가스가 실제로 들었는지 / 파라핀 없는 초는 대상 아님",
      "의료기기도 비식품과 똑같이" in _v203["CF"] and "원산지가 고시정보에만 적혀 있으면 확인된 것으로 치지 않는다" in _v203["SC"] and "고시의 원산지" not in _v203["SC"]
      and "가스가 실제로 들어 있는지로" in _v203["HPG"] and "파라핀이 들어 있지 않은 초" in _v203["DG"], "")

_cf204 = " ".join(_crit180["types"]["CF"]["verdict"])
check("204 기준: 가스 여부를 모르는 기구는 증빙 요청 / 식품 보관방법은 서류에 적혀 있고 맞으면 승인, 서류에 냉장·냉동이면 등록불가, 건강기능식품은 신고증 / 한쪽만 적힌 온도",
      "알 수 없으면 REJECT(가스가 들어 있는지" in " ".join(_crit180["types"]["HPG"]["verdict"]) and "서류에 보관방법이 적혀 있고" in _cf204
      and "품목제조신고증의 ‘보존 및 유통기준’ 칸" in _cf204 and "등록불가 보관방법이면 DROP" in _cf204 and "'10℃ 이상에서 보관'은 0~10℃가 빠져 DROP" in _cf204, "")

check("205 기준: 공문 세 가지(발행 주체, 문구, 번호 일치) / 원산지 확인 품목에 꽃차·잎차·허브차, 허브, 향신료(식품일 때만)",
      "① 발행 주체가 제조사" in " ".join(_crit180["types"]["CF"]["verdict"]) and "품목제조보고서 없음" in " ".join(_crit180["types"]["CF"]["verdict"])
      and "꽃차·잎차·허브차, 허브, 향신료" in " ".join(_crit180["types"]["SC"]["verdict"]) and "먹는 식품일 때만" in " ".join(_crit180["types"]["SC"]["verdict"]), "")
check("207 기준: 아르지닌은 아르기닌과 같은 원료로 본다", "'아르지닌', 'L 아르지닌', 'L-아르기닌'은 모두 아르기닌" in " ".join(_crit180["types"]["SC"]["verdict"]), "")
# 206. 서류 내용 지문: 내용이 같은 파일을 다른 경로로 내면 다시 읽지 않는다
class _Docp206:
    def __init__(self):
        self.calls = []
    def _auto_parse_one(self, path, label):
        self.calls.append(path)
        return {"label": label, "path": path, "parse": {"summary": "ok"}}
_lg206 = lb.Legacy.__new__(lb.Legacy)
_lg206.docp, _lg206.allow_api, _lg206._doc_why = _Docp206(), True, {}
_lg206.doc_fp_dir, _lg206.detail_dir, _lg206.doc_retry_dir = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
_files206 = {"a/1.pdf": b"SAME", "b/2.pdf": b"SAME", "c/3.pdf": b"OTHER"}
_got206 = []
def _bytes206(p):
    _got206.append(p)
    if p not in _files206:
        raise RuntimeError("없음")
    return _files206[p], "application/pdf"
_lg206._doc_bytes = _bytes206
_lg206._doc_fp_wrap()
_k206 = [_lg206.doc_key(p) for p in ("a/1.pdf", "b/2.pdf", "c/3.pdf", "b/2.pdf", "x/9.pdf")]
_r206 = _lg206.docp._auto_parse_one("b/2.pdf", "확약서")
_lg206b = lb.Legacy.__new__(lb.Legacy)   # 새로 켠 뒤에도 적어 둔 지문을 쓴다
_lg206b.allow_api, _lg206b.doc_fp_dir, _lg206b._doc_bytes = True, _lg206.doc_fp_dir, (lambda p: (_ for _ in ()).throw(RuntimeError("받지 않아야 함")))
check("206 서류 지문: 내용이 같은 파일은 처음 본 경로의 저장본을 쓰고, 경로는 이 상품 것으로 돌려주며, 한 번 본 경로는 다시 받지 않는다",
      _k206 == ["a/1.pdf", "a/1.pdf", "c/3.pdf", "a/1.pdf", "x/9.pdf"] and _got206.count("b/2.pdf") == 1
      and _lg206.docp.calls == ["a/1.pdf"] and _r206 == {"label": "확약서", "path": "b/2.pdf", "parse": {"summary": "ok"}}
      and _lg206b.doc_key("b/2.pdf") == "a/1.pdf" and getattr(_lg206, "doc_fp_hits", 0) == 1, (_k206, _got206, _r206))
check("206 서류 지문: 파일을 못 받거나 설정이 없으면 예전처럼 받은 경로를 쓴다",
      _lg206.doc_key("x/9.pdf") == "x/9.pdf" and lb.Legacy.__new__(lb.Legacy).doc_key("q.pdf") == "q.pdf", "")

# ---- 수정 201: AI 비용을 길목에서 종류별로 센다 ----
class _P201:
    def __init__(self, mt=None):
        self.inline_data = type("D", (), {"mime_type": mt})() if mt else None


class _C201:
    def __init__(self, parts):
        self.parts = parts


class _R201:
    usage_metadata = type("U", (), {"prompt_token_count": 1000, "candidates_token_count": 100, "thoughts_token_count": 50})()
    text = "ok"


check("201 호출 종류: 이미지를 붙이면 이미지 읽기, 서류 파일을 붙이면 서류 읽기, 글자만이면 글자 질문",
      lb.call_kind([_C201([_P201(), _P201("image/jpeg")])]) == "img" and lb.call_kind([_C201([_P201(), _P201("application/pdf")])]) == "doc"
      and lb.call_kind("글자") == "text" and lb.call_kind([_C201([_P201()])]) == "text" and lb.call_kind([_C201([_P201("image/png"), _P201("application/pdf")])]) == "doc", "")
_u201, lb.USE = lb.USE, lb.Usage()
try:
    lb.use_meter((object(),), {"model": "publishers/google/models/m-a", "contents": [_C201([_P201("image/jpeg")])]}, _R201())
    lb.use_meter((type("M", (), {"_model_name": "publishers/google/models/m-a"})(), "글자"), {}, _R201())  # 예전 SDK 모양
    with lb.USE.off():
        lb.use_meter((object(),), {"model": "m-a", "contents": "신규 방식"}, _R201())
    _snap201 = sorted((r["kind"], r["model"], r["calls"], r["in"], r["out"]) for r in lb.USE.snapshot())
finally:
    lb.USE = _u201
check("201 세기: 모델 이름과 토큰(생각 토큰 포함)을 종류별로 세고, 신규 방식의 호출은 세지 않는다",
      _snap201 == [("img", "m-a", 1, 1000, 150), ("text", "m-a", 1, 1000, 150)], _snap201)
_b201 = cb180.Book({"m-a": [{"from": "2026-01-01", "in": 1.0, "out": 2.0}]}, 1000)
_b201.sync_read([{"key": "read_img", "model": "m-a", "calls": 2, "in": 1_000_000, "out": 0}, {"key": "read_doc", "model": "m-x", "calls": 1, "in": 500, "out": 5}])
_b201.sync_read([{"key": "read_img", "model": "m-a", "calls": 3, "in": 1_500_000, "out": 0}, {"key": "read_doc", "model": "m-x", "calls": 1, "in": 500, "out": 5}])
_s201 = _b201.summary()
check("201 장부: 종류마다 한 줄씩 그 모델 단가로 적고, 늘어난 만큼만 더하며, 단가를 모르는 모델은 '단가 모름'",
      [r[0] for r in _s201["rows"]] == ["이미지 읽기", "서류 읽기"] and _s201["rows"][0][2] == 3 and abs(_b201.run["read_img"]["usd"] - 1.5) < 1e-9
      and _s201["rows"][1][3] == "단가 모름", _s201["rows"])
check("201 장부: 길목에서 센 것이 없으면 예전처럼 한 줄(읽기·기존 도구 질문)로 적는다",
      [r[0] for r in (lambda b: (b.sync_read({"calls": 1, "in": 10, "out": 1, "usd": 0.01, "model": "m-a"}), b.summary())[1])(cb180.Book({}, 1000))["rows"]] == ["읽기·기존 도구 질문"], "")

# ---- 209. 단계 방식: 숲 보기 AI가 단계마다 답하고, 코드가 단계표를 걸어 판정. 좁은 물음은 판단 전용 AI, 의심이 남으면 반려 + 볼 곳 ----
import copy as _copy209  # noqa: E402
from onboard_check import forest_walk as fw209, msds as ms209, forest_steps as fs209  # noqa: E402
_tb209 = fs209.table()
check("209 단계표: 단계마다 종류(kind)가 있고, 온도 단계에는 코드 검사가 붙어 있다",
      all(d.get("kind") in fw209.KIND_KO for t in _tb209["types"].values() for d in t["steps"].values())
      and _tb209["types"]["CF"]["steps"]["N2"].get("check") == "temp" and _tb209["types"]["CF"]["steps"]["F2t"].get("check") == "temp" and not fs209.problems(_tb209), "")
check("209 온도: 0~30℃를 모두 품어야 한다 — 5~25℃·1~30℃·25℃ 이하·10℃ 이상은 못 품고, -10~40℃·0~30℃·30℃ 이하·0℃ 이상은 품고, 숫자가 없으면 모름",
      [fw209.temp_fails(x) for x in ("5~25℃ 보관", "1 ~ 30℃에서 보관", "25℃ 이하 보관", "10℃ 이상에서 보관", "-10~40℃", "0-30℃ 보관", "30℃ 이하의 서늘한 곳", "0℃ 이상", "실온 보관")]
      == [True, True, True, True, False, False, False, False, None], "")
check("209 CAS: 검사 숫자가 맞는 번호만 통과 (한 글자 잘못 읽힌 번호를 거른다)", ms209.cas_ok("64-17-5") and ms209.cas_ok("7732-18-5") and not ms209.cas_ok("64-17-6") and not ms209.cas_ok("7732-18-8"), "")
_m209 = ms209.read("물질안전보건자료 MSDS\n3. 구성성분의 명칭 및 함유량\n에탄올 64-17-5 10~20%\n정제수 7732-18-5 70 - 80\n향료 영업비밀 64-17-6 1%\n9. 인화점 : 자료없음\n15. 법적 규제현황\n산업안전보건법: 해당\n위험물안전관리법 : 해당없음")
check("209 MSDS: CAS와 함량(범위는 위쪽 값), 영업비밀, 인화점, 15번의 위험물안전관리법 줄을 꺼내고 15번 대목으로 믿을 만한지 본다",
      [(c["no"], c["ok"], c["content"], c["max"]) for c in _m209["cas"]] == [("64-17-5", True, "10~20%", 20.0), ("7732-18-5", True, "70~80%", 80.0), ("64-17-6", False, "영업비밀", None)]
      and _m209["flash"] == "자료없음" and _m209["flash_c"] is None and _m209["law"] == "해당없음" and _m209["law_sure"] and _m209["secret"]
      and any("번호 검사에 걸림" in x for x in ms209.lines(_m209)), _m209)
_NA209 = {"ALL": [("A1", "no"), ("A2", "no")], "MD": [("M1", "no"), ("M6", "no")], "ML": [("L0", "yes"), ("L1", "no")], "DG": [("D1", "no"), ("D2", "no"), ("D3", "no")],
          "TG": [("T1", "no")], "HPG": [("H1", "no")], "TF": [("B1", "no")], "SC": [("S1", "no"), ("S2", "no")]}
_FV209 = {"ALL": "APPROVE", "ML": "APPROVE", "SC": "APPROVE"}


def _ans209(cf_steps, cf_verdict, parts=()):
    types = [{"type": k, "target": "no" if k not in _FV209 else "yes", "verdict": _FV209.get(k, "NA"), "reason": "해당 없음",
              "steps": [{"step": s_, "part": "", "answer": a_, "src": "", "text": ""} for s_, a_ in v]} for k, v in _NA209.items()]
    types.append({"type": "CF", "target": "yes", "verdict": cf_verdict, "reason": "보관방법을 봄", "quotes": [{"src": "상세 이미지 1번째", "text": cf_steps[-1][3]}] if cf_steps[-1][3] else [],
                  "steps": [{"step": s_, "part": p_, "answer": a_, "src": "상세 이미지 1번째", "text": q_} for s_, p_, a_, q_ in cf_steps]})
    return json.dumps({"product": "차 안에 두는 방향제", "parts": list(parts), "doc_sets": [], "types": types}, ensure_ascii=False)


_P209 = {"id": "9209", "text": {"name": "가나 차량용 방향제"}, "legacy": {},
         "image_view": {"rows": [{"label": "상세 이미지 1번째", "text": "가나 차량용 방향제\n보관방법: 5~25℃에서 보관하세요\n개봉 후 냉장 보관을 권장합니다", "read": True}], "texts": []}, "doc_view": []}


def _run209(mode, first, again=None, sure=None):
    cfg = _copy209.deepcopy(_cfg180)
    cfg["steps"]["mode"] = mode
    seen = {"prompts": [], "sure": [], "relook": []}

    def judge(prompt):
        seen["prompts"].append(prompt)
        return first, 100, 50, False, True

    def ask(text, q):
        seen["sure"].append((text, q))
        return (sure(text, q) if sure else 0.95), 10, 0, False, True, ""

    def relook(prompt, nos):
        seen["relook"].append(prompt)
        return again, 100, 50, False, True
    return fr180.run(_P209, cfg, _crit180, judge, ask, None, relook if again is not None else None), seen


_cf209 = [("C0", "", "no", ""), ("N1", "", "yes", "5~25℃에서 보관하세요"), ("N2", "", "no", "5~25℃에서 보관하세요"), ("N3", "", "no", "")]
_o209, _s209 = _run209("record", _ans209(_cf209, "APPROVE"))
check("209 기록: 판정은 지금 그대로 두고, 단계표로 걸은 판정과 길, 의심 가는 단계를 옆에 적는다 (코드가 AI가 짚은 문장의 온도를 다시 봄)",
      _o209["final"] == "APPROVE" and _o209["steps"]["mode"] == "record" and _o209["steps"]["types"]["CF"]["parts"][0]["path"] == "C0 아니오 → N1 예 → N2 아니오 → N3 아니오"
      and any(d["type"] == "CF" and d["step"] == "N2" and "품지 못함" in d["why"] for d in _o209["steps"]["doubts"]) and "단계표 (판정 기준을" in _s209["prompts"][0], _o209.get("steps") or _o209)
_o209x, _s209x = _run209("off", _ans209(_cf209, "APPROVE"))
check("209 끄기: 꺼 두면 물음 글이 예전 그대로이고 단계 기록도 없다", "단계표 (판정 기준을" not in _s209x["prompts"][0] and "steps" not in _o209x, "")
_fix209 = json.dumps({"steps": [{"type": "CF", "step": "N2", "part": "", "answer": "yes", "src": "상세 이미지 1번째", "text": "5~25℃에서 보관하세요"}]}, ensure_ascii=False)
_o209j, _s209j = _run209("judge", _ans209(_cf209, "APPROVE"), _fix209)
check("209 판정: 의심 가는 단계만 다시 보고, 답이 바뀌면 단계표를 다시 걸어 그 판정을 쓴다 (승인 → 등록불가, 다시 봄 → 확실)",
      _o209j["final"] == "DROP" and _o209j["route"] == fr180.AGAIN_SURE and _o209j["first"]["final"] == "APPROVE" and len(_s209j["relook"]) == 1
      and "CF N2" in _s209j["relook"][0] and not _o209j["need_human"], (_o209j["final"], _o209j["route"], _o209j["notes"]))
_same209 = json.dumps({"steps": [{"type": "CF", "step": "N2", "part": "", "answer": "no", "src": "상세 이미지 1번째", "text": "5~25℃에서 보관하세요"}]}, ensure_ascii=False)
_o209k, _ = _run209("judge", _ans209(_cf209, "APPROVE"), _same209)
_cf209k = next(t for t in _o209k["types"] if t["type"] == "CF")
check("209 판정: 다시 봐도 의심이 남으면 사람 확인이 아니라 반려하고, 무엇을 어디서 확인할지를 요청에 적는다",
      _o209k["final"] == "REJECT" and _o209k["route"] == fr180.ASKED and not _o209k["need_human"] and "상세페이지와 라벨의 보관 온도" in _cf209k["ask"], (_o209k["final"], _o209k["route"], _cf209k))
_food209 = [("C0", "", "yes", ""), ("F1", "", "yes", "개봉 후 냉장 보관을 권장합니다"), ("F2", "", "yes", "개봉 후 냉장 보관을 권장합니다"), ("F3", "", "yes", "개봉 후 냉장 보관을 권장합니다"), ("F5", "", "no", "")]
_o209d, _s209d = _run209("record", _ans209(_food209, "APPROVE"), sure=lambda text, q: 0.2 if "추천·권장·개봉 후" in q else 0.95)
_f3209 = next((t for t, q in _s209d["sure"] if "추천·권장·개봉 후" in q), "")
check("209 판단 전용 AI: 좁은 물음은 직접 묻되 문장만 주지 않고 상품·자료·앞뒤 글을 같이 준다. 숲 보기 AI와 달리 보면 의심 단계로 적는다",
      "상품: 차 안에 두는 방향제" in _f3209 and "자료: 상세 이미지 1번째" in _f3209 and "5~25℃에서 보관하세요" in _f3209
      and any(d["step"] == "F3" and "달리 봄" in d["why"] for d in _o209d["steps"]["doubts"]), (_f3209[:200], _o209d["steps"]["doubts"]))
_w209 = fw209.walk_type("CF", {"": {"C0": {"a": "no"}}, "본품": {"N1": {"a": "no"}}, "증정 냉매": {"N1": {"a": "yes"}, "N2": {"a": "yes"}}}, ["본품", "증정 냉매"], _tb209)
check("209 구성품: 구성품마다 따로 걷고 가장 무거운 판정을 쓴다 (증정품도 같이)", _w209["verdict"] == "DROP" and [r["verdict"] for r in _w209["parts"]] == ["APPROVE", "DROP"], _w209)
check("209 의심의 범위: 답이 달라도 판정이 같으면 묻지 않는다", not fw209.flip_matters({"go": {"yes": "APPROVE", "no": "APPROVE"}}, "yes", "APPROVE") and fw209.flip_matters(_tb209["types"]["CF"]["steps"]["N2"], "no", "APPROVE"), "")
check("209 MSDS 참고: 서류 글에서 꺼낸 값이 있으면 AI에 같이 주고, 없으면 아무것도 붙이지 않는다",
      "CAS·함량: 64-17-5 10~20%" in fr180.msds_note([{"kind": "doc", "src": "구비서류 1번", "head": "MSDS", "text": "성분: 에탄올 64-17-5 10~20%"}]) and fr180.msds_note(_src180) == "", "")

_r209 = [{"새엔진": "APPROVE", "작업자": "DROP", "일치": "X", "_forest": dict(_o209, final="APPROVE")}, {"새엔진": "DROP", "작업자": "DROP", "일치": "O", "_forest": _o209j}]
_fs209 = rp180.forest_summary(_r209, cost={})["steps"]
check("209 엑셀 요약: 단계표로 걸은 판정이 작업자·숲 보기 판정과 같은 건수, 의심 간 단계별 건수",
      _fs209["n"] == 2 and _fs209["graded"] == 2 and _fs209["hit"] == 1 and _fs209["same"] == 2 and _fs209["doubt"] == 1 and _fs209["by_step"][0][0][:2] == ("냉장냉동", "N2"), _fs209)

# ---- 210. 단계 다시 보기에는 의심 단계와 관련된 서류만 붙인다 ----
_src210 = [{"kind": "doc", "no": 1, "src": "구비서류 1번", "head": "화학물질첨부확약서 · a.pdf", "text": ""}, {"kind": "doc", "no": 2, "src": "구비서류 2번", "head": "MSDS · b.pdf", "text": ""},
           {"kind": "doc", "no": 3, "src": "구비서류 3번", "head": "라벨 · c.jpg", "text": ""}, {"kind": "image", "src": "상세 이미지 1번째", "text": ""}]
_wk210 = {"DG": {"parts": [{"part": "", "path": [["D11", "no"]], "answers": {"D11": {"a": "no", "where": "구비서류 2번"}}}]},
          "CF": {"parts": [{"part": "", "path": [["N2", "no"]], "answers": {"N2": {"a": "no", "where": "상세 이미지 1번째"}}}]}}
check("210 다시 볼 서류: 의심 단계의 근거가 된 서류와 그 단계의 '볼 곳'에 적힌 종류의 서류만. 서류와 상관없는 단계면 아무것도 붙이지 않는다",
      fw209.docs_for([{"type": "DG", "step": "D11", "part": ""}], _wk210, _tb209, _src210) == [2]
      and fw209.docs_for([{"type": "DG", "step": "D13b", "part": ""}], _wk210, _tb209, _src210) == [2, 1]
      and fw209.docs_for([{"type": "CF", "step": "N2", "part": ""}], _wk210, _tb209, _src210) == [3]
      and fw209.docs_for([{"type": "ML", "step": "L4", "part": ""}], _wk210, _tb209, _src210) == [], "")

# ---- 211. 일괄 진행 표: 유형을 줄이지 않고 모두, 도는 중에도 엑셀. 근거 구절이 없는 단계에는 상품 자료를 같이 ----
from onboard_check import batch_view as bv211  # noqa: E402
_w211 = bv211._why({"items": [{"type": f"유형{i}", "reason": f"이유{i}"} for i in range(4)]})
check("211 진행 표: 걸린 유형이 여럿이어도 '그 밖에 N개 유형'으로 줄이지 않고 모두 적는다", "그 밖에" not in _w211 and all(f"유형{i}: 이유{i}" in _w211 for i in range(4)), _w211)
_bd211 = bv211.Board(total=3)
try:
    _bd211.write_excel(os.path.join(tempfile.gettempdir(), "ob211.xlsx"))
    _e211 = ""
except ValueError as e:
    _e211 = str(e)
_bd211.add("9001", {"id": "9001", "final": "APPROVE", "checks": [], "violations": []}, {"text": {"name": "가나 수건"}})
_x211 = os.path.join(tempfile.gettempdir(), "ob211.xlsx")
_f211 = _bd211.write_excel(_x211)   # 엑셀 라이브러리가 없는 PC에서는 CSV만 나온다
_ok211 = bool(_f211) and all(os.path.getsize(x) > 10 for x in _f211)
check("211 도는 중 엑셀: 끝난 상품이 없으면 그렇다고 알리고, 하나라도 끝났으면 그때까지의 결과로 엑셀을 만든다", "아직 끝난 상품이 없습니다" in _e211 and _ok211, _e211)
_t211, _ = fw209.ask_text("차 안에 두는 방향제", "제재국가", "", "S1", dict(_tb209["types"]["SC"]["steps"]["S1"]), {"a": "no", "q": "", "where": ""}, _src180, _crit180["types"]["SC"])
check("211 판단 전용 AI: 근거 구절이 없는 답(없다, 대상이 아니다)을 물을 때는 상품명·고시와 자료 앞부분을 같이 준다", "상품 자료 (앞부분)" in _t211 and "가나 디퓨저 200ml" in _t211 and "디퓨저" in _t211, _t211[:300])
check("211 엑셀 요약: 의심 간 단계마다 그중 작업자와 어긋난 수, 의심 단계가 있는 상품과 없는 상품의 일치율",
      _fs209["by_step"][0][1] == [1, 1] and _fs209["split"][0][1:] == (1, 0) and [x[0] for x in _fs209["split"]] == ["의심 단계가 있는 상품", "의심 단계가 없는 상품"], _fs209)

# ---- 212. MSDS 15번·9번을 가이드대로, 생활화학제품 서류의 이름, 서류와 견줄 상품 정보 ----
_b212 = {"D1": "no", "D2": "no", "D3": "yes", "D4": "yes", "D5": "no", "D6": "MSDS", "D9": "yes", "D10": "yes"}
_w212 = lambda **k: fs209.walk("DG", dict(_b212, **k))
check("212 MSDS: 15번이 해당없음이면 인화점을 보지 않고 승인, 15번이 없거나 자료없음이면 인화점을 보고 온도가 적혀 있으면 등록불가",
      _w212(D11="no")["verdict"] == "APPROVE" and _w212(D11="unknown", D12="yes")["verdict"] == "DROP" and _w212(D11="yes")["verdict"] == "DROP"
      and _w212(D11="unknown", D12="no")["verdict"] == "APPROVE", "")
check("212 MSDS: 인화점도 자료없음이면 화학물질첨부확약서를 요청하고(이미 냈으면 그 세트로), 확약서로 대신할 수 없는 품목은 등록불가",
      _w212(D11="unknown", D12="unknown", D12b="no", D12c="no")["ask"].startswith("화학물질첨부확약서와 라벨 요청")
      and _w212(D11="unknown", D12="unknown", D12b="no", D12c="yes", D13="no", D13b="yes")["verdict"] == "APPROVE"
      and _w212(D11="unknown", D12="unknown", D12b="yes")["verdict"] == "DROP", "")
check("212 서류 이름: 제목이 그대로 읽힌 생활화학제품 서류는 그 이름으로 부른다 (품목제조보고서·성적서로 부르지 않음)",
      lb.doc_title_kind("문서는 '안전기준 적합확인 신고증명서'임") == "안전기준 적합확인 신고증명서" and lb.doc_title_kind("안전확인대상생활화학제품 확인결과서입니다") == "생활화학제품 확인결과서"
      and lb.doc_title_kind("품목제조보고서") == "", "")
_s212 = fr180.sources_of(dict(_P180, image_view=dict(_P180["image_view"], info=[["상품명", "가나 디퓨저 200ml"], ["제조사", "다라화학"], ["상품 번호 (서류 대조에 쓴 것)", "9001, 77"]])))
check("212 상품 정보: 서류의 번호·업체명과 견줄 이 상품의 제조사·판매자명·상품 번호를 신규 방식 자료에 넣는다",
      any(s["src"] == "상품 정보" and "제조사: 다라화학" in s["text"] and "9001, 77" in s["text"] for s in _s212) and not any(s["src"] == "상품 정보" for s in _src180), "")

# ---- 213. 서류의 상품 번호는 코드가 이 상품의 번호와 견준다, 확약서에서 볼 것을 가이드대로 ----
_iv213 = dict(_P180["image_view"], info=[["상품 번호 (서류 대조에 쓴 것)", "9001000, 7700123"]])
_dv213 = lambda ids: [dict(_P180["doc_view"][1], fields=[["직인", "도장 있음"], ["서류에 적힌 상품 번호", ids]])]
_t213 = lambda ids: next(s["text"] for s in fr180.sources_of(dict(_P180, image_view=_iv213, doc_view=_dv213(ids))) if s["kind"] == "doc")
check("213 번호 대조: 서류에 적힌 번호와 이 상품의 번호를 코드가 견주어 그 결과를 서류 글에 적는다. 견줄 번호가 없으면 적지 않는다",
      "같은 것: 7700123" in _t213("옵션 7700123, 등록상품 5550001") and "같은 것: 없음" in _t213("5550001") and "(코드 대조)" not in _t213("번호 없음")
      and "(코드 대조)" not in next(s["text"] for s in _src180 if s["src"] == "구비서류 2번"), _t213("5550001"))
check("213 확약서에서 볼 것: 자필 서명은 직인이 아님, 동일제품확약서의 번호·제품명·판매자명·도장, 확약서 세트의 라벨에 제조·수입사",
      all(any(w in x for x in _crit180["types"]["DG"]["docs"]) for w in ("자필 서명만 있는 것은 직인이 아니다", "동일제품확약서: 상품 목록", "동일제품확약서: 판매자명", "제조사나 수입사를 알 수 있어야")), "")

# ---- 214. 영문 MSDS에서 위험물로 나오면 등록불가, 확약서 양식 선택, 견줄 곳 ----
_w214 = lambda **k: fs209.walk("DG", dict({"D1": "no", "D2": "no", "D3": "yes", "D4": "yes", "D5": "no", "D6": "MSDS", "D9": "no"}, **k))
check("214 영문 MSDS: 위험물로 나오면 등록불가, 아니면 국문 MSDS 요청으로 반려",
      _w214(D9e="yes")["verdict"] == "DROP" and _w214(D9e="no")["verdict"] == "REJECT" and _w214(D9e="no")["ask"] == "국문 MSDS 요청", "")
check("214 기준: 확약서의 동일·상이 양식이 틀리면 반려, 파일을 나눠 낸 것은 반려 사유가 아님, 제조·수입사명은 라벨·상세와 견줌",
      any("맞지 않는 양식이거나" in x for x in _crit180["types"]["DG"]["verdict"]) and any("한 파일로 냈든 여러 파일로 따로 냈든" in x and "양식의 종류가 틀린 것" in x for x in _crit180["common"])
      and any("라벨이나 상세페이지에서 읽히는 제조·수입사명과 견주고" in x for x in _crit180["common"]) and "서식·양식 차이" not in json.dumps(_crit180, ensure_ascii=False), "")

# ---- 215. 소명 문구의 자리, 확인 못 한 것은 보류가 아니라 반려, 상품 조회 값에 이름 ----
_s215 = fr180.sources_of(dict(_P180, image_view=dict(_P180["image_view"], info=[["제조사", "다라화학"], ["상품 번호 (서류 대조에 쓴 것)", "9001000, 7700123"]],
                                                    lookup=[["옵션 번호", "7700123"], ["업체 번호", "A00123456"], ["옵션명", "200ml 1개"], ["판매자명", "마바상사"]])))
_i215 = next(s["text"] for s in _s215 if s["src"] == "상품 정보")
check("215 상품 조회 값: 번호마다 이름을 붙여 신규 방식 자료에 넣는다 (옵션 번호, 업체 번호, 옵션명, 판매자명)",
      "옵션 번호: 7700123" in _i215 and "업체 번호: A00123456" in _i215 and "옵션명: 200ml 1개" in _i215 and "판매자명: 마바상사" in _i215, _i215)
check("215 기준: 소명 문구는 상세페이지나 구비서류에만, 확인하지 못한 것은 보류가 아니라 반려",
      "상품명, 검색 태그, 고시정보, 옵션명에만 있는 것은 소명이 아니다" in json.load(open(os.path.join(HERE, "rules", "forest_steps.json"), encoding="utf-8"))["types"]["ML"]["steps"]["L4"]["note"]
      and any("HOLD가 아니라 REJECT(보관방법 확인 서류 요청)" in x for x in _crit180["types"]["CF"]["verdict"])
      and any("필요한 서류나 표시가 없어서 확인하지 못하는 것은 HOLD가 아니라 REJECT" in x for x in _crit180["common"]), "")

# ---- 216. 확약서와 상품 조회 값의 코드 대조(수정 120·126)를 신규 방식 자료에 잇는다 ----
_d216 = [{"kind": "chem_pledge", "_no": 1, "ids": ["7700123"], "maker": "다라화학", "seller": "마바상사", "seal": "stamp", "pages_complete": True}]
_m216 = lb.doc_match_lines(_d216, ["7700123", None], {"maker": "(주)다라화학", "seller": "하늘무역", "names": []})
_s216 = fr180.sources_of(dict(_P180, image_view=dict(_P180["image_view"], match=_m216)))
check("216 코드 대조: 확약서의 상품 번호·제조사·판매자명을 상품 조회 값과 대조한 줄을 서류가 있으면 늘 만들고 신규 방식 자료에 넣는다",
      any("상품 정보 대조: 상품 번호 일치" in x and "제조사 일치" in x and "판매자명 다름" in x for x in _m216)
      and any(s["src"] == "상품 정보 대조" and "판매자명 다름" in s["text"] for s in _s216) and not any(s["src"] == "상품 정보 대조" for s in _src180)
      and lb.doc_match_lines(None, None, None) == [], _m216)
check("216 소명 문구가 상세·서류에 없으면 반려하고 넣어 달라고 요청한다",
      fs209.walk("ML", {"L0": "yes", "L1": "yes", "L2": "yes", "L3": "no", "L4": "no"})["ask"].endswith("상세페이지나 구비서류에 '의료기기 아님' 소명 문구 요청"), "")

# ---- 217. MSDS 성분의 함량기준 조회와 소화기 형식승인 조회를 신규 방식 자료에 잇는다 ----
_c217 = lambda comps: lb.chem_lines([{"kind": "msds", "components": comps}], [])
check("217 성분 조회: CAS 번호를 화학물질 목록에서 찾아 MSDS 함량을 물질별 기준과 견준다 (나프탈렌 기준 25% 이상)",
      "기준에 해당" in _c217([{"cas": "91-20-3", "percent": "30~40%"}, {"cas": "64-17-5", "percent": "10%"}])[0]
      and "기준 미만" in _c217([{"cas": "91-20-3", "percent": "5%"}])[0] and "견주지 못함" in _c217([{"cas": "91-20-3", "percent": ""}])[0]
      and "함량기준이 걸린 성분 없음" in _c217([{"cas": "64-17-5", "percent": "10%"}])[0], _c217([{"cas": "91-20-3", "percent": "30~40%"}, {"cas": "64-17-5", "percent": "10%"}]))
check("217 성분 조회: CAS 번호가 모두 빈칸·영업비밀이면 유해성 없는 물질로 보고, MSDS가 없으면 줄을 만들지 않는다",
      "유해성 없는 물질" in _c217([{"cas": "영업비밀", "percent": "1%"}, {"cas": "", "percent": ""}])[0] and lb.chem_lines([], []) == [] and lb.chem_lines(None, None) == [], "")


class _K217:
    def __init__(self, rows):
        self.rows = rows

    def kfi_rows(self, no):
        return self.rows


_l217 = [{"kind": "label", "ext_maker": "다라소방", "ext_type": "분말(ABC)", "ext_approval_no": "수소19-9", "ext_agent_weight": "0.5kg", "maker": ""}]
_e217 = lambda rows, name="가나 차량용 소화기", lab=_l217: lb.Legacy.ext_lines(_K217(rows), name, "", lab)
check("217 소화기: 라벨 네 항목과 형식승인 조회 결과(일치·불일치·조회 못 함)를 줄로 만든다. 소화기가 아니면 만들지 않는다",
      "일치" in _e217([{"업체명": "다라소방", "형식": "분말(ABC)"}])[1] and "불일치" in _e217([{"업체명": "하늘방재", "형식": "분말(ABC)"}])[1]
      and "조회 결과 없음" in _e217(None)[1] and "확인되지 않은 항목: 형식승인번호" in _e217(None, lab=[{"kind": "label", "ext_maker": "다라소방", "ext_type": "분말(ABC)", "ext_agent_weight": "0.5kg"}])[0]
      and _e217(None, name="가나 디퓨저") == [], _e217([{"업체명": "다라소방", "형식": "분말(ABC)"}]))

# ---- 218. 알코올류·수용성 인화성 액체 50% 초과를 코드가 셈한다 ----
_a218 = lambda comps: lb.chem_lines([{"kind": "msds", "components": comps}], [])
check("218 알코올 함량: MSDS 3번의 알코올류 함량을 더해 50%를 넘는지 줄로 만든다. 그런 성분이 없으면 만들지 않는다",
      any("50% 초과" in x and "에탄올" in x for x in _a218([{"cas": "64-17-5", "percent": "60~70%"}]))
      and any("합계 최대 55%, 50% 초과" in x for x in _a218([{"cas": "64-17-5", "percent": "30%"}, {"cas": "67-63-0", "percent": "25%"}]))
      and any("50% 이하" in x for x in _a218([{"cas": "64-17-5", "percent": "8%"}]))
      and any("견주지 못함" in x for x in _a218([{"cas": "64-17-5", "percent": ""}]))
      and not any("알코올류" in x for x in _a218([{"cas": "91-20-3", "percent": "30%"}])), _a218([{"cas": "64-17-5", "percent": "60~70%"}]))

# ---- 219. 조회 실패와 미등록을 가름, 지금까지의 질문으로 전체 흐름 (김서림 방지 스프레이) ----
class _F219:
    allow_api = True

    def __init__(self, rows=None, fail=""):
        self.rows, self.fail = rows, fail

    def kfi_rows(self, no):
        if self.fail:
            self.__dict__.setdefault("_kfi_fail", {})[no] = self.fail
        return self.rows


_k219 = lambda **k: lb.Legacy.kfi_state(_F219(**k), "수소19-9")
check("219 형식승인 조회: 사이트에 닿지 못한 것(조회 실패)과 조회했는데 없는 것(결과 없음)을 가른다",
      _k219(rows=[{"업체명": "다라소방"}])[0] == "found" and _k219()[0] == "none" and _k219(fail="URLError") == ("error", "URLError")
      and fs209.walk("HPG", {"H1": "yes", "H2": "yes", "H3": "yes", "H4": "unknown"})["verdict"] == "HOLD", "")


def _all219(dg_steps, dg_verdict):
    na = dict(_NA209, CF=[("C0", "no"), ("N1", "no")])
    na.pop("DG")
    fv = dict(_FV209, CF="APPROVE")
    types = [{"type": k, "target": "yes" if k in fv else "no", "verdict": fv.get(k, "NA"), "reason": "해당 없음",
              "steps": [{"step": s_, "part": "", "answer": a_, "src": "", "text": ""} for s_, a_ in v]} for k, v in na.items()]
    types.append({"type": "DG", "target": "yes", "verdict": dg_verdict, "reason": "서류를 봄", "quotes": [{"src": "구비서류 2번", "text": "Flash point 93"}],
                  "steps": [{"step": s_, "part": "", "answer": a_, "src": "구비서류 2번", "text": "Flash point 93" if s_ == "D9e" else ""} for s_, a_ in dg_steps]})
    return json.dumps({"product": "김서림 방지 분무 세정제", "parts": [], "doc_sets": [], "types": types}, ensure_ascii=False)


_P219 = {"id": "9219", "text": {"name": "가나 김서림 방지 스프레이"}, "legacy": {},
         "image_view": {"rows": [{"label": "상세 이미지 1번째", "text": "가나 김서림 방지 스프레이\n안경, 헬멧에 뿌려 쓰는 세정제", "read": True}], "texts": [],
                        "lookup": [["옵션 번호", "7700123"], ["판매자명", "마바상사"]],
                        "match": ["동일제품확약서 (서류 1번)와 상품 정보 대조: 상품 번호 일치, 판매자명 일치 100%"]},
         "doc_view": [{"no": 1, "name": "a.pdf", "label": "기타", "kind": "동일제품확약서", "read": True, "note": "", "fields": [["직인", "도장 있음"], ["서류에 적힌 상품 번호", "7700123"]]},
                      {"no": 2, "name": "b.pdf", "label": "기타", "kind": "MSDS", "read": True, "note": "", "fields": [["MSDS 9번 인화점", "Flash point 93 C"], ["요약", "영문 SDS"]]},
                      {"no": 3, "name": "c.pdf", "label": "기타", "kind": lb.doc_view_rows([{"path": "c.pdf", "parse": {"doc_type": "성적서", "summary": "안전확인대상생활화학제품 확인결과서"}}], [], {})[0]["kind"],
                       "read": True, "note": "", "fields": [["요약", "유해물질 불검출, 용기·포장 기준 적합"]]}]}
_DG219 = [("D1", "no"), ("D2", "no"), ("D3", "yes"), ("D4", "yes"), ("D5", "no"), ("D6", "MSDS"), ("D9", "no"), ("D9e", "yes")]
_seen219 = []


def _go219(verdict):
    cfg = _copy209.deepcopy(_cfg180)
    cfg["steps"] = {"mode": "record", "cut": 0.5, "max_ask": 14}

    def judge(p):
        _seen219.append(p)
        return _all219(_DG219, verdict), 100, 100, False, True
    return fr180.run(_P219, cfg, _crit180, judge, None, None, None, None, {}, today="2026-12-23")


_r219 = _go219("DROP")
check("219 전체 흐름: 생활화학제품 확인결과서는 그 이름으로, 상품 조회 값과 코드 대조 결과가 판정 AI에게 가는 글에 들어간다",
      "생활화학제품 확인결과서" in _seen219[0] and "옵션 번호: 7700123" in _seen219[0] and "상품 정보 대조: 상품 번호 일치" in _seen219[0]
      and "같은 것: 7700123" in _seen219[0], "")
check("219 전체 흐름: 영문 MSDS에 인화점 93℃ → 단계표로 걸으면 등록불가",
      _r219["steps"]["types"]["DG"]["verdict"] == "DROP" and _r219["steps"]["final"] == "DROP" and not _r219.get("error"), _r219.get("steps"))
_r219b = _go219("APPROVE")
check("219 전체 흐름: AI가 승인이라고 해도 단계로 걸은 판정이 등록불가면 어긋난 것으로 의심 단계에 남긴다",
      _r219b["steps"]["types"]["DG"]["verdict"] == "DROP" and bool(_r219b["steps"].get("doubts")), {k: v for k, v in _r219b["steps"].items() if k != "types"})

# ---- 220. 쉬운 상품(구비서류 없음)은 싼 모델이 먼저 판정, 걸리면 원래 모델이 다시. 답은 짧게 ----
def _run220(prod, easy_ans, main_ans):
    cfg = _copy209.deepcopy(_cfg180)
    cfg["steps"]["mode"] = "record"
    cfg["stages"]["judge"]["easy_model"] = "gemini-2.5-flash"
    cfg["stages"]["judge"]["model"] = "gemini-3.8-flash"
    calls = []

    def easy(p):
        calls.append("easy")
        return easy_ans, 100, 50, False, True

    def main(p):
        calls.append("main")
        return main_ans, 100, 50, False, True
    return fr180.run(prod, cfg, _crit180, main, None, None, None, None, {}, today="2026-12-23", ask_easy=easy), calls


_ok220 = _ans209([("C0", "", "no", ""), ("N1", "", "no", "")], "APPROVE")
_bad220 = _ans209([("C0", "", "no", ""), ("N1", "", "yes", "보관방법: 5~25℃에서 보관하세요"), ("N2", "", "yes", "보관방법: 5~25℃에서 보관하세요")], "DROP")
_a220, _c220 = _run220(_P209, _ok220, _bad220)
_b220, _d220 = _run220(_P209, _bad220, _bad220)
_e220, _f220 = _run220(_P219, _ok220, _all219(_DG219, "DROP"))
check("220 쉬운 상품: 서류가 없고 싼 모델이 걸린 것 없다고 하면 그 판정을 쓴다 (원래 모델을 부르지 않음)",
      _c220 == ["easy"] and _a220["final"] == "APPROVE" and _a220["judge_model"] == "gemini-2.5-flash", (_c220, _a220.get("final")))
check("220 쉬운 상품: 싼 모델이 걸린 유형이 있다고 하면 원래 모델이 다시 판정한다",
      _d220 == ["easy", "main"] and _b220["final"] == "DROP" and _b220["judge_model"] == "gemini-3.8-flash" and any("원래 모델로 다시 판정" in n for n in _b220["notes"]), (_d220, _b220.get("notes")))
check("220 쉬운 상품: 구비서류가 있는 상품은 처음부터 원래 모델이 판정한다", _f220 == ["main"] and _e220["judge_model"] == "gemini-3.8-flash", _f220)
check("220 답을 짧게: 판정 글에 길이 제한이 들어 있다 (이유 한 문장, 근거 구절 80자·2개까지, 대상 아닌 유형은 비움)",
      "reason은 15자 안쪽" in fr180.PROMPT and "많아야 2개" in fr180.PROMPT and "80자까지" in fw209.STEP_FORMAT, "")

# ---- 224. 형식승인 조회를 더 기다리고 다시 묻기, 컴퓨터 OCR·클라우드 글자 읽기 비교(기록만), 문지기(기록만 / 켬) ----
import types as _ty224
import urllib as _ul224
from onboard_check import gate as gt224, ocr_read as oc224

_calls224 = []


def _kq224(fails, err=TimeoutError):
    mod = _ty224.SimpleNamespace(urllib=_ul224, KFI_URL="https://kfi.test/x")

    def q(no):
        try:
            mod.urllib.request.urlopen("req")
        except Exception as e:  # 바꿔 끼운 urlopen이 진짜 urlopen을 timeout과 함께 부르려다 난 오류 (주소가 아님)
            _calls224.append(type(e).__name__)
        if len(_seen) < fails:
            _seen.append(1)
            raise err("느림")
        return [{"업체명": "가나소방"}]
    _seen = []
    mod.query_kfi = q
    return mod


_m224 = _kq224(2)
_r224, _w224 = lb.kfi_query(lambda: _m224, "가-1", (1, 2, 3), sleep=lambda s: None)
check("224 형식승인 조회: 시간 초과면 더 오래 기다리며 다시 묻고, 끝나면 조회 모듈을 원래대로 돌려 놓는다",
      _r224 == [{"업체명": "가나소방"}] and _w224 == "" and _m224.urllib is _ul224, (_r224, _w224))
_r224b, _w224b = lb.kfi_query(lambda: _kq224(9), "가-1", (1, 2), sleep=lambda s: None)
check("224 형식승인 조회: 끝까지 안 되면 몇 번 물었는지와 함께 실패 까닭을 준다", _r224b is None and "2번 시도" in _w224b and "TimeoutError" in _w224b, _w224b)
_r224c, _w224c = lb.kfi_query(lambda: _kq224(9, ValueError), "가-1", (1, 2, 3), sleep=lambda s: None)
check("224 형식승인 조회: 시간 문제가 아닌 오류는 다시 묻지 않는다", _r224c is None and "1번 시도" in _w224c, _w224c)
with tempfile.TemporaryDirectory() as _d224:
    _l224 = lb.Legacy.__new__(lb.Legacy)
    _l224.allow_api, _l224.kfi_dir = True, _d224
    os.makedirs(_d224, exist_ok=True)
    with open(os.path.join(_d224, "가-7.json"), "w", encoding="utf-8") as _f224:
        json.dump([{"업체명": "다라소방"}], _f224, ensure_ascii=False)
    check("224 형식승인 조회: 한 번 조회된 번호는 저장해 둔 것을 쓴다 (사이트를 다시 부르지 않음)", _l224.kfi_rows("가-7") == [{"업체명": "다라소방"}], "")

check("224 OCR 글자: 온전한 글, 깨진 글, 글자가 거의 없는 것을 가른다",
      oc224.quality("직사광선을 피해 서늘한 곳에 보관하세요") == "ok" and oc224.quality("ㅁ") == "empty" and oc224.quality("가 나 다 라 마 바 사 아 자 차 카 타 파 하 거 너") == "poor"
      and oc224.quality("직사광선을 피해 서늘한 곳에 보관하세요", 0.3) == "poor", "")
check("224 OCR 글자: AI는 읽었는데 OCR에 없는 판정 낱말·숫자를 찾는다 (띄어쓰기는 무시)",
      oc224.missed("개봉후 냉장 보관", "개봉 후 냉장 보관 0~10℃") == ["0~10℃"[2:]] or oc224.missed("개봉후 냉장 보관", "개봉 후 냉장 보관 0~10℃") == ["10℃"],
      oc224.missed("개봉후 냉장 보관", "개봉 후 냉장 보관 0~10℃"))
check("224 OCR 글자: 같은 내용이면 놓친 것이 없다", oc224.missed("인화점 23 ℃, 에탄올 60%", "인화점 23℃ 에탄올 60 %") == [] and oc224.important("인화점 23℃") and not oc224.important("부드러운 면 수건"), "")
_ct224 = oc224.cloud_text(b"img", opener=lambda body: json.dumps({"responses": [{"fullTextAnnotation": {"text": "보관온도 5℃"}}]}).encode("utf-8") if b"DOCUMENT_TEXT_DETECTION" in body else b"{}")
check("224 클라우드 글자 읽기: 답에서 글자를 꺼낸다", _ct224[0] == "보관온도 5℃", _ct224)

_gc224 = gt224.load()
_src224 = lambda name, text, doc=False: [{"src": "상품명", "text": name, "kind": "name"}, {"src": "상세 이미지 1번째", "text": text, "kind": "image"}] + ([{"src": "구비서류 1번", "text": "x", "kind": "doc"}] if doc else [])
_ask224 = lambda p: (lambda text, q: (p, 10, 1, False, True, ""))
_g1 = gt224.decide(_src224("사아 면 수건 5장", "부드러운 면 100%"), _crit180, _gc224, ask=_ask224(0.02))
_g2 = gt224.decide(_src224("가나 차량용 방향제", "은은한 향"), _crit180, _gc224, ask=_ask224(0.02))
_g3 = gt224.decide(_src224("사아 면 수건 5장", "부드러운 면"), _crit180, _gc224, ask=_ask224(0.4))
_g4 = gt224.decide(_src224("사아 면 수건 5장", "부드러운 면", True), _crit180, _gc224, ask=_ask224(0.0))
_g5 = gt224.decide(_src224("사아 면 수건 5장", "부드러운 면"), _crit180, _gc224, ask=None)
check("224 문지기: 낱말도 없고 판단 AI도 아니라고 하면 통과한 유형이 없다 (공통은 늘 봄)", _g1["passed"] == [] and _g1["always"] == ["ALL"] and _g1["asked"] == 8, _g1["passed"])
check("224 문지기: 낱말이 걸린 유형은 판단 AI에 묻지 않고 통과시킨다", "DG" in _g2["passed"] and _g2["types"]["DG"]["by"] == "code" and "TF" not in _g2["passed"], _g2["types"].get("DG"))
check("224 문지기: 판단 AI가 문턱 이상이면 통과, 서류가 있으면 전부 통과, 묻지 못하면 통과시킨다",
      len(_g3["passed"]) == 8 and all(v["by"] == "doc" for v in _g4["types"].values()) and _g4["asked"] == 0 and len(_g5["passed"]) == 8, (_g3["passed"], _g5["passed"]))
check("224 문지기 설정: 기본은 '기록만'이고 글자 읽기 비교도 '기록만'", _gc224["mode"] == "record" and _gc224["ocr"]["mode"] == "record", _gc224["mode"])

_PT224 = {"id": "9224", "text": {"name": "사아 면 수건 5장"}, "legacy": {}, "image_view": {"rows": [{"label": "상세 이미지 1번째", "text": "부드러운 면 100% 수건", "read": True}], "texts": []}}


def _run224(mode, prod, sure_p, easy_ans, main_ans):
    cfg = _copy209.deepcopy(_cfg180)
    cfg["steps"]["mode"] = "record"
    cfg["stages"]["judge"].update(easy_model="gemini-2.5-flash", model="gemini-3.8-flash")
    seen = {"easy": [], "main": [], "sure": []}

    def easy(p):
        seen["easy"].append(p)
        return easy_ans, 100, 50, False, True

    def main(p):
        seen["main"].append(p)
        return main_ans, 100, 50, False, True

    def sure(text, q):
        seen["sure"].append(q)
        return sure_p, 10, 1, False, True, ""
    return fr180.run(prod, cfg, _crit180, main, sure, None, None, None, {}, today="2026-12-23", ask_easy=easy, gate_cfg=dict(_gc224, mode=mode)), seen


_all224 = _ans209([("C0", "", "no", "")], "NA")
_rec224, _s224 = _run224("record", _PT224, 0.02, _all224, _all224)
_off224, _s224o = _run224("off", _PT224, 0.02, _all224, _all224)
check("224 문지기 기록만: 판정에 보내는 글과 판정이 문지기를 껐을 때와 같고, '걸렀다면'만 적는다",
      _s224["easy"] == _s224o["easy"] and _rec224["final"] == _off224["final"] and [t["verdict"] for t in _rec224["types"]] == [t["verdict"] for t in _off224["types"]]
      and _rec224["gate"]["would_skip"] is True and _rec224["gate"]["missed"] == [] and "gate" not in _off224, (_rec224.get("gate"), _rec224["final"]))
_on224, _s224n = _run224("on", _PT224, 0.02, _all224, _all224)
_dgname = _crit180["types"]["DG"]["name"]
check("224 문지기 켬: 걸러 낸 상품은 공통 기준만 붙여 싼 모델에 한 번 묻고, 확신 재기와 다시 보기를 건너뛴다",
      len(_s224n["easy"]) == 1 and not _s224n["main"] and f"■ DG {_dgname}" not in _s224n["easy"][0] and "■ ALL" in _s224n["easy"][0]
      and f"■ DG {_dgname}" in _s224["easy"][0] and len(_s224n["easy"][0]) < len(_s224["easy"][0]) * 0.6
      and _on224["final"] == "APPROVE" and _on224["route"] == "문지기: 해당 유형 없음" and not any(q == fr180.SURE_Q for q in _s224n["sure"]), (_on224.get("route"), _on224.get("final"), len(_s224n["easy"])))
check("224 문지기 켬: 뺀 유형은 '대상 아님' 줄로 채워 유형 수와 순서가 전과 같다",
      [t["type"] for t in _on224["types"]] == list(_crit180["types"]) and all(t["verdict"] == "NA" and t["reason"].startswith("문지기: 대상 아님") for t in _on224["types"] if t["type"] != "ALL"),
      [(t["type"], t["verdict"]) for t in _on224["types"]])
_on224b, _s224b = _run224("on", _P209, 0.02, _ok220, _ok220)
check("224 문지기 켬: 통과한 유형이 있으면 그 유형과 공통의 기준만 붙여 판정한다 (다른 유형의 기준은 빠짐)",
      "CF" in _on224b["gate"]["passed"] and "■ CF" in _s224b["easy"][0] and "■ TF" not in _s224b["easy"][0] and [t["type"] for t in _on224b["types"]] == list(_crit180["types"]),
      _on224b["gate"]["passed"])
_gs224x = {"mode": "record", "would_skip": True, "passed": [], "cut": ["CF"], "missed": [], "hit_always": [], "asked": 8, "always": ["ALL"], "types": {"CF": {"pass": False, "by": "d2", "p": 0.02, "why": ""}}}
_gs224 = rp180.gate_summary([{"VIID": "1", "작업자": "APPROVE", "_forest": dict(_rec224)},
                             {"VIID": "2", "작업자": "REJECT", "_forest": {"final": "REJECT", "cost": {"judge": {"usd": 0.01}},
                                                                          "gate": {"mode": "record", "would_skip": True, "passed": [], "cut": ["CF"], "missed": ["CF"], "hit_always": [], "asked": 8,
                                                                                   "types": {"CF": {"pass": False, "by": "d2"}}},
                                                                          "ocr": {"engine": "x", "why": "", "images": 3, "same": 2, "miss": 1, "reread": 1, "blind": 1, "secs": 2.0, "missed": ["이미지 2번째: 10℃"],
                                                                                  "cloud": {"images": 1, "miss": 0, "secs": 0.5, "error": ""}}}}])
check("224 요약: 걸렀을 상품 수, 그중 놓쳤을 것, 작업자가 반려한 것, 아꼈을 금액, OCR이 놓친 이미지를 센다",
      _gs224["skip"] == 2 and _gs224["skip_bad"] == 1 and _gs224["skip_worker"] == 1 and _gs224["skip_ids"] == ["2"] and _gs224["saved"] == 14
      and _gs224["ocr"]["blind"] == 1 and _gs224["ocr"]["cloud_images"] == 1 and rp180.gate_summary([{"_forest": {"final": "APPROVE"}}]) is None, _gs224)
if _ox180:
    with tempfile.TemporaryDirectory() as _d224x:
        _res224 = _copy209.deepcopy(_pr180)
        _k224 = next(k for k, v in _res224.items() if isinstance((v.get("legacy") or {}).get("forest"), dict) and v["legacy"]["forest"].get("final"))
        _res224[_k224]["legacy"]["forest"].update(gate=_gs224x, ocr={"engine": "x", "why": "", "images": 3, "same": 2, "miss": 1, "reread": 1, "blind": 1, "secs": 2.0,
                                                                      "missed": ["이미지 2번째: 10℃"], "cloud": {"images": 1, "miss": 0, "secs": 0.5, "error": ""}})
        cb180.current.update(book=_bk180, read=None, saved=None)
        _wb224 = _ox180.load_workbook(rp180.write_results(os.path.join(_d224x, "g.csv"), _res180, _res224, _wk180)[1])
        cb180.current.update(book=None, read=None, saved=None)
        _sum224 = [[v for v in row if v is not None] for row in _wb224["요약"].iter_rows(values_only=True)]
        check("224 엑셀 요약: 문지기 표와 글자 읽기 비교 표가 나온다 (놓쳤을 상품, 다시 읽을 신호도 없던 이미지)",
              ["문지기 (기록만: 판정에는 쓰지 않음)"] in _sum224 and any(r and str(r[0]).strip().startswith("그중 실제 판정이 걸린 것") for r in _sum224)
              and any(r and str(r[0]).strip().startswith("놓쳤는데 다시 읽을 신호도 없던 이미지") for r in _sum224), _sum224[-30:])

_bj223 = open(os.path.join(HERE, "onboard_check", "batch_view.js"), encoding="utf-8").read()
check("223 일괄 표: 신규 방식을 돌렸으면 기존 판정·기존 일치 열, '사람 - 기존' 상자, '신규·기존이 다름' 단추가 없다",
      "기존 판정" not in _bj223 and "사람 - 기존" not in _bj223 and "신규·기존이 다름" not in _bj223 and "<th>이유와 근거</th>" in _bj223 and "O = !N" in _bj223, "")
check("223 일괄 표: 가로 막대가 생기지 않게 긴 글이 칸 안에서 줄을 바꾼다 (진행 안내 글 포함)",
      ".card{box-sizing:border-box;max-width:100%;overflow-wrap:anywhere" in _bj223 and ":host{display:block;max-width:100%;min-width:0;overflow-x:hidden" in _bj223, "")
_w223 = bv211._why({"items": [{"type": "위험물", "reason": "구비서류 2번의 '인화점 23℃'가 기준에 해당",
                              "quotes": [{"q": "인화점 23℃", "where": "구비서류 2번"}, {"q": "제4류 제2석유류", "where": "구비서류 2번"}]}]}, quotes=True)
check("223 일괄 표: 이유와 근거 칸에 근거 구절과 있는 곳을 붙인다 (이유에 이미 적힌 구절은 되풀이하지 않음)",
      "[근거: 구비서류 2번 '제4류 제2석유류']" in _w223 and _w223.count("인화점 23℃") == 1, _w223)
check("223 단건 화면: 신규 판정이 있으면 탭은 요약·문구·이미지·구비서류·상품정보 (판정 자세히·검수유형 탭 없음)",
      "판정 자세히" not in _js222 and 'this.onlyNew() ? OB_TABS.filter(t => t[0] !== "types")' in _js222, "") if "_js222" in dir() else None

check("222 사유: 걸린 유형의 이유는 어디서·무엇을·기준의 무엇에 걸리는지 구체적으로 쓰게 한다",
      "① 어디서" in fr180.PROMPT and "② 무엇을" in fr180.PROMPT and "150자 안쪽" in fr180.PROMPT and "어디의 무엇인지 없는 말로 쓰지 않습니다" in fr180.PROMPT, "")

print()
print(f"{'실패 ' + str(len(fails)) + '건: ' + ', '.join(fails) if fails else '전부 통과'}")
sys.exit(1 if fails else 0)
