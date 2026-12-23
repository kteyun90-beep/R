"""이미지 글자 읽기의 싼 길 (수정 224): 컴퓨터에 들어 있는 OCR(0원)과 클라우드 글자 읽기(장당 과금).

지금은 '기록만' 한다: 이미지는 전처럼 AI가 다 읽고, 같은 이미지를 OCR도 읽게 해서
"OCR에 맡겼다면 무엇을 놓쳤을지"를 센다. 판정에는 쓰지 않는다.

  local()            이 컴퓨터의 OCR (맥: 내장 글자 인식, 윈도우: 내장 OCR). 없으면 None과 까닭
  cloud_text()       클라우드 글자 읽기 (지금 쓰는 인증으로 부른다. 따로 깔 것 없음)
  quality(text)      OCR 글자가 온전한가: "empty" | "poor" | "ok"
  key_terms(text)    판정을 가르는 낱말·숫자 (보관·온도·성분·인증·효능)
  missed(ocr, ai)    AI는 읽었는데 OCR 글자에 없는 것
"""
import io
import json
import re
import sys
import time

TALL = 2.5        # 세로가 가로의 이 배수보다 길면 잘라서 읽는다
OVERLAP = 0.08    # 자른 조각끼리 겹치는 비율 (경계에 걸린 줄을 놓치지 않게)
_local = {"tried": False, "engine": None, "why": ""}


class _Mac:
    name = "mac-vision-ko"

    def __init__(self):
        import Vision  # pyobjc-framework-Vision
        from Foundation import NSData
        self.V, self.NSData = Vision, NSData

    def read(self, data):
        V = self.V
        ns = self.NSData.dataWithBytes_length_(data, len(data))
        handler = V.VNImageRequestHandler.alloc().initWithData_options_(ns, None)
        req = V.VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLevel_(V.VNRequestTextRecognitionLevelAccurate)
        req.setRecognitionLanguages_(["ko-KR", "en-US"])
        req.setUsesLanguageCorrection_(False)
        ok, err = handler.performRequests_error_([req], None)
        if not ok:
            raise RuntimeError(f"OCR 실패: {err}")
        rows = []
        for obs in req.results() or []:
            c = obs.topCandidates_(1)
            if c:
                bb = obs.boundingBox()
                rows.append((1 - bb.origin.y - bb.size.height, bb.origin.x, str(c[0].string()), float(c[0].confidence())))
        rows.sort(key=lambda r: (round(r[0], 2), r[1]))
        return "\n".join(r[2] for r in rows), (sum(r[3] for r in rows) / len(rows) if rows else 0.0)


class _Win:
    name = "win-ocr-ko"

    def __init__(self):
        import winrt.windows.globalization as glob
        import winrt.windows.graphics.imaging as gi
        import winrt.windows.media.ocr as ocr
        from winrt.windows.storage.streams import Buffer
        from PIL import Image
        self.gi, self.Buffer, self.Image = gi, Buffer, Image
        self.engine = ocr.OcrEngine.try_create_from_language(glob.Language("ko"))
        if self.engine is None:
            raise RuntimeError("윈도우 한국어 OCR 언어팩이 없음")
        self.max = ocr.OcrEngine.max_image_dimension

    def read(self, data):
        import asyncio
        Image = self.Image
        im = Image.open(io.BytesIO(data))
        scale = min(1.0, self.max / max(im.size))
        if scale < 1:
            im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
        r, g, b, a = im.convert("RGBA").split()
        raw = Image.merge("RGBA", (b, g, r, a)).tobytes()
        buf = self.Buffer(len(raw))
        buf.length = len(raw)
        memoryview(buf)[:] = raw
        bmp = self.gi.SoftwareBitmap.create_copy_from_buffer(buf, self.gi.BitmapPixelFormat.BGRA8, im.width, im.height)

        async def run():
            return await self.engine.recognize_async(bmp)
        res = asyncio.run(run())
        text = "\n".join(line.text for line in res.lines)
        return text, (1.0 if text.strip() else 0.0)   # 윈도우 OCR은 확신 점수를 주지 않는다


def local():
    """이 컴퓨터의 OCR → (엔진 또는 None, 못 쓰는 까닭). 한 번만 찾아 본다."""
    if not _local["tried"]:
        _local["tried"] = True
        try:
            _local["engine"] = _Mac() if sys.platform == "darwin" else _Win() if sys.platform == "win32" else None
            if _local["engine"] is None:
                _local["why"] = "이 운영체제에는 내장 OCR이 없음"
        except ImportError as e:
            _local["why"] = f"OCR 패키지가 없음 ({getattr(e, 'name', '') or type(e).__name__})"
        except Exception as e:
            _local["why"] = f"{type(e).__name__}: {str(e)[:80]}"
    return _local["engine"], _local["why"]


