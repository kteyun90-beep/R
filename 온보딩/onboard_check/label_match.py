"""셀러가 낸 라벨이 이 상품의 옵션(향·맛·종류)·제품 라인에 맞는지 본다.

기준
- 같은 상품 번호 안에서 제품 라인이 같으면 라벨은 하나로 충분하다 (라일락 상품에 같은 라인의 라벤더 라벨도 인정).
- 제품 라인이 다르면 라인마다 라벨이 있어야 한다.
- 팔지 않는 옵션의 라벨, 옵션이 적히지 않은 라벨은 받지 않는다.
- 이름은 똑같지 않아도 된다: 글자가 더 붙음, 일부만 같음, 외국어를 옮겨 적음, 표기 차이.

글자로 확실히 맞으면 AI를 부르지 않는다. 다른 옵션 목록을 모르면 '다른 옵션'이라고 해서 반려하지 않고 사람 확인으로 넘긴다.
"""
from __future__ import annotations

import re

# 내용물이 달라지는 옵션(kind) / 옵션인지 그냥 설명인지 모르는 속성(type: '종류: 스틱형') / 색상(color). 수량·용량·크기는 쓰지 않는다
KIND_KEY_RE = re.compile(r"향|맛|라인|옵션|품종")
TYPE_KEY_RE = re.compile(r"종류|타입|유형")
COLOR_KEY_RE = re.compile(r"색|컬러|color", re.I)
SKIP_KEY_RE = re.compile(r"수량|개수|용량|중량|무게|사이즈|크기|단위|브랜드|제조|방향(?!제)|길이|피부|성별|연령")
QTY_RE = re.compile(r"^\s*(약\s*)?\d+([.,]\d+)?\s*(개입?|병|매입?|장|입|통|팩|세트|박스|ea|p|ml|㎖|l|ℓ|리터|g|kg|㎏|mg|cm|mm|m|호|롤|포|정|캡슐)?\s*(x\s*\d+\s*\S{0,3})?\s*$", re.I)
_NONE_RE = re.compile(r"^\s*(없음|해당\s*없음|상세.*참조|기타|단품|단일(\s*(상품|옵션|색상|품))?|본품|기본|무향|혼합\s*색상|-|none|n/?a)\s*$", re.I)
_TOKEN_RE = re.compile(r"[가-힣]+|[A-Za-z]+|\d+(?:\.\d+)?(?:ml|㎖|l|g|kg|개|매|병|p|ea)?", re.I)
_GENERIC = {"향", "맛", "색", "옵션", "본품", "리필", "리필용", "용", "개", "제품", "정품", "국내", "공식"}
MAX_NAMES = 60


# 수량에 딸려 오는 물건만 붙은 값("4개+케이스", "2개 + 파우치 증정")은 수량과 같다: 라벨과 견줄 옵션이 아니다 (수정 154)
_EXTRA_RE = re.compile(r"^\s*((휴대용?|전용|보관)\s*)?(케이스|보관함|보관통|파우치|사은품)\s*(\d+\s*개)?\s*(증정|포함)?\s*$")


def qty_only(value):
    """값이 수량뿐이거나 수량에 케이스·파우치 같은 딸린 물건만 붙었으면 True. 향·맛·종류 이름이 하나라도 있으면 False."""
    if QTY_RE.match(str(value or "")):
        return True
    parts = [x for x in re.split(r"[+&/()\[\]]|및", str(value or "")) if x.strip()]
    return (len(parts) > 1 and any(QTY_RE.match(x) for x in parts)
            and all(QTY_RE.match(x) or _EXTRA_RE.match(x) for x in parts))


def tokens(text):
    out = {t.lower() for t in _TOKEN_RE.findall(str(text or ""))}
    out = {re.sub(r"(?<=[가-힣]{2})향$", "", t) for t in out}
    return {t for t in out if not re.match(r"\d", t) and t not in _GENERIC and len(t) > 1}


def attr_rows(attrs):
    return [(str(a.get("attributeName") or a.get("attributeTypeName") or ""), str(a.get("attributeValue") or a.get("attributeValueName") or ""))
            for a in attrs or [] if isinstance(a, dict)]


def my_options(name, attrs, item_name="", color=False):
    """이 상품의 옵션 → [(종류 "kind" | "type" | "color", 값)]. 상품명 쉼표 뒤의 말도 수량이 아니면 옵션으로 본다."""
    out = []
    for k, v in attr_rows(attrs):
        if not v.strip() or _NONE_RE.match(v) or qty_only(v):
            continue
        if COLOR_KEY_RE.search(k):
            if color:
                out.append(("color", v.strip()))
        elif KIND_KEY_RE.search(k) and not SKIP_KEY_RE.search(k):
            out.append(("kind", v.strip()))
        elif TYPE_KEY_RE.search(k) and not SKIP_KEY_RE.search(k):
            out.append(("type", v.strip()))
    if not any(k == "kind" for k, _ in out):
        for p in [x for s in (item_name, ",".join(str(name or "").split(",")[1:])) for x in str(s or "").split(",")]:
            if p.strip() and not qty_only(p) and not _NONE_RE.match(p) and tokens(p):
                out.append(("type", p.strip()))
    return list(dict.fromkeys(out))


