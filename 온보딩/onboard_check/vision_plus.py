"""이미지 분석 보강: 기존 엔진 파일은 고치지 않고, 실행 중에만 이미지 분석 함수를 감싼다.

1. 같은 답: 온도 0, 답 형식(JSON) 고정 → 같은 이미지는 같은 답, '답을 읽지 못함' 감소
2. 다시 시도: 이미지 다운로드·분석이 실패하면 잠깐 기다렸다가 다시 (최대 3번)
3. 긴 이미지 잘라 읽기: 세로로 긴 상세 이미지는 위아래로 겹치게 잘라 조각마다 읽고 답을 합친다
   (모델이 큰 이미지를 줄여 보면서 작은 글씨가 뭉개지는 것을 막음)
4. 같은·비슷한 이미지:
   - 파일 내용이 완전히 같으면 예전 답을 다시 쓴다 (주소만 다른 재업로드)
   - 눈으로 거의 같으면(이미지 지문이 가까우면) 다시 읽고, 판정에 쓰이는 답이 예전과 다르면
     <캐시>/image_fp/mismatch.jsonl 에 남긴다 → 이미지 판독 확인 화면에서 먼저 볼 것
     (이미지가 실제로 바뀌었거나, AI가 둘 중 하나를 잘못 읽은 것)

5. 실패 원인 기록: 기존 엔진은 이미지를 못 받거나 분석이 실패하면 말없이 건너뛴다 (상세 10장 중 3장만 분석되는 원인).
   실패한 이미지와 원인(다운로드 시간 초과, HTTP 오류, 모델 오류 등)을 <캐시>/image_fp/fail.jsonl 에 남긴다
6. 형식 맞추기: 파일 앞부분으로 실제 형식을 보고 모델에 알려 준다. GIF·BMP처럼 모델이 못 여는 형식은 PNG로 바꿔 보낸다
   (기존 엔진은 PNG가 아니면 모두 JPEG로 보냄)
7. 다운로드가 실패하면 기다리는 시간을 늘려(45초) 다시 받는다 (긴 상세 이미지는 파일이 커서 15초 안에 못 받기도 함)

AI 호출: 긴 이미지만 조각 수만큼 늘어난다. 나머지는 기존과 같다.
OpenCV(cv2)가 없으면 3·4의 지문은 건너뛰고 1·2만 적용한다.
되돌리기: legacy 명령에 --vision-classic
"""
import hashlib
import json
import os
import threading
import time
import urllib.request

try:
    import cv2
    import numpy as np
except Exception:  # OpenCV가 없는 환경
    cv2 = None
    np = None

from .imgcheck import FIELDS, parse_answer

TALL_RATIO = 2.5      # 세로가 가로의 2.5배 이상이고
TALL_MIN_H = 1800     # 높이 1800px 이상이면 잘라 읽는다
TILE_RATIO = 1.5      # 조각 높이 = 가로 × 1.5
OVERLAP = 0.12        # 조각끼리 12% 겹침 (경계의 글자가 잘리지 않게)
MAX_TILES = 8
NEAR_BITS = 5         # 이미지 지문(64비트) 차이가 이 이하면 '거의 같은 이미지'
JOIN_KEYS = {"storage", "processing", "summary", "not_medical_quote", "gas_text"}
EMPTY = {"", "none", "unclear", "null", "없음"}


# ---------------------------------------------------------------- 형식
MODEL_TYPES = {"image/png", "image/jpeg", "image/webp"}
SLOW_TIMEOUT = 45


def sniff_mime(b):
    """파일 앞부분으로 실제 이미지 형식. 모르면 ''."""
    b = b or b""
    if b.startswith(b"\x89PNG"):
        return "image/png"
    if b.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b.startswith(b"BM"):
        return "image/bmp"
    return ""


def to_model_image(b, mime="image/jpeg"):
    """(내용, 형식): 모델이 여는 형식이면 그대로(형식만 바로잡음), 아니면 PNG로 바꿔서. 못 바꾸면 원래 것."""
    real = sniff_mime(b)
    if real in MODEL_TYPES:
        return b, real
    if not real:
        return b, mime
    try:  # GIF는 첫 장면만
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(b))
        im.seek(0)
        out = io.BytesIO()
        im.convert("RGB").save(out, "PNG")
        return out.getvalue(), "image/png"
    except Exception:
        pass
    if cv2 is not None:
        try:
            img = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)
            ok, buf = cv2.imencode(".png", img) if img is not None else (False, None)
            if ok:
                return buf.tobytes(), "image/png"
        except Exception:
            pass
    return b, real


