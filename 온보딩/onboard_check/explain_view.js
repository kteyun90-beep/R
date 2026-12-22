// 단건 검수 화면에 붙이는 부품: 탭이 있는 검수 화면과, 원래 화면 글자의 노란색 표시.
// 판정 결과(result)에 explain이 들어 있어야 한다 (파이썬 쪽에서 explain.attach(result, product) 한 줄).
//   obReason(result)                 검수 화면 (요약 · 문구 · 이미지 · 구비서류 · 상품정보 · 검수유형 탭)
//   obDocs(result, no => 주소)        서류 원본 주소 알려 주기
//   obMark(글자, result)             글자를 HTML로 바꾸면서 판정 이유가 된 문구에 노란색을 칠한다
//   obHas(글자, result)              그 글자 안에 근거 문구가 있으면 true (접힌 글자를 펼쳐 둘 때)
//   obFound(result, "구비서류 2번")   그 서류·이미지에서 나온 근거 문구 목록 (요약에는 안 보이는 원문 문구)
// 상품 글자는 판매자가 쓴 것이라 모두 HTML 특수문자를 바꿔서 넣는다.

const OB_KO = {DROP: "등록불가", REJECT: "반려", HOLD: "보류", APPROVE: "승인"};
const OB_MARK = "background:#fde047;color:#111;padding:0 2px;border-radius:2px;font-weight:700";

function obEsc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
}

// 띄어쓰기·쉼표·줄바꿈이 달라도 찾도록, 글자와 숫자 사이의 기호를 건너뛰는 정규식을 만든다
function obRegex(marks) {
  // 화면이 이미지 글자를 목록·JSON 모양으로 보여 주면 줄 사이에 따옴표·쉼표·줄바꿈·들여쓰기가 낀다 → 넉넉히 건너뛴다
  const gap = "[^\\p{L}\\p{N}]{0,12}";
  const parts = [...new Set(marks || [])].sort((a, b) => b.length - a.length).map(m => {
    const chars = [...String(m)].filter(c => /[\p{L}\p{N}]/u.test(c));
    if (chars.length < 2) return "";
    return (/^[-−–~<≤]\d/.test(m) ? "[-−–~<≤]?" : "") + chars.join(gap);
  }).filter(Boolean);
  return parts.length ? new RegExp(parts.join("|"), "giu") : null;
}

function obMarksOf(result) {
  const x = (result || {}).explain || {};
  return x.mark_info && x.mark_info.length ? x.mark_info.map(m => m.q) : (x.marks || []);
}

// 칠한 글자가 어느 근거 문구인지 찾는다 (글자·숫자만 놓고 비교)
function obKey(s) { return [...String(s ?? "")].filter(c => /[\p{L}\p{N}]/u.test(c)).join("").toLowerCase(); }
function obInfoOf(result) {
  const map = new Map();
  for (const m of ((result || {}).explain || {}).mark_info || []) if (!map.has(obKey(m.q))) map.set(obKey(m.q), m);
  return map;
}
// 통과 근거는 연두색, 걸린 이유는 노란색
const OB_MARK_OK = "background:#d9f2d0;padding:0 2px;border-radius:2px";
function obWhy(m) { return m ? [m.type, m.why].filter(Boolean).join(" · ") : ""; }

function obPaint(text, marks) {
  const s = String(text ?? ""), rx = obRegex(marks);
  if (!rx) return obEsc(s);
  let out = "", at = 0;
  for (const m of s.matchAll(rx)) {
    out += obEsc(s.slice(at, m.index)) + `<mark style="${OB_MARK}">${obEsc(m[0])}</mark>`;
    at = m.index + m[0].length;
  }
  return out + obEsc(s.slice(at));
}

function obMark(text, result) { return obPaint(text, obMarksOf(result)); }

function obHas(text, result) {
  const rx = obRegex(obMarksOf(result));
  return rx ? rx.test(String(text ?? "")) : false;
}

function obQuote(q) {
  const qs = q.qs || [q.q], whys = q.whys || (q.why ? [q.why] : []);
  return `<div style="margin:3px 0"><span style="color:#64748b">${obEsc(q.where)}</span>`
    + (whys.length ? ` <span style="color:#94a3b8">(${obEsc(whys.join(", "))})</span>` : "")
    + `<br>“${obPaint(q.ctx || q.q, qs)}”</div>`;
}

// 같은 자리의 같은 문장에서 나온 근거는 한 줄로 묶어, 그 문장 안의 단어를 모두 칠한다
function obMerge(quotes) {
  const out = [];
  for (const q of quotes || []) {
    const body = q.ctx || q.q;
    const same = out.find(o => o.where === q.where && (o.ctx === body || (o.ctx.includes(q.q) && body.length <= o.ctx.length)));
    if (same) {
      if (!same.qs.includes(q.q)) same.qs.push(q.q);
      if (q.why && !same.whys.includes(q.why)) same.whys.push(q.why);
    } else out.push({ctx: body, where: q.where, q: q.q, qs: [q.q], whys: q.why ? [q.why] : []});
  }
  return out;
}

function obNoQuote(it) {
  return it.no_quote && it.verdict !== "APPROVE" ? `<span style="color:#94a3b8">${obEsc(it.no_quote)}</span>` : "";
}

function obFound(result, place) {
  const seen = new Set(), x = (result || {}).explain || {};
  const list = (x.items || []).flatMap(i => i.quotes || []).filter(q =>
    (q.where === place || String(q.where).startsWith(place + " ")) && !seen.has(q.q) && seen.add(q.q));
  return list.length ? `<div style="font-size:.85rem;margin-top:4px"><b>판정 근거:</b>${list.map(obQuote).join("")}</div>` : "";
}

// ---- 단건 검수 화면 ----
//   obReason(result)                 탭이 있는 검수 화면 하나: 요약 · 문구 · 이미지 · 구비서류 · 상품정보 · 검수유형
//   obDocs(result, no => 주소)        서류 원본 주소를 알려 준다. 검수 화면이 있으면 그 안의 '구비서류' 탭에 보이고, 없으면 스스로 그린다
//   obImages(result)                 위와 같다 ('이미지' 탭)
// 화면은 <ob-review> 안에 따로 그려서(shadow DOM) 원래 화면의 CSS와 서로 영향을 주지 않는다.
const OB_KEEP = new Map(), OB_DOC_URL = new Map();
let obKeepNo = 0;
function obTag(result, attrs) {
  const k = String(++obKeepNo);
  OB_KEEP.set(k, result);
  if (OB_KEEP.size > 40) OB_KEEP.delete(OB_KEEP.keys().next().value);
  return `<ob-review ${attrs} data-k="${k}"></ob-review>`;
}
function obReason(result) { return (result || {}).explain ? obTag(result, "data-ob-reason") : ""; }
function obDocs(result, urlOf) {
  if (!result) return "";
  if (urlOf) OB_DOC_URL.set(String(result.id), urlOf);
  return (result.docs_view || []).length ? obTag(result, 'data-ob-part="docs"') : "";
}
function obImages(result) { return (result || {}).images_view ? obTag(result, 'data-ob-part="images"') : ""; }
function obDocUrl(result, no) {
  const f = OB_DOC_URL.get(String(result.id));
  return f ? f(no) : `/ob/doc?viid=${encodeURIComponent(result.id)}&no=${no}`;
}
// 근거 위치(예: '상세 이미지 3번째', '구비서류 2번 …')로 이동. 검수 화면이 그 탭을 열고 그 자료를 보여 준다
function obGo(where) {
  const v = typeof document !== "undefined" && document.querySelector("ob-review[data-ob-reason]");
  return !!(v && v.go && v.go(where));
}

// 셀러에게 보낼 요청(반려·등록불가 조치)과 사람이 확인할 것(보류)을 나눠 모은다
function obAsks(items) {
  const seller = [], human = [];
  for (const it of items) {
    const a = String(it.action || "").trim();
    if (it.verdict === "HOLD" || a === "사람이 직접 확인") { const t = `${it.type}: ${it.reason}`; if (!human.includes(t)) human.push(t); }
    else if (a && a !== "등록불가" && a !== "반려") {
      // '빠진 서류 요청'처럼 뭉뚱그린 조치는 메모에 적힌 구체적인 내용(무엇이 빠졌는지)으로 바꾼다
      const exact = (it.detail || []).map(d => String(d)).flatMap(d =>
        /누락:/.test(d) ? [d.replace(/^(.+?) 누락:\s*/, "$1 보완: ")]
        : /세트 중 하나 필요:/.test(d) ? ["서류 세트 중 하나 제출: " + d.split("세트 중 하나 필요:")[1].trim()] : []);
      for (const t of exact.length ? exact : [a]) if (!seller.includes(t)) seller.push(t);
    }
  }
  return {seller, human};
}

// '…와 상품 정보 대조: 상품 번호 일치, 제조사 다름 32% (확약서 '가', 상품 정보 '나')' → {doc, rows: [{what, state, tone, theirs, mine}]}
function obMatch(line) {
  const m = String(line).match(/^(.*?)와 상품 정보 대조:\s*(.*)$/);
  if (!m) return null;
  const rows = m[2].split(/,\s*(?=상품 번호|상품 목록|이 상품 번호|제조사|판매자명)/).map(p => {
    const tone = /다름|목록에 없음|미기재/.test(p) ? "bad" : /비슷함|확인 필요/.test(p) ? "warn" : /일치|있음/.test(p) ? "ok" : "info";
    const name = (p.match(/^(상품 번호|상품 목록|이 상품 번호|제조사|판매자명)/) || [])[1] || "";
    return {what: name.replace("이 상품 번호", "상품 번호"), tone,
      state: p.replace(/\s*\(확약서.*\)$/, "").replace(/^(상품 번호|상품 목록|제조사|판매자명)\s*/, "").replace(/(\d+)%/, "(일치도 $1%)"),
      theirs: (p.match(/확약서 '([^']*)'/) || [])[1] || "", mine: (p.match(/상품 정보 '([^']*)'/) || [])[1] || ""};
  });
  return {doc: m[1], rows};
}

