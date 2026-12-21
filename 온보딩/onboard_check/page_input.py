"""공개 상품 페이지에서 읽은 자료만으로 새 엔진 입력을 만든다.

입력(JSON):
    {"id": "...", "name": "상품명", "category": "카테고리 경로",
     "notices": {"품명": "...", "제조국": "..."},        # 필수 표기정보
     "image_texts": ["상세 이미지에서 읽은 글자", ...],
     "images_total": 12, "images_read": 12,              # 전체 장수와 읽은 장수
     "understand": {"product_type": "...", "dg_tg_match": null, "is_aerosol": false, "storage_cold": false,
                    "medical_device": false, "medical_claim": false, "is_cosmetics": false, "is_food": false,
                    "is_medical_exempt": false, "contains_hazardous": false}}

understand 는 기존 엔진의 '상품 이해' 결과와 같은 항목이다. 사람이(또는 LLM이) 페이지를 보고 채운다.
없으면 그 값에 기대는 판단은 모두 '확인 불가'가 된다.

공개 페이지에는 셀러 구비서류가 없다. 서류가 있어야 정해지는 값은 전부 비우고 이유를 남긴다.
그래서 결과는 "공개 자료로 확정된 것"과 "서류가 있어야 판단되는 것"으로 나뉜다.
"""
from __future__ import annotations

import re

from .doc_rules import LICENSE_PHRASE_RE, find_license
from .legacy_bridge import CF_RULEOUT_RE, FIRE_WORD_RE, foreign_phrases, foreign_described, foreign_worth_asking, NOTICE_MIN_HANGUL, storage_temp_rule, SDP_MIN_HANGUL, notice_hangul, DISINFECT_WORDS, FOREIGN_RE, NOT_DEVICE_RE, QUASI_DRUG_RE, FRAGRANCE_ITEMS, TARGET_GATES, dgtg_lookup, storage_not_rule, banner_grain, is_banner_text, own_storage, component_watch, always_device, grain_processed, md_item_hits, md_item_status, md_item_words, md_mislead_words, parse_md_answer, pet_status, watch_text
from .legacy_bridge import (burner_cookware, CANCEL_RE, GIFT_WORDS, HANGUL_RE, HAZARD_RE, ORIGIN_RE,
                            PLEDGE_BLOCK_WORDS, SANCTIONED, load_out_of_scope, oos_key, oos_status)

NO_DOCS = "공개 페이지에는 셀러 구비서류가 없음"
DOC_FACTS = ["hazard_test_result", "msds_section15", "msds_section9", "pledge_check", "permit_number",
             "has_md_docs", "fire_ext_weight", "kfi_result", "has_mfr_report", "cas_tg_result",
             "hpg_cert_pressure", "EXC_CAS_NONE", "CHK_SOLEMN_DOC"]

GAS_WORDS = ["에어로졸", "부탄가스", "캠핑가스", "가스버너", "CO2", "소화기"]
FLARE_WORDS = ["장난감용꽃불류", "장난감용 꽃불류", "불꽃신호기", "화약류", "폭죽"]
FLARE_SAFE = ["공기압", "경광봉", "화약없는", "화약 없는"]
GRAIN_WORDS = ["쌀", "현미", "잡곡", "찹쌀", "보리", "귀리"]
NOT_DEVICE_WORDS = ["의료기기가 아닌", "의료기기가 아닙니다", "의료용 아닌", "의료용품이 아닌", "의료기기 아님"]
COLD_RE = re.compile(r"(냉장|냉동)\s*(보관|유통)(?!\s*(하지|금지|불가|하면 안))|-\s*18\s*(도|℃|°)|0\s*~\s*10\s*(도|℃|°)")
ROOM_RE = re.compile(r"실온|상온|직사광선")
GRAIN_DATE_RE = re.compile(r"(도정일자|포장일자|도정\s*[:：]|포장\s*[:：]).{0,12}?\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}")
MEDICAL_MARK_RE = re.compile(r"(체외진단)?의료기기(?!\s*(가|이)?\s*(아닌|아님|아닙))")


