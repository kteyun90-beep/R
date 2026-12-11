"""법령 데이터베이스 (law.sqlite)

이미지 이력(db.sqlite)과 따로 둡니다. IP가 등록된 PC에서 업데이트한 law.sqlite 하나만
맥이나 다른 PC로 복사하면 같은 법령 기준으로 검사할 수 있어요.

테이블
  law_versions     받은 법령의 모든 버전 (일련번호, 시행일, 공포일, 제·개정 구분, 받은 날, 현행 여부)
  articles         버전별 조문·별표 원문과 내용 지문
  article_changes  버전 사이 조문별 추가·삭제·변경 (이전/새 원문)
  update_checks    개정 확인 실행 기록 (자동/수동, 결과, 오류)
  change_log       변경 로그 (법령 개정, 규칙 기준 변경, 오류)
  label_checks     표시사항 검사 기록 (어느 법령 버전으로 검사했는지 + 결과)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("LABEL_LAW_DB") or ROOT / "law.sqlite")   # 테스트용으로 바꿀 수 있음

SCHEMA = """
CREATE TABLE IF NOT EXISTS law_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, serial TEXT NOT NULL,
    effective TEXT, promulgated TEXT, number TEXT, revision TEXT,
    fetched_at TEXT NOT NULL, is_current INTEGER NOT NULL DEFAULT 0, segments INTEGER, raw TEXT,
    UNIQUE (key, serial)
);
CREATE TABLE IF NOT EXISTS articles (
    version_id INTEGER NOT NULL REFERENCES law_versions(id),
    seq INTEGER NOT NULL, akey TEXT NOT NULL, ref TEXT, title TEXT, text TEXT NOT NULL, hash TEXT NOT NULL,
    PRIMARY KEY (version_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_articles_akey ON articles(akey);
CREATE TABLE IF NOT EXISTS article_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL, from_version INTEGER, to_version INTEGER NOT NULL,
    akey TEXT NOT NULL, title TEXT, change TEXT NOT NULL, old_text TEXT, new_text TEXT, detected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS update_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL, trigger TEXT, result TEXT NOT NULL, error TEXT, changed TEXT, rule_changes INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL, check_id INTEGER, type TEXT NOT NULL, level TEXT, law TEXT,
    rule TEXT, rule_title TEXT, title TEXT NOT NULL, detail TEXT, before TEXT, after TEXT, trigger TEXT
);
CREATE TABLE IF NOT EXISTS product_attrs (product TEXT PRIMARY KEY, attrs TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS item_verdicts (product TEXT, version INTEGER, item_id TEXT, status TEXT, note TEXT, time TEXT,
    PRIMARY KEY (product, version, item_id));
CREATE TABLE IF NOT EXISTS check_forms (product TEXT, version INTEGER, data TEXT, updated TEXT, PRIMARY KEY (product, version));
CREATE TABLE IF NOT EXISTS label_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL, product TEXT, version INTEGER, sha256 TEXT, file TEXT, source TEXT NOT NULL,
    law_versions TEXT NOT NULL, fail INTEGER, need_check INTEGER, ok INTEGER, results TEXT, text TEXT
);
CREATE INDEX IF NOT EXISTS idx_label_checks_product ON label_checks(product, version);
"""

_con: sqlite3.Connection | None = None


def con() -> sqlite3.Connection:
    global _con
    if _con is None:
        _con = sqlite3.connect(DB_PATH, check_same_thread=False)
        _con.row_factory = sqlite3.Row
        _con.executescript(SCHEMA)
    return _con


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm(s: str) -> str:
    return re.sub(r"\s", "", s or "")


def with_akeys(segs: list[dict]) -> list[dict]:
    """조문마다 버전 안에서 겹치지 않는 키. 부칙처럼 같은 '제1조'가 또 나오면 '제1조 (2)'."""
    seen, out = {}, []
    for i, s in enumerate(segs):
        base = s.get("ref") or f"#{i + 1}"
        seen[base] = seen.get(base, 0) + 1
        out.append({**s, "akey": base if seen[base] == 1 else f"{base} ({seen[base]})"})
    return out


# ------------------------------------------------------------------ 법령 버전
def current(key: str):
    return con().execute("SELECT * FROM law_versions WHERE key=? AND is_current=1", (key,)).fetchone()


def current_all() -> dict:
    return {r["key"]: dict(r) for r in con().execute(
        "SELECT id, key, kind, name, serial, effective, promulgated, number, revision, fetched_at, segments "
        "FROM law_versions WHERE is_current=1")}


def articles(version_id: int) -> list[dict]:
    return [dict(r) for r in con().execute(
        "SELECT seq, akey, ref, title, text, hash FROM articles WHERE version_id=? ORDER BY seq", (version_id,))]


def diff_articles(old: list[dict], new: list[dict]) -> list[dict]:
    o = {a["akey"]: a for a in old}
    n = {a["akey"]: a for a in new}
    out = []
    for k, a in n.items():
        if k not in o:
            out.append({"akey": k, "title": a["title"], "change": "added", "old_text": None, "new_text": a["text"]})
        elif _norm(o[k]["text"]) != _norm(a["text"]):
            out.append({"akey": k, "title": a["title"], "change": "changed", "old_text": o[k]["text"], "new_text": a["text"]})
    for k, a in o.items():
        if k not in n:
            out.append({"akey": k, "title": a["title"], "change": "removed", "old_text": a["text"], "new_text": None})
    return out


def save_version(key: str, kind: str, name: str, meta: dict, segs: list[dict], raw: dict | None) -> dict:
    """새 버전을 저장하고 현행으로 지정. 직전 현행과의 조문 변경을 article_changes 에 기록.
    같은 일련번호를 다시 받은 경우(전체 다시 받기)는 내용만 교체하고 변경으로 치지 않음."""
    c = con()
    prev = current(key)
    segs = with_akeys(segs)
    t = now()
    same = c.execute("SELECT id FROM law_versions WHERE key=? AND serial=?", (key, meta["serial"])).fetchone()
    with c:
        if same:
            vid = same["id"]
            c.execute("DELETE FROM articles WHERE version_id=?", (vid,))
            c.execute("UPDATE law_versions SET effective=?, promulgated=?, number=?, revision=?, fetched_at=?, segments=?, raw=? "
                      "WHERE id=?", (meta["effective"], meta["promulgated"], meta["number"], meta["revision"], t,
                                     len(segs), json.dumps(raw, ensure_ascii=False) if raw else None, vid))
        else:
            vid = c.execute(
                "INSERT INTO law_versions (key, kind, name, serial, effective, promulgated, number, revision, fetched_at, segments, raw) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (key, kind, name, meta["serial"], meta["effective"], meta["promulgated"], meta["number"], meta["revision"],
                 t, len(segs), json.dumps(raw, ensure_ascii=False) if raw else None)).lastrowid
        c.executemany("INSERT INTO articles VALUES (?,?,?,?,?,?,?)",
                      [(vid, i, s["akey"], s.get("ref"), s.get("title"), s["text"],
                        hashlib.sha1(s["text"].encode("utf-8")).hexdigest()[:12]) for i, s in enumerate(segs)])
        c.execute("UPDATE law_versions SET is_current = (id = ?) WHERE key=?", (vid, key))
        changes = []
        if prev and prev["id"] != vid:
            changes = diff_articles(articles(prev["id"]), articles(vid))
            c.executemany("INSERT INTO article_changes (key, from_version, to_version, akey, title, change, old_text, new_text, detected_at) "
                          "VALUES (?,?,?,?,?,?,?,?,?)",
                          [(key, prev["id"], vid, x["akey"], x["title"], x["change"], x["old_text"], x["new_text"], t) for x in changes])
    return {"version_id": vid, "prev": dict(prev) if prev else None, "same_serial": bool(same) and prev is not None and prev["id"] == vid,
            "first": prev is None, "changes": changes}


# ------------------------------------------------------------------ 로그·기록
def start_check(trigger: str) -> int:
    with con() as c:
        return c.execute("INSERT INTO update_checks (time, trigger, result) VALUES (?,?,?)",
                         (now(), trigger, "running")).lastrowid


def finish_check(check_id: int, result: str, error: str | None = None, changed=None, rule_changes: int = 0):
    with con() as c:
        c.execute("UPDATE update_checks SET result=?, error=?, changed=?, rule_changes=? WHERE id=?",
                  (result, error, json.dumps(changed or [], ensure_ascii=False), rule_changes, check_id))


def last_check() -> dict:
    r = con().execute("SELECT * FROM update_checks WHERE result!='running' ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return {}
    d = dict(r)
    d["changed"] = json.loads(d["changed"] or "[]")
    return d


def add_log(entries: list[dict], check_id: int | None = None):
    cols = ("time", "type", "level", "law", "rule", "rule_title", "title", "detail", "before", "after", "trigger")
    with con() as c:
        c.executemany(f"INSERT INTO change_log (check_id, {', '.join(cols)}) VALUES (?{', ?' * len(cols)})",
                      [(check_id, *[e.get(k) if not isinstance(e.get(k), (dict, list)) else json.dumps(e.get(k), ensure_ascii=False)
                                    for k in cols]) for e in entries])


def read_log(limit: int = 300, rule_only: bool = False) -> list[dict]:
    q = "SELECT * FROM change_log" + (" WHERE type='rule'" if rule_only else "") + " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in con().execute(q, (limit,))]


def record_label_check(res: dict, meta: dict, source: str) -> int:
    lv = [{"key": k, "version_id": m["id"], "serial": m["serial"], "effective": m["effective"], "name": m["name"]}
          for k, m in current_all().items()]
    cnt = res["counts"]
    with con() as c:
        return c.execute(
            "INSERT INTO label_checks (time, product, version, sha256, file, source, law_versions, fail, need_check, ok, results, text) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (now(), meta.get("product"), meta.get("version"), meta.get("sha256"), meta.get("file"), source,
             json.dumps(lv, ensure_ascii=False), cnt["fail"], cnt["check"], cnt["ok"],
             json.dumps([{k: r[k] for k in ("id", "title", "status", "detail")} for r in res["results"]], ensure_ascii=False),
             "\n".join(res["lines"]))).lastrowid


# ------------------------------------------------------------------ 점검표: 제품 특성 · 사람 확인 결과 · 머리글
def get_attrs(product: str) -> list | None:
    """제품 특성. 한 번도 지정하지 않았으면 None (지정했는데 해당 사항이 없으면 [])."""
    r = con().execute("SELECT attrs FROM product_attrs WHERE product=?", (product,)).fetchone()
    return json.loads(r["attrs"]) if r else None


def set_attrs(product: str, attrs: list):
    with con() as c:
        c.execute("INSERT INTO product_attrs (product, attrs, updated) VALUES (?,?,?) "
                  "ON CONFLICT(product) DO UPDATE SET attrs=excluded.attrs, updated=excluded.updated",
                  (product, json.dumps(sorted(set(attrs)), ensure_ascii=False), now()))


def verdicts(product: str, version: int) -> dict:
    rows = con().execute("SELECT item_id, status, note, time FROM item_verdicts WHERE product=? AND version=?", (product, version))
    return {r["item_id"]: {"status": r["status"], "note": r["note"] or "", "time": r["time"]} for r in rows}


def set_verdict(product: str, version: int, item_id: str, status: str | None, note: str = ""):
    with con() as c:
        if not status and not note:
            c.execute("DELETE FROM item_verdicts WHERE product=? AND version=? AND item_id=?", (product, version, item_id))
        else:
            c.execute("INSERT INTO item_verdicts (product, version, item_id, status, note, time) VALUES (?,?,?,?,?,?) "
                      "ON CONFLICT(product, version, item_id) DO UPDATE SET status=excluded.status, note=excluded.note, time=excluded.time",
                      (product, version, item_id, status, note, now()))


def get_form(product: str, version: int) -> dict:
    r = con().execute("SELECT data FROM check_forms WHERE product=? AND version=?", (product, version)).fetchone()
    return json.loads(r["data"]) if r else {}


def set_form(product: str, version: int, data: dict):
    with con() as c:
        c.execute("INSERT INTO check_forms (product, version, data, updated) VALUES (?,?,?,?) "
                  "ON CONFLICT(product, version) DO UPDATE SET data=excluded.data, updated=excluded.updated",
                  (product, version, json.dumps(data, ensure_ascii=False), now()))


def label_checks(product: str | None = None, limit: int = 200) -> list[dict]:
    q = "SELECT id, time, product, version, file, source, law_versions, fail, need_check, ok FROM label_checks"
    args = []
    if product:
        q += " WHERE product=?"
        args.append(product)
    rows = [dict(r) for r in con().execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit))]
    for r in rows:
        r["law_versions"] = json.loads(r["law_versions"])
    return rows


def label_check_detail(check_id: int) -> dict | None:
    r = con().execute("SELECT * FROM label_checks WHERE id=?", (check_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["law_versions"] = json.loads(d["law_versions"])
    d["results"] = json.loads(d["results"] or "[]")
    return d


def rechecks_needed() -> list[dict]:
    """상품·버전별 마지막 검사가 지금 현행이 아닌 법령 버전으로 이뤄진 것 (재검사 필요)."""
    cur = {m["key"]: m for m in current_all().values()}
    rows = con().execute(
        "SELECT * FROM label_checks WHERE id IN (SELECT MAX(id) FROM label_checks WHERE product IS NOT NULL "
        "GROUP BY product, version) ORDER BY product, version").fetchall()
    out = []
    for r in rows:
        used = {x["key"]: x for x in json.loads(r["law_versions"])}
        stale = [cur[k]["name"] for k in cur if k not in used or used[k]["version_id"] != cur[k]["id"]]
        if stale:
            out.append({"product": r["product"], "version": r["version"], "last_check": r["time"], "check_id": r["id"],
                        "fail": r["fail"], "stale_laws": stale})
    return out


# ------------------------------------------------------------------ 이력 조회 (화면용)
def timeline() -> list[dict]:
    rows = con().execute(
        "SELECT v.id, v.key, v.name, v.serial, v.effective, v.promulgated, v.revision, v.fetched_at, v.is_current, v.segments, "
        "(SELECT COUNT(*) FROM article_changes c WHERE c.to_version=v.id AND c.change='changed') AS n_changed, "
        "(SELECT COUNT(*) FROM article_changes c WHERE c.to_version=v.id AND c.change='added') AS n_added, "
        "(SELECT COUNT(*) FROM article_changes c WHERE c.to_version=v.id AND c.change='removed') AS n_removed "
        "FROM law_versions v ORDER BY v.key, v.id DESC").fetchall()
    return [dict(r) for r in rows]


def version_articles(version_id: int) -> list[dict]:
    return [{"akey": a["akey"], "title": a["title"], "len": len(a["text"])} for a in articles(version_id)]


def compare(a_id: int, b_id: int) -> dict:
    va = con().execute("SELECT id, key, name, effective, serial FROM law_versions WHERE id=?", (a_id,)).fetchone()
    vb = con().execute("SELECT id, key, name, effective, serial FROM law_versions WHERE id=?", (b_id,)).fetchone()
    if not va or not vb or va["key"] != vb["key"]:
        raise ValueError("같은 법령의 두 버전을 골라 주세요")
    return {"from": dict(va), "to": dict(vb), "changes": diff_articles(articles(a_id), articles(b_id))}


def article_history(key: str, akey: str) -> list[dict]:
    rows = con().execute(
        "SELECT v.id, v.effective, v.serial, v.revision, v.fetched_at, v.is_current, a.title, a.text, a.hash "
        "FROM law_versions v LEFT JOIN articles a ON a.version_id=v.id AND a.akey=? "
        "WHERE v.key=? ORDER BY v.id", (akey, key)).fetchall()
    out, prev = [], None
    for r in rows:
        d = dict(r)
        d["status"] = ("없음" if d["text"] is None else "신설" if prev is None or prev["text"] is None
                       else "변경" if prev["hash"] != d["hash"] else "그대로")
        out.append(d)
        prev = d
    return out


# ------------------------------------------------------------------ 예전 JSON 캐시 옮기기
def migrate_json(cache_dir: Path) -> int:
    """law_cache/*.json (예전 방식) 이 있고 DB 가 비어 있으면 한 번 옮김."""
    if not cache_dir.exists() or con().execute("SELECT COUNT(*) FROM law_versions").fetchone()[0]:
        return 0
    n = 0
    hist = sorted((cache_dir / "history").glob("*.json")) if (cache_dir / "history").exists() else []
    for f in [h for h in hist if not h.name.endswith(".raw.json")] + sorted(cache_dir.glob("*.json")):
        if f.name.endswith(".raw.json") or f.name in ("changelog.json", "state.json"):
            continue
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            m = doc["meta"]
        except (OSError, ValueError, KeyError):
            continue
        save_version(m["key"], m.get("kind", ""), m["name"],
                     {k: m.get(k, "") for k in ("serial", "effective", "promulgated", "number", "revision")},
                     doc["segments"], None)
        n += 1
    log = cache_dir / "changelog.json"
    if log.exists():
        try:
            add_log(json.loads(log.read_text(encoding="utf-8")))
        except ValueError:
            pass
    return n
