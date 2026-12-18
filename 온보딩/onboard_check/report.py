"""제품별 결과표: 새 엔진 판정, 유형별 판정, 짧은 판정 이유, 대상으로 본 근거, 작업자 결과와 일치 여부.

엑셀에서 바로 열리도록 CSV(utf-8-sig)를 쓰고, openpyxl이 있으면 .xlsx도 쓴다.
.xlsx의 첫 시트 '검수결과'는 사람이 읽는 핵심(판정·걸린 유형·이유·근거 문구·위치·조치), 둘째 시트 '상세'는 CSV와 같은 전체 열이다.
"""
from __future__ import annotations

import csv
import json
import os
import re

from . import explain as ex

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
NOTE_KEYS = ("sdp_note", "md_note", "md_dropped", "hpg_note", "tf_note", "sc_note", "ml_quote", "storage_alt", "storage_season", "storage_recommend",
             "storage_ai", "storage_temp", "storage_nonfood", "storage_lowtemp", "storage_ignored", "storage_scope", "storage_sdp_text", "md_scope", "ml_where", "grain_note", "storage_banner", "banner_note", "md_parts", "cosmetic_label",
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
        row["_explain"] = r.get("explain") or ex.build(r, p)  # '검수결과' 시트용. CSV·상세 시트에는 안 나감
        row["근거 문구"] = quote_text(row["_explain"])
        row.update({cid: by.get(cid, "") for cid in check_ids})
        lv = (p.get("legacy") or {}).get("verdict")
        lverdict, lreason = (str(lv[0]).upper(), _cut(lv[1] if len(lv) > 1 else "", 120)) if isinstance(lv, list) and lv else ("", str(lv or ""))
        row.update({"작업자": wv, "작업자 사유": w.get("reason", ""),
                    "일치": ("O" if wv == r.get("final") else "X") if wv else "",
                    "기존 엔진": lverdict, "기존 엔진 사유": lreason,
                    "기존 일치": ("O" if wv == lverdict else "X") if wv and lverdict else ""})
        rows.append(row)
    fields = (["VIID", "상품명", "새엔진", "판정 이유", "근거 문구", "판정 메모", "못 읽은 자료", "대상 근거"] + check_ids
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
    widths = {"상품명": 40, "바뀐 유형": 45, "작업자 사유": 34, "구분": 22, "엔진 판정 이유": 70, "VIID": 16}
    for i, k in enumerate(xfields, 1):
        xs.column_dimensions[openpyxl.utils.get_column_letter(i)].width = widths.get(k, 14)
    if "일치" in xfields:  # 작업자 비교 시트: 다른 건(X)은 빨갛게, 긴 글은 줄바꿈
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


# ---- 엑셀 첫 시트: 사람이 읽는 핵심 ----

VERDICT_FILL = {"DROP": "F4B6B6", "REJECT": "FAD7C0", "HOLD": "FFEFB0", "APPROVE": "D5EBCF"}
MAX_ITEMS = 5  # 한 상품에 이유가 많으면 무거운 것부터 이만큼만 (전부는 '상세' 시트의 판정 이유)
KEY_WIDTHS = {"번호": 8, "VIID": 15, "상품명": 34, "판정": 11, "걸린 유형": 17, "이유": 40, "근거 문구": 46, "근거 위치": 25,
              "필요한 조치": 34, "참고": 46, "지난 판정": 11, "변화": 12, "작업자": 11, "일치": 8, "작업자 사유": 28}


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
    """판정 이유 → 근거 문구 칸에 넣을 글자 (CSV·상세 시트용): 한 줄에 하나씩 [유형] "문구" ← 위치 · 까닭."""
    items = x.get("items") or x.get("passed") or []
    out = []
    for it in items[:MAX_ITEMS]:
        qs = it.get("quotes") or []
        out += [f"[{it['type']}] {ex.quote_line(q)}" for q in ex.merged(qs)]
        if not qs and x.get("items") and it.get("no_quote"):
            out.append(f"[{it['type']}] {it['no_quote']}")
    return "\n".join(dict.fromkeys(out))


def key_row(no, row):
    """결과 한 건 → '검수결과' 시트의 한 줄. 이유가 여러 개면 칸마다 ①②③으로 맞춰 적는다."""
    x = row.get("_explain") or {}
    items = (x.get("items") or x.get("passed") or [])[:MAX_ITEMS]
    many = len(items) > 1
    types, reasons, quotes, wheres, actions, notes = [], [], [], [], {}, []
    for i, it in enumerate(items):
        n = "①②③④⑤"[i] + " " if many else ""
        same = all(y["verdict"] == items[0]["verdict"] for y in items)
        types.append(n + it["type"] + ("" if same else f" [{ex.VERDICT_KO.get(it['verdict'], '')}]"))
        reasons.append(n + it["reason"] + (f"\n   → {it['point']}" if it.get("point") and x.get("items") else ""))
        if it.get("action"):
            actions[it["action"]] = actions.get(it["action"], "") + n.strip()  # 같은 조치는 '②③ 사람이 직접 확인'으로 묶는다
        lines = _quote_lines(it.get("quotes") or [])
        for body, qs, where, whys in lines:
            quotes.append((n, body, qs, " ← " + ", ".join(whys) if whys else ""))
            wheres.append(n + where)
        if not lines and x.get("items") and it.get("no_quote"):
            quotes.append((n, "", [], "(" + it["no_quote"] + ")"))
        notes += [n + "· " + _cut(d, 160) for d in it.get("detail") or []]
    if not x.get("items"):  # 승인: 조치 칸은 비우고, 왜 통과했는지만 적는다
        actions = {}
        reasons = reasons or ["검수 대상 유형에 해당하지 않음"]
        types = [t + " 확인" for t in types] or ["대상 유형 없음"]
    if row.get("못 읽은 자료"):
        notes.insert(0, "못 읽은 자료: " + row["못 읽은 자료"])
    out = {"번호": no, "VIID": row.get("VIID", ""), "상품명": row.get("상품명", ""), "판정": ex.VERDICT_KO.get(row.get("새엔진"), row.get("새엔진", "")),
           "걸린 유형": "\n".join(types), "이유": "\n".join(reasons), "근거 문구": quotes, "근거 위치": "\n".join(dict.fromkeys(wheres)),
           "필요한 조치": "\n".join(f"{n} {a}".strip() for a, n in actions.items()), "참고": "\n".join(dict.fromkeys(notes))}
    for k in ("지난 판정", "작업자"):
        out[k] = ex.VERDICT_KO.get(row.get(k), row.get(k, ""))
    for k in ("변화", "일치", "작업자 사유"):
        out[k] = row.get(k, "")
    return out


def key_fields(rows):
    fields = ["번호", "VIID", "상품명", "판정", "걸린 유형", "이유", "근거 문구", "근거 위치", "필요한 조치", "참고"]
    if any("지난 판정" in r for r in rows):
        fields[4:4] = ["지난 판정", "변화"]
    if any(r.get("작업자") for r in rows):
        fields += ["작업자", "일치", "작업자 사유"]
    return fields


def _safe(text):
    """엑셀에 못 들어가는 제어 문자를 빼고 길이를 막는다. '='로 시작하는 글자는 수식이 되지 않게 한다."""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(text or ""))[:8000]
    return "'" + text if text[:1] == "=" else text


def _rich(quotes):
    """근거 문구 칸: 판정 이유가 된 글자를 굵은 빨간색으로. 엑셀 도구 판이 낮으면 그냥 글자로."""
    plain = _quote_plain(quotes)
    try:
        from openpyxl.cell.rich_text import CellRichText, TextBlock
        from openpyxl.cell.text import InlineFont
    except ImportError:
        return plain
    if not quotes:
        return ""
    hot, base, parts = InlineFont(b=True, color="C00000", sz=10), InlineFont(sz=10), []
    for i, (n, body, qs, tail) in enumerate(quotes):
        if not qs:  # 근거 문구가 없는 항목: 까닭만 회색 글자로
            parts.append(TextBlock(InlineFont(sz=9, color="808080"), ("\n" if i else "") + n + _safe(tail)))
            continue
        buf = ("\n" if i else "") + n + '"'
        body = _safe(body)
        rx = re.compile("|".join(re.escape(_safe(q)) for q in sorted(qs, key=len, reverse=True)))
        at = 0
        for m in rx.finditer(body):
            buf += body[at:m.start()]
            if buf and not buf.strip() and parts:
                parts[-1].text += buf  # 빈칸뿐인 조각은 엑셀이 '손상된 파일'로 보므로 앞 단어에 붙인다
            elif buf:
                parts.append(TextBlock(base, buf))
            parts.append(TextBlock(hot, m.group(0)))
            buf, at = "", m.end()
        buf += body[at:] + '"'
        parts.append(TextBlock(base, buf))
        if tail:
            parts.append(TextBlock(InlineFont(sz=9, color="808080"), _safe(tail)))
    return CellRichText(*parts)


def _quote_plain(quotes):
    return "\n".join((f'{n}"{_safe(body)}"' if qs else n) + _safe(tail) for n, body, qs, tail in quotes)


def _lines_needed(text, width):
    """칸 너비에서 몇 줄이 되는지 어림 (한글은 두 칸)."""
    n = 0
    for line in str(text or "").split("\n"):
        w = sum(2 if ord(c) > 0x2000 else 1 for c in line)
        n += max(1, -(-w // max(1, int(width) - 2)))
    return n


def _key_sheet(ws, rows, openpyxl):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    letter = openpyxl.utils.get_column_letter
    fields = key_fields(rows)
    line = Side(style="thin", color="D0D5DB")
    box = Border(left=line, right=line, top=line, bottom=line)
    counts = {}
    for r in rows:
        counts[r.get("새엔진", "")] = counts.get(r.get("새엔진", ""), 0) + 1
    ws["A1"] = f"전체 {len(rows)}건   " + "   ".join(f"{ex.VERDICT_KO.get(k, k)} {counts[k]}건" for k in ("DROP", "REJECT", "HOLD", "APPROVE") if counts.get(k))
    ws["A1"].font = Font(bold=True, size=12)
    ws.row_dimensions[1].height = 24
    for i, k in enumerate(fields, 1):
        c = ws.cell(2, i, k)
        c.font, c.fill, c.border = Font(bold=True, color="FFFFFF", size=10), PatternFill("solid", fgColor="2F4156"), box
        c.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[letter(i)].width = KEY_WIDTHS.get(k, 14)
    ws.row_dimensions[2].height = 22
    ko = {ex.VERDICT_KO[k]: v for k, v in VERDICT_FILL.items()}
    for no, r in enumerate(rows, 1):
        key, need = key_row(no, r), 1
        for i, k in enumerate(fields, 1):
            v = key.get(k, "")
            if k == "근거 문구":
                need = max(need, _lines_needed(_quote_plain(v), KEY_WIDTHS[k]))
                v = _rich(v)
            elif k != "번호":
                v = _safe(v)
                need = max(need, _lines_needed(v, KEY_WIDTHS.get(k, 14)))
            c = ws.cell(no + 2, i)
            c.value = v
            c.font, c.border = Font(size=10, bold=k == "판정", color="808080" if k == "참고" else None), box
            mid = k in ("번호", "VIID", "판정", "지난 판정", "변화", "작업자", "일치")
            c.alignment = Alignment(wrap_text=True, vertical="top", horizontal="center" if mid else None)
            if k in ("판정", "지난 판정", "작업자") and ko.get(v):
                c.fill = PatternFill("solid", fgColor=ko[v])
            elif k == "일치" and v == "X":
                c.font = Font(size=10, bold=True, color="C00000")
        ws.row_dimensions[no + 2].height = min(400, 14 * need + 6)
    ws.freeze_panes = ws.cell(3, fields.index("판정") + 2)
    ws.auto_filter.ref = f"A2:{letter(len(fields))}{len(rows) + 2}"
    ws.sheet_view.zoomScale = 90
    ws.page_setup.orientation, ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = "landscape", 1, 0
    ws.sheet_properties.pageSetUpPr = openpyxl.worksheet.properties.PageSetupProperties(fitToPage=True)
    ws.print_title_rows = "2:2"


WORKER_SHEET = "작업자 비교"
WORKER_FIELDS = ["VIID", "상품명", "엔진 판정", "작업자", "일치", "작업자 사유", "엔진 판정 이유"]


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


def worker_sheet(results, rows, workers):
    """작업자 결과와 엔진 판정을 나란히 놓은 시트 → (시트 이름, 요약 줄, 열, 행). 작업자 결과가 하나도 없으면 None.

    다른 건(X)을 위로 올리고, 요약에 일치율과 다른 건의 원인 묶음을 적는다."""
    xs = [r for r in rows if r.get("작업자")]
    if not xs:
        return None
    same = sum(1 for r in xs if r.get("일치") == "O")
    lines = [f"작업자 결과가 있는 상품 {len(xs)}건 중 일치 {same}건, 다름 {len(xs) - same}건 ({same / len(xs) * 100:.1f}% 일치)"]
    if len(xs) < len(rows):
        lines.append(f"작업자 결과가 없는 상품 {len(rows) - len(xs)}건은 이 시트에서 뺐음")
    causes = mismatch_causes(results, workers)
    if causes:
        lines.append("다른 건을 원인별로 묶으면 (많은 순, 괄호는 예시 VIID):")
        lines += [f"  {cnt}건  {key}  ({', '.join(ids)})" for cnt, key, ids in causes[:15]]
    out = [{"VIID": r.get("VIID", ""), "상품명": r.get("상품명", ""), "엔진 판정": r.get("새엔진", ""), "작업자": r.get("작업자", ""),
            "일치": r.get("일치", ""), "작업자 사유": r.get("작업자 사유", ""), "엔진 판정 이유": r.get("판정 이유", "")} for r in xs]
    out.sort(key=lambda r: r["일치"] != "X")
    return WORKER_SHEET, lines, WORKER_FIELDS, out


def write_results(path, results, products=None, workers=None, extra=None):
    """결과 → 결과표 파일. 다른 화면의 '엑셀 다운로드'에서 이 한 줄만 부르면 같은 모양으로 나온다.

    results: 판정 결과 목록 또는 {id: 결과}. explain이 채워져 있으면 products 없이도 근거가 나온다.
    workers: 작업자 결과 {id: {"verdict", "reason"}} (값이 'APPROVE' 같은 글자만 와도 됨). 넘기면 '검수결과' 시트에
             작업자·일치·작업자 사유 열이 붙고 '작업자 비교' 시트가 생긴다. **안 넘기면 작업자 열과 시트가 없다.**
    extra: 화면이 따로 만들던 시트를 그대로 더 넣을 때 [(시트 이름, 요약 줄 목록, 열 이름, 행 목록)]."""
    if not isinstance(results, dict):
        results = {str(r.get("id")): r for r in results}
    workers = _workers(workers)
    fields, rows = build_rows(results, products, workers)
    sheets = list(extra or [])
    ws = worker_sheet(results, rows, workers)
    if ws:
        sheets.insert(0, ws)
    return write(path, fields, rows, sheets)


def write(path, fields, rows, extra=None):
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
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return written
    wb = openpyxl.Workbook()
    top = wb.active
    top.title = "검수결과"
    try:  # 핵심 시트에서 문제가 나도 상세 시트와 CSV는 저장한다
        _key_sheet(top, rows, openpyxl)
    except Exception as e:
        top["A1"] = f"핵심 시트를 만들지 못함: {type(e).__name__}: {e} ('상세' 시트를 보세요)"
        print(top["A1"].value)
    ws = wb.create_sheet("상세")
    ws.append(fields)
    for r in rows:
        ws.append([_safe(r.get(k, "")) for k in fields])
    fill = {"DROP": "F8CBAD", "REJECT": "FCE4D6", "HOLD": "FFF2CC", "APPROVE": "E2EFDA",
            "새로 틀림": "F4B183", "새로 맞음": "A9D08E"}
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            color = fill.get(str(cell.value or ""))
            if color:
                cell.fill = PatternFill("solid", fgColor=color)
    widths = {"VIID": 14, "상품명": 40, "새엔진": 10, "판정 이유": 60, "근거 문구": 60, "판정 메모": 60, "못 읽은 자료": 30,
              "대상 근거": 45, "작업자 사유": 30, "기존 엔진 사유": 45}
    wrap = ("상품명", "판정 이유", "근거 문구", "판정 메모", "못 읽은 자료", "대상 근거", "작업자 사유", "기존 엔진 사유")
    for i, k in enumerate(fields, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = widths.get(k, 11)
        for row in ws.iter_rows(min_row=2, min_col=i, max_col=i):  # 모든 칸을 위쪽에 맞추고, 글이 긴 칸은 칸 안에서 줄을 바꾼다
            row[0].alignment = Alignment(wrap_text=k in wrap, vertical="top")
    for no, r in enumerate(rows, 2):  # 줄 높이를 내용에 맞춘다 (자동 높이는 줄을 나눈 칸에서 잘 안 맞음)
        need = max([1] + [_lines_needed(r.get(k, ""), widths[k]) for k in wrap if k in fields and r.get(k)])
        ws.row_dimensions[no].height = min(300, 15 * need + 4)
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