def build(page: dict) -> dict:
    name = str(page.get("name") or "")
    notices = page.get("notices") or {}
    if isinstance(notices, list):
        notices = {str(n.get("name", "")): str(n.get("content", "")) for n in notices if isinstance(n, dict)}
    notice_text = " ".join(f"{k} {v}" for k, v in notices.items())
    img_texts = [str(t) for t in page.get("image_texts") or []]
    img = " ".join(img_texts)
    total, read = page.get("images_total"), page.get("images_read", len(img_texts))
    u = page.get("understand")
    facts, unknown = {}, {}

    vision_why = ""
    if total is None:
        vision_why = "상세 이미지 전체 장수를 모름"
    elif read < total:
        vision_why = f"상세 이미지 {total}장 중 {read}장만 읽음"
    u_why = "" if isinstance(u, dict) and u else "상품 이해(understand) 없음"
    u = u if isinstance(u, dict) else {}
    # 이미지 일부만 읽었어도, 읽은 글자에 근거 단어가 전혀 없고 상품 이해도 '아님'이면 냉장냉동·꽃불류는 대상 아님으로 확정 (실제 엔진 수정 49와 같음)
    partial = bool(vision_why) and bool(read) and not u_why
    everything = f"{name} {notice_text} {img}"
    ptype = str(u.get("product_type") or "")

    def put(key, value, why=""):
        if value is None:
            unknown[key] = why
        else:
            facts[key] = value

    def positive(key, found, *whys):
        why = "; ".join(w for w in whys if w)
        put(key, True if found else (None if why else False), why)

    def neg(value_if_found, found, value_if_not, *whys):
        """찾았으면 그 값. 못 찾았으면 출처가 온전할 때만 '없음' 값."""
        why = "; ".join(w for w in whys if w)
        return (value_if_found, "") if found else ((None, why) if why else (value_if_not, ""))

    for k in DOC_FACTS:
        unknown[k] = NO_DOCS

    # 공통
    put("seller_cancel", ("취소문구 있음" if CANCEL_RE.search(name) else "정상") if name else None, "상품명 없음")

    # 위험물 (DG/TG)
    dg = u.get("dg_tg_match")
    cosmetic = u.get("is_cosmetics") or any(w in notice_text for w in ("화장품제조업자", "화장품책임판매업자", "화장품법"))
    # 의약외품 표시는 상세페이지(이미지 글자)에서만 인정. 고시·상품명만으로는 빼지 않음 (공개 페이지에는 제출 서류가 없음)
    quasi = QUASI_DRUG_RE.search(img) and not any(w in f"{dg} {name}" for w in DISINFECT_WORDS)
    if dg and ((cosmetic and not any(w in dg for w in FRAGRANCE_ITEMS)) or quasi or u.get("contains_hazardous") is False):
        dg = None
    if dg or not u_why:
        facts["dg_tg_match"] = dg or None  # None은 '확인했고 대상 아님'
    else:
        unknown["dg_tg_match"] = u_why
    dgtg = dgtg_lookup(dg, name, f"{notice_text} {img}")
    positive("gate_DG", bool(dg), u_why)
    positive("gate_TG", dgtg["tg"], u_why)
    if dg:
        kind = {"DROP": "DROP", "APPROVE": "APPROVE", "DG": "REJECT"}.get(dgtg["kind"])
        if dgtg["kind"] == "HOLD":
            put("dg_verdict", None, dgtg["why"])
        else:
            put("dg_verdict", kind or u.get("dg_verdict") or "REJECT")
    put("label_hazard_mark", *neg("위험물표시 있음", HAZARD_RE.search(f"{notice_text} {img}"), "위험물표시 없음", vision_why))
    for row in load_out_of_scope():
        put(oos_key(row), *oos_status(row, name, f"{notice_text} {img}", bool(HAZARD_RE.search(f"{notice_text} {img}")), vision_why, ptype=ptype))
    positive("EXC_DG_NO_PLEDGE", any(w in name for w in PLEDGE_BLOCK_WORDS))

    # 고압가스
    aerosol = u.get("is_aerosol") and u.get("contains_hazardous") is not False
    gas_kw = next((w for w in GAS_WORDS if w in everything), "")
    if gas_kw == "가스버너" and burner_cookware(name, ptype, "", everything):  # 불판·구이판: 가스버너는 쓰는 곳 (수정 159)
        gas_kw = next((w for w in GAS_WORDS if w != "가스버너" and w in everything), "")
    positive("gate_HPG", aerosol or gas_kw, u_why)
    facts["hpg_plain_container"] = False  # 공개 페이지 입력은 사람이 에어로졸 여부를 직접 답하므로 재확인하지 않는다
    if aerosol or gas_kw:
        put("hpg_status", "소화기" if "소화기" in f"{ptype} {gas_kw} {name}" else "에어로졸/라이터/가스")
        unknown["gate_HPG_CERT"] = NO_DOCS
    else:
        put("hpg_status", *neg("", False, "비대상", u_why))
        facts["gate_HPG_CERT"] = False
    put("is_axial_type", "축압식" if any(w in everything for w in ("축압식", "ABC", "분말")) else "비축압식")
    positive("EXC_HPG_LIGHTER", "라이터" in name and "가스" in f"{name} {ptype}", u_why)

    # 의료기기, 오인광고
    md_mark = "의료기기" in notice_text or MEDICAL_MARK_RE.search(img)
    exempt = u.get("is_cosmetics") or u.get("is_medical_exempt") or any(w in ptype for w in ("의약외품", "화장품", "동물용"))
    misleading = u.get("medical_claim") and not (u.get("is_cosmetics") or u.get("is_food") or u.get("is_medical_exempt"))
    positive("gate_MD", u.get("medical_device") or "의료기기" in notice_text or bool(always_device(name)), u_why)
    positive("gate_ML", misleading, u_why)
    # 의료기기 품목: 후보(상품명·고시)이거나 효능 문구가 있으면 입력의 understand.md_item(MEDICAL/OTHER/UNSURE)로 정한다
    md_hits = md_item_hits(name, f"{watch_text(notices.items())} {u.get('product_type') or ''}")
    md_hits = md_hits or md_item_hits(name, f"{watch_text(notices.items())} {img}")
    facts["gate_MDI"] = bool(md_hits)
    # 의료기기 표시 없이 허가·신고번호 문구가 있는지 (ML 트리 신호. 값이 없으면 대상 여부가 '확인 불가'가 됨)
    _lic = find_license(f"{notice_text} {img}") or LICENSE_PHRASE_RE.search(f"{notice_text} {img}")
    facts["gate_MD_LICENSE"] = bool(_lic) and not md_mark
    md_words = md_mislead_words(f"{name} {watch_text(notices.items())} {img}", extra=md_item_words(md_hits)) if md_hits else []
    put("md_item_status", *md_item_status(md_hits, bool(misleading or md_words), parse_md_answer(u.get("md_item")), bool(md_mark)))
    put("label_medical", *neg("의료기기 표시 있음", md_mark, "의료기기 표시 없음", vision_why))
    put("md_exemption", *neg("의약외품/화장품/동물용 명시", exempt, "명시 없음", u_why))
    put("md_suspicious", *neg("오인문구 or 유사품목", u.get("medical_claim") or u.get("medical_device"), "해당없음", u_why))
    said_not = bool(NOT_DEVICE_RE.search(img))
    positive("CHK_SOLEMN_SDP", said_not, vision_why)
    positive("CHK_SOLEMN_VISION", said_not, vision_why)
    positive("CHK_SOLEMN_CATEGORY", any(w in ptype for w in ("화장품", "의약외품", "위생용품")) or u.get("is_cosmetics"), u_why)
    # 고시 변경 요청 예외는 '의료기기 대기열' 상품에만 적용 (업무 기준). 공개 페이지에는 대기열 정보가 없어 적용하지 않음
    put("EXC_MD_NOTICE_CHANGE", False)
    if any(w in name for w in GIFT_WORDS):
        unknown["EXC_MD_COMPONENT"] = "상품명에 증정/사은품/구성품 문구가 있음. 구성품에 의료기기가 있는지는 사람이 확인"
    else:
        put("EXC_MD_COMPONENT", False if name else None, "상품명 없음")

    # 냉장냉동
    # 사용법·금지문·개봉 후 문장은 보관방법으로 보지 않는다 (문장 단위로 거름)
    # 공식 보관방법 배너 문구는 상품 자체의 보관방법으로 세지 않는다
    has_banner = any(is_banner_text(t) for t in img_texts) or is_banner_text("\n".join(img_texts))
    own_texts = [own_storage(t) for t in img_texts] if has_banner else img_texts
    _sents = [x for x in re.split(r"[\n.!?/·]|(?<=요)\s", " ".join(v for k, v in notices.items() if "보관" in k) + "\n" + "\n".join(own_texts)) if x.strip()]
    storage_text = " ".join(x for x in _sents if not storage_not_rule(x))
    temp_hit = next((w for w in (storage_temp_rule(x) for x in _sents) if w), "")
    cold, room = bool(COLD_RE.search(storage_text)) or bool(temp_hit), bool(ROOM_RE.search(storage_text))
    # 사람이 먹는 것만 식품. 먹는 반려동물용은 비식품이지만 보관방법은 확인돼야 통과한다
    pet, pet_why = pet_status(name, ptype, page.get("category", "")) if u.get("is_food") else ("human", "")
    is_food = bool(u.get("is_food")) and pet != "pet"
    pet_edible = bool(u.get("is_food")) and pet == "pet"
    positive("gate_food", is_food, u_why)
    cf_clear = partial and not (u.get("storage_cold") or is_food or pet_edible or CF_RULEOUT_RE.search(f"{notice_text} {img}"))
    positive("gate_CF", u.get("storage_cold") or is_food or pet_edible or cold, u_why, "" if cf_clear else vision_why)
    if pet == "unsure":
        unknown["is_food"] = "식품 여부 확인 필요: " + pet_why
    else:
        put("is_food", *neg("Food", is_food, "Non-food", u_why))
    if cold and room:
        cls = "CONDITIONAL"
    elif cold:
        cls = "DROP"
    elif room:
        cls = "APPROVE" if not vision_why or cf_clear else None
    else:
        cls = "UNKNOWN" if not vision_why or cf_clear else None
    put("storage_class", cls, vision_why + " (냉장/냉동 표기를 놓쳤을 수 있음)")
    put("nonfood_storage_class", {"DROP": "등록불가", "CONDITIONAL": "조건부", "APPROVE": "등록가능",
                                  "UNKNOWN": "조건부" if pet_edible else "등록가능"}.get(cls), vision_why)
    if not banner_grain(name) or has_banner or not is_food:
        put("EXC_CF_BANNER", False)
    else:
        put("EXC_CF_BANNER", None if vision_why else True, vision_why)
    put("EXC_CF_BANNER_EDIT", False)  # 글자만 받는 화면에서는 배너를 고쳤는지, 라벨이 맞는지 보지 않는다
    put("EXC_LABEL_MATCH", False)
    grain = any(w in name for w in GRAIN_WORDS) and not grain_processed(name)
    put("grain_variable_info", *neg("날짜노출", GRAIN_DATE_RE.search(img), "해당없음", vision_why if grain else ""))

    # 꽃불류
    flare = any(w in everything for w in FLARE_WORDS) and not any(w in everything for w in FLARE_SAFE)
    tf_clear = partial and not FIRE_WORD_RE.search(everything)
    positive("gate_TF", flare, "" if tf_clear else vision_why)
    put("tf_status", *neg("화약류", flare, "비화약류", "" if tf_clear else vision_why))

    # 제재국가 원산지
    origin = next((v for k, v in notices.items() if any(w in k for w in ("원산지", "제조국", "원산"))), "")
    label_origins = [m.group(2) for m in ORIGIN_RE.finditer(img)]
    hit = any(w in o for o in [origin] + label_origins for w in SANCTIONED)
    if hit or origin or label_origins or not vision_why:
        facts["gate_SC"] = hit
        facts["cate5_origin"] = "제재국가" if hit else ("비제재국가" if origin or label_origins else "확인불가")
    else:
        unknown["gate_SC"] = unknown["cate5_origin"] = "원산지 표기를 찾지 못했고 " + vision_why
    unknown["EXC_SC_CATE5"] = "판단 기준(가이드라인 주재료 목록) 없음"

    # 공통: 정보부족은 외국 사이트 상품처럼 상품 설명이 외국어 문장으로만 된 경우만 (수정 53, 업무 기준).
    # 상표·짧은 문구·글자 없는 사진뿐인 상세는 통과. understand.foreign_label=true 는 AI(또는 사람)가 '표시사항이 외국어'라고 본 것
    # 수정 145 (업무 확인): 상세가 외국어 설명으로만 되어 있는지만 본다. 고시에 한글 정보가 있어도 외국어 설명만 있는 상세는 정보부족
    phrases = foreign_phrases(img_texts)
    if total == 0:
        put("sdp_quality", "SDP부족")
    elif len(HANGUL_RE.findall(img)) >= SDP_MIN_HANGUL:
        put("sdp_quality", "SDP부족" if len(phrases) >= 3 and u.get("foreign_label") else "정상")
    elif vision_why:
        if notice_hangul(notices.items()) >= NOTICE_MIN_HANGUL:
            put("sdp_quality", "정상")  # 이미지를 읽지 못했지만 고시에 한글 정보가 있음
        else:
            put("sdp_quality", None, vision_why)
    elif foreign_described(phrases) or (u.get("foreign_label") is True and foreign_worth_asking(img)):
        put("sdp_quality", "SDP부족")
    else:
        put("sdp_quality", "정상")
    facts = {k: v for k, v in facts.items() if not (v == "" and k != "dg_tg_match")}
    return {"id": str(page.get("id") or name[:20]), "holds": component_watch(name, watch_text(notices.items(), img), facts), "sources": {"facts": "OK", "text": "OK"},
            "facts": facts, "unknown": unknown,
            "text": {"name": name, "notices": notice_text, "tags": str(page.get("category") or ""), "vision": img}}