def family_names(items):
    """같은 상품의 옵션들(상품 파일의 items) → 이름 목록. 목록을 모르거나 이름이 빠진 옵션이 있으면 None."""
    if not items:
        return None
    out = []
    for it in items or []:
        if isinstance(it, str):
            n = it
        elif isinstance(it, dict):
            n = str(it.get("itemName") or it.get("sellerProductItemName") or it.get("vendorItemName") or "")
            extra = [v for k, v in attr_rows(it.get("attributes") or it.get("attrs")) if v.strip() and not SKIP_KEY_RE.search(k) and v not in n]
            n = " ".join([n] + extra)
        else:
            continue
        if not n.strip():
            return None
        out.append(n.strip())
    return list(dict.fromkeys(out)) or None


def family_note(source, items, error=""):
    """옵션 목록을 어디서 읽었고 무엇이 들어 있었는지, 못 읽었으면 왜인지 한 줄 (수정 143). 판정에는 쓰지 않고 결과표에 보여 주기만 한다."""
    if error:
        return f"옵션 목록을 읽지 못함 ({source}: {error})"
    items = [it for it in items or [] if isinstance(it, (str, dict))]
    if not items:
        return f"옵션 목록 없음 ({source}에 옵션이 들어 있지 않음)"
    names = family_names(items)
    if names is None:
        blank = sum(1 for it in items if family_names([it]) is None)
        return f"옵션 목록을 쓰지 못함 ({source}의 옵션 {len(items)}개 가운데 {blank}개에 이름이 없음)"
    more = f" 외 {len(names) - 5}개" if len(names) > 5 else ""
    return f"옵션 목록 {len(names)}개 ({source}): " + ", ".join(n[:30] for n in names[:5]) + more


def real_options(options, family):
    """전체 옵션 목록을 알면 옵션마다 달라지는 값만 남긴다 (모든 옵션에 똑같이 붙는 '스틱형'은 옵션이 아니다). 달라지는 값은 종류를 'kind'로 본다."""
    if not family:
        return options
    if len(family) == 1:
        return [o for o in options if o[0] == "kind"]
    vary = [(k, v) for k, v in options if any(not tokens(v) <= tokens(n) for n in family)]
    return [("kind" if k == "type" else k, v) for k, v in vary]


def same_text(options, label_names, base_name):
    """글자만으로 이 옵션의 라벨이 확실하면 그 라벨 이름 (없으면 ''). 남는 말까지 같아야 한다: '바질'과 '바질 만다린'은 확실하지 않다."""
    want = set().union(*[tokens(v) for _, v in options]) if options else set()
    base = tokens(base_name) - want
    if not want:
        return ""
    return next((n for n in label_names if tokens(n) - base == want - base and want - base), "")


def _squash(text):
    return re.sub(r"[^0-9a-z가-힣]", "", str(text or "").lower())


def label_in_name(options, attrs, label_names, name):
    """라벨 제품명이 상품명에 통째로 들어 있으면 그 라벨 이름, 아니면 '' (수정 144).

    업무 가이드(라벨 매칭 기준): 옵션명이 라벨 제품명을 포함하고 글자가 더 붙은 것은 같은 것으로 본다.
    좁게 쓴다: 잡힌 옵션이 모두 '종류·타입·유형' 속성에서 온 값(옵션인지 설명인지 모르는 값)일 때만,
    그리고 라벨 제품명(/·괄호로 나뉜 조각 하나)이 4자 이상이고 상품명의 첫 단어(브랜드·제품 이름)를 담고 있을 때만.
    향·맛 같은 확실한 옵션, 색상, 상품명 쉼표 뒤에서 온 옵션이 있으면 쓰지 않는다 (전처럼 AI에게 묻는다)."""
    desc = {v.strip() for k, v in attr_rows(attrs) if TYPE_KEY_RE.search(k) and not KIND_KEY_RE.search(k)}
    if not options or any(k != "type" or v not in desc for k, v in options):
        return ""
    full = _squash(name)
    head = _squash((str(name or "").split() or [""])[0])
    if len(head) < 2:
        return ""
    for n in label_names:
        for part in re.split(r"[/()\[\]]", str(n)):
            sq = _squash(part)
            if len(sq) >= 4 and head in sq and sq in full:
                return n
    return ""


