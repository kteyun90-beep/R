"""Decision Tree 사이퍼 파일(.cypher) → 엔진 규칙 JSON 변환.

변환하면서 기존 트리의 구멍을 찾아 리포트한다:
  - 끊긴 노드: 들어오는 연결은 있는데 나가는 연결이 없어 판정 없이 끝나는 노드
  - 그 외 경로가 없는 분기: 정해진 값이 아니면 갈 곳이 없는 노드
  - 안 쓰이는 정의: 어디에도 연결되지 않은 체크항목, 예외, 판정

읽는 문법 (Neo4j CREATE 문):
  CREATE (var:Label {key:"값", n:1, b:true})
  CREATE (a)-[:REL {value:"값"}]->(b)
노드 라벨: DecisionNode, ActionNode, CheckItem, Exception, DocTemplate. 그 밖의 라벨은 data로 옮긴다.
관계: FIRST_CHECK, NEXT_CHECK, HAS_SPECIAL(이어서 검사) / IF_TRUE, IF_FALSE(값별 분기) /
      CHECK_ANY + ANY_TRUE + ALL_FALSE(하나라도 참) / REQUIRES_DOC, USES_TEMPLATE(참고 정보) / HAS_EXCEPTION(예외)

변환된 규칙은 제품의 "facts" 묶음을 읽는다:
  facts.<DecisionNode의 field>   값별 분기에 쓰는 문자열 (관계의 value와 정확히 같아야 함)
                                 관계의 value가 "x != null" / "x == null" 이면 facts.x 에 값이 있는지만 본다
  facts.<CheckItem id>           true / false
  facts.<Exception id>           true / false
어떤 fact가 필요한지는 facts 계약 파일로 따로 내보낸다.
"""
from __future__ import annotations

import json
import re

from .engine import ACTION_VERDICTS, validate_rules

_STR = r'"(?:[^"\\]|\\.)*"'
_PROPS = rf'\{{((?:[^{{}}"]|{_STR})*)\}}'
NODE_RE = re.compile(rf'CREATE\s*\(\s*(\w*)\s*:\s*(\w+)\s*{_PROPS}\s*\)', re.S)
EDGE_RE = re.compile(
    rf'CREATE\s*\(\s*(\w+)\s*\)\s*-\s*\[\s*:\s*(\w+)\s*(?:{_PROPS})?\s*\]\s*->\s*\(\s*(\w+)\s*\)', re.S)
PROP_RE = re.compile(rf'(\w+)\s*:\s*({_STR}|-?\d+(?:\.\d+)?|true|false|null)')

FLOW = {"FIRST_CHECK", "NEXT_CHECK", "HAS_SPECIAL"}
BRANCH = {"IF_TRUE", "IF_FALSE"}
INFO = {"REQUIRES_DOC", "USES_TEMPLATE"}
NULL_RE = re.compile(r"^\s*(\w+)\s*(!=|==)\s*null\s*$")
KNOWN = FLOW | BRANCH | INFO | {"CHECK_ANY", "ANY_TRUE", "ALL_FALSE", "HAS_EXCEPTION"}


def _strip_comments(text: str) -> str:
    out = []
    for line in text.splitlines():
        in_str, i, cut = False, 0, len(line)
        while i < len(line):
            ch = line[i]
            if ch == "\\" and in_str:
                i += 2
                continue
            if ch == '"':
                in_str = not in_str
            elif not in_str and line.startswith("//", i):
                cut = i
                break
            i += 1
        out.append(line[:cut])
    return "\n".join(out)


def _props(raw) -> dict:
    out = {}
    for k, v in PROP_RE.findall(raw or ""):
        if v.startswith('"'):
            try:
                out[k] = json.loads(v)
            except ValueError:
                out[k] = v[1:-1]
        elif v in ("true", "false"):
            out[k] = v == "true"
        elif v == "null":
            out[k] = None
        else:
            out[k] = float(v) if "." in v else int(v)
    return out


def parse(text: str) -> dict:
    text = _strip_comments(text)
    nodes, anon = {}, []
    for var, label, raw in NODE_RE.findall(text):
        item = {"label": label, "props": _props(raw)}
        if var:
            nodes[var] = item
        else:
            anon.append(item)
    edges = [(a, rel, _props(raw), b) for a, rel, raw, b in EDGE_RE.findall(text)]
    creates = len(re.findall(r"\bCREATE\b(?!\s+(?:CONSTRAINT|INDEX))", text))
    return {"nodes": nodes, "anon": anon, "edges": edges,
            "unparsed": creates - len(nodes) - len(anon) - len(edges)}


def _hold(rule_id, message):
    return {"verdict": "HOLD", "rule_id": rule_id, "message": message}


