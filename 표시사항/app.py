"""표시사항 버전 관리 화면 (로컬 웹 화면)

실행:  python app.py   → 브라우저가 자동으로 열립니다.
이 컴퓨터에서만 접속됩니다 (127.0.0.1). 창을 닫아도 서버는 터미널을 닫을 때까지 켜져 있습니다.
"""
from __future__ import annotations

import json
import mimetypes
import sys
import tempfile
import threading
import traceback
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from PIL import Image

import labelcheck as ck
import lawcache as lc
import lawdb
import aifix
import checklist as cl
import labelver as lv
import ocr_engine

UI_FILE = lv.ROOT / "ui.html"
THUMBS = lv.ROOT / "cache" / "thumbs"
BAD_CHARS = set('/\\:*?"<>|')
LOCK = threading.Lock()


def product_ok(pid: str) -> bool:
    return bool(pid) and pid.strip() == pid and not (set(pid) & BAD_CHARS) and pid not in (".", "..")


def thumb(sha: str) -> Path | None:
    con = lv.db()
    row = con.execute("SELECT ext FROM images WHERE sha256=?", (sha,)).fetchone()
    if not row:
        return None
    out = THUMBS / f"{sha}.jpg"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        im = lv.load_rgb(lv.store_path(sha, row["ext"]))
        im.thumbnail((480, 480), Image.LANCZOS)
        im.save(out, "JPEG", quality=85)
    return out


# ------------------------------------------------------------------ API
def api_products(q):
    con = lv.db()
    rows = con.execute(
        "SELECT v.product, v.version, v.added_at, v.sha256, v.note FROM versions v "
        "JOIN (SELECT product, MAX(version) mv FROM versions GROUP BY product) m "
        "ON v.product=m.product AND v.version=m.mv ORDER BY v.added_at DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def api_product(q):
    pid = q.get("id", [""])[0]
    con = lv.db()
    rows = con.execute(
        "SELECT v.*, i.width, i.height FROM versions v JOIN images i USING(sha256) "
        "WHERE product=? ORDER BY version DESC", (pid,)).fetchall()
    versions = [dict(r) for r in rows]
    for v in versions:
        rep = lv.REPORTS / pid / f"v{v['version'] - 1}_to_v{v['version']}" / "report.html"
        v["report"] = rep.relative_to(lv.REPORTS).as_posix() if rep.exists() else None
    return {"product": pid, "versions": versions}


def api_upload(q, body: bytes):
    pid = q.get("product", [""])[0].strip()
    name = Path(q.get("name", ["image.png"])[0]).name
    note = q.get("note", [""])[0].strip() or None
    force = q.get("force", ["0"])[0] == "1"
    if not product_ok(pid):
        raise ValueError('상품ID가 비었거나 쓸 수 없는 글자가 있어요 ( / \\ : * ? " < > | )')
    if Path(name).suffix.lower() not in lv.IMAGE_EXTS:
        raise ValueError(f"지원하지 않는 형식이에요: {name}  (가능: {', '.join(sorted(lv.IMAGE_EXTS))})")
    if not body:
        raise ValueError("파일이 비어 있어요")
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / name
        path.write_bytes(body)
        return lv.add_image_detail(lv.db(), path, pid, note, force)


def api_diff(q):
    pid = q.get("product", [""])[0]
    a, b = int(q["from"][0]), int(q["to"][0])
    con = lv.db()
    old_row, new_row = lv.get_version(con, pid, a), lv.get_version(con, pid, b)
    if not old_row or not new_row:
        raise ValueError("버전을 찾을 수 없어요")
    regions, report, dist = lv.compare(con, pid, old_row, new_row)
    return {"regions": regions, "report": report.relative_to(lv.REPORTS).as_posix(), "phash_distance": dist}


def api_ingest(q):
    return lv.ingest_inbox(lv.db())


def api_open_folder(q):
    """inbox 폴더를 탐색기/Finder 로 열기"""
    import os
    import subprocess
    lv.INBOX.mkdir(exist_ok=True)
    if sys.platform == "win32":
        os.startfile(lv.INBOX)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(lv.INBOX)])
    else:
        subprocess.Popen(["xdg-open", str(lv.INBOX)])
    return {"ok": True}