def short_error(e):
    msg = " ".join(str(e or "").split())[:80]
    return type(e).__name__ + (f" ({msg})" if msg else "")


# ---------------------------------------------------------------- 조각 나누기·합치기
def tile_boxes(h, w):
    """잘라 읽을 (위, 아래) 목록. 자를 필요가 없으면 []."""
    if w <= 0 or h < max(TALL_MIN_H, TALL_RATIO * w):
        return []
    tile_h = int(w * TILE_RATIO)
    step = int(tile_h * (1 - OVERLAP))
    if (h - tile_h) / step + 1 > MAX_TILES:  # 너무 많으면 조각을 키운다
        tile_h = int(h / (MAX_TILES * (1 - OVERLAP) + OVERLAP)) + 1
        step = int(tile_h * (1 - OVERLAP))
    out, top = [], 0
    while True:
        bottom = min(h, top + tile_h)
        out.append((top, bottom))
        if bottom >= h:
            return out
        top += step


def split_image(img_bytes):
    """긴 이미지 → [jpeg bytes, ...]. 자르지 않으면 []."""
    if cv2 is None:
        return []
    try:
        img = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        return []
    if img is None:
        return []
    h, w = img.shape[:2]
    out = []
    for top, bottom in tile_boxes(h, w):
        ok, buf = cv2.imencode(".jpg", img[top:bottom], [cv2.IMWRITE_JPEG_QUALITY, 92])
        if not ok:
            return []
        out.append(buf.tobytes())
    return out


def _meaningful(v):
    if v is None or v is False:
        return False
    if isinstance(v, (list, dict)):
        return bool(v)
    return str(v).strip().lower() not in EMPTY


def merge_answers(answers):
    """조각별 답(dict) → 한 장의 답. 글자는 이어 붙이고, 예/아니오는 하나라도 예면 예."""
    answers = [a for a in answers if isinstance(a, dict)]
    if not answers:
        return None
    out = {}
    for k in dict.fromkeys(k for a in answers for k in a):
        vals = [a[k] for a in answers if k in a]
        if all(isinstance(v, bool) for v in vals):
            out[k] = any(vals)
        elif any(isinstance(v, list) for v in vals):
            seen = []
            for v in vals:
                for x in (v if isinstance(v, list) else [v]):
                    if _meaningful(x) and x not in seen:
                        seen.append(x)
            out[k] = seen
        else:
            good = list(dict.fromkeys(str(v).strip() for v in vals if _meaningful(v)))
            if k in JOIN_KEYS:
                out[k] = " / ".join(good)
            else:
                out[k] = good[0] if good else vals[0]
    out["_tiles"] = len(answers)
    return out


# ---------------------------------------------------------------- 이미지 지문
def fingerprint(img_bytes):
    """(파일 내용 sha1, 64비트 차이 해시 또는 None)."""
    sha = hashlib.sha1(img_bytes).hexdigest()
    if cv2 is None:
        return sha, None
    try:
        img = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_GRAYSCALE)
        small = cv2.resize(img, (9, 8), interpolation=cv2.INTER_AREA)
    except Exception:
        return sha, None
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    return sha, int("".join("1" if b else "0" for b in bits), 2)


def _norm(v):
    if isinstance(v, list):
        return tuple(sorted(str(x).strip().lower() for x in v if _meaningful(x)))
    if isinstance(v, bool) or v is None:
        return bool(v)
    s = str(v).strip().lower()
    return "" if s in EMPTY else s


def answer_diff(a, b):
    """판정에 쓰이는 항목 중 두 답이 다른 것: {항목: [예전, 지금]}."""
    out = {}
    for k, _, _ in FIELDS:
        if k in a or k in b:
            if _norm(a.get(k)) != _norm(b.get(k)):
                out[k] = [a.get(k), b.get(k)]
    return out


