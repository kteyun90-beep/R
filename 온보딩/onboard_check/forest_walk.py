"""신규 방식의 단계 방식 (수정 209).

숲 보기 AI가 검수유형마다 단계표(rules/forest_steps.json)의 물음에 답하면, 여기서 그 답으로 단계표를 걸어 판정한다.
좁게 보는 도구(코드, 판단 전용 AI)가 다시 나무만 보지 않도록 지키는 순서:

  1. 숲이 먼저      숲 보기 AI가 짚어 준 문장만 코드와 판단 전용 AI가 검사한다. 코드가 자료 전체에서 혼자 찾지 않는다
  2. 둘레를 같이    판단 전용 AI에 문장만 주지 않는다. 무슨 상품인지, 어느 구성품인지, 어디서 나온 문장인지, 앞뒤 글을 같이 준다
  3. 어긋나면 다시  코드·판단 전용 AI가 숲 보기 AI와 다르면 어느 쪽도 믿지 않고 그 단계를 원본을 붙여 다시 본다
  4. 그래도 의심    반려하고 무엇을 어디서 확인해야 하는지를 사유에 적는다

  table_text(tb, types)             AI에 줄 단계표 글
  answers(raw_type, sources)        AI 답의 steps → {구성품: {단계: {"a", "q", "where"}}}
  walk_type(code, ans, parts, tb)   구성품마다 걸어 가장 무거운 판정
  temp_fails(text)                  문장의 온도 범위가 0~30℃를 품지 못하는가 (True/False/None)
  check(...)                        코드 검사 + 판단 전용 AI → 의심 가는 단계 목록
AI를 부르는 함수는 밖에서 넣는다.
"""
from __future__ import annotations

import json
import re

from . import forest_steps as fs

KO = {"APPROVE": "승인", "REJECT": "반려", "DROP": "등록불가", "HOLD": "보류", "NA": "대상 아님"}
KIND_KO = {"code": "코드", "word": "코드(낱말)", "number": "코드(숫자)", "narrow": "판단 전용 AI", "wide": "숲 보기 AI", "picture": "읽기 AI(그림)"}
ASK_KINDS = ("narrow", "wide")           # 판단 전용 AI에 묻는 단계 종류
_YES = ("yes", "y", "true", "예", "네", "맞음")
_NO = ("no", "n", "false", "아니오", "아니요", "아님")
_UNK = ("unknown", "unclear", "모름", "알 수 없음", "알수없음", "확인 불가")


def norm(a):
    s = str(a or "").strip()
    low = s.lower()
    return "yes" if low in _YES else "no" if low in _NO else "unknown" if low in _UNK else s


def _squash(s):
    return re.sub(r"\s+", "", str(s or ""))


# ---- AI에 줄 단계표 ----
def table_text(tb, type_keys):
    out = []
    for code in type_keys:
        t = (tb.get("types") or {}).get(code)
        if not t:
            continue
        out.append(f"■ {code} {t.get('name', '')} (시작 {t['start']})" + (" — 구성품마다 따로 답함" if t.get("per_part") else ""))
        for s, d in t["steps"].items():
            go = " / ".join(f"{k} → {('끝(' + KO[fs._end(v)[0]] + ')') if fs._end(v) else v}" for k, v in d.get("go", {}).items())
            out.append(f"  {s}. {d.get('q', '')}  [{go}]")
            if d.get("note"):
                out.append(f"     ※ {str(d['note'])[:260]}")
    return "\n".join(out)


