"""법령 본문에서 검사 기준값을 뽑아내는 곳.

검사 규칙은 숫자나 목록을 코드에 박아 두지 않고 여기서 읽은 값을 써요. 그래서 법령이 개정되어 law.sqlite 에 새 버전이
들어오면 기준값도 따라 바뀌고, 바뀐 내용은 변경 로그에 남아요. 화면의 '적용 기준'에서 사람이 값과 근거 조문을 확인할 수 있어요.
법령에서 읽지 못하면 내장값을 쓰고, 그렇게 표시해요 (from_law=False).
"""
from __future__ import annotations

import re

import lawcache as lc

_n = lambda s: re.sub(r"\s+", "", s or "")


def _seg(key: str, ref: str = None, title: str = None):
    for s in lc.load(key):
        if (ref and s["ref"] == ref) or (title and title in s["title"]):
            return s
    return None


def _src(key: str, seg) -> dict | None:
    if not seg:
        return None
    st = lc.status().get(key) or {}
    return {"key": key, "law": lc.SOURCE_NAMES[key], "ref": seg["ref"], "title": seg["title"],
            "effective": st.get("effective", ""), "link": lc.law_link(key, seg["ref"])}


def _table_cells(text: str) -> list[tuple[str, str]]:
    """법제처 별표의 선문자 표에서 (왼쪽 칸, 오른쪽 칸) 행들을 꺼냄. 여러 줄에 걸친 칸은 이어 붙임."""
    rows, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("│"):
            if cur and (line[:1] in "├┝└┌" or not line):
                rows.append(cur); cur = None
            continue
        cells = [c.strip() for c in line.strip("│").split("│")]
        if len(cells) != 2:
            continue
        if cur is None:
            cur = [cells[0], cells[1]]
        else:
            cur[0] += cells[0]; cur[1] += cells[1]
    if cur:
        rows.append(cur)
    return [(a, b) for a, b in rows if b]


def _names(cell: str) -> list[str]:
    out = []
    for w in re.split(r"[,\[\]\(\)（）]|또는|및", cell):
        w = _n(w)
        if 1 <= len(w) <= 12 and re.fullmatch(r"[가-힣]+", w):
            out.append(w)
    return out


def _section(text: str, start: str, end: str | None) -> str:
    i = text.find(start)
    if i < 0:
        return ""
    j = text.find(end, i + len(start)) if end else -1
    return text[i:j if j > 0 else len(text)]


# ------------------------------------------------------------------ 원산지
ORIGIN_FALLBACK = {"rank": 3, "pct": 98, "exclude": ["물", "식품첨가물", "주정", "당류"], "sub_rank": 2}


def origin_rule() -> dict:
    """원료 원산지 표시대상: 배합비율 상위 몇 순위까지인지, 순위에서 빼는 원료 (원산지표시법 시행령 제3조)."""
    seg = _seg("origdec", title="원산지의 표시대상")
    v = dict(ORIGIN_FALLBACK)
    ok = False
    if seg:
        t = seg["text"]
        m = re.search(r"외의 경우에는[^.]{0,40}?(\d)순위까지", t)
        e = re.search(r"다만,\s*([^.]{2,80}?)는 배합\s*비율의 순위와 표시대상에서 제외", t)
        p = re.search(r"(\d{2})퍼센트 이상", t)
        if m and e:
            ex = [re.sub(r"\(.*", "", x).strip() for x in re.split(r",|및", re.sub(r"\([^)]*\)", "", e.group(1)))]
            v.update(rank=int(m.group(1)), exclude=[x for x in ex if x], pct=int(p.group(1)) if p else v["pct"])
            ok = True
    seg2 = _seg("origin", title="복합원재료")
    if seg2:
        m = re.search(r"상위\s*(\d)가지 원료", seg2["text"])
        if m:
            v["sub_rank"] = int(m.group(1))
    return {"value": v, "from_law": ok, "source": _src("origdec", seg) if ok else None}


def origin_items() -> dict:
    """원산지 표시대상 품목 (농수산물의 원산지표시 요령 별표 1·2)."""
    out = {"agri": [], "fish": [], "processed": []}
    s1, s2 = _seg("origin", ref="별표 1"), _seg("origin", ref="별표 2")
    if s1:
        for _, cell in _table_cells(_section(s1["text"], "1. 국산 농산물", "2. 수입 농산물")):
            out["agri"] += _names(cell)
        for _, cell in _table_cells(_section(s1["text"], "3. 농산물 가공품", None)):
            out["processed"] += _names(cell)
    if s2:
        for _, cell in _table_cells(_section(s2["text"], "1. 국산 수산물", "2. 수입")):
            out["fish"] += [re.sub(r"류$", "", w) if len(w) > 2 else w for w in _names(cell)]
    out = {k: sorted(set(v)) for k, v in out.items()}
    ok = len(out["agri"]) > 50
    return {"value": out, "from_law": ok, "source": _src("origin", s1) if ok else None}


