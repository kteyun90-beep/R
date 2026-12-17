"""이미지 판독 확인 화면: 실제 이미지 옆에 AI가 읽은 답을 나란히 보여주고, 틀린 것을 표시해 모은다.

AI를 새로 부르지 않는다. 기존 엔진의 이미지 분석 캐시와 이 도구의 추가 질문 캐시만 읽는다.
이미지 주소의 앞부분(서버 주소)은 실행할 때 기존 엔진 설정(engine/config.py)에서 읽는다.

사용:
    python3 -m onboard_check imgcheck <engine_root>
        [--results local/results.jsonl] [--products local/products.jsonl]
        [--cache local] [--only 판정에_쓰인것|전체] [--limit 300] [-o local/이미지확인.html]

화면에서 항목마다 '맞음/틀림'을 누르고, 틀리면 정답을 적는다. 표시는 브라우저에 저장되고,
'내보내기'로 image_check.json 을 받아 두면 다음에 '불러오기'로 이어서 볼 수 있다.
이 파일이 나중에 이미지 정답 세트가 된다. 회사 이미지 정보이므로 local/ 에만 둔다.
"""
import hashlib
import html
import importlib
import json
import os
import sys

# 이미지 답 항목 → (화면 이름, 판정에 쓰이는 값인지 보는 함수)
FIELDS = [
    ("ghs", "그림문자 있음", lambda x: x is True),
    ("ghs_types", "그림문자 종류", lambda x: bool(x)),
    ("storage", "보관방법", lambda x: bool(str(x or "").strip())),
    ("medical_mark", "의료기기 표시", lambda x: x is True or (isinstance(x, str) and x.strip().lower() not in ("", "false", "none"))),
    ("md_label", "의료기기 라벨 종류", lambda x: str(x or "") in ("real", "design", "text")),
    ("not_medical_quote", "의료기기 아님 소명", lambda x: bool(str(x or "").strip())),
    ("medical_claims", "효능 문구", lambda x: bool(x)),
    ("aerosol_can", "에어로졸 캔", lambda x: x is True),
    ("aerosol", "에어로졸 캔", lambda x: x is True),
    ("is_aerosol", "에어로졸 캔", lambda x: x is True),
    ("spray_device", "분사 장치", lambda x: str(x or "") not in ("", "none", "unclear")),
    ("container_body", "용기 몸통", lambda x: str(x or "") in ("metal", "clear", "plastic")),
    ("gas_text", "가스 표기", lambda x: bool(x)),
    ("lighter_type", "라이터 종류", lambda x: str(x or "") not in ("", "none")),
    ("kc_mark", "KC 표시", lambda x: bool(x)),
]
NAMES = {k: n for k, n, _ in FIELDS}
EXTRA = {"ghs": "ghs_types", "mdlabel": "md_label", "spray": "spray_device", "body": "container_body"}


def parse_answer(rec):
    r = rec.get("result", "") if isinstance(rec, dict) else ""
    if isinstance(r, dict):
        return r
    if not isinstance(r, str):
        return None
    try:
        out = json.loads(r.strip().strip("`").removeprefix("json").strip())
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def load_extra(extra_dir, h, ans):
    """이 도구가 예전 이미지에 따로 물어 둔 답(그림문자 종류, 의료기기 라벨, 분사 장치)을 합친다."""
    for kind, key in EXTRA.items():
        if key in ans:
            continue
        try:
            with open(os.path.join(extra_dir, f"{h}_{kind}.json"), encoding="utf-8") as f:
                v = json.load(f)
            if isinstance(v, dict) and key in v:
                ans[key] = v[key]
        except (OSError, ValueError):
            pass
    return ans


def decisive(ans):
    """판정에 쓰였을 수 있는 답 항목 이름들."""
    return [k for k, _, f in FIELDS if k in ans and f(ans.get(k))]


