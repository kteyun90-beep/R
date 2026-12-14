"""엔진 결과와 작업자 판정 결과를 유형별로 대조한다.

작업자 결과 CSV에는 최소한 제품 ID, 최종 판정, 걸린 유형(여러 개면 구분자로) 열이 있어야 한다.
열 이름과 표기(예: '반려' → REJECT, '위험물' → DG)는 alias 파일로 맞춘다:

    {"columns": {"id": "제품ID", "verdict": "판정", "checks": "걸린유형"},
     "separator": ",",
     "verdicts": {"반려": "REJECT", "등록불가": "DROP", "통과": "APPROVE", "보류": "HOLD"},
     "checks": {"위험물": "DG", "고압가스": "HPG"}}

유형별 분류:
    일치   작업자와 엔진이 같은 쪽
    놓침   작업자는 걸었는데 엔진은 NA/APPROVE   ← 이번에 줄여야 하는 숫자
    보류   작업자는 걸었는데 엔진은 HOLD (사람이 보면 잡힘)
    작업자확인  작업자는 안 걸었는데 엔진은 REJECT/DROP (엔진이 더 잡음. 작업자 쪽을 다시 볼 건)

'대상 여부' 비교 (workers.csv에 applicable / not_applicable 열이 있을 때):
    작업자의 통과·반려는 셀러 서류까지 본 결과이고 엔진은 서류가 없으면 '서류 필요'에서 멈춘다.
    그래서 최종 판정보다 먼저 '그 유형의 대상으로 봤는가'를 맞춰 본다.
    대상일치 / 대상놓침(작업자는 대상, 엔진은 대상 아님) / 작업자확인(작업자는 대상 아님, 엔진은 대상)

공통 검수의 '정보부족' 반려는 작업자가 확인 항목 중 정보가 없다고 본 경우다.
엔진이 어느 유형에서든 자료 부족으로 HOLD를 냈으면 같은 방향(보류)으로 센다.
"""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict

FLAGGED = {"REJECT", "DROP"}
DEFAULT_ALIAS = {
    "columns": {"id": "id", "verdict": "verdict", "checks": "checks"},
    "separator": ",",
    "verdicts": {},
    "checks": {},
}


def load_alias(path=None) -> dict:
    alias = json.loads(json.dumps(DEFAULT_ALIAS))
    if path:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict):
                alias[k].update(v)
            else:
                alias[k] = v
    return alias


def load_workers(path, alias) -> dict:
    cols, sep = alias["columns"], alias["separator"]
    out = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            pid = (row.get(cols["id"]) or "").strip()
            if not pid:
                continue
            v = (row.get(cols["verdict"]) or "").strip()
            raw = [x.strip() for x in (row.get(cols["checks"]) or "").split(sep) if x.strip()]
            out[pid] = {
                "verdict": alias["verdicts"].get(v, v.upper()),
                "checks": {alias["checks"].get(x, x) for x in raw},
                "applicable": {alias["checks"].get(x.strip(), x.strip()) for x in (row.get("applicable") or "").split(sep) if x.strip()},
                "not_applicable": {alias["checks"].get(x.strip(), x.strip()) for x in (row.get("not_applicable") or "").split(sep) if x.strip()},
            }
    return out


def load_results(path) -> dict:
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                out[str(r["id"])] = r
    return out


