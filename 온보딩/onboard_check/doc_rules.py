"""서류를 항목별로 읽은 결과(detail)로 구비서류 기준을 판단한다.

이 파일은 AI를 부르지 않는다. AI에게 물을 질문(DOC_PROMPT)과, 그 답을 받아 기준에 맞는지 따지는 함수만 있다.
함수는 값을 확정할 수 없으면 None과 이유를 돌려준다 (통과로 가정하지 않음).
"""
import difflib
import re

from . import word_lists as wl

DOC_PROMPT = '''첨부한 서류(또는 라벨 사진)를 읽고 아래 JSON만 답하세요. 설명 글은 쓰지 마세요.
한 파일에 종류가 다른 서류가 함께 있으면(예: 확약서 뒤에 MSDS나 라벨) 종류마다 하나씩 JSON 목록 [{...}, {...}]으로 답하고, 같은 종류가 여러 쪽이면 하나로 합쳐 답하세요.
보이지 않거나 적혀 있지 않은 것은 추측하지 말고 빈 값("" / [] / null / "unknown")으로 두세요.
{
 "kind": 서류 종류 하나. "msds"(물질안전보건자료) | "dg_test"(위험물판정시험결과서) | "chem_pledge"(화학물질첨부확약서) | "same_pledge"(동일제품확약서) | "gas_cert"(고압가스확인서) | "label"(제품 라벨·표시사항 사진) | "mfg_report"(품목제조보고서·신고증) | "letter"(공문) | "explain"(소명서) | "ext_approval"(소화기 형식승인서) | "md_license"(의료기기 허가·인증·신고증) | "test_report"(성적서) | "other",
 "language": "ko" | "en" | "mixed" | "other",
 "seal": "stamp"(도장·직인이 찍혀 있음) | "signature"(손으로 쓴 서명만 있음) | "none" | "unclear",
 "pages_complete": 양식의 모든 쪽이 다 있으면 "yes", 일부 쪽만 있으면 "no", 알 수 없으면 "unknown",
 "ids": 서류에 적힌 상품 번호(등록상품 ID, 옵션 ID, 판매자 ID 등 숫자)를 문자열 목록으로,
 "has_product_list": 상품 목록(상품 번호나 상품명 표)이 채워져 있으면 "yes", 비어 있으면 "no", 그런 칸이 없으면 "unknown",
 "product_names": 서류에 적힌 제품명 목록,
 "maker": 제조사 또는 수입사 이름, "seller": 판매자 이름, "issuer": 서류를 발행한 곳 이름,
 "issuer_role": 발행한 곳이 "manufacturer" | "importer" | "seller" | "unknown",
 "msds15_dg": (MSDS만) 15번 항목의 '위험물안전관리법' 줄. "class"(제품 전체가 제○류·○석유류 등 위험물이라고 적힘) | "substance_only"(제품 전체가 아니라 성분 물질별로만 유별이 적힘) | "not_applicable"(해당없음·비위험물) | "no_data"(자료없음) | "blank"(빈칸) | "absent"(그 줄이 없음),
 "msds15_dg_text": 그 줄의 원문 그대로,
 "chem_law_toxic": (MSDS만) 15번 '화학물질관리법' 줄에 유독물질·제한물질·금지물질·사고대비물질에 해당한다고 적혀 있으면 "yes", 해당없음이면 "no", 줄이 없거나 모르면 "unknown",
 "chem_law_text": 그 줄의 원문,
 "components": (MSDS만) 3번 구성성분 표의 줄마다 {"cas": CAS 번호 원문, "percent": 함유량 칸 원문 그대로("5~10%", "<1", "영업비밀" 등)} 목록,
 "flash_c": (MSDS만) 9번 항목 인화점 숫자(℃). 숫자가 없으면 null, "flash_text": 인화점 칸 원문,
 "test_result": (위험물판정시험결과서만) "dangerous" | "non_dangerous" | "unclear",
 "gas_type": (고압가스확인서만) "compressed" | "liquefied" | "none" | "unknown", "pressure_mpa": 상용압력 숫자(MPa) 또는 null, "pressure_text": 상용압력 칸 원문, "gas_reason": 고압가스가 아닌 상세 사유 원문,
 "has_label": 이 파일 안에 제품 라벨·표시사항 사진(또는 라벨 도안)이 함께 들어 있으면 true. kind가 "label"이 아니어도 본다 (예: 확약서 뒤쪽 쪽에 라벨 사진을 붙여 낸 경우). true이면 아래 label_ 항목들도 그 라벨을 보고 채운다,
 "label_maker": 그 라벨에 적힌 제조사 또는 수입사 이름 (라벨에 없으면 빈 값),
 "label_product": 라벨에 적힌 제품명 원문. 향·맛·종류·색 같은 옵션 이름과 시리즈 이름까지 그대로 (라벨이 여러 개면 " / "로 이어 씀. 라벨에 없으면 빈 값),
 "label_kind": (라벨만) "real"(실물에 붙은 라벨 사진) | "design"(인쇄용 도안·시안) | "unclear",
 "label_dg_text": 라벨에 '제4류 제3석유류', '위험등급 III'처럼 위험물안전관리법에 따른 위험물 표기가 적혀 있으면 그 원문 (없으면 빈 값. 성분표의 성분별 유별은 넣지 않음),
 "label_ghs": 라벨에 위험 그림문자(빨간 마름모)가 있으면 true, "label_md_mark": 라벨에 '의료기기' 또는 '체외진단의료기기' 글자가 있으면 true,
 "license_no": 의료기기 허가·인증·신고 번호 원문, "label_origin": 라벨에 적힌 원산지·제조국,
 "doc_origin": 라벨이 아닌 서류 본문(확약서·시험성적서·MSDS·수입신고서 등)에 이 제품의 원산지·제조국으로 적힌 것 원문 (제조사 주소로 짐작하지 말 것. 없으면 빈 값),
 "ext_maker": (소화기) 업체명, "ext_type": 소화기 유형·형식, "ext_approval_no": 형식승인번호, "ext_agent_weight": 소화약제 중량 원문,
 "room_temp_quote": 실온·상온 보관(유통)이 가능하다는 문장 원문, "no_report_phrase": '품목제조보고서 없음' 뜻의 문장이 있으면 true,
 "not_medical_quote": 의료기기가 아니라는 문장 원문
}'''

