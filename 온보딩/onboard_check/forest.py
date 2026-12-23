"""신규 방식: 숲 보기 (수정 180).

기존 판정은 단어·규칙으로 조각마다 사실을 뽑아 트리에 넣는다. 그래서 상품 전체를 보는 단계가 없다
(나눠 낸 확약서를 한 통으로 못 봄, '개봉 후 오래 두려면 냉동'을 보관 지시로 읽음, 문구 없는 의료기기 구성품을 놓침).
여기서는 기존 판정을 그대로 둔 채, 같은 상품을 옆에서 따로 판정해 나란히 보여 준다. 판정에는 아직 쓰지 않는다.

  ② 읽기        기존 도구가 읽은 것을 그대로 쓴다 (이미지 글자, 상세 글, 고시, 서류 항목) → 자료마다 이름표를 붙여 한 묶음으로
  ③ 참고자료    품목표(단어로), 가이드 구절·지난 사례(임베딩, 창고가 있을 때만)
  ④ 숲 보기+판정 묶음 전체와 기준을 AI에 한 번 주고 검수유형마다 판정·이유·근거 문구·서류 점검표를 받는다
  ⑤ 확신        판단 전용 AI(디시전 2)에 '이 판정이 맞는가'를 물어 확률을 받는다
  ⑥ 다시 보기    애매하면 서류 원본을 붙여 한 번 더. 그래도 애매하면 사람 확인
  ⑦ 검산        코드가 확인: 근거 문구가 실제 자료에 있는가, 근거 없는 반려는 보류로, 모르는 것은 보류로
AI를 부르는 함수는 모두 밖에서 넣는다 (시험에서는 가짜를 넣는다).
"""
from __future__ import annotations

import json
import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(_ROOT, "rules", "forest.json")
CRITERIA = os.path.join(_ROOT, "rules", "forest_criteria.json")

TYPES = ("ALL", "ML", "MD", "DG", "TG", "HPG", "CF", "TF", "SC")
SEV = {"DROP": 4, "REJECT": 3, "HOLD": 2, "APPROVE": 1, "NA": 0}
KO = {"APPROVE": "승인", "REJECT": "반려", "DROP": "등록불가", "HOLD": "보류", "NA": "대상 아님"}
SURE, AGAIN_SURE, HUMAN, NO_SCORE = "확실", "다시 봄 → 확실", "사람 확인", "확신을 재지 못함"
ASKED = "확인 요청"        # 단계 방식: 다시 봐도 의심이 남아 반려하고 볼 곳을 적음 (수정 209)
STAGE_KEYS = ("find", "judge", "sure", "relook")
TODAY_MARK = "오늘 날짜:"


