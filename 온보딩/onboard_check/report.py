"""제품별 결과표: 새 엔진 판정, 유형별 판정, 짧은 판정 이유, 대상으로 본 근거, 작업자 결과와 일치 여부.

엑셀에서 바로 열리도록 CSV(utf-8-sig)를 쓰고, openpyxl이 있으면 .xlsx도 쓴다.
.xlsx는 시트 두 개다. '검수결과'(상품 하나가 한 줄: 판정·유형·이유와 근거·셀러에게 요청·사람이 확인할 것)와 '요약'(건수와 일치율).
유형별 판정, 판정 메모처럼 자세한 열은 CSV에만 있다.
"""
from __future__ import annotations

import csv
import json
import os
import re

from . import explain as ex
from . import forest as fr
from . import cost_book as cb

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


def _bullets(parts, n=0, each=0):
    """여러 항목을 한 칸에 줄을 나눠 적는다: 하나면 그대로, 둘 이상이면 줄마다 '• '. n: 전체 길이 제한, each: 한 줄 길이 제한."""
    parts = [_cut(p, each) if each else re.sub(r"\s+", " ", str(p)).strip() for p in dict.fromkeys(parts) if str(p or "").strip()]
    out = []
    for p in parts:
        line = ("• " + p) if len(parts) > 1 else p
        if n and sum(len(x) + 1 for x in out) + len(line) > n and out:
            out.append(f"… 외 {len(parts) - len(out)}개")
            break
        out.append(line)
    return "\n".join(out)


# '보완 필요'처럼 뭉뚱그린 판정에는 무엇이 빠졌는지 한 줄을 붙인다 (제출된 서류 종류와 빠진 서류).
# 각 항목: (빠졌을 때 쓸 이름, 이 중 하나만 있으면 됨)
# 위험물 서류 세트 (가이드 'DG 서류리뷰': 3세트 중 1세트, 번호가 낮을수록 우선)
DG_SETS = [("위험물판정시험결과서 + 동일제품확약서 + 라벨", ("위험물판정시험결과서", "동일제품확약서", "라벨")),
           ("MSDS + 동일제품확약서 + 라벨", ("MSDS", "동일제품확약서", "라벨")),
           ("화학물질첨부확약서 + 라벨(제조·수입사)", ("화학물질첨부확약서", "라벨"))]
