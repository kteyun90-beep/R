"""업무 매뉴얼 점검표(checklist.json) 순서대로 표시사항을 검사.

- 무엇을 볼지(점검항목)는 매뉴얼에서, 판정 기준은 법제처 API 로 받은 현행 법령에서 가져와요.
- 매뉴얼에 적힌 기준 문구는 과거 법령일 수 있어서 '참고'로만 보여 줘요.
- 항목마다 검사 방식이 달라요.
    auto  : 이미지에서 읽은 글자로 자동 판정
    calc  : 숫자를 계산해서 판정 (영양성분 등)
    cond  : 조건(원재료·문구)이 보이면 필요한 표시가 있는지 판정
    size  : 글씨 크기·면적 등 치수가 필요 → 사람 확인
    doc   : 품목제조보고·배합비 등 다른 자료와 대조 → 사람 확인
    judge : 오인·과대광고 등 사람 판단 (의심 표현은 찾아서 보여 줌)
"""
import json
import re
from pathlib import Path

import lawcache as lc

ROOT = Path(__file__).resolve().parent
PATH = ROOT / "checklist.json"
STATUS = {"ok": "적합", "fail": "부적합 의심", "check": "사람 확인", "na": "해당 없음"}
MODES = {"auto": "글자 자동", "calc": "숫자 계산", "cond": "조건부 자동", "size": "치수·디자인",
         "doc": "자료 대조", "judge": "사람 판단", "manual": "사람 확인"}

_cache = {"mtime": None, "data": None}


def load() -> dict:
    if not PATH.exists():
        return {"source": None, "sheets": {}}
    m = PATH.stat().st_mtime
    if _cache["mtime"] != m:
        _cache.update(mtime=m, data=json.loads(PATH.read_text(encoding="utf-8")))
    return _cache["data"]


def sheets() -> list[dict]:
    return [{"key": k, "name": v["name"], "count": len(v["items"])} for k, v in load()["sheets"].items()]


def _n(s: str) -> str:
    return re.sub(r"\s", "", s or "")


# ------------------------------------------------------------------ 검사에 쓰는 글자 정보
ATTRS = [("import", "수입식품"), ("oem", "해외 OEM(주문자상표부착)"), ("chilled", "냉장"), ("frozen", "냉동"), ("livestock", "축산물"),
         ("retort", "레토르트"), ("canned", "통·병조림"), ("set", "세트상품"), ("photo", "조리 사진·그림 사용"),
         ("nitrogen", "질소 등 가스 충전"), ("freshness", "신선도 유지제 동봉"), ("heat", "유탕·살균·멸균 제품"),
         ("infant", "영·유아용"), ("repack", "소분·재포장"), ("tablet", "정제·캡슐"), ("reduced", "내용량 줄인 제품"),
         ("irradiated", "방사선 조사 원료")]
ATTR_LABEL = dict(ATTRS)
GROUP_LABEL = {"식품의": "식품의 유형", "(공통)": "정보표시면 (공통)"}


class Ctx:
    def __init__(self, lines, base, attrs=None):
        self.attrs = None if attrs is None else set(attrs)      # None = 제품 특성을 아직 지정하지 않음
        self.lines = lines
        self.text = "\n".join(lines)
        self.flat = _n(self.text)
        import labelcheck
        self.cross = labelcheck._cross_lines(lines)             # 혼입 우려 문구 줄
        self.base = {r["id"]: r for r in base["results"]}       # labelcheck 의 기본 13개 규칙 결과
        # 원재료명 칸: '원재료명' 글자가 여러 줄 칸의 가운데에 찍히는 경우가 있어 위아래로 넓혀서 잡음
        head = r"\s*[:•·\-]?\s*(제품명|식품유형|식품의유형|영양정보|영양성분|보관방법|소비기한|유통기한|내용량|품목|반품|제조원|판매원|포장재질)"
        stop = lambda l: bool(re.match(head, _n(l))) or bool(re.search(r"함유\s*$", l.strip())) or l in self.cross
        ing = [i for i, l in enumerate(lines) if "원재료" in _n(l)]
        self.ingr = ""
        if ing:
            a = b = ing[0]
            while a > 0 and ing[0] - a < 4 and not stop(lines[a - 1]):
                a -= 1
            while b + 1 < len(lines) and b - ing[0] < 8 and not stop(lines[b + 1]):
                b += 1
            self.ingr = "\n".join(lines[a:b + 1])

    def find(self, *pats, where=None):
        """정규식 중 하나라도 맞는 줄들 (띄어쓰기 무시)."""
        src = (where if where is not None else self.text).splitlines()
        out = []
        for l in src:
            if any(re.search(p, _n(l), re.I) for p in pats):
                out.append(l)
        return out


CORE_KEYS = ("std", "rule", "act", "decree")
# 구분별로 먼저 찾아볼 관련 고시와, 항목에 근거 문구가 따로 없을 때 쓸 기본 문구
GROUP_LAW = {
    "농수산물의 원산지 표시요령": (("origin",), ["원산지", "표시"]),
    "유전자재조합": (("gmo",), ["유전자변형", "표시"]),
    "부당한표시광고": (("unfair",), ["부당한 표시"]),
    "나트륨": (("sodium",), ["나트륨", "비교"]),
    "건기식": (("hff",), ["건강기능식품"]),
    "고카페인": (("std", "rule", "kidsnut"), None),
}


def _law(phrases, group=""):
    """현행 법령에서 근거 조문을 찾음. 구분에 맞는 관련 고시가 있으면 거기서 먼저 찾고, 없으면 기본 법령에서."""
    keys, default = GROUP_LAW.get(group, ((), None))
    cands = [phrases] if phrases else []
    if default:
        cands.append(default)               # 항목 문구로 못 찾으면 구분의 기본 문구로
    for ph in cands:
        for ks in ([keys] if keys else []) + [CORE_KEYS]:
            b = lc.find_basis(list(ph), ks)
            if b:
                return b
    return None


# ------------------------------------------------------------------ 숫자 계산 (영양성분)
DAILY_FALLBACK = {"탄수화물": 324, "당류": 100, "단백질": 55, "지방": 54, "포화지방": 15, "콜레스테롤": 300, "나트륨": 2000}
NUT_UNIT = {"나트륨": "mg", "콜레스테롤": "mg", "탄수화물": "g", "당류": "g", "지방": "g", "트랜스지방": "g", "포화지방": "g", "단백질": "g"}


def daily_values() -> tuple[dict, dict | None]:
    """1일 영양성분 기준치를 현행 시행규칙 별표에서 읽음. 못 읽으면 내장 값."""
    for seg in lc.load("rule"):
        if "1일영양성분기준치" not in _n(seg["title"]) and "1일영양성분기준치" not in _n(seg["text"][:300]):
            continue
        out = {}
        for name in DAILY_FALLBACK:
            m = re.search(r"[│┃|\s]" + name + r"\s*[│┃|]\s*([\d,.]+)\s*(g|㎎|mg|㎍)", seg["text"])
            if m:
                out[name] = float(m.group(1).replace(",", ""))
        if len(out) >= 5:
            return {**DAILY_FALLBACK, **out}, {"key": "rule", "law": lc.SOURCE_NAMES["rule"], "ref": seg["ref"], "title": seg["title"],
                                               "excerpt": lc.excerpt(seg["text"], "탄수화물"), "link": lc.law_link("rule", seg["ref"])}
    return DAILY_FALLBACK, None