# ------------------------------------------------------------------ 표시사항 검사
def api_law_status(q):
    st = lc.status()
    cfg = lc.load_config()
    return {"oc_set": bool(lc.get_oc()), "oc_saved": bool(lc.saved_oc()), "auto_check": cfg.get("auto_check", True),
            "state": lawdb.last_check(), "checking": AUTO["running"], "rechecks": len(lawdb.rechecks_needed()),
            "sources": [{"key": k, "kind": kind, "name": n, "cached": st.get(k), "core": k in lc.CORE,
                         "skipped": lc.SKIPPED.get(k)} for k, kind, n in lc.SOURCES]}


def api_law_log(q):
    return lawdb.read_log(300, q.get("rule", ["0"])[0] == "1")


def api_law_oc(q, body: bytes):
    """OC 는 화면에서 직접 입력한 값만 저장"""
    data = json.loads(body or b"{}")
    oc = str(data.get("oc", "")).strip()
    if not oc:
        raise ValueError("OC 값을 입력해 주세요")
    if len(oc) > 100 or any(c.isspace() for c in oc):
        raise ValueError("OC 값 형식이 올바르지 않아요")
    if data.get("remember"):
        lc.save_config(law_oc=oc)
        lc.set_session_oc("")
    else:                       # 파일에 쓰지 않음. 툴을 끄면 사라짐
        lc.set_session_oc(oc)
    return {"ok": True, "saved": bool(data.get("remember"))}


def api_law_oc_clear(q):
    lc.save_config(law_oc="")
    lc.set_session_oc("")
    return {"ok": True}


def api_law_auto(q):
    lc.save_config(auto_check=q.get("on", ["1"])[0] == "1")
    return {"ok": True}


def api_law_update(q):
    try:
        return ck.update_laws(force=q.get("force", ["0"])[0] == "1", trigger="수동")
    except lc.LawApiError as ex:
        raise ValueError(str(ex))


# ---------- 자동 확인: 툴을 켤 때, 그 뒤로는 켜져 있는 동안 하루 1번
AUTO = {"running": False}
AUTO_INTERVAL_H = 24


def _auto_due() -> bool:
    cfg = lc.load_config()
    if not cfg.get("auto_check", True) or not lc.get_oc():
        return False
    last = (lawdb.last_check() or {}).get("time")
    if not last:
        return True
    try:
        return (datetime.now() - datetime.fromisoformat(last)).total_seconds() >= AUTO_INTERVAL_H * 3600
    except ValueError:
        return True


def auto_loop():
    import time
    while True:
        if _auto_due():
            AUTO["running"] = True
            try:
                with LOCK:
                    r = ck.update_laws(trigger="자동")
                if r["changed"]:
                    print(f"[법령 업데이트] {', '.join(r['changed'])} · 규칙 기준 변경 {r['rule_changes']}건")
            except Exception as ex:  # 맥 등 IP 미등록 PC 에서는 실패가 정상 — 상태에만 기록
                print(f"[법령 자동 확인 실패] {ex}")
            finally:
                AUTO["running"] = False
        time.sleep(600)


def _checklist(lines, res, meta, attrs=None):
    """업무 매뉴얼 점검표 순서로 검사. 제품이면 저장된 제품 특성·사람 확인 결과·머리글을 함께 씀."""
    pid, ver = meta.get("product"), meta.get("version")
    if attrs is None and pid:
        attrs = lawdb.get_attrs(pid)
    out = cl.run(lines, res, "food", attrs, lawdb.verdicts(pid, ver) if pid else None)
    out["form"] = lawdb.get_form(pid, ver) if pid else {}
    return out


def _check_lines(lines, meta=None, source="version", attrs=None):
    """검사하고 law.sqlite 에 검사 기록을 남김 (어느 법령 버전으로 검사했는지 포함)."""
    res = ck.check(lines)
    res["checklist"] = _checklist(lines, res, meta or {}, attrs)
    res["meta"] = meta or {}
    res["check_id"] = lawdb.record_label_check(res, res["meta"], source)
    return res


