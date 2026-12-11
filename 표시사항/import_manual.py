"""업무 매뉴얼 엑셀(점검표) → checklist.json

    python import_manual.py "표시사항 업무메뉴얼.xlsx"

시트마다 '구분 | no | 점검항목 | 기준' 표를 읽어 점검항목 목록으로 바꿔요.
매뉴얼을 고친 뒤 다시 실행하면 checklist.json 이 새로 만들어져요.
"""
import html
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "checklist.json"
SECTIONS = ("주표시면", "정보표시면")
SHEET_KEYS = {"식품": "food", "식품광고": "ad", "건식": "hff", "먹는물": "water", "사료": "feed"}


def _col(ref: str) -> str:
    return re.match(r"[A-Z]+", ref).group(0)


def read_sheets(path) -> dict:
    z = zipfile.ZipFile(path)
    names = z.namelist()
    wb = z.read("xl/workbook.xml").decode("utf-8")
    rels = z.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    target = {}
    for tag in re.findall(r"<Relationship [^>]*>", rels):
        i, t = re.search(r'Id="([^"]*)"', tag), re.search(r'Target="([^"]*)"', tag)
        if i and t:
            target[i.group(1)] = t.group(1)
    ss = []
    if "xl/sharedStrings.xml" in names:
        for si in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8"), re.S):
            si = re.sub(r"<rPh.*?</rPh>", "", si, flags=re.S)
            ss.append(html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
    out = {}
    for tag in re.findall(r"<sheet [^>]*>", wb):
        name = html.unescape(re.search(r'name="([^"]*)"', tag).group(1))
        rid = re.search(r'r:id="([^"]*)"', tag).group(1)
        x = z.read("xl/" + target[rid].lstrip("/").replace("xl/", "")).decode("utf-8")
        rows = []
        for row in re.findall(r"<row [^>]*>(.*?)</row>", x, re.S):
            cells = {}
            for ref, attrs, body in re.findall(r'<c r="([A-Z]+\d+)"([^>]*?)(?:/>|>(.*?)</c>)', row, re.S):
                v = re.search(r"<v>(.*?)</v>", body or "", re.S)
                if v:
                    val = ss[int(v.group(1))] if 't="s"' in attrs else html.unescape(v.group(1))
                else:
                    val = html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", body or "", re.S)))
                if val.strip():
                    cells[_col(ref)] = val.strip()
            if cells:
                rows.append(cells)
        out[name] = rows
    return out


def _clean(s: str) -> str:
    return re.sub(r"[ \t]*\n[ \t]*", "\n", s).strip()


def to_items(rows: list[dict]) -> list[dict]:
    """머리글(구분/no/점검항목) 아래 행들을 항목으로. no 가 없는 행은 바로 위 항목의 기준에 이어 붙임."""
    start = next((i for i, r in enumerate(rows) if r.get("A") == "구분" and "점검항목" in r.get("C", "")), None)
    if start is None:
        return []
    items, group, section, notes = [], "", "", {}
    for r in rows[start + 1:]:
        a, b, c = r.get("A", ""), r.get("B", ""), r.get("C", "")
        extra = [r[k] for k in sorted(r, key=lambda k: (len(k), k)) if k not in "ABC" and k != "E"]
        if a:
            g = re.sub(r"\s+", " ", _clean(a).replace("\n", ""))
            if not b and g in SECTIONS:              # 구역 제목 (주표시면 / 정보표시면). 옆 칸의 메모는 버리지 않고 구역 메모로
                section = g
                notes[g] = [_clean(x) for x in ([c] if c else []) + extra]
                continue
            group = g
        if b or (c and not items):
            no = re.sub(r"\.0$", "", b)
            items.append({"section": section, "group": group, "no": no, "question": _clean(c),
                          "criteria": [_clean(x) for x in extra]})
        elif items:
            if c:
                items[-1]["criteria"].append("· " + _clean(c) + (" — " + " ".join(_clean(x) for x in extra) if extra else ""))
            else:
                items[-1]["criteria"] += [_clean(x) for x in extra]
    for it in items:
        it["section_note"] = notes.get(it["section"], [])
    return items


def main(path):
    sheets = read_sheets(path)
    out = {"source": Path(path).name, "sheets": {}}
    for name, rows in sheets.items():
        key = SHEET_KEYS.get(name)
        if not key:
            continue
        items = to_items(rows)
        seen = {}
        for it in items:
            base = f"{key}/{it['group'] or it['section'] or '기타'}/{it['no'] or '-'}"
            seen[base] = seen.get(base, 0) + 1
            it["id"] = base if seen[base] == 1 else f"{base}#{seen[base]}"
        out["sheets"][key] = {"name": name, "items": items}
        print(f"{name}: 점검항목 {len(items)}개")
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"→ {OUT.name}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    src = sys.argv[1] if len(sys.argv) > 1 else next(iter(sorted(ROOT.glob("*메뉴얼*.xlsx")) + sorted(ROOT.glob("*매뉴얼*.xlsx"))), None)
    if not src:
        sys.exit("매뉴얼 엑셀 파일을 찾지 못했어요. 파일 경로를 알려 주세요.")
    main(src)