STEP_FORMAT = """
단계표 (판정 기준을 물음의 순서로 옮긴 것):
{table}

위 JSON의 types 항목마다 "steps"를 더하세요.
 "steps": [{{"step": "단계 이름", "part": "구성품 이름 (상품 전체의 답이면 빈 문자열)", "answer": "그 단계의 [ ] 안에 적힌 답 가운데 하나",
            "src": "자료 이름표", "text": "그 답의 근거가 된 원문 구절을 그대로 (없으면 빈 문자열)"}}]
- 유형마다 시작 단계부터 답하고, 답이 가리키는 다음 단계로 가서 '끝'이 나올 때까지 답합니다. 지나가지 않는 단계는 적지 않습니다.
- '구성품마다 따로 답함'인 유형은 구성품·증정품이 둘 이상이면 구성품마다 처음부터 끝까지 따로 답합니다 (part에 parts의 이름을 그대로).
- 근거 구절은 그 상품(그 구성품)의 것이어야 합니다. 조리 온도, 원료 설명, 다른 상품의 안내, 배송 안내의 문장을 보관방법의 근거로 삼지 않습니다.
- 단계의 답으로 걸은 길의 끝과 verdict가 같아야 합니다. 다르면 자료를 다시 보고 맞춥니다.
- 근거 구절(text)은 원문 그대로의 한 토막으로 80자까지. '대상 아님'으로 끝나는 길의 단계와 자료에 근거 구절이 따로 없는 단계는 src와 text를 빈 문자열로 둡니다."""


def prompt_tail(tb, type_keys):
    return STEP_FORMAT.format(table=table_text(tb, type_keys))


# ---- AI 답 읽기 ----
def answers(raw_type, sources, find_quote):
    """→ ({구성품: {단계: {"a": 답, "q": 근거 구절, "where": 자료 이름표}}}, 자료에 없는 근거 수)"""
    out, lost = {}, 0
    for s in (raw_type or {}).get("steps") or []:
        if not isinstance(s, dict) or not str(s.get("step") or "").strip():
            continue
        q, where = re.sub(r"\s+", " ", str(s.get("text") or "")).strip(), ""
        if q:
            where = find_quote(sources, s.get("src"), q)
            if not where:
                lost += 1
        out.setdefault(str(s.get("part") or "").strip(), {})[str(s["step"]).strip()] = {"a": norm(s.get("answer")), "q": q if where else "", "where": where,
                                                                                         "lost": bool(q and not where)}
    return out, lost


def _for_part(ans, part, single):
    """그 구성품이 쓸 답: 상품 전체의 답 위에 구성품의 답을 덮는다. 이름이 조금 달라도 찾는다."""
    got = dict(ans.get("") or {})
    key = part if part in ans else next((k for k in ans if k and (_squash(k) in _squash(part) or _squash(part) in _squash(k))), None)
    if key is not None:
        got.update(ans[key])
    elif single:
        for k, v in ans.items():
            if k:
                got.update(v)
    return got


def walk_type(code, ans, parts, tb=None):
    """→ {"verdict", "ask", "error", "parts": [{"part", "path", "verdict", "ask", "error", "answers"}]}"""
    tb = tb or fs.table()
    t = tb["types"][code]
    names = [p for p in parts if p] if (t.get("per_part") and len([p for p in parts if p]) > 1) else [""]
    rows = []
    for p in names:
        mine = _for_part(ans, p, single=(names == [""]))
        w = fs.walk(code, {k: v["a"] for k, v in mine.items()}, tb)
        rows.append({"part": p, "path": w["path"], "verdict": w["verdict"], "ask": w["ask"], "error": w["error"], "answers": mine})
    worst = min(rows, key=lambda r: fs.VERDICTS.index(r["verdict"]))
    return {"verdict": worst["verdict"], "ask": worst["ask"], "error": "; ".join(dict.fromkeys(r["error"] for r in rows if r["error"])), "parts": rows}


def final_of(walked):
    v = fs.heaviest([w["verdict"] for w in walked.values()])
    return "APPROVE" if v == "NA" else v