# 번호가 많아 답이 잘리는 서류: 번호를 뺀 나머지와 번호를 따로 묻는다
DOC_NO_IDS = "\n\n이번에는 ids를 빈 목록 []으로 두고, product_names는 앞의 5개만 적으세요."
DOC_IDS_PROMPT = '''첨부한 서류의 상품 목록에 적힌 상품 번호(등록상품 ID, 옵션 ID, 판매자 ID 등 숫자)를 처음부터 끝까지 빠짐없이 JSON 문자열 목록으로만 답하세요.
전화번호·사업자번호·날짜·CAS 번호는 넣지 마세요. 번호가 없으면 [] 로 답하세요.'''

KINDS = ("msds", "dg_test", "chem_pledge", "same_pledge", "gas_cert", "label", "mfg_report", "letter", "explain",
         "ext_approval", "md_license", "test_report", "other")
KIND_KO = {"msds": "MSDS", "dg_test": "위험물판정시험결과서", "chem_pledge": "화학물질첨부확약서", "same_pledge": "동일제품확약서",
           "gas_cert": "고압가스확인서", "label": "라벨", "mfg_report": "품목제조보고서", "letter": "공문", "explain": "소명서",
           "ext_approval": "소화기 형식승인서", "md_license": "의료기기 허가증", "test_report": "성적서", "other": "기타"}
_ENUMS = {
    "kind": (KINDS, "other"), "language": (("ko", "en", "mixed", "other"), "ko"),
    "seal": (("stamp", "signature", "none", "unclear"), "unclear"),
    "pages_complete": (("yes", "no", "unknown"), "unknown"), "has_product_list": (("yes", "no", "unknown"), "unknown"),
    "issuer_role": (("manufacturer", "importer", "seller", "unknown"), "unknown"),
    "msds15_dg": (("class", "substance_only", "not_applicable", "no_data", "blank", "absent"), "absent"),
    "chem_law_toxic": (("yes", "no", "unknown"), "unknown"),
    "test_result": (("dangerous", "non_dangerous", "unclear"), "unclear"),
    "gas_type": (("compressed", "liquefied", "none", "unknown"), "unknown"),
    "label_kind": (("real", "design", "unclear"), "unclear"),
}
_STRS = ("maker", "seller", "issuer", "msds15_dg_text", "chem_law_text", "flash_text", "pressure_text", "gas_reason",
         "license_no", "label_origin", "doc_origin", "ext_maker", "ext_type", "ext_approval_no", "ext_agent_weight", "room_temp_quote",
         "not_medical_quote", "label_maker", "label_dg_text", "label_product")
_LISTS = ("ids", "product_names")
_NUMS = ("flash_c", "pressure_mpa")
_BOOLS = ("label_ghs", "label_md_mark", "no_report_phrase", "has_label")
_EMPTY = {"", "none", "null", "unknown", "없음", "해당없음", "n/a", "-"}

FLASH_LIMIT_C = 250.0  # 15번이 비어 있을 때 9번 인화점이 이 온도 미만이면 석유류로 본다


def clean_detail(raw):
    """AI 답을 정해진 모양으로 맞춘다. 모양이 아니면 None."""
    if not isinstance(raw, dict) or "kind" not in raw:
        return None
    d = {}
    for k, (allowed, default) in _ENUMS.items():
        v = str(raw.get(k) or "").strip().lower()
        d[k] = v if v in allowed else default
    for k in _STRS:
        v = raw.get(k)
        v = "" if v is None or isinstance(v, (dict, list)) else str(v).strip()
        d[k] = "" if v.lower() in _EMPTY else v
    for k in _LISTS:
        v = raw.get(k)
        v = v if isinstance(v, list) else [v] if v not in (None, "") else []
        d[k] = [str(x).strip() for x in v if str(x).strip() and str(x).strip().lower() not in _EMPTY]
    comps = raw.get("components")
    d["components"] = [{"cas": str(c.get("cas") or "").strip(), "percent": str(c.get("percent") or "").strip()}
                       for c in (comps if isinstance(comps, list) else []) if isinstance(c, dict) and (str(c.get("cas") or "").strip() or str(c.get("percent") or "").strip())]  # 번호 칸이 빈 성분도 남긴다
    for k in _NUMS:
        v = raw.get(k)
        if isinstance(v, str):
            m = re.search(r"-?\d+(?:\.\d+)?", v)
            v = float(m.group(0)) if m else None
        d[k] = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    for k in _BOOLS:
        d[k] = raw.get(k) is True or str(raw.get(k)).strip().lower() == "true"
    more = [m for m in map(clean_detail, raw.get("_more") if isinstance(raw.get("_more"), list) else []) if m]
    if more:
        d["_more"] = more
    return d


