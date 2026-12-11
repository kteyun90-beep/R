"""법제처 Open API(DRF) 법령 캐시

- 필요한 법령/행정규칙 본문을 한 번 받아 law_cache/ 에 JSON 으로 저장합니다.
- 검사는 캐시만 읽으므로 인터넷이나 IP 등록 없이도 동작합니다 (맥/다른 PC 포함).
- 갱신은 open.law.go.kr 에 IP가 등록된 PC 에서만 됩니다.

설정: config.json 의 "law_oc" (open.law.go.kr 에서 신청한 OC 값)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import lawdb

ROOT = Path(__file__).resolve().parent
OLD_JSON_CACHE = ROOT / "law_cache"   # 예전 방식 캐시 (있으면 law.sqlite 로 옮김)
CONFIG = ROOT / "config.json"
API = "http://www.law.go.kr/DRF"

# 검사에 쓰는 법령 (key, 종류, 이름). 이름은 띄어쓰기·가운뎃점 차이를 무시하고 맞춥니다.
SOURCES = [
    ("act",     "law",    "식품 등의 표시ㆍ광고에 관한 법률"),
    ("decree",  "law",    "식품 등의 표시ㆍ광고에 관한 법률 시행령"),
    ("rule",    "law",    "식품 등의 표시ㆍ광고에 관한 법률 시행규칙"),
    ("std",     "admrul", "식품등의 표시기준"),
    # --- 관련 고시 (법제처 행정규칙 '식품 표시' 검색 결과 중 표시 검사에 쓰이는 것)
    ("unfair",  "admrul", "식품등의 부당한 표시 또는 광고의 내용 기준"),
    ("func",    "admrul", "부당한 표시 또는 광고로 보지 아니하는 식품등의 기능성 표시 또는 광고에 관한 규정"),
    ("gmo",     "admrul", "유전자변형식품등의 표시기준"),
    ("origact", "law",    "농수산물의 원산지 표시 등에 관한 법률"),
    ("origdec", "law",    "농수산물의 원산지 표시 등에 관한 법률 시행령"),
    ("origrul", "law",    "농수산물의 원산지 표시 등에 관한 법률 시행규칙"),
    ("origin",  "admrul", "농수산물의 원산지표시 요령"),
    ("sodium",  "admrul", "나트륨 함량 비교 표시 기준 및 방법"),
    ("hff",     "admrul", "건강기능식품의 표시기준"),
    ("kidsal",  "admrul", "어린이 기호식품 등의 알레르기 유발 식품 표시기준 및 방법"),
    ("kidsnut", "admrul", "어린이 기호식품 등의 영양성분과 고카페인 함유 식품 표시기준 및 방법에 관한 규정"),
    ("proof",   "admrul", "식품등의 표시 또는 광고 실증에 관한 규정"),
]
CORE = ("act", "decree", "rule", "std")      # 기본 검사 규칙이 근거로 삼는 법령. 나머지는 관련 고시
SOURCE_NAMES = {k: n for k, _, n in SOURCES}


# ------------------------------------------------------------------ 설정
def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(**kw):
    cfg = load_config()
    cfg.update(kw)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


_SESSION = {"oc": ""}   # 저장하지 않고 이번 실행에만 쓰는 OC (툴을 끄면 사라짐)


def set_session_oc(oc: str):
    _SESSION["oc"] = oc.strip()


def saved_oc() -> str:
    return (load_config().get("law_oc") or "").strip()


def get_oc() -> str:
    return _SESSION["oc"] or saved_oc()


# ------------------------------------------------------------------ API
class LawApiError(Exception):
    pass


def _get(endpoint: str, **params) -> dict:
    oc = get_oc()
    if not oc:
        raise LawApiError("OC 값이 없어요. '표시사항 검사' 탭의 법령 캐시에서 OC를 저장해 주세요.")
    q = urllib.parse.urlencode({"OC": oc, "type": "JSON", **params})
    req = urllib.request.Request(f"{API}/{endpoint}?{q}", headers={"User-Agent": "label-check/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", errors="replace")
    except OSError as ex:
        raise LawApiError(f"법제처 서버에 연결하지 못했어요: {ex}") from ex
    try:
        data = json.loads(raw)
    except ValueError:
        raise LawApiError("법제처 응답을 읽지 못했어요 (JSON 아님). OC 값을 확인해 주세요.")
    if isinstance(data, dict) and "result" in data and "msg" in data:
        raise LawApiError(f"{data['result']} {data['msg']}".strip())
    return data


def _norm(s: str) -> str:
    return re.sub(r"[\s·ㆍ・‧]", "", s or "")


def _find_lists(obj, key):
    """중첩 JSON 어디에 있든 key 로 된 목록을 찾아 dict 들을 돌려줌."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                out.extend(v if isinstance(v, list) else [v])
            else:
                out.extend(_find_lists(v, key))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_find_lists(v, key))
    return [x for x in out if isinstance(x, dict)]


