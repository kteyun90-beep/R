// 단건 검수 화면에 붙이는 부품: 판정 이유 카드와 노란색 표시.
// 판정 결과(result)에 explain이 들어 있어야 한다 (파이썬 쪽에서 explain.attach(result, product) 한 줄).
//   obReason(result)                 판정 이유 카드: 걸린 유형 · 이유 · 근거 문구 · 위치 · 필요한 조치
//   obMark(글자, result)             글자를 HTML로 바꾸면서 판정 이유가 된 문구에 노란색을 칠한다
//   obHas(글자, result)              그 글자 안에 근거 문구가 있으면 true (접힌 글자를 펼쳐 둘 때)
//   obFound(result, "구비서류 2번")   그 서류·이미지에서 나온 근거 문구 목록 (요약에는 안 보이는 원문 문구)
// 상품 글자는 판매자가 쓴 것이라 모두 HTML 특수문자를 바꿔서 넣는다.

const OB_COLOR = {DROP: "#dc2626", REJECT: "#ea580c", HOLD: "#ca8a04", APPROVE: "#16a34a"};
const OB_KO = {DROP: "등록불가", REJECT: "반려", HOLD: "보류", APPROVE: "승인"};
const OB_MARK = "background:#fde047;color:#111;padding:0 2px;border-radius:2px;font-weight:700";

function obEsc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
}

// 띄어쓰기·쉼표·줄바꿈이 달라도 찾도록, 글자와 숫자 사이의 기호를 건너뛰는 정규식을 만든다
function obRegex(marks) {
  const gap = "[^\\p{L}\\p{N}]{0,4}";
  const parts = [...new Set(marks || [])].sort((a, b) => b.length - a.length).map(m => {
    const chars = [...String(m)].filter(c => /[\p{L}\p{N}]/u.test(c));
    if (chars.length < 2) return "";
    return (/^[-−–~<≤]\d/.test(m) ? "[-−–~<≤]?" : "") + chars.join(gap);
  }).filter(Boolean);
  return parts.length ? new RegExp(parts.join("|"), "giu") : null;
}

function obMarksOf(result) { return ((result || {}).explain || {}).marks || []; }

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
  return `<div style="margin:3px 0"><span style="color:#64748b">${obEsc(q.where)}</span>`
    + (q.why ? ` <span style="color:#94a3b8">(${obEsc(q.why)})</span>` : "")
    + `<br>“${obPaint(q.ctx || q.q, [q.q])}”</div>`;
}

function obFound(result, place) {
  const seen = new Set(), x = (result || {}).explain || {};
  const list = (x.items || []).flatMap(i => i.quotes || []).filter(q =>
    (q.where === place || String(q.where).startsWith(place + " ")) && !seen.has(q.q) && seen.add(q.q));
  return list.length ? `<div style="font-size:.85rem;margin-top:4px"><b>판정 근거:</b>${list.map(obQuote).join("")}</div>` : "";
}

function obItem(it, ok) {
  const row = (k, v) => v ? `<tr><th style="width:90px;white-space:nowrap;vertical-align:top">${k}</th><td>${v}</td></tr>` : "";
  const color = OB_COLOR[it.verdict] || "#64748b";
  return `<div style="border-left:4px solid ${color};padding:2px 0 2px 10px;margin:.6rem 0">
    <div style="font-weight:700"><span style="color:${color}">${OB_KO[it.verdict] || obEsc(it.verdict)}</span> · ${obEsc(it.type)}</div>
    <table>${row("이유", obEsc(it.reason))}${row("근거 문구", (it.quotes || []).map(obQuote).join(""))}
    ${ok ? "" : row("필요한 조치", `<b>${obEsc(it.action)}</b>`)}${row("참고", (it.detail || []).map(d => `<div style="color:#64748b">${obEsc(d)}</div>`).join(""))}</table></div>`;
}

function obReason(result) {
  const x = (result || {}).explain;
  if (!x) return "";
  const items = x.items || [], passed = x.passed || [];
  let html = `<div class="card"><h3>판정 이유</h3>`;
  if (result.missing) html += `<div style="color:#b45309;font-size:.85rem">못 읽은 자료: ${obEsc(result.missing)}</div>`;
  html += items.map(i => obItem(i, false)).join("");
  if (!items.length) html += `<div style="font-size:.9rem">걸린 항목이 없습니다.</div>`;
  if (passed.length) {
    html += `<details ${items.length ? "" : "open"}><summary style="cursor:pointer;font-size:.85rem">통과한 유형 ${passed.length}개의 이유</summary>`
      + passed.map(i => obItem(i, true)).join("") + `</details>`;
  }
  return html + `</div>`;
}