# 한 파일에 여러 서류가 있을 때 대표로 삼을 순서 (나머지는 _more에 담아 각각 제출한 서류로 본다)
_MAIN_ORDER = ("chem_pledge", "same_pledge", "dg_test", "msds", "gas_cert", "md_license", "ext_approval", "mfg_report", "letter", "explain", "test_report", "label", "other")
_BEST = {"seal": ("stamp", "signature", "unclear", "none"), "pages_complete": ("yes", "unknown", "no"), "has_product_list": ("yes", "no", "unknown"),
         "msds15_dg": ("class", "substance_only", "not_applicable", "no_data", "blank", "absent"), "test_result": ("dangerous", "non_dangerous", "unclear"),
         "chem_law_toxic": ("yes", "no", "unknown"), "label_kind": ("real", "design", "unclear")}


def _merge_same(parts):
    """같은 종류의 답 여러 개(쪽마다 답한 것) → 하나. 도장은 어느 쪽에든 있으면 있음, 번호·제품명은 모두 모은다."""
    out = dict(parts[0])
    for p in parts[1:]:
        for k, v in p.items():
            if k in _BEST:
                out[k] = min(out[k], v, key=_BEST[k].index)
            elif isinstance(v, list):
                out[k] = out.get(k, []) + [x for x in v if x not in out.get(k, [])]
            elif out.get(k) in (None, "", False, "unknown"):
                out[k] = v
    return out


def merge_details(parts):
    """한 파일에서 나온 답 여러 개 → 대표 서류 하나 + _more(함께 든 다른 종류의 서류). 쓸 답이 없으면 None."""
    flat = [x for p in parts if p for x in [{k: v for k, v in p.items() if k != "_more"}] + (p.get("_more") or [])]
    by = {}
    for p in flat:
        by.setdefault(p["kind"], []).append(p)
    if not by:
        return None
    kinds = sorted(by, key=_MAIN_ORDER.index)
    out = _merge_same(by[kinds[0]])
    more = [_merge_same(by[k]) for k in kinds[1:] if k != "other"]
    return dict(out, _more=more) if more else out


def of_kind(details, *kinds):
    return [d for d in details if d.get("kind") in kinds]


def pledge_docs(details, kind):
    """그 종류의 확약서 목록. 한 통을 여러 파일로 나눠 냈으면 합친 것도 후보로 더한다 (수정 179).

    배경: 앞쪽(조항·상품목록)과 뒤쪽(서명란·도장)을 따로 올리면 파일마다 '일부 쪽만 있음'이고, 한쪽은 도장이, 한쪽은 상품 번호가 없다.
    파일 하나씩만 보면 둘 다 결함이지만 합치면 온전한 한 통이다.
    합치는 조건: 같은 종류의 '일부 쪽만 있는' 파일이 둘 이상이고, 적힌 업체 이름이 서로 다르지 않을 때.
    합친 것의 쪽: 조각끼리 가진 것이 서로 다르면(도장이 한쪽에만, 상품 번호·목록이 한쪽에만) 온전한 것으로 보고, 똑같은 조각뿐이면 그대로 '일부'."""
    docs = of_kind(details, kind)
    parts = [d for d in docs if d.get("pages_complete") == "no"]
    if len(parts) < 2:
        return docs
    names = [n for n in (d.get("maker") or d.get("issuer") or d.get("seller") for d in parts) if n]
    if any(name_match(a, b) == "diff" for i, a in enumerate(names) for b in names[i + 1:]):
        return docs
    whole = _merge_same(parts)
    has = lambda d: (d.get("seal") == "stamp", bool(d.get("ids")) or d.get("has_product_list") == "yes")
    if len({has(d) for d in parts}) > 1:
        whole["pages_complete"] = "yes"
    nos = [str(d["_no"]) for d in parts if d.get("_no")]
    whole.update(_no="·".join(nos), _name="", _parts=nos)
    return docs + [whole]


def join_note(d, kind):
    """나눠 낸 확약서를 합쳐 판단했으면 그 설명 (화면에서 조각 파일마다 보이게 '서류 N번'을 하나씩 적는다)."""
    if not (d or {}).get("_parts"):
        return ""
    return f"{KIND_KO.get(kind, kind)}를 여러 파일로 나눠 낸 것으로 보고 한 통으로 합쳐 판단: " + " + ".join(f"서류 {n}번" for n in d["_parts"])


def digits(x):
    return re.sub(r"\D", "", str(x or ""))


def ids_state(d, ours):
    """서류의 상품 번호와 이 상품 번호 → "ok" | "none"(번호가 안 적힘) | "other"(적혔지만 이 상품 번호는 없음)."""
    theirs = {digits(x) for x in d.get("ids") or []} - {""}
    if not theirs:
        return "ok" if d.get("has_product_list") == "yes" and d.get("product_names") else "none"
    mine = {digits(x) for x in ours} - {""}
    return "ok" if theirs & mine else "other"


# ---- 확약서에 적힌 이름을 상품 정보(판매자명·제조사·상품명)와 대조 ----
_CORP_RE = re.compile(r"\(주\)|㈜|주식회사|\(유\)|유한회사|유한책임회사|co\.?,?\s*ltd\.?|corp(oration)?\.?|inc\.?|ltd\.?", re.I)
_INFO_JUNK_RE = re.compile(r"상세\s*페이지|상품\s*상세|참조|해당\s*없|없음|기타|협력\s*(사|업체)|^\s*[-.]*\s*$")


def name_keys(s):
    """이름을 비교용으로 다듬은 후보들. '한빛무역상사(HANBIT TRADE)' → 전체, 한글 부분, 영문 부분."""
    t = _CORP_RE.sub(" ", str(s or ""))
    n = lambda x: re.sub(r"[^0-9A-Za-z가-힣]", "", x).lower()
    keys = [n(t)] + [n(x) for x in re.split(r"[()\[\]/,;|·]", t)]
    return list(dict.fromkeys(k for k in keys if len(k) >= 2))


