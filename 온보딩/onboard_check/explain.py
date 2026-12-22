"""판정 이유를 사람이 읽기 좋게 나눈다: 걸린 유형 · 이유 · 근거 문구 · 근거 위치 · 필요한 조치.

두 단계로 나뉜다. 둘 다 판정에는 영향을 주지 않고, AI를 부르지 않는다.
1. collect(env, out)        자료를 모은 직후, 판정에 쓴 문구가 어느 이미지·서류에 있는지 원문에서 찾아 product["evidence"]에 남긴다
2. build(result, product)   판정 결과와 합쳐 화면·엑셀에 쓸 모양으로 만든다

다른 화면에서 쓸 때는 attach(result, product) 한 줄이면 된다 (result에 notes, missing, explain을 채운다).
원문에서 찾지 못한 문구는 위치를 지어내지 않고 '원문에서 위치를 찾지 못함'이라고 적는다.
"""
from __future__ import annotations

import json
import os
import re

from .doc_rules import HPG_PHRASES, TF_STRONG_RE

HERE = os.path.dirname(os.path.abspath(__file__))
TEXT_PATH = os.path.join(os.path.dirname(HERE), "rules", "reason_text.json")
VIEW_PATH = os.path.join(HERE, "explain_view.js")
VERDICT_KO = {"APPROVE": "승인", "REJECT": "반려", "DROP": "등록불가", "HOLD": "보류", "NA": "대상 아님"}
SEV = {"NA": 0, "APPROVE": 1, "HOLD": 2, "REJECT": 3, "DROP": 4}
NOT_FOUND = "원문에서 위치를 찾지 못함"
MAX_QUOTES = 6
WHY_MISLEAD = "질병·증상에 효과가 있는 것처럼 읽히는 말"
# 근거 문구가 없는 판정에 그 까닭을 적는다 (화면에 노란 표시가 없는 이유)
NO_QUOTE = "근거 문구 없음: 특정 문구가 아니라 서류·정보가 없거나 맞지 않아 나온 판정"
NO_QUOTE_HOLD = "근거 문구 없음: 자료를 확인하지 못해 보류한 것"

# 검수 유형 → 그 유형을 설명하는 판정 메모 (legacy의 키)
NOTE_BY_CHECK = {
    "ALL_ROOT": ("ai_applied", "ai_missed", "ai_differs", "ai_review_error", "ai_input_cut", "label_match", "label_lines", "label_options", "sdp_note"),
    "ML_ROOT": ("md_note", "md_dropped", "ml_where", "md_hint"),
    "MD_ROOT": ("md_gift", "md_parts", "md_labels", "md_scope", "md_note"),
    "DG_ROOT": ("paint_note", "candle_note", "marker_note", "item_note", "dg_fix_note", "dg_name", "cosmetic_fragrance", "cosmetic_label", "quasi_drug", "dg_basis", "ghs_where", "dg_doc_first"),
    "TG_ROOT": ("dg_basis",),
    "HPG_ROOT": ("hpg_note",),
    "CF_ROOT": ("storage_food", "storage_nonfood", "storage_lowtemp", "storage_ai", "storage_alt", "storage_season", "storage_recommend", "storage_temp", "storage_sdp_text",
                "storage_after_open", "storage_ignored", "storage_scope", "storage_scope_cut", "storage_scope_clear", "grain_note", "storage_banner", "banner_note"),
    "TF_ROOT": ("tf_note",),
    "SC_ROOT": ("sc_note", "sc_origin_ing"),
}
GATE_BY_CHECK = {"DG_ROOT": "gate_DG", "TG_ROOT": "gate_TG", "HPG_ROOT": "gate_HPG", "HPG_CERT_CHECK": "gate_HPG_CERT",
                 "MD_ROOT": "gate_MD", "CF_ROOT": "gate_CF"}
_HOLD_RE = re.compile(r"^(?:판단 불가|예외 확인 불가)\((.*?)\??\):\s*(?:facts\.)?(\S+)\s*(.*)$", re.S)


# ---- 1. 근거 문구를 원문에서 찾기 ----

def _squash(text):
    """띄어쓰기·기호를 뺀 글자와, 각 글자의 원래 자리."""
    chars, pos = [], []
    for i, ch in enumerate(text):
        if ch.isalnum():
            chars.append(ch.lower())
            pos.append(i)
    # 소문자로 바꾸면 길이가 달라지는 글자가 있어 한 글자씩만 쓴다
    return "".join(c[0] for c in chars), pos


LINE_MAX = 110  # 문장째 보여 줄 때의 최대 길이