def _vocab():
    """두 OCR 결과를 합칠 때 쓰는 낱말에 알레르기 유발물질 이름을 더함."""
    try:
        ocr_engine.add_vocab(list(ck.FALLBACK_ALLERGENS) + list(ck.SYNONYMS))
    except Exception:
        pass


_vocab()


def _ocr_info(lines, ai=None):
    """두 OCR이 다르게 읽은 곳과 AI 보정 결과 (화면 표시용)."""
    sec = ocr_engine.get_second()
    return {"engines": [e.name for e in (ocr_engine.get_engine(), sec) if e], "second_error": ocr_engine.second_error(),
            "diffs": [{k: d[k] for k in ("context", "a", "b", "pick", "by", "ai")} for d in ocr_engine.diffs(lines)],
            "ai": ai, "ai_ready": aifix.status()["ready"]}


def _ai_fix(im, lines):
    """AI 보정이 켜져 있으면 엇갈린 곳을 판정. 실패해도 검사는 계속함."""
    if not aifix.status()["ready"] or not ocr_engine.diffs(lines):
        return None
    return aifix.apply(im, lines)


def api_check_version(q):
    pid = q.get("product", [""])[0]
    con = lv.db()
    ver = q.get("version", [""])[0]
    row = lv.get_version(con, pid, int(ver)) if ver else lv.latest_version(con, pid)
    if not row:
        raise ValueError("상품/버전을 찾을 수 없어요")
    lines = lv.ocr_lines(con, row)
    if lines is None:
        raise ValueError(ocr_engine.engine_error() or "OCR을 쓸 수 없어요")
    ai = None
    st = aifix.status()
    if st["ready"] and ocr_engine.diffs(lines):         # AI 판정 결과도 캐싱 (같은 이미지·같은 모델이면 다시 묻지 않음)
        key = f'{ocr_engine.engines_key()}+ai:{st["provider"]}/{st["model"]}'
        hit = con.execute("SELECT lines FROM ocr_cache WHERE sha256=? AND engine=?", (row["sha256"], key)).fetchone()
        if hit:
            saved = json.loads(hit["lines"])
            lines, ai = saved["lines"], saved["ai"]
        else:
            ai = _ai_fix(lv.load_rgb(lv.store_path(row["sha256"], row["ext"])), lines)
            if ai and not ai["error"]:
                con.execute("INSERT OR REPLACE INTO ocr_cache VALUES (?,?,?)",
                            (row["sha256"], key, json.dumps({"lines": lines, "ai": ai}, ensure_ascii=False)))
                con.commit()
    res = _check_lines(ck.rows_from_ocr(lines), {"product": pid, "version": row["version"], "sha256": row["sha256"]})
    res["ocr"] = _ocr_info(lines, ai)
    return res


def api_check_upload(q, body: bytes):
    name = Path(q.get("name", ["image.png"])[0]).name
    if Path(name).suffix.lower() not in lv.IMAGE_EXTS:
        raise ValueError(f"지원하지 않는 형식이에요: {name}")
    eng = ocr_engine.get_engine()
    if eng is None:
        raise ValueError(ocr_engine.engine_error() or "OCR을 쓸 수 없어요")
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / name
        path.write_bytes(body)
        im = lv.load_rgb(path)
        lines = ocr_engine.read_page(eng, im)
        ai = _ai_fix(im, lines)
    res = _check_lines(ck.rows_from_ocr(lines), {"file": name}, "upload")
    res["ocr"] = _ocr_info(lines, ai)
    return res


def api_law_derived(q):
    """검사 규칙이 지금 법령 DB에서 읽어 쓰는 기준값 (사람이 확인하는 화면용)."""
    import lawdata
    return {"items": lawdata.derive(), "laws": lc.status()}


def api_ai_status(q):
    return aifix.status()


def api_ai_config(q, body: bytes):
    """AI 보정 설정. API 키는 화면에서 입력한 값을 메모리에만 둠 (파일에 쓰지 않음)."""
    d = json.loads(body or b"{}")
    aifix.configure(str(d.get("provider") or ""), str(d.get("model") or ""), d.get("key"))
    return aifix.status()


def api_ai_models(q, body: bytes):
    d = json.loads(body or b"{}")
    try:
        return {"models": aifix.list_models(str(d.get("provider") or ""), d.get("key"))}
    except aifix.AiError as ex:
        raise ValueError(str(ex))


