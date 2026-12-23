"""기존 엔진(v9 계열)을 불러 제품마다 새 엔진 입력을 만든다.

기존 엔진 폴더(안에 engine/ 패키지가 있는 폴더)를 지정하면, 기존 엔진의 함수를 그대로 써서
상품 데이터 → 이미지 → 분류 → 서류 검증 → 판정 문맥을 만들고, 변환된 규칙이 읽는 facts 값을 뽑는다.

기존 엔진과 다른 점은 세 가지다.

1. "못 찾음"과 "없음"을 구분한다.
   기존 엔진의 조건 계산은 못 찾았을 때 기본값("서류없음", "비대상", "표시 없음" 등)을 돌려준다.
   여기서는 찾은 값(양성)은 그대로 쓰고, 기본값은 그 값을 구하는 데 쓴 출처가 온전할 때만 인정한다.
   출처가 실패했으면 fact를 비운다 (새 엔진에서 HOLD).
     understand  상품 이해(LLM) 실패 또는 캐시 없음
     vision      이미지 일부가 분석되지 않았거나 결과를 읽지 못함
     docs        첨부 서류가 있는데 파싱 결과가 없거나 일부 실패
     storage     보관방법 대조 실패
     product     상품 데이터 자체를 찾지 못함

2. 기존 엔진에 계산 코드가 없던 값을 채운다 (아래 "보완 계산").
   기존 엔진이 이미 만들어 둔 자료(분류 결과, 이미지 글자, 서류 파싱 결과)만 쓰고 새 외부 호출은 없다.
     seller_cancel        상품명의 입점취소 문구
     sdp_quality          상세 이미지 유무, 한글 유무
     label_hazard_mark    이미지와 고시의 위험물 유별 표기
     label_medical        고시 + 이미지의 의료기기 표시
     tf_status            분류 결과의 꽃불류
     cate5_origin         고시 원산지, 이미지의 원산지 표기
     grain_variable_info  분류 결과의 가변정보
     cas_tg_result        MSDS 파싱 결과의 규제물질과 함량
     hpg_cert_pressure    고압가스확인서 파싱 결과
     EXC_MD_COMPONENT     상품명에 증정/사은품/구성품이 없으면 '아님'

3. 상품 이해(LLM) 결과를 저장한다. 기존 엔진은 메모리에만 두어 실행마다 다시 부르고,
   실패하면 빈 값으로 "비대상" 처리했다. 성공한 결과만 <cache>/understand/ 에 저장해 재사용한다.
"""
from __future__ import annotations

import contextlib
import hashlib
import threading
import importlib
import json
import os
import re
import sys
import time

from . import explain
from . import ai_review as air
from . import word_judge as wj
from . import banner as bn
from . import chem_lookup as chem
from . import label_match as lm
from . import decision2 as d2
from . import forest as fr
from . import gate
from . import ocr_read as ocr
from . import warehouse as wh
from . import cost_book as cb
from . import read_help as rh
from . import word_lists as wl
from .doc_rules import (chem_set_instead, DOC_IDS_PROMPT, DOC_NO_IDS, merge_details, pledge_match_notes, LABEL_HINT_RE, labels_of, where_all, DOC_PROMPT, FLASH_LIMIT_C, KIND_KO, LICENSE_PHRASE_RE, MAIN_ORIGIN_ITEMS, ORIGIN_NOINFO, TF_KINDS, TF_PROMPT,
                        TF_STRONG_RE, chem_pledge_state, clean_detail, ext_label, find_license, food_doc_state, gas_cert_state,
                        hpg_phrases, label_issue, label_names, msds_state, of_kind, pledge_name_notes, quote_in, same_name, same_pledge_state, tg_stated)

SKIP = object()  # 이 제품에는 해당 없는 값 (비우되 '확인 불가'로 세지 않음)

# ---- 기존 엔진 노드: (의존 출처, 못 찾았을 때 돌려주는 기본값) ----
# 기본값이 나왔는데 의존 출처가 실패했으면 '확인 불가'로 본다. 기본값이 아닌 값은 찾은 것이므로 그대로 쓴다.
NODES = {
    "DG_S1_HAZARD_TEST": ({"docs"}, "서류없음"),
    "DG_S2_MSDS15": ({"docs"}, "서류없음"),
    "DG_S2_MSDS9": ({"docs"}, "자료없음"),
    "DG_S3_PLEDGE": ({"docs"}, "불완전"),
    "MD_PERMIT_CHECK": ({"docs"}, "형식 불일치"),
    "MD_NOT_DEVICE": ({"understand"}, "명시 없음"),
    "MD_CHECK_NEEDED": ({"understand"}, "해당없음"),
    "ML_REAL_MD_CHECK": ({"docs"}, "서류 없음"),
    "HPG_ROOT": ({"understand"}, "비대상"),
    "HPG_AXIAL_CHECK": ({"understand"}, "비축압식"),
    "HPG_KFI_CHECK": ({"docs"}, "불일치/실패"),
    "CF_FOOD_CHECK": ({"understand"}, "Non-food"),
    "CF_FOOD_REPORT": ({"docs"}, "서류 불완전"),
}
# 서류는 있는데 기본값이 나온 경우: 기존 엔진이 내용을 읽지 못한 것
DOC_FALLBACK = {"DG_S1_HAZARD_TEST": "위험물판정시험결과서", "DG_S2_MSDS15": "MSDS"}
CHECKS = {
    "CHK_SOLEMN_SDP": {"understand", "vision"},
    "CHK_SOLEMN_DOC": {"docs"},
    "CHK_SOLEMN_VISION": {"understand", "vision"},
    "CHK_SOLEMN_CATEGORY": {"understand"},
}
# 이미지 일부를 못 읽었을 때 '대상 아님'으로 확정하는 근거 단어 (보관방법 판단용 COLD_WORD_RE와 따로 둔다)
CF_RULEOUT_RE = re.compile(r"냉장|냉동|0\s*~\s*10\s*℃|-\s*18\s*℃|아이스박스|드라이아이스")
GAS_WORD_RE = re.compile(r"스프레이|에어로졸|에어졸|미스트|분사|가스|부탄|LPG|무스|휘핑|폼\s*클렌|충전식|압축|고압|aerosol|spray", re.I)
FIRE_WORD_RE = re.compile(r"화약|불꽃|꽃불|폭죽|축포|스파클|크래커|팡팡|연막|신호탄|신호기|조명탄|성냥|딱총|폭음|firework|sparkler", re.I)
TARGET_GATES = ("gate_ML", "gate_MD", "gate_MDI", "gate_CF", "gate_DG", "gate_HPG", "gate_TF", "gate_SC", "gate_TG", "gate_food")
MD_MARK_RE = re.compile(r"(체외진단)?의료기기(?!\s*(가|이)?\s*(아닌|아님|아닙))")
GATES = ("gate_MD_LICENSE", "gate_MDI", "gate_ML", "gate_MD", "gate_CF", "gate_DG", "gate_HPG", "gate_food", "gate_TF", "gate_SC", "gate_HPG_CERT", "gate_TG", "hpg_plain_container")

# ---- 보완 계산에 쓰는 문구 (판정 트리의 노드 설명에서 가져옴) ----
CANCEL_RE = re.compile(r"(사용|등록)\s*[xX×]|판매\s*중지|판매\s*종료|입점\s*취소|코드\s*변경")
_HAZARD_KIND = r"(?:알코올류|제?\s*[1-4]\s*석유류|특수\s*인화물|동식물유류|인화성\s*액체|가연성\s*고체|산화성|금수성|자기\s*반응성|자연\s*발화성)"
_HAZARD_RAW = re.compile(r"제\s*[1-6]\s*류(?!\s*의약)|(?<!\d)[1-6]\s*류\s*[:,(/·]?\s*(?:" + _HAZARD_KIND + r"|위험물)|제?\s*[1-4]\s*석유류|특수\s*인화물")
# 위험물 품목이 아닌 상품까지 등록불가로 만들 때는 '제4류 제3석유류'처럼 유별과 품명이 같이 있거나, 품명 근처에 법 이름·위험등급이 있어야 한다.
# 소화기의 '적응화재: 제4류 위험물', 위험물 보관함, 수험서 같은 글은 그 상품이 위험물이라는 표시가 아니다
_HAZARD_PAIR = re.compile(r"제?\s*[1-6]\s*류\s*[:,(/·]?\s*(?:위험물\s*[:,(/·]?\s*)?" + _HAZARD_KIND)
_HAZARD_NAME = re.compile(r"제?\s*[1-4]\s*석유류|특수\s*인화물|알코올류|동식물유류")
_HAZARD_LAW = re.compile(r"위험물\s*안전\s*관리법|위험\s*등급|화기\s*엄금|소방법")
_HAZARD_OTHER_AFTER = re.compile(r"^[^.\n]{0,15}(화재|저장|취급소|보관|운반|전용|적응|흡착|시험)")
_HAZARD_OTHER_BEFORE = re.compile(r"(적응|소화|흡착|보관|저장|운반)[^.\n]{0,15}$")
HAZARD_OTHER_ITEMS = wl.words("hazard_mark_other_items")
_HAZARD_NEG_AFTER = re.compile(r"^.{0,30}?(해당\s*(사항\s*)?없|비\s*해당|비대상|아님|아닙|아닌|아니|미해당|해당하지)")
_HAZARD_NEG_BEFORE = re.compile(r"(비\s*위험물|위험물\s*아님|비해당)[^.\n]{0,15}$")


class _HazardMark:
    """위험물 유별 표기('제4류 제2석유류' 등)를 찾는다. 뒤 30자 안에 '해당없음·아님' 같은 말이 있거나
    앞에 '비위험물'이 있으면 표기로 보지 않는다 (예: '위험물안전관리법: 제4류 해당없음')."""

    def search(self, text):
        text = str(text or "")
        for m in _HAZARD_RAW.finditer(text):
            if _HAZARD_NEG_AFTER.search(text[m.end():m.end() + 40]) or _HAZARD_NEG_BEFORE.search(text[max(0, m.start() - 25):m.start()]):
                continue
            return m
        return None


HAZARD_RE = _HazardMark()


def product_hazard_mark(text, name=""):
    """그 상품이 위험물이라는 정확한 표시('제4류 제3석유류 / 위험등급 III')의 원문. 없으면 ''. 품목과 상관없이 쓰므로 HAZARD_RE보다 좁다."""
    text = str(text or "")
    if any(w in str(name or "") for w in HAZARD_OTHER_ITEMS):
        return ""
    for m in sorted([*_HAZARD_PAIR.finditer(text), *_HAZARD_NAME.finditer(text)], key=lambda x: (x.start(), -x.end())):
        before, after = text[max(0, m.start() - 60):m.start()], text[m.end():m.end() + 60]
        if not _HAZARD_PAIR.fullmatch(m.group(0)) and not _HAZARD_LAW.search(before + " " + after):
            continue
        if _HAZARD_NEG_AFTER.search(after[:40]) or _HAZARD_NEG_BEFORE.search(before[-25:]) or _HAZARD_OTHER_AFTER.search(after) or _HAZARD_OTHER_BEFORE.search(before):
            continue
        return m.group(0).strip()
    return ""


def label_hazard_text(details, docs):
    """셀러가 제출한 라벨에 적힌 위험물 표기 글 (라벨만 본다. MSDS·확약서 본문의 성분별 유별은 라벨 표기가 아니다)."""
    out = [d.get("label_dg_text") or "" for d in labels_of(details)]
    for p in docs or []:
        if re.search(r"라벨|표시\s*사항|label", str(p.get("doc_type") or ""), re.I):
            out += [str(p.get("summary") or "")] + [str(x) for x in p.get("key_findings") or []]
    return " / ".join(x for x in out if x)
SANCTIONED = list(wl.words("sanctioned"))  # 단어 목록은 rules/word_lists.json
ORIGIN_RE = re.compile(r"(원산지|제조국)\s*[:：]?\s*([^\n,;]{1,20})")
ORIGIN_HINT_RE = re.compile(r"원산지|제조국|생산국|made\s*in|country\s*of\s*origin", re.I)
# 상품명의 'OO산'. '북한산'은 산 이름이기도 해서(북한산 등산 양말) 상품명만으로는 정하지 않는다
SANCTION_NAME_RE = re.compile(r"(?<![가-힣])(" + "|".join(re.escape(w) for w in SANCTIONED if re.search(r"[가-힣]", w) and w != "북한") + r")\s*산(?![가-힣])")
# 원재료 줄의 'OO산' 원산지: '석류착즙액 40%(튀르키예산, 석류 100%)', '석류농축액(이란산)'.
# '구연산·젖산·엽산'처럼 '산'으로 끝나는 성분 이름은 원산지가 아님
_ORIGIN_SAN_RE = re.compile(r"(?:^|[\s(\[,/:：])([가-힣]{2,8})\s*산(?![가-힣])")
ACID_WORDS = wl.words("acid_words")


# 원재료 줄에 '산' 없이 나라 이름과 비율만 쓴 원산지: '커피원두 100% (콜롬비아 50%, 에티오피아 25%, 브라질 25%)'
ORIGIN_COUNTRIES = wl.words("origin_countries")
_COUNTRY_PCT_RE = re.compile(r"(?<![가-힣])(" + "|".join(sorted(ORIGIN_COUNTRIES, key=len, reverse=True))
                             + r")\s*(?:산\s*)?(?:\(\s*)?\d+(?:\.\d+)?\s*%")


def ingredient_origins(text, item=""):
    """원재료 글자에서 원산지를 찾는다: 'OO산', 또는 '나라 이름 + 비율(콜롬비아 50%)'.
    item이 있으면 그 원료가 나온 뒤 60자 안에서만."""
    t = str(text or "")
    if item:
        spans = [t[m.start():m.start() + 60] for m in re.finditer(re.escape(item), t)]
    else:
        spans = [t]
    out = []
    for sp in spans:
        for m in _ORIGIN_SAN_RE.finditer(sp):
            w = m.group(1)
            if w not in ACID_WORDS and w not in out:
                out.append(w)
        for m in _COUNTRY_PCT_RE.finditer(sp):
            if m.group(1) not in out:
                out.append(m.group(1))
    return out


GIFT_WORDS = list(wl.words("gift_words"))
# "이름은 규제 품목 같지만 실제로는 대상이 아닌 유형" 표. 규칙 파일(rules/legacy_patch.json)의 out_of_scope 에 있다.
# 코드를 고치지 않고 표에 줄을 추가해 늘린다. 예: 도장 도구, 가스를 쓰지 않는 전기식 라이터.
OOS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "legacy_patch.json")


def load_out_of_scope(path=None):
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            return json.load(f).get("out_of_scope", [])
    except (OSError, ValueError):
        return []


def oos_key(row):
    return "oos_" + row["id"]


_NOT_INCLUDED_RE = re.compile(r"^\s*(은|는|이|가|을|를|도)?\s*(없이|없어도|필요\s*없|필요없|불필요|미포함|별도|X\b|안\s*써도|사용\s*안)")


# 짧은 단어가 다른 낱말의 일부로 쓰인 경우 (예: '신나'(시너) ↔ '신나는', '신나게'). 단어 바로 뒤 글자로 거른다
_FALSE_FRIEND_NEXT = {"신나": re.compile(r"[는게요고서며지도했해하던든니ㄴ]")}


def has_word(word, text):
    """단어가 글자에 있는지. 다른 낱말의 일부로 쓰인 경우(_FALSE_FRIEND_NEXT)는 없는 것으로 본다."""
    guard = _FALSE_FRIEND_NEXT.get(word)
    i = text.find(word)
    while i >= 0:
        if not guard or not guard.match(text[i + len(word):i + len(word) + 1]):
            return True
        i = text.find(word, i + 1)
    return False


def _mentioned(word, text):
    """단어가 글자에 있는지. '워셔액 없이도', '세정제 별도 구매'처럼 들어 있지 않다는 뜻이거나
    다른 낱말의 일부('신나는')면 없는 것으로 본다."""
    guard = _FALSE_FRIEND_NEXT.get(word)
    i = text.find(word)
    while i >= 0:
        nxt = text[i + len(word):i + len(word) + 12]
        if not _NOT_INCLUDED_RE.match(nxt) and not (guard and guard.match(nxt[:1])):
            return True
        i = text.find(word, i + 1)
    return False


def oos_status(row, name, other_text, hazard_mark_found, text_incomplete_why="", ptype="", judge=None):
    """상품이 표의 한 유형(row)에 해당해 검수를 면제해도 되는지. (값, 이유)를 돌려준다.

    True   상품명이 그 유형이고, 막는 단어·위험물 표기가 없고, 자료를 다 읽었음 → 면제
    False  그 유형이 아님 → 면제 없이 정상 검사
    None   그 유형으로 보이지만 확정할 수 없음 → 면제하지 않고 정상 검사, 이유를 남김

    judge(단어들, 확인하려는 것, 글자) → 취소할 단어 집합. 막는 단어가 걸렸을 때 AI가 문맥으로 다시 본다 (없으면 단어만으로 판단).
    """
    label = row.get("label", row["id"])

    def first_left(hits, meaning):
        if hits and judge:
            drop = judge(hits, meaning, f"{name} {other_text}")
            hits = [w for w in hits if w not in drop]
        return hits[0] if hits else ""

    if not name:
        return None, "상품명 없음"
    by_type = next((w for w in row.get("type_any", []) if w in str(ptype or "")), "")
    # 상품명은 '클리너·세척'처럼 애매한데, 상품 종류나 이미지 글자에 도구 근거(극세사 패드, 손잡이 등)가 있는 경우
    by_clue = any(w in name for w in row.get("clue_name_any", [])) and \
        next((w for w in row.get("clue_text_any", []) if w in f"{ptype or ''} {other_text}"), "")
    if not any(w in name for w in row.get("name_any", [])) and not by_type and not by_clue:
        return False, ""
    if hazard_mark_found:
        return None, f"{label}(으)로 보이지만 위험물 유별 표기가 있음"
    hit = next((w for w in row.get("name_block", []) if w in name), "")
    if hit:
        return None, f"{label}(으)로 보이지만 상품명에 '{hit}'가 있어 확정할 수 없음"
    # 세트·증정 상품은 이름만으로 막지 않고 구성품을 본다: 고시·이미지에 화학제품 구성품이 있으면 면제하지 않는다
    set_word = next((w for w in row.get("set_words", []) if w in name), "")
    if set_word:
        hit = first_left([w for w in row.get("set_block", []) if has_word(w, f"{name} {other_text}")],
                         f"{label} {set_word} 상품의 구성품에 화학제품이 실제로 들어 있는지")
        if hit:
            return None, f"{label} {set_word} 상품인데 구성품에 '{hit}'가 있음"
        if text_incomplete_why:
            return None, f"{label} {set_word} 상품인데 구성품을 다 확인하지 못함 ({text_incomplete_why})"
    hit = first_left([w for w in row.get("text_block", []) if _mentioned(w, f"{name} {other_text}")],
                     f"{label}(으)로 보이는 이 상품에 화학제품·액체가 실제로 들어 있는지")
    if hit:
        return None, f"{label}(으)로 보이지만 고시·이미지에 '{hit}' 문구가 있음"
    # 용량 표기는 상품명이 애매해 도구 근거로만 판단한 경우에만 막는다 (스프레이건 '컵 용량 600ml' 같은 도구 사양은 막지 않음)
    by_name = any(w in name for w in row.get("name_any", [])) or by_type
    m = re.search(row["volume_block"], f"{name} {other_text}") if row.get("volume_block") and not by_name else None
    if m:
        return None, f"{label}(으)로 보이지만 용량 표기('{m.group(0)}')가 있어 액체 제품일 수 있음"
    if text_incomplete_why:
        return None, f"{label}(으)로 보이지만 자료를 다 확인하지 못함 ({text_incomplete_why})"
    return True, ""


# 고압가스가 들어 있다는 글자 근거. 하나라도 있으면 '일반 용기'로 보지 않는다.
# 글자에서 가스 이름을 찾는 정규식. 성분 이름이 비슷할 뿐인 것(부탄다이올·프로판올 등)과 '가스 미사용·부탄 FREE' 같은 부정 표현은 뺀다
_GAS_NOT = r"(?!.{0,10}?(미\s*사용|미\s*함유|미\s*포함|미\s*충전|무\s*첨가|없는|없이|없음|없습|아님|아닌|아닙|않|free|zero|제로))"
GAS_NAME_RE = re.compile(r"(?:(?<!논)(?<!논-)(?<!논 )에어로졸|에어졸|LPG|부탄(?!\s*(?:다이|디|트리)?\s*(?:올|온|산|엔))|프로판(?!\s*(?:다이|디|트리)?\s*(?:올|온|산|엔))|분사제"
                         r"|고압\s*가스|압축\s*가스|액화\s*가스|가스\s*충전|충전\s*가스|(?<![A-Za-z])DME(?![A-Za-z])|디메틸\s*에(?:테르|터)|다이메틸\s*에터"
                         r"|(?:iso)?butane(?!diol)|propane(?!diol))" + _GAS_NOT, re.I)


# ---- AI에 보낼 글 고르기 (수정 164) ----
# 예전에는 긴 글을 앞에서 잘라(600·800·1500·2500자) 보내서, 근거가 뒤쪽에 있으면 AI가 보지 못했고 그런 일이 있었다는 기록도 없었다.
# 이제 길면 근거 단어가 나온 곳 앞뒤를 모아 보내고, 다 담지 못하면 메모를 남긴다.
SINGLE_FOCUS_WORDS = ("원액", "100%", "100 %", "단일", "성분", "원료", "혼합", "배합", "함유", "첨가", "계면활성제", "향료", "효소", "넣은", "추가")
SCENT_FOCUS_WORDS = ("향", "오일", "에센셜", "프래그런스", "디퓨저", "포함", "구성", "별도", "무향")


# AI 질문에 보내는 글의 한도 (수정 170). 상세페이지는 이미지마다 나눠 읽으므로 합쳐도 대개 이보다 짧다.
# 한도 안이면 읽은 글자 전체를 보내고(문맥을 다 보고 판단), 넘을 때만 근거 단어 주변으로 줄인다.
AI_TEXT_MAX = 12000


def ai_focus(text, words, limit=AI_TEXT_MAX, pad=80):
    """AI에 보낼 글 → (글, 메모). limit보다 짧으면 그대로. 길면 words(단어 목록 또는 정규식)가 나온 곳 앞뒤 pad자씩을 모으고,
    남는 자리에 글 앞부분을 채운다. 근거 자리를 다 담지 못했거나 근거 단어가 하나도 없으면 메모를 돌려준다."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text, ""
    if hasattr(words, "finditer"):
        found = [(m.start(), m.end()) for m in words.finditer(text)]
    else:
        found = [(m.start(), m.end()) for w in dict.fromkeys(x for x in words or () if x) for m in re.finditer(re.escape(str(w)), text)]
    spans = []
    for a, b in sorted((max(0, a - pad), min(len(text), b + pad)) for a, b in found):
        if spans and a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b))
        else:
            spans.append((a, b))
    keep, used = [], 0
    for a, b in spans:
        if used + (b - a) > limit:
            break
        keep.append((a, b))
        used += b - a
    missed = len(spans) - len(keep)
    room = limit - used
    if room > 0:  # 남는 자리는 글 앞부분(상품 소개)으로 채운다
        head_end = min(room, keep[0][0] if keep else room)
        if head_end > 0:
            keep.insert(0, (0, head_end))
    out = " … ".join(text[a:b] for a, b in keep)
    if not found:
        return out, f"글 {len(text)}자 중 앞 {len(out)}자만 보냄 (근거 단어가 없음)"
    if missed:
        return out, f"글 {len(text)}자, 근거 자리 {len(spans)}곳 중 {len(spans) - missed}곳만 보냄 ({limit}자 제한)"
    return out, ""


def gas_text(text):
    """글자에서 찾은 가스 근거 하나. 없으면 빈 문자열."""
    m = GAS_NAME_RE.search(str(text or ""))
    return m.group(0).strip() if m else ""


# 가스버너에 올려 쓰는 조리도구(불판·구이판)는 가스가 들어 있지 않다 (수정 159). 상품명의 '가스버너'는 쓰는 곳을 적은 말이다
BURNER_WORD_RE = re.compile(r"가스\s*버너|버너|가스\s*레인지|가스\s*렌지")
COOKWARE_RE = re.compile(r"불판|구이\s*판|그리들|그릴\s*팬|구이\s*팬|석쇠|철판|전골\s*팬|후라이\s*팬|프라이\s*팬|솥뚜껑")


def burner_cookware(name, ptype="", category="", text="", images=(), gas_mark=False):
    """가스버너용 조리도구이고 가스 근거가 없으면 그 조리도구 낱말, 아니면 ''.

    버너라는 말이 상품명·상품 종류에 있고, 상품명·상품 종류·카테고리에 조리도구 낱말이 있을 때만.
    가스 이름(부탄·LPG 등), 가스실린더 그림문자, 에어로졸 용기·가스 표기가 하나라도 있으면 그대로 둔다."""
    head = f"{name} {ptype}"
    m = COOKWARE_RE.search(f"{head} {category}")
    if not m or not BURNER_WORD_RE.search(head):
        return ""
    if gas_mark or gas_text(f"{head} {text}") or any(x.get("aerosol_can") is True or x.get("gas_marking") is True for x in images or () if isinstance(x, dict)):
        return ""
    return m.group(0)


# ---- 그림문자 종류: 도형 규칙(OpenCV) 대신 이미지 분석 AI에게 직접 묻는다 ----
# 기존 엔진의 OpenCV 감지기는 마름모는 찾지만 안의 그림은 거의 못 맞힌다 (느낌표를 가스실린더로 분류).
# 그래서 기존 엔진의 이미지 분석 질문에 'ghs_types' 한 줄을 끼워 넣는다. 추가 호출은 없다.
GHS_KINDS = ["flame", "flame_over_circle", "exploding_bomb", "corrosion", "gas_cylinder",
             "skull", "exclamation", "health_hazard", "environment"]
_GHS_FIELD = '  "ghs_types": ["보이는 GHS 그림문자 종류. 없으면 빈 배열"],\n'
_GHS_HELP = ("- ghs_types: 빨간 마름모 테두리 안의 GHS 그림문자가 보이면, 보이는 것마다 아래 중 하나를 배열에 넣으세요. "
             "없으면 빈 배열 []. 확실하지 않은 것은 넣지 마세요.\n"
             "  * flame: 불꽃 (인화성)\n  * flame_over_circle: 원 위의 불꽃 (산화성)\n  * exploding_bomb: 폭발하는 폭탄\n"
             "  * corrosion: 손과 금속에 액체가 떨어지는 그림 (부식성)\n"
             "  * gas_cylinder: 비스듬히 누운 가스 용기 (고압가스). 느낌표와 혼동하지 마세요.\n"
             "  * skull: 해골과 교차한 뼈 (급성독성)\n  * exclamation: 느낌표 (자극성)\n"
             "  * health_hazard: 사람 상반신에 별 모양 (건강유해)\n  * environment: 죽은 나무와 물고기 (환경유해)\n")
# ---- 의료기기 아님 소명: 상세 이미지의 작은 글씨 안내문은 texts에 빠지기 쉬워 따로 옮겨 적게 한다 ----
_NOTMD_FIELD = '  "not_medical_quote": "의료기기 아님 소명 문장. 없으면 빈 문자열",\n'
_NOTMD_HELP = ("- not_medical_quote: '본 제품은 의료기기가 아닙니다', '공산품입니다', '질병 치료 목적이 아닙니다'처럼 "
               "의료기기가 아니라고 밝히는 문장이 보이면 그대로 옮겨 적으세요. 없으면 빈 문자열\n")
# ---- 분사 장치: '에어로졸 캔인가(예/아니오)' 하나로는 금속 펌프 용기와 구분이 안 된다. 더 잘게 묻는다 ----
SPRAY_DEVICES = ["aerosol_valve", "finger_pump", "trigger", "dropper", "none", "unknown"]
_SPRAY_FIELD = ('  "spray_device": "aerosol_valve|finger_pump|trigger|dropper|none|unknown",\n'
                '  "gas_marking": true/false,\n  "spray_confidence": "high|low",\n')
_SPRAY_HELP = ("- spray_device: 제품이 내용물을 뿌리는 용기일 때, 분사 장치를 고르세요.\n"
               "  * aerosol_valve: 에어로졸 밸브. 누르고 있는 동안 가스 압력으로 계속 나오는 버튼. 밀봉된 금속 캔 위에 달려 있음\n"
               "  * finger_pump: 손가락 펌프. 한 번 누를 때 한 번 나옴. 향수병·미스트·공병 형태, 머리 부분을 돌려 열 수 있음\n"
               "  * trigger: 방아쇠(트리거)식 분무기\n"
               "  * dropper: 스포이드(드로퍼) 용기. 고무 꼭지를 눌러 방울로 덜어 쓰는 병. 뿌리는 용기가 아님\n"
               "  * none: 뿌리는 용기가 아님\n  * unknown: 뿌리는 용기 같지만 이 이미지로는 장치를 알 수 없음\n"
               "- gas_marking: 이미지에 가스·분사제 표기(LPG, 부탄, 프로판, DME, 질소, 압축가스, 분사제, 고압가스)나 "
               "가압 용기 경고(화기 주의, 40℃ 이상 보관 금지, 구멍을 뚫어 버릴 것)가 글자로 보이면 true\n"
               "- spray_confidence: spray_device 판단이 확실하면 high, 추측이면 low\n")


def _only_prompt(what, field, help_text):
    return (f"이 상품 이미지에서 {what} 보고 JSON으로만 답변하세요.\n```json\n{{\n" + field.rstrip(",\n")
            + "\n}\n```\n" + help_text + "JSON만 답변하세요.")


# ---- 용기 몸통: 분사 머리 모양만으로는 가스 용기인지 알 수 없다 (캔 위에 방아쇠 손잡이를 단 거품 제품이 있다). 몸통과 펌프 증거를 따로 묻는다 ----
_BODY_FIELD = ('  "container_body": "metal|clear|plastic|none|unknown",\n  "pump_proof": "straw|screw|text|none",\n'
               '  "container_mark": "metal|plastic|glass|none",\n  "container_why": "몸통 재질을 그렇게 본 이유 한 마디",\n')
_BODY_HELP = ("- container_body: 내용물을 뿌리거나 거품으로 짜내는 제품의 용기 몸통. 머리(손잡이·버튼) 모양은 보지 말고 몸통만 보세요.\n"
              "  * metal: 금속 캔·금속 병으로 보임. 어깨까지 이음새 없이 둥글게 이어지거나, 목이 금속 테로 눌려 막혀 있거나, 바닥이 캔처럼 말려 있음\n"
              "  * clear: 속이 비치는 병\n  * plastic: 비치지 않는 플라스틱 병. 확실할 때만\n"
              "  * none: 뿌리거나 짜내는 제품이 아님\n  * unknown: 이 이미지로는 알 수 없음. 금속인지 플라스틱인지 헷갈리면 unknown\n"
              "- pump_proof: 가스 없이 펌프로 뿌리는 용기라는 눈에 보이는 증거\n"
              "  * straw: 병 속에 빨대(관)가 보임\n  * screw: 머리를 돌려 여는 나사식 목이 보임\n"
              "  * text: '펌프식', '가스 미사용', '무가스' 같은 글자가 있음\n"
              "  * none: 그런 증거가 안 보임. '미스트', '안개 분사', '미세 분사'라는 말은 증거가 아님\n"
              "- container_mark: 용기 본체의 분리배출 표시(삼각 화살표)나 재질 글자. 캔류·알루미늄·철이면 metal, PET·HDPE·PP 등 플라스틱이면 plastic, 유리면 glass. "
              "뚜껑·펌프·포장 상자·비닐의 표시는 세지 말고, 어느 부분의 표시인지 모르거나 안 보이면 none\n"
              "- container_why: container_body를 그렇게 고른 이유를 눈에 보인 것으로 15자 안에 (예: '목의 금속 테', '어깨까지 이음새 없음', '속이 비침'). 없으면 빈 문자열\n")

MD_LABEL_ONLY_PROMPT = _only_prompt(
    "'의료기기' 표시가 어디에 있는지", '  "md_label": "real|design|text|none|unclear",\n',
    "- md_label: '의료기기' 또는 '체외진단의료기기' 글자가\n"
    "  * real: 실제 제품·포장(상자, 용기, 파우치)을 찍은 사진 위에 인쇄돼 있음\n"
    "  * design: 인쇄용 도안·시안·평면 그림(전개도, 라벨 디자인 파일)에만 있음\n"
    "  * text: 상세페이지에 글자로 따로 적은 표·안내 문구(제품명·모델명·허가번호를 나열한 기재사항 박스, '본 제품은 의료기기입니다' 문구)에만 있음\n"
    "  * none: 그런 글자가 없음\n  * unclear: 구분할 수 없음\n")
GHS_ONLY_PROMPT = _only_prompt("GHS 그림문자(빨간 마름모 테두리 안의 경고 그림)가 있는지", _GHS_FIELD, _GHS_HELP)
SPRAY_ONLY_PROMPT = _only_prompt("분사 장치와 가스 표기를", _SPRAY_FIELD, _SPRAY_HELP)
BODY_ONLY_PROMPT = _only_prompt("용기 몸통과 분사 장치, 가스 표기를", _BODY_FIELD + _SPRAY_FIELD, _BODY_HELP + _SPRAY_HELP)


def add_image_questions(prompt):
    """기존 엔진의 이미지 분석 질문에 그림문자 종류, 분사 장치 항목을 끼워 넣는다. 이미 있는 항목은 그대로 둔다."""
    for key, field, help_text in (("ghs_types", _GHS_FIELD, _GHS_HELP), ("spray_device", _SPRAY_FIELD, _SPRAY_HELP),
                                  ("container_body", _BODY_FIELD, _BODY_HELP),
                                  ("not_medical_quote", _NOTMD_FIELD, _NOTMD_HELP)):
        if f'"{key}"' in prompt:
            continue
        if '  "summary"' in prompt:
            prompt = prompt.replace('  "summary"', field + '  "summary"', 1)
        else:
            prompt += f'\n답변 JSON에 "{key}" 항목도 넣으세요.\n'
        tail = "JSON만 답변하세요."
        if tail in prompt:
            k = prompt.rindex(tail)
            prompt = prompt[:k] + help_text + prompt[k:]
        else:
            prompt += "\n" + help_text
    return prompt


add_ghs_question = add_image_questions  # 예전 이름


def clean_ghs_types(value):
    """AI 답에서 그림문자 종류 목록을 꺼낸다. 형식이 틀리면 None."""
    if not isinstance(value, list):
        return None
    return [str(x).strip().lower() for x in value if str(x).strip().lower() in GHS_KINDS]


HPG_WEAK = ("gemini_aerosol", "opencv_ghs04")
# 스포이드(드로퍼) 용기: 분사 장치가 아니므로 '미스트·스프레이·분사' 같은 말이 있어도 고압가스 근거로 보지 않는다 (업무 기준)
DROPPER_RE = re.compile(r"스포이드|스포이트|드로퍼|드롭퍼|dropper|피펫", re.I)


def hpg_recheck(reasons, images, name, all_text, vision_incomplete_why="", ghs_types=None):
    """약한 근거만으로 고압가스로 잡힌 상품을 이미지 분석 AI의 답으로 다시 확인한다. (결정, 이유)

    기존 엔진이 고압가스로 분류하는 근거 가운데 두 가지는 약하다.
      gemini_aerosol  글자만 본 LLM이 '에어로졸'이라고 답함 → 플라스틱 병 스프레이도 걸린다
      opencv_ghs04    도형 규칙이 '가스실린더 그림문자'라고 함 → 느낌표 그림문자도 걸린다
    모양만으로는 가압 여부를 단정할 수 없으므로(금속 펌프 용기, 투명 에어로졸, 리필식 가스 제품이 있다)
    근거가 겹칠 때만 확정하고, 엇갈리면 사람에게 넘긴다.

    "skip"  재확인 대상이 아님 (고압가스로 안 잡힘, 확실한 근거가 있음, 라이터) → 기존 판정 그대로
    "drop"  에어로졸 용기 모양 + 가스 근거(문구·표기·가스실린더 그림문자)가 함께 있음 → 기존 판정 그대로(등록불가)
    "pass"  펌프·트리거식 분사 장치가 확인되고, 에어로졸 모양과 가스 근거가 모두 없음 → 고압가스 면제
    "hold"  그 밖 전부. 근거가 엇갈리거나 확인하지 못함 → 사람 확인, 이유를 남김
    """
    if not reasons or any(not r.startswith(HPG_WEAK) for r in reasons):
        return "skip", ""
    if "라이터" in name or any((x.get("lighter_type") or "none") != "none" for x in images):
        return "skip", ""  # 라이터는 전용 규칙이 있다
    devices, unanswered = set(), 0
    for x in images:
        if "spray_device" not in x:
            unanswered += 1
            continue
        d = str(x.get("spray_device") or "").strip().lower()
        if d in ("aerosol_valve", "finger_pump", "trigger") and str(x.get("spray_confidence") or "high").lower() != "low":
            devices.add(d)
    can = "aerosol_valve" in devices or any(x.get("aerosol_can") is True for x in images)
    word = gas_text(f"{name} {all_text}") or next(iter(hpg_phrases(f"{name} {all_text}")), "")
    gas = bool(word) or any(x.get("gas_marking") is True for x in images) or (ghs_types is not None and "gas_cylinder" in ghs_types)
    if can and gas:
        return "drop", ""
    dropper_seen = any(str(x.get("spray_device") or "").strip().lower() == "dropper" for x in images)
    if not can and not gas and (dropper_seen or DROPPER_RE.search(f"{name} {all_text}")):
        return "pass", ""  # 스포이드 용기 + 에어로졸 모양·가스 표기 없음
    ask = "분사 방식과 분사제 유무를 확인해야 함: "
    if vision_incomplete_why or not images:
        return "hold", ask + f"이미지를 다 확인하지 못함 ({vision_incomplete_why or '분석된 이미지 없음'})"
    if unanswered:
        return "hold", ask + f"이미지 {len(images)}장 중 {unanswered}장은 분사 장치를 AI로 확인하지 못함"
    if ghs_types is None and any(r.startswith("opencv_ghs04") for r in reasons):
        return "hold", ask + "그림문자 종류를 AI로 확인하지 못함"
    if can:
        return "hold", ask + "에어로졸 용기 모양으로 보이지만 가스·분사제 표기가 없음"
    if gas:
        return "hold", ask + f"가스·분사제 근거{f'({word})' if word else ''}가 있지만 에어로졸 용기 모양은 확인되지 않음"
    if not devices:
        return "hold", ask + "이미지에서 분사 장치가 확인되지 않음"
    return "pass", ""


# ---- 뿌리는 제품의 용기로 고압가스를 가른다 (수정 97) ----
# 글자만 본 AI가 '에어로졸 아님'이라고 하면 검사가 시작되지 않아, 거품 캔·구강 스프레이 캔이 그대로 승인되던 문제.
HPG_WATCH = wl.words("hpg_watch_items")          # 상품명에 있으면 용기를 확인하는 품목
HPG_WATCH_TYPE = tuple(wl.section("hpg_watch_items")["product_type_words"])  # AI가 파악한 상품 종류에 있으면 확인
HPG_WATCH_NOT = tuple(wl.section("hpg_watch_items")["except"])               # 빈 용기·도구
CAN_WORD_RE = re.compile(r"캔\s*(타입|형)?\s*스프레이|스프레이\s*캔(?!들)|캔\s*(타입|형)\s*(용기|분사)|에어로졸\s*(용기|캔|타입|형)")
PUMP_TEXT_RE = re.compile(r"(펌프\s*(식|형|타입)|펌핑\s*(식|형|타입)|펌프\s*스프레이|무\s*가스|논\s*-?\s*에어로졸|non\s*-?\s*aerosol"
                          r"|가스(를|가)?\s*(미\s*사용|미\s*충전|미\s*함유|(충전|사용)하지\s*않|(들어\s*있지|쓰지)\s*않))(?!.{0,10}(달리|아닌|아니|아님|보다|대비|불편))", re.I)
LOW = "low"


def _device(x):
    return str(x.get("spray_device") or "").strip().lower()


def metal_can(x):
    """이미지 한 장의 AI 답에서 '뿌리는 금속 캔'인지. 뿌리는 용기가 아니라고 답한 이미지(통조림·텀블러 등)는 아니다."""
    if _device(x) in ("none", "dropper"):
        return False
    body = str(x.get("container_body") or "").strip().lower()
    if body in ("clear", "plastic", "none"):
        return False
    return body == "metal" or x.get("aerosol_can") is True or (_device(x) == "aerosol_valve" and str(x.get("spray_confidence") or "").lower() != LOW)


AXIAL_RE = re.compile(r"축압식|(?<![A-Za-z])ABC(?![A-Za-z])|분말")


# 우레탄폼(발포 폴리우레탄 충진제)은 캔 안의 분사제(가스)로 뿜어내는 제품이라 고압가스 대상이다 (수정 172).
# 폼건·커터 같은 도구, 2액형·원액(주입식)은 가스 캔이 아니므로 뺀다
HPG_FOAM_RE = re.compile(r"(?:폴리)?우레탄\s*폼|PU\s*폼|폼\s*(?:폴리)?우레탄|우레탄\s*(?:단열\s*)?충[진전]|발포\s*우레탄|(?:단열|틈새)\s*충[진전]\s*폼", re.I)
HPG_FOAM_NOT_RE = re.compile(r"폼\s*건(?!\s*(?:용|타입|형))|건\s*세척|커터|노즐|2\s*액|이액|원액|[AB]\s*액|주입식|스펀지|매트|폼\s*(?:보드|패널|시트|판)|단열\s*(?:보드|판재)|[0-9]+\s*T\b", re.I)


def foam_can(name, ptype=""):
    """우레탄폼 캔 제품이면 찾은 말, 아니면 ''."""
    name, ptype = str(name or ""), str(ptype or "")
    m = HPG_FOAM_RE.search(name) or HPG_FOAM_RE.search(ptype)
    return m.group(0).strip() if m and not HPG_FOAM_NOT_RE.search(f"{name} {ptype}") else ""


def hpg_suspect(name, und, images, attrs=""):
    """용기를 확인해야 하는 상품인지. 이유(빈 문자열이면 아님)."""
    if any(wl_has(w, name) for w in ("라이터", "소화기")):
        return ""  # 전용 규칙이 있다
    if any(wl_has(w, name) for w in HPG_WATCH_NOT):
        return ""
    foam = foam_can(name, (und or {}).get("product_type"))
    if foam:
        return f"분사제로 뿜는 캔 제품 '{foam}'"
    m = CAN_WORD_RE.search(f"{name} {attrs}")
    if m:
        return f"상품 속성·상품명에 '{m.group(0)}'"
    w = next((w for w in HPG_WATCH if wl_has(w, name)), "")
    if w:
        return f"캔 제품이 많은 품목 '{w}'"
    tool = und.get("contains_hazardous") is False and not any(und.get(k) is True for k in ("is_cosmetics", "is_medical_exempt", "is_food"))
    if tool:
        return ""  # 내용물이 없는 도구·용기
    if any(metal_can(x) for x in images):
        return "이미지에서 금속 캔으로 보임"
    w = next((w for w in HPG_WATCH_TYPE if wl_has(w, str(und.get("product_type") or ""))), "")
    return f"뿌리는 제품('{w}')" if w else ""


# ---- 용기 재질 글자 (수정 98): '용기: 알루미늄', 'PET 용기', '캔류' ----
_M_METAL = r"(?:알루미늄|알미늄|스틸|스테인리스|양철|철제|금속|철(?![가-힣]))"
_M_OTHER = r"(?:플라스틱|페트|유리|(?<![A-Za-z])(?:PET-?G?|HDPE|LDPE|PE|PP|ABS|PETE)(?![A-Za-z]))"
_M_PART = r"(?:내용기|용기|본체|몸체|보틀|바디)"
_M_NOT_BEFORE = re.compile(r"(뚜껑|마개|캡|펌프|노즐|덮개|커버|버튼|포장|상자|박스|파우치|비닐|스파우트)[^,/·\n]{0,6}$")
_M_NOT_AFTER = r"(?!\s*(?:에|로|으로|에서|와|의|는|은|를|을|이|가)?\s*(?:옮|담아|담지|넣|보관|저장|닿|접촉|사용하지|아닌|아님|아니|보다|달리|부식|뚜껑|캡))"


def _material_re(m):
    return re.compile(rf"{_M_PART}\s*(?:의)?\s*(?:재질|소재)?\s*[:：(\[=-]?\s*(?:플라스틱\s*(?=[A-Z]))?{m}|{m}\s*[)\]]?\s*(?:재질|소재)?\s*(?:의)?\s*(?:{_M_PART}|캔(?!들)){_M_NOT_AFTER}", re.I)


MATERIAL_RES = (("metal", _material_re(_M_METAL)), ("metal", re.compile(r"캔\s*류(?:\s*[(:]?\s*(?:알루미늄|알미늄|철|스틸))?")), ("plastic", _material_re(_M_OTHER)))


def material_text(text):
    """글자에서 찾은 용기 본체의 재질 {"metal": 찾은 말, "plastic": 찾은 말}. 유리는 plastic(캔 아님)과 같이 본다. 뚜껑·펌프·포장의 재질은 뺀다."""
    out, t = {}, str(text or "")
    for kind, rx in MATERIAL_RES:
        for m in rx.finditer(t):
            if kind not in out and not _M_NOT_BEFORE.search(t[max(0, m.start() - 12):m.start()]):
                out[kind] = m.group(0).strip()
    return out


def container_material(images, text):
    """분리배출 표시·재질 글자로 본 용기 본체의 재질 → (metal/plastic/both/'', 근거 설명). 사진 모양은 보지 않는다."""
    found = {k: f"재질 글자 '{w}'" for k, w in material_text(text).items()}
    for i, x in enumerate(images, 1):
        k = {"metal": "metal", "plastic": "plastic", "glass": "plastic"}.get(str(x.get("container_mark") or "").strip().lower())
        if k and k not in found:
            found[k] = f"이미지 {i}번째의 분리배출 표시({'금속' if k == 'metal' else '플라스틱·유리'})"
    if len(found) == 2:
        return "both", f"{found['metal']}, {found['plastic']}"
    return next(iter(found.items()), ("", ""))


def wl_has(word, text):
    return re.search(wl.flex(word), str(text or "")) is not None


def hpg_container(images, text, attrs="", proof_text="", ghs_types=None):
    """용기를 확인해야 하는 상품의 결정과 이유. 점수를 매기지 않고 확인된 사실의 조합으로만 정한다.

    용기 재질은 분리배출 표시·재질 글자를 먼저 보고, 없을 때만 사진 모양으로 본다. 글자와 모양이 다르면 hold.
    drop     금속 캔 + 가스 근거(성분·라벨 문구·가스 표기·그림문자·속성의 '캔 스프레이')
    pass     펌프라는 눈에 보이는 증거(빨대·나사식 목·'펌프식/가스 미사용' 문구), 또는 플라스틱·투명 병. 가스 근거 없음
    request  금속 캔인데 가스 근거도 펌프 증거도 없음 → 가스 충전 여부 확인 요청
    hold     용기를 알 수 없거나 근거가 엇갈림 → 사람 확인
    """
    cans = [i for i, x in enumerate(images, 1) if metal_can(x)]
    why = next((str(images[i - 1].get("container_why") or "").strip()[:30] for i in cans if str(images[i - 1].get("container_why") or "").strip()), "")
    where = f"이미지 {', '.join(map(str, cans[:3]))}번째 모양{': ' + why if why else ''}" if cans else ""
    shape_other = next((str(x.get("container_body")).lower() for x in images if str(x.get("container_body") or "").lower() in ("clear", "plastic")), "")
    mat, mat_why = container_material(images, f"{text} {attrs} {proof_text}")
    clash = ""
    if mat == "both":
        clash = f"용기 재질 표시가 서로 다름 ({mat_why})"
    elif mat == "metal" and not cans and shape_other:
        clash = f"{mat_why}에는 금속인데 사진은 {'속이 비치는 병' if shape_other == 'clear' else '플라스틱 병'}으로 보임"
    elif mat == "plastic" and cans:
        clash = f"{mat_why}에는 금속이 아닌데 사진은 금속 캔으로 보임({where})"
    if mat == "metal" and not clash:
        cans, where = cans or [0], mat_why
    gas = gas_text(text) or next(iter(hpg_phrases(text)), "")
    if not gas and any(x.get("gas_marking") is True and _device(x) != "none" for x in images):
        gas = "이미지의 가스·가압 용기 표기"
    if not gas and ghs_types and "gas_cylinder" in ghs_types:
        gas = "가스실린더 그림문자"
    m = CAN_WORD_RE.search(attrs or "")
    if clash and (gas or m):
        return "hold", f"{clash}. 가스 근거({gas or m.group(0)})도 있음"
    if cans and (gas or m):
        return "drop", f"금속 캔({where}) + 가스 근거({gas or m.group(0)}) → 고압가스 대상"
    proof = next((x.get("pump_proof") for x in images if str(x.get("pump_proof") or "") in ("straw", "screw", "text")), "")
    pt = PUMP_TEXT_RE.search(f"{text} {proof_text}")
    proof = f"'{pt.group(0)}' 문구" if pt else {"straw": "병 속 빨대", "screw": "나사식 목", "text": "펌프식·가스 미사용 표기"}.get(proof, "")
    body = shape_other
    if gas:
        return "hold", f"가스 근거({gas})가 있지만 금속 캔인지 이미지에서 확인되지 않음"
    if proof:
        return "pass", f"펌프식 증거({proof})가 있고 가스 근거 없음 → 고압가스 아님"
    if clash:
        return "hold", clash
    if mat == "plastic" and not m:
        return "pass", f"용기가 금속이 아니고({mat_why}) 가스 근거 없음 → 고압가스 아님"
    if cans or m:
        seen = f"금속 캔으로 보이는데({where})" if cans else f"속성에 '{m.group(0)}'(이)라고 돼 있는데"
        return "request", f"{seen} 가스 표기도 펌프식 증거도 없음 → 가스 충전 여부 확인 요청"
    if any(_device(x) == "dropper" for x in images) or DROPPER_RE.search(text):
        return "pass", "스포이드 용기이고 가스 근거 없음 → 고압가스 아님"
    if body:
        return "pass", f"{'속이 비치는 병' if body == 'clear' else '플라스틱 병'}이고 가스 근거 없음 → 고압가스 아님"
    return "hold", "뿌리는 제품인데 이미지에서 용기가 금속 캔인지 확인되지 않음"


PLEDGE_BLOCK_WORDS = ["착화탄", "착화제"]  # 화학물질첨부확약서로 대신할 수 없는 품목 (무니코틴 액상흡입제는 아래 no_nicotine)
NO_NICOTINE_WORDS = ("무니코틴", "비타민스틱", "비타민담배", "졸음스틱", "졸음방지스틱")
_NIC_FREE_RE = re.compile(r"무\s*니코틴|니코틴\s*(free|프리)|nicotine[\s-]*free", re.I)
_NIC_REPORT_RE = re.compile(r"성적서|시험\s*(성적|결과)|분석\s*(성적|결과)|test\s*report", re.I)
_NIC_NONE_RE = re.compile(r"(니코틴|nicotine)[^.\n]{0,40}?(불\s*검출|미\s*검출|(?<![\d.])0(\.0+)?\s*%|없음|\bN\.?\s?D\b|not\s*detected)", re.I)
GHS_DANGER = {"skull": "해골", "health_hazard": "건강 유해", "flame": "불꽃", "flame_over_circle": "원 위의 불꽃"}


def no_nicotine(name, item="", text=""):
    """무니코틴 액상흡입제인가 (무니코틴 전자담배, 비타민스틱, 비타민담배, 졸음스틱 등)."""
    key = f"{name or ''} {item or ''}".replace(" ", "")
    return any(w in key for w in NO_NICOTINE_WORDS) or ("전자담배" in key and "공기계" not in key and bool(_NIC_FREE_RE.search(str(text or ""))))


def no_nicotine_proof(text):
    """상세페이지에 '니코틴 0%·불검출·없음'이 적힌 시험성적서가 게시돼 있나 (성분표만 있거나 결과가 안 보이면 아님)."""
    return bool(_NIC_REPORT_RE.search(str(text or "")) and _NIC_NONE_RE.search(str(text or "")))
CAS_NONE_RE = re.compile(r"|[-–—]+|(cas\s*)?(번호|넘버|no\.?)?\s*(없음|미부여|비공개|기밀)|영업\s*비밀.{0,10}|대외비|n/?a|trade\s*secret|confidential|proprietary", re.I)
NEGATIVE_MARKS = {"", "없음", "해당없음", "해당 없음", "false", "none", "null", "no", "n/a"}
REGULATED = ("유독물질", "제한물질", "금지물질", "중점관리물질")
HANGUL_RE = re.compile(r"[가-힣]")


# ---- 외부 호출 감시: 제품 한 건 처리 중 실패한 호출을 모은다 ----
class _Monitor:
    def __init__(self):
        self.fails = None

    @contextlib.contextmanager
    def watch(self):
        self.fails = []
        try:
            yield self.fails
        finally:
            self.fails = None

    def record(self, what):
        if self.fails is not None:
            self.fails.append(what)


MON = _Monitor()


def short_error(e):
    """예외를 결과표에 적을 짧은 말로: 종류 + 앞부분 (주소·긴 식별자는 지움)."""
    msg = re.sub(r"https?://\S+|projects/\S+|[A-Za-z0-9_-]{30,}", "…", str(e or ""))
    # API 오류는 앞부분이 다 같은 틀이라 잘리면 원인이 안 보인다 → 상태와 message 값만 뽑는다
    inner = re.search(r"['\"]message['\"]:\s*['\"](.+?)['\"]\s*[,}]", msg)
    if inner:
        head = re.match(r"\s*(\d{3}\s+[A-Z_]+)", msg)
        msg = (head.group(1) + ": " if head else "") + inner.group(1)
        return f"{type(e).__name__} ({' '.join(msg.split())[:150]})"
    msg = " ".join(msg.split())[:70]
    return f"{type(e).__name__}" + (f" ({msg})" if msg else "")


class Usage:
    """AI를 실제로 부른 것을 종류별로 센다 (수정 201). 기존 엔진의 비용 기록은 이미지 읽기와 상품 이해만 적어
    서류 읽기와 글자 질문이 빠져 있었다. 여기서는 AI를 부르는 길목에서 모두 센다.
    종류: img(이미지를 붙인 호출) / doc(서류 파일을 붙인 호출) / text(글자만). 신규 방식의 호출은 따로 적으므로 세지 않는다."""

    def __init__(self):
        self.lock, self.rows, self.skip = threading.Lock(), {}, threading.local()

    def add(self, kind, model, tin, tout):
        with self.lock:
            b = self.rows.setdefault((kind, model), {"calls": 0, "in": 0, "out": 0})
            b["calls"] += 1
            b["in"] += int(tin or 0)
            b["out"] += int(tout or 0)

    def snapshot(self):
        with self.lock:
            return [dict(v, kind=k[0], model=k[1]) for k, v in self.rows.items()]

    @contextlib.contextmanager
    def off(self):
        """이 안에서 부른 것은 세지 않는다 (신규 방식의 호출)."""
        self.skip.on = True
        try:
            yield
        finally:
            self.skip.on = False


USE = Usage()
DOC_FP_LOCK = threading.Lock()


def call_kind(contents):
    """AI에 보낸 내용에 무엇이 붙었는가 → "doc" | "img" | "text"."""
    kinds, todo = set(), [contents]
    while todo:
        x = todo.pop()
        if isinstance(x, (list, tuple)):
            todo.extend(x)
            continue
        if isinstance(x, (str, bytes)) or x is None:
            continue
        parts = getattr(x, "parts", None)
        if parts:
            todo.extend(list(parts))
            continue
        mt = ""
        for get in (lambda: x.inline_data.mime_type, lambda: x.mime_type, lambda: x.file_data.mime_type):
            try:
                mt = str(get() or "")
            except Exception:
                mt = ""
            if mt:
                break
        if mt:
            kinds.add("img" if mt.startswith("image/") else "doc")
    return "doc" if "doc" in kinds else "img" if "img" in kinds else "text"


def use_meter(a, k, out):
    """generate_content 한 번을 센다. 실패해도 조용히 넘어간다."""
    if getattr(USE.skip, "on", False):
        return
    um = getattr(out, "usage_metadata", None)
    tin = getattr(um, "prompt_token_count", 0) or 0
    tout = (getattr(um, "candidates_token_count", 0) or 0) + (getattr(um, "thoughts_token_count", 0) or 0)
    model = k.get("model") or ""
    if not model and a:  # 예전 SDK는 모델 객체에 이름이 있다
        model = getattr(a[0], "model_name", "") or getattr(a[0], "_model_name", "")
    contents = k.get("contents") if "contents" in k else (a[1] if len(a) > 1 else None)
    USE.add(call_kind(contents), str(model).rsplit("/", 1)[-1], tin, tout)


def _watch(owner, name, label, meter=None):
    """owner.name 호출이 예외를 내거나 빈 응답이면 기록한다. 동작은 바꾸지 않는다. meter가 있으면 성공한 호출을 센다."""
    orig = getattr(owner, name, None)
    if orig is None or getattr(orig, "_watched", False):
        return False

    def wrapper(*a, **k):
        try:
            out = orig(*a, **k)
        except Exception as e:
            MON.record(f"{label}: {short_error(e)}")
            raise
        try:
            text = getattr(out, "text", "ok")
        except Exception:
            text = ""
        if isinstance(text, str) and not text.strip():
            MON.record(f"{label}: 빈 응답")
        if meter:
            try:
                meter(a, k, out)
            except Exception:
                pass
        return out

    wrapper._watched = True
    setattr(owner, name, wrapper)
    return True


def no_graph_db(*a, **k):
    """그래프 DB는 쓰지 않는다. 기존 엔진은 연결이 안 되면 DB 없이 진행하게 되어 있어, 연결을 바로 거절해 기다림 없이 그 길로 보낸다."""
    raise RuntimeError("그래프 DB를 쓰지 않음")


def install_watchers():
    """LLM 호출을 감시한다. 없는 패키지는 건너뛴다."""
    targets = [
        ("vertexai.generative_models", "GenerativeModel", "generate_content", "LLM"),
        ("google.genai.models", "Models", "generate_content", "LLM"),
    ]
    done = []
    for mod, cls, meth, label in targets:
        try:
            _watch(getattr(importlib.import_module(mod), cls), meth, label, use_meter)
            done.append(label)
        except Exception:
            pass
    return sorted(set(done))


# ---- 반려동물용은 식품이 아니다 ----
# 기존 엔진의 상품 파악 질문은 is_food를 '사람 또는 반려동물이 먹는 식품'으로 묻는다.
# 업무 기준은 '사람이 먹는 것만 식품'이므로, 반려동물용이면 is_food를 false로 바로잡는다.
# 반려동물용으로 확정하려면 근거가 분명해야 한다. '강아지 모양 쿠키'처럼 동물 이름만 들어간 사람 식품을
# 비식품으로 바꾸면 식품 검수를 빠뜨리게 되므로, 애매하면 고치지 않고 사람 확인으로 넘긴다.
PET_TERMS = ["반려동물", "반려견", "반려묘", "애견", "애묘", "애완", "펫푸드", "펫간식", "펫 간식", "소동물", "관상어",
             "사료", "동물용"]
PET_ANIMALS = ["강아지", "고양이", "햄스터", "앵무새", "토끼", "고슴도치", "기니피그", "거북이", "열대어", "금붕어"]
PET_SHAPE_WORDS = ["모양", "캐릭터", "디자인", "무늬", "그림", "얼굴", "프린트", "패턴", "인형", "피규어", "발바닥"]
PET_USE_RE = re.compile("(?:" + "|".join(PET_ANIMALS) + r")\s*(?:용|전용|간식|사료|영양제|보조제|껌|츄르|우유|캔|트릿|저키|육포|스낵|밥)")


def pet_status(name, product_type="", category=""):
    """먹는 상품이 반려동물용인지. ("pet"|"human"|"unsure", 근거)

    pet     판매 카테고리나 AI가 적은 상품 종류가 반려동물용이거나, 상품명에 '강아지 간식'처럼 용도가 분명함
    human   동물 단어가 없거나, '모양·캐릭터'처럼 생김새를 말하는 것
    unsure  동물 이름은 있는데 반려동물용인지 사람용인지 알 수 없음 → 고치지 않고 사람 확인
    """
    name, ptype, cat = str(name or ""), str(product_type or ""), str(category or "")
    has = lambda words, text: next((w for w in words if w in text), "")
    if has(PET_TERMS, cat):
        return "pet", f"카테고리 '{has(PET_TERMS, cat)}'"
    type_shape = has(PET_SHAPE_WORDS, ptype)
    hit = has(PET_TERMS, ptype) or has(PET_ANIMALS, ptype)
    if hit and not type_shape:
        return "pet", f"상품 종류 '{hit}'"
    term, animal, shape = has(PET_TERMS, name), has(PET_ANIMALS, name), has(PET_SHAPE_WORDS, name) or type_shape
    if not (term or animal):
        return "human", ""
    if shape:
        return ("unsure", f"상품명에 '{term}'와 '{shape}'가 함께 있음") if term else ("human", "")
    if term:
        return "pet", f"상품명 '{term}'"
    m = PET_USE_RE.search(name)
    if m:
        return "pet", f"상품명 '{m.group(0)}'"
    return "unsure", f"상품명에 '{animal}'가 있지만 반려동물용인지 사람용인지 알 수 없음"


# ---- 동물 전용 상품은 의료기기·오인광고 검수 대상이 아니다 (수정 140) ----
_PET_ANY = r"동물용|반려\s*동물|반려견|반려묘|애견|애묘|애완|노령견|노령묘|노견|노묘|소동물|(?<![가-힣])펫(?=\s|용|전용)|" + "|".join(PET_ANIMALS)
PET_ONLY_RE = re.compile(_PET_ANY)
# 사람도 쓰는 상품: '강아지도 사용 가능', '사람 겸용', '온가족' → 동물 전용이 아니다
PET_SHARED_RE = re.compile(r"(?:" + _PET_ANY + r")\s*도(?![가-힣])|겸용|공용|사람|인체|온\s*가족|가족|아기|유아|어린이|성인|어른|남녀")
_GIFT_DEV_WORD = r"(?:체온계|혈압계|혈당\s*(?:측정기|계)|마우스\s*피스)"
GIFT_PET_RE = re.compile(r"(?:" + _PET_ANY + r")\s*(?:전용|용)?\s*" + _GIFT_DEV_WORD)
GIFT_HUMAN_RE = re.compile(r"(?:사람|인체|성인|어른|유아|아기|어린이|가족|가정)\s*(?:전용|용)?\s*" + _GIFT_DEV_WORD + r"|의료기기")


def pet_only(name, product_type="", category=""):
    """동물만 쓰는 상품인지 → 근거 글 (아니면 ''). 사람도 쓰는 상품, 동물 모양·그림 상품은 아니다."""
    name, ptype, cat = str(name or ""), str(product_type or ""), str(category or "")
    if PET_SHARED_RE.search(name) or any(w in f"{name} {ptype}" for w in PET_SHAPE_WORDS):
        return ""
    for what, text in (("상품명", name), ("카테고리", cat), ("상품 종류", ptype)):
        m = PET_ONLY_RE.search(text)
        if m and not PET_SHARED_RE.search(text):
            return f"{what} '{m.group(0).strip()}'"
    return ""


def gift_owner(text, gift):
    """증정품 의료기기가 누구 것인지 → "pet" | "human" | "" (적혀 있지 않음). 증정 문구가 있는 줄에서 기기 이름 바로 앞의 말을 본다."""
    flat = re.sub(r"\s+", " ", str(text or ""))
    i = flat.find(gift) if gift else -1
    near = flat[max(0, i - 12):i + len(gift)] if i >= 0 else str(gift or "")  # 기기 이름 바로 앞 12자까지: '반려동물 혈압계 구매 시 체온계 증정'의 '반려동물'은 증정품 것이 아니다
    devs = list(re.finditer(_GIFT_DEV_WORD, near))
    if devs:  # 기기 이름이 여럿이면 증정 문구에 붙은 마지막 것만 본다 ('혈압계 구매 시 체온계 증정' → 체온계)
        near = near[max(devs[-1].start() - 12, devs[-2].end() if len(devs) > 1 else 0):]
    if GIFT_PET_RE.search(near):
        return "pet"
    return "human" if GIFT_HUMAN_RE.search(near) else ""


# ---- 페인트: 수성인지 유성인지 (수정 142) ----
# 상품 파악 AI에게 주는 품목 목록에는 '유성페인트·도료·수성페인트'만 있어, 수성·유성 표시가 없는 페인트는 '해당 없음'으로 빠져 검수 없이 통과할 수 있다.
PAINT_RE = re.compile(r"페인트|락카|래커|도료")
# 페인트가 아닌 것: 도구·부자재, 화장품(바디·페이스 페인트), 따로 품목이 있는 것(마커·제거제·희석제)
PAINT_NOT_RE = re.compile(r"(?:페인트|락카|래커|도료)\s*(?:용\s*)?(?:붓|롤러|트레이|통|테이프|브러[쉬시]|건|믹서|교반|커버|보양|헤라|패드|작업복|장갑|볼|마커|펜|스크래퍼|제거제|리무버|희석제|시너|신나|컵|쉴드|거치|스텐실|북)"
                          r"|(?:페인트|락카|래커|도료)\s*(?:로|으로|칠|마감|도장|처리|코팅)(?![가-힣]*제)|페인팅|바디\s*페인트|페이스\s*페인트|네일|매니큐어")
PAINT_ATTR_RE = re.compile(r"수성\s*/\s*유성(?:\s*타입)?\s*[:：]?\s*(수성|유성)")
# 상품 파악 AI가 상품 종류를 초로 보고도 위험물 품목명을 비워 둔 경우를 메운다 (수정 156). 타는 초만: 전자초·워머·촛대·몰드·심지는 아니다. 캔들 만들기 키트는 초로 본다 (수정 158)
CANDLE_TYPE_RE = re.compile(r"양초|생일\s*초|케이크\s*초|케익\s*초|숫자\s*초|파티\s*초|향초|아로마\s*초|캔들|티라이트")
CANDLE_NOT_RE = re.compile(r"LED|엘이디|전자|건전지|충전|워머|홀더|촛대|받침|몰드|심지|조명|무드등|스너퍼|소등|가위|라이터", re.I)


# 초가 주된 상품이 아니어도 구성에 들어 있으면 같다: "케이크 반지(초 포함)" (수정 157). '기초 포함'·'LED초 포함'·'초 미포함'은 아니다
CANDLE_WITH_RE = re.compile(r"(?<![가-힣0-9A-Za-z])(?:양|생일|케이크|케익|숫자|파티|향)?초\s*(?:가\s*)?(?:포함|동봉|증정)|캔들\s*(?:포함|동봉|증정)")
CANDLE_FAKE_RE = re.compile(r"LED|엘이디|전자|건전지|충전", re.I)
# 캔들 만들기 키트에는 몰드·심지가 같이 들어 있는 경우가 많다. 키트이면 몰드·심지는 제외 단어로 보지 않는다 (수정 165)
CANDLE_KIT_RE = re.compile(r"만들기|DIY|키트|kit", re.I)
CANDLE_KIT_NOT_RE = re.compile(r"LED|엘이디|전자|건전지|충전|워머|홀더|촛대|받침|조명|무드등|스너퍼|소등|가위|라이터", re.I)


def candle_item(item, ptype, name=""):
    """품목명이 비어 있고 상품 종류가 타는 초이거나 초가 구성에 들어 있으면 ("양초", 근거), 아니면 ("", "")."""
    ptype, name = str(ptype or ""), str(name or "")
    if item:
        return "", ""
    m = CANDLE_WITH_RE.search(f"{ptype} / {name}")
    if m and not CANDLE_FAKE_RE.search(f"{ptype} {name}"):
        return "양초", f"'{m.group(0).strip()}' 표시"
    if CANDLE_TYPE_RE.search(ptype) and not (CANDLE_KIT_NOT_RE if CANDLE_KIT_RE.search(ptype) else CANDLE_NOT_RE).search(ptype):
        return "양초", f"상품 종류 '{ptype[:30]}'"
    return "", ""


# 마카·마커는 수성·유성 표시로 품목을 정한다. 표시가 없으면 위험물 검수(서류 요청)로 보낸다 (수정 163: 키친마카 + 자석 수납홀더 세트)
MARKER_RE = re.compile(r"마카|마커|매직\s*펜|네임\s*펜")
MARKER_NOT_RE = re.compile(r"마카롱|마카다미아|마카오|마카로니|마카\s*(?:분말|가루|뿌리|환|젤리|추출|파우더|캡슐|정)|볼\s*마커|골프\s*마커|마커\s*콘|북\s*마커|라인\s*마커|마커\s*(?:꽂이|거치대|홀더)(?!\s*세트)")
MARKER_ITEMS = ("마커", "마카", "수성마커", "유성마커", "수성마카", "유성마카", "보드마카", "보드마커", "유성매직", "매직", "잉크", "마커펜", "키친마카")


def marker_item(name, item, text="", is_food=None):
    """마카·마커가 든 상품의 품목을 (품목명, 근거)로 정한다. 마커 상품이 아니거나 바꿀 것이 없으면 (item, '').

    상품명·옵션에 '수성'·'유성'이 있으면 그것을, 없으면 상세 글의 '수성 잉크·유성 마커' 같은 표시를 본다. 아무 표시도 없으면 '마커'(서류로 확인)."""
    name, text = str(name or ""), str(text or "")
    if is_food or not MARKER_RE.search(name) or MARKER_NOT_RE.search(name) or (item and item not in MARKER_ITEMS):
        return item, ""
    if item in ("수성마커", "유성마커"):
        return item, ""
    water = "수성" in name or re.search(r"수성\s*(?:마커|마카|잉크|펜|매직)", text)
    oil = "유성" in name or re.search(r"유성\s*(?:마커|마카|잉크|펜|매직)", text)
    if water and not oil:
        return "수성마커", "상품 정보에 '수성' 표시"
    if oil and not water:
        return "유성마커", "상품 정보에 '유성' 표시"
    return "마커", ("수성·유성 표시가 둘 다 있음" if water else "수성·유성 표시가 없는 마카·마커") + " → 서류로 확인"


PAINT_AI_ITEMS = ("페인트", "도료", "수성페인트", "유성페인트", "아크릴물감", "물감")


def paint_item(name, item, attrs="", text="", ptype=""):
    """페인트 상품의 품목을 (품목명, 근거)로 정한다. 페인트가 아니거나 바꿀 것이 없으면 (item, '').

    옵션에 '수성/유성 타입'이 있으면 그것을 따르고, 없으면 상품명·옵션의 '수성'·'유성' 글자를 본다.
    아무 표시도 없으면 '페인트'로 두어 위험물 검수(서류 요청)로 보낸다."""
    name, attrs = str(name or ""), str(attrs or "")
    if not PAINT_RE.search(name) or PAINT_NOT_RE.search(name) or (item and item not in PAINT_AI_ITEMS):
        return item, ""
    # AI가 정리한 상품 종류가 페인트류가 아니면 페인트가 아니다 ('스프레이 페인트로 마감된 유리 구슬' → 종류 '유리 구슬')
    if str(ptype or "").strip() and not re.search(r"페인트|락카|래커|도료|물감|염색|염료|안료|칠", str(ptype)):
        return item, ""
    m = PAINT_ATTR_RE.search(attrs)
    if m:
        if m.group(1) == "수성" and item == "유성페인트":
            return "페인트", "옵션은 수성인데 AI는 유성페인트로 봄 → 서류로 확인"
        return m.group(1) + "페인트", f"옵션 '수성/유성 타입: {m.group(1)}'"
    if item in ("수성페인트", "유성페인트"):
        return item, ""
    near = f"{name} {attrs}"
    water = "수성" in near or re.search(r"수성\s*(?:페인트|도료|락카|타입|아크릴)", str(text or ""))
    oil = "유성" in near
    if water and not oil:
        return "수성페인트", "상품 정보에 '수성' 표시"
    if oil and not water:
        return "유성페인트", "상품 정보에 '유성' 표시"
    if item:  # AI가 이미 페인트류 품목으로 골랐으면 그대로 검수한다 ('도료'는 유해화학물질 지정 품목)
        return item, ""
    return "페인트", "수성·유성 표시가 없는 페인트 → 서류로 확인"


def fix_pet_food(out, name):
    """상품 파악 결과에서 반려동물용인데 식품으로 답한 것을 비식품으로 고친다. 애매하면 고치지 않고 표시만 한다."""
    if isinstance(out, dict) and out.get("is_food"):
        st, why = pet_status(name, out.get("product_type", ""))
        if st == "pet":
            out = dict(out, is_food=False, _pet_edible=why)
        elif st == "unsure":
            out = dict(out, _pet_unsure=why)
    return out


# ---- 세트·증정 상품: 구성품이 다른 유형의 대상일 수 있다 ----
def load_component_watch(path=None):
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            return json.load(f).get("component_watch", {})
    except (OSError, ValueError):
        return {}


# 회사 이름에 든 단어(예: 제조사 '에어졸플러스')를 구성품으로 착각하지 않도록, 구성품 감시에서는 이 고시 항목을 뺀다
WATCH_SKIP_NOTICE = ("제조자", "제조사", "수입자", "수입사", "판매자", "판매업자", "제조업자", "생산자", "소재지", "상담", "전화", "A/S", "보증")


def watch_text(notice_pairs, *more):
    """구성품 감시에 쓸 글자: 회사·연락처 고시 항목을 뺀 고시 내용 + 나머지 글자."""
    kept = [str(v or "") for k, v in notice_pairs if not any(w in str(k or "") for w in WATCH_SKIP_NOTICE)]
    return " ".join(kept + [str(m or "") for m in more])


# ---- 의료기기 품목 (공개 고시 별표의 품목 목록 + 일상 단어) ----
MD_ITEMS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rules", "md_items.json")
_MD_ITEMS = {}

MD_ITEM_PROMPT = """상품이 '의료기기 품목'에 해당하는지 판단하세요.

상품명: {name}
상품 정보: {text}
의심되는 의료기기 품목: {items}

판단 기준:
- MEDICAL: 질병·부상의 진단, 치료, 경감, 처치, 교정이나 신체 기능 보조에 쓰는 물건으로, 위 의료기기 품목과 같은 용도다.
  예: 관절을 고정하는 의료용 보호대, 콧물 흡인기, 체온계, 혈압계, 저주파 자극기, 온열 찜질기, 콘돔, 콘택트렌즈
- OTHER: 이름은 비슷해도 용도가 다르다.
  예: 운동·스포츠용 일반 보호대, 패션·지압 양말, 미용 기기, 장난감, 일반 베개·방석, 문구용 교정 테이프
- UNSURE: 위 정보만으로 어느 쪽인지 알 수 없다.

MEDICAL, OTHER, UNSURE 중 하나만 답하세요."""


# 품목표 단어가 걸린 상품을 사진으로 확인하는 질문 (수정 108).
# 글자만으로는 'MTS1008'의 MTS가 모델 번호인지 마이크로니들인지, '디자인 바디'의 '인바디'가 체지방 측정기인지 알 수 없다.
MD_WORD_PROMPT = """상품 사진과 상품명을 보고 두 가지를 판단하세요.

상품명: {name}
상품 정보: {text}
걸린 단어 → 의료기기 품목: {items}
참고: {hints}

1. words: 걸린 단어마다, 그 단어가 이 상품의 종류를 가리키는 말인지.
- yes: 사진의 상품이 실제로 그 단어가 뜻하는 물건이다. 의료용인지 일반용인지는 따지지 않는다.
  예: 'MTS' → 피부에 굴리거나 찍는 마이크로니들 롤러·스탬프, '인바디' → 체지방을 재는 체중계·측정기, '보호대' → 무릎·손목 보호대
- no: 그 단어는 모델 번호·상표·다른 말의 일부이거나, 사진의 상품이 그 물건이 아니다.
  예: 모델명이 'MTS1008'인 티셔츠, '디자인 바디'에 들어 있는 '인바디'
- unsure: 사진과 이름만으로는 알 수 없다. 사진에 상품이 안 보이면 unsure.

2. device: 이 상품이 의료기기 품목에 해당하는지.
- MEDICAL: 질병·부상의 진단, 치료, 경감, 처치, 교정이나 신체 기능 보조에 쓰는 물건이다.
- OTHER: 용도가 다르다 (운동·스포츠용 일반 보호대, 의류, 패션·지압 양말, 미용 기기, 장난감 등).
- UNSURE: 알 수 없다.

JSON만 답하세요: {{"words": {{"단어": "yes|no|unsure"}}, "device": "MEDICAL|OTHER|UNSURE", "why": "근거 한 문장"}}"""


def md_hit_word(hit):
    """'MTS(의약품 흡수 유도 피부 자극기)' → 'MTS'."""
    return str(hit).split("(", 1)[0].strip()


def md_hit_hints(hits, blob):
    """걸린 단어가 글자에 어떻게 들어 있는지 (판정에는 쓰지 않고 질문과 메모에만 쓴다)."""
    blob, out = str(blob or ""), []
    for h in hits or []:
        w = md_hit_word(h)
        if not w:
            continue
        if w not in blob:
            out.append(f"'{w}'는 띄어쓰기를 지워야 일치함 (다른 말이 붙은 것일 수 있음)")
        elif re.fullmatch(r"[A-Za-z0-9]+", w) and not re.search(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])", blob):
            out.append(f"'{w}'의 앞뒤에 영문·숫자가 붙어 있음 (모델 번호일 수 있음)")
    return out


def parse_md_word_answer(raw, hits):
    """이미지 확인 답 → ({단어: yes|no|unsure}, MEDICAL|OTHER|UNSURE|None, 근거). 형식이 틀리면 None."""
    d = _parse_vision({"result": raw or ""}) if not isinstance(raw, dict) else raw
    if not isinstance(d, dict) or not isinstance(d.get("words"), dict):
        return None
    got = {str(k).strip(): str(v).strip().lower() for k, v in d["words"].items()}
    words = {}
    for h in hits or []:
        w = md_hit_word(h)
        v = got.get(w)
        if v is None:  # 단어를 조금 다르게 적어 준 경우
            v = next((x for k, x in got.items() if k and (k in w or w in k)), "unsure")
        words[w] = v if v in ("yes", "no", "unsure") else "unsure"
    return words, parse_md_answer(d.get("device")), str(d.get("why") or "")[:80]


def not_device_wear(name, path=None, covers=False):
    """상품명이 '의료기기 품목이 아닌 것' 목록(패치 파일 md_items.not_device)에 해당하면 그 묶음 이름.
    covers=True면 (묶음 이름, 그 묶음이 품목표에서 빼는 단어들)."""
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            groups = json.load(f).get("md_items", {}).get("not_device", []) or []
    except (OSError, ValueError):
        groups = []
    name = str(name or "")
    for g in groups:
        if not isinstance(g, dict):
            continue
        if any(w in name for w in g.get("words") or []) and (not g.get("need") or any(w in name for w in g["need"])) \
                and not any(w in name for w in g.get("unless") or []):
            grp = str(g.get("group") or "의료기기 품목 아님")
            return (grp, list(g.get("covers") or [])) if covers else grp
    return ("", []) if covers else ""


def load_md_items(path=None, patch_path=None):
    """(고시 품목명 목록, 일상 단어 → 품목명). 파일이 없으면 빈 값."""
    key = (path or MD_ITEMS_PATH, patch_path or OOS_PATH)
    if key not in _MD_ITEMS:
        names, aliases = [], {}
        try:
            with open(key[0], encoding="utf-8") as f:
                names = [str(i[1]) for i in json.load(f).get("items", []) if len(i) >= 2]
        except (OSError, ValueError):
            pass
        try:
            with open(key[1], encoding="utf-8") as f:
                aliases = json.load(f).get("md_items", {}).get("aliases", {}) or {}
        except (OSError, ValueError):
            pass
        # 품목명 그대로 대조할 때: 띄어쓰기를 빼고 4글자 이상인 것만 (짧은 이름은 엉뚱한 상품에 걸린다)
        official = sorted({n.replace(" ", "") for n in names if len(n.replace(" ", "")) >= 4}, key=len, reverse=True)
        _MD_ITEMS[key] = (official, aliases)
    return _MD_ITEMS[key]


_MD_HINTS = {}


def md_hints(hits, patch_path=None):
    """품목 후보(['단어(고시 품목명, ...)', '고시품목명']) → 품목별 구분 기준 한 줄 목록 (최대 2개). 판정에는 쓰지 않는다."""
    key = patch_path or OOS_PATH
    if key not in _MD_HINTS:
        try:
            with open(key, encoding="utf-8") as f:
                raw = json.load(f).get("md_items", {}).get("hints", {}) or {}
        except (OSError, ValueError):
            raw = {}
        _MD_HINTS[key] = {k.replace(" ", ""): (k, v) for k, v in raw.items()}
    table, out = _MD_HINTS[key], []
    for h in hits or []:
        m = re.match(r"^(.*?)\((.*)\)$", str(h))
        names = [x.strip() for x in m.group(2).split(",")] if m else [str(h)]
        for n in names:
            got = table.get(n.replace(" ", ""))
            if got:
                line = f"{got[0]}: {got[1]}"
                if line not in out:
                    out.append(line)
                break
    return out[:2]


# 성인용품(딜도·바이브레이터 등)은 '마사지기·진동 마사지'로 광고해도 의료용 진동기가 아니다 (작업자 대조).
# 윤활제·콘돔처럼 성인용품과 함께 팔려도 의료기기인 품목은 그대로 본다
ADULT_TOY_RE = re.compile(r"딜도|바이브레이터|바이브|성인\s*용품|자위|오나홀|우머나이저|클리토리스|G\s*스팟|애널|러브\s*토이|섹스\s*토이", re.I)
VIBRATOR_ITEMS = ("의료용 진동기",)
# 의료기기 이름이 모양·놀이를 뜻하는 말 앞에만 나오면 의료기기가 아니다: '주사기 물총', '청진기 장난감', '체온계 모양 볼펜'
LOOKALIKE_TAIL_RE = re.compile(r"\s*(형\b|형\s|모양|물총|장난감|완구|놀이|소꿉|코스튬|볼펜|펜\b|캔디|사탕|젤리|키링|소품|분수|피규어)")
# 같은 글자지만 의료기기와 상관없는 말: '자가검사번호'는 생활화학제품 안전확인 신고번호다 (자가검사키트가 아님)
OTHER_MEANING_TAIL = {"자가검사": re.compile(r"\s*번호")}


def md_lookalike(word, text):
    """상품 글자에 나온 의료기기 단어가 모두 '주사기 물총'처럼 모양·놀이 말 앞에 붙어 있거나, 다른 뜻으로 쓰인 말이면 True."""
    t = str(text or "")
    spots = [m.end() for m in re.finditer(re.escape(word), t)]
    other = OTHER_MEANING_TAIL.get(word)
    return bool(spots) and all(LOOKALIKE_TAIL_RE.match(t, e) or (other and other.match(t, e)) for e in spots)


def md_item_hits(name, text="", data=None):
    """상품명·고시 글자에서 의료기기 품목 후보를 찾는다 → ['단어(고시 품목명)', ...] 최대 3개."""
    official, aliases = data or load_md_items()
    blob = f"{name or ''} {text or ''}"
    flat = blob.replace(" ", "")
    adult = bool(ADULT_TOY_RE.search(blob))
    hits = [f"{w}({', '.join(v[:2])})" for w, v in aliases.items() if (w in blob or w.replace(" ", "") in flat)
            and not (adult and v and v[0] in VIBRATOR_ITEMS) and not md_lookalike(w, blob)]
    if not hits:
        hits = [n for n in official if n in flat][:1]
    return hits[:3]


# ---- 그 자체가 의료기기인 구성품 (수정 118): 부항기·채혈기·랜싯 ----
# 세트 상품은 구성품마다 표시가 다르다 (부항컵 '의료기기가 아닙니다', 사혈침 '수인 14-2455호', 알콜솜 '의약외품').
# 한 구성품의 '의료기기 아님' 문구나 의약외품 표시가 다른 구성품까지 통과시키면 안 된다. 품목마다 허가·인증·신고번호를 따로 찾는다.
LICENSE_LOOSE_RE = re.compile(r"(수허|수인|수신|제허|제신|제인)\s*\d[\d\s\-]{2,12}")
MD_PART_SPAN = 300  # 구성품 단어 앞뒤로 이 글자 수 안에 번호가 있어야 그 구성품의 번호로 본다


def load_md_parts(path=None):
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            return json.load(f).get("md_items", {}).get("device_parts", {}) or {}
    except (OSError, ValueError):
        return {}


def _license_in(text):
    m = LICENSE_LOOSE_RE.search(text or "")
    return re.sub(r"\s+", " ", m.group(0)).strip() if m else ""


def md_device_parts(name, notice_text="", cfg=None):
    """상품명·고시의 품명 칸에 들어 있는 '그 자체가 의료기기'인 구성품 → [(품목 이름, [찾을 단어])]. 모양·놀이 상품은 뺀다."""
    cfg = load_md_parts() if cfg is None else cfg
    blob = f"{name or ''} {notice_text or ''}"
    out = []
    for item, words in cfg.items():
        if item.startswith("_"):
            continue
        hit = [w for w in words if (w in blob or w.replace(" ", "") in blob.replace(" ", "")) and not md_lookalike(w, blob)]
        if hit:
            out.append((item, list(words)))
            for w in sorted(words, key=len, reverse=True):  # '란셋 디바이스'(채혈기)의 '란셋'이 랜싯으로 또 잡히지 않게 지운다
                blob = blob.replace(w, " ").replace(w.replace(" ", ""), " ")
    return out


def md_part_license(words, texts, others=()):
    """구성품 단어 가까이에 있는 허가·인증·신고번호. 다른 구성품 단어가 사이에 끼면 그 구성품의 번호로 보지 않는다."""
    for text in texts:
        t = str(text or "")
        for w in sorted(others, key=len, reverse=True):
            t = t.replace(w, "\x00" * len(w))
        for w in words:
            for m in re.finditer(re.escape(w), t):
                a, b = max(0, m.start() - MD_PART_SPAN), min(len(t), m.end() + MD_PART_SPAN)
                left, right = t[a:m.start()], t[m.end():b]
                left = left.rsplit("\x00", 1)[-1]      # 다른 구성품 단어 뒤부터
                right = right.split("\x00", 1)[0]      # 다른 구성품 단어 앞까지
                lic = _license_in(right) or _license_in(left)
                if lic:
                    return lic
    return ""


def md_parts_check(name, notice_pairs, image_texts, doc_text="", cfg=None):
    """→ (번호가 없는 구성품 이름들, 번호를 찾은 구성품 {이름: 번호}). 해당 구성품이 없으면 ([], {})."""
    npairs = [(str(k or ""), str(v or "")) for k, v in notice_pairs or []]
    name_field = " ".join(v for k, v in npairs if "품명" in k or "모델" in k)
    parts = md_device_parts(name, name_field, cfg)
    if not parts:
        return [], {}
    # 고시는 쉼표로 나눈 칸마다, 이미지는 한 장씩, 서류는 통째로 본다
    notice_bits = [b for _, v in npairs for b in re.split(r"[,，;/\n]", v) if b.strip()]
    texts = notice_bits + [str(t or "") for t in image_texts or []] + [str(doc_text or "")]
    missing, found = [], {}
    for item, words in parts:
        others = [w for it, ws in parts if it != item for w in ws]
        lic = md_part_license(words, texts, others)
        if not lic and len(parts) == 1:  # 구성품이 하나뿐이면 상품 어디에 있든 그 번호다
            lic = next((x for x in (_license_in(t) for t in texts) if x), "")
        if lic:
            found[item] = lic
        else:
            missing.append(item)
    return missing, found


# 의료기기 구성품이 여러 개인 세트는 구성품마다 라벨이 따로 있어야 한다 (수정 146, 업무 확인 2026-12-21).
# 의료기기가 2개면 라벨 2개, 3개면 3개. 같은 구성품이 여러 제품(허가번호가 다름) 가운데 하나로 나가면 제품마다 라벨이 있어야 한다.
# 의약외품(알콜솜 등)은 세지 않는다. 구비서류로 낸 라벨은 도안도 인정하고, 상세 이미지는 실물 사진만 인정한다.
PART_NOT_INCLUDED_RE = re.compile(r"^\s*(전용|호환|별매|별도|미포함|제외|없음|용(?![가-힣]))")


def load_md_label_parts(path=None):
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            return json.load(f).get("md_items", {}).get("label_parts", {}) or {}
    except (OSError, ValueError):
        return {}


def _tight(text):
    return re.sub(r"\s+", "", str(text or "")).lower()


def md_label_parts(name, cfg=None):
    """상품명에 들어 있는 의료기기 구성품 → [(구성품 이름, 라벨·상세에서 찾을 단어)]. '혈당측정기 전용 시험지'처럼 들어 있지 않은 것은 뺀다."""
    cfg = load_md_label_parts() if cfg is None else cfg
    blob, out = str(name or ""), []
    for item, spec in cfg.items():
        if item.startswith("_") or not isinstance(spec, dict):
            continue
        pats = [re.escape(w).replace("\\ ", r"\s*") for w in sorted(spec.get("name") or [], key=len, reverse=True)]
        if spec.get("near") and spec.get("name_re") and spec["near"] in str(name or ""):
            pats.append(spec["name_re"])
        hit = False
        for pat in pats:
            for m in list(re.finditer(pat, blob)):
                if PART_NOT_INCLUDED_RE.match(blob[m.end():m.end() + 6]) or md_lookalike(m.group(0), blob):
                    continue
                hit = True
                blob = blob[:m.start()] + " " * (m.end() - m.start()) + blob[m.end():]  # 다른 구성품으로 또 잡히지 않게 지운다
        if hit:
            out.append((item, list(spec.get("label") or spec.get("name") or [])))
    return out


def md_part_licenses(words, texts, others=()):
    """구성품 단어 가까이에 있는 허가·인증·신고번호 전부 (띄어쓰기 없이, 나온 순서대로)."""
    out = []
    for text in texts:
        t = str(text or "")
        low = t.lower()
        for w in sorted(others, key=len, reverse=True):
            low = re.sub(re.escape(w.lower()), "\x00" * len(w), low)
        for w in words:
            for m in re.finditer(re.escape(w.lower()), low):
                a, b = max(0, m.start() - MD_PART_SPAN), min(len(t), m.end() + MD_PART_SPAN)
                a = max(a, low.rfind("\x00", a, m.start()) + 1)
                cut = low.find("\x00", m.end(), b)
                b = cut if cut >= 0 else b
                # 번호는 보통 구성품 이름 뒤에 온다. 뒤에 없을 때만 앞을 본다 (앞 구성품의 번호를 끌어오지 않게)
                hits = [x.group(0) for x in LICENSE_LOOSE_RE.finditer(t[m.end():b])]
                hits = hits or [x.group(0) for x in LICENSE_LOOSE_RE.finditer(t[a:m.start()])][-1:]
                for h in hits:
                    no = _tight(h)
                    if no not in out:
                        out.append(no)
    return out


def md_label_count(name, listing_texts, labels, cfg=None):
    """세트의 의료기기 구성품마다 라벨이 있는지.
    labels: 인정되는 라벨마다 그 라벨에서 읽은 글자 (구비서류 라벨, 실물 사진으로 확인된 상세 이미지).
    → None(구성품이 2개 미만이라 대상 아님) 또는 {"need": 필요한 수, "have": 찾은 수, "rows": [(구성품, 필요, 찾음, 번호들)], "missing": [구성품]}"""
    parts = md_label_parts(name, cfg)
    if not parts:
        return None
    labs, used, rows, taken = [_tight(x) for x in labels or []], set(), [], set()
    for item, words in parts:
        others = [w for it, ws in parts if it != item for w in ws]
        nos = [n for n in md_part_licenses(words, listing_texts or [], others) if n not in taken]
        taken.update(nos)
        need = max(1, len(nos))
        mine = [i for i, t in enumerate(labs) if any(n in t for n in nos) or any(_tight(w) in t for w in words)]
        got = max(len(mine), sum(1 for n in nos if any(n in labs[i] for i in mine)))
        used.update(mine)
        rows.append([item, need, min(got, need), nos])
    if sum(r[1] for r in rows) < 2:
        return None
    spare = len(labs) - len(used)  # 어느 구성품 것인지 글자로 못 맞춘 라벨은 모자란 자리에 채워 준다
    for r in rows:
        fill = min(spare, r[1] - r[2])
        r[2] += fill
        spare -= fill
    return {"need": sum(r[1] for r in rows), "have": sum(r[2] for r in rows), "rows": [tuple(r) for r in rows],
            "missing": [r[0] for r in rows if r[2] < r[1]]}


def md_label_count_note(res):
    return ", ".join(f"{item} {got}/{need}" + (f" (번호 {'·'.join(nos)})" if len(nos) > 1 else "") for item, need, got, nos in res["rows"])


# 증정·사은품으로 주는 의료기기 (가이드: 증정품이어도 의료기기 확인 요청). 그 자체로 의료기기인 것만 적는다
_GIFT_DEV = r"(체온계|혈압계|혈당\s*(측정기|계)|(?:이갈이|코골이)[\s\S]{0,40}?마우스\s*피스|마우스\s*피스(?=[^\n]{0,60}(?:이갈이|코골이)))(?!\s*(케이스|커버|거치대|건전지|보관함|파우치|필터|장난감|스티커))"
GIFT_DEVICE_RE = re.compile(_GIFT_DEV + r"[^\n.]{0,12}?(증정|사은품)|(증정|사은품)\s*[:：]?\s*[^\n.]{0,12}?" + _GIFT_DEV)


def gift_device(text):
    """증정·사은품으로 적힌 의료기기 문구 (없으면 ''). 장난감·반려동물용은 뺀다."""
    t = str(text or "")
    if re.search(r"장난감|병원\s*놀이|역할\s*놀이|인형", t):
        return ""
    m = GIFT_DEVICE_RE.search(t)
    return re.sub(r"\s+", " ", m.group(0)).strip()[:40] if m else ""


def always_device(name, path=None):
    """상품명에 '그 자체가 의료기기'인 품목 단어(패치 파일 md_items.always_device)가 있으면 그 단어."""
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            words = json.load(f).get("md_items", {}).get("always_device", []) or []
    except (OSError, ValueError):
        words = []
    return next((w for w in words if has_word(w, name or "") and not md_lookalike(w, name or "")), "")


def _mislead_list(path=None):
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            return json.load(f).get("md_items", {}).get("mislead_words", []) or []
    except (OSError, ValueError):
        return []


def md_item_words(hits, path=None):
    """품목 후보(['단어(고시 품목명, ...)'])에만 해당하는 오인 단어 (패치 파일 md_items.item_words)."""
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            table = json.load(f).get("md_items", {}).get("item_words", {}) or {}
    except (OSError, ValueError):
        table = {}
    words = []
    for h in hits or []:
        for name, ws in table.items():
            if name in str(h):
                words += [w for w in ws if w not in words]
    return words


def md_mislead_quotes(parts, path=None, limit=3, width=14, extra=()):
    """[(출처, 글자)] → 오인 문구를 잡은 자리 목록: ['상품명 "…어깨 교정 벨트…"', ...]. 단어마다 처음 나온 곳 하나."""
    out, seen = [], set()
    for label, text in parts:
        raw = " ".join(str(text or "").split())
        clean = _mislead_clean(raw)
        for w in md_mislead_words(clean, path, extra):
            if any(w in x or x in w for x in seen):  # '교정'과 '교정 효과'처럼 겹치면 하나만
                continue
            i = clean.find(w)
            if i < 0:
                continue
            seen.add(w)
            a, b = max(0, i - width), min(len(clean), i + len(w) + width)
            snip = ("…" if a else "") + clean[a:b].strip() + ("…" if b < len(clean) else "")
            out.append(f"{label} \"{snip}\" ('{w}')")
            if len(out) >= limit:
                return out
    return out


def _mislead_clean(text):
    # '의료용 실리콘', '의료용 등급 소재'는 재질 설명이지 효능 문구가 아니다
    t = re.sub(r"의료용\s*(등급\s*)?(실리콘|스테인리스|스텐|플라스틱|소재|원료|재질|TPE|TPR|ABS|PP|PE)", " ", str(text or ""), flags=re.I)
    # '보정'은 체형·자세 보정만 효능 문구. 기기의 '온도 보정·자동 보정·색 보정·보정값'은 뺀다
    t = re.sub(r"(온도|습도|자동|색|색상|영점|수평|오차|화면|사진|이미지|음향|측정값?)\s*보정|보정\s*(값|기능|모드|계수)", " ", t)
    # '재활용'은 분리배출 표시라 '재활'(의료 효능)이 아니다. '재활용 밴드'처럼 재활에 쓴다는 뜻이면 그대로 둔다
    t = re.sub(r"재활용(?!\s*(밴드|보호대|운동|기구|기기|치료|의료|훈련|보조|용품))", " ", t)
    return t


def md_mislead_words(text, path=None, extra=()):
    """의료 효능으로 읽히는 단어(패치 파일의 md_items.mislead_words + 품목별 단어 extra) 가운데 글자에 있는 것. 최대 3개."""
    t = _mislead_clean(text)
    return [w for w in list(_mislead_list(path)) + [x for x in extra or () if x] if w in t][:3]


def md_item_status(hits, misleading, answer, marked):
    """(값, 이유). 업무 기준: 오인 문구가 없으면 통과. 품목 후보가 없어도 통과(코멘트만 남김).
    품목 후보이고 오인 문구가 있을 때만 반려한다: 의료기기 표시가 있으면 의료기기 검수로, 없으면 증빙 요청."""
    if not misleading:
        return "품목아님", ""
    if not hits:
        # 품목표에 없어도 AI가 의료기기 품목이라고 보면 의료기기 확인 요청 (표시가 있으면 의료기기 검수로)
        if answer == "MEDICAL":
            return ("품목_표시있음" if marked else "품목_표시없음"), ""
        return "품목아님", ""
    if marked:
        return "품목_표시있음", ""
    return ("품목_표시없음" if answer == "MEDICAL" else "품목_오인문구"), ""


def parse_md_answer(text):
    t = str(text or "").upper()
    for k in ("UNSURE", "MEDICAL", "OTHER"):
        if k in t:
            return k
    return None


# ---- DG/TG 품목표 (rules/dgtg_items.json) ----
DGTG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rules", "dgtg_items.json")
_DGTG = {}


def load_dgtg(path=None):
    key = path or DGTG_PATH
    if key not in _DGTG:
        try:
            with open(key, encoding="utf-8") as f:
                _DGTG[key] = json.load(f)
        except (OSError, ValueError):
            _DGTG[key] = {}
    return _DGTG[key]


def _scrub(text, table):
    text = str(text or "")
    for w in table.get("ignore") or []:
        text = text.replace(w, " ")
    return text


def _row_hit(row, key):
    flat = key.replace(" ", "")
    return next((w for w in row.get("words") or [] if w in key or w.replace(" ", "") in flat), "")


_DG_OUT_KO = {"_dg_no_hazard": "AI가 위험물이 들어 있지 않은 상품으로 판단", "_dg_tool": "이미지로 도구·빈 용기임을 확인",
              "_dg_exempt": "화장품·의약외품이라 위험물 검수 대상에서 제외"}


def dg_basis_note(item, ptype, categories, dgtg, ruled_out):
    """위험물·유해물질을 살펴본 상품이면 '무엇으로 보고 어떻게 결론 냈는지' 한 줄. 살펴볼 것이 없던 상품은 ''.

    예: "위험물·유해물질(DG/TG) 확인: 상품을 '수성페인트'로 판단 → 품목표 '검수 없이 승인' (페인트류: 수성페인트) → 서류 없이 통과"."""
    kinds = [c[0] for c in categories]
    touched = item is not None or any(k in ("DG/TG", "DG/TG_DROP", "_dg_approve") or str(k).startswith("_dg_") for k in kinds)
    if not touched:
        return ""
    seen = f"상품을 '{item}'(으)로 판단" if item else (f"상품을 '{ptype}'(으)로 판단, 위험물 품목명은 고르지 않음" if ptype else "위험물 품목명은 고르지 않음")
    out_kind = next((k for k in ("_dg_no_hazard", "_dg_tool", "_dg_exempt") if k in kinds), "")
    parts = [x for x in str(dgtg.get("why") or "").split(" / ") if x]
    tg_why = next((x for x in parts if x.startswith("TG 지정 품목")), "")
    dgtg = dict(dgtg, why=" / ".join(x for x in parts if x != tg_why))
    if ruled_out and out_kind:
        concl = f"{_DG_OUT_KO[out_kind]} → 검수 대상 아님(통과)"
    elif dgtg.get("kind") == "APPROVE":
        concl = f"{dgtg.get('why') or '품목표 검수 없이 승인'} → 서류 없이 통과"
    elif dgtg.get("kind") == "DROP":
        concl = f"{dgtg.get('why') or '품목표 등록불가'} → 등록불가"
    elif dgtg.get("kind") == "HOLD":
        concl = f"{dgtg.get('why') or '조건 확인 필요'} → 사람 확인"
    elif dgtg.get("kind") == "DG":
        concl = f"{dgtg.get('why') or '품목표 DG 검수'} → 서류로 검수"
    elif "_dg_approve" in kinds:
        concl = "기존 분류에서 검수가 필요 없는 품목으로 봄 → 서류 없이 통과"
    elif item is None:
        concl = "위험물 품목이 아님 → 통과"
    else:
        concl = "품목표에서 처리를 정하지 못함"
    tg = (f"유해물질({tg_why or 'TG 지정 품목'}) → MSDS 성분 확인" if dgtg.get("tg") and not ruled_out else "유해물질(TG) 지정 품목 아님")
    return f"위험물·유해물질(DG/TG) 확인: {seen} → {concl} / {tg}"


# ---- 위험물 품목 판단 새 방식 (수정 167) ----
# 예전: AI가 적은 위험물 품목명 한 칸만 봤다. 비우면 통과(생일초·키친마카), 품목표에 없는 말을 적으면 서류 요청(시멘트).
# 새 방식: AI 품목명 + AI가 적은 상품 종류 + 상품명을 품목표와 맞춘다.
#   - AI 품목명이 비었는데 상품 종류·상품명에 품목표 단어가 있으면, 후보 목록을 주고 AI에게 고르게 한다 (자유롭게 적게 하지 않음)
#   - AI 품목명이 품목표에 없으면, 위험물 근거(위험물 표시·위험 그림문자·인화성 표기)가 있을 때만 검수한다
# 규칙 파일(rules/dgtg_items.json)의 "match_mode"가 "old"이면 예전 방식 그대로.
HAZARD_WORD_RE = re.compile(r"(?<![비불난])(?<![비불난]\s)(?:인화성|가연성)(?!\s*(?:없|아님|아닌|아닙))|(?<![비불])발화성|(?<![비불])폭발성|(?<!non-)(?<!non )flammable", re.I)
HAZARD_GHS = {"flame", "flame_over_circle", "skull", "health_hazard"}
ITEM_PICK_PROMPT = """상품 검수 중입니다. 이 상품(또는 함께 들어 있는 구성품)이 아래 후보 품목 중 무엇에 해당하는지 하나를 골라 JSON 하나만 답하세요.
상품명: {name}
상품 종류: {ptype}
읽은 글:
{text}

후보 품목: {cands}
- 해당 없음: 후보 품목이 아님. 그 품목을 담는 빈 용기·케이스·리필 병·도구·거치대이거나, 그 말이 다른 뜻으로 쓰였거나('접착제 없이', '초콜릿'), 들어 있지 않다는 뜻
- 모름: 위 글만으로 판단할 수 없음
이 상품이나 구성품에 그 물질·제품이 실제로 들어 있으면 그 품목을 고르세요. 확실하지 않으면 모름.
답: {{"item": "후보 품목 이름 그대로, 해당 없음, 모름 중 하나", "quote": "근거가 된 원문 한 구절"}}"""


def match_mode(table=None):
    t = table if table is not None else load_dgtg()
    return str((t or {}).get("match_mode") or "new").lower()


def table_hits(text, table=None, with_item_only=False):
    """글에서 찾은 품목표 단어 → [(구분, 단어)] (drop·approve·dg·tg, 중복 없이). item_only 줄(표시 없는 마커)은 기본으로 빼고 찾는다."""
    t = table if table is not None else load_dgtg()
    key = _scrub(text, t)
    out = []
    if not key.strip():
        return out
    for kind in ("drop", "approve", "dg", "tg"):
        for row in t.get(kind) or []:
            if row.get("item_only") and not with_item_only:
                continue
            w = _row_hit(row, key)
            if w and w not in [x[1] for x in out]:
                out.append((kind if not (kind == "approve" and w in (row.get("always_check") or [])) else "check", w))
    return out


def hazard_evidence(text, name="", ghs_types=None):
    """위험물 근거 한 가지 (위험물 표시 > 위험 그림문자 > 인화성 표기). 없으면 ''."""
    m = product_hazard_mark(text, name)
    if m:
        return f"위험물 표시 '{m[:30]}'"
    g = sorted(HAZARD_GHS & set(ghs_types or ()))
    if g:
        return "위험 그림문자 " + ", ".join(GHS_DANGER.get(x, x) for x in g)
    w = HAZARD_WORD_RE.search(str(text or ""))
    return f"'{w.group(0)}' 표기" if w else ""


SINGLE_AI_PROMPT = """상품명과 상세에서 읽은 글입니다. 이 상품이 '{word}' 한 가지 물질로만 된 단일 품목인지 보기 중 하나를 골라 JSON 하나만 답하세요.
상품명: {name}
읽은 글:
{text}

보기:
- single: '{word}' 한 가지로만 된 상품 (원액·100%·단일 성분. 물로 희석한 것은 single)
- mixed: '{word}'에 다른 성분(계면활성제·효소·향료·다른 세정 성분 등)을 넣었거나, '{word}'가 들어간 혼합 세정제·제거제
- unclear: 위 글만으로는 알 수 없음
확실하지 않으면 unclear. 답: {{"label": "single|mixed|unclear", "quote": "근거가 된 원문 한 구절(없으면 빈 문자열)"}}"""


SCENT_AI_PROMPT = """상품명과 상세에서 읽은 글입니다. 이 상품이 '{word}'(석고·종이에 향을 머금게 해서 쓰는 방향제)일 때, 향료가 같이 들어 있는지 보기 중 하나를 골라 JSON 하나만 답하세요.
상품명: {name}
읽은 글:
{text}

보기:
- included: 향료·오일(아로마 오일, 프래그런스 오일, 디퓨저 액, 향수 원액 등)이 구성품으로 같이 들어 있거나 증정됨
- scented: 따로 든 오일은 없지만 석고·종이에 이미 향이 스며들어(입혀져) 있는 제품
- none: 향료·오일이 들어 있지 않고 향도 입혀져 있지 않음 (오일은 따로 사서 떨어뜨려 쓰는 제품, '오일 미포함')
- other: 석고·종이 방향제가 아님 (액체 디퓨저, 스프레이, 캔들 등)
- unclear: 위 글만으로는 알 수 없음
'OO향' 옵션이 있거나 받자마자 향이 난다고 하면 scented. 확실하지 않으면 unclear.
답: {{"label": "included|scented|none|other|unclear", "quote": "근거가 된 원문 한 구절(없으면 빈 문자열)"}}"""
SCENT_KO = {"included": "향료·오일이 구성에 들어 있음", "scented": "이미 향이 입혀진(함침형) 제품", "other": "석고·종이 방향제가 아님", "unclear": "향료가 들어 있는지 알 수 없음"}


def dgtg_lookup(item, name="", text="", table=None, single_judge=None, scent_judge=None):
    """품목표로 위험물 처리와 TG 대상 여부를 정한다.
    item: 상품 파악 AI가 고른 품목명(없으면 None). 품목 처리는 품목명 기준이고, 등록불가 단어와 TG 지정 품목은 상품명도 본다.
    → {"kind": DROP | APPROVE | DG | HOLD | None(표에 없음), "tg": bool, "why": 설명}"""
    t = table if table is not None else load_dgtg()
    if not t:
        return {"kind": None, "tg": False, "why": "품목표 없음"}
    item_s, name_s = _scrub(item, t), _scrub(name, t)
    ctx_s = _scrub(f"{name} {text}", t)
    out = {"kind": None, "tg": False, "why": ""}

    def blocked(row):
        return next((w for w in row.get("unless") or [] if w in ctx_s), "")

    for row in t.get("drop") or []:
        for key in (item_s, name_s):
            w = key.strip() and _row_hit(row, key)
            if w and row.get("with") and not any(x in ctx_s for x in row["with"]):
                continue  # '수처리제 중 살균소독제'처럼 조건 단어가 있어야 등록불가인 줄
            if w and not blocked(row):
                out.update(kind="DROP", why=f"품목표 '검수 없이 등록불가' ({row['group']}: {w})")
                if row.get("need_images"):  # '무니코틴' 표시가 없다는 것은 이미지를 다 읽어야 알 수 있다
                    out["need_images"] = True
                break
        if out["kind"]:
            break
    if not out["kind"] and item_s.strip():
        for row in t.get("approve") or []:
            w = _row_hit(row, item_s) or _row_hit(row, name_s)
            # 석고·종이방향제: 향료가 같이 들어 있는지 AI에게 먼저 묻는다. 품목명·상품명에 없고 상세 글에만 '석고 방향제'가 있어도 묻는다
            via_text = ""
            if row.get("scent_check") and scent_judge:
                via_text = "" if w else _row_hit(row, ctx_s)
                ai = scent_judge(w or via_text) if (w or via_text) else None
                if isinstance(ai, dict) and ai.get("label") in ("included", "scented", "none", "other", "unclear"):
                    q = f" '{str(ai.get('quote') or '')[:30]}'" if ai.get("quote") else ""
                    if ai["label"] == "none":
                        out.update(kind="APPROVE", why=f"품목표 '검수 없이 승인' ({row['group']}: {w or via_text}) — AI가 향료·오일이 들어 있지 않다고 확인{q}")
                    elif w or ai["label"] != "other":
                        out["why"] = f"'{w or via_text}'이지만 AI 확인: {SCENT_KO[ai['label']]}{q} → 승인 품목에서 제외, DG 검수"
                    break
            if not w:
                continue
            b = blocked(row)
            if b:
                out["why"] = f"'{w}'이지만 '{b}' 표기가 있어 승인 품목에서 제외 → DG 검수"
                break
            need = [n for n in row.get("need") or [] if n not in ctx_s]
            if need:
                out.update(kind="HOLD", why=f"'{w}': {row.get('note') or '조건 확인 필요'} (확인 못 함: {', '.join(need)})")
                break
            # 상품명이 DG 검수 품목이기도 하면(예: '신발장 탈취제'인데 AI가 '제습제'로 고름) 승인하지 않고 DG 검수 (작업자 대조)
            also = next(((r, _row_hit(r, name_s)) for r in t.get("dg") or [] if not r.get("item_only") and _row_hit(r, name_s) and _row_hit(r, name_s) not in w), None)
            # 승인 단어는 상품명에서 찾았는데 AI가 고른 품목은 DG 검수 품목인 경우도 같다 (수정 160: '○○락스 욕실청소용 스프레이형'을 AI가 '세정제'로 고름)
            if not also and row.get("single") and not _row_hit(row, item_s):
                also = next(((r, _row_hit(r, item_s)) for r in t.get("dg") or [] if _row_hit(r, item_s)), None)
            # 락스는 세정제가 기본이다: 단일 품목 근거(원액·100% 등)가 글자로 있을 때만 승인하고, 없으면 일반 락스도 DG 검수 (수정 161)
            if not also and w in (row.get("always_check") or []):
                one = next((s for s in row.get("single") or [] if s in ctx_s), "") or (
                    (re.search(re.escape(w) + r"[^\n%]{0,10}100\s*%|100\s*%\s*" + re.escape(w), ctx_s) or [""])[0])
                mix = next((s for s in row.get("mixed") or [] if s in ctx_s), "")
                if one and not mix:
                    out.update(kind="APPROVE", why=f"품목표 '검수 없이 승인' ({row['group']}: {w}) — 단일 품목 근거 '{one.strip()[:20]}' 확인")
                else:
                    out["why"] = (f"'{w}': 단일 품목 근거(원액·100% 등)가 있을 때만 승인인데 "
                                  + (f"다른 성분 표기('{mix}')가 있음" if mix else "근거를 찾지 못함") + " → 세정제로 보고 DG 검수")
                break
            if also:
                # 단일 품목임을 알 수 있으면 승인, 모르면 서류로 검수 (락스 원액에 '세정제'라는 말만 붙은 상품)
                one = next((s for s in row.get("single") or [] if s in ctx_s), "") or (
                    (re.search(re.escape(w) + r"[^\n%]{0,10}100\s*%|100\s*%\s*" + re.escape(w), ctx_s) or [""])[0])
                mix = next((s for s in row.get("mixed") or [] if s in ctx_s), "")
                # 단일 품목인지는 AI에게 먼저 묻는다. 못 물으면 위 단어 규칙으로 정한다
                ai = single_judge(w) if (single_judge and row.get("single")) else None
                if isinstance(ai, dict) and ai.get("label") in ("single", "mixed", "unclear"):
                    q = f" '{str(ai.get('quote') or '')[:30]}'" if ai.get("quote") else ""
                    if ai["label"] == "single":
                        out.update(kind="APPROVE", why=f"품목표 '검수 없이 승인' ({row['group']}: {w}) — '{also[1]}'이기도 하지만 AI가 단일 품목으로 확인{q}")
                    else:
                        out["why"] = (f"'{w}'(승인 품목)이지만 '{also[1]}'({also[0]['group']})이기도 하고 "
                                      + (f"AI가 다른 성분이 든 혼합 제품으로 봄{q}" if ai["label"] == "mixed" else "단일 품목인지 확인하지 못함 (AI도 알 수 없다고 답함)") + " → DG 검수")
                    break
                if one and not mix:
                    out.update(kind="APPROVE", why=f"품목표 '검수 없이 승인' ({row['group']}: {w}) — '{also[1]}'이기도 하지만 단일 품목 근거 '{one.strip()[:20]}' 확인")
                    break
                out["why"] = (f"'{w}'(승인 품목)이지만 '{also[1]}'({also[0]['group']})이기도 하고 단일 품목인지 확인하지 못함"
                              + (f" ('{mix}' 표기)" if mix else "") + " → DG 검수") if row.get("single") else \
                    f"'{w}'(승인 품목)이지만 상품명이 '{also[1]}'({also[0]['group']})이기도 함 → DG 검수"
                break
            out.update(kind="APPROVE", why=f"품목표 '검수 없이 승인' ({row['group']}: {w})")
            break
        if not out["kind"]:
            row = next((r for r in t.get("dg") or [] if _row_hit(r, item_s)), None)
            out["kind"] = "DG"
            if row:
                out["why"] = (out["why"] + " / " if out["why"] else "") + f"품목표 'DG 검수' ({row['group']}: {_row_hit(row, item_s)})"
            elif "이기도 함 → DG 검수" in out["why"] or "이기도 하고" in out["why"] or "AI 확인:" in out["why"] or "세정제로 보고 DG 검수" in out["why"]:
                pass
            else:
                out["why"] = (out["why"] + " / " if out["why"] else "") + f"품목표에 없는 품목 '{item}' → DG 검수"
    if out["kind"] not in ("DROP", "APPROVE"):
        for row in t.get("tg") or []:
            w = _row_hit(row, item_s) if item_s.strip() else ""
            w = w or _row_hit(row, name_s)
            if w and not blocked(row):
                out["tg"] = True
                out["why"] = (out["why"] + " / " if out["why"] else "") + f"TG 지정 품목 ({row['group']}: {w})"
                break
    return out


# ---- 보관방법 문장 가려내기: 사용법·금지문·개봉 후는 보관방법이 아니다 ----
STORAGE_WORD_RE = re.compile(r"보관|저장|유통|보존")
COLD_WORD_RE = re.compile(r"냉장|냉동|-\s*\d+\s*(℃|도|°)")
USAGE_RE = re.compile(r"넣(으면|어|고|은|는)|얼려|얼린|얼리면|놀이|가지고\s*놀|놀\s*수|찜질|\d+\s*(분|시간)\s*(정도|동안|후)?|사용\s*(하|해|법|방법|시|전)|재미")
NEG_COLD_RE = re.compile(r"(냉장|냉동)\s*(실|고)?\s*(보관|보존)?\s*((은|을)(?!\s*(권장|추천|권해|해\s*주세요|하세요|하십시오|합니다|하시면))|하지|금지|불가|마시|마세요|피해|삼가|하면\s*안)")
# 피해야 할 온도를 적은 문장: '고온(30℃ 이상)·저온(0℃ 이하)을 피하여', '영하의 장소는 피해' → 보관 지시가 아님
AVOID_TEMP_RE = re.compile(r"(-?\d+(\.\d+)?\s*(℃|°\s*C|°|도)\s*(이하|이상|미만|초과)?|고온|저온|영하|빙점)[^.\n보관]{0,12}?(을|를|는|은|에서|의)?\s*(피해|피하|피할|피한|않는\s*곳|금지|마시|마세요|삼가)")
AVOID_REAL_TEMP_RE = re.compile(r"-?\d+(\.\d+)?\s*(℃|°\s*C|°|도)|저온|영하|빙점")
AFTER_OPEN_RE = re.compile(r"개봉\s*(후|뒤|하신\s*후)|조리\s*후|해동\s*후")
# 화장품 고시라도 향 제품은 위험물 검수 대상으로 둔다 (업무 확인: 카 디퓨저 사례)
# 상세페이지 한글이 이 글자 수보다 적으면 정보부족 (상세 이미지를 실제로 읽었을 때만 적용)
SDP_MIN_HANGUL = 30
# 상세 한글이 이만큼 있으면 외국어 문구가 많아도 '외국어로만 된 상세'(정보부족)로 보지 않는다 (업무 확인:
# 한국어가 충분한데 외국어도 많다고 정보부족 반려되면 안 됨). 표시사항이 한글인지는 각 검수 유형이 따로 확인한다
SDP_KOREAN_ENOUGH = 100
# 고시에 '상세페이지 참조' 같은 말만 있으면 정보로 치지 않는다
# 고시의 자리 채움 말: '상세페이지 참조', '상품상세 이미지 참조', '상세페이지에 별도 표기', '판매자 문의' 등은 정보가 아니다
NOTICE_PLACEHOLDER_RE = re.compile(r"(상품\s*)?(상세|컨텐츠|콘텐츠|본문|이미지)[가-힣\s]{0,10}?(참조|참고|확인|표기|표시|기재)(\s*(바랍니다|하세요|해\s*주세요|부탁드립니다|요망))?|상세참조|(구매처|판매자|판매처|고객센터|업체)\s*(에\s*|로\s*)?문의|해당\s*(사항\s*)?없음|별도\s*표기")
NOTICE_MIN_HANGUL = 10


# 짧은 고시 값이 '…참조/참고/표기/문의/있습니다'로 끝나면 표현이 달라도 다른 곳을 가리키는 말로 본다
# ('라벨 참조', '제품 포장에 표기', '제조사 문의', '상세 설명에 있습니다', '추후 공지')
NOTICE_POINTER_END_RE = re.compile(r"(참조|참고|확인|표기|표시|기재|문의|공지|있습니다|있음|바랍니다|주세요|요망|됨)[\s.)\]]*$")


def _notice_value_info(v):
    v = str(v or "").strip()
    if len(v) <= 25 and NOTICE_POINTER_END_RE.search(v):
        return ""
    return NOTICE_PLACEHOLDER_RE.sub(" ", v)


def notice_hangul(pairs):
    """고시 내용(항목 이름 제외)에서 '상세페이지 참조' 같은 말을 뺀 한글 글자 수."""
    text = " ".join(_notice_value_info(v) for _, v in pairs)
    return len(HANGUL_RE.findall(text))


# 외국어 '설명 문장': 영문 4단어 이상 이어진 구절, 또는 한자·가나 8자 이상.
# 상표·로고·짧은 디자인 문구('BRANDNAME', 'BRAND RUNNING TEE')는 설명으로 치지 않는다 (업무 기준: 국내 상품의 외국어 마크는 통과)
_LATIN_PHRASE_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*(?:[\s,.:;/&()·]+[A-Za-z][A-Za-z'’\-]*){3,}")
_CJK_RUN_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff](?:[\s,.、。·]*[\u3040-\u30ff\u4e00-\u9fff]){7,}")


def foreign_phrases(texts):
    """이미지·상세 글자에서 외국어 설명 문장(영문 4단어 이상, 한자·가나 8자 이상)을 뽑는다."""
    out = []
    for t in texts:
        t = str(t or "")
        out += [m.group(0).strip() for m in _LATIN_PHRASE_RE.finditer(t)]
        out += [m.group(0).strip() for m in _CJK_RUN_RE.finditer(t)]
    return out


# 영문이 상품 설명·표시사항으로 보이는 단어 (사용법·주의·성분·보관·제조·소재·세탁·용량 등).
# 사진 소품·배경 장식 글자(종이봉투의 프랑스어, 'Have a nice day' 같은 타이포)는 이런 말이 없어 설명으로 세지 않는다
LABEL_WORD_RE = re.compile(
    r"\b(how\s+to|use|usage|direction|instruction|ingredient|warning|caution|keep|store|storage|apply|made\s+in|"
    r"manufactur\w*|origin|contain\w*|material|fabric|cotton|polyester|wash\w*|dry|iron|bleach|capacity|volume|"
    r"weight|size|dimension|net|battery|charg\w*|voltage|power|expir\w*|children|fire|heat|skin|eye|swallow|"
    r"product|item|model|feature|function|suitable|recommend\w*|effect\w*|benefit|protect\w*|daily|"
    r"remove|fill|refill\w*|clean\w*|leak\w*)\b", re.I)


def foreign_described(phrases):
    """외국어 설명이 있다고 볼 만큼인지: 설명 문장 2개 이상, 또는 8단어 이상 긴 문장 1개.
    영문 문장은 설명·표시사항 단어가 있는 것만 센다 (배경 장식 글자 제외)."""
    phrases = [p for p in phrases if not re.search(r"[A-Za-z]", p) or LABEL_WORD_RE.search(p)]
    return len(phrases) >= 2 or any(len(re.findall(r"[A-Za-z]+", p)) >= 8 or len(p) >= 16 and not re.search(r"[A-Za-z]", p) for p in phrases)


def foreign_amount(text):
    """글자에 든 외국어의 양 → (라틴 글자 수, 한자·가나 글자 수). 독일어·프랑스어의 ä·é 같은 글자도 라틴 글자로 센다."""
    text = str(text or "")
    return len(re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]", text)), len(re.findall(r"[\u3040-\u30ff\u4e00-\u9fff]", text))


def foreign_quote_in(quote, text):
    """AI가 근거로 든 외국어 문장이 원문에 실제로 있는지 (띄어쓰기·기호 무시, 앞 12자 기준).
    서류용 quote_in은 한글·영문·숫자만 남겨서 한자·가나 문장은 늘 '없음'이 됐다 → 중국어·일본어 상세는 AI가 외국어 설명이라고 답해도 인정되지 않았다 (수정 145)."""
    def n(s):
        return re.sub(r"[^0-9A-Za-zÀ-ÖØ-öø-ÿ가-힣\u3040-\u30ff\u4e00-\u9fff]", "", str(s or "")).lower()
    q, t = n(quote), n(text)
    return bool(q) and (q in t or (len(q) >= 6 and q[:12] in t))


def foreign_worth_asking(text):
    """규칙으로는 외국어 설명인지 알 수 없지만 AI에게 물어볼 만큼 외국어 글자가 있는가 (수정 145).
    영어가 아닌 말(독일어 등)과 짧은 한자 제목('耐脏底部')은 규칙이 문장으로 세지 못한다. 짧은 상표·로고뿐이면 묻지 않는다."""
    latin, cjk = foreign_amount(text)
    return latin >= 30 or cjk >= 4


LANG_KINDS = ("foreign_label", "korean", "brand_only", "unclear")
LANG_PROMPT = """상품 상세페이지 이미지에서 읽은 글자입니다. 상품 설명·표시사항이 어떤 말로 되어 있는지 판단해 JSON 하나만 답하세요.

상품명: {name}
상세 글자:
{text}

답 형식: {{"kind": "foreign_label|korean|brand_only|unclear", "quote": "판단 근거가 된 외국어 문장을 위 글자에서 그대로"}}
- foreign_label: 외국 사이트의 상품 페이지처럼 상품 설명(특징·효과·소재·사용법·주의사항·성분·제조원 등)이나 표시사항이 외국어로만 적혀 있고, 같은 내용의 한국어 설명이 없다
- korean: 상품 설명이 한국어로 되어 있다. 외국어는 상표, 디자인 문구, 같은 내용의 병기뿐이다
- brand_only: 외국어는 상표·로고·짧은 디자인 문구뿐이고, 설명 문장은 거의 없다. 사진 속 소품·배경에 찍힌 외국어 포장지나 브랜드 라벨만 보이는 것도 여기에 든다
- unclear: 판단할 수 없다
JSON만 답변하세요."""
# 외국어 문구 가운데 표시사항·설명으로 볼 만한 말 (상표 나열·디자인 문구와 구별)
LABEL_EN_RE = re.compile(r"ingredient|direction|how\s*to|warning|caution|manufactur|made\s*in|contain|net\s*w|store|storage|keep|apply|"
                         r"\buse\b|usage|dose|serving|expir|best\s*before|nutrition|facts|allerg|precaution|instruction", re.I)


def korean_dominant(hangul, phrases):
    """한글 설명이 외국어 문구보다 훨씬 많고(외국어 글자의 2배 넘게), 외국어 문구에 표시사항·설명 말이 없는가.
    이러면 외국어는 상표 나열·디자인 문구로 보고 '외국어로만 된 표시사항'인지 AI에게 묻지 않는다
    (예: 한글 설명 230자 + 'SHINSEGAE, SAMSUNG, …', 'TWO SIZES, SAME CARE' → 정보부족으로 반려되던 문제)."""
    latin = sum(len(re.findall(r"[A-Za-z]", str(p))) for p in phrases)
    return latin * 2 < hangul and not any(LABEL_EN_RE.search(str(p)) for p in phrases)


FOREIGN_RE = re.compile(r"[A-Za-z]{2,}(?:[^A-Za-z]*[A-Za-z]){6,}|[\u3040-\u30ff\u4e00-\u9fff](?:[^\u3040-\u30ff\u4e00-\u9fff]*[\u3040-\u30ff\u4e00-\u9fff]){3,}")
# '의료기기가 아니다/아닙니다/아님/아닌', '의료용이 아닌' 등 의료기기 아님 소명 표현
NOT_DEVICE_RE = re.compile(
    r"(체외진단)?의료\s*(기기|용품|용)\s*(로|으로)?\s*(허가|인증|신고|등록)?\s*(를|을)?\s*(받은|받지|된|되지)?\s*(제품|상품)?\s*(이|가|은|는)?\s*(절대\s*)?(아니|아님|아닌|아닙|아니에요|아니예요|않)"
    r"|(본\s*)?(제품|상품)\s*(은|는)\s*공산품"
    r"|(질병|치료|의료|의학)[^.\n]{0,12}(목적|용도)[^.\n]{0,6}(이|가|으로|로)?\s*(사용하지|하지|만들어지지)?\s*(아니|아닌|아닙|않)"
    r"|의학적\s*(효능|효과)[^.\n]{0,15}(않|없)")
# 의약외품은 위험물 검수 제외(품목표 '검수 없이 승인'). 단 손소독제·소독제·살균제는 의약외품이어도 DG 검수
QUASI_DRUG_RE = re.compile(r"의약외품(?!\s*(이|가)?\s*(아닙|아님|아닌|아니))")
DISINFECT_WORDS = wl.words("disinfect_words")
FRAGRANCE_ITEMS = wl.words("fragrance_items")
# 라벨(상세·제출 서류)의 생활화학제품 표시. 품목은 라벨에서 먼저 확인하고 고시는 보조로 본다 (부록 '화장품·의약외품·생활화학제품 확인').
# 고시가 화장품이어도 라벨이 생활화학제품이면 화장품 위험물 예외를 적용하지 않는다 (예: 디퓨저 4류 알코올류 → 판매불가)
LIVING_CHEM_RE = wl.mark_re("living_chem_marks")
# 상품명으로 위험물 검수에 넣는 품목 (예: 자동차 보수용 붓펜. 서예·캘리그라피 붓펜은 대상 아님)
NAME_DG_RULES = wl.name_rules("name_dg_items")


# '냉장 보관을 권장' → 조건부(보관방법 공문 요청). '여름철·장기 보관 시 냉장' → 냉장 보관으로 봄(등록불가) (업무 확인)
STORAGE_RECOMMEND_RE = re.compile(r"냉장\s*보관\s*(을|를)?\s*(권장|추천)|냉장\s*보관하(시기|시는\s*것)를?\s*(권장|추천)|가급적\s*냉장|냉장\s*보관\s*하시면(?!\s*(됩|돼|된))")
STORAGE_SEASON_RE = re.compile(r"(여름철|하절기|더운\s*(날씨|날|계절)|무더위|장기\s*보관)[^.\n]{0,20}?(냉장|냉동)")
# 쌀·잡곡 공식 보관방법 배너의 고정 문구 (배너 안의 '냉장 보관을 권장', '여름철 … 냉장 또는 냉동'은 위 규칙에서 뺀다)
GRAIN_BANNER_RE = re.compile(r"보관\s*방법을\s*확인하세요[\s\S]{0,200}?밀폐\s*가능한\s*용기|밀폐\s*가능한\s*용기에\s*옮겨\s*보관")
# 곡물이 원료인 가공식품 이름: 이 말이 상품명에 있으면 '찹쌀·현미·보리' 같은 곡물 단어가 있어도 쌀·잡곡이 아니다
GRAIN_PROCESSED_RE = wl.grain_processed_re()


# 배너 안의 문구. 한 줄(문장)이 통째로 이 문구일 때만 배너 글로 본다 ('직사광선을 피하고 서늘한 곳에 보관'은 상품 자체 문구)
_BANNER_LINES = [re.compile(x) for x in (
    r"보관\s*방법을?\s*(꼭\s*)?확인(하세요|해\s*주세요)?", r"신선\s*식품은\s*보관\s*방법에\s*따라.*",
    r".*밀폐\s*가능한\s*용기.*", r"(통풍이\s*잘\s*되는\s*)?서늘한\s*곳에?\s*보관(하세요|해\s*주세요)?",
    r"냉장\s*보관을?\s*권장(합니다)?", r"습기를?\s*피하세요", r"직사\s*광선을?\s*피하세요",
    r".*(여름철|하절기|더운|장기).*(냉장|냉동).*", r"냉장\s*(또는|및|이나)\s*냉동\s*보관(하세요|을?\s*권장합니다|해\s*주세요)?")]


def _banner_split(text):
    return [x.strip(" '\"·-•※,:") for x in re.split(r"(?<=세요)|(?<=니다)|(?<=십시오)|[\n.!/|]", str(text or "")) if x.strip(" '\"·-•※,:")]


def _banner_line(line):
    return any(r.fullmatch(line) for r in _BANNER_LINES)


def is_banner_text(text):
    """공식 보관방법 배너의 글인지: 고정 문구가 있거나, 배너 문구가 서로 다른 것으로 3개 이상."""
    if GRAIN_BANNER_RE.search(str(text or "")):
        return True
    lines = _banner_split(text)
    return sum(any(r.fullmatch(x) for x in lines) for r in _BANNER_LINES) >= 3


def own_storage(text):
    """배너 문구를 뺀 나머지 글. 한 이미지에 배너와 상품 자체 표시가 같이 있어도 자체 문구는 남는다."""
    return "\n".join(x for x in _banner_split(text) if not _banner_line(x))


def strip_banner(parsed):
    """이미지 분석 답에서 배너 문구를 뺀다 → (답, 배너가 있었는지).
    '보관방법' 칸은 AI가 배너를 요약해 적기도 하므로, 실온·상온·온도처럼 배너에 없는 조건이 있거나
    글자 목록에 자체 보관 문장이 있을 때만 남긴다."""
    texts = parsed.get("texts") if isinstance(parsed.get("texts"), list) else [parsed.get("texts") or ""]
    body, st = "\n".join(str(x) for x in texts), str(parsed.get("storage") or "")
    if not (is_banner_text(body) or is_banner_text(st)):
        return parsed, False
    left = [y for y in (own_storage(x) for x in texts) if y]
    own = " ".join(x for x in _banner_split(own_storage(st)) if re.search(r"실온|상온|\d\s*(℃|°|도)", x))
    return dict(parsed, texts=left, storage=own or storage_sentence("\n".join(left))), True


def banner_grain(name):
    """공식 배너가 있어야 하는 쌀·잡곡·콩이면 상품명에서 찾은 말, 아니면 '' (rules/word_lists.json 'grain_banner')."""
    s, t = wl.section("grain_banner"), str(name or "")
    if grain_processed(t) or any(w in t for w in s.get("except") or []):
        return ""
    return next((w for w in sorted(s.get("words") or [], key=len, reverse=True) if w in t), "")


def name_dg_item(name):
    """상품명으로 정하는 위험물 품목 → (품목, 찾은 글자) 또는 None (rules/word_lists.json 'name_dg_items')."""
    for item, rx, _ in NAME_DG_RULES:
        m = rx.search(str(name or ""))
        if m:
            return item, m.group(0)
    return None


def grain_processed(name):
    """상품명에 곡물 가공식품 이름이 있으면 그 말 (없으면 '')."""
    m = GRAIN_PROCESSED_RE.search(str(name or ""))
    return m.group(0).strip() if m else ""


# ---- 실온과 냉장이 섞인 보관 문장: AI가 정해진 보기 중 하나를 고르고, 판정은 규칙 파일(storage_ai)의 표가 정한다 ----
# 표현('냉장 권장', '냉장하면 더 좋음', '여름철 냉장' …)을 하나씩 정규식에 더하는 방식은 새 표현이 나올 때마다 다시 틀렸다.
STORAGE_LABELS = wl.storage_labels()
ROOM_WORD_RE, COLD_ANY_RE = wl.storage_mixed_res()
# 냉장 말이 모두 '냉장 보관하지 마세요' 같은 금지문이면 섞인 문장으로 보지 않는다 (AI를 부르지 않고 기존 규칙대로)
_COLD_FORBID_RE = re.compile(r"(냉장|냉동)\s*(실|고)?\s*(에|에서)?\s*(보관|보존|넣)?\s*(하지|금지|불가|마시|마세요|피해|삼가|하면\s*안|않)")
STORAGE_AI_PROMPT = """상품의 보관방법 문장입니다. 이 상품을 어떻게 보관하라는 것인지 아래 보기 중 하나를 골라 JSON 하나만 답하세요.
상품 종류: {ptype}
보관 문장: {text}
보기:
{labels}
{{"label": "보기 이름 하나", "quote": "판단 근거가 된 보관 문장 원문 구절 (고치지 말고 그대로 옮겨 쓰기)"}}"""


def storage_mixed(text):
    """실온 말과 (금지문이 아닌) 냉장·냉동 말이 한 문장 묶음에 같이 있는가."""
    t = str(text or "")
    return bool(ROOM_WORD_RE.search(t) and COLD_ANY_RE.search(_COLD_FORBID_RE.sub(" ", t)))


# ---- 냉장·냉동·저온 말이 든 문장이 '이 상품의 보관'에 대한 말인지, 제조사의 원료·제조 관리 설명인지 AI가 먼저 가른다 ----
# (예: '원료 특성에 따라 일반창고와 저온창고에 보관하여 꼼꼼히 관리 후 상품으로 제조합니다'는 상품 보관 지시가 아니다)
# AI가 'process'(원료·제조 설명) 또는 'other'(보관 방법이 아닌 말: 수정 148)라고 답한 문장만 보관방법 판단에서 뺀다. 답을 못 받거나 애매하면 그대로 둔다 (지금까지와 같은 판단)
SCOPE_WORD_RE = re.compile(r"냉장|냉동|저온|냉소|냉암")
SCOPE_MAX = 30  # 한 번에 묻는 문장 수. 넘으면 메모에 남기고 '전부 보관 방법이 아님' 판단은 하지 않는다 (수정 162: 8개에서 늘림)
SCOPE_AI_PROMPT = """상품 상세에서 읽은 문장들입니다. 각 문장의 냉장·냉동·저온 말이 무엇에 대한 것인지 보기 중 하나를 골라 JSON 하나만 답하세요.
상품 종류: {ptype}
문장:
{lines}
보기:
- product: 이 상품(완성품)을 보관하는 방법에 대한 말. 지시·권장·금지·개봉 후 보관, 판매자가 이 상품을 저온창고에 보관한다는 말도 포함
- process: 제조사가 원료·재료를 보관·관리하거나 상품을 만드는 과정에 대한 설명·홍보. 이 상품을 어떻게 보관하라는 말이 아님
- other: 보관 방법에 대한 말이 아님. '냉장고'·'냉동실'이 물건을 붙이거나 두는 가전·장소 이름으로 쓰인 말(냉장고에 붙이는 자석 수납함, 냉장고 정리 용기), 상품 이름·기능·용도 설명, 비유·광고 문구
- unclear: 판단하기 어려움
이 상품을 냉장·냉동으로 보관하라는 뜻일 수 있으면 product 를 고르세요. 확실하지 않으면 product 를 고르세요.
{{"answers": [{{"n": 문장 번호, "label": "보기 이름 하나"}}]}}"""


def scope_candidates(lines, limit=SCOPE_MAX):
    """냉장·냉동·저온 말이 든 문장 목록 (중복 없이, 최대 limit개. limit=None이면 전부)."""
    out = []
    for x in lines:
        t = re.sub(r"\s+", " ", str(x or "")).strip()
        if t and len(t) >= 6 and SCOPE_WORD_RE.search(t) and t not in out:
            out.append(t)
    return out[:limit] if limit else out


def scope_strip(parsed, drop):
    """이미지 분석 답에서 drop 문장(원료·제조 관리 설명)을 뺀 사본."""
    norm = lambda x: re.sub(r"\s+", " ", str(x or "")).strip()
    texts = parsed.get("texts") if isinstance(parsed.get("texts"), list) else [parsed.get("texts") or ""]
    out = dict(parsed, texts=[x for x in texts if norm(x) not in drop])
    for k in ("storage", "storage_method", "storage_instructions"):
        v = norm(parsed.get(k)) if isinstance(parsed.get(k), str) else ""
        if v and any(v in d or d in v for d in drop):
            out[k] = ""
    return out


# 냉찜질팩·아이스팩은 냉동실에 얼리는 것이 사용법이지 보관방법이 아니다 (비식품)
COLD_PACK_RE = re.compile(r"냉찜질|아이스\s*팩|아이스팩|쿨\s*팩|얼음\s*팩|냉각\s*팩|보냉\s*팩|아이스\s*젤|냉온\s*찜질")
STORAGE_ALT_RE = re.compile(r"(냉장|냉동)[^.\n]{0,8}?(또는|혹은|이나|거나)[^.\n]{0,4}?(실온|상온)[^.\n]{0,6}|(실온|상온)[^.\n]{0,8}?(또는|혹은|이나|거나)[^.\n]{0,4}?(냉장|냉동)[^.\n]{0,6}")


_STORAGE_SENT_RE = re.compile(r"[^.\n。]*(보관|보존)[^.\n。]*")


def storage_sentence(text):
    """글에서 보관방법 문장 하나를 찾는다 ('보관' 문장 중 실온·상온·냉장·냉동·서늘한 등 보관 조건이 있는 것)."""
    plain_text = re.sub(r"<\s*(br|/p|/div|/li|/h\d|/tr)[^>]*>", "\n", str(text or ""), flags=re.I)  # 줄을 끝내는 태그는 문장 끝으로
    plain_text = re.sub(r"<[^>]+>|&nbsp;", " ", plain_text)  # 나머지 HTML 태그 제거
    for m in _STORAGE_SENT_RE.finditer(plain_text):
        t = m.group(0).strip()
        if re.search(r"실온|상온|냉장|냉동|냉암|냉소|서늘|건조한|직사광선|그늘|통풍|\d+\s*(℃|도)", t):
            return t[:120]
    return ""


# 배송 안내: '냉동된 제품이 아이스팩과 함께 아이스박스에 담겨 배송', '해동되어 도착' → 보관 지시가 아님
SHIPPING_RE = re.compile(r"배송|택배|아이스\s*(박스|팩)|해동\s*(되어|된\s*상태)|도착|수령|교환|반품|포장되")


def storage_before_open(text):
    """'실온보관 / 개봉후 냉장보관' → '실온보관' (개봉 후 문구 앞뒤의 원래 보관방법). 원래 보관방법이 실온 쪽이 아니면 ''."""
    t = str(text or "")
    m = AFTER_OPEN_RE.search(t)
    if not m:
        return ""
    rest = re.split(r"[.\n。]", t[m.end():], maxsplit=1)
    main = (t[:m.start()].strip(" /,·-(") + " " + (rest[1] if len(rest) > 1 else "")).strip()
    if re.search(r"실온|상온|서늘|건조한|직사광선|그늘|통풍", main) and not COLD_WORD_RE.search(main):
        return main
    return ""


def storage_not_rule(text):
    """보관방법 후보 문장이 실제 보관 지시가 아니면 그 이유, 맞으면 ''."""
    t = str(text or "")
    if COLD_WORD_RE.search(t) and SHIPPING_RE.search(t) and not STORAGE_WORD_RE.search(t):
        return "배송 안내 문구"
    # '고온다습한 곳과 직사광선을 피하여 건조한 곳에 보관'은 실온 보관 지시다. 숫자 온도·저온·영하를 피하라는 문장만 뺀다
    # (수정 57은 '고온(30℃ 이상)·저온(0℃ 이하)을 피하여'의 숫자를 냉장 온도로 읽던 문제. 결과표: 건강기능식품 보관방법 미확인)
    if AVOID_TEMP_RE.search(t) and AVOID_REAL_TEMP_RE.search(t) \
            and not re.search(r"(냉장|냉동)\s*(보관|보존|유통)(?!\s*(하지|금지|마시|마세요))", t):
        return "피해야 할 온도 문구"
    if not COLD_WORD_RE.search(t):
        return ""
    if NEG_COLD_RE.search(t):
        return "냉장·냉동 금지 문구"
    if AFTER_OPEN_RE.search(t):
        return "개봉 후·조리 후 문구"
    if not STORAGE_WORD_RE.search(t) and USAGE_RE.search(t):
        return "사용법 문구"
    return ""


# ---- 보관 온도 숫자와 '찬 곳' (기존 엔진은 '-18', '0~10' 글자와 '냉장·냉동·냉소' 단어만 봄) ----
FOOD_TEMP_UPPER = 15.0   # 식품: 보관 온도 상한이 이 값 이하면 등록불가
COLD_PLACE_RE = re.compile(r"찬\s*곳|차고\s*어두운|차갑고\s*어두운")
_DEG = r"\s*(?:℃|°\s*C|°|도|C\b)"
_NUM = r"(영하\s*)?(-?\d+(?:\.\d+)?)"
_TEMP_RANGE = re.compile(_NUM + r"(?:" + _DEG + r")?\s*[~∼～\-–]\s*" + _NUM + _DEG)
_TEMP_UPPER = re.compile(_NUM + _DEG + r"\s*(이하|미만)")


def _deg(neg_word, num):
    v = float(num)
    return -abs(v) if neg_word else v


def storage_temp_rule(text, is_food=True):
    """보관 문장에서 온도·'찬 곳'으로 냉장·냉동 보관을 찾는다 → (등록불가 이유 | '')."""
    t = str(text or "")
    if storage_not_rule(t) or not STORAGE_WORD_RE.search(t) or AFTER_OPEN_RE.search(t) \
            or re.search(r"(보관|보존)\s*(하지|금지|불가|마시|마세요|삼가)", t):
        return ""
    if COLD_PLACE_RE.search(t):
        return f"'{COLD_PLACE_RE.search(t).group(0)}' 보관"
    uppers, ranges = [], []
    for m in _TEMP_RANGE.finditer(t):
        uppers.append((_deg(m.group(3), m.group(4)), m.group(0)))
        ranges.append((_deg(m.group(1), m.group(2)), _deg(m.group(3), m.group(4)), m.group(0)))
    for m in _TEMP_BOTH.finditer(t):  # '5℃ 이상 30℃ 이하'는 5~30℃ 범위
        ranges.append((_deg(m.group(1), m.group(2)), _deg(m.group(4), m.group(5)), m.group(0)))
    for m in _TEMP_UPPER.finditer(t):
        uppers.append((_deg(m.group(1), m.group(2)), m.group(0)))
    for hi, raw in uppers:
        if hi <= FOOD_TEMP_UPPER:  # 식품·비식품 모두: 상한이 15℃ 이하면 냉장·냉동 보관 (비식품 'X℃ 이하' 기준도 같음)
            return f"보관 온도 '{raw.strip()}' (상한 {hi:g}℃ ≤ {FOOD_TEMP_UPPER:g}℃)"
    # 양쪽이 다 적힌 범위는 0~30℃ 전체를 품어야 통과 (수정 192, 업무 확인: '실온(1~35℃)'은 0℃가 빠져 등록불가)
    for lo, hi, raw in ranges:
        lo, hi = min(lo, hi), max(lo, hi)
        if not temp_in_room(lo, hi):
            return f"보관 온도 '{raw.strip()}' (0~30℃ 전체를 품지 못함)"
    return ""


# ---- 식품 보관 문장 가운데 글자만으로 정해지는 것 (가이드 'Food 등록불가') ----
# '직사광선을 피하여 냉암소에서 보관', '냉장 및 그늘진 곳 보관'은 실온 쪽 말이 섞여 있어도 등록불가이고,
# '개봉후 냉장보관', '밀폐용기에 담아 냉장고에 보관'은 등록가능이다. 이 둘만 정하고 나머지는 지금까지의 규칙에 맡긴다
FOOD_AFTER_RE = re.compile(r"개봉\s*(후|뒤|한\s*뒤|하신\s*후)[^.,\n/]{0,25}?(냉장|냉동)\s*(고|실)?\s*(에|에서)?\s*(보관|보존)?[^.,\n/]{0,12}")
FOOD_SEALED_RE = re.compile(r"밀폐\s*(가능한\s*)?용기에?\s*(담아|넣어|옮겨)[^.,\n/]{0,12}?(냉장|냉동)\s*(고|실)?\s*(에|에서)?\s*(보관|보존)?[^.,\n/]{0,12}")
FOOD_MUST_RE = re.compile(r"즉시|반드시|필수|수령")
FOOD_ALT_RE = re.compile(r"또는|혹은|거나|(곳|온|소|장|동|관)이나")
FOOD_COLD_PLACE_RE = re.compile(r"냉암소|냉암|(?<!건)냉소|(?<!건)냉한\s*(곳|장소)")
FOOD_COLD_KEEP_RE = re.compile(r"(냉장|냉동)\s*(고|실)?\s*(에|에서)?\s*((및|하고|하여)[^.,\n]{0,12}?)?\s*(보관|보존)")
FOOD_SOUR_RE = re.compile(r"(실온|상온)\s*(보관|보존)?\s*(시|하면|할\s*경우)[^.\n]{0,30}?(수\s*있|되므로|하므로|때문)[^.\n]{0,12}?(냉장|냉동)\s*(보관|보존)")
_FOOD_ANY_COLD_RE = re.compile(r"냉장|냉동|냉암|냉소|냉한|저온")


def food_storage_line(text):
    """식품의 보관 문장 → ("DROP" | "APPROVE", 이유) 또는 None(글자만으로 정하지 않음)."""
    t = str(text or "")
    if not STORAGE_WORD_RE.search(t) or not _FOOD_ANY_COLD_RE.search(t):
        return None
    if SHIPPING_RE.search(t) and not re.search(r"보관|보존", t):
        return None
    if _COLD_FORBID_RE.search(t) or LOW_TEMP_RE.search(t):
        return None
    m = FOOD_SOUR_RE.search(t)
    if m:
        return "DROP", f"'{m.group(0)[:40]}' → 실온에 두면 문제가 생겨 냉장·냉동하라는 말"
    if STORAGE_SEASON_RE.search(t):
        return None  # 여름철·장기 보관 냉장은 전용 규칙이 있다
    rest = FOOD_AFTER_RE.sub(" ", t)
    if not FOOD_MUST_RE.search(t):
        rest = FOOD_SEALED_RE.sub(" ", rest)
    if rest != t and not _FOOD_ANY_COLD_RE.search(rest) and not storage_temp_rule("보관 " + rest):
        return "APPROVE", "냉장 문구가 '개봉 후'·'밀폐용기에 담아'와 함께 있어 등록가능"
    if AFTER_OPEN_RE.search(t):
        # '냉장보관 하세요. 개봉 후 빠른 섭취를 권장합니다': '개봉 후' 말은 떼고 원래 보관방법만 본다. 등록불가일 때만 쓴다
        main = re.sub(r"(개봉|조리|해동)\s*(후|뒤|한\s*뒤|하신\s*후)[^.,\n/]*", " ", t)
        if AFTER_OPEN_RE.search(main) or not STORAGE_WORD_RE.search(main):
            return None
        got = food_storage_line(main)
        if got and got[0] == "DROP":
            return got
        why = storage_temp_rule(main)
        return ("DROP", why) if why and not ROOM_PLAIN_RE.search(main) else None
    if FOOD_ALT_RE.search(re.sub(r"(냉장|냉동)\s*(보관)?\s*(또는|혹은|이나|이거나)\s*(냉장|냉동)", r"\1", t)) \
            or STORAGE_RECOMMEND_RE.search(t) or NF_SOFT_RE.search(t):
        return None
    m = FOOD_COLD_PLACE_RE.search(t)
    if m:
        return "DROP", f"'{m.group(0)}' 보관"
    if FOOD_COLD_KEEP_RE.search(t) and not ROOM_PLAIN_RE.search(t) and not re.search(r"\d+\s*(분|시간)", t) and not USAGE_RE.search(t):
        return "DROP", f"'{FOOD_COLD_KEEP_RE.search(t).group(0)}'"
    return None


# 실온 보관이라는 말. '직사광선·그늘·건조·통풍'은 냉장과 함께 쓸 수 있는 말이라 실온으로 치지 않는다
ROOM_PLAIN_RE = re.compile(r"실온|상온|서늘")


def food_cold_elsewhere(lines):
    """다른 자리에 '개봉 후'가 아닌 냉장·냉동 보관 문장이 있으면 그 문장 ('개봉 후 냉장'만 보고 통과시키지 않게)."""
    for x in lines:
        for t in re.split(r"[\n。]", str(x or "")):
            if not re.search(r"보관|보존", t) or not _FOOD_ANY_COLD_RE.search(t) and not storage_temp_rule(t):
                continue
            if (food_storage_line(t) or ("",))[0] == "APPROVE" or _COLD_FORBID_RE.search(t) \
                    or storage_not_rule(t) in ("배송 안내 문구", "피해야 할 온도 문구", "개봉 후·조리 후 문구"):
                continue
            return t.strip()[:60]
    return ""


# ---- 비식품 보관방법 (가이드 'Non-Food 등록불가 / 등록가능 / 조건부', 'Food, Non-Food 저온보관') ----
# 등록불가: 0~30℃를 벗어나는 온도(-5~20℃, 20~40℃), '냉장·냉동·냉소·냉암' 단어
# 등록가능: 0~30℃ 안(5~30℃), 0~30℃를 포함하고 더 넓은 범위(-10~50℃), 실온·상온, 등록불가 문구가 '개봉 후'·'추천/권장'·사용방법과 함께인 경우
# 조건부(반려, 소명 요청): 등록가능과 등록불가가 함께 있는 경우('냉장 또는 실온', '냉암소 또는 서늘한 곳', '-5~20℃ 혹은 실온'), 저온보관 문구
NF_ROOM = (0.0, 30.0)
NF_BAD_RE = re.compile(r"냉장|냉동|냉소|냉암")
# '냉장고에 착!', '냉장고 옆면에 부착', '자석으로 냉장고에'의 냉장고는 물건을 붙이거나 두는 곳이지 보관 온도가 아니다 (수정 147).
# '냉장고에 보관', '냉장고에 넣어'는 여기에 넣지 않는다 (보관 조건 그대로).
NF_FRIDGE_PLACE_RE = re.compile(r"냉장고\s*(?:에|의|용|에도|에다)?\s*(?:착|척|딱|쏙|부착|붙(?:이|여|어|는)|옆|문(?!의)|벽|측면|표면|도어|자석|수납|정리|틈)"
                                r"|(?:자석|마그넷|마그네틱)[^,\n.;/()]{0,15}냉장고")
NF_GOOD_RE = re.compile(r"실온|상온|서늘")
NF_SOFT_RE = re.compile(r"권장|추천|좋습니다|좋아요|좋음|하시면")
NF_USE_RE = re.compile(r"후\s*(에\s*)?(팩|사용|이용|착용)|넣(어|고)\s*사용|사용\s*(하세요|하십시오|해\s*주세요|전)|(분|시간)\s*(이상\s*|정도\s*)?(보관\s*)?(후|뒤)|얼려|얼린|굳혀|굳힌")
LOW_TEMP_RE = re.compile(r"저온\s*(창고|저장|보관|유통)")
_TEMP_LOWER = re.compile(_NUM + _DEG + r"\s*(이상|초과)")
_TEMP_BOTH = re.compile(_NUM + _DEG + r"\s*(이상|초과)\s*(?:에서|부터|[,~∼～\-])?\s*" + _NUM + _DEG + r"\s*(이하|미만)")
_NF_CLAUSE_RE = re.compile(r"[,\n;/()]|(?<!\d)\.(?!\d)|\s{2,}")


def temp_in_room(lo, hi):
    """보관 온도 범위가 등록가능인가: 적힌 범위가 0~30℃ 전체를 품어야 True (수정 190, 업무 확인).

    -1~30℃, 0~30℃, -10~50℃는 품는다. 1~30℃(0℃가 빠짐), 5~25℃, -5~20℃(30℃가 빠짐)는 품지 못한다."""
    return lo <= NF_ROOM[0] and hi >= NF_ROOM[1]


def nonfood_storage_line(line, field=False):
    """보관 문장 하나 → (분류, 이유) 또는 None(보관 조건이 없는 문장). 분류: DROP | CONDITIONAL | APPROVE.

    field: AI가 '보관방법' 칸에 따로 적은 값이면 '보관' 글자가 없어도 보관 문장으로 본다."""
    t = str(line or "").strip()
    if not t or (not field and not STORAGE_WORD_RE.search(t)):
        return None
    t = NF_FRIDGE_PLACE_RE.sub(lambda m: m.group(0).replace("냉장고", "가전"), t)
    if LOW_TEMP_RE.search(t):
        return "CONDITIONAL", f"저온보관 문구 '{LOW_TEMP_RE.search(t).group(0)}'"
    skip = storage_not_rule(t)
    if skip in ("배송 안내 문구", "피해야 할 온도 문구", "냉장·냉동 금지 문구"):
        return None
    bad, good, soft = [], [], []
    for c in _NF_CLAUSE_RE.split(t):
        if not c.strip():
            continue
        words = NF_BAD_RE.findall(c)
        temps = [(_deg(m.group(1), m.group(2)), _deg(m.group(3), m.group(4)), m.group(0).strip()) for m in _TEMP_RANGE.finditer(c)]
        # '5℃ 이상 30℃ 이하'는 5~30℃ 범위로 읽는다
        temps += [(_deg(m.group(1), m.group(2)), _deg(m.group(4), m.group(5)), m.group(0).strip()) for m in _TEMP_BOTH.finditer(c)]
        ranged = _TEMP_BOTH.sub(" ", _TEMP_RANGE.sub(" ", c))
        # 한쪽만 적힌 온도는 반대쪽이 열린 범위로 본다: '25℃ 이하' = 25℃까지 전부(0℃ 아래 포함), '5℃ 이상' = 5℃부터 전부
        inf = float("inf")
        ups = [(-inf, _deg(m.group(1), m.group(2)), m.group(0).strip()) for m in _TEMP_UPPER.finditer(ranged)]
        ups += [(_deg(m.group(1), m.group(2)), inf, m.group(0).strip()) for m in _TEMP_LOWER.finditer(ranged)]
        if (words or temps or ups) and (AFTER_OPEN_RE.search(c) or NF_USE_RE.search(c) or (words and NF_SOFT_RE.search(c))
                                         or (USAGE_RE.search(c) and not STORAGE_WORD_RE.search(c))):
            soft.append(c.strip())  # '개봉 후'·'권장'·사용방법과 함께인 등록불가 문구 → 등록가능
            continue
        bad += [f"'{w}'" for w in dict.fromkeys(words)]
        for lo, hi, raw in temps:
            lo, hi = min(lo, hi), max(lo, hi)
            if hi <= FOOD_TEMP_UPPER:  # 0~30℃ 안이어도 상한이 15℃ 이하면 냉장 온도 (기존 기준 유지: '0~10℃', '2~8℃')
                bad.append(f"'{raw}' (상한 {hi:g}℃ ≤ {FOOD_TEMP_UPPER:g}℃, 냉장 온도)")
                continue
            (good if temp_in_room(lo, hi) else bad).append(f"'{raw}'" + ("" if temp_in_room(lo, hi) else " (0~30℃ 전체를 품지 못함)"))
        for lo, hi, raw in ups:
            # 업무 확인: '25℃ 이하 보관'은 0~30℃를 벗어나는 구간이 있어 등록불가. 0~30℃를 다 포함하면('30℃ 이하', '0℃ 이상') 등록가능
            (good if temp_in_room(lo, hi) else bad).append(f"'{raw}'" + ("" if temp_in_room(lo, hi) else " (0~30℃ 전체를 품지 못함)"))
        good += [f"'{w}'" for w in dict.fromkeys(NF_GOOD_RE.findall(c))]
    if bad and good:
        return "CONDITIONAL", f"등록불가 보관방법({', '.join(bad)})과 등록가능 보관방법({', '.join(good)})이 함께 있음"
    if bad:
        return "DROP", f"등록불가 보관방법 {', '.join(bad)}"
    if good:
        return "APPROVE", f"등록가능 보관방법 {', '.join(good)}"
    if soft:
        return "APPROVE", "등록불가 문구가 '개봉 후'·'권장'·사용방법과 함께 있어 등록가능"
    return None


NF_EXPLAIN_RE = re.compile(r"보관\s*(이|도)?\s*가능")


def nonfood_storage(lines, fields=(), doc_ok=False):
    """비식품의 보관 문장들 → (분류, 근거 문장, 이유) 또는 None. 여러 문장이면 무거운 쪽(등록불가 > 조건부 > 등록가능)을 따른다
    (가이드 Q&A: 라벨과 상세가 다르면 등록불가 쪽).

    조건부는 판매자 소명이 있으면 등록가능: 상세의 '실온(상온) 보관 가능'·'-10~40℃에 보관 가능한 제품' 문구, 또는 실온 보관이 확인된 서류(doc_ok).
    소명이 상세에 있으면 원래 보관 문구는 그대로여도 된다 (가이드). 등록불가만 적힌 경우는 소명으로 풀리지 않는다."""
    best, explain = None, ""
    order = {"DROP": 3, "CONDITIONAL": 2, "APPROVE": 1}
    for text, field in [(x, True) for x in fields] + [(x, False) for x in lines]:
        r = nonfood_storage_line(text, field)
        if r and r[0] == "APPROVE" and NF_EXPLAIN_RE.search(str(text)) and not explain:
            explain = str(text).strip()[:60]
        if r and (best is None or order[r[0]] > order[best[0]]):
            best = (r[0], str(text).strip()[:120], r[1])
    if best and best[0] == "CONDITIONAL" and (explain or doc_ok):
        how = f"상세의 소명 문구 '{explain}'" if explain else "실온 보관이 확인된 서류"
        return "APPROVE", best[1], f"{best[2]} → {how}로 실온 보관 가능 확인"
    return best


# 구성품을 적는 표시: 이 표시 가까이에 나온 단어만 구성품으로 본다 (상품 기능 설명의 '접착력', '연료 없이' 등은 제외)
COMPONENT_MARK_RE = re.compile(r"구성\s*품?|증정|사은품|동봉|포함|함께\s*(드려|드립|제공)|\+|＋|SET|set|세트")
COMPONENT_WINDOW = (25, 60)  # 표시 앞 25자, 뒤 60자
# AI에게 물을 때 유형별로 무엇이 대상인지 알려준다
COMPONENT_MEANING = {
    "gate_MD": "구성품 가운데 질병 진단·치료용 의료기기(체온계, 혈압계, 의료용 주사기 등)가 실제로 들어 있는지. "
               "향수 리필용·요리용 주사기, 장난감 물총 같은 일반 도구나 상품 기능 설명은 해당 안 됨",
    "gate_HPG": "구성품 가운데 가스가 충전된 제품(에어로졸 캔, 부탄가스 등)이 실제로 들어 있는지",
    "gate_TF": "구성품 가운데 화약을 쓰는 폭죽·불꽃놀이 제품이 실제로 들어 있는지",
}
_CHEM_MEANING = ("구성품 가운데 {label} 대상 화학제품(시너, 접착제·본드, 연료, 왁스, 세척제 원액 등)이 별도로 실제로 들어 있는지. "
                 "화장품(핸드워시·샴푸 등)·의약외품·식품, 상품 자체의 기능 설명(접착력, 연료 없이 사용 등)은 해당 안 됨")


_QTY_AFTER = r"[^\n.]{0,6}?\d+\s*(개|병|매|장|입|통|팩|ea|EA|p\b|P\b|ml|mL|ML|㎖|g\b|kg|L\b|ℓ)"


def listed_with_qty(word, text):
    """'체온계 1개', '오일 1병'처럼 수량과 함께 나열된 구성품인지."""
    return bool(re.search(re.escape(word) + _QTY_AFTER, str(text or "")))


# '3세트', '10팩 세트', '1세트'는 수량이지 구성품이 다른 세트 상품이 아니다 ('4종 세트'는 세트 상품)
_QTY_SET_RE = re.compile(r"\d+\s*(팩|개입|개|입|박스|box|BOX|p|P)?\s*$")


def set_word_in(name, words):
    """상품명에서 세트·증정 표시를 찾는다. 수량을 뜻하는 '3세트'·'10팩 세트'는 빼고."""
    n = str(name or "")
    for w in words:
        for m in re.finditer(re.escape(w), n):
            if w in ("세트", "SET", "set", "Set") and _QTY_SET_RE.search(n[max(0, m.start() - 8):m.start()]):
                continue
            return w
    return ""


def component_text(name, text):
    """상품명과 이미지·고시 글자 가운데 구성품 표시 가까이의 글자만 모은다.
    상품명도 '+·증정·구성' 표시 가까이만 본다: '신발 탈취제 3세트'의 '탈취제'는 본품이지 구성품이 아님 (작업자 대조)."""
    t = str(text or "")
    n = str(name or "")
    parts = []
    for m in COMPONENT_MARK_RE.finditer(n):
        if m.group(0).strip().lower() in ("세트", "set"):
            continue
        parts.append(n[max(0, m.start() - COMPONENT_WINDOW[0]):m.end() + COMPONENT_WINDOW[1]])
    for m in COMPONENT_MARK_RE.finditer(t):
        parts.append(t[max(0, m.start() - COMPONENT_WINDOW[0]):m.end() + COMPONENT_WINDOW[1]])
    return " … ".join(parts)


COMPONENT_IN_NAME_RE = re.compile(r"\+|＋|&|증정|사은품|구성|포함|동봉|추가|덤")
ATTACH_RE = re.compile(r"(양면|뒷면|후면|밑면|바닥면|부착용?|붙이는|스티커형?|자석\s*또는)\s*(테이프\s*)?접착(제|패드|테이프|시트)?"
                       r"|접착(제|패드|테이프|시트)?\s*(으로|로)?\s*(부착|고정|붙여|붙이)")


def main_product_word(word, name):
    """상품명에 그 단어가 있고 상품명에 구성품 표시(+, 증정, 구성…)가 없으면 본품 이름이다."""
    return bool(word) and has_word(word, name or "") and not COMPONENT_IN_NAME_RE.search(name or "")


def attach_only(word, text):
    """'접착'이 들어간 단어가 모두 '양면 접착제', '접착제로 부착'처럼 붙이는 수단으로만 나오면 True."""
    if "접착" not in word:
        return False
    text = text or ""
    spans = [m.span() for m in ATTACH_RE.finditer(text)]
    found = [m.start() for m in re.finditer(re.escape(word), text)]
    return bool(found) and all(any(a <= i < b for a, b in spans) for i in found)


def component_watch(name, text, facts, cfg=None, judge=None):
    """세트·증정 상품인데 어떤 유형이 '대상 아님'(진입 신호 False)이고, 구성품 설명에 그 유형의
    단어가 있으면 그 유형을 사람 확인으로 올린다. {검수 유형 id: 이유}를 돌려준다 (엔진의 holds 입력).
    판정 규칙과 fact는 건드리지 않는다: 본품 기준 판정은 그대로 두고, 구성품 확인만 추가로 요청한다.

    구성품 설명: 상품명, '구성·증정·포함·+' 표시 가까이의 글자, 수량과 함께 나열된 단어('체온계 1개')
    (작업자 대조: 상품 설명 전체에서 찾으면
    '강력 접착', '연료 없이', '세정제 자동 분사' 같은 기능 설명에 걸려 보류가 너무 많았음)."""
    cfg = load_component_watch() if cfg is None else cfg
    set_word = set_word_in(name, cfg.get("set_words", []))
    holds = {}
    if not set_word:
        return holds
    blob = component_text(name, text)
    whole = f"{name} {text}"
    asked = {}  # 같은 단어 묶음은 한 번만 묻는다 (위험물·유해화학물질 목록이 거의 같다)
    for gate, row in cfg.get("gates", {}).items():
        if facts.get(gate) is False:
            hits = [w for w in row.get("words", []) if (_mentioned(w, blob) or (has_word(w, whole) and listed_with_qty(w, whole)))
                    and not md_lookalike(w, whole)  # '주사기 물총'의 주사기는 구성품이 아님
                    and not main_product_word(w, name)  # '꽃 석고방향제 세트'의 방향제는 본품
                    and not attach_only(w, whole)]  # '뒷면 양면 접착제'는 붙이는 수단이지 화학제품 구성품이 아님
            if hits and judge:  # 단어가 걸리면 AI가 문맥으로 다시 본다 ('신나는', '시너지', '세정제 없이도' 같은 경우를 거른다)
                meaning = COMPONENT_MEANING.get(gate) or _CHEM_MEANING.format(label=row.get("label", gate))
                key = (tuple(hits), meaning)
                if key not in asked:
                    asked[key] = judge(hits, meaning, blob)
                hits = [w for w in hits if w not in asked[key]]
            hit = hits[0] if hits else ""
            if hit:
                why = f"'{set_word}' 상품이고 구성품 설명에 '{hit}'가 있음. 구성품이 {row.get('label', gate)} 대상인지 확인 필요"
                for check in row.get("checks", []):
                    holds[check] = why
    return holds


# ---- 소화기 형식승인 조회: 느린 사이트를 기다려 주고 다시 묻는다 (수정 224) ----
KFI_TIMEOUTS = (25, 45)       # 시도마다 기다리는 초. 기존 조회 함수는 15초에서 끊겨 회사망에서 시간 초과가 났다
KFI_REST = 600                # 사이트에 닿지 못했으면 이 초 동안은 다시 묻지 않는다 (일괄에서 소화기 상품마다 1분씩 기다리지 않게)


def kfi_query(get_module, approval_no, timeouts=KFI_TIMEOUTS, sleep=time.sleep):
    """기존 엔진의 조회 함수를 부르되 기다리는 시간을 늘리고, 시간 초과·연결 오류면 다시 묻는다 → (줄들, 실패 까닭 또는 "").
    기존 엔진 파일은 고치지 않는다: 부르는 동안만 그 모듈이 쓰는 urlopen의 timeout을 바꿔 끼운다."""
    try:
        mod = get_module()
    except Exception as e:
        return None, f"조회 모듈을 불러오지 못함 ({type(e).__name__})"
    import types as _t
    import urllib.parse
    import urllib.request
    last = ""
    for i, sec in enumerate(timeouts):
        had = hasattr(mod, "urllib")
        old = getattr(mod, "urllib", None)
        try:
            if had:
                mod.urllib = _t.SimpleNamespace(parse=urllib.parse, error=getattr(old, "error", None), request=_t.SimpleNamespace(
                    Request=urllib.request.Request, urlopen=lambda req, _s=sec, **kw: urllib.request.urlopen(req, **dict(kw, timeout=_s))))
            return mod.query_kfi(approval_no), ""
        except Exception as e:
            last = f"{type(e).__name__} ({i + 1}번 시도, 마지막에 {sec}초 기다림)"
            slow = isinstance(e, (TimeoutError, OSError)) or "timed out" in str(e).lower() or "timeout" in type(e).__name__.lower()
            if not slow:
                return None, last
        finally:
            if had:
                mod.urllib = old
        if i + 1 < len(timeouts):
            sleep(2)
    return None, last


def kfi_diagnose(get_module):
    """조회 사이트에 왜 닿지 못하는지 가려 볼 것: 이름 찾기, 연결, 프록시 설정 여부 → 글 줄 목록 (주소는 찍지 않는다)."""
    import socket
    import urllib.parse
    out = []
    try:
        host = urllib.parse.urlparse(str(getattr(get_module(), "KFI_URL", ""))).hostname or ""
    except Exception as e:
        return [f"조회 모듈을 불러오지 못함 ({type(e).__name__})"]
    if not host:
        return ["조회 주소를 알 수 없음"]
    try:
        t = time.time()
        ip = socket.getaddrinfo(host, 443)[0][4][0]
        out.append(f"이름 찾기: 됨 ({time.time() - t:.1f}초)")
    except Exception as e:
        return out + [f"이름 찾기: 안 됨 ({type(e).__name__}) → 회사망의 이름 서버가 이 사이트를 모르거나 막음"]
    try:
        t = time.time()
        socket.create_connection((ip, 443), timeout=10).close()
        out.append(f"연결(443): 됨 ({time.time() - t:.1f}초) → 사이트가 느린 것. 기다리는 시간을 늘려 다시 물으면 될 수 있음")
    except Exception as e:
        out.append(f"연결(443): 안 됨 ({type(e).__name__}) → 방화벽이 막았거나 프록시를 거쳐야 함")
    out.append("프록시 환경 변수: " + ("있음" if any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")) else "없음 (회사망이 프록시를 요구하면 설정 필요)"))
    return out


# ---- 상품 이해 캐시 ----
class UnderstandCache:
    def __init__(self, folder, allow_api):
        self.folder, self.allow_api = folder, allow_api
        os.makedirs(folder, exist_ok=True)
        self.last_failed = ""
        self.forced = None  # 분류 중에는 미리 구한 결과를 그대로 돌려준다 (다시 부르지 않게)

    def _path(self, name, text):
        h = hashlib.md5(f"{name}\n{text}".encode("utf-8")).hexdigest()
        return os.path.join(self.folder, h + ".json")

    def wrap(self, orig):
        orig = getattr(orig, "_orig", orig)  # 이미 감싼 함수면 원래 함수를 다시 감싼다

        def understand(product_name, combined_text):
            if self.forced is not None:
                return self.forced
            p = self._path(product_name or "", combined_text or "")
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    return fix_pet_food(json.load(f), product_name)
            if not getattr(self, "ask", True):   # 신규 방식만 쓸 때는 새로 묻지 않는다 (수정 222). 못 읽은 자료로 치지 않는다
                return {}
            if not self.allow_api:
                self.last_failed = "저장된 상품 이해 결과 없음 (--no-api)"
                return {}
            out = orig(product_name, combined_text)
            if isinstance(out, dict) and out:
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(out, f, ensure_ascii=False)
            else:
                self.last_failed = "상품 이해(LLM) 실패"
            return fix_pet_food(out, product_name)
        understand._orig = orig
        return understand


# AI가 파일째로 읽을 수 있는 서류 형식은 PDF와 PNG·JPEG·WEBP 그림뿐이다. 파일 앞머리로 실제 형식을 본다
_DOC_HEADS = ((b"%PDF-", "PDF", True), (b"\x89PNG", "PNG 그림", True), (b"\xff\xd8", "JPEG 그림", True),
              (b"GIF8", "GIF 그림", False), (b"BM", "BMP 그림", False), (b"II*\x00", "TIFF 그림", False), (b"MM\x00*", "TIFF 그림", False),
              (b"PK\x03\x04", "압축 형식(워드·엑셀·한글 hwpx 또는 zip)", False),
              (b"\xd0\xcf\x11\xe0", "옛 오피스 형식(한글 hwp·워드 doc·엑셀 xls)", False))


def doc_kind(data, ext=""):
    """(형식 이름, AI가 파일째로 읽을 수 있는가, 설명). 판독 실패 원인을 사람이 알 수 있게 하는 용도."""
    data = data or b""
    size = f"{len(data) / 1048576:.1f}MB" if len(data) >= 1048576 else f"{max(1, len(data) // 1024)}KB"
    if not data:
        return "빈 파일", False, f".{ext} 0KB, 내용이 없는 파일"
    name, ok = next(((n, o) for h, n, o in _DOC_HEADS if data.startswith(h)), ("", None))
    if not name and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        name, ok = "WEBP 그림", True
    if not name and data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftyphevc"):
        name, ok = "HEIC 그림", True
    if not name:
        name, ok = "알 수 없는 형식", False
    note = f".{ext} {size}, 실제 형식 {name}"
    if not ok:
        note += " → AI가 열 수 없는 형식"
    elif len(data) > 20 * 1048576:
        note += " → 20MB를 넘어 한 번에 보내지 못할 수 있음"
    return name, bool(ok), note


def _detail_from(raw):
    text = str(raw or "")
    if "```" in text:
        text = text.split("```json")[-1].split("```")[0] if "```json" in text else text.split("```")[1]
    try:
        got = json.loads(text.strip())
    except ValueError:
        return None
    # 한 파일에 확약서·라벨·MSDS가 함께 있으면 종류마다 하나씩 목록으로 답한다
    return merge_details([clean_detail(x) for x in got]) if isinstance(got, list) else clean_detail(got)


def _parse_vision(v):
    """기존 엔진과 같은 방식으로 이미지 분석 결과를 읽는다. 못 읽으면 None."""
    r = v.get("result", "") if isinstance(v, dict) else ""
    if isinstance(r, dict):
        return r
    if not isinstance(r, str):
        return None
    try:
        out = json.loads(r.strip("```json\n").strip("```"))
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def _texts(parsed):
    t = parsed.get("texts") or []
    t = t if isinstance(t, list) else [t]
    return " ".join(str(x) for x in t)


def _image_paths(s3_data):
    """기존 엔진이 분석 대상으로 삼는 이미지 경로 (get_vision_for_viid와 같은 순서)."""
    out = []
    for img in s3_data.get("images") or []:
        if isinstance(img, dict) and img.get("cdnPath"):
            out.append(img["cdnPath"])
    if s3_data.get("main_image"):
        out.append(s3_data["main_image"])
    out += _sdp_paths(s3_data)
    return list(dict.fromkeys(out))


GHS_KO = {"flame": "불꽃", "flame_over_circle": "원 위의 불꽃", "exploding_bomb": "폭발 폭탄", "corrosion": "부식성",
          "gas_cylinder": "가스 용기", "skull": "해골", "skull_crossbones": "해골", "exclamation": "느낌표",
          "health_hazard": "건강 유해", "environment": "환경"}


def _image_labels(s3_data):
    """이미지 주소(끝부분·md5) → '대표 이미지 1', '상세 이미지 3' (결과표에 위치를 적을 때)."""
    out, rep, sdp = {}, [], _sdp_paths(s3_data or {})
    for img in (s3_data or {}).get("images") or []:
        if isinstance(img, dict) and img.get("cdnPath"):
            rep.append(img["cdnPath"])
    if (s3_data or {}).get("main_image"):
        rep.append(s3_data["main_image"])
    for kind, paths in (("대표·추가 이미지", list(dict.fromkeys(rep))), ("상세 이미지", sdp)):
        for i, p in enumerate(paths, 1):
            for k in (_tail(p), hashlib.md5(p.encode()).hexdigest()):
                out.setdefault(k, f"{kind} {i}번째")
    return out


IMG_SRC_RE = re.compile(r"<img[^>]+src=[\"']?([^\"' >]+)", re.I)


def _sdp_paths(s3_data):
    """상세 이미지 경로 전부: 블록마다 모든 IMAGE 항목 + 글(HTML) 블록 안의 <img>.
    기존 엔진은 블록마다 첫 번째 항목만 봐서, 한 블록에 이미지가 여러 장이거나 HTML 안에 있으면
    그 이미지(표시사항 이미지 등)를 분석하지도, 빠졌다고 알리지도 않았다 (결과표: 건강기능식품 표시사항 누락)."""
    out = []
    for c in s3_data.get("contents") or []:
        for d in (c or {}).get("contentDetails") or []:
            if not isinstance(d, dict):
                continue
            body = d.get("content")
            if str(d.get("detailType") or "").upper() == "IMAGE" and body:
                out.append(str(body))
            elif isinstance(body, str) and "<img" in body.lower():
                out += ["https:" + u if u.startswith("//") else u for u in IMG_SRC_RE.findall(body)]
    return list(dict.fromkeys(p for p in out if p.strip()))


def _sdp_texts(s3_data):
    """상세 내용 중 글(TEXT·HTML) 항목 전부 (블록의 두 번째 이후 항목 포함)."""
    out = []
    for c in (s3_data or {}).get("contents") or []:
        for d in (c or {}).get("contentDetails") or [] if isinstance(c, dict) else []:
            if isinstance(d, dict) and str(d.get("detailType") or "").upper() != "IMAGE" and d.get("content"):
                out.append(str(d["content"]))
    return out


def _vision_input(s3_data):
    """기존 엔진의 이미지 분석에 넘길 상품 자료: 첫 번째 항목만 보는 기존 엔진도 모든 상세 이미지를 보도록
    빠진 이미지를 이미지 블록으로 덧붙인 사본 (원본은 그대로)."""
    if not isinstance(s3_data, dict):
        return s3_data
    first = set()
    for c in s3_data.get("contents") or []:
        det = (c or {}).get("contentDetails") or [{}]
        if det and isinstance(det[0], dict) and det[0].get("detailType") == "IMAGE" and det[0].get("content"):
            first.add(det[0]["content"])
    extra = [p for p in _sdp_paths(s3_data) if p not in first]
    if not extra:
        return s3_data
    copy = dict(s3_data)
    copy["contents"] = list(s3_data.get("contents") or []) + [
        {"contentDetails": [{"detailType": "IMAGE", "content": p}]} for p in extra]
    return copy


def _tail(p):
    p = str(p or "")
    i = p.find("/image/")
    return p[i + 7:] if i >= 0 else p


def _max_percent(conc):
    """함량 문자열에서 상한(%)을 읽는다. 못 읽으면 None. '1 미만', '<1'은 1보다 작게 본다."""
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(conc or ""))]
    if not nums:
        return None
    hi = max(nums)
    if hi <= 1 and re.search(r"<|미만|이하|less", str(conc), re.I) and "이하" not in str(conc):
        return hi - 0.0001
    return hi


# 나프탈렌 함량: MSDS 말고도 셀러 서류·상세페이지·고시·상품명에 '나프탈렌 99%'처럼 적힌 것을 읽는다 (기준 25% 이상)
NAPH_WORD = r"(?:나프탈렌|나프탈린|naphthalene|91-20-3)"
_NAPH_PCT = r"(?<![\d.\-~])[<>≤≥]?\s*(?:\d+(?:\.\d+)?\s*[~\-–]\s*)?\d+(?:\.\d+)?\s*%\s*(?:이상|이하|미만|초과)?"
# 단어와 숫자 사이에는 괄호·CAS 번호·'함량' 같은 말만 허용한다 ('나프탈렌 무첨가 100% 천연'의 100%는 나프탈렌 함량이 아니다)
NAPH_AFTER_RE = re.compile(NAPH_WORD + r"[\s:：()\[\]\d\-,./|]{0,30}(?:함량|함유량|함유|순도|농도|성분)?[\s:：()\[\]|은는이가]{0,6}(" + _NAPH_PCT + ")", re.I)
NAPH_BEFORE_RE = re.compile("(" + _NAPH_PCT + r")\s*(?:의\s*)?" + NAPH_WORD, re.I)
NAPH_LIMIT = ("유독물질", 25.0, "이상")


def naphthalene_stated(sources):
    """sources: [(출처 이름, 글)] → [(출처, 함량 원문, 기준 이상인가 True/False)]. 함량이 적힌 곳만."""
    out = []
    for where, text in sources:
        text = str(text or "")
        for m in list(NAPH_AFTER_RE.finditer(text)) + list(NAPH_BEFORE_RE.finditer(text)):
            pct = _percent_of(m.group(1))
            if pct is not None and pct <= 100:
                out.append((where, re.sub(r"\s+", " ", m.group(1)).strip(), bool(chem.over_limit(pct, NAPH_LIMIT))))
    return out


def _percent_of(conc):
    """함량 원문 → 상한(%). 못 읽으면 None.
    '미만'·'<'는 그 숫자보다 작게, '이하'·'≤'는 그 숫자까지로 본다 ('25% 미만'은 기준 25% 이상에 걸리지 않고, '25% 이하'는 걸린다).
    범위('5~10%')는 큰 쪽, 'ppm'은 %로 바꾼다."""
    t = str(conc or "")
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", t)]
    if not nums:
        return None
    hi = max(nums)
    if re.search(r"ppm", t, re.I):
        hi /= 10000
    if re.search(r"미만|[<＜](?!\s*=)|less\s*than|under|below", t, re.I) and not re.search(r"이하|≤|≦|<\s*=", t):
        hi -= hi * 1e-6
    return hi


class Legacy:
    old_ai = True   # 기존 판정만 쓰는 AI 질문을 새로 부를지 (수정 222). __init__에서 정한다
    gate_cfg = None  # 문지기 설정 (수정 224). __init__에서 읽는다
    def __init__(self, engine_root, cache_dir, allow_api=True, vision_plus=True):
        root = os.path.abspath(engine_root)
        if not os.path.isdir(os.path.join(root, "engine")):
            raise SystemExit(f"{root} 안에 engine/ 폴더가 없음. engine 폴더의 상위 폴더를 지정하세요.")
        if root not in sys.path:
            sys.path.insert(0, root)
        self.allow_api = allow_api
        install_watchers()
        imp = importlib.import_module
        self.s3 = imp("engine.collect.s3_fetcher")
        self.classify = imp("engine.analyze.classify")
        self.vision = imp("engine.analyze.vision")
        self.docp = imp("engine.analyze.doc_parser")
        self.storage = imp("engine.judge.storage_compare")
        self.verdict = imp("engine.judge.verdict")
        self.de = imp("engine.judge.decision_engine")
        self.config = imp("engine.config")
        # AI 모델: rules/ai_model.json (수정 99). 기존 엔진 파일은 그대로 두고 실행 중에만 바꾼다
        from . import ai_model
        self.ai_lib = ai_model.ensure_genai() if allow_api else ""  # google-genai가 없으면 예전 SDK로 대신 보낸다 (수정 139)
        if self.ai_lib == "none":
            MON.record("LLM: " + ai_model.GENAI_HELP)
            print("[경고] " + ai_model.GENAI_HELP + ". 이미지·서류를 새로 읽지 못합니다.", file=sys.stderr)
        elif self.ai_lib == "old_sdk":
            print("[알림] google-genai가 없어 예전 SDK(vertexai)로 이미지·서류를 읽습니다. google-genai 설치를 권장합니다.", file=sys.stderr)
        self.ai_model = ai_model.apply(self.config, (self.classify, self.vision, self.docp, self.storage))
        try:
            self.rule_table = imp("engine.judge.rule_table")
        except Exception:
            self.rule_table = None
        # 이미지 분석 질문에 그림문자 종류 항목을 추가 (기존 엔진 파일은 고치지 않고, 실행 중에만 바꾼다)
        if isinstance(getattr(self.vision, "VISION_PROMPT", None), str):
            self.vision.VISION_PROMPT = add_image_questions(self.vision.VISION_PROMPT)
        # 이미지 분석 보강 (온도 0·JSON 답, 다시 시도, 긴 이미지 잘라 읽기, 같은·비슷한 이미지). --vision-classic 이면 기존 그대로
        self.vplus = None
        if allow_api and vision_plus:
            from .vision_plus import VisionPlus
            self.vplus = VisionPlus(self.vision, cache_dir).install()
        self.extra_dir = os.path.join(cache_dir, "image_extra")
        self.md_dir = os.path.join(cache_dir, "md_item")
        self.md_ask = self._md_ask_llm  # 테스트에서 바꿔 끼울 수 있다
        self.md_img_ask = self._md_img_ask_llm
        self.detail_dir = os.path.join(cache_dir, "doc_detail")
        self._s3_errors = {}  # {VIID: 실시간 조회가 실패한 까닭} (수정 141)
        self._family_notes = {}  # {VIID: 옵션 목록을 어디서 읽었는지, 못 읽었으면 왜인지} (수정 143)
        self.doc_paths = {}  # {VIID: {서류 번호: 저장소 경로}}. 단건 화면이 서류 원본을 달라고 할 때 쓴다
        self.tf_dir = os.path.join(cache_dir, "tf")
        self.word_dir = os.path.join(cache_dir, "words")
        self.lang_dir = os.path.join(cache_dir, "lang")
        self.storage_ai_dir = os.path.join(cache_dir, "storage_ai")
        self.kfi_dir = os.path.join(cache_dir, "kfi")   # 조회된 형식승인 번호를 저장해 두는 곳 (수정 224)
        self.d2_dir = os.path.join(cache_dir, "decision2")
        self.d2_cfg = d2.load()  # 판단 전용 AI 비교 모드 설정. 없으면 None (아무것도 하지 않음)
        self._forest_init(cache_dir)  # 신규 방식(숲 보기) 설정과 비용 장부 (수정 180)
        # 기존 판정만 쓰는 AI 질문(상품 파악, 보관 문장·품목 가리기, 의료기기 품목 물음 등)을 새로 부를지 (수정 222).
        # 신규 방식을 쓰면 부르지 않는다(저장된 답은 그대로 쓴다). 이미지·서류 읽기는 신규 방식도 쓰므로 그대로다. 되돌리기: ONBOARD_OLD_AI=on
        self.old_ai = not self.forest_cfg or os.environ.get("ONBOARD_OLD_AI", "").lower() == "on"
        self.scope_last = {}  # 마지막 상품의 보관 문장 구분 답 {문장: product|process|unclear} (비교 기록용)
        self.doc_ask = self._doc_ask_llm  # 테스트에서 바꿔 끼울 수 있다
        self._doc_fail_note = {}  # viid → 끝내 못 읽은 서류가 어떤 파일인지
        self._doc_why = {}  # 서류 경로 → 못 읽은 원인
        self.doc_retry_dir = os.path.join(cache_dir, "doc_retry")  # 기존 엔진이 못 읽어 이 도구가 다시 읽은 서류
        self.doc_fp_dir = os.path.join(cache_dir, "doc_fp")  # 서류 내용 지문: 같은 파일을 다른 상품에 내면 다시 읽지 않는다 (수정 206)
        self._doc_fp_wrap()
        self._s3_memo = {}
        self.timing = {}
        self.ucache = UnderstandCache(os.path.join(cache_dir, "understand"), allow_api)
        self.ucache.ask = self.old_ai
        self.classify.understand_product = self.ucache.wrap(self.classify.understand_product)
        for mod, name in ((self.classify, "_get_neo4j"), (self.de, "_get_driver")):
            if hasattr(mod, name):
                setattr(mod, name, no_graph_db)
        self.watched = install_watchers()  # 엔진이 패키지를 불러온 뒤 다시 시도

        # 규제물질 DB: 없으면 MSDS 파싱 결과의 '규제물질 없음'을 믿을 수 없다
        self.keco_ok = False
        try:
            self.keco_ok = bool(imp("engine.analyze.keco_lookup")._load_db())
        except Exception:
            pass
        self.grain_words = list(getattr(self.config, "GRAIN_KEYWORDS", []) or [])

        self.index = self.s3.build_viid_index() or {}
        self.doc_parse = self.docp.load_all_doc_parses() or {}
        self._docs_tried = set()
        cfg = getattr(self.config, "SMART_MATCH_CFG", None)
        self.smart_cfg = {}
        if cfg is not None and os.path.exists(str(cfg)):
            with open(cfg, encoding="utf-8") as f:
                self.smart_cfg = json.load(f)
        self.md_items = self.classify.load_medical_items()

    def auth_status(self):
        """기존 엔진의 클라우드 인증 확인 함수를 그대로 부른다. 확인할 수 없으면 None."""
        try:
            return importlib.import_module("engine.output.report").check_aws_auth()
        except Exception:
            return None

    def cost_summary(self):
        """기존 엔진이 호출마다 기록한 LLM 토큰과 비용. 기록 기능이 없으면 None."""
        try:
            from . import ai_model
            return ai_model.reprice(importlib.import_module("engine.collect.cost_tracker").summary(), self.ai_model)
        except Exception:
            return None

    def _load_s3(self, viid):
        """기존 서버와 같은 순서: 인덱스 → 상세 조회 → (허용되면) 실시간 조회."""
        if viid in self._s3_memo:  # 미리 읽기 단계에서 가져온 것을 다시 쓴다 (같은 조회를 두 번 하지 않음)
            return dict(self._s3_memo[viid])
        s3_data = dict(self.index.get(viid, {}))
        if not s3_data.get("notices"):
            detail = self.s3.get_viid_detail(viid)
            if detail:
                s3_data.update(detail)
        if not s3_data.get("notices") and self.allow_api:
            try:
                live = importlib.import_module("engine.collect.cas_api").fetch_product(viid)
                if live:
                    s3_data.update(live)
                    self._s3_errors.pop(viid, None)
                else:
                    self._s3_errors[viid] = "조회 결과 없음"
            except Exception as e:  # 실패를 삼키지 않고 까닭을 남겨 결과표에 보여 준다
                self._s3_errors[viid] = rh.why_ko(short_error(e))
        return s3_data

    def _side_ask(self, v, kind, prompt, need, crop=None):
        """예전에 분석해 둔 이미지에 빠진 항목만 짧은 질문으로 한 번 더 묻는다. 답(dict) 또는 None.

        결과는 이 도구의 캐시 폴더에 따로 저장하고 다시 묻지 않는다. 기존 엔진의 캐시 파일은 건드리지 않는다.
        """
        cdn = v.get("cdn_path") or v.get("cdn") or ""
        h = v.get("hash") or hashlib.md5(cdn.encode()).hexdigest()
        path = os.path.join(self.extra_dir, f"{h}_{kind}.json")
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
        ask, load = getattr(self.vision, "_analyze_image_with_prompt", None), getattr(self.vision, "_download_cdn_image", None)
        if not (self.allow_api and cdn and ask and load):
            return None
        try:
            data = load(cdn)
            data = crop(data) if crop and data else data
            raw = ask(data, prompt) if data else None
        except Exception:
            raw = None
        ans = _parse_vision({"result": raw or ""})
        if not ans or need not in ans:
            return None
        os.makedirs(self.extra_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dict(ans, cdn_path=cdn), f, ensure_ascii=False)
        return ans

    def banner_state(self, vision_data):
        """공식 보관방법 배너가 그대로인지 → ("ok" | "edited" | "hold" | "none", 이유). 문구가 글자로 다 확인되면 AI에게 묻지 않는다."""
        rows = [(v, x, _texts(x)) for v, x in ((v, _parse_vision(v)) for v in vision_data or []) if x]
        states = []
        for i, (v, x, body) in enumerate(rows):
            body = f"{body} {x.get('storage') or ''}"
            if not is_banner_text(body):
                continue
            miss = bn.missing(body)
            if miss:  # 배너가 두 이미지에 나뉘어 있을 수 있어 바로 앞뒤 이미지의 글자도 본다
                miss = bn.missing(" ".join([body] + [rows[j][2] for j in (i - 1, i + 1) if 0 <= j < len(rows)]))
            if not miss:
                return "ok", ""
            at = bn.where(x.get("texts") if isinstance(x.get("texts"), list) else [])
            states.append(bn.judge(self._side_ask(v, "banner", bn.prompt(), "banner", crop=lambda b: crop_band(b, at)), miss))
        return bn.combine(states)

    def option_family(self, viid, s3_data):
        """같은 상품의 전체 옵션 이름과 이 옵션의 이름 → (목록 또는 None, 이름). 상품 파일(items)이나 상품 자료의 'option_names'에서 찾는다."""
        # 어디서 무엇을 읽었는지, 못 읽었으면 왜인지 남긴다 (수정 143). 전에는 실패해도 아무 기록 없이 '목록 모름'이 됐다
        if isinstance(s3_data.get("option_names"), list) and s3_data["option_names"]:
            self.__dict__.setdefault("_family_notes", {})[viid] = lm.family_note("상품 자료", s3_data["option_names"])
            return lm.family_names(s3_data["option_names"]), str(s3_data.get("option_name") or "")
        src = "상품 파일"
        try:
            fname = (self.index.get(viid) or {}).get("file")
            if not fname:
                self.__dict__.setdefault("_family_notes", {})[viid] = lm.family_note(src, None, "색인에 이 상품 번호의 파일이 없음")
                return None, ""
            data = self.s3._fetch_product_json(fname)
            if not data:
                self.__dict__.setdefault("_family_notes", {})[viid] = lm.family_note(src, None, "파일을 받지 못했거나 비어 있음")
                return None, ""
            items = (data.get("oSellerProduct") or {}).get("items") or []
        except Exception as e:
            self.__dict__.setdefault("_family_notes", {})[viid] = lm.family_note(src, None, rh.why_ko(short_error(e)))
            return None, ""
        mine = next((it for it in items if isinstance(it, dict) and str(it.get("vendorItemId")) == str(viid)), None)
        self.__dict__.setdefault("_family_notes", {})[viid] = lm.family_note(src, items) + ("" if mine or not items else ". 이 상품 번호가 목록에 없음")
        return lm.family_names(items), (lm.family_names([mine]) or [""])[0] if mine else ""

    def label_match(self, env, viid, color):
        """제출한 라벨이 이 옵션·제품 라인의 것인지 → (True 맞지 않음 | False | None 확인 필요, 이유, 다른 라인 안내)."""
        names = label_names(env.get("details") or [])
        s3_data = env["s3"]
        first = lm.my_options(env["name"], s3_data.get("attrs"), "", color)
        family, item_name = self.option_family(viid, s3_data)
        options = lm.real_options(first or lm.my_options(env["name"], [], item_name, color), family)
        if not options:
            return False, "", ""
        if not names:
            return None, "라벨에서 제품명을 읽지 못해 이 옵션의 라벨인지 확인 못 함", ""
        base = str(s3_data.get("product_name") or "") or env["name"].split(",")[0]
        hit = lm.same_text(options, names, base)
        if hit:
            return False, f"라벨이 이 옵션과 맞음 (옵션 '{' / '.join(v for _, v in options)[:40]}', 라벨 '{hit[:40]}')", ""
        if not family:  # 옵션 목록을 모를 때: 설명용 속성만 옵션으로 잡혔고 라벨 제품명이 상품명에 그대로 들어 있으면 맞는 라벨 (수정 144)
            hit = lm.label_in_name(options, s3_data.get("attrs"), names, env["name"])
            if hit:
                return False, f"라벨 제품명이 상품명에 그대로 들어 있음 (라벨 '{hit[:40]}', 옵션으로 잡힌 속성 '{' / '.join(v for _, v in options)[:40]}'은 설명으로 봄)", ""
        q = lm.prompt(env["name"], options, family if family and len(family) > 1 else [], names)
        path = os.path.join(self.extra_dir, hashlib.md5(q.encode("utf-8")).hexdigest() + "_labelmatch.json")
        ans, err = None, ""
        try:
            with open(path, encoding="utf-8") as f:
                ans = json.load(f)
        except (OSError, ValueError):
            err = "AI 호출을 끄고 실행함"
            if self.allow_api:
                err = "AI 답이 깨져서 옴"
                try:
                    ans = _parse_vision({"result": self.md_ask(q) or ""})
                except Exception as e:
                    err = rh.why_ko(short_error(e))
                    MON.record(f"LLM(라벨 매칭): {type(e).__name__}")
                if isinstance(ans, dict) and str(ans.get("match") or "").strip().lower() in lm.MATCHES:
                    os.makedirs(self.extra_dir, exist_ok=True)
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(ans, f, ensure_ascii=False)
        st, why = lm.judge(ans, options, family, names)
        if st == "hold" and err and "확인하지 못함" in why:  # 왜 못 물었는지와 무엇을 견주려 했는지 함께 보여 준다
            why += f" (원인: {err}. 옵션 '{' / '.join(v for _, v in options)[:40]}', 라벨 '{names[0][:40]}')"
        if st == "hold" and (not family or len(family) < 2):  # 옵션 목록을 몰라서 보류한 것이면 왜 모르는지 함께 적는다 (수정 143)
            note = getattr(self, "_family_notes", {}).get(viid, "")
            why += f". {note}" if note else ""
        return {"ok": False, "reject": True, "hold": None}[st], why, lm.line_note(ans, family)

    def ghs_types_of(self, v, parsed):
        """이미지 한 장의 그림문자 종류. 확인하지 못하면 None.

        새로 분석한 이미지는 답 안에 들어 있다. 예전에 분석해 둔 이미지는 그림문자가 있다고 나온 장만 다시 묻는다.
        """
        if "ghs_types" in parsed:
            return clean_ghs_types(parsed["ghs_types"])
        if parsed.get("ghs") is not True and not (v.get("ghs_opencv") or {}).get("found"):
            return []
        ans = self._side_ask(v, "ghs", GHS_ONLY_PROMPT, "ghs_types")
        return clean_ghs_types(ans.get("ghs_types")) if ans else None

    def _md_ask_llm(self, prompt):
        """설정한 AI 모델에 글자 질문 한 번. 실패하면 예외."""
        from . import ai_model
        s = ai_model.load()
        if s["model"]:  # 설정한 모델은 예전 SDK의 고정 지역(us-central1)에 없을 수 있어 설정한 위치로 직접 묻는다
            from google import genai
            client = genai.Client(vertexai=True, project=getattr(self.config, "GCP_PROJECT", None), location=s["location"])
            return client.models.generate_content(model=s["model"], contents=prompt).text
        from vertexai.generative_models import GenerativeModel
        import vertexai
        vertexai.init(project=getattr(self.classify, "GCP_PROJECT", None) or getattr(self.config, "GCP_PROJECT"),
                      location="us-central1")
        model = GenerativeModel(getattr(self.classify, "GEMINI_MODEL", None) or getattr(self.config, "GEMINI_MODEL"))
        return model.generate_content(prompt).text

    def doc_key(self, path):
        """서류 저장에 쓸 경로. 내용이 같은 파일을 전에 읽었으면 그때의 경로를 돌려준다 (수정 206).

        처음 보는 경로면 파일을 받아 내용 지문을 내고 <캐시>/doc_fp/index.json 에 적는다 (AI 호출 없음).
        파일을 못 받거나 설정이 없으면 받은 경로를 그대로 돌려준다 (예전과 같은 동작)."""
        path, d = str(path or ""), getattr(self, "doc_fp_dir", None)
        if not path or not d or not getattr(self, "allow_api", False):
            return path
        with DOC_FP_LOCK:
            idx = getattr(self, "_doc_fp", None)
            if idx is None:
                try:
                    with open(os.path.join(d, "index.json"), encoding="utf-8") as f:
                        idx = json.load(f)
                except (OSError, ValueError):
                    idx = {}
                idx.setdefault("sha", {})
                idx.setdefault("path", {})
                self._doc_fp = idx
            sha = idx["path"].get(path)
            if sha:
                return idx["sha"].get(sha) or path
        try:
            data = self._doc_bytes(path)[0]
        except Exception:
            return path
        if not data:
            return path
        sha = hashlib.sha256(data).hexdigest()
        with DOC_FP_LOCK:
            first = idx["sha"].setdefault(sha, path)
            idx["path"][path] = sha
            if first != path:
                self.doc_fp_hits = getattr(self, "doc_fp_hits", 0) + 1
            try:
                os.makedirs(d, exist_ok=True)
                tmp = os.path.join(d, "index.json.tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(idx, f, ensure_ascii=False)
                os.replace(tmp, os.path.join(d, "index.json"))
            except OSError:
                pass
        return first

    def _doc_fp_wrap(self):
        """기존 엔진의 서류 한 건 읽기를 감싼다: 내용이 같은 파일을 전에 읽었으면 그 저장본을 쓴다. 엔진 파일과 엔진 저장본은 건드리지 않는다."""
        orig = getattr(self.docp, "_auto_parse_one", None)
        if orig is None or getattr(orig, "_fp", False):
            return

        def one(path, label):
            first = self.doc_key(path)
            if first == path:
                return orig(path, label)
            got = orig(first, label)
            return dict(got, path=path, label=label) if isinstance(got, dict) else got

        one._fp = True
        self.docp._auto_parse_one = one

    def _doc_bytes(self, path):
        """첨부 서류 파일을 기존 엔진과 같은 저장소에서 읽는다 → (내용, 파일 종류)."""
        key = f"{getattr(self.config, 'S3_PREFIX', '')}{path}"
        try:
            client = self.docp._get_s3_client()
            if not client:
                raise RuntimeError("서류 저장소에 연결하지 못함")
            data = client.get_object(Bucket=self.config.S3_BUCKET, Key=key)["Body"].read()
        except Exception:   # 인증이 만료됐을 수 있다: 연결을 새로 만들어 한 번만 다시 받는다 (수정 183)
            client = self._doc_client_fresh()
            if not client:
                raise RuntimeError("서류 저장소에 연결하지 못함 (인증 만료일 수 있음. 다시 인증한 뒤 실행)")
            data = client.get_object(Bucket=self.config.S3_BUCKET, Key=key)["Body"].read()
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        mime = (getattr(self.config, "MIME_MAP", None) or {}).get(ext, "application/pdf")
        for head, kind in ((b"\x89PNG", "image/png"), (b"\xff\xd8", "image/jpeg"), (b"%PDF-", "application/pdf")):
            if data.startswith(head):
                mime = kind
        return data, mime

    def _doc_client_fresh(self):
        """기존 엔진이 쥐고 있던 저장소 연결을 버리고 새로 만든다. 엔진이 '새로 만들기' 인자를 받으면 그것을 쓴다."""
        try:
            return self.docp._get_s3_client(force=True)
        except TypeError:
            if hasattr(self.docp, "_s3_client"):
                self.docp._s3_client = None
            return self.docp._get_s3_client()

    def _doc_ask_llm(self, data, mime, prompt):
        """기존 엔진이 서류를 읽을 때와 같은 모델에 파일과 질문을 한 번 보낸다. 실패하면 예외."""
        from google import genai
        from google.genai import types
        client = genai.Client(vertexai=True, project=getattr(self.docp, "GCP_PROJECT", None) or self.config.GCP_PROJECT,
                              location="global")
        resp = client.models.generate_content(
            model=getattr(self.docp, "GEMINI_MODEL", None) or self.config.GEMINI_MODEL,
            contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt),
                                                        types.Part.from_bytes(data=data, mime_type=mime)])],
            config=types.GenerateContentConfig(temperature=0, response_mime_type="application/json"))
        return resp.text

    def doc_file(self, viid, no):
        """단건 화면에 보여 줄 서류 원본 → (내용, 파일 종류, 파일 이름).

        이번 실행에서 판정한 상품의 서류만 내준다 (화면이 경로를 직접 넘기지 못하게 번호로만 받는다)."""
        path = (self.doc_paths.get(str(viid)) or {}).get(int(no))
        if not path:
            raise KeyError(f"서류 없음: {viid} {no}번 (이 상품을 다시 판정한 뒤 열어야 함)")
        data, mime = self._doc_bytes(path)
        return data, mime, path.replace("\\", "/").rsplit("/", 1)[-1]

    def parse_docs(self, viid, s3_data, tries=3, wait=(2, 6)):
        """첨부 서류를 파싱한다. 실패한 서류만 잠시 뒤 다시 읽는다 (이미지와 같은 방식).

        기존 엔진은 서류 일부만 파싱돼도 그 결과를 상품 단위로 저장하고, 다음 실행부터는 저장본만 쓴다.
        그래서 한 번 실패한 서류는 다시 읽지 않는다. 여기서는 저장본에 빠진 서류를 서류 단위로 다시 읽어
        이번 실행의 결과에만 채운다 (기존 엔진의 상품 단위 저장본은 건드리지 않는다).
        서류 항목 판독(doc_detail)도 못 읽은 것만 다시 묻는다."""
        viid = str(viid)
        want = _doc_path_list(s3_data)
        one = getattr(self.docp, "_auto_parse_one", None)
        for path, _label in want:  # 지난번 원인은 지운다 (로그인을 다시 했을 수 있다)
            self._doc_why.pop(path, None)
        for attempt in range(tries):
            if attempt:
                time.sleep(wait[min(attempt - 1, len(wait) - 1)])
            try:
                self.docp.ensure_doc_parsed(viid, s3_data, self.doc_parse)
            except Exception:
                pass
            cur = self.doc_parse.get(viid) or {}
            docs = [d for d in cur.get("docs") or [] if isinstance(d, dict)]
            # '읽기 실패'로 저장된 서류도 다시 읽는다 (전에는 저장본이 있다는 이유로 영영 다시 읽지 않았다)
            bad = {str(d["path"]): d for d in docs if d.get("path") and not _doc_ok(d)}
            docs = [d for d in docs if str(d.get("path") or "") not in bad]
            have = {str(d.get("path") or "") for d in docs}
            if one is not None:
                for path, label in want:
                    if path in have or rh.is_hopeless(self._doc_why.get(path, "")):
                        continue
                    try:
                        got = one(path, label) if attempt == 0 or path not in self._doc_why else None
                    except Exception:
                        got = None
                    if not _doc_ok(got):
                        got = self.read_doc(path, label)
                    if _doc_ok(got):
                        docs.append(got)
                        have.add(path)
                        self._doc_why.pop(path, None)
                docs += [d for p, d in bad.items() if p not in have]
                if docs and all(d.get("path") for d in docs):  # 서류 번호가 첨부 순서와 같게
                    order = {p: i for i, (p, _) in reversed(list(enumerate(want)))}
                    docs.sort(key=lambda d: order.get(str(d["path"]), len(order)))
                if docs:
                    self.doc_parse[viid] = dict(cur, viid=viid, docs=docs, count=len(docs))
            ok_parse = all(p in have for p, _ in want) if one is not None else bool(docs) or not want
            ok_detail = True
            for d in docs:
                if isinstance(d.get("parse"), dict) and not d["parse"].get("parse_error") \
                        and d.get("path") and self.doc_detail(d) is None:
                    ok_detail = False
            if ok_parse and ok_detail:
                return True
        # 끝내 못 읽은 서류가 어떤 파일인지 적어 둔다 (AI 호출 없음, 파일만 다시 받아 앞머리와 크기를 본다)
        notes = []
        for i, (path, _label) in enumerate(want, 1):
            if path in have and one is not None:
                continue
            if self._doc_why.get(path):
                notes.append(f"구비서류 {i}번({self._doc_why[path]})")
                continue
            try:
                data, _mime = self._doc_bytes(path)
                notes.append(f"구비서류 {i}번({doc_kind(data, path.rsplit('.', 1)[-1].lower() if '.' in path else '')[2]})")
            except Exception as e:
                notes.append(f"구비서류 {i}번(파일을 받지 못함: {short_error(e)})")
        self._doc_fail_note[viid] = "; ".join(notes[:4])
        return False

    def _saved_docs(self, viid, s3_data):
        """AI를 부르지 않는 실행: 상품 저장본에 빠진 서류를 서류별 저장본에서 찾아 채운다."""
        cur = self.doc_parse.get(viid) or {}
        docs = [d for d in cur.get("docs") or [] if isinstance(d, dict)]
        have = {str(d.get("path") or "") for d in docs if _doc_ok(d)}
        for path, _label in _doc_path_list(s3_data):
            if path in have:
                continue
            name = hashlib.md5(path.encode()).hexdigest() + ".json"
            for folder in (getattr(self.config, "PATH_CACHE_DIR", None), self.doc_retry_dir):
                try:
                    with open(os.path.join(str(folder), name), encoding="utf-8") as f:
                        got = json.load(f)
                except (OSError, ValueError):
                    continue
                if _doc_ok(got):
                    docs = [d for d in docs if str(d.get("path") or "") != path] + [got]
                    have.add(path)
                    break
        if docs:
            self.doc_parse[viid] = dict(cur, viid=viid, docs=docs, count=len(docs))

    def _doc_parts(self, data, mime):
        """서류 파일 → AI에 보낼 [(내용, 형식)]. PDF·아이폰 사진(HEIC)은 그대로, TIFF는 쪽마다 그림으로, zip은 안에 든 PDF·그림으로.
        GIF·BMP는 PNG로 바꾸고 너무 큰 그림은 줄인다. 보낼 수 없는 형식이면 []."""
        from . import vision_plus as vp
        at = -1 if data.startswith(b"PK") else data[:1024].find(b"%PDF-")
        if at >= 0:  # 앞에 군더더기 글자가 붙은 PDF도 있다
            return [(data[at:], "application/pdf")]
        if data.startswith(b"PK"):
            return [p for _, b in rh.inner_files(data) for p in self._doc_parts(b, "")]
        if doc_kind(data)[0] == "HEIC 그림":
            return [(data, "image/heic")]
        if data[:4] in (b"II*\x00", b"MM\x00*"):
            return vp.tiff_pages(data)
        new, real = vp.to_model_image(data, mime)
        return [vp.fit_size(new, real)] if vp.sniff_mime(new) in vp.MODEL_TYPES else []

    def _patient(self, call):
        """call()을 해 보고, 호출 한도 초과·일시 오류면 기다렸다 다시 한다 → (결과, 오류 글)."""
        waits = rh.WAITS + rh.LONG_WAITS[:1]
        for i in range(len(waits) + 1):
            try:
                return call(), ""
            except Exception as e:
                why = short_error(e)
                if i == len(waits) or not rh.is_transient(why):
                    return None, why
                time.sleep(waits[i])

    def read_doc(self, path, label):
        """기존 엔진이 못 읽은 서류를 다시 읽는다 → {"label", "path", "parse"}. 못 읽으면 None이고 원인을 _doc_why에 적는다.

        기존 엔진이 실패하는 경우: AI가 여러 장을 목록으로 답함, 답이 깨짐, 호출 한도 초과, GIF·TIFF 그림, 워드·엑셀·hwpx·zip 파일."""
        prompt = getattr(self.docp, "PROMPT_PDF", "")
        if not prompt or not self.allow_api:
            return None
        cache = os.path.join(self.doc_retry_dir, hashlib.md5(self.doc_key(path).encode()).hexdigest() + ".json")
        try:
            with open(cache, encoding="utf-8") as f:
                return dict(json.load(f), path=path, label=label)  # 내용이 같은 다른 경로의 저장본일 수 있다 (수정 206)
        except (OSError, ValueError):
            pass
        got, why = self._patient(lambda: self._doc_bytes(path))
        if not got:
            self._doc_why[path] = f"파일을 받지 못함: {rh.why_ko(why)}"
            return None
        data, mime = got
        text = rh.office_text(data) if data.startswith(b"PK") else ""
        files, parts = [] if text else self._doc_parts(data, mime), []
        if text:
            raw, why = self._patient(lambda: self.md_ask(prompt + "\n\n(파일 대신 서류에서 꺼낸 글자입니다)\n\n" + text[:20000]))
            ans = rh.load_json(raw)
            parts = [dict(ans, text=text[:15000])] if ans else []
        for b, m in files:
            ask = getattr(self.docp, "PROMPT_IMG", prompt) if m.startswith("image/") else prompt
            for _ in range(2):  # 답이 깨져서 오면 한 번 더
                raw, why = self._patient(lambda: self.doc_ask(b, m, ask))
                ans = rh.load_json(raw)
                if ans or why:
                    break
            if ans:
                parts.append(ans)
        if not parts:
            note = doc_kind(data, path.rsplit(".", 1)[-1].lower() if "." in path else "")[2]
            locked = data.startswith(b"%PDF-") and b"/Encrypt" in data
            self._doc_why[path] = note if not files and not text else "암호가 걸린 PDF" if locked else rh.why_ko(why or "답 형식 오류")
            return None
        out = {"label": label, "path": path, "parse": dict(rh.merge_docs(parts), parse_method="onboard_retry")}
        os.makedirs(self.doc_retry_dir, exist_ok=True)
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        return out

    def doc_detail(self, doc):
        """서류 한 건을 항목별(직인, 상품 번호, MSDS 15번·9번 등)로 다시 읽는다. 못 읽으면 None.

        기존 엔진은 서류를 요약문으로만 읽어 두므로 세부 기준을 볼 수 없다. 그래서 서류마다 질문을 한 번 더 한다.
        답은 이 도구의 캐시 폴더에 저장하고 다시 묻지 않는다. 기존 엔진의 캐시는 건드리지 않는다.
        """
        parse = doc.get("parse") if isinstance(doc, dict) else None
        if isinstance(parse, dict) and isinstance(parse.get("detail"), dict):
            return clean_detail(parse["detail"])
        path = str((doc or {}).get("path") or "")
        if not path:
            return None
        cache = os.path.join(self.detail_dir, hashlib.md5(self.doc_key(path).encode()).hexdigest() + ".json")
        old = None
        try:
            with open(cache, encoding="utf-8") as f:
                saved = json.load(f)
            old = clean_detail(saved)
            # 예전에 읽어 둔 답에는 '파일 안에 라벨이 함께 있는지'가 없다. 라벨이 아닌 서류인데 요약에 라벨 이야기가 있으면 한 번 다시 읽는다
            hint = json.dumps({k: v for k, v in (parse or {}).items() if k != "detail"}, ensure_ascii=False) if isinstance(parse, dict) else ""
            again = old and "has_label" not in saved and old.get("kind") != "label" and LABEL_HINT_RE.search(hint)
            # 파일째로 못 읽어 글자로만 읽어 둔 답(직인 확인 못 함)도 한 번은 파일로 다시 읽어 본다. 그때 호출 한도에 걸렸던 것일 수 있다
            again = again or (old and saved.get("_from_text") and not saved.get("_retried"))
            # 예전 답에는 라벨 아닌 서류의 원산지 칸(doc_origin)이 없다. 요약에 원산지·제조국 말이 있으면 한 번 다시 읽는다 (수정 171)
            again = again or (old and "doc_origin" not in saved and old.get("kind") != "label" and ORIGIN_HINT_RE.search(hint))
            if not (again and self.allow_api):
                return old
        except (OSError, ValueError):
            pass
        if not self.allow_api:
            return old
        try:
            found, err = [], ""
            for data, mime in self._doc_parts(*self._doc_bytes(path)):
                ans, err = self._ask_detail(data, mime)
                if not ans:
                    break
                found.append(ans)
            else:
                err = err or ("" if found else "AI가 열 수 없는 파일")
            ans = merge_details(found) if found and not err else None
        except Exception as e:
            ans, err = None, short_error(e)
        if not ans:
            # 파일째로 못 읽으면(너무 큰 파일, 모델이 못 여는 형식, 형식이 깨진 답) 이미 추출해 둔 서류 글자로 한 번 더 묻는다.
            # 글자로는 도장인지 서명인지·전체 페이지인지 알 수 없으므로 그 항목은 '모름'으로 둔다 → 해당 판단은 사람 확인
            ans = self._detail_from_text(doc)
            if ans:
                ans.update(seal="unclear", pages_complete="unknown", label_kind="unclear", _from_text=True, _retried=True)
                if rh.is_transient(err):  # 잠깐의 오류 때문이면 저장하지 않는다 (다음에 파일로 다시 읽게)
                    return ans
            elif old:
                return old  # 다시 읽기에 실패하면 예전 답을 그대로 쓴다
            else:
                MON.record(f"LLM(서류 항목): {err or '실패'}")
                return None
        if ans:
            os.makedirs(self.detail_dir, exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(dict(ans, path=path), f, ensure_ascii=False)
        return ans

    def _ask_detail(self, data, mime):
        """서류 항목을 묻는다 → (답, 오류 글). 번호가 수십~수백 개 적힌 확약서는 답이 길어 중간에 잘린다.
        그러면 번호를 뺀 나머지와 번호를 따로 물어 합친다."""
        raw, err = self._patient(lambda: self.doc_ask(data, mime, DOC_PROMPT))
        ans = _detail_from(raw)
        if ans or err:
            return ans, err
        raw, err = self._patient(lambda: self.doc_ask(data, mime, DOC_PROMPT + DOC_NO_IDS))
        ans = _detail_from(raw)
        if not ans:
            return None, err or "답 형식 오류"
        raw, err = self._patient(lambda: self.doc_ask(data, mime, DOC_IDS_PROMPT))
        if err:
            return None, err
        ids = list(dict.fromkeys(re.findall(r"\d{6,}", str(raw or ""))))  # 이 답은 잘려도 읽은 데까지 쓸 수 있다
        ans["ids"] = ids or ans["ids"]
        return ans, ""

    def _detail_from_text(self, doc):
        """서류 파싱 결과의 글자(요약·주요 내용 포함)만 보내 항목을 받는다. 못 받으면 None."""
        parse = (doc or {}).get("parse") or {}
        text = str(parse.get("text") or parse.get("raw_text") or parse.get("content") or "")
        if len(text) < 200:
            text = json.dumps({k: v for k, v in parse.items() if k not in ("detail",)}, ensure_ascii=False)
        if len(text) < 80:
            return None
        try:
            raw = self.md_ask(DOC_PROMPT + "\n\n(파일 대신 서류에서 추출한 글자입니다. 도장·서명·페이지 수처럼 글자로 알 수 없는 항목은 unclear/unknown으로 답하세요.)\n\n"
                              + text[:15000])
        except Exception:
            return None
        return _detail_from(raw)

    def tf_answer(self, name, text):
        """화약을 쓰는 제품인지 AI에게 묻는다 (상품당 한 번, 결과 저장). {"kind","quote"} 또는 None."""
        key = hashlib.md5(f"{name}\n{text[:AI_TEXT_MAX]}".encode("utf-8")).hexdigest()
        p = os.path.join(self.tf_dir, key + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
        if not self.allow_api or not getattr(self, "old_ai", True):  # 기존 판정만 쓰는 질문은 신규 방식을 쓸 때 새로 묻지 않는다 (수정 222)
            return None
        try:
            ans = _parse_vision({"result": self.md_ask(TF_PROMPT.format(name=name, text=text[:AI_TEXT_MAX])) or ""})
        except Exception as e:
            MON.record(f"LLM(꽃불류): {type(e).__name__}")
            return None
        if not ans or str(ans.get("kind")) not in TF_KINDS:
            return None
        ans = {"kind": str(ans["kind"]), "quote": str(ans.get("quote") or "")}
        os.makedirs(self.tf_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(ans, f, ensure_ascii=False)
        return ans

    def storage_ai(self, text, ptype=""):
        """실온과 냉장이 섞인 보관 문장을 AI가 보기 중 하나로 분류한다 → {"label","quote","verdict","why"} 또는 None(호출 못 함).
        보기 밖의 답, 원문에 없는 근거 구절은 'unclear'(사람 확인)로 바꾼다. 결과는 문장·보기 표가 같으면 다시 묻지 않는다."""
        text = str(text or "")[:600]
        labels = "\n".join(f"- {k}: {why}" for k, (why, _) in STORAGE_LABELS.items())
        key = hashlib.md5(f"{ptype}\n{text}\n{labels}".encode("utf-8")).hexdigest()
        p = os.path.join(self.storage_ai_dir, key + ".json")
        ans = None
        try:
            with open(p, encoding="utf-8") as f:
                ans = json.load(f)
        except (OSError, ValueError):
            pass
        if ans is None:
            if not self.allow_api or not getattr(self, "old_ai", True):
                return None
            try:
                raw = _parse_vision({"result": self.md_ask(STORAGE_AI_PROMPT.format(ptype=ptype or "-", text=text, labels=labels)) or ""})
            except Exception as e:
                MON.record(f"LLM(보관방법 분류): {type(e).__name__}")
                return None
            if not isinstance(raw, dict) or not raw.get("label"):
                MON.record("LLM(보관방법 분류): 답 형식 틀림")
                return None
            ans = {"label": str(raw.get("label")).strip(), "quote": str(raw.get("quote") or "")[:120]}
            os.makedirs(self.storage_ai_dir, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(ans, f, ensure_ascii=False)
        label, quote, why = ans["label"], ans["quote"], ""
        if label not in STORAGE_LABELS:
            label, why = "unclear", f"보기에 없는 답 '{ans['label'][:20]}'"
        elif label != "unclear" and not (quote.strip() and quote_in(quote, text)):
            label, why = "unclear", "근거 구절이 원문에 없음"
        return {"label": label, "quote": quote, "verdict": STORAGE_LABELS[label][1], "why": why or STORAGE_LABELS[label][0]}

    def scent_item_ai(self, name, word, text):
        """석고·종이방향제에 향료(오일)가 같이 들어 있거나 이미 향이 입혀져 있는지 AI에게 묻는다.
        {"label": included|scented|none|other|unclear, "quote"} 또는 None(못 물음). 같은 상품·글은 다시 묻지 않는다."""
        text = re.sub(r"\s+", " ", str(text or ""))[:AI_TEXT_MAX]
        p = os.path.join(self.storage_ai_dir, "scent_" + hashlib.md5(f"{name}\n{word}\n{text}\n{SCENT_AI_PROMPT}".encode("utf-8")).hexdigest() + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
        if not self.allow_api or not getattr(self, "old_ai", True):
            return None
        try:
            raw = _parse_vision({"result": self.md_ask(SCENT_AI_PROMPT.format(word=word, name=name, text=text or "-")) or ""})
        except Exception:
            return None
        if not isinstance(raw, dict) or raw.get("label") not in ("included", "scented", "none", "other", "unclear"):
            return None
        ans = {"label": raw["label"], "quote": str(raw.get("quote") or "")}
        # 근거 구절이 원문에 없는데 '향료 없음'이라고 하면 믿지 않는다
        if ans["label"] == "none" and ans["quote"] and ans["quote"].replace(" ", "") not in f"{name} {text}".replace(" ", ""):
            ans = {"label": "unclear", "quote": ""}
        os.makedirs(self.storage_ai_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(ans, f, ensure_ascii=False)
        return ans

    def item_pick_ai(self, name, ptype, cands, text):
        """후보 품목 중 이 상품이 무엇인지 AI에게 고르게 한다 → {"item": 후보|"해당 없음"|"모름", "quote"} 또는 None(못 물음)."""
        text = re.sub(r"\s+", " ", str(text or ""))[:AI_TEXT_MAX]
        p = os.path.join(self.storage_ai_dir, "item_" + hashlib.md5(f"{name}\n{ptype}\n{cands}\n{text}\n{ITEM_PICK_PROMPT}".encode("utf-8")).hexdigest() + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
        if not self.allow_api or not getattr(self, "old_ai", True):
            return None
        try:
            raw = _parse_vision({"result": self.md_ask(ITEM_PICK_PROMPT.format(name=name, ptype=ptype or "-", cands=", ".join(cands), text=text or "-")) or ""})
        except Exception as e:
            MON.record(f"LLM(위험물 품목 고르기): {type(e).__name__}")
            return None
        if not isinstance(raw, dict) or not raw.get("item"):
            return None
        pick, quote = str(raw.get("item")).strip(), str(raw.get("quote") or "")
        flat = lambda x: re.sub(r"\s+", "", str(x))
        pick = next((c for c in cands if flat(c) == flat(pick)), pick)
        if pick not in cands and pick not in ("해당 없음", "모름"):
            pick = "모름"
        # 해당 없음(푸는 쪽)은 근거 구절이 원문에 있어야 믿는다
        if pick == "해당 없음" and not (quote.strip() and flat(quote) in flat(f"{name} {ptype} {text}")):
            pick = "모름"
        ans = {"item": pick, "quote": quote[:120]}
        os.makedirs(self.storage_ai_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(ans, f, ensure_ascii=False)
        return ans

    def item_match(self, u, name, text, ghs_types=None, fixed=False):
        """새 방식의 위험물 품목 판단 (수정 167) → (바로잡은 상품 이해, 메모). 바꿀 것이 없으면 (u, '')."""
        if not u or fixed or u.get("is_food") is True or match_mode() == "old":
            return u, ""
        item, ptype = u.get("dg_tg_match"), str(u.get("product_type") or "")
        if item and table_hits(item, with_item_only=True):
            return u, ""  # 품목표에 있는 품목명: 그대로
        cands = [(k, w) for k, w in table_hits(ptype) + table_hits(name)]
        cands = [c for i, c in enumerate(cands) if c[1] not in [x[1] for x in cands[:i]]]
        # 초 규칙이 이미 제외한 것(LED·전자 초, 홀더·워머·촛대 등)은 후보에서 뺀다
        if CANDLE_FAKE_RE.search(f"{ptype} {name}") or (CANDLE_KIT_NOT_RE if CANDLE_KIT_RE.search(ptype) else CANDLE_NOT_RE).search(ptype):
            cands = [c for c in cands if not CANDLE_TYPE_RE.search(c[1])]
        if item and not cands:
            ev = hazard_evidence(text, name, ghs_types)
            if ev:
                return u, f"AI가 적은 품목 '{item}'은 품목표에 없지만 {ev}가 있어 위험물 검수"
            return dict(u, dg_tg_match=None), f"AI가 적은 품목 '{item}'은 품목표에 없고 위험물 근거(위험물 표시·위험 그림문자·인화성 표기)도 없음 → 위험물 대상 아님"
        if not cands or all(k == "approve" for k, _ in cands):
            return u, ""  # 후보가 없거나 검수 없이 승인 품목뿐이면 결과가 같다 (AI를 부르지 않음)
        words = [w for _, w in cands]
        where = " / ".join(x for x in (f"상품 종류 '{ptype[:20]}'" if table_hits(ptype) else "", f"상품명" if table_hits(name) else "") if x)
        head = (f"AI 품목명 '{item}'(품목표에 없음)" if item else "AI 품목명은 비었지만") + f" {where}에 품목표 단어({', '.join(words[:4])})"
        view, _cut = ai_focus(f"{name} {ptype} {text}", words)  # 읽은 글자 전체 (수정 170)
        ans = self.item_pick_ai(name, ptype, words, view)
        pick = (ans or {}).get("item")
        q = f" '{str((ans or {}).get('quote') or '')[:30]}'" if (ans or {}).get("quote") else ""
        if pick in words:
            kind = dict((w, k) for k, w in cands)[pick]
            return dict(u, dg_tg_match=pick, contains_hazardous=True if kind != "approve" else u.get("contains_hazardous")), f"{head} → AI가 후보 중 '{pick}'로 고름{q}"
        if pick == "해당 없음":
            return dict(u, dg_tg_match=None), f"{head} → AI 확인: 해당 없음{q} → 위험물 대상 아님"
        first = next(w for k, w in cands if k != "approve")
        why = "AI가 판단하지 못함" if ans else "AI로 확인하지 못함"
        return dict(u, dg_tg_match=first, contains_hazardous=True), f"{head} → {why}, '{first}'로 보고 검수"

    def single_item_ai(self, name, word, text):
        """'락스 세정제'처럼 승인 품목 단어와 DG 검수 품목 단어가 같이 있는 상품이 단일 품목인지 AI에게 묻는다.
        {"label": single|mixed|unclear, "quote"} 또는 None(못 물음). 같은 상품·글은 다시 묻지 않는다."""
        text = re.sub(r"\s+", " ", str(text or ""))[:AI_TEXT_MAX]
        p = os.path.join(self.storage_ai_dir, "single_" + hashlib.md5(f"{name}\n{word}\n{text}\n{SINGLE_AI_PROMPT}".encode("utf-8")).hexdigest() + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
        if not self.allow_api or not getattr(self, "old_ai", True):
            return None
        try:
            raw = _parse_vision({"result": self.md_ask(SINGLE_AI_PROMPT.format(word=word, name=name, text=text or "-")) or ""})
        except Exception:
            return None
        if not isinstance(raw, dict) or raw.get("label") not in ("single", "mixed", "unclear"):
            return None
        ans = {"label": raw["label"], "quote": str(raw.get("quote") or "")}
        # 근거 구절이 원문에 없는데 single이라고 하면 믿지 않는다
        if ans["label"] == "single" and ans["quote"] and ans["quote"].replace(" ", "") not in f"{name} {text}".replace(" ", ""):
            ans = {"label": "unclear", "quote": ""}
        os.makedirs(self.storage_ai_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(ans, f, ensure_ascii=False)
        return ans

    def storage_scope_ai(self, sentences, ptype=""):
        """냉장·냉동·저온 문장들 중 '원료·제조 관리 설명(process)'이라고 AI가 답한 문장 목록. 못 물으면 []. 같은 문장 묶음은 다시 묻지 않는다."""
        self.scope_last = {}
        if not sentences:
            return []
        lines = "\n".join(f"{i}. {t[:200]}" for i, t in enumerate(sentences, 1))
        p = os.path.join(self.storage_ai_dir, "scope_" + hashlib.md5(f"{ptype}\n{lines}\n{SCOPE_AI_PROMPT}".encode("utf-8")).hexdigest() + ".json")
        ans = None
        try:
            with open(p, encoding="utf-8") as f:
                ans = json.load(f)
        except (OSError, ValueError):
            pass
        if ans is None:
            if not self.allow_api or not getattr(self, "old_ai", True):
                return []
            try:
                raw = _parse_vision({"result": self.md_ask(SCOPE_AI_PROMPT.format(ptype=ptype or "-", lines=lines)) or ""})
            except Exception:
                return []
            if not isinstance(raw, dict) or not isinstance(raw.get("answers"), list):
                return []
            ans = {"answers": [{"n": a.get("n"), "label": str(a.get("label") or "")} for a in raw["answers"] if isinstance(a, dict)]}
            os.makedirs(self.storage_ai_dir, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(ans, f, ensure_ascii=False)
        out = []
        for a in ans.get("answers") or []:
            try:
                n = int(a.get("n"))
            except (TypeError, ValueError):
                continue
            if 1 <= n <= len(sentences) and a.get("label") in ("product", "process", "other", "unclear"):
                self.scope_last[sentences[n - 1]] = a["label"]
            if a.get("label") in ("process", "other") and 1 <= n <= len(sentences):
                out.append(sentences[n - 1])
        return out

    def lang_answer(self, name, text):
        """상세의 상품 설명·표시사항이 외국어로만 되어 있는지 AI에게 묻는다. {"kind","quote"} 또는 None.

        외국어 설명 문장이 여럿 보일 때만 부른다. foreign_label은 근거 문장이 원문에 있을 때만 인정한다."""
        text = str(text or "")[:AI_TEXT_MAX]  # 외국어 문장은 글 전체에서 이미 골라 온다 (수정 170: 읽은 글자 전체)
        p = os.path.join(self.lang_dir, hashlib.md5(f"{name}\n{text}".encode("utf-8")).hexdigest() + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
        if not self.allow_api or not getattr(self, "old_ai", True):
            return None
        try:
            ans = _parse_vision({"result": self.md_ask(LANG_PROMPT.format(name=name, text=text)) or ""})
        except Exception as e:
            MON.record(f"LLM(외국어 표시): {type(e).__name__}")
            return None
        kind = str((ans or {}).get("kind") or "")
        if kind not in LANG_KINDS:
            return None
        quote = str(ans.get("quote") or "")
        if kind == "foreign_label" and not (quote.strip() and foreign_quote_in(quote, text) and re.search(r"[A-Za-z\u3040-\u30ff\u4e00-\u9fff]", quote)):
            kind = "unclear"
        ans = {"kind": kind, "quote": quote[:80]}
        os.makedirs(self.lang_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(ans, f, ensure_ascii=False)
        return ans

    def word_answer(self, name, ptype, meaning, words, text):
        """단어로 걸린 것을 AI에게 문맥으로 다시 묻는다 (word_judge 참고). {단어: {"use","quote","cancel"}}. 못 물으면 {}.

        같은 상품·같은 단어는 한 번만 묻고 답을 저장한다. 걸린 단어가 있을 때만 부르므로 대부분의 상품은 호출이 없다."""
        _all_w = [w for w in dict.fromkeys(words) if w]
        words = _all_w[:wj.MAX_WORDS]
        if len(_all_w) > wj.MAX_WORDS:
            MON.record(f"단어 문맥 확인: 단어 {len(_all_w)}개 중 {wj.MAX_WORDS}개만 물음 ({meaning[:20]})")
        if not words:
            return {}
        prompt = wj.build_prompt(name, ptype, meaning, words, text)
        p = os.path.join(self.word_dir, hashlib.md5(prompt.encode("utf-8")).hexdigest() + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return wj.clean_answer(json.load(f), words, text)
        except (OSError, ValueError):
            pass
        if not self.allow_api or not getattr(self, "old_ai", True):
            return {}
        try:
            raw = _parse_vision({"result": self.md_ask(prompt) or ""})
        except Exception as e:
            MON.record(f"LLM(단어 문맥): {type(e).__name__}")
            return {}
        ans = wj.clean_answer(raw, words, text)
        if ans:
            os.makedirs(self.word_dir, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"words": {w: {"use": a["use"], "quote": a["quote"]} for w, a in ans.items()}}, f, ensure_ascii=False)
        return ans

    def md_label_kind(self, v, parsed):
        """의료기기 표시가 보이는 이미지가 실물 라벨 사진인지. real | design | text | none | unclear | None(못 물음)."""
        if parsed.get("md_label"):
            return str(parsed["md_label"]).lower()
        ans = self._side_ask(v, "mdlabel", MD_LABEL_ONLY_PROMPT, "md_label")
        return str(ans.get("md_label") or "unclear").lower() if ans else None

    def kfi_rows(self, approval_no):
        """소화기 형식승인 조회 (기존 엔진의 조회 함수). 조회하지 못하면 None."""
        if not (self.allow_api and approval_no):
            return None
        seen = self.__dict__.setdefault("_kfi_seen", {})   # 같은 번호는 한 번만 조회 (기존 판정과 신규 방식 자료가 같이 쓴다, 수정 217)
        if approval_no in seen:
            return seen[approval_no]
        # 한 번 조회된 번호는 파일에 저장해 두고 다시 묻지 않는다 (수정 224: 사이트가 느려도 이미 본 번호는 바로 쓴다)
        disk = os.path.join(getattr(self, "kfi_dir", "") or "", re.sub(r"[^0-9A-Za-z가-힣_-]", "_", str(approval_no)) + ".json") if getattr(self, "kfi_dir", "") else ""
        if disk and os.path.exists(disk):
            try:
                with open(disk, encoding="utf-8") as f:
                    seen[approval_no] = json.load(f) or None
                if seen[approval_no]:
                    return seen[approval_no]
            except (OSError, ValueError):
                pass
        if time.time() < self.__dict__.get("_kfi_rest", 0):
            self.__dict__.setdefault("_kfi_fail", {})[approval_no] = "방금 조회 사이트에 닿지 못해 잠시 다시 묻지 않음"
            return None
        rows, why = kfi_query(lambda: importlib.import_module("engine.analyze.kfi_checker"), approval_no, KFI_TIMEOUTS)
        if why:
            if "시도" in why and not why.startswith("ValueError"):
                self._kfi_rest = time.time() + KFI_REST
            MON.record(f"형식승인 조회: {why}")
            self.__dict__.setdefault("_kfi_fail", {})[approval_no] = why   # 조회 자체가 실패한 번호 (결과 없음과 구분, 수정 219)
            return None
        rows = [rows] if isinstance(rows, dict) else rows
        seen[approval_no] = [r for r in rows or [] if isinstance(r, dict)] or None
        if disk and seen[approval_no]:
            try:
                os.makedirs(os.path.dirname(disk), exist_ok=True)
                with open(disk, "w", encoding="utf-8") as f:
                    json.dump(seen[approval_no], f, ensure_ascii=False)
            except OSError:
                pass
        return seen[approval_no]

    def kfi_state(self, approval_no):
        """형식승인 조회 → ("found", 줄들) | ("none", 까닭) | ("error", 까닭). 사이트에 닿지 못한 것(error)과 조회했는데 없는 것(none)을 가른다."""
        if not approval_no:
            return "none", "번호 없음"
        if not self.allow_api:
            return "error", "조회 꺼짐"
        rows = self.kfi_rows(approval_no)
        if rows:
            return "found", rows
        why = (self.__dict__.get("_kfi_fail") or {}).get(approval_no)
        return ("error", why) if why else ("none", "조회 결과 없음")

    def ext_lines(self, name, text, details):
        """소화기 라벨 네 항목과 형식승인 조회 대조 줄 (가이드 46~47쪽). 소화기가 아니면 []. 기존 판정의 고압가스 갈래와 같은 대조다 (수정 217)."""
        if "소화기" not in str(name or ""):
            return []
        try:
            lab = ext_label(text, details)
            miss = [k for k, x in lab.items() if not x]
            out = ["소화기 라벨 항목: " + ", ".join(f"{k} '{str(v)[:30]}'" for k, v in lab.items() if v) + (" / 확인되지 않은 항목: " + ", ".join(miss) if miss else "")]
            if lab["형식승인번호"]:
                st, rows = self.kfi_state(lab["형식승인번호"]) if hasattr(self, "kfi_state") else (("found", self.kfi_rows(lab["형식승인번호"])) if self.kfi_rows(lab["형식승인번호"]) else ("none", ""))
                if st == "error":
                    out.append(f"형식승인 조회({lab['형식승인번호']}): 조회 실패 (조회 사이트에 닿지 못함: {rows}) → 등록 여부를 알 수 없음")
                elif st == "none":
                    out.append(f"형식승인 조회({lab['형식승인번호']}): 조회 결과 없음 (사이트는 응답했으나 이 번호가 없음)")
                else:
                    ok = any(same_name(lab["업체명"], r.get("업체명")) and (same_name(lab["소화기 유형"], r.get("형식")) or same_name(lab["소화기 유형"], r.get("종별"))) for r in rows)
                    out.append(f"형식승인 조회({lab['형식승인번호']}): 업체명·형식 " + ("일치" if ok else
                               f"불일치 (조회 {rows[0].get('업체명', '')}/{rows[0].get('형식', '') or rows[0].get('종별', '')}, 라벨 {lab['업체명']}/{lab['소화기 유형']})"))
            return out
        except Exception:
            return []

    def md_item_answer(self, name, text, hits):
        """의료기기 품목인지 AI에게 묻는다 (상품당 한 번, 결과는 저장). MEDICAL / OTHER / UNSURE / None(못 물음)."""
        key = hashlib.md5(f"{name}\n{text[:AI_TEXT_MAX]}\n{hits}".encode("utf-8")).hexdigest()
        p = os.path.join(self.md_dir, key + ".json")
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f).get("answer")
            except (OSError, ValueError):
                pass
        if not self.allow_api or not getattr(self, "old_ai", True):
            return None
        try:
            ans = parse_md_answer(self.md_ask(MD_ITEM_PROMPT.format(
                name=name, text=text[:AI_TEXT_MAX], items=", ".join(hits) or "(목록에서 못 찾음. 효능 문구만 있음)")))
        except Exception as e:
            MON.record(f"LLM(의료기기 품목): {type(e).__name__}")
            return None
        if ans:
            os.makedirs(self.md_dir, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"answer": ans, "hits": hits}, f, ensure_ascii=False)
        return ans

    def _first_image(self, s3_data):
        """상품이 보이는 사진 한 장의 경로: 대표 이미지 → 없으면 상세 이미지 첫 장."""
        paths = _image_paths(s3_data or {})
        return paths[0] if paths else ""

    def _md_img_ask_llm(self, cdn, prompt):
        """사진 한 장과 질문을 보낸다. 실패하면 예외."""
        load, ask = getattr(self.vision, "_download_cdn_image", None), getattr(self.vision, "_analyze_image_with_prompt", None)
        if not (load and ask):
            raise RuntimeError("이미지 질문 기능이 없음")
        data = load(cdn)
        if not data:
            raise RuntimeError("이미지를 받지 못함")
        raw = ask(data, prompt, "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
        if not raw:
            raise RuntimeError("이미지 질문에 답이 없음")
        return raw

    def md_item_confirm(self, name, text, hits, s3_data, blob=""):
        """품목표에 걸린 단어가 실제로 이 상품의 종류인지 사진으로 확인한다 (상품당 한 번, 결과는 저장).

        → ({단어: yes|no|unsure}, MEDICAL|OTHER|UNSURE|None, 근거). 물을 수 없으면(저장본 없음 + API 꺼짐) None,
        물었는데 실패하면 "fail"."""
        cdn = self._first_image(s3_data)
        key = hashlib.md5(f"{name}\n{hits}\n{cdn}".encode("utf-8")).hexdigest()
        p = os.path.join(self.md_dir, key + "_img.json")
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                return d["words"], d.get("device"), d.get("why", "")
            except (OSError, ValueError, KeyError):
                pass
        if not self.allow_api or not getattr(self, "old_ai", True):
            return None
        if not cdn:
            return "fail"
        hints = md_hit_hints(hits, blob)
        try:
            ans = parse_md_word_answer(self.md_img_ask(cdn, MD_WORD_PROMPT.format(
                name=name, text=text[:600], items=", ".join(hits), hints="; ".join(hints) or "없음")), hits)
        except Exception as e:
            MON.record(f"LLM(의료기기 품목 사진 확인): {short_error(e)}")
            return "fail"
        if not ans:
            MON.record("LLM(의료기기 품목 사진 확인): 답 형식 오류")
            return "fail"
        os.makedirs(self.md_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"words": ans[0], "device": ans[1], "why": ans[2], "hits": hits, "image": _tail(cdn)}, f, ensure_ascii=False)
        return ans

    def fill_spray(self, pairs):
        """분사 장치 답이 없는 이미지(예전 분석분)에 답을 채운다. 약한 근거로 고압가스에 잡힌 상품에만 부른다."""
        for v, x in pairs:
            if "spray_device" not in x:
                ans = self._side_ask(v, "spray", SPRAY_ONLY_PROMPT, "spray_device")
                if ans:
                    x.update({k: ans[k] for k in ("spray_device", "gas_marking", "spray_confidence") if k in ans})

    def fill_body(self, pairs):
        """용기 몸통 답이 없는 이미지(예전 분석분)에 답을 채운다. 용기를 확인해야 하는 상품의, 뿌리는 용기가 보일 수 있는 이미지에만 부른다."""
        for v, x in pairs:
            label = re.search(r"분리\s*배출|재질|캔\s*류|알루미늄|(?<![A-Za-z])(PET|HDPE|PP)(?![A-Za-z])", _texts(x))  # 용기가 안 보여도 표시사항이 있는 이미지
            if "container_body" in x or (_device(x) in ("none", "dropper") and x.get("aerosol_can") is not True and not label):
                continue
            ans = self._side_ask(v, "body", BODY_ONLY_PROMPT, "container_body")
            if ans:
                for k in ("container_body", "pump_proof", "container_mark", "container_why", "spray_device", "gas_marking", "spray_confidence"):
                    if k in ans and k not in x:
                        x[k] = ans[k]

    def _load_vision(self, paths):
        """저장된 이미지 분석을 주소로 찾는다 (옵션이 여러 개인 상품은 같은 이미지가 다른 상품 번호로 저장되어 있다)."""
        out = []
        for p in paths:
            try:
                f = self.config.VISION_CACHE / f"{self.vision._cdn_hash(p)}.json"
                v = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(v, dict):
                v.setdefault("cdn_path", v.get("cdn", ""))
                out.append(v)
        return out

    def read_images(self, viid, paths, workers=6):
        """아직 못 읽은 이미지와 저장된 답이 깨진 이미지를 동시에 읽어 저장한다. 이미 읽은 것은 건드리지 않는다."""
        from concurrent.futures import ThreadPoolExecutor

        def one(p):
            try:
                got = self._load_vision([p])
                if got and _parse_vision(got[0]) is None:  # 저장본이 깨져 있으면 기존 엔진은 다시 읽지 않는다
                    data = self.vision._download_cdn_image(p)
                    ans = self.vision._analyze_image(data, "image/jpeg") if data else None
                    if ans and ans.get("raw"):
                        self.vision._save_vision_cache(p, viid, ans["raw"])
                elif not got:
                    self.vision.analyze_and_cache(viid, [p])
            except Exception as e:
                if self.vplus:
                    self.vplus.reasons.setdefault(p, short_error(e))

        for again in (False, True):
            todo = [p for p in paths if not self._image_cached(p) or any(_parse_vision(v) is None for v in self._load_vision([p]))]
            if again:  # 호출 한도·일시 오류로 남은 것만 한 번 더 훑는다 (한도는 잠시 뒤 풀린다)
                todo = [p for p in todo if self.vplus and rh.is_transient(self.vplus.reasons.get(p, ""))]
            if not todo:
                return
            with ThreadPoolExecutor(max_workers=min(workers, len(todo))) as pool:
                list(pool.map(one, todo))

    def _image_cached(self, path):
        try:
            return (self.config.VISION_CACHE / f"{self.vision._cdn_hash(path)}.json").exists()
        except Exception:
            return False

    def prewarm(self, rows, workers=10, progress=None, image_workers=16, retries=2, wait=(2, 6)):
        """이미지 분석과 서류 파싱을 미리 병렬로 돌려 캐시에 채운다. 판정 결과와 비용은 그대로이고 기다리는 시간만 줄인다.

        이미지는 '상품 단위'가 아니라 '이미지 단위'로 나눠 동시에 읽는다. 기존 엔진은 한 상품의 이미지를 한 장씩
        차례로 읽으므로 이미지가 10장이면 10번을 기다린다. 여기서는 같은 분석 함수를 이미지 한 장씩 따로 부른다.
          - 같은 주소의 이미지는 한 번만 읽는다 (옵션이 여러 개인 상품을 동시에 돌려도 중복 호출이 없다)
          - 실패한 이미지만 잠시 뒤 다시 시도한다 (한도 초과로 거절된 경우)
        여기서 끝내 실패한 것은 뒤의 제품별 처리에서 '분석 안 됨'으로 잡힌다.
        """
        t = self.timing = {"자료 조회": 0.0, "이미지·서류 준비": 0.0, "이미지 신규": 0, "이미지 캐시": 0,
                           "이미지 재시도": 0, "이미지 실패": 0, "이미지 작업 합계": 0.0, "서류 작업 합계": 0.0}
        if not self.allow_api:
            return
        from concurrent.futures import ThreadPoolExecutor, as_completed
        viids = [str(r.get("viid") or "").strip() for r in rows]
        viids = [v for v in dict.fromkeys(viids) if v]

        # 1) 상품 자료
        t0 = time.time()

        def load(v):
            try:
                return v, self._load_s3(v)
            except Exception:
                return v, None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            loaded = dict(pool.map(load, viids))
        self._s3_memo.update({v: d for v, d in loaded.items() if d})
        t["자료 조회"] = time.time() - t0

        # 2) 이미지(장 단위)와 서류(상품 단위)를 함께 돌린다
        t0 = time.time()
        one_image = getattr(self.vision, "analyze_and_cache", None)
        todo = {}  # 이미지 주소 → 그 이미지를 처음 만난 상품
        for v, d in loaded.items():
            for path in (_image_paths(d) if d and one_image else []):
                todo.setdefault(path, v)
        fresh = [p for p in todo if not self._image_cached(p)]
        t["이미지 캐시"], t["이미지 신규"] = len(todo) - len(fresh), len(fresh)

        def image(path):
            t1 = time.time()
            try:
                ok = bool(one_image(todo[path], [path]))
            except Exception:
                ok = False
            return path, ok, time.time() - t1

        def docs(v):
            t1 = time.time()
            try:
                if loaded.get(v):
                    if not one_image:  # 장 단위 함수가 없는 엔진이면 예전처럼 상품 단위로 읽는다
                        self.vision.get_vision_for_viid(v, _vision_input(loaded[v]))
                    self.parse_docs(v, loaded[v], tries=retries + 1, wait=wait)
                    self._docs_tried.add(str(v))
            except Exception:
                pass
            return time.time() - t1

        total, done = len(fresh) + len(viids), 0
        with ThreadPoolExecutor(max_workers=workers) as doc_pool, ThreadPoolExecutor(max_workers=image_workers) as img_pool:
            doc_jobs = [doc_pool.submit(docs, v) for v in viids]
            pending = fresh
            for attempt in range(retries + 1):
                failed = []
                for job in as_completed([img_pool.submit(image, p) for p in pending]):
                    path, ok, took = job.result()
                    t["이미지 작업 합계"] += took
                    if not ok:
                        failed.append(path)
                    elif progress:
                        done += 1
                        if done % 50 == 0:
                            progress(done, total)
                pending = failed
                if not pending or attempt == retries:
                    break
                t["이미지 재시도"] += len(pending)
                time.sleep(wait[min(attempt, len(wait) - 1)])
            t["이미지 실패"] = len(pending)
            for job in as_completed(doc_jobs):
                t["서류 작업 합계"] += job.result()
                done += 1
                if progress and (done % 50 == 0 or done == total - len(pending)):
                    progress(done, total)
        t["이미지·서류 준비"] = time.time() - t0

    # ---- 제품 한 건 ----
    def product(self, row: dict, facts_spec: dict) -> dict:
        viid = str(row.get("viid") or row.get("Vendor Item Id") or "").strip()
        out = {"id": viid, "sources": {"facts": "OK", "text": "OK"}, "facts": {}, "text": {},
               "unknown": {}, "failed_sources": {}, "legacy": {}}
        with MON.watch() as fails:
            try:
                env = self._collect(row, viid, out, fails)
                self._facts(env, out, facts_spec)
                if env.get("product_type"):
                    out["legacy"].setdefault("product_type", env["product_type"])
                if self.d2_cfg and air.d2_compare_on():  # 판단 전용 AI 비교 기록. 판정에는 쓰지 않고, 실패해도 영향 없음
                    try:
                        self.decision2_compare(env, out)
                    except Exception as e:
                        out["legacy"]["decision2_error"] = f"{type(e).__name__}: {e}"
                if air.mode() != "off":  # AI 전체 점검(놓친 것 찾기). 기록만 하고 판정은 바꾸지 않는다 (수정 173)
                    try:
                        self.ai_review_record(env, out)
                    except Exception as e:
                        out["legacy"]["ai_review_error"] = f"{type(e).__name__}: {e}"
                try:  # 근거 문구의 위치 찾기. 실패해도 판정에는 영향 없음
                    out["evidence"] = explain.collect(env, out)
                    out["image_view"] = image_view_rows(env, getattr(self.config, "CDN_BASE", "") or "")
                except Exception as e:
                    out["legacy"]["evidence_error"] = f"{type(e).__name__}: {e}"
                if self.forest_cfg:  # 신규 방식(숲 보기). 기록만 하고 판정은 바꾸지 않는다 (수정 180)
                    try:
                        self.forest_run(out)
                    except Exception as e:
                        out["legacy"]["forest"] = {"error": f"{type(e).__name__}: {e}"}
                    try:  # 컴퓨터 OCR·클라우드 글자 읽기 비교 (기록만, 수정 224). 실패해도 판정에는 영향 없음
                        self.ocr_record(env, out)
                    except Exception as e:
                        (out["legacy"].get("forest") or {}).setdefault("notes", []).append(f"글자 읽기 비교를 하지 못함: {type(e).__name__}")
            except Exception as e:
                why = f"처리 중 오류: {type(e).__name__}: {e}"
                out["failed_sources"]["all"] = why
                out["facts"] = {}
                out["unknown"] = {k: why for k in _all_fact_keys(facts_spec)}
        return out

    def ai_review_ask(self, name, ptype, text, out=None):
        """AI 전체 점검 질문 한 번 → 검사한 답 {칸: (값, 근거)} 또는 None(못 물음). 같은 글은 다시 묻지 않는다."""
        text = str(text or "")[:AI_TEXT_MAX]
        items = air.item_list(load_dgtg())
        prompt = air.PROMPT.format(name=name or "", ptype=ptype or "-", text=text or "-", items=", ".join(items))
        p = os.path.join(self.storage_ai_dir, "review_" + hashlib.md5(prompt.encode("utf-8")).hexdigest() + ".json")
        raw = None
        try:
            with open(p, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            pass
        if raw is None:
            if not self.allow_api or not getattr(self, "old_ai", True):
                return None
            try:
                raw = _parse_vision({"result": self.md_ask(prompt) or ""})
            except Exception as e:
                MON.record(f"LLM(AI 전체 점검): {type(e).__name__}")
                if out is not None:
                    out.setdefault("legacy", {})["ai_review_error"] = f"AI에게 묻지 못함: {type(e).__name__}"
                return None
            if not isinstance(raw, dict):
                if out is not None:
                    out.setdefault("legacy", {})["ai_review_error"] = "AI 답 형식이 다름"
                return None
            os.makedirs(self.storage_ai_dir, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False)
        return air.clean(raw, items, f"{name} {text}")

    def ai_review_record(self, env, out):
        """AI 전체 점검: 읽은 글자 전체로 모든 검수유형을 한 번에 묻고, 규칙이 놓친 것을 기록한다.
        적용 모드에서 상품 파악 때 이미 물었으면 그 답을 쓴다 (다시 묻지 않음)."""
        ans = env.get("ai_review_ans")
        if ans is None:
            text = air.build_text(env.get("notices", ""), env.get("vision_text", ""), env.get("sdp_text", ""), env.get("doc_text", ""))
            ans = self.ai_review_ask(env.get("name", ""), env.get("product_type", ""), text, out)
        if not ans:
            return
        items = None
        missed, other = air.compare(ans, out.get("facts") or {}, out.get("unknown") or {}, out.get("legacy", {}).get("ai_review_d2"))
        leg = out.setdefault("legacy", {})
        leg["ai_review"] = {k: {"answer": v, "quote": q} for k, (v, q) in ans.items()}
        if missed:
            leg["ai_missed"] = missed
        if other:
            leg["ai_differs"] = other

    # ---- 신규 방식: 숲 보기 (수정 180). 기존 판정은 그대로 두고 옆에서 따로 판정해 기록만 한다 ----
    def _forest_init(self, cache_dir):
        self.forest_cfg = fr.load()
        self.forest_dir = os.path.join(cache_dir, "forest")
        self.forest_wh = os.path.join(self.forest_dir, "warehouse.json")
        self.book = None
        if not self.forest_cfg:
            return
        from . import ai_model
        self.forest_crit = fr.criteria()
        self.gate_cfg = gate.load()                      # 문지기와 글자 읽기 비교 설정 (수정 224)
        self.ocr_dir = os.path.join(cache_dir, "ocr")
        prices = dict(ai_model.load()["prices"], **self.forest_cfg["prices"])
        self.book = cb.Book(prices, self.forest_cfg["krw"], os.path.join(self.forest_dir, "cost.json"))
        if self.d2_cfg:
            self.forest_cfg["stages"]["sure"]["model"] = self.d2_cfg["model"]
        for k in ("find", "judge", "relook"):  # 모델 칸을 비워 두면 실제로 부르는 모델 이름으로 채운다 (비용 단가를 그 이름으로 찾는다)
            self.forest_cfg["stages"][k]["model"] = self._forest_model(k)[0]
        cb.current.update(book=self.book, read=self.read_cost)
        self.forest_gen = self._forest_gen      # 테스트에서 바꿔 끼울 수 있다
        self.forest_embed = self._forest_embed
        self.forest_post = d2.post

    def read_cost(self):
        """기존 도구가 이번 실행에서 기록한 AI 비용 → 장부에 넣을 모양. 기록이 없으면 None."""
        rows = USE.snapshot()
        if rows:  # 길목에서 직접 센 것이 있으면 그것을 쓴다: 이미지 읽기 / 서류 읽기 / 기존 도구의 글자 질문 (수정 201)
            key = {"img": "read_img", "doc": "read_doc", "text": "legacy_text"}
            return [{"key": key[r["kind"]], "model": r["model"], "calls": r["calls"], "in": r["in"], "out": r["out"]} for r in rows]
        c = self.cost_summary()
        if not c:
            return None
        return {"calls": c.get("total_calls") or 0, "in": c.get("total_tokens_in") or 0, "out": c.get("total_tokens_out") or 0,
                "usd": c.get("total_cost") or 0, "model": c.get("model") or self.ai_model}

    def forest_cost(self):
        """신규 방식 비용 요약 (cost_book.Book.summary). 꺼져 있으면 None."""
        return self.book.summary(self.read_cost()) if self.book else None

    def _forest_model(self, stage):
        from . import ai_model
        st, s = self.forest_cfg["stages"][stage], ai_model.load()
        if stage == "find":
            return st.get("model") or "gemini-embedding-001", st.get("location") or "us-central1"
        return (st.get("model") or s["model"] or self.ai_model or getattr(self.config, "GEMINI_MODEL", ""),
                st.get("location") or s["location"] or "global")

    def _forest_cached(self, kind, key):
        p = os.path.join(self.forest_dir, kind, key + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return p, json.load(f)
        except (OSError, ValueError):
            return p, None

    @staticmethod
    def _forest_keep(p, data):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def _forest_gen(self, stage, prompt, files=(), model=None):
        """글(과 파일)을 AI에 한 번 묻는다 → (답, 들어간 토큰, 나온 토큰, 어림 여부, 새로 불렀는지). 같은 질문은 저장해 둔 답을 쓴다."""
        model, loc = (model, self._forest_model(stage)[1]) if model else self._forest_model(stage)
        # 오늘 날짜는 저장 키에서 뺀다: 날이 바뀌었다고 같은 상품을 다시 묻지 않게 (수정 194)
        h = hashlib.md5((model + "\n" + re.sub(re.escape(fr.TODAY_MARK) + r" \d{4}-\d{2}-\d{2}", fr.TODAY_MARK, prompt)).encode("utf-8"))
        for data, mime in files:
            h.update(hashlib.md5(data).digest())
        p, hit = self._forest_cached("ans", f"{stage}_{h.hexdigest()}")
        if isinstance(hit, dict) and hit.get("text"):
            return hit["text"], 0, 0, False, False
        if not self.allow_api:
            raise RuntimeError("저장된 답 없음 (API 꺼짐)")
        try:
            from google import genai
            from google.genai import types
        except ImportError:
            from . import ai_model
            raise RuntimeError(ai_model.GENAI_HELP)
        parts = [types.Part.from_text(text=prompt)] + [types.Part.from_bytes(data=d, mime_type=m) for d, m in files]

        def call():  # 연결을 매번 새로 만든다: 끊긴 연결을 다시 쓰지 않게
            client = genai.Client(vertexai=True, project=getattr(self.config, "GCP_PROJECT", None), location=loc)
            with USE.off():  # 신규 방식의 호출은 장부에 따로 적는다
                return client.models.generate_content(model=model, contents=[types.Content(role="user", parts=parts)],
                                                      config=types.GenerateContentConfig(temperature=0, response_mime_type="application/json"))
        resp = net_retry(call)
        text = resp.text or ""
        um = getattr(resp, "usage_metadata", None)
        tin = getattr(um, "prompt_token_count", 0) or 0
        tout = (getattr(um, "candidates_token_count", 0) or 0) + (getattr(um, "thoughts_token_count", 0) or 0)
        approx = not tin
        if approx:
            tin, tout = cb.approx_tokens(prompt), cb.approx_tokens(text)
        if text.strip():
            self._forest_keep(p, {"text": text, "in": tin, "out": tout, "model": model})
        return text, tin, tout, approx, True

    def _forest_embed(self, text):
        """글 → (벡터, 토큰, 어림 여부, 새로 불렀는지)."""
        model, loc = self._forest_model("find")
        p, hit = self._forest_cached("emb", hashlib.md5((model + "\n" + text).encode("utf-8")).hexdigest())
        if isinstance(hit, dict) and hit.get("vec"):
            return hit["vec"], 0, False, False
        if not self.allow_api:
            raise RuntimeError("저장된 벡터 없음 (API 꺼짐)")
        from google import genai
        client = genai.Client(vertexai=True, project=getattr(self.config, "GCP_PROJECT", None), location=loc)
        resp = client.models.embed_content(model=model, contents=text)
        emb = resp.embeddings[0]
        vec = [round(float(x), 5) for x in emb.values]
        tok = getattr(getattr(emb, "statistics", None), "token_count", None)
        approx = not tok
        tok = int(tok) if tok else cb.approx_tokens(text)
        self._forest_keep(p, {"vec": vec, "in": tok, "model": model})
        return vec, tok, approx, True

    def _forest_find(self, text, pid):
        if not wh.load(self.forest_wh):
            return {}, 0, False, False
        vec, tok, approx, fresh = self.forest_embed(text)
        st = self.forest_cfg["stages"]["find"]
        return ({"guide": wh.search(vec, "guide", st.get("top_guide", 5), path=self.forest_wh),
                 "case": wh.search(vec, "case", st.get("top_cases", 3), skip_id=pid, path=self.forest_wh)}, tok, approx, fresh)

    def _forest_sure(self, text, question):
        """판단 전용 AI에 '이 판정이 맞는가' → (예일 확률, 들어간 토큰, 나온 토큰, 어림 여부, 새로 불렀는지, 못 물은 까닭)."""
        cfg = self.d2_cfg
        qs = {"forest_ok": {"type": "noul", "instructions": question}}
        body = d2.body_of(cfg, text, qs)
        p, resp = self._forest_cached("sure", hashlib.md5(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest())
        fresh = resp is None
        if fresh:
            if not self.allow_api:
                return None, 0, 0, False, False, "저장된 답 없음 (API 꺼짐)"
            resp = net_retry(lambda: self.forest_post(cfg, body))
        got = d2.read_answers(resp, qs, cfg["yes_cut"]).get("forest_ok")
        if not got:
            return None, 0, 0, False, False, "응답 형식이 예상과 다름"
        u = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
        tin = next((int(u[k]) for k in ("input_tokens", "prompt_token_count", "promptTokenCount", "inputTokens") if u.get(k)), 0)
        tout = next((int(u[k]) for k in ("output_tokens", "candidates_token_count", "candidatesTokenCount", "outputTokens") if u.get(k)), 0)
        approx = not tin
        if approx:
            tin = cb.approx_tokens(text) + cb.approx_tokens(question)
        if fresh:
            self._forest_keep(p, {"answers": resp.get("answers"), "usage": resp.get("usage")})
        return got["p_yes"], tin, tout, approx, fresh, ""

    def _forest_relook(self, viid):
        def go(prompt, nos):
            files, size = [], 0
            for no in nos:
                path = (self.doc_paths.get(str(viid)) or {}).get(int(no))
                if not path:
                    continue
                try:
                    data, mime = self._doc_bytes(path)
                except Exception:
                    continue
                if size + len(data) > 15_000_000:  # 한 번에 보내는 파일은 15MB까지
                    break
                size += len(data)
                files.append((data, mime))
            return self.forest_gen("relook", prompt, files)
        return go

    def forest_run(self, out):
        """상품 하나를 신규 방식으로 판정해 out["legacy"]["forest"]에 적는다. 기존 판정에는 영향이 없다."""
        easy = str(self.forest_cfg["stages"]["judge"].get("easy_model") or "") if os.environ.get("ONBOARD_FOREST_EASY", "").lower() != "off" else ""
        res = fr.run(out, self.forest_cfg, self.forest_crit, lambda p: self.forest_gen("judge", p),
                     self._forest_sure if self.d2_cfg else None, self._forest_find, self._forest_relook(out.get("id")),
                     self.book, load_dgtg(), today=time.strftime("%Y-%m-%d"),
                     ask_easy=(lambda p: self.forest_gen("judge", p, model=easy)) if easy else None, gate_cfg=self.gate_cfg)
        self.book.items += 1
        res["cost_usd"] = round(cb.item_cost(res.get("cost")), 6)
        res["cost_text"] = self.book.fmt(res["cost_usd"])
        out["legacy"]["forest"] = res

    def ocr_record(self, env, out):
        """같은 이미지를 컴퓨터 OCR(과 클라우드 글자 읽기)도 읽게 해, AI가 읽은 글과 견준 숫자를 적는다 → out["legacy"]["forest"]["ocr"].
        판정에는 쓰지 않는다. 이미지를 OCR에 맡겼다면 무엇을 놓쳤을지 세는 것이다."""
        cfg = (self.gate_cfg or {}).get("ocr") or {}
        f = out["legacy"].get("forest")
        if cfg.get("mode") != "record" or not self.allow_api or not isinstance(f, dict):
            return
        load = getattr(self.vision, "_download_cdn_image", None)
        pairs = [(v, x) for v, x in env.get("vision_pairs") or [] if isinstance(v, dict) and isinstance(x, dict)]
        if not (load and pairs):
            return
        eng, why = ocr.local()
        n_cloud = self.__dict__.setdefault("_ocr_cloud_n", 0)
        if "_ocr_cloud_err" not in self.__dict__:   # 클라우드 글자 읽기를 부를 수 있는지는 실행마다 한 번만 본다 (안 되면 이미지를 받지도 않는다)
            try:
                importlib.import_module("google.auth")
                self._ocr_cloud_err = ""
            except Exception as e:
                self._ocr_cloud_err = f"인증 패키지를 불러오지 못함 ({type(e).__name__})"
        do_cloud = n_cloud < int(cfg.get("cloud_items") or 0) and not self._ocr_cloud_err
        if not eng and not do_cloud:   # 읽어 볼 길이 없으면 까닭만 적고 끝낸다
            f["ocr"] = {"engine": "", "why": why, "images": 0, "same": 0, "miss": 0, "reread": 0, "blind": 0, "secs": 0.0, "missed": [],
                        "cloud": {"images": 0, "miss": 0, "secs": 0.0, "error": self._ocr_cloud_err if n_cloud < int(cfg.get("cloud_items") or 0) else ""}}
            return
        rec = {"engine": eng.name if eng else "", "why": why, "images": 0, "same": 0, "miss": 0, "reread": 0, "blind": 0, "secs": 0.0,
               "missed": [], "cloud": {"images": 0, "miss": 0, "secs": 0.0, "error": ""}}
        for i, (v, x) in enumerate(pairs[:int(cfg.get("max_images") or 30)]):
            path = v.get("cdn_path") or v.get("cdn")
            t = x.get("texts") or []
            ai_text = "\n".join(str(s) for s in (t if isinstance(t, list) else [t])) + " " + " ".join(str(x.get(k) or "") for k in ("storage", "storage_method", "storage_instructions"))
            if not (path and ai_text.strip()):
                continue
            data = None
            if eng:
                key = os.path.join(self.ocr_dir, hashlib.md5(f"{path}|{eng.name}".encode("utf-8")).hexdigest() + ".json")
                got = None
                try:
                    with open(key, encoding="utf-8") as fh:
                        got = json.load(fh)
                except (OSError, ValueError):
                    data = load(path)
                    if data:
                        text, conf, secs = ocr.local_text(data, eng)
                        got = {"text": text or "", "conf": conf, "secs": secs}
                        os.makedirs(self.ocr_dir, exist_ok=True)
                        with open(key, "w", encoding="utf-8") as fh:
                            json.dump(got, fh, ensure_ascii=False)
                if got:
                    miss = ocr.missed(got["text"], ai_text)
                    again = ocr.quality(got["text"], got.get("conf")) != "ok" or ocr.important(got["text"])   # 켰다면 다시 읽혔을 이미지
                    rec["images"] += 1
                    rec["secs"] += float(got.get("secs") or 0)
                    rec["same" if not miss else "miss"] += 1
                    rec["reread"] += 1 if again else 0
                    if miss and not again:   # OCR이 놓쳤는데 다시 읽을 신호도 없었던 이미지 (진짜 위험)
                        rec["blind"] += 1
                        rec["missed"].append(f"이미지 {i + 1}번째: {', '.join(miss[:6])}")
            if do_cloud and i < int(cfg.get("cloud_images") or 0) and not rec["cloud"]["error"]:
                try:
                    data = data or load(path)
                    ctext, secs = ocr.cloud_text(data, getattr(self.config, "GCP_PROJECT", "") or "")
                    rec["cloud"]["images"] += 1
                    rec["cloud"]["secs"] += secs
                    rec["cloud"]["miss"] += 1 if ocr.missed(ctext, ai_text) else 0
                    if self.book is not None:
                        self.book.add("ocr", "cloud-vision", calls=1, item=f.get("cost"))
                except Exception as e:
                    rec["cloud"]["error"] = f"{type(e).__name__}: {str(e)[:80]}"
                    self._ocr_cloud_err = rec["cloud"]["error"]   # 한 번 안 되면 이번 실행에서는 다시 부르지 않는다
        if do_cloud and rec["cloud"]["images"]:
            self._ocr_cloud_n = n_cloud + 1
        rec["secs"], rec["cloud"]["secs"] = round(rec["secs"], 1), round(rec["cloud"]["secs"], 1)
        f["ocr"] = rec

    def decision2_compare(self, env, out):
        """판단 전용 AI에 같은 질문을 물어 지금 엔진의 답과 나란히 적는다 → out["legacy"]["decision2"]. 글자만 보낸다."""
        facts = out.get("facts") or {}
        sc = env.get("d2_scope") or {}
        sentences = list(sc.get("sentences") or [])
        ask_notmd = bool(env.get("said_not_md") or facts.get("gate_MD") is True)
        qs = d2.questions(ask_notmd, sentences)
        if air.mode() != "off":  # AI 전체 점검과 같은 6가지도 같은 호출로 묻는다 (수정 174)
            qs.update(d2.review_questions(air.item_list(load_dgtg())))
        text = d2.input_text(env.get("name", ""), "", env.get("notices", ""), f"{env.get('vision_text', '')} {env.get('sdp_text', '')}".strip())
        got, why = d2.ask(self.d2_cfg, text, qs, self.d2_dir, self.allow_api)
        if why:
            out["legacy"]["decision2_error"] = why
        ml = facts.get("gate_ML")
        unknown = out.get("unknown") or {}
        ours_review = {}
        for key, _, _ in air.TYPES:
            yes, unk = air.rule_state(key, facts, unknown)
            ours_review[key] = None if unk else yes
        rows = d2.compare(got, ml if isinstance(ml, bool) else None, bool(env.get("said_not_md")) if ask_notmd else None,
                          sentences, sc.get("ours") or {}, ours_review)
        rev = {k[len(d2.Q_REV):]: a.get("p_yes") for k, a in got.items() if k.startswith(d2.Q_REV) and a.get("p_yes") is not None}
        if rev:
            out["legacy"]["ai_review_d2"] = rev
        if rows:
            out["legacy"]["decision2"] = rows

    def _doc_cause(self, s3_data, docs):
        """못 읽은 서류와 원인 → ' — 원인: 구비서류 16번(AI가 열 수 없는 파일)'. 번호는 단건 화면의 구비서류 번호와 같다."""
        have = {str(d.get("path") or "") for d in docs if isinstance(d, dict)}
        no = {str(d.get("path")): i for i, d in enumerate(docs, 1) if isinstance(d, dict) and d.get("path")}
        lost = [p for p, _ in dict(_doc_path_list(s3_data)).items() if p not in have]
        no.update({p: len(docs) + i for i, p in enumerate(lost, 1)})
        out = [f"구비서류 {no[p]}번({self._doc_why[p]})" for p in no if p in self._doc_why]
        return (" — 원인: " + ", ".join(out[:3]) + (f" 외 {len(out) - 3}건" if len(out) > 3 else "")) if out else ""

    def _collect(self, row, viid, out, fails):
        failed = out["failed_sources"]

        # 1. 상품 데이터 (기존 run.py와 같은 순서)
        s3_data = self._load_s3(viid)
        if not s3_data:
            failed["product"] = "상품 데이터를 찾지 못함"
            if viid in self._s3_errors:
                failed["product"] = f"상품 실시간 조회 실패 ({self._s3_errors[viid][:80]})"
        elif "contents" not in s3_data and "notices" not in s3_data:
            failed["product"] = "상품 상세(고시, 이미지 목록, 첨부 서류)를 불러오지 못함" + (f" (실시간 조회 실패: {self._s3_errors[viid][:80]})" if viid in self._s3_errors else "")
        for k_row, k_s3 in (("s3_notices", "_notices_text"), ("s3_tags", "_tags_text"), ("s3_attrs", "_attrs_text")):
            if row.get(k_row):
                s3_data[k_s3] = row[k_row]
        if row.get("s3_cold"):
            s3_data["cold"] = True
        if row.get("display_cat"):
            s3_data["display_cat"] = row["display_cat"]
        name = row.get("kanban_name") or row.get("s3_name") or s3_data.get("product_name") or ""
        notices = row.get("s3_notices") or " ".join(
            f"{n.get('noticeCategoryDetailName', '')} {n.get('content', '')}"
            for n in s3_data.get("notices") or [] if isinstance(n, dict))
        tags = row.get("s3_tags") or " ".join(str(t) for t in s3_data.get("search_tags") or [])
        if not name and not notices:
            failed["understand"] = "상품명과 고시 정보가 모두 없음"

        # 2. 이미지
        paths = _image_paths(s3_data)
        if paths and hasattr(self.vision, "analyze_and_cache") and hasattr(self.vision, "_cdn_hash") and hasattr(self.config, "VISION_CACHE"):
            if self.allow_api:
                self.read_images(viid, paths)
            vision_data = self._load_vision(paths)
            if not self.allow_api:  # 주소로 못 찾은 것은 예전처럼 상품 번호로도 찾는다
                have = {_tail(v.get("cdn_path") or v.get("cdn")) for v in vision_data}
                vision_data += [v for v in self.vision.load_vision_for_viid(viid) or [] if isinstance(v, dict)
                                and _tail(v.get("cdn_path") or v.get("cdn")) in {_tail(p) for p in paths} - have]
        elif self.allow_api:
            vision_data = self.vision.get_vision_for_viid(viid, _vision_input(s3_data))
        else:
            vision_data = self.vision.load_vision_for_viid(viid)
        vision_data = [v for v in (vision_data or []) if isinstance(v, dict)]
        parsed = [_parse_vision(v) for v in vision_data]
        unread = sum(1 for x in parsed if x is None)
        hashes = {v.get("hash") for v in vision_data}
        tails = {_tail(v.get("cdn_path") or v.get("cdn")) for v in vision_data}
        missing = [p for p in paths
                   if hashlib.md5(p.encode()).hexdigest() not in hashes and _tail(p) not in tails]
        if "product" in failed and not vision_data:
            failed["vision"] = "상품 데이터가 없어 이미지 목록을 알 수 없음"
        elif missing or unread:
            failed["vision"] = f"이미지 {len(paths)}장 중 {len(missing)}장 분석 안 됨, {unread}장 결과 못 읽음"
        why_of = self.vplus.reasons if self.vplus else {}
        img_why = {p: (rh.why_ko(why_of[p]) if p in why_of else "" if self.allow_api else "저장된 분석 없음") for p in missing}
        if "vision" in failed and any(img_why.values()):
            failed["vision"] += " — 원인: " + rh.cause_text([w for w in img_why.values() if w])
        ghs_types, ghs_unknown, ghs_where = set(), False, []
        img_label = _image_labels(s3_data)
        for v, x in zip(vision_data, parsed):
            if x is not None:
                t = self.ghs_types_of(v, x)
                ghs_unknown |= t is None
                ghs_types |= set(t or [])
                if t:
                    # 어느 이미지에 어떤 그림문자가 있었는지 (결과표 메모용)
                    where = img_label.get(v.get("hash")) or img_label.get(_tail(v.get("cdn_path") or v.get("cdn"))) or "이미지"
                    ghs_where.append(f"{where}: " + ", ".join(GHS_KO.get(k, k) for k in t))
        if ghs_where:
            out.setdefault("legacy", {})["ghs_where"] = "그림문자 위치 — " + " / ".join(ghs_where[:4])
        ghs_types = None if ghs_unknown and "gas_cylinder" not in ghs_types else ghs_types
        vision_pairs = [(v, x) for v, x in zip(vision_data, parsed) if x is not None]
        parsed = [x for x in parsed if x is not None]
        vision_text = " ".join(_texts(x) for x in parsed)

        out["text"] = {"name": name, "notices": notices, "tags": tags, "vision": vision_text}

        # 3. 분류
        for k in (viid, str(s3_data.get("viid", "")), name):
            self.classify._understand_cache.pop(k, None)
        self.ucache.last_failed = ""
        mark = len(fails)
        combined = f"{name} {name} {notices} {tags}"
        for x in parsed:
            if x.get("product_summary"):
                combined += " " + str(x["product_summary"])
        _uc_before = set(self.classify._understand_cache)
        understanding = self.classify.understand_product(name, combined) or {}
        _u_orig_item = understanding.get("dg_tg_match")
        # 페인트는 수성·유성 표시로 품목을 정한다. 표시가 없으면 위험물 검수로 보낸다 (수정 142)
        _attrs = " ".join(f"{a.get('attributeName') or ''}: {a.get('attributeValue') or ''}" for a in s3_data.get("attrs") or [] if isinstance(a, dict))
        _paint, _paint_why = paint_item(name, understanding.get("dg_tg_match"), f"{_attrs} {s3_data.get('_attrs_text') or ''}", f"{notices} {vision_text}", understanding.get("product_type"))
        if _paint_why and understanding:
            understanding = dict(understanding, dg_tg_match=_paint, _paint_fix=f"페인트 품목 판단: '{_paint}' ({_paint_why})")
            if _paint != "수성페인트" and understanding.get("contains_hazardous") is False and not re.search(r"도구|용품|붓|롤러|세트\b", str(understanding.get("product_type") or "")):
                understanding["contains_hazardous"] = True  # 페인트 내용물이 있는 상품이다
            out.setdefault("legacy", {})["paint_note"] = understanding["_paint_fix"]
        _mk, _mk_why = marker_item(name, understanding.get("dg_tg_match"), f"{_attrs} {notices} {vision_text}", understanding.get("is_food")) if understanding else (None, "")
        if _mk_why:
            understanding = dict(understanding, dg_tg_match=_mk, contains_hazardous=True if _mk != "수성마커" else understanding.get("contains_hazardous"))
            out.setdefault("legacy", {})["marker_note"] = f"마카·마커 품목 판단: '{_mk}' ({_mk_why})"
        _cw = candle_item(understanding.get("dg_tg_match"), understanding.get("product_type"), name)[1] if understanding else ""
        if _cw:
            understanding = dict(understanding, dg_tg_match="양초", contains_hazardous=True)
            out.setdefault("legacy", {})["candle_note"] = f"{_cw}인데 위험물 품목명이 비어 있어 '양초'로 봄 → DG 검수"
        # 새 방식의 위험물 품목 판단 (수정 167). 페인트·마카·초 규칙으로 이미 정한 상품은 그대로 둔다
        understanding, _im_note = self.item_match(understanding, name, f"{notices} {vision_text} {' '.join(_sdp_texts(s3_data))}", ghs_types,
                                                  fixed=bool(_paint_why or _mk_why or _cw))
        if _im_note:
            out.setdefault("legacy", {})["item_note"] = _im_note
        # AI 전체 점검을 판정에 반영 (수정 175, 적용 모드). 위험물 품목명이 비었으면 AI가 근거와 함께 고른 품목으로
        _ar, _ar_applied = None, []
        if air.mode() == "apply" and understanding:
            _ar = self.ai_review_ask(name, understanding.get("product_type", ""),
                                     air.build_text(notices, vision_text, " ".join(_sdp_texts(s3_data))), out)
            _ari, _arq = (_ar or {}).get("dg_item", ("", ""))
            if _ari and _ari not in ("해당 없음", "모름") and not understanding.get("dg_tg_match") and "해당 없음" not in (_im_note or ""):
                understanding = dict(understanding, dg_tg_match=_ari, contains_hazardous=True)
                _ar_applied.append(f"위험물 품목 '{_ari}'" + (f" — 근거 \"{_arq[:50]}\"" if _arq else ""))
        self.ucache.forced = understanding
        # 기존 엔진의 분류는 상품 이해를 자기 캐시(_understand_cache)에서 먼저 꺼낸다. 위에서 AI를 부를 때 원래 답이 그 캐시에 들어가므로,
        # 바로잡은 상품 이해(페인트·마카·초)를 캐시에도 넣어야 분류까지 전달된다 (수정 166: 랩탑에서 확인한 원인)
        if understanding:
            for _k in (set(self.classify._understand_cache) - _uc_before) | {viid, str(s3_data.get("viid", "")), name}:
                if _k:
                    self.classify._understand_cache[_k] = understanding
        try:
            categories = self.classify.classify_product(name, s3_data, vision_data, self.smart_cfg, self.md_items)
        finally:
            self.ucache.forced = None
        # 그래도 분류에 바로잡은 품목이 빠졌으면(기존 엔진이 다른 길로 상품 이해를 읽은 경우) 분류를 직접 맞춘다
        _u_item = understanding.get("dg_tg_match") if understanding else None
        if _u_item and _u_item != _u_orig_item and not any(c[0] in ("DG/TG", "DG/TG_DROP", "_dg_approve") for c in categories):
            _dropped = [c for c in categories if c[0] == "_dg_no_hazard"]
            categories = [c for c in categories if c[0] != "_dg_no_hazard"] + [("DG/TG", f"dg_match:{_u_item}")]
            out.setdefault("legacy", {})["dg_fix_note"] = (f"바로잡은 품목 '{_u_item}'이 기존 엔진 분류에 빠져 있어 위험물 분류를 직접 넣음"
                                                          + (" ('위험물 없음' 분류는 지움)" if _dropped else ""))
        if _ar:  # 고압가스·냉장냉동·꽃불류·제재국가: AI가 근거와 함께 '대상'이면 그 유형으로 분류한다 (수정 175)
            for _k, _cat, _nm in air.APPLY_CATS:
                _v, _q = _ar.get(_k, ("", ""))
                if _v == "yes" and not any(c[0] == _cat for c in categories):
                    categories = list(categories) + [(_cat, f"ai_review:{_q[:40]}")]
                    _ar_applied.append(f"{_nm}" + (f" — 근거 \"{_q[:50]}\"" if _q else ""))
        if _ar_applied:
            out.setdefault("legacy", {})["ai_applied"] = ["AI 점검 반영 — 규칙이 놓친 " + x for x in _ar_applied]
        if self.ucache.last_failed:
            # 원인을 결과표에서 바로 보이게: 호출 오류가 기록됐으면 그 말을, 없으면 응답을 읽지 못한 것
            why = sorted({f for f in fails[mark:] if f.startswith("LLM")})
            if why:
                self.ucache.last_failed += " (" + ", ".join(why)[:160] + ")"
            elif self.ucache.last_failed == "상품 이해(LLM) 실패":
                self.ucache.last_failed += " (호출 오류 기록 없음: 답을 JSON으로 읽지 못했거나 AI 패키지를 불러오지 못함)"
            failed["understand"] = self.ucache.last_failed
        notes = out.setdefault("legacy", {}) if isinstance(out.get("legacy"), dict) else {}
        # 화장품 고시라서 위험물에서 빠졌어도 향 제품(방향제·디퓨저 등)은 위험물 검수 대상으로 되돌린다
        for i, c in enumerate(list(categories)):
            if c[0] == "_dg_exempt" and str(c[1]).startswith("화장품DG제외:"):
                item = str(c[1]).split("|", 1)[-1].split("→")[0].strip()
                if any(w in item for w in FRAGRANCE_ITEMS):
                    categories[i] = ("DG/TG", f"dg_match:{item}")
                    notes["cosmetic_fragrance"] = f"화장품 고시이지만 향 제품({item})이라 위험물 검수"
        # 상품 파악 AI가 위험물 품목을 고르지 못했어도 자동차 보수용 붓펜은 위험물 검수 (부록: 차량용 붓펜 4류 1석유류)
        hit = name_dg_item(name)
        if hit and not any(c[0] in ("DG/TG", "DG/TG_DROP", "_dg_approve") or str(c[0]).startswith("_dg_") for c in categories):
            categories.append(("DG/TG", f"dg_match:{hit[0]}"))
            notes["dg_name"] = f"상품명의 '{hit[1][:20]}' → 위험물 검수 품목 '{hit[0]}'"
        # 사용법·금지문·개봉 후 문구로만 붙은 냉장냉동 분류는 뺀다 (예: '냉동실에 넣으면 더 재미있게')
        cold_dropped = []
        for c in list(categories):
            if c[0] == "냉장냉동" and str(c[1]).startswith("vision_storage:"):
                why = storage_not_rule(str(c[1])[15:])
                if why:
                    categories.remove(c)
                    cold_dropped.append(f"{str(c[1])[15:]} ({why})")
        if cold_dropped:
            notes["storage_ignored"] = "보관방법으로 보지 않음: " + "; ".join(cold_dropped)
        # AI가 '효능 문구'라고 든 인용이 실제 상품 글자에 없으면 오인광고 근거로 쓰지 않는다
        plain = " ".join(_sdp_texts(s3_data))
        source_text = f"{name} {notices} {tags} {vision_text} {plain}"
        for c in list(categories):
            why = str(c[1])
            if c[0] == "_md_misleading" and why.startswith(("vision_오인광고:", "sdp_오인광고:")):
                quote = why.split(":", 1)[1]
                if quote.strip() and not quote_in(quote, source_text):
                    categories.remove(c)
                    notes["ml_quote"] = f"AI가 든 효능 문구가 상품 글자에 없어 제외: {quote[:30]}"
        # '찹쌀 약과', '쌀과자', '현미 누룽지'처럼 곡물이 원료인 가공식품은 쌀·잡곡이 아니다.
        # 기존 엔진은 상품명에 곡물 단어만 있으면 쌀·잡곡(냉장냉동 대상·도정일자 검사)으로 분류한다
        processed = grain_processed(f"{name} {s3_data.get('product_name') or ''}")
        if processed:
            drop = [c for c in categories if str(c[1]).startswith(("grain:", "grain_date"))]
            for c in drop:
                categories.remove(c)
            if drop:
                notes["grain_note"] = f"'{processed}' 가공식품 → 곡물 단어가 있어도 쌀·잡곡으로 보지 않음"
        # 공식 보관방법 배너는 상품 자체의 보관방법이 아니다 (업무 확인: 배너에만 있으면 반려). 배너 문구를 뺀 사본으로 보관방법을 찾는다
        storage_vision, has_banner = [], False
        for v in vision_data or []:
            x = _parse_vision(v)
            y, b = strip_banner(x) if x else (x, False)
            has_banner |= b
            storage_vision.append(dict(v, result=json.dumps(y, ensure_ascii=False)) if b else v)
        if has_banner and understanding.get("is_food") and not any(c[0] == "냉장냉동" for c in categories):
            categories.append(("냉장냉동", "storage_banner"))
        # 냉장·냉동·저온 문장이 상품 보관에 대한 말인지 AI가 먼저 가른다. 원료·제조 관리 설명은 보관방법 판단에서 뺀다
        _sc_parsed = [p for p in (_parse_vision(v) for v in storage_vision) if p]
        _sc_lines = [x for p in _sc_parsed for x in (p.get("texts") if isinstance(p.get("texts"), list) else [p.get("texts") or ""])]
        _sc_lines += [p.get(k) for p in _sc_parsed for k in ("storage", "storage_method", "storage_instructions") if isinstance(p.get(k), str)]
        _sc_lines += re.split(r"[\n。.]", re.sub(r"<[^>]+>|&nbsp;", "\n", plain))
        _sc_all = scope_candidates(_sc_lines, None)
        _sc_cands = _sc_all[:SCOPE_MAX]
        if len(_sc_all) > SCOPE_MAX:
            notes["storage_scope_cut"] = f"냉장·냉동 문장 {len(_sc_all)}개 중 {SCOPE_MAX}개만 AI로 확인함 (나머지는 보관방법 후보로 그대로 둠)"
        scope_drop = self.storage_scope_ai(_sc_cands, understanding.get("product_type", ""))
        legacy_scope = {"sentences": _sc_cands, "ours": dict(self.scope_last)}
        if scope_drop:
            storage_vision = [dict(v, result=json.dumps(scope_strip(x, scope_drop), ensure_ascii=False)) if x else v
                              for v, x in ((v, _parse_vision(v)) for v in storage_vision)]
            for d in scope_drop:
                plain = plain.replace(d, " ")
            for c in list(categories):
                if c[0] == "냉장냉동" and str(c[1]).startswith("vision_storage:") and len(str(c[1])) > 19 \
                        and any(str(c[1])[15:].strip() in d for d in scope_drop):
                    categories.remove(c)
            _sk = {"process": "원료·제조 관리 설명", "other": "보관 방법에 대한 말이 아님"}
            notes["storage_scope"] = ("보관방법으로 보지 않음 (AI 확인): " + "; ".join(
                f"'{d[:50]}' → {_sk.get(self.scope_last.get(d), '원료·제조 관리 설명')}" for d in scope_drop))[:300]
        # 고시 보관 항목·이미지 보관 문구에 온도(15℃ 이하)나 '찬 곳'이 있으면 냉장냉동 검수 대상으로 넣는다
        temp_texts = [str(n.get("content") or "") for n in s3_data.get("notices") or []
                      if isinstance(n, dict) and "보관" in str(n.get("noticeCategoryDetailName") or "")]
        temp_texts += [str(p.get("storage") or "") for p in (_parse_vision(v) for v in storage_vision) if p]
        temp_hit = next((w for w in (storage_temp_rule(x) for x in temp_texts) if w), "")
        if temp_hit:
            notes["storage_temp"] = temp_hit
            if not any(c[0] == "냉장냉동" for c in categories):
                categories.append(("냉장냉동", f"temp:{temp_hit[:30]}"))
        # 비식품: 이미지·라벨의 보관 문장을 가이드 기준(0~30℃, 냉장·냉동·냉소·냉암, 함께 적힌 경우, 저온보관)으로 본다.
        # 기존에는 '냉장·냉동' 글자가 있거나 AI가 차게 보관한다고 답해야만 검수에 들어갔다 (온도만 적힌 상품, 냉소·냉암소, 저온창고를 놓침)
        nf_storage, low_temp = None, ""
        _st_fields = [str(p.get(k) or "") for p in (_parse_vision(v) for v in storage_vision) if p
                      for k in ("storage", "storage_method", "storage_instructions") if isinstance(p.get(k), str) and p.get(k)]
        _st_lines = [str(x) for p in (_parse_vision(v) for v in storage_vision) if p
                     for x in (p.get("texts") if isinstance(p.get("texts"), list) else [p.get("texts") or ""])]
        _st_lines += [x for x in re.split(r"[\n。]", re.sub(r"<[^>]+>|&nbsp;", "\n", plain)) if x.strip()]
        if understanding.get("is_food") is False and not understanding.get("_pet_edible") \
                and not COLD_PACK_RE.search(f"{name} {understanding.get('product_type', '')}"):
            nf_storage = nonfood_storage(_st_lines, _st_fields)
            # 등록가능이어도 '냉장·냉동' 글자가 있는 문장이면 검수에 넣는다 ('개봉 후 냉장보관'이 보관방법 확인 못 함으로 보류되지 않게)
            if nf_storage and (nf_storage[0] in ("DROP", "CONDITIONAL") or NF_BAD_RE.search(nf_storage[1])) \
                    and not any(c[0] == "냉장냉동" for c in categories):
                categories.append(("냉장냉동", f"비식품보관:{nf_storage[1][:30]}"))
        elif understanding.get("is_food"):
            low_temp = next((m.group(0) for m in (LOW_TEMP_RE.search(x) for x in _st_fields + _st_lines) if m), "")
            if low_temp and not any(c[0] == "냉장냉동" for c in categories):
                categories.append(("냉장냉동", f"저온보관:{low_temp}"))
        # 비식품인데 냉장·냉동·저온 문장이 전부 AI 확인으로 '보관 방법이 아님'(냉장고에 붙이는 물건 등)이면 냉장냉동 대상에서 뺀다 (수정 162).
        # 예전에는 문장만 빠지고, 기존 엔진이 글자·AI 답으로 붙인 냉장냉동 분류는 남아 '보관방법을 확인하지 못함'으로 보류됐다
        if understanding.get("is_food") is False and not understanding.get("_pet_edible") and _sc_all and len(_sc_all) <= SCOPE_MAX \
                and set(_sc_all) <= set(scope_drop) and not temp_hit and not (nf_storage and nf_storage[0] in ("DROP", "CONDITIONAL")):
            _cf_old = [c for c in categories if c[0] == "냉장냉동"]
            if _cf_old:
                categories[:] = [c for c in categories if c[0] != "냉장냉동"]
                notes["storage_scope_clear"] = (f"비식품이고 냉장·냉동 문장 {len(_sc_all)}개가 모두 보관 방법이 아님(AI 확인) → 냉장냉동 대상 아님"
                                               f" [지운 분류: {', '.join(str(c[1])[:30] for c in _cf_old[:3])}]")
        # 먹는 반려동물용은 비식품이지만 보관방법은 확인해야 한다 → 냉장냉동 검수 대상으로 넣는다
        pet_edible = understanding.get("_pet_edible", "")
        if pet_edible and not any(c[0] == "냉장냉동" for c in categories):
            categories.append(("냉장냉동", "pet_edible"))
        cat_names = [c[0] for c in categories]

        # 4. 보관방법
        storage_comparison, doc_storage = None, False
        if "냉장냉동" in cat_names:
            mark = len(fails)
            src = self.storage.extract_storage_sources(viid, s3_data, storage_vision, self.doc_parse,
                                                       understanding.get("product_type", ""))
            if has_banner:  # 예전에 저장된 상세 보관방법 결과가 배너 글이면 그것도 뺀다
                for k in ("label", "sdp"):
                    t = str(((src or {}).get(k) or {}).get("text") or "")
                    if t and not storage_sentence(own_storage(t)) and any(_banner_line(x) for x in _banner_split(t)):
                        src[k] = None
            doc_storage = ((src or {}).get("doc") or {}).get("class") == "APPROVE"
            # 실온과 냉장이 섞인 문장은 '피해야 할 온도'·'냉장 금지' 규칙으로 버리지 않고 AI 분류에 넘긴다
            # (예: '고온다습한 곳을 피해 실온 보관 … 냉장(5℃ 이하) 보관하면 더 좋음'이 온도 회피 문장으로 버려져 보관방법 확인 불가)
            mixed_dropped, food_done = [], []
            _food = bool(understanding.get("is_food", True))
            for k, v in list((src or {}).items()):
                got = food_storage_line(v.get("text")) if _food and isinstance(v, dict) and k != "notice" else None
                if got and got[0] == "APPROVE":  # 다른 줄에 냉장·냉동 보관이 따로 있으면 그 줄을 따른다
                    _else = food_cold_elsewhere(_st_lines + _st_fields)
                    if _else:
                        got = food_storage_line(_else)
                        got = got if got and got[0] == "DROP" else ("DROP", storage_temp_rule(_else)) if storage_temp_rule(_else) else None
                        v = dict(v, text=_else) if got else v
                if got:
                    src[k] = dict(v, **{"class": got[0]})
                    food_done.append(str(v.get("text")))
                    notes["storage_food"] = f"식품 보관 문장 '{str(v.get('text'))[:40]}' → " + {"DROP": "등록불가", "APPROVE": "등록가능"}[got[0]] + f" ({got[1]})"
                    continue
                why = storage_not_rule((v or {}).get("text")) if isinstance(v, dict) else ""
                if why in ("피해야 할 온도 문구", "냉장·냉동 금지 문구") and storage_mixed(v.get("text")) and understanding.get("is_food", True):
                    mixed_dropped.append(str(v.get("text")))
                main = storage_before_open(v.get("text")) if why == "개봉 후·조리 후 문구" else ""
                if main:
                    # '실온보관 / 개봉후 냉장보관' → 개봉 전 보관방법(실온)으로 본다 (가이드: 개봉 후 냉장은 등록가능)
                    cls, _ = self.storage.classify_storage_text(main, understanding.get("product_type", ""))
                    src[k] = dict(v, **{"class": cls, "text": main})
                    notes["storage_after_open"] = f"'{str(v.get('text'))[:40]}' → 개봉 후 문구는 빼고 '{main[:20]}'로 판단"
                    continue
                if why:
                    src[k] = None
                    notes["storage_ignored"] = (notes.get("storage_ignored", "보관방법으로 보지 않음:") + f" {v.get('text')} ({why})")[:300]
            if not understanding.get("is_food", True) and COLD_PACK_RE.search(f"{name} {understanding.get('product_type', '')}"):
                for k, v in list((src or {}).items()):
                    if isinstance(v, dict) and re.search(r"냉장|냉동|얼려|얼린", str(v.get("text") or "")):
                        src[k] = None
                        notes["storage_ignored"] = (notes.get("storage_ignored", "보관방법으로 보지 않음:") + f" {v.get('text')} (냉찜질팩·아이스팩의 사용법)")[:300]
            storage_comparison = self.storage.compare_storage_sources(src, is_food=understanding.get("is_food", True))
            # 기존 대조가 냉장·냉동으로 보지 못했어도 출처 문장에 온도(15℃ 이하)·'찬 곳'이 있으면 등록불가로 본다
            hit = next((w for w in (storage_temp_rule((v or {}).get("text"), understanding.get("is_food", True))
                                    for v in (src or {}).values() if isinstance(v, dict)) if w), "")
            if hit and isinstance(storage_comparison, dict) and storage_comparison.get("final_class") != "DROP" \
                    and "고시단독" not in str(storage_comparison.get("final_source") or ""):
                storage_comparison = dict(storage_comparison, final_class="DROP",
                                          final_source=f"{storage_comparison.get('final_source', '')} → 온도 기준 등록불가",
                                          final_text=hit)
                notes["storage_temp"] = hit
            # '냉장 또는 실온'처럼 이어 쓴 문구는 AI에게 묻지 않고 조건부(서류 확인)로 고정한다
            alt = next((m.group(0) for m in (STORAGE_ALT_RE.search(str((v or {}).get("text") or "")) for v in (src or {}).values()
                                             if isinstance(v, dict)) if m), "")
            if alt and not hit and isinstance(storage_comparison, dict) and storage_comparison.get("final_class") \
                    and "고시단독" not in str(storage_comparison.get("final_source") or ""):
                storage_comparison = dict(storage_comparison, final_class="CONDITIONAL", final_text=alt,
                                          final_source=f"{storage_comparison.get('final_source', '')} → 이어 쓴 문구는 조건부")
                notes["storage_alt"] = f"'{alt}' → 냉장·실온을 함께 적어 조건부(서류 확인)"
            # '여름철 냉장' → 냉장(등록불가), '냉장 보관 권장' → 조건부(공문 요청). 쌀·잡곡 공식 배너 문구는 빼고 본다
            texts = [str((v or {}).get("text") or "") for v in (src or {}).values() if isinstance(v, dict)]
            texts = [t for t in texts if t not in food_done]  # 글자로 이미 정해진 문장은 권장·혼합 규칙에 다시 넣지 않는다
            texts = [GRAIN_BANNER_RE.sub(" ", t) if not GRAIN_BANNER_RE.search(t) else "" for t in texts]
            season = next((m.group(0) for m in (STORAGE_SEASON_RE.search(t) for t in texts) if m), "")
            recommend = next((m.group(0) for m in (STORAGE_RECOMMEND_RE.search(t) for t in texts) if m), "")
            if isinstance(storage_comparison, dict) and storage_comparison.get("final_class") \
                    and "고시단독" not in str(storage_comparison.get("final_source") or ""):
                if season and storage_comparison.get("final_class") != "DROP":
                    storage_comparison = dict(storage_comparison, final_class="DROP", final_text=season,
                                              final_source=f"{storage_comparison.get('final_source', '')} → 여름철·장기 보관 냉장")
                    notes["storage_season"] = f"'{season}' → 여름철·장기 보관 시 냉장도 냉장 보관으로 봄"
                elif recommend and not season and (storage_comparison.get("final_class") in ("DROP", "APPROVE")
                                                   or (storage_comparison.get("final_class") == "CONDITIONAL" and not alt)):
                    # 냉장 권장을 어떻게 볼지는 rules/word_lists.json 'storage_ai'의 'room_cold_recommended' 한 칸이 정한다
                    _rv = (STORAGE_LABELS.get("room_cold_recommended") or ("", "CONDITIONAL"))[1]
                    _rv = _rv if _rv in ("APPROVE", "CONDITIONAL") else "CONDITIONAL"
                    storage_comparison = dict(storage_comparison, final_class=_rv, final_text=recommend,
                                              final_source=f"{storage_comparison.get('final_source', '')} → 냉장 권장은 " + ("등록가능" if _rv == "APPROVE" else "조건부"))
                    notes["storage_recommend"] = f"'{recommend}' → 냉장 '권장'은 " + ("등록가능" if _rv == "APPROVE" else "조건부(보관방법 공문 확인)")
            def apply_storage_ai(cands, comp, source_hint=""):
                """섞인 보관 문장을 AI 분류로 판정한다. 판정이 HOLD면 failed['storage']에 이유를 남긴다."""
                ans = self.storage_ai(" / ".join(cands), understanding.get("product_type", ""))
                if not ans:
                    return comp
                v, q = ans["verdict"], ans["quote"] or cands[0][:60]
                notes["storage_ai"] = f"보관 문장 AI 분류: {ans['label']} ({ans['why'][:40]}) '{q[:40]}' → {v}"
                if v in ("APPROVE", "CONDITIONAL", "DROP"):
                    return dict(comp or {}, final_class=v, final_text=q,
                                final_source=f"{source_hint or (comp or {}).get('final_source', '')} → 보관 문장 AI 분류({ans['label']})")
                if v == "HOLD":
                    failed["storage"] = f"보관 문장이 애매함 (AI 분류: {ans['label']}, {ans['why'][:30]})"
                return comp

            # 실온과 냉장이 섞인 보관 문장은 AI가 정해진 보기 중 하나를 고른다. 이어 쓴 문구·여름철·권장 규칙에 이미 걸린 문장은 그 규칙대로
            mixed = list(dict.fromkeys([t for t in texts if storage_mixed(t)] + mixed_dropped))
            if mixed and not (season or recommend or alt) and understanding.get("is_food", True) \
                    and isinstance(storage_comparison, dict) and storage_comparison.get("final_class") \
                    and "고시단독" not in str(storage_comparison.get("final_source") or ""):
                storage_comparison = apply_storage_ai(mixed, storage_comparison, "" if texts else "이미지 보관 문장")
            # 가이드: 보관방법은 대표·추가 이미지, 상세페이지(SDP), 라벨에서 본다. 기존 엔진은 상세페이지의 글(이미지가 아닌 설명)을
            # 보지 않아, 거기에 '실온 보관'이 있어도 '확인 불가 → 서류 요청'이 됐다. 이미지·서류에서 못 찾았을 때만 상세 글에서 찾는다
            sc = (storage_comparison or {}).get("final_class")
            # 이미지 글자에도 같은 방법을 쓴다: 기존 엔진은 이미지 분석 답의 '보관방법' 칸만 보므로, AI가 보관 문장을 글자 목록에는
            # 읽어 두고 보관방법 칸을 비우면(긴 표시사항 표 이미지에서 흔함) '확인 불가 → 서류 요청'이 됐다
            vision_lines = "\n".join(str(x) for p in (_parse_vision(v) for v in storage_vision) if p
                                     for x in (p.get("texts") if isinstance(p.get("texts"), list) else [p.get("texts") or ""]))
            for body, label in ((plain, "SDP 상세 설명 글"), (vision_lines, "상세 이미지 글자")):
                sc = (storage_comparison or {}).get("final_class")
                if not (isinstance(storage_comparison, dict) and sc in ("UNKNOWN", "REJECT", None)):
                    break
                sent = storage_sentence(body)
                got = food_storage_line(sent) if _food else None
                if got and not (got[0] == "APPROVE" and food_cold_elsewhere(_st_lines + _st_fields)):
                    storage_comparison = dict(storage_comparison, final_class=got[0], final_text=sent[:60], final_source=label)
                    notes["storage_food"] = f"{label}의 보관 문장 '{sent[:40]}' → " + {"DROP": "등록불가", "APPROVE": "등록가능"}[got[0]] + f" ({got[1]})"
                    continue
                if storage_not_rule(sent) == "개봉 후·조리 후 문구":
                    sent = storage_before_open(sent)
                if sent and not storage_not_rule(sent) and storage_mixed(sent) and understanding.get("is_food", True) \
                        and not (STORAGE_ALT_RE.search(sent) or STORAGE_SEASON_RE.search(sent) or STORAGE_RECOMMEND_RE.search(sent)):
                    storage_comparison = apply_storage_ai([sent], storage_comparison, label)
                elif sent and not storage_not_rule(sent):
                    cls, txt = self.storage.classify_storage_text(sent, understanding.get("product_type", ""))
                    if cls in ("APPROVE", "DROP", "CONDITIONAL"):
                        storage_comparison = dict(storage_comparison, final_class=cls, final_text=txt, final_source=label)
                        notes["storage_sdp_text"] = f"{label}의 보관방법: {txt[:40]} → {cls}"
            if has_banner and (storage_comparison or {}).get("final_class") in ("UNKNOWN", "REJECT", None) and understanding.get("is_food", True):
                notes["storage_banner"] = "보관방법이 공식 보관방법 배너에만 있고 상품 자체의 상세·라벨·서류에는 없음 → 보관방법으로 인정하지 않음"
            # 비식품은 가이드 기준으로 본 결과를 따른다 (보관 문장을 찾았을 때만. 못 찾았으면 기존 결과 그대로)
            if nf_storage and nf_storage[0] == "CONDITIONAL" and doc_storage:
                nf_storage = nonfood_storage(_st_lines, _st_fields, doc_ok=True)
            if nf_storage:
                storage_comparison = dict(storage_comparison or {}, final_class=nf_storage[0], final_text=nf_storage[1],
                                          final_source="비식품 보관방법 기준")
                notes["storage_nonfood"] = f"비식품 보관방법: {nf_storage[2]} → " + {"DROP": "등록불가", "CONDITIONAL": "조건부(실온 보관 소명 요청)", "APPROVE": "등록가능"}[nf_storage[0]]
                for k in ("storage_recommend", "storage_alt", "storage_season", "storage_sdp_text", "storage_ai", "storage_temp", "storage_food"):
                    notes.pop(k, None)  # 식품용 규칙이 남긴 메모는 지운다 (비식품 기준과 다른 말이 같이 보이지 않게)
                failed.pop("storage", None)
            # 식품의 저온보관 문구(저온창고·저온저장): 실온으로 확인됐어도 서류 확인으로 넘긴다 (가이드 'Food, Non-Food 저온보관')
            elif low_temp and isinstance(storage_comparison, dict) and storage_comparison.get("final_class") in ("APPROVE", "UNKNOWN", None):
                storage_comparison = dict(storage_comparison, final_class="CONDITIONAL", final_text=low_temp,
                                          final_source=f"{storage_comparison.get('final_source', '')} → 저온보관 문구")
                notes["storage_lowtemp"] = f"'{low_temp}' → 저온보관 문구는 서류(실온 보관 가능 소명) 확인"
            if len(fails) > mark:
                failed["storage"] = "보관방법 분류 중 외부 호출 실패"
            elif not (storage_comparison or {}).get("final_class"):
                failed["storage"] = "보관방법 대조 결과 없음"

        # 5. 서류
        if self.allow_api:
            mark = len(fails)
            # 미리 읽기(prewarm)에서 이미 다시 읽어 본 상품은 한 번만 더 본다 (기다림이 겹치지 않게)
            if not self.parse_docs(viid, s3_data, tries=1 if viid in self._docs_tried else 3) and len(fails) > mark:
                why = ", ".join(dict.fromkeys(fails[mark:]))[:220]
                which = self._doc_fail_note.get(str(viid), "")
                failed["docs"] = "서류 판독 중 외부 호출 실패 (다시 읽어도 실패)" + (f": {why}" if why else "") + (f" | 못 읽은 서류: {which}" if which else "")
        else:
            self._saved_docs(viid, s3_data)
        attached = _doc_count(self.s3, s3_data)
        docs = self.doc_parse.get(viid, {}).get("docs", []) or []
        good = [d["parse"] for d in docs if isinstance(d, dict) and isinstance(d.get("parse"), dict)
                and not d["parse"].get("parse_error")]
        if "product" in failed and not docs:
            failed.setdefault("docs", "상품 데이터가 없어 첨부 서류를 알 수 없음")
        elif attached and not docs:
            failed.setdefault("docs", f"첨부 서류 {attached}건의 파싱 결과 없음" + self._doc_cause(s3_data, docs))
        elif len(good) < max(len(docs), attached):
            failed.setdefault("docs", f"첨부 서류 {max(len(docs), attached)}건 중 {len(good)}건만 파싱됨" + self._doc_cause(s3_data, docs))
        # 서류를 항목별로 다시 읽는다 (직인, 상품 번호, MSDS 15번·9번 등). 못 읽은 건수는 따로 센다
        details, detail_missing, doc_src = [], 0, []
        for no, d in enumerate(docs, 1):
            if isinstance(d, dict) and isinstance(d.get("parse"), dict) and not d["parse"].get("parse_error"):
                x = self.doc_detail(d)
                name_no = str(d.get("path") or "").replace("\\", "/").rsplit("/", 1)[-1]
                doc_src.append((no, name_no if len(name_no) <= 24 else "…" + name_no[-23:],
                                KIND_KO.get(x["kind"], "") if x else str(d["parse"].get("doc_type") or ""), d["parse"], x))
                if x:
                    # 결과표에 '서류 2번 label.pdf'처럼 어느 서류인지 적기 위한 표시 (판정에는 쓰지 않음)
                    tail = str(d.get("path") or "").replace("\\", "/").rsplit("/", 1)[-1]
                    # 한 파일에 함께 든 다른 서류(확약서 뒤의 MSDS·라벨)도 각각 제출한 서류로 본다
                    details += [dict(y, _no=no, _name=(tail if len(tail) <= 24 else "…" + tail[-23:])) for y in [x] + (x.get("_more") or [])]
                else:
                    detail_missing += 1
        # 단건 화면에 서류 원본과 읽은 글자를 보여 주기 위한 목록 (판정에는 쓰지 않음)
        out["doc_view"] = doc_view_rows(docs, _doc_path_list(s3_data), {r[0]: r[4] for r in doc_src}, self._doc_why)
        self.doc_paths[viid] = {r["no"]: r["path"] for r in out["doc_view"] if r["path"]}
        ours = [viid, s3_data.get("vendor_id"), row.get("product_id"), row.get("seller_product_id"), s3_data.get("product_id")]
        # 확약서 대조용 상품 정보. 등록상품 ID·판매자 상품명·제조사·판매자명은 상품 조회 응답에서 넘어올 때만 쓴다 (없으면 대조하지 않음)
        ours.append(s3_data.get("vendor_inventory_id"))
        # 상품 조회에서 온 값에 이름을 붙여 둔다 (수정 215). 신규 방식이 어느 번호가 무엇인지 알고 서류와 견주게. 화면에는 쓰지 않는다
        lookup = [[k, str(v)] for k, v in (("옵션 번호", viid), ("업체 번호", s3_data.get("vendor_id")),
                                          ("상품 번호", s3_data.get("product_id") or row.get("product_id")),
                                          ("판매자 상품 번호", row.get("seller_product_id")), ("등록상품 번호", s3_data.get("vendor_inventory_id")),
                                          ("옵션명", s3_data.get("option_name")), ("판매자가 등록한 상품명", s3_data.get("seller_product_name")),
                                          ("제조사", s3_data.get("manufacturer")), ("판매자명", s3_data.get("vendor_name"))) if str(v or "").strip()]
        doc_info = {"names": [str(x) for x in (s3_data.get("seller_product_name"), s3_data.get("product_name")) if x],
                    "maker": str(s3_data.get("manufacturer") or ""), "seller": str(s3_data.get("vendor_name") or "")}
        # 상세페이지(상세 이미지 글자·상세 글)나 셀러 제출 서류에 '의약외품' 표시가 있어야 위험물에서 뺀다.
        # 고시·상품명만으로는 빼지 않는다 (업무 기준). 손소독제·소독제·살균제는 의약외품이어도 DG 검수.
        sdp_text = " ".join(_texts(p) for p in (_parse_vision(v) for v in vision_data or []) if p)
        sdp_text += " " + " ".join(_sdp_texts(s3_data))
        doc_text = " ".join(" ".join(str(p.get(k) or "") for k in ("doc_type", "summary", "product_name")) + " "
                            + " ".join(str(x) for x in p.get("key_findings") or []) for p in good)
        # 라벨 먼저: 고시·AI가 화장품이라 위험물에서 뺐어도 라벨(상세·제출 서류)이 생활화학제품이면 위험물 검수로 되돌린다
        living = LIVING_CHEM_RE.search(sdp_text) or LIVING_CHEM_RE.search(doc_text)
        if living:
            for i, c in enumerate(list(categories)):
                if c[0] == "_dg_exempt" and str(c[1]).startswith("화장품DG제외:"):
                    item = str(c[1]).split("|", 1)[-1].split("→")[0].strip()
                    categories[i] = ("DG/TG", f"dg_match:{item}")
                    src = "상세페이지" if LIVING_CHEM_RE.search(sdp_text) else "제출 서류"
                    notes["cosmetic_label"] = f"고시·상품 파악은 화장품이지만 {src} 라벨에 '{living.group(1)}' 표시 → 라벨 기준으로 위험물 검수 ({item})"
        quasi_src = "상세페이지" if QUASI_DRUG_RE.search(sdp_text) else "제출 서류" if QUASI_DRUG_RE.search(doc_text) else ""
        if quasi_src:
            for i, c in enumerate(list(categories)):
                if c[0] == "DG/TG" and "dg_match:" in str(c[1]):
                    item = str(c[1]).split("dg_match:", 1)[1].split(")")[0]
                    if not any(w in item or w in name for w in DISINFECT_WORDS):
                        categories[i] = ("_dg_exempt", f"의약외품DG제외({quasi_src}):{item}→비대상")
                        notes["quasi_drug"] = f"{quasi_src}에 의약외품 표시 → 위험물 검수 제외 ({item})"
        doc_result = self.verdict.verify_documents(viid, self.doc_parse, categories)

        # 6. 기존 엔진 판정 문맥과 기존 판정 (비교용)
        rg_cat = row.get("rg_cat", "") or ""
        ctx = self.de._build_context(categories, doc_result, storage_comparison, rg_cat)
        legacy = {"categories": [f"{c[0]}({c[1]})" for c in categories],
                  "doc_types": doc_result.get("doc_types") or [],
                  "worker": {k: row.get(k) for k in ("rg_cat", "result", "reason", "detail") if row.get(k) is not None}}
        try:
            legacy["dt"] = list(self.de.judge_with_tree(categories, doc_result, storage_comparison, rg_cat))
        except Exception as e:
            legacy["dt"] = f"오류: {type(e).__name__}"
        try:
            rule_matches = []
            if self.rule_table is not None:
                info = self.rule_table.get_rule_for_categories(categories)
                if info.get("rules"):
                    r = info["rules"]
                    rule_matches.append({"rule_id": info["primary_category"], "category": info["primary_category"],
                                         "action": r["default_action"], "score": 1.0,
                                         "intent": f"필요서류: {', '.join(r['required_docs'])}"})
            legacy["verdict"] = list(self.verdict.judge(categories, doc_result, rule_matches, storage_comparison, rg_cat))
        except Exception as e:
            legacy["verdict"] = f"오류: {type(e).__name__}"
        if details:
            legacy["doc_kinds"] = [KIND_KO.get(d["kind"], d["kind"]) for d in details]
        legacy["ghs_types"] = "확인 못 함" if ghs_types is None else sorted(ghs_types)
        hpg_reasons = [c[1] for c in categories if c[0] == "고압가스"]
        attrs_text = " ".join(f"{a.get('attributeName') or ''} {a.get('attributeValue') or ''}" for a in s3_data.get("attrs") or [] if isinstance(a, dict))
        suspect = hpg_suspect(name, understanding, parsed, attrs_text) if all(r.startswith(HPG_WEAK) for r in hpg_reasons) else ""
        # 가스실린더 그림문자는 그것만 있어도 고압가스 대상이다 (가이드 '고압가스 대상' 3, 소화기 제외). 예전에는 다른 근거가 없으면 그냥 통과했다.
        # 그림문자 종류를 모두 늘어놓은 안내표(5가지 이상)는 이 상품의 표시로 보지 않는다
        gas_mark = bool(ghs_types and "gas_cylinder" in ghs_types and len(set(ghs_types)) < 5 and not wl_has("소화기", name)
                        and not wl_has("라이터", name))
        gas_mark_two = gas_mark and any(str(r).startswith("opencv_ghs04") for r in hpg_reasons)
        if gas_mark and not suspect and (gas_mark_two or not hpg_reasons):
            suspect = "가스실린더 그림문자"
        if suspect:
            self.fill_body(vision_pairs)
        if hpg_reasons and all(r.startswith(HPG_WEAK) for r in hpg_reasons):
            self.fill_spray(vision_pairs)
        legacy["spray"] = [{k: x.get(k) for k in ("aerosol_can", "spray_device", "gas_marking", "spray_confidence", "container_body", "pump_proof", "container_mark", "container_why") if k in x}
                           for x in parsed] if hpg_reasons or suspect else []
        out["legacy"] = {**(out.get("legacy") or {}), **legacy}

        return {"name": name, "notices": notices, "tags": tags, "s3": s3_data, "ctx": ctx, "d2_scope": legacy_scope,
                "categories": categories, "cats": cat_names, "vision": parsed, "vision_text": vision_text,
                "docs": good, "n_sdp": len(_sdp_paths(s3_data)), "sdp_text": sdp_text, "attached": attached,
                "details": details, "detail_missing": detail_missing, "ours": [x for x in ours if x], "lookup": lookup, "doc_match": doc_match_lines(details, ours, doc_info) + chem_lines(details, good) + self.ext_lines(name, f"{vision_text} {sdp_text} {doc_text}", details), "doc_info": doc_info, "doc_text": doc_text,
                "vision_pairs": vision_pairs, "img_why": img_why, "doc_src": doc_src, "hpg_suspect": suspect, "gas_mark": gas_mark, "gas_mark_two": gas_mark_two, "attrs_text": attrs_text,
                "ptype": f"{understanding.get('product_type', '')} {understanding.get('summary', '')}", "rg_cat": rg_cat,
                "product_type": str(understanding.get("product_type") or ""),
                "ai_md": understanding.get("medical_device"), "ghs_types": ghs_types, "und": understanding,
                "pet_edible": pet_edible, "pet_unsure": understanding.get("_pet_unsure", ""), "storage": storage_comparison,
                "has_banner": has_banner, "doc_storage": doc_storage, "viid": viid,
                "ai_review_ans": _ar,
                "banner_state": self.banner_state(vision_data) if has_banner and understanding.get("is_food") and not doc_storage and banner_grain(name) else ("", "")}

    # ---- fact 계산 ----
    def _facts(self, env, out, spec):
        failed, facts, unknown = out["failed_sources"], out["facts"], out["unknown"]
        ctx, cats = env["ctx"], env["cats"]

        def bad(deps):
            """의존 출처 중 실패한 것의 사유. 없으면 빈 문자열."""
            return "; ".join(failed[d] for d in sorted(deps) if d in failed)

        def put(key, value, why=""):
            if value is SKIP:
                return
            if value is None:
                unknown[key] = why or "값을 구하지 못함"
            else:
                facts[key] = value

        def positive(key, found, deps, why_extra=""):
            """찾았으면 True. 못 찾았으면 출처가 온전할 때만 False, 아니면 확인 불가."""
            if found:
                put(key, True)
            elif bad(deps):
                put(key, None, bad(deps))
            else:
                put(key, False)

        vision_ok = "vision" not in failed
        blob = f"{env['notices']} {env['vision_text']}"
        details, ours = env.get("details") or [], env.get("ours") or []
        doc_info = env.get("doc_info") or {}
        missing_why = (f"첨부 서류 {env.get('detail_missing')}건을 항목별로 다시 읽지 못함 (직인·상품 번호·MSDS 15번·9번 확인 불가)"
                       if env.get("detail_missing") else "")

        def dnote(msg, gate="gate_DG"):
            """서류 판단 메모. 그 검수 유형의 대상일 때만 남긴다 (대상이 아닌 유형의 메모가 섞이지 않게)."""
            if facts.get(gate) is not True:
                return
            notes = out.setdefault("legacy", {}).setdefault("doc_note", [])
            if msg and msg not in notes:
                notes.append(msg)
            by = out["legacy"].setdefault("doc_note_by", {}).setdefault(gate, [])  # 유형별 판정 이유에 붙일 때 쓴다
            if msg and msg not in by:
                by.append(msg)

        def judge(words, meaning, text):
            """단어로 걸린 것을 AI가 문맥으로 다시 판단한다. 취소할 단어 집합을 돌려주고 결과표에 이유를 남긴다."""
            ans = self.word_answer(env["name"], env.get("ptype", ""), meaning, words, text)
            for line in wj.note(ans):
                notes = out.setdefault("legacy", {}).setdefault("word_note", [])
                if line not in notes:
                    notes.append(line)
            return wj.cancelled(ans)

        def old(node):
            """기존 엔진 값. 기본값이 나왔는데 의존 출처가 실패했으면 (None, 이유)."""
            deps, default = NODES[node]
            v = self.de._evaluate_condition(node, ctx)
            if v == default and bad(deps):
                return None, bad(deps)
            if v == default and node in DOC_FALLBACK and DOC_FALLBACK[node] in " ".join(ctx["doc_types"]):
                return None, f"{DOC_FALLBACK[node]}는 있는데 기존 엔진이 내용을 판단하지 못함"
            return v, ""

        # 원산지 (고시 → 이미지 표기)
        origin, origin_src = "", ""
        for n in env["s3"].get("notices") or []:
            if isinstance(n, dict) and any(w in (n.get("noticeCategoryDetailName") or "") for w in ("원산지", "제조국", "원산")):
                origin, origin_src = n.get("content") or "", "고시"
                break
        origin = origin or str(env["s3"].get("product_origin") or "")
        # 상세 글(HTML 표 등)에 적힌 '원산지: ○○' 줄도 본다 (수정 171. 예전에는 상세 이미지 글자와 고시만 봤다)
        _sdp_plain = re.sub(r"<[^>]+>|&nbsp;", " ", " ".join(_sdp_texts(env["s3"])))
        label_origins = [m.group(2) for m in ORIGIN_RE.finditer(f"{blob} {_sdp_plain}")]
        sanction_hit = "제재국가" in cats or any(w in o for o in [origin] + label_origins for w in SANCTIONED)
        # 상품명에 적힌 'OO산'도 원산지로 본다 (가이드 '제재국가여부 확인'). '이란'만 있으면 조사일 수 있어 '산'이 붙은 것만
        _nm = SANCTION_NAME_RE.search(env["name"])
        if _nm:
            sanction_hit = True
            out.setdefault("legacy", {})["sc_note"] = f"상품명에 제재국가 원산지 표기: '{_nm.group(0).strip()}'"
        # 제출한 라벨의 원산지가 상세·고시보다 우선한다
        doc_origins = [d["label_origin"] for d in of_kind(details, "label") if d["label_origin"]]
        # 라벨이 아닌 서류(확약서·시험성적서 등)에 적힌 원산지·제조국, 그 서류 안에 함께 들어 있는 라벨의 원산지 (수정 171)
        other_doc_origins = [str(o) for d in details if d.get("kind") != "label" for o in (d.get("doc_origin"), d.get("label_origin")) if o]
        if any(w in o for o in other_doc_origins for w in SANCTIONED) and not doc_origins:
            sanction_hit = True
            out.setdefault("legacy", {})["sc_note"] = f"제출 서류에 제재국가 원산지 표기: '{next(o for o in other_doc_origins if any(w in o for w in SANCTIONED))[:20]}'"
        if any(w in o for o in doc_origins for w in SANCTIONED):
            sanction_hit = True
        elif doc_origins and sanction_hit:
            sanction_hit = False
            out.setdefault("legacy", {})["sc_note"] = f"상세·고시에 제재국가 표기가 있으나 제출 라벨 원산지({doc_origins[0][:20]})가 우선"
        # 주재료 원산지를 확인해야 하는 식품 (석류, 커피, 피스타치오 등)
        main_item = next((w for w in MAIN_ORIGIN_ITEMS if w in env["name"]), "") if ctx.get("is_food") else ""
        # 원재료 줄에 적힌 'OO산'도 원산지 표기로 본다 (예: '석류착즙액 40%(튀르키예산)'). 주재료가 있으면 그 원료 옆의 표기만
        # 상세의 글(HTML 표 등)에 적힌 원재료 줄도 본다 (예: 상세 하단 '원재료 및 함량' 표가 이미지가 아니라 글인 경우)
        ing_origins = ingredient_origins(f"{blob} {_sdp_plain}", main_item)
        if ing_origins and any(w in o for o in ing_origins for w in SANCTIONED) and not doc_origins:
            sanction_hit = True
        known_origins = [o for o in [origin] + label_origins + doc_origins + other_doc_origins + ing_origins
                         if o.strip() and not o.strip().startswith(ORIGIN_NOINFO)]
        if ing_origins and main_item:
            out.setdefault("legacy", {})["sc_origin_ing"] = f"원재료 줄의 {main_item} 원산지: {', '.join(ing_origins)[:30]}"

        # 트리 진입 신호
        positive("gate_ML", ctx["has_misleading"], {"understand"})
        _md_notice0 = any("의료기기" in f"{n.get('noticeCategoryDetailName')} {n.get('content')}" or "품목허가" in str(n.get("noticeCategoryDetailName") or "")
                          for n in env["s3"].get("notices") or [] if isinstance(n, dict))
        _md_doc = any(d["label_md_mark"] for d in details)
        # '의료기기 아님' 소명 문장: 상세 글자, 이미지 AI가 옮겨 적은 소명 문장, 서류 글자
        said_text = " ".join([env["vision_text"], env.get("sdp_text", ""), env.get("doc_text", "")]
                             + [str(x.get("not_medical_quote") or "") for x in env["vision"]]
                             + [d["not_medical_quote"] for d in details if d.get("not_medical_quote")])
        said_not_md = NOT_DEVICE_RE.search(said_text)
        env["said_not_md"] = bool(said_not_md)
        quasi_md = QUASI_DRUG_RE.search(f"{env['vision_text']} {env.get('sdp_text', '')} {env['notices']}")
        strict_lic = find_license(f"{blob} {env.get('sdp_text', '')} {env.get('doc_text', '')}")
        if (said_not_md or quasi_md) and not (strict_lic or _md_doc or _md_notice0):
            # 상세에 '의료기기 아님' 소명이나 의약외품 표시가 있고, 허가번호·의료기기 고시·의료기기 라벨 서류가 없으면
            # 의료기기 검수 대상이 아니다 (작업자 대조: '의료기기가 아닙니다' 글자를 의료기기 표시로 읽어 실물 라벨을 요구하던 문제)
            put("gate_MD", False)
            out.setdefault("legacy", {})["md_scope"] = ("상세에 의료기기 아님 소명 있음" if said_not_md else "의약외품 표시 있음") + " → 의료기기 검수 대상 아님"
        else:
            # 의료기기 고시로 들어왔거나 구비서류 라벨에 의료기기 표시가 있으면 의료기기 검수를 한다
            # 상품명이 그 자체로 의료기기인 품목(콘돔·혈압계·보청기 등)이면 광고 문구와 상관없이 의료기기 검수
            _always = always_device(env["name"])
            if _always:
                out.setdefault("legacy", {})["md_scope"] = f"상품명 '{_always}'는 그 자체가 의료기기 → 의료기기 검수(라벨·허가번호)"
            positive("gate_MD", ctx["md_confirmed"] or "의료기기" in cats or _md_notice0 or _md_doc or bool(_always), {"understand"})
        # 의료기기 품목 후보: 상품명·고시(회사 이름 칸 제외)에서 찾는다. 후보이거나 효능 문구가 있을 때만 AI에게 품목인지 묻는다.
        md_pairs = [(n.get("noticeCategoryDetailName"), n.get("content")) for n in env["s3"].get("notices") or [] if isinstance(n, dict)]
        md_text = watch_text(md_pairs, env["tags"])
        # 상품 파악 AI가 정리한 상품 유형도 본다: '다리를 조여주는 스타킹' → 유형 '압박스타킹'처럼 다른 표현을 잡는다 (추가 호출 없음)
        md_hits = md_item_hits(env["name"], f"{md_text} {env.get('product_type', '')}")
        if not md_hits:  # 상품명·고시에 없으면 상세 이미지 글자·상세 글에서도 찾는다 (예: 상품명 '자기발생파스', 상세 '의료용 자기 발생기')
            md_hits = md_item_hits(env["name"], f"{md_text} {env['vision_text']} {env.get('sdp_text', '')}")
        # 운동용 양말처럼 '의료기기 품목이 아닌 것'이면, 그 묶음이 덮는 단어(압박 양말)로 걸린 품목은 뺀다 (업무 기준)
        _cover = not_device_wear(env["name"], covers=True)[1]
        if _cover and md_hits:
            md_hits = [h for h in md_hits if md_hit_word(h) not in _cover]
        put("gate_MDI", bool(md_hits))
        md_marked = bool(ctx["has_md_label"] or ctx["md_confirmed"] or MD_MARK_RE.search(env["notices"]))
        # 의료기기 유사 품목(품목표)인데 오인 문구가 있으면 AI 답과 상관없이 의료기기 증빙을 요청한다 (업무 기준)
        md_extra = md_item_words(md_hits)
        md_words = md_mislead_words(f"{env['name']} {md_text} {env['vision_text']} {env.get('sdp_text', '')}", extra=md_extra)
        # 어떤 문구로 잡았는지 결과에 남긴다: 오인 단어가 나온 자리(출처 + 앞뒤 글자), AI가 든 효능 문구
        md_quotes = md_mislead_quotes([("상품명", env["name"]), ("고시", md_text), ("상세 이미지", env["vision_text"]),
                                       ("상세 글", env.get("sdp_text", ""))], extra=md_extra)
        ai_quotes = [str(c[1]).split(":", 1)[-1].strip()[:40] for c in env["categories"]
                     if c[0] == "_md_misleading" and len(c) > 1 and c[1]][:2]
        quote_txt = "; ".join(md_quotes + [f"AI 판단 \"{q}\"" for q in ai_quotes if q])
        # AI 질문은 오인 문구가 있을 때만 한다 (오인 문구가 없으면 답과 상관없이 통과라서).
        # 품목표에 없는 상품도 묻는다: 입벌림 방지 밴드, 무지외반 교정, 모유 착유기처럼 품목표 단어로 못 찾는 의료기기가 있음 (작업자 대조)
        md_ans, md_hold, md_dropped, md_wear = None, "", [], ""
        # 의료기기 질문에 보낼 상세 글: 이미지 글자 앞 400자 대신, 품목 단어·오인 문구 주변을 상세 이미지·글 전체에서 모은다 (수정 164)
        _md_view, _md_cut = ai_focus(f"{env['vision_text']} {env.get('sdp_text', '')}", list(md_hits) + list(md_words or []) + list(_mislead_list()))
        if _md_cut and (md_hits or ctx["has_misleading"] or md_words):
            out.setdefault("legacy", {}).setdefault("ai_input_cut", []).append("의료기기 품목·오인 문구: " + _md_cut)
        if md_hits and (ctx["has_misleading"] or md_words) and not md_marked:
            # 품목표 단어가 걸렸으면 사진으로 실제 그 물건인지 확인한다 (수정 108). 글자 질문 대신 하므로 호출 횟수는 같다
            conf = self.md_item_confirm(env["name"], f"{md_text} {_md_view}", md_hits, env["s3"],
                                        f"{env['name']} {md_text} {env.get('product_type', '')} {env['vision_text']} {env.get('sdp_text', '')}")
            if conf == "fail":
                md_hold = "의료기기 품목(" + ", ".join(md_hits)[:60] + ")인지 사진으로 확인하지 못함 → 사람 확인"
            elif conf:
                words, md_ans, why = conf
                md_dropped = [h for h in md_hits if words.get(md_hit_word(h)) == "no"]
                left = [h for h in md_hits if h not in md_dropped]
                if md_dropped:
                    out.setdefault("legacy", {})["md_dropped"] = ("사진으로 확인: " + ", ".join(md_hit_word(h) for h in md_dropped)
                                                                  + "는 이 상품의 품목이 아님" + (f" ({why})" if why else "")
                                                                  + "".join(f" [{x}]" for x in md_hit_hints(md_dropped, f"{env['name']} {md_text} {env['vision_text']} {env.get('sdp_text', '')}")))
                if left and not any(words.get(md_hit_word(h)) == "yes" for h in left):
                    md_hold = "의료기기 품목(" + ", ".join(left)[:60] + ")인지 사진으로 알 수 없음 → 사람 확인" + (f" ({why})" if why else "")
                if md_dropped:  # 품목이 빠졌으면 그 품목 때문에 본 오인 문구도 다시 센다
                    md_hits = left
                    put("gate_MDI", bool(md_hits))
                    md_extra = md_item_words(md_hits)
                    md_words = md_mislead_words(f"{env['name']} {md_text} {env['vision_text']} {env.get('sdp_text', '')}", extra=md_extra)
                    md_quotes = md_mislead_quotes([("상품명", env["name"]), ("고시", md_text), ("상세 이미지", env["vision_text"]),
                                                   ("상세 글", env.get("sdp_text", ""))], extra=md_extra)
                    quote_txt = "; ".join(md_quotes + [f"AI 판단 \"{q}\"" for q in ai_quotes if q])
            else:  # 물을 수 없음(저장본 없음 + API 꺼짐) → 예전처럼 글자 질문의 저장본만 본다
                md_ans = self.md_item_answer(env["name"], f"{md_text} {_md_view}", md_hits)
        elif ctx["has_misleading"] or md_words:
            md_ans = self.md_item_answer(env["name"], f"{md_text} {_md_view}", md_hits)
        if not md_hits and not md_marked and not _md_notice0 and not _md_doc:
            # 품목표에 걸린 것이 없고 상품명이 '의료기기 품목이 아닌 것'(컴프레션 의류 등)이면 AI 답과 상관없이 품목 아님 (업무 기준)
            md_wear = not_device_wear(env["name"])
            if md_wear:
                md_ans = None
        md_status = md_item_status(md_hits, bool(ctx["has_misleading"] or md_words), md_ans, md_marked)
        if md_hold and md_status[0] in ("품목_오인문구", "품목_표시없음"):
            md_status = (None, md_hold)
        if md_wear and md_status[0] == "품목아님":
            out.setdefault("legacy", {})["md_note"] = f"{md_wear}: 의료기기 품목이 아님 → 통과"
        if said_not_md and md_status[0] in ("품목_오인문구", "품목_표시없음"):
            md_status = ("품목아님", "")  # '의료기기 아님' 소명이 있으면 통과 (업무 기준)
            out.setdefault("legacy", {})["md_note"] = f"의료기기 유사 품목이지만 소명 있음: \"{said_not_md.group(0)[:30]}\" → 통과"
        # 의료기기 표시가 없는데 허가·신고번호 문구가 있으면 확인 요청
        md_lic = find_license(f"{blob} {env.get('sdp_text', '')}") or (LICENSE_PHRASE_RE.search(f"{blob} {env.get('sdp_text', '')}") or [""])[0]
        md_notice = any("의료기기" in f"{k} {v}" or "품목허가" in str(k or "") for k, v in md_pairs)
        put("gate_MD_LICENSE", bool(md_lic) and not md_marked)
        if md_lic and not md_marked and md_pairs and not md_notice and not NOT_DEVICE_RE.search(f"{env['vision_text']} {env.get('sdp_text', '')}"):
            # 상세에 의료기기 허가번호가 있는데 고시가 의료기기 양식이 아님 → 고시 변경 요청 (가이드 p14~15)
            md_status = ("고시변경", "")
            out.setdefault("legacy", {})["md_note"] = f"상세에 의료기기 허가번호 문구({md_lic[:30]})가 있는데 고시가 의료기기 양식이 아님 → 고시 변경 요청"
        elif md_status[0] == "품목아님" and md_lic and not md_marked:
            md_status = ("허가문구", "")
            out.setdefault("legacy", {})["md_note"] = f"의료기기 표시는 없는데 허가·신고번호 문구가 있음: {md_lic[:30]}"
        put("md_item_status", *md_status)
        # 의료기기 대기열로 들어왔고 고시가 의료기기 양식인데, 의료기기가 아니면 → 상품정보제공고시 변경 요청 (업무 기준: 의료기기 대기열만)
        if "의료기기" not in str(env.get("rg_cat") or "") or not md_notice:
            put("EXC_MD_NOTICE_CHANGE", False)
        elif "understand" in failed:
            put("EXC_MD_NOTICE_CHANGE", None, failed["understand"])
        else:
            img_mark = any(str(v.get("medical_mark")).strip().lower() not in NEGATIVE_MARKS for v in env["vision"] if "medical_mark" in v)
            not_md = not md_hits and env.get("ai_md") is not True and not img_mark and not MD_MARK_RE.search(env["vision_text"])
            if not_md and not vision_ok:
                put("EXC_MD_NOTICE_CHANGE", None, "의료기기 표시 여부를 이미지에서 다 확인하지 못함 (" + failed["vision"] + ")")
            else:
                put("EXC_MD_NOTICE_CHANGE", bool(not_md))
        if md_hits:
            out.setdefault("legacy", {})["md_item"] = {"hits": md_hits, "answer": md_ans or "답 없음", "marked": md_marked}
            hint = md_hints(md_hits)
            if hint:
                out["legacy"]["md_hint"] = ["확인 기준 — " + x for x in hint]
            if md_status[0] == "품목_오인문구" and not NOT_DEVICE_RE.search(f"{env['vision_text']} {env.get('sdp_text', '')}"):
                out["legacy"]["md_note"] = ("의료기기 유사 품목(" + ", ".join(md_hits)[:60] + ")에 오인 문구"
                                            + (f"({', '.join(md_words)})" if md_words else "(AI 판단)") + " → 의료기기 증빙 필요")
            if quote_txt and md_status[0] in ("품목_오인문구", "품목_표시없음", "품목_표시있음"):
                out["legacy"]["ml_where"] = "오인 문구: " + quote_txt
            elif md_status[0] == "품목아님" and not out["legacy"].get("md_note"):
                # 결과의 '품목아님'은 여러 경우를 묶는다. 유사 품목인데 통과한 이유를 남긴다 (작업자 대조: 압박스타킹)
                out["legacy"]["md_note"] = ("의료기기 유사 품목(" + ", ".join(md_hits)[:60] + ")이지만 오인 문구를 찾지 못함 → 통과"
                                            " (오인 문구 목록에 없는 효능 표현이면 목록 보완 필요)")
        elif ctx["has_misleading"] and md_status[0] == "품목아님":
            out.setdefault("legacy", {})["md_note"] = (f"{md_wear}: 의료기기 품목이 아님 → 통과" if md_wear
                                                       else "의료기기 광고문구 포함 (의료기기 품목 목록에 없어 통과)")
            if quote_txt:
                out["legacy"]["ml_where"] = "오인 문구: " + quote_txt
        elif not md_hits and md_status[0] in ("품목_표시없음", "품목_표시있음") and quote_txt:
            out.setdefault("legacy", {})["ml_where"] = "오인 문구: " + quote_txt
        positive("gate_CF", "냉장냉동" in cats, {"understand", "vision"})
        # 분류가 '도구/빈 용기/화장품 등이라 대상 아님'으로 명시한 경우는 이미지가 덜 읽혔어도 대상 아님으로 확정한다
        dg_ruled_out = any(c in cats for c in ("_dg_no_hazard", "_dg_tool", "_dg_exempt"))
        # 상세(이미지·글)나 제출 라벨에 '제4류 제3석유류' 같은 정확한 위험물 표시가 있으면 위험물 품목이 아니어도 검수한다 (가이드 p81·82·153).
        # 화장품·의약외품으로 빠진 상품과 이미지로 확인한 도구·빈 용기는 그대로 둔다
        sdp_plain = re.sub(r"<[^>]+>|&nbsp;", " ", env.get("sdp_text", ""))
        label_dg = label_hazard_text(details, env["docs"])
        own_mark = "" if any(c in cats for c in ("_dg_tool", "_dg_exempt")) else (
            product_hazard_mark(f"{blob} {sdp_plain}", env["name"]) or product_hazard_mark(label_dg, env["name"]))
        if own_mark:
            dg_ruled_out = False
            if ctx["dg_tg_match"] is None:
                ctx = dict(ctx, dg_tg_match="위험물 표시가 있는 상품")
        dg_hit = ctx["dg_tg_match"] is not None or "DG/TG" in cats
        positive("gate_DG", dg_hit, set() if dg_ruled_out else {"understand", "vision"})
        _hpg_rs = [c[1] for c in env["categories"] if c[0] == "고압가스"]
        _cook = burner_cookware(env["name"], env.get("product_type", ""), env.get("rg_cat", ""), f"{blob} {env['tags']} {sdp_plain}",
                                env["vision"], env.get("gas_mark")) if "고압가스" in cats else ""
        if _cook:  # 불판·구이판: 상품명의 '가스버너'는 쓰는 곳일 뿐 가스가 들어 있지 않다 (수정 159)
            out.setdefault("legacy", {})["hpg_note"] = (f"가스버너에 올려 쓰는 조리도구('{_cook}')이고 가스 근거가 없음 → 고압가스 대상 아님"
                                                        f" [기존 엔진이 고압가스로 본 근거: {', '.join(str(r)[:40] for r in _hpg_rs[:3]) or '기록 없음'}]")
            _hpg_rs = []
        positive("gate_HPG", "고압가스" in cats and not _cook, {"understand", "vision"})
        hpg_decision, hpg_why = hpg_recheck(
            _hpg_rs, env["vision"], env["name"],
            f"{blob} {env['tags']}", failed.get("vision", ""), env["ghs_types"])
        put("hpg_plain_container", hpg_decision == "pass")
        positive("gate_food", ctx["is_food"], {"understand"})
        positive("gate_TF", "꽃불류" in cats, {"vision"})
        # 이미지 일부를 못 읽어 CF·HPG·TF가 '확인 불가'가 됐더라도, 상품 이해가 끝났고 대상일 근거가 하나도 없으면
        # 대상 아님으로 확정한다 (예: 스포이드 세럼이 냉장냉동·고압가스·꽃불류 보류로 나오던 문제). DG의 '대상 아님 확정'과 같은 방식.
        und = env.get("und") or {}
        if und and "understand" not in failed:
            seen = f"{env['name']} {env['notices']} {env['tags']} {env.get('ptype', '')} {env['vision_text']} {env.get('sdp_text', '')}"
            img_why = failed.get("vision", "")
            def words_clear(regex, meaning):
                """근거 단어가 없거나, 있어도 AI가 문맥상 다른 뜻·들어 있지 않다는 뜻으로 확인한 경우."""
                hits = list(dict.fromkeys(m.group(0) for m in regex.finditer(seen)))
                return not hits or not (set(hits) - judge(hits, meaning, seen))

            def rule_out(key, ok, why):
                if key in unknown and ok():
                    unknown.pop(key)
                    facts[key] = False
                    out.setdefault("legacy", {}).setdefault("gate_note", []).append(f"{why} (이미지 일부 못 읽음: {img_why[:40]})")
            rule_out("gate_CF", lambda: und.get("is_food") is not True and und.get("storage_cold") is not True
                     and words_clear(CF_RULEOUT_RE, "냉장·냉동으로 보관·배송해야 하는 상품인지"),
                     "냉장냉동 대상 아님: 식품이 아니고 읽은 글자에 냉장·냉동 보관 근거 없음")
            dropper = DROPPER_RE.search(seen) or any(str(x.get("spray_device") or "").lower() == "dropper" for x in env["vision"])
            strong_gas = gas_text(seen)
            rule_out("gate_HPG", lambda: und.get("is_aerosol") is not True and not strong_gas
                     and (dropper or words_clear(GAS_WORD_RE, "가스가 충전된 분사 제품(에어로졸)인지")),
                     "고압가스 대상 아님: 스포이드 용기이고 가스·분사제 표기 없음" if dropper
                     else "고압가스 대상 아님: AI가 에어로졸 아님으로 보고, 읽은 글자에 가스 충전·분사 제품 근거 없음")
            rule_out("gate_TF", lambda: words_clear(FIRE_WORD_RE, "화약을 쓰는 제품(폭죽·불꽃놀이 등)인지"),
                     "꽃불류 대상 아님: 읽은 글자에 화약·불꽃·폭죽 근거 없음")
        # 유해물질(TG)은 '검수 대상'으로 분류된 품목만 본다. 기존 엔진이 '검수 불필요'(_dg_approve)나
        # '등록불가'(DG/TG_DROP)로 끝낸 품목은 MSDS를 받지 않으므로 TG를 따로 걸지 않는다.
        for row in load_out_of_scope():
            put(oos_key(row), *oos_status(row, env["name"], f"{blob} {env['tags']}", bool(HAZARD_RE.search(blob)), ptype=env.get("ptype", ""), text_incomplete_why=
                                          failed.get("vision", ""), judge=judge))
        tg_settled = dg_ruled_out or "_dg_approve" in cats or "DG/TG_DROP" in cats
        # 품목표: TG는 지정 품목(유성페인트류, 자동차용품, 붕산·붕사, 자동차·오토바이 배터리)만 검사한다
        # 단일 품목·향료 질문: 글 앞 2500자 대신 그 단어와 성분·향 말 주변을 보낸다 (수정 164)
        def _ai_view(w, extra, what):
            v, cut = ai_focus(f"{blob} {sdp_plain}", [w] + list(extra))
            if cut:
                out.setdefault("legacy", {}).setdefault("ai_input_cut", []).append(f"{what}({w}): {cut}")
            return v
        _single = lambda w: self.single_item_ai(env["name"], w, _ai_view(w, SINGLE_FOCUS_WORDS, "단일 품목 확인"))
        _scent = lambda w: self.scent_item_ai(env["name"], w, _ai_view(w, SCENT_FOCUS_WORDS, "향료 확인"))
        dgtg = dgtg_lookup(ctx["dg_tg_match"], env["name"], f"{blob} {env['tags']}", single_judge=_single, scent_judge=_scent)
        if dgtg.get("need_images"):  # 무니코틴 표시는 상세 글에도 있을 수 있고, 이미지를 다 못 읽었으면 없다고 할 수 없다
            dgtg = dgtg_lookup(ctx["dg_tg_match"], env["name"], f"{blob} {env['tags']} {sdp_plain}", single_judge=_single, scent_judge=_scent)
            if dgtg.get("need_images") and not vision_ok:
                dgtg = dict(dgtg, kind="HOLD", why=dgtg["why"] + " — '무니코틴' 표시가 있는지 이미지를 다 읽지 못해 확인 못 함")
        if own_mark and dgtg["kind"] in ("APPROVE", "HOLD", None):
            dgtg = dict(dgtg, kind="DG", why=f"위험물 표시 '{own_mark[:30]}'가 있어 품목과 상관없이 DG 검수" + (f" ({dgtg['why']})" if dgtg["why"] else ""))
        # 라벨에 위험 그림문자(해골·건강 유해·불꽃·원 위의 불꽃)가 있는 위험물 검수 품목은 MSDS 3번 성분도 본다 (가이드 p80)
        ghs_seen = [ko for k, ko in GHS_DANGER.items() if k in (env["ghs_types"] or ())]
        ghs_label = bool(ghs_seen) or any(d["label_ghs"] for d in labels_of(details))
        tg_by_ghs = ghs_label and dgtg["kind"] == "DG" and not dg_ruled_out and ctx["dg_tg_match"] is not None and bool(
            of_kind(details, "msds") or [p for p in env["docs"] if p.get("doc_type") == "MSDS"])
        nico = no_nicotine(env["name"], ctx["dg_tg_match"], f"{blob} {sdp_plain}")
        if dgtg["why"]:
            out.setdefault("legacy", {})["dgtg"] = dgtg["why"]
        _basis = dg_basis_note(ctx["dg_tg_match"], env.get("product_type", ""), env["categories"], dgtg, dg_ruled_out)
        if _basis:
            out.setdefault("legacy", {})["dg_basis"] = _basis
        # 위험물 트리는 품목명(dg_tg_match)이 없으면 '대상 품목 아님 → 등록가능'으로 끝난다. 이미지 글자의 단어만으로
        # 붙은 DG/TG 분류(예: '접착제 없이 부착')에서 유해물질 쪽만 서류를 요구하면 앞뒤가 맞지 않으므로 같은 기준을 쓴다.
        # 품목명이 정해졌으면 TG 여부는 품목표로 확정된다 (이미지를 덜 읽었어도 바뀌지 않음)
        positive("gate_TG", (dgtg["tg"] and not dg_ruled_out) or tg_by_ghs,
                 set() if (tg_settled or ctx["dg_tg_match"] is not None) else {"understand"})
        # 서류를 못 읽었을 때 '고압가스확인서가 있었을 수도 있음'으로 보류하는 것은 고압가스 대상(또는 대상인지 모름)일 때만.
        # 의료용 패치·테이프처럼 고압가스와 무관한 상품이 서류 판독 실패로 보류되던 문제 (결과표 2차)
        positive("gate_HPG_CERT", any(p.get("doc_type") == "고압가스확인서" for p in env["docs"]) or bool(of_kind(details, "gas_cert")),
                 {"docs"} if facts.get("gate_HPG") is not False else set())
        if sanction_hit or main_item:
            put("gate_SC", True)
        elif origin or label_origins or vision_ok:
            put("gate_SC", False)
        else:
            put("gate_SC", None, "원산지 표기를 찾지 못했고 " + bad({"vision"}))

        # 보완 계산 + 기본값을 그대로 믿을 수 없는 노드
        def seller_cancel():
            if not env["name"]:
                return None, "상품명 없음"
            return ("취소문구 있음" if CANCEL_RE.search(env["name"]) else "정상"), ""

        def sdp_quality():
            """'SDP 부족 or 외국어만'. 기존 엔진은 이 노드를 판단하지 않는다(반려하지 않음).
            업무 기준 (작업자 판정과 대조):
              - 국내 상품에 영문 상표·로고·짧은 문구가 있는 것은 통과 (예: 영문 브랜드 이름, 'RUNNING TEE')
              - 상품 설명·표시사항(사용법·주의사항·성분 등) 자체가 외국어로만 되어 있으면 정보부족 반려
              - 글자가 거의 없는 사진뿐인 상세(로고 없는 컵 등)도 통과. 외국 사이트 상품처럼 설명이 외국어로만 된 것만 반려
            목록 자체를 못 받은 경우(자료 출처에 상세 이미지가 없음)는 반려하지 않고 확인 불가로 둔다."""
            if "product" in failed:
                return None, failed["product"]
            s3 = env["s3"]
            contents = [c for c in s3.get("contents") or [] if isinstance(c, dict)]
            texts = _sdp_texts(s3)
            all_text = env["vision_text"] + " " + " ".join(texts)
            hangul = len(HANGUL_RE.findall(all_text))
            phrases = foreign_phrases([str(t) for v in env["vision"] for t in (v.get("texts") if isinstance(v.get("texts"), list) else [v.get("texts") or ""])] + texts)
            if not contents and s3.get("images"):
                # 상세 이미지 목록 없이 대표 이미지만 있음: 대표 사진의 영어 로고만 보고 '외국어만'·'정보부족'으로 판단하지 않는다
                out.setdefault("legacy", {})["sdp_note"] = "상세 이미지 목록 없음, 대표 이미지만 확인 (상세 정보 충분 여부는 판단 안 함)"
                return "정상", ""

            def foreign_label():
                """외국어 설명 문장이 많을 때 AI에게 표시사항이 외국어로만 되어 있는지 묻는다 → 근거 문장 또는 ''."""
                if len(phrases) < 3:
                    return ""
                if hangul >= SDP_KOREAN_ENOUGH or korean_dominant(hangul, phrases):
                    out.setdefault("legacy", {})["sdp_note"] = (f"상세 한글 {hangul}자로 한글 설명이 충분함 (외국어 문구 {len(phrases)}개, "
                                                                f"예: \"{phrases[0][:30]}\") → 외국어로만 된 상세 아님, 통과")
                    return ""
                ans = self.lang_answer(env["name"], "\n".join(dict.fromkeys(phrases + [all_text[:600]])))
                return (ans or {}).get("quote", "") if (ans or {}).get("kind") == "foreign_label" else ""

            nh = notice_hangul([(n.get("noticeCategoryDetailName"), n.get("content")) for n in s3.get("notices") or [] if isinstance(n, dict)])
            if hangul >= SDP_MIN_HANGUL:
                # 한글이 있어도 상품 설명·표시사항이 외국어로만 되어 있으면 정보부족. 고시에 한글 정보가 있어도 마찬가지 (수정 145, 업무 확인)
                q = foreign_label() if vision_ok else ""
                if q:
                    out.setdefault("legacy", {})["sdp_note"] = f"정보부족: 상품 설명·표시사항이 외국어로만 되어 있음 (AI 판단, 근거: \"{q[:40]}\")"
                    return "SDP부족", ""
                return "정상", ""
            # 상세가 외국어 설명으로만 되어 있으면 고시에 한글 정보가 있어도 정보부족 (수정 145, 업무 확인: 외국어 설명으로만 된 상세인지만 본다)
            if vision_ok and env["vision"]:
                if foreign_described(phrases):
                    out.setdefault("legacy", {})["sdp_note"] = f"정보부족: 상세에 외국어 설명만 있고 한글 설명이 거의 없음 (예: \"{phrases[0][:40]}\")"
                    return "SDP부족", ""
                if foreign_worth_asking(all_text):
                    # 규칙이 세지 못하는 외국어(영어가 아닌 말, 짧은 한자 제목)는 AI에게 설명인지 상표·배경 글자인지 묻는다
                    ans = self.lang_answer(env["name"], "\n".join(dict.fromkeys(phrases + [all_text[:600]])))
                    kind, q = (ans or {}).get("kind"), (ans or {}).get("quote", "")
                    if kind == "foreign_label":
                        out.setdefault("legacy", {})["sdp_note"] = f"정보부족: 상세가 외국어 설명으로만 되어 있음 (AI 판단, 근거: \"{q[:40]}\")"
                        return "SDP부족", ""
                    lang_note = {"korean": "AI 판단: 상품 설명은 한국어", "brand_only": "AI 판단: 외국어는 상표·배경 글자뿐", "unclear": "AI가 판단하지 못함",
                                 None: "AI에게 묻지 못함"}.get(kind, "")
                    out.setdefault("legacy", {})["sdp_note"] = f"상세 한글 {hangul}자, 외국어 글자가 있어 설명인지 확인 → {lang_note}, 통과"
                    return "정상", ""
            # 상세에 한글이 없거나 적어도, 고시에 한글로 실제 정보가 적혀 있으면 통과 (업무 기준). 외국어 설명만 있는 상세는 위에서 이미 걸렀다
            if nh >= NOTICE_MIN_HANGUL:
                out.setdefault("legacy", {})["sdp_note"] = f"상세 한글 정보는 적지만 고시에 한글 정보 있음 (고시 한글 {nh}자) → 통과"
                return "정상", ""
            # 대표 이미지(main_image)·HTML 안 이미지·분석된 이미지가 있으면 '이미지가 하나도 없음'이 아니다 (아래에서 글자로 판단)
            if not contents and not s3.get("images") and not s3.get("main_image") and not _sdp_paths(s3) and not env["vision"]:
                if s3.get("_presto_missing") or s3.get("_source") == "presto":
                    return None, "자료 출처에 상세 이미지 목록이 없음 (" + str(s3.get("_presto_missing") or s3.get("_source")) + ")"
                out.setdefault("legacy", {})["sdp_note"] = "정보부족: 상품 자료에 대표·상세 이미지가 하나도 없음"
                return "SDP부족", ""
            if not vision_ok:
                return None, failed["vision"]
            if not env["vision"]:
                return None, "이미지 분석 결과가 없음"
            # 외국어 설명 문장이 있으면 정보부족 (상표·짧은 문구만 있는 것은 아래로)
            if foreign_described(phrases):
                out.setdefault("legacy", {})["sdp_note"] = f"정보부족: 상세에 외국어 설명만 있고 한글 설명이 거의 없음 (예: \"{phrases[0][:40]}\")"
                return "SDP부족", ""
            # 글자가 거의 없거나 상표·짧은 문구뿐(로고 없는 컵 사진 등)은 통과한다.
            # 업무 기준: 정보부족은 외국 사이트 상품처럼 상품 설명이 외국어로만 된 경우만. 서류·표시사항 확인은 각 검수 유형이 따로 한다
            note = f"상세 한글 {hangul}자, 외국어는 상표·짧은 문구뿐" if hangul or phrases else "상세에 글자 없이 사진만 있음"
            out.setdefault("legacy", {})["sdp_note"] = f"{note} → 외국어 설명이 아니라 통과"
            return "정상", ""

        def label_hazard_mark():
            if self.de._evaluate_condition("DG_LABEL_HAZARD", ctx) == "위험물표시 있음" or HAZARD_RE.search(blob):
                return "위험물표시 있음", ""
            for src, text in (("상세페이지 글", sdp_plain), ("제출한 라벨", label_dg)):
                m = HAZARD_RE.search(text)
                if m:
                    dnote(f"{src}에 위험물 표시: {text[max(0, m.start() - 10):m.end() + 25].strip()}")
                    return "위험물표시 있음", ""
            if vision_ok:
                return "위험물표시 없음", ""
            if not env["docs"] and not env.get("attached") and "docs" not in failed:
                out.setdefault("legacy", {})["dg_doc_first"] = "이미지를 다 읽지 못했지만 첨부 서류가 없어 먼저 필수서류 요청"
                return "위험물표시 없음", ""
            return None, failed["vision"]

        def label_medical():
            """라벨의 의료기기 표시 (가이드 의료기기 Q&A).
            구비서류(라벨·허가증)에 표시가 있으면 도안 여부를 따지지 않고 인정한다.
            상세 이미지는 실제 제품·포장 사진에 표시가 있어야 인정한다. 도안이나 글자로 적은 기재사항 표만 있으면 인정하지 않는다.
            고시가 의료기기 양식인 것만으로는 라벨로 보지 않는다 (기존 엔진은 이것도 '표시 있음'으로 봄)."""
            if any(d["label_md_mark"] and d["kind"] in ("label", "md_license") for d in details):
                return "의료기기 표시 있음", ""
            marked = [(v, x) for v, x in env.get("vision_pairs") or []
                      if "medical_mark" in x and str(x.get("medical_mark")).strip().lower() not in NEGATIVE_MARKS]
            if marked:
                kinds = [self.md_label_kind(v, x) for v, x in marked]
                if "real" in kinds:
                    return "의료기기 표시 있음", ""
                if any(k is None for k in kinds):
                    return None, "의료기기 표시가 실물 라벨 사진인지 AI로 확인하지 못함"
                if any(k == "unclear" for k in kinds):
                    return None, "의료기기 표시가 실물 라벨 사진인지 도안·기재사항 글자인지 구분되지 않음"
                if missing_why:
                    return None, missing_why + " (구비서류 라벨로 인정될 수 있음)"
                dnote("상세에 실물 라벨이 없고 도안·기재사항 글자로만 의료기기 표시 → 실물 라벨 사진 또는 구비서류(라벨) 요청", "gate_MD")
                return "도안 라벨만", ""
            if ctx["has_md_label"] and not md_notice:
                return "의료기기 표시 있음", ""  # 기존 엔진이 고시 외의 근거로 확정한 경우
            if not vision_ok:
                return None, failed["vision"]
            if md_notice:
                if missing_why:
                    return None, missing_why
                dnote("의료기기 고시인데 의료기기 표시가 있는 라벨(실물 사진·구비서류)을 찾지 못함 → 라벨 요청", "gate_MD")
                return "라벨 미확인", ""
            # 상품명이 그 자체로 의료기기인 품목(갱년기 테스트기·콘돔·혈압계 등)은 표시가 안 보이면 '의료기기 아님'이 아니라 라벨 요청
            always = always_device(env["name"])
            if always and facts.get("gate_MD") is True:
                if missing_why:
                    return None, missing_why
                dnote(f"상품명 '{always}'는 그 자체가 의료기기인데 의료기기 표시가 있는 라벨을 찾지 못함 → 라벨 요청", "gate_MD")
                return "라벨 미확인", ""
            return "의료기기 표시 없음", ""

        def dg_verdict():
            if ctx["dg_tg_match"] is None and "DG/TG" not in cats:
                return SKIP, ""
            # 품목표에 있는 품목은 품목표가 정한다 (기존 엔진 값보다 우선)
            kind = {"DROP": "DROP", "APPROVE": "APPROVE", "DG": "REJECT"}.get(dgtg["kind"])
            if dgtg["kind"] == "HOLD":
                return None, dgtg["why"]
            if kind and ctx["dg_tg_match"] is not None:
                return kind, ""
            return ctx.get("dg_verdict"), "기존 엔진이 판정값을 만들지 않음"

        def fire_ext_weight():
            w = ext_label(f"{blob} {env.get('doc_text', '')}", details)["소화약제 중량"] if is_ext() else ""
            m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|㎏|g|그램)", w, re.I)
            if m:  # 라벨·상세에 적힌 약제 중량을 먼저 쓴다
                kg = float(m.group(1)) / (1000 if m.group(2).lower() in ("g", "그램") else 1)
                return ("0.6kg 초과" if kg > 0.6 else "0.6kg 이하"), ""
            if not re.search(r"\d+(?:\.\d+)?\s*(?:kg|g)", (ctx.get("doc_detail") or "").lower()):
                return None, bad({"docs"}) or "서류에서 소화약제 중량을 찾지 못함 (기존 엔진은 이때 '0.6kg 이하'로 처리)"
            return self.de._evaluate_condition("HPG_WEIGHT_CHECK", ctx), ""

        def axial_type():
            """축압식 소화기인가. 기존 엔진은 AI가 정리한 상품 설명에서만 'ABC·분말·축압식'을 찾았다 (가이드: 상품명·라벨·상세)."""
            t = f"{env['name']} {blob} {env.get('doc_text', '')} {env.get('sdp_text', '')}"
            if is_ext() and AXIAL_RE.search(t) and not re.search(r"가압식", t):
                return "축압식", ""
            return old("HPG_AXIAL_CHECK")

        def is_ext():
            return "소화기" in env["name"] or any("소화기" in str(c[1]) for c in env["categories"] if c[0] == "고압가스")

        def kfi_result():
            v, why = old("HPG_KFI_CHECK")
            if not is_ext():
                return v, why
            lab = ext_label(f"{blob} {env.get('doc_text', '')}", details)
            miss = [k for k, x in lab.items() if not x]
            if miss:
                if not vision_ok:
                    return None, failed["vision"] + " (소화기 라벨 항목을 놓쳤을 수 있음)"
                if missing_why:
                    return None, missing_why
                dnote("소화기 라벨 필수 항목 확인 불가: " + ", ".join(miss), "gate_HPG")
                return "라벨요소누락", ""
            rows = self.kfi_rows(lab["형식승인번호"])
            if rows:
                ok = any(same_name(lab["업체명"], r.get("업체명")) and (same_name(lab["소화기 유형"], r.get("형식"))
                                                                    or same_name(lab["소화기 유형"], r.get("종별"))) for r in rows)
                dnote(f"형식승인 조회({lab['형식승인번호']}): 업체명·형식 " + ("일치" if ok else
                      f"불일치 (조회 {rows[0].get('업체명', '')}/{rows[0].get('형식', '') or rows[0].get('종별', '')}, 라벨 {lab['업체명']}/{lab['소화기 유형']})"), "gate_HPG")
                return ("일치" if ok else "불일치/실패"), ""
            return v, why

        def with_same(value, base):
            """시험결과서·MSDS로 비위험물이 확인돼도 동일제품확약서와 라벨이 있어야 통과."""
            if missing_why:
                return None, missing_why
            st, why = same_pledge_state(details, ours, doc_info)
            for _m in pledge_match_notes(details, ours, doc_info) + pledge_name_notes(details, doc_info):
                dnote(_m)
            if st == "unsure":
                return None, why
            if st != "ok":
                # 동일제품확약서가 없어도 화학물질첨부확약서 + 라벨 세트가 완전하면 그 세트로 통과한다 (수정 155). 확약서로 대신할 수 없는 경우는 전과 같다
                block = ("유해물질(TG) 지정 품목" if dgtg["tg"] else "무니코틴 액상흡입제" if nico
                         else "착화제·착화탄" if any(w in f"{env['name']} {ctx['dg_tg_match'] or ''}" for w in PLEDGE_BLOCK_WORDS)
                         else "위험 그림문자 있음" if ghs_seen and not of_kind(details, "msds") else "")
                alt = chem_set_instead(details, ours, doc_info, block)
                if alt:
                    dnote(f"{base}는 비위험물, {why} → 화학물질첨부확약서 + 라벨 세트로 확인: {alt}")
                    return value, ""
                dnote(f"{base} 제출 시 동일제품확약서 필수 → {why}")
                return "동일확약서요청", ""
            issue = label_issue(details, need_maker=False, has_msds=bool(of_kind(details, "msds")))
            if not issue and nico:
                lack = [n for n, ok in (("완제품 위험물판정시험결과서", of_kind(details, "dg_test")),
                                        ("국문 MSDS", [d for d in of_kind(details, "msds") if d["language"] != "en"]),
                                        ("제조·수입사명이 있는 라벨", [d for d in labels_of(details) if d["maker"]]),
                                        ("상세페이지의 무니코틴 성적서(니코틴 0%·불검출·없음 표시)", no_nicotine_proof(f"{env['vision_text']} {sdp_plain}"))) if not ok]
                if len(lack) == 1 and "성적서" in lack[0] and not vision_ok:
                    return None, "상세페이지에 무니코틴 성적서가 있는지 확인 못 함: " + failed["vision"]
                issue = "무니코틴 필수서류 미비: " + ", ".join(lack) if lack else ""
            if issue:
                dnote(issue)
                return "서류보완", ""
            dnote("동일제품확약서" + where_all(of_kind(details, "same_pledge")[:1]) + "와 라벨" + where_all(labels_of(details)[:1]) + " 확인")
            return value, ""

        def hazard_test_result():
            v, why = old("DG_S1_HAZARD_TEST")
            tests = of_kind(details, "dg_test")
            bad_t = [d for d in tests if d["test_result"] == "dangerous"]
            ok_t = [d for d in tests if d["test_result"] == "non_dangerous"]
            if v == "위험물" or bad_t:
                dnote("위험물판정시험결과서" + where_all(bad_t[:1]) + "의 판정결과가 '위험물' → 위험물에 해당" if bad_t
                      else "기존 서류 요약에서 위험물판정시험결과서 판정결과를 '위험물'로 읽음 → 위험물에 해당")
                return "위험물", ""
            if v == "비위험물" or ok_t:
                dnote("위험물판정시험결과서" + where_all(ok_t[:1]) + "의 판정결과가 '비위험물' → 위험물에 해당하지 않음" if ok_t
                      else "기존 서류 요약에서 위험물판정시험결과서 판정결과를 '비위험물'로 읽음 → 위험물에 해당하지 않음")
                return with_same("비위험물", "위험물판정시험결과서")
            if tests:
                return None, "위험물판정시험결과서 판정결과를 읽지 못함"
            return v, why

        def msds_section15():
            v, why = old("DG_S2_MSDS15")
            st, swhy = msds_state(details)
            msds = of_kind(details, "msds")
            if msds and all(d["language"] == "en" for d in msds):
                dnote("영문 MSDS만 제출됨 (참고. 반려 여부는 운영 기준 미확정)")
            if st is None:
                # 기존 엔진은 요약문의 단어로만 판단한다 (성분별 표시도 '석유류'로 읽음). 항목을 못 읽었으면 확정하지 않는다
                if v in ("석유류", "비위험물") and missing_why:
                    return None, missing_why
                if v in ("석유류", "비위험물"):
                    dnote(f"기존 서류 요약에서 MSDS 15번을 '{v}'로 읽음 (항목별로 다시 읽은 값은 없음) → "
                          + ("위험물에 해당" if v == "석유류" else "위험물에 해당하지 않음"))
                return v, why
            if st == "석유류":
                dnote(swhy)
                return "석유류", ""
            if st == "비위험물":
                dnote(swhy)
                return with_same("비위험물", "MSDS")
            return "자료없음", ""

        def msds_section9():
            st, swhy = msds_state(details)
            if st is None:
                v, why = old("DG_S2_MSDS9")
                if v is not None and missing_why and of_kind_old("MSDS"):
                    return None, missing_why
                return v, why
            dnote(swhy)
            if st == "인화점위험":
                return "석유류_OR_온도범위", ""
            return ("확약서확인" if of_kind(details, "chem_pledge") else "자료없음"), ""

        def of_kind_old(name):
            return [p for p in env["docs"] if name in str(p.get("doc_type") or "")]

        def pledge_check():
            v, why = old("DG_S3_PLEDGE")
            # 무니코틴 액상흡입제·착화제·착화탄은 화학물질첨부확약서로 대신할 수 없다 (가이드 p57·70). 여기까지 왔으면 시험결과서도 MSDS도 없는 것
            if (nico or any(w in f"{env['name']} {ctx['dg_tg_match'] or ''}" for w in PLEDGE_BLOCK_WORDS)) and not of_kind(
                    details, "dg_test", "msds") and not of_kind_old("위험물판정시험결과서") and not of_kind_old("MSDS"):
                if missing_why or bad({"docs"}):
                    return None, missing_why or bad({"docs"})
                dnote("무니코틴 액상흡입제는 위험물판정시험결과서 + 동일제품확약서 + 라벨 + 국문 MSDS + 상세페이지의 무니코틴 성적서가 모두 필요" if nico
                      else "착화제·착화탄은 화학물질첨부확약서로 대신할 수 없음 → 위험물판정시험결과서(또는 MSDS) + 동일제품확약서 + 라벨 필요")
                return "대체불가", ""
            if not details and not missing_why:
                return v, why
            if not of_kind(details, "chem_pledge") and missing_why:
                return (None, missing_why) if v == "완전" else (v, why)
            st, swhy = chem_pledge_state(details, ours, doc_info)
            for _m in pledge_match_notes(details, ours, doc_info) + pledge_name_notes(details, doc_info):
                dnote(_m)
            if st is None:
                return None, swhy
            if st == "완전" and ghs_seen and not of_kind(details, "msds") and not of_kind_old("MSDS"):
                dnote("상세페이지에 위험 그림문자(" + ", ".join(ghs_seen) + ") 있음 → MSDS 요청 (15번·3번·9번 확인)")
                return "MSDS요청", ""
            if st == "완전" and dgtg["tg"] and of_kind(details, "msds"):
                # 유해물질 지정 품목은 MSDS + 동일제품확약서 + 라벨 세트에 화학물질첨부확약서를 '더' 받는다 (가이드 p83)
                sst, ssw = same_pledge_state(details, ours, doc_info)
                if sst == "unsure":
                    return None, ssw
                if sst != "ok":
                    dnote(f"유해물질(TG) 지정 품목은 화학물질첨부확약서를 내도 동일제품확약서가 필요 → {ssw}")
                    return "동일확약서요청", ""
            if msds_state(details)[0] not in ("비위험물", "석유류", "인화점위험") and not any(
                    d["test_result"] != "unclear" for d in of_kind(details, "dg_test")):
                dnote(swhy)
            return st, ""

        def permit_number():
            v, why = old("MD_PERMIT_CHECK")
            text = f"{blob} {env.get('sdp_text', '')} {env.get('doc_text', '')} " + " ".join(d["license_no"] for d in details)
            lic = find_license(text)
            loose = re.search(r"(수허|수인|수신|제허|제신|제인)\s*\d[\d\s\-호]{0,12}", text)
            if lic:
                v = "형식 유효"
            elif loose:
                v = "형식 불일치"
                dnote(f"허가번호가 '제허 12-345 호' 형식에 맞지 않음: {loose.group(0).strip()}", "gate_MD")
            elif missing_why:
                return None, missing_why
            elif not vision_ok:
                return None, failed["vision"]
            else:
                # 기존 엔진은 서류 판정이 '승인'이면 허가번호 없이도 유효로 봤다. 표시와 허가번호가 모두 있어야 한다 (가이드)
                v = "형식 불일치"
                dnote("의료기기 표시는 있으나 허가번호를 상세·서류에서 찾지 못함 → 허가번호 확인 요청", "gate_MD")
            if lic and md_pairs and not md_notice:
                dnote("의료기기 라벨·허가번호는 확인되나 상품정보제공고시가 의료기기 양식이 아님", "gate_MD")
                return "고시아님", ""
            return v, why

        def has_md_docs():
            """의료기기 서류가 있는가. 기존 엔진은 라벨·인증서가 있고 서류 판정이 나왔으면 무슨 서류든 '있음'으로 봤다
            (세정제의 확약서·일반 라벨도 의료기기 서류로 쳐서 오인광고 검수를 통과). 의료기기 표시나 허가번호가 있는 서류만 인정한다."""
            v, why = old("ML_REAL_MD_CHECK")
            if v != "의료기기 서류 있음":
                return v, why
            if any(d["label_md_mark"] or d["kind"] == "md_license" or find_license(d["license_no"]) for d in details) \
                    or find_license(env.get("doc_text", "")):
                return v, ""
            if missing_why and facts.get("md_item_status") != "품목아님":  # 품목이 아니면 서류와 상관없이 통과라 보류할 까닭이 없다
                return None, missing_why
            return "서류 없음", ""

        def has_mfr_report():
            v, why = old("CF_FOOD_REPORT")
            if not of_kind(details, "letter", "explain", "mfg_report"):
                if missing_why and v == "서류 완전":
                    return None, missing_why
                if v != "서류 완전" and not missing_why:
                    return "서류없음", ""  # 보관방법이 확인 안 되는데 공문·품목제조보고서가 없음 → 서류 요청
                return v, why
            st, swhy = food_doc_state(details, ours)
            dnote(swhy, "gate_CF")
            return st, ""

        def storage(node, safe_bad):
            def f():
                if bad({"storage"}):
                    return None, failed["storage"]
                if not ctx.get("storage_class"):
                    return None, "보관방법을 확인하지 못함"
                # 먹는 반려동물용: 기존 엔진은 비식품이면 보관방법이 없어도 통과시키지만, 보관방법이 확인돼야 통과
                if node == "CF_NONFOOD_STORAGE" and env.get("pet_edible") and "미기재" in str((env.get("storage") or {}).get("final_source", "")):
                    if not vision_ok:
                        return None, failed["vision"] + " (라벨 보관방법을 놓쳤을 수 있음)"
                    return "조건부", ""
                v = self.de._evaluate_condition(node, ctx)
                found_ok = v in ("APPROVE", "등록가능") and (env.get("storage") or {}).get("final_class") == "APPROVE" \
                    and not re.search(r"미기재|소스없음", str((env.get("storage") or {}).get("final_source", "")))
                if v != safe_bad and not vision_ok and not found_ok:
                    return None, failed["vision"] + " (라벨 보관방법을 놓쳤을 수 있음)"
                return v, ""
            return f

        def tf_status():
            text = f"{env['name']} {blob} {env['tags']}"
            m = TF_STRONG_RE.search(text)
            if m and not re.search(r"아님|아닙|아닌|없", text[m.end():m.end() + 12]):
                return "화약류", ""
            hint = next((w for w in ("폭죽", "불꽃놀이", "스파클라", "스파클러", "신호탄", "꽃불", "연막탄") if w in f"{env['name']} {env['tags']}"), "")
            if "꽃불류" not in cats and not hint:
                return ("비화약류", "") if vision_ok else (None, failed["vision"])
            # 단어만으로 등록불가로 하지 않고, 화약을 쓰는지 AI에게 확인한다 (공기압·종이 폭죽, LED 봉은 화약 없음)
            _tf_text, _tf_cut = ai_focus(text, FIRE_WORD_RE)  # 읽은 글자 전체, 아주 길 때만 꽃불류 단어 주변 (수정 164·170)
            if _tf_cut:
                out.setdefault("legacy", {}).setdefault("ai_input_cut", []).append("화약 사용 여부: " + _tf_cut)
            ans = self.tf_answer(env["name"], _tf_text)
            if not ans:
                return None, f"꽃불류 단어({hint or '화약류'})가 있으나 화약 사용 여부를 AI로 확인하지 못함"
            note = f"화약 사용 여부 AI 판단: {ans['kind']}" + (f" ({ans['quote'][:30]})" if ans["quote"] else "")
            out.setdefault("legacy", {})["tf_note"] = note
            if ans["kind"] in ("gunpowder", "signal_flare"):
                return "화약류", ""
            if ans["kind"] in ("no_gunpowder", "unrelated"):
                return ("비화약류", "") if vision_ok else (None, failed["vision"])
            return "확인필요", ""

        def cate5_origin():
            if sanction_hit:
                return "제재국가", ""
            if main_item:
                if known_origins:
                    return "비제재국가", ""
                if not vision_ok:
                    return None, failed["vision"]
                out.setdefault("legacy", {})["sc_note"] = f"주재료({main_item}) 원산지를 고시·상세·라벨에서 찾지 못함"
                return "확인불가", ""
            if origin or label_origins or doc_origins or other_doc_origins:
                return "비제재국가", ""
            return ("확인불가", "") if vision_ok else (None, failed["vision"])

        # 쌀·잡곡·콩은 공식 보관방법 배너가 상세에 있어야 한다 (업무 확인). 서류로 실온 보관이 확인되면 요청하지 않는다
        # 배너가 있어도 업체가 문구를 바꾼 것이면 인정하지 않는다 (수정 138)
        grain = banner_grain(env["name"])
        b_state, b_why = env.get("banner_state") or ("", "")
        put("EXC_CF_BANNER_EDIT", {"edited": True, "hold": None}.get(b_state, False), b_why)
        if b_state == "edited":
            out.setdefault("legacy", {})["banner_note"] = b_why
        if not grain or (env.get("has_banner") and b_state != "none") or env.get("doc_storage"):
            put("EXC_CF_BANNER", False)
        elif "understand" in failed:
            put("EXC_CF_BANNER", None, failed["understand"])
        elif not env["und"].get("is_food"):
            put("EXC_CF_BANNER", False)
        elif not vision_ok:
            put("EXC_CF_BANNER", None, failed["vision"] + " (보관방법 배너를 놓쳤을 수 있음)")
        else:
            put("EXC_CF_BANNER", True)
            out.setdefault("legacy", {})["banner_note"] = f"상품명 '{grain}' → 쌀·잡곡·콩인데 공식 보관방법 배너를 찾지 못함"

        # 그 자체가 의료기기인 구성품(부항기·채혈기·랜싯)은 품목마다 허가·인증·신고번호가 있어야 한다 (수정 118)
        _np = [(n.get("noticeCategoryDetailName"), n.get("content")) for n in env["s3"].get("notices") or [] if isinstance(n, dict)]
        _its = [_texts(x) for _, x in env.get("vision_pairs") or []] + [env.get("sdp_text", "")]
        part_miss, part_found = md_parts_check(env["name"], _np, _its, env.get("doc_text", ""))
        if not part_miss:
            put("EXC_MD_PART", False)
            if part_found:
                out.setdefault("legacy", {})["md_parts"] = "의료기기 구성품 번호 확인: " + ", ".join(f"{k} {v}" for k, v in part_found.items())
        elif not vision_ok:
            put("EXC_MD_PART", None, failed["vision"] + " (구성품의 허가번호를 놓쳤을 수 있음)")
        else:
            put("EXC_MD_PART", True)
            put("gate_MD", True)  # '의료기기 아님' 문구나 의약외품 표시로 대상에서 빠졌어도 다시 대상으로
            out.setdefault("legacy", {})["md_parts"] = (
                "그 자체가 의료기기인 구성품 " + ", ".join(f"'{x}'" for x in part_miss) + "에 허가·인증·신고번호가 없음"
                + (" (확인된 구성품: " + ", ".join(f"{k} {v}" for k, v in part_found.items()) + ")" if part_found else "")
                + " → '의료기기가 아닙니다' 문구나 다른 구성품의 표시로는 인정하지 않음")

        # 의료기기 구성품이 여러 개인 세트는 구성품마다 라벨이 있어야 한다 (수정 146)
        _lab, _lab_hold = [], ""
        for d in details:
            if d.get("label_md_mark") and d.get("kind") in ("label", "md_license"):
                _lab.append(" ".join(str(d.get(k) or "") for k in ("label_product", "license_no", "_name")))
        for v, x in env.get("vision_pairs") or []:
            if "medical_mark" in x and str(x.get("medical_mark")).strip().lower() not in NEGATIVE_MARKS:
                if md_label_parts(env["name"]) and not pet_only(env["name"], env.get("product_type", ""), env.get("rg_cat", "")):
                    k = self.md_label_kind(v, x)
                    if k == "real":
                        _lab.append(_texts(x))
                    elif k in (None, "unclear"):
                        _lab_hold = "의료기기 표시가 실물 라벨 사진인지 확인하지 못함"
        lab_res = md_label_count(env["name"], _its, _lab)
        if not lab_res or not lab_res["missing"]:
            put("EXC_MD_LABEL_COUNT", False)
            if lab_res:
                out.setdefault("legacy", {})["md_labels"] = f"의료기기 구성품별 라벨 확인: {md_label_count_note(lab_res)}"
        elif not vision_ok or _lab_hold or "docs" in failed:
            put("EXC_MD_LABEL_COUNT", None, (failed.get("vision") if not vision_ok else _lab_hold or failed["docs"]) + f" (구성품별 라벨 {md_label_count_note(lab_res)})")
        else:
            put("EXC_MD_LABEL_COUNT", True)
            put("gate_MD", True)
            out.setdefault("legacy", {})["md_labels"] = (
                f"의료기기 구성품 라벨 {lab_res['need']}개가 필요한데 {lab_res['have']}개만 확인 ({md_label_count_note(lab_res)}). "
                "라벨이 없는 구성품: " + ", ".join(lab_res["missing"])
                + " → 구비서류 라벨(도안 포함) 또는 상세의 실물 라벨 사진만 인정, 글자로 적은 표·의약외품은 세지 않음")

        def grain_variable_info():
            if ctx["has_variable_info"]:
                return "날짜노출", ""
            is_grain = any(w in f"{env['name']} {env['tags']}" for w in self.grain_words) and not grain_processed(env["name"])
            if is_grain and not vision_ok:
                return None, failed["vision"]
            return "해당없음", ""

        def cas_tg_result():
            stated = tg_stated(details)
            if stated:
                dnote(f"MSDS 15번 화학물질관리법: {stated}", "gate_TG")
                return "유해1%이상", ""
            msds = [p for p in env["docs"] if p.get("doc_type") == "MSDS"]
            # 나프탈렌(기준 25% 이상)은 셀러 서류·상세페이지·고시·상품명에 적힌 함량도 본다. 한 곳이라도 25% 이상이면 유해화학물질,
            # MSDS에서 함량을 못 얻었고 적힌 곳이 모두 25% 미만이면 비해당
            naph = naphthalene_stated(
                [("상품명", env["name"]), ("고시·이미지 글자", blob), ("상세페이지", sdp_plain)]
                + [(f"서류({p.get('doc_type') or '종류 모름'})", " ".join([str(p.get("summary") or "")] + [str(x) for x in p.get("key_findings") or []]
                                                                     + [f"{c.get('name') or ''} {c.get('cas') or ''} {c.get('concentration') or ''}" for c in p.get("cas_detail") or [] if isinstance(c, dict)]))
                   for p in env["docs"]]
                + [(f"서류({KIND_KO.get(d.get('kind'), d.get('kind') or '종류 모름')})", " ".join(f"{c.get('name') or ''} {c.get('cas') or ''} {c.get('percent') or ''}" for c in d.get("components") or [] if isinstance(c, dict)))
                   for d in details]
                # 성분표 칸에 '95~100'처럼 % 없이 적힌 함량
                + [("서류 성분표", f"나프탈렌 {v}%") for v in
                   [str(c.get("concentration") or "") for p in env["docs"] for c in p.get("cas_detail") or [] if isinstance(c, dict) and chem.norm_cas(c.get("cas")) == "91-20-3"]
                   + [str(c.get("percent") or "") for d in details for c in d.get("components") or [] if isinstance(c, dict) and chem.norm_cas(c.get("cas")) == "91-20-3"]
                   if re.search(r"\d", v) and "%" not in v and "ppm" not in v.lower()])
            naph_over = [x for x in naph if x[2]]
            if naph_over:
                dnote("나프탈렌 함량 확인: " + "; ".join(f"{w} '{t}'" for w, t, _ in naph_over[:3]) + " → 기준 25% 이상", "gate_TG")
                return "유해1%이상", ""
            # 서류 없이 '비해당'으로 보는 것은 TG 지정 사유가 나프탈렌뿐일 때만 (유성페인트 등 다른 TG 품목은 MSDS가 있어야 한다)
            naph_only = bool(re.search(r"TG 지정 품목 \(기타: 나프탈", str(dgtg.get("why") or ""))) and not tg_by_ghs
            if not msds and naph and naph_only and not bad({"docs"}):
                dnote("나프탈렌 함량 확인: " + "; ".join(f"{w} '{t}'" for w, t, _ in naph[:3]) + " → 기준 25% 미만 (MSDS 없이 적힌 함량으로 판단)", "gate_TG")
                return "비해당", ""
            if not msds:
                if bad({"docs"}):
                    return None, bad({"docs"})
                # 'MSDS 요청' 반려는 TG 지정 품목으로 확정됐을 때만. 품목을 모르면 확인 불가로 둔다
                return ("MSDS없음", "") if facts.get("gate_TG") is True else (None, "MSDS 없음 (TG 지정 품목인지 확정 못 함)")
            # 물질별 혼합물 함량기준으로 본다 (화학물질 목록: rules/chem_substances.json). 기존에는 모든 규제물질을 1%로 봤고,
            # 서류를 AI가 통째로 읽은 경우 조회 결과가 비어 규제물질이 있어도 '비해당'이 됐다 → 번호를 여기서 직접 조회한다
            if not chem.load():
                return None, "화학물질 목록 파일(rules/chem_substances.json)을 읽지 못함"
            comps = {}  # CAS 번호 → 함량 원문
            for p in msds:
                for c in p.get("cas_numbers") or []:
                    if chem.norm_cas(c):
                        comps.setdefault(chem.norm_cas(c), "")
                for c in p.get("cas_detail") or []:
                    if isinstance(c, dict) and chem.norm_cas(c.get("cas")):
                        comps[chem.norm_cas(c.get("cas"))] = str(c.get("concentration") or "") or comps.get(chem.norm_cas(c.get("cas")), "")
            for d in of_kind(details, "msds"):
                for c in d.get("components") or []:
                    if chem.norm_cas(c["cas"]):
                        comps[chem.norm_cas(c["cas"])] = c["percent"] or comps.get(chem.norm_cas(c["cas"]), "")
            if not comps:
                # 번호 칸이 모두 비었거나 '영업비밀'이면 유해성 없는 물질로 보고 추가 서류 없이 진행한다 (가이드 p85)
                rows = [str(c.get("cas") or "").strip() for d in of_kind(details, "msds") for c in d.get("components") or []]
                if rows and all(CAS_NONE_RE.fullmatch(x) for x in rows) and not bad({"docs"}):
                    dnote("MSDS 3번 성분의 CAS 번호가 모두 " + "·".join(dict.fromkeys(x or "빈칸" for x in rows)) + " → 유해성 없는 물질로 보고 진행", "gate_TG")
                    return "비해당", ""
                return None, "MSDS에서 CAS 번호를 읽지 못함"
            shown, hits, unsure = [], [], []
            for cas, text in comps.items():
                info = chem.lookup(cas)
                desc = chem.describe(info)
                if desc:
                    shown.append(desc + (f" / 함량 '{text[:20]}'" if text and info["limits"] else ""))
                for lim in (info or {}).get("limits") or []:
                    over = chem.over_limit(_percent_of(text), lim)
                    who = f"{info['name'] or cas}({cas})" if info["name"] else cas
                    if over is None:
                        unsure.append(f"{who} {lim[0]}(기준 {lim[1]:g}% {lim[2]})" if lim[1] is not None else f"{who} {lim[0]}")
                    elif over:
                        hits.append(f"{who} 함량 '{text[:20]}' → {lim[0]} 기준 {lim[1]:g}% {lim[2]}")
            if shown:
                dnote("MSDS 성분 조회(목록에 표시가 있는 것만): " + "; ".join(shown[:8]) + (f" 외 {len(shown) - 8}건" if len(shown) > 8 else ""), "gate_TG")
            if hits:
                dnote("물질별 함량기준에 해당: " + "; ".join(hits[:4]), "gate_TG")
                return "유해1%이상", ""
            if unsure and naph and all("91-20-3" in u for u in unsure):
                dnote("MSDS에서 나프탈렌 함량을 읽지 못해 다른 자료로 확인: " + "; ".join(f"{w} '{t}'" for w, t, _ in naph[:3]) + " → 기준 25% 미만", "gate_TG")
                unsure = []
            if unsure:
                return None, "규제물질이 있는데 함량을 읽지 못함: " + "; ".join(unsure[:3])
            return ("비해당", "") if not bad({"docs"}) else (None, bad({"docs"}))

        def hpg_cert_pressure():
            certs = [p for p in env["docs"] if p.get("doc_type") == "고압가스확인서"]
            gc = of_kind(details, "gas_cert")
            if gc:
                st, why = gas_cert_state(gc[0], ours)
                dnote(why, "gate_HPG_CERT")
                return ("압력초과" if any(p.get("is_drop") for p in certs) else st), ""
            if not certs:
                return None, bad({"docs"}) or "고압가스확인서 없음"
            c = certs[0]
            if c.get("is_drop"):
                return "압력초과", ""
            pv, gas = c.get("pressure_val"), c.get("gas_type") or ""
            if (c.get("is_not_hpg") and c.get("detail_reason")) or (
                    isinstance(pv, (int, float)) and pv > 0
                    and (("압축" in gas and pv < 1.0) or ("액화" in gas and pv < 0.2))):
                return "비고압가스", ""
            return None, "고압가스확인서 내용으로 판단 불가 (상용압력 또는 사유 미확인)"

        special = {
            "seller_cancel": seller_cancel, "sdp_quality": sdp_quality, "label_hazard_mark": label_hazard_mark,
            "label_medical": label_medical, "dg_verdict": dg_verdict, "fire_ext_weight": fire_ext_weight, "is_axial_type": axial_type,
            "storage_class": storage("CF_STORAGE_CHECK", "DROP"),
            "nonfood_storage_class": storage("CF_NONFOOD_STORAGE", "등록불가"),
            "tf_status": tf_status, "cate5_origin": cate5_origin, "grain_variable_info": grain_variable_info,
            "cas_tg_result": cas_tg_result, "hpg_cert_pressure": hpg_cert_pressure,
            "hazard_test_result": hazard_test_result, "msds_section15": msds_section15, "msds_section9": msds_section9,
            "pledge_check": pledge_check, "permit_number": permit_number, "has_mfr_report": has_mfr_report, "has_md_docs": has_md_docs,
            "kfi_result": kfi_result,
        }

        for field in spec.get("present", {}):
            v = ctx.get(field)
            if v in (None, "", [], {}) and bad({"understand"}):
                put(field, None, bad({"understand"}))
            else:
                facts[field] = v  # None도 '확인했고 없음'으로 기록

        for field, info in spec.get("switch", {}).items():
            if field in special:
                put(field, *special[field]())
                continue
            vals, why = set(), ""
            for node in info["nodes"]:
                if node not in NODES:
                    why = "기존 엔진에 이 값을 계산하는 코드가 없음"
                    break
                deps, default = NODES[node]
                v = self.de._evaluate_condition(node, ctx)
                if v == default and bad(deps):
                    why = bad(deps)
                    break
                if v == default and node in DOC_FALLBACK and DOC_FALLBACK[node] in " ".join(ctx["doc_types"]):
                    why = f"{DOC_FALLBACK[node]}는 있는데 기존 엔진이 내용을 판단하지 못함"
                    break
                vals.add(v)
            if why or len(vals) != 1 or vals & {"", None}:
                put(field, None, why or f"기존 엔진 값이 비었거나 노드마다 다름: {sorted(map(str, vals))}")
            else:
                put(field, vals.pop())

        said_not = bool(NOT_DEVICE_RE.search(" ".join([env["vision_text"], env.get("sdp_text", "")]
                                                      + [str(x.get("not_medical_quote") or "") for x in env["vision"]])))
        if said_not:
            out.setdefault("legacy", {})["md_solemn"] = "상세페이지에 '의료기기 아님' 표현 있음"
        for cid in spec.get("checks", {}):
            if cid not in CHECKS:
                put(cid, None, "기존 엔진에 이 체크항목 판단 코드가 없음")
            else:
                found = self.de._evaluate_check_any([{"id": cid}], ctx)
                # 기존 엔진은 '의료기기가 아닌/아닙니다'만 찾는다. '아니다·아님' 같은 다른 표현도 소명으로 인정한다
                if cid in ("CHK_SOLEMN_SDP", "CHK_SOLEMN_VISION") and said_not:
                    found = True
                positive(cid, found, CHECKS[cid])

        name_tags = f"{env['name']} {env['tags']}"
        for eid, info in spec.get("exceptions", {}).items():
            old = bool(self.de._match_exception({"condition": info.get("condition", "")}, ctx))
            if eid == "EXC_DG_NO_PLEDGE":
                positive(eid, old or nico or any(w in env["name"] for w in PLEDGE_BLOCK_WORDS), {"understand"})
            elif eid == "EXC_HPG_LIGHTER":
                gas_free = "_lighter_gas_free" in cats
                by_name = "라이터" in env["name"] and ("가스" in env["name"] or "_lighter_gas" in cats)
                # 라이터로 볼 근거가 하나도 없으면 이미지를 덜 읽었어도 '라이터 아님'으로 확정한다
                # (작업자 대조: 향수 공병·스프레이가 이미지 1장 미판독으로 라이터 예외 보류가 되던 문제)
                lighterish = any(w in f"{env['name']} {env['tags']} {env.get('ptype', '')} {env['vision_text']}" for w in ("라이터", "토치", "점화기", "lighter", "Lighter")) \
                    or any(c.startswith("_lighter") for c in cats)
                positive(eid, (old or by_name) and not gas_free, {"understand", "vision"} if lighterish else set())
            elif eid == "EXC_CAS_NONE":
                positive(eid, old, {"docs"})
            elif eid == "EXC_MD_COMPONENT":
                _gtext = f"{env['name']}\n" + "\n".join(_its)
                gift = gift_device(_gtext)
                owner = gift_owner(_gtext, gift) if gift else ""
                pet_why = pet_only(env["name"], env.get("product_type", ""), env.get("rg_cat", ""))
                if gift and owner == "pet":  # 동물용 기기는 의료기기 검수 대상이 아니다 (수정 140)
                    put(eid, False)
                    out.setdefault("legacy", {})["md_gift"] = f"증정품 '{gift}'은 동물용 → 의료기기 확인 대상 아님"
                elif gift and pet_why and not owner:
                    put(eid, None, f"동물 전용 상품의 증정품 '{gift}'이 동물용인지 사람용인지 적혀 있지 않음 → 사람용이면 의료기기 확인 필요")
                elif gift and not find_license(f"{blob} {env.get('sdp_text', '')} {env.get('doc_text', '')}"):
                    put(eid, True)
                    put("gate_MD", True)
                    out.setdefault("legacy", {})["md_gift"] = f"증정·사은품에 의료기기가 있음: '{gift}' → 허가·인증·신고번호 확인 요청"
                elif any(w in name_tags for w in GIFT_WORDS):
                    put(eid, None, "상품명에 증정/사은품/구성품 문구가 있음. 구성품에 의료기기가 있는지는 사람이 확인")
                elif not env["name"]:
                    put(eid, None, "상품명 없음")
                else:
                    put(eid, False)
            elif eid in ("EXC_MD_PART", "EXC_MD_LABEL_COUNT"):
                pass  # 위에서 이미 판단했다 (수정 118, 146)
            else:
                put(eid, None, "기존 엔진이 이 예외를 판단하지 않음")
        # 제출한 라벨이 이 옵션·제품 라인의 것인지 (수정 138). 라벨이 판정에 쓰이는 유형(위험물·유해화학물질·의료기기)일 때만 본다
        need = (facts.get("gate_DG") is True and facts.get("dg_verdict") == "REJECT") or facts.get("gate_TG") is True
        if (need or facts.get("gate_MD") is True) and labels_of(details):
            v, why, lines = self.label_match(env, env["viid"], color=need)
            if v is not False and missing_why:
                v, why = None, f"{why}. {missing_why}"
            put("EXC_LABEL_MATCH", v, why)
            for k, x in (("label_match", why), ("label_lines", lines), ("label_options", getattr(self, "_family_notes", {}).get(env["viid"], ""))):
                if x:
                    out.setdefault("legacy", {})[k] = x
        else:
            put("EXC_LABEL_MATCH", False)
        # 서류의 '의료기기 아님' 문장도 소명으로 인정한다
        if any(d["not_medical_quote"] and NOT_DEVICE_RE.search(d["not_medical_quote"]) for d in details) and "CHK_SOLEMN_DOC" in spec.get("checks", {}):
            facts["CHK_SOLEMN_DOC"] = True
            unknown.pop("CHK_SOLEMN_DOC", None)
        # 고압가스 라벨 문구(용기제조자·충전가스명·자체검사필 등)가 2개 이상이거나, 고압가스 대기열에서 1개라도 있으면 대상으로 본다
        phrases = hpg_phrases(f"{blob} {env['tags']}")
        seen_can = any(x.get("aerosol_can") is True or str(x.get("spray_device") or "").lower() == "aerosol_valve" for x in env["vision"])
        if "소화기" not in env["name"] and (len(phrases) >= 2 or (phrases and "고압가스" in str(env.get("rg_cat") or ""))):
            for k, val in (("hpg_status", "에어로졸/라이터/가스"), ("gate_HPG", True), ("hpg_plain_container", False)):
                facts[k] = val
                unknown.pop(k, None)
            hpg_decision = "drop"
            out.setdefault("legacy", {})["hpg_note"] = "고압가스 라벨 문구 확인: " + ", ".join(phrases)
        elif env.get("hpg_suspect"):
            decision, why = hpg_container(env["vision"], f"{env['name']} {blob} {env['tags']} {re.sub(r'<[^>]+>', ' ', env.get('sdp_text', ''))}",
                                          env.get("attrs_text", ""), env.get("doc_text", ""), env["ghs_types"])
            if str(env.get("hpg_suspect") or "").startswith("분사제로 뿜는 캔 제품"):
                decision, why = "drop", "우레탄폼은 캔 안의 분사제(가스)로 뿜어내는 제품 → 고압가스 대상 (수정 172)"
            elif env.get("gas_mark_two"):  # AI와 도형 검사가 모두 가스실린더 그림문자를 봄
                decision, why = "drop", "가스실린더 그림문자 확인 (AI와 도형 검사 모두) → 고압가스 대상"
            elif env.get("gas_mark") and decision != "drop":
                decision, why = "hold", "가스실린더 그림문자가 보임 (AI 판독). 맞으면 고압가스 등록불가이므로 그림을 확인"
            if failed.get("vision") and decision == "hold":
                why += f" ({failed['vision']})"
            hpg_decision, hpg_why = decision, why
            for k in ("hpg_status", "gate_HPG", "hpg_plain_container"):
                unknown.pop(k, None)
            facts["gate_HPG"], facts["hpg_plain_container"] = True, decision == "pass"
            facts["hpg_status"] = {"drop": "에어로졸/라이터/가스", "request": "에어로졸_가스없음"}.get(decision, "비대상")
            out.setdefault("legacy", {})["hpg_note"] = f"{why} [확인한 이유: {env['hpg_suspect']}]"
        elif "_hpg_no_gas" in cats and seen_can and facts.get("hpg_status") in (None, "비대상") and "hpg_status" not in unknown:
            # 에어로졸 캔 모양인데 AI가 '가스 없음'으로 읽음 → 통과시키지 않고 소명을 요청한다
            facts["hpg_status"], facts["gate_HPG"] = "에어로졸_가스없음", True
            unknown.pop("gate_HPG", None)
            out.setdefault("legacy", {})["hpg_note"] = "에어로졸 용기 모양인데 가스 미사용으로 읽힘 → 에어로졸/분무기형 확인 요청"
        # 고압가스 근거가 엇갈리면 등록불가로 확정하지 않고 사람 확인으로 넘긴다
        if hpg_decision == "hold":
            facts.pop("hpg_status", None)
            unknown["hpg_status"] = hpg_why
        # 사람이 먹는 식품인지 반려동물용인지 알 수 없으면 식품 여부를 확정하지 않는다
        if env.get("pet_unsure"):
            facts.pop("is_food", None)
            unknown["is_food"] = "식품 여부 확인 필요: " + env["pet_unsure"]
        # 동물 전용 상품은 의료기기·의료기기 오인광고 검수 대상이 아니다 (수정 140). 증정품이 사람용 의료기기일 때만 남긴다
        pet_why, pet_gift_hold = pet_only(env["name"], env.get("product_type", ""), env.get("rg_cat", "")), ""
        if pet_why and facts.get("EXC_MD_COMPONENT") is not True:
            # 증정품이 누구 것인지 모르면 의료기기 검수 전체가 아니라 그 한 가지만 사람 확인으로 올린다
            pet_gift_hold = unknown.get("EXC_MD_COMPONENT", "") if "증정품" in str(unknown.get("EXC_MD_COMPONENT", "")) else ""
            for k in ("gate_MD", "gate_ML", "gate_MDI", "gate_MD_LICENSE", "EXC_MD_PART", "EXC_MD_LABEL_COUNT", "EXC_MD_NOTICE_CHANGE", "EXC_MD_COMPONENT"):
                if k in facts or k in unknown:
                    facts[k] = False
                    unknown.pop(k, None)
            facts["md_item_status"] = "품목아님"  # 효능 문구가 있어 오인광고 검수에 들어가도 품목이 아니라서 통과
            unknown.pop("md_item_status", None)
            lg = out.setdefault("legacy", {})
            lg["md_scope"] = f"동물 전용 상품({pet_why}) → 의료기기·오인광고 검수 대상 아님"
            for k in ("md_parts", "md_labels", "word_note"):
                lg.pop(k, None)
        pairs = [(n.get("noticeCategoryDetailName"), n.get("content")) for n in env["s3"].get("notices") or [] if isinstance(n, dict)]
        out["holds"] = component_watch(env["name"], watch_text(pairs, env["vision_text"], env["tags"]), facts, judge=judge)
        if pet_gift_hold:
            out["holds"]["MD_ROOT"] = pet_gift_hold


_DOC_IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "bmp"}
_DOC_FILE_EXT = {"hwp", "hwpx", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "zip", "tif", "tiff", "heic", "txt", "csv"}
_DOC_VALUE_KO = {"seal": {"stamp": "도장 있음", "signature": "자필 서명만 있음", "none": "없음", "unclear": "확인 못 함"},
                 "pages_complete": {"yes": "전체 쪽 있음", "no": "일부 쪽만 있음"},
                 "test_result": {"dangerous": "위험물", "non_dangerous": "비위험물"},
                 "label_kind": {"real": "실물 라벨 사진", "design": "인쇄용 도안"}}
_DOC_FIELD_KO = (("seal", "직인"), ("pages_complete", "페이지"), ("ids", "서류에 적힌 상품 번호"), ("product_names", "서류의 제품명"),
                 ("maker", "제조·수입사"), ("seller", "판매자"), ("issuer", "발행처"),
                 ("msds15_dg_text", "MSDS 15번 위험물안전관리법"), ("chem_law_text", "MSDS 15번 화학물질관리법"),
                 ("flash_text", "MSDS 9번 인화점"), ("test_result", "위험물 판정 결과"), ("pressure_text", "상용압력"),
                 ("gas_reason", "고압가스가 아닌 사유"), ("label_kind", "라벨 종류"), ("license_no", "허가·인증·신고 번호"),
                 ("label_product", "라벨의 제품명"), ("label_origin", "라벨의 원산지"), ("ext_maker", "소화기 업체명"), ("ext_type", "소화기 유형"),
                 ("ext_approval_no", "형식승인번호"), ("ext_agent_weight", "소화약제 중량"),
                 ("room_temp_quote", "실온 보관 문구"), ("not_medical_quote", "의료기기 아님 문구"))
_DOC_PARSE_KO = (("summary", "요약"), ("product_name", "제품명"), ("key_findings", "주요 내용"), ("hazard_info", "유해·위험 정보"),
                 ("storage", "보관방법"), ("text", "서류 글자"), ("raw_text", "서류 글자"), ("content", "서류 글자"))


IMAGE_VIEW_MAX = 6000  # 이미지 한 장에서 화면에 넘기는 글자 수 (아주 긴 표는 잘라서 넘긴다)


def image_view_rows(env, base=""):
    """단건 화면에서 '제대로 읽고 판별했는지' 확인할 자료: 이미지마다 원본 주소와 읽은 글자, 상세페이지 글, 고시정보.

    → {"total": 전체 장수, "rows": [{"label", "text", "storage", "read", "src"}], "texts": [{"label", "text"}]}
    rows에는 읽지 못한 이미지도 넣는다 (read=False, 글자 없음) — 사람이 원본을 보고 직접 확인하도록.
    src: 이미지 원본 주소. 상품 데이터의 이미지 경로에 기존 엔진 설정의 이미지 주소 앞부분(base)을 붙인다 (주소는 저장소에 적지 않음).
    화면이 기존 엔진의 이미지 분석 목록(블록마다 첫 장만)을 그려도, 판정에 실제로 쓴 글자는 여기에 전부 있다."""
    s3 = env.get("s3") or {}
    names = _image_labels(s3)
    read = []  # [(찾을 열쇠들, 줄)]
    for v, x in env.get("vision_pairs") or []:
        label = names.get(v.get("hash")) or names.get(_tail(v.get("cdn_path") or v.get("cdn"))) or "이미지"
        t = x.get("texts") or []
        text = "\n".join(str(s) for s in (t if isinstance(t, list) else [t]) if str(s).strip())
        storage = next((str(x[k]) for k in ("storage", "storage_method", "storage_instructions")
                        if isinstance(x.get(k), str) and x[k].strip()), "")
        if len(text) > IMAGE_VIEW_MAX:
            text = text[:IMAGE_VIEW_MAX] + f"\n… (뒤 {len(text) - IMAGE_VIEW_MAX}자 줄임)"
        keys = {k for k in (v.get("hash"), _tail(v.get("cdn_path") or v.get("cdn"))) if k}
        read.append((keys, {"label": label, "text": text, "storage": storage, "read": True, "src": "", "seen": _seen_in_image(x)}))

    def src_of(p):
        p = str(p or "")
        return p if p.startswith("http") else (base + p.lstrip("/")) if base and p else ""

    rows = []
    for p in _image_paths(s3) if s3 else []:
        label = names.get(_tail(p)) or names.get(hashlib.md5(p.encode()).hexdigest()) or "이미지"
        keys = {_tail(p), hashlib.md5(p.encode()).hexdigest()}
        hit = next((i for i, (k, _) in enumerate(read) if k & keys), None)
        r = read.pop(hit)[1] if hit is not None else {"label": label, "text": "", "storage": "", "read": False, "src": ""}
        r["src"] = src_of(p)
        if not r["read"] and (env.get("img_why") or {}).get(p):
            r["why"] = env["img_why"][p]
        rows.append(r)
    rows += [r for _, r in read]  # 경로 목록에 없던 이미지(드묾)도 빠뜨리지 않는다

    def order(r):
        m = re.match(r"(대표·추가|상세) 이미지 (\d+)번째", r["label"])
        return (0 if m and m.group(1) != "상세" else 1, int(m.group(2))) if m else (2, 0)
    rows.sort(key=order)
    texts = [{"label": "상세페이지 글", "text": _cut_view(re.sub(r"<[^>]+>|&nbsp;", " ", t))} for t in _sdp_texts(s3) if str(t).strip()]
    texts += [{"label": f"고시정보 '{n.get('noticeCategoryDetailName') or '항목'}'", "text": _cut_view(n["content"])}
              for n in s3.get("notices") or [] if isinstance(n, dict) and str(n.get("content") or "").strip()]
    attrs = [f"{a.get('attributeName') or '속성'}: {a.get('attributeValue') or ''}" for a in s3.get("attrs") or [] if isinstance(a, dict)]
    if attrs:
        texts.append({"label": "상품 속성", "text": _cut_view("\n".join(attrs))})
    if str(env.get("tags") or "").strip():
        texts.append({"label": "검색 태그", "text": _cut_view(env["tags"])})
    di = env.get("doc_info") or {}
    info = [["상품명", env.get("name")], ["판매자가 등록한 상품명", next((n for n in di.get("names") or [] if n != env.get("name")), "")],
            ["제조사", di.get("maker")], ["판매자명", di.get("seller")],
            ["상품 번호 (서류 대조에 쓴 것)", ", ".join(dict.fromkeys(str(x) for x in env.get("ours") or []))]]
    return {"total": len(_image_paths(s3)) if s3 else len(rows), "rows": rows, "texts": texts,
            "info": [[k, str(v)] for k, v in info if str(v or "").strip()], "lookup": env.get("lookup") or [], "match": env.get("doc_match") or []}


_SEEN_SPRAY = {"aerosol_valve": "에어로졸 밸브", "finger_pump": "손가락 펌프", "trigger": "방아쇠식 분무기", "dropper": "스포이드"}
_SEEN_BODY = {"metal": "금속 용기", "clear": "속이 비치는 병", "plastic": "플라스틱 병"}


def _seen_in_image(x):
    """이미지 AI가 글자 말고 그림에서 본 것 → [[항목, 답]]. 판정에 쓰이는 항목만. 본 것이 없으면 []."""
    out = []
    for key, ko in (("product_summary", "무슨 상품으로 보았나"), ("not_medical_quote", "의료기기 아님 문구")):
        if isinstance(x.get(key), str) and x[key].strip():
            out.append([ko, x[key].strip()[:300]])
    ghs = x.get("ghs_types")
    if isinstance(ghs, list) and ghs:
        out.append(["위험 그림문자(GHS)", ", ".join(GHS_KO.get(str(g), str(g)) for g in ghs)])
    if x.get("spray_device") in _SEEN_SPRAY:
        out.append(["분사 장치", _SEEN_SPRAY[x["spray_device"]]])
    if x.get("aerosol_can") is True:
        out.append(["에어로졸 캔", "예"])
    if x.get("gas_marking") is True:
        out.append(["가스·가압 용기 표기", "있음"])
    if x.get("container_body") in _SEEN_BODY:
        why = str(x.get("container_why") or "").strip()
        out.append(["용기 몸통", _SEEN_BODY[x["container_body"]] + (f" ({why})" if why else "")])
    return out


def _cut_view(text):
    text = re.sub(r"[ \t]+", " ", str(text or "")).strip()
    return text if len(text) <= IMAGE_VIEW_MAX else text[:IMAGE_VIEW_MAX] + f" … (뒤 {len(text) - IMAGE_VIEW_MAX}자 줄임)"


NET_ERR_RE = re.compile(r"Connect|Timeout|TimedOut|Reset|RemoteProtocol|RemoteDisconnected|BrokenPipe|IncompleteRead|ServerError|ServiceUnavailable|EOF|\b(429|500|502|503|504)\b", re.I)


def net_retry(fn, tries=3, wait=2.0, sleep=None):
    """연결이 끊기거나 서버가 잠깐 못 받는 오류면 잠시 쉬고 다시 부른다 (수정 196). 다른 오류는 바로 올린다."""
    for k in range(tries):
        try:
            return fn()
        except Exception as e:
            if k == tries - 1 or not NET_ERR_RE.search(type(e).__name__ + " " + str(e)[:200]):
                raise
            (sleep or time.sleep)(wait * (k + 1))


def doc_view_type(path):
    """화면에서 어떻게 보여 줄지: "image"(그림으로) | "pdf"(PDF 보기로) | "file"(내려받기만)."""
    ext = str(path).rsplit(".", 1)[-1].lower() if "." in str(path).replace("\\", "/").rsplit("/", 1)[-1] else ""
    return "image" if ext in _DOC_IMAGE_EXT else "file" if ext in _DOC_FILE_EXT else "pdf"


def _doc_ok(d):
    """서류 읽기 결과가 쓸 만한가 (실패 표시나 빈 결과가 아닌가)."""
    p = d.get("parse") if isinstance(d, dict) else None
    return isinstance(p, dict) and bool(p) and not p.get("parse_error")


_DOC_TITLES = (("안전기준 적합확인 신고증명서", r"안전\s*기준\s*적합\s*확인\s*신고\s*증명서"), ("생활화학제품 확인결과서", r"안전\s*확인\s*대상\s*생활\s*화학\s*제품\s*확인\s*결과서"))


def doc_match_lines(details, ours, doc_info):
    """확약서를 상품 조회 값과 코드로 대조한 결과 줄 (수정 120·126의 대조). 기존 판정은 위험물 서류 갈래에 들어갔을 때만 이 대조를 했다.
    신규 방식도 쓸 수 있게 서류가 있으면 늘 만들어 둔다 (수정 216). 실패해도 판정을 막지 않는다."""
    try:
        return list(dict.fromkeys(pledge_match_notes(details, [x for x in ours if x], doc_info) + pledge_name_notes(details, doc_info)))
    except Exception:
        return []


def chem_lines(details, docs):
    """MSDS 3번 성분의 CAS 번호를 화학물질 목록에서 찾아 함량을 물질별 기준과 견준 줄 (가이드 84~89쪽). 기존 판정의 유해화학 갈래와 같은 조회다.
    신규 방식도 쓸 수 있게 MSDS가 있으면 늘 만든다 (수정 217). AI를 부르지 않는다."""
    try:
        comps, blanks = {}, []
        for p in docs or []:
            if not isinstance(p, dict) or p.get("doc_type") != "MSDS":
                continue
            for c in p.get("cas_numbers") or []:
                if chem.norm_cas(c):
                    comps.setdefault(chem.norm_cas(c), "")
            for c in p.get("cas_detail") or []:
                if isinstance(c, dict) and chem.norm_cas(c.get("cas")):
                    comps[chem.norm_cas(c.get("cas"))] = str(c.get("concentration") or "") or comps.get(chem.norm_cas(c.get("cas")), "")
        for d in of_kind(details or [], "msds"):
            for c in d.get("components") or []:
                if chem.norm_cas(c.get("cas")):
                    comps[chem.norm_cas(c["cas"])] = str(c.get("percent") or "") or comps.get(chem.norm_cas(c["cas"]), "")
                else:
                    blanks.append(str(c.get("cas") or "").strip())
        alc = alcohol_line(comps)
        if not comps:
            if blanks and all(CAS_NONE_RE.fullmatch(x) for x in blanks):
                return ["MSDS 성분 조회: CAS 번호가 모두 " + "·".join(dict.fromkeys(x or "빈칸" for x in blanks)) + " → 유해성 없는 물질로 보고 진행 (가이드 85쪽)"]
            return []
        if not chem.load():
            return ["MSDS 성분 조회: 화학물질 목록 파일을 읽지 못해 조회하지 못함"]
        out, plain, absent = [], 0, []
        for cas, text in comps.items():
            info = chem.lookup(cas)
            if not info:
                absent.append(cas)
                continue
            if not info["limits"]:
                plain += 1
                continue
            who = f"{info['name']}({cas})" if info["name"] else cas
            for lim in info["limits"]:
                over = chem.over_limit(_percent_of(text), lim)
                rule = f"{lim[0]} 기준 {lim[1]:g}% {lim[2]}" if lim[1] is not None else f"{lim[0]} (기준 숫자 없음)"
                out.append(f"{who}: {rule}, MSDS 함량 '{text[:20] or '안 적힘'}' → " + ("함량을 읽지 못해 견주지 못함" if over is None else "기준에 해당 (유해화학물질)" if over else "기준 미만 (해당 아님)"))
        tail = [f"규제 함량기준이 없는 성분 {plain}개"] if plain else []
        tail += [f"목록에 없는 번호 {len(absent)}개 ({', '.join(absent[:4])})"] if absent else []
        return ["MSDS 성분 조회(화학물질 목록, 성분 " + str(len(comps)) + "개): " + ("; ".join(out[:8]) if out else "함량기준이 걸린 성분 없음") + (" / " + ", ".join(tail) if tail else "")] + alc
    except Exception:
        return []


# 물에 녹는 인화성 액체 가운데 생활 제품에 흔한 것 (체크리스트 1단계의 '알코올류, 수용성 인화성액체 50% 초과'를 셈하는 데 쓴다)
ALCOHOL_CAS = {"64-17-5": "에탄올", "67-63-0": "이소프로판올", "67-56-1": "메탄올", "71-23-8": "프로판올", "67-64-1": "아세톤"}


def alcohol_line(comps):
    """MSDS 성분({CAS: 함량 원문})에서 알코올류·수용성 인화성 액체의 함량을 더해 50%를 넘는지 (수정 218). 그런 성분이 없으면 []."""
    mine = [(ALCOHOL_CAS[c], t, _percent_of(t)) for c, t in (comps or {}).items() if c in ALCOHOL_CAS]
    if not mine:
        return []
    shown = ", ".join(f"{n} '{t[:20] or '안 적힘'}'" for n, t, _ in mine)
    if any(p is None for _, _, p in mine):
        known = sum(p for _, _, p in mine if p is not None)
        return [f"알코올류·수용성 인화성 액체 함량(MSDS 3번): {shown} → " + ("읽힌 것만으로 50% 초과" if known > 50 else "함량을 읽지 못한 성분이 있어 50% 초과인지 견주지 못함")]
    total = sum(p for _, _, p in mine)
    return [f"알코올류·수용성 인화성 액체 함량(MSDS 3번): {shown} → 합계 최대 {total:g}%, " + ("50% 초과" if total > 50 else "50% 이하")]


def doc_title_kind(text):
    """읽은 글에 제목이 그대로 적힌 서류는 그 이름으로 부른다 (수정 212). 생활화학제품 서류가 '품목제조보고서', '성적서'로 불려
    식품 서류나 위험물판정시험결과서로 잘못 읽히는 것을 막는다. 화면의 서류 이름과 신규 방식 자료에만 쓰고 기존 판정이 쓰는 값은 건드리지 않는다."""
    for name, pat in _DOC_TITLES:
        if re.search(pat, str(text or "")):
            return name
    return ""


def doc_view_rows(docs, want, detail_by_no, whys=None):
    """단건 화면의 구비서류 칸에 쓸 목록. 서류 번호는 판정 이유의 '구비서류 N번'과 같다.

    읽지 못한 서류도 원본은 볼 수 있게 넣는다 (read=False). fields: [[항목 이름, 읽은 글자]]."""
    names = {str(p): str(label or "") for p, label in want}
    rows, seen, last = [], set(), 0
    for no, d in enumerate(docs or [], 1):
        last = no
        if not isinstance(d, dict):
            continue
        path = str(d.get("path") or "")
        seen.add(path)
        parse = d.get("parse") if isinstance(d.get("parse"), dict) else {}
        read = bool(parse) and not parse.get("parse_error")
        detail = detail_by_no.get(no) or {}
        fields, used = [], set()
        for key, label in _DOC_PARSE_KO if read else ():
            v = parse.get(key)
            v = "\n".join(f"- {x}" for x in v if str(x).strip()) if isinstance(v, list) else str(v or "").strip()
            if v and v not in used:
                used.add(v)
                fields.append([label, v])
        for key, label in _DOC_FIELD_KO:
            v = detail.get(key)
            v = ", ".join(str(x) for x in v) if isinstance(v, list) else _DOC_VALUE_KO.get(key, {}).get(v, "") if key in _DOC_VALUE_KO else str(v or "")
            if key == "seal" and v == "확인 못 함" and detail.get("kind") not in ("chem_pledge", "same_pledge", "letter", "explain"):
                continue  # 직인을 보지 않는 서류(MSDS·라벨 등)에는 적지 않는다
            if v:
                fields.append([label, v])
        if detail.get("_more"):
            fields.append(["같은 파일에 든 서류", ", ".join(KIND_KO.get(x["kind"], "기타") for x in detail["_more"])])
        kind = KIND_KO.get(detail.get("kind"), "") or str(parse.get("doc_type") or "")
        kind = doc_title_kind(" ".join(str(v) for _, v in fields)) or kind
        note = ("" if read else "서류를 읽지 못함" + (f": {str(parse.get('parse_error'))[:80]}" if parse.get("parse_error") else "")) \
            or ("" if detail else "항목별(직인·상품 번호 등) 판독은 하지 못함") \
            or ("파일을 직접 읽지 못해 추출된 글자로만 판독 (직인·페이지는 확인 못 함)" if detail.get("_from_text") else "")
        rows.append({"no": no, "path": path, "name": path.replace("\\", "/").rsplit("/", 1)[-1], "label": names.get(path, ""),
                     "kind": kind, "type": doc_view_type(path), "read": read, "note": note, "fields": fields})
    for path, label in want:
        if str(path) not in seen:
            last += 1
            seen.add(str(path))
            rows.append({"no": last, "path": str(path), "name": str(path).replace("\\", "/").rsplit("/", 1)[-1], "label": str(label or ""),
                         "kind": "", "type": doc_view_type(path), "read": False,
                         "note": "서류를 읽지 못함: " + ((whys or {}).get(str(path)) or "판독 결과 없음"), "fields": []})
    return rows


def _doc_path_list(s3_data):
    """첨부 서류 경로와 이름 목록 (기존 엔진 ensure_doc_parsed 와 같은 순서·기준)."""
    out = []
    for d in (s3_data or {}).get("required_docs") or []:
        if isinstance(d, dict) and d.get("documentPath"):
            out.append((str(d["documentPath"]), d.get("templateName", "")))
    for c in (s3_data or {}).get("certifications") or []:
        for a in (c or {}).get("certificationAttachments") or []:
            ap = (a or {}).get("path") or (a or {}).get("documentPath") or ""
            if ap:
                out.append((str(ap), "인증첨부"))
    return out


def _doc_count(s3_mod, s3_data):
    fn = getattr(s3_mod, "extract_doc_paths", None)
    if fn is not None:
        try:
            return len(fn(s3_data))
        except Exception:
            pass
    n = len(s3_data.get("required_docs") or [])
    for c in s3_data.get("certifications") or []:
        n += len((c or {}).get("certificationAttachments") or [])
    return n


def _all_fact_keys(spec):
    keys = set(spec.get("present", {})) | set(spec.get("switch", {}))
    return keys | set(spec.get("checks", {})) | set(spec.get("exceptions", {})) | set(GATES) | {"md_item_status", "EXC_MD_LABEL_COUNT", "EXC_MD_NOTICE_CHANGE", "EXC_CF_BANNER", "EXC_CF_BANNER_EDIT", "EXC_LABEL_MATCH", "EXC_MD_PART"} \
        | {oos_key(r) for r in load_out_of_scope()}


VIID_COLS = ("viid", "vendor item id", "vendor_item_id", "vendoritemid")
RESULT_COLS = ("kanban판정", "kanban", "판정결과", "result", "작업결과", "2차 작업결과", "1차 작업결과")
REASON_COLS = ("kanban사유", "사유", "reason", "2차 사유", "1차 사유")
DETAIL_COLS = ("kanban detail", "detail", "승인 detail", "승인detail", "2차 승인detail", "1차 승인detail")
NAME_COLS = ("product name", "상품명", "productname")
CAT_COLS = ("카테고리", "category", "rg카테고리", "rg 카테고리", "rg category", "rg_category", "rg_cat", "검수유형", "검수 유형")


def _rows_from_table(headers, body):
    """머리글이 있는 표 → [{viid, result, reason, detail, rg_cat}]. VIID 열을 못 찾으면 첫 열."""
    heads = [str(h or "").strip().lower() for h in headers]

    def find(names):
        """같은 종류가 여러 개면 차수가 가장 높은 열 (1차 < 2차 < 3차 ...). 차수가 없으면 뒤쪽 열."""
        best = None
        for i, h in enumerate(heads):
            m = re.match(r"^(\d+)\s*차\s*(.+)$", h)
            base, rnd = (m.group(2).strip(), int(m.group(1))) if m else (h, 0)
            if h in names or base in names:
                if best is None or (rnd, i) >= best[0]:
                    best = ((rnd, i), i)
        return best[1] if best else None

    vi = next((i for i, h in enumerate(heads) if h in VIID_COLS), 0)
    cols = {"result": find(RESULT_COLS), "reason": find(REASON_COLS), "detail": find(DETAIL_COLS), "rg_cat": find(CAT_COLS),
            "name": find(NAME_COLS)}
    rows = []
    for r in body:
        val = r[vi] if vi < len(r) else None
        if val in (None, ""):
            continue
        try:
            viid = str(int(float(str(val).strip())))
        except ValueError:
            continue
        row = {"viid": viid}
        for key, ci in cols.items():
            if ci is not None and ci < len(r) and r[ci] not in (None, ""):
                row[key] = str(r[ci]).strip()
        rows.append(row)
    return rows


def load_rows(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, list) else [data]
    if ext == ".jsonl":
        with open(path, encoding="utf-8-sig") as f:
            return [json.loads(x) for x in f if x.strip()]
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        table = list(wb.active.iter_rows(values_only=True))
        wb.close()
        return _rows_from_table(table[0], table[1:]) if table else []
    if ext == ".csv":
        import csv
        with open(path, encoding="utf-8-sig", newline="") as f:
            table = list(csv.reader(f))
        return _rows_from_table(table[0], table[1:]) if table else []
    with open(path, encoding="utf-8-sig") as f:
        return [{"viid": x.strip()} for x in f if x.strip().isdigit()]


WORKER_ALIAS = {
    "columns": {"id": "id", "verdict": "verdict", "checks": "checks"},
    "separator": ",",
    "verdicts": {"APPROVE": "APPROVE", "PASS": "APPROVE", "REJECT": "REJECT", "NOT_APPROVE": "REJECT",
                 "NOT APPROVE": "REJECT", "DROP": "DROP", "INFO": "HOLD", "HOLD": "HOLD"},
    "checks": {"DG/TG": "DG_ROOT", "DG": "DG_ROOT", "TG": "TG_ROOT", "고압가스": "HPG_ROOT", "HPG": "HPG_ROOT",
               "의료기기": "MD_ROOT", "MD": "MD_ROOT", "냉장냉동": "CF_ROOT", "CF": "CF_ROOT",
               "꽃불류": "TF_ROOT", "TF": "TF_ROOT", "제재국가": "SC_ROOT", "SC": "SC_ROOT", "공통": "ALL_ROOT"},
}

# 작업자 사유 → 실제로 걸린 검수 유형. 표의 'Category'는 검수 대기열에 들어온 이유일 뿐이고,
# 반려·등록불가의 실제 이유는 사유 열에 있다 (예: 고압가스로 들어왔지만 '상세페이지 정보부족'으로 반려).
REASON_CHECKS = [
    (("상세페이지", "sdp 부족", "정보부족", "카탈로그"), "공통"),
    (("고압가스",), "고압가스"),
    (("위험물", "유해화학", "화학물질", "msds", "확약서"), "DG/TG"),
    (("보관방법", "냉장", "냉동"), "냉장냉동"),
    (("의료기기",), "의료기기"),
    (("꽃불", "화약"), "꽃불류"),
    (("제재국가", "원산지"), "제재국가"),
]


def worker_check(reason, rg_cat):
    """작업자 사유에서 검수 유형을 찾는다. 못 찾으면 표의 Category를 쓴다. (유형, 사유에서 찾았는지)"""
    low = str(reason or "").lower()
    if "의료기기" in str(rg_cat or "") and "고시" in low:
        return "의료기기", True  # 의료기기가 아닌데 고시가 의료기기로 선택된 경우의 반려
    for words, check in REASON_CHECKS:
        if any(w in low for w in words):
            return check, True
    return str(rg_cat or ""), False


NOT_TARGET_WORDS = ("대상아님", "대상 아님", "비대상")


def worker_scope(verdict, reason, detail, rg_cat, check):
    """작업자가 어느 유형을 '대상'으로, 어느 유형을 '대상 아님'으로 봤는지. (대상, 대상아님)

    통과인데 사유가 '대상아님'이면 대기열 유형(Category)은 대상 아님.
    통과인데 그 밖의 사유(예: 증빙검수후판매가능)면 대기열 유형은 대상이었고 서류로 통과한 것.
    반려·등록불가면 사유에서 찾은 유형이 대상.
    """
    cat = str(rg_cat or "")
    if verdict in ("APPROVE", "PASS"):
        if any(w in f"{reason or ''} {detail or ''}".replace(" ", "") for w in ("대상아님", "비대상")):
            return "", cat
        return (cat, "") if (reason or detail) else ("", "")
    return check, ""


def write_workers(rows, path):
    """입력에 작업자 정답(result, rg_cat)이 있으면 대조용 CSV로 쓴다. 쓴 건수를 돌려준다."""
    import csv
    n = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "verdict", "checks", "reason", "category", "check_from", "applicable", "not_applicable"])
        for r in rows:
            viid = str(r.get("viid") or r.get("Vendor Item Id") or "").strip()
            if viid and r.get("result"):
                verdict = str(r["result"]).strip().upper()
                checks, found = worker_check(r.get("reason"), r.get("rg_cat")) if verdict not in ("APPROVE", "PASS") else ("", True)
                yes, no = worker_scope(verdict, r.get("reason"), r.get("detail"), r.get("rg_cat"), checks)
                w.writerow([viid, verdict, checks, r.get("reason", ""), r.get("rg_cat", ""), "사유" if found else "Category", yes, no])
                n += 1
    return n
