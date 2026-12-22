"""공유용 요약 (수정 188): 결과 엑셀을 읽어, 상품명·업체명 없이 숫자와 유형만 한 화면에 낸다.

결과 파일을 밖으로 옮기지 않고도 "어디서 얼마나 틀렸는지"를 화면 한두 장으로 전할 수 있게 하는 것이 목적이다.
그래서 여기서 내는 글에는 엑셀의 글자 칸(상품명, 이유와 근거, 작업자 사유 등)을 그대로 옮기지 않는다.
옮기는 것: 판정, 유형, 일치 여부, 확신 숫자, 상품 번호의 끝 네 자리, 미리 정해 둔 낱말이 몇 번 나왔는지, 요약 시트의 비용 표.

    python -m onboard_check share 결과.xlsx [--before 지난결과.xlsx]
"""
import re

NEW, OLD, SUM = ("사람-신규", "신규 방식"), ("사람-기존", "검수결과"), "요약"
ORDER = ("등록불가", "반려", "보류", "승인")
# 불일치 사유에서 세는 낱말. 여기 적힌 것만 센다 (자유 글을 그대로 내지 않으려고)
WORDS = ("확약서", "MSDS", "시험결과서", "라벨", "직인", "도장", "제품명", "업체명", "작성일", "나눠", "원산지", "배너", "냉장", "냉동", "서늘한", "건냉암소", "실온",
         "의료기기", "소명", "효능", "외국어", "의약외품", "품목", "읽지 못", "확인할 수 없", "확인 불가", "미제출", "기준에 없는")


def _sheet(wb, names):
    return next((wb[n] for n in names if n in wb.sheetnames), None)


def rows_of(ws):
    """핵심 시트 → [{열 이름: 값}]. 열 이름 줄은 '판정'과 'VIID'가 같이 있는 줄(보통 둘째 줄)."""
    if ws is None:
        return []
    head, out = None, []
    for line in ws.iter_rows(values_only=True):
        cells = ["" if v is None else str(v).strip() for v in line]
        if head is None:
            if "판정" in cells and "VIID" in cells:
                head = cells
            continue
        if any(cells):
            out.append({k: v for k, v in zip(head, cells) if k})
    return out


def _vid(r):
    """상품 번호. 엑셀이 숫자로 바꿔 '123.0'처럼 읽힌 것도 같은 번호로 본다."""
    v = r.get("VIID", "")
    return v[:-2] if re.fullmatch(r"\d+\.0", v) else v


def _tail(v):
    return ("…" + v[-4:]) if len(v) > 4 else v


def _type(r):
    return (r.get("유형") or "해당 없음").split("\n")[0].strip() or "해당 없음"


def _scored(rows):
    return [r for r in rows if r.get("일치") in ("O", "X") and not r.get("내 판단")]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rate(rs):
    n, a = len(rs), sum(1 for r in rs if r["일치"] == "O")
    return f"{a}/{n} ({a / n * 100:.0f}%)" if n else "-"


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return f"{sum(xs) / len(xs):.3f}" if xs else "-"


def _table(head, lines):
    lines = [[str(c) for c in ln] for ln in lines]
    w = [max(_width(x) for x in col) for col in zip(head, *lines)] if lines else [_width(h) for h in head]
    pad = lambda s, k: s + " " * (k - _width(s))
    return ["  " + "  ".join(pad(h, w[i]) for i, h in enumerate(head))] + ["  " + "  ".join(pad(c, w[i]) for i, c in enumerate(ln)) for ln in lines]


def _width(s):
    return sum(2 if ord(ch) > 0x1100 else 1 for ch in s)


def cost_lines(ws):
    """요약 시트의 'AI 비용' 표를 그대로 (숫자와 모델 이름뿐이라 옮겨도 된다)."""
    if ws is None:
        return []
    out, on = [], False
    for line in ws.iter_rows(values_only=True):
        cells = ["" if v is None else str(v).strip() for v in line]
        if cells and cells[0] == "AI 비용":
            on = True
            continue
        if on:
            if not any(cells) or cells[0].startswith("저장해 둔"):
                break
            out.append("  " + "  ".join(c for c in cells if c))
    return out