def load(path=None):
    """설정. 꺼져 있으면 None."""
    if str(os.environ.get("ONBOARD_FOREST") or "").lower() in ("off", "0", "no"):
        return None
    try:
        with open(path or CONFIG, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not d.get("on"):
        return None
    st = d.get("stages") if isinstance(d.get("stages"), dict) else {}
    cfg = {"stages": {k: dict(st.get(k) or {}) for k in STAGE_KEYS}, "max_text": int(d.get("max_text") or 60000),
           "krw": float(d.get("krw_per_usd") or 0), "prices": {k: v for k, v in (d.get("prices") or {}).items() if not k.startswith("_")}}
    for k in STAGE_KEYS:
        cfg["stages"][k]["on"] = bool(cfg["stages"][k].get("on", True))
    sp = d.get("steps") if isinstance(d.get("steps"), dict) else {}
    mode = str(os.environ.get("ONBOARD_FOREST_STEPS") or sp.get("mode") or "off").lower()
    cfg["steps"] = {"mode": mode if mode in ("off", "record", "judge") else "off", "cut": float(sp.get("cut") or 0.5), "max_ask": int(sp.get("max_ask") or 14)}
    return cfg


def criteria(path=None):
    with open(path or CRITERIA, encoding="utf-8") as f:
        d = json.load(f)
    return {"common": list(d.get("common") or []), "types": {k: d["types"][k] for k in TYPES if k in (d.get("types") or {})}}


def type_name(crit, t):
    return str(((crit or {}).get("types") or {}).get(t, {}).get("name") or t)


# ---- ② 읽은 것을 한 묶음으로 ----
def sources_of(product):
    """상품 자료 → [{"src": 이름표, "text": 글자, "kind": "name|notice|text|image|doc", (서류면) "no", "read"}].

    이름표는 단건 화면이 근거 위치로 쓰는 말과 같다 ('상세 이미지 3번째', '구비서류 2번') — 화면에서 바로 그 자료로 갈 수 있게."""
    p = product or {}
    out = [{"src": "상품명", "text": str((p.get("text") or {}).get("name") or ""), "kind": "name"}]
    iv = p.get("image_view") if isinstance(p.get("image_view"), dict) else {}
    for t in iv.get("texts") or []:
        if str(t.get("text") or "").strip():
            out.append({"src": str(t.get("label") or "상세 글"), "text": str(t["text"]), "kind": "notice" if str(t.get("label", "")).startswith("고시") else "text"})
    if not any(s["kind"] == "notice" for s in out) and str((p.get("text") or {}).get("notices") or "").strip():
        out.append({"src": "고시정보", "text": str(p["text"]["notices"]), "kind": "notice"})
    info = [f"{k}: {v}" for k, v in (x for x in iv.get("info") or [] if isinstance(x, (list, tuple)) and len(x) == 2) if k != "상품명" and str(v).strip()]
    named = [f"{k}: {v}" for k, v in (x for x in iv.get("lookup") or [] if isinstance(x, (list, tuple)) and len(x) == 2) if str(v).strip()]
    if named:   # 상품 조회 값에 이름이 붙어 왔으면 그것을 쓴다 (수정 215): 옵션 번호, 업체 번호, 등록상품 번호, 옵션명 …
        info = named + [x for x in info if x.startswith("상품 번호")]
    if info:   # 서류의 번호·업체명과 견줄 이 상품의 값 (수정 212). 없으면 서류에 번호가 '있는지'만 볼 수 있다
        out.append({"src": "상품 정보", "text": "\n".join(info), "kind": "notice"})
    match = [str(x) for x in iv.get("match") or [] if str(x).strip()]
    if match:   # 코드가 대조·조회한 결과: 확약서와 상품 조회 값(수정 216), MSDS 성분의 함량기준 조회와 소화기 형식승인 조회(수정 217)
        out.append({"src": "상품 정보 대조", "text": "(코드가 대조한 결과)\n" + "\n".join(match), "kind": "notice"})
    seen = {}
    for r in iv.get("rows") or []:
        label = str(r.get("label") or "이미지")
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            label = f"{label} ({seen[label]})"
        text = str(r.get("text") or "")
        if r.get("storage") and str(r["storage"]) not in text:
            text += f"\n(보관방법으로 읽은 글자: {r['storage']})"
        seen_pic = [f"{k}: {v}" for k, v in (x for x in r.get("seen") or [] if isinstance(x, (list, tuple)) and len(x) == 2)]
        if seen_pic:  # 글자 말고 그림에서 본 것 (캔인지 펌프인지, 위험 그림문자 등)
            text += "\n(그림에서 본 것) " + " / ".join(seen_pic)
        out.append({"src": label, "text": text if r.get("read") else "", "kind": "image", "read": bool(r.get("read")),
                    "why": str(r.get("why") or "")})
    if not iv and str((p.get("text") or {}).get("vision") or "").strip():
        out.append({"src": "상세 이미지 글자", "text": str(p["text"]["vision"]), "kind": "image", "read": True})
    ours = set(re.findall(r"\d{6,}", " ".join(x for x in info if "번호" in x.split(":", 1)[0])))
    for d in p.get("doc_view") or []:
        # 파일 하나만 보고 붙인 '일부 쪽만 있음'·'미완성' 꼬리표는 넣지 않는다. 다 들어왔는지는 합친 한 통에서 본다 (수정 194)
        lines = [f"{k}: {_FILE_FLAG_RE.sub('', str(v)).strip()}" for k, v in d.get("fields") or [] if k != "페이지"]
        theirs = set(re.findall(r"\d{6,}", " ".join(str(v) for k, v in d.get("fields") or [] if k == "서류에 적힌 상품 번호")))
        if ours and theirs:   # 번호 대조는 코드가 한다 (수정 213). AI가 긴 번호를 눈으로 견주다 틀리지 않게
            same = sorted(ours & theirs)
            lines.append("(코드 대조) 서류에 적힌 번호 가운데 이 상품의 번호와 같은 것: " + (", ".join(same) if same else "없음 (서류의 번호는 다른 상품의 것으로 보임)"))
        head = " · ".join(x for x in (str(d.get("kind") or ""), str(d.get("label") or ""), str(d.get("name") or "")) if x)
        out.append({"src": f"구비서류 {d.get('no')}번", "text": "\n".join(lines), "kind": "doc", "no": d.get("no"), "head": head,
                    "read": bool(d.get("read")), "why": str(d.get("note") or "")})
    return out


_FILE_FLAG_RE = re.compile(r"""["']?\b(is_complete|pages_complete|is_partial|complete)\b["']?\s*[:=]\s*["']?(true|false|yes|no)["']?\s*,?""", re.I)
# 판정 기준에 없는데 서류 반려 사유로 자주 나오는 말 (수정 194). 이 말이 반려·등록불가·보류 이유에 있으면 다시 본다
OFF_LIST_RE = re.compile(r"작성\s*일자?|작성일|미래\s*(일자|날짜)|날짜가\s*(미래|잘못)|분할|온전히\s*연결|쪽\s*순서|페이지\s*(순서|누락)|서식|양식이|스캔\s*상태|화질")
_CODE_RE = re.compile(r"\b(APPROVE|REJECT|DROP|HOLD)\b(\([^)]{0,40}(적는다|요청)\))?")


def plain(s):
    """AI 글에 섞인 판정 코드와 기준의 지시문을 우리말로 바꾼다 (화면·엑셀에 'REJECT(무엇이 빠졌는지 적는다)'가 보이지 않게)."""
    return re.sub(r"\s+", " ", _CODE_RE.sub(lambda m: KO[m.group(1)], str(s or ""))).strip()


def off_list(t):
    """반려·등록불가·보류 이유에 기준 밖의 말(작성일자, 분할, 서식 등)이 있으면 그 말, 없으면 ''."""
    if t.get("verdict") not in ("REJECT", "DROP", "HOLD"):
        return ""
    m = OFF_LIST_RE.search(str(t.get("reason") or "") + " " + " ".join(c["note"] for c in t.get("checks") or [] if c.get("state") == "bad"))
    return m.group(0) if m else ""


def bundle(sources, max_text=60000):
    """AI에 줄 한 묶음 글 → (글, 줄인 자료 이름 목록). 길면 긴 자료부터 뒤를 줄인다 (서류·상품명·고시는 줄이지 않는다)."""
    def block(s, text):
        tag = s["src"] + (f" | {s['head']}" if s.get("head") else "")
        if s["kind"] in ("image", "doc") and not s.get("read", True):
            return f"[{tag}]\n(읽지 못함{': ' + s['why'] if s.get('why') else ''})"
        return f"[{tag}]\n{text.strip() or '(글자 없음)'}" + (f"\n(참고: {s['why']})" if s["kind"] == "doc" and s.get("why") else "")

    texts = [s["text"] for s in sources]
    cut = []
    over = sum(len(t) for t in texts) - max_text
    if over > 0:
        loose = sorted((i for i, s in enumerate(sources) if s["kind"] in ("image", "text")), key=lambda i: -len(texts[i]))
        for i in loose:
            if over <= 0:
                break
            keep = max(1500, len(texts[i]) - over)
            if keep < len(texts[i]):
                over -= len(texts[i]) - keep
                texts[i] = texts[i][:keep] + f"\n… (뒤 {len(sources[i]['text']) - keep}자 줄임)"
                cut.append(sources[i]["src"])
    return "\n\n".join(block(s, t) for s, t in zip(sources, texts)), cut


# ---- ③ 참고자료: 품목표는 단어로 ----
def item_rows(table, text, limit=12):
    """품목표에서 이 상품 글에 나온 단어가 있는 줄 → ['[위험물 검수] 탈취·방향제·초류: 방향제, 디퓨저 (메모)']."""
    kinds = (("drop", "등록불가 품목"), ("dg", "위험물 검수 품목"), ("tg", "유해화학 검수 품목"), ("approve", "검수 없이 승인 품목"))
    text, out = str(text or ""), []
    for kind, ko in kinds:
        for row in (table or {}).get(kind) or []:
            hit = [w for w in row.get("words") or [] if w and w in text]
            if hit:
                note = f" ({row['note']})" if row.get("note") else ""
                need = f" [조건: {', '.join(row['need'])} 표시가 있어야 함]" if row.get("need") else ""
                out.append(f"[{ko}] {row.get('group', '')}: {', '.join(hit[:6])}{need}{note}")
    return out[:limit]


def ref_text(items=(), guide=(), cases=()):
    parts = []
    if items:
        parts.append("품목표에서 이 상품 글에 나온 단어가 걸린 줄 (단어만 같고 다른 물건일 수 있으니 상품 전체를 보고 판단):\n" + "\n".join(f"- {x}" for x in items))
    if guide:
        parts.append("업무 가이드에서 찾은 구절 (아래 기준 요약보다 우선):\n" + "\n".join(f"- 〈{g.get('title', '')}〉 {str(g.get('text', ''))[:1200]}" for g in guide))
    if cases:
        parts.append("비슷한 지난 사례와 작업자 판정 (참고만. 상품이 다르면 따르지 않는다):\n" + "\n".join(
            f"- {str(c.get('text', ''))[:300]} → 작업자: {KO.get(str(c.get('verdict')).upper(), c.get('verdict'))}"
            + (f" ({str(c.get('reason'))[:150]})" if c.get("reason") else "") for c in cases))
    return "\n\n".join(parts)


# ---- ④ 숲 보기 + 판정 ----
PROMPT = """당신은 온라인 쇼핑몰의 상품 입점 검수 담당자입니다. 아래 상품의 자료를 처음부터 끝까지 모두 읽고 판정하세요.
자료는 이름표([상품명], [고시정보 …], [상세 이미지 N번째], [구비서류 N번 | 종류 · 이름])마다 나뉘어 있습니다.

{today}
먼저 숲을 봅니다 (조각 하나로 결론 내지 말 것):
1. 이 상품이 무엇인지, 구성품·증정품이 무엇인지, 누가 어디에 쓰는지 파악합니다.
2. 구비서류를 묶습니다. 같은 서류를 여러 파일로 나눠 냈으면 한 통으로 합치고, 한 통으로 보았을 때 빠진 것이 있는지 봅니다.
3. 그다음 검수유형마다 대상인지, 대상이면 기준에 따라 판정합니다.

공통 원칙:
{common}

검수유형별 기준:
{types}

{refs}

상품 자료:
{bundle}

JSON 하나만 답하세요. 형식:
{{"product": "이 상품이 무엇인지 한 문장", "parts": ["구성품·증정품"],
 "doc_sets": [{{"kind": "서류 종류", "files": [서류 번호], "note": "나눠 낸 것을 합쳤는지, 한 통으로 보아 빠진 것 (없으면 빈 문자열)"}}],
 "types": [{{"type": "{type_keys} 중 하나", "target": "yes|no|unclear", "verdict": "APPROVE|REJECT|DROP|HOLD|NA",
   "reason": "판정 이유 한두 문장: 어느 자료(자료 이름표)의 어떤 문구·값 때문에, 기준의 무엇에 걸리는지 (구성품이 여럿이면 어느 구성품 때문인지)",
   "by_part": [{{"part": "구성품 이름", "verdict": "APPROVE|REJECT|DROP|HOLD|NA", "why": "짧은 한 줄"}}],
   "quotes": [{{"src": "자료 이름표 (예: 상세 이미지 3번째, 구비서류 2번, 상품명)", "text": "근거가 된 원문 구절을 고치지 말고 그대로"}}],
   "checks": [{{"item": "서류 점검 항목", "state": "ok|bad|unknown", "note": "서류 번호와 본 것만 짧게"}}],
   "ask": "셀러에게 요청할 것 한 문장: 어떤 서류·문구를, 무엇이 보이게 (없으면 빈 문자열)", "ref": "따른 기준의 이름만 짧게 (예: 위험물 서류 세트, 가이드 27쪽. 기준 문장을 옮겨 적지 않는다)"}}]}}
- types에는 {type_keys} 를 모두 한 번씩 넣습니다. 대상이 아니면 target "no", verdict "NA", reason에 왜 대상이 아닌지.
- 구성품·증정품이 둘 이상이면 대상인 유형마다 by_part에 parts의 구성품을 빠짐없이 하나씩 적고, verdict는 그중 가장 무거운 것으로 합니다. 구성품이 하나뿐이면 by_part는 비워도 됩니다.
- 서류 점검(checks)은 서류를 보는 유형에서만, 합친 한 통을 기준으로 채웁니다. item에는 기준의 '서류에서 볼 것'에 적힌 항목만 넣습니다.
- reason과 ask에는 APPROVE·REJECT 같은 코드를 쓰지 않고 우리말로 적습니다.
- 읽지 못한 자료 때문에 판단할 수 없으면 verdict "HOLD"와 무엇을 못 읽었는지.
- 짧게 씁니다 (답이 길수록 비용이 듭니다). 대상이 아닌 유형의 reason은 15자 안쪽('식품 아님', '가스 제품 아님'). ask는 한 문장.
  걸린 유형(반려·등록불가·보류)과 서류를 보고 승인한 유형의 reason은 찾아볼 수 있게 구체적으로 한두 문장 150자 안쪽으로 씁니다: ① 어디서 (자료 이름표: 상세 이미지 몇 번째, 구비서류 몇 번, 상품명, 상품 정보 대조) ② 무엇을 (원문의 문구나 값을 작은따옴표로) ③ 그래서 기준의 무엇에 걸리는지.
  예: "구비서류 2번 MSDS 9번 항목의 '인화점 23℃'가 제4류 인화성 액체 기준에 해당", "상세 이미지 4번째에 '개봉 후 냉장 보관'만 있고 개봉 전 보관방법이 없음". '기준에 맞지 않음', '서류 미비'처럼 어디의 무엇인지 없는 말로 쓰지 않습니다.
  quotes는 판정을 가른 구절만 유형마다 많아야 2개, 구절은 원문 그대로의 한 토막으로 80자까지. 대상이 아닌 유형과 승인인 유형은 quotes·checks·by_part를 비웁니다(걸린 것이 없을 때).
  같은 말을 reason, ask, note에 되풀이하지 않습니다."""


def prompt_of(crit, bundle_text, refs="", today=""):
    def one(k, c):
        lines = [f"■ {k} {c.get('name', '')}", f"  대상: {c.get('target', '')}"]
        lines += [f"  판정: {v}" for v in c.get("verdict") or []]
        lines += [f"  서류에서 볼 것 (이것만 본다): {v}" for v in c.get("docs") or []]
        return "\n".join(lines)
    return PROMPT.format(common="\n".join(f"- {x}" for x in crit["common"]),
                         types="\n".join(one(k, c) for k, c in crit["types"].items()),
                         refs=("참고자료:\n" + refs) if refs else "", bundle=bundle_text,
                         today=(TODAY_MARK + f" {today}. 서류의 작성일자는 보지 않습니다. 날짜가 오늘보다 앞이든 뒤든 판정 사유가 아닙니다.\n") if today else "", type_keys=", ".join(crit["types"]))


def parse(text):
    """AI 답 → dict 또는 None."""
    s = str(text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    try:
        d = json.loads(s)
    except ValueError:
        a, b = s.find("{"), s.rfind("}")
        if a < 0 or b <= a:
            return None
        try:
            d = json.loads(s[a:b + 1])
        except ValueError:
            return None
    return d if isinstance(d, dict) else None


# ---- ⑦ 검산 ----
def _squash(s):
    return re.sub(r"\s+", "", str(s or ""))


def find_quote(sources, src, text):
    """근거 문구가 실제 자료에 있는지 → 그 자료의 이름표 또는 ''. AI가 적은 자료에서 먼저 찾고, 없으면 다른 자료에서 찾는다."""
    q = _squash(text)
    if len(q) < 2:
        return ""
    src = str(src or "")
    first = [s for s in sources if s["src"] == src or (src and src in s["src"])]
    for s in first + [s for s in sources if s not in first]:
        if q in _squash(s["text"]):
            return s["src"]
    return ""


def verify(raw, sources, crit):
    """AI 답을 검산해 판정 묶음으로 만든다. 믿을 수 없는 부분은 보류로 내리고 notes에 적는다."""
    notes, types = [], []
    got = {str(t.get("type") or "").upper(): t for t in raw.get("types") or [] if isinstance(t, dict)}
    unread = [s["src"] for s in sources if s["kind"] in ("image", "doc") and not s.get("read", True)]
    for k in crit["types"]:
        t = got.get(k)
        name = type_name(crit, k)
        if not t:
            types.append({"type": k, "name": name, "target": "unclear", "verdict": "HOLD", "reason": "AI가 이 검수유형의 답을 주지 않음",
                          "quotes": [], "checks": [], "ask": "", "ref": ""})
            notes.append(f"{name}: 답 없음 → 보류")
            continue
        v, target = str(t.get("verdict") or "").upper(), str(t.get("target") or "").lower()
        reason = plain(t.get("reason"))
        quotes, lost = [], 0
        for q in t.get("quotes") or []:
            if not isinstance(q, dict) or not str(q.get("text") or "").strip():
                continue
            where = find_quote(sources, q.get("src"), q["text"])
            if where:
                quotes.append({"q": re.sub(r"\s+", " ", str(q["text"])).strip(), "where": where})
            else:
                lost += 1
        checks = [{"item": str(c.get("item") or ""), "state": c.get("state") if c.get("state") in ("ok", "bad", "unknown") else "unknown",
                   "note": str(c.get("note") or "")} for c in t.get("checks") or [] if isinstance(c, dict) and c.get("item")]
        if v not in SEV:
            notes.append(f"{name}: 판정 값이 형식에 없음('{v}') → 보류")
            v, reason = "HOLD", reason or "AI 답의 판정 값을 읽지 못함"
        if target == "no" and v != "NA":
            if v in ("REJECT", "DROP"):
                notes.append(f"{name}: 대상 아님이라면서 {KO[v]} → 보류")
                v = "HOLD"
            else:
                v = "NA"
        elif target == "unclear" and v in ("APPROVE", "NA"):
            notes.append(f"{name}: 대상인지 모름 → 보류")
            v = "HOLD"
        # 구성품마다 보았는가 (수정 193): 구성품이 여럿인데 빠뜨렸으면 알리고, 구성품 판정이 더 무거우면 그쪽을 따른다
        parts_all = [str(x).strip() for x in raw.get("parts") or [] if str(x).strip()]
        by_part = [{"part": str(b.get("part") or "").strip(), "verdict": str(b.get("verdict") or "").upper(), "why": str(b.get("why") or "").strip()}
                   for b in t.get("by_part") or [] if isinstance(b, dict) and str(b.get("part") or "").strip()]
        by_part = [b for b in by_part if b["verdict"] in SEV]
        if v in SEV and v != "NA" and target != "no" and len(parts_all) > 1:
            if len(by_part) < len(parts_all):
                notes.append(f"{name}: 구성품 {len(parts_all)}개 가운데 {len(by_part)}개만 따로 보았음")
            worst = max((b for b in by_part), key=lambda b: SEV[b["verdict"]], default=None)
            if worst and SEV[worst["verdict"]] > SEV[v]:
                notes.append(f"{name}: 구성품 '{worst['part']}'의 판정({KO[worst['verdict']]})이 더 무거워 그쪽을 따름")
                v, reason = worst["verdict"], f"{reason} (구성품 '{worst['part']}': {worst['why']})".strip()
        if lost:
            notes.append(f"{name}: 근거 문구 {lost}개가 자료에 없어 뺌")
        if v in ("REJECT", "DROP") and not quotes and not any(c["state"] == "bad" for c in checks):
            notes.append(f"{name}: {KO[v]}인데 자료에서 확인되는 근거가 없음 → 보류")
            reason = f"{reason} (AI는 {KO[v]}로 보았으나 근거 문구를 자료에서 확인하지 못함)"
            v = "HOLD"
        if v == "APPROVE" and any(c["state"] == "unknown" for c in checks) and unread:
            notes.append(f"{name}: 확인 못 한 점검 항목이 있고 읽지 못한 자료가 있음 → 보류")
            reason = f"{reason} (점검 항목 일부를 확인하지 못함: 읽지 못한 자료 {', '.join(unread[:3])})"
            v = "HOLD"
        types.append({"type": k, "name": name, "target": target if target in ("yes", "no", "unclear") else "unclear", "verdict": v,
                      "reason": reason, "quotes": quotes, "checks": checks, "ask": plain(t.get("ask")) if v in ("REJECT", "DROP") else "",
                      "ref": plain(t.get("ref"))[:80], "by_part": by_part})
    final = max((t["verdict"] for t in types), key=lambda x: SEV[x], default="HOLD")
    if final == "NA":
        final = "APPROVE"
    sets = [{"kind": str(s.get("kind") or ""), "files": [str(n) for n in s.get("files") or []], "note": str(s.get("note") or "")}
            for s in raw.get("doc_sets") or [] if isinstance(s, dict)]
    return {"final": final, "product": str(raw.get("product") or "").strip(), "parts": [str(x) for x in raw.get("parts") or [] if str(x).strip()][:12],
            "doc_sets": sets, "types": types, "notes": notes}


# ---- ⑤ 확신 ----
def sure_text(res, sources, crit=None, limit=16000):
    """판단 전용 AI에 보낼 글: 판정 요약 → 그 유형의 기준 → 판정에 쓰인 자료 → (자리가 남으면) 나머지 자료.

    자료의 앞부분만 주면 근거가 된 서류·이미지가 잘려 '확인할 수 없음'으로 낮게 나온다 (수정 185).
    그래서 근거 문구가 나온 자료, 서류 묶음에 든 서류, 상품명·고시를 먼저 넣는다."""
    types, cited = (crit or {}).get("types") or {}, []
    lines = [f"상품: {res.get('product', '')}", f"최종 판정: {KO.get(res['final'], res['final'])}"]
    for t in res["types"]:
        if t["verdict"] == "NA":
            continue
        lines.append(f"- {t['name']}: {KO.get(t['verdict'], t['verdict'])}. {t['reason']}")
        lines += [f"  근거({q['where']}): {q['q'][:160]}" for q in t["quotes"][:3]]
        lines += [f"  점검 {c['item']}: {dict(ok='맞음', bad='문제', unknown='확인 못 함').get(c['state'], c['state'])}" + (f" ({c['note']})" if c.get("note") else "") for c in (t.get("checks") or [])[:6]]
        cited += [q["where"] for q in t["quotes"]]
    na = [t["name"] for t in res["types"] if t["verdict"] == "NA"]
    if na:
        lines.append("대상이 아니라고 본 유형: " + ", ".join(na))
    for d in res.get("doc_sets") or []:
        cited += [f"구비서류 {n}번" for n in d.get("files") or []]
        if d.get("note"):
            lines.append(f"서류 묶음({d.get('kind', '')}): {d['note']}")
    rule = []
    for t in res["types"]:
        c = types.get(t["type"]) or {}
        if t["verdict"] == "NA":
            if c.get("target"):
                rule.append(f"- {t['name']} 대상: {str(c['target'])[:200]}")
            continue
        body = [f"대상: {c.get('target', '')}"] + [str(x) for x in c.get("verdict") or []] + [str(x) for x in c.get("docs") or []]
        rule.append(f"- {t['name']}\n  " + "\n  ".join(x for x in body if x.strip())[:1400])
    head = "\n".join(lines) + ("\n\n판정 기준:\n" + "\n".join(rule) if rule else "")
    first = lambda s_: s_["kind"] in ("name", "notice") or s_["src"] in cited
    order = [s_ for s_ in sources if first(s_)] + [s_ for s_ in sources if not first(s_)]
    label = "\n\n상품 자료 (판정에 쓰인 것부터):\n"
    out, room = [], limit - len(head) - len(label)
    for k, s_ in enumerate(order):
        if room < 200:
            break
        block = bundle([s_], 3500 if first(s_) else 1500)[0]
        block = block[:max(room, 0)]
        out.append(block)
        room -= len(block) + 2
    return (head + label + "\n\n".join(out))[:limit]


SURE_Q = "위 판정이 함께 적힌 판정 기준과 상품 자료에 비추어 타당한가? 판정 이유가 자료나 기준과 어긋나면 아니오. 자료는 판정에 쓰인 부분부터 추린 것이다."


def band(p, st):
    """확률 → "sure" | "unsure" | "none"."""
    if p is None:
        return "none"
    return "sure" if p >= float(st.get("high") or 0.8) else "unsure"


# ---- 전체 흐름 ----
def extra_text(res, crit):
    """'기준에 없는 것을 사유로 삼았는가'를 물을 글: 걸린 유형의 판정·이유·점검과 그 유형의 기준."""
    lines = []
    for t in res["types"]:
        if t["verdict"] not in ("REJECT", "DROP", "HOLD"):
            continue
        c = (crit.get("types") or {}).get(t["type"]) or {}
        lines.append(f"[{t['name']}] 판정: {KO[t['verdict']]}\n판정 이유: {t['reason']}")
        lines += [f"문제로 본 점검: {x['item']} ({x['note']})" for x in t.get("checks") or [] if x["state"] == "bad"]
        lines.append("이 유형의 판정 기준:\n" + "\n".join(f"- {x}" for x in list(c.get("verdict") or []) + [f"서류에서 볼 것: {d}" for d in c.get("docs") or []])[:3000])
    return "\n".join(lines)


EXTRA_Q = ("위 판정 이유가, 함께 적힌 판정 기준에 없는 것을 반려·등록불가·보류의 사유로 삼았는가? "
           "예를 들어 서류의 작성일자, 파일을 나눠 낸 것, 쪽 순서, 서식 차이처럼 기준에 적히지 않은 것을 사유로 들었으면 예. 기준에 적힌 항목만으로 판정했으면 아니오.")


def run(product, cfg, crit, ask_judge, ask_sure=None, find=None, relook=None, book=None, table=None, today="", ask_easy=None, gate_cfg=None):
    """문지기(수정 224)를 거쳐 판정한다. 문지기가 켜져(on) 유형을 줄여 판정했으면, 뺀 유형을 '대상 아님' 줄로 채워 모양을 맞춘다."""
    out = _run(product, cfg, crit, ask_judge, ask_sure, find, relook, book, table, today, ask_easy, gate_cfg)
    g = out.get("gate")
    if g and g.get("mode") == "on" and out.get("types"):
        have = {t["type"] for t in out["types"]}
        for k, v in crit["types"].items():
            if k not in have:
                why = (g["types"].get(k) or {}).get("why", "")
                out["types"].append({"type": k, "name": v.get("name", k), "target": "no", "verdict": "NA", "reason": "문지기: 대상 아님" + (f" ({why})" if why else ""),
                                     "quotes": [], "checks": [], "by_part": [], "ask": "", "ref": ""})
        order = list(crit["types"])
        out["types"].sort(key=lambda t: order.index(t["type"]) if t["type"] in order else 99)
    return out


def _run(product, cfg, crit, ask_judge, ask_sure=None, find=None, relook=None, book=None, table=None, today="", ask_easy=None, gate_cfg=None):
    """상품 하나를 신규 방식으로 판정한다. 실패해도 예외를 내지 않고 {"error": …}를 돌려준다.

    ask_judge(prompt) → (답 글자, 들어간 토큰, 나온 토큰, 어림 여부, 새로 불렀는지)
    ask_sure(글, 질문) → (예일 확률 또는 None, 들어간 토큰, 나온 토큰, 어림 여부, 새로 불렀는지, 못 물은 까닭)
    find(글, 자기 상품 번호) → ({"guide": [...], "case": [...]}, 들어간 토큰, 어림 여부, 새로 불렀는지)
    relook(prompt, [서류 번호]) → ask_judge와 같은 모양 (서류 원본을 붙여 묻는다)
    book: cost_book.Book. 새로 부른 호출만 적는다."""
    st, cost = cfg["stages"], {}
    model = lambda k: st[k].get("model") or cfg.get("model") or ""

    def spend(stage, m, tin, tout, approx, fresh):
        if book is not None and fresh:
            book.add(stage, m, tin, tout, approx, item=cost)

    out = {"final": "", "types": [], "notes": [], "refs": [], "confidence": None, "route": "", "need_human": False, "cost": cost}
    try:
        sources = sources_of(product)
        text, cut = bundle(sources, cfg.get("max_text", 60000))
        if cut:
            out["notes"].append("글자가 많아 뒤를 줄인 자료: " + ", ".join(cut[:5]))
        name = sources[0]["text"]
        flat = name + " " + " ".join(s["text"] for s in sources[1:] if s["kind"] != "doc")
        items = item_rows(table, flat) if table else []
        guide, cases = [], []
        if find and st["find"]["on"]:
            try:
                hits, tin, approx, fresh = find((name + "\n" + flat)[:2000], product.get("id"))
                guide, cases = hits.get("guide") or [], hits.get("case") or []
                spend("find", model("find"), tin, 0, approx, fresh)
            except Exception as e:
                out["notes"].append(f"참고자료를 찾지 못함: {type(e).__name__}")
        out["refs"] = [f"가이드 〈{g.get('title', '')}〉 ({g.get('score')})" for g in guide] \
            + [f"지난 사례 {c.get('id', '')} → {KO.get(str(c.get('verdict')).upper(), c.get('verdict'))} ({c.get('score')})" for c in cases]
        gt = None
        if gate_cfg and gate_cfg.get("mode") in ("record", "on"):
            from . import gate as gate_
            try:
                gt = gate_.decide(sources, crit, gate_cfg, items, guide, ask_sure if st["sure"]["on"] else None,
                                  lambda tin, tout, approx, fresh: spend("gate", model("sure") or "gemini-decision-2", tin, tout, approx, fresh))
                out["gate"] = gt
                if gt["mode"] == "on":   # 통과한 유형과 늘 보는 유형의 기준만 붙인다. 아래의 모든 단계가 줄인 기준으로 돈다
                    crit = gate_.narrowed(crit, gt)
                    out["notes"].append("문지기: " + (", ".join(type_name(crit, k) for k in gt["passed"]) + "만 판정" if gt["passed"] else "대상일 수 있는 유형이 없어 공통만 판정"))
            except Exception as e:
                gt = None
                out["notes"].append(f"문지기를 돌리지 못함: {type(e).__name__}")
        gated = bool(gt and gt["mode"] == "on" and not gt["passed"])   # 판정 AI를 크게 부르지 않을 상품
        prompt = prompt_of(crit, text, ref_text(items, guide, cases), today)
        sp = cfg.get("steps") or {"mode": "off"}
        tb = None
        if sp["mode"] != "off":      # 단계 방식 (수정 209): 유형마다 단계표의 물음에도 답하게 한다
            from . import forest_walk as fw
            tb = fw.fs.table()
            extra = msds_note(sources)
            prompt += ("\n\n" + extra if extra else "") + "\n" + fw.prompt_tail(tb, list(crit["types"]))
            if extra:
                out["msds"] = extra
        if not st["judge"]["on"]:
            out["error"] = "숲 보기 단계가 꺼져 있음"
            return out
        # 쉬운 상품(구비서류가 없는 상품)은 싼 모델이 먼저 판정한다 (수정 220). 걸린 유형이 하나라도 있거나 대상인지 모르겠다고 하면 원래 모델이 다시 판정한다
        easy_model = str(st["judge"].get("easy_model") or "")
        raw = res = None
        if ask_easy and easy_model and (gated or (easy_model != model("judge") and not any(s["kind"] == "doc" for s in sources))):
            try:
                ans, tin, tout, approx, fresh = ask_easy(prompt)
                spend("judge", easy_model, tin, tout, approx, fresh)
                raw = parse(ans)
                res = verify(raw, sources, crit) if raw else None
            except Exception as e:
                out["notes"].append(f"쉬운 상품 판정을 하지 못함: {type(e).__name__}")
                raw = res = None
            hard = [t["name"] for t in (res or {}).get("types") or [] if t["verdict"] in ("REJECT", "DROP", "HOLD") or t.get("target") == "unclear"]
            if res is None or hard:
                out["notes"].append("쉬운 상품으로 보고 먼저 판정 → " + ("답을 읽지 못해" if res is None else "걸린 유형(" + ", ".join(hard[:4]) + ")이 있어") + " 원래 모델로 다시 판정")
                raw = res = None
            else:
                out["judge_model"] = easy_model
        if res is None:
            ans, tin, tout, approx, fresh = ask_judge(prompt)
            spend("judge", model("judge"), tin, tout, approx, fresh)
            raw = parse(ans)
            if raw is None:
                out["error"] = "AI 답을 읽지 못함 (형식이 다름)"
                return out
            res = verify(raw, sources, crit)
            out["judge_model"] = model("judge")
        out.update({k: res[k] for k in ("final", "product", "parts", "doc_sets", "types")})
        out["notes"] += res["notes"]
        if gt:
            gate_.after(gt, res["types"])
        if gated and res["final"] in ("APPROVE", "NA"):
            # 문지기가 걸러 낸 상품: 공통 유형만 보았고 걸린 것이 없다. 확신 재기와 다시 보기를 건너뛴다
            ps = [v["p"] for v in gt["types"].values() if v.get("p") is not None]
            out["confidence"] = round(1 - max(ps), 3) if ps else None
            out["route"] = "문지기: 해당 유형 없음"
            return out

        def score(r):
            if not ask_sure or not st["sure"]["on"]:
                return None, ""
            try:
                p, tin, tout, approx, fresh, why = ask_sure(sure_text(r, sources, crit, int(st["sure"].get("max_text") or 16000)), SURE_Q)
            except Exception as e:
                return None, f"{type(e).__name__}"
            spend("sure", model("sure") or "gemini-decision-2", tin, tout, approx, fresh)
            return p, why

        def beyond(r):
            """판정에 필요한 항목 밖의 것을 사유로 삼았는가 (수정 195) → 까닭 글 또는 ''. 글자로 먼저 보고, 판단 전용 AI에 묻는다."""
            word = next((f"{t['name']}: '{w}'" for t in r["types"] for w in [off_list(t)] if w), "")
            if word:
                return f"기준에 없는 것을 사유로 삼음 ({word})"
            if not ask_sure or not st["sure"].get("extra_on", True) or not any(t["verdict"] in ("REJECT", "DROP", "HOLD") for t in r["types"]):
                return ""
            try:
                q, tin, tout, approx, fresh, _ = ask_sure(extra_text(r, crit)[:int(st["sure"].get("max_text") or 16000)], EXTRA_Q)
            except Exception:
                return ""
            spend("sure", model("sure") or "gemini-decision-2", tin, tout, approx, fresh)
            return f"기준에 없는 것을 사유로 삼은 것으로 보임 ({q:.2f})" if q is not None and q >= float(st["sure"].get("extra_cut") or 0.6) else ""

        def stepped(raw_):
            """AI의 단계 답 → ({유형: {구성품: {단계: 답}}}, {유형: 걸은 결과})"""
            got = {str(t.get("type") or "").upper(): t for t in raw_.get("types") or [] if isinstance(t, dict)}
            ans = {k: fw.answers(got.get(k), sources, find_quote)[0] for k in crit["types"] if k in tb["types"]}
            return ans, {k: fw.walk_type(k, ans[k], res["parts"], tb) for k in ans}

        def doubt_of(walked, against=None):
            ask = ask_sure if (ask_sure and st["sure"]["on"]) else None
            ds, n = fw.check(walked, tb, sources, res.get("product", ""), crit, ask, sp["cut"], sp["max_ask"],
                             lambda tin, tout, approx, fresh: spend("sure", model("sure") or "gemini-decision-2", tin, tout, approx, fresh))
            for t in against or []:       # 단계표로 걸은 판정이 숲 보기 판정과 다르면 그 유형을 다시 본다
                w = walked.get(t["type"])
                if w and not w["error"] and w["verdict"] != t["verdict"]:
                    row = min(w["parts"], key=lambda r: fw.fs.VERDICTS.index(r["verdict"]))
                    ds.append({"type": t["type"], "step": row["path"][-1][0] if row["path"] else tb["types"][t["type"]]["start"], "part": row["part"],
                               "why": f"단계표로는 {KO[w['verdict']]}, 숲 보기 판정은 {KO[t['verdict']]}", "p": None, "where": ""})
            return ds, n

        def step_record(ans, walked, doubts, asked):
            types = {}
            for k, w in walked.items():
                steps = tb["types"][k]["steps"]
                types[k] = {"verdict": w["verdict"], "ask": w["ask"], "error": w["error"],
                            "parts": [{"part": r["part"], "verdict": r["verdict"], "path": fw.path_line(r),
                                       "rows": [{"step": s_, "q": steps[s_].get("q", ""), "a": a_, "kind": steps[s_].get("kind", ""),
                                                 "quote": (r["answers"].get(s_) or {}).get("q", ""), "where": (r["answers"].get(s_) or {}).get("where", ""),
                                                 "p": (r["answers"].get(s_) or {}).get("p")} for s_, a_ in r["path"]]} for r in w["parts"]]}
            return {"mode": sp["mode"], "final": fw.final_of(walked), "types": types, "asked": asked,
                    "doubts": [dict(d, q=(tb["types"][d["type"]]["steps"].get(d["step"]) or {}).get("q", ""), name=type_name(crit, d["type"])) for d in doubts]}

        if sp["mode"] == "judge":
            ans, walked = stepped(raw)
            doubts, asked = doubt_of(walked, res["types"])
            first_final, relooked = fw.final_of(walked), False
            if doubts and relook and st["relook"]["on"]:
                try:
                    ans2, tin, tout, approx, fresh = relook(fw.relook_prompt(prompt, tb, doubts), fw.docs_for(doubts, walked, tb, sources, int(st["relook"].get("step_files") or 2)))
                    spend("relook", model("relook"), tin, tout, approx, fresh)
                    raw2 = fw.parse(ans2)
                    if raw2:
                        fw.merge(ans, raw2, sources, find_quote)
                        walked = {k: fw.walk_type(k, ans[k], res["parts"], tb) for k in ans}
                        relooked = True
                        doubts, more = doubt_of(walked)
                        asked += more
                    else:
                        out["notes"].append("단계 다시 보기: AI 답을 읽지 못함")
                except Exception as e:
                    out["notes"].append(f"단계 다시 보기를 하지 못함: {type(e).__name__}")
            if not relooked:   # 다시 보지 못했으면 숲 보기 판정과 다른 것만으로는 반려하지 않는다 (단계표의 판정을 따름)
                doubts = [d for d in doubts if not d["why"].startswith("단계표로는")]
            bad = {}
            for d in doubts:
                bad.setdefault(d["type"], []).append(d)
            for t in out["types"]:
                w = walked.get(t["type"])
                if not w:
                    continue
                flash = t["verdict"]
                if t["type"] in bad:
                    asks = list(dict.fromkeys(fw.where_text(tb, d) for d in bad[t["type"]]))
                    t.update(verdict="REJECT", ask=" / ".join(asks), reason="확인되지 않는 단계가 있어 반려: " + "; ".join(f"{d['step']} ({d['why']})" for d in bad[t["type"]]))
                else:
                    line = fw.path_line(min(w["parts"], key=lambda r: fw.fs.VERDICTS.index(r["verdict"])))
                    t.update(verdict=w["verdict"], ask=(w["ask"] or t.get("ask") or "") if w["verdict"] in ("REJECT", "DROP") else "",
                             reason=t["reason"] if flash == w["verdict"] else f"단계표: {line}. {t['reason']}")
                t["path"] = " / ".join((f"{r['part']}: " if r["part"] else "") + fw.path_line(r) for r in w["parts"])
            final = max((t["verdict"] for t in out["types"]), key=lambda x: SEV[x], default="HOLD")
            out["final"] = "APPROVE" if final == "NA" else final
            ps = [r_["p"] for w in walked.values() for r in w["parts"] for r_ in [r["answers"].get(s_) or {} for s_, _ in r["path"]] if r_.get("p") is not None]
            out["confidence"] = min(ps) if ps else None
            out["route"] = ASKED if doubts else AGAIN_SURE if relooked else SURE
            if relooked:
                out["first"] = {"final": first_final, "confidence": None}
            out["notes"] += [f"의심 단계 {d['type']} {d['step']}: {d['why']}" for d in doubts]
            out["steps"] = step_record(ans, walked, doubts, asked)
            return out

        again = raw2 = None
        p, why = score(res)
        off = beyond(res)
        if off:
            out["notes"].append(off + " → 다시 봄")
        out["confidence"] = p
        b = band(p, st["sure"])
        if off:  # 확신이 높아도 다시 본다. 다시 볼 수 없으면 사람 확인으로
            b = "unsure"
        if b == "none":
            out["route"] = NO_SCORE + (f" ({why})" if why else "")
        elif b == "sure":
            out["route"] = SURE
        else:
            out["first"] = {"final": res["final"], "confidence": p}
            again = raw2 = None
            if relook and st["relook"]["on"]:
                nos = doc_nos(res, sources, int(st["relook"].get("max_files") or 4))
                try:
                    ans2, tin, tout, approx, fresh = relook(relook_prompt(prompt, res, p, off), nos)
                    spend("relook", model("relook"), tin, tout, approx, fresh)
                    raw2 = parse(ans2)
                    again = verify(raw2, sources, crit) if raw2 else None
                    if again is None:
                        out["notes"].append("다시 보기: AI 답을 읽지 못함")
                except Exception as e:
                    out["notes"].append(f"다시 보기를 하지 못함: {type(e).__name__}")
            if again:
                out.update({k: again[k] for k in ("final", "product", "parts", "doc_sets", "types")})
                out["notes"] += [f"다시 보기: {n}" for n in again["notes"]]
                if again["final"] != res["final"]:
                    out["notes"].append(f"다시 보기에서 판정이 바뀜: {KO[res['final']]} → {KO[again['final']]}")
                p2, _ = score(again)
                off2 = beyond(again)
                if off2:
                    out["notes"].append("다시 보기: " + off2 + " → 사람 확인")
                out["confidence"] = p2 if p2 is not None else p
                out["route"] = AGAIN_SURE if band(p2, st["sure"]) == "sure" and not off2 else HUMAN
            else:
                out["route"] = HUMAN
            out["need_human"] = out["route"] == HUMAN
        if sp["mode"] == "record":   # 판정에는 쓰지 않고, 단계표로 걸었다면 어땠을지만 적는다
            try:
                used = raw2 if again else raw
                res = again or res
                ans, walked = stepped(used)
                doubts, asked = doubt_of(walked, res["types"])
                out["steps"] = step_record(ans, walked, doubts, asked)
            except Exception as e:
                out["notes"].append(f"단계 방식 기록을 하지 못함: {type(e).__name__}")
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:150]}"
    return out