# ------------------------------------------------------------------ 나트륨 함량 비교
SODIUM_FALLBACK = {"국수(국물형)": 1640, "국수(비국물형)": 1230, "냉면(국물형)": 1520, "냉면(비국물형)": 1160,
                   "유탕면류(국물형)": 1730, "유탕면류(비국물형)": 1140, "즉석섭취식품(햄버거)": 1220, "즉석섭취식품(샌드위치)": 730}


def sodium_targets() -> dict:
    """나트륨 함량 비교 표시 대상 식품과 비교표준값(mg)."""
    seg = _seg("sodium", ref="별표 1")
    found = {}
    if seg:
        for name, sub, mg in re.findall(r"\d\)\s*([가-힣]+)\(([가-힣]+)\)\s*:\s*([\d,]+)\s*mg", seg["text"]):
            found[f"{name}({sub})"] = int(mg.replace(",", ""))
    ok = len(found) >= 2
    return {"value": found if ok else dict(SODIUM_FALLBACK), "from_law": ok, "source": _src("sodium", seg) if ok else None}


# ------------------------------------------------------------------ 부당한 표시·광고
UNFAIR_FALLBACK = ["건강기능식품", "천연", "자연", "100%", "무MSG", "MSG 무첨가", "무방부제", "방부제 무첨가", "슈퍼푸드",
                   "Non-GMO", "GMO-free", "무보존료", "보존료 무첨가", "색소 무첨가", "무설탕", "설탕 무첨가", "무가당"]


def unfair_phrases() -> dict:
    """고시가 따옴표로 직접 짚은 부당 표시·광고 표현 (「부당한 표시 또는 광고의 내용 기준」 제2조)."""
    seg = _seg("unfair", title="부당한 표시 또는 광고의 내용")
    out = []
    if seg:
        for q in re.findall(r"[\"“‘']([^\"”’']{2,40})[\"”’']", seg["text"]):
            for w in re.split(r",\s*", q):
                w = w.strip()
                if not (2 <= len(w) <= 14) or re.search(r"[ㅇ○△×o]{2}|등$|^[A-Z]{2,4} Free$", w):
                    continue
                w = re.sub(r"\(.*?\)", "", w).strip()
                if w and w not in out:
                    out.append(w)
    ok = len(out) >= 5
    return {"value": out if ok else list(UNFAIR_FALLBACK), "from_law": ok, "source": _src("unfair", seg) if ok else None}


def unfair_context(phrase: str) -> str:
    seg = _seg("unfair", title="부당한 표시 또는 광고의 내용")
    return lc.excerpt(seg["text"], phrase) if seg and phrase in seg["text"] else ""


# ------------------------------------------------------------------ 유전자변형식품
GMO_FALLBACK = {"pct": 3, "point": 12, "always": ["간장", "당류", "식용유지류"]}
# 식품용으로 승인된 유전자변형 작물은 고시가 아니라 안전성 심사 승인 목록으로 정해져서 법령 본문에 없음 (내장 목록)
GMO_CROPS = ["대두", "콩", "옥수수", "면화", "면실", "카놀라", "유채", "사탕무", "알팔파", "감자"]


def gmo_rule() -> dict:
    """유전자변형식품 표시: 비의도적 혼입 허용치(%), 활자 크기, DNA가 남지 않아도 표시하는 식품군."""
    s3, s5 = _seg("gmo", title="표시대상"), _seg("gmo", title="표시방법")
    v = dict(GMO_FALLBACK)
    ok = False
    if s3:
        m = re.search(r"비의도적으로\s*(\d+)\s*%\s*이하", s3["text"])
        part = _section(s3["text"], "②", "③")
        always = [w for w in ("간장", "당류", "식용유지류") if w in part]
        if m and always:
            v.update(pct=int(m.group(1)), always=always); ok = True
    if s5:
        m = re.search(r"(\d+)포인트 이상", s5["text"])
        if m:
            v["point"] = int(m.group(1))
    return {"value": v, "from_law": ok, "source": _src("gmo", s3) if ok else None}