COMMON_NAME_WORDS = sorted({str(w).lower() for w in wl.words("company_common_words")}, key=len, reverse=True)


def name_core(key):
    """업체명에서 흔한 보통명사('아로마', '화학', '코리아')를 뺀 고유한 부분. '아로마가나' → '가나'."""
    for w in COMMON_NAME_WORDS:
        key = key.replace(w, "")
    return key


def _pair_ratio(x, y):
    """두 이름의 닮은 정도 0~1. 보통명사만 겹치는 것은 닮은 것으로 치지 않는다: 고유한 부분끼리 다시 견준다."""
    r = difflib.SequenceMatcher(None, x, y).ratio()
    cx, cy = name_core(x), name_core(y)
    if (cx, cy) == (x, y) or not cx or not cy:
        return r
    if cx == cy:  # 고유한 부분이 같고 보통명사만 다름 ('한빛케미칼'과 '한빛화학') → 같다고는 못 해도 사람이 볼 만함
        return max(r, 0.5)
    return r if cx in cy or cy in cx else min(r, difflib.SequenceMatcher(None, cx, cy).ratio())


def name_score(a, b):
    """두 이름이 얼마나 같은지 0~100 (%). 한쪽이 다른 쪽을 포함하면 100, 아니면 글자 배열이 겹치는 비율(보통명사만 겹친 것은 뺌). 비교할 값이 없으면 None."""
    ka, kb = name_keys(a), name_keys(b)
    if not ka or not kb:
        return None
    if any(x in y or y in x for x in ka for y in kb):
        return 100
    return round(max(_pair_ratio(x, y) for x in ka for y in kb) * 100)


def name_match(a, b):
    """두 이름 → "same" | "diff"(확실히 다름) | "unsure"(비슷하지만 같다고 못 함) | ""(비교할 값이 없음)."""
    if _INFO_JUNK_RE.search(str(a or "")) or _INFO_JUNK_RE.search(str(b or "")):
        return ""
    ka, kb = name_keys(a), name_keys(b)
    if not ka or not kb:
        return ""
    if any(x in y or y in x for x in ka for y in kb):
        return "same"
    r = max(_pair_ratio(x, y) for x in ka for y in kb)
    return "unsure" if r >= 0.5 else "diff"


def _name_problem(what, theirs, mine, miss, unsure, soft=False):
    """확약서의 이름(theirs)과 상품 정보의 이름(mine) 대조 결과를 miss·unsure에 넣는다. soft면 다르더라도 사람 확인."""
    st = name_match(theirs, mine)
    pair = f"(확약서 '{str(theirs)[:30]}', 상품 정보 '{str(mine)[:30]}')"
    if st == "diff" and not soft:
        miss.append(f"{what}이 상품 정보와 다름 {pair}")
    elif st in ("diff", "unsure"):
        unsure.append(f"{what}이 상품 정보와 같은지 확인 필요 {pair}")


def pledge_match_notes(details, ours, info):
    """확약서를 상품 정보와 대조한 결과를 서류마다 한 줄로 (판정은 pledge_problems가 한다. 이것은 보여 주기용).
    예: "화학물질첨부확약서 (서류 1번)와 상품 정보 대조: 상품 번호 일치, 제조사 일치, 판매자명 일치"."""
    info, out = info or {}, []

    def name(what, theirs, mine):
        if not theirs:
            return f"{what} 미기재"
        if not mine:
            return f"{what} 대조 안 함(상품 정보에 값 없음)"
        st = name_match(theirs, mine)
        sc = name_score(theirs, mine)
        pct = f" {sc}%" if sc is not None else ""
        if st == "same":
            return f"{what} 일치{pct}"
        pair = f"(확약서 '{str(theirs)[:20]}', 상품 정보 '{str(mine)[:20]}')"
        return {"diff": f"{what} 다름{pct} {pair}", "unsure": f"{what} 비슷함{pct}·확인 필요 {pair}"}.get(st, f"{what} 대조 안 함(상품 정보에 값 없음)")

    for kind in ("chem_pledge", "same_pledge"):
        docs = pledge_docs(details, kind)
        if not docs:
            continue
        d = min(docs, key=lambda x: tuple(len(v) for v in pledge_problems(x, kind, ours, info)))
        if join_note(d, kind):
            out.append(join_note(d, kind))
        st = ids_state(d, ours)
        parts = [{"ok": "상품 번호 일치" if d.get("ids") else "상품 목록 있음(번호는 없음)", "other": "이 상품 번호가 목록에 없음"}.get(st, "상품 번호 미기재")]
        if kind == "chem_pledge":
            parts.append(name("제조사", d.get("maker"), info.get("maker")))
            if d.get("seller"):
                parts.append(name("판매자명", d.get("seller"), info.get("seller")))
        else:
            parts.append(name("판매자명", d.get("seller") or d.get("issuer"), info.get("seller")))
        out.append(f"{KIND_KO.get(kind, kind)}{where(d)}와 상품 정보 대조: " + ", ".join(parts))
    return out