# ---------------------------------------------------------------- 감싸기
class VisionPlus:
    def __init__(self, vision, cache_dir, ask=None, tiles=True, sleep=time.sleep, waits=(2, 6)):
        self.vision = vision
        self.dir = os.path.join(cache_dir, "image_fp")
        self.ask = ask or self._ask_model  # (프롬프트, 이미지 bytes, mime, JSON 여부) → 글자. 테스트에서 바꿔 끼움
        # 모델 이름을 모르는 엔진(시험용 가짜 엔진 등)에서는 모델 호출 함수는 바꾸지 않는다
        self.can_ask = ask is not None or bool(getattr(vision, "GEMINI_MODEL", None))
        self.tiles = tiles
        self.sleep, self.waits = sleep, waits
        self.lock = threading.Lock()
        self.index = []      # [{sha, dhash, hash, viid, ans}]
        self.pending = {}    # 답 글자 → (sha, dhash)
        self.stats = {"재사용": 0, "잘라읽음": 0, "다시시도": 0, "엇갈림": 0, "형식변환": 0, "실패": 0}
        self.last_error = ""
        self._load_index()

    # -- 저장
    def _load_index(self):
        try:
            with open(os.path.join(self.dir, "index.jsonl"), encoding="utf-8") as f:
                for line in f:
                    try:
                        self.index.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass

    def _append(self, name, rec):
        os.makedirs(self.dir, exist_ok=True)
        with self.lock, open(os.path.join(self.dir, name), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _saved_answer(self, sha):
        try:
            with open(os.path.join(self.dir, sha + ".json"), encoding="utf-8") as f:
                return json.load(f).get("raw")
        except (OSError, ValueError):
            return None

    # -- 모델 호출 (기존 엔진과 같은 모델·프로젝트, 온도 0, JSON 답)
    def _ask_model(self, prompt, img_bytes, mime, as_json):
        from google import genai
        from google.genai import types
        client = genai.Client(vertexai=True, project=getattr(self.vision, "GCP_PROJECT", None), location="global")
        cfg = types.GenerateContentConfig(temperature=0, **({"response_mime_type": "application/json"} if as_json else {}))
        resp = client.models.generate_content(
            model=getattr(self.vision, "GEMINI_MODEL"),
            contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt),
                                                        types.Part.from_bytes(data=img_bytes, mime_type=mime)])],
            config=cfg)
        try:
            from engine.collect.cost_tracker import record
            um = resp.usage_metadata
            record("vision", getattr(um, "prompt_token_count", 0) or 0,
                   (getattr(um, "candidates_token_count", 0) or 0) + (getattr(um, "thoughts_token_count", 0) or 0))
        except Exception:
            pass
        return resp.text

    def _ask_retry(self, prompt, img_bytes, mime, as_json):
        for i in range(len(self.waits) + 1):
            try:
                text = self.ask(prompt, img_bytes, mime, as_json)
                if text and text.strip() and (not as_json or parse_answer({"result": text}) is not None):
                    return text
                self.last_error = "빈 답" if not (text and text.strip()) else "답 형식 오류"
            except Exception as e:
                self.last_error = short_error(e)
            if i < len(self.waits):
                self.stats["다시시도"] += 1
                self.sleep(self.waits[i])
        return None

    # -- 기존 함수 대신 쓰는 것들
    def fail(self, stage, cdn_path, why):
        self.stats["실패"] += 1
        tail = (str(cdn_path or "").rsplit("/", 1)[-1] if stage == "다운로드" else str(cdn_path or ""))[:80]
        self._append("fail.jsonl", {"stage": stage, "file": tail, "hash": hashlib.md5(str(cdn_path).encode()).hexdigest(),
                                    "why": why, "at": time.strftime("%Y-%m-%d %H:%M:%S")})

    def _slow_fetch(self, cdn_path):
        """기존 엔진과 같은 주소로, 기다리는 시간만 늘려 받는다 → (내용, 실패 원인)."""
        base = getattr(self.vision, "CDN_BASE", "") or ""
        url = cdn_path if str(cdn_path).startswith("http") else base + str(cdn_path)
        if not url.startswith("http"):
            return None, "이미지 주소를 만들 수 없음"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=SLOW_TIMEOUT) as resp:
                return resp.read(), ""
        except Exception as e:
            return None, short_error(e)

    def download(self, orig):
        def wrapper(cdn_path, *a, **k):
            for i in range(len(self.waits) + 1):
                out = orig(cdn_path, *a, **k)
                if out:
                    return out
                if i < len(self.waits):
                    self.stats["다시시도"] += 1
                    self.sleep(self.waits[i])
            out, why = self._slow_fetch(cdn_path)
            if out:
                return out
            self.fail("다운로드", cdn_path, why or "실패")
            return None
        return wrapper

    def analyze(self, image_bytes, mime_type="image/jpeg"):
        fixed, real = to_model_image(image_bytes, mime_type)
        if fixed is not image_bytes:
            self.stats["형식변환"] += 1
        image_bytes, mime_type = fixed, real
        sha, dh = fingerprint(image_bytes)
        raw = self._saved_answer(sha)
        if raw:
            self.stats["재사용"] += 1
        else:
            prompt = getattr(self.vision, "VISION_PROMPT", "")
            parts = split_image(image_bytes) if self.tiles else []
            if parts:
                answers = [parse_answer({"result": self._ask_retry(prompt, p, "image/jpeg", True) or ""}) for p in parts]
                if any(a is None for a in answers):  # 조각 하나라도 못 읽으면 통째로 한 번 더
                    raw = self._ask_retry(prompt, image_bytes, mime_type, True)
                else:
                    raw = json.dumps(merge_answers(answers), ensure_ascii=False)
                    self.stats["잘라읽음"] += 1
            else:
                raw = self._ask_retry(prompt, image_bytes, mime_type, True)
            if not raw:
                self.fail("분석", f"내용 {sha[:12]} {mime_type} {len(image_bytes) // 1024}KB", self.last_error or "실패")
                return None
            os.makedirs(self.dir, exist_ok=True)
            with open(os.path.join(self.dir, sha + ".json"), "w", encoding="utf-8") as f:
                json.dump({"raw": raw, "dhash": dh}, f, ensure_ascii=False)
        with self.lock:
            self.pending[raw] = (sha, dh)
        return {"raw": raw}

    def save(self, orig):
        def wrapper(cdn_path, viid, result, *a, **k):
            h = orig(cdn_path, viid, result, *a, **k)
            with self.lock:
                sha, dh = self.pending.pop(result, (None, None))
            if sha:
                self.note(sha, dh, h, str(viid), parse_answer({"result": result}) or {})
            return h
        return wrapper

    def note(self, sha, dh, h, viid, ans):
        """새로 저장한 이미지를 지문 목록에 넣고, 거의 같은 이전 이미지와 답이 다르면 기록."""
        keep = {k: ans.get(k) for k, _, _ in FIELDS if k in ans}
        if dh is not None:
            for old in reversed(self.index):
                if old.get("hash") == h or old.get("dhash") is None:
                    continue
                dist = bin(int(old["dhash"]) ^ dh).count("1")
                if dist <= NEAR_BITS:
                    diff = answer_diff(old.get("ans") or {}, keep)
                    if diff:
                        self.stats["엇갈림"] += 1
                        self._append("mismatch.jsonl", {"hash": h, "viid": viid, "other_hash": old.get("hash"),
                                                        "other_viid": old.get("viid"), "same_file": old.get("sha") == sha,
                                                        "distance": dist, "fields": diff})
                    break
        rec = {"sha": sha, "dhash": dh, "hash": h, "viid": viid, "ans": keep}
        with self.lock:
            self.index.append(rec)
        self._append("index.jsonl", rec)

    def ask_with_prompt(self, image_bytes, prompt, mime_type="image/jpeg"):
        return self._ask_retry(prompt, image_bytes, mime_type, "json" in str(prompt).lower())

    def install(self):
        v = self.vision
        if getattr(v, "_vision_plus", False):
            return self
        if hasattr(v, "_download_cdn_image"):
            v._download_cdn_image = self.download(v._download_cdn_image)
        if hasattr(v, "_analyze_image") and self.can_ask:
            v._analyze_image = self.analyze
        if hasattr(v, "_analyze_image_with_prompt") and self.can_ask:
            v._analyze_image_with_prompt = self.ask_with_prompt
        if hasattr(v, "_save_vision_cache"):
            v._save_vision_cache = self.save(v._save_vision_cache)
        v._vision_plus = True
        return self


def load_mismatch(cache_dir):
    """이미지 판독 확인 화면용: 이미지 해시 → 엇갈림 기록 목록."""
    out = {}
    try:
        with open(os.path.join(cache_dir, "image_fp", "mismatch.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                for key, other in (("hash", "other_hash"), ("other_hash", "hash")):
                    if r.get(key):
                        out.setdefault(r[key], []).append(dict(r, me=key))
    except OSError:
        pass
    return out
