"""AI 비용 장부 (수정 180).

신규 방식(숲 보기)의 단계마다 AI를 부를 때 실제 토큰 수를 적어 두고, 설정 파일의 단가로 금액을 낸다.
- 상품별: 그 상품을 판정하며 새로 부른 것 (저장해 둔 답을 다시 쓴 것은 0원)
- 이번 실행: 프로그램을 켠 뒤 지금까지
- 누적: 오늘 / 이번 달 / 전체 (local/forest/cost.json 에 날짜별로 쌓인다)
단가는 100만 토큰당 달러(in/out) 또는 한 번 부를 때마다 달러(call). 단가를 모르는 모델은 금액 없이 호출 수만 적는다.
토큰 수를 AI가 알려 주지 않으면 글자 수로 어림하고 '어림'으로 표시한다.
"""
from __future__ import annotations

import datetime
import json
import os
import threading

STAGES = (("read_img", "이미지 읽기"), ("read_doc", "서류 읽기"), ("legacy_text", "기존 도구 질문 (글자)"),
          ("read", "읽기·기존 도구 질문"), ("find", "참고자료 찾기"), ("gate", "문지기"), ("ocr", "글자 읽기 비교 (클라우드)"), ("judge", "숲 보기 + 판정"),
          ("sure", "확신 재기"), ("relook", "다시 보기"))
STAGE_KO = dict(STAGES)
_lock = threading.Lock()
current = {"book": None, "read": None}   # 지금 실행의 장부와, 기존 도구의 읽기 비용을 주는 함수 (엑셀 요약이 쓴다)


def approx_tokens(text) -> int:
    """글자 수로 어림한 토큰 수 (한글은 글자당 1개 남짓, 영문·숫자는 4글자당 1개)."""
    s = str(text or "")
    ko = sum(1 for ch in s if "가" <= ch <= "힣")
    return int(ko * 1.2 + (len(s) - ko) / 4) + 1


def price_of(prices: dict, model: str, day=None):
    """그 날짜에 적용되는 단가 {"in", "out", "call"} 또는 None."""
    rows = prices.get(model)
    if isinstance(rows, dict):
        rows = [rows]
    day = day or datetime.date.today().isoformat()
    rows = [r for r in rows or [] if str(r.get("from") or "") <= day]
    return max(rows, key=lambda r: str(r.get("from") or "")) if rows else None


def usd(prices, model, tin=0, tout=0, calls=1, day=None):
    """금액(달러) 또는 None(단가 모름)."""
    p = price_of(prices or {}, model, day)
    if not p:
        return None
    return (tin * float(p.get("in") or 0) + tout * float(p.get("out") or 0)) / 1_000_000 + calls * float(p.get("call") or 0)


