"""제품별 결과표: 새 엔진 판정, 유형별 판정, 짧은 판정 이유, 대상으로 본 근거, 작업자 결과와 일치 여부.

엑셀에서 바로 열리도록 CSV(utf-8-sig)를 쓰고, openpyxl이 있으면 같은 내용의 .xlsx도 쓴다.
"""
from __future__ import annotations

import csv
import json
import os
import re

SEV = {"NA": 0, "APPROVE": 1, "HOLD": 2, "REJECT": 3, "DROP": 4}

# 기존 엔진 분류 이름 → 새 엔진 검수 유형 (대상으로 본 근거를 보여 줄 때 쓴다)
LEGACY_TO_CHECK = {
    "DG/TG": ("DG_ROOT", "TG_ROOT"), "DG/TG_DROP": ("DG_ROOT", "TG_ROOT"),
    "고압가스": ("HPG_ROOT", "HPG_CERT_CHECK"), "의료기기": ("MD_ROOT",), "_md_misleading": ("ML_ROOT",),
    "냉장냉동": ("CF_ROOT",), "꽃불류": ("TF_ROOT",), "제재국가": ("SC_ROOT",),
}
MAX_ONE, MAX_ALL = 90, 320
_HOLD_RE = re.compile(r"^판단 불가\((.*?)\??\):\s*(?:facts\.)?\S+\s*(.*)$")
_LEG_RE = re.compile(r"^([^()]+)\((.*)\)$")


def _cut(text, n):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def short_finding(check_name, f):
    """판정 한 줄을 사람이 읽는 짧은 문장으로."""
    msg = str(f.get("message") or "")
    m = _HOLD_RE.match(msg)
    if m:
        label, why = m.group(1).strip(), m.group(2).strip()
        msg = f"{label} 확인 필요" + (f" ({why})" if why else "")
    return _cut(f"{check_name}: {msg}", MAX_ONE)


def legacy_reasons(product):
    """기존 엔진 분류 → {검수 유형 id: [근거, ...]}"""
    out = {}
    for c in (product.get("legacy") or {}).get("categories") or []:
        if isinstance(c, (list, tuple)) and len(c) == 2:
            name, why = str(c[0]), str(c[1])
        else:
            m = _LEG_RE.match(str(c))
            if not m:
                continue
            name, why = m.group(1), m.group(2)
        for cid in LEGACY_TO_CHECK.get(name, ()):
            out.setdefault(cid, []).append(why)
    dgtg = (product.get("legacy") or {}).get("dgtg")
    if dgtg:
        out.setdefault("DG_ROOT", []).append(dgtg)
        if "TG" in dgtg:
            out.setdefault("TG_ROOT", []).append(dgtg)
    md = (product.get("legacy") or {}).get("md_item") or {}
    if md:
        out.setdefault("ML_ROOT", []).append(
            f"품목 후보 {', '.join(md.get('hits') or []) or '없음(효능 문구)'} → AI {md.get('answer')}")
    return out


def summarize(result, product=None):
    """(판정 이유, 대상 근거). 이유는 최종 판정과 같은 등급의 항목을 먼저, 사람 확인 항목을 다음에 적는다."""
    final = result.get("final", "")
    hits, holds = [], []
    for c in result.get("checks") or []:
        name = c.get("name") or c.get("check")
        for f in c.get("findings") or []:
            v = f.get("verdict")
            if v in ("DROP", "REJECT") and SEV.get(v, 0) >= SEV.get(final, 0) - 1:
                hits.append((SEV[v], short_finding(name, f)))
            elif v == "HOLD":
                holds.append(short_finding(name, f))
    hits.sort(key=lambda x: -x[0])
    parts = [h for _, h in hits] + holds
    if not parts:
        exempt = [f"{c.get('name')}: {(c.get('findings') or [{}])[0].get('message', '')}"
                  for c in result.get("checks") or [] if c.get("exempt")]
        on = [c.get("name") for c in result.get("checks") or [] if c.get("verdict") not in ("NA", None)]
        parts = exempt or ["대상 유형 모두 통과: " + ", ".join(on) if on else "대상 유형 없음"]
    for k in ("sdp_note", "md_note", "hpg_note", "tf_note", "sc_note", "ml_quote", "storage_alt", "doc_note"):
        note = ((product or {}).get("legacy") or {}).get(k)
        if note:
            parts.extend(note if isinstance(note, list) else [note])
    reason = _cut(" / ".join(dict.fromkeys(parts)), MAX_ALL)

    leg = legacy_reasons(product or {})
    basis = []
    for c in result.get("checks") or []:
        if c.get("verdict") in ("NA", None) or c.get("check", "").startswith("ALL"):
            continue
        why = leg.get(c.get("check")) or c.get("signals") or []
        if why:
            basis.append(f"{c.get('name')}: {', '.join(dict.fromkeys(str(w) for w in why))}")
    return reason, _cut(" / ".join(basis), MAX_ALL)


