function $(id) { return document.getElementById(id); }
function toast(msg, isError) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show" + (isError ? " error" : "");
  setTimeout(() => { t.className = "toast"; }, 2500);
}
function fmt(n) { return Number(n).toLocaleString("ko-KR"); }

// 서버에서 온 값은 **전부** esc()를 거쳐 HTML에 들어간다(2026-11-12). 이전에는 innerHTML
// 57곳이 종목명·슬롯명·스캔 결과·IPO 종목명·주관사(DART/KIND/38에서 긁어 온 값)·메모를
// 그대로 끼워 넣었다 — 이름에 `<img onerror=…>`가 한 번 들어가면 화면을 열 때마다 실행되고,
// 그 화면에는 주문 버튼이 있다. 규칙: 템플릿의 `${…}`는 esc(…)이거나, 숫자를 만드는
// 포매터(fmt·won·signed·pct·toFixed)이거나, 이 파일에 적힌 상수다. 속성값에도 esc()를 쓴다
// (따옴표까지 바꾼다). 데이터가 든 인라인 onclick은 쓰지 않는다 — data-*와 리스너로 받는다.
const ESC_MAP = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;"};
function esc(v) {
  if (v === null || v === undefined) return "";
  return String(v).replace(/[&<>"'`]/g, c => ESC_MAP[c]);
}

// 상태를 바꾸는 요청은 전부 이 함수로 보낸다(2026-11-12). 서버는 JSON Content-Type과
// 이 페이지에만 실린 토큰이 둘 다 있어야 받는다 — 다른 사이트가 이 주소로 보내는
// 폼·no-cors POST에는 둘 다 붙일 수 없다. fetch를 직접 쓰면 토큰이 빠져 403이 난다.
const PAPER_CSRF = (document.querySelector('meta[name="paper-csrf"]') || {}).content || "";
function apiPost(url, body) {
  return fetch(url, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Paper-CSRF": PAPER_CSRF},
    body: JSON.stringify(body === undefined ? {} : body),
  });
}

// ─── 탭 전환 ──────────────────────────────────────
// 2단 내비(2026-10-27). 아래 줄 `.tab`을 누르면 그 탭이 속한 위 줄 묶음도 함께 켜진다 —
// 다른 화면이 `.tab[data-tab=...]`.click()으로 넘어가도(신호 → 주문 폼) 위 줄이 맞게 바뀐다.
// 묶음마다 마지막으로 본 탭을 기억하고, 주소 #에 남겨 새로고침해도 같은 화면에 머문다.
const lastTabOf = {};
document.querySelectorAll(".tab").forEach(btn => {
  btn.addEventListener("click", () => {
    const bar = btn.closest(".tabs[data-group]");
    const group = bar ? bar.dataset.group : null;
    document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
    document.querySelectorAll(".tab-content").forEach(c => c.classList.remove("active"));
    btn.classList.add("active");
    $(btn.dataset.tab).classList.add("active");
    document.querySelectorAll(".tabs[data-group]").forEach(b => b.classList.toggle("shown", b === bar));
    document.querySelectorAll(".nav-btn").forEach(n => n.classList.toggle("active", n.dataset.group === group));
    if (group) lastTabOf[group] = btn;
    try { history.replaceState(null, "", "#" + btn.dataset.tab.replace(/^tab-/, "")); } catch (e) {}
  });
});
document.querySelectorAll(".nav-btn").forEach(n => n.addEventListener("click", () => {
  const first = document.querySelector(`.tabs[data-group="${n.dataset.group}"] .tab`);
  (lastTabOf[n.dataset.group] || first).click();
}));
document.querySelectorAll("[data-goto]").forEach(b => b.addEventListener("click", () =>
  document.querySelector(`.tab[data-tab="${b.dataset.goto}"]`).click()));
$("home-ops").addEventListener("click", () => document.querySelector(".tab[data-tab='tab-ops']").click());
function openFromHash() {
  const id = "tab-" + (location.hash || "").replace(/^#/, "");
  const btn = document.querySelector(`.tab[data-tab="${CSS.escape(id)}"]`);
  (btn || document.querySelector(".tab[data-tab='tab-home']")).click();
}

const SLOT_COLORS = ["var(--slot-1)", "var(--slot-2)", "var(--slot-3)", "var(--slot-4)"];
let SLOT_ORDER = [];            // 화면 표시 순서(자본 큰 순)
let SLOT_COLOR = {};            // 슬롯명 → 색 (성과 탭도 참조)
const won = n => fmt(Math.round(Number(n) || 0)) + "원";
const signed = n => (Number(n) > 0 ? "+" : "") + fmt(Math.round(Number(n) || 0));

async function loadSlots() {
  const slots = await (await fetch("/api/paper/slots")).json();
  const sel = $("slot-select");
  const prev = sel.value;
  sel.innerHTML = "";
  SLOT_ORDER = slots.map(s => s.name);
  SLOT_COLOR = {};
  slots.forEach((s, i) => { SLOT_COLOR[s.name] = SLOT_COLORS[i % SLOT_COLORS.length]; });
  window.SLOT_COLOR = SLOT_COLOR;

  for (const s of slots) {
    const opt = document.createElement("option");
    opt.value = s.name; opt.textContent = s.name;
    sel.appendChild(opt);
  }
  if (prev) sel.value = prev;
  window._slots = slots;
  return slots;
}

// 슬롯 카드·배분 막대(2026-10-27) — `current_capital`은 **현금**이다. 보유 주식 평가액을
// 더한 합계로 그린다. 현금만 그리면 주식을 많이 든 슬롯이 목표보다 모자라 보인다.
function renderSlotCards(slots) {
  const eq = s => Number(s.equity ?? s.current_capital ?? 0);
  $("slots").innerHTML = slots.map(s => `
    <div class="slot" style="--slot-color:${SLOT_COLOR[s.name]}">
      <div class="slot-name">${esc(s.name)}<span class="slot-share">목표 ${(s.allocation_pct*100).toFixed(0)}%</span></div>
      <div class="slot-capital">${won(eq(s))}</div>
      <div class="slot-meta">${s.equity === undefined ? "<span>평가 중…</span>" :
        `<span>현금 ${won(s.cash)}</span>${s.stock ? `<span>주식 ${won(s.stock)}</span>` : ""}`}</div>
      <div class="slot-meta"><span>보유 ${esc(s.n_positions)}종목</span><span>거래 ${esc(s.n_trades)}건</span></div>
    </div>`).join("");

  const total = slots.reduce((a, s) => a + eq(s), 0);
  $("alloc-bar").innerHTML = slots.map(s =>
    `<span style="flex:${Math.max(eq(s), 1)};background:${SLOT_COLOR[s.name]}"></span>`
  ).join("");
  $("alloc-legend").innerHTML = slots.map(s => {
    const share = total ? (eq(s) / total * 100).toFixed(1) : "0.0";
    return `<span><i style="background:${SLOT_COLOR[s.name]}"></i>${esc(s.name)} ${share}%` +
           ` <span class="muted">(목표 ${(s.allocation_pct*100).toFixed(0)}%)</span></span>`;
  }).join("");
}

async function loadValuation() {
  let v = null;
  try {
    const r = await fetch("/api/paper/valuation");
    v = await r.json();
    if (!r.ok || v.error) throw new Error(v.error || r.status);
  } catch (e) {
    v = null;
    toast("시세 평가 실패 — 장부가로 표시합니다", true);
  }
  window._valuation = v;
  return v;
}

// 시세를 못 얻은 종목이 합계에 섞여 있으면 합계 바로 아래에서 말한다(2026-11-12). 장부가로
// 채운 종목은 손익 0으로 들어가므로 「총 평가자산 / 시드 대비」가 그만큼 실제와 다르다.
// 보유 표의 `*`만으로는 맨 위 숫자가 추정치라는 것을 알 수 없었다.
function unpricedNote(v) {
  if (!v) return "";
  const book = Number(v.n_unpriced || 0), poll = Number(v.n_bot_poll || 0);
  if (!book && !poll) return "";
  const parts = [];
  if (book) parts.push(`${book}종목 장부가(시세 없음 — 손익 0으로 계산)`);
  if (poll) parts.push(`${poll}종목 봇 직전 폴링가` +
    (v.bot_poll_age_min === null || v.bot_poll_age_min === undefined
      ? "(시각 미상)" : `(최소 ${Number(v.bot_poll_age_min)}분 전)`));
  return `<div class="kpi-meta delta down">⚠ ${parts.join(" · ")}</div>`;
}

async function loadKpis() {
  let perf = [];
  try { perf = await (await fetch("/api/performance")).json(); } catch (e) { perf = []; }
  if (!Array.isArray(perf)) perf = [];
  const v = window._valuation;
  const slots = (v && v.slots) || window._slots || [];
  const cash = slots.reduce((a, s) => a + Number(s.cash ?? s.current_capital ?? 0), 0);
  const stock = slots.reduce((a, s) => a + Number(s.stock || 0), 0);
  const pnl = perf.reduce((a, s) => a + Number(s.total_pnl || 0), 0);
  const closed = perf.reduce((a, s) => a + Number(s.n_closed || 0), 0);
  // 품질 규칙으로 뺀 거래 — 실현손익에는 없지만 원장 현금에서는 실제로 움직였다.
  // 말하지 않으면 「실현 + 평가 ≠ 총자산 − 시드」의 이유가 화면에 없다.
  const exN = perf.reduce((a, s) => a + Number(s.excluded_n || 0), 0);
  const exPnl = perf.reduce((a, s) => a + Number(s.excluded_pnl || 0), 0);
  const winRate = v && v.win_rate !== null && v.win_rate !== undefined ? v.win_rate + "%" : "—";
  const open = perf.reduce((a, s) => a + Number(s.n_open_positions || 0), 0);
  const openCost = perf.reduce((a, s) => a + Number(s.open_cost || 0), 0);
  const priced = v ? v.positions.filter(p => p.pnl !== null) : [];
  const upnl = priced.reduce((a, p) => a + p.pnl, 0);
  const ubook = priced.reduce((a, p) => a + p.book, 0);
  const cls = n => n > 0 ? "up" : (n < 0 ? "down" : "");
  $("kpis").innerHTML = `
    <div class="kpi"><div class="kpi-label">총 평가자산</div>
      <div class="kpi-value">${fmt(Math.round(cash + stock))}<span class="unit">원</span></div>
      <div class="kpi-meta">${v ? `현금 ${won(cash)} · 주식 ${won(stock)}` : "시세 없음 — 현금만"}</div>
      ${v && v.seed ? `<div class="kpi-meta">시드 ${v.seed % 1e8 === 0 ? v.seed / 1e8 + "억원" : won(v.seed)} 대비 <span class="delta ${cls(cash + stock - v.seed)}">${pct((cash + stock) / v.seed * 100 - 100)}</span></div>` : ""}
      ${unpricedNote(v)}</div>
    <div class="kpi"><div class="kpi-label">실현손익</div>
      <div class="kpi-value delta ${cls(pnl)}">${signed(pnl)}<span class="unit">원</span></div>
      <div class="kpi-meta">완결 ${closed}건 · 승률 ${esc(winRate)}</div>
      ${exN ? `<div class="kpi-meta">품질 제외 ${exN}건(${signed(exPnl)}원)은 별도 — 총 평가자산에는 반영됨</div>` : ""}</div>
    <div class="kpi"><div class="kpi-label">평가손익</div>
      <div class="kpi-value delta ${cls(upnl)}">${priced.length ? signed(upnl) : "—"}<span class="unit">${priced.length ? "원" : ""}</span></div>
      <div class="kpi-meta">${priced.length ? `보유분 ${ubook ? (upnl > 0 ? "+" : "") + (upnl / ubook * 100).toFixed(2) + "%" : ""} · 아직 팔지 않은 손익` : "보유 없음 또는 시세 없음"}</div></div>
    <div class="kpi"><div class="kpi-label">보유</div>
      <div class="kpi-value">${open}<span class="unit">종목</span></div>
      <div class="kpi-meta">매입원가 ${fmt(Math.round(openCost))}원</div></div>`;
  $("asof").textContent = "모의 운용 중 · " + new Date().toLocaleString("ko-KR", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

function renderChips(barId, counts, totalLabel) {
  const bar = $(barId);
  const order = SLOT_ORDER.length ? SLOT_ORDER : Object.keys(counts);
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  bar.innerHTML = `<button class="chip" aria-pressed="true" data-slot="all">전체 ${total}${totalLabel}</button>` +
    order.map(name =>
      `<button class="chip" aria-pressed="false" data-slot="${esc(name)}">` +
      `<i style="background:${SLOT_COLOR[name] || "var(--muted)"}"></i>${esc(name)} ${counts[name] || 0}</button>`
    ).join("");
}

function wireChips(barId, key) {
  $(barId).addEventListener("click", e => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    $(barId).querySelectorAll(".chip").forEach(c => c.setAttribute("aria-pressed", "false"));
    chip.setAttribute("aria-pressed", "true");
    const slot = chip.dataset.slot;
    document.querySelectorAll(`tbody[data-group="${key}"] tr`).forEach(row => {
      const match = slot === "all" || row.dataset.slot === slot;
      row.style.display = (row.classList.contains("empty") ? row.dataset.slot === slot : match) ? "" : "none";
    });
  });
}

// 보유 포지션(2026-10-27) — 현재가·평가손익·청산선까지 남은 거리. 시세는 /api/paper/valuation이
// 봇과 같은 소스(네이버)로 붙인다. 청산선은 봇 규칙 그대로(손절선 또는 켜진 트레일링).
const SOURCE_LABEL = {realtime: "", bot_poll: "봇 직전 폴링가", book: "시세 없음 — 장부가"};
const pct = (n, digits = 2) => (n > 0 ? "+" : "") + Number(n).toFixed(digits) + "%";

async function loadPositions() {
  const v = window._valuation;
  const positions = v ? v.positions
    : (await (await fetch("/api/paper/positions")).json()).map(p => ({...p, value: p.quantity * p.avg_price, pnl: null}));
  const tbody = document.querySelector('tbody[data-group="pos"]');
  const counts = {};
  SLOT_ORDER.forEach(n => { counts[n] = 0; });
  positions.forEach(p => { counts[p.slot_name] = (counts[p.slot_name] || 0) + 1; });
  renderChips("chips-pos", counts, "종목");

  const order = SLOT_ORDER.length ? SLOT_ORDER : [...new Set(positions.map(p => p.slot_name))];
  let html = "";
  for (const slot of order) {
    const rows = positions.filter(p => p.slot_name === slot);
    const color = SLOT_COLOR[slot] || "var(--muted)";
    if (!rows.length) {
      html += `<tr class="group" data-slot="${esc(slot)}"><td colspan="7">
        <span class="group-label"><i style="background:${color}"></i>${esc(slot)}
        <span class="count">보유 없음</span></span></td></tr>`;
      continue;
    }
    const value = rows.reduce((a, p) => a + Number(p.value || 0), 0);
    const priced = rows.filter(p => p.pnl !== null);
    const gpnl = priced.reduce((a, p) => a + p.pnl, 0);
    const gbook = priced.reduce((a, p) => a + p.book, 0);
    html += `<tr class="group" data-slot="${esc(slot)}"><td colspan="4">
      <span class="group-label"><i style="background:${color}"></i>${esc(slot)}
      <span class="count">${rows.length}종목</span></span></td>
      <td class="num">${won(value)}</td>
      <td class="num">${priced.length ? `<span class="delta ${gpnl > 0 ? "up" : gpnl < 0 ? "down" : ""}">${signed(gpnl)}원</span>
        <span class="muted">${gbook ? pct(gpnl / gbook * 100) : ""}</span>` : ""}</td><td></td></tr>`;
    html += rows.map(p => {
      const has = p.pnl !== null;
      const cls = !has ? "" : p.pnl > 0 ? "up" : p.pnl < 0 ? "down" : "";
      const note = SOURCE_LABEL[p.price_source] || "";
      const near = has && p.room < 3;          // 청산선까지 3%p 안쪽이면 강조
      return `<tr data-slot="${esc(slot)}">
      <td class="indent">${esc(p.name)}<span class="ticker">${esc(p.ticker)}</span></td>
      <td class="num">${fmt(p.quantity)}</td>
      <td class="num">${fmt(Math.round(p.avg_price))}</td>
      <td class="num"${note ? ` title="${note}"` : ""}>${has ? fmt(Math.round(p.price)) : "—"}${note ? ` <span class="muted">*</span>` : ""}</td>
      <td class="num">${won(p.value)}</td>
      <td class="num">${has ? `<span class="delta ${cls}">${pct(p.pnl_pct)}</span> <span class="muted">${signed(p.pnl)}원</span>` : "—"}</td>
      <td class="num" title="${has ? esc(`${p.exit_kind} ${pct(p.exit_pct)} · 익절선 +${p.take_pct}%`) : ""}">${has
        ? `<span class="${near ? "delta down" : ""}">${p.room.toFixed(1)}%p</span> <span class="muted">${esc(p.exit_kind)}</span>` : "—"}</td></tr>`;
    }).join("");
  }
  tbody.innerHTML = html || `<tr><td colspan="7" class="muted">보유 포지션 없음</td></tr>`;
  const stale = positions.filter(p => p.price_source && p.price_source !== "realtime").length;
  $("pos-foot").textContent = "봇별로 묶어 표시 · 현재가는 네이버 시세(봇과 같은 소스, 장 마감 뒤엔 종가) · " +
    "청산선까지 = 지금 수익률에서 봇이 팔 수익률(손절선 −7% 또는 켜진 트레일링)까지 남은 %p" +
    (stale ? ` · * ${stale}종목은 실시간 시세를 못 얻었습니다(마우스를 올리면 사유)` : "") +
    (v ? "" : " · 시세 평가 실패 — 장부가로 표시");
}

// 매도 행의 그 거래 손익(2026-10-27). 성과 집계에서 뺀 거래는 숫자 옆에 「제외」를 붙이고
// 사유를 title로 둔다 — 숫자를 숨기면 왜 집계와 합이 안 맞는지 알 수 없다.
function tradePnl(t) {
  if (t.side !== "sell" || t.rt_ret === undefined) return "";
  const cls = t.rt_pnl > 0 ? "up" : (t.rt_pnl < 0 ? "down" : "");
  const exc = t.excluded_reason
    ? ` <span class="muted" title="${esc(t.excluded_reason)}">제외</span>` : "";
  return `<span class="delta ${cls}">${pct(t.rt_ret, 1)}</span> <span class="muted">${signed(t.rt_pnl)}원</span>${exc}`;
}

async function loadTrades() {
  const trades = await (await fetch("/api/paper/trades?limit=100")).json();
  const tbody = document.querySelector('tbody[data-group="trd"]');
  const counts = {};
  SLOT_ORDER.forEach(n => { counts[n] = 0; });
  trades.forEach(t => { counts[t.slot_name] = (counts[t.slot_name] || 0) + 1; });
  renderChips("chips-trd", counts, "건");
  renderRecentTrades(trades);

  if (!trades.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">거래 내역 없음</td></tr>`;
    return;
  }
  // 최신순 그대로 두고 봇은 색점으로 구분한다(시간 흐름이 우선).
  let html = trades.map(t => `<tr data-slot="${esc(t.slot_name)}">
      <td class="muted">${esc(t.executed_at)}</td>
      <td><span class="slot-tag"><i style="background:${SLOT_COLOR[t.slot_name] || "var(--muted)"}"></i>${esc(t.slot_name)}</span></td>
      <td>${esc(t.name)}<span class="ticker">${esc(t.ticker)}</span></td>
      <td><span class="tag tag-${t.side === "buy" ? "buy" : "sell"}">${t.side === "buy" ? "매수" : "매도"}</span></td>
      <td class="num">${fmt(t.quantity)}</td>
      <td class="num">${fmt(Math.round(t.price))}</td>
      <td class="num">${fmt(Math.round(t.fees))}</td>
      <td class="num">${tradePnl(t)}</td>
    </tr>`).join("");
  // 거래가 없는 봇을 칩으로 고르면 빈 표 대신 안내를 보여준다
  html += SLOT_ORDER.filter(n => !counts[n]).map(n =>
    `<tr class="empty" data-slot="${esc(n)}" style="display:none">
      <td colspan="8" class="muted">${esc(n)} 봇 거래가 아직 없습니다.</td></tr>`).join("");
  tbody.innerHTML = html;
}

wireChips("chips-pos", "pos");
wireChips("chips-trd", "trd");

// 개요의 최근 체결 5건 — 거래 내역 탭과 같은 응답을 쓴다
function renderRecentTrades(trades) {
  const tb = $("recent-trades");
  if (!trades.length) { tb.innerHTML = `<tr><td class="muted">거래 내역 없음</td></tr>`; return; }
  tb.innerHTML = trades.slice(0, 5).map(t => `<tr>
    <td class="muted">${esc(String(t.executed_at || "").slice(5, 16))}</td>
    <td><span class="slot-tag"><i style="background:${SLOT_COLOR[t.slot_name] || "var(--muted)"}"></i>${esc(t.slot_name)}</span></td>
    <td>${esc(t.name)}<span class="ticker">${esc(t.ticker)}</span></td>
    <td><span class="tag tag-${t.side === "buy" ? "buy" : "sell"}">${t.side === "buy" ? "매수" : "매도"}</span></td>
    <td class="num">${fmt(t.quantity)}주 × ${fmt(Math.round(t.price))}</td>
    <td class="num">${tradePnl(t)}</td></tr>`).join("");
}

// 개요 맨 위 한 줄 + 위 줄 「운영」 배지. 기록을 읽기만 한다(/api/ops와 같다).
async function loadOpsStrip() {
  const el = $("home-ops"), badge = $("nav-ops-badge");
  try {
    const d = await (await fetch("/api/ops")).json();
    const r = d.record;
    if (!r) { el.textContent = "운영 감시 기록이 없습니다 — 운영 탭에서 확인하세요"; el.classList.add("bad"); return; }
    const failing = r.failing || [];
    const ageMin = Math.round((Date.now() - new Date(r.at).getTime()) / 60000);
    const stale = ageMin > 45;
    el.classList.toggle("bad", failing.length > 0 || stale);
    el.textContent = failing.length
      ? `❌ ${failing.length}건 이상: ${failing.join(", ")} — 눌러서 운영 탭으로`
      : stale ? `⚠️ 운영 감시가 ${ageMin}분째 조용합니다 — launchd ops-probe 확인`
              : `✅ 시스템 정상 · ${r.n}개 검사 · ${ageMin}분 전`;
    badge.hidden = !(failing.length || stale);
    badge.textContent = failing.length || "!";
  } catch (e) {
    el.textContent = "시스템 상태를 읽지 못했습니다"; el.classList.add("bad");
  }
}

// 자산 곡선(2026-10-27). /api/benchmark(equity_curve)가 거래 기록을 하루 단위로 다시 세어 만든
// 시드 기준 곡선이다 — 따로 기록을 쌓지 않는다. 두 선 모두 첫날을 0%로 맞춘 누적 수익률이다.
// 원 단위로 그리면 코스피를 같은 축에 둘 수 없고, 축 둘은 눈속임이 되기 쉽다.
function drawEquityChart(el, series) {
  if (!el || typeof Plotly === "undefined") return;
  if (!series || series.length < 2) { el.innerHTML = `<p class="muted">곡선을 그릴 거래일이 아직 없습니다.</p>`; return; }
  const css = getComputedStyle(document.documentElement);
  const tok = (n, fb) => (css.getPropertyValue(n) || "").trim() || fb;
  const x = series.map(r => `${r.date.slice(0, 4)}-${r.date.slice(4, 6)}-${r.date.slice(6, 8)}`);
  const rel = key => series.map(r => (r[key] / series[0][key] - 1) * 100);
  const line = (y, name, color, width) => ({x, y, name, type: "scatter", mode: "lines",
    line: {color, width}, hovertemplate: "%{x}<br>" + name + " %{y:.2f}%<extra></extra>"});
  Plotly.newPlot(el, [
    line(rel("bench"), "코스피", tok("--muted", "#888"), 1.5),
    line(rel("port"), "내 계좌", tok("--accent", "#2b7bd8"), 2.5),
  ], {
    margin: {l: 44, r: 12, t: 8, b: 28}, paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)",
    font: {color: tok("--ink-2", "#555"), size: 12},
    xaxis: {gridcolor: tok("--hairline", "#eee"), showline: false},
    yaxis: {gridcolor: tok("--hairline", "#eee"), ticksuffix: "%", zeroline: true, zerolinecolor: tok("--muted", "#999")},
    legend: {orientation: "h", x: 0, y: 1.12}, hovermode: "x unified",
  }, {displayModeBar: false, responsive: true});
}

async function loadEquityCurve() {
  const stats = $("eq-stats"), note = $("eq-note");
  try {
    const d = await (await fetch("/api/benchmark")).json();
    if (d.error) throw new Error(d.error);
    const n = v => v === null || v === undefined ? "—" : pct(v);
    stats.innerHTML = `
      <span>내 계좌 <b class="delta ${d.port_return > 0 ? "up" : "down"}">${n(d.port_return)}</b></span>
      <span>코스피 <b>${n(d.bench_return)}</b></span>
      <span>차이 <b class="delta ${d.excess_return > 0 ? "up" : "down"}">${d.excess_return === null ? "—" : (d.excess_return > 0 ? "+" : "") + esc(d.excess_return) + "%p"}</b></span>
      <span>최대 낙폭 <b>${d.mdd === null ? "—" : "−" + esc(d.mdd) + "%"}</b> <span class="muted">코스피 −${esc(d.bench_mdd)}%</span></span>`;
    drawEquityChart($("eq-chart"), d.series);
    note.textContent = `${d.start}~${d.end} 종가 기준 ${d.n_days}거래일 · 시드 기준 · ` +
      "곡선은 기록 그대로라 성과 집계에서 뺀 거래(가격 오류)도 들어 있습니다 — 그 매수도 실제로 현금을 줄였기 때문입니다" +
      (d.usable ? "" : ` · 판정 보류: ${(d.reasons || []).join(" / ")}`);
  } catch (e) {
    stats.textContent = ""; note.textContent = "자산 곡선을 불러오지 못했습니다: " + e.message;
  }
}

async function reload() {
  const slots = await loadSlots();         // 슬롯 색·순서를 먼저 확정
  renderSlotCards(slots);                  // 시세 전에는 현금만 — 「평가 중…」
  const trades = loadTrades();
  loadOpsStrip();
  loadEquityCurve();
  await loadValuation();                   // 시세 조회(네이버, 수 초)
  renderSlotCards((window._valuation && window._valuation.slots) || slots);
  await Promise.all([loadPositions(), trades, loadKpis()]);
}

// ─── 현재가 + 매매 ─────────────────────────────────
// 시세 조회는 이 함수 하나로 한다. 응답의 `stale`이 true면 실시간이 아니라 최근 영업일 종가다.
async function fetchQuote(ticker) {
  const r = await fetch(`/api/paper/quote/${encodeURIComponent(ticker)}`);
  const d = await r.json().catch(() => ({}));
  if (!r.ok || d.error) throw new Error(d.error || "조회 실패");
  return d;
}

// 단가 칸 옆 표시 — **지금 칸에 든 가격이 무엇인지** 항상 말한다.
const QUOTE_BADGE = {
  realtime: ["실시간", "muted"],
  stale: ["⚠ 실시간 시세를 얻지 못해 최근 영업일 종가입니다 — 장중에는 이 가격에 살 수 없습니다", "delta down"],
  scan: ["⚠ 스캔 시점 종가입니다(전일 종가일 수 있음) — 실시간 시세를 얻지 못했습니다. 「현재가」로 다시 조회하세요", "delta down"],
  loading: ["시세 조회 중…", "muted"],
  none: ["", "muted"],
};
function setQuoteBadge(kind) {
  const badge = document.getElementById("quote-source");
  if (!badge) return;
  [badge.textContent, badge.className] = QUOTE_BADGE[kind] || QUOTE_BADGE.none;
}

// 조회한 시세를 주문 폼에 넣는다. 종가(stale)면 넣되 배지와 토스트로 그렇다고 밝힌다.
function applyQuoteToForm(d) {
  $("name").value = d.name || "";
  $("price").value = Math.round(d.price);
  if (d.stale) {
    setQuoteBadge("stale");
    toast(`${d.name} ${fmt(Math.round(d.price))}원 (전일 종가)`, true);
  } else {
    setQuoteBadge("realtime");
    toast(`${d.name} 현재가 ${fmt(Math.round(d.price))}원`);
  }
}

$("btn-quote").addEventListener("click", async () => {
  const ticker = $("ticker").value.trim();
  if (!ticker) return toast("종목 입력 필요", true);
  try {
    applyQuoteToForm(await fetchQuote(ticker));
  } catch (e) {
    setQuoteBadge("none");
    toast("현재가 실패: " + e.message, true);
  }
});
// 종목코드를 손으로 바꾸면 단가 칸의 값은 더 이상 그 종목의 시세가 아니다 — 배지를 지운다.
$("ticker").addEventListener("input", () => setQuoteBadge("none"));

// 신호·추천 표의 행을 눌러 주문 폼을 채울 때(2026-11-12). 이전에는 스캔 결과의 「현재가」
// (실제로는 스캔 시점의 마지막 일봉 종가)를 단가 칸에 그대로 넣었고 종가 배지도 없었다 —
// 그대로 매수하면 장중에 살 수 없었던 가격이 진입가로 남는다. 이제 행을 누르면 시세를
// 다시 조회해 넣고, 실시간을 못 얻으면 스캔 종가를 넣되 **종가라고 표시한다.**
async function prefillOrderFromRow(ticker, name, scanPrice) {
  $("ticker").value = ticker;
  $("name").value = name;
  $("price").value = "";
  setQuoteBadge("loading");
  let quote = null;
  try { quote = await fetchQuote(ticker); } catch (e) { quote = null; }
  if ($("ticker").value.trim() !== ticker) return;      // 기다리는 사이 다른 종목을 골랐다
  if (quote) { applyQuoteToForm(quote); return; }
  if (Number(scanPrice) > 0) {
    $("price").value = Math.round(Number(scanPrice));
    setQuoteBadge("scan");
  } else {
    setQuoteBadge("none");
  }
  toast(`${name}: 실시간 시세를 얻지 못했습니다 — 단가를 확인하세요`, true);
}

const PAPER_DUPLICATE_GUARD_MS = 60_000;

async function submitOrder(side) {
  if (window._paperOrderPending) {
    return toast("주문 처리 중입니다. 잠시 기다려주세요.", true);
  }
  const body = {
    slot: $("slot-select").value,
    ticker: $("ticker").value.trim(),
    name: $("name").value,
    quantity: Number($("quantity").value),
    price: Number($("price").value),
    notes: $("notes").value || null,
  };
  if (!body.ticker || !body.quantity || !body.price)
    return toast("종목·수량·단가 필요", true);
  const signature = side + ":" + JSON.stringify(body);
  const lastAppliedAt = Number(window._paperLastAppliedAt || 0);
  if (
    window._paperLastAppliedSignature === signature &&
    Date.now() - lastAppliedAt < PAPER_DUPLICATE_GUARD_MS
  ) {
    return toast("같은 주문이 방금 처리됐습니다. 60초 후 다시 시도하거나 주문 내용을 변경하세요.", true);
  }
  if (window._paperOrderSignature !== signature) {
    window._paperOrderSignature = signature;
    window._paperOrderEventId = crypto.randomUUID();
  }
  body.source_event_id = window._paperOrderEventId;
  window._paperOrderPending = true;
  $("btn-buy").disabled = true;
  $("btn-sell").disabled = true;
  try {
    const r = await apiPost(`/api/paper/${side}`, body);
    const d = await r.json().catch(() => ({error: `HTTP ${r.status}`}));
    if (d.ok) {
      window._paperLastAppliedSignature = signature;
      window._paperLastAppliedAt = Date.now();
      window._paperOrderSignature = null;
      window._paperOrderEventId = null;
      toast(`${side === 'buy' ? '🟢 매수' : '🔴 매도'} 완료`);
      $("ticker").value = ""; $("name").value = "";
      $("quantity").value = ""; $("price").value = ""; $("notes").value = "";
      setQuoteBadge("none");
      reload();
    } else {
      toast(`실패: ${d.error}`, true);
    }
  } catch (e) {
    toast(`주문 전송 실패: ${e.message}`, true);
  } finally {
    window._paperOrderPending = false;
    $("btn-buy").disabled = false;
    $("btn-sell").disabled = false;
  }
}
$("btn-buy").addEventListener("click", () => submitOrder("buy"));
$("btn-sell").addEventListener("click", () => submitOrder("sell"));

// 쓰기 잠금(2026-11-12) — 서버가 조회 전용으로 떴으면 주문 화면이 먼저 말한다.
// 누르고 나서야 오류로 아는 것보다 낫다. 주문 자체는 서버가 거부한다(여기서 막지 않는다).
async function loadWriteState() {
  try {
    const h = await (await fetch("/api/health")).json();
    if (h.writes !== "locked") return;
    const el = $("order-write-state");
    el.textContent = "🔒 쓰기 잠금: " + (h.write_lock_reason || "사유 미상") + " — 조회만 가능합니다";
    el.className = "delta down";
  } catch (e) { /* 상태를 못 읽어도 주문 화면은 그대로 둔다 */ }
}
loadWriteState();

// ─── Plotly 캔들차트 (v3.20 — TradingView 무료 위젯이 한국 주식 미지원) ─
async function loadChart(ticker) {
  const t = (ticker || "").trim();
  if (!t) return;
  const container = $("tv-chart-container");
  container.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:540px;color:#888">⏳ 차트 로딩 중...</div>';
  try {
    const r = await fetch(`/api/paper/chart-data/${encodeURIComponent(t)}`);
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      throw new Error(e.error || "조회 실패");
    }
    const d = await r.json();
    container.innerHTML = "";  // 로딩 메시지 제거
    const trace = {
      type: "candlestick",
      x: d.dates,
      open: d.opens, high: d.highs, low: d.lows, close: d.closes,
      increasing: { line: { color: "#00c853" }, fillcolor: "#00c853" },
      decreasing: { line: { color: "#ff5252" }, fillcolor: "#ff5252" },
      name: d.name,
    };
    const layout = {
      title: { text: `${d.name} (${d.ticker}) · ${d.n}일`, font: { color: "#e6e6e6" } },
      paper_bgcolor: "#1a2028", plot_bgcolor: "#1a2028",
      font: { color: "#e6e6e6" },
      xaxis: {
        gridcolor: "#2a3038", color: "#888",
        rangeslider: { visible: false },
        type: "category",  // 비영업일 갭 제거
      },
      yaxis: {
        gridcolor: "#2a3038", color: "#888",
        tickformat: ",d", side: "right",
      },
      margin: { t: 50, l: 20, r: 70, b: 40 },
      showlegend: false,
    };
    const config = { responsive: true, displaylogo: false,
                     modeBarButtonsToRemove: ["lasso2d", "select2d"] };
    Plotly.newPlot(container, [trace], layout, config);
  } catch (e) {
    container.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:540px;color:#ff5252">❌ 차트 로딩 실패: ${esc(e.message)}</div>`;
  }
}
$("btn-chart-load").addEventListener("click", () => {
  loadChart($("chart-ticker").value);
});
$("chart-ticker").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); loadChart($("chart-ticker").value); }
});