// 문구 → 사유. 같은 문구가 여러 검수유형에서 쓰이면 모두 모은다. role: hit 걸림 · pass 통과한 유형의 문구 · seen 검토했지만 판정 이유는 아님
const OB_ROLE = {hit: "걸린 문구", pass: "통과한 문구", seen: "검토만 함"}, OB_RANK = {hit: 0, pass: 1, seen: 2};
function obPhrases(result) {
  const x = (result || {}).explain || {}, map = new Map();
  const list = x.phrases || (x.mark_info || []).map(m => Object.assign({role: m.verdict === "APPROVE" ? "pass" : "hit"}, m));
  for (const p of list) {
    const k = obKey(p.q);
    if (!k) continue;
    if (!map.has(k)) map.set(k, {key: k, q: p.q, role: p.role, uses: []});
    const g = map.get(k);
    if (OB_RANK[p.role] < OB_RANK[g.role]) g.role = p.role;
    if (!g.uses.some(u => u.type === p.type && u.why === p.why)) g.uses.push(p);
  }
  for (const g of map.values()) g.uses.sort((a, b) => OB_RANK[a.role] - OB_RANK[b.role]);
  return map;
}
// 신규 방식(숲 보기)의 근거 문구 → 화면이 칠할 문구 목록 (기존 문구 목록과 같은 모양)
function obForestPhrases(f) {
  const out = [];
  for (const t of (f || {}).types || []) for (const q of t.quotes || [])
    out.push({q: q.q, why: t.reason, type: t.name, check: t.type, verdict: t.verdict, role: t.verdict === "APPROVE" || t.verdict === "NA" ? "pass" : "hit", where: q.where});
  return out;
}
// 신규 방식 결과 → 기존 '판정 이유' 묶음과 같은 모양 (forest.to_explain과 같은 규칙). 맨 위 판정과 요약 탭이 그대로 그린다 (수정 182)
function obForestExplain(f) {
  const sev = {DROP: 4, REJECT: 3, HOLD: 2, APPROVE: 1, NA: 0}, st = {ok: "맞음", bad: "문제", unknown: "확인 못 함"};
  const item = t => ({type: t.name, check: t.type, verdict: t.verdict, reason: t.reason,
    quotes: (t.quotes || []).map(q => ({q: q.q, where: q.where, ctx: q.q, why: ""})), action: t.ask || "", ref: t.ref || "",
    detail: (t.checks || []).map(c => `${c.item}: ${st[c.state] || c.state}` + (c.note ? ` (${c.note})` : ""))});
  const types = (f || {}).types || [];
  return {verdict: (f || {}).final || "", verdict_ko: OB_KO[(f || {}).final] || "", scope: (f || {}).product || "",
    items: types.filter(t => sev[t.verdict] >= 2).map(item).sort((a, b) => sev[b.verdict] - sev[a.verdict]),
    passed: types.filter(t => t.verdict === "APPROVE" && t.type !== "ALL").map(item),
    types_na: types.filter(t => t.verdict === "NA").map(t => t.name)};
}
function obUse(u) { return [u.type, u.why].filter(Boolean).join(" · "); }

function obCopy(btn, text) {
  const label = btn.textContent, say = t => { btn.textContent = t; setTimeout(() => { btn.textContent = label; }, 1400); };
  const old = () => {   // 클립보드 권한이 없는 화면
    const t = document.createElement("textarea");
    t.value = text; t.style.cssText = "position:fixed;opacity:0"; document.body.appendChild(t); t.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e) {}
    t.remove(); say(ok ? "복사됨" : "복사하지 못함");
  };
  if (navigator.clipboard) navigator.clipboard.writeText(text).then(() => say("복사됨"), old); else old();
}

const OB_VIEW_CSS = `
:host{all:initial;display:block;margin:14px 0;font-family:Pretendard,"Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;color:#16202c;
  --sub:#5a6776;--line:#dbe1e8;--bg:#eef1f5;--panel:#fff;--accent:#1c5bb8;
  --hit:#ffdf70;--hit-ink:#7c3300;--hit-soft:#fff6d9;--pass:#cbeac4;--pass-ink:#22591a;--pass-soft:#eef8eb;--seen:#d3e2f6;--seen-ink:#1f4a80;--seen-soft:#eff5fc;
  --bad:#b42318;--bad-soft:#fdecea;--warn:#8a5a00;--warn-soft:#fff5dc;--ok:#1d7a3e;--ok-soft:#e9f6ed}
:host([hidden]){display:none}
:host(.full){position:fixed;inset:0;z-index:2147482000;margin:0}
*{box-sizing:border-box}
.root{container-type:inline-size;height:100%}
.app{background:var(--bg);border:1px solid var(--line);border-radius:10px;overflow:clip;font-size:14px;line-height:1.55;display:flex;flex-direction:column}
:host(.full) .app{border:0;border-radius:0;height:100vh}
button{font:inherit;color:inherit;cursor:pointer;background:none;border:0;padding:0;text-align:left}
button:focus-visible{outline:2px solid var(--accent);outline-offset:-2px;border-radius:4px}
h2,h3,h4,p,ul,ol{margin:0;padding:0}
a{color:var(--accent)}
.btn{border:1px solid #c5ced8;background:#fff;border-radius:6px;padding:5px 11px;font-size:13px;white-space:nowrap}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.applied{font-size:11.5px;opacity:.75}.applied.old{color:#b42318;opacity:1;font-weight:600}
.head{background:var(--panel);display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:16px;align-items:center;padding:14px 18px 10px;flex:none}
.verdict{font-size:21px;font-weight:800;color:#fff;padding:9px 18px;border-radius:8px;white-space:nowrap}
.v-DROP{background:#b42318}.v-REJECT{background:#c4560b}.v-HOLD{background:#946200}.v-APPROVE{background:#1d7a3e}.v-NA{background:#5a6776}
.title{font-size:17px;font-weight:700;line-height:1.35;overflow-wrap:anywhere;text-wrap:pretty}
.meta{color:var(--sub);font-size:13px;margin-top:2px}
.tabs{background:var(--panel);display:flex;gap:2px;padding:0 12px;border-bottom:1px solid var(--line);overflow-x:auto;flex:none}
.tab{padding:9px 13px 10px;font-weight:600;color:var(--sub);border-bottom:3px solid transparent;white-space:nowrap}
.tab:hover{color:#16202c}
.tab[aria-selected=true]{color:var(--accent);border-color:var(--accent)}
.n{font-size:12px;font-weight:700;margin-left:5px;color:var(--sub);font-variant-numeric:tabular-nums}
.n.bad{color:#fff;background:var(--bad);border-radius:9px;padding:1px 7px}
.alert{background:var(--bad-soft);color:var(--bad);padding:8px 18px;font-size:13px;font-weight:600;border-bottom:1px solid #f3c9c4;flex:none}
.body{padding:16px 18px;min-height:0;flex:1}
:host(.full) .body{overflow:auto}
.sec{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 16px}
.sec+.sec{margin-top:12px}
.sec>h3{font-size:14px;font-weight:700;margin-bottom:8px}
.tagx{display:inline-block;font-size:12px;font-weight:700;border-radius:4px;padding:1px 7px;white-space:nowrap}
.t-bad{background:var(--bad-soft);color:var(--bad)}.t-warn{background:var(--warn-soft);color:var(--warn)}.t-ok{background:var(--ok-soft);color:var(--ok)}.t-info{background:#e9edf2;color:var(--sub)}
.t-hit{background:var(--hit);color:var(--hit-ink)}.t-pass{background:var(--pass);color:var(--pass-ink)}.t-seen{background:var(--seen);color:var(--seen-ink)}
mark{color:inherit;border-radius:3px;padding:1px 2px;font-weight:700}
mark.hit{background:var(--hit)}mark.pass{background:var(--pass)}mark.seen{background:var(--seen)}
.why{font-size:12px;font-weight:600;border-radius:3px;padding:1px 5px;margin:0 3px;box-decoration-break:clone;-webkit-box-decoration-break:clone}
.why.hit{background:var(--hit-soft);color:var(--hit-ink)}.why.pass{background:var(--pass-soft);color:var(--pass-ink)}.why.seen{background:var(--seen-soft);color:var(--seen-ink)}
.why::before{content:"← "}
.nowhy .why{display:none}
.text{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.85}
.muted{color:var(--sub)}
.legend{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;font-size:12.5px;color:var(--sub);margin-bottom:10px}
.legend label{display:flex;gap:5px;align-items:center;cursor:pointer;margin-left:auto}
.sum{display:grid;grid-template-columns:minmax(0,1fr) 330px;gap:14px;align-items:start}
.item{padding:12px 0;border-top:1px solid var(--line)}
.item:first-of-type{border-top:0;padding-top:2px}
.item h4{font-size:15px;font-weight:700;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.item .r{margin:3px 0 8px}
.quote{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px;background:#f7f9fb;border-radius:6px;padding:8px 11px;margin-top:6px}
.quote .w{font-size:12.5px;color:var(--sub);grid-column:1}
.go{color:var(--accent);font-size:13px;font-weight:600;align-self:start}
.go:hover{text-decoration:underline}
details.more{margin-top:8px;font-size:13px}
details.more summary{cursor:pointer;color:var(--sub);font-weight:600}
details.more li{margin:5px 0 0 16px;color:var(--sub)}
.asks{padding-left:19px}.asks li+li{margin-top:7px}
.stat{display:grid;grid-template-columns:1fr auto;gap:8px;width:100%;padding:8px 0;border-top:1px solid var(--line)}
.stat:first-of-type{border-top:0}.stat:hover span{color:var(--accent)}
.stat b{font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th{font-size:12.5px;color:var(--sub);font-weight:600;text-align:left;vertical-align:top;padding:8px 10px;border-bottom:1px solid var(--line)}
td{vertical-align:top;padding:8px 10px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
tr:last-child>*{border-bottom:0}
th[scope=row]{width:150px}
tr.bad>*{background:var(--bad-soft)}tr.warn>*{background:var(--warn-soft)}
.note{display:block;font-size:12.5px;font-weight:600;margin-top:2px}
.note.bad{color:var(--bad)}.note.warn{color:var(--warn)}.note.ok{color:var(--ok)}
.scroll{overflow-x:auto}
.work{display:grid;grid-template-columns:216px minmax(0,1.1fr) minmax(0,1fr);gap:12px;height:clamp(500px,74vh,920px)}
:host(.full) .body.fit{display:flex;flex-direction:column;overflow:hidden}
:host(.full) .work{height:auto;flex:1;min-height:0}
.pane{background:var(--panel);border:1px solid var(--line);border-radius:8px;min-height:0;min-width:0;display:flex;flex-direction:column;overflow:hidden}
.bar{display:flex;gap:6px;align-items:center;padding:8px 11px;border-bottom:1px solid var(--line);font-size:13px;flex:none;flex-wrap:wrap}
.bar b{flex:1;min-width:90px;overflow-wrap:anywhere}
.fill{flex:1;min-height:0;overflow:auto}
.flt{display:flex;flex-wrap:wrap;gap:2px}
.flt button{font-size:12.5px;padding:2px 6px;border-radius:5px;color:var(--sub)}
.flt button[aria-pressed=true]{background:#e3ebf7;color:var(--accent);font-weight:700}
.row{display:grid;grid-template-columns:52px minmax(0,1fr);gap:9px;width:100%;padding:8px 10px;border-bottom:1px solid var(--line);align-items:start;font-size:13px}
.row.doc{grid-template-columns:minmax(0,1fr)}
.row:hover{background:#f5f8fb}
.row[aria-current=true]{background:#e3ecf9}
.thumb{width:52px;height:52px;border-radius:4px;background:#e9edf2;object-fit:cover;object-position:top;display:block}
.row strong{display:block;font-weight:600;line-height:1.35}
.row .tagx{margin:3px 3px 0 0;font-size:11.5px}
.seenmark{font-size:11.5px;color:var(--ok);font-weight:600;white-space:nowrap}
.orig{background:#dfe4ea;text-align:center}
.orig img{display:block;width:100%;height:auto;background:#fff;cursor:zoom-in}
.orig iframe{width:100%;height:100%;border:0;background:#fff;display:block}
.empty{padding:26px 18px;color:var(--sub);text-align:center}
.read{padding:12px 14px}
.read h4{font-size:13px;font-weight:700;margin:16px 0 6px}
.read h4:first-child{margin-top:0}
.read th[scope=row]{width:112px}
.hits{display:grid;gap:5px}
.hits button,.line{display:grid;grid-template-columns:auto minmax(0,1fr);gap:8px;width:100%;border-radius:6px;padding:6px 9px;font-size:13px;align-items:baseline}
.h-hit{background:var(--hit-soft)}.h-pass{background:var(--pass-soft)}.h-seen{background:var(--seen-soft)}
.l-bad{background:var(--bad-soft)}.l-warn{background:var(--warn-soft)}.l-ok{background:var(--ok-soft)}.l-info{background:#f3f5f8}
.line{grid-template-columns:minmax(0,1fr);margin-top:5px;overflow-wrap:anywhere}
.flash{animation:fl 1.6s}
@keyframes fl{0%,60%{box-shadow:0 0 0 3px var(--accent)}100%{box-shadow:0 0 0 3px transparent}}
@media (prefers-reduced-motion:reduce){.flash{animation:none;outline:2px solid var(--accent)}}
@container (max-width:980px){
  .sum{grid-template-columns:minmax(0,1fr)}
  .work{grid-template-columns:minmax(0,1fr) minmax(0,1fr);grid-template-rows:auto minmax(0,1fr)}
  .work .list{grid-column:1/-1}
  .list .fill{display:flex;overflow-x:auto}.list .row{flex:0 0 190px;border-bottom:0;border-right:1px solid var(--line)}
}
@container (max-width:640px){
  .head{grid-template-columns:minmax(0,1fr);gap:8px}.verdict,.head .btn{justify-self:start}
  .body{padding:10px}
  :host(.full) .body.fit{overflow:auto}
  .work,:host(.full) .work{display:flex;flex-direction:column;height:auto;flex:none}
  .orig{height:60vh;flex:none}
  th[scope=row]{width:104px}
}`;

