"""AI 보정: 두 OCR이 다르게 읽은 곳만 이미지를 보고 판정하게 함 (선택 기능, 기본은 꺼짐).

- ollama : 이 PC에서 돌리는 무료 모델 (이미지가 PC 밖으로 나가지 않음). Ollama 설치와 비전 모델이 필요.
- gemini : Google AI Studio 무료 등급 API. 표시사항 이미지가 Google 서버로 전송됨.

AI가 글자를 지어내지 못하도록, 전체를 다시 쓰게 하지 않고 '엇갈린 곳'의 a/b 중 고르거나 짧게 바로잡는 것만 받아들임.
API 키는 화면에서 입력한 값을 메모리에만 두고 파일에 쓰지 않음 (툴을 끄면 사라짐). 종류와 모델 이름만 config.json 에 저장.
"""
from __future__ import annotations

import base64
import io
import json
import urllib.error
import urllib.request

import lawcache as lc
import ocr_engine

OLLAMA = "http://127.0.0.1:11434"
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
PROVIDERS = {"ollama": "내 PC의 AI (Ollama)", "gemini": "Google Gemini (무료 등급)"}
MAX_DIFFS = 60

_S = {"key": "", "loaded": False, "provider": "", "model": ""}


class AiError(Exception):
    pass


def _load():
    if not _S["loaded"]:
        cfg = lc.load_config()
        _S.update(provider=cfg.get("ai_provider", ""), model=cfg.get("ai_model", ""), loaded=True)


def status() -> dict:
    _load()
    p = _S["provider"]
    ready = bool(p and _S["model"] and (p != "gemini" or _S["key"]))
    return {"provider": p, "model": _S["model"], "key_set": bool(_S["key"]), "ready": ready,
            "external": p == "gemini", "providers": PROVIDERS}


def configure(provider: str, model: str, key: str | None = None):
    _load()
    if provider and provider not in PROVIDERS:
        raise ValueError("AI 종류가 올바르지 않아요")
    if key is not None and key.strip():
        if len(key) > 300 or any(c.isspace() for c in key.strip()):
            raise ValueError("API 키 형식이 올바르지 않아요")
        _S["key"] = key.strip()
    if provider != "gemini":
        _S["key"] = ""
    _S.update(provider=provider, model=model.strip()[:100] if provider else "")
    lc.save_config(ai_provider=_S["provider"], ai_model=_S["model"])       # 키는 저장하지 않음


