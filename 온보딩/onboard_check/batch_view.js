// 일괄 검수 표: 상품이 하나 끝날 때마다 한 줄씩 쌓인다 (수정 184).
// 쓰는 법:  <ob-batch></ob-batch>  …  element.state = (batch_view.Board.state()가 내준 값)
// 상품 번호를 누르면 'ob-open' 이벤트가 난다 (event.detail.id). 단건 화면을 여는 일은 이 표를 넣은 화면이 한다.
const OBB_CSS = `
:host{display:block;max-width:100%;min-width:0;overflow-x:hidden;box-sizing:border-box;font:14px/1.5 "Malgun Gothic","Apple SD Gothic Neo",sans-serif;color:#1f2430}
.card{box-sizing:border-box;max-width:100%;overflow-wrap:anywhere;word-break:break-word;background:#fff;border:1px solid #dfe2e8;border-radius:8px;padding:14px;margin:8px 0}
.top{font-size:16px;font-weight:700;margin:0 0 6px}
.bar{background:#e5e7eb;border-radius:6px;height:16px;overflow:hidden}.bar i{display:block;height:100%;background:#2563eb;transition:width .3s}
.rates{display:flex;gap:10px;flex-wrap:wrap;margin-top:10px}
.rate{flex:1;min-width:220px;padding:8px 14px;background:#f1f5f9;border-radius:6px;border-left:4px solid #94a3b8}
.rate.hi{border-color:#1a7f43}.rate.mid{border-color:#d39e00}.rate.lo{border-color:#c0392b}
.rate b{font-size:22px}.rate small{display:block;color:#5b6472}
.dim{color:#6b7280;font-size:12px}.line{margin:8px 0 0}
.flt{margin-bottom:8px}.flt button{border:1px solid #c9ced8;background:#fff;padding:4px 12px;border-radius:14px;cursor:pointer;font:inherit;margin:0 4px 4px 0}
.flt button[aria-pressed=true]{background:#1f2430;color:#fff}
/* 가로 스크롤이 생기지 않게: 칸 너비를 정해 두고 글은 칸 안에서 줄을 바꾼다 (수정 189) */
.scroll{overflow-x:hidden;overflow-y:auto;max-height:70vh}
table{border-collapse:collapse;font-size:12.5px;width:100%;table-layout:fixed}
td,th{overflow-wrap:anywhere;word-break:break-word}
td,th{border:1px solid #d5d9e0;padding:5px 8px;vertical-align:top;text-align:left}
th{background:#eef1f5;word-break:keep-all;position:sticky;top:0;z-index:1}
th.w{background:#fff7e0}th.n,td.n{background:#e8f4ff}
col.c-no{width:38px}col.c-id{width:104px}col.c-nm{width:13%}col.c-v{width:70px}col.c-m{width:46px}col.c-wr{width:11%}col.c-cf{width:74px}col.c-me{width:8%}
td.nw .b{white-space:nowrap}.tag{display:inline-block}
.b{display:inline-block;padding:1px 9px;border-radius:10px;font-weight:700;font-size:12px;color:#fff;white-space:nowrap;background:#6b7280}
.b.APPROVE{background:#1a7f43}.b.REJECT{background:#c0392b}.b.DROP{background:#5b2c83}.b.HOLD{background:#b7791f}
td.o{background:#dcfce7;text-align:center;font-weight:700}td.x{background:#fee2e2;text-align:center;font-weight:700}td.skip{color:#8a93a3;text-align:center}
.tag{font-size:11px;background:#fde68a;border-radius:4px;padding:0 5px;white-space:nowrap}
tr.sub td{background:#fafbfc;border-top:0;padding-top:3px}tr.err td{background:#fff1f0}.errt{color:#b42318;font-weight:600}
button.lnk{border:0;background:none;color:#1d4ed8;cursor:pointer;font:inherit;padding:0;text-decoration:underline}
.empty{text-align:center;color:#6b7280;padding:14px}`;

const OBB_NARROW = 1150;  // 이보다 좁으면 근거를 아랫줄로

function obbEsc(v) { return String(v == null ? "" : v).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c])); }