def msds_note(sources):
    """서류 글에서 코드가 꺼낸 MSDS 값 (CAS 번호·함량, 인화점, 15번의 위험물안전관리법 줄) → AI에 줄 참고 글 또는 ''."""
    from . import msds
    lines = []
    for s in sources:
        if s["kind"] != "doc" or not s.get("text") or not msds.looks_like(s.get("head", "") + "\n" + s["text"]):
            continue
        got = msds.read(s["text"])
        one = msds.lines(got)
        if one:
            lines.append(f"[{s['src']}] " + " / ".join(one))
    return ("코드가 MSDS에서 꺼낸 값 (숫자는 이 값을 우선해서 봅니다. 번호 검사에 걸린 CAS는 잘못 읽힌 것일 수 있습니다):\n" + "\n".join(lines)) if lines else ""


def doc_nos(res, sources, limit=4):
    """다시 볼 서류 번호: 근거·서류 묶음에 나온 것 먼저, 그다음 나머지."""
    nos = []
    for t in res["types"]:
        for q in t["quotes"]:
            m = re.match(r"구비서류 (\d+)번", q["where"])
            if m and int(m[1]) not in nos:
                nos.append(int(m[1]))
    for s in res.get("doc_sets") or []:
        for n in s.get("files") or []:
            if str(n).isdigit() and int(n) not in nos:
                nos.append(int(n))
    nos += [s["no"] for s in sources if s["kind"] == "doc" and isinstance(s.get("no"), int) and s["no"] not in nos]
    return nos[:limit]