def api_check_text(q, body: bytes):
    data = json.loads(body or b"{}")
    meta = {k: v for k, v in (data.get("meta") or {}).items() if k in ("product", "version", "sha256", "file")}
    attrs = data.get("attrs")
    if attrs is not None:
        attrs = [a for a in attrs if a in cl.ATTR_LABEL]
        if meta.get("product"):
            lawdb.set_attrs(meta["product"], attrs)
    return _check_lines(str(data.get("text", "")).splitlines(), meta, "text", attrs)


def api_checklist_verdict(q, body: bytes):
    d = json.loads(body or b"{}")
    status = d.get("status") or None
    if status and status not in ("ok", "fail", "na"):
        raise ValueError("판정 값이 올바르지 않아요")
    lawdb.set_verdict(str(d["product"]), int(d["version"]), str(d["item_id"]), status, str(d.get("note") or "")[:500])
    return {"ok": True}


def api_checklist_form(q, body: bytes):
    d = json.loads(body or b"{}")
    data = {k: str((d.get("data") or {}).get(k) or "")[:1000] for k in ("checker", "date", "kind", "request")}
    lawdb.set_form(str(d["product"]), int(d["version"]), data)
    return {"ok": True}


def checklist_csv(q) -> tuple[bytes, str]:
    """마지막 검사에 쓴 글자로 점검표를 다시 만들어 CSV 로."""
    pid, ver = q["product"][0], int(q["version"][0])
    last = next((c for c in lawdb.label_checks(pid) if c["version"] == ver), None)
    if not last:
        raise ValueError("이 버전은 아직 검사한 적이 없어요. 먼저 검사해 주세요.")
    lines = (lawdb.label_check_detail(last["id"])["text"] or "").splitlines()
    res = ck.check(lines)
    meta = {"product": pid, "version": ver}
    out = _checklist(lines, res, meta)
    return cl.to_csv(out, meta, out["form"], res["applied_basis"]), f"점검표_{pid}_v{ver}.csv"


# ------------------------------------------------------------------ 법령 이력 (law.sqlite)
def api_law_timeline(q):
    return lawdb.timeline()


def api_law_articles(q):
    return lawdb.version_articles(int(q["version"][0]))


def api_law_compare(q):
    return lawdb.compare(int(q["a"][0]), int(q["b"][0]))


def api_law_article(q):
    return lawdb.article_history(q["key"][0], q["akey"][0])


def api_law_checks(q):
    return lawdb.label_checks(q.get("product", [None])[0])


def api_law_check(q):
    d = lawdb.label_check_detail(int(q["id"][0]))
    if not d:
        raise ValueError("검사 기록을 찾을 수 없어요")
    return d


def api_law_rechecks(q):
    return lawdb.rechecks_needed()


def api_law_recheck_all(q):
    """옛 법령 기준으로 검사했던 상품을 현행 법령으로 다시 검사.
    마지막 검사에 쓴 글자(사람이 고친 글자 포함)를 그대로 써서 다시 검사해요."""
    out = []
    for r in lawdb.rechecks_needed():
        prev = lawdb.label_check_detail(r["check_id"])
        res = ck.check((prev["text"] or "").splitlines())
        meta = {"product": prev["product"], "version": prev["version"], "sha256": prev["sha256"]}
        new_id = lawdb.record_label_check(res, meta, "recheck")
        before = {x["id"]: x["status"] for x in prev["results"]}
        changed = [{"title": x["title"], "before": ck.STATUS.get(before.get(x["id"]), "없음"), "after": x["status_label"]}
                   for x in res["results"] if before.get(x["id"]) != x["status"]]
        out.append({"product": prev["product"], "version": prev["version"], "check_id": new_id,
                    "fail_before": prev["fail"], "fail_after": res["counts"]["fail"], "changed": changed})
    return out


GET_API = {"/api/ai/status": api_ai_status, "/api/law/derived": api_law_derived, "/api/products": api_products, "/api/product": api_product, "/api/law/status": api_law_status,
           "/api/law/log": api_law_log, "/api/law/timeline": api_law_timeline, "/api/law/articles": api_law_articles,
           "/api/law/compare": api_law_compare, "/api/law/article": api_law_article, "/api/law/checks": api_law_checks,
           "/api/law/check": api_law_check, "/api/law/rechecks": api_law_rechecks}
