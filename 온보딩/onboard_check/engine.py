"""누락 없는 판정 엔진.

- 규칙 파일의 모든 검사 유형을 제품마다 항상 돌린다. 순서나 우선순위로 건너뛰지 않는다.
- 조건은 참 / 거짓 / 모름(Unknown) 3값으로 평가한다. 모르면 HOLD(사람 확인)이고, APPROVE가 되지 않는다.
- 유형마다 결과가 하나씩 반드시 남고, 빠지면 CoverageError로 멈춘다.

표준 라이브러리만 쓴다. 네트워크를 쓰지 않으므로 Lambda 안팎, 로컬 어디서든 같은 결과가 나온다.

제품 입력 (JSON 한 건):
    {"id": "P-1",
     "fields": {"name": "...", "notice": "...", ...},     # 상품 정보
     "llm": {...}, "vision": {...}, "docs": {...},         # 출처별 신호 (이름은 자유)
     "sources": {"vision": "FAILED"}}                      # OK가 아닌 출처만 적어도 된다

경로 "llm.medical_device"는 product["llm"]["medical_device"]를 뜻한다.
키가 없으면 모름, 값이 null이면 '없음'이라는 확정 값으로 본다.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field

# 등록불가(DROP)와 반려(REJECT)가 같이 나오면 등록불가가 최종 (업무 기준: 서류를 내도 팔 수 없으면 등록불가). 반려 사유도 결과에 남김
SEVERITY = {"NA": 0, "APPROVE": 1, "HOLD": 2, "REJECT": 3, "DROP": 4}
ACTION_VERDICTS = {"APPROVE", "HOLD", "REJECT", "DROP"}
OPS = {"always", "all", "any", "not", "eq", "in", "true", "present", "regex", "text_any"}
MAX_DEPTH = 200


class RuleError(ValueError):
    """규칙 파일이 잘못됨."""


class CoverageError(RuntimeError):
    """어떤 검사 유형의 결과가 빠짐. 이 오류가 나면 판정을 내보내면 안 된다."""


class Unknown:
    """값을 알 수 없음. 참/거짓으로 쓰면 오류가 나도록 해서 실수로 False 취급되는 것을 막는다."""

    __slots__ = ("path", "reason", "source_failed")

    def __init__(self, path: str, reason: str, source_failed: bool = False):
        self.path, self.reason, self.source_failed = path, reason, source_failed

    def __bool__(self):
        raise TypeError(f"Unknown({self.path})을 참/거짓으로 쓰면 안 됨")

    def __repr__(self):
        return f"Unknown({self.path}: {self.reason})"


def _is_unknown(v) -> bool:
    return isinstance(v, Unknown)


def _k_all(vals):
    if any(v is False for v in vals):
        return False
    unk = [v for v in vals if _is_unknown(v)]
    return unk[0] if unk else True


def _k_any(vals):
    if any(v is True for v in vals):
        return True
    unk = [v for v in vals if _is_unknown(v)]
    return unk[0] if unk else False


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)):
        return "\n".join(_text(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


_WORD_EDGE = r"[0-9A-Za-z가-힣]"


def _word_re(word: str) -> re.Pattern:
    # 한 글자 키워드는 앞뒤가 글자가 아닐 때만 맞춘다 (오탐 방지).
    w = re.escape(word)
    if len(word) == 1:
        return re.compile(rf"(?<!{_WORD_EDGE}){w}(?!{_WORD_EDGE})", re.I)
    return re.compile(w, re.I)


@dataclass
class Finding:
    rule_id: str
    verdict: str
    message: str
    unknown: bool = False


@dataclass
class CheckResult:
    check: str
    name: str
    applicable: str              # YES / NO / UNKNOWN
    verdict: str                 # NA / APPROVE / HOLD / REJECT / DROP
    findings: list = field(default_factory=list)
    signals: list = field(default_factory=list)   # 대상으로 본 근거
    why_not: str = ""                              # 해당없음 근거
    path: list = field(default_factory=list)       # 지나간 트리 노드
    notes: list = field(default_factory=list)
    exempt: bool = False
    degraded: bool = False       # 수집 실패나 모르는 값 때문에 확정하지 못함


class _Ctx:
    def __init__(self, product: dict):
        self.p = product
        self.sources = product.get("sources") or {}

    def get(self, path: str):
        head, *rest = path.split(".")
        status = self.sources.get(head, "OK")
        if status != "OK":
            return Unknown(path, f"{head} 수집 상태 {status}", source_failed=True)
        if head not in self.p:
            return Unknown(path, f"{head} 없음")
        cur = self.p[head]
        for k in rest:
            if isinstance(cur, dict) and k in cur:
                cur = cur[k]
            else:
                why = self.p.get("unknown")
                why = why.get(k) if isinstance(why, dict) and len(rest) == 1 else None
                return Unknown(path, str(why) if why else "값 없음")
        return cur

    def ev(self, c):
        (op, arg), = c.items()
        if op == "always":
            return True
        if op == "all":
            return _k_all([self.ev(x) for x in arg])
        if op == "any":
            return _k_any([self.ev(x) for x in arg])
        if op == "not":
            v = self.ev(arg)
            return v if _is_unknown(v) else (not v)
        if op == "eq":
            v = self.get(arg[0])
            return v if _is_unknown(v) else v == arg[1]
        if op == "in":
            v = self.get(arg[0])
            if _is_unknown(v):
                return v
            if isinstance(v, list):
                return any(x in arg[1] for x in v)
            return v in arg[1]
        if op == "true":
            v = self.get(arg)
            return v if _is_unknown(v) else v is True
        if op == "present":
            v = self.get(arg)
            return v if _is_unknown(v) else v not in (None, "", [], {})
        if op == "regex":
            v = self.get(arg[0])
            return v if _is_unknown(v) else bool(re.search(arg[1], _text(v)))
        if op == "text_any":
            texts, unknowns = [], []
            for p in arg["paths"]:
                v = self.get(p)
                (unknowns if _is_unknown(v) else texts).append(v if _is_unknown(v) else _text(v))
            blob = "\n".join(texts)
            if any(_word_re(w).search(blob) for w in arg["words"]):
                return True
            # 일부 출처를 못 봤으면 '없다'고 단정하지 않는다.
            return unknowns[0] if unknowns else False
        raise RuleError(f"모르는 연산자: {op}")


def _case_key(v) -> str:
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "null"
    return str(v)


def _sev(verdict: str) -> int:
    return SEVERITY[verdict]


PATCH_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "legacy_patch.json")


def stale_rules(rules, patch_path=None):
    """규칙 보완 파일(rules/legacy_patch.json)에 있는 규칙 이름 가운데, 지금 쓰는 판정 규칙에 없는 것 → 목록.

    판정 규칙(local/rules.json)은 convert로 만든다. 보완 파일만 새로 받고 convert를 다시 돌리지 않으면 새 규칙
    (예: 쌀·잡곡 배너 없음 반려)이 아무 표시 없이 빠진 채로 판정된다. 그 상태를 알아내는 용도다."""
    if not str(rules.get("version", "")).startswith("from-cypher"):
        return []  # convert로 만든 규칙만 본다 (예제 규칙 등은 보완 파일과 무관)
    try:
        with open(patch_path or PATCH_PATH, encoding="utf-8") as f:
            patch = f.read()
    except OSError:
        return []
    have = json.dumps(rules, ensure_ascii=False)
    ids = sorted(set(re.findall(r'"(?:id|rule_id)":\s*"([^"]+)"', patch)))
    # convert는 '대상 아님' 표의 이름 앞에 말을 붙여 넣는다 ("EXM_이름", facts.oos_이름) → 그 모양도 있는 것으로 친다
    return [i for i in ids if not any(x in have for x in (f'"{i}"', f'_{i}"', f'.{i}"'))]


def heal_rules(rules, patch_path=None):
    """판정 규칙에 빠져 있는 '예외 규칙'을 보완 파일에서 바로 채운다 → 채운 규칙 이름 목록.

    보완 파일(rules/legacy_patch.json)만 새로 받고 convert를 다시 돌리지 않으면 새 예외(예: 쌀·잡곡 배너 없음 반려)가
    빠진 채 판정된다. 예외는 '이 사실이 참이면 이 판정'이라는 한 줄이라, 같은 이름의 단계가 규칙에 있으면 그대로 붙여도 안전하다.
    단계 구조를 바꾸는 보완(새 단계, 분기 교체)은 여기서 건드리지 않는다 → 그런 것은 stale_rules 알림대로 convert가 필요하다."""
    if not str(rules.get("version", "")).startswith("from-cypher"):
        return []
    try:
        with open(patch_path or PATCH_PATH, encoding="utf-8") as f:
            patch = json.load(f)
    except (OSError, ValueError):
        return []
    done = []
    for node_id, pz in list((patch.get("nodes") or {}).items()) + list((patch.get("checks") or {}).items()):
        if not isinstance(pz, dict):
            continue
        exs = (pz.get("replace") or {}).get("exceptions") if isinstance(pz.get("replace"), dict) else None
        for ex in exs or []:
            if not (isinstance(ex, dict) and ex.get("id") and ex.get("fact") and ex.get("verdict")):
                continue
            for check in rules.get("checks") or []:
                node = (check.get("nodes") or {}).get(node_id)
                if isinstance(node, dict) and not any(e.get("id") == ex["id"] for e in node.get("exceptions") or []):
                    node.setdefault("exceptions", []).append(dict(ex))
                    done.append(ex["id"])
    return done


class Engine:
    def __init__(self, rules: dict):
        try:
            self.healed = heal_rules(rules)
        except Exception:
            self.healed = []
        validate_rules(rules)
        self.rules = rules
        self.checks = rules["checks"]
        self.applied = ""   # 적용 상태 한 줄 (수정 176). 실행하는 쪽이 채우면 결과마다 들어간다
        try:
            self.stale = stale_rules(rules)
        except Exception:
            self.stale = []

    @classmethod
    def from_file(cls, path) -> "Engine":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    # ---- 한 유형 ----
    def _walk(self, ctx, check, target, path, depth=0):
        if depth > MAX_DEPTH:
            raise RuleError(f"{check['id']}: 트리가 너무 깊거나 순환함")
        if isinstance(target, dict):
            return [Finding(target.get("rule_id", check["id"]), target["verdict"], target.get("message", ""))]
        node = check["nodes"][target]
        path.append(target)
        label = node.get("label", target)
        hold_id = node.get("rule_id", f"{check['id']}:{target}")

        # 예외: 확실히 참일 때만 판정을 바꾼다. 더 무거운 쪽으로 바꾸는 예외를 확인하지 못하면 HOLD를 남긴다.
        pre = []
        for ex in node.get("exceptions", []):
            v = ctx.get(ex["fact"])
            if v is True:
                return [Finding(ex["id"], ex["verdict"], "예외 적용: " + ex.get("message", ""))]
            if _is_unknown(v) and ex["verdict"] in ("DROP", "REJECT"):
                pre.append(Finding(ex["id"], "HOLD",
                                   f"예외 확인 불가({ex.get('message', '')}): {v.path} {v.reason}", unknown=True))

        if "each" in node:
            # 하위 항목을 모두 확인하고 결과를 모은다. 하나가 통과해도 다른 위반을 덮지 않는다.
            out = []
            for t in node["each"]:
                out += self._walk(ctx, check, t, path, depth + 1)
            return pre + out
        if "switch" in node:
            v = ctx.get(node["switch"])
            if _is_unknown(v):
                return pre + [Finding(hold_id, "HOLD", f"판단 불가({label}): {v.path} {v.reason}", unknown=True)]
            key = _case_key(v)
            if key in node["cases"]:
                return pre + self._walk(ctx, check, node["cases"][key], path, depth + 1)
            d = node["default"]
            if isinstance(d, dict):
                # 규칙에 없는 값은 조용히 넘기지 않고 값을 그대로 남긴다.
                return pre + [Finding(d.get("rule_id", hold_id), d["verdict"],
                                      f"{d.get('message', '')} [{label} 값: {key}]", unknown=d["verdict"] == "HOLD")]
            return pre + self._walk(ctx, check, d, path, depth + 1)
        v = ctx.ev(node["if"])
        if _is_unknown(v):
            return pre + [Finding(hold_id, "HOLD", f"판단 불가({label}): {v.path} {v.reason}", unknown=True)]
        return pre + self._walk(ctx, check, node["then" if v else "else"], path, depth + 1)

    def run_check(self, ctx: _Ctx, check: dict) -> CheckResult:
        cid, name = check["id"], check.get("name", check["id"])
        trig = [(t.get("label", "신호"), ctx.ev(t["when"])) for t in check["triggers"]]
        hits = [label for label, v in trig if v is True]
        unk = [(label, v) for label, v in trig if _is_unknown(v)]

        if hits:
            applicable = "YES"
        elif unk:
            applicable = "UNKNOWN"
        else:
            return CheckResult(cid, name, "NO", "NA",
                               why_not="확인한 신호 모두 아님: " + ", ".join(label for label, _ in trig))

        res = CheckResult(cid, name, applicable, "APPROVE", signals=hits)
        if unk:
            res.notes += [f"신호 확인 불가 '{label}': {v.path} {v.reason}" for label, v in unk]
        if applicable == "UNKNOWN":
            res.degraded = True

        for ex in check.get("exemptions", []):
            v = ctx.ev(ex["when"])
            if v is True:
                res.exempt = True
                res.findings = [Finding(ex["id"], "APPROVE", "면제: " + ex["reason"])]
                return res
            if _is_unknown(v):
                res.notes.append(f"면제 {ex['id']} 확인 불가({v.path}: {v.reason}), 면제하지 않고 검사")

        res.findings = self._walk(ctx, check, check["start"], res.path)
        res.verdict = max((f.verdict for f in res.findings), key=_sev)
        if any(f.unknown for f in res.findings):
            res.degraded = True
        return res

    # ---- 제품 한 건 ----
    def run(self, product: dict) -> dict:
        ctx = _Ctx(product)
        results = [self.run_check(ctx, c) for c in self.checks]

        # 사람 확인 요청(holds): 규칙은 통과·대상 아님으로 끝났지만 입력 단계에서 사람이 봐야 한다고 표시한 유형.
        # 예: 세트 상품의 구성품이 이 유형의 대상일 수 있음. 통과를 HOLD로 올리기만 하고, 반려·등록불가는 그대로 둔다.
        holds = product.get("holds") or {}
        for r in results:
            why = holds.get(r.check)
            if why and _sev(r.verdict) < _sev("HOLD"):
                r.findings.append(Finding("WATCH:" + r.check, "HOLD", why, unknown=True))
                r.verdict, r.degraded = "HOLD", True
                if r.applicable == "NO":
                    r.applicable = "UNKNOWN"

        got = [r.check for r in results]
        want = [c["id"] for c in self.checks]
        if got != want or any(r.verdict not in SEVERITY for r in results):
            raise CoverageError(f"{product.get('id')}: 결과 누락 {set(want) - set(got)}")

        final = max((r.verdict for r in results), key=_sev)
        if final == "NA":
            final = "APPROVE"
        violations = [
            {"check": r.check, "name": r.name, **asdict(f)}
            for r in results for f in r.findings if f.verdict in ("REJECT", "DROP", "HOLD")
        ]
        result = {
            "id": product.get("id"),
            "final": final,
            "violations": violations,
            "checks": [asdict(r) for r in results],
            "coverage": f"{len(results)}/{len(self.checks)}",
            "degraded": any(r.degraded for r in results),
            "rules_version": self.rules.get("version", ""),
        }
        if self.applied:
            result["applied"] = self.applied
        if self.stale:  # 판정은 그대로 두고, 규칙이 빠진 채 판정했다는 것을 결과마다 알린다 (판정 메모 맨 앞에도 들어감)
            result["rules_warning"] = ("판정 규칙이 오래됨: 새 규칙 " + str(len(self.stale)) + "개(" + ", ".join(self.stale[:4])
                                       + (" 등" if len(self.stale) > 4 else "") + ")가 빠진 채 판정함 → convert로 local/rules.json을 다시 만들어야 함")
        # 판정 이유(근거 문구와 위치)를 결과에 항상 넣는다: 화면·엑셀이 따로 부르지 않아도 보이게. 판정은 바꾸지 않는다
        try:
            from . import explain
            explain.attach(result, product)
        except Exception as e:  # 이유를 못 만들어도 판정은 그대로 내보낸다
            result["explain_error"] = f"{type(e).__name__}: {e}"[:200]
        return result


# ---- 규칙 검증 ----
def _validate_cond(c, where):
    if not isinstance(c, dict) or len(c) != 1:
        raise RuleError(f"{where}: 조건은 키 하나짜리 객체여야 함: {c!r}")
    (op, arg), = c.items()
    if op not in OPS:
        raise RuleError(f"{where}: 모르는 연산자 {op}")
    if op in ("all", "any"):
        if not isinstance(arg, list) or not arg:
            raise RuleError(f"{where}: {op}에는 조건 목록이 필요")
        for x in arg:
            _validate_cond(x, where)
    elif op == "not":
        _validate_cond(arg, where)
    elif op in ("eq", "in", "regex"):
        if not (isinstance(arg, list) and len(arg) == 2 and isinstance(arg[0], str)):
            raise RuleError(f"{where}: {op}는 [경로, 값] 형식")
        if op == "regex":
            re.compile(arg[1])
    elif op == "always":
        pass
    elif op in ("true", "present"):
        if not isinstance(arg, str):
            raise RuleError(f"{where}: {op}는 경로 문자열")
    elif op == "text_any":
        if not (isinstance(arg, dict) and arg.get("paths") and arg.get("words")):
            raise RuleError(f"{where}: text_any는 paths와 words가 필요")


def validate_rules(rules: dict) -> list:
    """잘못된 규칙이면 RuleError. 경고(도달하지 않는 노드 등)는 목록으로 돌려준다."""
    warnings = []
    checks = rules.get("checks")
    if not checks:
        raise RuleError("checks가 비어 있음")
    ids = [c.get("id") for c in checks]
    if len(set(ids)) != len(ids) or None in ids:
        raise RuleError(f"검사 id가 없거나 겹침: {ids}")
    for c in checks:
        cid = c["id"]
        if not c.get("triggers"):
            raise RuleError(f"{cid}: triggers가 없음 (대상 판단 신호가 하나는 있어야 함)")
        for t in c["triggers"]:
            _validate_cond(t.get("when"), f"{cid} trigger '{t.get('label')}'")
        for ex in c.get("exemptions", []):
            if not ex.get("id") or not ex.get("reason"):
                raise RuleError(f"{cid}: 면제에는 id와 reason이 필요")
            _validate_cond(ex.get("when"), f"{cid} 면제 {ex.get('id')}")
        nodes = c.get("nodes") or {}
        if c.get("start") not in nodes:
            raise RuleError(f"{cid}: start 노드 '{c.get('start')}'가 nodes에 없음")

        def target_ok(t, where):
            if isinstance(t, dict):
                if t.get("verdict") not in ACTION_VERDICTS:
                    raise RuleError(f"{where}: 판정은 {sorted(ACTION_VERDICTS)} 중 하나")
                return None
            if t not in nodes:
                raise RuleError(f"{where}: 없는 노드 '{t}'")
            return t

        reached, stack = set(), [c["start"]]
        while stack:
            nid = stack.pop()
            if nid in reached:
                continue
            reached.add(nid)
            n = nodes[nid]
            where = f"{cid}.{nid}"
            for ex in n.get("exceptions", []):
                if not ex.get("id") or not isinstance(ex.get("fact"), str) or ex.get("verdict") not in ACTION_VERDICTS:
                    raise RuleError(f"{where}: 예외에는 id, fact, verdict가 필요")
            if "each" in n:
                kids = [target_ok(t, where) for t in n["each"]]
            elif "switch" in n:
                if not isinstance(n.get("cases"), dict) or not n["cases"] or "default" not in n:
                    raise RuleError(f"{where}: switch에는 cases와 default(그 외)가 반드시 필요")
                kids = [target_ok(t, f"{where}.{k}") for k, t in n["cases"].items()]
                kids.append(target_ok(n["default"], where + ".default"))
            elif {"if", "then", "else"} <= n.keys():
                _validate_cond(n["if"], where)
                kids = [target_ok(n["then"], where + ".then"), target_ok(n["else"], where + ".else")]
            else:
                raise RuleError(f"{where}: 노드는 if/then/else, switch, each 중 하나가 필요")
            stack += [k for k in kids if k]
        for nid in nodes.keys() - reached:
            warnings.append(f"{cid}.{nid}: start에서 도달하지 않는 노드")
    return warnings
