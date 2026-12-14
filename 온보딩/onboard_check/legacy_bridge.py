"""기존 엔진(v9 계열)을 불러 제품마다 새 엔진 입력을 만든다.

기존 엔진 폴더(안에 engine/ 패키지가 있는 폴더)를 지정하면, 기존 엔진의 함수를 그대로 써서
상품 데이터 → 이미지 → 분류 → 서류 검증 → 판정 문맥을 만들고, 변환된 규칙이 읽는 facts 값을 뽑는다.

기존 엔진과 다른 점은 세 가지다.

1. "못 찾음"과 "없음"을 구분한다.
   기존 엔진의 조건 계산은 못 찾았을 때 기본값("서류없음", "비대상", "표시 없음" 등)을 돌려준다.
   여기서는 찾은 값(양성)은 그대로 쓰고, 기본값은 그 값을 구하는 데 쓴 출처가 온전할 때만 인정한다.
   출처가 실패했으면 fact를 비운다 (새 엔진에서 HOLD).
     understand  상품 이해(LLM) 실패 또는 캐시 없음
     graph       그래프 DB 조회 실패 (기존 엔진은 조용히 REJECT 기본값 사용)
     vision      이미지 일부가 분석되지 않았거나 결과를 읽지 못함
     docs        첨부 서류가 있는데 파싱 결과가 없거나 일부 실패
     storage     보관방법 대조 실패
     product     상품 데이터 자체를 찾지 못함

2. 기존 엔진에 계산 코드가 없던 값을 채운다 (아래 "보완 계산").
   기존 엔진이 이미 만들어 둔 자료(분류 결과, 이미지 글자, 서류 파싱 결과)만 쓰고 새 외부 호출은 없다.
     seller_cancel        상품명의 입점취소 문구
     sdp_quality          상세 이미지 유무, 한글 유무
     label_hazard_mark    이미지와 고시의 위험물 유별 표기
     label_medical        고시 + 이미지의 의료기기 표시
     tf_status            분류 결과의 꽃불류
     cate5_origin         고시 원산지, 이미지의 원산지 표기
     grain_variable_info  분류 결과의 가변정보
     cas_tg_result        MSDS 파싱 결과의 규제물질과 함량
     hpg_cert_pressure    고압가스확인서 파싱 결과
     EXC_MD_COMPONENT     상품명에 증정/사은품/구성품이 없으면 '아님'

3. 상품 이해(LLM) 결과를 저장한다. 기존 엔진은 메모리에만 두어 실행마다 다시 부르고,
   실패하면 빈 값으로 "비대상" 처리했다. 성공한 결과만 <cache>/understand/ 에 저장해 재사용한다.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import re
import sys

SKIP = object()  # 이 제품에는 해당 없는 값 (비우되 '확인 불가'로 세지 않음)

# ---- 기존 엔진 노드: (의존 출처, 못 찾았을 때 돌려주는 기본값) ----
# 기본값이 나왔는데 의존 출처가 실패했으면 '확인 불가'로 본다. 기본값이 아닌 값은 찾은 것이므로 그대로 쓴다.
NODES = {
    "DG_S1_HAZARD_TEST": ({"docs"}, "서류없음"),
    "DG_S2_MSDS15": ({"docs"}, "서류없음"),
    "DG_S2_MSDS9": ({"docs"}, "자료없음"),
    "DG_S3_PLEDGE": ({"docs"}, "불완전"),
    "MD_PERMIT_CHECK": ({"docs"}, "형식 불일치"),
    "MD_NOT_DEVICE": ({"understand"}, "명시 없음"),
    "MD_CHECK_NEEDED": ({"understand"}, "해당없음"),
    "ML_REAL_MD_CHECK": ({"docs"}, "서류 없음"),
    "HPG_ROOT": ({"understand"}, "비대상"),
    "HPG_AXIAL_CHECK": ({"understand"}, "비축압식"),
    "HPG_KFI_CHECK": ({"docs"}, "불일치/실패"),
    "CF_FOOD_CHECK": ({"understand"}, "Non-food"),
    "CF_FOOD_REPORT": ({"docs"}, "서류 불완전"),
}
# 서류는 있는데 기본값이 나온 경우: 기존 엔진이 내용을 읽지 못한 것
DOC_FALLBACK = {"DG_S1_HAZARD_TEST": "위험물판정시험결과서", "DG_S2_MSDS15": "MSDS"}
CHECKS = {
    "CHK_SOLEMN_SDP": {"understand", "vision"},
    "CHK_SOLEMN_DOC": {"docs"},
    "CHK_SOLEMN_VISION": {"understand", "vision"},
    "CHK_SOLEMN_CATEGORY": {"understand"},
}
GATES = ("gate_ML", "gate_MD", "gate_CF", "gate_DG", "gate_HPG", "gate_food", "gate_TF", "gate_SC", "gate_HPG_CERT", "gate_TG", "hpg_plain_container")

# ---- 보완 계산에 쓰는 문구 (판정 트리의 노드 설명에서 가져옴) ----
CANCEL_RE = re.compile(r"(사용|등록)\s*[xX×]|판매\s*중지|코드\s*변경")
HAZARD_RE = re.compile(r"제\s*[1-6]\s*류(?!\s*의약)|제?\s*[1-4]\s*석유류|특수\s*인화물")
SANCTIONED = ["이란", "북한", "조선민주주의인민공화국", "쿠바", "Iran", "Cuba", "DPRK"]
ORIGIN_RE = re.compile(r"(원산지|제조국)\s*[:：]?\s*([^\n,;]{1,20})")
GIFT_WORDS = ["증정", "사은품", "구성품"]
# "이름은 규제 품목 같지만 실제로는 대상이 아닌 유형" 표. 규칙 파일(rules/legacy_patch.json)의 out_of_scope 에 있다.
# 코드를 고치지 않고 표에 줄을 추가해 늘린다. 예: 도장 도구, 가스를 쓰지 않는 전기식 라이터.
OOS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "legacy_patch.json")


def load_out_of_scope(path=None):
    try:
        with open(path or OOS_PATH, encoding="utf-8") as f:
            return json.load(f).get("out_of_scope", [])
    except (OSError, ValueError):
        return []


def oos_key(row):
    return "oos_" + row["id"]


def oos_status(row, name, other_text, hazard_mark_found, text_incomplete_why=""):
    """상품이 표의 한 유형(row)에 해당해 검수를 면제해도 되는지. (값, 이유)를 돌려준다.

    True   상품명이 그 유형이고, 막는 단어·위험물 표기가 없고, 자료를 다 읽었음 → 면제
    False  그 유형이 아님 → 면제 없이 정상 검사
    None   그 유형으로 보이지만 확정할 수 없음 → 면제하지 않고 정상 검사, 이유를 남김
    """
    label = row.get("label", row["id"])
    if not name:
        return None, "상품명 없음"
    if not any(w in name for w in row.get("name_any", [])):
        return False, ""
    if hazard_mark_found:
        return None, f"{label}(으)로 보이지만 위험물 유별 표기가 있음"
    hit = next((w for w in row.get("name_block", []) if w in name), "")
    if hit:
        return None, f"{label}(으)로 보이지만 상품명에 '{hit}'가 있어 확정할 수 없음"
    hit = next((w for w in row.get("text_block", []) if w in f"{name} {other_text}"), "")
    if hit:
        return None, f"{label}(으)로 보이지만 고시·이미지에 '{hit}' 문구가 있음"
    if text_incomplete_why:
        return None, f"{label}(으)로 보이지만 자료를 다 확인하지 못함 ({text_incomplete_why})"
    return True, ""


# 고압가스가 들어 있다는 글자 근거. 이 중 하나라도 있으면 '일반 용기'로 보지 않는다
GAS_TEXT_WORDS = ["에어로졸", "에어졸", "LPG", "부탄", "프로판", "분사제", "고압가스", "압축가스", "액화가스",
                  "가스 충전", "가스충전", "충전가스", "DME", "디메틸에테르"]


# ---- 그림문자 종류: 도형 규칙(OpenCV) 대신 이미지 분석 AI에게 직접 묻는다 ----
# 기존 엔진의 OpenCV 감지기는 마름모는 찾지만 안의 그림은 거의 못 맞힌다 (느낌표를 가스실린더로 분류).
# 그래서 기존 엔진의 이미지 분석 질문에 'ghs_types' 한 줄을 끼워 넣는다. 추가 호출은 없다.
GHS_KINDS = ["flame", "flame_over_circle", "exploding_bomb", "corrosion", "gas_cylinder",
             "skull", "exclamation", "health_hazard", "environment"]
_GHS_FIELD = '  "ghs_types": ["보이는 GHS 그림문자 종류. 없으면 빈 배열"],\n'
_GHS_HELP = ("- ghs_types: 빨간 마름모 테두리 안의 GHS 그림문자가 보이면, 보이는 것마다 아래 중 하나를 배열에 넣으세요. "
             "없으면 빈 배열 []. 확실하지 않은 것은 넣지 마세요.\n"
             "  * flame: 불꽃 (인화성)\n  * flame_over_circle: 원 위의 불꽃 (산화성)\n  * exploding_bomb: 폭발하는 폭탄\n"
             "  * corrosion: 손과 금속에 액체가 떨어지는 그림 (부식성)\n"
             "  * gas_cylinder: 비스듬히 누운 가스 용기 (고압가스). 느낌표와 혼동하지 마세요.\n"
             "  * skull: 해골과 교차한 뼈 (급성독성)\n  * exclamation: 느낌표 (자극성)\n"
             "  * health_hazard: 사람 상반신에 별 모양 (건강유해)\n  * environment: 죽은 나무와 물고기 (환경유해)\n")
GHS_ONLY_PROMPT = ('이 이미지에 GHS 그림문자(빨간 마름모 테두리 안의 경고 그림)가 있는지 보고 JSON으로만 답변하세요.\n'
                   '```json\n{\n' + _GHS_FIELD.rstrip(",\n") + '\n}\n```\n' + _GHS_HELP + "JSON만 답변하세요.")


def add_ghs_question(prompt):
    """기존 엔진의 이미지 분석 질문에 그림문자 종류 항목을 끼워 넣는다. 이미 있으면 그대로 둔다."""
    if "ghs_types" in prompt:
        return prompt
    if '  "summary"' in prompt:
        prompt = prompt.replace('  "summary"', _GHS_FIELD + '  "summary"', 1)
    else:
        prompt += '\n답변 JSON에 "ghs_types" 배열도 넣으세요.\n'
    tail = "JSON만 답변하세요."
    if tail in prompt:
        k = prompt.rindex(tail)
        return prompt[:k] + _GHS_HELP + prompt[k:]
    return prompt + "\n" + _GHS_HELP


def clean_ghs_types(value):
    """AI 답에서 그림문자 종류 목록을 꺼낸다. 형식이 틀리면 None."""
    if not isinstance(value, list):
        return None
    return [str(x).strip().lower() for x in value if str(x).strip().lower() in GHS_KINDS]


def hpg_plain_container(reasons, images, name, all_text, vision_incomplete_why="", ghs_types=None):
    """고압가스로 잡혔지만 실제로는 가스가 없는 일반 용기(펌프·트리거식 등)인지. (값, 이유)

    기존 엔진이 고압가스로 분류하는 근거 가운데 두 가지는 약하다.
      gemini_aerosol  글자만 본 LLM이 '에어로졸'이라고 답함 → 플라스틱 병 스프레이도 걸린다
      opencv_ghs04    도형 규칙이 '가스실린더 그림문자'라고 함 → 느낌표 그림문자도 걸린다
    근거가 이 둘뿐이면 이미지 분석 AI의 답(캔 형태인지, 그림문자 종류)으로 다시 확인한다.
    ghs_types: AI가 답한 그림문자 종류 모음. 확인하지 못했으면 None.

    True   약한 근거뿐이고, 읽은 이미지 전부가 에어로졸 캔이 아니며, 가스 문구·가스실린더 그림문자가 없음 → 면제
    False  고압가스로 잡히지 않았거나, 확실한 근거가 있음 → 그대로 검사
    None   일반 용기로 보이지만 확정할 수 없음 → 그대로 검사, 이유를 남김
    """
    weak = ("gemini_aerosol", "opencv_ghs04")
    if not reasons or any(not r.startswith(weak) for r in reasons):
        return False, ""
    if "라이터" in name or any((x.get("lighter_type") or "none") != "none" for x in images):
        return False, ""  # 라이터는 캔 모양이 아니어도 가스가 들어 있을 수 있다
    if any(x.get("aerosol_can") is True for x in images):
        return False, ""
    if any(w in f"{name} {all_text}" for w in GAS_TEXT_WORDS):
        return False, ""
    if ghs_types is not None and "gas_cylinder" in ghs_types:
        return False, ""
    if ghs_types is None and any(r.startswith("opencv_ghs04") for r in reasons):
        return None, "일반 용기로 보이지만 그림문자 종류를 AI로 확인하지 못함"
    if vision_incomplete_why or not images:
        return None, f"일반 용기로 보이지만 이미지를 다 확인하지 못함 ({vision_incomplete_why or '분석된 이미지 없음'})"
    if any("aerosol_can" not in x for x in images):
        return None, "일반 용기로 보이지만 이미지 분석 결과에 용기 형태 답이 없는 장이 있음"
    return True, ""


PLEDGE_BLOCK_WORDS = ["무니코틴", "착화탄", "착화제"]
NEGATIVE_MARKS = {"", "없음", "해당없음", "해당 없음", "false", "none", "null", "no", "n/a"}
REGULATED = ("유독물질", "제한물질", "금지물질", "중점관리물질")
HANGUL_RE = re.compile(r"[가-힣]")


# ---- 외부 호출 감시: 제품 한 건 처리 중 실패한 호출을 모은다 ----
class _Monitor:
    def __init__(self):
        self.fails = None

    @contextlib.contextmanager
    def watch(self):
        self.fails = []
        try:
            yield self.fails
        finally:
            self.fails = None

    def record(self, what):
        if self.fails is not None:
            self.fails.append(what)


MON = _Monitor()


def _watch(owner, name, label):
    """owner.name 호출이 예외를 내거나 빈 응답이면 기록한다. 동작은 바꾸지 않는다."""
    orig = getattr(owner, name, None)
    if orig is None or getattr(orig, "_watched", False):
        return False

    def wrapper(*a, **k):
        try:
            out = orig(*a, **k)
        except Exception as e:
            MON.record(f"{label}: {type(e).__name__}")
            raise
        try:
            text = getattr(out, "text", "ok")
        except Exception:
            text = ""
        if isinstance(text, str) and not text.strip():
            MON.record(f"{label}: 빈 응답")
        return out

    wrapper._watched = True
    setattr(owner, name, wrapper)
    return True


def install_watchers():
    """LLM, 그래프 DB 호출을 감시한다. 없는 패키지는 건너뛴다."""
    targets = [
        ("vertexai.generative_models", "GenerativeModel", "generate_content", "LLM"),
        ("google.genai.models", "Models", "generate_content", "LLM"),
        ("neo4j", "Session", "run", "그래프DB"),
    ]
    done = []
    for mod, cls, meth, label in targets:
        try:
            _watch(getattr(importlib.import_module(mod), cls), meth, label)
            done.append(label)
        except Exception:
            pass
    return sorted(set(done))


# ---- 상품 이해 캐시 ----
class UnderstandCache:
    def __init__(self, folder, allow_api):
        self.folder, self.allow_api = folder, allow_api
        os.makedirs(folder, exist_ok=True)
        self.last_failed = ""
        self.forced = None  # 분류 중에는 미리 구한 결과를 그대로 돌려준다 (다시 부르지 않게)

    def _path(self, name, text):
        h = hashlib.md5(f"{name}\n{text}".encode("utf-8")).hexdigest()
        return os.path.join(self.folder, h + ".json")

    def wrap(self, orig):
        orig = getattr(orig, "_orig", orig)  # 이미 감싼 함수면 원래 함수를 다시 감싼다

        def understand(product_name, combined_text):
            if self.forced is not None:
                return self.forced
            p = self._path(product_name or "", combined_text or "")
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            if not self.allow_api:
                self.last_failed = "저장된 상품 이해 결과 없음 (--no-api)"
                return {}
            out = orig(product_name, combined_text)
            if isinstance(out, dict) and out:
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(out, f, ensure_ascii=False)
            else:
                self.last_failed = "상품 이해(LLM) 실패"
            return out
        understand._orig = orig
        return understand


def _parse_vision(v):
    """기존 엔진과 같은 방식으로 이미지 분석 결과를 읽는다. 못 읽으면 None."""
    r = v.get("result", "") if isinstance(v, dict) else ""
    if isinstance(r, dict):
        return r
    if not isinstance(r, str):
        return None
    try:
        out = json.loads(r.strip("```json\n").strip("```"))
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def _texts(parsed):
    t = parsed.get("texts") or []
    t = t if isinstance(t, list) else [t]
    return " ".join(str(x) for x in t)


def _image_paths(s3_data):
    """기존 엔진이 분석 대상으로 삼는 이미지 경로 (get_vision_for_viid와 같은 순서)."""
    out = []
    for img in s3_data.get("images") or []:
        if isinstance(img, dict) and img.get("cdnPath"):
            out.append(img["cdnPath"])
    if s3_data.get("main_image"):
        out.append(s3_data["main_image"])
    out += _sdp_paths(s3_data)
    return list(dict.fromkeys(out))


def _sdp_paths(s3_data):
    out = []
    for c in s3_data.get("contents") or []:
        det = (c or {}).get("contentDetails") or [{}]
        if det and det[0].get("detailType") == "IMAGE" and det[0].get("content"):
            out.append(det[0]["content"])
    return out


def _tail(p):
    p = str(p or "")
    i = p.find("/image/")
    return p[i + 7:] if i >= 0 else p


def _max_percent(conc):
    """함량 문자열에서 상한(%)을 읽는다. 못 읽으면 None. '1 미만', '<1'은 1보다 작게 본다."""
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(conc or ""))]
    if not nums:
        return None
    hi = max(nums)
    if hi <= 1 and re.search(r"<|미만|이하|less", str(conc), re.I) and "이하" not in str(conc):
        return hi - 0.0001
    return hi


class Legacy:
    def __init__(self, engine_root, cache_dir, allow_api=True):
        root = os.path.abspath(engine_root)
        if not os.path.isdir(os.path.join(root, "engine")):
            raise SystemExit(f"{root} 안에 engine/ 폴더가 없음. engine 폴더의 상위 폴더를 지정하세요.")
        if root not in sys.path:
            sys.path.insert(0, root)
        self.allow_api = allow_api
        install_watchers()
        imp = importlib.import_module
        self.s3 = imp("engine.collect.s3_fetcher")
        self.classify = imp("engine.analyze.classify")
        self.vision = imp("engine.analyze.vision")
        self.docp = imp("engine.analyze.doc_parser")
        self.storage = imp("engine.judge.storage_compare")
        self.verdict = imp("engine.judge.verdict")
        self.de = imp("engine.judge.decision_engine")
        self.config = imp("engine.config")
        try:
            self.rule_table = imp("engine.judge.rule_table")
        except Exception:
            self.rule_table = None
        # 이미지 분석 질문에 그림문자 종류 항목을 추가 (기존 엔진 파일은 고치지 않고, 실행 중에만 바꾼다)
        if isinstance(getattr(self.vision, "VISION_PROMPT", None), str):
            self.vision.VISION_PROMPT = add_ghs_question(self.vision.VISION_PROMPT)
        self.ghs_dir = os.path.join(cache_dir, "ghs_types")
        self.ucache = UnderstandCache(os.path.join(cache_dir, "understand"), allow_api)
        self.classify.understand_product = self.ucache.wrap(self.classify.understand_product)
        _watch(self.classify, "_get_neo4j", "그래프DB")  # 드라이버 생성 실패도 잡는다
        self.watched = install_watchers()  # 엔진이 패키지를 불러온 뒤 다시 시도

        # 규제물질 DB: 없으면 MSDS 파싱 결과의 '규제물질 없음'을 믿을 수 없다
        self.keco_ok = False
        try:
            self.keco_ok = bool(imp("engine.analyze.keco_lookup")._load_db())
        except Exception:
            pass
        self.grain_words = list(getattr(self.config, "GRAIN_KEYWORDS", []) or [])

        self.index = self.s3.build_viid_index() or {}
        self.doc_parse = self.docp.load_all_doc_parses() or {}
        cfg = getattr(self.config, "SMART_MATCH_CFG", None)
        self.smart_cfg = {}
        if cfg is not None and os.path.exists(str(cfg)):
            with open(cfg, encoding="utf-8") as f:
                self.smart_cfg = json.load(f)
        self.md_items = self.classify.load_medical_items()

    def auth_status(self):
        """기존 엔진의 클라우드 인증 확인 함수를 그대로 부른다. 확인할 수 없으면 None."""
        try:
            return importlib.import_module("engine.output.report").check_aws_auth()
        except Exception:
            return None

    def cost_summary(self):
        """기존 엔진이 호출마다 기록한 LLM 토큰과 비용. 기록 기능이 없으면 None."""
        try:
            return importlib.import_module("engine.collect.cost_tracker").summary()
        except Exception:
            return None

    def _load_s3(self, viid):
        """기존 서버와 같은 순서: 인덱스 → 상세 조회 → (허용되면) 실시간 조회."""
        s3_data = dict(self.index.get(viid, {}))
        if not s3_data.get("notices"):
            detail = self.s3.get_viid_detail(viid)
            if detail:
                s3_data.update(detail)
        if not s3_data.get("notices") and self.allow_api:
            try:
                live = importlib.import_module("engine.collect.cas_api").fetch_product(viid)
                if live:
                    s3_data.update(live)
            except Exception:
                pass
        return s3_data

    def ghs_types_of(self, v, parsed):
        """이미지 한 장의 그림문자 종류. 확인하지 못하면 None.

        새로 분석한 이미지는 답 안에 들어 있다. 예전에 분석해 둔 이미지는 답에 이 항목이 없으므로,
        그림문자가 있다고 나온 장만 짧은 질문으로 한 번 더 묻고 결과를 따로 저장한다 (기존 캐시는 건드리지 않는다).
        """
        if "ghs_types" in parsed:
            return clean_ghs_types(parsed["ghs_types"])
        if parsed.get("ghs") is not True and not (v.get("ghs_opencv") or {}).get("found"):
            return []
        cdn = v.get("cdn_path") or v.get("cdn") or ""
        h = v.get("hash") or hashlib.md5(cdn.encode()).hexdigest()
        path = os.path.join(self.ghs_dir, f"{h}.json")
        try:
            with open(path, encoding="utf-8") as f:
                return clean_ghs_types(json.load(f).get("ghs_types"))
        except (OSError, ValueError):
            pass
        ask, load = getattr(self.vision, "_analyze_image_with_prompt", None), getattr(self.vision, "_download_cdn_image", None)
        if not (self.allow_api and cdn and ask and load):
            return None
        try:
            data = load(cdn)
            raw = ask(data, GHS_ONLY_PROMPT) if data else None
        except Exception:
            raw = None
        types = clean_ghs_types((_parse_vision({"result": raw or ""}) or {}).get("ghs_types"))
        if types is not None:
            os.makedirs(self.ghs_dir, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"cdn_path": cdn, "ghs_types": types}, f, ensure_ascii=False)
        return types

    def prewarm(self, rows, workers=10, progress=None):
        """이미지 분석과 서류 파싱을 병렬로 미리 돌려 캐시에 채운다 (기존 서버의 배치와 같은 방식).
        여기서 실패한 것은 뒤의 제품별 처리에서 '분석 안 됨'으로 잡힌다."""
        if not self.allow_api:
            return
        from concurrent.futures import ThreadPoolExecutor, as_completed
        viids = [str(r.get("viid") or "").strip() for r in rows]
        viids = [v for v in dict.fromkeys(viids) if v]

        def one(v):
            try:
                s3_data = self._load_s3(v)
                if s3_data:
                    self.vision.get_vision_for_viid(v, s3_data)
                    self.docp.ensure_doc_parsed(v, s3_data, self.doc_parse)
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for i, _ in enumerate(as_completed([pool.submit(one, v) for v in viids]), 1):
                if progress and (i % 20 == 0 or i == len(viids)):
                    progress(i, len(viids))

    # ---- 제품 한 건 ----
    def product(self, row: dict, facts_spec: dict) -> dict:
        viid = str(row.get("viid") or row.get("Vendor Item Id") or "").strip()
        out = {"id": viid, "sources": {"facts": "OK", "text": "OK"}, "facts": {}, "text": {},
               "unknown": {}, "failed_sources": {}, "legacy": {}}
        with MON.watch() as fails:
            try:
                env = self._collect(row, viid, out, fails)
                self._facts(env, out, facts_spec)
            except Exception as e:
                why = f"처리 중 오류: {type(e).__name__}: {e}"
                out["failed_sources"]["all"] = why
                out["facts"] = {}
                out["unknown"] = {k: why for k in _all_fact_keys(facts_spec)}
        return out

    def _collect(self, row, viid, out, fails):
        failed = out["failed_sources"]

        # 1. 상품 데이터 (기존 run.py와 같은 순서)
        s3_data = self._load_s3(viid)
        if not s3_data:
            failed["product"] = "상품 데이터를 찾지 못함"
        elif "contents" not in s3_data and "notices" not in s3_data:
            failed["product"] = "상품 상세(고시, 이미지 목록, 첨부 서류)를 불러오지 못함"
        for k_row, k_s3 in (("s3_notices", "_notices_text"), ("s3_tags", "_tags_text"), ("s3_attrs", "_attrs_text")):
            if row.get(k_row):
                s3_data[k_s3] = row[k_row]
        if row.get("s3_cold"):
            s3_data["cold"] = True
        if row.get("display_cat"):
            s3_data["display_cat"] = row["display_cat"]
        name = row.get("kanban_name") or row.get("s3_name") or s3_data.get("product_name") or ""
        notices = row.get("s3_notices") or " ".join(
            f"{n.get('noticeCategoryDetailName', '')} {n.get('content', '')}"
            for n in s3_data.get("notices") or [] if isinstance(n, dict))
        tags = row.get("s3_tags") or " ".join(str(t) for t in s3_data.get("search_tags") or [])
        if not name and not notices:
            failed["understand"] = "상품명과 고시 정보가 모두 없음"

        # 2. 이미지
        paths = _image_paths(s3_data)
        if self.allow_api:
            vision_data = self.vision.get_vision_for_viid(viid, s3_data)
        else:
            vision_data = self.vision.load_vision_for_viid(viid)
        vision_data = [v for v in (vision_data or []) if isinstance(v, dict)]
        parsed = [_parse_vision(v) for v in vision_data]
        unread = sum(1 for x in parsed if x is None)
        hashes = {v.get("hash") for v in vision_data}
        tails = {_tail(v.get("cdn_path") or v.get("cdn")) for v in vision_data}
        missing = [p for p in paths
                   if hashlib.md5(p.encode()).hexdigest() not in hashes and _tail(p) not in tails]
        if "product" in failed and not vision_data:
            failed["vision"] = "상품 데이터가 없어 이미지 목록을 알 수 없음"
        elif missing or unread:
            failed["vision"] = f"이미지 {len(paths)}장 중 {len(missing)}장 분석 안 됨, {unread}장 결과 못 읽음"
        ghs_types, ghs_unknown = set(), False
        for v, x in zip(vision_data, parsed):
            if x is not None:
                t = self.ghs_types_of(v, x)
                ghs_unknown |= t is None
                ghs_types |= set(t or [])
        ghs_types = None if ghs_unknown and "gas_cylinder" not in ghs_types else ghs_types
        parsed = [x for x in parsed if x is not None]
        vision_text = " ".join(_texts(x) for x in parsed)

        out["text"] = {"name": name, "notices": notices, "tags": tags, "vision": vision_text}

        # 3. 분류
        for k in (viid, str(s3_data.get("viid", "")), name):
            self.classify._understand_cache.pop(k, None)
        self.ucache.last_failed = ""
        mark = len(fails)
        combined = f"{name} {name} {notices} {tags}"
        for x in parsed:
            if x.get("product_summary"):
                combined += " " + str(x["product_summary"])
        understanding = self.classify.understand_product(name, combined) or {}
        self.ucache.forced = understanding
        try:
            categories = self.classify.classify_product(name, s3_data, vision_data, self.smart_cfg, self.md_items)
        finally:
            self.ucache.forced = None
        if self.ucache.last_failed:
            failed["understand"] = self.ucache.last_failed
        graph = sorted({f for f in fails[mark:] if f.startswith("그래프DB")})
        if graph:
            failed["graph"] = "그래프 DB 조회 실패 (" + ", ".join(graph) + ")"
        cat_names = [c[0] for c in categories]

        # 4. 보관방법
        storage_comparison = None
        if "냉장냉동" in cat_names:
            mark = len(fails)
            src = self.storage.extract_storage_sources(viid, s3_data, vision_data, self.doc_parse,
                                                       understanding.get("product_type", ""))
            storage_comparison = self.storage.compare_storage_sources(src, is_food=understanding.get("is_food", True))
            if len(fails) > mark:
                failed["storage"] = "보관방법 분류 중 외부 호출 실패"
            elif not (storage_comparison or {}).get("final_class"):
                failed["storage"] = "보관방법 대조 결과 없음"

        # 5. 서류
        if self.allow_api:
            mark = len(fails)
            self.docp.ensure_doc_parsed(viid, s3_data, self.doc_parse)
            if len(fails) > mark:
                failed["docs"] = "서류 판독 중 외부 호출 실패"
        attached = _doc_count(self.s3, s3_data)
        docs = self.doc_parse.get(viid, {}).get("docs", []) or []
        good = [d["parse"] for d in docs if isinstance(d, dict) and isinstance(d.get("parse"), dict)
                and not d["parse"].get("parse_error")]
        if "product" in failed and not docs:
            failed.setdefault("docs", "상품 데이터가 없어 첨부 서류를 알 수 없음")
        elif attached and not docs:
            failed.setdefault("docs", f"첨부 서류 {attached}건의 파싱 결과 없음")
        elif len(good) < max(len(docs), attached):
            failed.setdefault("docs", f"첨부 서류 {max(len(docs), attached)}건 중 {len(good)}건만 파싱됨")
        doc_result = self.verdict.verify_documents(viid, self.doc_parse, categories)

        # 6. 기존 엔진 판정 문맥과 기존 판정 (비교용)
        rg_cat = row.get("rg_cat", "") or ""
        ctx = self.de._build_context(categories, doc_result, storage_comparison, rg_cat)
        legacy = {"categories": [f"{c[0]}({c[1]})" for c in categories],
                  "doc_types": doc_result.get("doc_types") or [],
                  "worker": {k: row.get(k) for k in ("rg_cat", "result", "reason", "detail") if row.get(k) is not None}}
        try:
            legacy["dt"] = list(self.de.judge_with_tree(categories, doc_result, storage_comparison, rg_cat))
        except Exception as e:
            legacy["dt"] = f"오류: {type(e).__name__}"
        try:
            rule_matches = []
            if self.rule_table is not None:
                info = self.rule_table.get_rule_for_categories(categories)
                if info.get("rules"):
                    r = info["rules"]
                    rule_matches.append({"rule_id": info["primary_category"], "category": info["primary_category"],
                                         "action": r["default_action"], "score": 1.0,
                                         "intent": f"필요서류: {', '.join(r['required_docs'])}"})
            legacy["verdict"] = list(self.verdict.judge(categories, doc_result, rule_matches, storage_comparison, rg_cat))
        except Exception as e:
            legacy["verdict"] = f"오류: {type(e).__name__}"
        legacy["ghs_types"] = "확인 못 함" if ghs_types is None else sorted(ghs_types)
        out["legacy"] = legacy

        return {"name": name, "notices": notices, "tags": tags, "s3": s3_data, "ctx": ctx,
                "categories": categories, "cats": cat_names, "vision": parsed, "vision_text": vision_text,
                "docs": good, "n_sdp": len(_sdp_paths(s3_data)), "ghs_types": ghs_types}

    # ---- fact 계산 ----
    def _facts(self, env, out, spec):
        failed, facts, unknown = out["failed_sources"], out["facts"], out["unknown"]
        ctx, cats = env["ctx"], env["cats"]

        def bad(deps):
            """의존 출처 중 실패한 것의 사유. 없으면 빈 문자열."""
            return "; ".join(failed[d] for d in sorted(deps) if d in failed)

        def put(key, value, why=""):
            if value is SKIP:
                return
            if value is None:
                unknown[key] = why or "값을 구하지 못함"
            else:
                facts[key] = value

        def positive(key, found, deps, why_extra=""):
            """찾았으면 True. 못 찾았으면 출처가 온전할 때만 False, 아니면 확인 불가."""
            if found:
                put(key, True)
            elif bad(deps):
                put(key, None, bad(deps))
            else:
                put(key, False)

        vision_ok = "vision" not in failed
        blob = f"{env['notices']} {env['vision_text']}"

        # 원산지 (고시 → 이미지 표기)
        origin, origin_src = "", ""
        for n in env["s3"].get("notices") or []:
            if isinstance(n, dict) and any(w in (n.get("noticeCategoryDetailName") or "") for w in ("원산지", "제조국", "원산")):
                origin, origin_src = n.get("content") or "", "고시"
                break
        origin = origin or str(env["s3"].get("product_origin") or "")
        label_origins = [m.group(2) for m in ORIGIN_RE.finditer(blob)]
        sanction_hit = "제재국가" in cats or any(w in o for o in [origin] + label_origins for w in SANCTIONED)

        # 트리 진입 신호
        positive("gate_ML", ctx["has_misleading"], {"understand"})
        positive("gate_MD", ctx["md_confirmed"] or "의료기기" in cats, {"understand"})
        positive("gate_CF", "냉장냉동" in cats, {"understand", "vision"})
        # 분류가 '도구/빈 용기/화장품 등이라 대상 아님'으로 명시한 경우는 이미지가 덜 읽혔어도 대상 아님으로 확정한다
        dg_ruled_out = any(c in cats for c in ("_dg_no_hazard", "_dg_tool", "_dg_exempt"))
        dg_hit = ctx["dg_tg_match"] is not None or "DG/TG" in cats
        positive("gate_DG", dg_hit, set() if dg_ruled_out else {"understand", "vision"})
        positive("gate_HPG", "고압가스" in cats, {"understand", "vision"})
        put("hpg_plain_container", *hpg_plain_container(
            [c[1] for c in env["categories"] if c[0] == "고압가스"], env["vision"], env["name"],
            f"{blob} {env['tags']}", failed.get("vision", ""), env["ghs_types"]))
        positive("gate_food", ctx["is_food"], {"understand"})
        positive("gate_TF", "꽃불류" in cats, {"vision"})
        # 유해물질(TG)은 '검수 대상'으로 분류된 품목만 본다. 기존 엔진이 '검수 불필요'(_dg_approve)나
        # '등록불가'(DG/TG_DROP)로 끝낸 품목은 MSDS를 받지 않으므로 TG를 따로 걸지 않는다.
        for row in load_out_of_scope():
            put(oos_key(row), *oos_status(row, env["name"], f"{blob} {env['tags']}", bool(HAZARD_RE.search(blob)),
                                          failed.get("vision", "")))
        tg_settled = dg_ruled_out or "_dg_approve" in cats or "DG/TG_DROP" in cats
        positive("gate_TG", "DG/TG" in cats, set() if tg_settled else {"understand", "vision"})
        positive("gate_HPG_CERT", any(p.get("doc_type") == "고압가스확인서" for p in env["docs"]), {"docs"})
        if sanction_hit or origin or label_origins or vision_ok:
            put("gate_SC", bool(sanction_hit))
        else:
            put("gate_SC", None, "원산지 표기를 찾지 못했고 " + bad({"vision"}))

        # 보완 계산 + 기본값을 그대로 믿을 수 없는 노드
        def seller_cancel():
            if not env["name"]:
                return None, "상품명 없음"
            return ("취소문구 있음" if CANCEL_RE.search(env["name"]) else "정상"), ""

        def sdp_quality():
            if "product" in failed:
                return None, failed["product"]
            if not env["s3"].get("contents"):
                return "SDP부족", ""
            if HANGUL_RE.search(env["vision_text"]) or any(
                    HANGUL_RE.search(str((c.get("contentDetails") or [{}])[0].get("content") or ""))
                    for c in env["s3"]["contents"]
                    if isinstance(c, dict) and (c.get("contentDetails") or [{}])[0].get("detailType") != "IMAGE"):
                return "정상", ""
            if not vision_ok:
                return None, failed["vision"]
            return "SDP부족", ""

        def label_hazard_mark():
            if self.de._evaluate_condition("DG_LABEL_HAZARD", ctx) == "위험물표시 있음" or HAZARD_RE.search(blob):
                return "위험물표시 있음", ""
            return ("위험물표시 없음", "") if vision_ok else (None, failed["vision"])

        def label_medical():
            marks = [str(v.get("medical_mark")).strip().lower() for v in env["vision"] if "medical_mark" in v]
            if ctx["has_md_label"] or any(m not in NEGATIVE_MARKS for m in marks):
                return "의료기기 표시 있음", ""
            return ("의료기기 표시 없음", "") if vision_ok else (None, failed["vision"])

        def dg_verdict():
            if ctx["dg_tg_match"] is None and "DG/TG" not in cats:
                return SKIP, ""
            if bad({"graph"}):
                return None, failed["graph"] + ". 기존 엔진은 이때 REJECT로 가정"
            return ctx.get("dg_verdict"), "기존 엔진이 판정값을 만들지 않음"

        def fire_ext_weight():
            if not re.search(r"\d+(?:\.\d+)?\s*(?:kg|g)", (ctx.get("doc_detail") or "").lower()):
                return None, bad({"docs"}) or "서류에서 소화약제 중량을 찾지 못함 (기존 엔진은 이때 '0.6kg 이하'로 처리)"
            return self.de._evaluate_condition("HPG_WEIGHT_CHECK", ctx), ""

        def storage(node, safe_bad):
            def f():
                if bad({"storage"}):
                    return None, failed["storage"]
                if not ctx.get("storage_class"):
                    return None, "보관방법을 확인하지 못함"
                v = self.de._evaluate_condition(node, ctx)
                if v != safe_bad and not vision_ok:
                    return None, failed["vision"] + " (라벨 보관방법을 놓쳤을 수 있음)"
                return v, ""
            return f

        def tf_status():
            if "꽃불류" in cats:
                return "화약류", ""
            return ("비화약류", "") if vision_ok else (None, failed["vision"])

        def cate5_origin():
            if sanction_hit:
                return "제재국가", ""
            if origin or label_origins:
                return "비제재국가", ""
            return ("확인불가", "") if vision_ok else (None, failed["vision"])

        def grain_variable_info():
            if ctx["has_variable_info"]:
                return "날짜노출", ""
            is_grain = any(w in f"{env['name']} {env['tags']}" for w in self.grain_words)
            if is_grain and not vision_ok:
                return None, failed["vision"]
            return "해당없음", ""

        def cas_tg_result():
            msds = [p for p in env["docs"] if p.get("doc_type") == "MSDS"]
            if not msds:
                return None, bad({"docs"}) or "MSDS 없음"
            if not self.keco_ok:
                return None, "규제물질 DB를 불러오지 못함"
            if not any(p.get("cas_numbers") for p in msds):
                return None, "MSDS에서 CAS 번호를 읽지 못함"
            unsure = False
            for p in msds:
                conc = {c.get("cas"): c.get("concentration") for c in p.get("cas_detail") or [] if isinstance(c, dict)}
                for r in p.get("keco_results") or []:
                    if r.get("hazard_class") not in REGULATED:
                        continue
                    hi = _max_percent(conc.get(r.get("cas")))
                    if hi is None:
                        unsure = True
                    elif hi >= 1:
                        return "유해1%이상", ""
            if unsure:
                return None, "규제물질이 있는데 함량을 읽지 못함"
            return ("비해당", "") if not bad({"docs"}) else (None, bad({"docs"}))

        def hpg_cert_pressure():
            certs = [p for p in env["docs"] if p.get("doc_type") == "고압가스확인서"]
            if not certs:
                return None, bad({"docs"}) or "고압가스확인서 없음"
            c = certs[0]
            if c.get("is_drop"):
                return "압력초과", ""
            pv, gas = c.get("pressure_val"), c.get("gas_type") or ""
            if (c.get("is_not_hpg") and c.get("detail_reason")) or (
                    isinstance(pv, (int, float)) and pv > 0
                    and (("압축" in gas and pv < 1.0) or ("액화" in gas and pv < 0.2))):
                return "비고압가스", ""
            return None, "고압가스확인서 내용으로 판단 불가 (상용압력 또는 사유 미확인)"

        special = {
            "seller_cancel": seller_cancel, "sdp_quality": sdp_quality, "label_hazard_mark": label_hazard_mark,
            "label_medical": label_medical, "dg_verdict": dg_verdict, "fire_ext_weight": fire_ext_weight,
            "storage_class": storage("CF_STORAGE_CHECK", "DROP"),
            "nonfood_storage_class": storage("CF_NONFOOD_STORAGE", "등록불가"),
            "tf_status": tf_status, "cate5_origin": cate5_origin, "grain_variable_info": grain_variable_info,
            "cas_tg_result": cas_tg_result, "hpg_cert_pressure": hpg_cert_pressure,
        }

        for field in spec.get("present", {}):
            v = ctx.get(field)
            if v in (None, "", [], {}) and bad({"understand"}):
                put(field, None, bad({"understand"}))
            else:
                facts[field] = v  # None도 '확인했고 없음'으로 기록

        for field, info in spec.get("switch", {}).items():
            if field in special:
                put(field, *special[field]())
                continue
            vals, why = set(), ""
            for node in info["nodes"]:
                if node not in NODES:
                    why = "기존 엔진에 이 값을 계산하는 코드가 없음"
                    break
                deps, default = NODES[node]
                v = self.de._evaluate_condition(node, ctx)
                if v == default and bad(deps):
                    why = bad(deps)
                    break
                if v == default and node in DOC_FALLBACK and DOC_FALLBACK[node] in " ".join(ctx["doc_types"]):
                    why = f"{DOC_FALLBACK[node]}는 있는데 기존 엔진이 내용을 판단하지 못함"
                    break
                vals.add(v)
            if why or len(vals) != 1 or vals & {"", None}:
                put(field, None, why or f"기존 엔진 값이 비었거나 노드마다 다름: {sorted(map(str, vals))}")
            else:
                put(field, vals.pop())

        for cid in spec.get("checks", {}):
            if cid not in CHECKS:
                put(cid, None, "기존 엔진에 이 체크항목 판단 코드가 없음")
            else:
                positive(cid, self.de._evaluate_check_any([{"id": cid}], ctx), CHECKS[cid])

        name_tags = f"{env['name']} {env['tags']}"
        for eid, info in spec.get("exceptions", {}).items():
            old = bool(self.de._match_exception({"condition": info.get("condition", "")}, ctx))
            if eid == "EXC_DG_NO_PLEDGE":
                positive(eid, old or any(w in env["name"] for w in PLEDGE_BLOCK_WORDS), {"understand"})
            elif eid == "EXC_HPG_LIGHTER":
                gas_free = "_lighter_gas_free" in cats
                by_name = "라이터" in env["name"] and ("가스" in env["name"] or "_lighter_gas" in cats)
                positive(eid, (old or by_name) and not gas_free, {"understand", "vision"})
            elif eid == "EXC_CAS_NONE":
                positive(eid, old, {"docs"})
            elif eid == "EXC_MD_COMPONENT":
                if any(w in name_tags for w in GIFT_WORDS):
                    put(eid, None, "상품명에 증정/사은품/구성품 문구가 있음. 구성품에 의료기기가 있는지는 사람이 확인")
                elif not env["name"]:
                    put(eid, None, "상품명 없음")
                else:
                    put(eid, False)
            else:
                put(eid, None, "기존 엔진이 이 예외를 판단하지 않음")


def _doc_count(s3_mod, s3_data):
    fn = getattr(s3_mod, "extract_doc_paths", None)
    if fn is not None:
        try:
            return len(fn(s3_data))
        except Exception:
            pass
    n = len(s3_data.get("required_docs") or [])
    for c in s3_data.get("certifications") or []:
        n += len((c or {}).get("certificationAttachments") or [])
    return n


def _all_fact_keys(spec):
    keys = set(spec.get("present", {})) | set(spec.get("switch", {}))
    return keys | set(spec.get("checks", {})) | set(spec.get("exceptions", {})) | set(GATES) \
        | {oos_key(r) for r in load_out_of_scope()}


VIID_COLS = ("viid", "vendor item id", "vendor_item_id", "vendoritemid")
RESULT_COLS = ("kanban판정", "kanban", "판정결과", "result", "작업결과", "2차 작업결과", "1차 작업결과")
REASON_COLS = ("kanban사유", "사유", "reason", "2차 사유", "1차 사유")
DETAIL_COLS = ("kanban detail", "detail", "승인 detail", "승인detail", "2차 승인detail", "1차 승인detail")
CAT_COLS = ("카테고리", "category")


def _rows_from_table(headers, body):
    """머리글이 있는 표 → [{viid, result, reason, detail, rg_cat}]. VIID 열을 못 찾으면 첫 열."""
    heads = [str(h or "").strip().lower() for h in headers]

    def find(names):  # 같은 종류가 여러 개면 뒤쪽 열 (기존 서버와 같음: 1차보다 2차)
        hit = [i for i, h in enumerate(heads) if h in names]
        return hit[-1] if hit else None

    vi = next((i for i, h in enumerate(heads) if h in VIID_COLS), 0)
    cols = {"result": find(RESULT_COLS), "reason": find(REASON_COLS), "detail": find(DETAIL_COLS), "rg_cat": find(CAT_COLS)}
    rows = []
    for r in body:
        val = r[vi] if vi < len(r) else None
        if val in (None, ""):
            continue
        try:
            viid = str(int(float(str(val).strip())))
        except ValueError:
            continue
        row = {"viid": viid}
        for key, ci in cols.items():
            if ci is not None and ci < len(r) and r[ci] not in (None, ""):
                row[key] = str(r[ci]).strip()
        rows.append(row)
    return rows


def load_rows(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, list) else [data]
    if ext == ".jsonl":
        with open(path, encoding="utf-8-sig") as f:
            return [json.loads(x) for x in f if x.strip()]
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        table = list(wb.active.iter_rows(values_only=True))
        wb.close()
        return _rows_from_table(table[0], table[1:]) if table else []
    if ext == ".csv":
        import csv
        with open(path, encoding="utf-8-sig", newline="") as f:
            table = list(csv.reader(f))
        return _rows_from_table(table[0], table[1:]) if table else []
    with open(path, encoding="utf-8-sig") as f:
        return [{"viid": x.strip()} for x in f if x.strip().isdigit()]


WORKER_ALIAS = {
    "columns": {"id": "id", "verdict": "verdict", "checks": "checks"},
    "separator": ",",
    "verdicts": {"APPROVE": "APPROVE", "PASS": "APPROVE", "REJECT": "REJECT", "NOT_APPROVE": "REJECT",
                 "NOT APPROVE": "REJECT", "DROP": "DROP", "INFO": "HOLD", "HOLD": "HOLD"},
    "checks": {"DG/TG": "DG_ROOT", "DG": "DG_ROOT", "TG": "TG_ROOT", "고압가스": "HPG_ROOT", "HPG": "HPG_ROOT",
               "의료기기": "MD_ROOT", "MD": "MD_ROOT", "냉장냉동": "CF_ROOT", "CF": "CF_ROOT",
               "꽃불류": "TF_ROOT", "TF": "TF_ROOT", "제재국가": "SC_ROOT", "SC": "SC_ROOT"},
}


def write_workers(rows, path):
    """입력에 작업자 정답(result, rg_cat)이 있으면 대조용 CSV로 쓴다. 쓴 건수를 돌려준다."""
    import csv
    n = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "verdict", "checks", "reason"])
        for r in rows:
            viid = str(r.get("viid") or r.get("Vendor Item Id") or "").strip()
            if viid and r.get("result"):
                verdict = str(r["result"]).strip().upper()
                checks = r.get("rg_cat", "") if verdict not in ("APPROVE", "PASS") else ""
                w.writerow([viid, verdict, checks, r.get("reason", "")])
                n += 1
    return n