def nutrition_rows(ctx) -> dict:
    """'나트륨 830mg 42%' 같은 표시를 읽어 {이름: (값, 단위, %)}."""
    out = {}
    t = re.sub(r"[㎎]", "mg", ctx.text)
    for name in sorted(NUT_UNIT, key=len, reverse=True):
        m = re.search(r"(?<![가-힣])" + name + r"\s*[:：]?\s*(\d[\d,.]*)\s*(mg|g|㎍)?\s*(미만)?\s*(?:[/|]?\s*(\d{1,3})\s*%)?", t)
        if m and name not in out:
            out[name] = {"value": float(m.group(1).replace(",", "")), "unit": (m.group(2) or "").lower(),
                         "under": bool(m.group(3)), "pct": int(m.group(4)) if m.group(4) else None, "raw": m.group(0).strip()}
            t = t[:m.start()] + " " * (m.end() - m.start()) + t[m.end():]      # '지방'이 '포화지방' 안에서 다시 잡히지 않게
    return out


def f_nut_pct(ctx, it):
    rows = nutrition_rows(ctx)
    dv, basis = daily_values()
    bad, good = [], []
    for name, r in rows.items():
        if name not in dv or r["pct"] is None or r["under"]:
            continue
        want = round(r["value"] / dv[name] * 100 + 1e-9)
        (good if want == r["pct"] else bad).append(
            f"{name} {r['value']:g}{r['unit']} → {want}% (표시 {r['pct']}%)")
    src = "" if basis else " (법령에서 기준치를 못 읽어 내장 값 사용)"
    if bad:
        return "fail", "기준치 비율(%)이 계산과 달라요: " + ", ".join(bad) + src, [rows[b.split()[0]]["raw"] for b in bad], basis
    if good:
        return "ok", f"기준치 비율 {len(good)}개가 계산과 맞아요." + src, good[:3], basis
    return "check", "영양성분 수치와 %를 글자에서 읽지 못했어요. OCR 글자를 확인하세요.", [], basis


def f_nut_units(ctx, it):
    rows = nutrition_rows(ctx)
    if not rows:
        return "check", "영양성분 수치를 읽지 못했어요.", [], None
    bad = [f"{n} {r['raw']}" for n, r in rows.items() if r["unit"] and r["unit"] != NUT_UNIT[n]]
    if bad:
        return "fail", "단위가 기준과 달라요 (나트륨·콜레스테롤은 mg, 나머지는 g): " + ", ".join(bad), bad, None
    return "ok", "읽은 영양성분의 단위가 기준과 맞아요.", [r["raw"] for r in rows.values()][:3], None


def f_kcal_calc(ctx, it):
    rows = nutrition_rows(ctx)
    m = re.search(r"(\d[\d,.]*)\s*k?ca[lI1|]", ctx.text, re.I)
    need = ("탄수화물", "단백질", "지방")
    if not m or not all(n in rows for n in need):
        return "check", "열량 또는 탄수화물·단백질·지방 수치를 읽지 못해 계산하지 못했어요.", [], None
    kcal = float(m.group(1).replace(",", ""))
    est = rows["탄수화물"]["value"] * 4 + rows["단백질"]["value"] * 4 + rows["지방"]["value"] * 9
    d = f"표시 {kcal:g}kcal · 계산 {est:g}kcal (탄수화물×4 + 단백질×4 + 지방×9)"
    if est and abs(kcal - est) / est > 0.2:
        return "check", "표시 열량이 계산값과 20% 넘게 달라요. " + d + ". 당알코올·식이섬유 등이 있으면 다를 수 있어요.", [m.group(0)], None
    return "ok", d, [m.group(0)], None


# ------------------------------------------------------------------ 글자 검사
def f_hangul(ctx, it):
    ko = len(re.findall(r"[가-힣]", ctx.text))
    en = len(re.findall(r"[A-Za-z]", ctx.text))
    if ko + en == 0:
        return "check", "글자를 읽지 못했어요.", [], None
    ratio = ko / (ko + en)
    if ratio < 0.5:
        return "check", f"읽은 글자 중 한글이 {ratio:.0%}예요. 한글 표시가 원칙이고 외국어는 한글보다 크면 안 돼요. 수입·상표 예외인지 확인하세요.", [], None
    return "ok", f"한글로 표시되어 있어요 (읽은 글자 중 한글 {ratio:.0%}). 외국어 글씨가 한글보다 큰지는 눈으로 확인하세요.", [], None


def f_qty_kcal(ctx, it):
    if not ctx.find("영양정보", "영양성분"):
        return "na", "영양정보 표를 찾지 못해 영양표시 대상이 아닌 것으로 봤어요. 대상 식품이면 직접 확인하세요.", [], None
    ev = ctx.find(r"\d[\d,.]*[a-zA-Z㎖ℓ㎏]{0,2}\([\d,.]+k?ca[lI1|]")     # 단위 글자를 OCR이 잘못 읽어도 찾도록 느슨하게
    if ev:
        return "ok", "내용량 뒤에 열량이 함께 표시되어 있어요.", ev[:1], None
    return "fail", "'내용량(열량)' 형태를 찾지 못했어요. 예: 100 g(240 kcal)", ctx.find("내용량")[:1], None


def f_unit_space(ctx, it):
    ev = [l for l in ctx.lines if re.search(r"내용량|중량|용량", _n(l)) and re.search(r"\d(?:g|kg|mL|ml|L|㎖|ℓ)\b", l)]
    if ev:
        return "check", "숫자와 단위가 붙어 있는 것처럼 읽혔어요 (예: 10 g). OCR이 띄어쓰기를 놓쳤을 수도 있으니 원본을 확인하세요.", ev[:2], None
    if ctx.find("내용량"):
        return "ok", "내용량의 숫자와 단위 사이가 띄어져 있어요.", ctx.find("내용량")[:1], None
    return "check", "내용량 표시를 찾지 못했어요.", [], None


def f_unit_form(ctx, it):
    ev = [l for l in ctx.lines if re.search(r"\d\s*(?:ML|Ml|KG|Kg|kG|Gr|gr|cc|CC|㏄)\b", l)]
    if ev:
        return "check", "단위 표기가 g, kg, mL, L 형태가 아닌 것으로 읽혔어요. OCR 대소문자 오류일 수 있으니 확인하세요.", ev[:2], None
    return "ok", "단위 표기에서 문제를 찾지 못했어요.", [], None


DATE_OK = [r"\d{2,4}[.년]\d{1,2}[.월]\d{1,2}일?까지", r"제조일로부터\d+(일|개월|월|년)", r"\d{1,2}월\d{1,2}일\d{1,2}시까지",
           r"(소비기한|품질유지기한)[:：]?\d{2,4}[.년/-]\d{1,2}[.월/-]\d{1,2}"]
DATE_REF = r"(별도|상단|하단|측면|후면|전면|뒷면|옆면|뚜껑|밑면|표시일|표기일|각인).{0,6}(표시|표기|까지)|표시일까지|표기일까지"