def pledge_name_notes(details, info):
    """판정에 쓰지 않는 메모: 확약서 상품명이 등록 상품명과 다름, 동일제품확약서에 MSDS 제품명이 없음."""
    info, out = info or {}, []
    mine = [x for x in info.get("names") or [] if x]
    msds_names = [x for d in of_kind(details, "msds", "dg_test") for x in d.get("product_names") or []]
    for d in of_kind(details, "same_pledge", "chem_pledge"):
        names = d.get("product_names") or []
        if not names:
            continue
        ko = KIND_KO[d["kind"]]
        if mine and not any(name_match(x, y) in ("same", "unsure") for x in names for y in mine):
            out.append(f"{ko}의 상품명이 등록 상품명과 다름 (확약서 '{names[0][:30]}', 등록 '{mine[0][:30]}') → 번호로 확인해 반려하지 않음{where(d)}")
        if d["kind"] == "same_pledge" and msds_names and not any(name_match(x, y) in ("same", "unsure") for x in names for y in msds_names):
            out.append(f"동일제품확약서에 MSDS·시험결과서의 제품명('{msds_names[0][:30]}')이 보이지 않음 (확약서 '{names[0][:30]}'){where(d)}")
    return list(dict.fromkeys(out))


def pledge_problems(d, kind, ours, info=None):
    """확약서 필수요소 → (빠진 것 목록, 확인하지 못한 것 목록).
    info(상품 정보: maker·seller)가 있으면 확약서에 적힌 제조사·판매자명과 대조한다. 확실히 다르면 누락(보완 요청), 애매하면 확인하지 못한 것."""
    info = info or {}
    miss, unsure = [], []
    st = ids_state(d, ours)
    if st == "none":
        miss.append("상품목록(등록상품 ID·옵션 ID)")
    elif st == "other":
        # 확약서(화학물질첨부·동일제품)에 이 상품 번호가 없으면 보류하지 않고 보완 요청으로 반려한다 (업무 기준)
        miss.append("이 상품의 번호(옵션 ID·등록상품 ID)가 확약서 상품목록에 없음")
    if d["seal"] in ("signature", "none"):
        miss.append("직인(자필 서명은 안 됨, 도장 필요)")
    elif d["seal"] == "unclear":
        unsure.append("직인을 확인하지 못함")
    if d["pages_complete"] == "no":
        miss.append("양식 전체 페이지")
    if kind == "chem_pledge":
        if not d["maker"]:
            miss.append("제조사(수입사)명")
        elif info.get("maker"):
            _name_problem("제조사(수입사)명", d["maker"], info["maker"], miss, unsure)
        if d["seller"] and info.get("seller"):
            _name_problem("판매자명", d["seller"], info["seller"], miss, unsure)
        elif info.get("seller") and name_match(d["maker"], info["seller"]) == "diff" and name_match(d["issuer"], info["seller"]) != "same":
            # 판매사와 제조사가 다르면 판매자명이 있는 양식이어야 한다. 발행처만 읽힌 경우는 판매자 칸을 놓쳤을 수 있어 사람 확인
            # 한쪽만 한글이면 같은 회사의 영문 이름일 수 있어 역시 사람 확인
            both = [bool(re.search(r"[가-힣]", x)) for x in (d["maker"], str(info["seller"]))]
            (unsure if d["issuer"] or both[0] != both[1] else miss).append(f"판매자명 (판매사 '{str(info['seller'])[:20]}'와 제조사 '{d['maker'][:20]}'가 다르면 판매자명이 있는 양식이어야 함)")
    else:
        if not d["product_names"]:
            miss.append("서류 내 제품명")
        if not (d["seller"] or d["issuer"]):
            miss.append("판매자명")
        elif info.get("seller"):
            # 판매자 칸을 못 읽고 발행처만 읽었으면 다르더라도 사람 확인 (발행처가 제조사로 읽혔을 수 있다)
            _name_problem("판매자명", d["seller"] or d["issuer"], info["seller"], miss, unsure, soft=not d["seller"])
    return miss, unsure


_CLASS_RE = re.compile(r"제?\s*[1-6]\s*류\s*[:,(]?\s*(위험물|인화성\s*액체|특수\s*인화물|제?\s*[1-4]\s*석유류|알코올류|동식물유류|산화성"
                       r"|가연성\s*고체|자기\s*반응성|금수성|자연\s*발화성)|제\s*[1-4]\s*석유류|특수\s*인화물")
_NOT_RE = re.compile(r"아님|아닙|아니|않|해당\s*없|비해당|미해당|비대상|제외")
_NA_RE = re.compile(r"해당\s*(없|되지|하지|사항\s*없|안)|규제\s*(되지|대상\s*아님|없)|비\s*위험물|비해당|미해당|not\s*(applicable|regulated)", re.I)
_NODATA_RE = re.compile(r"자료\s*없|정보\s*없|no\s*data|not\s*available|확인\s*불가|미확인", re.I)


def class_mark(text):
    """'제4류 제2석유류' 같은 유별 표시 원문. 뒤에 '해당없음' 등이 붙었으면 표시로 보지 않는다."""
    t = str(text or "")
    for m in _CLASS_RE.finditer(t):
        tail = re.split(r"[.\n;]", t[m.end():m.end() + 30])[0]
        if _NOT_RE.search(tail) or "비위험물" in t[max(0, m.start() - 6):m.start()]:
            continue
        return m.group(0).strip()
    return ""


def msds15_status(d):
    """MSDS 15번 위험물안전관리법 줄의 상태. AI 답과 원문을 함께 보고 더 무거운 쪽을 쓴다."""
    ai, text = d["msds15_dg"], d["msds15_dg_text"]
    if not text:
        return "blank" if ai == "class" else ai  # 원문 없이 '위험물'이라고만 답하면 믿지 않는다
    mark = class_mark(text)
    if mark:
        return "substance_only" if ai == "substance_only" else "class"
    if ai == "class":
        return "blank"  # 원문에 유별 표시가 없다
    if _NA_RE.search(text):
        return "not_applicable"
    if _NODATA_RE.search(text):
        return "no_data"
    return ai if ai in ("no_data", "blank", "absent", "substance_only") else "blank"


