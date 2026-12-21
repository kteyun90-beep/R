"""단어로 걸린 것을 AI가 문맥으로 다시 판단한다 (단어 목록을 계속 늘리지 않기 위한 장치).

단어 찾기는 놓치지 않는 데는 좋지만 문맥을 모른다.
    '신나'(시너)  ← "신나는 여름"
    '세정제'      ← "세정제 없이도 깨끗하게"
    '미스트'      ← "미스트처럼 산뜻한 사용감" (스포이드 세럼)
예외 단어를 하나씩 추가하는 대신, 단어가 걸렸을 때만 그 단어가 나온 문장들을 AI에게 보여주고 뜻을 묻는다.

    real     이 상품(또는 함께 주는 구성품)에 그 물질·제품·기능·보관 조건이 실제로 해당함
    other    다른 낱말의 일부이거나 다른 뜻 (감탄, 비유, 브랜드 이름, 사용감 표현)
    absent   들어 있지 않다, 필요 없다, 따로 사야 한다는 뜻으로만 쓰임
    unclear  판단할 수 없음

안전 장치:
    - 걸린 것을 '취소'하는 방향으로만 쓴다. AI가 새로 걸 수는 없다 (걸기는 지금처럼 단어·규칙이 한다).
    - other·absent라고 답해도, 근거로 든 문장이 원문에 실제로 있고 그 문장에 해당 단어가 들어 있어야 취소한다.
    - AI를 못 부르거나 답이 이상하면 취소하지 않는다 (지금과 같은 결과).
"""
from __future__ import annotations

import re

USES = ("real", "other", "absent", "unclear")
CANCEL = ("other", "absent")
MAX_WORDS = 20  # 한 번에 묻는 단어 수 (수정 164: 8개에서 늘림. 넘는 단어는 묻지 않고 걸린 그대로 둔다)

PROMPT = '''상품 검수 중 아래 단어가 상품 글자에서 발견됐습니다. 각 단어가 이 상품에서 어떤 뜻으로 쓰였는지 판단해 JSON 하나만 답하세요.

상품명: {name}
상품 종류: {ptype}
확인하려는 것: {meaning}

단어와 그 단어가 나온 부분:
{items}

답 형식:
```json
{{"words": {{"단어": {{"use": "real|other|absent|unclear", "quote": "판단 근거가 된 부분을 위 글자에서 그대로 옮겨 적기"}}}}}}
```
- real: 이 상품(또는 함께 주는 구성품·증정품)에 그 물질·제품·기능·보관 조건이 실제로 해당한다. 나온 부분 중 한 곳이라도 그렇다면 real.
- other: 다른 낱말의 일부이거나 다른 뜻으로 쓰였다 (예: '신나는 여름'의 신나, 사용감을 비유한 말, 브랜드 이름).
- absent: 들어 있지 않다, 필요 없다, 따로 사야 한다는 뜻으로만 쓰였다 (예: '세정제 없이도', '워셔액 별도 구매').
- unclear: 위 글자만으로 판단할 수 없다. 조금이라도 애매하면 unclear.
- quote에는 그 단어가 들어 있는 부분을 고치지 말고 그대로 적으세요.
JSON만 답변하세요.'''


def _norm(s) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", str(s or "")).lower()


def snippets(word, text, limit=4, pad=45) -> list:
    """단어가 나온 부분을 앞뒤 글자와 함께 잘라 온다 (겹치는 부분은 한 번만)."""
    out, i, last_end = [], text.find(word), -1
    while i >= 0 and len(out) < limit:
        if i >= last_end:
            a, b = max(0, i - pad), min(len(text), i + len(word) + pad)
            out.append(re.sub(r"\s+", " ", text[a:b]).strip())
            last_end = b
        i = text.find(word, i + 1)
    return out


def build_prompt(name, ptype, meaning, words, text) -> str:
    lines = []
    for w in words[:MAX_WORDS]:
        parts = snippets(w, text)
        lines.append(f'- "{w}": ' + " / ".join(f"…{p}…" for p in parts))
    return PROMPT.format(name=name or "(없음)", ptype=ptype or "(모름)", meaning=meaning, items="\n".join(lines))


def clean_answer(raw, words, text) -> dict:
    """AI 답을 검사한다 → {단어: {"use", "quote", "cancel"}}. cancel은 근거 문장까지 확인된 경우만 True."""
    got = raw.get("words") if isinstance(raw, dict) else None
    out = {}
    if not isinstance(got, dict):
        return out
    whole = _norm(text)
    for w in words[:MAX_WORDS]:
        a = got.get(w)
        if not isinstance(a, dict):
            continue
        use = str(a.get("use") or "").strip().lower()
        if use not in USES:
            continue
        quote = str(a.get("quote") or "").strip()
        q = _norm(quote)
        proven = bool(q) and _norm(w) in q and q in whole
        out[w] = {"use": use, "quote": quote[:80], "cancel": use in CANCEL and proven}
    return out


def cancelled(answer) -> set:
    return {w for w, a in (answer or {}).items() if a.get("cancel")}


def note(answer) -> list:
    """결과표에 남길 말."""
    label = {"other": "다른 뜻으로 쓰임", "absent": "들어 있지 않다는 뜻"}
    return [f"'{w}'는 {label[a['use']]}(AI 문맥 판단, 근거: \"{a['quote'][:40]}\")"
            for w, a in (answer or {}).items() if a.get("cancel")]