# ---- 코드 검사: 숲 보기 AI가 짚은 문장의 온도 ----
_NUM = r"(-?\d+(?:\.\d+)?)"
_DEG = r"\s*(?:℃|°\s*C|˚\s*C|도씨|도)"
_RANGE_RE = re.compile(_NUM + r"(?:" + _DEG + r")?\s*(?:~|∼|〜|～|–|—|-|에서|부터)\s*" + _NUM + _DEG)
_SIDE_RE = re.compile(_NUM + _DEG + r"\s*(이하|미만|이상|초과)")
_COLD_RE = re.compile(r"냉장|냉동|저온|얼려|얼린")


def temp_fails(text):
    """문장에 숫자로 적힌 보관 온도가 0~30℃ 전체를 품지 못하면 True, 품으면 False, 숫자가 없으면 None."""
    s = str(text or "")
    m = _RANGE_RE.search(s)
    if m:
        a, b = sorted((float(m[1]), float(m[2])))
        return a > 0 or b < 30
    m = _SIDE_RE.search(s)
    if m:
        x = float(m[1])
        return x < 30 if m[2] in ("이하", "미만") else x > 0
    return None


def code_check(step_def, entry):
    """코드가 다시 본 답과 숲 보기 AI의 답이 다르면 까닭, 같거나 볼 수 없으면 ''."""
    if step_def.get("check") != "temp" or not entry.get("q"):
        return ""
    fails = temp_fails(entry["q"])
    if fails is None:
        return ""
    if fails and entry["a"] == "no":
        return f"코드: '{entry['q'][:60]}'의 온도가 0~30℃를 품지 못함 (AI는 아니오)"
    if not fails and entry["a"] == "yes" and not _COLD_RE.search(entry["q"]):
        return f"코드: '{entry['q'][:60]}'의 온도가 0~30℃를 품음 (AI는 예)"
    return ""


# ---- 판단 전용 AI에 물을 글 (둘레를 같이) ----
def around(sources, where, quote, width=350):
    """근거 구절의 앞뒤 글."""
    for s in sources:
        if s["src"] == where:
            text = re.sub(r"[ \t]+", " ", s["text"])
            i = text.find(quote[:20]) if quote else -1
            if i < 0:
                return text[:width * 2]
            return text[max(0, i - width):i + len(quote) + width]
    return ""


def head_text(sources, limit=2500):
    """상품명과 고시는 모두, 나머지 자료는 앞부분만."""
    out, room = [], limit
    for s in sorted(sources, key=lambda s_: s_["kind"] not in ("name", "notice")):
        if room < 100:
            break
        text = re.sub(r"\s+", " ", str(s.get("text") or "")).strip()
        if not text:
            continue
        piece = f"[{s['src']}] " + text[:room if s["kind"] in ("name", "notice") else min(room, 500)]
        out.append(piece)
        room -= len(piece)
    return "\n".join(out)


def ask_text(product, type_name, part, step, step_def, entry, sources, crit_type=None):
    lines = [f"상품: {product}", f"검수유형: {type_name}"]
    if part:
        lines.append(f"구성품: {part}")
    if entry.get("where"):
        lines += [f"자료: {entry['where']}", f"그 자료의 앞뒤 글: {around(sources, entry['where'], entry['q'])}", f"AI가 짚은 구절: {entry['q']}"]
    else:   # 근거 구절이 없는 답('없다', '대상이 아니다')은 견줄 자료가 없으면 판단할 수 없다. 상품명·고시와 자료 앞부분을 준다 (수정 211)
        lines.append("상품 자료 (앞부분):\n" + head_text(sources))
    if step_def.get("note"):
        lines.append(f"이 단계의 기준: {str(step_def['note'])[:700]}")
    if step_def.get("kind") == "wide":
        if crit_type and crit_type.get("target"):
            lines.append(f"이 유형의 대상: {str(crit_type['target'])[:500]}")
        lines += [f"물음: {step_def.get('q', '')}", f"AI의 답: {fs.ANSWER_KO.get(entry['a'], entry['a'])}"]
        return "\n".join(lines), "위 물음에 대한 AI의 답이 함께 적힌 상품 자료와 기준에 비추어 맞는가?"
    return "\n".join(lines), str(step_def.get("q") or "")