def flash_state(d):
    """MSDS 9번 인화점 → ("dg" | "non_dg" | "unknown", 설명)."""
    val, text = d["flash_c"], d["flash_text"]
    if val is None and text:
        m = re.search(r"(-?\d+(?:\.\d+)?)\s*(℃|°C|도)", text)
        val = float(m.group(1)) if m else None
    if val is not None:
        if val < FLASH_LIMIT_C:
            return "dg", f"MSDS 9번 인화점 {val:g}℃ ({FLASH_LIMIT_C:g}℃ 미만)"
        return "non_dg", f"MSDS 9번 인화점 {val:g}℃ ({FLASH_LIMIT_C:g}℃ 이상)"
    if re.search(r"해당\s*없|불연|비인화", text):
        return "non_dg", "MSDS 9번 인화점 해당없음"
    return "unknown", "MSDS 9번 인화점 자료없음·공란"


def where(d):
    """서류 위치 표시: ' (서류 2번 label.pdf)'. 번호를 모르면 ''."""
    no = (d or {}).get("_no")
    if not no:
        return ""
    name = str(d.get("_name") or "")
    return f" (서류 {no}번" + (f" {name}" if name else "") + ")"


def where_all(ds):
    return "".join(where(d) for d in ds)


def msds_state(details):
    """MSDS 전체 → (값, 설명). 값: 석유류 | 인화점위험 | 비위험물 | 자료없음 | None(MSDS 없음)."""
    msds = of_kind(details, "msds")
    if not msds:
        return None, ""
    states = [(msds15_status(d), d) for d in msds]
    for st, d in states:
        if st == "class":
            return "석유류", f"MSDS 15번 위험물안전관리법: {d['msds15_dg_text'][:40]}" + where(d) + " → 위험물에 해당"
    kinds = {"substance_only": "성분별 표시", "no_data": "자료없음", "blank": "공란", "absent": "항목 없음"}

    def line15(st, d):  # 그 서류의 15번 줄을 원문과 함께
        t = str(d.get("msds15_dg_text") or "").strip()
        return "MSDS 15번 위험물안전관리법 " + (f"'{t[:40]}'" if t else kinds.get(st, "해당없음")) + where(d)

    if all(st == "not_applicable" for st, _ in states):
        return "비위험물", "; ".join(dict.fromkeys(line15(st, d) for st, d in states)) + " → 위험물에 해당하지 않음"
    rest = [(st, d) for st, d in states if st != "not_applicable"]
    fl = [flash_state(d) for st, d in rest]
    for (st, d), (s, why) in zip(rest, fl):
        if s == "dg":
            return "인화점위험", f"MSDS 15번 {kinds.get(st, st)}{where(d)} → {why} → 위험물로 봄"
    if all(s == "non_dg" for s, _ in fl):
        return "비위험물", f"MSDS 15번 {kinds.get(rest[0][0], rest[0][0])}{where(rest[0][1])} → {fl[0][1]} → 위험물에 해당하지 않음"
    return "자료없음", ("MSDS 15번 " + "·".join(dict.fromkeys(kinds.get(st, st) for st, _ in rest)) + ", 9번 인화점도 확인 안 됨"
                    + where_all([d for _, d in rest]) + " → MSDS로는 판단할 수 없음")


def labels_of(details):
    """라벨로 볼 서류: 라벨 파일 + 다른 서류(확약서 등) 파일 안에 함께 들어 있는 라벨.
    함께 들어 있는 라벨의 제조·수입사는 그 라벨에 적힌 이름(label_maker)만 본다 (확약서 본문의 제조사를 라벨 것으로 치지 않음)."""
    return of_kind(details, "label") + [dict(d, maker=d.get("label_maker") or "") for d in details
                                        if d.get("kind") != "label" and d.get("has_label")]


def label_names(details):
    """라벨에 적힌 제품명들. 확약서 파일에 함께 든 라벨은 라벨 이름 칸만 본다 (확약서의 상품명을 라벨 것으로 치지 않음)."""
    out = []
    for d in details:
        if d.get("kind") == "label":
            out += [d["label_product"]] if d.get("label_product") else list(d.get("product_names") or [])
        elif d.get("has_label") and d.get("label_product"):
            out.append(d["label_product"])
    return list(dict.fromkeys(y.strip() for x in out for y in re.split(r"\s+/\s+|\n", str(x)) if y.strip()))[:12]


LABEL_HINT_RE = re.compile(r"라벨|표시\s*사항|label", re.I)


def label_issue(details, need_maker, has_msds):
    labels = labels_of(details)
    if not labels:
        return "라벨 미제출 → 라벨 요청"
    if need_maker and not any(d["maker"] for d in labels):
        return "라벨에서 제조·수입사 확인 불가 → 라벨 재요청" + where_all(labels)
    ghs = [d for d in labels if d["label_ghs"]]
    if not has_msds and ghs:
        return "라벨에 위험 그림문자(GHS) 있음" + where_all(ghs) + " → MSDS 요청 (15번·3번·9번 확인)"
    return ""


def same_pledge_state(details, ours, info=None):
    """동일제품확약서 → ("ok" | "missing" | "bad" | "unsure", 설명)."""
    same = pledge_docs(details, "same_pledge")
    if not same:
        return "missing", "동일제품확약서 없음"
    best, bd = min(((pledge_problems(d, "same_pledge", ours, info), d) for d in same), key=lambda x: (len(x[0][0]), len(x[0][1])))
    if best[0]:
        return "bad", "동일제품확약서 누락: " + ", ".join(best[0]) + where(bd)
    if best[1]:
        return "unsure", "동일제품확약서 " + best[1][0] + where(bd)
    return "ok", ""


