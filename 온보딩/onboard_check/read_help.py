"""이미지·서류 읽기가 실패했을 때 쓰는 도구: 잠깐 기다리면 풀리는 오류인지, 사람이 읽을 원인, 워드·엑셀 글자 꺼내기, 깨진 답 맞추기.

AI를 부르지 않고, 파일을 받지도 않는다.
"""
import io
import json
import re
import zipfile
from collections import Counter

WAITS = (2, 6)           # 어떤 실패든 이만큼은 다시 해 본다 (초)
LONG_WAITS = (15, 30)    # 호출 한도 초과·서버 일시 오류면 더 기다린다. 한도는 보통 1분 단위로 풀린다

_QUOTA_RE = re.compile(r"\b429\b|RESOURCE_EXHAUSTED|Resource exhausted|quota|rate.?limit|Too Many Requests|SlowDown|Throttl", re.I)
_BUSY_RE = re.compile(r"\b50[0234]\b|UNAVAILABLE|\bINTERNAL\b|overloaded|DEADLINE|timed? ?out|Timeout|Connection|RemoteDisconnected|IncompleteRead|reset by peer"
                      r"|Temporary failure|EOF occurred", re.I)
_AUTH_RE = re.compile(r"\b401\b|UNAUTHENTICATED|Reauth|RefreshError|DefaultCredentials|credential|ExpiredToken|InvalidAccessKey|token.{0,20}expired", re.I)

# (찾을 말, 사람이 읽을 원인). 위에서부터 먼저 맞는 것
_WHY = ((re.compile(r"ImportError|ModuleNotFoundError|No module named|cannot import name"), "AI 라이브러리 없음(google-genai 설치 필요)"),
        (_QUOTA_RE, "AI 호출 한도 초과"), (_AUTH_RE, "로그인(인증) 만료"),
        (re.compile(r"model.{0,80}not found|NOT_FOUND.{0,80}model", re.I), "AI 모델을 찾지 못함"),
        (re.compile(r"\b403\b|PERMISSION_DENIED|AccessDenied|Forbidden", re.I), "접근 권한 없음"),
        (re.compile(r"\b404\b|\b410\b|NoSuchKey|Not Found", re.I), "파일이 없음"),
        (re.compile(r"timed? ?out|Timeout|DEADLINE|\b504\b", re.I), "시간 초과"),
        (re.compile(r"\b50[023]\b|UNAVAILABLE|\bINTERNAL\b|overloaded", re.I), "서버 일시 오류"),
        (re.compile(r"\b400\b|INVALID_ARGUMENT|Unable to process", re.I), "AI가 열 수 없는 파일"),
        (re.compile(r"답 형식 오류|JSONDecode"), "AI 답이 깨져서 옴"), (re.compile(r"빈 답|빈 응답"), "AI가 빈 답을 보냄"),
        (re.compile(r"서류 저장소에 연결하지 못함"), "서류 저장소에 연결하지 못함"),
        (re.compile(r"CERTIFICATE|SSL", re.I), "보안 연결 실패"),
        (re.compile(r"URLError|Connection|getaddrinfo|network|RemoteDisconnected", re.I), "연결 실패"))


def is_quota(why):
    return bool(_QUOTA_RE.search(str(why or "")))


def is_transient(why):
    """잠깐 기다렸다 다시 하면 풀릴 수 있는 오류인가 (인증 만료·없는 파일·열 수 없는 형식은 아니다)."""
    w = str(why or "")
    return not _AUTH_RE.search(w) and bool(_QUOTA_RE.search(w) or _BUSY_RE.search(w))


def is_hopeless(why):
    """다시 해도 같은 결과일 오류: 인증 만료, 권한 없음, 없는 파일, 열 수 없는 형식."""
    ko = why_ko(why)
    return any(w in ko for w in ("AI 라이브러리 없음", "로그인(인증) 만료", "AI 모델을 찾지 못함", "접근 권한 없음", "파일이 없음", "열 수 없는", "내용이 없는 파일"))


