"""일괄 검수 화면에 보일 표: 상품이 하나 끝날 때마다 한 줄씩 (수정 184).

끝난 상품마다 작업자 · 기존 판정 · 신규 판정 · 일치 여부 · 확신 · 근거를 한 줄로 만들고,
지금까지의 일치율(사람-신규, 사람-기존)과 AI 비용을 같이 내준다. 다 끝나기 전에도 볼 수 있다.

쓰는 법 (일괄을 돌리는 쪽에서):
    board = Board(total=len(ids), workers=workers)      # workers: {id: {"verdict", "reason", "내 판단"}} 없으면 생략
    for pid in ids:
        ...판정...
        board.add(pid, result, product)                  # 실패했으면 board.fail(pid, name, "까닭")
        status["view"] = board.state()                   # 화면이 주기적으로 가져가는 곳에 넣는다
    status["view"] = board.state(running=False)
화면은 batch_view.js의 <ob-batch>에 이 값을 그대로 넘긴다: element.state = status.view

일치율을 세는 법은 엑셀 요약과 같다 (report.scored): 작업자 판정이 있고 '내 판단'을 적지 않은 상품만 센다.
"""
from __future__ import annotations

import os

from . import cost_book as cb
from . import explain as ex
from . import forest as fr
from . import report as rp

VIEW_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "batch_view.js")
KO = dict(ex.VERDICT_KO, NA="해당 없음")
SKIP = "뺌"   # '내 판단'을 적어 일치율에서 뺀 상품의 일치 칸


def view_js() -> str:
    """일괄 화면에 넣을 자바스크립트 (batch_view.js 내용). 화면 HTML의 <script> 안에 그대로 넣으면 된다."""
    with open(VIEW_PATH, encoding="utf-8") as f:
        return f.read()


def _why(x, cut=300, quotes=False):
    """판정 이유 묶음 → 화면 한 칸에 들어갈 글. 걸린 유형을 줄이지 않고 모두 적는다 (수정 211: '그 밖에 N개 유형'으로 줄이지 않음).
    걸린 것이 없으면 통과한 이유, 그것도 없으면 '해당하지 않음'."""
    items = (x or {}).get("items") or (x or {}).get("passed") or []

    def near(i):   # 근거 구절과 그것이 있는 곳 (수정 223): 이유에 이미 적힌 구절은 되풀이하지 않는다
        if not quotes:
            return ""
        reason = str(i.get("reason", ""))
        qs = [q for q in i.get("quotes") or [] if str(q.get("q") or "").strip() and str(q.get("q")).strip()[:20] not in reason][:2]
        return "".join(f" [근거: {str(q.get('where') or '').strip()} '{str(q['q']).strip()[:80]}']" for q in qs)
    out = [f"{i.get('type', '')}: {str(i.get('reason', '')).strip()}"[:cut] + near(i) for i in items]
    return " / ".join(out) or "검수유형에 해당하지 않음"


def _match(worker, verdict, mine):
    if not (worker and verdict):
        return ""
    return SKIP if mine else ("O" if worker == verdict else "X")


def row_of(pid, result, product=None, worker=None, no=0) -> dict:
    """끝난 상품 하나 → 표의 한 줄 (글자와 숫자만. 그대로 화면에 보낼 수 있다)."""
    worker = {"verdict": worker} if isinstance(worker, str) else worker   # 'APPROVE' 같은 글자만 와도 된다
    r = rp.build_rows({str(pid): result}, {str(pid): product or {}}, {str(pid): worker} if worker else {})[1][0]
    f = r.get("_forest") or {}
    old, new, w, mine = r.get("새엔진", ""), f.get("final", ""), r.get("작업자", ""), r.get("내 판단", "")
    return {"no": no, "id": str(pid), "name": r.get("상품명", ""),
            "worker": w, "worker_ko": KO.get(w, w), "worker_reason": str(r.get("작업자 사유") or ""), "mine": mine,
            "old": old, "old_ko": KO.get(old, old), "old_match": _match(w, old, mine), "old_why": _why(r.get("_explain")),
            "has_new": bool(f), "new": new, "new_ko": KO.get(new, new), "new_match": _match(w, new, mine),
            "new_why": _why(fr.to_explain(f), quotes=True) if new else ("판정하지 못함: " + str(f.get("error") or "까닭 모름") if f else ""),
            "conf": "" if f.get("confidence") is None else f"{f['confidence']:.2f}", "route": f.get("route", ""),
            "human": bool(f.get("need_human")), "missing": str(r.get("못 읽은 자료") or ""), "error": ""}