def slices(data):
    """세로로 아주 긴 상세 이미지는 잘라서 읽는다 → [이미지 바이트]. 자를 수 없으면(이미지 도구 없음) 통째로."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        w, h = im.size
        if h <= w * TALL:
            return [data]
        step, out, y = int(w * TALL), [], 0
        while y < h:
            bio = io.BytesIO()
            im.crop((0, max(0, y - int(step * OVERLAP)), w, min(h, y + step))).convert("RGB").save(bio, "PNG")
            out.append(bio.getvalue())
            y += step
        return out
    except Exception:
        return [data]


def local_text(data, engine=None):
    """이미지 한 장 → (글자, 확신 0~1, 걸린 초). OCR이 없으면 (None, 0, 0)."""
    eng = engine or local()[0]
    if eng is None:
        return None, 0.0, 0.0
    t, parts, confs = time.time(), [], []
    for piece in slices(data):
        text, conf = eng.read(piece)
        if text.strip():
            parts.append(text)
            confs.append(conf)
    lines = list(dict.fromkeys(ln for p in parts for ln in p.split("\n") if ln.strip()))   # 겹친 조각에서 두 번 읽힌 줄을 뺀다
    return "\n".join(lines), (sum(confs) / len(confs) if confs else 0.0), time.time() - t


def cloud_text(data, project="", opener=None):
    """클라우드 글자 읽기 한 장 → (글자, 걸린 초). 지금 쓰는 인증(google-auth)으로 부른다. 실패하면 예외."""
    import base64
    import urllib.request
    t = time.time()
    if opener is None:
        import google.auth
        import google.auth.transport.requests
        cred, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        cred.refresh(google.auth.transport.requests.Request())
        head = {"Authorization": f"Bearer {cred.token}", "Content-Type": "application/json"}
        if project:
            head["x-goog-user-project"] = project

        def opener(body):
            req = urllib.request.Request("https://vision.googleapis.com/v1/images:annotate", data=body, headers=head)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
    body = json.dumps({"requests": [{"image": {"content": base64.b64encode(data).decode("ascii")},
                                     "features": [{"type": "DOCUMENT_TEXT_DETECTION"}], "imageContext": {"languageHints": ["ko", "en"]}}]}).encode("utf-8")
    res = (json.loads(opener(body)).get("responses") or [{}])[0]
    if res.get("error"):
        raise RuntimeError(str(res["error"].get("message") or res["error"])[:120])
    return str((res.get("fullTextAnnotation") or {}).get("text") or ""), time.time() - t


# ---- 읽은 글자가 쓸 만한가, 무엇이 빠졌나 ----
_OK_CH = re.compile(r"[가-힣A-Za-z0-9]")
_ODD = re.compile(r"[^\s가-힣A-Za-z0-9.,:;()\[\]%℃°/~+\-·'\"!?&*=#@<>{}|_]")
# 판정을 가르는 낱말 (보관·온도, 성분·위험물, 인증·의료기기·효능, 고압가스)
KEY_WORDS = ("냉장", "냉동", "실온", "상온", "보관", "개봉 후", "직사광선", "서늘", "냉암소", "인화", "화기", "가연성", "고압가스", "에어로졸", "분사",
             "LPG", "부탄", "CAS", "함량", "성분", "에탄올", "알코올", "유독", "부식", "위험물", "의료기기", "허가", "신고번호", "인증번호", "형식승인",
             "효능", "효과", "치료", "완화", "예방", "살균", "소독", "KC", "안전확인", "원산지", "제조국")
_NUM = re.compile(r"-?\d+(?:\.\d+)?\s*(?:℃|°C|°|도\b|%|ml|mL|L\b|g\b|kg|MPa|ppm)|\b\d{2,7}-\d{2}-\d\b")


def quality(text, conf=None, min_chars=12):
    """OCR 글자가 온전한가 → "empty"(글자 거의 없음) | "poor"(깨짐·확신 낮음) | "ok"."""
    t = re.sub(r"\s+", "", str(text or ""))
    good = len(_OK_CH.findall(t))
    if good < min_chars:
        return "empty"
    if len(_ODD.findall(t)) / max(1, len(t)) > 0.08 or (conf is not None and 0 < conf < 0.45):
        return "poor"
    words = [w for w in re.split(r"\s+", str(text)) if w]
    if words and sum(1 for w in words if len(w) == 1) / len(words) > 0.6:   # 낱자로 흩어진 글
        return "poor"
    return "ok"


def _flat(s):
    return re.sub(r"\s+", "", str(s or "")).replace("°C", "℃").lower()


def key_terms(text):
    """글에서 판정을 가르는 것만 뽑는다 → {낱말·숫자} (띄어쓰기와 대소문자를 없앤 모양)."""
    flat = _flat(text)
    out = {_flat(w) for w in KEY_WORDS if _flat(w) in flat}
    return out | {_flat(m.group(0)) for m in _NUM.finditer(str(text or "").replace("°C", "℃"))}


def important(text):
    """판정을 가르는 내용이 든 이미지인가 (글자만으로 본다)."""
    return bool(key_terms(text))


def missed(ocr_text, ai_text):
    """AI가 읽은 글에는 있는데 OCR 글자에는 없는 낱말·숫자 (정렬한 목록)."""
    have = _flat(ocr_text)
    return sorted(k for k in key_terms(ai_text) if k not in have)
