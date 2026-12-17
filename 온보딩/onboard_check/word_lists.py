"""판정에 쓰는 단어 목록을 rules/word_lists.json에서 읽는다.

업무 담당자가 코드를 고치지 않고 파일에 단어를 추가·삭제해 기준을 바꿀 수 있게 하려는 것이다.
목록이 없거나 형식이 틀리면 조용히 빈 목록으로 두지 않고 바로 오류를 낸다 (판정이 몰래 바뀌지 않게).
"""
from __future__ import annotations

import json
import os
import re

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "word_lists.json")
_DATA = None


class WordListError(ValueError):
    pass


def data(path=None) -> dict:
    global _DATA
    if path:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    if _DATA is None:
        try:
            with open(PATH, encoding="utf-8") as f:
                _DATA = json.load(f)
        except (OSError, ValueError) as e:
            raise WordListError(f"단어 목록 파일을 읽지 못함: {PATH} ({e})")
    return _DATA


def section(key, d=None) -> dict:
    s = (d or data()).get(key)
    if not isinstance(s, dict):
        raise WordListError(f"rules/word_lists.json에 '{key}' 항목이 없습니다")
    return s


def words(key, d=None) -> tuple:
    w = section(key, d).get("words")
    if not isinstance(w, list) or not all(isinstance(x, str) and x.strip() for x in w):
        raise WordListError(f"rules/word_lists.json '{key}'의 words는 빈칸 없는 글자 목록이어야 합니다")
    return tuple(w)


def flex(word) -> str:
    """단어 안의 띄어쓰기는 '띄어 써도 붙여 써도 같음'으로 본 정규식 조각."""
    return r"\s*".join(re.escape(p) for p in word.split())


def mark_re(key, d=None):
    """표시 문구 목록 → 뒤에 '아닙니다·아님' 등이 붙으면 표시로 보지 않는 정규식."""
    alts = "|".join(flex(w) for w in sorted(words(key, d), key=len, reverse=True))
    return re.compile(r"(" + alts + r")(?!\s*(이|가|은|는)?\s*(아닙|아님|아닌|아니))")


def name_rules(key, d=None) -> list:
    """상품명 품목 규칙: [(품목, 정규식, 근거)]. 단어 앞뒤 15자 안(쉼표·빗금 넘지 않음)에 함께 쓰는 말이 있어야 한다."""
    out = []
    for row in section(key, d).get("rows") or []:
        item, ws, withs = row.get("품목"), row.get("words") or [], row.get("with") or []
        if not item or not ws or not withs:
            raise WordListError(f"rules/word_lists.json '{key}'의 줄에는 품목·words·with가 모두 있어야 합니다: {row}")
        w = "|".join(flex(x) for x in ws)
        c = "|".join(flex(x) for x in withs)
        out.append((item, re.compile(rf"(?:{c})[^,/]{{0,15}}(?:{w})|(?:{w})[^,/]{{0,15}}(?:{c})"), row.get("근거", "")))
    return out


def grain_processed_re(key="grain_processed", d=None):
    s = section(key, d)
    exc = s.get("except_followed_by") or {}
    alts = []
    for w in words(key, d):
        e = exc.get(w)
        alts.append(re.escape(w) + (r"(?!" + "|".join(re.escape(x) for x in e) + ")" if e else ""))
    alts += [re.escape(w) + "$" for w in s.get("end_words") or []]
    alts += [re.escape(w) + r"\s" for w in s.get("space_after_words") or []]
    return re.compile("|".join(alts))


STORAGE_VERDICTS = ("APPROVE", "CONDITIONAL", "DROP", "HOLD", "KEEP")


def storage_labels(key="storage_ai", d=None) -> dict:
    """보관 문장 AI 분류 보기 → {보기: (설명, 판정)}."""
    rows = section(key, d).get("labels") or []
    out = {}
    for r in rows:
        k, why, v = r.get("보기"), r.get("설명"), r.get("판정")
        if not k or not why or v not in STORAGE_VERDICTS:
            raise WordListError(f"rules/word_lists.json 'storage_ai'의 보기 줄이 틀림 (보기·설명·판정 {'/'.join(STORAGE_VERDICTS)}): {r}")
        out[k] = (why, v)
    if "unclear" not in out:
        raise WordListError("rules/word_lists.json 'storage_ai'에 'unclear' 보기가 있어야 합니다")
    return out


def storage_mixed_res(key="storage_ai", d=None):
    """(실온 말 정규식, 냉장 말 정규식)"""
    s = section(key, d)
    room, cold = s.get("room_temp_words") or [], s.get("cold_words") or []
    if not room or not cold:
        raise WordListError("rules/word_lists.json 'storage_ai'에 room_temp_words·cold_words가 있어야 합니다")
    return (re.compile("|".join(flex(w) for w in room)), re.compile("|".join(flex(w) for w in cold)))


def check(path=None) -> list:
    """파일 전체를 읽어 형식 문제를 찾는다 (validate·words 명령용). 문제 없으면 빈 목록."""
    problems = []
    try:
        d = data(path)
    except (OSError, ValueError, WordListError) as e:
        return [str(e)]
    for key in ("sanctioned", "origin_countries", "acid_words", "main_origin_items", "origin_noinfo", "gift_words",
                "disinfect_words", "fragrance_items", "living_chem_marks", "grain_processed", "grain_banner"):
        try:
            ws = words(key, d)
            dup = sorted({w for w in ws if ws.count(w) > 1})
            if dup:
                problems.append(f"'{key}'에 같은 단어가 두 번: {', '.join(dup)}")
        except WordListError as e:
            problems.append(str(e))
    for fn, key in ((storage_labels, "storage_ai"), (storage_mixed_res, "storage_ai"), (name_rules, "name_dg_items"), (mark_re, "living_chem_marks"), (grain_processed_re, "grain_processed")):
        try:
            fn(key, d)
        except (WordListError, re.error) as e:
            problems.append(f"'{key}': {e}")
    return problems