def collect(vision_dir, extra_dir, results=None, products=None, only_decisive=True, limit=300, mismatch=None):
    """상품별 이미지 목록. results/products 는 {viid: dict}."""
    by = {}
    for fn in sorted(os.listdir(vision_dir)) if os.path.isdir(vision_dir) else []:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(vision_dir, fn), encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        viid = str(rec.get("viid") or "")
        if results and viid not in results:
            continue
        cdn = str(rec.get("cdn_path") or rec.get("cdn") or "")
        h = rec.get("hash") or hashlib.md5(cdn.encode()).hexdigest()
        ans = parse_answer(rec)
        item = {"hash": h, "cdn": cdn, "viid": viid}
        if ans is None:
            item.update(error="AI 답을 읽지 못함", fields={}, texts="", key=[])
        else:
            ans = load_extra(extra_dir, h, dict(ans))
            texts = ans.get("texts") or []
            texts = texts if isinstance(texts, list) else [texts]
            fields = {k: v for k, v in ans.items() if k != "texts"}
            item.update(fields=fields, texts=" / ".join(str(t) for t in texts), key=decisive(ans))
        # 비슷한 이미지인데 답이 달랐던 기록 (vision_plus). 있으면 항상 보여주고 맨 앞에
        item["mismatch"] = [{"other": m.get("other_hash") if m.get("me") == "hash" else m.get("hash"),
                             "other_viid": m.get("other_viid") if m.get("me") == "hash" else m.get("viid"),
                             "fields": m.get("fields") or {}} for m in (mismatch or {}).get(h, [])]
        if only_decisive and not item["key"] and not item.get("error") and not item["mismatch"]:
            continue
        by.setdefault(viid, []).append(item)
    out = []
    for viid, imgs in sorted(by.items(), key=lambda x: not any(i["mismatch"] for i in x[1])):
        r = (results or {}).get(viid) or {}
        p = (products or {}).get(viid) or {}
        checks = [f'{c.get("name") or c.get("check")}: {c.get("verdict")}' for c in r.get("checks") or []
                  if c.get("verdict") not in (None, "NA")]
        out.append({"viid": viid, "name": (p.get("text") or {}).get("name", ""), "final": r.get("final", ""),
                    "checks": checks, "images": imgs})
        if sum(len(x["images"]) for x in out) >= limit:
            break
    return out


def _jsonl(path):
    out = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("id") is not None:
                    out[str(d["id"]).strip()] = d
    return out


def render(groups, img_base, names=NAMES):
    data = json.dumps({"groups": groups, "base": img_base, "names": names}, ensure_ascii=False).replace("<", "\\u003c")
    n = sum(len(g["images"]) for g in groups)
    return PAGE.replace("__DATA__", data).replace("__COUNT__", f"상품 {len(groups)}개 · 이미지 {n}장")


def main(a):
    sys.path.insert(0, os.path.abspath(a.engine_root))
    cfg = importlib.import_module("engine.config")
    vision_dir = str(getattr(cfg, "VISION_CACHE"))
    base = str(getattr(cfg, "CDN_BASE", "") or "")
    results, products = _jsonl(a.results), _jsonl(a.products)
    from .vision_plus import load_mismatch
    groups = collect(vision_dir, os.path.join(a.cache, "image_extra"), results or None, products,
                     only_decisive=(a.only != "전체"), limit=a.limit, mismatch=load_mismatch(a.cache))
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(render(groups, base))
    print(f"이미지 확인 화면 → {a.out}  (상품 {len(groups)}개, 이미지 {sum(len(g['images']) for g in groups)}장)")