def load_jsonl(path):
    out = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    out[str(r.get("id"))] = r
    return out


def load_workers(path):
    out = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("id"):
                    out[str(r["id"]).strip()] = r
    return out


def build_rows(results, products=None, workers=None):
    products, workers = products or {}, workers or {}
    check_ids = []
    for r in results.values():
        check_ids = [c["check"] for c in r.get("checks") or []]
        break
    rows = []
    for pid, r in results.items():
        p = products.get(pid) or {}
        by = {c["check"]: c.get("verdict", "") for c in r.get("checks") or []}
        reason, basis = summarize(r, p)
        w = workers.get(pid) or {}
        wv = str(w.get("verdict") or "").upper()
        row = {"VIID": pid, "상품명": (p.get("text") or {}).get("name", ""), "새엔진": r.get("final", ""),
               "판정 이유": reason, "대상 근거": basis}
        row.update({cid: by.get(cid, "") for cid in check_ids})
        lv = (p.get("legacy") or {}).get("verdict")
        lverdict, lreason = (str(lv[0]).upper(), _cut(lv[1] if len(lv) > 1 else "", 120)) if isinstance(lv, list) and lv else ("", str(lv or ""))
        row.update({"작업자": wv, "작업자 사유": w.get("reason", ""),
                    "일치": ("O" if wv == r.get("final") else "X") if wv else "",
                    "기존 엔진": lverdict, "기존 엔진 사유": lreason,
                    "기존 일치": ("O" if wv == lverdict else "X") if wv and lverdict else ""})
        rows.append(row)
    fields = (["VIID", "상품명", "새엔진", "판정 이유", "대상 근거"] + check_ids
              + ["작업자", "작업자 사유", "일치", "기존 엔진", "기존 엔진 사유", "기존 일치"])
    return fields, rows


def mismatch_causes(results, workers, top=15):
    """작업자와 최종 판정이 다른 건을 '어느 유형의 어떤 판정 때문인지'로 묶어 센다 → [(건수, 원인, 예시 id들)]."""
    groups = {}
    for pid, r in results.items():
        wv = str((workers.get(pid) or {}).get("verdict") or "").upper()
        if not wv or wv == r.get("final"):
            continue
        keys = []
        for c in r.get("checks") or []:
            for f in c.get("findings") or []:
                if f.get("verdict") == r.get("final") and r.get("final") != "APPROVE":
                    msg = _HOLD_RE.sub(lambda m: m.group(1) + " 확인 필요", str(f.get("message") or ""))
                    keys.append(f"{c.get('name')}: {_cut(msg, 50)}")
        key = f"엔진 {r.get('final')} / 작업자 {wv} | " + (keys[0] if keys else "엔진은 걸리는 것 없음")
        groups.setdefault(key, []).append(pid)
    return sorted(((len(v), k, v[:3]) for k, v in groups.items()), reverse=True)[:top]


def write(path, fields, rows):
    """CSV를 쓰고, openpyxl이 있으면 같은 이름의 .xlsx도 쓴다. 쓴 파일 목록을 돌려준다."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    base = os.path.splitext(path)[0]
    written = []
    with open(base + ".csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    written.append(base + ".csv")
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return written
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "검수결과"
    ws.append(fields)
    for r in rows:
        ws.append([r.get(k, "") for k in fields])
    fill = {"DROP": "F8CBAD", "REJECT": "FCE4D6", "HOLD": "FFF2CC", "APPROVE": "E2EFDA"}
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            color = fill.get(str(cell.value or ""))
            if color:
                cell.fill = PatternFill("solid", fgColor=color)
    widths = {"VIID": 14, "상품명": 40, "새엔진": 10, "판정 이유": 70, "대상 근거": 45, "작업자 사유": 30, "기존 엔진 사유": 45}
    for i, k in enumerate(fields, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = widths.get(k, 11)
        if k in ("판정 이유", "대상 근거", "작업자 사유", "기존 엔진 사유"):
            for row in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                row[0].alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "D2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(base + ".xlsx")
    written.append(base + ".xlsx")
    return written
