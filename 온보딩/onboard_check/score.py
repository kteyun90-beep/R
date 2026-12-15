"""확인된 정답으로 엔진 점수를 매긴다.

작업자 결과는 작업자마다 다르게 나오거나 틀린 것이 섞여 있다. 그래서 '작업자와 같은가'(compare, golden)만으로는
엔진이 맞았는지 알 수 없다. 사람이 다시 보고 '이 상품의 정답은 이것'이라고 확인한 상품만 모아 고정된 시험 묶음으로 쓰고,
수정할 때마다 그 묶음에서 맞춘 비율이 오르는지 숫자로 본다.

정답 파일 (local/정답.csv, 엑셀로 열어 고친다):
    id        상품 번호
    상품명    참고용
    작업자    작업자 판정 (참고용, init이 채움)
    정답      확인된 정답: APPROVE / REJECT / DROP / HOLD (승인·통과 / 반려 / 등록불가 / 보류 도 됨). init이 작업자 판정으로 채워 둠
    유형정답  (선택) 유형별 정답. 예: 'DG=REJECT, SC=APPROVE'
    확인      확인한 사람이나 날짜. 이 칸이 비어 있으면 점수에 넣지 않는다
    구분      (선택) 작업자와 다를 때 이유: 작업자 오류 / 작업자끼리 엇갈림 / 엔진 오류 / 기준 없음. '기준 없음'은 점수에서 뺀다
    메모      자유

점수:
    맞음    엔진 최종 판정 = 정답
    놓침    정답은 반려·등록불가인데 엔진은 통과   ← 가장 나쁜 틀림
    과잉    정답은 통과인데 엔진은 반려·등록불가
    등급차  반려와 등록불가가 뒤바뀜
    보류    엔진이 보류 (사람이 보면 잡힘. 틀림은 아니지만 맞음도 아님)
    정답이 보류인데 엔진이 다른 판정이면 '보류 아님'으로 센다

실행할 때마다 local/점수기록.csv에 한 줄을 더하고, 지난번보다 새로 틀린 상품·새로 맞은 상품을 보여준다.
정답 파일과 기록은 실제 데이터이므로 local/에만 두고 저장소에 올리지 않는다.
"""
from __future__ import annotations

import csv
import json
import os
import time

KO = {"승인": "APPROVE", "통과": "APPROVE", "PASS": "APPROVE", "APPROVE": "APPROVE", "NA": "APPROVE", "대상아님": "APPROVE",
      "반려": "REJECT", "REJECT": "REJECT", "NOT_APPROVE": "REJECT", "보완": "REJECT",
      "등록불가": "DROP", "DROP": "DROP",
      "보류": "HOLD", "HOLD": "HOLD", "INFO": "HOLD", "확인필요": "HOLD"}
BAD = {"REJECT", "DROP"}
FIELDS = ["id", "상품명", "작업자", "정답", "유형정답", "확인", "구분", "메모"]
KINDS = ["맞음", "놓침", "과잉", "등급차", "보류", "보류 아님"]
NO_STANDARD = "기준 없음"


def norm(v) -> str:
    s = str(v or "").strip().upper().replace(" ", "")
    return KO.get(s, KO.get(str(v or "").strip(), ""))


def kind(truth, engine) -> str:
    t, e = norm(truth), norm(engine) or "APPROVE"
    if not t:
        return ""
    if t == e:
        return "맞음"
    if t == "HOLD":
        return "보류 아님"
    if e == "HOLD":
        return "보류"
    if t in BAD and e == "APPROVE":
        return "놓침"
    if t == "APPROVE" and e in BAD:
        return "과잉"
    return "등급차"


def parse_type_truth(text) -> dict:
    """'DG=REJECT, SC=APPROVE' → {'DG': 'REJECT', 'SC': 'APPROVE'}"""
    out = {}
    for part in str(text or "").replace(";", ",").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and norm(v):
                out[k.strip().upper()] = norm(v)
    return out


def _check_key(check_id) -> str:
    return str(check_id).upper().replace("_ROOT", "").replace("/TG", "")


def load_truth(path) -> list:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.DictReader(f) if str(r.get("id") or "").strip()]


def init(path, workers, products=None) -> tuple:
    """작업자 판정으로 정답 파일 틀을 만든다. 이미 있으면 기존 줄은 그대로 두고 새 상품만 덧붙인다."""
    products = products or {}
    rows = load_truth(path)
    have = {str(r["id"]).strip() for r in rows}
    added = 0
    for pid, w in workers.items():
        if pid in have:
            continue
        name = ((products.get(pid) or {}).get("text") or {}).get("name", "") or w.get("name", "")
        v = norm(w.get("verdict"))
        rows.append({"id": pid, "상품명": name, "작업자": v, "정답": v, "유형정답": "", "확인": "", "구분": "",
                     "메모": str(w.get("reason") or "")[:80]})
        added += 1
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        wr.writeheader()
        wr.writerows(rows)
    return len(rows), added