PAGE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>이미지 판독 확인</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{font-family:system-ui,-apple-system,"Malgun Gothic",sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
 header{position:sticky;top:0;background:#fff;border-bottom:1px solid #dde1e7;padding:10px 18px;z-index:5;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
 header h1{font-size:17px;margin:0 8px 0 0} header .sub{color:#5b6475;font-size:13px}
 button,select,label.btn{font:inherit;font-size:13px;padding:5px 10px;border:1px solid #c7ccd5;border-radius:6px;background:#fff;cursor:pointer}
 .stat{font-size:13px;color:#5b6475;margin-left:auto}
 main{padding:14px 18px;max-width:1300px;margin:auto}
 .prod{background:#fff;border:1px solid #dde1e7;border-radius:10px;margin:0 0 14px;padding:12px 14px}
 .prod h2{font-size:15px;margin:0} .prod .meta{font-size:12.5px;color:#5b6475;margin-top:3px}
 .img{display:grid;grid-template-columns:260px 1fr;gap:14px;border-top:1px solid #eef0f3;padding:12px 0 4px;margin-top:10px}
 .img img{width:260px;max-height:340px;object-fit:contain;background:#fafbfc;border:1px solid #eef0f3;border-radius:6px;cursor:zoom-in}
 .img .noimg{width:260px;height:120px;display:flex;align-items:center;justify-content:center;color:#8a93a3;border:1px dashed #c7ccd5;border-radius:6px;font-size:12.5px}
 table{border-collapse:collapse;width:100%;font-size:13.5px} td{border-bottom:1px solid #f0f2f5;padding:5px 6px;vertical-align:top}
 td.k{width:130px;color:#5b6475} td.k b{color:#1d2330} td.act{width:230px;white-space:nowrap}
 .key{background:#fff7e0} .ok{background:#e6f4ea!important} .bad{background:#fde8e8!important}
 .act button{padding:2px 8px} .act input{width:120px;font-size:12.5px;padding:2px 4px;margin-left:4px}
 .texts{font-size:12.5px;color:#3b4252;max-height:84px;overflow:auto;background:#fafbfc;border-radius:5px;padding:5px 7px;margin-top:6px}
 textarea{width:100%;font:inherit;font-size:12.5px;margin-top:6px;min-height:30px}
 .err{color:#b3261e;font-size:13px} .mis{background:#fde8e8;color:#8c1d18;font-size:12.5px;border-radius:5px;padding:4px 7px;margin:4px 0} .tag{font-size:11.5px;background:#fff1c2;color:#7a5600;border-radius:4px;padding:0 5px;margin-left:4px}
 #modal{position:fixed;inset:0;background:rgba(0,0,0,.75);display:none;align-items:center;justify-content:center;z-index:9}
 #modal img{max-width:95vw;max-height:95vh}
</style></head><body>
<header><h1>이미지 판독 확인</h1><span class="sub">__COUNT__ · 노란 줄 = 판정에 쓰였을 수 있는 답</span>
 <select id="flt"><option value="all">전체</option><option value="todo">아직 안 본 것</option><option value="bad">틀림 표시한 것</option><option value="mis">비슷한 이미지와 답이 다름</option></select>
 <button id="exp">내보내기</button><label class="btn">불러오기<input type="file" id="imp" accept=".json" hidden></label>
 <span class="stat" id="stat"></span></header>
<main id="list"></main><div id="modal" onclick="this.style.display='none'"><img id="big"></div>
<script>
const D = __DATA__;
const KEY = "imgcheck_v1";
// 브라우저 저장이 막힌 환경이면 저장 없이 동작 (그때는 '내보내기'로 꼭 받아 둘 것)
const store = (() => { try { localStorage.setItem("_t", "1"); return localStorage; } catch (e) { return null; } })();
let M = JSON.parse((store && store.getItem(KEY)) || "{}");
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const val = v => Array.isArray(v) ? (v.length ? v.join(", ") : "(없음)") : (v === true ? "예" : v === false ? "아니오" : (v === "" || v == null ? "(없음)" : v));
function save(){ if (store) store.setItem(KEY, JSON.stringify(M)); stat(); }
function mark(h, f, ok){ const im = findImg(h); M[h] = M[h] || {viid: im.viid, cdn: im.cdn, fields: {}};
  M[h].fields[f] = Object.assign(M[h].fields[f] || {}, {ok, ai: im.fields[f] ?? (f === "texts" ? im.texts : null)}); save(); draw(); }
function fix(h, f, v){ if (M[h] && M[h].fields[f]) { M[h].fields[f].correct = v; save(); } }
function note(h, v){ const im = findImg(h); M[h] = M[h] || {viid: im.viid, cdn: im.cdn, fields: {}}; M[h].note = v; save(); }
function findImg(h){ for (const g of D.groups) for (const im of g.images) if (im.hash === h) return im; }
function stat(){ let seen = 0, bad = 0; const per = {};
  for (const h in M) { const fs = M[h].fields || {}; if (Object.keys(fs).length) seen++;
    for (const f in fs) { per[f] = per[f] || [0, 0]; per[f][0]++; if (!fs[f].ok) { per[f][1]++; bad++; } } }
  const parts = Object.entries(per).map(([f, [n, b]]) => `${D.names[f] || (f === "texts" ? "읽은 글자" : f)} ${n - b}/${n}`);
  document.getElementById("stat").textContent = `본 이미지 ${seen}장 · 틀림 ${bad}건` + (parts.length ? " · 맞음 비율: " + parts.join(", ") : ""); }
function row(im, f, label, v, key){ const m = ((M[im.hash] || {}).fields || {})[f];
  const cls = m ? (m.ok ? "ok" : "bad") : (key ? "key" : "");
  return `<tr class="${cls}"><td class="k">${key ? "<b>" + esc(label) + "</b>" : esc(label)}</td><td>${esc(val(v))}</td>
   <td class="act"><button onclick="mark('${im.hash}','${f}',true)">맞음</button> <button onclick="mark('${im.hash}','${f}',false)">틀림</button>
   ${m && !m.ok ? `<input placeholder="정답" value="${esc(m.correct || "")}" onchange="fix('${im.hash}','${f}',this.value)">` : ""}</td></tr>`; }
function draw(){ const flt = document.getElementById("flt").value; let h = "";
  for (const g of D.groups) { let body = "";
    g.images.forEach((im, i) => { const m = M[im.hash]; const marked = m && Object.keys(m.fields || {}).length;
      const bad = marked && Object.values(m.fields).some(x => !x.ok);
      if (flt === "todo" && marked) return; if (flt === "bad" && !bad) return; if (flt === "mis" && !(im.mismatch || []).length) return;
      const src = im.cdn.startsWith("http") ? im.cdn : (D.base ? D.base + im.cdn : "");
      let rows = "";
      if (im.error) rows = `<tr><td class="err" colspan="3">${esc(im.error)}</td></tr>`;
      else { const keys = Object.keys(im.fields).filter(k => !k.startsWith("_")); const order = Object.keys(D.names).filter(k => keys.includes(k)).concat(keys.filter(k => !(k in D.names)));
        for (const f of order) rows += row(im, f, D.names[f] || f, im.fields[f], im.key.includes(f));
        rows += row(im, "texts", "읽은 글자 (빠진 글자 있으면 틀림)", im.texts ? im.texts.slice(0, 60) + (im.texts.length > 60 ? "…" : "") : "", false); }
      body += `<div class="img">${src ? `<img loading="lazy" src="${esc(src)}" onclick="big(this.src)" onerror="this.outerHTML='<div class=noimg>이미지를 불러오지 못함</div>'">` : `<div class="noimg">이미지 주소 없음</div>`}
        <div><div style="font-size:12.5px;color:#5b6475">이미지 ${i + 1}${im.key.length ? '<span class="tag">판정에 쓰임</span>' : ""}${(im.fields || {})._tiles ? '<span class="tag">' + im.fields._tiles + '조각으로 잘라 읽음</span>' : ""} · ${esc(im.cdn.split("/").pop())}</div>
        ${(im.mismatch || []).map(x => `<div class="mis">비슷한 이미지(${esc(x.other_viid || "")} ${esc(String(x.other || "").slice(0, 8))})와 답이 다름: ${esc(Object.entries(x.fields).map(([k, v]) => (D.names[k] || k) + " " + val(v[0]) + " → " + val(v[1])).join(", "))} — 이미지가 바뀌었는지, 둘 중 하나를 잘못 읽었는지 확인</div>`).join("")}<table>${rows}</table>${im.texts ? `<div class="texts">${esc(im.texts)}</div>` : ""}
        <textarea placeholder="메모 (예: 작은 글씨 주의사항을 못 읽음)" onchange="note('${im.hash}',this.value)">${esc((m || {}).note || "")}</textarea></div></div>`; });
    if (body) h += `<section class="prod"><h2>${esc(g.name || "(상품명 없음)")} <span style="font-weight:400;color:#5b6475">${esc(g.viid)}</span></h2>
      <div class="meta">최종 ${esc(g.final || "-")}${g.checks.length ? " · " + esc(g.checks.join(" · ")) : ""}</div>${body}</section>`; }
  document.getElementById("list").innerHTML = h || "<p>보여줄 이미지가 없습니다.</p>"; stat(); }
function big(s){ document.getElementById("big").src = s; document.getElementById("modal").style.display = "flex"; }
document.getElementById("flt").onchange = draw;
document.getElementById("exp").onclick = () => { const b = new Blob([JSON.stringify(M, null, 1)], {type: "application/json"});
  const a = document.createElement("a"); a.href = URL.createObjectURL(b); a.download = "image_check.json"; a.click(); };
document.getElementById("imp").onchange = e => { const f = e.target.files[0]; if (!f) return; f.text().then(t => {
  const x = JSON.parse(t); for (const h in x) M[h] = Object.assign(M[h] || {}, x[h]); save(); draw(); }); };
draw();
</script></body></html>
"""
