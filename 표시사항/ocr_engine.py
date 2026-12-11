"""운영체제 내장 OCR 엔진 (추가 모델 다운로드 없음)

- Windows : Windows.Media.Ocr (한국어 OCR 언어팩 필요 — 한국어 Windows는 기본 포함)
- macOS   : Apple Vision VNRecognizeTextRequest (macOS 13 Ventura 이상에서 한국어 지원)

get_engine() 은 사용할 수 없으면 None 을 돌려줍니다 (그러면 OCR 비교만 건너뜀).
recognize(PIL.Image) -> [{"text": str, "box": [x0, y0, x1, y1]}, ...]  (원본 픽셀 좌표)
"""
from __future__ import annotations

import io
import sys

from PIL import Image


class WindowsOcr:
    name = "winocr-ko"

    def __init__(self):
        import winrt.windows.globalization as glob
        import winrt.windows.graphics.imaging as gi
        import winrt.windows.media.ocr as ocr
        from winrt.windows.storage.streams import Buffer

        self._gi, self._Buffer = gi, Buffer
        self._engine = ocr.OcrEngine.try_create_from_language(glob.Language("ko"))
        if self._engine is None:
            raise RuntimeError("Windows 한국어 OCR 언어팩이 없습니다 (설정 > 시간 및 언어 > 언어에서 한국어 추가)")
        self._max = ocr.OcrEngine.max_image_dimension

    def recognize(self, im: Image.Image) -> list[dict]:
        import asyncio

        scale = min(1.0, self._max / max(im.size))
        if scale < 1:
            im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
        r, g, b, a = im.convert("RGBA").split()
        data = Image.merge("RGBA", (b, g, r, a)).tobytes()
        buf = self._Buffer(len(data))
        buf.length = len(data)
        memoryview(buf)[:] = data
        bmp = self._gi.SoftwareBitmap.create_copy_from_buffer(
            buf, self._gi.BitmapPixelFormat.BGRA8, im.width, im.height)

        async def run():
            return await self._engine.recognize_async(bmp)

        res = asyncio.run(run())
        out = []
        for line in res.lines:
            rects = [w.bounding_rect for w in line.words]
            if not rects:
                continue
            x0 = min(r.x for r in rects); y0 = min(r.y for r in rects)
            x1 = max(r.x + r.width for r in rects); y1 = max(r.y + r.height for r in rects)
            out.append({"text": line.text, "box": [round(v / scale) for v in (x0, y0, x1, y1)]})
        return out


class MacVisionOcr:
    name = "vision-ko"

    def __init__(self):
        import Vision  # pyobjc-framework-Vision
        from Foundation import NSData

        self._Vision, self._NSData = Vision, NSData

    def recognize(self, im: Image.Image) -> list[dict]:
        V = self._Vision
        bio = io.BytesIO()
        im.convert("RGB").save(bio, "PNG")
        raw = bio.getvalue()
        data = self._NSData.dataWithBytes_length_(raw, len(raw))
        handler = V.VNImageRequestHandler.alloc().initWithData_options_(data, None)
        req = V.VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLevel_(V.VNRequestTextRecognitionLevelAccurate)
        req.setRecognitionLanguages_(["ko-KR", "en-US"])
        req.setUsesLanguageCorrection_(False)
        ok, err = handler.performRequests_error_([req], None)
        if not ok:
            raise RuntimeError(f"Vision OCR 실패: {err}")
        W, H = im.size
        out = []
        for obs in req.results() or []:
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            bb = obs.boundingBox()  # 0~1 정규화, 원점이 왼쪽 아래
            x0 = bb.origin.x * W
            x1 = (bb.origin.x + bb.size.width) * W
            y0 = (1 - bb.origin.y - bb.size.height) * H
            y1 = (1 - bb.origin.y) * H
            out.append({"text": str(cands[0].string()), "box": [round(x0), round(y0), round(x1), round(y1)]})
        return out


PREP = "pp2"          # 전처리·합치기 방식이 바뀌면 올림 → 예전 OCR 캐시를 다시 만듦
TARGET_H = 34         # 글자 줄 높이가 이 픽셀보다 작으면 키워서 다시 읽음