class Book:
    """한 실행의 장부. path를 주면 날짜별 누적도 파일에 쌓는다."""

    def __init__(self, prices=None, krw=1400.0, path=None):
        self.prices, self.krw, self.path = prices or {}, float(krw or 0), path
        self.run = {}       # 단계 → {"calls", "in", "out", "usd", "model", "unknown", "approx"}
        self.items = 0      # 이번 실행에서 신규 방식으로 본 상품 수
        self._read = {}     # 기존 도구 읽기 비용 중 이미 장부에 옮긴 만큼

    @staticmethod
    def _add(box, stage, model, tin, tout, cost, approx, calls=1):
        b = box.setdefault(stage, {"calls": 0, "in": 0, "out": 0, "usd": 0.0, "model": model, "unknown": 0, "approx": 0})
        b["calls"] += calls
        b["in"] += int(tin or 0)
        b["out"] += int(tout or 0)
        b["model"] = model or b.get("model") or ""
        b["approx"] += int(bool(approx)) * calls
        if cost is None:
            b["unknown"] += calls
        else:
            b["usd"] += cost

    def add(self, stage, model, tin=0, tout=0, approx=False, item=None, calls=1):
        """호출 한 번을 적는다. item(상품별 장부 dict)을 주면 거기에도 적는다. → 금액(달러) 또는 None."""
        cost = usd(self.prices, model, tin, tout, calls)
        with _lock:
            self._add(self.run, stage, model, tin, tout, cost, approx, calls)
            if item is not None:
                self._add(item, stage, model, tin, tout, cost, approx, calls)
            self._save(stage, model, tin, tout, cost, calls)
        return cost

    def _save(self, stage, model, tin, tout, cost, calls):
        if not self.path:
            return
        try:
            try:
                with open(self.path, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                d = {}
            day = d.setdefault("days", {}).setdefault(datetime.date.today().isoformat(), {})
            self._add(day, stage, model, tin, tout, cost, False, calls)
            os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            pass  # 장부를 못 써도 판정은 계속한다

    def won(self, dollars):
        return None if dollars is None else dollars * self.krw

    def total(self, box=None):
        return sum(b["usd"] for b in (self.run if box is None else box).values())

    def totals(self, today=None):
        """누적 금액(달러) {"today", "month", "all"}. 장부 파일이 없으면 이번 실행분."""
        today = today or datetime.date.today().isoformat()
        days = {}
        if self.path:
            try:
                with open(self.path, encoding="utf-8") as f:
                    days = (json.load(f) or {}).get("days") or {}
            except (OSError, ValueError):
                days = {}
        if not days:
            t = self.total()
            return {"today": t, "month": t, "all": t}
        s = lambda keep: sum(b.get("usd", 0) for d, box in days.items() if keep(d) for b in box.values())
        return {"today": s(lambda d: d == today), "month": s(lambda d: d[:7] == today[:7]), "all": s(lambda d: True)}

    def sync_read(self, read):
        """기존 도구가 기록한 읽기 비용(실행 중 계속 늘어나는 합계)을 장부에 맞춘다. 늘어난 만큼만 더한다."""
        if not read:
            return
        if isinstance(read, list):  # 종류·모델별로 센 것 (수정 201): 늘어난 토큰만큼 그 모델 단가로 더한다
            for r in read:
                k = (r.get("key"), r.get("model"))
                seen = self._read.get(k) or {}
                d = {x: (r.get(x) or 0) - seen.get(x, 0) for x in ("calls", "in", "out")}
                if d["calls"] <= 0 and d["in"] <= 0:
                    continue
                self._read[k] = {x: r.get(x) or 0 for x in ("calls", "in", "out")}
                cost = usd(self.prices, r.get("model", ""), d["in"], d["out"], d["calls"])
                with _lock:
                    self._add(self.run, r["key"], r.get("model", ""), d["in"], d["out"], cost, False, d["calls"])
                    self._save(r["key"], r.get("model", ""), d["in"], d["out"], cost, d["calls"])
            return
        seen = self._read
        d = {k: (read.get(k) or 0) - seen.get(k, 0) for k in ("calls", "in", "out", "usd")}
        if d["usd"] <= 0 and d["calls"] <= 0 and d["in"] <= 0:
            return
        self._read = {k: read.get(k) or 0 for k in ("calls", "in", "out", "usd")}
        with _lock:
            self._add(self.run, "read", read.get("model", ""), d["in"], d["out"], d["usd"], False, d["calls"])
            self._save("read", read.get("model", ""), d["in"], d["out"], d["usd"], d["calls"])

    def summary(self, read=None, today=None):
        """엑셀 '요약'과 화면에 쓸 것. read: 기존 도구가 기록한 읽기 비용 {"calls", "in", "out", "usd", "model"} (있으면 첫 줄).

        → {"rows": [[단계, 모델, 호출 수, 금액 글자]], "run": 달러, "items": n, "per_item": 달러, "today"/"month"/"all": 달러,
           "krw": 환율, "notes": [...]}"""
        self.sync_read(read)
        rows, notes, total = [], [], 0.0
        for key, ko in STAGES:
            b = self.run.get(key)
            if not b:
                continue
            rows.append([ko, b["model"], b["calls"] or "", self.fmt(b["usd"]) if b["unknown"] < max(b["calls"], 1) else "단가 모름"])
            total += b["usd"]
            if b["unknown"]:
                notes.append(f"{ko}: 단가를 모르는 호출 {b['unknown']}번은 금액에서 빠짐")
            if b["approx"]:
                notes.append(f"{ko}: 토큰 수를 받지 못한 호출 {b['approx']}번은 글자 수로 어림")
        t = self.totals(today)
        return {"rows": rows, "run": total, "items": self.items, "per_item": total / self.items if self.items else None,
                "today": t["today"], "month": t["month"], "all": t["all"], "krw": self.krw, "notes": notes,
                "text": {k: self.fmt(v) for k, v in (("run", total), ("per_item", total / self.items if self.items else None),
                                                      ("today", t["today"]), ("month", t["month"]), ("all", t["all"]))}}

    def fmt(self, dollars):
        """금액 글자. 환율이 있으면 원, 없으면 달러."""
        if dollars is None:
            return "단가 모름"
        if self.krw:
            w = dollars * self.krw
            return f"{w:,.1f}원" if w < 100 else f"{w:,.0f}원"
        return f"${dollars:.4f}"


def item_cost(box):
    """상품별 장부 → 달러."""
    return sum(b["usd"] for b in (box or {}).values())


def summary_now():
    """지금 실행 중인 장부의 요약. 없으면 None."""
    b = current.get("book")
    if not b:
        return current.get("saved")   # 판정한 프로그램이 남겨 둔 요약 (결과표를 따로 만들 때)
    try:
        read = current["read"]() if current.get("read") else None
    except Exception:
        read = None
    return b.summary(read)


def summary_from(forests, path=None, krw=1400.0):
    """장부 없이(다른 프로그램이 판정해 둔 결과만 있을 때) 상품별 기록을 모아 요약한다. 읽기 비용은 알 수 없어 빠진다."""
    b = Book({}, krw, path)
    for f in forests:
        for stage, box in ((f or {}).get("cost") or {}).items():
            t = b.run.setdefault(stage, {"calls": 0, "in": 0, "out": 0, "usd": 0.0, "model": box.get("model", ""), "unknown": 0, "approx": 0})
            for k in ("calls", "in", "out", "usd", "unknown", "approx"):
                t[k] += box.get(k) or 0
        b.items += 1
    s = b.summary()
    s["notes"].append("읽기(기존 도구 질문) 비용은 이 표에 없음: 판정한 프로그램과 따로 만든 결과표")
    return s
