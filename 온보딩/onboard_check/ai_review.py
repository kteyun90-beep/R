"""AI 전체 점검 (놓친 것 찾기, 수정 173).

지금 엔진은 단어·규칙으로 걸린 것만 AI에게 다시 묻는다. 그래서 단어 목록에 없는 품목(우레탄폼, 키친마카 등)은
AI가 볼 기회조차 없이 통과했다. 여기서는 상품마다 한 번, 읽은 글자 전체를 주고 모든 검수유형을 목록에서 고르게 한 뒤
규칙 엔진의 결과와 맞춰 본다.

모드 (rules/ai_model.json 의 "ai_review"):
  "apply"   판정에 반영 (수정 175). 상품 파악 단계에서 AI 답을 합친다: 위험물 품목명이 비었으면 AI가 고른 품목으로,
            고압가스·냉장냉동·꽃불류·제재국가는 AI가 근거와 함께 '대상'이면 그 유형으로 분류해 판정 흐름을 탄다.
            의료기기·오인광고는 아직 기록만 한다.
  "record"  기록만. 판정은 바꾸지 않고 결과표·검수 화면에 'AI가 본 놓친 것'을 적는다.
  "off"     묻지 않는다.
AI의 답은 근거 문장이 원문에 실제로 있을 때만 믿는다.
"""
from __future__ import annotations

import json
import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(_ROOT, "rules", "ai_model.json")

TYPES = (  # (답 칸, 근거 칸, 이름)
    ("dg_item", "dg_quote", "위험물"),
    ("gas", "gas_quote", "고압가스"),
    ("cold", "cold_quote", "냉장냉동"),
    ("medical", "medical_quote", "의료기기·오인광고"),
    ("firework", "firework_quote", "꽃불류"),
    ("sanction", "sanction_quote", "제재국가 원산지"),
)

PROMPT = """상품 입점 검수 중입니다. 아래 상품 자료(상품명, 고시정보, 상세 이미지에서 읽은 글자, 상세 글, 구비서류 요약)를 끝까지 읽고
검수유형마다 해당하는지 답하세요. 상품 자체와, 함께 들어 있는 구성품·증정품 모두 봅니다. JSON 하나만 답하세요.

상품명: {name}
상품 종류(참고): {ptype}
상품 자료:
{text}

검수유형:
1. dg_item: 이 상품이나 구성품이 아래 '위험물·유해화학 품목' 중 하나에 해당하면 그 품목 이름을 목록에서 그대로 고르세요. 해당하지 않으면 "해당 없음", 판단할 수 없으면 "모름".
   품목 목록: {items}
2. gas: 가스가 충전된 제품(에어로졸 캔, 분사제로 뿜는 캔, 부탄·LPG·CO2 등 가스 용기, 가스 라이터)이면 "yes". 펌프·트리거 분무기, 빈 용기, 가스를 쓰는 기기(버너 본체 제외 그 위에 올리는 조리도구 등)는 "no".
3. cold: 이 상품(완성품)을 냉장·냉동·저온으로 보관하거나 배송해야 하면 "yes". 냉장고에 붙이는 물건, 냉동실에 넣는 용기, 원료 관리 설명은 "no".
4. medical: 의료기기 품목이거나, 질병·증상의 치료·완화·예방 효과가 있는 것처럼 광고하면 "yes".
5. firework: 화약을 쓰는 폭죽·꽃불·신호기이면 "yes". 화약 없는 공기압·종이 폭죽, LED 봉은 "no".
6. sanction: 원산지·제조국이 이란, 북한, 쿠바 등 제재국가로 적혀 있으면 "yes".
2~6은 "yes" | "no" | "unclear" 중 하나. 확실하지 않으면 "unclear".
각 항목의 근거(_quote)에는 판단 근거가 된 원문 구절을 고치지 말고 그대로 옮기세요. 근거가 없으면 빈 문자열.

답: {{"dg_item": "...", "dg_quote": "...", "gas": "...", "gas_quote": "...", "cold": "...", "cold_quote": "...",
"medical": "...", "medical_quote": "...", "firework": "...", "firework_quote": "...", "sanction": "...", "sanction_quote": "..."}}"""


def mode(path=None) -> str:
    try:
        with open(path or CONFIG, encoding="utf-8") as f:
            v = str((json.load(f) or {}).get("ai_review") or "record").lower()
    except (OSError, ValueError):
        v = "record"
    return v if v in ("apply", "record", "off") else "record"


def d2_compare_on(path=None) -> bool:
    """판단 전용 AI '비교' 기록(디시전2 비교 시트)을 할지. 설정이 없으면 한다. 신규 방식의 확신 재기와는 따로다 (수정 200)."""
    try:
        with open(path or CONFIG, encoding="utf-8") as f:
            return str((json.load(f) or {}).get("d2_compare") or "on").lower() != "off"
    except (OSError, ValueError):
        return True