def search(kind: str, name: str) -> dict:
    """정확한 이름의 현행 법령/행정규칙 1건 (목록 응답의 항목)."""
    data = _get("lawSearch.do", target=kind, query=name, display=100)
    items = _find_lists(data, "law" if kind == "law" else "admrul")
    name_key = "법령명한글" if kind == "law" else "행정규칙명"
    exact = [it for it in items if _norm(it.get(name_key, "")) == _norm(name)]
    if kind == "admrul":
        exact = [it for it in exact if it.get("현행연혁구분", "현행") == "현행"] or exact
    if not exact:
        found = ", ".join(sorted({it.get(name_key, "?") for it in items})[:8]) or "없음"
        raise LawApiError(f"'{name}'을(를) 찾지 못했어요. 검색 결과: {found}")
    exact.sort(key=lambda it: it.get("시행일자", ""), reverse=True)
    return exact[0]


def fetch_body(kind: str, item: dict) -> dict:
    if kind == "law":
        return _get("lawService.do", target="law", MST=item["법령일련번호"])
    return _get("lawService.do", target="admrul", ID=item["행정규칙일련번호"])


# ------------------------------------------------------------------ 본문 → 조문 조각
def _texts(v) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [t for x in v for t in _texts(x)]
    if isinstance(v, dict):
        return [t for x in v.values() for t in _texts(x)]
    return []


_TEXT_KEYS = ("조문내용", "항내용", "호내용", "목내용")


def _unit_text(u) -> str:
    out = []
    if isinstance(u, dict):
        for k, v in u.items():
            if k in _TEXT_KEYS:
                out.extend(_texts(v))
            elif isinstance(v, (dict, list)):
                out.append(_unit_text(v))
    elif isinstance(u, list):
        out.extend(_unit_text(x) for x in u)
    return "\n".join(t.strip() for t in out if t and t.strip())


def segments(body: dict) -> list[dict]:
    """조문/별표 단위로 쪼갠 [{ref, title, text}]. 응답 구조가 조금 달라도 동작하도록 느슨하게 읽음."""
    segs = []
    for u in _find_lists(body, "조문단위"):          # 법령
        if u.get("조문여부") == "전문":                 # 장·절 제목줄
            continue
        no, br = str(u.get("조문번호", "")).strip(), str(u.get("조문가지번호", "") or "").strip()
        ref = f"제{no}조" + (f"의{br}" if br and br != "0" else "") if no else ""
        segs.append({"ref": ref, "title": u.get("조문제목", ""), "text": _unit_text(u)})
    if not segs:                                       # 행정규칙: 조문내용이 문자열 목록
        for t in _texts(_dig(body, "조문내용")):
            m = re.match(r"\s*(제\s*\d+\s*조(?:\s*의\s*\d+)?)\s*(?:\(([^)]*)\))?", t)
            if not m and len(t) > 3000:                # 고시 본문이 한 덩어리 (예: 식품등의 표시기준)
                segs.extend(_split_notice(t))
                continue
            segs.append({"ref": re.sub(r"\s", "", m.group(1)) if m else "",
                         "title": (m.group(2) or "") if m else "", "text": t.strip()})
    for u in _find_lists(body, "별표단위"):
        no = str(u.get("별표번호", "")).lstrip("0") or "?"
        kind = str(u.get("별표구분") or "별표").strip() or "별표"     # 별표 / 별지 / 별도
        segs.append({"ref": f"{kind} {no}", "title": u.get("별표제목", ""), "text": "\n".join(_texts(u.get("별표내용", "")))})
    if not segs:
        segs.append({"ref": "", "title": "", "text": "\n".join(_texts(body))})
    return [s for s in segs if s["text"].strip()]