def compare(results: dict, workers: dict, check_ids: list) -> dict:
    per_check = {c: Counter() for c in check_ids}
    scope = {c: Counter() for c in check_ids}
    common = next((c for c in check_ids if c.startswith("ALL")), None)
    final = Counter()
    rows = []
    unknown_worker_checks = Counter()
    missing_in_engine = [pid for pid in workers if pid not in results]

    for pid, w in workers.items():
        r = results.get(pid)
        if r is None:
            continue
        for c in w["checks"] - set(check_ids):
            unknown_worker_checks[c] += 1
        by_check = {x["check"]: x for x in r["checks"]}
        final[(w["verdict"], r["final"])] += 1
        any_hold = any(x["verdict"] == "HOLD" for x in r["checks"])
        for c in check_ids:
            x = by_check[c]
            skind = ""
            if c in w.get("applicable", ()):
                skind = "대상일치" if x["applicable"] else "대상놓침"
            elif c in w.get("not_applicable", ()):
                skind = "작업자확인" if x["applicable"] else "대상일치"
            if skind:
                scope[c][skind] += 1
                if skind != "대상일치":
                    rows.append({
                        "id": pid, "check": c, "kind": skind + "(대상여부)",
                        "worker_verdict": w["verdict"], "engine_verdict": x["verdict"],
                        "engine_applicable": x["applicable"],
                        "engine_reason": " / ".join(f["message"] for f in x["findings"]) or x.get("why_not", ""),
                        "degraded": x["degraded"],
                    })
        for c in check_ids:
            ev = by_check[c]["verdict"]
            wflag = c in w["checks"]
            if wflag and ev in FLAGGED:
                kind = "일치"
            elif wflag and ev == "HOLD":
                kind = "보류"
            elif wflag and c == common and any_hold:
                kind = "보류"  # 작업자의 '정보부족' 반려 ↔ 엔진이 다른 유형에서 자료 부족으로 보류
            elif wflag:
                kind = "놓침"
            elif ev in FLAGGED:
                kind = "작업자확인"
            else:
                kind = "일치"
            per_check[c][kind] += 1
            if kind != "일치":
                x = by_check[c]
                rows.append({
                    "id": pid, "check": c, "kind": kind,
                    "worker_verdict": w["verdict"], "engine_verdict": ev,
                    "engine_applicable": x["applicable"],
                    "engine_reason": " / ".join(f["message"] for f in x["findings"]) or x.get("why_not", ""),
                    "degraded": x["degraded"],
                })
    return {
        "compared": sum(final.values()),
        "missing_in_engine": missing_in_engine,
        "per_check": {c: dict(v) for c, v in per_check.items()},
        "scope": {c: dict(v) for c, v in scope.items() if v},
        "final_matrix": {f"{a}->{b}": n for (a, b), n in sorted(final.items())},
        "unknown_worker_checks": dict(unknown_worker_checks),
        "mismatches": rows,
    }


def write_mismatches(rows, path):
    fields = ["id", "check", "kind", "worker_verdict", "engine_verdict",
              "engine_applicable", "engine_reason", "degraded"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:  # 엑셀에서 한글이 깨지지 않게
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def summary_text(rep: dict) -> str:
    lines = [f"비교한 제품: {rep['compared']}건"]
    if rep["missing_in_engine"]:
        lines.append(f"엔진 결과가 없는 제품: {len(rep['missing_in_engine'])}건 (예: {rep['missing_in_engine'][:5]})")
    lines.append("")
    if rep.get("scope"):
        lines.append("[1] 대상 여부 (작업자가 그 유형의 대상으로 봤는가)")
        lines.append(f"{'유형':<10}{'대상일치':>8}{'대상놓침':>8}{'작업자확인':>10}")
        for c, v in rep["scope"].items():
            lines.append(f"{c:<10}{v.get('대상일치', 0):>8}{v.get('대상놓침', 0):>8}{v.get('작업자확인', 0):>10}")
        lines.append("  대상놓침 = 작업자는 대상으로 봤는데 엔진은 대상 아님 (줄여야 하는 숫자)")
        lines.append("  작업자확인 = 작업자는 대상 아님으로 봤는데 엔진은 대상 (작업자 쪽을 다시 볼 건)")
        lines.append("")
        lines.append("[2] 판정")
    lines.append(f"{'유형':<10}{'일치':>6}{'놓침':>6}{'보류':>6}{'작업자확인':>10}")
    for c, v in rep["per_check"].items():
        lines.append(f"{c:<10}{v.get('일치', 0):>6}{v.get('놓침', 0):>6}{v.get('보류', 0):>6}{v.get('작업자확인', 0):>10}")
    lines.append("")
    lines.append("최종 판정 (작업자->엔진): " + ", ".join(f"{k} {n}" for k, n in rep["final_matrix"].items()))
    if rep["unknown_worker_checks"]:
        lines.append("규칙에 없는 작업자 유형 표기 (alias에 추가 필요): " + json.dumps(rep["unknown_worker_checks"], ensure_ascii=False))
    return "\n".join(lines)
