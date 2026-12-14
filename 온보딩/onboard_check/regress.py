"""정답 세트: 지난 실행 결과를 기준으로 저장해 두고, 규칙을 고친 뒤의 결과와 비교한다.

규칙을 하나 고치면 다른 상품의 판정이 바뀔 수 있다. 결과표를 눈으로 다시 보는 대신
  1) 작업자 판정과의 일치율이 올랐는지 내렸는지
  2) 새로 맞게 된 상품, 새로 틀리게 된 상품
  3) 작업자 판정이 없는 상품 중 판정이 바뀐 것
을 숫자와 목록으로 본다.

기준 파일(JSON)에는 상품 번호, 상품명, 작업자 판정, 엔진의 최종·유형별 판정만 들어간다.
실제 데이터이므로 local/ 폴더에만 두고 저장소에 올리지 않는다.
"""
from __future__ import annotations

import csv
import json
import os


def snapshot(results, workers=None, products=None) -> dict:
    """엔진 결과(id → 결과)와 작업자 판정(id → 행)을 기준 형식으로 만든다."""
    workers, products = workers or {}, products or {}
    out = {}
    for pid, r in results.items():
        w = workers.get(pid) or {}
        out[str(pid)] = {
            "name": ((products.get(pid) or {}).get("text") or {}).get("name", ""),
            "worker": str(w.get("verdict") or "").upper(),
            "worker_reason": str(w.get("reason") or ""),
            "final": r.get("final", ""),
            "checks": {c["check"]: c.get("verdict", "") for c in r.get("checks") or []},
        }
    return out


def load(path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("items", {})


def save(path, items) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"items": items}, f, ensure_ascii=False, indent=1)


def _rate(items) -> tuple:
    judged = [x for x in items.values() if x.get("worker")]
    same = sum(1 for x in judged if x["worker"] == x.get("final"))
    return same, len(judged)


def _changed_checks(a, b) -> str:
    keys = [k for k in b.get("checks", {}) if a.get("checks", {}).get(k, "") != b["checks"][k]]
    return ", ".join(f"{k} {a.get('checks', {}).get(k, '') or '-'}→{b['checks'][k] or '-'}" for k in keys)


def diff(base, now) -> dict:
    """기준(base)과 이번 결과(now)를 비교한다. 작업자 판정은 이번 것에 없으면 기준의 것을 쓴다."""
    for pid, x in now.items():
        if not x.get("worker") and (base.get(pid) or {}).get("worker"):
            x["worker"], x["worker_reason"] = base[pid]["worker"], base[pid].get("worker_reason", "")
    rows = []
    for pid, b in now.items():
        a = base.get(pid)
        if a is None:
            rows.append({"구분": "새 상품", "id": pid, **_row(None, b)})
            continue
        if a.get("final") == b.get("final") and a.get("checks") == b.get("checks"):
            continue
        w = b.get("worker")
        was, is_ = (a.get("final") == w), (b.get("final") == w)
        kind = ("유형만 바뀜" if a.get("final") == b.get("final") else
                "판정 바뀜(작업자 판정 없음)" if not w else
                "새로 맞음" if is_ and not was else "새로 틀림" if was and not is_ else "여전히 다름")
        rows.append({"구분": kind, "id": pid, **_row(a, b)})
    gone = [pid for pid in base if pid not in now]
    order = ["새로 틀림", "새로 맞음", "여전히 다름", "판정 바뀜(작업자 판정 없음)", "유형만 바뀜", "새 상품"]
    rows.sort(key=lambda r: (order.index(r["구분"]), r["id"]))
    common = {pid: x for pid, x in now.items() if pid in base}
    return {"rows": rows, "gone": gone, "before": _rate({p: base[p] for p in common}), "after": _rate(common),
            "all_after": _rate(now), "n_base": len(base), "n_now": len(now)}


def _row(a, b) -> dict:
    return {"상품명": b.get("name", ""), "작업자": b.get("worker", ""), "기준 판정": (a or {}).get("final", ""),
            "이번 판정": b.get("final", ""), "바뀐 유형": _changed_checks(a or {}, b),
            "작업자 사유": b.get("worker_reason", "")}


FIELDS = ["구분", "id", "상품명", "작업자", "기준 판정", "이번 판정", "바뀐 유형", "작업자 사유"]


def summary_text(rep, top=12) -> str:
    def pct(pair):
        same, n = pair
        return f"{same}/{n}건 ({same / n * 100:.1f}%)" if n else "작업자 판정 없음"

    lines = [f"기준 {rep['n_base']}건, 이번 {rep['n_now']}건",
             f"작업자와 최종 판정 일치 (두 번 다 있는 상품): {pct(rep['before'])} → {pct(rep['after'])}"]
    counts = {}
    for r in rep["rows"]:
        counts[r["구분"]] = counts.get(r["구분"], 0) + 1
    if not rep["rows"]:
        lines.append("판정이 바뀐 상품 없음")
    for kind, n in counts.items():
        lines.append(f"■ {kind}: {n}건")
        for r in [x for x in rep["rows"] if x["구분"] == kind][:top]:
            lines.append(f"    {r['id']} {r['상품명'][:28]} | {r['기준 판정'] or '-'}→{r['이번 판정']}"
                         + (f" (작업자 {r['작업자']})" if r["작업자"] else "") + (f" | {r['바뀐 유형']}" if r["바뀐 유형"] else ""))
    if rep["gone"]:
        lines.append(f"이번 결과에 없는 기준 상품: {len(rep['gone'])}건")
    return "\n".join(lines)


def write_csv(path, rows) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
