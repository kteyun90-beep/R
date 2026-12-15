"""제품별 결과표: 새 엔진 판정, 유형별 판정, 짧은 판정 이유, 대상으로 본 근거, 작업자 결과와 일치 여부.

엑셀에서 바로 열리도록 CSV(utf-8-sig)를 쓰고, openpyxl이 있으면 같은 내용의 .xlsx도 쓴다.
"""
from __future__ import annotations

import csv
import json
import os
import re

SEV = {"NA": 0, "APPROVE": 1, "HOLD": 2, "REJECT": 3, "DROP": 4}  # engine.SEVERITY와 같게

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


# '보완 필요'처럼 뭉뚱그린 판정에는 무엇이 빠졌는지 한 줄을 붙인다 (제출된 서류 종류와 빠진 서류).
# 각 항목: (빠졌을 때 쓸 이름, 이 중 하나만 있으면 됨)
# 위험물 서류 세트 (가이드 'DG 서류리뷰': 3세트 중 1세트, 번호가 낮을수록 우선)
DG_SETS = [("위험물판정시험결과서 + 동일제품확약서 + 라벨", ("위험물판정시험결과서", "동일제품확약서", "라벨")),
           ("MSDS + 동일제품확약서 + 라벨", ("MSDS", "동일제품확약서", "라벨")),
           ("화학물질첨부확약서 + 라벨(제조·수입사)", ("화학물질첨부확약서", "라벨"))]
DOC_NEEDS = {
    "DG-동일제품확약서": [("동일제품확약서", ("동일제품확약서",)), ("라벨", ("라벨",))],
    "CF-서류부족": [("실온·상온 보관 가능 공문 또는 품목제조보고서", ("공문", "품목제조보고서", "소명서"))],
    "HPG-확인서보완": [("고압가스확인서", ("고압가스확인서",))],
}
DG_SET_RULES = ("DG-S3-불완전", "DG-서류보완")


def doc_gap(check_name, rule_id, product):
    """뭉뚱그린 서류 판정 → '유형 서류: 제출 OO → 빠진 서류: OO' 한 줄. 해당 없으면 ''."""
    kinds = list(dict.fromkeys(((product or {}).get("legacy") or {}).get("doc_kinds") or []))
    head = f"{check_name} 서류: 제출 " + (", ".join(kinds) if kinds else "없음")
    if rule_id in DG_SET_RULES:
        if not kinds:
            return head + " → 세트 중 하나 필요: " + " / ".join(f"{i}) {n}" for i, (n, _) in enumerate(DG_SETS, 1))
        # 가장 많이 갖춘 세트 기준으로 빠진 서류 (같으면 번호가 낮은 세트)
        i, (name, need) = min(enumerate(DG_SETS, 1), key=lambda x: (sum(k not in kinds for k in x[1][1]), x[0]))
        missing = [k for k in need if k not in kinds]
        if missing:
            return head + f" → {i}) {name} 세트 기준 빠진 서류: " + ", ".join(missing)
        return head + f" → {i}) 세트는 갖춤, 항목 미비 (뒤 메모 참고)"
    needs = DOC_NEEDS.get(rule_id)
    if not needs:
        return ""
    missing = [name for name, alts in needs if not any(a in kinds for a in alts)]
    return head + (" → 빠진 서류: " + ", ".join(missing) if missing else " → 서류는 다 있으나 항목 미비 (뒤 메모 참고)")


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


# 판정 메모: 왜 그렇게 판단했는지 엔진이 남긴 설명 (예: '상세 한글 230자로 한글 설명이 충분함 → 통과').
# 결과 파일(results.jsonl)의 'notes', 결과표의 '판정 메모' 열, why 명령에 나온다
NOTE_KEYS = ("sdp_note", "md_note", "hpg_note", "tf_note", "sc_note", "ml_quote", "storage_alt", "storage_season", "storage_recommend",
             "storage_ai", "storage_temp", "storage_ignored", "storage_sdp_text", "md_scope", "ml_where", "grain_note", "cosmetic_label",
             "cosmetic_fragrance", "quasi_drug", "dg_name", "dgtg", "sc_origin_ing", "doc_note", "gate_note", "word_note", "md_hint",
             "ghs_where")


def product_notes(product) -> list:
    leg = (product or {}).get("legacy") or {}
    out = []
    for k in NOTE_KEYS:
        note = leg.get(k)
        if note:
            out.extend(str(x) for x in (note if isinstance(note, list) else [note]))
    return list(dict.fromkeys(out))


