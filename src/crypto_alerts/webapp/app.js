/* Telegram Mini App frontend for Alt & Meme Pulse */

const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;

function applySafeAreaInsets() {
  if (!tg) return;
  const sys = tg.safeAreaInset || {};
  const cnt = tg.contentSafeAreaInset || {};
  const root = document.documentElement.style;
  const top = (sys.top || 0) + (cnt.top || 0);
  const bottom = (sys.bottom || 0) + (cnt.bottom || 0);
  const left = (sys.left || 0) + (cnt.left || 0);
  const right = (sys.right || 0) + (cnt.right || 0);
  if (top || bottom || left || right) {
    root.setProperty("--app-safe-top", `${top}px`);
    root.setProperty("--app-safe-bottom", `${bottom}px`);
    root.setProperty("--app-safe-left", `${left}px`);
    root.setProperty("--app-safe-right", `${right}px`);
  }
}

function enterTelegramFullscreen() {
  if (!tg) return;
  tg.ready();
  tg.expand();
  try {
    if (tg.isVersionAtLeast?.("7.7")) {
      tg.disableVerticalSwipes?.();
    }
  } catch (_) {}
  try {
    if (tg.isVersionAtLeast?.("8.0") && typeof tg.requestFullscreen === "function" && !tg.isFullscreen) {
      tg.requestFullscreen();
    }
  } catch (_) {}
  try {
    tg.setHeaderColor("#080c14");
    tg.setBackgroundColor("#080c14");
  } catch (_) {}
  applySafeAreaInsets();
}

if (tg) {
  enterTelegramFullscreen();
  try {
    tg.onEvent("safeAreaChanged", applySafeAreaInsets);
    tg.onEvent("contentSafeAreaChanged", applySafeAreaInsets);
    tg.onEvent("fullscreenChanged", applySafeAreaInsets);
    tg.onEvent("viewportChanged", () => {
      if (!tg.isExpanded) tg.expand();
      applySafeAreaInsets();
    });
  } catch (_) {}
}

const state = {
  metric: "spikes",
  category: "all",
  query: "",
  subFilter: "all",
  openCoin: null,
  timer: null,
};