def convert(text: str, patch: dict | None = None, version: str = "") -> tuple:
    """(rules, report, facts 계약)을 돌려준다."""
    g = parse(text)
    nodes, edges = g["nodes"], g["edges"]
    by_label = lambda lb: {v: n for v, n in nodes.items() if n["label"] == lb}
    dn, an, ci, exn = by_label("DecisionNode"), by_label("ActionNode"), by_label("CheckItem"), by_label("Exception")
    nid = lambda var: nodes[var]["props"].get("id", var)

    report = {"problems": [], "dead_ends": [], "no_else": [], "null_pass": [], "else_pass": [], "legacy_skip": [], "always": [], "unused": [], "unparsed": g["unparsed"]}
    facts = {"present": {}, "switch": {}, "checks": {}, "exceptions": {}}
    used = set()

    out_edges = {}
    for a, rel, props, b in edges:
        for var in (a, b):
            if var not in nodes:
                report["problems"].append(f"정의되지 않은 변수 '{var}' ({a} -[{rel}]-> {b})")
        if rel not in KNOWN:
            report["problems"].append(f"모르는 관계 {rel} ({a} -> {b}), 무시함")
        out_edges.setdefault(a, []).append((rel, props, b))

    def target(var, where):
        used.add(var)
        if var in an:
            p = an[var]["props"]
            v = p.get("verdict")
            if v not in ACTION_VERDICTS:
                report["problems"].append(f"{nid(var)}: 판정 값이 이상함 ({v!r})")
                return _hold(nid(var), f"규칙 오류: 판정 값 {v!r}")
            return {"verdict": v, "rule_id": p.get("rule_id", nid(var)), "message": p.get("reason", "")}
        if var in dn:
            return nid(var)
        report["problems"].append(f"{where}: '{var}'는 판정이나 분기 노드가 아님")
        return _hold(where, f"규칙 오류: {var}로 갈 수 없음")

    built = {}        # node id -> node def
    children = {}     # node id -> 다음 노드 id들 (도달 여부 계산용)

    for var, n in dn.items():
        p, me = n["props"], nid(var)
        es = out_edges.get(var, [])
        base = {"label": p.get("condition", me)}
        parts = []

        # 예외, 참고 정보
        for rel, props, b in es:
            if rel == "HAS_EXCEPTION" and b in exn:
                used.add(b)
                e = exn[b]["props"]
                ov = e.get("override")
                if ov not in ACTION_VERDICTS:
                    report["problems"].append(f"{nid(b)}: 예외 override 값이 이상함 ({ov!r})")
                    continue
                base.setdefault("exceptions", []).append(
                    {"id": nid(b), "fact": f"facts.{nid(b)}", "verdict": ov,
                     "message": e.get("condition", "") + (" → " + e["description"] if e.get("description") else "")})
                facts["exceptions"][nid(b)] = {"node": me, "condition": e.get("condition", ""), "override": ov}
            elif rel in INFO and b in nodes:
                used.add(b)
                base.setdefault("requires", []).append({"id": nid(b), **nodes[b]["props"]})

        # 값별 분기
        cases, else_target, else_key = {}, None, None
        for rel, props, b in es:
            if rel in BRANCH:
                key = str(props.get("value", "true" if rel == "IF_TRUE" else "false"))
                if key in cases:
                    report["problems"].append(f"{me}: 같은 값 '{key}'로 가는 연결이 둘 이상")
                cases[key] = target(b, me)
                if rel == "IF_FALSE":
                    if else_target is not None:
                        report["problems"].append(f"{me}: IF_FALSE가 둘 이상")
                    else_target, else_key = cases[key], key

        # 기존 엔진의 실행 순서: 예외 → CHECK_ANY → FIRST_CHECK → IF_TRUE → IF_FALSE → NEXT_CHECK, 처음 걸린 것 하나만.
        rels = {rel for rel, _, _ in es}
        if "FIRST_CHECK" in rels and rels & BRANCH:
            report["legacy_skip"].append(f"{me}: FIRST_CHECK가 있어 IF 분기({', '.join(cases)})는 기존 엔진에서 평가되지 않음")
        if "NEXT_CHECK" in rels and (rels & {"IF_FALSE", "FIRST_CHECK", "CHECK_ANY"}):
            nxt = ", ".join(nid(b) for rel, _, b in es if rel == "NEXT_CHECK")
            report["legacy_skip"].append(f"{me}: 다른 분기가 항상 먼저 걸려 NEXT_CHECK({nxt})가 기존 엔진에서 실행되지 않음")
        nulls = {k: NULL_RE.match(k) for k in cases}
        if cases and all(nulls.values()) and len({m.group(1) for m in nulls.values()}) == 1:
            # 'x != null' / 'x == null' 은 값 비교가 아니라 "값이 있는가"로 옮긴다.
            field = next(iter(nulls.values())).group(1)
            side = {m.group(2): cases[k] for k, m in nulls.items()}
            parts.append({"if": {"present": f"facts.{field}"},
                          "then": side.get("!=", _hold(f"{me}:그외", "규칙 미완성: 값이 있을 때 갈 곳 없음")),
                          "else": side.get("==", _hold(f"{me}:그외", "규칙 미완성: 값이 없을 때 갈 곳 없음"))})
            facts["present"][field] = {"node": me, "description": p.get("description", "")}
            if isinstance(side.get("=="), dict) and side["=="]["verdict"] == "APPROVE":
                report["null_pass"].append(f"{me} ({field}): 값이 null이면 다른 확인 없이 통과")
        elif cases:
            field = p.get("field", me)
            # 기존 엔진에서 IF_FALSE는 "IF_TRUE 값이 하나도 안 맞으면" 가는 길이다 (값 비교 아님).
            else_t = else_target
            default = else_t if else_t is not None else _hold(f"{me}:그외", f"규칙에 없는 값 ({p.get('condition', field)})")
            parts.append({"switch": f"facts.{field}", "cases": cases, "default": default})
            if isinstance(else_t, dict) and else_t.get("verdict") == "APPROVE":
                report["else_pass"].append(f"{me} ({field}): {', '.join(k for k in cases if k != else_key)} 가 아니면 모두 통과")
            f = facts["switch"].setdefault(field, {"nodes": [], "values": [], "description": p.get("description", "")})
            f["nodes"].append(me)
            f["values"] = sorted(set(f["values"]) | set(cases))
            if not any(rel == "IF_FALSE" for rel, _, _ in es):
                report["no_else"].append(f"{me} ({field}): {', '.join(cases)} 말고는 갈 곳 없음 (기존 엔진은 판정 없이 다음 트리로 넘어감)")

        # 하나라도 참
        items = [b for rel, _, b in es if rel == "CHECK_ANY"]
        if items:
            any_t = [b for rel, _, b in es if rel == "ANY_TRUE"]
            all_f = [b for rel, _, b in es if rel == "ALL_FALSE"]
            for b in items:
                used.add(b)
                facts["checks"][nid(b)] = {"node": me, **{k: v for k, v in nodes.get(b, {"props": {}})["props"].items() if k != "id"}}
            if len(any_t) != 1 or len(all_f) != 1:
                report["problems"].append(f"{me}: CHECK_ANY에는 ANY_TRUE와 ALL_FALSE가 하나씩 필요")
            parts.append({
                "if": {"any": [{"true": f"facts.{nid(b)}"} for b in items]},
                "then": target(any_t[0], me) if any_t else _hold(me, "규칙 미완성: ANY_TRUE 없음"),
                "else": target(all_f[0], me) if all_f else _hold(me, "규칙 미완성: ALL_FALSE 없음"),
            })

        # 이어서 검사
        seq = [target(b, me) for rel, _, b in es if rel in FLOW]

        if not parts and not seq:
            report["dead_ends"].append(f"{me}: {p.get('condition', '')} {p.get('description', '')}".strip())
            built[me] = {**base, "each": [_hold(f"{me}:미완성", f"규칙 미완성: '{p.get('condition', me)}' 이후 연결 없음")]}
        elif len(parts) == 1 and not seq:
            built[me] = {**base, **parts[0]}
        elif not parts:
            built[me] = {**base, "each": seq}
        else:
            subs = []
            for i, part in enumerate(parts, 1):
                sid = f"{me}#{i}"
                built[sid] = {"label": base["label"], **part}
                subs.append(sid)
            built[me] = {**base, "each": subs + seq}

    # patch: 사람이 정한 보완을 덮어쓴다
    for node_id, pz in ((patch or {}).get("nodes") or {}).items():
        if "new" in pz:  # 사이퍼에 없는 노드를 새로 만든다 (다른 노드의 replace에서 이름으로 가리킨다)
            built[node_id] = dict(pz["new"])
            continue
        if node_id not in built:
            report["problems"].append(f"patch: 없는 노드 {node_id}")
            continue
        if "replace" in pz:
            r = pz["replace"]
            built[node_id] = {"label": built[node_id].get("label", node_id),
                              **({"each": [r]} if "verdict" in r else r)}
            report["dead_ends"] = [d for d in report["dead_ends"] if not d.startswith(node_id + ":")]
            continue
        sw = next((built[k] for k in (node_id, f"{node_id}#1") if "switch" in built.get(k, {})), None)
        if sw is None:
            report["problems"].append(f"patch: {node_id}는 값별 분기가 아니라 default/cases를 쓸 수 없음")
            continue
        sw["cases"].update(pz.get("cases") or {})
        if "default" in pz:
            sw["default"] = pz["default"]
            report["no_else"] = [d for d in report["no_else"] if not d.startswith(node_id + " ")]

    def kids(node):
        ts = list(node.get("each", []))
        ts += list(node.get("cases", {}).values()) + [node.get(k) for k in ("default", "then", "else")]
        return [t for t in ts if isinstance(t, str)]

    for k, node in built.items():
        children[k] = kids(node)
    has_parent = {c for cs in children.values() for c in cs}
    roots = [nid(v) for v in dn if nid(v) not in has_parent]

    checks = []
    covered = set()
    for root in roots:
        reach, stack = set(), [root]
        while stack:
            k = stack.pop()
            if k in reach or k not in built:
                continue
            reach.add(k)
            stack += children[k]
        covered |= reach
        p = next(n["props"] for v, n in dn.items() if nid(v) == root)
        checks.append({
            "id": root, "name": f"{p.get('category', root)} ({root})", "priority": p.get("priority", 99),
            "triggers": [{"label": "항상 검사", "when": {"always": True}}],
            "start": root, "nodes": {k: built[k] for k in built if k in reach},
        })
    checks.sort(key=lambda c: (c["priority"], c["id"]))
    # patch: 트리별 대상 신호 (기존 엔진은 트리 진입 조건이 코드에 있어 사이퍼에 없다)
    for cid, cz in ((patch or {}).get("checks") or {}).items():
        c = next((x for x in checks if x["id"] == cid), None)
        if c is None:
            report["problems"].append(f"patch: 없는 트리 {cid}")
            continue
        if "triggers" in cz:
            c["triggers"] = cz["triggers"]
        if "name" in cz:
            c["name"] = cz["name"]
        if "exemptions" in cz:
            c["exemptions"] = cz["exemptions"]
    # patch: 대상이 아닌 유형 표 → 해당 트리의 면제로 펼친다
    for row in (patch or {}).get("out_of_scope") or []:
        for cid in row.get("checks", []):
            c = next((x for x in checks if x["id"] == cid), None)
            if c is None:
                report["problems"].append(f"patch out_of_scope {row.get('id')}: 없는 트리 {cid}")
                continue
            c.setdefault("exemptions", []).append(
                {"id": "EXM_" + row["id"], "when": {"true": "facts.oos_" + row["id"]}, "reason": row["reason"]})
    for c in checks:
        if c["triggers"] == [{"label": "항상 검사", "when": {"always": True}}] and patch is not None:
            report["always"].append(c["id"])
    for k in built.keys() - covered:
        report["problems"].append(f"{k}: 어느 트리에서도 도달하지 않음 (순환 연결 가능성)")

    for lb, group in (("판정", an), ("체크항목", ci), ("예외", exn)):
        for var in group:
            if var not in used:
                report["unused"].append(f"{lb} {nid(var)}")

    data = {}
    for item in g["anon"] + [n for v, n in nodes.items() if n["label"] not in
                              ("DecisionNode", "ActionNode", "CheckItem", "Exception", "DocTemplate")]:
        data.setdefault(item["label"], []).append(item["props"])

    rules = {"version": version or "from-cypher", "checks": checks, "data": data}
    if checks:
        report["warnings"] = validate_rules(rules)
    else:
        report["problems"].append("DecisionNode를 하나도 찾지 못함")
    return rules, report, facts