// ─── 키움 신호 스캔 ───────────────────────────────
async function runScan() {
  const market = $("scan-market").value;
  const top_n = Number($("scan-topn").value) || 10;
  const with_crash = $("scan-crash").checked;
  $("scan-status").textContent = "⏳ 스캔 중... (수십 초 소요)";
  $("btn-scan").disabled = true;
  try {
    const url = `/api/paper/kium-scan?top_n=${top_n}&market=${encodeURIComponent(market)}&with_crash_signals=${with_crash}`;
    const r = await fetch(url);
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      throw new Error(e.error || "스캔 실패");
    }
    const d = await r.json();
    renderScan(d);
    $("scan-status").textContent = `✅ ${d.results?.length || 0}건 (${market})`;
  } catch (e) {
    $("scan-status").textContent = "";
    toast("스캔 실패: " + e.message, true);
  } finally {
    $("btn-scan").disabled = false;
  }
}

function renderScan(d) {
  const summary = $("scan-summary");
  summary.innerHTML = "";
  if (d.crash_signals) {
    const c = d.crash_signals;
    let cls = c.hits >= 2 ? "crash-warn" : (c.hits === 1 ? "crash-mid" : "crash-ok");
    const div = document.createElement("div");
    div.className = cls;
    div.textContent = c.recommendation;
    summary.appendChild(div);
    const detail = document.createElement("div");
    detail.className = "muted";
    detail.style.marginTop = "0.4rem";
    const v = c.vol_spike, p = c.market_panic, r = c.momentum_reversal;
    const vF = v.hit ? "🚨" : "✓";
    const pF = p.hit ? "🚨" : "✓";
    const rF = r.hit ? "🚨" : "✓";
    detail.innerHTML =
      `${vF} 변동성 (21d/63d) ${v.ratio !== null ? v.ratio.toFixed(2) : "N/A"} · ` +
      `${pF} KOSPI 20d ${p.return_window !== null ? (p.return_window*100).toFixed(1)+"%" : "N/A"} · ` +
      `${rF} 모멘텀 1M평균 ${r.avg_return_1m !== null ? (r.avg_return_1m*100).toFixed(1)+"%" : "N/A"}`;
    summary.appendChild(detail);
  }
  if (d.weight) {
    const w = d.weight;
    const wd = document.createElement("div");
    wd.className = "weight-line";
    wd.textContent = `📐 권장 비중: 주식 ${(w.equity_weight*100).toFixed(0)}% / 채권 ${(w.bond_weight*100).toFixed(0)}%`;
    summary.appendChild(wd);
    const wr = document.createElement("div");
    wr.className = "muted";
    wr.textContent = w.reason || "";
    summary.appendChild(wr);
  }
  const tbody = $("scan-tbody");
  if (!d.results || d.results.length === 0) {
    tbody.innerHTML = "<tr><td colspan='6' class='muted'>(결과 없음)</td></tr>";
    return;
  }
  tbody.innerHTML = d.results.map((r, i) => `
    <tr class="signal-row" data-ticker="${esc(r.ticker)}" data-name="${esc(r.name)}" data-price="${Math.round(r.current_price)}">
      <td>${i+1}</td>
      <td>${esc(r.name)} (${esc(r.ticker)})</td>
      <td class="num">${(r.score*100).toFixed(1)}%</td>
      <td class="num">${r.return_1m !== null ? (r.return_1m*100).toFixed(1)+"%" : "N/A"}</td>
      <td class="num">${r.return_12m !== null ? (r.return_12m*100).toFixed(1)+"%" : "N/A"}</td>
      <td class="num">${fmt(Math.round(r.current_price))}원</td>
    </tr>
  `).join("");
  // 클릭 → 매수 폼 자동 채움 + 주문 탭으로
  document.querySelectorAll("#scan-tbody .signal-row").forEach(row => {
    row.addEventListener("click", () => {
      // 주문 탭으로 — 단가는 스캔 종가가 아니라 지금 시세를 다시 조회해 넣는다
      document.querySelector(".tab[data-tab='tab-order']").click();
      prefillOrderFromRow(row.dataset.ticker, row.dataset.name, row.dataset.price);
    });
  });
}
$("btn-scan").addEventListener("click", runScan);