function haptic() {
  try {
    tg?.HapticFeedback?.impactOccurred("light");
  } catch (_) {}
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtUsd(val, signed = false) {
  const n = Number(val || 0);
  const abs = Math.abs(n);
  let sign = "";
  if (n < 0) sign = "-";
  else if (signed && n > 0) sign = "+";

  if (abs >= 1e9) return `${sign}$${(abs / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `${sign}$${(abs / 1e6).toFixed(2)}M`;
  if (abs >= 1e3) return `${sign}$${(abs / 1e3).toFixed(1)}K`;
  return `${sign}$${abs.toFixed(0)}`;
}

function fmtPct(val) {
  const n = Number(val || 0);
  return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
}

function fmtPrice(p) {
  const n = Number(p || 0);
  if (n <= 0) return "0";
  if (n >= 1000) return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
  if (n >= 1) return n.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
  if (n >= 0.01) return n.toFixed(5).replace(/0+$/, "").replace(/\.$/, "");
  return n.toFixed(8).replace(/0+$/, "").replace(/\.$/, "");
}

function fmtAgo(tsMs) {
  if (!tsMs) return "";
  const sec = Math.max(0, Math.floor((Date.now() - tsMs) / 1000));
  if (sec < 60) return `${sec}с назад`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}м назад`;
  return `${Math.floor(min / 60)}ч назад`;
}

function catBadge(cat) {
  return cat === "meme"
    ? `<span class="tag meme">🐸 Мем</span>`
    : `<span class="tag alt">🪙 Альт</span>`;
}

function metricLabel(m) {
  const map = {
    oi: "📊 OI",
    liquidation: "💥 Ликв",
    volume: "📈 Объем",
    cvd: "⚖️ CVD",
  };
  return map[m] || m;
}

function renderSparkline(values, mode = "line", width = 76, height = 24) {
  if (!values || values.length < 2) return "";
  if (mode === "bars" || mode === "signed_bars") {
    const maxAbs = Math.max(...values.map((v) => Math.abs(v)), 1);
    const barW = Math.max(2, (width - values.length) / values.length);
    const midY = mode === "signed_bars" ? height / 2 : height;
    const rects = values
      .map((v, idx) => {
        const x = idx * (barW + 1);
        if (mode === "signed_bars") {
          const h = Math.max(2, (Math.abs(v) / maxAbs) * (height / 2 - 1));
          const y = v >= 0 ? midY - h : midY;
          const fill = v >= 0 ? "#10b981" : "#f43f5e";
          return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="1" fill="${fill}" opacity="0.9"/>`;
        }
        const h = Math.max(2, (v / maxAbs) * (height - 2));
        const y = height - h;
        const fill = idx === values.length - 1 ? "#10b981" : "#06b6d4";
        return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="1" fill="${fill}" opacity="0.85"/>`;
      })
      .join("");
    return `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">${rects}</svg>`;
  }

  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const pts = values
    .map((v, i) => {
      const x = (i / (values.length - 1)) * (width - 2) + 1;
      const y = height - 2 - ((v - min) / span) * (height - 4);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const rising = values[values.length - 1] >= values[0];
  const color = rising ? "#10b981" : "#f43f5e";
  return `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}"><polyline fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="${pts}"/></svg>`;
}

async function fetchJson(url) {
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

async function refreshAll() {
  const qs = `category=${encodeURIComponent(state.category)}&q=${encodeURIComponent(state.query)}`;
  try {
    const [overview, metricData] = await Promise.all([
      fetchJson(`/api/overview?${qs}`),
      fetchJson(`/api/metrics/${state.metric}?${qs}`),
    ]);
    renderOverview(overview);
    renderMetricPanel(metricData);
    if (state.openCoin) {
      const detail = await fetchJson(`/api/coin/${encodeURIComponent(state.openCoin)}`);
      renderCoinDetail(detail);
    }
  } catch (err) {
    document.getElementById("metric-view").innerHTML =
      `<div class="empty-card">Ошибка связи с сервером: ${escapeHtml(err.message)}</div>`;
  }
}

function renderOverview(ov) {
  const exList = Object.entries(ov.exchanges || {})
    .map(([k, v]) => `${k}: ${v}`)
    .join(" • ");
  document.getElementById("status-sub").textContent =
    `${ov.tracked_coins} монет (🐸 ${ov.meme_coins} / 🪙 ${ov.alt_coins}) • ${exList || "подключение"}`;

  document.getElementById("cnt-all").textContent = ov.tracked_coins;
  document.getElementById("cnt-meme").textContent = ov.meme_coins;
  document.getElementById("cnt-alt").textContent = ov.alt_coins;

  const badges = ov.badges || {};
  for (const key of ["spikes", "oi", "liquidations", "volume", "cvd"]) {
    const el = document.getElementById(`badge-${key}`);
    if (el) el.textContent = badges[key] ?? 0;
  }
}

function renderMetricPanel(data) {
  const root = document.getElementById("metric-view");
  if (data.metric === "spikes") return renderSpikes(root, data);
  if (data.metric === "oi") return renderOI(root, data);
  if (data.metric === "liquidations") return renderLiquidations(root, data);
  if (data.metric === "volume") return renderVolume(root, data);
  if (data.metric === "cvd") return renderCVD(root, data);
}

function renderSpikes(root, data) {
  const byM = data.kpis?.by_metric || {};
  const filters = [
    ["all", "Все"],
    ["oi", "📊 OI"],
    ["liquidation", "💥 Ликв"],
    ["volume", "📈 Объем"],
    ["cvd", "⚖️ CVD"],
  ];
  let events = data.events || [];
  if (state.subFilter !== "all") {
    events = events.filter((e) => e.metric === state.subFilter);
  }

  const kpis = `
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Всего всплесков</div>
        <div class="kpi-val num warn">${data.kpis?.total_spikes || 0}</div>
        <div class="kpi-sub">в памяти ленты</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">По метрикам</div>
        <div class="kpi-val num">OI ${byM.oi || 0} / L ${byM.liquidation || 0}</div>
        <div class="kpi-sub">Vol ${byM.volume || 0} / CVD ${byM.cvd || 0}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Последний хит</div>
        <div class="kpi-val">${escapeHtml(data.kpis?.hottest_symbol || "—")}</div>
        <div class="kpi-sub">${events[0] ? fmtAgo(events[0].ts_ms) : "ожидание"}</div>
      </div>
    </div>`;

  const subbar = `
    <div class="subbar">
      <div class="section-title">Лента всплесков</div>
      <div class="sub-pills">
        ${filters.map(([k, lbl]) => `<button class="sub-pill ${state.subFilter === k ? "active" : ""}" data-sub="${k}">${lbl}</button>`).join("")}
      </div>
    </div>`;

  const cards = events.length
    ? events
        .map(
          (ev) => `
      <div class="data-card spike-glow" data-coin="${escapeHtml(ev.symbol)}">
        <div class="card-row">
          <div class="coin-id">
            <span class="sym">${escapeHtml(ev.symbol)}</span>
            ${catBadge(ev.category)}
            <span class="tag spike">${metricLabel(ev.metric)}</span>
            <span class="tag ex">${escapeHtml(ev.exchange)}</span>
          </div>
          <span class="num" style="font-size:11px;color:var(--muted)">${fmtAgo(ev.ts_ms)}</span>
        </div>
        <div class="card-meta">
          <span style="color:var(--text);font-weight:600">${escapeHtml(ev.summary)}</span>
          ${ev.price ? `<span class="num">$${fmtPrice(ev.price)}</span>` : ""}
        </div>
      </div>`
        )
        .join("")
    : `<div class="empty-card">Пока всплесков нет — мониторинг альткоинов и мемкоинов работает в реальном времени.</div>`;

  root.innerHTML = `${kpis}${subbar}<div class="cards-list">${cards}</div>`;
}

function renderOI(root, data) {
  const g = data.kpis?.top_gainer;
  const l = data.kpis?.top_loser;
  let rows = [...(data.rows || [])];
  if (state.subFilter === "up") rows = rows.filter((r) => r.oi_5m_pct >= 0).sort((a, b) => b.oi_5m_pct - a.oi_5m_pct);
  else if (state.subFilter === "down") rows = rows.filter((r) => r.oi_5m_pct < 0).sort((a, b) => a.oi_5m_pct - b.oi_5m_pct);
  else if (state.subFilter === "size") rows.sort((a, b) => b.oi_usd - a.oi_usd);

  const kpis = `
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Суммарный OI</div>
        <div class="kpi-val num cyan">${fmtUsd(data.kpis?.total_oi_usd || 0)}</div>
        <div class="kpi-sub">отслеживаемых пар</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Лидер роста 5м</div>
        <div class="kpi-val num pos">${g ? `${escapeHtml(g.symbol)} ${fmtPct(g.oi_5m_pct)}` : "—"}</div>
        <div class="kpi-sub">${g ? fmtUsd(g.oi_5m_usd, true) : "сбор 5м базы"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Лидер падения 5м</div>
        <div class="kpi-val num neg">${l ? `${escapeHtml(l.symbol)} ${fmtPct(l.oi_5m_pct)}` : "—"}</div>
        <div class="kpi-sub">${l ? fmtUsd(l.oi_5m_usd, true) : "сбор 5м базы"}</div>
      </div>
    </div>`;

  const subbar = `
    <div class="subbar">
      <div class="section-title">Открытый интерес</div>
      <div class="sub-pills">
        <button class="sub-pill ${state.subFilter === "all" ? "active" : ""}" data-sub="all">По импульсу</button>
        <button class="sub-pill ${state.subFilter === "up" ? "active" : ""}" data-sub="up">Рост ↑</button>
        <button class="sub-pill ${state.subFilter === "down" ? "active" : ""}" data-sub="down">Снижение ↓</button>
        <button class="sub-pill ${state.subFilter === "size" ? "active" : ""}" data-sub="size">По объему OI</button>
      </div>
    </div>`;

  const cards = rows.length
    ? rows
        .map(
          (r) => `
      <div class="data-card" data-coin="${escapeHtml(r.symbol)}">
        <div class="card-row">
          <div class="coin-id">
            <span class="sym">${escapeHtml(r.symbol)}</span>
            ${catBadge(r.category)}
            <span class="tag ex">${escapeHtml(r.exchange)}</span>
          </div>
          <div class="spark-box">
            ${renderSparkline(r.spark, "line")}
            <div style="text-align:right">
              <div class="num ${r.oi_5m_pct >= 0 ? "pos" : "neg"}" style="font-weight:800">${fmtPct(r.oi_5m_pct)}</div>
              <div class="num" style="font-size:11px;color:var(--muted)">${fmtUsd(r.oi_5m_usd, true)}</div>
            </div>
          </div>
        </div>
        <div class="card-meta">
          <span>OI: <b class="num" style="color:var(--text)">${fmtUsd(r.oi_usd)}</b>${r.zscore != null ? ` • Z ${r.zscore >= 0 ? "+" : ""}${r.zscore}σ` : ""}</span>
          <span>${escapeHtml(r.regime)}</span>
        </div>
      </div>`
        )
        .join("")
    : `<div class="empty-card">Данные по открытому интересу собираются (нужно ~3–5 минут истории).</div>`;

  root.innerHTML = `${kpis}${subbar}<div class="cards-list">${cards}</div>`;
}

function renderLiquidations(root, data) {
  const k = data.kpis || {};
  const total = (k.total_long_usd || 0) + (k.total_short_usd || 0);
  const shortPct = total > 0 ? (k.total_short_usd / total) * 100 : 50;
  let events = data.events || [];
  if (state.subFilter === "LONG" || state.subFilter === "SHORT") {
    events = events.filter((e) => e.side === state.subFilter);
  } else if (state.subFilter === "cascade") {
    events = events.filter((e) => e.is_cascade || e.is_spike);
  }

  const kpis = `
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Ликвидации Лонгов</div>
        <div class="kpi-val num neg">${fmtUsd(k.total_long_usd || 0)}</div>
        <div class="kpi-sub">с запуска</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Ликвидации Шортов</div>
        <div class="kpi-val num pos">${fmtUsd(k.total_short_usd || 0)}</div>
        <div class="kpi-sub">каскадов: ${k.cascade_count || 0}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Крупнейшая</div>
        <div class="kpi-val num warn">${k.biggest ? fmtUsd(k.biggest.usd_value) : "—"}</div>
        <div class="kpi-sub">${k.biggest ? escapeHtml(k.biggest.symbol) : "ожидание"}</div>
      </div>
    </div>
    <div class="kpi-card" style="margin-bottom:12px">
      <div class="card-row" style="font-size:11px">
        <span class="neg">Лонги ${total > 0 ? (100 - shortPct).toFixed(0) : 50}%</span>
        <span style="color:var(--muted)">Баланс ликвидаций</span>
        <span class="pos">Шорты ${total > 0 ? shortPct.toFixed(0) : 50}%</span>
      </div>
      <div class="ratio-bar"><div class="ratio-fill" style="width:${shortPct.toFixed(1)}%"></div></div>
    </div>`;

  const subbar = `
    <div class="subbar">
      <div class="section-title">Поток ликвидаций</div>
      <div class="sub-pills">
        <button class="sub-pill ${state.subFilter === "all" ? "active" : ""}" data-sub="all">Все</button>
        <button class="sub-pill ${state.subFilter === "LONG" ? "active" : ""}" data-sub="LONG">Лонги 🔴</button>
        <button class="sub-pill ${state.subFilter === "SHORT" ? "active" : ""}" data-sub="SHORT">Шорты 🟢</button>
        <button class="sub-pill ${state.subFilter === "cascade" ? "active" : ""}" data-sub="cascade">Каскады ⚡</button>
      </div>
    </div>`;

  const cards = events.length
    ? events
        .map((e) => {
          const isLong = e.side === "LONG";
          return `
        <div class="data-card ${e.is_spike ? "spike-glow" : ""}" data-coin="${escapeHtml(e.symbol)}">
          <div class="card-row">
            <div class="coin-id">
              <span class="sym">${escapeHtml(e.symbol)}</span>
              ${catBadge(e.category)}
              <span class="tag ${isLong ? "long" : "short"}">${e.is_cascade ? "КАСКАД " : ""}${isLong ? "LONG" : "SHORT"}</span>
              <span class="tag ex">${escapeHtml(e.exchange)}</span>
            </div>
            <div class="num ${isLong ? "neg" : "pos"}" style="font-weight:800;font-size:15px">${fmtUsd(e.usd_value)}</div>
          </div>
          <div class="card-meta">
            <span class="num">Цена: $${fmtPrice(e.price)}${e.is_cascade ? ` • ${e.qty} орд.` : ""}</span>
            <span>${fmtAgo(e.ts_ms)}</span>
          </div>
        </div>`;
        })
        .join("")
    : `<div class="empty-card">Крупных ликвидаций по выбранным монетам пока не зафиксировано.</div>`;

  root.innerHTML = `${kpis}${subbar}<div class="cards-list">${cards}</div>`;
}

function renderVolume(root, data) {
  const k = data.kpis || {};
  let rows = [...(data.rows || [])];
  if (state.subFilter === "15m") rows.sort((a, b) => b.vol_15m_usd - a.vol_15m_usd);

  const kpis = `
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Объем 15м (все)</div>
        <div class="kpi-val num pos">${fmtUsd(k.total_15m_vol_usd || 0)}</div>
        <div class="kpi-sub">по альт/мемам</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Макс. всплеск 1м</div>
        <div class="kpi-val num warn">${k.hottest ? `x${k.hottest.vol_mult}` : "—"}</div>
        <div class="kpi-sub">${k.hottest ? escapeHtml(k.hottest.symbol) : "—"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Лидер 15м</div>
        <div class="kpi-val num">${k.top_v15 ? escapeHtml(k.top_v15.symbol) : "—"}</div>
        <div class="kpi-sub">${k.top_v15 ? fmtUsd(k.top_v15.vol_15m_usd) : "—"}</div>
      </div>
    </div>`;

  const subbar = `
    <div class="subbar">
      <div class="section-title">Активность объема</div>
      <div class="sub-pills">
        <button class="sub-pill ${state.subFilter === "all" ? "active" : ""}" data-sub="all">По всплеску (x)</button>
        <button class="sub-pill ${state.subFilter === "15m" ? "active" : ""}" data-sub="15m">По объему 15м</button>
      </div>
    </div>`;

  const cards = rows.length
    ? rows
        .map(
          (r) => `
      <div class="data-card ${r.vol_mult >= 3.0 ? "spike-glow" : ""}" data-coin="${escapeHtml(r.symbol)}">
        <div class="card-row">
          <div class="coin-id">
            <span class="sym">${escapeHtml(r.symbol)}</span>
            ${catBadge(r.category)}
            <span class="tag ex">${escapeHtml(r.exchange)}</span>
          </div>
          <div class="spark-box">
            ${renderSparkline(r.spark, "bars")}
            <div style="text-align:right">
              <div class="num ${r.vol_mult >= 2.5 ? "warn" : "cyan"}" style="font-weight:800">x${r.vol_mult.toFixed(1)}</div>
              <div class="num" style="font-size:11px;color:var(--muted)">1м: ${fmtUsd(r.vol_1m_usd)}</div>
            </div>
          </div>
        </div>
        <div class="ratio-bar"><div class="ratio-fill" style="width:${r.buy_ratio}%"></div></div>
        <div class="card-meta">
          <span>15м: <b class="num" style="color:var(--text)">${fmtUsd(r.vol_15m_usd)}</b> • Покупки ${r.buy_ratio}%</span>
          <span class="num">$${fmtPrice(r.price)}</span>
        </div>
      </div>`
        )
        .join("")
    : `<div class="empty-card">Потоки объема загружаются...</div>`;

  root.innerHTML = `${kpis}${subbar}<div class="cards-list">${cards}</div>`;
}

function renderCVD(root, data) {
  const k = data.kpis || {};
  let rows = [...(data.rows || [])];
  if (state.subFilter === "buy") rows = rows.filter((r) => r.cvd_15m_usd > 0).sort((a, b) => b.cvd_15m_usd - a.cvd_15m_usd);
  else if (state.subFilter === "sell") rows = rows.filter((r) => r.cvd_15m_usd < 0).sort((a, b) => a.cvd_15m_usd - b.cvd_15m_usd);

  const kpis = `
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Нетто CVD 15м</div>
        <div class="kpi-val num ${(k.net_cvd_15m_usd || 0) >= 0 ? "pos" : "neg"}">${fmtUsd(k.net_cvd_15m_usd || 0, true)}</div>
        <div class="kpi-sub">рынок альт/мем</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Топ покупки 15м</div>
        <div class="kpi-val num pos">${k.top_buy ? escapeHtml(k.top_buy.symbol) : "—"}</div>
        <div class="kpi-sub">${k.top_buy ? fmtUsd(k.top_buy.cvd_15m_usd, true) : "—"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Топ продажи 15м</div>
        <div class="kpi-val num neg">${k.top_sell ? escapeHtml(k.top_sell.symbol) : "—"}</div>
        <div class="kpi-sub">${k.top_sell ? fmtUsd(k.top_sell.cvd_15m_usd, true) : "—"}</div>
      </div>
    </div>`;

  const subbar = `
    <div class="subbar">
      <div class="section-title">Кумулятивная дельта (CVD)</div>
      <div class="sub-pills">
        <button class="sub-pill ${state.subFilter === "all" ? "active" : ""}" data-sub="all">Все</button>
        <button class="sub-pill ${state.subFilter === "buy" ? "active" : ""}" data-sub="buy">+ Покупки 🟢</button>
        <button class="sub-pill ${state.subFilter === "sell" ? "active" : ""}" data-sub="sell">- Продажи 🔴</button>
      </div>
    </div>`;

  const cards = rows.length
    ? rows
        .map(
          (r) => `
      <div class="data-card" data-coin="${escapeHtml(r.symbol)}">
        <div class="card-row">
          <div class="coin-id">
            <span class="sym">${escapeHtml(r.symbol)}</span>
            ${catBadge(r.category)}
            <span class="tag ex">${escapeHtml(r.exchange)}</span>
          </div>
          <div class="spark-box">
            ${renderSparkline(r.spark, "signed_bars")}
            <div style="text-align:right">
              <div class="num ${r.cvd_15m_usd >= 0 ? "pos" : "neg"}" style="font-weight:800">${fmtUsd(r.cvd_15m_usd, true)}</div>
              <div class="num" style="font-size:11px;color:var(--muted)">домин. ${r.dominance_15m}%</div>
            </div>
          </div>
        </div>
        <div class="card-meta">
          <span>5м: <b class="num ${r.cvd_5m_usd >= 0 ? "pos" : "neg"}">${fmtUsd(r.cvd_5m_usd, true)}</b> • Сессия: <b class="num">${fmtUsd(r.session_cvd_usd, true)}</b></span>
          <span class="num">$${fmtPrice(r.price)}</span>
        </div>
      </div>`
        )
        .join("")
    : `<div class="empty-card">Накопление дельты сделок...</div>`;

  root.innerHTML = `${kpis}${subbar}<div class="cards-list">${cards}</div>`;
}

async function openCoinModal(symbol) {
  haptic();
  state.openCoin = symbol;
  document.getElementById("modal-symbol").textContent = symbol;
  document.getElementById("modal-body").innerHTML = `<div class="empty-card">Загрузка деталей...</div>`;
  document.getElementById("coin-modal").classList.remove("hidden");
  try { tg?.BackButton?.show(); } catch (_) {}
  try {
    const detail = await fetchJson(`/api/coin/${encodeURIComponent(symbol)}`);
    renderCoinDetail(detail);
  } catch (err) {
    document.getElementById("modal-body").innerHTML = `<div class="empty-card">${escapeHtml(err.message)}</div>`;
  }
}

function closeCoinModal() {
  state.openCoin = null;
  document.getElementById("coin-modal").classList.add("hidden");
  try { tg?.BackButton?.hide(); } catch (_) {}
}

function renderCoinDetail(detail) {
  if (!detail) return;
  const catEl = document.getElementById("modal-cat");
  catEl.textContent = detail.category === "meme" ? "🐸 Мемкоин" : "🪙 Альткоин";
  catEl.className = `tag ${detail.category}`;

  const exBlocks = (detail.exchanges || [])
    .map((ex) => {
      const deltas = (ex.bars || []).map((b) => b.d);
      const vols = (ex.bars || []).map((b) => b.v);
      const ois = (ex.oi_series || []).map((o) => o.oi);
      return `
      <div class="detail-block">
        <div class="card-row">
          <div class="coin-id">
            <span class="sym" style="text-transform:uppercase">${escapeHtml(ex.exchange)}</span>
            <span class="tag ex">$${fmtPrice(ex.price)}</span>
          </div>
          <span style="font-size:11px;color:var(--muted)">${escapeHtml(ex.regime)}</span>
        </div>
        <div class="detail-grid">
          <div class="detail-stat">
            <div class="k">Открытый интерес</div>
            <div class="v num">${fmtUsd(ex.oi_usd)} <span class="${ex.oi_5m_pct >= 0 ? "pos" : "neg"}">(${fmtPct(ex.oi_5m_pct)})</span></div>
          </div>
          <div class="detail-stat">
            <div class="k">Объем 15м / 1м</div>
            <div class="v num">${fmtUsd(ex.vol_15m_usd)} / x${ex.vol_mult}</div>
          </div>
          <div class="detail-stat">
            <div class="k">CVD 15м / Сессия</div>
            <div class="v num ${ex.cvd_15m_usd >= 0 ? "pos" : "neg"}">${fmtUsd(ex.cvd_15m_usd, true)} / ${fmtUsd(ex.session_cvd_usd, true)}</div>
          </div>
          <div class="detail-stat">
            <div class="k">Ликвидации L / S</div>
            <div class="v num"><span class="neg">${fmtUsd(ex.liq_long_usd)}</span> / <span class="pos">${fmtUsd(ex.liq_short_usd)}</span></div>
          </div>
        </div>
        <div class="card-meta" style="margin-top:10px">
          <div><div style="font-size:10px;margin-bottom:3px">Объем (24м)</div>${renderSparkline(vols, "bars", 110, 28)}</div>
          <div><div style="font-size:10px;margin-bottom:3px">Дельта (24м)</div>${renderSparkline(deltas, "signed_bars", 110, 28)}</div>
          <div><div style="font-size:10px;margin-bottom:3px">OI тренд</div>${renderSparkline(ois, "line", 90, 28)}</div>
        </div>
      </div>`;
    })
    .join("");

  const recentEvents = (detail.recent_events || [])
    .map(
      (ev) => `
    <div class="detail-stat" style="margin-bottom:6px">
      <div class="card-row">
        <span class="tag ${ev.is_spike ? "spike" : "ex"}">${metricLabel(ev.metric)}</span>
        <span style="font-size:11px;color:var(--muted)">${fmtAgo(ev.ts_ms)}</span>
      </div>
      <div style="font-size:12px;margin-top:4px">${escapeHtml(ev.summary)}</div>
    </div>`
    )
    .join("");

  document.getElementById("modal-body").innerHTML = `
    ${exBlocks}
    <div class="section-title" style="margin:10px 0 6px">Последние события по монете</div>
    ${recentEvents || `<div class="empty-card">Пока нет записанных алертов по ${escapeHtml(detail.symbol)}.</div>`}
  `;
}

// Event bindings
document.getElementById("metrics-nav").addEventListener("click", (e) => {
  const btn = e.target.closest(".metric-btn");
  if (!btn) return;
  haptic();
  document.querySelectorAll(".metric-btn").forEach((b) => b.classList.remove("active"));
  btn.classList.add("active");
  state.metric = btn.dataset.metric;
  state.subFilter = "all";
  refreshAll();
});

document.getElementById("cat-chips").addEventListener("click", (e) => {
  const chip = e.target.closest(".chip");
  if (!chip) return;
  haptic();
  document.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
  chip.classList.add("active");
  state.category = chip.dataset.cat;
  refreshAll();
});

let searchDebounce = null;
document.getElementById("search-input").addEventListener("input", (e) => {
  clearTimeout(searchDebounce);
  searchDebounce = setTimeout(() => {
    state.query = e.target.value.trim();
    refreshAll();
  }, 180);
});

document.getElementById("metric-view").addEventListener("click", (e) => {
  const sub = e.target.closest(".sub-pill");
  if (sub) {
    haptic();
    state.subFilter = sub.dataset.sub;
    refreshAll();
    return;
  }
  const card = e.target.closest(".data-card[data-coin]");
  if (card) openCoinModal(card.dataset.coin);
});

document.getElementById("refresh-btn").addEventListener("click", () => {
  haptic();
  refreshAll();
});
document.getElementById("fullscreen-btn").addEventListener("click", () => {
  haptic();
  if (tg && tg.isVersionAtLeast?.("8.0") && typeof tg.requestFullscreen === "function") {
    try {
      if (tg.isFullscreen && typeof tg.exitFullscreen === "function") {
        tg.exitFullscreen();
      } else {
        tg.requestFullscreen();
      }
    } catch (_) {
      tg.expand?.();
    }
    return;
  }
  if (!document.fullscreenElement) {
    document.documentElement.requestFullscreen?.().catch(() => {});
  } else {
    document.exitFullscreen?.().catch(() => {});
  }
});
document.getElementById("modal-close").addEventListener("click", closeCoinModal);
document.getElementById("modal-backdrop").addEventListener("click", closeCoinModal);
if (tg?.BackButton) {
  tg.BackButton.onClick(closeCoinModal);
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshAll();
});

refreshAll();
state.timer = setInterval(() => {
  if (!document.hidden) refreshAll();
}, 4000);
