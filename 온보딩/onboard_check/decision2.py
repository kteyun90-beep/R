"""판단 전용 AI(디시전 2) 비교 모드. 판정에는 쓰지 않고, 지금 엔진의 답 옆에 그 답과 확률을 기록만 한다.

- 설정: local/decision2.json (저장소에 올리지 않는 폴더). 없거나 enabled가 아니면 아무것도 하지 않는다.
  양식은 rules/decision2.example.json. 환경 변수 ONBOARD_D2_PROJECT가 있으면 프로젝트는 그것이 우선.
- 호출: 상품 1건당 1번, 글자만 보낸다 (이미지·서류는 보내지 않는다).
- 질문 형식: noul(예/아니오) → 답의 noul이 '예'일 확률, choice(보기 고르기) → choice와 probabilities.
- 실패(설정 없음·인증 실패·시간 초과·형식 다름)는 빈 결과로 끝난다. 판정에 영향을 주지 않는다.
"""
import hashlib
import json
import os
import subprocess
import time
import urllib.request

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(_ROOT, "local", "decision2.json")
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
MAX_TEXT = 6000

Q_ML = "medical_claim"
Q_NOTMD = "not_device_statement"
Q_SCOPE = "storage_scope_"  # 뒤에 문장 번호가 붙는다
NAMES = {Q_ML: "의료 효능 표방", Q_NOTMD: "의료기기 아님 소명 문장"}
# AI 전체 점검(수정 173)과 같은 질문 6가지 (수정 174). 디시전 2는 답마다 확률을 주므로, 전체 점검 지적을 믿을지 정하는 데 쓴다
Q_REV = "review_"
REVIEW_KO = {"dg_item": "AI 점검: 위험물 품목", "gas": "AI 점검: 고압가스", "cold": "AI 점검: 냉장냉동",
             "medical": "AI 점검: 의료기기·오인광고", "firework": "AI 점검: 꽃불류", "sanction": "AI 점검: 제재국가 원산지"}
SCOPE_KO = {"product": "상품 보관 지시", "process": "원료·제조 설명", "other": "보관 방법 아님", "unclear": "모름"}
YES, NO = "예", "아니오"