def report_text(rules, report, facts) -> str:
    L = [f"검사 트리 {len(rules['checks'])}개: " + ", ".join(c["id"] for c in rules["checks"]),
         f"필요한 fact: 값 유무 {len(facts['present'])}개, 값별 분기 {len(facts['switch'])}개, 체크항목 {len(facts['checks'])}개, 예외 {len(facts['exceptions'])}개"]
    if report["unparsed"]:
        L.append(f"[주의] 읽지 못한 CREATE 문 {report['unparsed']}개 (작은따옴표 문자열이나 다른 문법일 수 있음)")

    def section(title, rows):
        L.append("")
        L.append(f"■ {title}: {len(rows)}건")
        L.extend("  - " + r for r in rows)

    section("끊긴 노드 (판정 없이 끝남, 지금은 HOLD로 처리)", report["dead_ends"])
    section("null이면 바로 통과하는 관문 (신호 하나가 틀리면 검사 전체가 빠짐)", report["null_pass"])
    section("그 외 값이 모두 통과로 가는 분기 (값이 조금만 달라도 통과)", report["else_pass"])
    section("기존 엔진에서 실행되지 않는 경로 (새 엔진은 모두 검사)", report["legacy_skip"])
    if report.get("always"):
        section("대상 신호 없이 모든 제품에 검사하는 트리", report["always"])
    section("IF_FALSE 없는 분기 (다른 값이 오면 HOLD)", report["no_else"])
    section("안 쓰이는 정의", report["unused"])
    section("문제", report["problems"])
    return "\n".join(L)