def chem_pledge_state(details, ours, info=None):
    """화학물질첨부확약서 + 라벨 → ("완전" | "불완전" | "MSDS요청" | None, 설명)."""
    chem = pledge_docs(details, "chem_pledge")
    if not chem:
        return "불완전", "화학물질첨부확약서 없음"
    (miss, unsure), cd = min(((pledge_problems(d, "chem_pledge", ours, info), d) for d in chem), key=lambda x: (len(x[0][0]), len(x[0][1])))
    if miss:
        return "불완전", "화학물질첨부확약서 누락: " + ", ".join(miss) + where(cd)
    issue = label_issue(details, need_maker=True, has_msds=bool(of_kind(details, "msds")))
    if issue:
        return ("MSDS요청" if "MSDS 요청" in issue else "불완전"), issue
    if unsure:
        return None, "화학물질첨부확약서 " + unsure[0]
    labels = [d for d in labels_of(details) if d["maker"]]
    return "완전", ("화학물질첨부확약서" + where(cd) + "의 직인·상품목록·제조사 확인, 라벨" + where_all(labels[:1])
                  + f"의 제조·수입사 '{labels[0]['maker'][:20]}' 확인 → 위험물에 해당하지 않는 것으로 처리")


def chem_set_instead(details, ours, info=None, blocked=""):
    """시험결과서·MSDS가 비위험물인데 동일제품확약서가 없거나 맞지 않을 때, 화학물질첨부확약서 + 라벨(제조·수입사) 세트가 완전하면 그 설명 (수정 155).

    서류 세트는 셋 가운데 하나만 완전하면 된다. 확약서로 대신할 수 없는 경우(blocked에 이유)와 세트가 완전하지 않은 경우는 ''."""
    if blocked:
        return ""
    st, why = chem_pledge_state(details, ours, info)
    return why if st == "완전" else ""


def tg_stated(details):
    """MSDS 15번 화학물질관리법 줄에 유해화학물질 해당이라고 적혔으면 그 원문."""
    for d in of_kind(details, "msds"):
        if d["chem_law_toxic"] == "yes" and not _NOT_RE.search(d["chem_law_text"][-12:]):
            return d["chem_law_text"][:50] or "유해화학물질 해당"
    return ""


_ZERO_RE = re.compile(r"^\s*0(\.0+)?\s*(mpa)?\s*$|해당\s*없음|해당\s*사항\s*없음|비\s*해당|없음", re.I)


def gas_cert_state(d, ours):
    """고압가스확인서 → ("압력초과" | "비고압가스" | "보완필요", 설명)."""
    mpa, gas, ptxt = d["pressure_mpa"], d["gas_type"], d["pressure_text"]
    if mpa is not None and ((gas == "liquefied" and mpa >= 0.2) or mpa >= 1.0):
        return "압력초과", f"고압가스확인서 상용압력 {ptxt or mpa}"
    miss = []
    if not (d["maker"] or d["seller"] or d["issuer"]):
        miss.append("업체명")
    if ids_state(d, ours) == "none":
        miss.append("상품목록(등록상품 ID·옵션 ID)")
    if mpa is None and not _ZERO_RE.search(ptxt):
        miss.append("상용압력")
    elif mpa is not None and mpa >= 0.2 and gas != "compressed":
        miss.append("가스 종류(압축/액화)")
    if not d["gas_reason"]:
        miss.append("상세사유")
    if miss:
        return "보완필요", "고압가스확인서 보완 필요: " + ", ".join(miss)
    return "비고압가스", f"고압가스확인서: 고압가스 아님 (상용압력 {ptxt or mpa})"


def letter_problems(d, ours):
    """실온보관 공문 3요소 가운데 빠진 것."""
    out = []
    if d["issuer_role"] == "seller" or (d["issuer_role"] == "unknown" and not (d["issuer"] or d["maker"])):
        out.append("발행 주체(제조사·수입사) 확인 불가")
    if not d["room_temp_quote"]:
        out.append("실온·상온 보관 가능 문구 없음")
    if ids_state(d, ours) != "ok":
        out.append("판매자 ID·옵션 ID 불일치 또는 미기재")
    return out


def food_doc_state(details, ours):
    """식품 보관방법 서류 → ("서류 완전" | "서류 불완전", 설명)."""
    letters, reports = of_kind(details, "letter", "explain"), of_kind(details, "mfg_report")
    if not letters and not reports:
        return "서류 불완전", "실온·상온 보관 가능 공문 필요"
    if not letters:
        return "서류 불완전", "품목제조보고서만 제출 → 실온·상온 보관 가능 공문 필요"
    problems = min((letter_problems(d, ours) for d in letters), key=len)
    if problems:
        return "서류 불완전", "공문 보완 필요: " + ", ".join(problems)
    if reports:
        return "서류 완전", "품목제조보고서 + 실온·상온 보관 가능 공문"
    if any(d["no_report_phrase"] for d in letters):
        return "서류 완전", "'품목제조보고서 없음' 문구가 있는 실온·상온 보관 가능 공문"
    return "서류 불완전", "품목제조보고서(신고증) 미제출이고 공문에 '품목제조보고서 없음' 문구도 없음"