PROMPT = """판매자가 제출한 라벨이 이 상품의 라벨이 맞는지 이름으로 확인해 JSON 하나만 답하세요.
상품명: {name}
이 상품의 옵션: {option}
같은 상품의 전체 옵션 목록: {family}
제출한 라벨에 적힌 제품명:
{labels}

이름이 똑같지 않아도 같은 것으로 봅니다: 글자가 더 붙음, 일부만 같고 나머지는 상품 설명, 외국어를 우리말로 옮기거나 소리 나는 대로 적음, 한두 글자 표기 차이, 뜻이 같은 말.
단, 한쪽에만 다른 향·맛 이름이 더 있으면('바질'과 '바질 만다린') unsure 로 답하세요.
보기:
- own: 라벨이 이 옵션의 것임
- same_line: 라벨이 전체 옵션 목록에 있는 다른 옵션의 것이고, 이 옵션과 제품 라인(시리즈·등급 이름)이 같음. 향·맛·색·개수만 다르면 같은 라인
- other_line: 라벨이 목록에 있는 다른 옵션의 것인데 이 옵션과 제품 라인이 다름
- no_option: 라벨에 제품 이름만 있고 향·맛·종류·색 같은 옵션이 적혀 있지 않음
- not_listed: 라벨이 이 옵션도 아니고 목록에도 없는 다른 옵션·다른 제품의 것
- unsure: 판단하기 어려움
라벨이 여러 개면 이 상품에 가장 잘 맞는 것으로 고르세요.
{{"label": 고른 라벨 번호, "match": "보기 이름 하나", "lines_without_label": 목록에 있는 제품 라인 가운데 맞는 라벨이 없는 라인 이름 목록 (라인 구분이 없거나 목록이 없으면 []), "why": "짧은 이유"}}"""
MATCHES = ("own", "same_line", "other_line", "no_option", "not_listed", "unsure")


def prompt(name, options, family, label_names):
    return PROMPT.format(name=str(name)[:120], option=" / ".join(v for _, v in options)[:120],
                         family="\n" + "\n".join(f"- {x[:80]}" for x in family[:MAX_NAMES]) if family else "(알 수 없음)",
                         labels="\n".join(f"{i}. {x[:100]}" for i, x in enumerate(label_names, 1)))


def judge(ans, options, family, label_names):
    """AI 답 → ("ok" | "reject" | "hold", 이유)."""
    if not isinstance(ans, dict) or str(ans.get("match") or "").strip().lower() not in MATCHES:
        return "hold", "라벨이 이 옵션의 것인지 AI로 확인하지 못함"
    m = str(ans["match"]).strip().lower()
    try:
        label = label_names[int(ans.get("label")) - 1]
    except (TypeError, ValueError, IndexError):
        label = label_names[0]
    opt = " / ".join(v for _, v in options)[:40]
    pair = f"(옵션 '{opt}', 라벨 '{label[:40]}')"
    why = str(ans.get("why") or "").strip()[:60]
    tail = f": {why}" if why else ""
    if m == "own":
        return "ok", f"라벨이 이 옵션과 맞음 {pair}"
    if m == "unsure":
        return "hold", f"라벨이 이 옵션의 것인지 애매함 {pair}{tail}"
    if m == "no_option":
        if family and len(family) == 1:
            return "ok", f"옵션이 하나뿐인 상품이라 라벨에 옵션이 없어도 됨 {pair}"
        if not family or len(family) < 2:
            return "hold", f"옵션이 적혀 있지 않은 라벨인데 옵션이 여러 개인 상품인지 알 수 없음 {pair}"
        if not any(k == "kind" for k, _ in options):
            return "hold", f"라벨에 색상이 적혀 있지 않음 {pair}"
        return "reject", f"옵션이 적혀 있지 않은 라벨 {pair}"
    if not family or len(family) < 2:
        return "hold", f"라벨이 다른 옵션의 것으로 보임. 같은 상품의 옵션 목록을 알 수 없어 확인 필요 {pair}"
    if m == "same_line":
        return "ok", f"같은 제품 라인의 다른 옵션 라벨이라 인정 {pair}"
    if m == "other_line":
        return "reject", f"다른 제품 라인의 라벨만 있음 → 이 라인의 라벨 필요 {pair}"
    if len(family) > MAX_NAMES:
        return "hold", f"옵션이 {len(family)}개라 목록을 다 견주지 못함 {pair}"
    return "reject", f"판매하는 옵션에 없는 라벨 {pair}"


def line_note(ans, family):
    """라벨이 없는 다른 제품 라인 안내 (판정에는 쓰지 않음: 그 라인의 옵션은 그 옵션을 검수할 때 반려된다)."""
    rows = ans.get("lines_without_label") if isinstance(ans, dict) and family else None
    rows = [str(x).strip()[:20] for x in rows or [] if str(x).strip()] if isinstance(rows, list) else []
    return "라벨이 없는 제품 라인: " + ", ".join(rows[:5]) if rows else ""