def relook_prompt(prompt, res, p, off=""):
    if off:
        why = (f"\n이 판정을 따로 살펴보니 {off}. 판정 기준과 '서류에서 볼 것'에 적힌 항목만으로 다시 판단하세요. "
               "서류의 작성일자, 파일을 나눠 낸 것, 쪽 순서, 서식은 사유가 아닙니다. 나눠 낸 파일은 모두 합친 한 통으로 봅니다. 구비서류 원본 파일을 함께 붙였으니 원본을 직접 보고 "
               "(도장, 상품 번호·목록, 제조사·판매자명) 같은 JSON 형식으로 답하세요. 기준에 적힌 항목에 정말 문제가 있으면 그 항목을 사유로 적습니다.")
        return (prompt + "\n\n[다시 보기]\n앞서 이렇게 판정했습니다: " + KO.get(res["final"], res["final"]) + " — "
                + " / ".join(f"{t['name']}: {KO.get(t['verdict'], t['verdict'])} ({t['reason'][:120]})" for t in res["types"] if t["verdict"] != "NA") + why)
    return (prompt + "\n\n[다시 보기]\n앞서 이렇게 판정했습니다: " + KO.get(res["final"], res["final"]) + " — "
            + " / ".join(f"{t['name']}: {KO.get(t['verdict'], t['verdict'])} ({t['reason'][:120]})" for t in res["types"] if t["verdict"] != "NA")
            + f"\n이 판정이 맞을 확률을 따로 재 보니 {p:.2f}로 낮게 나왔습니다. 구비서류 원본 파일을 함께 붙였으니 원본을 직접 보고 "
              "(도장, 나눠 낸 쪽, 상품 번호·목록, 제조사·판매자명) 처음부터 다시 판단해 같은 JSON 형식으로 답하세요. 앞선 판정이 맞으면 그대로 답해도 됩니다.")