def conf_of(kind, answer, p):
    """판단 전용 AI의 예일 확률 → 숲 보기 AI의 답이 맞을 확률."""
    if p is None:
        return None
    return p if kind == "wide" or answer == "yes" else 1 - p


def flip_matters(step_def, answer, verdict):
    """그 단계의 답이 달랐다면 판정이 달라질 수 있는가. 다른 답이 모두 같은 판정으로 끝나면 아니다."""
    for k, target in (step_def.get("go") or {}).items():
        if k == answer:
            continue
        end = fs._end(target)
        if end is None or end[0] != verdict:
            return True
    return False


def check(walked, tb, sources, product, crit, ask_sure=None, cut=0.5, max_ask=14, spend=None):
    """걸은 길의 단계를 검사한다 → (의심 목록, 물은 수). 걸린 단계마다 {"type", "step", "part", "why", "p", "where"}.

    순서: 판정이 걸린 유형 먼저, 그 안에서 길의 끝(판정을 가른 단계)과 좁은 물음 먼저."""
    doubts, todo, seen = [], [], set()
    for code, w in walked.items():
        steps = tb["types"][code]["steps"]
        for r in w["parts"]:
            if r["error"]:
                doubts.append({"type": code, "step": r["error"].split(" ")[0], "part": r["part"], "why": "단계표: " + r["error"], "p": None, "where": ""})
            for i, (s, a) in enumerate(r["path"]):
                d, e = steps[s], r["answers"].get(s) or {"a": a, "q": "", "where": ""}
                why = code_check(d, e)
                if why:
                    doubts.append({"type": code, "step": s, "part": r["part"], "why": why, "p": None, "where": e.get("where", "")})
                if e.get("lost") and flip_matters(d, a, r["verdict"]) and r["verdict"] in ("REJECT", "DROP"):
                    doubts.append({"type": code, "step": s, "part": r["part"], "why": "근거 구절이 자료에 없음", "p": None, "where": ""})
                if d.get("kind") not in ASK_KINDS or a not in ("yes", "no") or not flip_matters(d, a, r["verdict"]):
                    continue
                key = (code, s, a, e.get("q", ""))
                if key in seen:
                    continue
                seen.add(key)
                last = i == len(r["path"]) - 1
                rank = (r["verdict"] == "NA", not (last or d.get("kind") == "narrow"))
                todo.append((rank, code, s, r["part"], d, e))
    asked = 0
    if ask_sure:
        for _, code, s, part, d, e in sorted(todo, key=lambda x: x[0])[:max_ask]:
            text, q = ask_text(product, tb["types"][code].get("name", code), part, s, d, e, sources, ((crit or {}).get("types") or {}).get(code))
            try:
                p, tin, tout, approx, fresh, _ = ask_sure(text[:6000], q)
            except Exception:
                continue
            asked += 1
            if spend:
                spend(tin, tout, approx, fresh)
            c = conf_of(d.get("kind"), e["a"], p)
            e["p"] = c
            if c is not None and c < cut:
                doubts.append({"type": code, "step": s, "part": part, "why": f"판단 전용 AI가 달리 봄 ({c:.2f})", "p": c, "where": e.get("where", "")})
    return doubts, asked


