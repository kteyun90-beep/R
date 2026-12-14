"""데이터 파일의 구조만 출력한다. 값은 출력하지 않는다.

회사 데이터가 있는 PC에서 돌려 화면을 공유하기 위한 도구다.
JSON / JSONL / CSV 파일이나 폴더를 주면 키 경로와 타입만 보여준다.

  - 문자열, 숫자 값은 나오지 않는다. 타입 이름만 나온다.
  - 제품 ID나 해시처럼 보이는 키는 키 이름도 가린다 ("<키 N개>").
  - 폴더는 파일 이름을 보여주지 않고 몇 개만 표본으로 읽어 합친다.
  - --values 로 이름을 지정한 키만, 짧은 값의 종류를 보여준다 (예: lighter_type).
"""
from __future__ import annotations

import csv
import json
import os
import re

ID_LIKE = re.compile(r"^(?:\d+|[0-9a-fA-F\-]{8,}|.{0,3}\d{5,}.*)$")
MAX_VALUE_LEN = 30
MAX_VALUES = 15


def _tname(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str" if v else "str(빈값)"
    return type(v).__name__


def _dynamic(d: dict) -> bool:
    if len(d) > 25:
        return True
    keys = list(d)
    return len(keys) >= 3 and sum(bool(ID_LIKE.match(str(k))) for k in keys) >= 0.6 * len(keys)


def walk(v, path, acc, show, depth=0):
    if depth > 12:
        acc.setdefault(path, set()).add("…")
        return
    if isinstance(v, dict):
        acc.setdefault(path, set()).add("dict")
        if _dynamic(v):
            sub = f"{path}.<키 {len(v)}개>"
            for x in list(v.values())[:3]:
                walk(x, sub, acc, show, depth + 1)
            return
        for k, x in v.items():
            walk(x, f"{path}.{k}" if path else str(k), acc, show, depth + 1)
    elif isinstance(v, list):
        acc.setdefault(path, set()).add(f"list")
        for x in v[:50]:
            walk(x, path + "[]", acc, show, depth + 1)
    else:
        acc.setdefault(path, set()).add(_tname(v))
        leaf = re.sub(r"\[\]$", "", path).rsplit(".", 1)[-1]
        if leaf in show and isinstance(v, (str, bool, int)) and len(str(v)) <= MAX_VALUE_LEN:
            acc.setdefault(path + " =", set()).add(repr(v))


def _load(path):
    ext = os.path.splitext(path)[1].lower()
    with open(path, encoding="utf-8-sig", newline="") as f:
        if ext == ".jsonl":
            return [json.loads(line) for i, line in enumerate(f) if line.strip() and i < 200]
        if ext in (".csv", ".tsv"):
            rows = list(csv.reader(f, delimiter="\t" if ext == ".tsv" else ","))
            return {"<열 이름>": {h: "" for h in (rows[0] if rows else [])}, "<행 수>": len(rows) - 1 if rows else 0}
        return json.load(f)


def dump(target: str, show=(), sample: int = 5) -> str:
    show = set(show)
    if os.path.isdir(target):
        files = sorted(f for f in os.listdir(target)
                       if os.path.splitext(f)[1].lower() in (".json", ".jsonl", ".csv", ".tsv"))
        picked = [os.path.join(target, f) for f in files[:sample]]
        head = f"[폴더] {os.path.basename(os.path.normpath(target))}/  파일 {len(files)}개 중 {len(picked)}개 표본"
    else:
        picked = [target]
        head = f"[파일] *{os.path.splitext(target)[1]}"
    acc, errors = {}, 0
    for p in picked:
        try:
            walk(_load(p), "", acc, show)
        except (ValueError, OSError, UnicodeDecodeError):
            errors += 1
    lines = [head]
    if errors:
        lines.append(f"  (읽지 못한 파일 {errors}개)")
    for path in sorted(acc):
        types = sorted(acc[path])
        if path.endswith(" ="):
            vals = types[:MAX_VALUES] + (["…"] if len(types) > MAX_VALUES else [])
            lines.append(f"  {path} {', '.join(vals)}")
        elif path:
            lines.append(f"  {path}: {' | '.join(types)}")
    return "\n".join(lines)
