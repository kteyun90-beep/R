"""공식 보관방법 배너를 업체가 고쳐 만들었는지 가린다 (쌀·잡곡·콩).

1. 이미 읽어 둔 이미지 글자에 배너의 정해진 문구가 모두 있으면 그대로 인정한다 (AI 호출 없음).
2. 빠진 문구가 있으면 그 이미지의 배너 자리만 잘라 AI에게 문구마다 그대로인지 한 번 묻는다.
3. 글자 읽기와 AI 답이 모두 '없거나 바뀌었다'고 할 때만 고친 배너로 본다. 엇갈리거나 안 보이면 사람 확인.

문구 목록은 rules/word_lists.json 'banner_pieces'.
"""
from __future__ import annotations

import re

from . import word_lists as wl

_P = wl.section("banner_pieces").get("pieces") or []
PIECES = [(str(p["문구"]), re.compile(p["찾기"])) for p in _P]

PROMPT = """이미지에 '보관 방법을 확인하세요' 안내 배너가 있는지 보고, 배너의 정해진 문구가 그대로 있는지 확인해 JSON 하나만 답하세요.
배너의 정해진 문구:
{pieces}
문구마다 아래 중 하나로 답합니다.
- same: 같은 뜻의 그 문구가 배너 안에 있음 (띄어쓰기·느낌표 차이는 같음)
- changed: 그 자리에 다른 말이나 그림이 들어 있음
- missing: 배너가 다 보이는데 그 문구가 없음
- unreadable: 흐리거나 잘려서 알 수 없음
배너 밖에 있는 상품 설명 글은 세지 마세요. 추측하지 말고 안 보이면 unreadable 로 답하세요.
{{"banner": "yes" 또는 "no"(그런 배너가 아님) 또는 "unsure", "cut": 배너가 이미지 위나 아래 끝에서 잘려 있으면 true,
 "pieces": {{"1": "same", "2": "..."}}, "why": "바뀐 곳을 짧게"}}"""


def prompt():
    return PROMPT.format(pieces="\n".join(f"{i}. {t}" for i, (t, _) in enumerate(PIECES, 1)))


def missing(text):
    """글자에 없는 배너 문구의 번호 (1부터)."""
    return [i for i, (_, rx) in enumerate(PIECES, 1) if not rx.search(str(text or ""))]


def where(texts):
    """글자 목록(위에서 아래 순서)에서 배너가 있는 자리 (0~1). 긴 이미지에서 배너만 잘라 보기 위한 어림값."""
    hits = [i for i, t in enumerate(texts or []) if any(rx.search(str(t)) for _, rx in PIECES)]
    return (sum(hits) / len(hits) + 0.5) / len(texts) if hits else 0.5


def judge(ans, miss):
    """AI 답 + 글자에서 빠진 문구 번호 → ("ok" | "edited" | "hold" | "none", 이유)."""
    if not isinstance(ans, dict):
        return "hold", "배너 문구를 AI로 다시 확인하지 못함"
    b = str(ans.get("banner") or "").strip().lower()
    if b == "no":
        return "none", "보관 문구는 있지만 공식 배너가 아님"
    got = ans.get("pieces") if isinstance(ans.get("pieces"), dict) else {}
    st = {i: str(got.get(str(i)) or "").strip().lower() for i in range(1, len(PIECES) + 1)}
    bad = [i for i, v in st.items() if v in ("changed", "missing")]
    names = lambda ns: ", ".join(f"'{PIECES[i - 1][0]}'" for i in ns)
    why = str(ans.get("why") or "").strip()[:60]
    both = [i for i in bad if i in miss]
    if b != "yes":
        return "hold", "공식 배너인지 확실하지 않음" + (f" ({why})" if why else "")
    if both and ans.get("cut") is not True:
        return "edited", f"배너 문구 {names(both)} 없거나 바뀜" + (f" ({why})" if why else "")
    if bad:
        return "hold", f"배너 문구 {names(bad)} 확인 필요" + (" (배너가 이미지 끝에서 잘림)" if ans.get("cut") is True else " (글자 읽기와 AI 답이 다름)")
    blur = [i for i in miss if st[i] != "same"]
    if blur:
        return "hold", f"배너 문구 {names(blur)} 잘 보이지 않음"
    return "ok", ""


def combine(states):
    """이미지마다 나온 결과 → 하나. 온전한 배너가 하나라도 있으면 인정하고, 확실하지 않은 것이 있으면 사람 확인."""
    for k in ("ok", "hold", "edited", "none"):
        got = next((s for s in states if s[0] == k), None)
        if got:
            return got
    return "none", ""