const OB_TABS = [["sum", "요약"], ["words", "문구"], ["images", "이미지"], ["docs", "구비서류"], ["info", "상품정보"], ["types", "검수유형"]];

if (typeof customElements !== "undefined" && !customElements.get("ob-review")) customElements.define("ob-review", class extends HTMLElement {
  connectedCallback() {
    if (this.shadowRoot) return;
    this.r = OB_KEEP.get(this.dataset.k);
    if (!this.r) return;
    const part = this.dataset.obPart;
    if (!part) return this.mount("sum");
    this.hidden = true;   // 검수 화면(obReason)이 있으면 그 탭에서 보인다. 잠시 기다려도 없으면 스스로 그린다
    setTimeout(() => {
      const main = [...document.querySelectorAll("ob-review[data-ob-reason]")].some(e => e.r && String(e.r.id) === String(this.r.id));
      if (!main && this.isConnected) { this.hidden = false; this.mount(part); }
    }, 1200);
  }
  disconnectedCallback() { if (this.classList.contains("full")) this.full(false); }

  mount(tab) {
    const r = this.r, x = this.x = r.explain || {}, iv = r.images_view || {};
    this.index("old");
    this.info = iv.info || [];
    this.name = x.name || "";
    // 처음 보여 줄 자료: 걸린 문구가 있는 이미지, 문제가 있는 서류
    this.s = {tab, flt: "all", role: "all", why: true, ev: "old", img: Math.max(0, this.imgs.findIndex(i => i.hits.some(h => h.role === "hit"))),
      doc: Math.max(0, this.docs.findIndex(d => d.tone === "bad"))};
    this.opened = new Set();
    const root = this.attachShadow({mode: "open"});
    root.innerHTML = `<style>${OB_VIEW_CSS}</style><div class="root"><div class="app"></div></div>`;
    root.addEventListener("click", e => this.click(e));
    root.addEventListener("keydown", e => this.key(e));
    root.addEventListener("change", e => {
      if (e.target.dataset.act !== "why") return;
      this.s.why = e.target.checked;
      root.querySelector(".app").classList.toggle("nowhy", !this.s.why);
    });
    root.addEventListener("error", e => {   // 그림을 불러오지 못하면 빈칸으로 두지 않고 알린다
      const t = e.target;
      if (t.tagName !== "IMG") return;
      if (t.classList.contains("thumb")) { t.removeAttribute("src"); return; }
      const d = document.createElement("p");
      d.className = "empty"; d.textContent = "원본 그림을 불러오지 못했습니다."; t.replaceWith(d);
    }, true);
    this.draw();
  }

  // 칠할 근거 문구를 고른다: "old" 기존 도구가 살펴본 문구, "forest" 신규 방식이 근거로 든 문구 (수정 180)
  index(ev) {
    const r = this.r, iv = r.images_view || {};
    this.xv = ev === "forest" ? obForestExplain(r.forest) : this.x;   // 맨 위 판정과 요약 탭에 보일 쪽
    this.words = obPhrases(ev === "forest" ? {explain: {phrases: obForestPhrases(r.forest)}} : r);
    this.rx = obRegex([...this.words.values()].map(g => g.q));
    this.imgs = (iv.rows || []).map(i => Object.assign({}, i, {hits: this.find([i.text, i.storage, ...(i.seen || []).map(s => s[1])].filter(Boolean).join("\n"))}));
    this.docs = (r.docs_view || []).map(d => this.docInfo(d));
    this.texts = (iv.texts || []).map(t => Object.assign({}, t, {hits: this.find(t.text)}));
  }
  tabs() { return this.r.forest ? [...OB_TABS, ["forest", "신규 방식"]] : OB_TABS; }
  evSwitch() {
    if (!(this.r.forest && this.r.forest.final)) return "";
    const b = (k, ko) => `<button type="button" class="btn" data-act="ev" data-v="${k}" aria-pressed="${this.s.ev === k}">${ko}</button>`;
    return `<span class="flt" style="margin-left:auto;flex-wrap:nowrap;align-items:center;white-space:nowrap"><span class="muted">보기</span> ${b("old", "기존 도구")}${b("forest", "신규 방식")}</span>`;
  }

  // ---- 문구 찾기·칠하기 ----
  group(hit) {
    const k = obKey(hit);
    return this.words.get(k) || [...this.words.values()].find(g => k.includes(g.key) || g.key.includes(k));
  }
  find(text) {
    const out = new Map();
    if (this.rx) for (const m of String(text ?? "").matchAll(this.rx)) {
      const g = this.group(m[0]);
      if (!g) continue;
      if (!out.has(g.key)) out.set(g.key, {g, role: g.role, n: 0});
      out.get(g.key).n++;
    }
    return [...out.values()].sort((a, b) => OB_RANK[a.role] - OB_RANK[b.role]);
  }
  // 문구마다 처음 나온 자리에는 사유를 바로 뒤에 적는다. 나머지는 칠만 하고 마우스를 올리면 사유가 보인다
  paint(text, done) {
    const s = String(text ?? "");
    if (!this.rx) return obEsc(s);
    done = done || new Set();
    let out = "", at = 0;
    for (const m of s.matchAll(this.rx)) {
      const g = this.group(m[0]);
      out += obEsc(s.slice(at, m.index));
      at = m.index + m[0].length;
      if (!g) { out += obEsc(m[0]); continue; }
      const all = g.uses.map(u => `[${OB_ROLE[u.role]}] ${obUse(u)}`).join("\n");
      out += `<mark class="${g.role}" data-key="${obEsc(g.key)}" title="${obEsc(all)}">${obEsc(m[0])}</mark>`;
      if (done.has(g.key)) continue;
      done.add(g.key);
      out += `<span class="why ${g.role}">${obEsc(obUse(g.uses[0]))}${g.uses.length > 1 ? ` 외 ${g.uses.length - 1}건` : ""}</span>`;
    }
    return out + obEsc(s.slice(at));
  }
  hitList(hits) {
    if (!hits.length) return `<p class="muted">모니터링에 걸리거나 검토한 문구가 없습니다.</p>`;
    return `<div class="hits">${hits.map(h => `<button type="button" class="h-${h.role}" data-act="jump" data-key="${obEsc(h.g.key)}"><mark class="${h.role}">${obEsc(h.g.q)}</mark>
      <span>${h.g.uses.map(u => `${obEsc(obUse(u))} <span class="tagx t-${u.role}">${OB_ROLE[u.role]}</span>`).join("<br>")}${h.n > 1 ? ` <span class="muted">${h.n}곳</span>` : ""}</span></button>`).join("")}</div>`;
  }
  legend() {
    return `<div class="legend"><span><mark class="hit">노랑</mark> 걸린 문구</span><span><mark class="pass">초록</mark> 살펴봤고 통과한 문구</span><span><mark class="seen">파랑</mark> 검토했지만 판정 이유는 아님</span>
      <label><input type="checkbox" data-act="why" ${this.s.why ? "checked" : ""}> 글자 옆에 사유 표시</label></div>`;
  }

  // ---- 서류 한 건: 판단 줄, 칸별 문제, 상태 ----
  docInfo(d) {
    const x = this.x, tag = new RegExp(`서류 ${d.no}번(?!\\d)`), flags = {}, notes = [];
    const lines = [...new Set([...(x.doc_lines || []), ...[...(x.items || []), ...(x.passed || [])].flatMap(i => i.detail || [])])].filter(l => tag.test(l));
    const cells = {"상품 번호": ["서류에 적힌 상품 번호"], "제조사": ["제조·수입사"], "판매자명": ["판매자"]};
    for (const l of lines) {
      const m = obMatch(l);
      if (!m) {
        notes.push({text: l, tone: /반려하지 않음/.test(l) ? "info" : /누락:|다름|위험물에 해당$|위험물로 봄|요청/.test(l) ? "bad" : /확인 필요|판단할 수 없음|확인 안 됨|못함/.test(l) ? "warn" : "ok"});
        continue;
      }
      for (const c of m.rows) {
        const text = c.tone === "ok" ? `상품 정보와 ${c.state}` : c.mine ? `상품 정보는 '${c.mine}' → ${c.state}` : c.state;
        for (const f of cells[c.what] || []) flags[f] = {tone: c.tone, text};
        if ((c.tone === "bad" || c.tone === "warn") && !lines.some(q => /누락:/.test(q))) notes.push({text: `${c.what} ${c.state}${c.mine ? ` (서류 '${c.theirs}', 상품 정보 '${c.mine}')` : ""}`, tone: c.tone});
      }
    }
    const joined = lines.some(l => /한 통으로 합쳐 판단/.test(l));  // 나눠 낸 확약서의 조각: 이 파일만의 빈 곳은 결함이 아니다 (수정 179)
    for (const [k, v] of d.fields || []) {
      if (joined && (k === "페이지" && /일부/.test(v) || k === "직인" && !/도장 있음/.test(v))) { flags[k] = {tone: "info", text: "나눠 낸 다른 파일과 합쳐서 판단"}; continue; }
      if (k === "직인" && /확약서/.test(d.kind || "")) flags[k] = /도장 있음/.test(v) ? {tone: "ok", text: "도장 확인"} : {tone: /확인 못/.test(v) ? "warn" : "bad", text: "도장이 있어야 합니다 (자필 서명은 인정하지 않음)"};
      if (k === "페이지" && /일부/.test(v)) flags[k] = {tone: "bad", text: "양식의 모든 쪽이 있어야 합니다"};
      if (k === "위험물 판정 결과") flags[k] = v === "위험물" ? {tone: "bad", text: "위험물 판정 → 등록불가"} : {tone: "ok", text: "비위험물 판정"};
    }
    if (d.note || !d.read) notes.unshift({text: d.note || "서류를 읽지 못함", tone: d.read ? "warn" : "bad"});
    const heavy = {bad: 0, warn: 1, info: 2, ok: 3};
    notes.sort((a, b) => heavy[a.tone] - heavy[b.tone]);
    const all = [...Object.values(flags), ...notes];
    return Object.assign({}, d, {flags, notes, hits: this.find((d.fields || []).map(f => f[1]).join("\n")),
      tone: all.some(a => a.tone === "bad") ? "bad" : all.some(a => a.tone === "warn") ? "warn" : "ok"});
  }
  docTags(d) {
    if (!d.read) return `<span class="tagx t-bad">읽지 못함</span>`;
    const bad = [...new Set(Object.entries(d.flags).filter(([, f]) => f.tone === "bad").map(([k]) => ({"서류에 적힌 상품 번호": "상품 번호", "제조·수입사": "제조사"}[k] || k)))];
    return (bad.length ? `<span class="tagx t-bad">${obEsc(bad.join("·"))} 문제</span>` : d.tone === "bad" ? `<span class="tagx t-bad">보완 필요</span>`
      : d.tone === "warn" ? `<span class="tagx t-warn">확인 필요</span>` : `<span class="tagx t-ok">문제로 본 것 없음</span>`) + this.countTag(d.hits);
  }
  countTag(hits) {
    const n = hits.filter(h => h.role === "hit").length, p = hits.length - n;
    return (n ? `<span class="tagx t-hit">걸린 문구 ${n}</span>` : "") + (p ? `<span class="tagx t-seen">그 밖의 문구 ${p}</span>` : "");
  }

  // ---- 그리기 ----
  draw() {
    const r = this.r, x = this.xv || this.x, s = this.s, fo = s.ev === "forest", v = x.verdict || (fo ? "" : r.final) || "NA", full = this.classList.contains("full");
    const unread = this.imgs.filter(i => i.read === false).length, badDocs = this.docs.filter(d => d.tone === "bad").length;
    const count = {words: [this.words.size], images: [this.imgs.length, unread && `못 읽음 ${unread}`], docs: [this.docs.length, badDocs && `문제 ${badDocs}`], types: [(r.checks || []).length]};
    if (s.tab === "images" && this.imgs[s.img]) this.opened.add("i" + s.img);
    if (s.tab === "docs" && this.docs[s.doc]) this.opened.add("d" + s.doc);
    const app = this.shadowRoot.querySelector(".app");
    const keep = [...app.querySelectorAll("[data-keep]")].map(e => [e.dataset.keep, e.scrollTop, e.scrollLeft]);
    app.className = "app" + (s.why ? "" : " nowhy");
    app.innerHTML = `<div class="head"><span class="verdict v-${obEsc(v)}">${obEsc(x.verdict_ko || OB_KO[v] || v)}${this.evSwitch() ? `<small style="display:block;font-size:11px;font-weight:500;opacity:.85">${fo ? "신규 방식" : "기존 도구"}</small>` : ""}</span>
        <div><h2 class="title">${obEsc(this.name || "상품명 없음")}</h2><p class="meta">${obEsc(r.id || "")}${x.scope ? " · " + obEsc(x.scope) : ""}</p>${r.applied ? `<p class="meta applied${/오래됨|읽지 못함|코드 다름/.test(r.applied) ? " old" : ""}">${obEsc(r.applied)}</p>` : ""}</div>
        <button type="button" class="btn" data-act="full">${full ? "전체 화면 닫기" : "전체 화면으로 보기"}</button></div>
      <div class="tabs" role="tablist">${this.tabs().map(([k, ko]) => `<button type="button" class="tab" role="tab" data-act="tab" data-tab="${k}" aria-selected="${s.tab === k}">${ko}${count[k]
        ? `<span class="n">${count[k][0]}</span>${count[k][1] ? `<span class="n bad">${count[k][1]}</span>` : ""}` : ""}</button>`).join("")}${this.evSwitch()}</div>
      ${r.missing ? `<div class="alert">자료를 다 읽지 못한 판정입니다: ${obEsc(r.missing)}</div>` : ""}
      <div class="body${s.tab === "images" || s.tab === "docs" ? " fit" : ""}" role="tabpanel" data-keep="body-${s.tab}">${this["t_" + s.tab]()}</div>`;
    for (const [k, t, l] of keep) { const e = [...app.querySelectorAll("[data-keep]")].find(q => q.dataset.keep === k); if (e) { e.scrollTop = t; e.scrollLeft = l; } }
  }

  goBtn(where) {
    const name = String(where).replace(/ \(.*\)$/, "");
    return this.target(where) ? `<button type="button" class="go" data-act="go" data-where="${obEsc(where)}">${obEsc(name)} 보기</button>` : `<span class="muted">${obEsc(name)}</span>`;
  }
  // 대조 줄에는 다를 때만 두 값이 적혀 있다. 같을 때도 무엇끼리 견주었는지 보이게 서류와 상품 정보에서 가져온다
  pair(doc, c) {
    const d = this.docs.find(q => new RegExp(`서류 ${q.no}번(?!\\d)`).test(doc)), f = Object.fromEntries((d && d.fields) || []), i = Object.fromEntries(this.info);
    const at = {"상품 번호": ["서류에 적힌 상품 번호", "상품 번호 (서류 대조에 쓴 것)"], "제조사": ["제조·수입사", "제조사"], "판매자명": ["판매자", "판매자명"]}[c.what] || [];
    return [c.theirs || f[at[0]], c.mine || i[at[1]]];
  }
  itemHtml(it) {
    const match = (it.detail || []).map(obMatch).filter(Boolean), rest = (it.detail || []).filter(d => !obMatch(d));
    const cls = it.verdict === "APPROVE" ? "pass" : "hit", tone = {DROP: "bad", REJECT: "bad", HOLD: "warn", APPROVE: "ok"}[it.verdict] || "info";
    const quotes = obMerge(it.quotes).map(q => `<div class="quote"><div>“${obPaint(q.ctx, q.qs).replace(/<mark style="[^"]*">/g, `<mark class="${cls}">`)}”</div>${this.goBtn(q.where)}
      <div class="w">${obEsc(q.whys.join(", "))}</div></div>`).join("");
    return `<div class="item"><h4><span class="tagx t-${tone}">${OB_KO[it.verdict] || obEsc(it.verdict)}</span>${obEsc(it.type)}</h4><p class="r">${obEsc(it.reason)}</p>
      ${quotes || (it.point ? `<p>${obEsc(it.point)}</p>` : "") || obNoQuote(it)}
      ${match.map(m => `<div class="scroll"><table style="margin-top:8px"><tr><th>${obEsc(m.doc)} 대조</th><th style="width:25%">서류</th><th style="width:27%">상품 정보</th><th style="width:22%">결과</th></tr>${m.rows.map(c => [c, this.pair(m.doc, c)]).map(([c, p]) =>
        `<tr class="${c.tone === "bad" || c.tone === "warn" ? c.tone : ""}"><td>${obEsc(c.what)}</td><td>${obEsc(p[0] || "-")}</td><td>${obEsc(p[1] || "-")}</td><td><span class="note ${c.tone}" style="margin:0">${obEsc(c.state)}</span></td></tr>`).join("")}</table></div>`).join("")}
      ${rest.length ? `<details class="more"><summary>판단 과정 ${rest.length}줄</summary><ul>${rest.map(d => `<li>${obEsc(d)}</li>`).join("")}</ul></details>` : ""}</div>`;
  }

  t_sum() {
    const x = this.xv || this.x, items = x.items || [], passed = x.passed || [], asks = obAsks(items), na = x.types_na || [];
    const f = this.r.forest || {}, fo = this.s.ev === "forest", ov = this.x.verdict || this.r.final || "", ko = v => OB_KO[v] || v || "판정 없음";
    const both = this.evSwitch() ? `<section class="sec"><h3>판정 비교</h3><p>기존 도구 <b>${obEsc(ko(ov))}</b> · 신규 방식 <b>${obEsc(ko(f.final))}</b>${f.confidence != null ? ` (확신 ${Number(f.confidence).toFixed(2)})` : ""}${ov && f.final ? (ov === f.final ? " · 같음" : " · <b>다름</b>") : ""}</p>
      <p class="muted">지금 보는 쪽: ${fo ? "신규 방식" : "기존 도구"}${fo && f.route ? " · " + obEsc(f.route) : ""}${fo && f.need_human ? " · 사람 확인 필요" : ""}</p></section>` : "";
    const hitN = [...this.words.values()].filter(g => g.role === "hit").length;
    const stat = (tab, k, v) => `<button type="button" class="stat" data-act="tab" data-tab="${tab}"><span>${k}</span><b>${v}</b></button>`;
    const list = (title, a, tag, more) => a.length ? `<section class="sec"><h3>${title}</h3><${tag} class="asks">${a.map(t => `<li>${obEsc(t)}</li>`).join("")}</${tag}>${more || ""}</section>` : "";
    return `<div class="sum"><div>${both}
      <section class="sec"><h3>${items.length ? `걸린 이유 ${items.length}건` : passed.length ? "통과한 이유" : "걸린 항목 없음"}</h3>${(items.length ? items : passed).map(i => this.itemHtml(i)).join("") || `<p>${obEsc(x.scope || "검수 대상 유형에 해당하지 않습니다.")}</p>`}</section>
      ${items.length && passed.length ? `<section class="sec"><h3>통과한 유형 ${passed.length}건</h3>${passed.map(i => this.itemHtml(i)).join("")}</section>` : ""}</div>
      <aside>${list("셀러에게 요청할 것", asks.seller, "ol", `<p style="margin-top:10px"><button type="button" class="btn" data-act="copy">요청 문구 복사</button></p>`)}${list("사람이 확인할 것", asks.human, "ul")}
      <section class="sec"><h3>확인할 자료</h3>${stat("words", "걸린 문구", `${hitN}개`)}${stat("images", "이미지 (AI가 읽은 장수)", `${this.imgs.filter(i => i.read !== false).length} / ${this.imgs.length}`)}
        ${stat("docs", "구비서류 (AI가 읽은 건수)", `${this.docs.filter(d => d.read).length} / ${this.docs.length}`)}${stat("info", "고시·상세 글·속성", `${this.texts.length}개`)}</section>
      ${na.length ? `<section class="sec"><h3>해당 없는 유형 ${na.length}개</h3><p class="muted">${obEsc(na.join(", "))}</p></section>` : ""}</aside></div>`;
  }

  places() {   // 문구마다 어느 자료에 몇 번 나오는지
    const out = new Map(), put = (hits, where) => { for (const h of hits) { if (!out.has(h.g.key)) out.set(h.g.key, []); out.get(h.g.key).push([where, h.n]); } };
    put(this.find(this.name), "상품명");
    this.imgs.forEach(i => put(i.hits, i.label));
    this.docs.forEach(d => put(d.hits, `구비서류 ${d.no}번`));
    this.texts.forEach(t => put(t.hits, t.label));
    return out;
  }
  t_words() {
    const all = [...this.words.values()].sort((a, b) => OB_RANK[a.role] - OB_RANK[b.role]), at = this.places(), f = this.s.role;
    const list = all.filter(g => f === "all" || g.role === f);
    const flt = [["all", "전체"], ["hit", "걸린 문구"], ["pass", "통과한 문구"], ["seen", "검토만 함"]].map(([k, ko]) =>
      `<button type="button" data-act="role" data-v="${k}" aria-pressed="${f === k}">${ko} ${k === "all" ? all.length : all.filter(g => g.role === k).length}</button>`).join("");
    return `<section class="sec"><h3>어떤 문구가 왜 모니터링되었나</h3><div class="flt" style="margin-bottom:8px">${flt}</div>
      ${list.length ? `<div class="scroll"><table><tr><th style="width:24%">문구</th><th style="width:42%">검수유형과 사유</th><th>나온 곳</th></tr>${list.map(g => `<tr><td><mark class="${g.role}">${obEsc(g.q)}</mark></td>
        <td>${g.uses.map(u => `<div style="margin-bottom:3px"><span class="tagx t-${u.role}">${OB_ROLE[u.role]}</span> ${obEsc(obUse(u))}</div>`).join("")}</td>
        <td>${(at.get(g.key) || []).map(([w, n]) => `<div>${this.goBtn(w)}${n > 1 ? ` <span class="muted">${n}곳</span>` : ""}</div>`).join("") || `<span class="muted">원문에서 같은 글자를 찾지 못함 (AI가 정리한 말)</span>`}</td></tr>`).join("")}</table></div>`
      : `<p class="muted">${all.length ? "이 조건에 맞는 문구가 없습니다." : "문구로 걸린 것이 없습니다. 서류나 정보 때문에 나온 판정은 ‘요약’ 탭의 이유를 보세요."}</p>`}</section>`;
  }

  t_images() {
    const s = this.s, f = s.flt, cur = this.imgs[s.img], done = new Set();
    if (!cur) return `<section class="sec empty">이 상품에는 이미지가 없습니다.</section>`;
    const pick = {all: () => true, hit: i => i.hits.length, miss: i => i.read === false};
    const flt = [["all", "전체"], ["hit", "문구 있음"], ["miss", "못 읽음"]].map(([k, ko]) => `<button type="button" data-act="flt" data-v="${k}" aria-pressed="${f === k}">${ko} ${this.imgs.filter(pick[k]).length}</button>`).join("");
    const rows = this.imgs.map((i, n) => !pick[f](i) ? "" : `<button type="button" class="row" data-act="img" data-n="${n}" aria-current="${n === s.img}"><img class="thumb" loading="lazy" alt="" ${i.src ? `src="${obEsc(i.src)}"` : ""}>
      <span><strong>${obEsc(i.label)}</strong>${i.read === false ? `<span class="tagx t-bad">읽지 못함</span>` : this.countTag(i.hits)}${this.opened.has("i" + n) && n !== s.img ? `<span class="seenmark">열어 봄</span>` : ""}</span></button>`).join("");
    return this.legend() + `<div class="work"><div class="pane list"><div class="bar"><div class="flt">${flt}</div><span class="muted">${this.imgs.length}장 중 ${this.imgs.filter((_, n) => this.opened.has("i" + n)).length}장 열어 봄</span></div>
        <div class="fill" data-keep="imgs">${rows || `<p class="empty">해당하는 이미지가 없습니다.</p>`}</div></div>
      <div class="pane"><div class="bar"><b>${obEsc(cur.label)} 원본</b><button type="button" class="btn" data-act="step" data-d="-1">이전</button><button type="button" class="btn" data-act="step" data-d="1">다음</button>${cur.src ? `<button type="button" class="btn" data-act="zoom">크게 보기</button>` : ""}</div>
        <div class="fill orig" data-keep="orig-${s.img}">${cur.src ? `<img src="${obEsc(cur.src)}" alt="${obEsc(cur.label)} 원본" data-act="zoom">` : `<p class="empty">원본 주소가 없습니다.</p>`}</div></div>
      <div class="pane"><div class="bar"><b>AI가 읽은 글자와 걸린 문구</b>${cur.text ? `<span class="muted">${cur.text.length.toLocaleString()}자</span>` : ""}</div><div class="fill read" data-keep="read-${s.img}">
        ${cur.read === false ? `<div class="line l-bad">AI가 이 이미지를 읽지 못했습니다${cur.why ? ` (원인: ${obEsc(cur.why)})` : ""}. 판정에 쓰이지 않았으니 원본을 직접 확인하세요.</div>` : `<h4>이 이미지의 문구</h4>${this.hitList(cur.hits)}
        ${cur.storage ? `<h4>AI가 답한 보관방법</h4><div class="text">${this.paint(cur.storage, done)}</div>` : ""}
        ${(cur.seen || []).length ? `<h4>AI가 그림에서 본 것</h4><table>${cur.seen.map(([k, v]) => `<tr><th scope="row">${obEsc(k)}</th><td>${this.paint(v, done)}</td></tr>`).join("")}</table>` : ""}
        <h4>읽은 글자 전체</h4>${cur.text ? `<div class="text">${this.paint(cur.text, done)}</div>` : `<p class="muted">글자가 없는 이미지로 읽었습니다.</p>`}`}</div></div></div>`;
  }

  t_docs() {
    const s = this.s, d = this.docs[s.doc], done = new Set();
    if (!d) return `<section class="sec empty">셀러가 제출한 구비서류가 없습니다.</section>`;
    const url = obEsc(obDocUrl(this.r, d.no)), name = [d.label, d.name].filter(Boolean).join(" / ");
    const orig = d.type === "image" ? `<img src="${url}" alt="구비서류 ${d.no}번 원본" data-act="zoom">`
      : d.type === "pdf" ? `<iframe src="${url}#view=FitH" title="구비서류 ${d.no}번 원본"></iframe>` : `<p class="empty">화면에서 바로 볼 수 없는 형식입니다.<br><a href="${url}" target="_blank" rel="noopener">원본 내려받기</a></p>`;
    const shown = new Set((d.fields || []).map(f => f[0])), lost = Object.entries(d.flags).filter(([k, f]) => !shown.has(k) && f.tone === "bad");
    const rows = this.docs.map((q, n) => `<button type="button" class="row doc" data-act="doc" data-n="${n}" aria-current="${n === s.doc}"><span><strong>${q.no}번 ${obEsc(q.kind || "종류를 모름")}</strong>${this.docTags(q)}${this.opened.has("d" + n) && n !== s.doc ? `<span class="seenmark">열어 봄</span>` : ""}</span></button>`).join("");
    return this.legend() + `<div class="work"><div class="pane list"><div class="bar"><b>제출 서류</b><span class="muted">${this.docs.length}건 중 ${this.docs.filter((_, n) => this.opened.has("d" + n)).length}건 열어 봄</span></div><div class="fill" data-keep="docs">${rows}</div></div>
      <div class="pane"><div class="bar"><b>${d.no}번 ${obEsc(d.kind || "서류")} 원본${name ? `<br><span class="muted" style="font-weight:400">${obEsc(name)}</span>` : ""}</b>${d.type === "file" ? "" : `<button type="button" class="btn" data-act="zoom">크게 보기</button>`}<a class="btn" style="text-decoration:none;color:inherit" href="${url}" target="_blank" rel="noopener">새 창</a></div>
        <div class="fill orig" data-keep="dorig-${s.doc}">${orig}</div></div>
      <div class="pane"><div class="bar"><b>AI가 읽은 내용과 판단</b></div><div class="fill read" data-keep="dread-${s.doc}">
        <h4>이 서류의 판단</h4>${d.notes.map(n => `<div class="line l-${n.tone}">${obEsc(n.text)}</div>`).join("") || `<p class="muted">따로 문제로 본 것이 없습니다.</p>`}
        ${d.hits.length ? `<h4>이 서류의 문구</h4>${this.hitList(d.hits)}` : ""}
        <h4>읽은 항목</h4>${shown.size || lost.length ? `<table>${lost.map(([k, f]) => `<tr class="bad"><th scope="row">${obEsc(k)}</th><td><span class="muted">읽은 값 없음</span><span class="note bad">${obEsc(f.text)}</span></td></tr>`).join("")}${(d.fields || []).map(([k, v]) => {
          const f = d.flags[k];
          return `<tr class="${f && f.tone !== "ok" ? f.tone : ""}"><th scope="row">${obEsc(k)}</th><td><div class="text" style="line-height:1.65">${this.paint(v, done)}</div>${f ? `<span class="note ${f.tone}">${obEsc(f.text)}</span>` : ""}</td></tr>`;
        }).join("")}</table>` : `<p class="muted">읽은 항목이 없습니다. 원본을 직접 확인하세요.</p>`}</div></div></div>`;
  }

  t_info() {
    const done = new Set(), isN = t => /^고시정보/.test(t.label), notice = this.texts.filter(isN), info = this.info.length ? this.info : [["상품명", this.name]];
    const row = (k, v, loc) => `<tr data-loc="${obEsc(loc)}"><th scope="row">${obEsc(k)}</th><td><div class="text">${this.paint(v, done)}</div></td></tr>`;
    return this.legend() + `<section class="sec"><h3>상품 정보</h3><table>${info.map(([k, v]) => row(k, v, k)).join("")}</table></section>
      <section class="sec"><h3>상품정보제공고시 ${notice.length}항목</h3>${notice.length ? `<table>${notice.map(t => row((t.label.match(/'(.*)'/) || [])[1] || t.label, t.text, t.label)).join("")}</table>` : `<p class="muted">고시정보가 없습니다.</p>`}</section>
      ${this.texts.filter(t => !isN(t)).map(t => `<section class="sec" data-loc="${obEsc(t.label)}"><h3>${obEsc(t.label)}</h3><div class="text">${this.paint(t.text, done)}</div></section>`).join("")}`;
  }

  t_types() {
    const x = this.x, notes = this.r.notes || [], ko = Object.assign({NA: "해당 없음"}, OB_KO);
    const tone = {DROP: "bad", REJECT: "bad", HOLD: "warn", APPROVE: "ok", NA: "info"}, rank = {DROP: 0, REJECT: 1, HOLD: 2, APPROVE: 3, NA: 4};
    const rows = [...(this.r.checks || [])].sort((a, b) => rank[a.verdict || "NA"] - rank[b.verdict || "NA"]).map(c => {
      const v = c.verdict || "NA", its = [...(x.items || []), ...(x.passed || [])].filter(i => i.check === c.check);
      const why = its.length ? its.map(i => i.reason) : v === "NA" ? [notes.find(n => String(n).startsWith(`${c.name} 대상 아님`)) || String(c.why_not || "이 유형으로 볼 신호가 없음").replace(/^확인한 신호 모두 아님: /, "찾아봤지만 해당하는 신호가 없음: ")] : (c.findings || []).map(f => f.message);
      const ws = [...this.words.values()].flatMap(g => { const u = g.uses.find(q => q.check === c.check); return u ? [`<mark class="${u.role}" title="${obEsc(u.why)}">${obEsc(g.q)}</mark>`] : []; });
      return `<tr><td><b>${obEsc(c.name)}</b></td><td><span class="tagx t-${tone[v]}">${ko[v] || obEsc(v)}</span></td><td>${why.map(w => `<div>${obEsc(w)}</div>`).join("")}</td><td>${ws.join(" ") || `<span class="muted">없음</span>`}</td></tr>`;
    }).join("");
    return `<section class="sec"><h3>검수유형별 판정</h3><div class="scroll"><table><tr><th style="width:150px">검수유형</th><th style="width:84px">판정</th><th>이유</th><th style="width:26%">살펴본 문구</th></tr>${rows}</table></div></section>
      ${notes.length ? `<section class="sec"><h3>판정 메모 전체</h3><ul class="asks">${notes.map(n => `<li>${obEsc(n)}</li>`).join("")}</ul></section>` : ""}`;
  }

  // 신규 방식(숲 보기)이 같은 상품을 어떻게 보고 판정했는지. 기존 판정과 나란히 보기만 한다 (수정 180)
  t_forest() {
    const f = this.r.forest || {}, old = this.x.verdict || this.r.final || "", tone = {DROP: "bad", REJECT: "bad", HOLD: "warn", APPROVE: "ok", NA: "info"};
    const tag = v => `<span class="tagx t-${tone[v] || "info"}">${obEsc(OB_KO[v] || (v === "NA" ? "대상 아님" : v) || "-")}</span>`;
    if (!f.final) return `<section class="sec"><h3>신규 방식</h3><p class="note bad">신규 방식으로 판정하지 못했습니다: ${obEsc(f.error || "까닭 모름")}</p></section>`;
    const types = f.types || [], on = types.filter(t => t.verdict !== "NA"), na = types.filter(t => t.verdict === "NA");
    const ck = {ok: ["ok", "맞음"], bad: ["bad", "문제"], unknown: ["warn", "확인 못 함"]};
    const item = t => {
      const quotes = (t.quotes || []).map(q => `<div class="quote"><div>“<mark class="${t.verdict === "APPROVE" ? "pass" : "hit"}">${obEsc(q.q)}</mark>”</div>${this.target(q.where)
        ? `<button type="button" class="go" data-act="go" data-ev="forest" data-where="${obEsc(q.where)}">${obEsc(q.where)} 보기</button>` : `<span class="muted">${obEsc(q.where)}</span>`}</div>`).join("");
      const checks = (t.checks || []).length ? `<div class="scroll"><table style="margin-top:8px"><tr><th>서류 점검</th><th style="width:90px">결과</th><th style="width:45%">본 것</th></tr>${t.checks.map(c =>
        `<tr class="${c.state === "bad" ? "bad" : c.state === "unknown" ? "warn" : ""}"><td>${obEsc(c.item)}</td><td><span class="note ${ck[c.state][0]}" style="margin:0">${ck[c.state][1]}</span></td><td>${obEsc(c.note)}</td></tr>`).join("")}</table></div>` : "";
      return `<div class="item"><h4>${tag(t.verdict)}${obEsc(t.name)}</h4><p class="r">${obEsc(t.reason)}</p>${quotes}${checks}
        ${t.ask ? `<p class="note warn">셀러에게 요청: ${obEsc(t.ask)}</p>` : ""}${t.ref ? `<p class="muted">따른 기준: ${obEsc(t.ref)}</p>` : ""}</div>`;
    };
    const sets = (f.doc_sets || []).map(d => `<li><b>${obEsc(d.kind)}</b> ${(d.files || []).map(n => `서류 ${obEsc(n)}번`).join(" + ")}${(d.files || []).length > 1 ? " → 한 통으로 봄" : ""}${d.note ? ` <span class="muted">${obEsc(d.note)}</span>` : ""}</li>`).join("");
    const p = f.confidence, first = f.first;
    return `<div class="sum"><div>
      <section class="sec"><h3>판정 비교</h3><table><tr><th scope="row">기존 도구</th><td>${tag(old)}</td></tr><tr><th scope="row">신규 방식</th><td>${tag(f.final)}
        ${old && old !== f.final ? ` <span class="note warn" style="margin:0">기존 도구와 다름</span>` : ""}</td></tr></table>
        <p class="muted" style="margin-top:8px">화면 맨 위 판정은 기존 도구 것입니다. 신규 방식은 나란히 보기만 합니다.</p></section>
      <section class="sec"><h3>이 상품을 이렇게 봤습니다</h3><p>${obEsc(f.product || "-")}</p>${(f.parts || []).length ? `<p class="muted">구성품: ${obEsc(f.parts.join(", "))}</p>` : ""}
        ${sets ? `<h4 style="margin-top:10px">서류 묶음</h4><ul class="asks">${sets}</ul>` : ""}</section>
      <section class="sec"><h3>검수유형별 판정 ${on.length}건</h3>${on.map(item).join("") || `<p class="muted">대상인 검수유형이 없습니다.</p>`}</section></div>
      <aside><section class="sec"><h3>확신</h3><table><tr><th scope="row">맞을 확률</th><td>${p == null ? "-" : obEsc(p.toFixed(2))}</td></tr><tr><th scope="row">경로</th><td>${obEsc(f.route || "-")}</td></tr>
        ${first ? `<tr><th scope="row">처음 판정</th><td>${tag(first.final)} ${obEsc((first.confidence ?? 0).toFixed(2))}</td></tr>` : ""}<tr><th scope="row">이 상품 AI 비용</th><td>${obEsc(f.cost_text || "-")}</td></tr></table>
        ${f.need_human ? `<p class="note warn">AI가 판정을 확신하지 못했습니다. 사람이 확인해 주세요.</p>` : ""}</section>
      ${(f.notes || []).length ? `<section class="sec"><h3>검산에서 고친 것</h3><ul class="asks">${f.notes.map(n => `<li>${obEsc(n)}</li>`).join("")}</ul></section>` : ""}
      ${(f.refs || []).length ? `<section class="sec"><h3>찾아본 참고자료</h3><ul class="asks">${f.refs.map(n => `<li>${obEsc(n)}</li>`).join("")}</ul></section>` : ""}
      ${na.length ? `<section class="sec"><h3>대상 아닌 유형 ${na.length}개</h3><ul class="asks">${na.map(t => `<li><b>${obEsc(t.name)}</b> <span class="muted">${obEsc(t.reason)}</span></li>`).join("")}</ul></section>` : ""}</aside></div>`;
  }

  // ---- 움직이기 ----
  target(where) {
    const w = String(where || ""), img = this.imgs.findIndex(i => i.label === w), no = (w.match(/^구비서류 (\d+)번/) || [])[1];
    if (img >= 0) return {tab: "images", img};
    if (no) { const doc = this.docs.findIndex(d => String(d.no) === no); return doc >= 0 ? {tab: "docs", doc} : null; }
    return w === "상품명" || this.texts.some(t => t.label === w) ? {tab: "info", loc: w} : null;
  }
  go(where) {
    const t = this.target(where), root = this.shadowRoot;
    if (!t) return false;
    this.s.tab = t.tab;
    if (t.img >= 0) { this.s.img = t.img; this.s.flt = "all"; }
    if (t.doc >= 0) this.s.doc = t.doc;
    this.draw();
    if (!this.classList.contains("full")) this.scrollIntoView({block: "start"});
    this.flash(t.loc ? [...root.querySelectorAll("[data-loc]")].find(e => e.dataset.loc === t.loc) : root.querySelector(".read .hits") || root.querySelector(".read"));
    return true;
  }
  flash(el, block) {
    if (!el) return;
    el.scrollIntoView({block: block || "nearest"});
    el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash");
  }
  full(on) {
    this.classList.toggle("full", on);
    document.documentElement.style.overflow = on ? "hidden" : "";
    const b = this.shadowRoot.querySelector("[data-act=full]");
    if (b) b.textContent = on ? "전체 화면 닫기" : "전체 화면으로 보기";
  }
  step(d) {
    const k = this.s.tab === "docs" ? "doc" : "img", n = (k === "doc" ? this.docs : this.imgs).length;
    if (!n) return;
    this.s[k] = (this.s[k] + d + n) % n;
    if (k === "img") this.s.flt = "all";
    this.draw();
    this.shadowRoot.querySelector(".row[aria-current=true]").scrollIntoView({block: "nearest", inline: "nearest"});
  }
  zoom() {
    const docs = this.s.tab === "docs", list = docs ? this.docs.filter(d => d.type !== "file") : this.imgs.filter(i => i.src);
    window.obZoomOpen(list.map(i => docs ? {src: obDocUrl(this.r, i.no), kind: i.type, title: `구비서류 ${i.no}번 ${i.kind || ""}`} : {src: i.src, kind: "image", title: i.label}),
      list.indexOf(docs ? this.docs[this.s.doc] : this.imgs[this.s.img]));
  }
  click(e) {
    const b = e.target.closest("[data-act]");
    if (!b) return;
    const a = b.dataset.act, s = this.s, root = this.shadowRoot;
    const set = (k, v, sel) => { s[k] = v; this.draw(); const t = root.querySelector(sel); if (t) t.focus({preventScroll: true}); };   // 다시 그려도 초점을 잃지 않게
    if (a === "tab") set("tab", b.dataset.tab, ".tab[aria-selected=true]");
    else if (a === "img") set("img", +b.dataset.n, ".row[aria-current=true]");
    else if (a === "doc") set("doc", +b.dataset.n, ".row[aria-current=true]");
    else if (a === "flt") set("flt", b.dataset.v, ".flt [aria-pressed=true]");
    else if (a === "role") set("role", b.dataset.v, ".flt [aria-pressed=true]");
    else if (a === "ev") { this.index(b.dataset.v); set("ev", b.dataset.v, "[data-act=ev][aria-pressed=true]"); }
    else if (a === "go") { if (b.dataset.ev && s.ev !== b.dataset.ev) { s.ev = b.dataset.ev; this.index(s.ev); } this.go(b.dataset.where); }
    else if (a === "step") { this.step(+b.dataset.d); root.querySelector(`[data-act=step][data-d="${b.dataset.d}"]`).focus({preventScroll: true}); }
    else if (a === "zoom") this.zoom();
    else if (a === "full") this.full(!this.classList.contains("full"));
    else if (a === "copy") obCopy(b, obAsks((this.xv || this.x).items || []).seller.map((t, i) => `${i + 1}. ${t}`).join("\n"));
    else if (a === "jump") this.flash([...root.querySelectorAll(".text mark, .read td mark")].find(k => k.dataset.key === b.dataset.key), "center");   // 글자 속 그 자리로
  }
  key(e) {
    if (e.target.tagName === "INPUT" || e.altKey || e.ctrlKey || e.metaKey || window.obZoomIsOpen()) return;
    const root = this.shadowRoot, d = {ArrowRight: 1, ArrowLeft: -1}[e.key];
    if (e.key === "Escape" && this.classList.contains("full")) this.full(false);
    else if (d && e.target.classList.contains("tab")) {
      const tabs = this.tabs(), at = tabs.findIndex(t => t[0] === this.s.tab);
      this.s.tab = tabs[(at + d + tabs.length) % tabs.length][0];
      this.draw();
      root.querySelector(".tab[aria-selected=true]").focus();
    } else if (d && (this.s.tab === "images" || this.s.tab === "docs")) { this.step(d); root.querySelector(".row[aria-current=true]").focus({preventScroll: true}); }
    else return;
    e.preventDefault();
  }
});