// ─── 콴텍봇 (v3.23) ─────────────────────────────
async function loadQuantPhase() {
  const card = $("quant-phase-card");
  card.innerHTML = '<p class="muted">⏳ 거시 국면 로딩 중...</p>';
  try {
    const r = await fetch("/api/paper/quant-snapshot");
    if (!r.ok) throw new Error("snapshot HTTP " + r.status);
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    const emoji = {Recovery:"🌱", Expansion:"🚀", Slowdown:"🌧️", Contraction:"🧊"}[d.consensus_phase] || "❓";
    const phase = d.consensus_phase || "(미확정)";
    const conf = (d.confidence * 100).toFixed(0) + "%";
    let cls = "crash-ok";
    if (d.needs_recheck) cls = "crash-mid";
    if (!d.consensus_phase) cls = "crash-warn";
    card.innerHTML = `
      <div class="${cls}">${emoji} 국면(한국 CLI 기준) <b>${esc(phase)}</b> · 확신도 ${conf}${d.needs_recheck ? " ⚠️ 2주 재진단" : ""}</div>
      <div class="muted" style="margin-top: 0.4rem;">
        한국 CLI ${d.cli_kr_level !== null ? d.cli_kr_level.toFixed(2) : "N/A"}
        (${d.cli_kr_momentum !== null ? (d.cli_kr_momentum >= 0 ? "+" : "") + d.cli_kr_momentum.toFixed(3) : "N/A"})
        · 미국 CLI ${d.cli_us_level !== null ? d.cli_us_level.toFixed(2) : "N/A"}
        (${d.cli_us_momentum !== null ? (d.cli_us_momentum >= 0 ? "+" : "") + d.cli_us_momentum.toFixed(3) : "N/A"})
        · BSI 추세 ${d.bsi_trend !== null ? (d.bsi_trend >= 0 ? "+" : "") + d.bsi_trend.toFixed(3) : "N/A"}
      </div>
      <div class="crash-mid" style="margin-top: 0.5rem; font-size: 0.85rem;">
        ${esc(String(d.validation || "").replace(/\*\*/g, ""))}
      </div>
      <div class="muted" style="margin-top: 0.3rem; font-size: 0.8rem;">
        국면은 종목 <b>팩터 가중</b>과 <b>Top N</b>(8/8/6/4)을 바꿉니다. 매수 금액은 바꾸지 않습니다.
        키움봇은 국면을 쓰지 않습니다.
      </div>`;
  } catch (e) {
    card.innerHTML = `<div class="crash-warn">❌ 거시 국면 실패: ${esc(e.message)}</div>`;
  }
}