POST_API = {"/api/diff": api_diff, "/api/ingest": api_ingest, "/api/open-inbox": api_open_folder,
            "/api/law/update": api_law_update, "/api/law/oc-clear": api_law_oc_clear, "/api/law/auto": api_law_auto,
            "/api/check/version": api_check_version, "/api/law/recheck-all": api_law_recheck_all}
POST_BODY_API = {"/api/upload": None, "/api/law/oc": api_law_oc, "/api/ai/config": api_ai_config, "/api/ai/models": api_ai_models, "/api/checklist/verdict": api_checklist_verdict,
                 "/api/checklist/form": api_checklist_form, "/api/check/upload": api_check_upload,
                 "/api/check/text": api_check_text}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 터미널 조용히

    def _send(self, code, data: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _file(self, path: Path):
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        self._send(200, path.read_bytes(), ctype)

    def _run(self, fn, *args):
        try:
            with LOCK:
                self._json(fn(*args))
        except (ValueError, KeyError) as ex:
            self._json({"error": str(ex)}, 400)
        except Exception as ex:
            traceback.print_exc()
            self._json({"error": f"오류: {ex}"}, 500)

    def do_GET(self):
        u = urlparse(self.path)
        path, q = unquote(u.path), parse_qs(u.query)
        if path == "/api/ping":   # ui.html 을 파일로 열었을 때 서버를 찾는 용도 (내용 없음)
            data = b'{"app": "label-tool"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if path in ("/", "/index.html"):
            return self._file(UI_FILE)
        if path in GET_API:
            return self._run(GET_API[path], q)
        if path == "/api/checklist/export":
            try:
                data, name = checklist_csv(q)
            except Exception as ex:
                return self._send(400, str(ex).encode("utf-8"), "text/plain; charset=utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if path.startswith("/thumb/"):
            t = thumb(path[len("/thumb/"):])
            return self._file(t) if t else self._send(404, b"not found", "text/plain")
        if path.startswith("/reports/"):
            f = (lv.REPORTS / path[len("/reports/"):]).resolve()
            if lv.REPORTS.resolve() in f.parents and f.is_file():
                return self._file(f)
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        u = urlparse(self.path)
        path, q = unquote(u.path), parse_qs(u.query)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if path == "/api/upload":
            return self._run(api_upload, q, body)
        if path in POST_BODY_API:
            return self._run(POST_BODY_API[path], q, body)
        if path in POST_API:
            return self._run(POST_API[path], q)
        self._send(404, b"not found", "text/plain")


class ToolServer(HTTPServer):
    """Windows 에서 같은 포트에 서버가 두 개 뜨지 않도록 포트를 독점."""
    allow_reuse_address = False

    def server_bind(self):
        import socket
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def find_running() -> str | None:
    import urllib.request
    for port in range(8765, 8785):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.4) as r:
                if json.loads(r.read()).get("app") == "label-tool":
                    return f"http://127.0.0.1:{port}/"
        except Exception:
            continue
    return None


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    lv.db().close()
    moved = lawdb.migrate_json(lc.OLD_JSON_CACHE)
    if moved:
        print(f"예전 법령 캐시 {moved}개를 law.sqlite 로 옮겼어요.")
    running = find_running()
    if running and "--no-browser" not in sys.argv:
        print(f"표시사항 툴이 이미 켜져 있어요: {running}")
        print("화면만 다시 열어요. (툴을 업데이트한 뒤라면 기존 검은 창을 닫고 다시 실행하세요)")
        webbrowser.open(running)
        return
    for port in range(8765, 8785):
        try:
            srv = ToolServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    else:
        sys.exit("사용할 수 있는 포트가 없어요 (8765~8784)")
    url = f"http://127.0.0.1:{port}/"
    print(f"표시사항 툴 실행 중: {url}")
    print("끝내려면 이 창을 닫거나 Ctrl+C 를 누르세요.")
    threading.Thread(target=auto_loop, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