class ObBatch extends HTMLElement {
  constructor() {
    super();
    this.s = null; this.f = "all";
    const root = this.attachShadow({mode: "open"});
    root.innerHTML = `<style>${OBB_CSS}</style><div class="app"></div>`;
    root.addEventListener("click", e => {
      const b = e.target.closest("button");
      if (!b) return;
      if (b.dataset.f) { this.f = b.dataset.f; this.draw(); }
      else if (b.dataset.id) this.dispatchEvent(new CustomEvent("ob-open", {detail: {id: b.dataset.id}, bubbles: true, composed: true}));
    });
    // 화면이 좁으면 근거를 아랫줄로 내린다. 넓고 좁음이 바뀔 때만 다시 그린다 (수정 189)
    this.narrow = false;
    if (window.ResizeObserver) new ResizeObserver(() => { const n = this.isNarrow(); if (n !== this.narrow) this.draw(); }).observe(this);
  }
  isNarrow() { return this.clientWidth > 0 && this.clientWidth < OBB_NARROW; }
  set state(v) { this.s = v || null; this.draw(); }
  get state() { return this.s; }

  pick(r) {
    const f = this.f;
    return f === "all" || (f === "nx" && r.new_match === "X") || (f === "ox" && r.old_match === "X") || (f === "hm" && r.human) || (f === "er" && r.error);
  }
  rateBox(name, pair) {
    const [ok, n] = pair || [0, 0], pct = n ? Math.round(ok * 100 / n) : null;
    const tone = pct == null ? "" : pct >= 80 ? "hi" : pct >= 60 ? "mid" : "lo";
    return `<div class="rate ${tone}"><b>${pct == null ? "-" : pct + "%"}</b> ${name}<small>${n ? `${n}건 중 ${ok}건 일치` : "아직 셀 상품이 없음"}</small></div>`;
  }
  draw() {
    const s = this.s, app = this.shadowRoot.querySelector(".app");
    if (!s) { app.innerHTML = ""; return; }
    const rows = s.rows || [], E = obbEsc, W = s.has_worker, N = s.has_new, O = !N, nar = this.narrow = this.isNarrow();
    // 신규 방식을 돌렸으면 기존 도구의 판정·일치·근거는 보이지 않는다 (수정 223). O: 기존 도구만 돌린 표
    const why = r => `${E(N ? r.new_why : r.old_why)}${r.missing ? `<br><span class="dim">못 읽은 자료</span> ${E(r.missing)}` : ""}`;
    const keep = app.querySelector(".scroll"), top = keep ? keep.scrollTop : 0;
    const count = k => rows.filter(r => { const f = this.f; this.f = k; const y = this.pick(r); this.f = f; return y; }).length;
    const btn = (k, ko) => `<button type="button" data-f="${k}" aria-pressed="${this.f === k}">${ko} ${count(k)}</button>`;
    const badge = (v, ko) => v ? `<span class="b ${E(v)}">${E(ko || v)}</span>` : "";
    const match = (m, n) => `<td class="${m === "O" ? "o" : m === "X" ? "x" : "skip"}${n ? "" : ""}">${E(m)}</td>`;
    const shown = rows.filter(r => this.pick(r));
    const order = s.running ? [...shown].reverse() : shown;   // 도는 동안은 방금 끝난 것이 맨 위
    const cols = 3 + (W ? 2 : 0) + (O ? 1 + (W ? 1 : 0) : 0) + (N ? 2 + (W ? 1 : 0) : 0) + (nar ? 0 : 1) + (W ? 1 : 0);
    const pct = s.total ? Math.round(s.done * 100 / s.total) : 0;
    app.innerHTML = `<div class="card">
      <p class="top">${s.running ? `검수 진행 ${s.done} / ${s.total}` : `전체 ${s.done}건 완료`}${s.errors ? ` <span class="errt">· 오류 ${s.errors}건</span>` : ""}</p>
      ${s.running ? `<div class="bar"><i style="width:${pct}%"></i></div>${s.phase ? `<p class="dim line">${E(s.phase)}</p>` : ""}` : ""}
      ${W ? `<div class="rates">${N ? this.rateBox(s.running ? "작업자와 일치 (지금까지)" : "작업자와 일치", s.rate_new) : this.rateBox(s.running ? "작업자와 일치 (지금까지)" : "작업자와 일치", s.rate_old)}</div>
        ${s.held ? `<p class="dim line">'내 판단'을 적은 ${s.held}건은 일치율에서 뺐습니다 (엑셀 요약과 같은 숫자).</p>` : ""}` : ""}
      ${s.cost && s.cost.run ? `<p class="line">AI 비용: 이번 실행 ${E(s.cost.run)}${s.cost.per_item ? ` (건당 ${E(s.cost.per_item)})` : ""}${s.cost.today ? ` · 오늘 ${E(s.cost.today)}` : ""}${s.cost.month ? ` · 이번 달 ${E(s.cost.month)}` : ""}</p>` : ""}
    </div>
    <div class="card"><div class="flt">보기: ${btn("all", "전체")}${W && N ? btn("nx", "불일치") : ""}${W && O ? btn("ox", "불일치") : ""}${N ? btn("hm", "사람 확인") : ""}${s.errors ? btn("er", "오류") : ""}</div>
      <div class="scroll"><table><colgroup><col class="c-no"><col class="c-id">${nar ? "<col>" : `<col class="c-nm">`}${W ? `<col class="c-v"><col class="c-wr">` : ""}${O ? `<col class="c-v">${W ? `<col class="c-m">` : ""}` : ""}${N ? `<col class="c-v">${W ? `<col class="c-m">` : ""}<col class="c-cf">` : ""}${nar ? "" : "<col>"}${W ? `<col class="c-me">` : ""}</colgroup><tr><th>#</th><th>상품 번호</th><th>상품명</th>${W ? `<th class="w">작업자</th><th class="w">작업자 사유</th>` : ""}${O ? `<th>판정</th>${W ? `<th>일치</th>` : ""}` : ""}
        ${N ? `<th class="n">판정</th>${W ? `<th class="n">일치</th>` : ""}<th class="n">확신</th>` : ""}${nar ? "" : `<th>이유와 근거</th>`}${W ? `<th>내 판단</th>` : ""}</tr>
      ${order.map(r => r.error
        ? `<tr class="err"><td>${r.no}</td><td class="nw"><button type="button" class="lnk" data-id="${E(r.id)}">${E(r.id)}</button></td><td class="nm">${E(r.name)}</td>${W ? `<td class="nw">${badge(r.worker, r.worker_ko)}</td><td>${E(r.worker_reason)}</td>` : ""}<td colspan="${cols - 3 - (W ? 2 : 0)}" class="errt">오류: ${E(r.error)}</td></tr>`
        : `<tr><td>${r.no}</td><td class="nw"><button type="button" class="lnk" data-id="${E(r.id)}">${E(r.id)}</button></td><td class="nm">${E(r.name)}</td>
          ${W ? `<td class="nw">${badge(r.worker, r.worker_ko)}</td><td>${E(r.worker_reason)}</td>` : ""}${O ? `<td class="nw">${badge(r.old, r.old_ko)}</td>${W ? match(r.old_match) : ""}` : ""}
          ${N ? `<td class="n nw">${badge(r.new, r.new_ko)}</td>${W ? match(r.new_match) : ""}<td class="n nw">${E(r.conf)}${r.human ? `<span class="tag">사람 확인</span>` : ""}</td>` : ""}
          ${nar ? "" : `<td class="why">${why(r)}</td>`}
          ${W ? `<td class="nw">${E(r.mine)}</td>` : ""}</tr>${nar ? `<tr class="sub"><td></td><td colspan="${cols - 1}" class="why">${why(r)}</td></tr>` : ""}`).join("") || `<tr><td colspan="${cols}" class="empty">${rows.length ? "해당하는 상품이 없습니다" : s.running ? "첫 상품이 끝나면 여기에 한 줄씩 쌓입니다" : "결과가 없습니다"}</td></tr>`}
      </table></div></div>`;
    const sc = app.querySelector(".scroll");
    if (sc) sc.scrollTop = top;
  }
}
if (!customElements.get("ob-batch")) customElements.define("ob-batch", ObBatch);
