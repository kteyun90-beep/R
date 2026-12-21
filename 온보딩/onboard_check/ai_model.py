"""AI 모델 설정: rules/ai_model.json에 적은 모델을 쓴다. 기존 엔진 파일은 고치지 않고 실행 중에만 바꾼다.

- 모델 이름: 기존 엔진의 모듈마다 들어 있는 GEMINI_MODEL 값을 바꾼다 (이미 있는 값만)
- 글자 질문: 기존 엔진은 예전 SDK로 us-central1에 묻는다. 새 모델은 그 지역에 없을 수 있어
  같은 호출을 google-genai SDK와 설정한 지역(global)으로 보낸다. 이미지·서류 질문은 원래 global이라 그대로다.
- 비용: 기존 기록 기능의 단가는 예전 모델 기준이라, 기록된 토큰에 설정 파일의 단가를 곱해 다시 계산한다
"""
import datetime
import importlib
import json
import os
import sys
import types as pytypes

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "ai_model.json")


def load(path=None):
    """설정 {"model", "location", "prices"}. 파일이 없으면 기존 엔진 모델 그대로(model=''). 형식이 틀리면 오류."""
    d = {}
    p = path or PATH
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    return {"model": (os.environ.get("ONBOARD_AI_MODEL") or d.get("model") or "").strip(),
            "location": (os.environ.get("ONBOARD_AI_LOCATION") or d.get("location") or "global").strip(),
            "prices": d.get("prices") or {}}


def _record(um):
    try:
        importlib.import_module("engine.collect.cost_tracker").record(
            "text", getattr(um, "prompt_token_count", 0) or 0,
            (getattr(um, "candidates_token_count", 0) or 0) + (getattr(um, "thoughts_token_count", 0) or 0))
    except Exception:
        pass


GENAI_HELP = "AI 라이브러리 없음 → 이 프로그램을 실행하는 파이썬에 google-genai 설치 필요 (pip install google-genai)"


def ensure_genai():
    """이미지·서류 질문에 쓰는 google-genai가 있는지 본다 → "genai" | "old_sdk" | "none".

    없으면 예전 SDK(vertexai)로 같은 질문을 보내는 대역을 'google.genai' 자리에 끼운다 (기존 엔진과 이 프로그램 모두 그 이름으로 부른다).
    둘 다 없으면 "none": AI 질문은 모두 실패하고, 결과표에 설치 안내가 나온다."""
    try:
        importlib.import_module("google.genai.types")
        return "old_sdk" if getattr(sys.modules["google.genai"], "_stand_in", False) else "genai"
    except Exception:
        pass
    try:
        vx = importlib.import_module("vertexai")
        gm = importlib.import_module("vertexai.generative_models")
        Model, OldPart, OldContent = gm.GenerativeModel, gm.Part, gm.Content  # 나중에 글자 질문 경로를 바꿔도 원래 것을 쓴다
    except Exception:
        return "none"

    class Part:
        from_text = staticmethod(lambda text: OldPart.from_text(text))
        from_bytes = staticmethod(lambda data, mime_type: OldPart.from_data(data=data, mime_type=mime_type))

    class _Models:
        def __init__(self, project, location):
            self.project, self.location = project, location

        def generate_content(self, model, contents, config=None):
            vx.init(project=self.project, location=self.location)
            cfg = {k: v for k, v in (config or {}).items() if v is not None}
            return Model(model).generate_content(contents, **({"generation_config": cfg} if cfg else {}))

    class Client:
        def __init__(self, vertexai=True, project=None, location="global", **k):
            self.models = _Models(project, location)

    types = pytypes.ModuleType("google.genai.types")
    types.Part, types.Content = Part, (lambda role="user", parts=(): OldContent(role=role, parts=list(parts)))
    types.GenerateContentConfig = lambda **k: dict(k)
    genai = pytypes.ModuleType("google.genai")
    genai.Client, genai.types, genai._stand_in = Client, types, True
    try:
        top = importlib.import_module("google")
    except Exception:
        top = sys.modules["google"] = pytypes.ModuleType("google")
    top.genai = genai
    sys.modules["google.genai"], sys.modules["google.genai.types"] = genai, types
    return "old_sdk"