def score(results, truth_rows) -> dict:
    per, by_type, items, skipped = {k: 0 for k in KINDS}, {}, {}, {"확인 안 됨": 0, NO_STANDARD: 0, "엔진 결과 없음": 0, "정답 비어 있음": 0}
    for r in truth_rows:
        pid = str(r.get("id") or "").strip()
        if not str(r.get("확인") or "").strip():
            skipped["확인 안 됨"] += 1
            continue
        if NO_STANDARD in str(r.get("구분") or ""):
            skipped[NO_STANDARD] += 1
            continue
        res = results.get(pid)
        if res is None:
            skipped["엔진 결과 없음"] += 1
            continue
        k = kind(r.get("정답"), res.get("final"))
        if not k:
            skipped["정답 비어 있음"] += 1
            continue
        per[k] += 1
        checks = {_check_key(c["check"]): c.get("verdict", "") for c in res.get("checks") or []}
        type_kinds = {}
        for t, want in parse_type_truth(r.get("유형정답")).items():
            tk = kind(want, checks.get(_check_key(t), "NA"))
            by_type.setdefault(t, {x: 0 for x in KINDS})[tk] += 1
            type_kinds[t] = tk
        items[pid] = {"kind": k, "name": r.get("상품명", ""), "truth": norm(r.get("정답")), "engine": res.get("final", ""),
                      "worker": r.get("작업자", ""), "types": type_kinds}
    n = sum(per.values())
    return {"n": n, "per": per, "by_type": by_type, "items": items, "skipped": skipped,
            "rate": round(per["맞음"] / n * 100, 1) if n else 0.0}


def _pct(a, n):
    return f"{a / n * 100:.1f}%" if n else "-"


def summary_text(rep, prev=None, prev_items=None, top=15) -> str:
    n, p = rep["n"], rep["per"]
    lines = [f"확인된 정답 {n}건으로 채점" + "".join(f", {k} {v}건 제외" for k, v in rep["skipped"].items() if v)]
    if not n:
        lines.append("채점할 상품이 없습니다. 정답 파일의 '확인' 칸을 채운 상품만 채점합니다.")
        return "\n".join(lines)
    line = f"맞음 {p['맞음']}/{n}건 ({_pct(p['맞음'], n)})"
    if prev:
        try:
            d = rep["rate"] - float(prev["맞음률"])
            line += f"  ← 지난번 {prev['맞음률']}% ({prev.get('표시') or prev.get('시각')}) 대비 {d:+.1f}%p"
            if int(prev.get("건수") or 0) != n:
                line += f" (채점 건수가 {prev['건수']}→{n}건으로 달라 그대로 비교하기 어려움)"
        except (TypeError, ValueError):
            pass
    lines.append(line)
    lines.append("  " + ", ".join(f"{k} {p[k]}" for k in KINDS if k != "맞음"))
    lines.append("  놓침 = 정답은 반려·등록불가인데 엔진은 통과 (가장 먼저 줄여야 함)")
    for t, v in sorted(rep["by_type"].items()):
        m = sum(v.values())
        lines.append(f"  유형 {t}: 맞음 {v['맞음']}/{m} ({_pct(v['맞음'], m)}), " + ", ".join(f"{k} {v[k]}" for k in KINDS[1:] if v[k]))
    if prev_items:
        new_bad = [(pid, x) for pid, x in rep["items"].items() if x["kind"] != "맞음" and (prev_items.get(pid) or {}).get("kind") == "맞음"]
        new_ok = [(pid, x) for pid, x in rep["items"].items() if x["kind"] == "맞음" and pid in prev_items and prev_items[pid].get("kind") != "맞음"]
        for title, rows in (("새로 틀림", new_bad), ("새로 맞음", new_ok)):
            lines.append(f"■ {title}: {len(rows)}건")
            for pid, x in rows[:top]:
                lines.append(f"    {pid} {x['name'][:28]} | 정답 {x['truth']} / 엔진 {x['engine']} ({x['kind']})")
    return "\n".join(lines)


def write_wrong(path, rep) -> int:
    rows = [{"id": pid, "상품명": x["name"], "구분": x["kind"], "정답": x["truth"], "엔진": x["engine"], "작업자": x["worker"],
             "유형": ", ".join(f"{t} {k}" for t, k in x["types"].items() if k != "맞음")}
            for pid, x in rep["items"].items() if x["kind"] != "맞음" or any(k != "맞음" for k in x["types"].values())]
    order = {k: i for i, k in enumerate(KINDS)}
    rows.sort(key=lambda r: (order.get(r["구분"], 9), r["id"]))
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id", "상품명", "구분", "정답", "엔진", "작업자", "유형"])
        w.writeheader()
        w.writerows(rows)
    return len(rows)


HIST_FIELDS = ["시각", "표시", "건수", "맞음률"] + KINDS


def last_history(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    return rows[-1] if rows else None


def append_history(path, rep, label="") -> None:
    new = not os.path.exists(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HIST_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"시각": time.strftime("%Y-%m-%d %H:%M"), "표시": label, "건수": rep["n"], "맞음률": rep["rate"], **rep["per"]})


def load_items(path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_items(path, rep) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rep["items"], f, ensure_ascii=False)