# 두 OCR이 다르게 읽었을 때 어느 쪽이 맞는지 가리는 데 쓰는 낱말 (표시사항에 자주 나오는 말).
# 알레르기 유발물질 목록은 labelcheck 가 법령에서 읽어 add_vocab 으로 더함.
VOCAB = set("""제품명 식품유형 식품의유형 원재료명 원재료 내용량 총내용량 소비기한 유통기한 제조연월일 품질유지기한 보관방법 포장재질
품목보고번호 품목 보고번호 제조원 판매원 수입원 유통전문판매원 소재지 반품 교환 고객상담 소비자상담 영양정보 영양성분 열량 나트륨 탄수화물
당류 지방 트랜스지방 포화지방 콜레스테롤 단백질 칼슘 식이섬유 기준치 비율 함유 미만 이상 이하 국산 외국산 수입산 미국산 호주산 중국산
태국산 러시아 헝가리 세르비아 말레이시아 인도네시아 베트남 캐나다 브라질 뉴질랜드 독일 프랑스 소맥분 밀가루 미강유 팜유 팜올레인유 옥수수전분
옥수수 감자전분 변성전분 타피오카 산화전분 말토덱스트린 덱스트린 설탕 정제소금 정백당 포도당 물엿 올리고당 혼합제제 조미분말 시즈닝 풍미유
베이스 합성향료 천연향료 산도조절제 유화제 팽창제 증점제 산화방지제 착색료 감미료 향미증진제 효모추출물 간장 고추장 된장 식초 참기름
쇠고기 돼지고기 닭고기 오징어 토마토 조개류 전복 홍합 땅콩 계란 달걀 우유 대두 새우 고등어 복숭아 호두 메밀 아황산류 잣
같은 시설 제조 사용한 제품과 직사광선 서늘하고 건조한 보관 개봉 냉장 냉동 실온 소비자기본법 부정 불량식품 신고 국번없이 질소충전
폴리프로필렌 폴리에틸렌 분리배출 비닐류 플라스틱 종이 후면 표기일까지 별도표기 과자 유처리제품 유탕처리제품 캔디류 음료 고카페인""".split())

_PUNCT = set(",.·:;()[]{}'\"`|~-_ •●▪■※*")
_UNIT = __import__("re").compile(r"^(mg|g|kg|kcal|ml|mL|L|%)\)?$")


def add_vocab(words):
    VOCAB.update(w.replace(" ", "") for w in words if len(w.replace(" ", "")) >= 2 or w in ("밀", "게", "굴", "잣"))


def _enlarged(eng, im: Image.Image) -> list[dict]:
    """글씨가 작으면 확대·선명화해서 다시 읽고, 좌표는 원본 기준으로 되돌림."""
    from PIL import ImageFilter
    import statistics

    first = eng.recognize(im)
    hs = [l["box"][3] - l["box"][1] for l in first if l["text"].strip()]
    if not hs:
        return first
    h = statistics.median(hs)
    limit = getattr(eng, "_max", 8000) / max(im.size)
    f = min(4.0, limit, TARGET_H / max(h, 1))
    if h >= TARGET_H * 0.8 or f < 1.3:
        return first
    big = im.resize((round(im.width * f), round(im.height * f)), Image.LANCZOS)
    big = big.filter(ImageFilter.UnsharpMask(radius=2, percent=120, threshold=2))
    second = eng.recognize(big)
    chars = lambda ls: sum(len(l["text"].replace(" ", "")) for l in ls)
    if chars(second) < chars(first) * 0.8:        # 확대했더니 오히려 덜 읽힌 경우는 원래 결과 사용
        return first
    return [{"text": l["text"], "box": [round(v / f) for v in l["box"]]} for l in second]