def text_model_class(project, location):
    """예전 SDK의 GenerativeModel과 같은 모양(generate_content(글자).text)으로, google-genai에 묻는 클래스."""
    class GenerativeModel:
        def __init__(self, model_name, *a, **k):
            self.model_name = model_name

        def generate_content(self, contents, *a, **k):
            from google import genai
            client = genai.Client(vertexai=True, project=project, location=location)
            resp = client.models.generate_content(model=self.model_name, contents=contents)
            _record(getattr(resp, "usage_metadata", None))
            return resp

        generate_content._watched = True  # 실패는 안쪽의 google-genai 호출에서 이미 기록된다
    return GenerativeModel


def _route_text(project, location, modules=()):
    try:
        gm = importlib.import_module("vertexai.generative_models")
    except Exception:  # 예전 SDK가 없거나 이 기능이 빠진 버전
        top = sys.modules.get("vertexai")
        if top is None:
            try:
                top = importlib.import_module("vertexai")
            except Exception:
                top = sys.modules["vertexai"] = pytypes.ModuleType("vertexai")
                top.init = lambda *a, **k: None
        gm = sys.modules["vertexai.generative_models"] = pytypes.ModuleType("vertexai.generative_models")
        top.generative_models = gm
    cls = gm.GenerativeModel = text_model_class(project, location)
    # 엔진 모듈이 파일 맨 위에서 미리 가져다 둔 것(from … import GenerativeModel)과 preview 경로도 같이 바꾼다
    for m in modules:
        if getattr(m, "GenerativeModel", None) is not None:
            m.GenerativeModel = cls
    pv = sys.modules.get("vertexai.preview.generative_models")
    if pv is not None and getattr(pv, "GenerativeModel", None) is not None:
        pv.GenerativeModel = cls


def apply(config, modules, setting=None):
    """설정한 모델을 적용하고 실제로 쓰는 모델 이름을 돌려준다. 기존 엔진과 같은 모델이면 아무것도 바꾸지 않는다."""
    s = setting or load()
    old = getattr(config, "GEMINI_MODEL", None)
    if not old or not s["model"]:
        return old or ""
    if s["model"] == old:
        # 기존 엔진 설정이 이미 같은 모델이어도, 글자 질문은 예전 SDK가 us-central1로 보내므로 설정한 위치로 돌린다
        if s["location"] != "us-central1":
            _route_text(getattr(config, "GCP_PROJECT", None), s["location"], modules)
        return old
    for m in (config, *modules):
        if getattr(m, "GEMINI_MODEL", None):
            m.GEMINI_MODEL = s["model"]
    _route_text(getattr(config, "GCP_PROJECT", None), s["location"], modules)
    return s["model"]


def reprice(summary, model, setting=None, today=None):
    """기록된 토큰으로 비용을 다시 계산한다. 단가를 모르는 모델이면 비용을 '단가 모름'으로 둔다."""
    if not summary:
        return summary
    s = setting or load()
    day = today or datetime.date.today().isoformat()
    rows = [r for r in s["prices"].get(model, []) if r["from"] <= day]
    out = {k: v for k, v in summary.items() if k != "by_type"}
    out["model"] = model
    if not rows:
        out.update(total_cost=None, total_cost_display="단가 모름")
        return out
    r = max(rows, key=lambda x: x["from"])
    cost = (summary.get("total_tokens_in", 0) * r["in"] + summary.get("total_tokens_out", 0) * r["out"]) / 1_000_000
    out.update(total_cost=round(cost, 4), total_cost_display=f"${cost:.4f}")
    return out
