"""누락 방지 성질 자가 테스트.  실행: python selftest.py  (온보딩 폴더에서)"""
import csv
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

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
check("11 중복 저촉 모두 표시", by(r, "A_ROOT")["verdict"] == "DROP" and by(r, "B_ROOT")["verdict"] == "REJECT"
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
    check("15 이미지 분석 누락 → '표시 없음'이 아니라 확인 불가", "vision" in p5["failed_sources"]
          and "label_hazard_mark" in p5["unknown"] and p1["facts"].get("label_hazard_mark") == "위험물표시 없음",
          (p5["failed_sources"], p5["unknown"]))
    p6 = leg.product({"viid": "6"}, SPEC)
    check("15 이미지의 위험물 유별 표기를 찾음", p6["facts"].get("label_hazard_mark") == "위험물표시 있음", p6["facts"])
    eng = Engine({"version": "t", "checks": [{"id": "A", "triggers": [{"label": "항상", "when": {"always": True}}],
                  "start": "n", "nodes": {"n": {"switch": "facts.label_hazard_mark", "cases": {"x": {"verdict": "APPROVE", "rule_id": "r", "message": "m"}},
                                               "default": {"verdict": "APPROVE", "rule_id": "r", "message": "m"}}}}]})
    r5 = eng.run(p5)
    check("15 비운 이유가 HOLD 사유에 실림", r5["final"] == "HOLD" and "분석 안 됨" in json.dumps(r5, ensure_ascii=False), r5)
    n = lb.write_workers([{"viid": "1", "result": "reject", "rg_cat": "DG/TG"}, {"viid": "2", "result": "APPROVE", "rg_cat": "DG/TG"},
                          {"viid": "3"}], os.path.join(d, "w.csv"))
    alias = cmp.load_alias(None)
    alias.update(json.loads(json.dumps(lb.WORKER_ALIAS)))
    ws = cmp.load_workers(os.path.join(d, "w.csv"), alias)
    check("15 작업자 정답 CSV", n == 2 and ws["1"] == {"verdict": "REJECT", "checks": {"DG_ROOT"}}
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
check("18 작업자 표기 통일", _w == {"1234567890": {"verdict": "REJECT", "checks": {"DG_ROOT"}}}, _w)

# 19. 유해물질(TG)은 검수 대상 품목만. '검수 불필요' 품목은 MSDS가 없다고 HOLD하지 않는다
with tempfile.TemporaryDirectory() as d:
    _leg = lb.Legacy(os.path.join(HERE, "tests", "fake_engine"), d, allow_api=True)
    _p7, _p1 = _leg.product({"viid": "7"}, SPEC), _leg.product({"viid": "1"}, SPEC)
check("19 검수 불필요 품목: DG 신호는 있고 TG 대상은 아님", _p7["facts"].get("gate_DG") is True
      and _p7["facts"].get("gate_TG") is False and _p7["facts"].get("dg_verdict") == "APPROVE", _p7["facts"])
check("19 검수 대상 품목은 TG 대상", _p1["facts"].get("gate_TG") is True, _p1["facts"])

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

# 22. 고압가스: 글자 추측만으로 잡힌 일반 용기 스프레이는 이미지로 다시 확인해 면제
_hp = lb.hpg_plain_container
_no, _can = [{"aerosol_can": False}, {"aerosol_can": False}], [{"aerosol_can": False}, {"aerosol_can": True}]
check("22 플라스틱 병 스프레이는 면제", _hp(["gemini_aerosol:섬유탈취제"], _no, "섬유탈취 스프레이 500ml", "트리거 분사")[0] is True)
check("22 캔 형태·가스 문구·다른 근거가 있으면 면제하지 않음",
      _hp(["gemini_aerosol:x"], _can, "스프레이", "")[0] is False
      and _hp(["gemini_aerosol:x"], _no, "스프레이", "LPG 함유")[0] is False
      and _hp(["keyword:에어로졸"], _no, "스프레이", "")[0] is False
      and _hp(["gemini_aerosol:x", "vision_ghs+aerosol"], _no, "스프레이", "")[0] is False
      and _hp([], _no, "스프레이", "")[0] is False)
check("22 라이터는 캔 모양이 아니어도 면제하지 않음", _hp(["gemini_aerosol:x"], _no, "가스 라이터", "")[0] is False
      and _hp(["gemini_aerosol:x"], [{"aerosol_can": False, "lighter_type": "gas"}], "점화기", "")[0] is False)
check("22 이미지를 다 못 읽었으면 확정하지 않음", _hp(["gemini_aerosol:x"], _no, "스프레이", "", "5장 중 2장")[0] is None
      and _hp(["gemini_aerosol:x"], [], "스프레이", "")[0] is None and _hp(["gemini_aerosol:x"], [{}], "스프레이", "")[0] is None)

# 23. 그림문자 종류는 이미지 분석 AI에게 묻는다
_q = lb.add_ghs_question('{\n  "ghs": true/false,\n  "summary": "x"\n}\nJSON만 답변하세요.')
check("23 질문에 그림문자 종류 항목 추가, 두 번 넣지 않음", '"ghs_types"' in _q and "gas_cylinder" in _q
      and _q.index('"ghs_types"') < _q.index('"summary"') and _q.endswith("JSON만 답변하세요.") and lb.add_ghs_question(_q) == _q)
check("23 답 정리: 모르는 값은 버리고, 형식이 틀리면 확인 불가", lb.clean_ghs_types(["Flame", "x"]) == ["flame"]
      and lb.clean_ghs_types([]) == [] and lb.clean_ghs_types("flame") is None)
check("23 OpenCV 가스실린더 근거: AI가 느낌표라고 하면 면제, 가스실린더라고 하면 유지, 못 물었으면 확정 안 함",
      _hp(["opencv_ghs04:x"], _no, "섬유탈취 스프레이", "", "", {"exclamation"})[0] is True
      and _hp(["opencv_ghs04:x"], _no, "스프레이", "", "", {"gas_cylinder"})[0] is False
      and _hp(["gemini_aerosol:x"], _no, "스프레이", "", "", {"gas_cylinder"})[0] is False
      and _hp(["opencv_ghs04:x"], _no, "스프레이", "", "", None)[0] is None)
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

print()
print(f"{'실패 ' + str(len(fails)) + '건: ' + ', '.join(fails) if fails else '전부 통과'}")
sys.exit(1 if fails else 0)