async function runQuantRecommend() {
  const market = $("quant-market").value;
  const phase_override = $("quant-phase-override").value;
  const top_n = $("quant-topn").value;
  const params = new URLSearchParams();
  params.set("market", market);
  if (phase_override) params.set("phase_override", phase_override);
  if (top_n) params.set("top_n", top_n);
  $("quant-status").textContent = "⏳ 추천 중... (수십 초)";
  $("btn-quant-recommend").disabled = true;
  try {
    const r = await fetch(`/api/paper/quant-recommend?${params}`);
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      throw new Error(e.error || "추천 실패");
    }
    const d = await r.json();
    renderQuantRecommend(d);
    $("quant-status").textContent = `✅ ${d.recommendations?.length || 0}건 (${d.phase || "?"})`;
  } catch (e) {
    $("quant-status").textContent = "";
    toast("추천 실패: " + e.message, true);
  } finally {
    $("btn-quant-recommend").disabled = false;
  }
}

function renderQuantRecommend(d) {
  const summary = $("quant-summary");
  summary.innerHTML = "";
  const emoji = {Recovery:"🌱", Expansion:"🚀", Slowdown:"🌧️", Contraction:"🧊"}[d.phase] || "";
  if (d.phase) {
    const div = document.createElement("div");
    div.className = "weight-line";
    div.textContent = `${emoji} ${d.phase} (확신도 ${(d.confidence*100).toFixed(0)}%)`;
    summary.appendChild(div);
    if (d.weights) {
      const wd = document.createElement("div");
      wd.className = "muted";
      const factors = ["Momentum","Value","Quality","LowVol","Size"];
      const parts = factors.filter(f => (d.weights[f]||0) > 0)
        .map(f => `${f}=${d.weights[f].toFixed(2)}`);
      wd.textContent = "가중: " + parts.join(" · ");
      summary.appendChild(wd);
    }
    if (d.needs_recheck) {
      const w = document.createElement("div");
      w.className = "crash-mid";
      w.style.marginTop = "0.4rem";
      w.textContent = "⚠️ 확신도 60% 미만 — 2주 재진단 권고. 직전 국면 가중 유지.";
      summary.appendChild(w);
    }
  }
  if (d.error) {
    const e = document.createElement("div");
    e.className = "crash-warn";
    e.textContent = "❌ " + d.error;
    summary.appendChild(e);
  }
  const tbody = $("quant-tbody");
  if (!d.recommendations || d.recommendations.length === 0) {
    tbody.innerHTML = "<tr><td colspan='9' class='muted'>(결과 없음)</td></tr>";
    return;
  }
  tbody.innerHTML = d.recommendations.map((r, i) => {
    const z = r.z_factors || {};
    const fz = (k) => z[k] !== null && z[k] !== undefined ? (z[k] >= 0 ? "+" : "") + z[k].toFixed(1) : "N/A";
    const cur = r.current_price ? fmt(Math.round(r.current_price)) + "원" : "N/A";
    return `<tr class="signal-row" data-ticker="${esc(r.ticker)}" data-name="${esc(r.name)}" data-price="${Math.round(r.current_price||0)}" data-slot="콴텍">
      <td>${i+1}</td>
      <td>${esc(r.name)} (${esc(r.ticker)})</td>
      <td class="num">${(r.composite_score >= 0 ? "+" : "") + r.composite_score.toFixed(2)}</td>
      <td class="num">${fz("Momentum")}</td>
      <td class="num">${fz("Value")}</td>
      <td class="num">${fz("Quality")}</td>
      <td class="num">${fz("LowVol")}</td>
      <td class="num">${fz("Size")}</td>
      <td class="num">${cur}</td>
    </tr>`;
  }).join("");
  // 클릭 → 콴텍 슬롯 매수 폼 자동 채움 + 주문 탭
  document.querySelectorAll("#quant-tbody .signal-row").forEach(row => {
    row.addEventListener("click", () => {
      // 슬롯 자동 콴텍으로
      const sel = $("slot-select");
      for (const opt of sel.options) {
        if (opt.value.indexOf("콴텍") !== -1) { sel.value = opt.value; break; }
      }
      document.querySelector(".tab[data-tab='tab-order']").click();
      prefillOrderFromRow(row.dataset.ticker, row.dataset.name, row.dataset.price);
    });
  });
}

$("btn-quant-recommend").addEventListener("click", runQuantRecommend);

// 콴텍 탭 첫 클릭 시 phase 자동 로드 (한 번만)
let quantPhaseLoaded = false;
document.querySelector(".tab[data-tab='tab-quant']").addEventListener("click", () => {
  if (!quantPhaseLoaded) {
    quantPhaseLoaded = true;
    loadQuantPhase();
  }
});

reload();

// ─── IPO봇 탭 (v3.29) ────────────────────────────────────────────────────────
let _ipoCloseTarget = null;

function gradeColor(grade) {
  return {
    "A++":"#f59e0b", "A+":"#10b981", "A":"#22c55e",
    "B":"#3b82f6", "C":"#6b7280", "?":"#9ca3af"
  }[grade] || "#9ca3af";
}

function fmtPct(v) {
  if (v == null) return "-";
  const s = v > 0 ? "+" : "";
  const col = v > 0 ? "#10b981" : v < 0 ? "#ef4444" : "inherit";
  return `<span style="color:${col};font-weight:600">${s}${v.toFixed(1)}%</span>`;
}

function fmtNum(v, unit="") {
  if (v == null || v === "") return "-";
  if (unit === "억") return (v/1e8).toFixed(0) + "억";
  return Number(v).toLocaleString() + unit;
}

async function ipoScan() {
  const status = document.getElementById("ipo-scan-status");
  const tbody = document.getElementById("ipo-scan-body");
  status.textContent = "⏳ 스캔 중...";
  tbody.innerHTML = '<tr><td colspan="10" style="text-align:center">스캔 중...</td></tr>';
  try {
    // 스캔 실행은 POST다 — GET은 마지막 결과를 읽기만 한다(2026-11-12).
    const r = await apiPost("/api/ipo/scan");
    const items = await r.json().catch(() => ({error: `HTTP ${r.status}`}));
    if (!r.ok || items.error) throw new Error(items.error || `HTTP ${r.status}`);
    ipoScanShown = true;
    renderIpoScan(items);
    status.textContent = `✅ ${items.length}건 (${new Date().toLocaleTimeString()})`;
    // 기록 탭도 갱신
    loadIpoRecords();
  } catch(e) {
    status.textContent = "❌ " + e.message;
    tbody.innerHTML = `<tr><td colspan="10" style="color:#ef4444">${esc(e.message)}</td></tr>`;
  }
}

