// 변환기 시험용 예시 트리. 실제 업무 규칙이 아니다.
CREATE CONSTRAINT dt_id IF NOT EXISTS FOR (d:DecisionNode) REQUIRE d.id IS UNIQUE;

CREATE (a_ok:ActionNode {id:"ACT_OK", verdict:"APPROVE", reason:"등록가능"})
CREATE (a_drop:ActionNode {id:"ACT_DROP", verdict:"DROP", reason:"등록불가"})
CREATE (a_doc:ActionNode {
  id:"ACT_DOC", verdict:"REJECT",
  reason:"서류 보완 필요 // 문자열 안의 빗금은 주석이 아님", rule_id:"A-서류"
})
CREATE (a_orphan:ActionNode {id:"ACT_ORPHAN", verdict:"DROP", reason:"아무도 안 씀"})

// ── A 트리: 값별 분기 + 예외 ──
CREATE (a_root:DecisionNode {
  id:"A_ROOT", category:"A유형", priority:1,
  condition:"A 대상 품목?", field:"a_match",
  description:"null이면 비대상."
})
CREATE (a_grade:DecisionNode {
  id:"A_GRADE", category:"A유형", priority:1,
  condition:"시험 결과?", field:"a_grade"
})
CREATE (exc_a:Exception {
  id:"EXC_A_BANNED", condition:"금지 품목", override:"DROP",
  source:"예시", description:"서류로 대체 불가"
})
CREATE (exc_b:Exception {id:"EXC_A_FREE", condition:"면제 품목", override:"APPROVE"})

CREATE (a_root)-[:IF_TRUE {value:"a_match != null"}]->(a_grade)
CREATE (a_root)-[:IF_FALSE {value:"a_match == null"}]->(a_ok)
CREATE (a_grade)-[:IF_TRUE {value:"안전"}]->(a_ok)
CREATE (a_grade)-[:IF_TRUE {value:"위험"}]->(a_drop)
CREATE (a_grade)-[:IF_TRUE {value:"서류없음"}]->(a_doc)
CREATE (a_grade)-[:HAS_EXCEPTION]->(exc_a)
CREATE (a_grade)-[:HAS_EXCEPTION]->(exc_b)
;

// ── B 트리: 하나라도 참 ──
CREATE (b_root:DecisionNode {id:"B_ROOT", category:"B유형", priority:2, condition:"B 표시 확인?", field:"b_any"})
CREATE (chk1:CheckItem {id:"CHK_B_TEXT", doc_type:"상세페이지", field:"문구", required:true, description:"금지 문구"})
CREATE (chk2:CheckItem {id:"CHK_B_IMG", doc_type:"이미지", field:"표시", required:true, description:"금지 표시"})
CREATE (chk3:CheckItem {id:"CHK_B_UNUSED", doc_type:"기타", field:"x", required:false, description:"연결 안 됨"})
CREATE (b_root)-[:CHECK_ANY]->(chk1)
CREATE (b_root)-[:CHECK_ANY]->(chk2)
CREATE (b_root)-[:ANY_TRUE]->(a_doc)
CREATE (b_root)-[:ALL_FALSE]->(a_ok)

// ── C 트리: 이어서 검사하다가 끊김 ──
CREATE (c_root:DecisionNode {id:"C_ROOT", category:"공통", priority:0, condition:"판매 취소?", field:"c_cancel"})
CREATE (c_cross:DecisionNode {id:"C_CROSS", category:"공통", priority:0, condition:"다른 유형도 확인?", field:"c_cross", description:"교차 확인"})
CREATE (c_root)-[:IF_TRUE {value:"취소"}]->(a_doc)
CREATE (c_root)-[:NEXT_CHECK]->(c_cross)

CREATE (:Keyword {id:"KW1", text:"냉동", class:"DROP"})
CREATE (:Keyword {id:"KW2", text:"실온", class:"APPROVE"})