_ROMAN = "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ"


def _split_notice(text: str) -> list[dict]:
    """'Ⅰ. 총칙 1. 목적 …' 처럼 장(Ⅰ, Ⅱ…)과 번호(1., 2.…)로 된 고시 본문을 'Ⅱ-1' 단위로 나눔.
    본문 속 'Ⅱ. 4.에 따른' 같은 참조와 헷갈리지 않도록 장 번호와 항목 번호가 차례대로일 때만 나눠요."""
    heads, want = [], 0
    for m in re.finditer(r"([" + _ROMAN + r"])\.\s*([가-힣 ㆍ·및]{2,30}?)(?=1\.\s?[가-힣])", text):
        n = _ROMAN.index(m.group(1))
        if n == want:
            heads.append((m.start(), m.end(), m.group(1), re.sub(r"\s+", "", m.group(2))))
            want += 1
    if not heads:
        return [{"ref": "", "title": "", "text": text.strip()}]
    out = []
    if heads[0][0] > 0 and text[:heads[0][0]].strip():
        out.append({"ref": "전문", "title": "", "text": text[:heads[0][0]].strip()})
    for i, (a, body_a, rn, ctitle) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        body = text[body_a:end]
        cuts, want = [], 1
        for m in re.finditer(r"(\d{1,2})\.\s?(?=[가-힣])", body):
            prev = body[m.start() - 1] if m.start() else "."
            if int(m.group(1)) == want and (m.start() == 0 or not (prev.isspace() or prev.isdigit())):
                cuts.append(m.start()); want += 1
        if not cuts:
            out.append({"ref": rn, "title": ctitle, "text": text[a:end].strip()}); continue
        for j, c in enumerate(cuts):
            part = body[c:cuts[j + 1] if j + 1 < len(cuts) else len(body)]
            t = re.match(r"\d{1,2}\.\s?(.{1,40}?)(?=[가-하]\.\s?[^\d\s]|\d\)|$)", part, re.S)
            title = re.sub(r"\s+", "", t.group(1)) if t else ""
            out.append({"ref": f"{rn}-{j + 1}", "title": f"{ctitle} · {title[:30]}", "text": part.strip()})
    return out