function renderIpoScan(items) {
  const tbody = document.getElementById("ipo-scan-body");
  if (!items || items.length === 0) {
    tbody.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--muted)">공모주 없음</td></tr>';
    return;
  }
  // 종목명·주관사는 DART/KIND/38에서 긁어 온 값이다 — 전부 esc()로 넣는다. 청약 버튼은
  // 항목을 onclick에 JSON으로 박지 않고 번호(data-idx)만 싣는다: 이름에 작은따옴표 하나만
  // 있어도 속성이 깨졌고, 그 자리가 곧 스크립트 주입구였다.
  window._ipoScanItems = items;
  tbody.innerHTML = items.map((it, idx) => {
    const g = it.grade || "?";
    const gc = gradeColor(g);
    const score = it.total_score != null ? Number(it.total_score).toFixed(1) : "-";
    const mmdd = d => String(d).slice(4,6)+"/"+String(d).slice(6,8);
    const subPeriod = [it.sub_start, it.sub_end].filter(Boolean).map(mmdd).join("~") || "-";
    const listDate = it.listing_date ? mmdd(it.listing_date) : "-";
    let price = "-";
    if (it.final_price) price = fmtNum(it.final_price, "원");
    else if (it.band_low && it.band_high) price = fmtNum(it.band_low) + "~" + fmtNum(it.band_high, "원");
    else if (it.offer_band_high) price = "~" + fmtNum(it.offer_band_high, "원");
    const offerAmt = it.offer_amount_100m ? fmtNum(it.offer_amount_100m, "억") : "-";
    const rate = it.competition_rate ? it.competition_rate + ":1" : "-";
    const uw = it.underwriter || "-";
    return `<tr>
      <td><span style="color:${gc};font-weight:700">${esc(g)}</span></td>
      <td style="font-weight:600">${esc(it.name)}</td>
      <td>${esc(subPeriod)}</td>
      <td>${esc(listDate)}</td>
      <td class="num">${price}</td>
      <td class="num">${offerAmt}</td>
      <td class="num">${score}</td>
      <td class="num">${esc(rate)}</td>
      <td>${esc(uw)}</td>
      <td><button type="button" class="ipo-subscribe" data-idx="${idx}"
           style="padding:0.2rem 0.6rem;font-size:0.8rem;background:var(--accent);color:#fff;border:none;border-radius:4px;cursor:pointer">
           📋 청약등록</button></td>
    </tr>`;
  }).join("");
}
document.getElementById("ipo-scan-body").addEventListener("click", e => {
  const btn = e.target.closest("button.ipo-subscribe");
  const item = btn && (window._ipoScanItems || [])[Number(btn.dataset.idx)];
  if (item) ipoSubscribe(item);
});

async function ipoSubscribe(item) {
  const alloc = prompt(`[${item.name}] 배정 예상 금액(원, 0이면 생략)?`, "0");
  if (alloc === null) return;
  const body = {
    name: item.name,
    sub_start: item.sub_start || null,
    sub_end: item.sub_end || null,
    listing_date: item.listing_date || null,
    grade: item.grade || null,
    score: item.total_score != null ? item.total_score : null,
    // 공모가는 **확정가만** 싣는다(2026-11-12). 이전에는 확정 전이면 밴드 상단을
    // `offer_price`로 넣었고, 상장 결과를 입력하면 그 값이 수익률의 분모가 됐다 — 확정가가
    // 밴드 아래로 정해진 종목은 수익률이 실제보다 낮게 남는다. 텔레그램 경로는 이 대입을
    // 하지 않는다. 확정 전에는 비워 두고, 확정가가 나온 뒤 다시 스캔해 등록하면 채워진다.
    factors: {
      competition_rate: item.competition_rate ?? null,
      final_price: item.final_price || null,
      lockup_ratio: item.lockup_ratio ?? null,
    },
    subscribed: true,
    alloc_amount: parseFloat(alloc) || null,
  };
  const r = await apiPost("/api/ipo/subscribe", body);
  if (r.ok) {
    toast(`✅ ${item.name} 청약 등록` + (item.final_price ? "" : " (공모가 미확정 — 비워 둠)"));
    loadIpoRecords();
  } else {
    const e = await r.json().catch(() => ({}));
    toast("❌ 등록 실패: " + (e.error || `HTTP ${r.status}`), true);
  }
}

async function loadIpoRecords() {
  const r = await fetch("/api/ipo/records");
  const records = await r.json();
  const tbody = document.getElementById("ipo-records-body");
  if (!records || records.length === 0) {
    tbody.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--muted)">기록 없음</td></tr>';
    loadIpoStats();
    return;
  }
  tbody.innerHTML = records.map(rec => {
    const g = rec.grade || "?";
    const gc = gradeColor(g);
    const mmdd = d => String(d).slice(4,6)+"/"+String(d).slice(6,8);
    const subEnd = rec.sub_end ? mmdd(rec.sub_end) : "-";
    const ld = rec.listing_date ? mmdd(rec.listing_date) : "-";
    const score = rec.score != null ? Number(rec.score).toFixed(1) : "-";
    const subBadge = rec.subscribed
      ? '<span style="color:#10b981;font-weight:600">✅ 청약</span>'
      : '<span style="color:var(--muted)">-</span>';
    let offerPrice = "-";
    // 확정가(final_price)가 수익률의 분모다(paper_db.ipo_close와 같은 순서). 2026-11-12
    // 이전 기록의 offer_price는 밴드 상단일 수 있다 — 확정가가 없을 때만 그 값을 보인다.
    try {
      const f = JSON.parse(rec.factors || "{}");
      const p = f.final_price || f.offer_price;
      offerPrice = p ? fmtNum(p, "원") : "미확정";
    } catch(e){}
    const listPrice = rec.listing_price ? fmtNum(rec.listing_price,"원") : "-";
    const retPct = fmtPct(rec.return_pct);
    const closeBtn = rec.listing_price == null && rec.subscribed
      ? `<button type="button" class="ipo-close" data-name="${esc(rec.name)}"
           style="padding:0.2rem 0.6rem;font-size:0.75rem;border:1px solid var(--border);border-radius:4px;cursor:pointer">
           📥 결과입력</button>`
      : (rec.listing_price != null ? "✔" : "-");
    return `<tr>
      <td><span style="color:${gc};font-weight:700">${esc(g)}</span></td>
      <td style="font-weight:600">${esc(rec.name)}</td>
      <td>${esc(subEnd)}</td><td>${esc(ld)}</td>
      <td class="num">${score}</td>
      <td>${subBadge}</td>
      <td class="num">${offerPrice}</td>
      <td class="num">${listPrice}</td>
      <td class="num">${retPct}</td>
      <td>${closeBtn}</td>
    </tr>`;
  }).join("");
  loadIpoStats();
}

// 결과입력 버튼은 종목명을 onclick 문자열에 끼우지 않는다 — data-name으로 싣고 여기서 읽는다.
document.getElementById("ipo-records-body").addEventListener("click", e => {
  const btn = e.target.closest("button.ipo-close");
  if (btn) ipoCloseModal(btn.dataset.name);
});
document.getElementById("btn-ipo-scan").addEventListener("click", ipoScan);
document.getElementById("ipo-close-cancel").addEventListener("click", () => {
  document.getElementById("ipo-close-modal").style.display = "none";
});
document.getElementById("ipo-close-save").addEventListener("click", ipoCloseSubmit);

function ipoCloseModal(name) {
  _ipoCloseTarget = name;
  document.getElementById("ipo-close-name").textContent = name;
  document.getElementById("ipo-close-price").value = "";
  const modal = document.getElementById("ipo-close-modal");
  modal.style.display = "flex";
}

async function ipoCloseSubmit() {
  const price = parseFloat(document.getElementById("ipo-close-price").value);
  if (!price || price <= 0) { alert("상장가를 입력하세요"); return; }
  const r = await apiPost("/api/ipo/close", {name: _ipoCloseTarget, listing_price: price});
  document.getElementById("ipo-close-modal").style.display = "none";
  if (r.ok) { toast("✅ 결과 저장"); loadIpoRecords(); }
  else {
    const e = await r.json().catch(() => ({}));
    toast("❌ 저장 실패: " + (e.error || `HTTP ${r.status}`), true);
  }
}

async function loadIpoStats() {
  const r = await fetch("/api/ipo/stats");
  const stats = await r.json();
  const tbody = document.getElementById("ipo-stats-body");
  if (!stats || stats.length === 0) {
    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--muted)">상장 완료 데이터 없음</td></tr>';
    return;
  }
  tbody.innerHTML = stats.map(s => {
    const gc = gradeColor(s.grade);
    return `<tr>
      <td><span style="color:${gc};font-weight:700">${esc(s.grade)}</span></td>
      <td class="num">${esc(s.n)}건</td>
      <td class="num">${fmtPct(s.avg_return)}</td>
      <td class="num">${fmtPct(s.min_return)}</td>
      <td class="num">${fmtPct(s.max_return)}</td>
      <td class="num">${esc(s.n_pos)}/${esc(s.n)}</td>
    </tr>`;
  }).join("");
}

// IPO 탭 클릭 시 기록 자동 로드
async function loadIpoStrategy() {
  const el = document.getElementById("ipo-strategy-note");
  if (!el) return;
  try {
    const d = await (await fetch("/api/ipo/strategy")).json();
    if (d.error) throw new Error(d.error);
    const others = Object.entries(d.options || {})
      .filter(([k]) => k !== d.strategy)
      .map(([k, v]) => `${k} ${v}`).join(" · ");
    el.innerHTML =
      `기록된 수익률은 <b>전략 ${esc(d.strategy)} — ${esc(d.label)}</b> 기준입니다.` +
      ` 기준은 <code>${esc(d.source)}</code>의 「현재 전략:」 한 줄에서 읽습니다.` +
      (others ? `<br>다른 선택지: ${esc(others)}` : "") +
      `<br><b>기준이 바뀌면 과거 수치와 섞이지 않도록</b> 전환 시점을 기록하세요` +
      ` — 전략 A(종가)와 B(고가)는 같은 종목에서도 수치가 크게 다릅니다.`;
  } catch (e) {
    el.textContent = "매도 전략을 읽지 못했습니다 — 기본값 A(상장 당일 종가)로 측정됩니다.";
  }
}

// 탭을 열 때는 이 서버가 마지막으로 돌린 스캔 결과만 읽는다 — 새로 돌리지 않는다.
let ipoScanShown = false;
async function loadIpoScanLast() {
  if (ipoScanShown) return;
  try {
    const d = await (await fetch("/api/ipo/scan")).json();
    if (ipoScanShown || !Array.isArray(d.items)) return;
    renderIpoScan(d.items);
    document.getElementById("ipo-scan-status").textContent =
      `마지막 스캔 ${String(d.scanned_at || "").replace("T", " ")} · ${d.items.length}건`;
  } catch (e) { /* 마지막 결과가 없으면 안내 문구 그대로 둔다 */ }
}

document.querySelector(".tab[data-tab='tab-ipo']").addEventListener("click", () => {
  loadIpoScanLast();
  loadIpoRecords();
  loadIpoStrategy();
});

// ── 전략 비교 탭 (v3.49) ─────────────────────────────────────────────────────
const STRAT_AXES = [["slot", "봇"], ["reason", "청산 사유"], ["hold", "보유 기간"],
                    ["era", "규칙 전후"], ["tag", "진입 태그"]];
let stratData = null, stratAxis = "slot";

function renderStratAxes() {
  document.getElementById("strat-axes").innerHTML = STRAT_AXES.map(
    ([k, t]) => `<button type="button" class="chip" data-axis="${k}" ` +
                `aria-pressed="${k === stratAxis}">${t}</button>`).join("");
}

function renderStratTable() {
  const c = stratData.axes[stratAxis];
  const tbody = document.getElementById("strat-tbody");
  document.getElementById("strat-title").textContent =
    `${c.title} (완결 ${c.total.n}건)`;
  document.getElementById("strat-caveat").textContent = c.caveat || "";
  const num = (x, u) => (x === null || x === undefined) ? "—" : esc(x) + (u || "");
  const won = x => (x === null || x === undefined) ? "—" : Number(x).toLocaleString() + "원";
  tbody.innerHTML = c.rows.length ? c.rows.map(r => {
    const pcls = r.pnl > 0 ? "up" : (r.pnl < 0 ? "down" : "");
    const ecls = r.edge_ret === null ? "" : (r.edge_ret > 0 ? "up" : (r.edge_ret < 0 ? "down" : ""));
    const edge = r.edge_ret === null ? "—" :
                 (r.edge_ret > 0 ? "+" : "") + esc(r.edge_ret) + "%p";
    return `<tr>
      <td>${esc(r.label)}${r.small ? '<span class="ticker">†</span>' : ""}</td>
      <td class="num">${esc(r.n)}</td>
      <td class="num">${num(r.share_n, "%")}</td>
      <td class="num">${num(r.win_rate, "%")}</td>
      <td class="num delta ${pcls}">${won(r.pnl)}</td>
      <td class="num">${num(r.avg_ret, "%")}</td>
      <td class="num delta ${ecls}">${edge}</td>
      <td class="num">${num(r.profit_factor)}</td>
      <td class="num">${num(r.avg_hold_days, "일")}</td>
    </tr>`;
  }).join("") : `<tr><td colspan="9" class="muted">해당 축에 거래가 없습니다.</td></tr>`;
}

