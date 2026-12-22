"""창고: 신규 방식(숲 보기)의 참고자료 찾기 (수정 180).

선반 두 개를 임베딩으로 찾는다.
  guide  업무 가이드 구절 (구절 하나가 한 칸). 가이드는 사내 자료라 저장소에 올리지 않는다 → 가이드 파일이 있는 컴퓨터에서 'forest-build'로 만든다
  case   지난 사례 (상품 요약 + 작업자 판정·사유). 작업자 결과가 붙은 일괄 실행 뒤 'forest-learn'으로 쌓는다
품목표(선반 2)는 글자 수가 적어 임베딩 없이 단어로 찾는다 (forest.item_rows).
창고 파일은 local/forest/warehouse.json (저장소에 올라가지 않음). 글자만 담고 이미지·파일 원본은 담지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(_ROOT, "local", "forest", "warehouse.json")
CHUNK = 1500   # 제목이 없는 긴 글은 이 길이로 자른다
_memo = {"path": "", "mtime": 0.0, "rows": []}


def _key(text):
    return hashlib.md5(str(text).encode("utf-8")).hexdigest()


def split_guide(text, name=""):
    """가이드 글 → [(제목, 본문)]. 마크다운 제목(#, ##)이나 쪽 나눔(\\f)으로 나누고, 없으면 길이로 자른다."""
    text = str(text or "").replace("\r\n", "\n")
    parts = []
    if re.search(r"(?m)^#{1,3} ", text):
        cur_title, cur = name, []
        for line in text.split("\n"):
            if re.match(r"#{1,3} ", line):
                if "".join(cur).strip():
                    parts.append((cur_title, "\n".join(cur).strip()))
                cur_title, cur = line.lstrip("# ").strip(), []
            else:
                cur.append(line)
        if "".join(cur).strip():
            parts.append((cur_title, "\n".join(cur).strip()))
    elif "\f" in text:
        parts = [(f"{name} {i}쪽".strip(), p.strip()) for i, p in enumerate(text.split("\f"), 1) if p.strip()]
    else:
        parts = [(name, text.strip())] if text.strip() else []
    out = []
    for title, body in parts:
        if len(body) <= CHUNK * 2:
            out.append((title, body))
            continue
        paras, buf = re.split(r"\n\s*\n", body), ""
        for para in paras:
            if buf and len(buf) + len(para) > CHUNK:
                out.append((title, buf.strip()))
                buf = ""
            buf += para + "\n\n"
        if buf.strip():
            out.append((title, buf.strip()))
    return out


def load(path=None):
    """창고의 칸 목록. 파일이 없으면 []."""
    p = path or PATH
    try:
        m = os.path.getmtime(p)
    except OSError:
        return []
    if _memo["path"] != p or _memo["mtime"] != m:
        try:
            with open(p, encoding="utf-8") as f:
                rows = (json.load(f) or {}).get("rows") or []
        except (OSError, ValueError):
            rows = []
        _memo.update(path=p, mtime=m, rows=[r for r in rows if isinstance(r, dict) and r.get("vec")])
    return _memo["rows"]


def _write(path, rows):
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"rows": rows}, f, ensure_ascii=False)
    os.replace(tmp, path)
    _memo["path"] = ""


def _vec(v):
    return [round(float(x), 5) for x in v]


def build(sources, embed, path=None, log=print):
    """가이드 선반을 새로 만든다. sources: [(이름, 글)]. embed(글) → 벡터. 같은 글은 전에 만든 벡터를 다시 쓴다.

    지난 사례 선반은 그대로 둔다. → (새로 임베딩한 칸 수, 가이드 칸 수)"""
    p = path or PATH
    old = load(p)
    have = {r["key"]: r["vec"] for r in old if r.get("shelf") == "guide" and r.get("key")}
    rows, fresh = [r for r in old if r.get("shelf") != "guide"], 0
    for name, text in sources:
        for title, body in split_guide(text, name):
            k = _key(title + "\n" + body)
            vec = have.get(k)
            if vec is None:
                vec = _vec(embed(f"{title}\n{body}"))
                fresh += 1
                if log and fresh % 20 == 0:
                    log(f"  임베딩 {fresh}칸")
            rows.append({"shelf": "guide", "key": k, "title": title, "text": body, "vec": vec})
    _write(p, rows)
    return fresh, sum(1 for r in rows if r["shelf"] == "guide")


def add_cases(cases, embed, path=None):
    """지난 사례를 쌓는다. cases: [{"id", "text"(상품 요약), "verdict"(작업자 판정), "reason"(작업자 사유)}].

    같은 상품 번호는 새것으로 바꾼다. → 새로 임베딩한 수"""
    p = path or PATH
    rows = list(load(p))
    by_id = {r.get("id"): i for i, r in enumerate(rows) if r.get("shelf") == "case"}
    fresh = 0
    for c in cases:
        cid, text = str(c.get("id") or ""), str(c.get("text") or "").strip()
        if not cid or not text or not c.get("verdict"):
            continue
        k = _key(text)
        at = by_id.get(cid)
        if at is not None and rows[at].get("key") == k:
            rows[at].update(verdict=c["verdict"], reason=c.get("reason", ""))
            continue
        row = {"shelf": "case", "id": cid, "key": k, "title": text.split("\n", 1)[0][:80], "text": text,
               "verdict": c["verdict"], "reason": c.get("reason", ""), "vec": _vec(embed(text))}
        fresh += 1
        if at is None:
            by_id[cid] = len(rows)
            rows.append(row)
        else:
            rows[at] = row
    _write(p, rows)
    return fresh


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def search(vec, shelf, top=5, skip_id=None, path=None, floor=0.0):
    """질문 벡터와 가까운 칸 → [{"shelf", "title", "text", "score", (사례면) "verdict", "reason"}] (가까운 순).

    skip_id: 자기 자신(같은 상품 번호)의 지난 사례는 뺀다 — 답을 보고 채점하지 않게."""
    hits = []
    for r in load(path):
        if r.get("shelf") != shelf or (skip_id and str(r.get("id")) == str(skip_id)):
            continue
        s = cosine(vec, r["vec"])
        if s >= floor:
            hits.append((s, r))
    hits.sort(key=lambda x: -x[0])
    return [dict({k: v for k, v in r.items() if k not in ("vec", "key")}, score=round(s, 3)) for s, r in hits[:max(0, int(top))]]


def counts(path=None):
    rows = load(path)
    return {"guide": sum(1 for r in rows if r.get("shelf") == "guide"), "case": sum(1 for r in rows if r.get("shelf") == "case")}