def f_date_place(ctx, it):
    ev = ctx.find("소비기한", "품질유지기한", "제조연월일", "제조일자", "유통기한")
    if not ev:
        return "fail", "소비기한(또는 제조연월일·품질유지기한) 표시를 찾지 못했어요.", [], None
    if any(re.search(DATE_REF, _n(l)) for l in ev) or any(re.search(p, _n(l)) for l in ev for p in DATE_OK):
        return "ok", "날짜 또는 날짜 표시 위치가 적혀 있어요.", ev[:2], None
    return "check", "소비기한 항목은 있지만 날짜나 표시 위치('상단 표시일까지' 등)를 읽지 못했어요.", ev[:2], None


def f_date_form(ctx, it):
    ev = ctx.find("소비기한", "품질유지기한", "제조연월일", "제조일자", "유통기한")
    old = ctx.find("유통기한")
    if old and not ctx.find("소비기한"):
        return "fail", "'유통기한'으로 표시되어 있어요. 현행은 '소비기한' 표시예요 (일부 품목 유예 여부 확인).", old[:1], None
    if not ev:
        return "fail", "소비기한 표시를 찾지 못했어요.", [], None
    if any(re.search(p, _n(l)) for l in ev for p in DATE_OK):
        return "ok", "날짜 표시 형식이 기준에 맞아요.", ev[:2], None
    if any(re.search(DATE_REF, _n(l)) for l in ev):
        return "ok", "날짜는 별도 위치에 찍는 것으로 표시되어 있어요. 실제 날인 형식은 생산 시 확인하세요.", ev[:2], None
    return "check", "날짜 표시 형식('○○년 ○○월 ○○일까지', '제조일로부터 ○○일까지' 등)을 읽지 못했어요.", ev[:2], None


def f_cold_temp(ctx, it):
    ev = ctx.find("냉장", "냉동")
    cold = ctx.attrs and ({"chilled", "frozen"} & ctx.attrs)
    if not ev and not cold:
        return "na", "'냉장'·'냉동' 표시가 없어 실온 제품으로 봤어요.", [], None
    if not ev:
        return "fail", "제품 특성은 냉장·냉동인데 '냉장보관'·'냉동보관' 표시를 찾지 못했어요.", [], None
    if re.search(r"-?\d+\s*(℃|°C|ºC|˚C|도)", ctx.text):
        return "ok", "냉장·냉동 보관 표시와 온도가 있어요.", ev[:2], None
    return "fail", "냉장·냉동 제품인데 보관 온도(예: 0~10℃, -18℃ 이하)를 찾지 못했어요.", ev[:2], None


def f_flavor(ctx, it):
    ev = [l for l in ctx.ingr.splitlines() if re.search(r"(?<!천연)(?<!합성)(?<!착)향료", _n(l))]
    if "향료" not in _n(ctx.ingr):
        return "na", "원재료명에서 향료를 찾지 못했어요.", [], None
    if ev:
        return "check", "'향료'가 천연/합성 구분 없이 적힌 것으로 읽혔어요. 현행 기준에서 허용되는 표기인지 확인하세요.", ev[:1], None
    return "ok", "향료가 천연향료·합성향료로 구분되어 있어요.", ctx.find("향료", where=ctx.ingr)[:1], None


def f_packaging(ctx, it):
    ev = ctx.find(r"포장재질", r"폴리에틸렌|폴리프로필렌|폴리스티렌|알루미늄|폴리에스테르|나일론", r"(^|[^A-Za-z])(PE|PP|PET|OPP|LDPE|HDPE|PS|LLDPE|CPP)([^A-Za-z]|$)")
    if ev:
        return "ok", "포장재질 표시를 찾았어요.", ev[:2], None
    return "fail", "포장재질 표시(예: 폴리에틸렌, PP)를 찾지 못했어요. 분리배출 표시로 생략하는 경우인지 확인하세요.", [], None


ACIDS = r"(구연|젖|인|초|탄|글루탐|아스코르브|지방|안식향|소브|사과|주석|푸마르|호박|아미노|핵|염|질|황|엽|니코틴|판토텐|알긴|스테아린)산"
ORIGIN_MARK = r"(국산|국내산|외국산|수입산|원양산|[가-힣]{1,7}산)(?=[\d\s,(){}\[\]%]|$)"
RAW_OF = {"소맥분": "밀", "밀가루": "밀", "대두유": "콩", "대두": "콩", "옥배유": "옥수수", "쇠고기": "소", "돼지고기": "돼지", "닭고기": "닭",
          "정제소금": "소금", "천일염": "소금", "고춧가루": "고추", "쌀가루": "쌀", "찹쌀가루": "찹쌀", "탈지분유": "우유", "전지분유": "우유"}
SUGARS = r"설탕|백설탕|정백당|포도당|과당|물엿|올리고당|당류가공품|결정과당|액상과당|덱스트린"


def ingredients(text: str) -> list[dict]:
    """원재료명 칸을 원료 단위로 나눔 (괄호 밖 쉼표 기준). [{"name", "inner", "raw"}]"""
    t = re.sub(r"원재료명?(및함량)?\s*[:：]?", "", " ".join(text.splitlines()))
    out, depth, cur = [], 0, ""
    for ch in t:
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            out.append(cur); cur = ""
        else:
            cur += ch
    out.append(cur)
    res = []
    for raw in out:
        raw = raw.strip()
        m = re.match(r"[^({\[]+", raw)
        name = _n(m.group()) if m else ""
        if name and re.search(r"[가-힣]", name):
            res.append({"name": name, "inner": raw[len(m.group()):], "raw": raw})
    return res


def _has_origin(x: dict) -> bool:
    return any(not re.fullmatch(ACIDS, m.group(1)) for m in re.finditer(ORIGIN_MARK, x["inner"]))


def f_origin(ctx, it):
    """원재료명 앞쪽(많이 쓴 순서) 원료에 원산지가 붙어 있는지. 몇 순위까지인지와 대상 품목은 법령 DB에서 읽음."""
    import lawdata
    rule, items = lawdata.origin_rule(), lawdata.origin_items()
    r, lists = rule["value"], items["value"]
    known = set(lists["agri"]) | set(lists["fish"])
    ing = ingredients(ctx.ingr)
    if not ing:
        return "check", "원재료명을 읽지 못해 원산지 표시를 확인하지 못했어요.", [], None
    skip = lambda n: n in ("물", "정제수") or "주정" in n or re.fullmatch(SUGARS, n) or ("물" in r["exclude"] and n == "물")
    top = [x for x in ing if not skip(x["name"])][:r["rank"]]
    missing, unsure = [], []
    for x in top:
        if _has_origin(x):
            continue
        raw = RAW_OF.get(x["name"], x["name"])
        hit = raw in known or any(len(k) >= 2 and k in x["name"] for k in known)
        (missing if hit else unsure).append(x["name"])
    src = (rule["source"] or {}).get("law", "내장값")
    basis_note = f"기준: 배합비율 상위 {r['rank']}순위 ({'법령 DB' if rule['from_law'] else '내장값'}), 대상 품목 {'법령 DB' if items['from_law'] else '확인 불가'}"
    typ = _n(" ".join(ctx.find(r"식품의?유형")))
    in_scope = [w for w in lists["processed"] if len(w) >= 2 and w in typ]
    scope = f" 식품유형 '{in_scope[0]}'은(는) 원산지 표시대상 가공품이에요." if in_scope else ""
    names = ", ".join(x["name"] for x in top)
    if missing:
        return "fail", (f"원재료명 앞쪽 {len(top)}개 원료({names}) 중 {', '.join(missing)}에 원산지 표시가 없어요. "
                        f"원재료명은 많이 쓴 순서라 원산지 표시대상으로 보여요.{scope} 실제 배합비율은 서류로 확인하세요. ({basis_note})"), \
            [x["raw"][:40] for x in top if x["name"] in missing], lc.find_basis(["3순위"], ("origdec",))
    if unsure:
        return "check", (f"{', '.join(unsure)}에 원산지 표시가 없는데, 표시대상 농수산물인지 품목 목록으로 가리지 못했어요 "
                         f"(식품첨가물·복합원재료일 수 있어요).{scope} ({basis_note})"), [x["raw"][:40] for x in top if x["name"] in unsure], \
            lc.find_basis(["3순위"], ("origdec",))
    return "ok", f"원재료명 앞쪽 {len(top)}개 원료({names})에 모두 원산지가 표시되어 있어요.{scope} ({basis_note})", \
        [x["raw"][:40] for x in top][:3], lc.find_basis(["3순위"], ("origdec",))


