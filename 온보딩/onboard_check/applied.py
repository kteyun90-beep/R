"""적용 상태 (수정 176): 지금 돌고 있는 것이 '수정 몇 번까지'이고 판정 규칙이 최신인지 알려 주고, 오래됐으면 스스로 다시 만든다.

배경: 고친 것을 깃으로 받아도 판정 규칙(local/rules.json)은 convert를 다시 돌려야 바뀐다. 다시 돌리지 않으면
새 규칙이 빠진 채 판정되고, 화면만 보아서는 '안 들어간 것'인지 '들어갔는데 틀린 것'인지 구별할 수 없었다.

- state(): 수정 번호(변경내용.md 제목), 커밋(.git), 규칙 파일이 만들어진 때와 최신 여부
- ensure(): 규칙 파일이 지금의 보완 파일·기존 트리와 다르면 convert를 다시 돌린다 (실패하면 옛 파일을 그대로 두고 알린다)
- line(): 화면 머리·엑셀 요약·실행 창에 그대로 쓰는 한 줄
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATCH = os.path.join(_ROOT, "rules", "legacy_patch.json")
NOTES = os.path.join(_ROOT, "변경내용.md")
CYPHER_ENV = "ONBOARD_CYPHER"          # 기존 트리 파일 위치를 직접 줄 때
CYPHER_NAME = os.path.join("judge", "decision_tree_init.cypher")


def fix_count(path=None) -> int:
    """변경내용.md 첫 줄의 '(N가지 수정)' → N. 못 읽으면 0."""
    try:
        with open(path or NOTES, encoding="utf-8") as f:
            m = re.search(r"\((\d+)가지 수정\)", f.readline())
        return int(m.group(1)) if m else 0
    except OSError:
        return 0


def commit(start=None) -> str:
    """.git에서 지금 커밋 앞 7자리 (git 명령을 부르지 않는다). 없으면 ''."""
    d = os.path.abspath(start or _ROOT)
    for _ in range(4):
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            try:
                with open(os.path.join(g, "HEAD"), encoding="utf-8") as f:
                    head = f.read().strip()
                if not head.startswith("ref:"):
                    return head[:7]
                ref = head[4:].strip()
                p = os.path.join(g, *ref.split("/"))
                if os.path.isfile(p):
                    with open(p, encoding="utf-8") as f:
                        return f.read().strip()[:7]
                with open(os.path.join(g, "packed-refs"), encoding="utf-8") as f:
                    for line in f:
                        if line.strip().endswith(" " + ref):
                            return line[:7]
            except OSError:
                return ""
            return ""
        d = os.path.dirname(d)
    return ""


def sig(path) -> str:
    """파일 내용 지문 (줄바꿈 차이는 무시: 윈도우·맥에서 같은 값)."""
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read().replace(b"\r\n", b"\n")).hexdigest()[:12]
    except OSError:
        return ""


def stamp(rules: dict, cypher_path, patch_path=None) -> dict:
    """convert가 만든 규칙에 '무엇으로 언제 만들었는지'를 적는다."""
    rules["built"] = {"time": datetime.datetime.now().isoformat(timespec="minutes"), "fix": fix_count(),
                      "cypher": os.path.abspath(cypher_path) if cypher_path else "", "cypher_sig": sig(cypher_path) if cypher_path else "",
                      "patch_sig": sig(patch_path or PATCH)}
    return rules


def find_cypher(rules: dict, engine_root=None) -> str:
    cands = [os.environ.get(CYPHER_ENV), (rules.get("built") or {}).get("cypher"),
             engine_root and os.path.join(engine_root, CYPHER_NAME), os.path.join(os.path.dirname(_ROOT), "RG", CYPHER_NAME)]
    return next((c for c in cands if c and os.path.isfile(c)), "")


def why_old(rules: dict, patch_path=None, engine_root=None) -> str:
    """규칙 파일이 오래된 까닭. 최신이면 ''. convert로 만든 규칙만 본다."""
    if not str(rules.get("version", "")).startswith("from-cypher"):
        return ""
    b = rules.get("built")
    if not isinstance(b, dict):
        return "만든 때 기록이 없는 예전 규칙 파일"
    if b.get("patch_sig") != sig(patch_path or PATCH):
        return "규칙 보완 파일이 바뀜"
    cy = find_cypher(rules, engine_root)
    if cy and b.get("cypher_sig") and b["cypher_sig"] != sig(cy):
        return "기존 판정 트리 파일이 바뀜"
    return ""


def rebuild(rules_path, rules: dict, patch_path=None, engine_root=None):
    """convert를 다시 돌려 규칙·리포트·fact 목록을 새로 쓴다 → (성공, 설명). 실패하면 옛 파일은 그대로다."""
    from . import cypher_convert as cc
    from .engine import validate_rules
    cy = find_cypher(rules, engine_root)
    if not cy:
        return False, f"기존 판정 트리 파일({CYPHER_NAME})을 찾지 못함"
    try:
        with open(cy, encoding="utf-8-sig") as f:
            text = f.read()
        with open(patch_path or PATCH, encoding="utf-8") as f:
            patch = json.load(f)
        ver = str(rules.get("version", ""))
        new, report, facts = cc.convert(text, patch, version=ver[len("from-cypher"):].lstrip("-:_ ") if ver.startswith("from-cypher") else "")
        if not str(new.get("version", "")).startswith("from-cypher"):
            return False, "다시 만든 규칙의 모양이 다름"
        validate_rules(new)
        stamp(new, cy, patch_path)
        base = os.path.splitext(rules_path)[0]
        tmp = rules_path + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=1)
        if os.path.exists(rules_path):
            os.replace(rules_path, rules_path + ".bak")
        os.replace(tmp, rules_path)
        with open(base + ".facts.json", "w", encoding="utf-8") as f:
            json.dump(facts, f, ensure_ascii=False, indent=1)
        with open(base + ".report.txt", "w", encoding="utf-8") as f:
            f.write(cc.report_text(new, report, facts))
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def ensure(rules_path, engine_root=None, patch_path=None, auto=True) -> dict:
    """규칙 파일을 확인하고, 오래됐으면 다시 만든다 → 적용 상태.
    {"fix", "commit", "rules": "최신"|"자동으로 다시 만듦"|"오래됨", "built", "why"}"""
    st = {"fix": fix_count(), "commit": commit(), "rules": "", "built": "", "why": ""}
    try:
        with open(rules_path, encoding="utf-8") as f:
            rules = json.load(f)
    except (OSError, ValueError) as e:
        st.update(rules="읽지 못함", why=type(e).__name__)
        return st
    if not str(rules.get("version", "")).startswith("from-cypher"):
        return st  # 예제 규칙 등: 보완 파일과 무관
    why = why_old(rules, patch_path, engine_root)
    if why and auto:
        ok, msg = rebuild(rules_path, rules, patch_path, engine_root)
        if ok:
            with open(rules_path, encoding="utf-8") as f:
                rules = json.load(f)
            st.update(rules="자동으로 다시 만듦", why=why)
        else:
            st.update(rules="오래됨", why=f"{why}. 다시 만들지 못함: {msg}")
    elif why:
        st.update(rules="오래됨", why=why)
    else:
        st["rules"] = "최신"
    st["built"] = str((rules.get("built") or {}).get("time", "")).replace("T", " ")[5:]
    return st


def line(st: dict) -> str:
    """'적용 상태: 수정 176까지 · 커밋 abc1234 · 판정 규칙 최신 (12-21 19:40 생성)'"""
    parts = [f"수정 {st['fix']}까지" if st.get("fix") else "수정 번호 모름"]
    if st.get("commit"):
        parts.append(f"커밋 {st['commit']}")
    if st.get("rules"):
        r = f"판정 규칙 {st['rules']}"
        extra = ", ".join(x for x in (f"{st['built']} 생성" if st.get("built") else "", st.get("why") if st.get("rules") != "최신" else "") if x)
        parts.append(r + (f" ({extra})" if extra else ""))
    return "적용 상태: " + " · ".join(parts)
