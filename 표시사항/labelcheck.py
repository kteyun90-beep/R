"""표시사항 검사 (일반 가공식품 기준, 보조 도구)

표시사항 이미지의 OCR 글자를 규칙으로 검사하고, 규칙마다 근거 조문을
법령 캐시(lawcache)에서 찾아 붙입니다. 법률 판단을 대신하지 않습니다.
"""
from __future__ import annotations

import re

import lawcache as lc
import lawdb

STATUS = {"ok": "적합", "fail": "부적합 의심", "check": "확인 필요", "na": "해당 없음"}

# 캐시에서 목록을 못 읽을 때만 쓰는 내장 목록 (결과에 '내장 목록'이라고 표시됨)
FALLBACK_ALLERGENS = ["알류", "우유", "메밀", "땅콩", "대두", "밀", "고등어", "게", "새우", "돼지고기",
                      "복숭아", "토마토", "아황산류", "호두", "닭고기", "쇠고기", "오징어", "조개류", "잣",
                      "참깨", "들깨", "아몬드", "캐슈너트"]   # 2026-12 시행규칙 별표 2 기준

# 원재료 이름 → 알레르기 유발물질 (원재료명에서 찾을 때 쓰는 말)
SYNONYMS = {
    "알류": ["계란", "달걀", "난백", "난황", "전란", "알류", "난류", "메추리알"],
    "우유": ["우유", "탈지분유", "전지분유", "혼합분유", "유청", "유당", "버터", "치즈", "크림", "카제인", "연유", "분유", "유크림"],
    "메밀": ["메밀"],
    "땅콩": ["땅콩"],
    "대두": ["대두", "두부", "간장", "된장", "콩기름", "콩가루", "대두유", "대두단백", "두유"],
    "밀": ["밀", "밀가루", "소맥", "글루텐"],
    "고등어": ["고등어"],
    "게": ["게살", "꽃게", "대게", "게추출물", "게엑기스"],
    "새우": ["새우"],
    "돼지고기": ["돼지고기", "돈육", "돈지", "라드", "돼지"],
    "복숭아": ["복숭아"],
    "토마토": ["토마토"],
    "아황산류": ["아황산", "메타중아황산", "이산화황", "무수아황산"],
    "호두": ["호두"],
    "닭고기": ["닭고기", "계육", "닭"],
    "쇠고기": ["쇠고기", "소고기", "우육", "우지"],
    "오징어": ["오징어"],
    "조개류": ["조개", "굴", "전복", "홍합", "바지락", "가리비", "모시조개"],
    "잣": ["잣"],
    "참깨": ["참깨", "참기름", "볶음참깨", "깨소금"],
    "들깨": ["들깨", "들기름", "들깨가루"],
    "아몬드": ["아몬드"],
    "캐슈너트": ["캐슈너트", "캐슈넛", "캐슈"],
}

# 규칙 목록: (id, 이름, 근거 조문을 찾을 때 쓰는 문구)
RULES = [
    ("name", "제품명", ("제품명",)),
    ("type", "식품유형", ("식품유형",)),
    ("report", "품목보고번호", ("품목보고번호",)),
    ("qty", "내용량", ("내용량",)),
    ("ingr", "원재료명", ("원재료명",)),
    ("date", "소비기한", ("소비기한",)),
    ("store", "보관방법", ("보관방법",)),
    ("maker", "업소명 및 소재지", ("소재지",)),
    ("return", "반품·교환 안내", ("반품",)),
    ("1399", "부정·불량식품 신고 1399", ("1399",)),
    ("allergy", "알레르기 유발물질", ("알레르기 유발물질", "알류", "메밀")),
    ("nutri", "영양성분 표시", ("영양표시", "트랜스지방")),
    ("kcal", "열량 표시", ("열량", "kcal")),
]
RULE_BASIS = {rid: ph for rid, _, ph in RULES}
RULE_TITLE = {rid: t for rid, t, _ in RULES}

NUTRIENTS = ["열량", "나트륨", "탄수화물", "당류", "지방", "트랜스지방", "포화지방", "콜레스테롤", "단백질"]

MANUAL = [
    "글자 크기 (항목별 최소 포인트)", "주표시면·정보표시면 위치와 면적", "바탕색과 글자색 대비",
    "원재료 함량 순서와 원산지 표시가 실제 배합과 맞는지", "소비기한 날짜가 실제로 적절한지",
    "영양성분 수치와 % 영양성분 기준치 계산", "제품 특성에 따른 추가 표시 (방사선 조사, 유전자변형식품 등)",
]