def groups(result: dict) -> dict:
    """결과를 '확정 / 서류 필요 / 자료 부족 / 대상 아님' 묶음으로 나눈다."""
    g = {"decided": [], "need_docs": [], "lacking": [], "skipped": []}
    for c in result["checks"]:
        title = c.get("name") or c["check"]
        if c["verdict"] == "NA":
            g["skipped"].append(title)
            continue
        rows = c.get("findings", [])
        doc_holds = [f for f in rows if f["verdict"] == "HOLD" and NO_DOCS in f.get("message", "")]
        other_holds = [f for f in rows if f["verdict"] == "HOLD" and f not in doc_holds]
        firm = [f for f in rows if f["verdict"] in ("DROP", "REJECT")]
        if firm:
            g["decided"] += [{"verdict": f["verdict"], "check": title, "message": f["message"]} for f in firm]
        elif doc_holds:
            g["need_docs"] += [{"check": title, "message": _plain(f["message"])} for f in doc_holds]
        elif other_holds:
            g["lacking"] += [{"check": title, "message": _plain(f["message"], keep_reason=True)} for f in other_holds]
        else:
            g["decided"].append({"verdict": "APPROVE", "check": title,
                                 "message": "; ".join(f["message"] for f in rows if f.get("message"))})
    verdicts = {d["verdict"] for d in g["decided"]}
    if "DROP" in verdicts:  # 등록불가와 반려가 같이 있으면 등록불가가 최종 (업무 기준)
        g["conclusion"], g["level"] = "공개 자료만으로 등록불가(DROP) 사유가 있음" + (" (반려 사유도 있음)" if "REJECT" in verdicts else ""), "DROP"
    elif "REJECT" in verdicts:
        g["conclusion"], g["level"] = "공개 자료만으로 반려(REJECT) 사유가 있음", "REJECT"
    elif g["need_docs"] or g["lacking"]:
        g["conclusion"], g["level"] = "공개 자료에서 걸리는 것은 없음. 아래 항목은 서류 또는 추가 자료로 확인 필요", "HOLD"
    else:
        g["conclusion"], g["level"] = "모든 유형 통과", "APPROVE"
    return g


def _plain(message, keep_reason=False):
    """'판단 불가(질문?): facts.x 이유' → '질문' 또는 '질문 (이유)'"""
    m = re.match(r"(?:판단 불가|예외 확인 불가)\((.*)\): facts\.\S+\s*(.*)", message, re.S)
    if not m:
        return message
    return f"{m.group(1)} ({m.group(2)})" if keep_reason and m.group(2) else m.group(1)


def report(result: dict, product: dict) -> str:
    g = groups(result)
    out = [f"상품: {product['text']['name']}", "", "■ 공개 자료만으로 확정"]
    out += [f"  [{'통과' if d['verdict'] == 'APPROVE' else d['verdict']}] {d['check']}: {d['message']}" for d in g["decided"]] or ["  (없음)"]
    for head, key in (("■ 대상이지만 셀러 서류가 있어야 판단", "need_docs"), ("■ 자료가 부족해 판단 못 함", "lacking")):
        out += ["", head] + ([f"  {d['check']}: {d['message']}" for d in g[key]] or ["  (없음)"])
    out += ["", "■ 대상 아님: " + (", ".join(g["skipped"]) or "(없음)"), "", "결론: " + g["conclusion"]]
    return "\n".join(out)