DOC_NEEDS = {
    "DG-동일제품확약서": [("동일제품확약서", ("동일제품확약서",)), ("라벨", ("라벨",))],
    "DG-확약서대체불가": [("위험물판정시험결과서 또는 MSDS", ("위험물판정시험결과서", "MSDS")), ("동일제품확약서", ("동일제품확약서",)), ("라벨", ("라벨",))],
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
NOTE_KEYS = ("ai_applied", "ai_missed", "ai_differs", "ai_review_error", "ai_input_cut", "paint_note", "candle_note", "marker_note", "item_note", "dg_fix_note", "sdp_note", "md_note", "md_dropped", "hpg_note", "tf_note", "sc_note", "ml_quote", "storage_alt", "storage_season", "storage_recommend",
             "storage_food", "storage_ai", "storage_temp", "storage_nonfood", "storage_lowtemp", "storage_ignored", "storage_scope", "storage_scope_cut", "storage_scope_clear", "storage_sdp_text", "md_scope", "md_labels", "ml_where", "grain_note", "storage_banner", "banner_note", "label_match", "label_lines", "label_options", "md_gift", "md_parts", "cosmetic_label",
             "cosmetic_fragrance", "quasi_drug", "dg_name", "dg_basis", "sc_origin_ing", "doc_note", "gate_note", "word_note", "md_hint",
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
        on = [c.get("name") for c in result.get("checks") or [] if c.get("verdict") not in ("NA", None)
              and not str(c.get("check", "")).startswith("ALL")]
        ptype = str(((product or {}).get("legacy") or {}).get("product_type") or "").strip()
        none = f"제품군 '{ptype}' → 검수유형에 해당하지 않음" if ptype else "대상 유형 없음"
        parts = exempt or ["대상 유형 모두 통과: " + ", ".join(on) if on else none]
    reason = _bullets(parts, MAX_ALL * 2)

    leg = legacy_reasons(product or {})
    basis = []
    for c in result.get("checks") or []:
        if c.get("verdict") in ("NA", None) or c.get("check", "").startswith("ALL"):
            continue
        why = leg.get(c.get("check")) or c.get("signals") or []
        if why:
            basis.append(f"{c.get('name')}: {', '.join(dict.fromkeys(str(w) for w in why))}")
    return reason, _bullets(basis, MAX_ALL * 2)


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
               "판정 이유": reason, "판정 메모": _bullets(notes, MAX_ALL * 3, 220),
               "못 읽은 자료": _cut(r.get("missing") or missing_sources(p), 300), "대상 근거": basis}
        row["_ptype"] = str((p.get("legacy") or {}).get("product_type") or (r.get("explain") or {}).get("ptype") or "").strip()
        row["_explain"] = r.get("explain") or ex.build(r, p)  # '검수결과' 시트용. CSV·상세 시트에는 안 나감
        row["근거 문구"] = quote_text(row["_explain"])
        row.update({cid: by.get(cid, "") for cid in check_ids})
        lv = (p.get("legacy") or {}).get("verdict")
        lverdict, lreason = (str(lv[0]).upper(), _cut(lv[1] if len(lv) > 1 else "", 120)) if isinstance(lv, list) and lv else ("", str(lv or ""))
        f = r.get("forest") or (p.get("legacy") or {}).get("forest")
        if isinstance(f, dict):
            row["_forest"] = f
        row["내 판단"] = str(w.get("내 판단") or w.get("mine") or "").strip()  # 적혀 있으면(보류·작업자 틀림) 일치율에서 뺀다
        row.update({"작업자": wv, "작업자 사유": w.get("reason", ""),
                    "일치": ("O" if wv == r.get("final") else "X") if wv else "",
                    "기존 엔진": lverdict, "기존 엔진 사유": lreason,
                    "기존 일치": ("O" if wv == lverdict else "X") if wv and lverdict else ""})
        if isinstance(f, dict):  # CSV에도 신규 방식 결과를 한 줄로
            row.update({"신규 방식": f.get("final", ""), "신규 일치": ("O" if wv == f.get("final") else "X") if wv and f.get("final") else "",
                        "신규 확신": "" if f.get("confidence") is None else f"{f['confidence']:.2f}", "신규 경로": f.get("route", ""),
                        "신규 이유": " / ".join(f"{t['name']}: {t['reason']}" for t in f.get("types") or [] if t.get("verdict") not in ("NA", "APPROVE"))[:600]
                                   or str(f.get("error") or ""), "신규 비용": f.get("cost_text", "")})
        rows.append(row)
    fields = (["VIID", "상품명", "새엔진", "판정 이유", "근거 문구", "판정 메모", "못 읽은 자료", "대상 근거"] + check_ids
              + ["작업자", "작업자 사유", "일치", "기존 엔진", "기존 엔진 사유", "기존 일치"])
    if any("신규 방식" in r for r in rows):
        fields += ["신규 방식", "신규 일치", "신규 확신", "신규 경로", "신규 이유", "신규 비용", "내 판단"]
    return fields, rows


def mismatch_causes(results, workers, top=15):
    """작업자와 최종 판정이 다른 건을 '어느 유형의 어떤 판정 때문인지'로 묶어 센다 → [(건수, 원인, 예시 id들)]."""
    groups = {}
    for pid, r in results.items():
        wv = str((workers.get(pid) or {}).get("verdict") or "").upper()
        if not wv or wv == r.get("final"):
            continue
        keys = [f"{i['type']}: {_cut(_split_hold(i['reason'])[0], 60)}" for i in (r.get("explain") or {}).get("items") or [] if i.get("verdict") == r.get("final")][:1]
        for c in r.get("checks") or []:
            for f in c.get("findings") or []:
                if f.get("verdict") == r.get("final") and r.get("final") != "APPROVE" and not keys:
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
    widths = {"상품명": 40, "대상 문장": 50, "바뀐 유형": 45, "작업자 사유": 34, "구분": 22, "엔진 판정 이유": 70, "VIID": 16}
    for i, k in enumerate(xfields, 1):
        xs.column_dimensions[openpyxl.utils.get_column_letter(i)].width = widths.get(k, 14)
    if "일치" in xfields:  # 비교 시트: 다른 건(X)은 빨갛게, 긴 글은 줄바꿈
        from openpyxl.styles import Alignment
        col = xfields.index("일치")
        for row in xs.iter_rows(min_row=head + 1):
            if str(row[col].value or "") == "X":
                row[col].fill = PatternFill("solid", fgColor="F4B183")
                row[col].font = Font(bold=True, color="C00000")
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        xs.freeze_panes = xs.cell(row=head + 1, column=3)
    if xrows:
        xs.auto_filter.ref = f"A{head}:{openpyxl.utils.get_column_letter(len(xfields))}{head + len(xrows)}"


# ---- 엑셀 첫 시트 '검수결과': 상품 하나가 한 줄 ----

VERDICT_FILL = {"DROP": "F9D2D0", "REJECT": "FCE1CC", "HOLD": "FFF1C2", "APPROVE": "DDF0DC"}
VERDICT_INK = {"DROP": "9B1C13", "REJECT": "9A4308", "HOLD": "7A5200", "APPROVE": "1B6535"}
MAX_ITEMS = 4  # 한 상품에 이유가 많으면 무거운 것부터 이만큼만 (전부는 단건 화면과 CSV)
KEY_WIDTHS = {"판정": 10, "VIID": 14, "상품명": 32, "유형": 17, "이유와 근거": 56, "셀러에게 요청": 42, "사람이 확인할 것": 34, "참고": 36,
              "지난 판정": 10, "변화": 11, "작업자": 12, "일치": 9, "작업자 사유": 24}


def _quote_lines(quotes):
    """근거 문구들 → [[앞뒤를 포함한 글자, [그 안의 근거 문구], 위치, [왜 근거인지]]]. 같은 문장에서 나온 것은 한 줄로 합친다."""
    out = []
    for q in quotes:
        body = q.get("ctx") or q["q"]
        same = next((o for o in out if o[2] == q["where"] and q["q"] in o[0]), None)
        if same:
            same[1].append(q["q"])
            if q.get("why") and q["why"] not in same[3]:
                same[3].append(q["why"])
        else:
            out.append([body, [q["q"]], q["where"], [q["why"]] if q.get("why") else []])
    return out


def quote_text(x):
    """판정 이유 → 근거 문구 칸에 넣을 글자 (CSV용): 한 줄에 하나씩 [유형] "문구" ← 위치 · 까닭."""
    items = x.get("items") or x.get("passed") or []
    out = []
    for it in items[:6]:
        qs = it.get("quotes") or []
        out += [f"[{it['type']}] {ex.quote_line(q)}" for q in ex.merged(qs)]
        if not qs and x.get("items") and it.get("no_quote"):
            out.append(f"[{it['type']}] {it['no_quote']}")
    return "\n".join(dict.fromkeys(out))


def plain_missing(text):
    """못 읽은 자료 안내를 짧은 말로. '이미지 2장 중 1장 분석 안 됨, 0장 결과 못 읽음' → '이미지 2장 중 1장을 못 읽음'."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    t = re.sub(r"이미지 (\d+)장 중 (\d+)장 분석 안 됨, (\d+)장 결과 못 읽음", lambda m: f"이미지 {m[1]}장 중 {int(m[2]) + int(m[3])}장을 못 읽음", t)
    t = re.sub(r"첨부 서류 (\d+)건 중 (\d+)건만 파싱됨", lambda m: f"첨부 서류 {m[1]}건 중 {int(m[1]) - int(m[2])}건을 못 읽음", t)
    t = re.sub(r"첨부 서류 (\d+)건의 파싱 결과 없음", r"첨부 서류 \1건을 못 읽음", t)
    t = t.replace(" — 원인: ", "\n원인: ")
    t = re.sub(r"첨부 서류 (\d+)건을 항목별로 다시 읽지 못함( \([^()]*\))?", r"첨부 서류 \1건의 세부 항목을 못 읽음", t)
    return re.sub(r"상품 이해\(LLM\) 실패( \([^()]*\))?", "AI가 상품을 파악하지 못함", t)


def _split_hold(reason):
    """'…확인하지 못함 (까닭)' → ('…확인하지 못함', '까닭'). 까닭이 없으면 ''."""
    m = re.match(r"^(.*?(?:못함|필요))\s*\((.+)\)$", str(reason or ""), re.S)
    return (m[1], plain_missing(m[2])) if m else (str(reason or ""), "")


def _short_quote(body, qs, n=60):
    """긴 문장은 근거 문구 앞뒤만 남긴다."""
    body = re.sub(r"\s+", " ", body).strip()
    if len(body) <= n:
        return body
    at = max(0, min((body.find(q) for q in qs if q in body), default=0) - 14)
    cut = body[at:at + n]
    return ("…" if at else "") + cut.strip() + ("…" if at + n < len(body) else "")


_FILE_RE = re.compile(r"\((서류 \d+번) [^()]*\)")


def _asks(items):
    """셀러에게 보낼 요청. '빠진 서류 요청'처럼 뭉뚱그린 조치는 무엇이 빠졌는지 적힌 메모로 바꾼다 (단건 화면과 같은 말)."""
    out = []
    for it in items:
        act = str(it.get("action") or "")
        if it.get("verdict") not in ("DROP", "REJECT") or act in ("", "등록불가", "반려", "사람이 직접 확인"):
            continue
        exact = []
        for d in (str(d) for d in it.get("detail") or []):
            if "누락:" in d:
                exact.append(re.sub(r"^(.+?) 누락:\s*", r"\1 보완: ", d))
            elif "세트 중 하나 필요:" in d:
                exact.append("서류 세트 중 하나 제출\n" + "\n".join(p.strip() for p in d.split("세트 중 하나 필요:", 1)[1].split(" / ")))
        out += [_FILE_RE.sub(r"(\1)", t) for t in exact or [act]]
    return list(dict.fromkeys(out))


def _memo(items):
    """참고 칸: 확약서 대조 결과, 서류 판단, 품목표 판단만 짧게."""
    out = []
    for d in (str(d) for it in items for d in it.get("detail") or []):
        m = re.match(r"^(\S+확약서).*?와 상품 정보 대조:\s*(.*)$", d)
        if m:
            parts = [re.sub(r"\s*\(확약서.*$", "", p) for p in re.split(r",\s*(?=상품 번호|상품 목록|이 상품 번호|제조사|판매자명)", m[2]) if "대조 안 함" not in p]
            out.append(f"{m[1]} 대조: " + " · ".join(parts))
        elif re.match(r"MSDS (15번|성분|9번)|위험물판정시험결과서|물질별 함량기준", d):
            out.append(_cut(_FILE_RE.sub(r"(\1)", d), 110))
        elif d.startswith("위험물·유해물질(DG/TG) 확인:") and "서류로 검수" not in d:
            m = re.search(r"상품을 '([^']*)'", d)
            why = "품목표에서 검수 없이 승인" if "검수 없이 승인" in d else "위험물 품목 아님"
            out.append(f"위험물: '{m[1]}' → {why}" if m else why)
    return list(dict.fromkeys(out))[:4]


def key_row(row):
    """결과 한 건 → '검수결과' 시트의 한 줄. 긴 설명은 넣지 않는다 (전부는 단건 화면과 CSV).

    이유: [(유형, 이유, [(문장, [근거 문구], 꼬리말)])]. 자료를 못 읽어 생긴 보류는 이유가 아니라 '사람이 확인할 것'에 적는다."""
    x, final = row.get("_explain") or {}, row.get("새엔진", "")
    items, passed = x.get("items") or [], x.get("passed") or []
    main = [i for i in items if i.get("verdict") in ("DROP", "REJECT")] if final in ("DROP", "REJECT") else items or passed
    holds = [i for i in items if i.get("verdict") == "HOLD" and i not in main]
    causes, reasons = [plain_missing(p) for p in str(row.get("못 읽은 자료") or "").split(" / ") if p.strip()], []
    for it in main[:MAX_ITEMS]:
        reason, cause = _split_hold(it["reason"]) if it.get("verdict") == "HOLD" else (it["reason"], "")
        causes.append(cause)
        quotes = [(_short_quote(body, qs), qs, where.split(" (")[0] + (" · " + re.sub(r"\s*\(.*\)$", "", whys[0]) if whys else ""))
                  for body, qs, where, whys in _quote_lines([q for q in it.get("quotes") or [] if q.get("where") != ex.NOT_FOUND])][:3]
        reasons.append((it["type"], reason, quotes))
    if len(main) > MAX_ITEMS:
        reasons.append(("", f"그 밖에 {len(main) - MAX_ITEMS}개 유형", []))
    todo = list(dict.fromkeys(c for c in causes if c))
    todo += [f"{i['type']}: {_split_hold(i['reason'])[0]}" for i in holds[:2]] + ([f"그 밖에 {len(holds) - 2}개 유형도 확인 필요"] if len(holds) > 2 else [])
    if final == "HOLD" and not todo:
        todo = ["왼쪽 이유를 직접 확인"]
    out = {"판정": ex.VERDICT_KO.get(final, final), "VIID": row.get("VIID", ""), "상품명": row.get("상품명", ""), "_제품군": row.get("_ptype", ""),
           "유형": "\n".join(dict.fromkeys(t for t, _, _ in reasons if t)) or "해당 없음",
           "이유와 근거": reasons or [("", "검수유형에 해당하지 않음", [])],
           "셀러에게 요청": "\n".join(_asks(main)), "사람이 확인할 것": "\n".join(todo), "참고": "\n".join(_memo(main + (passed if main is not passed else [])))}
    for k in ("지난 판정", "작업자"):
        out[k] = ex.VERDICT_KO.get(row.get(k), row.get(k, ""))
    for k in ("변화", "일치", "작업자 사유", "내 판단"):
        out[k] = row.get(k, "")
    f = row.get("_forest_view")
    if f:  # 신규 방식 시트: 참고 칸에는 따른 기준·찾은 참고자료·확신 경로, 확신 칸에는 확률
        refs = list(dict.fromkeys(i["ref"] for i in main if i.get("ref")))[:2] + [str(x) for x in (f.get("refs") or [])[:2]]
        sets = [f"{s['kind']}: 서류 {'+'.join(s['files'])}번을 한 통으로" for s in f.get("doc_sets") or [] if len(s.get("files") or []) > 1]
        out["참고"] = "\n".join([_cut(x, 110) for x in sets + refs] + ([f.get("route")] if f.get("route") else []))
        out["확신"] = "" if f.get("confidence") is None else f"{f['confidence']:.2f}"
        if f.get("need_human"):
            out["사람이 확인할 것"] = "\n".join(x for x in (out["사람이 확인할 것"], "AI가 판정을 확신하지 못함 → 사람 확인") if x)
        if f.get("error"):
            out["판정"], out["사람이 확인할 것"] = "", "신규 방식으로 판정하지 못함"
    return out


def forest_rows(rows):
    """신규 방식 시트의 줄: 기존 줄에서 판정·이유만 신규 방식 것으로 바꾼다. 신규 방식 결과가 하나도 없으면 []."""
    if not any((r.get("_forest") or {}).get("final") for r in rows):
        return []
    out = []
    for r in rows:
        f = r.get("_forest") or {"error": "신규 방식 결과 없음"}
        n = dict(r)
        if f.get("final"):
            n.update({"새엔진": f["final"], "_explain": fr.to_explain(f)})
            n["일치"] = ("O" if r.get("작업자") == f["final"] else "X") if r.get("작업자") else ""
        else:
            n.update({"새엔진": "", "일치": "", "_explain": {"items": [{"type": "신규 방식", "verdict": "HOLD", "quotes": [],
                                                                        "reason": "판정하지 못함: " + str(f.get("error") or "까닭 모름")}], "passed": []}})
        n["_forest_view"] = f
        n["못 읽은 자료"] = ""  # 읽지 못한 자료는 신규 방식이 이유에 직접 적는다
        out.append(n)
    return out


def scored(rows):
    """일치율을 낼 줄: 작업자 판정이 있고, '내 판단'으로 빼지 않았고, 판정이 나온 것."""
    return [r for r in rows if r.get("작업자") and r.get("일치") and not r.get("내 판단")]


def key_fields(rows):
    fields = ["판정", "VIID", "상품명", "유형", "이유와 근거", "셀러에게 요청", "사람이 확인할 것", "참고"]
    if any("지난 판정" in r for r in rows):
        fields[1:1] = ["지난 판정", "변화"]
    if any(r.get("작업자") for r in rows):
        fields += ["작업자", "일치", "작업자 사유"]
    if any(r.get("_forest_view") for r in rows):
        fields.append("확신")
    if any(r.get("작업자") for r in rows) and any(r.get("_forest") for r in rows):
        fields.append("내 판단")   # 사람이 적는 칸: 보류 / 작업자 틀림 (적으면 일치율에서 빠진다)
    return fields


def _safe(text):
    """엑셀에 못 들어가는 제어 문자를 빼고 길이를 막는다. '='로 시작하는 글자는 수식이 되지 않게 한다."""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(text or ""))[:8000]
    return "'" + text if text[:1] == "=" else text


def _reason_parts(reasons):
    """이유 칸 → [(글자, 모양)]. 모양: b 유형·이유, q 근거 문장, h 근거 문구(빨강), g 위치(회색). 이유가 하나면 유형 이름은 옆 칸에 있으니 뺀다."""
    out = []
    for n, (typ, reason, quotes) in enumerate(reasons):
        out.append((("\n" if n else "") + (f"[{typ}] " if typ and len(reasons) > 1 else "") + reason, "b"))
        for body, qs, tail in quotes:
            out.append(("\n“", "q"))
            at = 0
            for m in re.finditer("|".join(re.escape(q) for q in sorted(qs, key=len, reverse=True)), body):
                out += [(body[at:m.start()], "q"), (m.group(0), "h")]
                at = m.end()
            out += [(body[at:] + "”", "q"), ("  " + tail, "g")]
    merged = []  # 빈칸뿐인 조각은 엑셀이 '손상된 파일'로 보므로 앞 조각에 붙인다
    for t, k in out:
        if t and (not t.strip() or (merged and merged[-1][1] == k)) and merged:
            merged[-1] = (merged[-1][0] + t, merged[-1][1])
        elif t:
            merged.append((t, k))
    return merged


def _rich(parts, styles):
    """[(글자, 모양)] → 한 칸 안에서 글자 모양이 다른 값. 엑셀 도구 판이 낮으면 그냥 글자로."""
    plain = _safe("".join(t for t, _ in parts))
    try:
        from openpyxl.cell.rich_text import CellRichText, TextBlock
        from openpyxl.cell.text import InlineFont
    except ImportError:
        return plain
    if len(parts) < 2:
        return plain
    return CellRichText(*(TextBlock(InlineFont(rFont=FONT, **styles[k]), re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t)) for t, k in parts))


FONT = "맑은 고딕"
_RICH = {"b": {"sz": 10, "color": "1F2933"}, "q": {"sz": 9, "color": "4B5563"}, "h": {"sz": 9, "color": "C00000", "b": True}, "p": {"sz": 9, "color": "1B6535", "b": True}, "g": {"sz": 9, "color": "8A94A0"}}


def _lines_needed(text, width):
    """칸 너비에서 몇 줄이 되는지 어림 (맑은 고딕 10 기준: 한글 한 자가 1.75칸쯤)."""
    n = 0
    for line in str(text or "").split("\n"):
        w = sum(1.75 if ord(c) > 0x2000 else 0.95 for c in line)
        n += max(1, int(-(-w // max(1, int(width) - 2))))
    return n


def _key_sheet(ws, rows, openpyxl, label=""):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    letter = openpyxl.utils.get_column_letter
    fields = key_fields(rows)
    counts = {}
    for r in rows:
        counts[r.get("새엔진", "")] = counts.get(r.get("새엔진", ""), 0) + 1
    title = (f"{label}   |   " if label else "") + f"전체 {len(rows)}건   |   " + "   ".join(f"{ex.VERDICT_KO.get(k, k)} {counts[k]}" for k in ("DROP", "REJECT", "HOLD", "APPROVE") if counts.get(k))
    work = scored(rows)
    if work:
        same = sum(1 for r in work if r.get("일치") == "O")
        title += f"   |   작업자와 일치 {same}/{len(work)} ({same / len(work) * 100:.0f}%)"
        held = sum(1 for r in rows if r.get("작업자") and r.get("내 판단"))
        title += f"   |   내 판단으로 뺀 것 {held}건" if held else ""
    ws["A1"] = title
    ws["A1"].font = Font(name=FONT, bold=True, size=12, color="1F2933")
    ws["A1"].alignment = Alignment(vertical="center")
    ws.row_dimensions[1].height = 30
    line = Border(bottom=Side(style="thin", color="DDE2E8"))
    for i, k in enumerate(fields, 1):
        c = ws.cell(2, i, k)
        c.font, c.fill = Font(name=FONT, bold=True, size=10, color="3B4754"), PatternFill("solid", fgColor="EEF1F5")
        c.border = Border(top=Side(style="thin", color="B8C1CC"), bottom=Side(style="thin", color="B8C1CC"))
        c.alignment = Alignment(horizontal="center" if k in _MID else "left", vertical="center", indent=0 if k in _MID else 1)
        ws.column_dimensions[letter(i)].width = KEY_WIDTHS.get(k, 14)
    ws.row_dimensions[2].height = 24
    code = {v: k for k, v in ex.VERDICT_KO.items()}
    for no, r in enumerate(rows, 3):
        key, need = key_row(r), 1
        for i, k in enumerate(fields, 1):
            v, plain, c = key.get(k, ""), None, ws.cell(no, i)
            font = dict(name=FONT, size=10, color="1F2933")
            if k == "이유와 근거":
                parts = _reason_parts(v)
                if r.get("새엔진") == "APPROVE":  # 통과한 문구는 빨강이 아니라 초록
                    parts = [(t, "p" if m == "h" else m) for t, m in parts]
                plain, v = "".join(t for t, _ in parts), _rich(parts, _RICH)
            elif k == "상품명" and key["_제품군"]:
                parts = [(_safe(v) or "상품명 없음", "b"), ("\n" + key["_제품군"], "g")]
                plain, v = "".join(t for t, _ in parts), _rich(parts, _RICH)
            elif k == "VIID" and re.fullmatch(r"[1-9]\d{0,14}", str(v)):
                v, c.number_format = int(v), "0"  # 숫자로 넣어야 '텍스트로 저장된 숫자' 표시가 안 붙는다
            else:
                v = _safe(v)
            if k in ("참고", "작업자 사유") or v == "해당 없음":
                font.update(size=9, color="6B7785")
            elif k == "사람이 확인할 것":
                font.update(color="9A4308")
            elif k in ("판정", "지난 판정", "작업자") and code.get(v) in VERDICT_FILL:
                font.update(bold=k == "판정", color=VERDICT_INK[code[v]])
                if k == "판정":
                    c.fill = PatternFill("solid", fgColor=VERDICT_FILL[code[v]])
            elif k == "일치" and v == "X":
                font.update(bold=True, color="C00000")
            need = max(need, _lines_needed(plain if plain is not None else v, KEY_WIDTHS.get(k, 14)))
            c.value, c.font, c.border = v, Font(**font), line
            c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center" if k in _MID else "left", indent=0 if k in _MID else 1)
        ws.row_dimensions[no].height = min(400, 14.5 * need + 12)
    ws.freeze_panes = ws.cell(3, fields.index("상품명") + 2)
    ws.auto_filter.ref = f"A2:{letter(len(fields))}{max(3, len(rows) + 2)}"
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation, ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = "landscape", 1, 0
    ws.sheet_properties.pageSetUpPr = openpyxl.worksheet.properties.PageSetupProperties(fitToPage=True)
    ws.print_title_rows = "2:2"


_MID = ("판정", "VIID", "지난 판정", "변화", "작업자", "일치", "확신", "내 판단")


# ---- '요약' 시트: 판정별 건수, 작업자와 일치율, 유형별 판정, 자주 나온 이유 ----
def summary_data(results, rows, workers=None):
    """요약 시트에 쓸 숫자. rows는 build_rows의 행 (작업자 결과가 붙어 있으면 일치율과 다른 건의 원인도 낸다)."""
    names, by_type, top = {}, {}, {}
    for pid, r in results.items():
        for c in r.get("checks") or []:
            if str(c.get("check", "")).startswith("ALL"):
                continue
            names[c["check"]] = c.get("name") or c["check"]
            t = by_type.setdefault(c["check"], {})
            v = c.get("verdict") or "NA"
            t[v] = t.get(v, 0) + 1
        for it in (r.get("explain") or {}).get("items") or []:
            top.setdefault((it["type"], _split_hold(it["reason"])[0] if it.get("verdict") == "HOLD" else it["reason"], it.get("verdict", "")), []).append(pid)
    work, by_final = scored(rows), {}
    for r in work:
        b = by_final.setdefault(r.get("새엔진", ""), [0, 0])
        b[0] += 1
        b[1] += r.get("일치") == "O"
    applied = next((r.get("applied") for r in results.values() if r.get("applied")), "")
    return {"applied": applied, "total": len(rows), "finals": {k: sum(1 for r in rows if r.get("새엔진") == k) for k in ("DROP", "REJECT", "HOLD", "APPROVE")},
            "missing": sum(1 for r in rows if r.get("못 읽은 자료")), "types": [(names[k], by_type[k]) for k in names],
            "top": sorted(top.items(), key=lambda kv: -len(kv[1]))[:12],
            "work": (len(work), sum(1 for r in work if r.get("일치") == "O")), "by_final": by_final,
            "causes": mismatch_causes(results, workers, 8) if workers else [], "forest": forest_summary(rows)}


def forest_summary(rows, cost=None):
    """요약 시트의 신규 방식 칸: 사람-신규·사람-기존 일치율, 판정 건수, 유형별 일치, AI 비용. 신규 방식 결과가 없으면 None."""
    frows = forest_rows(rows)
    if not frows:
        return None
    order = ("DROP", "REJECT", "HOLD", "APPROVE")
    old, new = scored(rows), scored(frows)
    hit = lambda rs: sum(1 for r in rs if r.get("일치") == "O")
    by_type = {}
    for r, n in zip(rows, frows):
        if not (r.get("작업자") and not r.get("내 판단")):
            continue
        its = (n.get("_explain") or {}).get("items") or (r.get("_explain") or {}).get("items") or []  # 신규 방식이 붙인 유형 먼저 (수정 208)
        t = by_type.setdefault(its[0]["type"] if its else "해당 유형 없음", [0, 0, 0, 0])
        t[0] += 1
        t[1] += n.get("일치") == "O"
        t[2] += r.get("일치") == "O"
        t[3] += not n.get("일치")
    fs = [r.get("_forest") for r in rows if r.get("_forest")]
    cross, bands = {}, {}   # 어긋난 방향 (신규 판정, 작업자 판정) → 건수 / 확신 구간 → [건수, 일치] (수정 208)
    for r, n in zip(rows, frows):
        if n.get("일치") not in ("O", "X") or n.get("내 판단"):
            continue
        if n["일치"] == "X":
            k = (n.get("새엔진", ""), n.get("작업자", ""))
            cross[k] = cross.get(k, 0) + 1
        p = (r.get("_forest") or {}).get("confidence")
        b = bands.setdefault("확신 없음" if not isinstance(p, (int, float)) else "0.8 이상" if p >= 0.8 else "0.35 ~ 0.8" if p >= 0.35 else "0.35 미만", [0, 0])
        b[0] += 1
        b[1] += n["일치"] == "O"
    steps = None   # 단계 방식 (수정 209): 단계표로 걸은 판정이 작업자·숲 보기 판정과 얼마나 같은지, 어느 단계가 의심됐는지
    ss = [(r, r["_forest"]["steps"]) for r in rows if (r.get("_forest") or {}).get("steps")]
    if ss:
        graded = [(r, x) for r, x in ss if r.get("작업자") and not r.get("내 판단")]
        by_step = {}   # (유형, 단계, 물음) → [의심 간 상품 수, 그중 신규 판정이 작업자와 어긋난 수]
        miss = lambda r: bool(r.get("작업자")) and not r.get("내 판단") and r["_forest"].get("final") != r.get("작업자")
        for r, x in ss:
            for k in dict.fromkeys((d.get("name") or d["type"], d["step"], d.get("q", "")) for d in x.get("doubts") or []):
                b = by_step.setdefault(k, [0, 0])
                b[0] += 1
                b[1] += miss(r)
        with_d, without = [r for r, x in graded if x.get("doubts")], [r for r, x in graded if not x.get("doubts")]
        steps = {"mode": ss[0][1].get("mode", ""), "n": len(ss), "same": sum(1 for r, x in ss if x.get("final") == r["_forest"].get("final")),
                 "graded": len(graded), "hit": sum(1 for r, x in graded if x.get("final") == r.get("작업자")),
                 "doubt": sum(1 for _, x in ss if x.get("doubts")), "asked": sum(int(x.get("asked") or 0) for _, x in ss),
                 "by_step": sorted(by_step.items(), key=lambda kv: -kv[1][0])[:25],
                 "split": [("의심 단계가 있는 상품", len(with_d), sum(1 for r in with_d if not miss(r))), ("의심 단계가 없는 상품", len(without), sum(1 for r in without if not miss(r)))]}
    if cost is None:
        cost = cb.summary_now() or cb.summary_from(fs, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "local", "forest", "cost.json"))
    return {"new": (len(new), hit(new)), "old": (len(old), hit(old)), "failed": sum(1 for n in frows if not n.get("새엔진")),
            "held": sum(1 for r in rows if r.get("작업자") and r.get("내 판단")),
            "finals": {k: (sum(1 for n in frows if n.get("새엔진") == k), sum(1 for r in rows if r.get("새엔진") == k),
                           sum(1 for r in rows if r.get("작업자") == k)) for k in order},
            "cross": sorted(cross.items(), key=lambda kv: -kv[1]), "bands": [(k, bands[k]) for k in ("0.8 이상", "0.35 ~ 0.8", "0.35 미만", "확신 없음") if k in bands],
            "by_type": sorted(by_type.items(), key=lambda kv: -kv[1][0]), "human": sum(1 for f in fs if f.get("need_human")),
            "again": sum(1 for f in fs if f.get("first")), "cost": cost, "steps": steps, "gate": gate_summary(rows)}


def gate_summary(rows, krw=1400.0):
    """문지기와 글자 읽기 비교의 숫자 (수정 224) → dict 또는 None. 켜기 전에 '걸렀다면 무엇을 놓쳤을까'를 본다."""
    fs = [(r, r["_forest"]) for r in rows if isinstance(r.get("_forest"), dict)]
    gs = [(r, f, f["gate"]) for r, f in fs if isinstance(f.get("gate"), dict)]
    os_ = [f["ocr"] for _, f in fs if isinstance(f.get("ocr"), dict)]
    if not gs and not os_:
        return None
    out = {"mode": gs[0][2].get("mode", "") if gs else "", "n": len(gs)}
    bad = lambda f: f.get("final") in ("REJECT", "DROP", "HOLD")
    wbad = lambda r: r.get("작업자") in ("REJECT", "DROP") and not r.get("내 판단")
    skip = [(r, f, g) for r, f, g in gs if g.get("would_skip") or (g.get("mode") == "on" and not g.get("passed"))]
    usd = lambda f: sum(float((v or {}).get("usd") or 0) for k, v in (f.get("cost") or {}).items() if k in ("judge", "sure", "relook") and isinstance(v, dict))
    out.update({"skip": len(skip), "skip_bad": sum(1 for _, f, g in skip if bad(f) and not g.get("hit_always")),
                "skip_bad_common": sum(1 for _, f, g in skip if bad(f) and g.get("hit_always")),
                "skip_worker": sum(1 for r, _, _ in skip if wbad(r)),
                "skip_ids": [str(r.get("VIID", "")) for r, f, g in skip if (bad(f) and not g.get("hit_always")) or wbad(r)][:20],
                "narrow": sum(1 for _, _, g in gs if g.get("passed") and g.get("cut")),
                "missed": sum(1 for _, _, g in gs if g.get("passed") and g.get("missed")),
                "missed_types": sorted({k for _, _, g in gs for k in g.get("missed") or []}),
                "asked": sum(int(g.get("asked") or 0) for _, _, g in gs),
                "saved": round(sum(usd(f) for _, f, _ in skip) * krw)})
    by, kinds = {}, {}
    for _, _, g in gs:
        for k, v in (g.get("types") or {}).items():
            b = by.setdefault(k, [0, 0, 0])   # 통과, 뺌, 뺀 것 중 실제로 걸림
            b[0 if v.get("pass") else 1] += 1
            b[2] += k in (g.get("missed") or [])
            kinds[v.get("by", "")] = kinds.get(v.get("by", ""), 0) + 1
    out["by_type"], out["by_signal"] = sorted(by.items()), sorted(kinds.items(), key=lambda kv: -kv[1])
    if os_:
        tot = lambda k: sum(int(o.get(k) or 0) for o in os_)
        c = [o.get("cloud") or {} for o in os_]
        out["ocr"] = {"engine": next((o["engine"] for o in os_ if o.get("engine")), ""), "why": next((o["why"] for o in os_ if o.get("why")), ""),
                      "images": tot("images"), "same": tot("same"), "miss": tot("miss"), "reread": tot("reread"), "blind": tot("blind"),
                      "secs": round(sum(float(o.get("secs") or 0) for o in os_), 1), "examples": [m for o in os_ for m in o.get("missed") or []][:10],
                      "cloud_images": sum(int(x.get("images") or 0) for x in c), "cloud_miss": sum(int(x.get("miss") or 0) for x in c),
                      "cloud_secs": round(sum(float(x.get("secs") or 0) for x in c), 1), "cloud_error": next((x["error"] for x in c if x.get("error")), "")}
    return out


def _summary_sheet(ws, d, openpyxl):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    thin, at = Border(bottom=Side(style="thin", color="DDE2E8")), [1]
    order = ("DROP", "REJECT", "HOLD", "APPROVE")

    def put(values, bold=False, head=False, ink=None):
        for i, v in enumerate(values, 1):
            c = ws.cell(at[0], i, _safe(v) if isinstance(v, str) else v)
            c.font = Font(name=FONT, size=10, bold=bold or head, color="3B4754" if head else ink if ink and i == 1 else "1F2933")
            c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="left" if i == 1 or values[i - 1] == values[-1] and len(str(v)) > 14 else "center", indent=int(i == 1))
            c.border = thin
            if head:
                c.fill = PatternFill("solid", fgColor="EEF1F5")
        ws.row_dimensions[at[0]].height = 14.5 * max(_lines_needed(v, W[i]) for i, v in enumerate(values)) + 7
        at[0] += 1

    def title(t):
        at[0] += at[0] > 1
        c = ws.cell(at[0], 1, t)
        c.font = Font(name=FONT, size=12, bold=True, color="1F2933")
        ws.row_dimensions[at[0]].height = 24
        at[0] += 1

    W = (56, 16, 16, 16, 16, 12)
    for col, w in zip("ABCDEF", W):
        ws.column_dimensions[col].width = w
    if d.get("applied"):  # 이 결과를 만든 도구의 적용 상태 (수정 176)
        bad = "오래됨" in d["applied"] or "코드 다름" in d["applied"]
        put([d["applied"]], bold=bad, ink="B42318" if bad else None)
    f = d.get("forest")
    if f:  # 신규 방식(숲 보기)을 같이 돌렸을 때 (수정 180)
        pct = lambda a, b: f"{b / a * 100:.0f}%" if a else "-"
        # 신규 방식을 돌렸으면 다음 수정을 정하는 데 쓰는 것만 적는다 (수정 208): 일치율, 살필 것, 어긋난 방향, 확신 구간, 유형별 일치, 비용
        if f["new"][0]:
            title("사람(작업자)과 비교")
            put(["", "일치", "전체", "일치율"], head=True)
            put(["사람 - 신규", f["new"][1], f["new"][0], pct(*f["new"])], bold=True)
            if f["held"]:
                put([f"'내 판단'을 적어 채점에서 뺀 상품", f["held"], "", ""])
        if f["failed"]:
            put(["신규 방식으로 판정하지 못한 상품 (사람 - 신규에서 빠짐)", f["failed"], "", ""], ink="B42318")
        put([f"자료를 다 읽지 못한 상품 {d['missing']}건 · 확신이 낮아 다시 본 상품 {f['again']}건 · 사람 확인으로 넘긴 상품 {f['human']}건 · 전체 {d['total']}건"])
        if f.get("cross"):
            title("어긋난 건 (신규 판정 → 작업자 판정)")
            put(["신규", "작업자", "건수"], head=True)
            for (a, b), cnt in f["cross"]:
                put([ex.VERDICT_KO.get(a, a or "-"), ex.VERDICT_KO.get(b, b or "-"), cnt])
        if f.get("bands"):
            title("확신 구간별 일치")
            put(["확신", "건수", "일치", "일치율"], head=True)
            for name, (cnt, ok) in f["bands"]:
                put([name, cnt, ok, pct(cnt, ok)])
        sp = f.get("steps")
        if sp:  # 단계 방식 (수정 209)
            title("단계 방식 (" + ("기록만: 판정에는 쓰지 않음" if sp["mode"] == "record" else "판정에 씀") + ")")
            put(["", "같음", "전체", "비율"], head=True)
            put(["단계표로 걸은 판정 = 작업자", sp["hit"], sp["graded"], pct(sp["graded"], sp["hit"])], bold=True)
            put(["단계표로 걸은 판정 = 숲 보기 판정", sp["same"], sp["n"], pct(sp["n"], sp["same"])])
            put([f"의심 가는 단계가 있는 상품 {sp['doubt']}건 · 판단 전용 AI에 물은 단계 {sp['asked']}개"])
            put(["의심 단계와 신규 판정", "건수", "작업자와 일치", "일치율"], head=True)
            for name, cnt, ok in sp.get("split") or []:
                put([name, cnt, ok, pct(cnt, ok)])
            if sp["by_step"]:
                put(["의심 간 단계", "건수", "그중 어긋남", "물음"], head=True)
                for (name, step, q), (cnt, bad) in sp["by_step"]:
                    put([f"{name} {step}", cnt, bad, q])
        gt = f.get("gate")
        if gt:  # 문지기와 글자 읽기 비교 (수정 224). 켜도 되는지 보는 숫자
            if gt.get("n"):
                title("문지기 (" + {"record": "기록만: 판정에는 쓰지 않음", "on": "판정에 씀"}.get(gt["mode"], gt["mode"]) + ")")
                put(["", "건수", "", "기준"], head=True)
                put(["판정 AI를 부르지 않" + ("은" if gt["mode"] == "on" else "았을") + " 상품", gt["skip"], pct(gt["n"], gt["skip"]), ""], bold=True)
                put(["  그중 실제 판정이 걸린 것 (놓쳤을 상품)", gt["skip_bad"], "", "0이어야 켠다"], bold=True)
                put(["  그중 공통 유형에서 걸린 것", gt["skip_bad_common"], "", "공통은 늘 보므로 놓친 것이 아님"])
                put(["  그중 작업자가 반려·등록불가", gt["skip_worker"], "", "0에 가까워야 한다"])
                if gt["skip_ids"]:
                    put(["  살필 상품 번호", ", ".join(gt["skip_ids"])])
                put(["유형을 줄여 보" + ("낸" if gt["mode"] == "on" else "냈을") + " 상품", gt["narrow"]])
                put(["  그중 뺀 유형에서 실제로 걸린 것", gt["missed"], ", ".join(gt["missed_types"]), "0이어야 켠다"], bold=True)
                put(["판단 전용 AI에 물은 수", gt["asked"]])
                put(["걸렀을 상품의 판정·확신·다시 보기 값 (아꼈을 금액)", f"{gt['saved']:,}원"])
                put(["유형", "통과", "뺌", "뺀 것 중 실제로 걸림"], head=True)
                for k, (a, b, c) in gt["by_type"]:
                    put([k, a, b, c])
                put(["통과·뺌을 정한 신호: " + ", ".join(f"{dict(doc='서류 있음', code='낱말', embed='가이드와 가까움', d2='판단 AI', none='묻지 못해 통과', rule='설정 없음').get(k, k)} {v}" for k, v in gt["by_signal"])])
            oc = gt.get("ocr")
            if oc:
                title("글자 읽기 비교 (기록만): 컴퓨터 OCR에 맡겼다면")
                if not oc["engine"]:
                    put([f"컴퓨터 OCR을 쓰지 못함: {oc['why']}"])
                else:
                    put(["", "장수", "", "기준"], head=True)
                    put([f"OCR로 읽어 본 이미지 ({oc['engine']})", oc["images"], f"{oc['secs']}초"])
                    put(["  판정을 가르는 낱말·숫자가 AI가 읽은 것과 같음", oc["same"], pct(oc["images"], oc["same"])], bold=True)
                    put(["  AI만 읽은 낱말·숫자가 있음", oc["miss"]])
                    put(["  다시 읽혔을 이미지 (잘 못 읽음 또는 중요한 내용)", oc["reread"], pct(oc["images"], oc["reread"]), "적을수록 싸다"])
                    put(["  놓쳤는데 다시 읽을 신호도 없던 이미지", oc["blind"], "", "0에 가까워야 켠다"], bold=True)
                    for m in oc["examples"]:
                        put(["    " + m])
                if oc["cloud_images"] or oc["cloud_error"]:
                    put([f"클라우드 글자 읽기로 읽어 본 이미지", oc["cloud_images"], f"{oc['cloud_secs']}초"])
                    put(["  AI만 읽은 낱말·숫자가 있음", oc["cloud_miss"]])
                    if oc["cloud_error"]:
                        put([f"  클라우드 글자 읽기 오류: {oc['cloud_error']}"])
        if f["by_type"]:
            title("유형별 일치 (신규 방식이 붙인 첫 유형 기준)")
            put(["유형", "건수", "사람 - 신규"], head=True)
            for name, (cnt, a, b, miss) in f["by_type"][:14]:
                put([name, cnt, f"{a}/{cnt - miss}"])
        c = f.get("cost")
        if c:
            title("AI 비용")
            put(["단계", "모델", "호출 수", "금액"], head=True)
            for row in c["rows"]:
                put(list(row))
            t = c.get("text") or {}
            put(["이번 실행 합계", f"{c['items']}건" if c.get("items") else "", "", t.get("run", "")] + ([f"건당 {t['per_item']}"] if c.get("per_item") is not None else []), bold=True)
            put(["누적", f"오늘 {t.get('today', '')}", f"이번 달 {t.get('month', '')}", f"전체 {t.get('all', '')}"], bold=True)
            for note in c.get("notes") or []:
                put([note])
            put(["저장해 둔 답을 다시 쓴 것은 0원. 금액은 설정 파일의 단가와 환율로 낸 어림값"])
        ws.sheet_view.showGridLines = False
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr = openpyxl.worksheet.properties.PageSetupProperties(fitToPage=True)
        return
    title("판정")
    put(["판정", "건수", "비율"], head=True)
    for k in order:
        put([ex.VERDICT_KO[k], d["finals"][k], f"{d['finals'][k] / d['total'] * 100:.0f}%" if d["total"] else "-"], ink=VERDICT_INK[k])
    put(["전체", d["total"], ""], bold=True)
    if d["missing"]:
        put(["그중 이미지·서류를 다 읽지 못한 상품", d["missing"], ""])
    n, same = d["work"]
    if n:
        title("작업자 결과와 일치 (기존 도구, 판정별)" if f else "작업자 결과와 일치")
        put(["엔진 판정", "건수", "일치", "일치율", "불일치율"], head=True)
        for k in order:
            if k in d["by_final"]:
                a, b = d["by_final"][k]
                put([ex.VERDICT_KO[k], a, b, f"{b / a * 100:.0f}%", f"{(a - b) / a * 100:.0f}%"], ink=VERDICT_INK[k])
        put(["전체", n, same, f"{same / n * 100:.0f}%", f"{(n - same) / n * 100:.0f}%"], bold=True)
        if d["causes"]:
            title("작업자와 다른 이유 (많은 순)")
            put(["이유", "건수", "엔진", "작업자", "예시"], head=True)
            for cnt, key, ids in d["causes"]:
                m = re.match(r"엔진 (\w+) / 작업자 (\w+) \| (.*)$", key, re.S)
                put([m[3], cnt, ex.VERDICT_KO.get(m[1], m[1]), ex.VERDICT_KO.get(m[2], m[2]), str(ids[0])] if m else [key, cnt, "", "", str(ids[0])])
    title("검수유형별 판정")
    put(["검수유형", "등록불가", "반려", "보류", "승인", "해당 없음"], head=True)
    for name, t in d["types"]:
        put([name] + [t.get(k, 0) or "-" for k in order + ("NA",)])
    if d["top"]:
        title("자주 나온 이유")
        put(["유형과 이유", "건수", "판정", "예시"], head=True)
        for (typ, reason, v), ids in d["top"]:
            put([f"{typ}: {_cut(reason, 90)}", len(ids), ex.VERDICT_KO.get(v, v), str(ids[0])])
    ws.sheet_view.showGridLines = False
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr = openpyxl.worksheet.properties.PageSetupProperties(fitToPage=True)


def _workers(workers):
    """작업자 결과를 {id: {"verdict", "reason"}} 모양으로 맞춘다. 값이 글자('APPROVE')만 와도, 목록([{id, verdict}])으로 와도 받는다."""
    if isinstance(workers, (list, tuple)):
        workers = {str(w.get("id") or w.get("VIID") or w.get("viid")): w for w in workers if isinstance(w, dict)}
    out = {}
    for k, w in (workers or {}).items():
        if isinstance(w, dict):
            v = w.get("verdict") or w.get("작업자") or w.get("판정") or ""
            out[str(k).strip()] = dict(w, verdict=v, reason=w.get("reason") or w.get("작업자 사유") or w.get("사유") or "")
        elif w:
            out[str(k).strip()] = {"verdict": str(w), "reason": ""}
    return out


def write_results(path, results, products=None, workers=None, extra=None):
    """결과 → 결과표 파일. 다른 화면의 '엑셀 다운로드'에서 이 한 줄만 부르면 같은 모양으로 나온다.

    results: 판정 결과 목록 또는 {id: 결과}. explain이 채워져 있으면 products 없이도 근거가 나온다.
    workers: 작업자 결과 {id: {"verdict", "reason"}} (값이 'APPROVE' 같은 글자만 와도 됨). 넘기면 '검수결과' 시트에
             작업자·일치·작업자 사유 열이, '요약' 시트에 일치율과 다른 이유가 붙는다. **안 넘기면 없다.**
    extra: 화면이 따로 만들던 시트를 그대로 더 넣을 때 [(시트 이름, 요약 줄 목록, 열 이름, 행 목록)]."""
    if not isinstance(results, dict):
        results = {str(r.get("id")): r for r in results}
    workers = _workers(workers)
    fields, rows = build_rows(results, products, workers)
    sheets = list(extra or [])
    try:
        summary = summary_data(results, rows, workers)
    except Exception as e:
        print(f"요약 숫자를 내지 못함: {type(e).__name__}: {e}")
        summary = None
    try:  # 판단 전용 AI 비교 기록이 있으면 시트 하나 더 (없으면 안 생김)
        from . import decision2
        ds = decision2.sheet(results, products, workers)
        if ds:
            sheets.append(ds)
    except Exception as e:
        print(f"디시전2 비교 시트를 만들지 못함: {type(e).__name__}: {e}")
    return write(path, fields, rows, sheets, summary)


def write(path, fields, rows, extra=None, summary=None):
    """CSV를 쓰고, openpyxl이 있으면 같은 이름의 .xlsx도 쓴다. 쓴 파일 목록을 돌려준다.

    extra: [(시트 이름, 요약 줄 목록, 열 이름, 행 목록)]. 엑셀에 시트로 더 넣는다 (CSV에는 안 들어감)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    base = os.path.splitext(path)[0]
    written = []
    with open(base + ".csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    written.append(base + ".csv")
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill
    except ImportError:
        return written
    wb = openpyxl.Workbook()
    top = wb.active
    top.title = "검수결과"
    try:
        frows = forest_rows(rows)
    except Exception as e:
        frows = []
        print(f"신규 방식 시트를 만들지 못함: {type(e).__name__}: {e}")
    work = any(r.get("작업자") for r in rows)
    if frows:  # 신규 방식을 같이 돌렸으면 같은 모양의 시트 두 개 (수정 180). 작업자 결과가 있으면 '사람-신규', '사람-기존'
        top.title = "사람-신규" if work else "신규 방식"
        try:
            _key_sheet(top, frows, openpyxl, "신규 방식")
        except Exception as e:
            top["A1"] = f"신규 방식 시트를 만들지 못함: {type(e).__name__}: {e}"
            print(top["A1"].value)
    # 탭은 둘만 (수정 221): 사람이 보는 탭(사람-신규)과 요약. 기존 도구의 판정은 같은 이름의 CSV에 그대로 있다.
    # 예전처럼 기존 도구 탭과 추가 탭도 넣으려면 환경 변수 ONBOARD_EXCEL_TABS=all
    two = bool(frows) and os.environ.get("ONBOARD_EXCEL_TABS", "").lower() != "all"
    if not two:
        if frows:
            top = wb.create_sheet("사람-기존" if work else "검수결과")
        try:  # 시트에서 문제가 나도 CSV는 남는다
            _key_sheet(top, rows, openpyxl, "기존 도구" if frows else "")
        except Exception as e:
            top["A1"] = f"핵심 시트를 만들지 못함: {type(e).__name__}: {e} (같은 이름의 CSV를 보세요)"
            print(top["A1"].value)
    if summary:
        try:
            _summary_sheet(wb.create_sheet("요약"), summary, openpyxl)
        except Exception as e:
            print(f"엑셀 '요약' 시트를 만들지 못함: {type(e).__name__}: {e}")
    fill = {"DROP": "F8CBAD", "REJECT": "FCE4D6", "HOLD": "FFF2CC", "APPROVE": "E2EFDA",
            "새로 틀림": "F4B183", "새로 맞음": "A9D08E"}
    fill.update({ex.VERDICT_KO[k]: v for k, v in list(fill.items()) if k in ex.VERDICT_KO})
    for title, lines, xfields, xrows in ([] if two else extra or []):
        try:  # 추가 시트에서 문제가 나도 검수결과 시트는 저장한다
            _extra_sheet(wb, title, lines, xfields, xrows, fill, openpyxl, Font, PatternFill)
        except Exception as e:
            print(f"엑셀 '{title}' 시트를 만들지 못함: {type(e).__name__} (검수결과 시트와 CSV는 그대로 저장)")
    wb.active = 0
    wb.save(base + ".xlsx")
    written.append(base + ".xlsx")
    return written
