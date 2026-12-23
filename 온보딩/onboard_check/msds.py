"""MSDS 글에서 코드가 꺼낼 수 있는 값 (수정 209).

서식이 법으로 정해진 서류의 정해진 칸이라, 숲을 보지 않고 코드가 꺼내도 되는 드문 곳이다.
'이 MSDS가 이 상품의 것인가'(제품명 비교)는 여기서 보지 않는다. 그것은 상품 자료와 함께 따로 묻는다.

  looks_like(text)   MSDS로 보이는 글인가
  cas_ok("64-17-5")  CAS 번호의 검사 숫자가 맞는가 (잘못 읽힌 번호를 조회 전에 거른다)
  read(text)         {"cas": [{"no", "ok", "content", "max"}], "flash": 인화점 글, "flash_c": 숫자 또는 None,
                      "law": 위험물안전관리법 줄, "law_sure": 15번 대목으로 믿을 만한가, "secret": 영업비밀 표기가 있나}
  lines(got)         AI에 줄 한 줄짜리 글 목록
"""
import re

_CAS_RE = re.compile(r"(?<![\d-])(\d{2,7})\s?-\s?(\d{2})\s?-\s?(\d)(?![\d-])")
_PCT_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*%?\s*(?:~|∼|〜|～|–|—|-)\s*(\d+(?:\.\d+)?)\s*%?")
_PCT_ONE = re.compile(r"([<>≤≥]\s*)?(\d+(?:\.\d+)?)\s*%")
_SECRET_RE = re.compile(r"영업\s*비밀|비공개|대외비|trade\s*secret|confidential", re.I)
_FLASH_RE = re.compile(r"인화점[^\n:：]{0,12}[:：]?\s*([^\n]{0,60})")
_DEG_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*(?:℃|°\s*C|˚\s*C)")
_LAW_RE = re.compile(r"위험물\s*안전\s*관리법[^\n:：]{0,25}[:：]?\s*([^\n]{0,120})")
_LAWS = ("산업안전보건법", "화학물질관리법", "위험물안전관리법", "폐기물관리법", "화학물질의 등록 및 평가")
_MARK = ("물질안전보건자료", "MSDS", "SDS", "Safety Data Sheet")


def looks_like(text):
    s = str(text or "")
    return any(m.lower() in s.lower() for m in _MARK)


def cas_ok(no):
    m = _CAS_RE.fullmatch(str(no or "").strip())
    if not m:
        return False
    digits = (m[1] + m[2])[::-1]
    return sum((i + 1) * int(d) for i, d in enumerate(digits)) % 10 == int(m[3])


def _content(line, span):
    """CAS가 적힌 줄에서 함량 → (글, 위쪽 값 또는 None). 범위는 위쪽 값으로 기준과 견준다."""
    rest = line[:span[0]] + " " + line[span[1]:]
    if _SECRET_RE.search(rest):
        return "영업비밀", None
    m = _PCT_RANGE.search(rest)
    if m and float(m[2]) <= 100:
        return f"{m[1]}~{m[2]}%", float(m[2])
    m = _PCT_ONE.search(rest)
    if m and float(m[2]) <= 100:
        return f"{(m[1] or '').strip()}{m[2]}%", float(m[2])
    return "", None


def read(text):
    s = str(text or "")
    cas, seen = [], set()
    for line in s.splitlines():
        for m in _CAS_RE.finditer(line):
            no = f"{m[1]}-{m[2]}-{m[3]}"
            if no in seen:
                continue
            seen.add(no)
            content, top = _content(line, m.span())
            cas.append({"no": no, "ok": cas_ok(no), "content": content, "max": top})
    f = _FLASH_RE.search(s)
    flash = f[1].strip() if f else ""
    d = _DEG_RE.search(flash)
    law = _LAW_RE.search(s)
    return {"cas": cas, "flash": flash, "flash_c": float(d[1]) if d else None, "law": law[1].strip() if law else "",
            "law_sure": bool(law) and sum(1 for x in _LAWS if x in s) >= 2, "secret": bool(_SECRET_RE.search(s))}


def lines(got):
    out = []
    if got["cas"]:
        out.append("CAS·함량: " + ", ".join(c["no"] + (f" {c['content']}" if c["content"] else "") + ("" if c["ok"] else " (번호 검사에 걸림)") for c in got["cas"][:12]))
    if got["flash"]:
        out.append(f"인화점: {got['flash']}")
    if got["law"]:
        out.append(f"위험물안전관리법: {got['law']}" + ("" if got["law_sure"] else " (15번 대목인지 확실하지 않음)"))
    if got["secret"]:
        out.append("성분에 영업비밀 표기가 있음")
    return out
