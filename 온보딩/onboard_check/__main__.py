"""사용법 (온보딩 폴더에서):

    python -m onboard_check validate rules.json
    python -m onboard_check run rules.json products.jsonl -o results.jsonl
    python -m onboard_check compare results.jsonl workers.csv --alias alias.json -o mismatches.csv
    python -m onboard_check convert decision_tree_init.cypher -o local/rules.json
    python -m onboard_check schema 캐시폴더1 캐시폴더2 --values lighter_type,verdict
    python -m onboard_check server <기존 엔진 상위 폴더>                (검수 도구 화면 5050에 새 엔진 판정·검수 화면을 붙여 띄운다)
    python -m onboard_check legacy <기존 엔진 상위 폴더> 입력.json --facts local/rules.facts.json -o local/products.jsonl
    python -m onboard_check report local/results.jsonl --products local/products.jsonl --workers local/workers.csv -o local/검수결과
    (report는 local/golden.json 기준과 자동 비교해 엑셀에 '변화' 열과 '지난 결과와 비교' 시트를 넣는다. --save-base로 기준 갱신)
    python -m onboard_check golden local/results.jsonl            (기준과 비교. 기준이 없으면 지금 결과를 기준으로 저장)
    python -m onboard_check golden local/results.jsonl --save     (비교한 뒤 지금 결과를 새 기준으로 저장)
    python -m onboard_check score --init                          (작업자 판정으로 정답 파일 local/정답.csv 틀 만들기)
    python -m onboard_check score local/results.jsonl --label "수정 88"   (확인된 정답으로 채점, 지난번 대비 오르내림)
    python -m onboard_check words                                 (단어 목록 rules/word_lists.json 검사)
"""
from __future__ import annotations

import argparse
import os
import json
import sys

from . import compare as cmp
from . import cypher_convert as cc
from . import schema_dump as sd
from .engine import CoverageError, Engine, RuleError, validate_rules


def _validate(a):
    with open(a.rules, encoding="utf-8") as f:
        rules = json.load(f)
    warns = validate_rules(rules)
    print(f"규칙 정상: 검사 유형 {len(rules['checks'])}개 ({', '.join(c['id'] for c in rules['checks'])})")
    for w in warns:
        print("경고:", w)