def f_sodium(ctx, it):
    """나트륨 함량 비교 표시: 대상 식품유형과 비교표준값은 법령 DB에서 읽음."""
    import lawdata
    d = lawdata.sodium_targets()
    typ = _n(" ".join(ctx.find(r"식품의?유형")))
    kinds = sorted({re.sub(r"\(.*", "", k) for k in d["value"]} | {re.search(r"\((.*)\)", k).group(1) for k in d["value"] if k.startswith("즉석섭취")})
    kinds = [k for k in kinds if k != "즉석섭취식품"]
    hit = [k for k in kinds if k.rstrip("류") in typ]
    src = "법령 DB" if d["from_law"] else "내장값"
    if not hit:
        return "na", f"나트륨 함량 비교 표시 대상 식품유형이 아니에요. (대상: {', '.join(kinds)} · {src})", [], None
    ev = ctx.find(r"나트륨함량비교|비교표준값|유사식품|비교표시")
    std = "; ".join(f"{k} {mg:,}mg" for k, mg in d["value"].items() if hit[0].rstrip("류") in k)
    if ev:
        return "ok", f"대상 식품유형({hit[0]})이고 나트륨 함량 비교 표시를 찾았어요. 비교표준값({std})이 맞는지 확인하세요. ({src})", ev[:2], None
    return "fail", f"식품유형이 {hit[0]}(이)라 나트륨 함량 비교 표시 대상인데 표시를 찾지 못했어요. 비교표준값: {std} ({src})", ctx.find(r"식품의?유형")[:1], None


def f_recycle(ctx, it):
    ev = ctx.find("분리배출", r"비닐류|플라스틱|종이팩|캔류|유리|페트|무색페트", "OTHER")
    if ev:
        return "ok", "분리배출 표시로 보이는 글자를 찾았어요. 도안 크기(8mm 이상)와 위치는 눈으로 확인하세요.", ev[:2], None
    return "check", "분리배출 표시를 글자로 찾지 못했어요. 도안은 OCR로 읽히지 않을 수 있어요.", [], None


AD_CLAIM = r"무첨가|無첨가|무\(無\)|[가-힣A-Za-z]+free|프리$|제로(?!페이)|(?<![\d.])0%|NO[A-Z가-힣]"
AD_BAD = r"치료|예방|완화|항암|면역력|혈당|혈압|해독|디톡스|다이어트|살이빠|체지방|특효|최고의|최고급|최초의|유일한|(?<!\d)100%"


def f_ad(ctx, it):
    """부당한 표시·광고: 고시가 따옴표로 짚은 표현(법령 DB에서 읽음)이 있으면 그 조문과 함께 보여 줌."""
    import lawdata
    d = lawdata.unfair_phrases()
    skip = set(ctx.ingr.splitlines()) | set(ctx.cross)
    lines = [l for l in ctx.lines if l not in skip]
    hits = []
    for ph in d["value"]:
        pat = re.escape(_n(ph)) if ph != "100%" else r"(?<!\d)100%"
        if ph in ("자연", "천연"):
            pat += r"(?!향료|산|환경)"
        for l in lines:
            if re.search(pat, _n(l), re.I) and not (ph == "건강기능식품" and re.search(r"아님|아닙니다", l)):
                hits.append((ph, l)); break
    if hits:
        names = ", ".join(f"'{p}'" for p, _ in hits[:5])
        ctxt = lawdata.unfair_context(hits[0][0])
        return "fail" if any(p in ("무MSG", "MSG 무첨가", "무방부제", "방부제 무첨가") for p, _ in hits) else "check", \
            (f"고시가 부당한 표시·광고로 짚은 표현 {names}이(가) 보여요. 예외에 해당하는지 판단하세요. "
             f"({'법령 DB' if d['from_law'] else '내장값'}의 표현 {len(d['value'])}개와 대조)" + (f" 해당 조문: {ctxt}" if ctxt else "")), \
            [l for _, l in hits][:4], lc.find_basis([hits[0][0]], ("unfair",))
    ev = [l for l in ctx.find(AD_CLAIM, AD_BAD) if l not in skip
          and not re.search(r"영양정보|기준치|알레르기|소비기한|유통기한|원산지|국산|함유", _n(l))]
    if ev:
        return "check", "부당한 표시·광고에 해당할 수 있는 표현이 보여요. 허용되는 표현인지 판단하세요.", ev[:4], None
    return "check", f"고시가 짚은 표현 {len(d['value'])}개와 의심 표현을 글자에서 찾지 못했어요. 그림·사진과 문맥은 사람이 판단해야 해요.", [], None


def f_gluten(ctx, it):
    ev = ctx.find(r"무글루텐|글루텐프리|글루텐free|glutenfree|無글루텐")
    if not ev:
        return "na", "'무 글루텐' 표시가 없어요.", [], None
    grain = [w for w in ("밀", "호밀", "보리", "귀리") if w in _n(ctx.ingr)]
    if grain:
        return "fail", f"'무 글루텐' 표시가 있는데 원재료에 {', '.join(grain)}이(가) 보여요.", ev[:1], None
    return "check", "'무 글루텐' 표시가 있어요. 총 글루텐 20mg/kg 이하 시험자료가 있는지 확인하세요.", ev[:1], None