# ------------------------------------------------------------------ 한데 모으기
def derive() -> list[dict]:
    """검사 규칙이 지금 법령 DB에서 읽어 쓰는 기준값 전체 (화면 표시·개정 전후 비교용)."""
    import checklist as cl
    import labelcheck as ck

    out = []

    def add(id_, title, used, d, values, summary, note=""):
        out.append({"id": id_, "title": title, "used_by": used, "values": values, "summary": summary,
                    "from_law": d["from_law"], "source": d["source"], "note": note})

    al, src = ck.allergen_list()
    add("allergens", "알레르기 유발물질", "알레르기유발물질 구분: 원재료에 있는데 '○○ 함유' 표시에서 빠진 것 찾기",
        {"from_law": bool(src), "source": src and {**src, "effective": (lc.status().get(src.get("key", "rule")) or {}).get("effective", "")}},
        list(al), f"{len(al)}종")
    dv, dsrc = cl.daily_values()
    add("daily", "1일 영양성분 기준치", "영양성분 구분: 기준치 비율(%) 계산 대조",
        {"from_law": bool(dsrc), "source": dsrc and {**dsrc, "effective": (lc.status().get("rule") or {}).get("effective", "")}},
        [f"{k} {v:g}" for k, v in dv.items()], f"{len(dv)}개 성분")
    d = origin_rule(); v = d["value"]
    add("origin_rule", "원료 원산지 표시대상 기준", "원산지 구분: 원재료명 앞쪽 원료에 원산지가 붙어 있는지",
        d, [f"배합비율 상위 {v['rank']}순위까지", f"한 원료가 {v['pct']}% 이상이면 그 원료만", "순위에서 빼는 원료: " + ", ".join(v["exclude"]),
            f"복합원재료는 상위 {v['sub_rank']}가지"], f"상위 {v['rank']}순위")
    d = origin_items(); v = d["value"]
    add("origin_items", "원산지 표시대상 품목", "원산지 구분: 원료가 표시대상 농수산물인지, 식품유형이 표시대상 가공품인지 대조",
        d, [f"[농산물] {x}" for x in v["agri"]] + [f"[수산물] {x}" for x in v["fish"]] + [f"[가공품] {x}" for x in v["processed"]],
        f"농산물 {len(v['agri'])} · 수산물 {len(v['fish'])} · 가공품 {len(v['processed'])}개")
    d = sodium_targets()
    add("sodium", "나트륨 함량 비교 표시 대상", "나트륨 구분: 대상 식품유형이면 비교 표시가 있는지",
        d, [f"{k} {mg:,} mg" for k, mg in d["value"].items()], f"{len(d['value'])}개 세부분류")
    d = unfair_phrases()
    add("unfair", "부당한 표시·광고로 짚은 표현", "제품명·부당한표시광고 구분: 표시에 이 표현이 있으면 사람 확인 대상으로 표시",
        d, list(d["value"]), f"{len(d['value'])}개 표현")
    d = gmo_rule(); v = d["value"]
    add("gmo", "유전자변형식품 표시 기준", "유전자재조합 구분: 대상 원료 안내, 표시 문구 확인",
        d, [f"비의도적 혼입 {v['pct']}% 이하면 표시 면제(증명서류 필요)", f"활자 크기 {v['point']}포인트 이상",
            "DNA가 남지 않아도 표시: " + ", ".join(v["always"])], f"{v['pct']}% · {v['point']}pt",
        "승인된 유전자변형 작물 목록(" + ", ".join(GMO_CROPS) + ")은 법령 본문에 없어 내장 목록을 써요.")
    return out


def diff(old: list[dict], new: list[dict]) -> list[dict]:
    """개정 전후 기준값 차이 → 변경 로그 항목."""
    out = []
    o = {d["id"]: d for d in old or []}
    for d in new:
        p = o.get(d["id"])
        if not p:
            continue
        added = [x for x in d["values"] if x not in p["values"]]
        removed = [x for x in p["values"] if x not in d["values"]]
        cut = lambda xs: ", ".join(xs[:15]) + (f" 외 {len(xs) - 15}개" if len(xs) > 15 else "")
        if added or removed:
            out.append({"rule": d["id"], "rule_title": d["title"], "title": "검사 기준값 변경", "level": "warn",
                        "detail": " / ".join(x for x in (added and "추가: " + cut(added), removed and "삭제: " + cut(removed)) if x),
                        "before": p["summary"], "after": d["summary"]})
        if p["from_law"] != d["from_law"]:
            out.append({"rule": d["id"], "rule_title": d["title"], "level": "warn" if not d["from_law"] else "info",
                        "title": "법령에서 읽지 못하게 됨 (내장값 사용)" if not d["from_law"] else "법령에서 읽기 시작",
                        "detail": "개정으로 조문 형식이 바뀌었을 수 있어요. 규칙을 점검하세요." if not d["from_law"] else d["summary"],
                        "before": p["summary"], "after": d["summary"]})
    return out