def rate(rows, key):
    """일치율 [일치 건수, 센 건수]. '내 판단'으로 뺀 것과 판정이 없는 것은 세지 않는다."""
    seen = [r[key] for r in rows if r.get(key) in ("O", "X")]
    return [seen.count("O"), len(seen)]


class Board:
    """일괄 한 번의 진행판. 끝난 순서대로 줄이 쌓인다."""

    def __init__(self, total=0, workers=None):
        self.total, self.workers, self.rows = int(total or 0), workers or {}, []
        self.results, self.products = {}, {}     # 도는 중에도 엑셀을 내려받을 수 있게 끝난 것을 쥐고 있는다 (수정 211)

    def write_excel(self, path):
        """지금까지 끝난 상품만으로 결과 엑셀을 만든다. 일괄이 도는 중에도 부를 수 있다 (끝난 뒤의 엑셀과 같은 모양).
        끝난 상품이 하나도 없으면 ValueError. 쓴 파일 목록을 돌려준다 (같은 이름의 .csv와 .xlsx)."""
        from . import report
        results, products = dict(self.results), dict(self.products)   # 복사본: 쓰는 동안 새 줄이 쌓여도 섞이지 않게
        if not results:
            raise ValueError("아직 끝난 상품이 없습니다")
        return report.write_results(path, results, products, self.workers)

    def add(self, pid, result, product=None) -> dict:
        self.results[str(pid)] = result
        if product is not None:
            self.products[str(pid)] = product
        row = row_of(pid, result, product, self.workers.get(str(pid)) or self.workers.get(pid), len(self.rows) + 1)
        self.rows.append(row)
        return row

    def fail(self, pid, name="", why="") -> dict:
        w = self.workers.get(str(pid)) or {}
        w = {"verdict": w} if isinstance(w, str) else w
        wv = str(w.get("verdict") or "").upper()
        row = {"no": len(self.rows) + 1, "id": str(pid), "name": name or "", "worker": wv, "worker_ko": KO.get(wv, wv),
               "worker_reason": str(w.get("reason") or ""), "mine": str(w.get("내 판단") or w.get("mine") or ""),
               "old": "", "old_ko": "", "old_match": "", "old_why": "", "has_new": False, "new": "", "new_ko": "", "new_match": "", "new_why": "",
               "conf": "", "route": "", "human": False, "missing": "", "error": str(why or "판정하지 못함")}
        self.rows.append(row)
        return row

    def state(self, running=True, phase="") -> dict:
        """화면에 보낼 지금 상태. phase: 줄이 쌓이기 전 단계 이름 (예: '상품 파악 중 0/100')."""
        rows = self.rows
        cost = None
        try:
            s = cb.summary_now()
            if s and s.get("text"):
                cost = {"run": s["text"].get("run", ""), "per_item": s["text"].get("per_item", ""), "today": s["text"].get("today", ""), "month": s["text"].get("month", "")}
        except Exception:
            cost = None
        return {"running": bool(running), "phase": str(phase or ""), "done": len(rows), "total": max(self.total, len(rows)),
                "has_worker": any(r["worker"] for r in rows), "has_new": any(r["has_new"] for r in rows),
                "rate_new": rate(rows, "new_match"), "rate_old": rate(rows, "old_match"),
                "held": sum(1 for r in rows if r["worker"] and r["mine"]), "errors": sum(1 for r in rows if r["error"]),
                "humans": sum(1 for r in rows if r["human"]), "cost": cost, "rows": list(rows)}   # 복사본: 나중에 쌓인 줄이 섞이지 않게