# ---- 의료기기 허가번호 ----
LICENSE_RE = re.compile(r"(체외\s*)?(수허|수인|수신|제허|제신|제인)\s*\d{2,4}\s*-\s*\d{1,6}\s*호?")
# 의료기기 맥락의 허가번호 문구만 본다. 'KC 인증번호', '사업자 신고번호' 같은 일반 번호는 제외
LICENSE_PHRASE_RE = re.compile(r"(의료기기\s*(품목\s*)?(허가|인증|신고)|품목\s*(허가|인증|신고)|(제조|수입)업\s*허가)\s*번호\s*[:：]?\s*[가-힣A-Za-z]{0,4}\s*\d[\d\s\-호]*")


def find_license(text):
    m = LICENSE_RE.search(str(text or ""))
    return m.group(0).strip() if m else ""


# ---- 고압가스 문구 6종 ----
HPG_PHRASES = (
    ("가연성(화기주의)", re.compile(r"가연성\s*[(\[]?\s*화기\s*주의")),
    ("용기제조자", re.compile(r"용기\s*제조\s*자")),
    ("충전가스명", re.compile(r"충전\s*가스\s*명")),
    ("자체검사필", re.compile(r"자체\s*검사\s*필")),
    ("KC 접합용기", re.compile(r"KC[^가-힣]{0,8}접합|접합\s*용기|접합\s*또는\s*납붙임", re.I)),
    ("고압가스", re.compile(r"고압\s*가스(?!.{0,24}(아님|아닙|아닌|비\s*대상|해당\s*없|해당되지|해당하지|미사용|미포함|없이|없는))")),
)


def hpg_phrases(text):
    t = str(text or "")
    return [name for name, rx in HPG_PHRASES if rx.search(t)]


# ---- 소화기 라벨 4요소 ----
_EXT_NO_RE = re.compile(r"(형식\s*승인\s*번호|승인\s*번호)\s*[:：]?\s*([가-힣A-Za-z]{0,3}\s*\d{2,4}\s*-\s*\d+(-\d+)?)")
_EXT_W_RE = re.compile(r"(약제\s*(총)?\s*중량|소화\s*약제|총\s*중량|약제량)[^0-9]{0,12}(\d+(\.\d+)?)\s*(kg|㎏|g|그램)", re.I)
_EXT_MAKER_RE = re.compile(r"(제조\s*(자|사|원|업체|회사)|업체\s*명|상호)\s*[:：]?\s*(\S{2,20})")
_EXT_TYPE_RE = re.compile(r"(분말|ABC|축압식|가압식|이산화탄소|할로겐|강화액|하론|청정)[가-힣A-Za-z]{0,6}\s*소화기|소화기\s*(유형|형식|종류)\s*[:：]?\s*\S+", re.I)


def ext_label(text, details=()):
    """소화기 라벨 4요소(업체명, 유형, 형식승인번호, 약제중량)를 서류 → 상세 글자 순으로 모은다."""
    out = {"업체명": "", "소화기 유형": "", "형식승인번호": "", "소화약제 중량": ""}
    for d in of_kind(details, "label", "ext_approval"):
        for k, f in (("업체명", "ext_maker"), ("소화기 유형", "ext_type"), ("형식승인번호", "ext_approval_no"), ("소화약제 중량", "ext_agent_weight")):
            out[k] = out[k] or d.get(f) or (d.get("maker") if k == "업체명" else "")
    t = str(text or "")
    for k, rx, g in (("업체명", _EXT_MAKER_RE, 3), ("소화기 유형", _EXT_TYPE_RE, 0), ("형식승인번호", _EXT_NO_RE, 2), ("소화약제 중량", _EXT_W_RE, 0)):
        if not out[k]:
            m = rx.search(t)
            out[k] = m.group(g).strip() if m else ""
    return out


def same_name(a, b):
    def n(s):
        return re.sub(r"\(주\)|㈜|주식회사|\(유\)|유한회사|co\.?,?\s*ltd\.?|inc\.?|\s|[^0-9A-Za-z가-힣]", "", str(s or ""), flags=re.I).lower()
    a, b = n(a), n(b)
    return bool(a and b) and (a in b or b in a)


# ---- 꽃불류 ----
TF_STRONG_RE = re.compile(r"장난감\s*용\s*꽃불류?|긴급\s*신호\s*용\s*불꽃\s*신호기|안전\s*불꽃\s*신호기|불꽃\s*신호기")
TF_PROMPT = '''아래 상품이 화약을 쓰는 제품인지 판단해 JSON 하나만 답하세요.
상품명: {name}
상품 글자: {text}
{{"kind": "gunpowder"(화약·불꽃이 실제로 나오는 폭죽·스파클라·불꽃놀이) | "signal_flare"(불꽃신호기·신호탄) | "no_gunpowder"(공기압·스프링·종이 꽃가루 폭죽, LED 경광봉 등 화약이 없는 것) | "unrelated"(폭죽·불꽃과 상관없는 상품) | "unclear", "quote": 근거가 된 상품 글자 원문}}'''
TF_KINDS = ("gunpowder", "signal_flare", "no_gunpowder", "unrelated", "unclear")

# ---- 제재국가: 주재료 원산지를 확인해야 하는 품목 ----
MAIN_ORIGIN_ITEMS = wl.words("main_origin_items")  # 단어 목록은 rules/word_lists.json
ORIGIN_NOINFO = wl.words("origin_noinfo")


def quote_in(quote, text):
    """AI가 인용한 문구가 원문에 실제로 있는지 (띄어쓰기·기호 무시, 앞 12자 기준)."""
    def n(s):
        return re.sub(r"[^0-9A-Za-z가-힣]", "", str(s or "")).lower()
    q, t = n(quote), n(text)
    return bool(q) and (q in t or (len(q) >= 6 and q[:12] in t))