def locate(quote, sources, only=None, line=False):
    """근거 문구를 원문에서 찾는다 → {"q": 원문에 적힌 그대로, "where": 위치, "ctx": 앞뒤 글자} 또는 None.

    sources: [(종류, 위치 이름, 글자)]. 띄어쓰기·문장부호 차이는 무시한다. only: 이 종류의 자료에서만 찾는다.
    line: 앞뒤 20자 대신 그 문구가 든 줄(문장)을 통째로 보여 준다 (단어 하나만으로는 무슨 말인지 알 수 없는 오인 문구용)."""
    key = _squash(str(quote or ""))[0]
    if len(key) < 2:
        return None
    for kind, label, text in sources:
        if only and kind not in only:
            continue
        text = str(text or "")
        flat, pos = _squash(text)
        i = flat.find(key)
        if i < 0:
            continue
        a, b = pos[i], pos[i + len(key) - 1] + 1
        if a and text[a].isdigit() and text[a - 1] in "-−–~<≤":  # '-18도'의 빼기 기호를 잃지 않게
            a -= 1
        while b < len(text) and (text[b] in "℃°%" or text[b] == ")" and text[a:b].count("(") > text[a:b].count(")")):
            b += 1
        lo, hi = max(0, a - 20), min(len(text), b + 20)
        lo = max(lo, text.rfind("\n\n", 0, a) + 2 if "\n\n" in text[:a] else 0)  # 다른 칸의 글자가 이어져 보이지 않게
        hi = min(hi, text.find("\n\n", b) if "\n\n" in text[b:] else hi)
        if line:  # 그 줄 전체. 너무 길면 문구 앞뒤로 자른다
            l0, l1 = text.rfind("\n", 0, a) + 1, (text.find("\n", b) if "\n" in text[b:] else len(text))
            if l1 - l0 > LINE_MAX:
                l0, l1 = max(l0, a - LINE_MAX // 2), min(l1, b + LINE_MAX // 2)
            lo, hi = l0, l1
        cut_l = lo and not (line and text[lo - 1] == "\n")
        cut_r = hi < len(text) and not (line and text[hi] == "\n")
        ctx = ("…" if cut_l else "") + re.sub(r"\s+", " ", text[lo:hi]).strip() + ("…" if cut_r else "")
        return {"q": re.sub(r"\s+", " ", text[a:b]), "where": label, "ctx": ctx, "src": kind}
    return None


def sources_of(env):
    """판정에 쓴 글자 전부를 출처별로: [(종류, 위치 이름, 글자)]. 종류: name, notice, image, page, doc, tag."""
    from .legacy_bridge import _image_labels, _sdp_texts, _tail
    out = [("name", "상품명", env.get("name") or "")]
    names = _image_labels(env.get("s3"))
    for v, x in env.get("vision_pairs") or []:
        label = names.get(v.get("hash")) or names.get(_tail(v.get("cdn_path") or v.get("cdn"))) or "이미지"
        t = x.get("texts") or []
        lines = ["\n".join(str(s) for s in (t if isinstance(t, list) else [t]))]
        lines += [str(x[k]) for k in ("storage", "storage_method", "storage_instructions") if isinstance(x.get(k), str) and x[k]]
        out.append(("image", label, "\n\n".join(lines)))
    for t in _sdp_texts(env.get("s3")):
        out.append(("page", "상세페이지 글", re.sub(r"<[^>]+>|&nbsp;", " ", t)))
    for no, name, kind, parse, detail in env.get("doc_src") or []:
        label = f"구비서류 {no}번" + (f" {kind}" if kind else "") + (f" ({name})" if name else "")
        parts = [str(parse.get(k) or "") for k in ("summary", "hazard_info", "product_name", "storage", "text", "raw_text", "content")]
        parts += [str(s) for s in parse.get("key_findings") or []]
        parts += [str(v) for k, v in (detail or {}).items() if isinstance(v, str) and len(v) > 3 and not k.startswith("_")]
        out.append(("doc", label, "\n\n".join(p for p in parts if p)))
    for n in (env.get("s3") or {}).get("notices") or []:
        if isinstance(n, dict) and n.get("content"):
            out.append(("notice", f"고시정보 '{n.get('noticeCategoryDetailName') or '항목'}'", str(n["content"])))
    if env.get("tags"):
        out.append(("tag", "검색 태그", str(env["tags"])))
    return out


def collect(env, out):
    """판정에 쓴 문구와 위치 → {검수 유형: [{"q", "where", "ctx", "src", "why", "rules"}], "_seen": 확인한 자료 요약}.

    rules: 이 근거를 보여 줄 규칙 번호 앞부분 (비어 있으면 그 유형의 모든 판정에 보여 줌)."""
    from . import legacy_bridge as lb
    src = sources_of(env)
    leg = out.get("legacy") or {}
    ev = {}

    def add(check, quote, why, rules=(), only=None, must=True, line=False):
        quote = str(quote or "").strip()
        hit = locate(quote, src, only, line)
        if not hit:
            if must or len(quote) < 2:
                return
            hit = {"q": quote, "where": NOT_FOUND, "ctx": quote, "src": ""}
        rows = ev.setdefault(check, [])
        if not any(r["q"] == hit["q"] and r["rules"] == list(rules) for r in rows):
            rows.append(dict(hit, why=why, rules=list(rules)))

    # 상품명의 입점취소 표시
    m = lb.CANCEL_RE.search(str(env.get("name") or ""))
    add("ALL_ROOT", m.group(0) if m else "", "입점취소 표시", ("ALL-입점취소",), ("name",))
    # 의료기기 품목표에 걸린 단어 (사진 확인으로 빠진 단어는 넣지 않는다)
    for h in (leg.get("md_item") or {}).get("hits") or []:
        device = str(h).split("(", 1)[1].rstrip(")").strip("() ") if "(" in str(h) else ""
        add("ML_ROOT", lb.md_hit_word(h), "의료기기 품목표의 단어" + (f" (의료기기 품목: {device})" if device else ""), line=True)

    # 정보부족: 외국어 설명 문장
    if str(leg.get("sdp_note") or "").startswith("정보부족"):
        lines = [t for k, _, body in src if k in ("image", "page") for t in body.split("\n")]
        for p in lb.foreign_phrases(lines)[:3]:
            add("ALL_ROOT", p, "외국어 설명", only=("image", "page"))
    # 의료 효능 문구
    extra = lb.md_item_words((leg.get("md_item") or {}).get("hits") or [])
    for kind, label, body in src:
        if kind in ("name", "image", "page", "notice"):
            for w in lb.md_mislead_words(body, extra=extra):
                hit = locate(w, [(kind, label, body)], line=True)
                if hit and not any(r["q"] == hit["q"] for r in ev.get("ML_ROOT", [])):
                    ev.setdefault("ML_ROOT", []).append(dict(hit, why=WHY_MISLEAD, rules=[]))
    for c in env.get("categories") or []:
        why = str(c[1]) if len(c) > 1 else ""
        if c[0] == "_md_misleading" and why.startswith(("vision_오인광고:", "sdp_오인광고:")):
            add("ML_ROOT", why.split(":", 1)[1], "AI가 효능 문구로 본 문장", line=True)
        elif c[0] == "_가변정보" and why.startswith("grain_date:"):
            add("CF_ROOT", why.split(":", 1)[1], "도정일자·포장일자 노출", ("CF-가변정보",))
    full = " ".join(b for _, _, b in src)
    for check in ("ML_ROOT", "MD_ROOT"):
        lic = lb.find_license(full) or (lb.LICENSE_PHRASE_RE.search(full) or [""])[0]
        add(check, lic, "의료기기 허가·신고번호 문구", ("MD-허가", "MD-고시변경", "MD-대상", "MD-확인", "EXC_MD_NOTICE"))
    # 의약외품 표시, '의료기기 아님' 소명
    scope = str(leg.get("md_scope") or "")
    if "의약외품" in scope or leg.get("quasi_drug"):
        for check in (("ML_ROOT", "MD_ROOT") if "의약외품" in scope else ()) + (("DG_ROOT", "TG_ROOT") if leg.get("quasi_drug") else ()):
            add(check, "의약외품", "의약외품 표시", only=("image", "notice", "doc", "page"))
    if "소명" in scope:
        m = lb.NOT_DEVICE_RE.search(full)
        for check in ("ML_ROOT", "MD_ROOT"):
            add(check, m.group(0) if m else "", "의료기기가 아니라는 설명")
    # 의료기기
    add("MD_ROOT", lb.always_device(env.get("name") or ""), "그 자체가 의료기기인 품목", only=("name",))
    if (out.get("facts") or {}).get("label_medical") in ("의료기기 표시 있음", "도안 라벨만"):
        add("MD_ROOT", "의료기기", "의료기기 표시", only=("image", "doc"))
    # 위험물·유해물질
    item = str((env.get("ctx") or {}).get("dg_tg_match") or "")
    hit = lb.name_dg_item(env.get("name") or "")
    for check in ("DG_ROOT", "TG_ROOT"):
        for w in ([hit[1]] if hit else []) + [item]:
            add(check, w, "위험물 검수 품목")
    for kind, label, body in src:
        m = lb.HAZARD_RE.search(body) if kind in ("image", "notice", "page") else None
        if m:
            h = locate(m.group(0), [(kind, label, body)])
            if h:
                ev.setdefault("DG_ROOT", []).append(dict(h, why="위험물 표시", rules=["DG-LABEL-HAZARD"]))
    for d in env.get("details") or []:
        if not re.fullmatch(r"\s*(자료\s*없음|해당\s*없음|없음)\s*", str(d.get("msds15_dg_text") or "")):
            add("DG_ROOT", d.get("msds15_dg_text"), "MSDS 15번 위험물안전관리법", ("DG-S2", "DG-동일", "DG-서류", "DG-S3"), ("doc",))
        add("DG_ROOT", d.get("label_dg_text"), "위험물 표시", ("DG-LABEL-HAZARD",), ("doc",))
        add("DG_ROOT", d.get("flash_text"), "MSDS 9번 인화점", ("DG-S2",), ("doc",))
        add("TG_ROOT", d.get("chem_law_text"), "MSDS 15번 화학물질관리법", only=("doc",))
        add("HPG_CERT_CHECK", d.get("pressure_text"), "상용압력", only=("doc",))
        if d.get("label_origin"):
            add("SC_ROOT", d["label_origin"], "제출 라벨의 원산지", only=("doc",))
        if d.get("doc_origin"):
            add("SC_ROOT", d["doc_origin"], "제출 서류의 원산지", only=("doc",))
    # 고압가스
    for kind, label, body in src:
        for name, rx in HPG_PHRASES if kind != "doc" else ():
            m = rx.search(body)
            h = locate(m.group(0), [(kind, label, body)]) if m else None
            if h and not any(r["why"].endswith(name) for r in ev.get("HPG_ROOT", [])):
                ev.setdefault("HPG_ROOT", []).append(dict(h, why=f"고압가스 라벨 문구: {name}", rules=[]))
    if not ev.get("HPG_ROOT"):
        for w in [w for w in (lb.gas_text(body) for _, _, body in src) if w] + ["라이터", "소화기", "스프레이"]:
            add("HPG_ROOT", w, "가스 제품으로 본 단어", only=("name", "image", "page", "notice"))
    if env.get("hpg_suspect"):
        for w in lb.material_text("\n".join(body for _, _, body in src)).values():
            add("HPG_ROOT", w, "용기 재질")
    # 보관방법
    st = env.get("storage") or {}
    text = str(st.get("final_text") or "")
    if text and not re.search(r"미기재|소스없음|미확인", f"{text} {st.get('final_source', '')}"):
        add("CF_ROOT", text, "판정에 쓴 보관 문구", ("CF-보관", "CF-서류", "CF-NF", "CF-비", "CF-대상"), must=False)
    m = re.search(r"'(.+?)'", str(leg.get("storage_temp") or ""))
    add("CF_ROOT", m.group(1) if m else "", "보관 온도 문구", ("CF-보관DROP", "CF-서류", "CF-NF-등록불가", "CF-NF-조건부"))
    # 꽃불류
    m = TF_STRONG_RE.search(full)
    add("TF_ROOT", m.group(0) if m else "", "화약류 문구")
    m = re.search(r"\((.+)\)\s*$", str(leg.get("tf_note") or ""))
    add("TF_ROOT", m.group(1) if m else "", "화약 사용 여부를 판단한 문구")
    for w in ("폭죽", "불꽃놀이", "스파클라", "스파클러", "신호탄", "꽃불", "연막탄"):
        add("TF_ROOT", w, "꽃불류 단어", only=("name", "tag"))
    # 제재국가: 원산지 자리에 적힌 나라, 원재료 줄의 'OO산'
    for o in re.split(r",\s*", str(leg.get("sc_origin_ing") or "").split("원산지:", 1)[-1].strip()):
        if len(o) >= 2:
            bad = any(w in o for w in lb.SANCTIONED)
            for q in (f"{o}산", o):
                if locate(q, src):
                    add("SC_ROOT", q, "원재료 줄의 원산지", ("SC-제재국가",) if bad else ("SC-비", "SC-대상"))
                    break
    for kind, label, body in src:
        spots = [m.group(0) for m in lb.ORIGIN_RE.finditer(body)]
        if kind == "notice" and re.search(r"원산지|제조국|원산", label):
            spots.append(body[:40])
        for s in spots:
            bad = next((w for w in lb.SANCTIONED if w in s), "")
            h = locate(s, [(kind, label, body)])
            if h:
                ev.setdefault("SC_ROOT", []).append(dict(h, why=f"원산지 표기 ({bad})" if bad else "원산지 표기",
                                                         rules=["SC-제재국가"] if bad else ["SC-비", "SC-대상"]))
    # 판정 메모에 따옴표로 적힌 문구('…')도 원문에서 찾아 근거로 붙인다. 원문에 그대로 있는 것만 (없으면 붙이지 않는다)
    for check, keys in NOTE_BY_CHECK.items():
        for k in keys:
            v = leg.get(k)
            for note in (v if isinstance(v, list) else [v]):
                for q in re.findall(r"'([^']{2,40})'", str(note or "")):
                    if not any(q in r["q"] or r["q"] in q for r in ev.get(check, [])):
                        add(check, q, "판정 메모에 나온 문구")
    # 구성품 확인 요청: 이유 문장에 적힌 구성품 단어
    for check, why in (out.get("holds") or {}).items():
        for q in re.findall(r"'([^']{2,30})'", str(why or "")):
            if q != "세트":
                add(check, q, "구성품 설명의 단어", ("WATCH:",))
    ev["_seen"] = {"image": sum(k == "image" for k, _, _ in src), "doc": sum(k == "doc" for k, _, _ in src),
                   "notice": sum(k == "notice" for k, _, _ in src), "page": any(k == "page" and b.strip() for k, _, b in src)}
    return ev


# ---- 2. 판정 결과와 합치기 ----

_TEXT = {}


def _rule_text(rule_id, part="rules"):
    """규칙 번호별 쉬운 이유·조치 문장 (rules/reason_text.json). 없으면 {}."""
    if not _TEXT:
        try:
            with open(TEXT_PATH, encoding="utf-8") as f:
                _TEXT.update(json.load(f))
        except (OSError, ValueError):
            _TEXT["rules"] = {}
    return (_TEXT.get(part) or {}).get(str(rule_id or "")) or {}


_PLAIN = [(re.compile(r"보관 문장 AI 분류: \w+ \("), "보관 문장 AI 분류: ("), (re.compile(r"\bno_gunpowder\b"), "화약을 쓰지 않음"),
          (re.compile(r"\bsignal_flare\b"), "신호용 불꽃"), (re.compile(r"\bgunpowder\b"), "화약을 씀"),
          (re.compile(r"\bunrelated\b"), "꽃불류와 관계없음"), (re.compile(r"→ APPROVE\b"), "→ 통과"),
          (re.compile(r"→ CONDITIONAL\b"), "→ 조건부(서류 확인)"), (re.compile(r"→ DROP\b"), "→ 등록불가"),
          (re.compile(r"→ HOLD\b"), "→ 확정 못 함"), (re.compile(r"→ KEEP\b"), "→ 보관방법 아님")]


def _plain(text):
    for rx, to in _PLAIN:
        text = rx.sub(to, text)
    return text


def _split_message(msg):
    """'이유 → 조치' 모양의 규칙 문장을 나눈다."""
    msg = re.sub(r"^예외 적용:\s*", "", str(msg or "")).strip()
    parts = [p.strip() for p in msg.split("→") if p.strip()]
    if len(parts) < 2:
        return msg, ""
    return " → ".join(parts[:-1]), parts[-1]


def _notes(check, product, rule_id=""):
    leg = product.get("legacy") or {}
    out = []
    for k in NOTE_BY_CHECK.get(check, ()):
        if k == "storage_ignored" and leg.get("storage_ai"):
            continue  # 규칙으로 뺀 문장을 AI 분류로 다시 본 경우: 분류 결과만 보여 준다
        if k == "ghs_where" and rule_id and not str(rule_id).startswith(("DG-라벨", "DG-LABEL")):
            continue
        v = leg.get(k)
        out += [str(x) for x in (v if isinstance(v, list) else [v]) if x]
    out += [str(x) for x in (leg.get("doc_note_by") or {}).get(GATE_BY_CHECK.get(check, ""), [])]
    return list(dict.fromkeys(_plain(x) for x in out))


def _searched(ev):
    s = ev.get("_seen") or {}
    parts = [f"이미지 {s.get('image', 0)}장"] + (["상세페이지 글"] if s.get("page") else []) \
        + [f"고시정보 {s.get('notice', 0)}개", f"구비서류 {s.get('doc', 0)}건"]
    return ", ".join(parts)


def _item(check, f, product, ev):
    from .report import doc_gap
    cid, name, rid = check.get("check"), check.get("name") or check.get("check"), str(f.get("rule_id") or "")
    verdict, msg = f.get("verdict"), str(f.get("message") or "")
    text = _rule_text(rid)
    m = _HOLD_RE.match(msg)
    if m:
        label, why = m.group(1).strip(), m.group(3).strip()
        reason, action = (_rule_text(rid.split(":", 1)[-1], "holds") or f"{label}: 확인하지 못함") + (f" ({why})" if why else ""), "사람이 직접 확인"
    elif verdict == "HOLD":
        reason, action = msg, "사람이 직접 확인"
    else:
        reason, action = _split_message(msg)
        reason, action = text.get("이유") or reason, text.get("조치") or action
    skip = text.get("메모제외") or []
    detail = [d for d in _notes(cid, product, rid)
              if not (verdict != "APPROVE" and "→ 통과" in d) and not any(w in d for w in skip)]
    gap = doc_gap(name, rid, product)
    if gap:
        detail.append(gap)
    quotes = [q for q in ev.get(cid) or [] if not q.get("rules") or any(rid.startswith(r) for r in q["rules"])]
    quotes.sort(key=lambda q: not q.get("rules"))  # 그 규칙에 딱 맞는 근거부터
    quotes = [q for q in quotes if not any(q is not o and q["q"] in o["q"] and q["q"] != o["q"] and q["where"] == o["where"] for o in quotes)]
    if verdict == "HOLD" and m:
        quotes = [q for q in quotes if not q.get("rules")]  # 값을 못 구해 보류된 것: 이 유형을 보게 만든 문구만 보여 준다
    if not quotes and text.get("못찾음") and ev.get("_seen"):
        detail.append(f"{text['못찾음']} (확인한 자료: {_searched(ev)})")
    if quotes:
        detail = [d for d in detail if not d.startswith("오인 문구:")]  # 근거 문구에 같은 내용이 나온다
    quotes = quotes[:MAX_QUOTES]
    return {"check": cid, "type": name, "verdict": verdict, "rule": rid, "reason": reason, "detail": detail, "point": point_of(quotes),
            "quotes": [{k: q.get(k, "") for k in ("q", "where", "ctx", "why", "src")} for q in quotes], "action": action,
            "no_quote": "" if quotes else NO_QUOTE_HOLD if verdict == "HOLD" else NO_QUOTE}


def build(result, product=None):
    """판정 결과 → {"verdict", "verdict_ko", "items": [걸린 이유], "passed": [통과한 유형], "marks": [노란색으로 칠할 문구]}.

    items는 최종 판정과 같은 등급부터 무거운 순서. 통과한 상품은 대상이었던 유형이 왜 통과했는지를 passed에 담는다."""
    product = product or {}
    ev = product.get("evidence") or {}
    items, passed, done = [], [], set()
    for c in result.get("checks") or []:
        for f in c.get("findings") or []:
            v = f.get("verdict")
            if v in ("DROP", "REJECT", "HOLD"):
                items.append(_item(c, f, product, ev))
            elif v == "APPROVE" and c.get("verdict") == "APPROVE" and not str(c.get("check")).startswith("ALL") \
                    and c.get("check") not in done:
                done.add(c.get("check"))
                passed.append(_item(c, f, product, ev))
    items.sort(key=lambda x: -SEV.get(x["verdict"], 0))
    final = result.get("final", "")
    marks = list(dict.fromkeys(q["q"] for x in items for q in x["quotes"] if q["where"] != NOT_FOUND))
    # 화면에서 칠할 문구와 그 까닭: 걸린 이유의 문구 먼저, 그다음 통과 근거. 같은 문구는 먼저 나온 것 하나만
    info, seen = [], set()
    for x in items + passed:
        for q in x["quotes"]:
            if q["where"] != NOT_FOUND and q["q"] not in seen:
                seen.add(q["q"])
                info.append({"q": q["q"], "why": q.get("why", ""), "type": x["type"], "verdict": x["verdict"], "where": q["where"]})
    out = {"verdict": final, "verdict_ko": VERDICT_KO.get(final, final), "items": items, "passed": passed, "marks": marks, "mark_info": info}
    out["text"] = plain_text(out)
    return out


def point_of(quotes):
    """무엇 때문에 걸렸는지 한 줄: 까닭별로 걸린 문구를 모아 적는다.
    예: 의료기기 품목표의 단어 (의료기기 품목: 부목): '보호대' + 질병·증상에 효과가 있는 것처럼 읽히는 말: '통증', '완화'"""
    by = {}
    for q in quotes:
        if q.get("where") != NOT_FOUND or q.get("why"):
            by.setdefault(q.get("why") or "근거 문구", []).append(q["q"])
    return " + ".join(f"{why}: " + ", ".join(f"'{w}'" for w in dict.fromkeys(ws)) for why, ws in by.items())


def merged(quotes):
    """같은 자리의 같은 문장에서 나온 근거를 한 줄로 묶는다 → [{"ctx", "where", "qs": [문구], "whys": [까닭]}]."""
    out = []
    for q in quotes or []:
        body = q.get("ctx") or q.get("q", "")
        same = next((o for o in out if o["where"] == q.get("where") and (o["ctx"] == body or q["q"] in o["ctx"] and len(body) <= len(o["ctx"]))), None)
        if same:
            same["qs"] += [q["q"]] if q["q"] not in same["qs"] else []
            same["whys"] += [q["why"]] if q.get("why") and q["why"] not in same["whys"] else []
        else:
            out.append({"ctx": body, "where": q.get("where", ""), "qs": [q["q"]], "whys": [q["why"]] if q.get("why") else []})
    return out


def quote_line(q):
    """근거 문구 한 줄. 문장 안의 단어가 근거면: "문장" 에서 '단어', '단어' ← 위치 · 까닭. 문구 자체가 근거면: "문구" ← 위치 · 까닭."""
    qs = q.get("qs") or [q.get("q", "")]
    ctx = q.get("ctx") or qs[0]
    tail = " · ".join(x for x in [q.get("where")] + list(q.get("whys") or ([q["why"]] if q.get("why") else [])) if x)
    whole = len(qs) == 1 and len(qs[0]) >= 0.6 * len(ctx.strip("…"))  # 문구가 문장의 대부분이면 문구만 적는다
    head = f'"{qs[0]}"' if whole else f'"{ctx}" 에서 ' + ", ".join(f"'{w}'" for w in qs)
    return head + (f" ← {tail}" if tail else "")


def plain_text(x, passed=None):
    """판정 이유를 줄을 나눈 글자로 (엑셀 칸·메신저·기록에 그대로 붙여 넣는 용도).

    passed: 통과한 유형의 이유도 넣을지 (기본: 걸린 항목이 없을 때만)."""
    items = x.get("items") or []
    rows = items or (x.get("passed") or [])
    if passed and items:
        rows = items + (x.get("passed") or [])
    out = []
    for i, it in enumerate(rows, 1):
        head = f"{i}. " if len(rows) > 1 else ""
        out.append(f"{head}[{VERDICT_KO.get(it['verdict'], it['verdict'])}] {it['type']}: {it['reason']}")
        if it.get("point"):
            out.append(f"   걸린 문구 {it['point']}")
        out += [f"   근거 {quote_line(q)}" for q in merged(it.get("quotes"))]
        if not it.get("quotes") and it.get("no_quote") and it["verdict"] != "APPROVE":
            out.append(f"   {it['no_quote']}")
        if it.get("action") and it["verdict"] != "APPROVE":
            out.append(f"   조치 {it['action']}")
        out += [f"   참고 {d}" for d in it.get("detail") or []]
    return "\n".join(out) if out else "검수 대상 유형에 해당하지 않음"


def scope_note(result, product):
    """어떤 제품군으로 보았고 그래서 어느 검수유형에 해당하는지·하지 않는지 한 줄. 제품군을 모르면 ''.
    예: "제품군: '수면 밴드'(으)로 판단 → 검수유형에 해당하지 않음 (위험물 (DG), 고압가스, 냉장냉동 …)"."""
    ptype = str(((product or {}).get("legacy") or {}).get("product_type") or "").strip()
    if not ptype:
        return ""
    checks = [c for c in result.get("checks") or [] if not str(c.get("check", "")).startswith("ALL")]
    on = [str(c.get("name") or c.get("check")) for c in checks if c.get("verdict") not in ("NA", None)]
    na = [str(c.get("name") or c.get("check")) for c in checks if c.get("verdict") in ("NA", None)]
    head = f"제품군: '{ptype}'(으)로 판단 → "
    if not on:
        return head + "검수유형에 해당하지 않음" + (f" ({', '.join(na)})" if na else "")
    return head + f"검수유형 {', '.join(on)}에 해당" + (" (그 밖의 검수유형에는 해당하지 않음)" if na else "")


def phrases_of(result, product):
    """모니터링에서 살펴본 문구 전부 → [{"q", "why", "type", "check", "verdict", "role", "where"}].

    role: "hit"(걸린 이유에 쓰임) | "pass"(통과 근거에 쓰임) | "seen"(찾아서 검토했지만 이번 판정의 이유는 아님).
    mark_info는 판정 이유에 나온 문구만 담는다. 화면에서는 검토한 문구도 색을 달리해 모두 보여 주려고 따로 만든다."""
    x, ev = result.get("explain") or {}, (product or {}).get("evidence") or {}
    role = {}
    for kind, its in (("pass", x.get("passed") or []), ("hit", x.get("items") or [])):
        for it in its:
            for q in it.get("quotes") or []:
                role[(it.get("check"), q.get("q"))] = (kind, it.get("verdict"))
    out, seen = [], set()
    for c in result.get("checks") or []:
        cid = c.get("check")
        for q in ev.get(cid) or []:
            if (cid, q.get("q"), q.get("why")) in seen or re.fullmatch(r"\W*(자료|해당|정보)\s*(사항\s*)?없음\W*", str(q.get("q") or "")):
                continue  # '자료없음'은 어느 서류에나 나오는 말이라 칠하면 헷갈린다 (그 서류의 판단 줄에 이유가 적힌다)
            seen.add((cid, q.get("q"), q.get("why")))
            r, v = role.get((cid, q.get("q")), ("seen", c.get("verdict") or "NA"))
            out.append({"q": q.get("q", ""), "why": q.get("why", ""), "type": c.get("name") or cid, "check": cid, "verdict": v, "role": r,
                        "where": q.get("where", "")})
    order = {"hit": 0, "pass": 1, "seen": 2}
    out.sort(key=lambda p: (order[p["role"]], -SEV.get(p["verdict"], 0)))
    return out


def attach(result, product):
    """결과에 판정 메모·못 읽은 자료·판정 이유를 채운다 (화면과 엑셀이 같은 내용을 쓰게)."""
    from . import report as rp
    result["notes"] = rp.product_notes(product)
    scope = scope_note(result, product)
    if scope and isinstance(result["notes"], list):
        result["notes"].insert(0, scope)
    if result.get("rules_warning") and isinstance(result["notes"], list):
        result["notes"].insert(0, result["rules_warning"])
    result["missing"] = rp.missing_sources(product)
    result["explain"] = build(result, product)
    if scope:
        result["explain"]["scope"] = scope
        if not result["explain"]["items"] and not result["explain"]["passed"]:
            result["explain"]["text"] = scope
    # 화면 맨 위에 쓸 것: 상품명, 해당 없는 검수유형 이름
    result["explain"]["name"] = str(((product or {}).get("text") or {}).get("name") or "")
    result["explain"]["ptype"] = str(((product or {}).get("legacy") or {}).get("product_type") or "").strip()
    result["explain"]["types_na"] = [str(c.get("name") or c.get("check")) for c in result.get("checks") or []
                                     if c.get("verdict") in ("NA", None) and not str(c.get("check", "")).startswith("ALL")]
    result["explain"]["phrases"] = phrases_of(result, product)
    result["explain"]["doc_lines"] = [str(x) for x in ((product or {}).get("legacy") or {}).get("doc_note") or []]
    d2 = ((product or {}).get("legacy") or {}).get("decision2")
    if isinstance(d2, list) and d2:  # 판단 전용 AI 비교 기록 (판정에는 안 씀). 엑셀의 비교 시트가 이것을 읽는다
        result["explain"]["decision2"] = d2
    fo = ((product or {}).get("legacy") or {}).get("forest")
    if isinstance(fo, dict):  # 신규 방식(숲 보기)의 판정. 기존 판정과 나란히 보여 주기만 한다 (수정 180)
        result["forest"] = fo
    # 구비서류 원본·읽은 글자 (화면용). 저장소 경로는 화면에 넘기지 않는다
    # 이미지에서 읽은 글자 (화면용): 화면이 일부 이미지만 그려도 판정에 쓴 글자를 전부 보여 주고 칠할 수 있게
    iv = (product or {}).get("image_view")
    if isinstance(iv, dict) and (iv.get("rows") or iv.get("total")):
        result["images_view"] = iv
    result["docs_view"] = [{k: v for k, v in r.items() if k != "path"} for r in (product or {}).get("doc_view") or []]
    return result


def view_js():
    """단건 화면에 넣을 자바스크립트 (explain_view.js 내용). 화면 HTML의 <script> 안에 그대로 넣으면 된다."""
    with open(VIEW_PATH, encoding="utf-8") as f:
        return f.read()