def _run(a):
    from . import applied as ap
    from . import explain
    st = ap.ensure(a.rules)   # 규칙 파일이 오래됐으면 다시 만든다 (수정 176)
    eng = Engine.from_file(a.rules)
    eng.applied = ap.line(st)
    print(eng.applied)
    counts, n = {}, 0
    with open(a.products, encoding="utf-8") as fin, open(a.out, "w", encoding="utf-8") as fout:
        for lineno, line in enumerate(fin, 1):
            if not line.strip():
                continue
            product = json.loads(line)
            try:
                res = eng.run(product)
            except CoverageError as e:
                sys.exit(f"{lineno}행: 전수 검사 실패, 중단합니다: {e}")
            # 판정 메모·못 읽은 자료·판정 이유(근거 문구와 위치)를 결과에도 넣는다 (단건 화면·엑셀 등 결과만 읽는 도구에서 보이게)
            explain.attach(res, product)
            fout.write(json.dumps(res, ensure_ascii=False) + "\n")
            counts[res["final"]] = counts.get(res["final"], 0) + 1
            n += 1
    print(f"{n}건 판정 → {a.out}")
    if eng.stale:
        print("경고: 판정 규칙이 오래됨. 새 규칙이 빠진 채 판정했습니다:", ", ".join(eng.stale))
        print("      convert로 local/rules.json을 다시 만든 뒤 다시 돌리세요.")
    print("최종 판정:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


def _compare(a):
    alias = cmp.load_alias(a.alias)
    results = cmp.load_results(a.results)
    workers = cmp.load_workers(a.workers, alias)
    if not results:
        sys.exit("엔진 결과가 비어 있습니다")
    check_ids = [c["check"] for c in next(iter(results.values()))["checks"]]
    rep = cmp.compare(results, workers, check_ids)
    print(cmp.summary_text(rep))
    if a.out:
        cmp.write_mismatches(rep["mismatches"], a.out)
        print(f"\n불일치 {len(rep['mismatches'])}건 → {a.out}")


def _report(a):
    from . import regress as rg
    from . import report as rp
    results = rp.load_jsonl(a.results)
    if not results:
        sys.exit("엔진 결과가 비어 있습니다")
    products, workers = rp.load_jsonl(a.products), rp.load_workers(a.workers)
    try:  # 판정할 때 남긴 AI 비용 요약 (수정 180)
        from . import cost_book
        with open(os.path.join(os.path.dirname(os.path.abspath(a.products)), "forest_cost.json"), encoding="utf-8") as f:
            cost_book.current["saved"] = json.load(f)
    except (OSError, ValueError):
        pass
    fields, rows = rp.build_rows(results, products, workers)
    # 정답 세트: 기준(지난 결과)이 있으면 비교해서 결과표에 '지난 판정', '변화' 열과 '지난 결과와 비교' 시트를 넣는다
    extra, golden_text = [], ""
    if a.base:
        now = rg.snapshot(results, workers, products)
        if os.path.exists(a.base):
            gr = rg.diff(rg.load(a.base), now)
            fields = rp.add_golden(fields, rows, gr)
            golden_text = rg.summary_text(gr)
            extra.append(("지난 결과와 비교", golden_text.splitlines(), rg.FIELDS, gr["rows"]))
            if a.save_base:
                rg.save(a.base, now)
                golden_text += f"\n지금 결과를 새 기준으로 저장 → {a.base}"
        else:
            rg.save(a.base, now)
            same, n = rg._rate(now)
            golden_text = (f"기준이 없어 지금 결과 {len(now)}건을 기준으로 저장 → {a.base}\n"
                           f"작업자와 최종 판정 일치: {same}/{n}건" + (f" ({same / n * 100:.1f}%)" if n else ""))
            extra.append(("지난 결과와 비교", golden_text.splitlines(), rg.FIELDS, []))
    for path in rp.write(a.out, fields, rows, extra, rp.summary_data(results, rows, workers)):
        print(f"결과표 {len(rows)}건 → {path}")
    if workers:
        n = sum(1 for r in rows if r["일치"] == "X")
        print(f"작업자와 최종 판정이 다른 건: {n}건 ('일치' 열 X로 걸러 보면 됨)")
        causes = rp.mismatch_causes(results, workers)
        if causes:
            print("다른 건을 원인별로 묶으면 (많은 순, 괄호는 예시 VIID):")
            for cnt, key, ids in causes:
                print(f"  {cnt:>4}건  {key}  ({', '.join(ids)})")
    if golden_text:
        print("\n[지난 결과와 비교] (엑셀 '지난 결과와 비교' 시트, 검수결과 시트의 '변화' 열)")
        print(golden_text)


def _golden(a):
    from . import regress as rg
    from . import report as rp
    results = rp.load_jsonl(a.results)
    if not results:
        sys.exit("엔진 결과가 비어 있습니다")
    now = rg.snapshot(results, rp.load_workers(a.workers), rp.load_jsonl(a.products))
    if not os.path.exists(a.base):
        rg.save(a.base, now)
        same, n = rg._rate(now)
        print(f"기준이 없어 지금 결과 {len(now)}건을 기준으로 저장 → {a.base}")
        print(f"작업자와 최종 판정 일치: {same}/{n}건" + (f" ({same / n * 100:.1f}%)" if n else ""))
        return
    rep = rg.diff(rg.load(a.base), now)
    print(rg.summary_text(rep))
    if rep["rows"] and a.out:
        rg.write_csv(a.out, rep["rows"])
        print(f"바뀐 상품 {len(rep['rows'])}건 → {a.out}")
    if a.save:
        rg.save(a.base, now)
        print(f"지금 결과를 새 기준으로 저장 → {a.base}")


def _score(a):
    from . import report as rp
    from . import score as sc
    if a.init:
        n, added = sc.init(a.truth, rp.load_workers(a.workers), rp.load_jsonl(a.products))
        print(f"정답 파일 {n}줄 (새로 {added}줄) → {a.truth}")
        print("엑셀로 열어 정답을 확인·고치고 '확인' 칸에 이름이나 날짜를 적으세요. '확인'이 빈 줄은 채점하지 않습니다.")
        return
    if not a.results:
        sys.exit("엔진 결과 파일을 주세요 (예: local/results.jsonl). 정답 파일 틀을 만들려면 --init")
    results = rp.load_jsonl(a.results)
    if not results:
        sys.exit("엔진 결과가 비어 있습니다")
    truth = sc.load_truth(a.truth)
    if not truth:
        sys.exit(f"정답 파일이 없거나 비어 있습니다: {a.truth} (먼저 --init)")
    rep = sc.score(results, truth)
    last = os.path.splitext(a.history)[0] + "_직전.json"
    print(sc.summary_text(rep, sc.last_history(a.history), sc.load_items(last)))
    if rep["n"] and a.out:
        k = sc.write_wrong(a.out, rep)
        print(f"틀린·보류 상품 {k}건 → {a.out}")
    if rep["n"] and not a.no_record:
        sc.append_history(a.history, rep, a.label)
        sc.save_items(last, rep)
        print(f"점수 기록 → {a.history}")


def _words(a):
    from . import word_lists as wl
    problems = wl.check()
    if problems:
        for x in problems:
            print("문제:", x)
        sys.exit(1)
    d = wl.data()
    print(f"단어 목록 정상 → {wl.PATH}")
    for k, v in d.items():
        if isinstance(v, dict):
            n = len(v.get("words") or v.get("rows") or v.get("labels") or [])
            print(f"  {k}: {n}개 — {str(v.get('_설명', ''))[:60]}")


def _chem(args):
    from . import chem_lookup as cl
    d = cl.build_from_xlsx(args.xlsx, args.out)
    kinds = {}
    for it in d["items"].values():
        for k, _, _ in it["l"]:
            kinds[k] = kinds.get(k, 0) + 1
        for m in it["m"]:
            kinds[m] = kinds.get(m, 0) + 1
    print(f"{args.out}: 표시 있는 물질 {len(d['items'])}개, 기존화학물질 여부만 있는 번호 {len(d['existing_Y']) + len(d['existing_N'])}개, "
          f"CAS 번호가 없어 뺀 줄 {d['skipped_no_cas']}개")
    for k, v in kinds.items():
        print(f"  {k}: {v}개")
    return 0


def _write(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _convert(a):
    with open(a.cypher, encoding="utf-8-sig") as f:
        text = f.read()
    patch = None
    if a.patch:
        with open(a.patch, encoding="utf-8") as f:
            patch = json.load(f)
    rules, report, facts = cc.convert(text, patch, version=a.version)
    from . import applied as ap
    ap.stamp(rules, a.cypher, a.patch)   # 무엇으로 언제 만들었는지 (수정 176: 오래된 규칙을 알아내는 근거)
    base = os.path.splitext(a.out)[0]
    summary = cc.report_text(rules, report, facts)
    _write(a.out, json.dumps(rules, ensure_ascii=False, indent=1))
    _write(base + ".report.txt", summary)
    _write(base + ".facts.json", json.dumps(facts, ensure_ascii=False, indent=1))
    print(summary)
    print(f"\n규칙 → {a.out}\n리포트 → {base}.report.txt\n필요한 fact 목록 → {base}.facts.json")


def _schema(a):
    show = [x.strip() for x in (a.values or "").split(",") if x.strip()]
    for t in a.targets:
        print(sd.dump(t, show, a.sample))
        print()


def _page(a):
    from . import page_input as pi
    with open(a.rules, encoding="utf-8") as f:
        rules = json.load(f)
    with open(a.page, encoding="utf-8-sig") as f:
        page = json.load(f)
    product = pi.build(page)
    result = Engine(rules).run(product)
    print(pi.report(result, product))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump({"product": product, "result": result}, f, ensure_ascii=False, indent=1)


def _why(a):
    """제품 한 건이 왜 그 판정인지: 기존 엔진의 분류, 못 구한 출처, 트리별 결과와 사유."""
    def find(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip() and str(json.loads(line).get("id")) == a.id:
                    return json.loads(line)
        raise SystemExit(f"{path} 에 {a.id} 없음")
    p, r = find(a.products), find(a.results)
    leg = p.get("legacy", {})
    print(f"제품 {a.id}  새 엔진 최종: {r['final']}")
    print(f"기존 엔진 판정: {leg.get('verdict')}")
    print("기존 엔진 분류:")
    for c in leg.get("categories") or ["(없음)"]:
        print(f"  {c}")
    print(f"AI가 본 그림문자 종류: {leg.get('ghs_types', '(기록 없음)')}")
    for i, sp in enumerate(leg.get("spray") or [], 1):
        print(f"AI가 본 분사 장치 (이미지 {i}): {sp}")
    print("첨부 서류 유형: " + (", ".join(leg.get("doc_types") or []) or "(없음)"))
    print("못 구한 출처: " + ("; ".join(f"{k}={v}" for k, v in p.get("failed_sources", {}).items()) or "없음"))
    print("대상 신호: " + ", ".join(f"{k}={p['facts'].get(k, '확인불가')}" for k in sorted(set(p["facts"]) | set(p.get("unknown", {})))
                                 if k.startswith("gate_")))
    from . import report as rp
    notes = r.get("notes") if isinstance(r.get("notes"), list) else rp.product_notes(p)
    print("판정 메모:" + ("" if notes else " 없음"))
    for n in notes:
        print(f"  - {n}")
    print("트리별 결과:")
    for c in r["checks"]:
        if c["verdict"] == "NA":
            continue
        print(f"  [{c['verdict']}] {c.get('name') or c['check']} (대상 여부: {c['applicable']})")
        for n in c.get("notes", []):
            print(f"      참고: {n}")
        for f in c.get("findings", []):
            print(f"      {f['verdict']}: {f.get('message', '')}")


def _aicheck(a):
    """설정한 AI 모델이 이 컴퓨터의 계정으로 실제로 답하는지 글자 질문 한 번으로 확인한다."""
    import time

    from . import ai_model
    from . import legacy_bridge as lb
    leg = lb.Legacy(a.engine_root, a.cache, allow_api=True)
    print(f"AI 모델: {leg.ai_model or '알 수 없음'} (위치 {ai_model.load()['location']})")
    t = time.time()
    try:
        text = leg.md_ask("'확인'이라고만 답하세요.")
    except Exception as e:
        print(f"실패: {lb.short_error(e)}")
        print("404면 이 프로젝트에서 쓸 수 없는 모델이거나 이름이 다름, 403이면 권한 문제입니다.")
        print("rules/ai_model.json의 model을 비우면 기존 엔진 모델로 돌아갑니다.")
        raise SystemExit(1)
    print(f"답: {str(text).strip()[:40]} ({time.time() - t:.1f}초) → 사용 가능")


def _lookups(a):
    """코드가 하는 바깥 조회가 이 컴퓨터에서 실제로 되는지 확인한다 (AI를 부르지 않는다). 값은 찍지 않고 되는지만 알린다."""
    from . import chem_lookup as cl
    from . import legacy_bridge as lb
    n = len(cl.load())
    hit = cl.lookup("91-20-3")
    print(f"1. 화학물질 목록: {n}개" + (" → 사용 가능 (나프탈렌 기준 " + ", ".join(f"{k} {p:g}% {op}" for k, p, op in hit["limits"]) + ")" if n and hit else " → 읽지 못함 (rules/chem_substances.json)"))
    from . import ocr_read as _ocr
    from . import gate as _gate
    _eng, _why = _ocr.local()
    print("3. 컴퓨터 OCR: " + (f"사용 가능 ({_eng.name})" if _eng else f"쓰지 못함 ({_why}) → 글자 읽기 비교가 비어 나옵니다. 맥은 pyobjc-framework-Vision, 윈도우는 winrt 패키지와 한국어 언어팩이 필요합니다 (깔기 전에 사람에게 묻기)"))
    _g = _gate.load()
    print(f"4. 문지기 설정: {_g.get('mode')} (문턱 {_g.get('d2_cut')}) · 글자 읽기 비교: {(_g.get('ocr') or {}).get('mode')} (클라우드 비교 {(_g.get('ocr') or {}).get('cloud_items')}건까지)")
    leg = lb.Legacy(a.engine_root, a.cache, allow_api=True)
    import importlib
    import time as _time
    _t0 = _time.time()
    st, got = leg.kfi_state("0-0")
    print(f"   (조회에 걸린 시간 {_time.time() - _t0:.1f}초)")
    if st == "error":
        for line in lb.kfi_diagnose(lambda: importlib.import_module("engine.analyze.kfi_checker")):
            print("   - " + line)
    print("2. 형식승인 조회 사이트: " + {"none": "응답함 (없는 번호로 물어 '결과 없음'을 받음)", "found": "응답함",
                                       "error": f"닿지 못함 ({got}) → 소화기 상품은 '조회 실패'로 보류됩니다. 회사망·방화벽·조회 모듈을 확인하세요"}[st])
    for no in a.approval or []:
        st, got = leg.kfi_state(no)
        if st == "found":
            keys = sorted({k for r in got for k in r})
            print(f"   번호 {no}: 조회됨 {len(got)}건 (돌아온 칸: {', '.join(keys)})" + ("" if {"업체명"} <= set(keys) and ({"형식", "종별"} & set(keys)) else " → 업체명·형식 칸이 없어 라벨과 견줄 수 없음"))
        else:
            print(f"   번호 {no}: " + ("조회 결과 없음 (번호 모양이 사이트와 다를 수 있음: 띄어쓰기·줄표를 바꿔 다시 넣어 보세요)" if st == "none" else f"조회 실패 ({got})"))
    if not a.approval:
        print("   실제 소화기 라벨의 형식승인번호로도 확인하려면: --approval 번호")


def _forest_test(a):
    """시험 문제(tests/forest_cases.json: 지금까지 정한 기준의 사례)를 실제 판정 AI에 물어 기준대로 답하는지 본다.
    상품 자료 대신 사례 설명 글을 넣는다. 확신 재기·다시 보기·찾기는 부르지 않는다 (판정 호출만)."""
    import time

    from . import forest as fr
    from . import legacy_bridge as lb
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "tests", "forest_cases.json"), encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    cases = [c for c in cases if not a.type or c["type"] in a.type][: a.limit or None]
    leg = lb.Legacy(a.engine_root, a.cache, allow_api=True)
    if not leg.forest_cfg:
        sys.exit("신규 방식이 꺼져 있습니다 (rules/forest.json 의 on)")
    if a.model:
        leg.forest_cfg["stages"]["judge"]["model"] = a.model
    print(f"판정 모델: {leg._forest_model('judge')[0]}")
    print(f"시험 문제 {len(cases)}개를 판정 AI에 묻습니다 (문제마다 한 번 호출, 같은 문제는 저장된 답을 씁니다)")
    rows, by = [], {}
    for c in cases:
        prod = {"id": f"case-{c['id']}", "text": {"name": c["materials"].split("/")[0].replace("상품명:", "").strip()[:60]}, "legacy": {},
                "image_view": {"rows": [], "texts": [{"label": "상세 글", "text": c["materials"]}]}, "doc_view": []}
        res = fr.run(prod, leg.forest_cfg, leg.forest_crit, lambda p: leg.forest_gen("judge", p), None, None, None, leg.book, lb.load_dgtg(), today=time.strftime("%Y-%m-%d"))
        t = next((x for x in res.get("types") or [] if x.get("type") == c["type"]), {})
        walked = ((res.get("steps") or {}).get("types") or {}).get(c["type"], {}).get("verdict")
        ok, ok2 = t.get("verdict") == c["verdict"], walked == c["verdict"]
        s = by.setdefault(c["type"], [0, 0, 0])
        s[0] += 1
        s[1] += ok
        s[2] += ok2
        rows.append((c, t.get("verdict"), walked, res.get("error")))
        if not (ok and ok2):
            print(f"  어긋남 {c['id']:>3} [{c['type']}] {c['what'][:44]} → 기대 {c['verdict']}, AI 판정 {t.get('verdict')}, 단계표로 걸은 판정 {walked}" + (f" ({res['error']})" if res.get("error") else ""))
    print("유형별 (문제 수 / AI 판정이 기대와 같음 / 단계표로 걸은 판정이 기대와 같음):")
    for k, (n, x, y) in sorted(by.items()):
        print(f"  {k:<4} {n:>3} / {x:>3} / {y:>3}")
    n = len(rows)
    print(f"모두 {n}개: AI 판정 일치 {sum(1 for c, v, w, e in rows if v == c['verdict'])}, 단계표 일치 {sum(1 for c, v, w, e in rows if w == c['verdict'])}")
    print("이번에 새로 부른 AI 비용: " + leg.book.fmt(leg.book.total()))


def _legacy(a):
    from collections import Counter

    from . import legacy_bridge as lb
    with open(a.facts, encoding="utf-8") as f:
        spec = json.load(f)
    rows = lb.load_rows(a.input)
    if a.limit:
        rows = rows[:a.limit]
    print(f"입력 {len(rows)}건. 기존 엔진 불러오는 중...")
    leg = lb.Legacy(a.engine_root, a.cache, allow_api=not a.no_api, vision_plus=not a.vision_classic)
    print(f"  AI 모델: {leg.ai_model or '알 수 없음'}")
    print(f"  외부 호출 감시: {', '.join(leg.watched) or '없음 (패키지 없음)'}")
    if not a.no_api:
        auth = leg.auth_status()
        if auth is None:
            print("  클라우드 인증: 확인할 수 없음 (기존 엔진의 확인 함수를 못 불러옴)")
        elif not auth.get("valid"):
            print("\n클라우드 인증이 만료됐거나 없습니다. 이대로 돌리면 상품 데이터를 못 가져와 전부 HOLD가 됩니다.")
            print("기존 검수 도구 화면에서 재인증한 뒤 다시 실행하세요. (그래도 돌리려면 --force)")
            if not a.force:
                raise SystemExit(2)
        else:
            print(f"  클라우드 인증: 유효 ({auth.get('remaining_min', '?')}분 남음)")
        print("이미지 분석과 서류 파싱 준비 중 (병렬)...")
        leg.prewarm(rows, a.workers, lambda i, n: print(f"  준비 {i}/{n}"), image_workers=a.image_workers)
        print("제품별 판정 자료 만드는 중...")
    import time
    t_products = time.time()
    fail_c, n = Counter(), 0
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        for i, row in enumerate(rows, 1):
            p = leg.product(row, spec)
            if not p["id"]:
                continue
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
            n += 1
            fail_c.update(p["failed_sources"].keys())
            if i % 20 == 0:
                print(f"  {i}/{len(rows)}")
    print(f"\n{n}건 → {a.out}")
    print("못 구한 출처 (제품 수): " + (", ".join(f"{k} {v}" for k, v in fail_c.most_common()) or "없음"))
    t = dict(leg.timing, **{"제품별 처리": time.time() - t_products})
    if "자료 조회" in t:
        print(f"소요 시간: 자료 조회 {t['자료 조회']:.0f}초 | 이미지·서류 준비 {t['이미지·서류 준비']:.0f}초 | 제품별 처리 {t['제품별 처리']:.0f}초")
        print(f"  이미지: 신규 {t['이미지 신규']}장, 캐시 {t['이미지 캐시']}장, 재시도 {t['이미지 재시도']}회, 끝내 실패 {t['이미지 실패']}장"
              f" (동시 {a.image_workers}장)")
        print(f"  차례로 했다면: 이미지 {t['이미지 작업 합계']:.0f}초, 서류 {t['서류 작업 합계']:.0f}초")
    if getattr(leg, "vplus", None):
        st = leg.vplus.stats
        print(f"이미지 분석 보강: 긴 이미지 잘라 읽음 {st['잘라읽음']}장, 같은 파일 재사용 {st['재사용']}장, 다시 시도 {st['다시시도']}회, "
              f"비슷한 이미지와 답이 다름 {st['엇갈림']}건" + (" → imgcheck 화면에서 먼저 확인" if st["엇갈림"] else ""))
        print(f"  형식 바꿔 보냄(GIF 등) {st['형식변환']}장, 끝내 못 읽은 이미지 {st['실패']}장"
              + (" → 원인은 <캐시>/image_fp/fail.jsonl" if st["실패"] else ""))
    cost = leg.cost_summary()
    if cost:
        print("AI 호출 비용 (기존 엔진이 기록한 토큰 기준 어림값, 이번 실행분): " + json.dumps(cost, ensure_ascii=False)[:300])
    base = os.path.dirname(os.path.abspath(a.out))
    fc = leg.forest_cost()   # 신규 방식(숲 보기)까지 합친 비용 (수정 180). 결과표의 '요약'이 이 파일을 읽는다
    if fc:
        with open(os.path.join(base, "forest_cost.json"), "w", encoding="utf-8") as f:
            json.dump(fc, f, ensure_ascii=False)
        t = fc["text"]
        print(f"AI 비용 (신규 방식 포함): 이번 실행 {t['run']}" + (f", 건당 {t['per_item']}" if fc.get("per_item") is not None else "")
              + f" | 누적: 오늘 {t['today']}, 이번 달 {t['month']}, 전체 {t['all']}")
        for row in fc["rows"]:
            print(f"  {row[0]}: {row[1]} {row[2]}번 {row[3]}")
    w = lb.write_workers(rows, os.path.join(base, "workers.csv"))
    if w:
        with open(os.path.join(base, "alias.json"), "w", encoding="utf-8") as f:
            json.dump(lb.WORKER_ALIAS, f, ensure_ascii=False, indent=1)
        print(f"작업자 정답 {w}건 → {base}/workers.csv (대조용 alias.json 함께 생성)")


def _guide_sources(paths):
    """가이드 파일·폴더 → [(이름, 글)]. 글자 파일(.md, .txt)은 그대로, PDF는 pypdf가 있으면 쪽마다 글자를 뽑는다."""
    files = []
    for p in paths:
        if os.path.isdir(p):
            files += [os.path.join(p, n) for n in sorted(os.listdir(p))]
        else:
            files.append(p)
    out = []
    for p in files:
        name, ext = os.path.splitext(os.path.basename(p))
        if ext.lower() in (".md", ".txt"):
            with open(p, encoding="utf-8-sig") as f:
                out.append((name, f.read()))
        elif ext.lower() == ".pdf":
            try:
                import pypdf
            except ImportError:
                sys.exit(f"{p}: PDF에서 글자를 뽑으려면 pypdf가 필요합니다. 아니면 가이드를 글자 파일(.md, .txt)로 바꿔서 주세요.")
            pages = [(pg.extract_text() or "").strip() for pg in pypdf.PdfReader(p).pages]
            if sum(len(t) for t in pages) < 200 * max(1, len(pages)) / 4:
                print(f"경고: {p} 에서 뽑힌 글자가 적습니다 (그림으로 된 PDF일 수 있음). 글자 파일로 바꿔서 주는 편이 낫습니다.")
            out.append((name, "\f".join(pages)))
    return out


def _share(a):
    from . import applied, share
    try:
        sig = applied.code_state()["sig"]
    except Exception:
        sig = ""
    print("\n".join(share.summary(a.xlsx, a.before or None, sig)))


def _forest_build(a):
    from . import legacy_bridge as lb
    from . import warehouse as wh
    src = _guide_sources(a.guide)
    if not src:
        sys.exit("가이드 글이 없습니다 (.md, .txt, .pdf 파일이나 그 폴더를 주세요)")
    leg = lb.Legacy(a.engine_root, a.cache, allow_api=True)
    if not leg.forest_cfg:
        sys.exit("신규 방식이 꺼져 있습니다 (rules/forest.json 의 on)")
    used = []

    def embed(text):
        vec, tok, approx, fresh = leg.forest_embed(text)
        if fresh:
            used.append(leg.book.add("find", leg._forest_model("find")[0], tok, 0, approx))
        return vec
    fresh, n = wh.build(src, embed, leg.forest_wh)
    c = wh.counts(leg.forest_wh)
    print(f"창고 → {leg.forest_wh}: 가이드 {c['guide']}칸 (새로 임베딩 {fresh}칸), 지난 사례 {c['case']}건")
    print(f"임베딩 비용: {leg.book.fmt(sum(x for x in used if x is not None))}" + (" (단가 모르는 호출 있음)" if any(x is None for x in used) else ""))


def _forest_learn(a):
    from . import forest as fr
    from . import legacy_bridge as lb
    from . import report as rp
    from . import warehouse as wh
    products, workers = rp.load_jsonl(a.products), rp._workers(rp.load_workers(a.workers))
    cases = []
    for pid, w in workers.items():
        p = products.get(pid)
        if p and w.get("verdict") and not (w.get("내 판단") or w.get("mine")):
            cases.append({"id": pid, "text": fr.case_text(p, (p.get("legacy") or {}).get("forest")), "verdict": str(w["verdict"]).upper(), "reason": w.get("reason", "")})
    if not cases:
        sys.exit("쌓을 사례가 없습니다 (작업자 판정이 붙은 상품이 없음)")
    leg = lb.Legacy(a.engine_root, a.cache, allow_api=True)
    if not leg.forest_cfg:
        sys.exit("신규 방식이 꺼져 있습니다 (rules/forest.json 의 on)")

    def embed(text):
        vec, tok, approx, fresh = leg.forest_embed(text)
        if fresh:
            leg.book.add("find", leg._forest_model("find")[0], tok, 0, approx)
        return vec
    fresh = wh.add_cases(cases, embed, leg.forest_wh)
    c = wh.counts(leg.forest_wh)
    print(f"지난 사례 {len(cases)}건 중 새로 쌓은 것 {fresh}건 → 창고: 가이드 {c['guide']}칸, 지난 사례 {c['case']}건")
    print("같은 상품을 다시 판정할 때는 그 상품 자신의 사례는 참고하지 않습니다 (답을 보고 채점하지 않게).")


def main(argv=None):
    p = argparse.ArgumentParser(prog="onboard_check", description="누락 없는 온보딩 판정 엔진")
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="규칙 파일 검사")
    v.add_argument("rules")
    v.set_defaults(fn=_validate)
    r = sub.add_parser("run", help="제품 JSONL 판정")
    r.add_argument("rules")
    r.add_argument("products")
    r.add_argument("-o", "--out", default="results.jsonl")
    r.set_defaults(fn=_run)
    c = sub.add_parser("compare", help="작업자 결과와 대조")
    c.add_argument("results")
    c.add_argument("workers")
    c.add_argument("--alias")
    c.add_argument("-o", "--out")
    c.set_defaults(fn=_compare)
    c = sub.add_parser("report", help="제품별 결과표(판정 이유 포함)를 CSV·엑셀로")
    c.add_argument("results")
    c.add_argument("--products", default="local/products.jsonl")
    c.add_argument("--workers", default="local/workers.csv")
    c.add_argument("-o", "--out", default="local/검수결과")
    c.add_argument("--base", default="local/golden.json", help="지난 결과(기준) 파일. 없으면 이번 결과로 만든다. 빈 값이면 비교 안 함")
    c.add_argument("--save-base", action="store_true", help="비교한 뒤 이번 결과를 새 기준으로 저장")
    c.set_defaults(fn=_report)
    c = sub.add_parser("golden", help="지난 결과(기준)와 비교해 일치율 변화와 바뀐 상품을 보여준다")
    c.add_argument("results")
    c.add_argument("--products", default="local/products.jsonl")
    c.add_argument("--workers", default="local/workers.csv")
    c.add_argument("--base", default="local/golden.json", help="기준 파일. 없으면 지금 결과로 만든다")
    c.add_argument("--save", action="store_true", help="비교한 뒤 지금 결과를 새 기준으로 저장")
    c.add_argument("-o", "--out", default="local/golden_diff.csv")
    c.set_defaults(fn=_golden)
    c = sub.add_parser("score", help="확인된 정답(local/정답.csv)으로 엔진을 채점하고, 지난번보다 오르내렸는지 보여준다")
    c.add_argument("results", nargs="?", help="엔진 결과 (예: local/results.jsonl)")
    c.add_argument("--truth", default="local/정답.csv", help="확인된 정답 파일")
    c.add_argument("--init", action="store_true", help="작업자 판정으로 정답 파일 틀을 만든다 (이미 있으면 새 상품만 덧붙임)")
    c.add_argument("--workers", default="local/workers.csv")
    c.add_argument("--products", default="local/products.jsonl")
    c.add_argument("--label", default="", help="기록에 남길 표시 (예: '수정 88')")
    c.add_argument("--history", default="local/점수기록.csv")
    c.add_argument("--no-record", action="store_true", help="점수 기록에 남기지 않음 (시험 삼아 볼 때)")
    c.add_argument("-o", "--out", default="local/점수_틀린상품.csv")
    c.set_defaults(fn=_score)
    c = sub.add_parser("words", help="단어 목록 파일(rules/word_lists.json)을 검사하고 목록별 개수를 보여준다")
    c.set_defaults(fn=_words)
    c = sub.add_parser("chem", help="화학물질 목록 엑셀을 CAS 번호 조회용 파일(rules/chem_substances.json)로 바꾼다")
    c.add_argument("xlsx")
    c.add_argument("-o", "--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules", "chem_substances.json"))
    c.set_defaults(fn=_chem)
    k = sub.add_parser("convert", help="사이퍼 트리를 규칙 JSON으로 변환하고 구멍을 찾는다")
    k.add_argument("cypher")
    k.add_argument("-o", "--out", default="local/rules.json")
    k.add_argument("--patch", help="끊긴 노드나 그 외 경로를 보완하는 JSON")
    k.add_argument("--version", default="")
    k.set_defaults(fn=_convert)
    s = sub.add_parser("schema", help="데이터 파일의 구조만 출력 (값은 출력 안 함)")
    s.add_argument("targets", nargs="+")
    s.add_argument("--values", help="값 종류까지 볼 키 이름 (쉼표로 구분)")
    s.add_argument("--sample", type=int, default=5)
    s.set_defaults(fn=_schema)
    g = sub.add_parser("page", help="공개 상품 페이지에서 읽은 자료(JSON) 한 건을 판정한다")
    g.add_argument("page", help="페이지 자료 JSON (형식은 page_input.py 참고)")
    g.add_argument("--rules", default="local/rules.json")
    g.add_argument("-o", "--out", help="입력과 결과 전체를 저장할 JSON")
    g.set_defaults(fn=_page)
    g = sub.add_parser("why", help="제품 한 건이 왜 그 판정인지 보여준다")
    g.add_argument("id")
    g.add_argument("--products", default="local/products.jsonl")
    g.add_argument("--results", default="local/results.jsonl")
    g.set_defaults(fn=_why)
    g = sub.add_parser("web", help="공개 페이지 자료를 입력하고 결과를 보는 화면을 연다")
    g.add_argument("--rules", default="local/rules.json")
    g.add_argument("--port", type=int, default=8765)
    g.add_argument("--no-browser", action="store_true")
    g.set_defaults(fn=lambda a: __import__("onboard_check.web", fromlist=["serve"]).serve(a.rules, a.port, not a.no_browser))
    g = sub.add_parser("server", help="기존 검수 도구 화면(5050)에 새 엔진 판정과 검수 화면을 붙여 띄운다")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더")
    g.add_argument("--rules", default="local/rules.json")
    g.add_argument("--facts", default="local/rules.facts.json")
    g.add_argument("--cache", default="local", help="상품 이해 결과를 저장할 폴더")
    g.add_argument("--port", type=int, default=5050)
    g.add_argument("--host", default="127.0.0.1", help="다른 컴퓨터에서도 열려면 0.0.0.0")
    g.add_argument("--no-api", action="store_true", help="외부 호출 없이 캐시만 사용")
    g.set_defaults(fn=lambda a: __import__("onboard_check.server", fromlist=["serve"]).serve(
        a.engine_root, a.rules, a.facts, a.cache, a.port, a.host, not a.no_api))

    g = sub.add_parser("legacy", help="기존 엔진을 불러 새 엔진 입력(products.jsonl)을 만든다")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더")
    g.add_argument("input", help="엑셀(.xlsx, VIID 열과 작업결과 열), 테스트셋(.json), VIID 목록(.txt)")
    g.add_argument("--facts", default="local/rules.facts.json")
    g.add_argument("-o", "--out", default="local/products.jsonl")
    g.add_argument("--cache", default="local", help="상품 이해 결과를 저장할 폴더")
    g.add_argument("--no-api", action="store_true", help="외부 호출 없이 캐시만 사용 (없는 값은 HOLD)")
    g.add_argument("--limit", type=int, default=0, help="앞에서 N건만")
    g.add_argument("--workers", type=int, default=10, help="자료 조회·서류 준비를 동시에 몇 건씩")
    g.add_argument("--image-workers", type=int, default=16, help="이미지를 동시에 몇 장씩 읽을지. 한도 초과로 재시도가 많으면 줄인다")
    g.add_argument("--force", action="store_true", help="클라우드 인증이 없어도 진행")
    g.add_argument("--vision-classic", action="store_true",
                   help="이미지 분석 보강(온도 0·JSON 답, 다시 시도, 긴 이미지 잘라 읽기, 비슷한 이미지 비교)을 끄고 기존 엔진 그대로")
    g.set_defaults(fn=_legacy)

    g = sub.add_parser("share", help="결과 엑셀을 상품명·업체명 없이 숫자와 유형만 한 화면으로 요약한다 (화면을 찍어 공유할 때)")
    g.add_argument("xlsx", help="신규 방식을 같이 돌린 결과 엑셀")
    g.add_argument("--before", default="", help="지난 결과 엑셀. 주면 불일치→일치, 일치→불일치 건수도 낸다")
    g.set_defaults(fn=_share)

    g = sub.add_parser("manifest", help="지금 코드의 지문을 code_manifest.json에 남긴다 (올리기 전에)")
    g.set_defaults(fn=lambda a: print("코드 지문 " + __import__("onboard_check.applied", fromlist=["x"]).write_manifest()["sig"] + " → code_manifest.json"))

    g = sub.add_parser("forest-build", help="신규 방식의 창고를 만든다: 업무 가이드 글을 구절로 나눠 임베딩 (가이드가 있는 컴퓨터에서 한 번)")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더")
    g.add_argument("guide", nargs="+", help="가이드 글 파일(.md, .txt, .pdf)이나 그 폴더")
    g.add_argument("--cache", default="local")
    g.set_defaults(fn=_forest_build)

    g = sub.add_parser("forest-learn", help="작업자 판정이 붙은 상품을 신규 방식의 '지난 사례'로 창고에 쌓는다")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더")
    g.add_argument("--products", default="local/products.jsonl")
    g.add_argument("--workers", default="local/workers.csv")
    g.add_argument("--cache", default="local")
    g.set_defaults(fn=_forest_learn)

    g = sub.add_parser("lookups", help="코드가 하는 바깥 조회(화학물질 목록, 소화기 형식승인 사이트)가 이 컴퓨터에서 되는지 확인한다 (AI를 부르지 않음)")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더")
    g.add_argument("--approval", action="append", help="실제 소화기 라벨의 형식승인번호 (여러 번 줄 수 있음)")
    g.add_argument("--cache", default="local")
    g.set_defaults(fn=_lookups)

    g = sub.add_parser("forest-test", help="시험 문제(지금까지 정한 기준의 사례)를 실제 판정 AI에 물어 기준대로 답하는지 본다 (문제마다 AI 한 번)")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더")
    g.add_argument("--limit", type=int, default=0, help="앞에서부터 몇 문제만")
    g.add_argument("--type", action="append", help="이 검수유형만 (DG, CF, ML, MD, HPG, SC, TG, ALL)")
    g.add_argument("--model", default="", help="판정 모델을 바꿔서 시험 (예: gemini-2.5-flash). 두 모델의 결과를 견줄 때")
    g.add_argument("--cache", default="local")
    g.set_defaults(fn=_forest_test)

    g = sub.add_parser("aicheck", help="rules/ai_model.json의 AI 모델이 실제로 답하는지 확인한다 (글자 질문 1번)")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더")
    g.add_argument("--cache", default="local")
    g.set_defaults(fn=_aicheck)

    g = sub.add_parser("imgcheck", help="실제 이미지 옆에 AI 판독 답을 나란히 보여주고 틀린 것을 표시하는 화면을 만든다 (AI 호출 없음)")
    g.add_argument("engine_root", help="engine/ 폴더가 들어 있는 상위 폴더 (이미지 분석 캐시 위치와 이미지 주소를 설정에서 읽음)")
    g.add_argument("--results", default="local/results.jsonl", help="이 결과에 있는 상품만. 파일이 없으면 캐시 전체")
    g.add_argument("--products", default="local/products.jsonl", help="상품명 표시용")
    g.add_argument("--cache", default="local", help="이 도구의 캐시 폴더 (추가 질문 답)")
    g.add_argument("--only", default="판정에_쓰인것", choices=["판정에_쓰인것", "전체"])
    g.add_argument("--limit", type=int, default=300, help="이미지 최대 장수")
    g.add_argument("-o", "--out", default="local/이미지확인.html")
    g.set_defaults(fn=lambda a: __import__("onboard_check.imgcheck", fromlist=["main"]).main(a))
    a = p.parse_args(argv)
    try:
        a.fn(a)
    except RuleError as e:
        sys.exit(f"규칙 오류: {e}")


if __name__ == "__main__":
    main()
