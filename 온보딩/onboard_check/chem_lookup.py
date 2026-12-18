"""화학물질 목록(공개 자료)에서 CAS 번호로 물질 표시와 물질별 혼합물 함량기준을 찾는다.

자료 파일: rules/chem_substances.json (목록 엑셀을 `python -m onboard_check chem <엑셀>`로 바꾼 것).
이 파일은 AI를 부르지 않는다. 목록에 적힌 표시만 돌려주고, 적히지 않은 것은 만들어 내지 않는다.

  lookup("7646-79-9") → {"cas", "name", "existing": "Y"|"N"|"", "limits": [(분류, 기준%, "이상"|"초과")], "marks": [...]}
  목록에 없는 번호 → None
"""
import json
import os
import re

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "chem_substances.json")
CAS_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")
LIMIT_KINDS = ("유독물질", "제한물질", "금지물질", "사고대비물질")  # 목록에 함량기준(%)이 적힌 분류
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(이상|초과)?")
_DB = {}


def norm_cas(x):
    """'CAS No. 64 - 17 - 5' → '64-17-5'. CAS 번호 모양이 아니면 ''."""
    t = re.sub(r"[‐‑‒–—−]", "-", str(x or ""))
    m = re.search(r"(\d{2,7})\s*-\s*(\d{2})\s*-\s*(\d)(?!\d)", t)
    return f"{int(m.group(1))}-{m.group(2)}-{m.group(3)}" if m else ""


def parse_limits(text):
    """'유독물질 : 인체급성유해성 : 25%, 인체만성유해성 : 0.1% / 제한물질 : … 0.1% 이상 함유한 혼합물'
    → [("유독물질", 0.1, "이상"), ("제한물질", 0.1, "이상")]. 유독물질은 유해성 항목 중 가장 낮은 기준을 쓴다."""
    out = []
    for seg in re.split(r"\s+/\s+", str(text or "")):
        kind = seg.split(":")[0].strip()
        if kind not in LIMIT_KINDS:
            continue
        found = _PCT_RE.findall(seg)
        if not found:
            out.append((kind, None, ""))
        elif kind == "유독물질":
            out.append((kind, min(float(p) for p, _ in found), "이상"))
        else:  # '… 및 이를 0.009% 초과 함유한 혼합물': 문장 끝의 기준
            p, op = found[-1]
            out.append((kind, float(p), op or "이상"))
    best = {}
    for kind, p, op in out:  # 같은 분류가 두 번 나오면 낮은 기준
        if kind not in best or (p is not None and (best[kind][0] is None or p < best[kind][0])):
            best[kind] = (p, op)
    return [(k, best[k][0], best[k][1]) for k in LIMIT_KINDS if k in best]


def build(rows, source=""):
    """목록 엑셀의 줄들(첫 줄은 제목) → 자료 사전. CAS 번호가 없는 줄은 조회할 수 없어 뺀다(개수만 적는다)."""
    head = [str(c or "").strip() for c in rows[0]]

    def col(*names):
        for i, h in enumerate(head):
            if any(n in h for n in names):
                return i
        raise ValueError(f"목록 엑셀에 '{names[0]}' 칸이 없습니다 (제목 줄: {head})")

    c_cas, c_en, c_ko = col("CAS"), col("영문명"), col("국문명")
    c_limit, c_exist = col("함량기준"), col("기존물질여부")
    marks = [(col("중점"), "중점관리물질"), (col("잔류"), "잔류성물질"), (col("등록대상"), "등록대상기존화학물질")]
    plain = {"Y": [], "N": []}
    items, skipped = {}, 0
    for r in rows[1:]:
        r = [("" if c is None else str(c).strip()) for c in r] + [""] * len(head)
        cas = norm_cas(r[c_cas])
        if not cas:
            skipped += 1
            continue
        limits = parse_limits(r[c_limit])
        ms = [name for i, name in marks if r[i]]
        exist = r[c_exist] if r[c_exist] in ("Y", "N") else ""
        if not limits and not ms:
            if exist and cas not in items:
                plain[exist].append(cas)
            continue
        cur = items.setdefault(cas, {"n": (r[c_ko] or r[c_en])[:60], "k": exist, "l": [], "m": []})
        cur["k"] = cur["k"] or exist
        cur["l"] += [list(x) for x in limits if list(x) not in cur["l"]]
        cur["m"] += [m for m in ms if m not in cur["m"]]
    for k in plain:
        plain[k] = sorted(set(plain[k]) - set(items))
    return {"_설명": "화학물질 목록(공개 자료)을 CAS 번호로 찾기 쉽게 바꾼 것. 고칠 때는 목록 엑셀을 새로 받아 "
                    "`python -m onboard_check chem <엑셀>`로 다시 만든다. existing_Y/N: 다른 표시 없이 기존화학물질 여부만 있는 번호. "
                    "items: k=기존화학물질 여부(Y/N/빈칸), l=[분류, 함량기준 %, 이상·초과], m=기준 없이 표시만 있는 분류",
            "source": source, "skipped_no_cas": skipped, "existing_Y": plain["Y"], "existing_N": plain["N"], "items": items}


def build_from_xlsx(path, out=PATH):
    import openpyxl  # 변환할 때만 필요
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    ws.reset_dimensions()
    data = build([r for r in ws.iter_rows(values_only=True)], os.path.splitext(os.path.basename(path))[0])
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    return data


def load(path=None):
    """자료를 읽어 {cas: 항목} 색인으로. 파일이 없거나 깨졌으면 빈 사전."""
    path = path or PATH
    if path in _DB:
        return _DB[path]
    db = {}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        for k in ("Y", "N"):
            for cas in d.get(f"existing_{k}") or []:
                db[cas] = {"n": "", "k": k, "l": [], "m": []}
        db.update(d.get("items") or {})
    except (OSError, ValueError):
        db = {}
    _DB[path] = db
    return db


def lookup(cas, path=None):
    c = norm_cas(cas)
    it = load(path).get(c) if c else None
    if not it:
        return None
    return {"cas": c, "name": it.get("n") or "", "existing": it.get("k") or "",
            "limits": [tuple(x) for x in it.get("l") or []], "marks": list(it.get("m") or [])}


def over_limit(percent, limit):
    """함량(%)이 기준 (분류, 기준%, 이상·초과)에 걸리는가. 기준 숫자가 없으면 None."""
    _, p, op = limit
    if p is None or percent is None:
        return None
    return percent > p if op == "초과" else percent >= p


def describe(info):
    """표시가 있는 것만: '염화코발트(7646-79-9): 기존화학물질, 유독물질(기준 0.1% 이상)'. 표시가 하나도 없으면 ''."""
    if not info:
        return ""
    tags = ["기존화학물질"] if info["existing"] == "Y" else []
    tags += [f"{k}(기준 {p:g}% {op})" if p is not None else k for k, p, op in info["limits"]]
    tags += info["marks"]
    if not tags:
        return ""
    return (f"{info['name']}({info['cas']})" if info["name"] else info["cas"]) + ": " + ", ".join(tags)