def why_ko(why):
    """오류 글 → 사람이 읽을 원인. 모르는 오류면 앞부분 그대로."""
    w = " ".join(str(why or "").split())
    return next((ko for rx, ko in _WHY if rx.search(w)), w[:60] or "원인 모름")


def cause_text(whys):
    """원인 목록 → 'AI 호출 한도 초과 11장, 파일이 없음 1장'."""
    return ", ".join(f"{k} {n}장" for k, n in Counter(why_ko(w) for w in whys).most_common(3))


# ---- 깨진 답 ----
def load_json(raw):
    """AI 답 → dict. ```json 표시를 떼고, 목록으로 온 답(서류 여러 장을 한 파일로 낸 경우)은 하나로 합친다. 못 읽으면 None."""
    t = str(raw or "").strip()
    if "```" in t:
        t = t.split("```json")[-1].split("```")[0] if "```json" in t else t.split("```")[1]
    try:
        v = json.loads(t.strip())
    except ValueError:
        return None
    if isinstance(v, list):
        v = merge_docs([x for x in v if isinstance(x, dict)])
    return v if isinstance(v, dict) and v else None


def merge_docs(parts):
    """한 파일에서 나온 서류 여러 장의 답 → 하나. 종류·이름은 첫 장 것, 목록은 이어 붙이고 글은 ' / '로 잇는다."""
    out = {}
    for p in parts:
        for k, v in p.items():
            if k not in out or out[k] in (None, "", [], {}):
                out[k] = list(v) if isinstance(v, list) else v
            elif isinstance(v, list) and isinstance(out[k], list):
                out[k] += [x for x in v if x not in out[k]]
            elif isinstance(v, str) and isinstance(out[k], str) and v and k in ("summary", "hazard_info", "storage_method") and v not in out[k]:
                out[k] += " / " + v
    return out


# ---- 워드·엑셀·파워포인트·한글(hwpx)은 zip 안의 xml이다: 글자만 꺼낸다 ----
_OFFICE = re.compile(r"^(word/(document|header\d*|footer\d*|footnotes)\.xml|xl/sharedStrings\.xml|xl/worksheets/sheet\d+\.xml|ppt/slides/slide\d+\.xml|Contents/section\d+\.xml)$")
_MAX_INNER = 30 * 1048576


def _inner(z, info):
    if info.file_size > _MAX_INNER:  # 압축을 풀면 지나치게 커지는 파일은 건드리지 않는다
        return b""
    return z.read(info)


def office_text(data):
    """워드·엑셀·파워포인트·hwpx 파일의 글자. 그런 파일이 아니거나 글자가 없으면 ''."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            out = []
            for info in z.infolist():
                if not _OFFICE.match(info.filename):
                    continue
                xml = _inner(z, info).decode("utf-8", "replace")
                if info.filename.startswith("xl/worksheets/"):  # 글자는 sharedStrings에 있고, 여기에는 숫자와 직접 적은 글자만 있다
                    xml = " ".join(re.findall(r"<t[^>]*>[^<]*</t>|(?<=<c )(?![^>]*t=\"s\")[^>]*>.*?<v>[^<]*</v>", xml))
                xml = re.sub(r"</(w:p|a:p|hp:p|si|row|w:tr)>", "\n", xml)
                out.append(re.sub(r"<[^>]+>", " ", xml))
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError):
        return ""
    for a, b in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&amp;", "&")):
        out = [t.replace(a, b) for t in out]
    return re.sub(r"[ \t]+", " ", re.sub(r"\s*\n\s*", "\n", "\n".join(out))).strip()


def inner_files(data, limit=5):
    """zip으로 묶어 낸 서류 → 안에 든 PDF·그림 [(이름, 내용)]. 워드·엑셀 파일이면 []."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            got = [i for i in z.infolist() if re.search(r"\.(pdf|png|jpe?g|webp)$", i.filename, re.I) and not i.filename.startswith(("__MACOSX", "word/", "xl/", "ppt/", "BinData/"))]
            return [(i.filename, b) for i, b in ((i, _inner(z, i)) for i in got[:limit]) if b]
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError):
        return []