// ---- 눌러서 크게 보기 ----
// 이 파일을 넣기만 하면 화면의 모든 그림(<img>)이 눌러서 크게 보기가 된다. 따로 부를 함수는 없다.
//   그림을 누름 → 화면 가득 열림 → 다시 누르면 그 자리가 더 커짐 (최대 8배). 끌면 이동. Ctrl+휠·+·- 로 확대·축소.
//   ← → 로 앞뒤 그림, Esc 로 닫기. 빼고 싶은 그림에는 data-ob-nozoom 을 붙인다.
//   작은 그림(썸네일)을 보여 주고 큰 원본이 따로 있으면 <img data-full="원본 주소"> 로 알려 준다.
(function obZoomInstall() {
  if (typeof document === "undefined" || window.__obZoom) return;
  window.__obZoom = true;
  const MAX = 8, MIN = 0.1, STEP = 1.5;
  let box, stage, img, frame, pct, cap, scale = 1, list = [], at = -1, drag = null, moved = false;

  const css = document.createElement("style");
  css.textContent = `img:not([data-ob-nozoom]){cursor:zoom-in}
#ob-zoom{position:fixed;inset:0;z-index:2147483000;background:rgba(15,23,42,.93);display:none;color:#fff;font:14px/1.4 system-ui,sans-serif}
#ob-zoom .ob-bar{position:absolute;top:0;left:0;right:0;height:46px;display:flex;align-items:center;gap:6px;padding:0 10px;background:#0f172a}
#ob-zoom .ob-bar button{background:#334155;color:#fff;border:0;border-radius:4px;padding:6px 11px;font-size:14px;cursor:pointer}
#ob-zoom .ob-bar button:hover{background:#475569}
#ob-zoom .ob-cap{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#cbd5e1}
#ob-zoom .ob-pct{min-width:52px;text-align:center}
#ob-zoom .ob-stage{position:absolute;top:46px;left:0;right:0;bottom:0;overflow:auto;text-align:center}
#ob-zoom .ob-stage img{display:block;margin:0 auto;max-width:none;background:#fff;cursor:zoom-in;user-select:none}
#ob-zoom .ob-stage img.ob-max{cursor:grab}
#ob-zoom .ob-stage iframe{width:100%;height:100%;border:0;background:#fff}`;
  (document.head || document.documentElement).appendChild(css);

  function build() {
    box = document.createElement("div");
    box.id = "ob-zoom";
    box.innerHTML = `<div class="ob-bar"><span class="ob-cap"></span>
      <button data-a="prev" title="앞 그림 (←)">‹</button><button data-a="next" title="다음 그림 (→)">›</button>
      <button data-a="out" title="축소 (-)">−</button><span class="ob-pct"></span><button data-a="in" title="확대 (+)">+</button>
      <button data-a="fit" title="폭에 맞춤 (0)">폭 맞춤</button><button data-a="one" title="원래 크기 (1)">100%</button>
      <button data-a="tab">새 탭</button><button data-a="close" title="닫기 (Esc)">닫기 ✕</button></div>
      <div class="ob-stage"><img data-ob-nozoom alt=""><iframe title="원본"></iframe></div>`;
    document.body.appendChild(box);
    stage = box.querySelector(".ob-stage"); img = stage.querySelector("img"); frame = stage.querySelector("iframe");
    pct = box.querySelector(".ob-pct"); cap = box.querySelector(".ob-cap");
    box.querySelector(".ob-bar").addEventListener("click", e => {
      const a = e.target.dataset && e.target.dataset.a;
      if (a === "close") close();
      else if (a === "in") zoom(scale * STEP);
      else if (a === "out") zoom(scale / STEP);
      else if (a === "fit") zoom(fit());
      else if (a === "one") zoom(1);
      else if (a === "prev") step(-1);
      else if (a === "next") step(1);
      else if (a === "tab") window.open(frame.style.display === "none" ? img.src : frame.src, "_blank", "noopener");
    });
    img.addEventListener("load", () => { zoom(Math.min(1, fit())); stage.scrollTop = 0; });
    img.addEventListener("dragstart", e => e.preventDefault());
    img.addEventListener("mousedown", e => { drag = {x: e.clientX, y: e.clientY, l: stage.scrollLeft, t: stage.scrollTop}; moved = false; e.preventDefault(); });
    window.addEventListener("mousemove", e => {
      if (!drag) return;
      if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) > 4) moved = true;
      stage.scrollLeft = drag.l - (e.clientX - drag.x); stage.scrollTop = drag.t - (e.clientY - drag.y);
    });
    window.addEventListener("mouseup", e => {
      if (!drag) return;
      drag = null;
      if (!moved && e.target === img) zoom(scale * STEP, e.clientX, e.clientY);  // 끌지 않고 눌렀으면 그 자리를 키운다
    });
    stage.addEventListener("click", e => { if (e.target === stage) close(); });
    stage.addEventListener("wheel", e => {
      if (!e.ctrlKey || frame.style.display !== "none") return;
      e.preventDefault();
      zoom(scale * (e.deltaY < 0 ? 1.2 : 1 / 1.2), e.clientX, e.clientY);
    }, {passive: false});
  }

  function fit() { return img.naturalWidth ? (stage.clientWidth - 24) / img.naturalWidth : 1; }

  // 확대 비율을 바꾼다. (cx, cy)는 화면에서 그대로 있어야 할 점. 없으면 보이는 곳의 가운데
  function zoom(next, cx, cy) {
    if (!img.naturalWidth) return;
    next = Math.max(MIN, Math.min(MAX, next));
    const r = stage.getBoundingClientRect(), ir = img.getBoundingClientRect();
    const px = (cx ?? r.left + r.width / 2), py = (cy ?? r.top + r.height / 2);
    const fx = ir.width ? (px - ir.left) / ir.width : 0.5, fy = ir.height ? (py - ir.top) / ir.height : 0;
    scale = next;
    img.style.width = Math.round(img.naturalWidth * scale) + "px";
    img.classList.toggle("ob-max", scale >= MAX);
    pct.textContent = Math.round(scale * 100) + "%";
    const nr = img.getBoundingClientRect();
    stage.scrollLeft += nr.left + fx * nr.width - px;
    stage.scrollTop += nr.top + fy * nr.height - py;
  }

  function show(item) {
    if (!box) build();
    const pdf = item.kind === "pdf";
    img.style.display = pdf ? "none" : "block";
    frame.style.display = pdf ? "block" : "none";
    for (const a of ["out", "in", "fit", "one"]) box.querySelector(`[data-a=${a}]`).style.display = pdf ? "none" : "";
    pct.style.display = pdf ? "none" : "";
    for (const a of ["prev", "next"]) box.querySelector(`[data-a=${a}]`).style.display = list.length > 1 ? "" : "none";
    cap.textContent = (list.length > 1 ? `${at + 1} / ${list.length}  ` : "") + (item.title || "");
    if (pdf) { frame.src = item.src; img.removeAttribute("src"); }
    else { frame.removeAttribute("src"); img.style.width = ""; img.src = item.src; }
    box.style.display = "block";
    document.documentElement.style.overflow = "hidden";
  }

  function step(d) {
    if (list.length < 2) return;
    at = (at + d + list.length) % list.length;
    show(list[at]);
  }

  function close() {
    if (!box) return;
    box.style.display = "none";
    img.removeAttribute("src"); frame.removeAttribute("src");
    document.documentElement.style.overflow = document.querySelector("ob-review.full") ? "hidden" : "";
  }

  function itemOf(el) {
    if (el.tagName === "IMG") {
      return {el, src: el.dataset.full || el.currentSrc || el.src, kind: "image", title: el.dataset.obTitle || el.alt || el.title || ""};
    }
    return {el, src: el.dataset.obOpen, kind: el.dataset.obKind || "image", title: el.dataset.obTitle || el.textContent.trim()};
  }

  function usable(el) {
    if (el.closest("#ob-zoom")) return false;
    if (el.tagName !== "IMG") return true;
    if (el.hasAttribute("data-ob-nozoom") || !(el.dataset.full || el.currentSrc || el.src)) return false;
    return Math.max(el.naturalWidth, el.width) >= 80 || !!el.dataset.full;  // 아이콘 같은 아주 작은 그림은 뺀다
  }

  window.obZoomOpen = (items, i) => { list = items; at = Math.max(0, i || 0); if (list[at]) show(list[at]); };
  window.obZoomIsOpen = () => !!box && box.style.display === "block";

  document.addEventListener("click", e => {
    const el = e.target.closest && e.target.closest("img, [data-ob-open]");
    if (!el || !usable(el) || e.ctrlKey || e.metaKey || e.shiftKey) return;
    e.preventDefault(); e.stopPropagation();
    const all = [...document.querySelectorAll("img, [data-ob-open]")].filter(usable);
    list = all.map(itemOf);
    at = all.indexOf(el);
    show(list[at]);
  }, true);

  document.addEventListener("keydown", e => {
    if (!box || box.style.display !== "block") return;
    const k = e.key;
    if (k === "Escape") close();
    else if (k === "ArrowLeft") step(-1);
    else if (k === "ArrowRight") step(1);
    else if (frame.style.display !== "none") return;
    else if (k === "+" || k === "=") zoom(scale * STEP);
    else if (k === "-") zoom(scale / STEP);
    else if (k === "0") zoom(fit());
    else if (k === "1") zoom(1);
    else return;
    e.preventDefault();
  });
})();