def f_gmo(ctx, it):
    """유전자변형식품 표시: 면제 기준(%)·활자 크기·항상 표시하는 식품군은 법령 DB에서 읽음."""
    import lawdata
    d = lawdata.gmo_rule(); v = d["value"]
    src = "법령 DB" if d["from_law"] else "내장값"
    non = ctx.find(r"non-?gmo|gmo-?free|비유전자변형|무유전자변형")
    if non:
        return "check", ("'Non-GMO'류 표시가 있어요. 표시대상 유전자변형 농산물이 아닌 원료에 쓰면 부당한 표시·광고예요. "
                         "대상 작물이고 비의도적 혼입이 없다는 증명이 있는지 확인하세요."), non[:2], lc.find_basis(["Non-GMO"], ("unfair",))
    ev = ctx.find("유전자변형", "유전자재조합")
    if ev:
        good = [l for l in ev if re.search(r"유전자변형.{0,12}(포함|식품|첨가물)|포함가능성", _n(l))]
        if good:
            return "ok", f"유전자변형식품 표시를 찾았어요. 활자 크기({v['point']}포인트 이상 · {src})와 위치는 눈으로 확인하세요.", good[:2], None
        return "check", "유전자변형 관련 글자는 있는데 '유전자변형 ○○ 포함' 같은 정해진 문구가 아니에요. 표시 문구를 확인하세요.", ev[:2], \
            lc.find_basis(["유전자변형", "포함"], ("gmo",), )
    ing = ingredients(ctx.ingr)
    crops = sorted({c for x in ing for c in lawdata.GMO_CROPS if c in x["name"] or c in _n(x["inner"])})
    always = [x["name"] for x in ing if ("간장" in v["always"] and "간장" in x["name"])
              or ("식용유지류" in v["always"] and re.search(r"(대두|콩|옥수수|옥배|카놀라|유채|면실)(유|기름)", x["name"]))
              or ("당류" in v["always"] and re.search(r"물엿|과당|포도당|올리고당", x["name"]) and "옥수수" in _n(x["inner"] + x["name"]))]
    if crops or always:
        extra = f" {', '.join(always)}은(는) 유전자변형 DNA가 남지 않아도 표시대상인 식품군({', '.join(v['always'])})이에요." if always else ""
        return "check", (f"원재료에 유전자변형 작물이 있을 수 있는 {', '.join(crops) or ', '.join(always)}이(가) 있어요.{extra} "
                         f"유전자변형 원료가 아니거나 비의도적 혼입 {v['pct']}% 이하임을 구분유통증명서 등으로 확인하세요. ({src})"), \
            [x["raw"][:40] for x in ing if any(c in x["raw"] for c in crops)][:2], None
    return "na", "원재료에서 유전자변형 표시 대상 작물을 찾지 못했어요.", [], None


def f_cross(ctx, it):
    if ctx.cross:
        return "ok", "혼입 우려 표시를 찾았어요. 나열된 물질이 실제 제조 환경과 맞는지는 확인하세요.", ctx.cross[:3], None
    return "check", "혼입 우려 표시가 없어요. 같은 시설에서 다른 알레르기 유발물질 제품을 만드는지 확인하세요.", [], None


FUNCS = {k: v for k, v in globals().items() if k.startswith("f_")}