const QUALITY_KIND = {
  stale_price: {title: "오래된 가격",
    why: "진입가가 며칠 전 종가와 원 단위까지 일치한 자동 매수 배치입니다."},
  fill_out_of_range: {title: "체결가가 그날 가격 범위 밖",
    why: "안전장치(2026-08-27) 이전 거래 중 매수가나 매도가가 그날 저가~고가(±0.5%)를 벗어나 실제로는 체결될 수 없었던 건입니다."},
};

// 품질 제외·표시 거래의 한 줄. 두 표가 같은 꼴이라 한 곳에서 이스케이프한다.
function qualityRow(r) {
  return `<tr>
    <td>${esc(r.name || r.ticker)}<span class="ticker">${esc(r.ticker)}</span></td>
    <td>${esc(r.slot)}</td>
    <td class="muted">${esc(String(r.buy_at || "").slice(0, 16))}</td>
    <td class="num"><span class="delta ${r.pnl > 0 ? "up" : r.pnl < 0 ? "down" : ""}">${r.ret > 0 ? "+" : ""}${esc(r.ret)}%</span>
      <span class="muted">${signed(r.pnl)}원</span></td>
    <td class="muted">${esc(r.reason)}</td></tr>`;
}

function renderStratAttribution() {
  const a = stratData.attribution;
  const box = document.getElementById("strat-attr");
  const cards = [];
  const exc = stratData.excluded || {n: 0};
  const flg = stratData.flagged || {n: 0};
  if (exc.n) {
    // 종류별로 묶어 접어 둔다(2026-10-27). 이전엔 앞 12건만, 설명도 「오래된 가격」 하나만
    // 보여 체결가 범위 밖(fill_out_of_range) 15건이 왜 빠졌는지 화면에서 알 수 없었다.
    const groups = {};
    (exc.rows || []).forEach(r => { (groups[r.kind || "unknown"] ||= []).push(r); });
    const sections = Object.entries(groups).map(([kind, rows]) => {
      const info = QUALITY_KIND[kind] || {title: kind, why: ""};
      const sum = rows.reduce((a, r) => a + r.pnl, 0);
      return `<details class="quality-group">
        <summary><b>${esc(info.title)}</b> ${rows.length}건 · ${signed(sum)}원</summary>
        <p class="muted" style="margin:6px 0 8px;">${esc(info.why)}</p>
        <table><thead><tr><th>종목</th><th>봇</th><th>매수 시각</th><th class="num">손익</th><th>사유</th></tr></thead>
        <tbody>${rows.map(qualityRow).join("")}</tbody></table>
      </details>`;
    }).join("");
    cards.push(`<div class="card">
      <div class="slot-name">데이터 품질 제외 ${esc(exc.n)}건 · ${signed(exc.pnl)}원</div>
      <p class="muted" style="margin-top:8px;">
        시장이 낸 손익이 아니라 <b>가격 기록 오류가 만든 손익</b>이라 아래 표에서 뺐습니다.
        <b>기록은 DB에 그대로 남아 있습니다.</b> 손실 건과 수익 건을 같은 기준으로
        함께 뺐습니다 — 유리한 쪽만 고르면 그게 더 큰 왜곡입니다. 종류를 누르면 건별 사유가 보입니다.
      </p>
      ${sections}
    </div>`);
  }
  if (flg.n) {
    cards.push(`<div class="card" style="margin-top:20px;">
      <div class="slot-name">표시만 한 거래 ${esc(flg.n)}건 · ${signed(flg.pnl)}원</div>
      <p class="muted" style="margin-top:8px;">
        의심스러운 점이 있지만 <b>집계에는 포함</b>한 건입니다. 장외·개장 직후 기록돼
        <b>전 거래일 종가</b>가 진입가로 남은 건(판단은 실제였음)과, 안전장치 이후인데 체결가가
        그날 범위를 벗어난 건입니다.
      </p>
      <details class="quality-group"><summary>건별 사유 보기</summary>
        <table style="margin-top:8px;"><thead><tr><th>종목</th><th>봇</th><th>매수 시각</th><th class="num">손익</th><th>사유</th></tr></thead>
        <tbody>${(flg.rows || []).map(qualityRow).join("")}</tbody></table>
      </details>
    </div>`);
  }
  const odd = stratData.outliers || [];
  if (odd.length) {
    cards.push(`<div class="card">
      <div class="slot-name">수익률 이상치 ${odd.length}건 · ${fmt(stratData.outlier_pnl)}원</div>
      <p class="muted" style="margin-top:8px;">
        아래 거래는 스윙 매매에서 나올 수 없는 수익률입니다. 초기에 UI를 시험하며
        매수가를 임의로 입력한 기록으로 보입니다. <b>표에는 그대로 포함되어 있습니다</b> —
        조용히 빼면 나중에 왜 숫자가 달라졌는지 알 수 없기 때문입니다. 정리 여부는 직접 판단하세요.
      </p>
      <div class="stat-rows" style="margin-top:10px;">
        ${odd.map(o => `<span>${esc(o.name || o.ticker)} · ${esc(o.slot)}</span>` +
          `<span>${o.ret > 0 ? "+" : ""}${esc(o.ret)}% · ${fmt(o.pnl)}원 · ${esc(String(o.sell_at || "").slice(0, 10))}</span>`).join("")}
      </div>
    </div>`);
  }
  if (a.usable) { box.innerHTML = cards.join(""); return; }
  cards.push(`<div class="card" style="margin-top:20px;">
    <div class="slot-name">진입 전략 귀속 ${esc(a.tagged)}/${esc(a.total)}건 (${a.coverage === null ? "—" : esc(a.coverage) + "%"})</div>
    <p class="muted" style="margin-top:8px;">
      진입 조건(추세 위 눌림 · 정배열 · 신고가 돌파 · 과낙폭 반등)이 매수 기록에 남지 않아
      <b>진입 조건별 비교는 아직 불가능</b>합니다. 아래 표는 봇·청산 사유·보유 기간·규칙 시기로만
      나눈 것이며, 어느 진입 전략이 나은지는 말해 주지 않습니다.
    </p>
  </div>`);
  box.innerHTML = cards.join("");
}

async function loadStrategyCompare() {
  const status = document.getElementById("strat-status");
  status.textContent = "로딩 중...";
  try {
    const d = await (await fetch("/api/strategy/compare")).json();
    if (d.error) throw new Error(d.error);
    stratData = d;
    renderStratAxes();
    renderStratAttribution();
    renderStratTable();
    status.textContent = `완결 ${d.n}건 · ` + new Date().toLocaleTimeString();
  } catch (e) {
    status.textContent = "실패: " + e.message;
  }
}

document.getElementById("strat-axes").addEventListener("click", e => {
  const chip = e.target.closest(".chip");
  if (!chip || !stratData) return;
  stratAxis = chip.dataset.axis;
  renderStratAxes();
  renderStratTable();
});
document.getElementById("btn-strat-refresh").addEventListener("click", loadStrategyCompare);
document.querySelector(".tab[data-tab='tab-strategy']").addEventListener("click", () => {
  if (!stratData) loadStrategyCompare();
});

// ── 신호 정확도 탭 (v3.48) ───────────────────────────────────────────────────
function sigaccDays(a) {
  // **독립 단위는 건이 아니라 날이다.** 같은 날 신호는 같은 시장을 겪는다.
  return (a && a.days !== undefined && a.days !== null) ? ` · ${esc(a.days)}일치` : "";
}

function sigaccCard(title, a) {
  const pct = v => (v === null || v === undefined) ? "—" : esc(v) + "%";
  const edge = a.avg_edge;
  const cls = edge === null ? "" : (edge > 0 ? "up" : (edge < 0 ? "down" : ""));
  // 같은 날 매수 종목 − 약세 종목(2026-10-26). 베이스라인 edge에 섞인 시장 방향을 지운 값.
  const sp = a.spread;
  const spText = sp ? `${sp.mean > 0 ? "+" : ""}${sp.mean}%p (${sp.bull_wins}/${sp.days}일)` : "— (방향 섞인 날 없음)";
  return `<div class="slot">
    <div class="slot-name">${esc(title)}</div>
    <div class="slot-capital delta ${cls}">${edge === null ? "—" : (edge > 0 ? "+" : "") + esc(edge) + "%p"}</div>
    <div class="stat-rows">
      <span>표본</span><span>${esc(a.n)}건${sigaccDays(a)}</span>
      <span>적중률</span><span>${pct(a.hit_rate)}</span>
      <span>평균 수익률</span><span>${pct(a.avg_ret)}</span>
      <span title="같은 날 매수 종목 수익률 − 경고·매도 종목 수익률">같은 날 차이</span><span>${esc(spText)}</span>
      <span>판정</span><span>${esc(a.verdict)}</span>
    </div>
  </div>`;
}

async function loadSignalAccuracy() {
  const status = document.getElementById("sigacc-status");
  const box = document.getElementById("sigacc-summary");
  const tbody = document.getElementById("sigacc-tbody");
  const horizon = document.getElementById("sigacc-horizon").value;
  status.textContent = "로딩 중...";
  try {
    const d = await (await fetch(`/api/signal/accuracy?horizon=${horizon}`)).json();
    if (d.error) throw new Error(d.error);
    const s = d.summary;
    const cards = [sigaccCard("전체", s.total),
                   sigaccCard("발송된 신호", s.mtf.sent),
                   sigaccCard("MTF 억제분", s.mtf.suppressed)];
    for (const [k, a] of Object.entries(s.by_strategy)) cards.push(sigaccCard(k, a));
    // **지평별로 몇 건이 평가됐는지 먼저 말한다.** 「아직 없습니다」만 뜨면
    // 사람은 수집이 고장난 줄 안다 — 5거래일이 안 지난 것뿐일 수 있다.
    const avail = s.available || {};
    const availText = Object.keys(avail).length
      ? Object.entries(avail).map(([h, n]) => `${h}거래일 ${n}건`).join(" · ")
      : "";
    // 홀딩유지는 채점하지 않는다(2026-09-16) — 방향 예측이 아니라서. 건수만 말한다.
    const hold = s.hold || {};
    const holdText = hold.n
      ? `<p class="muted" style="margin:0 0 0.6rem;">홀딩유지 ${esc(hold.n)}건 · ${esc(hold.days)}일 — 채점 안 함(포지션 유지 판단이지 방향 예측이 아님). ` +
        `같은 날 같은 신호는 1건으로 센다.</p>`
      : "";
    box.innerHTML = (availText
      ? `<p class="muted" style="margin:0 0 0.6rem;">평가 완료(실행신호): ${esc(availText)}` +
        (s.waiting ? ` · 이 지평 대기 ${esc(s.waiting)}건(아직 ${esc(horizon)}거래일이 지나지 않음)` : "") +
        `</p>`
      : "") + holdText + cards.join("");

    const rows = d.recent || [];
    const key = `ret_${horizon}d`, bkey = `base_${horizon}d`, ekey = `edge_${horizon}d`;
    tbody.innerHTML = rows.length ? rows.map(r => {
      const v = r[key], e = r[ekey];
      const cls = v === null ? "" : (v > 0 ? "up" : (v < 0 ? "down" : ""));
      const ecls = e === null ? "" : (e > 0 ? "up" : (e < 0 ? "down" : ""));
      const num = x => (x === null || x === undefined) ? "—" : esc(x) + "%";
      return `<tr>
        <td class="muted">${esc(r.at)}</td>
        <td>${esc(r.name)}<span class="ticker">${esc(r.ticker)}</span></td>
        <td>${esc(r.strategy)}</td>
        <td>${esc(r.action)}</td>
        <td class="num delta ${cls}">${num(v)}</td>
        <td class="num">${num(r[bkey])}</td>
        <td class="num delta ${ecls}">${num(e)}</td>
        <td>${r.suppressed ? "억제" : "발송"}</td>
      </tr>`;
    }).join("") : `<tr><td colspan="8" class="muted">아직 평가된 신호가 없습니다.</td></tr>`;

    status.textContent = `평가 ${d.evaluated}건 · 대기 ${d.pending}건 · ` +
      new Date().toLocaleTimeString();
  } catch (e) {
    status.textContent = "실패: " + e.message;
  }
}
document.getElementById("btn-sigacc-refresh").addEventListener("click", loadSignalAccuracy);
document.getElementById("sigacc-horizon").addEventListener("change", loadSignalAccuracy);
document.querySelector(".tab[data-tab='tab-signal-acc']").addEventListener("click", loadSignalAccuracy);