class RapidOcr:
    """두 번째 엔진: RapidOCR (PP-OCR 한국어 모델, 무료·오프라인). 처음 쓸 때 모델 파일을 한 번 내려받음."""
    name = "rapid-ko"

    def __init__(self):
        from rapidocr import RapidOCR
        from rapidocr.utils.typings import LangRec, ModelType, OCRVersion

        self._eng = RapidOCR(params={"Rec.lang_type": LangRec.KOREAN, "Rec.ocr_version": OCRVersion.PPOCRV5,
                                     "Rec.model_type": ModelType.MOBILE, "Global.log_level": "error"})

    def recognize(self, im: Image.Image) -> list[dict]:
        import numpy as np

        r = self._eng(np.asarray(im.convert("RGB"))[:, :, ::-1].copy())      # BGR
        out = []
        for box, txt, sc in zip(r.boxes if r.boxes is not None else [], r.txts or [], r.scores or []):
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            if txt.strip():
                out.append({"text": txt, "box": [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))],
                            "score": float(sc)})
        return out


_second = None
_second_error = None


def get_second():
    """두 번째 엔진. 설치되지 않았거나 못 쓰면 None (그러면 첫 엔진만 씀)."""
    global _second, _second_error
    if _second is None and _second_error is None:
        try:
            _second = RapidOcr()
        except ImportError:
            _second_error = "두 번째 OCR(rapidocr)이 설치되지 않았어요. pip install -r requirements.txt"
        except Exception as ex:
            _second_error = f"두 번째 OCR을 시작하지 못했어요: {ex}"
    return _second


def second_error():
    return _second_error


def engines_key() -> str:
    """OCR 캐시 키. 엔진 구성이나 전처리가 바뀌면 달라짐."""
    e = get_engine()
    return "+".join(x for x in (e.name if e else "", get_second().name if get_second() else "", PREP) if x)


# ---------------------------------------------------------------- 두 결과 합치기
def _ns(s: str):
    """공백 뺀 글자열과, 각 글자 뒤에 공백이 있었는지."""
    chars, sp = [], set()
    for ch in s:
        if ch.isspace():
            if chars:
                sp.add(len(chars) - 1)
        else:
            chars.append(ch)
    return "".join(chars), sp


def _emit(ns: str, sp: set, i: int, j: int) -> str:
    return "".join(ns[k] + (" " if k in sp else "") for k in range(i, j))


def _vscore(window: str) -> int:
    return sum(len(w) for w in VOCAB if w in window)


def merge_text(a: str, b: str) -> list[dict]:
    """한 줄을 두 엔진이 읽은 결과 a(첫 엔진), b(두 번째)를 합쳐 조각 목록으로.
    조각: {"t": 같은 글자} 또는 {"a":.., "b":.., "pick": "a"|"b", "by": "dict"|"default"}"""
    import difflib

    an, asp = _ns(a)
    bn, bsp = _ns(b)
    if not bn:
        return [{"t": a}]
    sm = difflib.SequenceMatcher(None, an, bn, autojunk=False)
    matched = sum(m.size for m in sm.get_matching_blocks())
    if matched / max(1, min(len(an), len(bn))) < 0.5:     # 서로 다른 내용을 읽은 것 → 줄 전체 중 사전에 더 맞는 쪽
        pick = "b" if _vscore(bn) > _vscore(an) else "a"
        return [{"a": a, "b": b, "pick": pick, "by": "dict" if _vscore(bn) != _vscore(an) else "default"}]
    parts, out_ns = [], ""
    ops = sm.get_opcodes()
    for n, (tag, i1, i2, j1, j2) in enumerate(ops):
        ca, cb = an[i1:i2], bn[j1:j2]
        ta, tb = _emit(an, asp, i1, i2), _emit(bn, bsp, j1, j2)
        if tag == "equal":
            parts.append({"t": ta}); out_ns += ca
            continue
        if set(ca + cb) <= _PUNCT:           # 문장부호만 다른 경우: 쉼표·괄호는 있는 쪽, 나머지는 없는 쪽 (조용히 처리)
            keep = ta if any(ch in ",()" for ch in ca) else tb if any(ch in ",()" for ch in cb) else \
                ta if ca and ca[0] in "•●▪■※*·" and (not cb or cb[0] in "•●▪■※*·") else min(ta, tb, key=len)
            parts.append({"t": keep}); out_ns += keep.replace(" ", "")
            continue
        if tag == "delete" and n in (0, len(ops) - 1) and len(ca) > 3:    # 두 번째 엔진이 줄의 앞/뒤 일부를 못 본 것
            parts.append({"t": ta}); out_ns += ca
            continue
        if tag == "insert":                   # 첫 엔진이 빠뜨린 글자 (단위 g·mg 를 자주 놓침)
            parts.append({"a": ta, "b": tb, "pick": "b", "by": "dict" if _UNIT.match(cb) else "default"})
            out_ns += cb
            continue
        head, tail = out_ns[-8:], an[i2:i2 + 8]
        sa, sb = _vscore(head + ca + tail), _vscore(head + cb + tail)
        pick = "b" if sb > sa else "a"
        parts.append({"a": ta, "b": tb, "pick": pick, "by": "dict" if sa != sb else "default"})
        out_ns += cb if pick == "b" else ca
    return parts