# 판정에 반영할 때 분류 이름 (위험물은 품목명으로 따로 넣는다. 의료기기는 아직 기록만)
APPLY_CATS = (("gas", "고압가스", "고압가스"), ("cold", "냉장냉동", "냉장냉동"), ("firework", "꽃불류", "꽃불류"), ("sanction", "제재국가", "제재국가 원산지"))


def build_text(notices="", vision="", sdp="", docs="") -> str:
    """AI에 보낼 상품 자료 (읽은 글자 전체)."""
    sdp = re.sub(r"<[^>]+>|&nbsp;", " ", str(sdp or ""))
    parts = [("고시", notices), ("상세 이미지 글자", vision), ("상세 글", sdp), ("구비서류", docs)]
    return re.sub(r"[ \t]+", " ", "\n".join(f"[{k}] {v}" for k, v in parts if str(v or "").strip()))


def item_list(table: dict) -> list:
    """AI가 고를 위험물·유해화학 품목 (검수 없이 승인 품목은 빼고, 등록불가·DG 검수·TG 지정)."""
    out = []
    for kind in ("drop", "dg", "tg"):
        for row in table.get(kind) or []:
            if row.get("item_only"):
                continue
            for w in row.get("words") or []:
                if w not in out:
                    out.append(w)
    return out


def _flat(x) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", str(x or "")).lower()


def clean(raw, items, text) -> dict:
    """AI 답 검사 → {칸: (값, 근거)}. 근거 구절이 원문에 없으면 그 칸의 'yes'·품목은 '모름'으로 낮춘다."""
    if not isinstance(raw, dict):
        return {}
    whole, out = _flat(text), {}
    for key, qkey, _ in TYPES:
        v, q = str(raw.get(key) or "").strip(), str(raw.get(qkey) or "").strip()
        if key == "dg_item":
            v = next((i for i in items if _flat(i) == _flat(v)), v if v in ("해당 없음", "모름") else "모름")
            hit = v not in ("해당 없음", "모름")
        else:
            v = v.lower() if v.lower() in ("yes", "no", "unclear") else "unclear"
            hit = v == "yes"
        if hit and not (q and len(_flat(q)) >= 2 and _flat(q) in whole):
            v = "모름" if key == "dg_item" else "unclear"
        out[key] = (v, q[:120])
    return out


# 검수유형별로 규칙 엔진이 '대상'으로 본 사실 (하나라도 True면 대상)
GATES = {"dg_item": ("gate_DG", "gate_TG"), "gas": ("gate_HPG",), "cold": ("gate_CF",),
         "medical": ("gate_ML", "gate_MD", "gate_MDI"), "firework": ("gate_TF",)}


D2_CUT = 0.8  # 디시전 2만 대상이라고 할 때 기록하는 확률 기준


def rule_state(key, facts, unknown):
    """규칙 엔진이 그 유형을 대상으로 봤는지 → (대상, 모름)."""
    if key == "sanction":
        return facts.get("cate5_origin") == "제재국가", "cate5_origin" in unknown
    gates = GATES[key]
    return any(facts.get(g) is True for g in gates), any(g in unknown for g in gates)


def compare(ans: dict, facts: dict, unknown: dict, d2: dict = None) -> tuple:
    """AI 답과 규칙 엔진 결과 대조 → (놓친 것 목록, 다른 것 목록). 규칙이 '모름'(보류)인 유형은 놓친 것으로 치지 않는다.

    d2: 디시전 2의 '예' 확률 {칸: p}. 있으면 지적 옆에 확률을 붙이고, Flash는 대상이라 하지 않았는데 디시전 2만 D2_CUT 이상이면 따로 적는다."""
    missed, other = [], []
    d2 = d2 or {}
    for key, _, name in TYPES:
        p = d2.get(key)
        if p is None or key in ans and (ans[key][0] not in ("해당 없음", "모름") if key == "dg_item" else ans[key][0] == "yes"):
            continue
        rule_yes, rule_unknown = rule_state(key, facts, unknown)
        if p >= D2_CUT and not rule_yes and not rule_unknown:
            missed.append(f"AI 점검(디시전 2만) — {name}: 규칙은 대상 아님, 디시전 2 확률 {p:.2f}")
    for key, _, name in TYPES:
        if key not in ans:
            continue
        v, q = ans[key]
        ai_yes = v not in ("해당 없음", "모름") if key == "dg_item" else v == "yes"
        ai_no = v == "해당 없음" if key == "dg_item" else v == "no"
        rule_yes, rule_unknown = rule_state(key, facts, unknown)
        what = f"'{v}'" if key == "dg_item" else ""
        pd = f" (디시전 2 확률 {d2[key]:.2f})" if d2.get(key) is not None else ""
        if ai_yes and not rule_yes and not rule_unknown:
            missed.append(f"AI 점검 — {name}: 규칙은 대상 아님, AI는 대상{(' ' + what) if what else ''}" + (f" — 근거 \"{q[:60]}\"" if q else "") + pd)
        elif ai_no and rule_yes:
            other.append(f"AI 점검 — {name}: 규칙은 대상, AI는 대상 아님")
    return missed, other