// ── 벤치마크 탭 (v3.52) ──────────────────────────────────────────────────────
function benchCard(title, value, unit, meta, invert) {
  const v = (value === null || value === undefined) ? null : value;
  const cls = v === null ? "" : ((invert ? -v : v) > 0 ? "up" : ((invert ? -v : v) < 0 ? "down" : ""));
  const shown = v === null ? "—" : (v > 0 && !invert ? "+" : "") + v + unit;
  return `<div class="slot">
    <div class="slot-name">${esc(title)}</div>
    <div class="slot-capital delta ${cls}">${esc(shown)}</div>
    <div class="slot-meta"><span>${esc(meta)}</span></div>
  </div>`;
}

async function loadBenchmark() {
  const status = document.getElementById("bench-status");
  const grid = document.getElementById("bench-grid");
  const tbody = document.getElementById("bench-tbody");
  const note = document.getElementById("bench-note");
  const rf = document.getElementById("bench-rf").value;
  status.textContent = "로딩 중...";
  try {
    const d = await (await fetch(`/api/benchmark?rf=${rf}`)).json();
    if (d.error) throw new Error(d.error);
    const num = (v, u) => (v === null || v === undefined) ? "—" : v + (u || "");

    grid.innerHTML = [
      benchCard("초과수익 (vs 코스피)", d.excess_return, "%p",
                `내 ${num(d.port_return, "%")} · 코스피 ${num(d.bench_return, "%")}`),
      benchCard("MDD", d.mdd, "%", `코스피 ${num(d.bench_mdd, "%")}`, true),
      benchCard("샤프 (연환산)", d.sharpe, "", `코스피 ${num(d.bench_sharpe, "")}`),
      benchCard("알파 (연환산)", d.alpha, "%", `베타 ${num(d.beta, "")}`),
    ].join("");

    const parts = [`${esc(d.start)}~${esc(d.end)} · ${esc(d.n_days)}거래일 · 커버리지 ${d.coverage === null ? "—" : Math.round(d.coverage * 100) + "%"}`];
    if (!d.usable) parts.push(`<b>판정 보류: ${esc((d.reasons || []).join(" / "))}</b>`);
    if (d.missing_days) parts.push(`가격을 모르는 종목이 있어 건너뛴 날 ${esc(d.missing_days)}일 — 직전 값으로 메우지 않았습니다.`);
    if (!Number(rf)) parts.push("무위험수익률을 빼지 않은 샤프입니다(그만큼 후하게 나옵니다).");
    parts.push("완결 거래 순서가 아니라 <b>달력 위의 하루</b>를 단위로 센 값입니다. 보유 중 평가손실이 MDD에 반영됩니다.");
    note.innerHTML = parts.join("<br>");
    drawEquityChart(document.getElementById("bench-chart"), d.series);

    const rows = d.verdict || [];
    tbody.innerHTML = rows.length ? rows.map(c => {
      const mark = c.passed === null ? '<span class="muted">판정 불가</span>'
        : (c.passed ? '<span class="delta up">✅ 충족</span>' : '<span class="delta down">❌ 미충족</span>');
      return `<tr>
        <td>${esc(c.name)}</td>
        <td class="num">${c.value === null ? "—" : esc(c.value)}</td>
        <td class="num muted">${esc(c.threshold)} ${esc(c.direction)}</td>
        <td>${mark}</td>
      </tr>`;
    }).join("") : `<tr><td colspan="4" class="muted">아직 평가할 거래일이 없습니다.</td></tr>`;

    status.textContent = "업데이트: " + new Date().toLocaleTimeString();
  } catch(e) {
    status.textContent = "실패: " + e.message;
  }
}
document.getElementById("btn-bench-refresh").addEventListener("click", loadBenchmark);
document.getElementById("bench-rf").addEventListener("change", loadBenchmark);
document.querySelector(".tab[data-tab='tab-bench']").addEventListener("click", loadBenchmark);

// ── 탭 D: 실패 원인 분석 (v3.58) ────────────────────────────────────────────
const FAILURE_KIND_NOTE = {
  time: "시간축 — 같은 시기 거래는 같은 시장을 겪습니다. 이 차이는 대부분 시장 방향이며 전략 성과와 분리되지 않습니다.",
  tauto: "순환 정의 — 결과가 라벨을 정합니다. 발견이 아니라 검정이 살아 있는지 보는 대조군입니다.",
  outcome: "결과가 라벨에 딸려 옵니다 — 청산 규칙이 보유기간을 정합니다(손절 −7%는 빨리, 익절 +20%는 늦게 끝납니다). 실제로 6~20일 칸은 익절 비중 52%인데 나머지 칸은 29%입니다. '오래 들면 좋다'가 아니라 '익절까지 간 거래가 거기 모여 있다'에 가깝습니다.",
};

function failureVerdictCell(c) {
  if (c.verdict === "표본 부족") return '<span class="muted">표본 부족</span>';
  if (c.verdict === "우연 범위") return '<span class="muted">우연 범위</span>';
  const cls = c.verdict === "유의하게 좋음" ? "up" : "down";
  return `<span class="delta ${cls}">${esc(c.verdict)}</span>`;
}

async function loadFailureAnalysis() {
  const status = document.getElementById("failure-status");
  const text = document.getElementById("failure-text");
  const axes = document.getElementById("failure-axes");
  const card = document.getElementById("failure-narrative-card");
  const narr = document.getElementById("failure-narrative");
  const withLlm = document.getElementById("failure-llm").checked ? 1 : 0;
  status.textContent = withLlm ? "로딩 중... (LLM 총평은 수십 초 걸립니다)" : "로딩 중...";
  try {
    const d = await (await fetch(`/api/failure-analysis?llm=${withLlm}`)).json();
    if (d.error) throw new Error(d.error);
    text.textContent = d.text || "";
    text.className = "";

    axes.innerHTML = Object.entries(d.axes || {}).map(([name, cells]) => {
      const kind = (d.axis_kinds || {})[name] || "cross";
      const note = FAILURE_KIND_NOTE[kind];
      const badge = kind === "cross" ? "" :
        ` <span class="muted" style="font-weight:400;">· 대조군</span>`;
      return `<div class="card" style="margin-bottom:20px;">
        <h3>${esc(name)}${badge}</h3>
        ${note ? `<p class="muted">${note}</p>` : ""}
        <table>
          <thead><tr><th>${esc(name)}</th><th class="num">건수</th><th class="num">실현손익</th>
            <th class="num">평균</th><th class="num">승률</th><th class="num">백분위</th><th>판정</th></tr></thead>
          <tbody>${cells.map(c => `<tr>
            <td>${esc(c.label)}</td>
            <td class="num">${esc(c.n)}</td>
            <td class="num ${c.pnl > 0 ? "up" : (c.pnl < 0 ? "down" : "")}">${fmt(c.pnl)}원</td>
            <td class="num">${c.mean_ret > 0 ? "+" : ""}${esc(c.mean_ret)}%</td>
            <td class="num">${esc(c.win_rate)}%</td>
            <td class="num muted">${c.percentile === null ? "—" : esc(c.percentile)}</td>
            <td>${failureVerdictCell(c)}</td>
          </tr>`).join("")}</tbody>
        </table>
      </div>`;
    }).join("");

    if (d.narrative) { narr.textContent = d.narrative; card.style.display = ""; }
    else { card.style.display = "none"; }

    const bits = [`업데이트: ${new Date().toLocaleTimeString()}`];
    if (d.excluded) bits.push(`품질 규칙으로 ${d.excluded}건 제외`);
    status.textContent = bits.join(" · ");
  } catch(e) {
    status.textContent = "실패: " + e.message;
  }
}
// ── 탭 C: 국면 정확도 (2026-09-02) ───────────────────────────────────────────
// ── 운영 탭 (v3.67) ─────────────────────────────────────────────────────────
async function loadOps() {
  const status = document.getElementById("ops-status");
  const box = document.getElementById("ops-verdict");
  const wrap = document.getElementById("ops-table");
  status.textContent = "로딩 중...";
  try {
    const d = await (await fetch("/api/ops")).json();
    if (d.error) throw new Error(d.error);
    if (!d.record) {
      box.innerHTML = `<div class="crash-warn">${esc(d.note || "기록 없음")}</div>
        <p class="muted" style="margin-top:0.5rem;">설치: <code>${esc(d.how)}</code></p>`;
      wrap.innerHTML = ""; status.textContent = ""; return;
    }
    const r = d.record, bad = (r.failing || []).length;
    const ageMin = Math.round((Date.now() - new Date(r.at).getTime()) / 60000);
    const stale = ageMin > 45;
    box.innerHTML = `
      <div class="${bad ? "crash-warn" : "crash-ok"}">${bad ? `❌ ${bad}건 깨짐` : "✅ 전부 정상"} — ${esc(r.n)}개 검사</div>
      <p class="muted" style="margin-top:0.5rem;">
        잰 때 ${esc(String(r.at).replace("T", " "))} (${ageMin}분 전)${stale ? " — <b>감시 자체가 45분 넘게 조용합니다. launchd ops-probe를 확인하세요.</b>" : ""}
        <br>지금 다시 재려면(기록 없이): <code>${esc(d.how)}</code>
      </p>`;
    // 깨진 것만 펼친다(2026-10-27). 전부 정상인데 초록 행 30줄을 다 보이면 정작 볼 줄이 묻힌다.
    const row = c => `<tr><td>${c.ok ? "✅" : "❌"}</td><td>${esc(c.name)}</td><td class="muted">${esc(c.detail)}</td></tr>`;
    const checks = r.checks || [];
    const failing = checks.filter(c => !c.ok), passing = checks.filter(c => c.ok);
    const head = `<thead><tr><th></th><th>검사</th><th>상태</th></tr></thead>`;
    wrap.innerHTML = (failing.length ? `<div class="card"><table>${head}<tbody>${failing.map(row).join("")}</tbody></table></div>` : "") +
      `<div class="card"><details><summary class="muted" style="cursor:pointer;">정상 ${passing.length}개 검사 보기</summary>
        <table style="margin-top:8px;">${head}<tbody>${passing.map(row).join("")}</tbody></table></details></div>`;
    status.textContent = "";
  } catch (e) {
    status.textContent = "실패: " + e.message;
  }
}
document.getElementById("btn-ops-refresh").addEventListener("click", loadOps);
document.querySelector(".tab[data-tab='tab-ops']").addEventListener("click", loadOps);