def text_of(parts: list[dict]) -> str:
    return "".join(p["t"] if "t" in p else (p.get("ai") if p.get("ai") is not None else p[p["pick"]]) for p in parts)


def merge_lines(A: list[dict], B: list[dict]) -> list[dict]:
    """첫 엔진의 줄(A)에 두 번째 엔진의 상자(B)를 위치로 맞춰 합침. A가 놓친 글자는 줄로 추가."""
    groups = {i: [] for i in range(len(A))}
    extra = []
    for b in B:
        bx0, by0, bx1, by1 = b["box"]
        best, bi = 0.0, None
        for i, a in enumerate(A):
            ax0, ay0, ax1, ay1 = a["box"]
            ov = (min(ay1, by1) - max(ay0, by0)) / max(1, by1 - by0)
            xov = (min(ax1, bx1) - max(ax0, bx0)) / max(1, bx1 - bx0)
            if ov >= 0.5 and xov >= 0.5 and ov * xov > best:
                best, bi = ov * xov, i
        if bi is None:
            if b.get("score", 1) >= 0.6 and len(b["text"].strip()) >= 2:
                extra.append({"text": b["text"], "box": b["box"], "src": "b"})
        else:
            groups[bi].append(b)
    out = []
    for i, a in enumerate(A):
        bs = sorted(groups[i], key=lambda m: m["box"][0])
        if not bs:
            out.append({"text": a["text"], "box": a["box"]})
            continue
        parts = merge_text(a["text"], " ".join(m["text"] for m in bs))
        line = {"text": text_of(parts), "box": a["box"]}
        if any("t" not in p for p in parts):
            line["parts"] = parts
        out.append(line)
    return out + extra


def read_page(eng, im: Image.Image) -> list[dict]:
    """페이지 전체 OCR. 작은 글씨는 키워 읽고, 두 번째 엔진이 있으면 두 결과를 합침.
    두 엔진이 다르게 읽은 곳은 줄의 "parts" 에 남겨 화면에서 확인하거나 AI가 판정할 수 있게 함."""
    first = _enlarged(eng, im)
    sec = get_second()
    if sec is None:
        return first
    try:
        return merge_lines(first, sec.recognize(im))
    except Exception:
        return first


def diffs(lines: list[dict]) -> list[dict]:
    """두 엔진이 다르게 읽은 곳 목록 (화면 표시와 AI 판정용)."""
    out = []
    for li, l in enumerate(lines):
        for pi, p in enumerate(l.get("parts") or []):
            if "t" not in p:
                out.append({"id": len(out) + 1, "line": li, "part": pi, "context": l["text"], "a": p["a"], "b": p["b"],
                            "pick": p["pick"], "by": p.get("by", "default"), "ai": p.get("ai")})
    return out


_engine = None
_engine_error = None


def get_engine():
    """한 번만 만들어 재사용. 못 쓰면 None (이유는 engine_error())."""
    global _engine, _engine_error
    if _engine is not None or _engine_error is not None:
        return _engine
    try:
        if sys.platform == "win32":
            _engine = WindowsOcr()
        elif sys.platform == "darwin":
            _engine = MacVisionOcr()
        else:
            raise RuntimeError(f"{sys.platform} 에서는 OCR 엔진이 없습니다")
    except ImportError as ex:
        _engine_error = f"OCR 라이브러리가 설치되지 않았습니다 ({ex.name}). pip install -r requirements.txt 를 실행하세요"
    except Exception as ex:
        _engine_error = str(ex)
    return _engine


def engine_error() -> str | None:
    return _engine_error