# ------------------------------------------------------------------ 텍스트 준비
def _columns(lines: list[dict], depth: int = 0) -> list[list[dict]]:
    """표시사항 표와 영양정보 상자처럼 좌우로 나란한 덩어리를 나눔.
    오른쪽에 3줄 이상 이어진 덩어리가 있고, 그 높이대에서 어떤 줄도 경계를 가로지르지 않으며
    왼쪽에도 3줄 이상 있으면 2단으로 봄. 그 높이대 밖의 줄(제목, 사진 설명 등)은 위/아래로 따로 둠."""
    if depth > 4 or len(lines) < 6:
        return [lines]
    hs = sorted(l["box"][3] - l["box"][1] for l in lines)
    gap = 2.5 * hs[len(hs) // 2]
    best = None
    for l in lines:
        x = l["box"][0] - 1
        right = sorted((m for m in lines if m["box"][0] > x), key=lambda m: m["box"][1])
        runs, cur = [], []
        for m in right:                                   # 세로로 이어진 덩어리끼리 묶음
            if cur and m["box"][1] - cur[-1]["box"][3] > gap:
                runs.append(cur); cur = []
            cur.append(m)
        if cur:
            runs.append(cur)
        for run in runs:
            if len(run) < 3:
                continue
            top, bot = min(m["box"][1] for m in run), max(m["box"][3] for m in run)
            band = [m for m in lines if top <= (m["box"][1] + m["box"][3]) / 2 <= bot]
            left = [m for m in band if m["box"][2] <= x]
            rin = [m for m in band if m["box"][0] > x]
            if len(left) + len(rin) != len(band) or len(left) < 3:
                continue
            if best is None or len(rin) > len(best[2]):
                best = (top, bot, rin, left)
    if not best:
        return [lines]
    top, bot, rin, left = best
    ids = {id(m) for m in rin} | {id(m) for m in left}
    above = [m for m in lines if id(m) not in ids and (m["box"][1] + m["box"][3]) / 2 < top]
    below = [m for m in lines if id(m) not in ids and (m["box"][1] + m["box"][3]) / 2 > bot]
    out = []
    for part in (above, left, rin, below):
        if part:
            out += _columns(part, depth + 1)
    return out


def rows_from_ocr(lines: list[dict]) -> list[str]:
    """OCR 줄들을 같은 높이끼리 묶어 '원재료명 밀가루, 설탕' 처럼 한 행으로. 좌우 2단이면 왼쪽 단부터."""
    cols = _columns(list(lines))
    if len(cols) > 1:
        return [r for c in cols for r in rows_from_ocr(c)]
    items = sorted(lines, key=lambda l: (l["box"][1] + l["box"][3]) / 2)
    rows, cur, cy, ch = [], [], None, None
    for l in items:
        y = (l["box"][1] + l["box"][3]) / 2
        h = max(1, l["box"][3] - l["box"][1])
        if cur and abs(y - cy) <= 0.6 * max(h, ch):
            cur.append(l)
        else:
            if cur:
                rows.append(cur)
            cur, cy, ch = [l], y, h
    if cur:
        rows.append(cur)
    return [" ".join(x["text"] for x in sorted(r, key=lambda l: l["box"][0])) for r in rows]


def _n(s: str) -> str:
    return re.sub(r"\s", "", s)


def _has(text: str, *words) -> str | None:
    t = _n(text)
    for w in words:
        if _n(w) in t:
            return w
    return None


def _lines_with(lines, *words):
    return [l for l in lines if _has(l, *words)]


# ------------------------------------------------------------------ 알레르기 목록 (법령에서)
def allergen_list() -> tuple[list[str], dict | None]:
    """표시기준/시행규칙 본문에서 '알류 … 잣' 목록을 읽음. 못 읽으면 내장 목록."""
    for key in ("std", "rule"):
        for seg in lc.load(key):
            flat = re.sub(r"\s+", " ", seg["text"])
            m = re.search(r"알류[^。.]{0,600}", flat)
            if not m or "우유" not in m.group(0) or "메밀" not in m.group(0):
                continue
            chunk = re.sub(r"\([^)]*\)", "", m.group(0))          # 괄호 설명 제거
            chunk = re.split(r"\s[가-하]\.\s|\s\d+\)\s", chunk)[0]   # 다음 항목 '나. 표시 대상' 앞에서 끊음
            chunk = re.sub(r"\s[가-하]\s*$", "", chunk)                   # 끝에 붙은 '나' (마침표 앞에서 잘린 것)
            chunk = re.split(r"(?:을|를|이|가)?\s*(?:원재료로|함유|사용한|포함한)", chunk)[0]
            names = []
            for tok in re.split(r"[,，、ㆍ]|\s및\s|\s또는\s", chunk):
                tok = re.sub(r"^\s*\d+[.)]\s*|[\s\"'“”]", "", tok)
                tok = re.sub(r"(?:등)$", "", tok)
                if 1 <= len(tok) <= 6 and re.fullmatch(r"[가-힣]+", tok):
                    names.append(tok)
            if len(names) >= 10 and "우유" in names and "밀" in names:
                basis = {"key": key, "law": lc.SOURCE_NAMES[key], "ref": seg["ref"], "title": seg["title"],
                         "excerpt": lc.excerpt(seg["text"], "알류"), "link": lc.law_link(key, seg["ref"])}
                return list(dict.fromkeys(names)), basis
    return FALLBACK_ALLERGENS, None


OCR_FIX = {"나트름": "나트륨", "나트룸": "나트륨", "나트률": "나트륨", "탄수화뭍": "탄수화물", "콜레스테를": "콜레스테롤",
           "원재료며": "원재료명", "원재로명": "원재료명", "내용렁": "내용량", "내용랑": "내용량", "kcaI": "kcal", "kca1": "kcal"}


def _fix_ocr(line: str) -> str:
    """OCR이 자주 틀리는 항목 이름만 바로잡음 (숫자나 원재료는 건드리지 않음)."""
    for a, b in OCR_FIX.items():
        if a in line:
            line = line.replace(a, b)
    return line


def _cross_lines(lines: list[str]) -> list[str]:
    """혼입 우려 문구에 속한 줄들. 유발물질 나열이 앞줄에서 시작해 여러 줄에 걸치는 경우까지 포함."""
    out = set()
    pat = r"같은(제조)?(시설|라인|공장)|혼입"
    for i, l in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if not re.search(pat, _n(l)):
            # '…제품과 같은' / '시설에서 제조…' 처럼 문구가 줄바꿈으로 갈린 경우
            if not (nxt and not re.search(pat, _n(nxt)) and re.search(pat, _n(l + nxt))):
                continue
            out.add(i + 1)
        out.add(i)
        j = i
        while j > 0 and i - j < 4 and not re.match(r"\s*[•·\-*▶■※]", lines[j]):     # 글머리표가 나올 때까지 위로
            prev = lines[j - 1]
            if re.search(r"(니다|시오|세요)[.。]?\s*$", prev) or not re.search(r"[,、(]|사용한|제품과", prev + lines[j][:6]):
                break
            j -= 1
            out.add(j)
    return [lines[k] for k in sorted(out)]


# ------------------------------------------------------------------ 규칙
def _basis(*phrases):
    b = lc.find_basis(list(phrases))
    return b


def check(lines: list[str]) -> dict:
    lines = [_fix_ocr(l.strip()) for l in lines if l.strip()]
    text = "\n".join(lines)
    results = []

    def add(rid, title, status, detail, evidence=None, basis_phrases=()):
        results.append({"id": rid, "title": title, "status": status, "status_label": STATUS[status],
                        "detail": detail, "evidence": evidence or [],
                        "basis": _basis(*RULE_BASIS[rid]), "basis_phrases": list(RULE_BASIS[rid])})

    def presence(rid, title, words, phrases, missing_status="fail", missing_msg=None):
        ev = _lines_with(lines, *words)
        if ev:
            add(rid, title, "ok", f"'{_has(ev[0], *words)}' 표시를 찾았어요.", ev[:2], phrases)
        else:
            add(rid, title, missing_status, missing_msg or f"'{words[0]}' 표시를 찾지 못했어요.", [], phrases)

    presence("name", "제품명", ["제품명"], ("제품명",), "check",
             "'제품명' 항목을 찾지 못했어요. 주표시면에 제품명이 있는지 확인하세요.")
    presence("type", "식품유형", ["식품유형", "식품의 유형", "식품의유형"], ("식품유형",))
    presence("report", "품목보고번호", ["품목보고번호", "품목제조보고번호", "품목보고 번호"], ("품목보고번호",))

    ev = _lines_with(lines, "내용량", "중량", "용량")
    unit = re.compile(r"\d[\d,.]*\s*(?:g|kg|mg|ml|mL|ML|L|ℓ|㎖|㎏|그램|킬로그램|밀리리터|리터|개|입|매)\b", re.I)
    if ev and any(unit.search(e) for e in ev):
        add("qty", "내용량", "ok", "내용량과 단위를 찾았어요.", ev[:1], ("내용량",))
    elif ev:
        add("qty", "내용량", "check", "내용량 항목은 있지만 숫자·단위를 읽지 못했어요. OCR 글자를 확인하세요.", ev[:1], ("내용량",))
    else:
        add("qty", "내용량", "fail", "'내용량' 표시를 찾지 못했어요.", [], ("내용량",))

    presence("ingr", "원재료명", ["원재료명", "원재료 명", "원재료"], ("원재료명",))

    exp_new = _lines_with(lines, "소비기한", "품질유지기한")
    exp_old = _lines_with(lines, "유통기한")
    if exp_new:
        add("date", "소비기한", "ok", f"'{_has(exp_new[0], '소비기한', '품질유지기한')}' 표시를 찾았어요.", exp_new[:1], ("소비기한",))
    elif exp_old:
        add("date", "소비기한", "fail",
            "'유통기한'으로 표시되어 있어요. 소비기한 표시제(2023년 시행)에 따라 '소비기한'으로 바꿔야 하는지 확인하세요. "
            "(냉장 우유류 등 일부 품목은 유예 기간이 있어요)", exp_old[:1], ("소비기한",))
    else:
        add("date", "소비기한", "fail", "'소비기한' 표시를 찾지 못했어요.", [], ("소비기한",))

    presence("store", "보관방법", ["보관방법", "보관 방법", "보관상"], ("보관방법",), "check",
             "보관방법 표시를 찾지 못했어요. 보관 조건이 필요한 제품인지 확인하세요.")
    presence("maker", "업소명 및 소재지", ["제조원", "제조사", "제조업소", "판매원", "유통전문판매원", "수입원", "제조자"],
             ("소재지",), "fail", "'제조원'·'판매원' 같은 업소명 표시를 찾지 못했어요.")
    presence("return", "반품·교환 안내", ["반품", "교환"], ("반품",), "check",
             "반품·교환 장소 안내를 찾지 못했어요. 표시 대상인지 확인하세요.")
    presence("1399", "부정·불량식품 신고 1399", ["1399"], ("1399",), "check",
             "'부정·불량식품 신고는 국번없이 1399' 문구를 찾지 못했어요.")

    # 알레르기
    allergens, al_basis = allergen_list()
    cross = _cross_lines(lines)
    stmt = [l for l in _lines_with(lines, "함유", "알레르기", "알러지") if l not in cross]
    body = "\n".join(l for l in lines if l not in cross and l not in stmt)
    body_wo_peanut = body.replace("땅콩", "")
    used = {}
    for a in allergens:
        syn = SYNONYMS.get(a, [a])
        src = body_wo_peanut if a == "대두" else body
        hit = next((w for w in sorted(syn, key=len, reverse=True) if _n(w) in _n(src)), None)
        if a == "밀" and hit == "밀" and not re.search(r"(?<!비)밀(?!봉|폐|리|도|착|집|접|실)", src):
            hit = None   # 밀봉·밀폐·밀리그램 등은 밀이 아님
        if hit:
            used[a] = hit
    stmt_text = " ".join(stmt)
    missing = [a for a in used if not any(_n(w) in _n(stmt_text) for w in SYNONYMS.get(a, [a]) + [a])]
    src_note = "" if al_basis else " (법령 캐시에서 목록을 못 읽어 내장 목록으로 검사)"
    if not used and not stmt:
        add("allergy", "알레르기 유발물질", "check",
            f"원재료에서 알레르기 유발물질을 찾지 못했고 표시도 없어요. 원재료명을 OCR이 제대로 읽었는지 확인하세요.{src_note}",
            [], ("알레르기",))
    elif used and not stmt:
        add("allergy", "알레르기 유발물질", "fail",
            f"원재료에 {', '.join(f'{a}({w})' for a, w in used.items())}이(가) 보이는데 알레르기 표시('○○ 함유')가 없어요.{src_note}",
            [], ("알레르기",))
    elif missing:
        add("allergy", "알레르기 유발물질", "fail",
            f"표시에서 빠진 것 같아요: {', '.join(f'{a}(원재료의 {used[a]})' for a in missing)}{src_note}",
            stmt[:2], ("알레르기",))
    else:
        add("allergy", "알레르기 유발물질", "ok",
            f"원재료에서 찾은 {', '.join(used) or '유발물질'}이(가) 모두 표시되어 있어요.{src_note}", stmt[:2], ("알레르기",))
    results[-1]["allergen_list"] = allergens
    results[-1]["allergen_source"] = al_basis

    # 영양성분
    has_nut = _has(text, "영양정보", "영양성분")
    if has_nut:
        miss = [n for n in NUTRIENTS if not _has(text, n)
                and not (n == "열량" and re.search(r"\d\s*k?ca[lI1|]", text, re.I))]   # 'kcal' 숫자가 있으면 열량 표시로 봄
        if miss:
            add("nutri", "영양성분 표시", "fail", f"영양정보에서 빠진 항목: {', '.join(miss)}",
                _lines_with(lines, "영양정보", "영양성분")[:1], ("트랜스지방",))
        else:
            add("nutri", "영양성분 표시", "ok", "열량과 9가지 영양성분을 모두 찾았어요.", [], ("트랜스지방",))
        kcal = re.search(r"\d[\d,.]*\s*k?ca[lI1|]", text, re.I)
        add("kcal", "열량 표시", "ok" if kcal else "check",
            "열량(kcal) 표시를 찾았어요." if kcal else "열량(kcal) 숫자를 찾지 못했어요. OCR 글자를 확인하세요.",
            [kcal.group(0)] if kcal else [], ("열량",))
    else:
        add("nutri", "영양성분 표시", "check",
            "영양정보 표를 찾지 못했어요. 영양표시 대상 식품이라면 표시해야 해요.", [], ("트랜스지방",))

    counts = {k: sum(r["status"] == k for r in results) for k in STATUS}
    return {
        "results": results, "counts": counts, "manual": MANUAL, "lines": lines,
        "law_status": lc.status(),
        "applied_basis": applied_basis(),
        "law_cache_missing": not lc.status(),
    }


# ------------------------------------------------------------------ 법령 업데이트 → 규칙 기준 변경 로그
def applied_basis() -> list[dict]:
    """검사에 적용된 법령 버전 (결과 화면에 표시)."""
    st = lc.status()
    return [{"name": m["name"], "effective": m.get("effective", ""), "serial": m.get("serial"),
             "version_id": m.get("version_id"), "fetched_at": m.get("fetched_at", "")} for m in st.values()]


def rule_profile() -> dict:
    """규칙 엔진이 지금 캐시에서 읽어 쓰는 기준을 한데 모은 것. 업데이트 전후로 비교해 로그를 남김."""
    allergens, src = allergen_list()
    bases = {}
    for rid, _, phrases in RULES:
        b = lc.find_basis(list(phrases))
        bases[rid] = b and {"law": b["law"], "ref": b["ref"], "title": b["title"], "hash": b["hash"]}
    law_text = lc.all_text("std") + lc.all_text("rule")
    return {
        "allergens": allergens,
        "allergen_source": f"{src['law']} {src['ref']}" if src else "내장 목록",
        "bases": bases,
        "nutrients_in_law": {n: _n(n) in _n(law_text) for n in NUTRIENTS},
        "derived": _derived(),
    }


def _derived():
    try:
        import lawdata
        return lawdata.derive()
    except Exception:
        return []


def _fmt(d: str) -> str:
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if re.fullmatch(r"\d{8}", d or "") else (d or "?")


def diff_profiles(old: dict, new: dict, now: str) -> list[dict]:
    out = []

    def log(rule, title, detail, before=None, after=None, level="info"):
        out.append({"time": now, "type": "rule", "level": level, "rule": rule, "rule_title": RULE_TITLE.get(rule, rule),
                    "title": title, "detail": detail, "before": before, "after": after})

    oa, na = old["allergens"], new["allergens"]
    added = [a for a in na if a not in oa]
    removed = [a for a in oa if a not in na]
    if added or removed:
        log("allergy", "알레르기 유발물질 목록 변경",
            " · ".join(x for x in (added and f"추가: {', '.join(added)}", removed and f"삭제: {', '.join(removed)}") if x)
            + f" (총 {len(oa)}종 → {len(na)}종)", ", ".join(oa), ", ".join(na), "warn")
    if old["allergen_source"] != new["allergen_source"]:
        log("allergy", "알레르기 목록을 읽는 위치 변경", f"{old['allergen_source']} → {new['allergen_source']}",
            old["allergen_source"], new["allergen_source"], "warn" if new["allergen_source"] == "내장 목록" else "info")

    for rid, title, _ in RULES:
        a, b = old["bases"].get(rid), new["bases"].get(rid)
        ref = lambda x: f"{x['law']} {x['ref']}".strip()
        if a and not b:
            log(rid, "근거 조문을 찾을 수 없게 됨", f"'{title}' 규칙의 근거 문구가 개정된 법령에서 사라졌어요. 규칙을 점검하세요.",
                ref(a), None, "warn")
        elif b and not a:
            log(rid, "근거 조문 연결", f"'{title}' 규칙 근거: {ref(b)}", None, ref(b))
        elif a and b and ref(a) != ref(b):
            log(rid, "근거 조문 이동", f"'{title}' 규칙 근거: {ref(a)} → {ref(b)}", ref(a), ref(b))
        elif a and b and a["hash"] != b["hash"]:
            log(rid, "근거 조문 내용 개정", f"'{title}' 규칙의 근거 {ref(b)} 내용이 바뀌었어요. 검사 기준에 영향이 있는지 확인하세요.",
                ref(a), ref(b), "warn")

    import lawdata
    for e in lawdata.diff(old.get("derived"), new.get("derived") or []):
        out.append({"time": now, "type": "rule", **e})

    for n, was in old["nutrients_in_law"].items():
        now_ = new["nutrients_in_law"].get(n)
        if was and not now_:
            log("nutri", "영양성분 항목이 법령에서 보이지 않음", f"'{n}'이(가) 개정된 법령 본문에서 사라졌어요. 영양성분 규칙을 점검하세요.",
                n, None, "warn")
    return out


def update_laws(force: bool = False, trigger: str = "수동") -> dict:
    """법제처 API 로 개정 확인 → 바뀐 법령만 새 버전으로 저장(law.sqlite) → 규칙 기준 전후 비교 → 로그."""
    lc.reset_memory()
    had = bool(lc.status())
    before = rule_profile() if had else None
    check_id = lawdb.start_check(trigger)
    t = lawdb.now()
    try:
        results = lc.update(force)
    except lc.LawApiError as ex:
        lawdb.finish_check(check_id, "error", str(ex))
        if trigger == "수동":
            lawdb.add_log([{"time": t, "type": "error", "level": "error", "title": "업데이트 확인 실패",
                            "detail": str(ex), "trigger": trigger}], check_id)
        raise

    entries = []
    for r in results:
        if not r["updated"] or r.get("same_serial"):
            continue
        nm = r["new_meta"]
        if r["first"]:
            entries.append({"time": t, "type": "law", "level": "info", "law": r["name"], "title": "처음 받음",
                            "detail": f"시행 {_fmt(nm['effective'])} · 조문·별표 {nm['segments']}개", "trigger": trigger})
            continue
        om = r["prev"]
        label = lambda x: f"{x['akey']}({x['title']})" if x.get("title") else x["akey"]
        groups = {k: [label(x) for x in r["changes"] if x["change"] == c]
                  for k, c in (("바뀜", "changed"), ("추가", "added"), ("삭제", "removed"))}
        parts = [f"{k} {len(v)}개: {', '.join(v[:12])}{' 외' if len(v) > 12 else ''}" for k, v in groups.items() if v]
        entries.append({"time": t, "type": "law", "level": "warn", "law": r["name"],
                        "title": f"개정 감지 ({nm.get('revision') or '개정'})",
                        "detail": f"시행 {_fmt(om.get('effective'))} → {_fmt(nm['effective'])}. " + (" / ".join(parts) or "조문 차이 없음"),
                        "before": om.get("serial"), "after": nm["serial"], "trigger": trigger})

    after = rule_profile()
    if before is None and lc.status():
        entries.append({"time": t, "type": "rule", "level": "info", "rule": "all", "rule_title": "전체",
                        "title": "규칙 기준 설정",
                        "detail": f"알레르기 유발물질 {len(after['allergens'])}종({after['allergen_source']}) · "
                                  f"근거 조문 연결 {sum(1 for b in after['bases'].values() if b)}/{len(RULES)}개 규칙",
                        "trigger": trigger})
    elif before is not None:
        entries += [{**e, "trigger": trigger} for e in diff_profiles(before, after, t)]

    changed = [r["name"] for r in results if r["updated"] and not r.get("same_serial")]
    rule_changes = sum(1 for e in entries if e["type"] == "rule")
    lawdb.add_log(entries, check_id)
    lawdb.finish_check(check_id, "changed" if changed else "unchanged", None, changed, rule_changes)
    return {"checked_at": t, "changed": changed, "rule_changes": rule_changes, "entries": entries,
            "rechecks": len(lawdb.rechecks_needed())}