# ---- 의심 가는 단계만 다시 보기 ----
def relook_prompt(prompt, tb, doubts):
    lines = []
    for d in doubts:
        t = tb["types"][d["type"]]
        q = (t["steps"].get(d["step"]) or {}).get("q", "")
        lines.append(f"- {d['type']} {d['step']}" + (f" (구성품 {d['part']})" if d["part"] else "") + f": {q} — {d['why']}")
    return (prompt + "\n\n[단계 다시 보기]\n앞서 답한 단계 가운데 아래 단계가 의심됩니다. 구비서류 원본을 함께 붙였으니 원본과 자료를 직접 보고 이 단계들만 다시 답하세요.\n"
            + "\n".join(lines)
            + '\n답이 바뀌어 다음 단계가 달라지면 그 뒤의 단계도 끝까지 답합니다. 앞선 답이 맞으면 그대로 답해도 됩니다.\n'
              'JSON 하나만: {"steps": [{"type": "유형", "step": "단계", "part": "구성품 또는 빈 문자열", "answer": "답", "src": "자료 이름표", "text": "근거 구절 그대로"}]}')


_DOC_WORDS = ("MSDS", "물질안전", "확약서", "시험결과서", "시험성적", "라벨", "공문", "보고서", "신고증", "허가증", "서류")


def docs_for(doubts, walked, tb, sources, limit=2):
    """의심 단계와 관련된 서류 번호만 (수정 210). 그 단계와 같은 길에서 근거로 쓴 서류 먼저, 그다음 단계의 '볼 곳'에 적힌 종류의 서류.
    서류와 상관없는 단계(상세의 보관 문구 등)면 아무것도 붙이지 않는다."""
    nos = []

    def add(n):
        if isinstance(n, int) and n not in nos:
            nos.append(n)
    docs = [s for s in sources if s["kind"] == "doc" and isinstance(s.get("no"), int)]
    by_src = {s["src"]: s["no"] for s in docs}
    for d in doubts:
        for r in (walked.get(d["type"]) or {}).get("parts") or []:
            if r["part"] != d.get("part", ""):
                continue
            mine = r["answers"].get(d["step"]) or {}
            add(by_src.get(mine.get("where")))
            for s_, _ in r["path"]:
                add(by_src.get((r["answers"].get(s_) or {}).get("where")))
    for d in doubts:
        st = tb["types"][d["type"]]["steps"].get(d["step"]) or {}
        spot = str(st.get("where") or "") + " " + str(st.get("q") or "")
        words = [] if st.get("files") is False else [w for w in _DOC_WORDS if w in spot]   # files: false = 읽은 글로 충분한 단계 (파일을 붙이지 않음)
        if not words:
            continue
        hit = [s for s in docs if any(w in s.get("head", "") for w in words if w != "서류")]
        for s in hit or (docs if "서류" in words else []):
            add(s["no"])
    return nos[:limit]


def merge(all_answers, raw, sources, find_quote):
    """다시 본 답을 덮어쓴다. all_answers: {유형: {구성품: {단계: …}}}"""
    by_type = {}
    for s in (raw or {}).get("steps") or []:
        if isinstance(s, dict) and s.get("type"):
            by_type.setdefault(str(s["type"]).upper(), []).append(s)
    for code, steps in by_type.items():
        got, _ = answers({"steps": steps}, sources, find_quote)
        for part, d in got.items():
            all_answers.setdefault(code, {}).setdefault(part, {}).update(d)
    return sorted(by_type)


def where_text(tb, d):
    """반려 사유에 적을 '무엇을 어디서'."""
    t = tb["types"][d["type"]]
    st = t["steps"].get(d["step"]) or {}
    spot = st.get("where") or d.get("where") or "제출한 서류와 상세페이지"
    part = f" (구성품 {d['part']})" if d.get("part") else ""
    return f"{t.get('name', d['type'])}{part}: '{st.get('q', d['step'])}'를 확인할 수 없습니다. {spot}에서 확인되도록 보완해 주세요."


def path_line(row):
    return fs.path_text(row["path"])


def parse(text):
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(text or "").strip())
    try:
        d = json.loads(s)
    except ValueError:
        a, b = s.find("{"), s.rfind("}")
        try:
            d = json.loads(s[a:b + 1]) if 0 <= a < b else None
        except ValueError:
            d = None
    return d if isinstance(d, dict) else None
