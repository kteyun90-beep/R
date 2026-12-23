"""문지기 (수정 224): 비싼 판정 AI를 부르기 전에, 검수유형마다 '이 상품이 대상일 수 있는가'를 싸게 본다.

  신호 A  코드      구비서류가 있으면 전부 통과, 유형별 낱말, 검수 품목표                       0원
  신호 B  임베딩    가까운 가이드 구절이 그 유형의 것인가 (참고자료 찾기가 이미 찾아 둔 것)       0원
  신호 C  판단 AI   A·B가 아니라고 한 유형만 "대상일 수 있습니까?" → 문턱 이상이면 통과          유형당 0.4원쯤

하나라도 그렇다고 하면 그 유형은 통과한다 (놓치는 쪽이 위험하므로 통과시키는 쪽으로 기운다).
mode: off 쓰지 않음 / record 판정은 그대로 하고 '걸렀다면'만 적음 / on 통과한 유형만 판정 AI에 보냄.
설정과 낱말은 rules/gate.json. 거기에 없는 유형은 늘 통과시킨다.
"""
import json
import os
import re

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "gate.json")
ASK = "아래 상품은 다음 검수유형의 대상일 수 있습니까? 조금이라도 그럴 수 있으면 예라고 답하세요.\n검수유형: {name} — {what}"


def load(path=None):
    try:
        with open(path or PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return {"mode": "off"}
    mode = os.environ.get("ONBOARD_GATE", "").lower() or str(cfg.get("mode") or "off")
    cfg["mode"] = mode if mode in ("off", "record", "on") else "off"
    return cfg


def _flat(s):
    return re.sub(r"\s+", "", str(s or "")).lower()


def product_text(sources, limit=9000):
    """문지기가 보는 글: 상품명, 고시, 상세 글, 이미지에서 읽은 글자 (서류는 있기만 하면 통과라 넣지 않는다)."""
    parts = [f"[{s['src']}] {s['text']}" for s in sources if s.get("kind") != "doc" and str(s.get("text") or "").strip()]
    return "\n".join(parts)[:limit]


def decide(sources, crit, cfg, items=(), guide=(), ask=None, spend=None):
    """→ {"mode", "types": {유형: {"pass", "by", "p", "why"}}, "passed": [유형], "asked": 물은 수, "always": [늘 보는 유형]}"""
    keys = list(crit["types"])
    always = [k for k in cfg.get("always") or ["ALL"] if k in keys]
    rules = cfg.get("types") or {}
    has_doc = any(s.get("kind") == "doc" for s in sources)
    text = product_text(sources, int(cfg.get("max_text") or 9000))
    flat = _flat(text)
    out, asked = {}, 0
    for k in keys:
        if k in always:
            continue
        r = rules.get(k)
        if has_doc:
            out[k] = {"pass": True, "by": "doc", "p": None, "why": "구비서류가 있음"}
            continue
        if not r:
            out[k] = {"pass": True, "by": "rule", "p": None, "why": "문지기 설정에 없는 유형"}
            continue
        hit = next((w for w in r.get("words") or [] if _flat(w) and _flat(w) in flat), "")
        listed = [str(i) for i in items or [] if not str(i).startswith("[검수 없이 승인")]
        if not hit and r.get("items") and listed:
            hit = "검수 품목표 " + listed[0][:40]
        if hit:
            out[k] = {"pass": True, "by": "code", "p": None, "why": f"낱말 '{hit}'"}
            continue
        g = next((h for h in guide or [] if float(h.get("score") or 0) >= float(cfg.get("embed_cut") or 0.7)
                  and any(_flat(w) in _flat(f"{h.get('title', '')} {h.get('text', '')}") for w in r.get("guide") or [])), None)
        if g:
            out[k] = {"pass": True, "by": "embed", "p": None, "why": f"가이드 〈{str(g.get('title', ''))[:30]}〉와 가까움 ({g.get('score')})"}
            continue
        if ask is None:
            out[k] = {"pass": True, "by": "none", "p": None, "why": "판단 AI에 묻지 못해 통과시킴"}
            continue
        try:
            p, tin, tout, approx, fresh, why = ask(text, ASK.format(name=crit["types"][k].get("name", k), what=r.get("ask") or crit["types"][k].get("target", "")))
            asked += 1
            if spend:
                spend(tin, tout, approx, fresh)
        except Exception as e:
            p, why = None, type(e).__name__
        if p is None:
            out[k] = {"pass": True, "by": "none", "p": None, "why": f"판단 AI가 답하지 못해 통과시킴 ({why})"}
        else:
            ok = p >= float(cfg.get("d2_cut") or 0.15)
            out[k] = {"pass": ok, "by": "d2", "p": round(float(p), 3), "why": f"판단 AI {p:.2f}" + ("" if ok else " → 대상 아님")}
    return {"mode": cfg.get("mode", "off"), "types": out, "passed": [k for k in keys if k not in always and out[k]["pass"]], "asked": asked, "always": always}


def narrowed(crit, g):
    """통과한 유형과 늘 보는 유형만 남긴 기준 (원본은 건드리지 않는다)."""
    keep = set(g["passed"]) | set(g["always"])
    return dict(crit, types={k: v for k, v in crit["types"].items() if k in keep})


def after(g, types):
    """판정이 끝난 뒤의 기록 (record 모드): 걸렀다면 무엇을 놓쳤을까. types: 판정 결과의 유형 줄들."""
    bad = [t["type"] for t in types if t.get("verdict") in ("REJECT", "DROP", "HOLD")]
    cut = [k for k, v in g["types"].items() if not v["pass"]]
    g["would_skip"] = not g["passed"]                      # 판정 AI를 부르지 않았을 상품인가
    g["missed"] = [k for k in bad if k in cut]             # 뺀 유형인데 실제로는 걸린 것
    g["hit_always"] = [k for k in bad if k in g["always"]]
    g["cut"] = cut
    return g