# ------------------------------------------------------------------ 항목별 검사 방법 (식품)
# reuse : labelcheck 의 기본 규칙 결과를 그대로 사용
# fn    : 위의 f_ 함수
# trigger/require : 조건(trigger)이 글자에 보이면 require 표시가 있어야 함. law 는 현행 법령에서 찾을 근거 문구.
#   untriggered: 조건을 글자로 알 수 없으면 'check', 글자로 알 수 있는데 안 보이면 'na'
P = "food/"
FOOD = {
    "공통/1": dict(mode="auto", fn="f_hangul", law=["한글로 표시"]),
    "공통/2": dict(mode="judge"), "공통/3": dict(mode="size", law=["바탕색"]), "공통/4": dict(mode="size", law=["지워지지"]),
    "공통/5": dict(mode="size", law=["10포인트"]), "공통/6": dict(mode="size", law=["장평"]),
    "공통/7": dict(mode="cond", trigger=[r"영유아|영아|유아|이유식|베이비|baby"], require=[r"영[ㆍ·.]?유아용식품"], label="'영·유아용 식품'",
                  law=["영ㆍ유아용 식품"], untriggered="na"),
    "제품명/1": dict(mode="auto", reuse="name"),
    "제품명/2": dict(mode="doc", law=["제품명", "원재료명", "함량"]), "제품명/3": dict(mode="judge"),
    "제품명/4": dict(mode="cond", trigger=[r"합성향료|합성착향료|합성[가-힣]{1,6}향"], require=[r"합성[가-힣]{0,6}향료?\(?(첨가|함유)", r"합성향료(첨가|함유)"],
                   label="'합성○○향 첨가(함유)'", law=["합성향료", "첨가"], untriggered="na", miss="check"),
    "제품명/5": dict(mode="judge"), "제품명/6": dict(mode="judge"), "제품명/7": dict(mode="judge"), "제품명/8": dict(mode="judge", fn="f_ad"),
    "원재료명/1": dict(mode="size"),
    "내용량/1": dict(mode="auto", reuse="qty"), "내용량/2": dict(mode="auto", fn="f_qty_kcal", law=["내용량에 해당하는 열량"]),
    "내용량/3": dict(mode="cond", trigger=[r"정제|캡슐|캅셀"], require=[r"\d+(정|캡슐|캅셀)"], label="정제·캡슐 수", untriggered="na", miss="check"),
    "내용량/4": dict(mode="auto", fn="f_unit_space"), "내용량/5": dict(mode="auto", fn="f_unit_form"),
    "내용량/6": dict(mode="cond", trigger=[r"포장육|식용란|닭고기|오리고기"], where="type", require=[], untriggered="na", miss="check"),
    "냉동/냉장/1": dict(mode="cond", trigger=[r"냉동|냉장"], require=[r"냉동|냉장"], label="'냉동'·'냉장'", untriggered="na",
                     note="주표시면에 있는지는 눈으로 확인하세요."),
    "조리사진/1": dict(mode="cond", trigger=[], require=[r"조리예|이미지사진|연출된예|이미지컷|연출예"], label="'조리예'·'이미지 사진'",
                    law=["조리예"], untriggered="check", unt_msg="조리 사진·그림을 썼다면 근처에 '조리예' 등의 표시가 필요해요. 사진 사용 여부를 확인하세요."),
    "해외 OEM/1": dict(mode="cond", trigger=[r"OEM|주문자상표"], require=[r"위탁생산"], label="'(위탁생산제품)'", law=["위탁생산"],
                     untriggered="check", unt_msg="해외 OEM 제품이면 원산지 국가명 옆에 '위탁생산제품' 표시가 필요해요."),
    "고카페인/1": dict(mode="cond", trigger=[r"카페인"], require=[r"고카페인함유", r"총카페인함량"], all=True, label="'고카페인 함유'와 '총카페인 함량 ○○mg'",
                    law=["고카페인 함유", "총카페인 함량"], untriggered="na", miss="check",
                    miss_msg="카페인이 보이는데 '고카페인 함유'·'총카페인 함량' 표시가 없어요. 1mL당 0.15mg 이상인지 확인하세요."),
    "고카페인/1#2": dict(mode="cond", trigger=[r"고카페인"], require=[r"어린이.{0,8}임산부|카페인에민감"], label="카페인 섭취 주의 문구",
                      law=["카페인에 민감한"], untriggered="na"),
    "고카페인/2": dict(mode="doc"),
    "음료/1": dict(mode="size"),
    "아마씨/1": dict(mode="cond", trigger=[r"아마씨(?!유)"], require=[r"아마씨\(?\d|아마씨[^,]{0,10}\d+(\.\d+)?(%|g)"], label="아마씨 함량", law=["아마씨"],
                   untriggered="na"),
    "정보표시면/19": dict(mode="size", law=["10포인트"]),
    "식품의/20": dict(mode="auto", reuse="type"),
    "업소명/소재지/1": dict(mode="auto", reuse="maker"),
    "업소명/소재지/2": dict(mode="cond", trigger=[r"수입원|수입판매|수입자"], require=[r"제조원|제조사|제조업소|제조자|제조회사"], label="제조업소명",
                      law=["수입", "제조업소"], untriggered="na"),
    "제조연월일/유통기한/품질유지기한/1": dict(mode="auto", fn="f_date_place", law=["소비기한"]),
    "제조연월일/유통기한/품질유지기한/2": dict(mode="judge"),
    "제조연월일/유통기한/품질유지기한/3": dict(mode="auto", fn="f_date_form", law=["제조일로부터"]),
    "제조연월일/유통기한/품질유지기한/4": dict(mode="doc"),
    "제조연월일/유통기한/품질유지기한/5": dict(mode="auto", fn="f_cold_temp", law=["냉동", "냉장", "온도"]),
    "제조연월일/유통기한/품질유지기한/6": dict(mode="doc"),
    "원재료명(식품)/1": dict(mode="doc", law=["원재료명"]), "원재료명(식품)/2": dict(mode="doc", law=["많이 사용한 순서"]),
    "원재료명(식품)/4": dict(mode="doc", law=["복합원재료"]),
    "원재료명(식품)/10": dict(mode="cond", trigger=[r"추출물|농축액"], require=[r"고형분"], label="고형분 함량", law=["고형분"], untriggered="na",
                         miss="check", where="ingr", miss_msg="추출물·농축액이 있어요. 함량을 표시했다면 고형분 함량도 함께 표시해야 해요."),
    "원재료명(첨가물)/7": dict(mode="auto", fn="f_flavor", law=["천연향료"]),
    "알레르기유발물질/1": dict(mode="auto", reuse="allergy"), "알레르기유발물질/2": dict(mode="doc"),
    "알레르기유발물질/3": dict(mode="auto", reuse="allergy"),
    "알레르기유발물질/4": dict(mode="cond", fn="f_cross", law=["혼입"]),
    "영양성분/1": dict(mode="auto", reuse="nutri"), "영양성분/2": dict(mode="size"),
    "영양성분/13": dict(mode="auto", reuse="nutri"),
    "영양성분/17": dict(mode="calc", fn="f_nut_pct"), "영양성분/12": dict(mode="calc", fn="f_nut_pct"),
    "영양성분/18": dict(mode="calc", fn="f_kcal_calc", law=["열량", "5kcal"]),
    "영양성분/19": dict(mode="doc", law=["허용오차"]),
    "영양성분/20": dict(mode="calc", fn="f_nut_units"), "영양성분/21": dict(mode="calc", fn="f_nut_units"),
    "영양성분/22": dict(mode="calc", fn="f_nut_units"), "영양성분/23": dict(mode="calc", fn="f_nut_units"),
    "영양성분/24": dict(mode="calc", fn="f_nut_units"),
    "영양성분/28": dict(mode="judge", fn="f_ad"),
    "육류 등 냉동식품/1": dict(mode="cond", trigger=[r"냉동"], require=[r"다시냉동|재냉동"], label="'해동 후 다시 냉동하지 마십시오'", law=["재 냉동"],
                        untriggered="na", miss="check", miss_msg="냉동 제품이에요. 해동 후 재냉동 금지 문구와 해동·조리 방법이 필요한 품목인지 확인하세요."),
    "육류 등 냉동식품/4": dict(mode="cond", trigger=[r"냉장제품을냉동"], require=[r"냉장제품을냉동시킨제품"], untriggered="check"),
    "기타/1": dict(mode="cond", trigger=[r"음료|주스|쥬스|우유|두유|과채"], where="type", require=[r"개봉후냉장|개봉후에는냉장|빨리드시"], label="'개봉 후 냉장보관하거나 빨리 드시기 바랍니다'",
                 law=["개봉 후 냉장"], untriggered="na", miss="check"),
    "기타/2": dict(mode="cond", trigger=[r"숙취|음주전후"], require=[r"과다한음주는건강"], label="'과다한 음주는 건강을 해칩니다'", law=["과다한 음주"], untriggered="na"),
    "기타/3": dict(mode="cond", trigger=[r"아스파탐"], require=[r"페닐알라닌함유"], label="'페닐알라닌 함유'", law=["아스파탐", "페닐알라닌"], untriggered="na"),
    "기타/4": dict(mode="cond", trigger=[r"신선도유지제|습기방지제|습기제거제|탈산소제|실리카겔"], require=[r"먹어서는안|먹지마|드시지마"], label="'먹어서는 안 됩니다'",
                 law=["습기제거제"], untriggered="check", unt_msg="신선도 유지제를 넣는 제품이면 '습기제거제', '먹어서는 안 됩니다' 표시가 필요해요."),
    "기타/5": dict(mode="cond", trigger=[r"소르비톨|솔비톨|자일리톨|말티톨|에리스리톨|에리트리톨|만니톨|락티톨|이소말트|당알코올"], where="ingr",
                 require=[r"설사"], label="'과량 섭취 시 설사를 일으킬 수 있습니다'", law=["설사"], untriggered="na", miss="check",
                 miss_msg="당알코올이 원재료에 있어요. 주원료라면 종류·함량과 설사 주의 문구가 필요해요."),
    "기타/6": dict(mode="cond", trigger=[r"젤리"], require=[r"얼려서|질식"], label="질식 방지 경고문구", law=["얼려서"], untriggered="na", miss="check",
                 miss_msg="젤리 제품이에요. 미니컵젤리라면 질식 방지 경고문구가 필요해요."),
    "기타/7": dict(mode="cond", trigger=[r"폴리스티렌|멜라민|(^|[^A-Za-z])PS([^A-Za-z]|$)"], require=[r"전자레인지"], label="전자레인지 사용 주의",
                 law=["전자레인지"], untriggered="na", miss="check"),
    "기타/8": dict(mode="cond", trigger=[r"아마씨(?!유)"], require=[r"16(그램|g)"], label="아마씨 섭취량 주의 문구", law=["아마씨", "16그램"], untriggered="na"),
    "기타/9": dict(mode="cond", trigger=[r"질소"], require=[r"질소(가스)?충전"], label="'질소가스 충전'", law=["질소가스"], untriggered="check",
                 unt_msg="질소가스 등을 충전한 제품이면 그 사실을 표시해야 해요."),
    "기타/10": dict(mode="auto", reuse="1399"),
    "기타/11": dict(mode="cond", trigger=[], require=[r"유탕처리|유처리|살균제품|멸균제품"], label="'유탕처리제품'·'살균제품'·'멸균제품'", law=["유탕처리제품"],
                  untriggered="check", unt_msg="유탕·유처리하거나 살균·멸균한 제품이면 그 표시가 필요해요."),
    "기타/12": dict(mode="auto", fn="f_packaging", law=["포장재질"]),
    "기타/13": dict(mode="auto", reuse="return"),
    "기타/14": dict(mode="judge"), "기타/15": dict(mode="doc"), "기타/16": dict(mode="size"),
    "기타/17": dict(mode="cond", trigger=[r"인삼|홍삼"], require=[], law=["인삼 또는 홍삼"], untriggered="na", miss="check",
                  miss_msg="인삼·홍삼 성분이 보여요. 공통표시기준의 인삼·홍삼 함유 식품 표시를 확인하세요."),
    "기타/18": dict(mode="cond", trigger=[r"무알코올|무알콜|논알코올|논알콜|비알코올|alcoholfree|알코올무첨가"], require=[r"성인용"], label="'성인용'",
                  law=["성인용"], untriggered="na"),
    "나트륨/1": dict(mode="cond", fn="f_sodium"),
    "통 병조림/1": dict(mode="cond", trigger=[r"통조림|병조림"], require=[r"고형량"], label="고형량", law=["고형량"], untriggered="na", miss="check"),
    "통 병조림/2": dict(mode="cond", trigger=[r"원터치|통조림"], require=[r"절단부분|날카로"], label="원터치캔 주의 문구", law=["원터치캔"], untriggered="na", miss="check"),
    "통 병조림/3": dict(mode="cond", trigger=[r"통조림"], require=[r"산성통조림"], label="'산성통조림'", law=["산성통조림"], untriggered="na", miss="check"),
    "레토르트식품/1": dict(mode="cond", trigger=[r"레토르트"], require=[r"레토르트식품"], label="'레토르트식품'", law=["레토르트식품"], untriggered="check",
                      unt_msg="레토르트 제품이면 '레토르트식품' 표시가 필요해요."),
    "방사선조사식품/1": dict(mode="cond", trigger=[r"방사선|감마선|전자선"], require=[r"(방사선|감마선|전자선)(조사|살균|살충|발아억제)"], label="조사처리 문구",
                       law=["방사선"], untriggered="na"),
    "방사선조사식품/2": dict(mode="doc"), "방사선조사식품/3": dict(mode="doc"),
    "무 글루텐/1": dict(mode="cond", fn="f_gluten", law=["무 글루텐"]),
    "유산균첨가/1": dict(mode="cond", trigger=[r"유산균"], require=[r"CFU|\d억|\d+마리"], label="유산균 수(CFU)", law=["유산균", "CFU"], untriggered="na"),
    "유전자재조합/1": dict(mode="cond", fn="f_gmo", law=["유전자변형식품"]),
    "포장재질/1": dict(mode="auto", fn="f_packaging", law=["포장재질"]), "포장재질/2": dict(mode="judge"),
    "농수산물의 원산지 표시요령/1": dict(mode="size"),
    "농수산물의 원산지 표시요령/2": dict(mode="auto", fn="f_origin"),
    "인증마크/1": dict(mode="cond", trigger=[r"유기농|유기가공|organic"], require=[r"인증번호|인증기관"], label="인증번호", untriggered="na", miss="check"),
    "인증마크/2": dict(mode="cond", trigger=[r"무항생제"], require=[r"인증번호"], label="인증번호", untriggered="na", miss="check"),
    "인증마크/3": dict(mode="cond", trigger=[r"동물복지"], require=[r"인증번호"], label="인증번호", untriggered="na", miss="check"),
    "인증마크/4": dict(mode="auto", fn="f_recycle"),
    "건기식/1": dict(mode="cond", trigger=[r"건강기능식품"], require=[], untriggered="na", miss="check"),
    "건기식/2": dict(mode="cond", trigger=[r"건강기능식품"], require=[], untriggered="na", miss="check"),
    "건기식/3": dict(mode="cond", trigger=[r"건강기능식품"], require=[r"1577-?2488"], label="'이상사례 신고는 1577-2488'", untriggered="na"),
    "건기식/4": dict(mode="cond", trigger=[r"건강기능식품"], require=[], untriggered="na", miss="check"),
    "부당한표시광고/라": dict(mode="judge", fn="f_ad", law=["사용하지 않았다는"]),
    "부당한표시광고/사": dict(mode="judge", fn="f_ad"), "부당한표시광고/자": dict(mode="judge", fn="f_ad"),
}
# 글자만으로는 알 수 없는 조건 → 화면에서 고른 '제품 특성'으로 판정
ATTR_OF = {
    "제품명/5": "import", "제조연월일/유통기한/품질유지기한/4": "import", "업소명/소재지/2": "import",
    "해외 OEM/1": "oem", "냉동/냉장/1": "livestock", "내용량/6": "livestock", "육류 등 냉동식품/4": "livestock",
    "육류 등 냉동식품/1": "frozen", "육류 등 냉동식품/2": "frozen", "육류 등 냉동식품/3": "frozen",
    "레토르트식품/1": "retort", "레토르트식품/2": "retort",
    "통 병조림/1": "canned", "통 병조림/2": "canned", "통 병조림/3": "canned",
    "제조연월일/유통기한/품질유지기한/6": "set", "세트상품/1": "set", "세트상품/2": "set",
    "조리사진/1": "photo", "기타/9": "nitrogen", "기타/4": "freshness", "기타/11": "heat", "공통/7": "infant",
    "기타/15": "repack", "내용량/3": "tablet", "내용량 감소/1": "reduced", "내용량 감소/2": "reduced",
    "방사선조사식품/1": "irradiated", "방사선조사식품/2": "irradiated", "방사선조사식품/3": "irradiated",
}
ATTR_ONLY = {"냉동/냉장/1", "내용량/6"}        # 글자에 조건 단어가 보여도 제품 특성이 아니면 해당 없음
for _k, _a in ATTR_OF.items():
    FOOD.setdefault(_k, {"mode": "judge"})["attr"] = _a
    if _k in ATTR_ONLY:
        FOOD[_k]["attr_only"] = True