def summary(path, before=None, sig=""):
    """결과 엑셀 → 화면에 낼 줄 목록. before: 지난 결과 엑셀 (주면 '바뀐 건수'도 낸다)."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return _summary(wb, before, sig, openpyxl)
    finally:
        wb.close()


def _summary(wb, before, sig, openpyxl):
    new, old = rows_of(_sheet(wb, NEW[:1]) or _sheet(wb, NEW)), rows_of(_sheet(wb, OLD[:1]))
    if not new:
        return ["이 파일에서 '사람-신규' 시트를 찾지 못했습니다. 신규 방식을 같이 돌린 결과 엑셀인지 확인하세요. 시트: " + ", ".join(wb.sheetnames)]
    out = [f"공유용 요약   코드 지문 {sig}" if sig else "공유용 요약"]
    applied = next((str(r[0]) for r in (_sheet(wb, (SUM,)).iter_rows(max_row=1, values_only=True) if SUM in wb.sheetnames else []) if r and r[0] and "지문" in str(r[0])), "")
    if applied:
        out.append("엑셀을 만든 도구: " + applied[:160])
    sn, so = _scored(new), _scored(old)
    held = sum(1 for r in new if r.get("내 판단"))
    failed = sum(1 for r in new if not r.get("판정"))
    conf = lambda rs: [_num(r.get("확신")) for r in rs]
    out += ["", f"상품 {len(new)}건 · 작업자 판정이 있어 채점한 것 {len(sn)}건" + (f" · '내 판단'으로 뺀 것 {held}건" if held else "") + (f" · 신규 방식이 판정하지 못한 것 {failed}건" if failed else "")]
    out += _table(["", "사람-신규", "사람-기존"], [["일치", _rate(sn), _rate(so) if so else "-"]])
    cs = [c for c in conf(new) if c is not None]
    if cs:
        out += [f"  확신: 평균 {_avg(cs)} · 일치한 것 {_avg(conf([r for r in sn if r['일치'] == 'O']))} · 불일치한 것 {_avg(conf([r for r in sn if r['일치'] == 'X']))}"
                f" · 0.8 이상 {sum(1 for c in cs if c >= 0.8)}건 · 0.5 미만 {sum(1 for c in cs if c < 0.5)}건"]
        hi = [r for r in sn if (_num(r.get("확신")) or 0) >= 0.8]
        if hi:
            out.append(f"  확신 0.8 이상인 것의 일치: {_rate(hi)}")
    cnt = lambda rs, k, v: sum(1 for r in rs if r.get(k) == v)
    out += ["", "판정 분포"] + _table(["판정", "신규", "기존", "작업자"], [[v, cnt(new, "판정", v), cnt(old, "판정", v) if old else "-", cnt(new, "작업자", v)] for v in ORDER])

    types = {}
    by_old = {_vid(r): r for r in old}
    for r in sn:
        t = types.setdefault(_type(r), [[], []])
        t[0].append(r)
        o = by_old.get(_vid(r))
        if o and o.get("일치") in ("O", "X") and not o.get("내 판단"):
            t[1].append(o)
    out += ["", "유형별 일치 (신규 방식이 붙인 첫 유형 기준)"] + _table(["유형", "사람-신규", "사람-기존"], [[k, _rate(a), _rate(b)] for k, (a, b) in sorted(types.items(), key=lambda kv: -len(kv[1][0]))])

    miss = [r for r in sn if r["일치"] == "X"]
    way = {}
    for r in miss:
        k = (_type(r), r.get("판정") or "판정 없음", r.get("작업자", ""))
        way[k] = way.get(k, 0) + 1
    out += ["", f"사람-신규 불일치 {len(miss)}건 (유형 · 신규 → 작업자)"] + _table(["유형", "신규", "작업자", "건수"], [[t, a, b, n] for (t, a, b), n in sorted(way.items(), key=lambda kv: -kv[1])])
    text = lambda r: " ".join(r.get(k, "") for k in ("이유와 근거", "셀러에게 요청", "사람이 확인할 것", "참고"))
    words = sorted(((w, sum(1 for r in miss if w in text(r))) for w in WORDS), key=lambda kv: -kv[1])
    if miss:
        out.append("  불일치 건의 신규 방식 글에 나온 낱말: " + (", ".join(f"{w} {n}" for w, n in words if n) or "없음"))
        out += ["", "불일치 목록 (상품 번호 끝 네 자리)"] + _table(["번호", "유형", "신규", "작업자", "기존", "확신"],
                                                        [[_tail(_vid(r)), _type(r), r.get("판정") or "-", r.get("작업자", ""), (by_old.get(_vid(r)) or {}).get("판정", "-") or "-", r.get("확신", "") or "-"] for r in miss[:40]])
        if len(miss) > 40:
            out.append(f"  … 그 밖에 {len(miss) - 40}건")

    if before:
        wb0 = openpyxl.load_workbook(before, read_only=True, data_only=True)
        try:
            pb = rows_of(_sheet(wb0, NEW))
        finally:
            wb0.close()
        was = {_vid(r): r for r in _scored(pb)}
        both = [(was[_vid(r)], r) for r in sn if _vid(r) in was]
        fixed = [n for b, n in both if b["일치"] == "X" and n["일치"] == "O"]
        broke = [n for b, n in both if b["일치"] == "O" and n["일치"] == "X"]
        moved = sum(1 for b, n in both if b.get("판정") != n.get("판정"))
        out += ["", f"지난 결과와 견줌 (두 파일에 모두 있는 {len(both)}건)",
                f"  지난번 일치 {sum(1 for b, _ in both if b['일치'] == 'O')}건 → 이번 일치 {sum(1 for _, n in both if n['일치'] == 'O')}건 · 신규 판정이 바뀐 것 {moved}건",
                f"  불일치 → 일치 {len(fixed)}건: " + (", ".join(f"{_tail(_vid(r))} {_type(r)}" for r in fixed[:20]) or "-"),
                f"  일치 → 불일치 {len(broke)}건: " + (", ".join(f"{_tail(_vid(r))} {_type(r)} ({r.get('판정')}/{r.get('작업자')})" for r in broke[:20]) or "-")]
    cost = cost_lines(_sheet(wb, (SUM,)))
    if cost:
        out += ["", "AI 비용"] + cost
    return out