def missing_sources(product) -> str:
    """못 구한 자료 (이미지 분석 안 됨, 서류 판독 실패 등). 보류 이유를 찾을 때 본다."""
    fs = (product or {}).get("failed_sources") or {}
    return " / ".join(f"{v}" for v in fs.values() if v)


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
                gap = doc_gap(name, f.get("rule_id"), product)
                if gap:
                    hits.append((SEV[v], _cut(gap, 200)))
            elif v == "HOLD":
                holds.append(short_finding(name, f))
    hits.sort(key=lambda x: -x[0])
    parts = [h for _, h in hits] + holds
    if not parts:
        exempt = [f"{c.get('name')}: {(c.get('findings') or [{}])[0].get('message', '')}"
                  for c in result.get("checks") or [] if c.get("exempt")]
        on = [c.get("name") for c in result.get("checks") or [] if c.get("verdict") not in ("NA", None)]
        parts = exempt or ["대상 유형 모두 통과: " + ", ".join(on) if on else "대상 유형 없음"]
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
        notes = r.get("notes") if isinstance(r.get("notes"), list) else product_notes(p)
        row = {"VIID": pid, "상품명": (p.get("text") or {}).get("name", ""), "새엔진": r.get("final", ""),
               "판정 이유": reason, "판정 메모": _cut(" / ".join(notes), MAX_ALL),
               "못 읽은 자료": _cut(r.get("missing") or missing_sources(p), 300), "대상 근거": basis}
        row.update({cid: by.get(cid, "") for cid in check_ids})
        lv = (p.get("legacy") or {}).get("verdict")
        lverdict, lreason = (str(lv[0]).upper(), _cut(lv[1] if len(lv) > 1 else "", 120)) if isinstance(lv, list) and lv else ("", str(lv or ""))
        row.update({"작업자": wv, "작업자 사유": w.get("reason", ""),
                    "일치": ("O" if wv == r.get("final") else "X") if wv else "",
                    "기존 엔진": lverdict, "기존 엔진 사유": lreason,
                    "기존 일치": ("O" if wv == lverdict else "X") if wv and lverdict else ""})
        rows.append(row)
    fields = (["VIID", "상품명", "새엔진", "판정 이유", "판정 메모", "못 읽은 자료", "대상 근거"] + check_ids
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


def add_golden(fields, rows, rep):
    """결과표 행마다 지난 결과(기준)와의 비교를 붙인다: '지난 판정', '변화' 열 (검수결과 시트에서 걸러 볼 수 있게)."""
    by = {r["id"]: r for r in rep["rows"]}
    for row in rows:
        r = by.get(str(row["VIID"]))
        row["지난 판정"] = r["기준 판정"] if r else row.get("새엔진", "")
        row["변화"] = r["구분"] if r else ""
    i = fields.index("새엔진") + 1
    return fields[:i] + ["지난 판정", "변화"] + fields[i:]


def _extra_sheet(wb, title, lines, xfields, xrows, fill, openpyxl, Font, PatternFill):
    xs = wb.create_sheet(title)
    for line in lines:
        xs.append([line])
    xs.append([])  # 빈 줄 (append는 빈 목록도 한 줄로 센다)
    head = len(lines) + 2
    xs.append(xfields)
    for r in xrows:
        xs.append([r.get(k, "") for k in xfields])
    for cell in xs[head]:
        cell.font = Font(bold=True)
    for row in xs.iter_rows(min_row=head + 1):
        for cell in row:
            color = fill.get(str(cell.value or ""))
            if color:
                cell.fill = PatternFill("solid", fgColor=color)
    widths = {"상품명": 40, "바뀐 유형": 45, "작업자 사유": 30, "구분": 22}
    for i, k in enumerate(xfields, 1):
        xs.column_dimensions[openpyxl.utils.get_column_letter(i)].width = widths.get(k, 14)
    if xrows:
        xs.auto_filter.ref = f"A{head}:{openpyxl.utils.get_column_letter(len(xfields))}{head + len(xrows)}"


def write(path, fields, rows, extra=None):
    """CSV를 쓰고, openpyxl이 있으면 같은 이름의 .xlsx도 쓴다. 쓴 파일 목록을 돌려준다.

    extra: [(시트 이름, 요약 줄 목록, 열 이름, 행 목록)]. 엑셀에 시트로 더 넣는다 (CSV에는 안 들어감)."""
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
    fill = {"DROP": "F8CBAD", "REJECT": "FCE4D6", "HOLD": "FFF2CC", "APPROVE": "E2EFDA",
            "새로 틀림": "F4B183", "새로 맞음": "A9D08E"}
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
    for title, lines, xfields, xrows in extra or []:
        try:  # 추가 시트에서 문제가 나도 검수결과 시트는 저장한다
            _extra_sheet(wb, title, lines, xfields, xrows, fill, openpyxl, Font, PatternFill)
        except Exception as e:
            print(f"엑셀 '{title}' 시트를 만들지 못함: {type(e).__name__} (검수결과 시트와 CSV는 그대로 저장)")
    wb.save(base + ".xlsx")
    written.append(base + ".xlsx")
    return written