// ---- 스스로 붙기 ----
// 이 파일이 화면에 들어 있기만 하면, 화면 코드를 고치지 않아도
//   1) 서버에서 받은 판정 결과(explain이 든 JSON)를 알아채서
//   2) '판정 이유' 카드를 판정 결과 자리 위에 끼우고
//   3) 화면에 보이는 글자 중 판정 근거 문구를 노란색으로 칠한다.
// 화면이 obReason·obMark를 이미 직접 부르고 있으면 그 부분은 건드리지 않는다 (카드는 하나만, 칠한 곳은 건너뜀).
// 끄려면 이 파일보다 앞에서 window.OB_AUTO = false. 직접 넘기려면 obAuto(result).
(function obAutoInstall() {
  if (typeof document === "undefined" || window.__obAuto) return;
  window.__obAuto = true;
  let cur = null, timer = 0, busy = false, obs = null;

  function findResults(v, out, depth) {
    if (!v || typeof v !== "object" || depth > 6) return out;
    if (!Array.isArray(v) && v.explain && typeof v.explain === "object" && Array.isArray(v.explain.items)) { out.push(v); return out; }
    for (const k in v) { if (out.length > 1) break; findResults(v[k], out, depth + 1); }
    return out;
  }
  function take(data) {
    const found = findResults(data, [], 0);
    if (found.length === 1) { cur = found[0]; later(); }   // 여러 건이 한꺼번에 오는 목록 응답은 단건 화면이 아니므로 넘어간다
  }
  window.obAuto = function (result) { cur = result || null; later(); };

  function later() { clearTimeout(timer); timer = setTimeout(apply, 150); }

  function ownText(el) {
    let s = "";
    for (const n of el.childNodes) if (n.nodeType === 3) s += n.nodeValue;
    return s;
  }
  function anchor() {   // 카드를 끼울 자리: '유형별 판정 결과' 제목이 든 칸 바로 앞. 없으면 '최종 판정'이 든 칸 바로 뒤
    const all = [...document.body.querySelectorAll("h1,h2,h3,h4,h5,summary,legend,div,span,b,strong,p,th")];
    for (const [word, where] of [["유형별 판정", "before"], ["최종 판정", "after"], ["최종판정", "after"]]) {
      const el = all.find(e => !e.closest("[data-ob-reason],#ob-zoom") && ownText(e).includes(word) && e.offsetParent !== null);
      if (el) return {el: el.closest(".card,section,fieldset") || el, where};
    }
    // 자리를 못 찾으면 화면 맨 위에 둔다 (이유가 아예 안 보이는 것보다 낫다)
    const top = document.querySelector("main,#result,#content,.container") || document.body;
    return {el: top, where: "first"};
  }
  function style() {   // 칠한 글자 뒤에 까닭을 작은 글자로 붙인다 (글자 자체는 바꾸지 않아 복사·지우기에 영향 없음)
    if (document.getElementById("ob-mark-style")) return;
    const st = document.createElement("style");
    st.id = "ob-mark-style";
    st.textContent = `mark[data-ob-why]::after{content:" ← " attr(data-ob-why);font-size:.82em;font-weight:600;font-family:sans-serif;color:#b45309;`
      + `background:#fff7ed;border:1px solid #fed7aa;border-radius:3px;padding:0 3px;margin:0 2px;white-space:normal}`
      + `mark[data-ob-ok][data-ob-why]::after{color:#3f6212;background:#f7fee7;border-color:#d9f99d}`;
    document.head.appendChild(st);
  }
  function unpaint() {
    for (const m of document.querySelectorAll("mark[data-ob-auto]")) {
      const p = m.parentNode;
      if (!p) continue;
      p.replaceChild(document.createTextNode(m.textContent), m);
      p.normalize();
    }
  }
  function paint(rx, info) {
    info = info || new Map();
    const skip = "script,style,textarea,input,select,option,mark,ob-review,#ob-zoom,[contenteditable]";
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode: n => (n.nodeValue.length < 2 || !n.parentElement || n.parentElement.closest(skip)) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT});
    const nodes = [], labeled = new Set();
    for (let n = walker.nextNode(); n; n = walker.nextNode()) nodes.push(n);
    for (const n of nodes) {
      const s = n.nodeValue;
      rx.lastIndex = 0;
      const hits = [...s.matchAll(rx)];
      if (!hits.length) continue;
      const frag = document.createDocumentFragment();
      let at = 0;
      for (const m of hits) {
        if (m.index > at) frag.appendChild(document.createTextNode(s.slice(at, m.index)));
        const mk = document.createElement("mark");
        mk.setAttribute("data-ob-auto", "");
        const key = obKey(m[0]), it = info.get(key), why = obWhy(it);
        mk.setAttribute("data-ob-key", key);
        mk.setAttribute("style", it && it.verdict === "APPROVE" ? OB_MARK_OK : OB_MARK);
        if (it && it.verdict === "APPROVE") mk.setAttribute("data-ob-ok", "");
        if (why) {
          mk.title = why + (it.where ? " (" + it.where + ")" : "");
          if (!document.querySelector(`mark[data-ob-why][data-ob-key="${CSS.escape(key)}"]`) && !labeled.has(key)) {
            mk.setAttribute("data-ob-why", why);   // 까닭 글자는 문구마다 처음 한 곳에만. 나머지는 마우스를 올리면 보인다
            labeled.add(key);
          }
        }
        mk.textContent = m[0];
        frag.appendChild(mk);
        at = m.index + m[0].length;
      }
      if (at < s.length) frag.appendChild(document.createTextNode(s.slice(at)));
      const host = n.parentNode;
      host.replaceChild(frag, n);
      // 접혀 있는 글자 안에 근거가 있으면 펼쳐 둔다
      for (let d = host; d; d = d.parentElement) if (d.tagName === "DETAILS") d.open = true;
    }
  }
  function apply() {
    if (busy || window.OB_AUTO === false || !document.body) return;
    busy = true;
    if (obs) obs.disconnect();
    try {
      const mine = document.querySelector("[data-ob-reason][data-ob-auto]");
      if (!cur) { if (mine) mine.remove(); unpaint(); return; }
      const others = [...document.querySelectorAll("[data-ob-reason]")].filter(e => e !== mine);
      if (others.length) { if (mine) mine.remove(); }          // 화면이 직접 그린 카드가 있으면 내 것은 치운다
      else if (!mine || mine.__obResult !== cur) {
        if (mine) mine.remove();
        const a = anchor();
        if (a) {
          const box = document.createElement("div");
          box.innerHTML = obReason(cur);
          const card = box.firstElementChild;
          if (card) {
            card.setAttribute("data-ob-auto", "");
            card.__obResult = cur;
            a.el.insertAdjacentElement({before: "beforebegin", after: "afterend", first: "afterbegin"}[a.where], card);
          }
        }
      }
      const rx = obRegex(obMarksOf(cur));
      if (document.querySelector("mark[data-ob-auto]") && document.body.__obPainted !== cur) unpaint();
      document.body.__obPainted = cur;
      style();
      if (rx) paint(rx, obInfoOf(cur));
    } catch (e) {
      console.warn("판정 이유 자동 표시 실패:", e);
    } finally {
      busy = false;
      watch();
    }
  }
  function watch() {
    if (!obs) obs = new MutationObserver(() => { if (cur) later(); });
    obs.observe(document.body, {childList: true, subtree: true, characterData: true});
  }

  // 서버 응답 엿보기: fetch 와 XMLHttpRequest 둘 다. 원래 동작은 바꾸지 않는다
  if (window.fetch) {
    const orig = window.fetch;
    window.fetch = function () {
      const p = orig.apply(this, arguments);
      p.then(r => { try { if ((r.headers.get("content-type") || "").includes("json")) r.clone().json().then(take, () => {}); } catch (e) {} }, () => {});
      return p;
    };
  }
  if (window.XMLHttpRequest) {
    const send = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.send = function () {
      this.addEventListener("load", () => {
        try {
          if (this.responseType === "json") take(this.response);
          else if ((!this.responseType || this.responseType === "text") && /^\s*[\[{]/.test(this.responseText || "")) take(JSON.parse(this.responseText));
        } catch (e) {}
      });
      return send.apply(this, arguments);
    };
  }
  if (document.body) watch(); else document.addEventListener("DOMContentLoaded", watch);
})();
