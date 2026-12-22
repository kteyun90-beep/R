"""신규 방식의 단계표 (rules/forest_steps.json)를 읽고, 답을 따라 길을 걷는다.

  table()              단계표
  problems(table)      단계표 자체의 잘못 (없는 단계로 가는 길 등) → 글자 목록
  walk(type, answers)  답 {단계: 답}을 따라 걸은 길과 판정
                       → {"path": [[단계, 답], ...], "verdict": "REJECT", "ask": "요청할 것", "error": ""}

판정은 여기서만 정해진다: AI는 단계마다 답만 하고, 길의 끝이 판정이다.
"""
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STEPS = os.path.join(_ROOT, "rules", "forest_steps.json")
VERDICTS = ("DROP", "REJECT", "HOLD", "APPROVE", "NA")      # 무거운 것부터
ANSWER_KO = {"yes": "예", "no": "아니오", "unknown": "알 수 없음"}
_cache = {}


def table(path=None):
    path = path or STEPS
    if path not in _cache:
        with open(path, encoding="utf-8") as f:
            _cache[path] = json.load(f)
    return _cache[path]


def _end(target):
    """'REJECT:요청' → ('REJECT', '요청'). 단계 이름이면 None."""
    head, _, ask = str(target).partition(":")
    return (head, ask) if head in VERDICTS else None


def problems(tb=None):
    tb = tb or table()
    out = []
    for code, t in tb.get("types", {}).items():
        steps = t.get("steps", {})
        if t.get("start") not in steps:
            out.append(f"{code}: 시작 단계 {t.get('start')}가 없음")
        seen, todo = set(), [t.get("start")]
        while todo:
            s = todo.pop()
            if s in seen or s not in steps:
                continue
            seen.add(s)
            for ans, target in steps[s].get("go", {}).items():
                if _end(target) is None:
                    if target not in steps:
                        out.append(f"{code} {s}: '{ans}'가 없는 단계 {target}로 감")
                    todo.append(target)
        out += [f"{code} {s}: 어디서도 오지 않는 단계" for s in steps if s not in seen]
        out += [f"{code}: per_part의 {s}가 없는 단계" for s in t.get("per_part", []) if s not in steps]
    return out


def walk(code, answers, tb=None):
    """answers: {단계: 답}. 답이 빠졌거나 단계표에 없는 답이면 error에 적고 HOLD."""
    tb = tb or table()
    t = tb["types"][code]
    steps, cur, path = t["steps"], t["start"], []
    for _ in range(len(steps) * 3 + 3):          # 확약서 → 다른 세트처럼 되돌아가는 길이 있어 넉넉히
        if cur not in answers:
            return {"path": path, "verdict": "HOLD", "ask": "", "error": f"{cur} 단계의 답이 없음"}
        ans = answers[cur]
        go = steps[cur].get("go", {})
        if ans not in go:
            return {"path": path, "verdict": "HOLD", "ask": "", "error": f"{cur} 단계에 '{ans}'라는 답은 없음"}
        if [cur, ans] in path:
            return {"path": path, "verdict": "HOLD", "ask": "", "error": f"{cur} 단계를 같은 답으로 두 번 지남"}
        path.append([cur, ans])
        end = _end(go[ans])
        if end:
            return {"path": path, "verdict": end[0], "ask": end[1], "error": ""}
        cur = go[ans]
    return {"path": path, "verdict": "HOLD", "ask": "", "error": "길이 끝나지 않음"}


def heaviest(verdicts):
    got = [v for v in verdicts if v in VERDICTS]
    return min(got, key=VERDICTS.index) if got else "NA"


def path_text(path):
    return " → ".join(f"{s} {ANSWER_KO.get(a, a)}" for s, a in path)