async function loadPhaseAccuracy() {
  const status = document.getElementById("phase-acc-status");
  const box = document.getElementById("phase-acc-verdict");
  const wrap = document.getElementById("phase-acc-table");
  status.textContent = "로딩 중...";
  try {
    const d = await (await fetch("/api/paper/phase-validation")).json();
    if (d.error) throw new Error(d.error);
    const line = esc(String(d.line || "").replace(/\*\*/g, ""));
    if (!d.record) {
      box.innerHTML = `<div class="crash-warn">${line}</div>
        <p class="muted" style="margin-top:0.5rem;">측정하려면: <code>${esc(d.how)}</code></p>`;
      wrap.innerHTML = "";
      status.textContent = "";
      return;
    }
    const passed = d.record.any_passed;
    box.innerHTML = `
      <div class="${passed ? "crash-ok" : "crash-mid"}">${line}</div>
      <p class="muted" style="margin-top:0.5rem;">
        측정 ${esc(d.measured_at || "-")} · ${esc(d.record.note)} ·
        합격선 α=${d.record.alpha !== null && d.record.alpha !== undefined ? Number(d.record.alpha).toFixed(4) : "-"}
        <br>다시 재려면: <code>${esc(d.how)}</code> (원장에 남고 이 화면이 그것을 읽습니다)
      </p>`;
    const rows = Object.entries(d.record.tests || {});
    wrap.innerHTML = `
      <div class="card">
        <table>
          <thead><tr>
            <th>검정</th><th class="num">적중</th><th class="num">에피소드</th>
            <th class="num">우연 기대</th><th class="num">합격선</th><th class="num">p</th><th>판정</th>
          </tr></thead>
          <tbody>${rows.map(([k, t]) => `
            <tr>
              <td>${esc(k)}</td>
              <td class="num">${esc(t.hits)}</td>
              <td class="num">${esc(t.n)}</td>
              <td class="num">${t.p0 === null || t.p0 === undefined ? "—" : (t.p0 * 100).toFixed(1) + "%"}</td>
              <td class="num">${t.need === null || t.need === undefined ? "도달 불가" : esc(t.need + "/" + t.n)}</td>
              <td class="num">${t.p === null || t.p === undefined ? "—" : Number(t.p).toFixed(3)}</td>
              <td>${esc(t.verdict || "-")}</td>
            </tr>`).join("")}</tbody>
        </table>
        <p class="muted" style="margin-top:0.6rem;">
          <b>「우위 확인 불가」는 없다는 증명이 아닙니다.</b> 이 크기(에피소드 18개)로는 가릴 수 없다는 뜻입니다.
          국면 에피소드는 1년에 한 번쯤 늘어납니다 — 10년을 기다려도 28개입니다.<br>
          <b>Momentum과 Quality는 아예 잴 수 없습니다.</b> KRX 승인분에 해당 지수가 없는데,
          봇 가중치의 큰 쪽이 거기 걸려 있습니다(Expansion Momentum 0.533 · Contraction Quality 0.375).
        </p>
      </div>`;
    status.textContent = `업데이트: ${new Date().toLocaleTimeString()}`;
  } catch(e) {
    status.textContent = "실패: " + e.message;
  }
}
document.getElementById("btn-phase-acc-refresh").addEventListener("click", loadPhaseAccuracy);
document.querySelector(".tab[data-tab='tab-phase-acc']").addEventListener("click", loadPhaseAccuracy);

document.getElementById("btn-failure-refresh").addEventListener("click", loadFailureAnalysis);
document.querySelector(".tab[data-tab='tab-failure']").addEventListener("click", loadFailureAnalysis);

// ── 성과 탭 (v3.31) ──────────────────────────────────────────────────────────
async function loadPerformance() {
  const status = document.getElementById("perf-status");
  const grid = document.getElementById("perf-grid");
  const tbody = document.getElementById("perf-tbody");
  status.textContent = "로딩 중...";
  try {
    const data = await (await fetch("/api/performance")).json();
    if (data.error) throw new Error(data.error);

    grid.innerHTML = data.map(s => {
      const cls = s.total_pnl > 0 ? "up" : (s.total_pnl < 0 ? "down" : "");
      const retCls = s.total_return_pct > 0 ? "up" : (s.total_return_pct < 0 ? "down" : "");
      const wrText = s.win_rate !== null ? s.win_rate + "%" : "—";
      const sharpeText = (s.trade_sharpe !== null && s.trade_sharpe !== undefined)
        ? parseFloat(s.trade_sharpe).toFixed(2) : "—";
      const color = (window.SLOT_COLOR || {})[s.slot_name] || "var(--accent)";
      return `<div class="slot" style="--slot-color:${color}">
        <div class="slot-name">${esc(s.slot_name)}</div>
        <div class="slot-capital delta ${cls}">
          ${s.total_pnl > 0 ? "+" : ""}${fmt(s.total_pnl)}원</div>
        <div class="stat-rows">
          <span>승률</span><span>${esc(wrText)}</span>
          <span>수익률</span><span class="delta ${retCls}">${s.total_return_pct > 0 ? "+" : ""}${esc(s.total_return_pct)}%</span>
          <span>MDD</span><span>${esc(s.max_drawdown_pct)}%</span>
          <span>거래당 샤프</span><span>${sharpeText}</span>
          <span>보유</span><span>${esc(s.n_open_positions)}종목</span>
          <span>완결</span><span>${esc(s.n_closed)}건</span>
        </div>
      </div>`;
    }).join("");

    tbody.innerHTML = data.map(s => {
      const cls = s.total_pnl > 0 ? "up" : (s.total_pnl < 0 ? "down" : "");
      const retCls = s.total_return_pct > 0 ? "up" : (s.total_return_pct < 0 ? "down" : "");
      return `<tr>
        <td>${esc(s.slot_name)}</td>
        <td class="num">${esc(s.n_closed)}</td>
        <td class="num">${s.win_rate !== null ? esc(s.win_rate) + "%" : "—"}</td>
        <td class="num delta ${cls}">
          ${s.total_pnl > 0 ? "+" : ""}${fmt(s.total_pnl)}원</td>
        <td class="num delta ${retCls}">
          ${s.total_return_pct > 0 ? "+" : ""}${esc(s.total_return_pct)}%</td>
        <td class="num">${esc(s.max_drawdown_pct)}%</td>
        <td class="num">${(s.trade_sharpe !== null && s.trade_sharpe !== undefined) ? esc(s.trade_sharpe) : "—"}</td>
        <td class="num">${esc(s.n_open_positions)}</td>
        <td class="num">${fmt(s.open_cost)}원</td>
        <td class="num muted">${Number(s.excluded_n || 0) ? `${Number(s.excluded_n)}건 ${Number(s.excluded_pnl) > 0 ? "+" : ""}${Number(s.excluded_pnl || 0).toLocaleString()}원` : "—"}</td>
      </tr>`;
    }).join("");

    // 비중 합계가 100%가 아니면 수익률의 분모(시드)가 실제 자본과 다르다.
    const untrusted = data.some(s => s.seed_trusted === false);
    status.textContent = "업데이트: " + new Date().toLocaleTimeString()
      + (untrusted ? " · ⚠️ 슬롯 비중 합계가 100%가 아닙니다 — 수익률의 분모를 믿을 수 없습니다" : "");
  } catch(e) {
    status.textContent = "오류: " + e.message;
  }
}

document.getElementById("btn-perf-refresh").addEventListener("click", loadPerformance);
document.querySelector(".tab[data-tab='tab-perf']").addEventListener("click", loadPerformance);

// ─── 나만의 퀀트 (v3.47) ──────────────────────────
// 스캔 실행은 POST다(2026-11-12) — GET은 당일 캐시를 읽기만 한다. 캐시를 지우고 수 분을
// 도는 요청이 주소 한 줄로 실행되면 안 된다.
async function runMyquantScan() {
  const status = document.getElementById("myquant-status");
  const refresh = document.getElementById("myquant-refresh").checked;
  const btn = document.getElementById("btn-myquant-scan");
  status.textContent = "스캔 중... (첫 실행은 수 분)";
  btn.disabled = true;
  try {
    const r = await apiPost(`/api/paper/myquant-scan?refresh=${refresh ? "true" : "false"}`);
    const data = await r.json().catch(() => ({error: `HTTP ${r.status}`}));
    if (!r.ok || data.error) throw new Error(data.error || `HTTP ${r.status}`);
    renderMyquantScan(data.items || []);
    status.textContent = `${(data.items || []).length}종목 · ` + new Date().toLocaleTimeString();
  } catch(e) { status.textContent = "오류: " + e.message; }
  finally { btn.disabled = false; }
}

// 탭을 열 때 당일 캐시가 있으면 보여준다. 없으면 스캔을 시작하지 않고 안내만 둔다.
let myquantShown = false;
async function loadMyquantCached() {
  if (myquantShown) return;
  try {
    const data = await (await fetch("/api/paper/myquant-scan")).json();
    if (myquantShown || !Array.isArray(data.items)) return;
    renderMyquantScan(data.items);
    document.getElementById("myquant-status").textContent = `당일 캐시 ${data.items.length}종목`;
  } catch(e) { /* 캐시가 없으면 안내 문구 그대로 둔다 */ }
}

function renderMyquantScan(items) {
  const tbody = document.getElementById("myquant-tbody");
  myquantShown = true;
  window._myquantItems = items;
  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">조건 충족 종목 없음</td></tr>`;
    return;
  }
  tbody.innerHTML = items.map((it, i) => {
    const f = it.features || {};
    const pct = v => (v === null || v === undefined) ? "—" : (v * 100).toFixed(1) + "%";
    return `<tr>
      <td>${esc(it.name)} <span class="muted">${esc(it.ticker)}</span></td>
      <td class="num">${Number(it.price).toLocaleString()}</td>
      <td>${(it.matched || []).map(c => {
          const st = String((it.review && it.review[c]) || "미심사");
          const mark = st.startsWith("관찰") ? "🔵" :
                       st.startsWith("보류") ? "⚪" :
                       st.startsWith("기각") ? "🚫" : "·";
          return `<span title="${esc(st)}">${mark} ${esc(c)}</span>`;
        }).join("<br>")}</td>
      <td class="num">${pct(f.ma20_gap)}</td>
      <td class="num">${pct(f.dd20)}</td>
      <td class="num">${pct(f.ret5)}</td>
      <td><button type="button" class="myquant-buy" data-idx="${i}">매수</button></td>
    </tr>`;
  }).join("");
}
document.getElementById("myquant-tbody").addEventListener("click", e => {
  const btn = e.target.closest("button.myquant-buy");
  if (btn) myquantBuy(Number(btn.dataset.idx));
});

async function myquantBuy(idx) {
  const it = (window._myquantItems || [])[idx];
  if (!it) return;
  // 진입가는 **지금 시세**로만 기록한다(2026-11-12). `it.price`는 스캔 시점의 마지막 일봉
  // 종가이고 당일 캐시에 그대로 남는다 — 09:10에 스캔하고 14:00에 누르면 09:10의(장 시작
  // 전이면 전일의) 종가가 진입가가 됐고, 창은 그것을 「현재가」라고 불렀다. 자동 매수는
  // 이미 일봉 종가를 진입가로 받지 않는다(execution_price.py). 여기도 같다: 실시간 시세를
  // 못 얻으면 **기록하지 않고** 그렇다고 말한다.
  let quote;
  try {
    quote = await fetchQuote(it.ticker);
  } catch (e) {
    alert(`${it.name}: 실시간 시세를 얻지 못해 기록하지 않았습니다 (${e.message}).\n` +
          "잠시 뒤 다시 누르거나, 주문 탭에서 가격을 직접 확인해 입력하세요.");
    return;
  }
  const livePrice = Number(quote.price);
  if (quote.stale || !(livePrice > 0)) {
    alert(`${it.name}: 실시간 시세가 없어 기록하지 않았습니다.\n` +
          `지금 얻을 수 있는 값은 최근 영업일 종가(${fmt(Math.round(livePrice || 0))}원)뿐이고, ` +
          "장중에는 그 가격에 살 수 없습니다. 장중에 다시 누르거나 주문 탭에서 직접 입력하세요.");
    return;
  }
  const qty = prompt(`${it.name} (${it.ticker}) 매수 수량?\n` +
    `실시간 현재가 ${fmt(Math.round(livePrice))}원 (스캔 시점 종가 ${fmt(Math.round(Number(it.price)))}원)`);
  if (!qty || !(parseInt(qty) > 0)) return;
  const notes = `MQ[${it.matched.join(",")}] 스캔매수`;
  const sourceEventId = crypto.randomUUID();
  try {
    const res = await (await apiPost("/api/paper/buy",
      {slot: "마이퀀트", ticker: it.ticker, name: it.name,
       quantity: parseInt(qty), price: livePrice, notes,
       source_event_id: sourceEventId})).json();
    if (res.error || res.ok === false) throw new Error(res.error || "실패");
    alert(`매수 기록 완료 — 태그: ${it.matched.join(", ")}`);
    loadMyquantTags();
    if (typeof reload === "function") reload();
  } catch(e) { alert("매수 실패: " + e.message); }
}

async function loadMyquantTags() {
  try {
    const data = await (await fetch("/api/paper/myquant-tags")).json();
    if (data.text) document.getElementById("myquant-tags").textContent = data.text;
  } catch(e) { /* 무시 */ }
}

document.getElementById("btn-myquant-scan").addEventListener("click", runMyquantScan);
document.querySelector(".tab[data-tab='tab-myquant']").addEventListener("click", () => {
  loadMyquantCached();
  loadMyquantTags();
});


// 탭별 지연 로딩 리스너가 모두 붙은 뒤에 연다 — 먼저 열면 #ops로 들어와도 빈 화면이다.
openFromHash();
