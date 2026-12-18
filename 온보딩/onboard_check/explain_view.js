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

function obItem(it, ok) {
  const row = (k, v) => v ? `<tr><th style="width:90px;white-space:nowrap;vertical-align:top">${k}</th><td>${v}</td></tr>` : "";
  const color = OB_COLOR[it.verdict] || "#64748b";
  return `<div style="border-left:4px solid ${color};padding:2px 0 2px 10px;margin:.6rem 0">
    <div style="font-weight:700"><span style="color:${color}">${OB_KO[it.verdict] || obEsc(it.verdict)}</span> · ${obEsc(it.type)}</div>
    <table>${row("이유", obEsc(it.reason))}${row("걸린 문구", it.point ? `<b style="color:${ok ? "#3f6212" : "#b91c1c"}">${obEsc(it.point)}</b>` : "")}
    ${row("근거 문구", obMerge(it.quotes).map(obQuote).join("") || obNoQuote(it))}
    ${ok ? "" : row("필요한 조치", `<b>${obEsc(it.action)}</b>`)}${row("참고", (it.detail || []).map(d => `<div style="color:#64748b">${obEsc(d)}</div>`).join(""))}</table></div>`;
}

function obReason(result) {
  const x = (result || {}).explain;
  if (!x) return "";
  const items = x.items || [], passed = x.passed || [];
  let html = `<div class="card" data-ob-reason><h3>판정 이유</h3>`;
  if (result.missing) html += `<div style="color:#b45309;font-size:.85rem">못 읽은 자료: ${obEsc(result.missing)}</div>`;
  html += items.map(i => obItem(i, false)).join("");
  if (!items.length) html += `<div style="font-size:.9rem">걸린 항목이 없습니다.</div>`;
  if (passed.length) {
    html += `<details ${items.length ? "" : "open"}><summary style="cursor:pointer;font-size:.85rem">통과한 유형 ${passed.length}개의 이유</summary>`
      + passed.map(i => obItem(i, true)).join("") + `</details>`;
  }
  return html + `</div>`;
}

// ---- 구비서류 원본과 읽은 글자 ----
//   obDocs(result, no => `/ob/doc?viid=${viid}&no=${no}`)   구비서류 카드: 원본(그림·PDF) + 서류에서 읽은 글자 + 판정 근거
// result.docs_view 가 있어야 한다 (explain.attach 가 채움). 주소 함수는 서버의 서류 원본 주소를 돌려준다.
function obDocs(result, urlOf) {
  const docs = (result || {}).docs_view || [];
  if (!docs.length) return "";
  const cell = "flex:1 1 320px;min-width:0";
  const one = d => {
    const url = obEsc(urlOf(d.no)), title = `구비서류 ${d.no}번`;
    let orig;
    if (d.type === "image") {
      orig = `<img src="${url}" loading="lazy" alt="${obEsc(title)} 원본" data-ob-title="${obEsc(title + " " + d.name)}"
        style="max-width:100%;max-height:460px;border:1px solid #cbd5e1;border-radius:4px;background:#fff"
        onerror="this.outerHTML='<a href=&quot;${url}&quot; target=&quot;_blank&quot;>원본 열기 (그림으로 보여 줄 수 없는 파일)</a>'">
        <div style="font-size:.8rem;color:#64748b">그림을 누르면 크게 봅니다</div>`;
    } else if (d.type === "pdf") {
      orig = `<iframe src="${url}" loading="lazy" title="${obEsc(title)} 원본" style="width:100%;height:460px;border:1px solid #cbd5e1;border-radius:4px;background:#fff"></iframe>
        <button type="button" data-ob-open="${url}" data-ob-kind="pdf" data-ob-title="${obEsc(title + " " + d.name)}" style="margin-top:4px;cursor:pointer">크게 보기</button>`;
    } else {
      orig = `<a href="${url}" target="_blank" rel="noopener">원본 내려받기 (${obEsc(d.name)})</a>
        <div style="font-size:.8rem;color:#64748b">화면에서 바로 볼 수 없는 파일 형식입니다</div>`;
    }
    const rows = (d.fields || []).map(([k, v]) =>
      `<tr><th style="width:150px;vertical-align:top;text-align:left;font-weight:600;color:#475569">${obEsc(k)}</th>
       <td style="white-space:pre-wrap;word-break:break-word">${obMark(v, result)}</td></tr>`).join("");
    return `<div style="border-top:1px solid #e2e8f0;padding:.7rem 0">
      <div style="font-weight:700">${title}${d.kind ? " · " + obEsc(d.kind) : ""}
        <span style="font-weight:400;color:#64748b;font-size:.85rem">${obEsc([d.label, d.name].filter(Boolean).join(" / "))}</span></div>
      ${d.note ? `<div style="color:${d.read ? "#b45309" : "#dc2626"};font-size:.85rem">${obEsc(d.note)}</div>` : ""}
      <div style="display:flex;flex-wrap:wrap;gap:14px;margin-top:6px">
        <div style="${cell}"><div style="font-size:.8rem;color:#64748b;margin-bottom:3px">원본</div>${orig}</div>
        <div style="${cell}"><div style="font-size:.8rem;color:#64748b;margin-bottom:3px">서류에서 읽은 글자</div>
          ${rows ? `<table style="font-size:.9rem;border-collapse:collapse;width:100%">${rows}</table>` : `<div style="font-size:.9rem;color:#64748b">읽은 글자가 없습니다.</div>`}
          ${obFound(result, title)}</div>
      </div></div>`;
  };
  return `<div class="card"><h3>셀러 구비서류 원본 (${docs.length}건)</h3>${docs.map(one).join("")}</div>`;
}

// ---- 이미지에서 읽은 글자 ----
//   obImages(result)   '판정에 쓴 이미지 글자' 카드: 대표·상세 이미지마다 읽은 글자 전부. 근거 문구는 노란색으로 칠해진다.
// result.images_view 가 있어야 한다 (explain.attach 가 채움). 이 파일을 넣기만 해도 '판정 이유' 카드 바로 뒤에 스스로 붙는다.
// 화면이 기존 이미지 분석 목록(일부 이미지만)을 그리고 있어도, 판정에 실제로 쓴 글자는 이 카드에 전부 나온다.
function obImages(result) {
  const iv = (result || {}).images_view;
  if (!iv) return "";
  const rows = iv.rows || [], total = iv.total || rows.length, lack = total - rows.length;
  const rx = obRegex(obMarksOf(result));
  const hit = r => { if (!rx) return false; rx.lastIndex = 0; return rx.test(r.text + "\n" + r.storage); };
  const one = r => {
    const h = hit(r);
    return `<details${h ? " open" : ""} style="border-top:1px solid #e2e8f0;padding:.35rem 0">
      <summary style="cursor:pointer;font-weight:600;font-size:.9rem">${obEsc(r.label)}
        <span style="font-weight:400;color:${h ? "#b45309" : "#94a3b8"};font-size:.82rem">${h ? "판정 근거 문구 있음" : (r.text ? r.text.length + "자" : "읽은 글자 없음")}</span></summary>
      ${r.storage ? `<div style="font-size:.85rem;margin:.25rem 0"><span style="color:#64748b">AI가 답한 보관방법:</span> ${obEsc(r.storage)}</div>` : ""}
      <div style="white-space:pre-wrap;word-break:break-word;font-size:.88rem;line-height:1.5;margin:.25rem 0 .1rem">${obEsc(r.text) || '<span style="color:#94a3b8">읽은 글자가 없습니다.</span>'}</div>
    </details>`;
  };
  return `<div class="card" data-ob-images><h3>판정에 쓴 이미지 글자 (전체 ${total}장 중 ${rows.length}장 읽음)</h3>`
    + (lack > 0 ? `<div style="color:#dc2626;font-size:.88rem;font-weight:600">이미지 ${lack}장을 읽지 못했습니다. 상세페이지를 끝까지 보지 못한 판정입니다.</div>` : "")
    + `<div style="font-size:.8rem;color:#64748b;margin-bottom:.3rem">판정 근거 문구가 있는 이미지는 펼쳐져 있습니다. 나머지는 제목을 누르면 펼쳐집니다.</div>`
    + (rows.length ? rows.map(one).join("") : `<div style="font-size:.9rem;color:#64748b">읽은 이미지가 없습니다.</div>`) + `</div>`;
}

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
    document.documentElement.style.overflow = "";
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
      + `mark[data-ob-ok][data-ob-why]::after{color:#3f6212;background:#f7fee7;border-color:#d9f99d}`
      + `[data-ob-status]{font-size:.8rem;color:#64748b;margin-top:.5rem;border-top:1px dashed #cbd5e1;padding-top:.35rem}`;
    document.head.appendChild(st);
  }
  function status(card, result, found) {   // 카드 아래에: 화면에 몇 곳을 칠했는지, 못 칠했으면 왜인지
    if (!card) return;
    let box = card.querySelector("[data-ob-status]");
    if (!box) { box = document.createElement("div"); box.setAttribute("data-ob-status", ""); card.appendChild(box); }
    const x = (result || {}).explain || {}, info = x.mark_info || [];
    let text;
    if (!info.length) {
      text = (x.items || []).length
        ? "화면에 색칠한 글자가 없습니다: 이 판정은 특정 문구가 아니라 서류·정보가 없거나 확인하지 못해 나온 것입니다."
        : "화면에 색칠한 글자가 없습니다: 걸린 문구가 없습니다.";
    } else {
      const miss = info.filter(m => !found.has(obKey(m.q)));
      const n = [...found.values()].reduce((a, b) => a + b, 0);
      text = `화면에 색칠한 곳 ${n}곳 (노랑: 걸린 이유, 연두: 통과 근거. 색칠한 글자 뒤의 작은 글자가 까닭)`;
      if (miss.length) {
        text += ` · 화면 글자에서 찾지 못한 근거 ${miss.length}개: ` + miss.slice(0, 4).map(m => `“${m.q}” (${m.where})`).join(", ")
          + " → 이 화면이 그 자료의 글자를 보여 주지 않거나 접혀 있음. 위 '근거 문구'의 위치를 보세요.";
      }
    }
    if (box.textContent !== text) box.textContent = text;
  }
  function unpaint() {
    for (const m of document.querySelectorAll("mark[data-ob-auto]")) {
      const p = m.parentNode;
      if (!p) continue;
      p.replaceChild(document.createTextNode(m.textContent), m);
      p.normalize();
    }
  }
  function paint(rx, info, found) {
    info = info || new Map();
    const skip = "script,style,textarea,input,select,option,mark,[data-ob-reason],#ob-zoom,[contenteditable]";
    for (const m of document.querySelectorAll("mark[data-ob-auto]")) {   // 이미 칠한 곳도 센다
      const k = m.getAttribute("data-ob-key") || "";
      if (found) found.set(k, (found.get(k) || 0) + 1);
    }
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
        if (found) found.set(key, (found.get(key) || 0) + 1);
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
      if (!cur) { if (mine) mine.remove(); for (const e of document.querySelectorAll("[data-ob-images][data-ob-auto]")) e.remove(); unpaint(); return; }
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
      // 판정에 쓴 이미지 글자 카드: 판정 이유 카드 바로 뒤. 화면이 직접 그린 것(obImages)이 있으면 내 것은 치운다
      const im = document.querySelector("[data-ob-images][data-ob-auto]");
      const imOthers = [...document.querySelectorAll("[data-ob-images]")].filter(e => e !== im);
      if (imOthers.length || !cur.images_view) { if (im) im.remove(); }
      else if (!im || im.__obResult !== cur) {
        if (im) im.remove();
        const after = document.querySelector("[data-ob-reason]");
        const box = document.createElement("div");
        box.innerHTML = obImages(cur);
        const card = box.firstElementChild;
        if (card && after) {
          card.setAttribute("data-ob-auto", "");
          card.__obResult = cur;
          after.insertAdjacentElement("afterend", card);
        }
      }
      const rx = obRegex(obMarksOf(cur));
      if (document.querySelector("mark[data-ob-auto]") && document.body.__obPainted !== cur) unpaint();
      document.body.__obPainted = cur;
      const found = new Map();
      style();
      if (rx) paint(rx, obInfoOf(cur), found);
      status(document.querySelector("[data-ob-reason][data-ob-auto]"), cur, found);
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