def load(path=None):
    """설정. 꺼져 있거나 파일이 없으면 None."""
    try:
        with open(path or PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not d.get("enabled"):
        return None
    project = (os.environ.get("ONBOARD_D2_PROJECT") or d.get("project") or "").strip()
    if not project or project.startswith("<"):
        return None
    return {"project": project, "location": (d.get("location") or "global").strip(),
            "model": (d.get("model") or "gemini-decision-2").strip(),
            "host": (d.get("host") or "aiplatform.googleapis.com").strip(),
            "api_version": (d.get("api_version") or "v1beta1").strip(),
            "timeout": float(d.get("timeout") or 20), "yes_cut": float(d.get("yes_cut") or 0.5)}


def url_of(cfg):
    return f"https://{cfg['host']}/{cfg['api_version']}/projects/{cfg['project']}/locations/{cfg['location']}/decisions"


_token = {"value": "", "until": 0.0}


def token():
    """이 컴퓨터에 이미 되어 있는 인증(ADC)으로 접근 토큰을 받는다. 못 받으면 오류."""
    if _token["value"] and time.time() < _token["until"]:
        return _token["value"]
    value = ""
    try:
        import google.auth
        import google.auth.transport.requests
        cred, _ = google.auth.default(scopes=[SCOPE])
        cred.refresh(google.auth.transport.requests.Request())
        value = cred.token or ""
    except Exception:
        value = ""
    if not value:
        r = subprocess.run(["gcloud", "auth", "application-default", "print-access-token"], capture_output=True, text=True,
                           timeout=30, shell=(os.name == "nt"))
        value = (r.stdout or "").strip()
    if not value:
        raise RuntimeError("접근 토큰을 받지 못함")
    _token.update(value=value, until=time.time() + 40 * 60)
    return value


def post(cfg, body):
    """실제 호출. 응답(dict)을 돌려준다. 시험에서는 이 함수를 바꿔 끼운다."""
    req = urllib.request.Request(url_of(cfg), data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="POST",
                                 headers={"Authorization": "Bearer " + token(), "Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
        return json.loads(resp.read().decode("utf-8"))


def questions(ask_notmd=False, sentences=()):
    """보낼 질문 묶음. 의료 효능 표방은 항상, 소명 문장은 의료기기 쪽 상품만, 보관 문장은 문장마다 하나."""
    q = {Q_ML: {"type": "noul", "instructions": "이 상품의 이름이나 설명 문구가 질병·통증의 치료·완화·예방 같은 의료 효능을 내세우는가?"}}
    if ask_notmd:
        q[Q_NOTMD] = {"type": "noul", "instructions": "글 안에 '의료기기가 아닙니다', '공산품입니다', '질병 치료 목적이 아닙니다'처럼 "
                                                       "이 상품이 의료기기가 아니라고 밝히는 문장이 있는가?"}
    for i, s in enumerate(sentences, 1):
        q[f"{Q_SCOPE}{i}"] = {"type": "choice",
                              "instructions": f"다음 문장은 무엇에 대한 말인가? 문장: \"{str(s)[:200]}\"",
                              "criteria": {"product": "구매자가 이 상품을 어떻게 보관해야 하는지에 대한 말 (권장 포함)",
                                           "process": "제조사가 원료나 제품을 만들고 관리하는 과정에 대한 설명",
                                           "other": "보관 방법에 대한 말이 아님 (냉장고에 붙이는 물건처럼 가전·장소 이름으로 쓴 말, 상품 기능·광고 문구)",
                                           "unclear": "어느 쪽인지 알 수 없음"}}
    return q


def review_questions(items=()):
    """AI 전체 점검과 같은 6가지를 예/아니오로 묻는다 → {review_칸: 질문}."""
    q = {
        "dg_item": "이 상품이나 함께 들어 있는 구성품이 다음 위험물·유해화학 품목 중 하나에 해당하는가? 품목: " + ", ".join(items)[:1500],
        "gas": "가스가 충전된 제품(에어로졸 캔, 분사제로 뿜는 캔, 부탄·LPG·CO2 등 가스 용기, 가스 라이터)인가? "
               "펌프·트리거 분무기, 빈 용기, 가스버너 위에 올리는 조리도구는 아니다.",
        "cold": "이 상품(완성품)을 냉장·냉동·저온으로 보관하거나 배송해야 하는가? 냉장고에 붙이는 물건, 냉동실에 넣는 용기는 아니다.",
        "medical": "의료기기 품목이거나, 질병·증상의 치료·완화·예방 효과가 있는 것처럼 광고하는가?",
        "firework": "화약을 쓰는 폭죽·꽃불·신호기인가? 화약 없는 공기압·종이 폭죽, LED 봉은 아니다.",
        "sanction": "원산지·제조국이 이란, 북한, 쿠바 같은 제재국가로 적혀 있는가?",
    }
    return {Q_REV + k: {"type": "noul", "instructions": v} for k, v in q.items()}


def input_text(name, category="", notices="", detail=""):
    return (f"상품명: {name}\n카테고리: {category or '-'}\n고시 내용: {str(notices or '-')[:1500]}\n"
            f"상세 글자: {str(detail or '-')}")[:MAX_TEXT]


def body_of(cfg, text, qs):
    return {"model": cfg["model"], "input": [{"type": "text", "text": text}], "questions": qs}


def _num(x):
    try:
        return round(float(x), 4)
    except (TypeError, ValueError):
        return None


def read_answers(resp, qs, yes_cut=0.5):
    """응답 → {질문키: {"answer": 답, "p": 그 답의 확률, "p_yes": 예일 확률(noul만)}}. 형식이 다른 답은 뺀다."""
    out = {}
    ans = resp.get("answers") if isinstance(resp, dict) else None
    if not isinstance(ans, dict):
        return out
    for k, q in qs.items():
        a = ans.get(k)
        if not isinstance(a, dict):
            continue
        if q["type"] == "noul":
            p = _num(a.get("noul"))
            if p is None or not 0 <= p <= 1:
                continue
            yes = p >= yes_cut
            out[k] = {"answer": YES if yes else NO, "p": p if yes else round(1 - p, 4), "p_yes": p}
        elif q["type"] == "choice":
            c = a.get("choice")
            if c not in (q.get("criteria") or {}):
                continue
            probs = a.get("probabilities") if isinstance(a.get("probabilities"), dict) else {}
            p = _num(probs.get(c))
            out[k] = {"answer": c, "p": p if p is not None else _num(a.get("confidence"))}
    return out


def ask(cfg, text, qs, cache_dir=None, allow_api=True):
    """한 번 묻는다 → (답 묶음, 실패 이유). 같은 글·같은 질문은 저장해 둔 답을 쓴다."""
    body = body_of(cfg, text, qs)
    p = None
    if cache_dir:
        key = hashlib.md5(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        p = os.path.join(cache_dir, key + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                return read_answers(json.load(f), qs, cfg["yes_cut"]), ""
        except (OSError, ValueError):
            pass
    if not allow_api:
        return {}, "저장된 답 없음 (API 꺼짐)"
    try:
        resp = post(cfg, body)
    except Exception as e:
        return {}, f"호출 실패: {type(e).__name__}: {str(e)[:120]}"
    got = read_answers(resp, qs, cfg["yes_cut"])
    if not got:
        return {}, "응답 형식이 예상과 다름"
    if p:
        os.makedirs(cache_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"answers": resp.get("answers"), "usage": resp.get("usage")}, f, ensure_ascii=False)
    return got, ""


def compare(got, ours_ml=None, ours_notmd=None, sentences=(), ours_scope=None, ours_review=None):
    """디시전 2의 답과 지금 엔진의 답을 나란히 → [{"question", "target", "ours", "d2", "p", "same"}].

    ours_ml·ours_notmd: True/False/None(엔진이 답을 못 냄). ours_scope: {문장: product|process|unclear}.
    same: O(같음) / X(다름) / ''(엔진 답이 없거나 어느 한쪽이 '모름')."""
    rows = []

    def yn(v):
        return "" if v is None else (YES if v else NO)

    for k, ours in ((Q_ML, ours_ml), (Q_NOTMD, ours_notmd)):
        if k in got:
            a = got[k]
            rows.append({"question": NAMES[k], "target": "", "ours": yn(ours), "d2": a["answer"], "p": a["p"],
                         "same": "" if ours is None else ("O" if yn(ours) == a["answer"] else "X")})
    for i, s in enumerate(sentences, 1):
        a = got.get(f"{Q_SCOPE}{i}")
        if not a:
            continue
        o = (ours_scope or {}).get(s, "")
        rows.append({"question": "보관 문장 구분", "target": str(s)[:120], "ours": SCOPE_KO.get(o, ""), "d2": SCOPE_KO.get(a["answer"], a["answer"]),
                     "p": a["p"], "same": "" if not o or "unclear" in (o, a["answer"]) else ("O" if o == a["answer"] else "X")})
    for k, name in REVIEW_KO.items():  # AI 전체 점검 질문: '지금 엔진 답'은 규칙 엔진이 그 유형을 대상으로 봤는지
        a = got.get(Q_REV + k)
        if not a:
            continue
        ours = (ours_review or {}).get(k)
        rows.append({"question": name, "target": "", "ours": yn(ours), "d2": a["answer"], "p": a["p"],
                     "same": "" if ours is None else ("O" if yn(ours) == a["answer"] else "X")})
    return rows


# ---- 엑셀 시트 ----
SHEET = "디시전2 비교"
FIELDS = ["VIID", "상품명", "질문", "대상 문장", "지금 엔진 답", "디시전2 답", "확률", "일치", "엔진 판정", "작업자"]
BANDS = ((0.99, "99% 이상"), (0.95, "95~99%"), (0.9, "90~95%"), (0.8, "80~90%"), (0.0, "80% 미만"))


def band(p):
    return next((name for lo, name in BANDS if p is not None and p >= lo), "확률 없음")


def sheet(results, products=None, workers=None):
    """비교 기록이 있는 상품만 모은 시트 → (시트 이름, 요약 줄, 열, 행). 기록이 하나도 없으면 None.

    요약에는 질문별·확률 구간별로 지금 엔진 답과 같은 비율을 적는다 (기준선을 정할 때 보는 표)."""
    rows, stat = [], {}
    for pid, r in results.items():
        p = (products or {}).get(pid) or {}
        recs = (r.get("explain") or {}).get("decision2") or (p.get("legacy") or {}).get("decision2")
        if not isinstance(recs, list):
            continue
        w = (workers or {}).get(pid) or {}
        for x in recs:
            if not isinstance(x, dict) or "question" not in x:
                continue
            rows.append({"VIID": pid, "상품명": (p.get("text") or {}).get("name", ""), "질문": x.get("question", ""), "대상 문장": x.get("target", ""),
                         "지금 엔진 답": x.get("ours", ""), "디시전2 답": x.get("d2", ""), "확률": x.get("p", ""), "일치": x.get("same", ""),
                         "엔진 판정": r.get("final", ""), "작업자": str(w.get("verdict") or "").upper()})
            if x.get("same") in ("O", "X"):
                s = stat.setdefault((x.get("question", ""), band(x.get("p"))), [0, 0])
                s[0] += 1
                s[1] += x["same"] == "O"
    if not rows:
        return None
    lines = [f"디시전 2에 물은 질문 {len(rows)}개 (상품 {len({r['VIID'] for r in rows})}건). 판정에는 쓰지 않은 비교 기록입니다.",
             "질문별·확률 구간별로 지금 엔진 답과 같은 비율:"]
    order = [name for _, name in BANDS] + ["확률 없음"]
    for (q, b), (n, same) in sorted(stat.items(), key=lambda kv: (kv[0][0], order.index(kv[0][1]))):
        lines.append(f"  {q} / {b}: {n}개 중 {same}개 같음 ({same / n * 100:.0f}%)")
    rows.sort(key=lambda r: (r["일치"] != "X", r["질문"]))
    return SHEET, lines, FIELDS, rows
