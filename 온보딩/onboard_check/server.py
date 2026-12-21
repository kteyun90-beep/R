"""검수 도구 화면(5050)에 새 엔진 판정과 검수 화면을 붙여 띄운다.

    python -m onboard_check server "<engine 폴더가 들어 있는 상위 폴더>"            → http://127.0.0.1:5050

기존 검수 도구 서버(engine/web.py, 회사 코드)는 고치지 않는다. 그 서버를 그대로 불러온 뒤
  /                  새 검수 화면 (상품 번호를 넣으면 탭이 있는 검수 화면이 크게 나온다)
  /old               옛 화면 그대로 + 단건 최종 판정 옆에 검수 화면 카드
  /api/onboard/judge 새 엔진 판정 (화면이 부른다)
  /ob/doc            구비서류 원본 (검수 화면의 '구비서류' 탭이 부른다)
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

PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>온보딩 검수 도구</title>
<style>
body{margin:0;background:#e6eaef;font-family:Pretendard,"Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;color:#16202c;font-size:14px}
.top{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;padding:10px 16px;background:#16202c;color:#fff;position:sticky;top:0;z-index:20}
.top b{font-size:15px;margin-right:6px}
.top input{font:inherit;padding:7px 10px;border-radius:6px;border:0;width:220px}
.top button{font:inherit;cursor:pointer;border:0;border-radius:6px;padding:7px 15px;background:#1c5bb8;color:#fff;font-weight:700}
.top button:disabled{background:#4b5868;cursor:wait}
.top a{color:#b6c2cf;font-size:12.5px;margin-left:auto}
.top .st{color:#b6c2cf;font-size:12.5px}
main{padding:14px 16px 30px}
.pick{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px}
.pick button{font:inherit;cursor:pointer;border-radius:6px;padding:6px 12px;background:#fff;color:#16202c;border:1px solid #c9d1da;font-size:13px}
.pick button[aria-pressed=true]{background:#1c5bb8;color:#fff;border-color:#1c5bb8}
.msg{background:#fff;border:1px solid #c9d1da;border-radius:10px;padding:18px;color:#44505e}
.err{background:#fdecec;border-color:#f3b8b8;color:#9b1c1c;white-space:pre-wrap}
</style>
<div class="top"><b>온보딩 검수 도구</b>
<form id="f"><input id="v" placeholder="상품 번호 (VIID)" autocomplete="off"> <button id="go">판정</button></form>
<span class="st" id="st"></span><a href="/old">옛 화면</a></div>
<main><div class="pick"></div><div id="view"><div class="msg">상품 번호를 넣고 <b>판정</b>을 누르세요. 처음 보는 상품은 이미지·서류를 읽느라 1~2분 걸릴 수 있습니다.</div></div></main>
<script>window.OB_AUTO=false;
__VIEW_JS__
</script>
<script>
const $=s=>document.querySelector(s), R=[];
function show(i){[...$(".pick").children].forEach((b,n)=>b.setAttribute("aria-pressed",n===i));$("#view").innerHTML=obReason(R[i]);}
function add(r){R.push(r);const b=document.createElement("button");b.type="button";b.textContent=(OB_KO[r.final]||r.final)+" · "+((r.explain||{}).name||r.id);const i=R.length-1;b.onclick=()=>show(i);$(".pick").append(b);show(i);}
$("#f").onsubmit=async e=>{e.preventDefault();const v=$("#v").value.trim();if(!v)return;
  $("#go").disabled=true;$("#st").textContent=v+" 판정 중...";const t=Date.now();
  try{const r=await fetch("/api/onboard/judge",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({viid:v})});
    const d=await r.json();
    if(d.result&&d.result.explain){add(d.result);$("#st").textContent=v+" 완료 ("+Math.round((Date.now()-t)/1000)+"초)";}
    else{$("#view").innerHTML='<div class="msg err"></div>';$("#view .err").textContent="판정하지 못했습니다: "+(d.error||"결과에 판정 이유가 없음");$("#st").textContent="";}
  }catch(x){$("#view").innerHTML='<div class="msg err"></div>';$("#view .err").textContent="서버에 연결하지 못했습니다: "+x;$("#st").textContent="";}
  finally{$("#go").disabled=false;}
};
const q=new URLSearchParams(location.search).get("viid");if(q){$("#v").value=q;$("#f").requestSubmit();}
</script></html>"""


def page(js: str) -> str:
    """새 검수 화면 HTML (검수 화면 부품을 넣은 것)."""
    return PAGE.replace("__VIEW_JS__", js.replace("</", "<\\/"))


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
        from . import applied as ap
        self.applied = ap.line(ap.ensure(rules_path, engine_root))   # 규칙 파일이 오래됐으면 다시 만든다 (수정 176)
        print(self.applied)
        self.eng = Engine.from_file(rules_path)
        self.eng.applied = self.applied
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

    from flask import Response

    lock = lock or threading.Lock()
    endpoints = {r.rule: r.endpoint for r in app.url_map.iter_rules()}
    new_page = page(js)

    if "/" in endpoints:
        index = app.view_functions[endpoints["/"]]

        def index_with_view(*a, **k):
            rv = index(*a, **k)
            return inject(rv, js) if isinstance(rv, str) else rv
        # 첫 화면은 새 검수 화면, 옛 화면은 /old
        app.view_functions[endpoints["/"]] = lambda *a, **k: new_page
        if "/old" not in endpoints:
            app.add_url_rule("/old", "onboard_old", index_with_view)
    elif "/" not in endpoints:
        app.add_url_rule("/", "onboard_page", lambda: new_page)

    if "/api/onboard/judge" not in endpoints:
        def onboard_judge():
            viid = str((request.get_json(silent=True) or {}).get("viid") or "").strip()
            if not viid:
                return jsonify({"error": "상품 번호가 비어 있음"}), 400
            with lock:
                try:
                    return jsonify({"result": judge(viid)})
                except CoverageError as e:
                    return jsonify({"error": f"새 엔진 규칙 검사 실패: {e}"})
                except Exception as e:
                    traceback.print_exc()
                    return jsonify({"error": f"새 엔진 판정 실패: {type(e).__name__}: {e}"})
        app.add_url_rule("/api/onboard/judge", "onboard_judge", onboard_judge, methods=["POST"])

    if "/ob/doc" not in endpoints:
        def onboard_doc():
            leg = getattr(judge, "leg", None)
            try:
                data, mime, name = leg.doc_file(request.args.get("viid", ""), int(request.args.get("no", "0")))
            except Exception as e:
                return Response(f"서류를 열지 못함: {e}", status=404, mimetype="text/plain; charset=utf-8")
            from urllib.parse import quote
            return Response(data, mimetype=mime, headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}"})
        app.add_url_rule("/ob/doc", "onboard_doc", onboard_doc)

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
    print(f"검수 도구 (새 화면): http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}   옛 화면: /old   (끄려면 Ctrl+C)")
    web.app.run(host=host, port=port, debug=False, threaded=True)