def _http(url: str, payload=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8") if payload is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:
        body = ex.read().decode("utf-8", "replace")[:300]
        try:
            body = json.loads(body).get("error", {}).get("message", body) if body.startswith("{") else body
        except (ValueError, AttributeError):
            pass
        raise AiError(f"AI 서버가 요청을 거절했어요 ({ex.code}): {body}")
    except (urllib.error.URLError, OSError) as ex:
        raise AiError(f"AI 서버에 연결하지 못했어요: {getattr(ex, 'reason', ex)}")
    except ValueError:
        raise AiError("AI 서버의 응답을 읽지 못했어요")


def list_models(provider: str, key: str | None = None) -> list[str]:
    if provider == "ollama":
        try:
            data = _http(OLLAMA + "/api/tags", timeout=5)
        except AiError:
            raise AiError("이 PC에서 Ollama를 찾지 못했어요. Ollama를 설치하고 비전 모델을 받은 뒤 다시 눌러 주세요.")
        return sorted(m["name"] for m in data.get("models", []))
    if provider == "gemini":
        key = (key or "").strip() or _S["key"]
        if not key:
            raise AiError("API 키를 입력해 주세요")
        data = _http(GEMINI + "/models?pageSize=200", headers={"x-goog-api-key": key}, timeout=20)
        names = [m["name"].split("/", 1)[-1] for m in data.get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
        return sorted(names, key=lambda n: ("flash" not in n, n))
    raise ValueError("AI 종류가 올바르지 않아요")


PROMPT = """식품 표시사항 이미지입니다. 두 개의 OCR 프로그램이 서로 다르게 읽은 곳의 목록을 드립니다.
각 항목마다 이미지에 실제로 인쇄된 글자가 a 와 b 중 어느 쪽인지 고르세요.
- "line" 은 그 글자가 들어 있는 줄이고, a 와 b 는 그 줄에서 엇갈린 부분입니다. 빈 문자열은 '그 자리에 글자가 없음'을 뜻합니다.
- 둘 다 틀렸고 이미지에서 글자가 분명히 보이면 pick 을 "other" 로 하고 text 에 그 부분의 올바른 글자만 적으세요.
- 이미지에서 확인할 수 없으면 pick 을 "unsure" 로 하세요. 추측하지 마세요.
아래 형식의 JSON 만 출력하세요.
{"answers": [{"id": 1, "pick": "a"}, {"id": 2, "pick": "other", "text": "..."}]}

목록:
"""


def _jpeg(im, limit=2400) -> str:
    im = im.convert("RGB")
    if max(im.size) > limit:
        f = limit / max(im.size)
        im = im.resize((round(im.width * f), round(im.height * f)))
    bio = io.BytesIO()
    im.save(bio, "JPEG", quality=92)
    return base64.b64encode(bio.getvalue()).decode("ascii")


def _ask(im, prompt: str) -> str:
    p, model = _S["provider"], _S["model"]
    if p == "ollama":
        r = _http(OLLAMA + "/api/chat", {"model": model, "stream": False, "format": "json", "options": {"temperature": 0},
                                         "messages": [{"role": "user", "content": prompt, "images": [_jpeg(im)]}]}, timeout=300)
        return (r.get("message") or {}).get("content", "")
    r = _http(f"{GEMINI}/models/{model}:generateContent",
              {"contents": [{"parts": [{"inline_data": {"mime_type": "image/jpeg", "data": _jpeg(im)}}, {"text": prompt}]}],
               "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}},
              headers={"x-goog-api-key": _S["key"]}, timeout=120)
    try:
        return "".join(part.get("text", "") for part in r["candidates"][0]["content"]["parts"])
    except (KeyError, IndexError, TypeError):
        raise AiError("AI가 답을 주지 않았어요")


def apply(im, lines: list[dict]) -> dict:
    """lines 의 엇갈린 곳을 AI 판정으로 고침 (제자리 수정). 결과 요약을 돌려줌."""
    _load()
    todo = ocr_engine.diffs(lines)[:MAX_DIFFS]
    info = {"provider": _S["provider"], "model": _S["model"], "asked": len(todo), "changed": 0, "unsure": 0, "error": None}
    if not todo:
        return info
    listing = json.dumps([{"id": d["id"], "line": d["context"], "a": d["a"].strip(), "b": d["b"].strip()} for d in todo],
                         ensure_ascii=False, indent=0)
    try:
        raw = _ask(im, PROMPT + listing)
        s, e = raw.find("{"), raw.rfind("}")
        answers = json.loads(raw[s:e + 1]).get("answers", [])
    except AiError as ex:
        info["error"] = str(ex)
        return info
    except (ValueError, AttributeError):
        info["error"] = "AI의 답을 이해하지 못했어요 (형식이 맞지 않음)"
        return info
    by_id = {d["id"]: d for d in todo}
    for a in answers if isinstance(answers, list) else []:
        d = by_id.get(a.get("id")) if isinstance(a, dict) else None
        if not d:
            continue
        part = lines[d["line"]]["parts"][d["part"]]
        pick = a.get("pick")
        if pick in ("a", "b"):
            info["changed"] += part["pick"] != pick
            part.update(pick=pick, by="ai")
            part.pop("ai", None)
        elif pick == "other":
            t = str(a.get("text") or "")
            # 짧게 바로잡는 것만 허용 (엇갈린 부분보다 훨씬 긴 글자는 지어낸 것으로 보고 버림)
            if t.strip() and "\n" not in t and len(t) <= max(len(d["a"]), len(d["b"])) + 3:
                tail = " " if part[part["pick"]].endswith(" ") else ""
                part.update(ai=t.strip() + tail, by="ai")
                info["changed"] += 1
            else:
                info["unsure"] += 1
        else:
            info["unsure"] += 1
    for l in lines:
        if l.get("parts"):
            l["text"] = ocr_engine.text_of(l["parts"])
    return info