def _dig(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _dig(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _dig(v, key)
            if r is not None:
                return r
    return None


# ------------------------------------------------------------------ 캐시 (law.sqlite)
def _serial(item: dict) -> str:
    return str(item.get("법령일련번호") or item.get("행정규칙일련번호") or "")


SKIPPED: dict = {}      # 이번 실행에서 찾지 못해 건너뛴 관련 고시 {key: 이유}


def check_remote() -> list[dict]:
    """목록 API로 현행 일련번호만 비교 (본문은 받지 않음)."""
    out = []
    for key, kind, name in SOURCES:
        try:
            item = search(kind, name)
        except LawApiError as ex:
            if key in CORE or "찾지 못했어요" not in str(ex):
                raise
            SKIPPED[key] = str(ex)          # 관련 고시의 이름이 바뀐 경우: 전체 업데이트를 막지 않고 건너뜀
            continue
        SKIPPED.pop(key, None)
        prev = lawdb.current(key)
        out.append({"key": key, "kind": kind, "name": name, "item": item, "serial": _serial(item),
                    "changed": prev is None or str(prev["serial"]) != _serial(item)})
    return out


def update(force: bool = False) -> list[dict]:
    """일련번호가 바뀐 법령만 본문을 받아 새 버전으로 저장 (이전 버전은 DB에 그대로 남음).
    force=True 면 바뀌지 않았어도 다시 받아 내용을 교체."""
    results = []
    for r in check_remote():
        key, kind, name, item = r["key"], r["kind"], r["name"], r["item"]
        if not (r["changed"] or force):
            results.append({"key": key, "name": name, "updated": False})
            continue
        body = fetch_body(kind, item)
        segs = segments(body)
        meta = {"serial": _serial(item), "effective": item.get("시행일자", ""),
                "promulgated": item.get("공포일자") or item.get("발령일자", ""),
                "number": str(item.get("공포번호") or item.get("발령번호", "")),
                "revision": item.get("제개정구분명", "")}
        saved = lawdb.save_version(key, kind, name, meta, segs, body)
        cur = lawdb.current(key)
        results.append({"key": key, "name": name, "updated": True, **saved,
                        "new_meta": dict(cur) if cur else meta})
    _loaded.clear()
    return results


def status() -> dict:
    out = {}
    for k, m in lawdb.current_all().items():
        out[k] = {**m, "version_id": m["id"]}
    return out


_loaded: dict = {}


def load(key: str) -> list[dict]:
    if key not in _loaded:
        cur = lawdb.current(key)
        _loaded[key] = [{"ref": a["ref"] or "", "title": a["title"] or "", "text": a["text"]}
                        for a in lawdb.articles(cur["id"])] if cur else []
    return _loaded[key]


def reset_memory():
    _loaded.clear()


def law_link(key: str, ref: str = "") -> str:
    kind = next(k for kk, k, _ in SOURCES if kk == key)
    name = SOURCE_NAMES[key].replace(" ", "")
    base = "https://www.law.go.kr/" + ("법령" if kind == "law" else "행정규칙") + "/" + urllib.parse.quote(name)
    if kind == "law" and ref.startswith("제"):
        base += "/" + urllib.parse.quote(ref)
    return base


def find_basis(phrases: list[str], keys=("std", "rule", "act", "decree"), prefer_title: str | None = None) -> dict | None:
    """모든 phrase 를 포함하는 첫 조문/별표 (keys 순서대로 찾음). 띄어쓰기는 무시."""
    want = [_norm(p) for p in phrases]
    # 목적·용어 정의 조문은 '무엇을 표시해야 하는지'의 근거가 아니므로 마지막에 찾음
    weak = lambda s: any(w in s["title"] for w in ("정의", "목적", "재검토"))
    order = [(k, s) for k in keys for s in load(k) if not weak(s)] + \
            [(k, s) for k in keys for s in load(k) if weak(s)]
    if prefer_title:                       # 제목에 이 말이 든 조문을 먼저
        order.sort(key=lambda ks: prefer_title not in ks[1]["title"])
    for key, s in order:
        t = _norm(s["text"])
        if all(w in t for w in want):
            return {"key": key, "law": SOURCE_NAMES[key], "ref": s["ref"], "title": s["title"],
                    "excerpt": excerpt(s["text"], phrases[0]), "link": law_link(key, s["ref"]),
                    "hash": hashlib.sha1(s["text"].encode("utf-8")).hexdigest()[:12]}
    return None


def excerpt(text: str, phrase: str, width: int = 90) -> str:
    flat = re.sub(r"\s+", " ", text)
    i = flat.find(phrase)
    if i < 0:
        m = re.search(r"\s*".join(map(re.escape, phrase.replace(" ", ""))), flat)
        i = m.start() if m else 0
    a, b = max(0, i - width // 3), min(len(flat), i + width)
    return ("…" if a else "") + flat[a:b].strip() + ("…" if b < len(flat) else "")


def all_text(key: str) -> str:
    return "\n".join(s["text"] for s in load(key))


if __name__ == "__main__":
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    for k, m in status().items():
        print(f"{m['name']}: 시행 {m['effective']} · 받은 날 {m['fetched_at']}")
    print("OC 입력과 법령 업데이트는 툴 화면의 '표시사항 검사' 탭에서 하세요.")