# ---- 화면·엑셀용 ----
def to_explain(f):
    """신규 방식 결과 → 기존 '판정 이유' 묶음과 같은 모양 (엑셀 검수결과 시트와 단건 화면이 그대로 그린다)."""
    def item(t):
        detail = [f"{c['item']}: {dict(ok='맞음', bad='문제', unknown='확인 못 함')[c['state']]}" + (f" ({c['note']})" if c["note"] else "") for c in t["checks"]]
        return {"type": t["name"], "check": t["type"], "verdict": t["verdict"], "reason": t["reason"],
                "quotes": [{"q": q["q"], "where": q["where"], "ctx": q["q"], "why": ""} for q in t["quotes"]],
                "action": t.get("ask") or "", "detail": detail, "ref": t.get("ref") or ""}
    types = (f or {}).get("types") or []
    items = sorted((item(t) for t in types if t["verdict"] in ("DROP", "REJECT", "HOLD")), key=lambda x: -SEV[x["verdict"]])
    passed = [item(t) for t in types if t["verdict"] == "APPROVE" and t["type"] != "ALL"]
    return {"verdict": (f or {}).get("final", ""), "verdict_ko": KO.get((f or {}).get("final", ""), ""), "items": items, "passed": passed}


def case_text(product, f=None):
    """지난 사례로 쌓을 상품 요약 (글자만): 상품명, 무엇인지, 고시 앞부분, 서류 종류."""
    src = sources_of(product)
    name = src[0]["text"]
    notice = " ".join(s["text"] for s in src if s["kind"] == "notice")[:400]
    docs = ", ".join(dict.fromkeys(s.get("head", "").split(" · ")[0] for s in src if s["kind"] == "doc" and s.get("head")))
    body = " ".join(s["text"] for s in src if s["kind"] in ("image", "text"))[:600]
    return "\n".join(x for x in (name, (f or {}).get("product", ""), f"고시: {notice}" if notice else "", f"서류: {docs}" if docs else "", body) if x)