SPECS = {"food": {P + k: v for k, v in FOOD.items()}}

GUESS_SIZE = r"포인트|글씨크기|활자|면적|㎠|장평|자간|굵게|bold|도안"
GUESS_DOC = r"품목제조보고|배합|함량|비율|중량비|허용오차|인증|증명|원산지|혼합"


def _default_spec(it) -> dict:
    t = it["question"] + " " + " ".join(it["criteria"])
    if re.search(GUESS_SIZE, t):
        return {"mode": "size"}
    if re.search(GUESS_DOC, t):
        return {"mode": "doc"}
    return {"mode": "manual"}


HUMAN_MSG = {"size": "글씨 크기·면적 같은 치수는 이미지 글자만으로 알 수 없어요. 원본 도안에서 확인하세요.",
             "doc": "품목제조보고서·배합비·시험성적서 같은 자료와 대조해야 해요.",
             "judge": "사람이 판단해야 하는 항목이에요.", "manual": "아직 자동 검사가 없는 항목이에요. 직접 확인하세요."}


def _run_item(ctx, it, spec):
    mode = spec.get("mode", "manual")
    basis = _law(spec.get("law"), it.get("group", ""))
    attr, attr_on = spec.get("attr"), False
    if attr and ctx.attrs is not None:
        attr_on = attr in ctx.attrs
        seen = bool(spec.get("trigger")) and not spec.get("attr_only") and bool(ctx.find(*spec["trigger"]))
        if not attr_on and not seen:
            return "na", f"제품 특성에서 '{ATTR_LABEL[attr]}'에 해당하지 않는다고 지정했어요.", [], basis
    if spec.get("reuse"):
        r = ctx.base.get(spec["reuse"])
        if r:
            return r["status"], r["detail"], r.get("evidence", []), r.get("basis") or basis
    if spec.get("fn"):
        st, detail, ev, b = FUNCS[spec["fn"]](ctx, it)
        return st, detail, ev, b or basis
    if "require" in spec:
        where = {"ingr": ctx.ingr, "type": "\n".join(ctx.find("식품유형", "식품의유형", "제품명"))}.get(spec.get("where"))
        trig = ctx.find(*spec["trigger"], where=where) if spec["trigger"] else None
        got = [ctx.find(p) for p in spec["require"]]
        hit = [g for g in got if g]
        found = bool(spec["require"]) and (len(hit) == len(got) if spec.get("all") else bool(hit))
        label = spec.get("label", "필요한 표시")
        note = " " + spec["note"] if spec.get("note") else ""
        if found:
            return "ok", f"{label} 표시를 찾았어요.{note}", [g[0] for g in hit][:2], basis
        if attr_on:
            trig = trig or [f"제품 특성: {ATTR_LABEL[attr]}"]
        if spec["trigger"] and not trig:
            st = spec.get("untriggered", "check")
            return st, spec.get("unt_msg") or ("해당하는 원재료·문구를 글자에서 찾지 못해 해당 없음으로 봤어요." if st == "na"
                                               else "해당 제품인지 글자만으로 알 수 없어요. 직접 확인하세요."), [], basis
        if not spec["trigger"] and not attr_on:
            return spec.get("untriggered", "check"), spec.get("unt_msg") or f"{label} 표시를 찾지 못했어요. 해당하는 제품인지 확인하세요.", [], basis
        st = spec.get("miss", "fail")
        if st == "fail" and spec.get("law") and not basis:
            st = "check"      # 현행 법령에서 근거를 못 찾으면 단정하지 않음
        msg = spec.get("miss_msg") or (f"해당 조건이 보이는데 {label} 표시를 찾지 못했어요." if spec["require"] else "해당 조건이 보여요. 기준을 직접 확인하세요.")
        return st, msg, (trig or [])[:2], basis
    msg = HUMAN_MSG.get(mode, HUMAN_MSG["manual"])
    if attr_on:
        msg = f"'{ATTR_LABEL[attr]}' 제품이라 확인이 필요한 항목이에요. " + msg
    elif attr and ctx.attrs is None:
        msg = f"'{ATTR_LABEL[attr]}' 제품일 때만 해당해요. 제품 특성을 지정하면 자동으로 걸러져요. " + msg
    return "check", msg, [], basis


