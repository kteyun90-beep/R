"""검수 도구 화면(5050)에 새 엔진 판정과 검수 화면을 붙여 띄운다.

    python -m onboard_check server "<engine 폴더가 들어 있는 상위 폴더>"            → http://127.0.0.1:5050

기존 검수 도구 서버(engine/web.py, 회사 코드)는 고치지 않는다. 그 서버를 그대로 불러온 뒤
  1. 첫 화면(/)에 검수 화면 부품(explain_view.js)을 넣고
  2. 단건 최종 판정(/api/step/verdict) 응답에 새 엔진의 판정과 판정 이유(onboard)를 덧붙인다.
화면 부품이 응답의 onboard를 알아보고 '최종 판정' 옆에 탭이 있는 검수 화면을 그린다.
이 파일에는 회사 코드가 없으므로 저장소에 두어도 된다. 랩탑의 서버 파일이 사라져도 이것으로 다시 띄울 수 있다.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import traceback

from . import explain
from . import legacy_bridge as lb
from .engine import CoverageError, Engine

VERDICT_PATH = "/api/step/verdict"


def _script_tag(js: str) -> str:
    # 자바스크립트 안의 '</'가 HTML의 </script>로 읽히지 않게
    return "<script data-onboard-view>\n" + js.replace("</", "<\\/") + "\n</script>"


def inject(page: str, js: str) -> str:
    """첫 화면 HTML에 검수 화면 부품을 넣는다 (</body> 바로 앞, 없으면 맨 끝). 이미 들어 있으면 그대로."""
    if "data-onboard-view" in page:
        return page
    tag = _script_tag(js)
    i = page.rfind("</body>")
    return page[:i] + tag + "\n" + page[i:] if i >= 0 else page + tag


class Judge:
    """새 엔진으로 상품 하나를 판정한다 (기존 엔진 자료·캐시를 그대로 쓴다). 한 번에 한 건씩."""

    def __init__(self, engine_root, rules_path, facts_path, cache_dir, allow_api=True):
        self.leg = lb.Legacy(engine_root, cache_dir, allow_api=allow_api)
        self.eng = Engine.from_file(rules_path)
        with open(facts_path, encoding="utf-8") as f:
            self.spec = json.load(f)
        self.lock = threading.Lock()

    def __call__(self, viid: str) -> dict:
        with self.lock:
            product = self.leg.product({"viid": viid}, self.spec)
            res = self.eng.run(product)
            if self.eng.stale:
                res["rules_warning"] = "판정 규칙이 오래됨: " + ", ".join(self.eng.stale) + " (convert로 local/rules.json을 다시 만들 것)"
            explain.attach(res, product)
            return res


def attach_to(app, judge, js: str, lock=None):
    """기존 Flask 앱의 첫 화면과 단건 최종 판정에 새 엔진을 붙인다. 원래 처리는 그대로 하고 결과만 덧붙인다."""
    from flask import jsonify, request

    lock = lock or threading.Lock()
    endpoints = {r.rule: r.endpoint for r in app.url_map.iter_rules()}

    if "/" in endpoints:
        index = app.view_functions[endpoints["/"]]

        def index_with_view(*a, **k):
            rv = index(*a, **k)
            return inject(rv, js) if isinstance(rv, str) else rv
        app.view_functions[endpoints["/"]] = index_with_view

    if VERDICT_PATH in endpoints:
        verdict = app.view_functions[endpoints[VERDICT_PATH]]

        def verdict_with_onboard(*a, **k):
            # 기존 엔진과 새 엔진이 같은 상품 이해 캐시를 쓰므로 단건 판정은 한 번에 한 건씩
            with lock:
                resp = app.make_response(verdict(*a, **k))
                data = resp.get_json(silent=True)
                viid = str((request.get_json(silent=True) or {}).get("viid") or "").strip()
                if not isinstance(data, dict) or not viid:
                    return resp
                try:
                    data["onboard"] = judge(viid)
                except CoverageError as e:
                    data["onboard_error"] = f"새 엔진 규칙 검사 실패: {e}"
                except Exception as e:  # 새 엔진이 실패해도 기존 화면은 그대로 보이게
                    traceback.print_exc()
                    data["onboard_error"] = f"새 엔진 판정 실패: {type(e).__name__}: {e}"
                out = jsonify(data)
                out.status_code = resp.status_code
                return out
        app.view_functions[endpoints[VERDICT_PATH]] = verdict_with_onboard
    return app


def serve(engine_root, rules_path="local/rules.json", facts_path="local/rules.facts.json", cache_dir="local",
          port=5050, host="127.0.0.1", allow_api=True):
    root = os.path.abspath(engine_root)
    if not os.path.isfile(os.path.join(root, "engine", "web.py")):
        raise SystemExit(f"{root} 안에 engine/web.py(기존 검수 도구 서버)가 없습니다. engine 폴더가 들어 있는 상위 폴더를 주세요.")
    for p in (rules_path, facts_path):
        if not os.path.isfile(p):
            raise SystemExit(f"{p} 가 없습니다. 온보딩 폴더에서 실행하고, convert로 규칙 파일을 먼저 만드세요.")
    print("기존 엔진과 새 엔진 불러오는 중...")
    judge = Judge(root, rules_path, facts_path, cache_dir, allow_api)   # 기존 엔진을 먼저 손본 뒤 화면 서버를 불러온다
    if root not in sys.path:
        sys.path.insert(0, root)
    import importlib
    web = importlib.import_module("engine.web")
    attach_to(web.app, judge, explain.view_js())
    print(f"검수 도구: http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}  (끄려면 Ctrl+C)")
    web.app.run(host=host, port=port, debug=False, threaded=True)