def run(lines: list[str], base: dict, sheet: str = "food", attrs=None, verdicts=None) -> dict:
    """매뉴얼 순서대로 검사. base 는 labelcheck.check() 결과.
    attrs: 제품 특성 목록 (None 이면 미지정), verdicts: {항목 id: {status, note}} 사람이 확인한 결과."""
    verdicts = verdicts or {}
    data = load()["sheets"].get(sheet)
    if not data:
        return {"sheet": sheet, "name": "", "groups": [], "counts": {k: 0 for k in STATUS}, "missing": True}
    ctx = Ctx([l for l in lines if l.strip()], base, attrs)
    specs = SPECS.get(sheet, {})
    groups, counts, auto = [], {k: 0 for k in STATUS}, 0
    law_missing = not lc.status()
    for it in data["items"]:
        if not it["question"]:                 # 질문 없이 기준만 이어지는 행 → 바로 위 항목의 메모로
            if it["criteria"] and groups and groups[-1]["items"]:
                groups[-1]["items"][-1]["manual_note"] += it["criteria"]
            continue
        spec = specs.get(it["id"]) or _default_spec(it)
        try:
            st, detail, ev, basis = _run_item(ctx, it, spec)
        except Exception as ex:            # 한 항목의 오류가 전체 검사를 막지 않게
            st, detail, ev, basis = "check", f"자동 검사 중 오류가 나서 직접 확인이 필요해요 ({ex})", [], None
        mode = spec.get("mode", "manual")
        is_auto = mode in ("auto", "calc", "cond")
        auto += 1 if mode in ("auto", "calc", "cond") else 0
        human = verdicts.get(it["id"])
        auto_st = st
        if human and human.get("status") in STATUS:
            st = human["status"]
        counts[st] += 1
        row = {"id": it["id"], "no": it["no"], "question": it["question"], "manual_note": list(it["criteria"]),
               "mode": mode, "mode_label": MODES[mode], "status": st, "status_label": STATUS[st], "detail": detail,
               "auto_status": auto_st, "auto_label": STATUS[auto_st], "human": human, "attr": spec.get("attr"),
               "evidence": ev, "basis": basis and {k: basis.get(k) for k in ("law", "ref", "title", "excerpt", "link")},
               "law_expected": bool(spec.get("law")) or it.get("group", "") in GROUP_LAW, "auto": is_auto}
        gname = GROUP_LABEL.get(it["group"], it["group"]) or "기타"
        if not groups or groups[-1]["name"] != gname or groups[-1]["section"] != it.get("section", ""):
            groups.append({"name": gname, "section": it.get("section", ""), "section_note": it.get("section_note", []), "items": []})
        groups[-1]["items"].append(row)
    return {"sheet": sheet, "name": data["name"], "source": load().get("source"), "groups": groups, "counts": counts,
            "total": sum(counts.values()), "auto_items": auto, "law_cache_missing": law_missing,
            "attrs": None if attrs is None else sorted(set(attrs)), "attr_options": [{"key": k, "label": v} for k, v in ATTRS],
            "confirmed": sum(1 for v in verdicts.values() if v.get("status"))}


def to_csv(res: dict, meta: dict, form: dict, laws: list[dict]) -> bytes:
    """점검표를 엑셀에서 열 수 있는 CSV 로 (매뉴얼 양식의 머리글 포함)."""
    import csv
    import io
    c = res["counts"]
    verdict = "부적합" if c["fail"] else ("확인 중 (사람 확인 %d개 남음)" % c["check"] if c["check"] else "적합")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"표시사항 확인 Check List ({res['name']})"])
    w.writerow(["제품명", meta.get("product", ""), "버전", f"v{meta.get('version', '')}"])
    w.writerow(["확인자", form.get("checker", ""), "확인일자", form.get("date", "")])
    w.writerow(["확인구분", form.get("kind", ""), "확인결과", verdict])
    w.writerow(["변경요청사항", form.get("request", "")])
    w.writerow(["제품 특성", ", ".join(ATTR_LABEL[a] for a in (res.get("attrs") or []) if a in ATTR_LABEL) or ("지정 안 함" if res.get("attrs") is None else "해당 없음")])
    w.writerow(["적용 법령", " / ".join(f"{l['name']} (시행 {l.get('effective', '')})" for l in laws)])
    w.writerow([])
    w.writerow(["구역", "구분", "no", "점검항목", "판정", "자동 판정", "사람 확인", "비고", "검사 방식", "설명", "찾은 글자", "현행 법령 근거"])
    for g in res["groups"]:
        for x in g["items"]:
            h = x.get("human") or {}
            b = x.get("basis")
            w.writerow([g["section"], g["name"], x["no"], x["question"], x["status_label"], x["auto_label"],
                        STATUS.get(h.get("status"), ""), h.get("note", ""), x["mode_label"], x["detail"],
                        " / ".join(x["evidence"]), f"{b['law']} {b['ref']}" if b else ""])
    return buf.getvalue().encode("utf-8-sig")
