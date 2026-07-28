/* AetherForge Institutional — hardened live client */
const TFS = ["1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"];
const STREAM_MS = 20000;
let data = null;
let selectedKey = null;
let currentTf = "5m";
let currentFilter = "all";
let perfMode = "daily";
let prevRanks = {};
let streamTimer = null;
let view = { start: 0, end: 1 };
let dragging = false, dragX = 0, dragStart = 0;
let lastError = "";

const $ = (id) => document.getElementById(id);
const fmt = (n, d = 2) => {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
  return Number(n).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
};
const fmtC = (n) => {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
  return Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 2 }).format(Number(n));
};
const esc = (s) => String(s ?? "")
  .replace(/&/g, "&amp;")
  .replace(/</g, "&lt;")
  .replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;");

function toast(msg) {
  const el = $("toast");
  if (!el) return;
  lastError = String(msg || "");
  el.textContent = lastError;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 6000);
}

function setBoot(msg, isError) {
  const el = $("bootStatus");
  if (!el) return;
  el.textContent = msg;
  el.className = isError ? "boot error" : "boot";
}

function animateNum(el, value, digits = 2, suffix = "") {
  if (!el) return;
  const target = Number(value);
  if (Number.isNaN(target)) {
    el.textContent = "—";
    return;
  }
  const from = Number(el.dataset.v || 0);
  const t0 = performance.now();
  const dur = 500;
  function step(t) {
    const p = Math.min(1, (t - t0) / dur);
    const e = 1 - Math.pow(1 - p, 3);
    const cur = from + (target - from) * e;
    el.textContent = fmt(cur, digits) + suffix;
    if (p < 1) requestAnimationFrame(step);
    else {
      el.dataset.v = String(target);
      el.textContent = fmt(target, digits) + suffix;
    }
  }
  requestAnimationFrame(step);
}

function badgeDir(dir) {
  if (dir === "BUY") return `<span class="badge badge-mint">BUY</span>`;
  if (dir === "SELL") return `<span class="badge badge-rose">SELL</span>`;
  return `<span class="badge badge-muted">—</span>`;
}
function badgeStatus(st) {
  const map = { ACTIVE: "badge-mint", REJECTED: "badge-rose", SKIPPED: "badge-amber", IDLE: "badge-muted" };
  return `<span class="badge ${map[st] || "badge-muted"}">${esc(st || "—")}</span>`;
}
function badgeBias(b) {
  if (b === "Bullish") return `<span class="badge badge-mint">Bullish</span>`;
  if (b === "Bearish") return `<span class="badge badge-rose">Bearish</span>`;
  return `<span class="badge badge-muted">Neutral</span>`;
}

function safe(fn, label) {
  try { fn(); }
  catch (e) {
    console.error(label, e);
    lastError = `${label}: ${e.message || e}`;
  }
}

async function loadData() {
  const btn = $("refreshBtn");
  if (btn) btn.disabled = true;
  if ($("liveBadge")) {
    $("liveBadge").textContent = "Syncing";
    $("liveBadge").className = "badge badge-muted";
  }
  if ($("streamState")) $("streamState").textContent = "fetch";
  setBoot("Fetching live platform data…");

  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 90000);
    const res = await fetch("/gumloop/data/platform", { cache: "no-store", signal: controller.signal });
    clearTimeout(timer);

    if (!res.ok) {
      const body = await res.text().catch(() => "");
      throw new Error(`HTTP ${res.status}${body ? " · " + body.slice(0, 160) : ""}`);
    }

    let next;
    try {
      next = await res.json();
    } catch (e) {
      throw new Error("Invalid JSON from data script");
    }

    if (!next || next.ok === false) {
      const err = (next && next.errors && next.errors.join("; ")) || "payload failed";
      throw new Error(err);
    }

    const prevSel = selectedKey;
    data = next;
    if (prevSel && next.strategy_detail && next.strategy_detail[prevSel]) selectedKey = prevSel;
    else if (!selectedKey && next.recommendation && next.recommendation.strategy_key) {
      selectedKey = next.recommendation.strategy_key;
    }

    // Always mark live before heavy render so UI never sticks on Syncing
    if ($("liveBadge")) {
      $("liveBadge").textContent = "Live";
      $("liveBadge").className = "badge badge-mint";
    }
    if ($("streamState")) $("streamState").textContent = "live";
    if ($("lastRefresh")) $("lastRefresh").textContent = new Date().toLocaleTimeString();
    if ($("latency")) $("latency").textContent = next.latency_ms != null ? `${next.latency_ms} ms` : "—";
    setBoot(`Live · ${next.cycle?.strategies_evaluated || 0} strategies · ${next.settings?.data_source || "src"} · ${next.latency_ms || "—"} ms`);

    safe(renderAll, "renderAll");
  } catch (e) {
    console.error(e);
    if ($("liveBadge")) {
      $("liveBadge").textContent = "Error";
      $("liveBadge").className = "badge badge-rose";
    }
    if ($("streamState")) $("streamState").textContent = "error";
    setBoot(`Sync failed: ${e.message || e}`, true);
    toast(`Live sync failed: ${e.message || e}`);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderAll() {
  if (!data) return;

  safe(() => {
    if ($("footerStamp")) {
      $("footerStamp").textContent = `gen ${new Date(data.generated_at).toLocaleString()} · ${data.cycle?.id || "—"}`;
    }
  }, "footer");

  safe(() => {
    const mode = data.settings?.mode || "PAPER";
    if ($("modeBadge")) {
      $("modeBadge").textContent = mode;
      $("modeBadge").className = mode === "LIVE" ? "badge badge-rose" : mode === "TESTNET" ? "badge badge-amber" : "badge badge-muted";
    }
  }, "mode");

  safe(() => {
    const m = data.market || {};
    animateNum($("lastPrice"), m.last, 2);
    const chg = m.change_pct;
    const chgEl = $("priceChange");
    if (chgEl) {
      if (chg == null) chgEl.textContent = "—";
      else {
        const up = Number(chg) >= 0;
        chgEl.className = `text-sm mt-1 font-medium ${up ? "up" : "down"}`;
        chgEl.textContent = `${up ? "+" : ""}${fmt(chg, 2)}% (${up ? "+" : ""}${fmt(m.change, 2)})`;
      }
    }
    if ($("dayHigh")) $("dayHigh").textContent = fmt(m.high, 2);
    if ($("dayLow")) $("dayLow").textContent = fmt(m.low, 2);
    if ($("volume")) $("volume").textContent = fmtC(m.volume);
  }, "market");

  safe(() => {
    const s = data.summary || {};
    animateNum($("topScore"), s.top_score, 1);
    if ($("bestStrategy")) {
      $("bestStrategy").textContent = s.best_strategy
        ? `${s.best_strategy}${s.best_direction ? " · " + s.best_direction : ""}`
        : "—";
    }
    animateNum($("signalCount"), s.signal_count, 0);
    animateNum($("activeCount"), s.active_count, 0);
  }, "summary");

  safe(() => {
    const reg = data.regime || {};
    if ($("regimeLabel")) $("regimeLabel").textContent = reg.regime || "—";
    if ($("regimeBias")) $("regimeBias").textContent = `bias ${reg.bias || "—"} · ADX ${fmt(reg.adx, 1)}`;
  }, "regime");

  safe(() => {
    const acc = data.account_real || {};
    const liveTradingEnabled = data.live_trading_enabled === true;
    if ($("accWalletBal")) $("accWalletBal").textContent = `$${fmt(acc.total_wallet_balance, 2)} USDT`;
    if ($("accAvailBal")) $("accAvailBal").textContent = `$${fmt(acc.available_balance, 2)}`;
    if ($("accMarginBal")) $("accMarginBal").textContent = `$${fmt(acc.margin_balance, 2)}`;
    if ($("accUnrealizedPnl")) {
      const pnl = Number(acc.unrealized_pnl || 0);
      $("accUnrealizedPnl").textContent = `${pnl >= 0 ? "+" : ""}$${fmt(pnl, 2)}`;
      $("accUnrealizedPnl").className = `mono font-semibold ${pnl >= 0 ? "text-neon-mint" : "text-neon-rose"}`;
    }
    if ($("accCanTradeBadge")) {
      const can = acc.can_trade;
      if (acc.ok === false) {
        const errMsg = acc.error_detail?.message || "BINANCE DISCONNECTED";
        $("accCanTradeBadge").textContent = `STATUS: ${errMsg.includes("not set") ? "API KEYS MISSING IN RENDER" : "NOT CONNECTED"}`;
        $("accCanTradeBadge").className = `badge badge-rose font-bold`;
      } else {
        $("accCanTradeBadge").textContent = `CAN TRADE: ${can ? "YES" : "NO"}`;
        $("accCanTradeBadge").className = `badge ${can ? "badge-mint" : "badge-rose"}`;
      }
    }
    if ($("liveTradingBadge")) {
      $("liveTradingBadge").textContent = liveTradingEnabled ? "LIVE TRADING ACTIVE" : "LIVE TRADING OFF";
      $("liveTradingBadge").className = `badge ${liveTradingEnabled ? "badge-mint font-bold" : "badge-amber font-bold"}`;
    }
    if ($("liveTradingText")) {
      if (acc.ok === false && acc.error_detail?.message) {
        $("liveTradingText").textContent = `⚠️ Binance API Error: ${acc.error_detail.message}. Please set BINANCE_API_KEY and BINANCE_API_SECRET in Render Dashboard -> Environment.`;
      } else {
        $("liveTradingText").textContent = liveTradingEnabled 
          ? "Live order execution and Fibonacci strategy bot are active."
          : "Click 'ENABLE LIVE TRADING' above to unlock order execution.";
      }
    }
    [$("btnLiveLong"), $("btnLiveShort")].forEach((button) => {
      if (button) button.disabled = !liveTradingEnabled;
    });
  }, "real_account");

  safe(renderTradingControls, "trading_controls");
  safe(renderFibonacciBot, "fibonacci_bot");

  safe(renderRecommendation, "recommendation");
  safe(renderTfBar, "tfBar");
  safe(renderIndicators, "indicators");
  safe(renderHtf, "htf");
  safe(renderRisk, "risk");
  safe(renderLeaderboard, "leaderboard");
  safe(renderDetail, "detail");
  safe(renderActive, "active");
  safe(renderMaster, "master");
  safe(renderAnalytics, "analytics");
  safe(drawMainChart, "chart");
}

function renderRecommendation() {
  const r = data.recommendation || {};
  if ($("recName")) $("recName").textContent = r.name || "—";
  if ($("recWhy")) $("recWhy").textContent = r.why || "—";
  if ($("recProd")) $("recProd").textContent = (r.production && r.production.tier) || "—";
  if ($("recRisk")) $("recRisk").textContent = r.risk_level || "—";
  animateNum($("recScore"), r.score, 1);
  animateNum($("recProb"), r.probability, 1, "%");
  animateNum($("recConf"), r.confidence, 1, "%");
  animateNum($("recMtf"), r.mtf_alignment, 0, "%");
  const conf = Number(r.confidence || 0);
  if ($("recGauge")) $("recGauge").style.width = `${Math.max(0, Math.min(100, conf))}%`;
  if ($("recConfLbl")) $("recConfLbl").textContent = `${fmt(conf, 1)}% · ${r.rating || "—"}`;
}

function renderTfBar() {
  const bar = $("tfBar");
  if (!bar) return;
  bar.innerHTML = TFS.map((tf) =>
    `<button type="button" class="tf-btn ${tf === currentTf ? "active" : ""}" data-tf="${tf}">${tf.toUpperCase()}</button>`
  ).join("");
  bar.querySelectorAll(".tf-btn").forEach((btn) => {
    btn.onclick = () => {
      currentTf = btn.dataset.tf;
      renderTfBar();
      drawMainChart();
    };
  });
}

function renderIndicators() {
  const root = $("indicatorGrid");
  if (!root) return;
  const ind = data.indicators || {};
  const items = [
    ["RSI 14", ind.rsi14, 2], ["MACD Hist", ind.macd_hist, 4], ["ADX", ind.adx14, 2],
    ["ATR", ind.atr14, 2], ["EMA 9", ind.ema9, 2], ["EMA 21", ind.ema21, 2],
    ["EMA 50", ind.ema50, 2], ["Vol Ratio", ind.vol_ratio, 2], ["Stoch %K", ind.stoch_k, 1], ["BB Mid", ind.bb_mid, 2],
  ];
  root.innerHTML = items.map(([k, v, d]) =>
    `<div class="ind-pill"><div class="k">${k}</div><div class="v mono">${v == null ? "—" : fmt(v, d)}</div></div>`
  ).join("");
}

function renderHtf() {
  const root = $("htfGrid");
  if (!root) return;
  const htf = data.htf || {};
  const keys = Object.keys(htf);
  if (!keys.length) {
    root.innerHTML = `<div class="empty">No HTF snapshot</div>`;
    return;
  }
  root.innerHTML = keys.map((tf) => {
    const x = htf[tf] || {};
    const cls = x.bias === "BULLISH" ? "badge-mint" : "badge-rose";
    return `<div class="htf-row">
      <div><div class="font-semibold text-sm">${tf.toUpperCase()}</div>
      <div class="text-[11px] text-slate-500">${esc(x.regime)} · RSI ${fmt(x.rsi, 1)}</div></div>
      <span class="badge ${cls}">${esc(x.bias || "—")}</span>
    </div>`;
  }).join("");
}

function renderRisk() {
  const rm = (data.analytics && data.analytics.risk_meter) || {};
  if ($("riskLabel")) $("riskLabel").textContent = rm.label || "—";
  if ($("riskSub")) $("riskSub").textContent = `vol ${fmt(rm.volatility_ann_proxy, 1)} · avg DD ${fmt(rm.avg_max_dd, 1)}%`;
  animateNum($("riskScore"), rm.score, 0);
  const score = Math.max(0, Math.min(100, Number(rm.score || 0)));
  if ($("riskRing")) {
    $("riskRing").style.borderColor = score > 60 ? "rgba(251,113,133,0.5)" : score > 30 ? "rgba(251,191,36,0.45)" : "rgba(52,211,153,0.45)";
  }
}

function filteredRows(rows) {
  if (currentFilter === "signal") return rows.filter((r) => r.has_signal);
  if (currentFilter === "top3") return rows.filter((r) => r.in_top3);
  if (currentFilter === "active") return rows.filter((r) => r.status === "ACTIVE");
  if (currentFilter === "screenshot") return rows.filter((r) => r.source === "screenshot");
  return rows;
}

function renderLeaderboard() {
  const body = $("leaderboardBody");
  if (!body) return;
  const rows = filteredRows(data.leaderboard || []);
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="12" class="text-center text-slate-500 py-8">No strategies match filter.</td></tr>`;
    return;
  }
  body.innerHTML = rows.map((r) => {
    const prev = prevRanks[r.strategy_key];
    let move = "";
    if (prev != null && prev !== r.rank) move = prev > r.rank ? "rank-up" : "rank-down";
    const ai = r.ai || {};
    const m = r.metrics || {};
    const sel = r.strategy_key === selectedKey ? "selected" : "";
    return `<tr class="${move} ${sel}" data-key="${esc(r.strategy_key)}">
      <td><span class="rank-pill ${r.in_top3 ? "top" : ""}">${r.rank}</span></td>
      <td>
        <div class="font-semibold">${esc(r.name)}${r.source === "screenshot" ? ' <span class="badge badge-violet">YOURS</span>' : ""}</div>
        <div class="text-[11px] text-slate-500">${esc(r.family)} · ${esc((r.production && r.production.tier) || "")} · <span class="mono">${esc(r.strategy_key)}</span></div>
      </td>
      <td>${badgeBias(r.status_bias)}</td>
      <td>
        <div class="mono font-semibold num">${fmt(r.overall_score, 1)}</div>
        <div class="score-bar mt-1"><span style="width:${Math.max(0, Math.min(100, r.overall_score || 0))}%"></span></div>
      </td>
      <td class="mono num">${fmt(ai.success_probability, 1)}%</td>
      <td class="mono num">${fmt(ai.confidence, 0)}%</td>
      <td class="mono num">${fmt(m.win_rate, 1)}%</td>
      <td class="mono num">${fmt(m.profit_factor, 2)}</td>
      <td class="mono num">${fmt(m.sharpe, 2)}</td>
      <td class="mono num">${fmt(m.max_dd, 1)}%</td>
      <td class="mono num ${(m.net_profit_pct || 0) >= 0 ? "up" : "down"}">${fmt(m.net_profit_pct, 2)}%</td>
      <td>${badgeStatus(r.status)}</td>
    </tr>`;
  }).join("");

  const next = {};
  (data.leaderboard || []).forEach((r) => { next[r.strategy_key] = r.rank; });
  prevRanks = next;

  body.querySelectorAll("tr[data-key]").forEach((tr) => {
    tr.onclick = () => {
      selectedKey = tr.dataset.key;
      renderLeaderboard();
      renderDetail();
      drawMainChart();
    };
  });
}

function renderDetail() {
  const title = $("detailTitle");
  const body = $("detailBody");
  if ($("selectedStratLbl")) {
    $("selectedStratLbl").textContent = selectedKey ? `Focused: ${selectedKey}` : "No strategy selected";
  }
  if (!title || !body) return;

  if (!selectedKey || !data.strategy_detail || !data.strategy_detail[selectedKey]) {
    title.textContent = "Select a strategy from the board";
    body.innerHTML = `<div class="empty">Click any leaderboard row to load entries, SL/TP, AI explanation, and equity.</div>`;
    return;
  }

  const row = (data.leaderboard || []).find((r) => r.strategy_key === selectedKey) || {};
  const d = data.strategy_detail[selectedKey] || {};
  const ai = d.ai || {};
  const m = d.metrics || {};
  title.textContent = `${row.name || selectedKey} · rank #${row.rank || "—"}`;

  const fi = (ai.feature_importance || []).map((f) => `
    <div class="fi-row"><div class="name">${esc(f.feature)}</div>
    <div class="fi-track"><span style="width:${Math.round((f.weight || 0) * 100)}%"></span></div>
    <div class="mono text-[10px] text-slate-500 w-8 text-right">${Math.round((f.weight || 0) * 100)}%</div></div>
  `).join("");

  const trades = (d.trades || []).slice().reverse().slice(0, 8).map((t) => `
    <div class="htf-row">
      <div>
        <div class="text-xs font-semibold">${esc(t.direction)} @ ${fmt(t.entry, 2)}</div>
        <div class="text-[10px] text-slate-500">SL ${fmt(t.sl, 2)} · TP ${fmt(t.tp, 2)} · ${new Date(t.t).toLocaleString()}</div>
      </div>
      <div class="mono text-xs ${t.won ? "up" : "down"}">${t.ret_bps > 0 ? "+" : ""}${fmt(t.ret_bps, 1)} bps</div>
    </div>
  `).join("");

  body.innerHTML = `
    <div class="flex flex-wrap gap-2">${badgeDir(row.direction)} ${badgeStatus(row.status)} ${badgeBias(row.status_bias)}
      <span class="badge badge-cyan">${esc((d.production && d.production.tier) || "")}</span>
      <span class="badge badge-muted">HTF ${fmt(d.mtf_alignment, 0)}%</span>
    </div>
    <p class="text-xs leading-relaxed text-slate-300">${esc(ai.explanation || "")}</p>
    <div class="grid grid-cols-2 gap-2">
      <div class="metric-box"><div class="k">Win rate</div><div class="v mono">${fmt(m.win_rate, 1)}%</div></div>
      <div class="metric-box"><div class="k">Profit factor</div><div class="v mono">${fmt(m.profit_factor, 2)}</div></div>
      <div class="metric-box"><div class="k">Sharpe / Sortino</div><div class="v mono">${fmt(m.sharpe, 2)} / ${fmt(m.sortino, 2)}</div></div>
      <div class="metric-box"><div class="k">Max DD / Net</div><div class="v mono">${fmt(m.max_dd, 1)}% / ${fmt(m.net_profit_pct, 2)}%</div></div>
      <div class="metric-box"><div class="k">Walk-forward</div><div class="v mono">${fmt(m.walk_forward, 0)}%</div></div>
      <div class="metric-box"><div class="k">Monte Carlo</div><div class="v mono">${fmt(m.monte_carlo, 0)}%</div></div>
    </div>
    <div><div class="label">Feature importance</div>${fi || "—"}</div>
    <div><div class="label">Recent simulated trades</div><div class="space-y-2 mt-1">${trades || '<div class="empty">No trades in window</div>'}</div></div>
    <canvas id="stratEq" height="90"></canvas>
  `;
  drawSpark($("stratEq"), d.equity || [], "#22d3ee");
}

function renderActive() {
  const root = $("activeList");
  if (!root) return;
  const list = data.active || [];
  if (!list.length) {
    root.innerHTML = `<div class="empty">No strategies cleared the gate on this bar.</div>`;
    return;
  }
  root.innerHTML = list.map((a) => `
    <div class="htf-row">
      <div>
        <div class="font-semibold text-sm">${esc(a.name)}</div>
        <div class="text-[11px] text-slate-500">${esc(a.order_type)} · score ${fmt(a.overall_score, 1)}</div>
      </div>
      ${badgeDir(a.direction)}
    </div>
  `).join("");
}

function renderMaster() {
  const s = data.settings || {};
  const ex = data.execution || {};
  const acct = ex.account || {};
  if ($("masterDetails")) {
    $("masterDetails").innerHTML = `
      <div><dt>Mode</dt><dd>${esc(s.mode)}</dd></div>
      <div><dt>Env</dt><dd>${esc(s.binance_env)}</dd></div>
      <div><dt>Keys ready</dt><dd>${s.keys_ready ? "yes" : "no"}</dd></div>
      <div><dt>Can place</dt><dd>${s.can_place_orders ? "yes" : "no"}</dd></div>
      <div><dt>Size / lev</dt><dd>${fmt(s.position_size_usdt, 0)} / ${s.leverage || "—"}x</dd></div>
      <div><dt>Reasons</dt><dd class="text-[11px] font-normal text-slate-400">${esc((s.mode_reasons || []).join(" · ") || "—")}</dd></div>
    `;
  }
  if ($("execDetails")) {
    $("execDetails").innerHTML = `
      <div><dt>Account</dt><dd>${acct.authenticated ? "authenticated" : "not auth"}</dd></div>
      <div><dt>Wallet</dt><dd class="mono">${acct.total_wallet_balance != null ? fmt(acct.total_wallet_balance, 2) : "—"}</dd></div>
      <div><dt>Algo order</dt><dd class="mono text-[11px]">${esc(ex.algo_order_endpoint || "—")}</dd></div>
      <div><dt>Cancel algo</dt><dd class="mono text-[11px]">${esc(ex.cancel_algo_endpoint || "—")}</dd></div>
      <div><dt>Fingerprint</dt><dd class="mono text-[11px]">${esc(acct.api_key_fingerprint || "—")}</dd></div>
    `;
  }
}

function renderAnalytics() {
  const a = data.analytics || {};
  drawSpark($("eqChart"), a.equity_curve || [], "#34d399", true);
  drawSpark($("ddChart"), a.drawdown_curve || [], "#fb7185", true);
  drawBars($("distChart"), (a.trade_distribution && a.trade_distribution.counts) || [], "#a78bfa");
  drawBars($("perfChart"), a[perfMode] || [], "#22d3ee");

  const heat = a.win_loss_heatmap || [];
  const hm = $("heatmap");
  if (hm) {
    const cells = [];
    for (let r = 0; r < 6; r++) {
      for (let c = 0; c < 7; c++) {
        const v = (heat[r] && heat[r][c]) || 0;
        const intensity = Math.min(1, Math.abs(v) / 5);
        const bg = v > 0
          ? `rgba(52,211,153,${0.15 + intensity * 0.55})`
          : v < 0
            ? `rgba(251,113,133,${0.15 + intensity * 0.55})`
            : "rgba(148,163,184,0.08)";
        cells.push(`<div class="heat-cell" style="background:${bg}">${v || ""}</div>`);
      }
    }
    hm.innerHTML = cells.join("");
  }

  const tl = a.regime_timeline || [];
  if ($("regimeTimeline")) {
    $("regimeTimeline").innerHTML = tl.map((x) =>
      `<span class="reg-${esc(x.regime)}" title="${esc(x.regime)} ${esc(x.bias)}"></span>`
    ).join("");
  }

  const p = a.portfolio || {};
  if ($("portfolioStats")) {
    $("portfolioStats").innerHTML = `
      <div class="metric-box"><div class="k">Tracked</div><div class="v mono">${p.strategies_tracked ?? "—"}</div></div>
      <div class="metric-box"><div class="k">Prod ready</div><div class="v mono">${p.production_ready ?? "—"}</div></div>
      <div class="metric-box"><div class="k">Avg Sharpe</div><div class="v mono">${fmt(p.avg_sharpe, 2)}</div></div>
      <div class="metric-box"><div class="k">Avg PF</div><div class="v mono">${fmt(p.avg_pf, 2)}</div></div>
    `;
  }

  const corr = a.correlation || { keys: [], matrix: [] };
  const n = (corr.keys || []).length;
  const root = $("corrMatrix");
  if (!root) return;
  if (!n) { root.innerHTML = ""; return; }
  let html = `<div class="corr" style="grid-template-columns: 72px repeat(${n}, minmax(42px,1fr))">`;
  html += `<div></div>` + corr.keys.map((k) => `<div class="corr-cell text-slate-500">${esc(String(k).slice(0, 8))}</div>`).join("");
  for (let i = 0; i < n; i++) {
    html += `<div class="corr-cell text-slate-500 text-left">${esc(String(corr.keys[i]).slice(0, 10))}</div>`;
    for (let j = 0; j < n; j++) {
      const v = (corr.matrix[i] && corr.matrix[i][j]) || 0;
      const bg = v >= 0
        ? `rgba(52,211,153,${Math.min(0.75, Math.abs(v) * 0.7)})`
        : `rgba(251,113,133,${Math.min(0.75, Math.abs(v) * 0.7)})`;
      html += `<div class="corr-cell" style="background:${bg}">${fmt(v, 2)}</div>`;
    }
  }
  html += `</div>`;
  root.innerHTML = html;
}

function drawSpark(canvas, values, color, fill = false) {
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 300;
  const h = canvas.height || 140;
  canvas.width = Math.floor(w * dpr);
  canvas.height = Math.floor(h * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  if (!values || !values.length) return;
  const nums = values.map(Number).filter((v) => !Number.isNaN(v));
  if (!nums.length) return;
  const min = Math.min(...nums);
  const max = Math.max(...nums);
  const span = max - min || 1;
  const pad = 8;
  ctx.beginPath();
  nums.forEach((v, i) => {
    const x = pad + (i / Math.max(nums.length - 1, 1)) * (w - pad * 2);
    const y = pad + (1 - (v - min) / span) * (h - pad * 2);
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.stroke();
  if (fill) {
    ctx.lineTo(pad + (w - pad * 2), h - pad);
    ctx.lineTo(pad, h - pad);
    ctx.closePath();
    ctx.fillStyle = color + "22";
    ctx.fill();
  }
}

function drawBars(canvas, values, color) {
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 300;
  const h = canvas.height || 140;
  canvas.width = Math.floor(w * dpr);
  canvas.height = Math.floor(h * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  if (!values || !values.length) return;
  const nums = values.map(Number).map((v) => (Number.isNaN(v) ? 0 : v));
  const max = Math.max(...nums.map((v) => Math.abs(v)), 1);
  const bw = (w - 20) / nums.length;
  nums.forEach((v, i) => {
    const bh = (Math.abs(v) / max) * (h - 20);
    const x = 10 + i * bw;
    const y = v >= 0 ? h / 2 - bh : h / 2;
    ctx.fillStyle = v >= 0 ? color : "#fb7185";
    ctx.globalAlpha = 0.8;
    ctx.fillRect(x + 1, y, Math.max(1, bw - 2), Math.max(1, bh));
  });
  ctx.globalAlpha = 1;
  ctx.strokeStyle = "rgba(148,163,184,0.25)";
  ctx.beginPath();
  ctx.moveTo(0, h / 2);
  ctx.lineTo(w, h / 2);
  ctx.stroke();
}

function visibleSlice(candles) {
  const n = candles.length;
  if (!n) return { candles: [], from: 0, to: 0 };
  const from = Math.max(0, Math.floor(view.start * n));
  const to = Math.min(n, Math.ceil(view.end * n));
  const a = Math.min(from, Math.max(0, to - 1));
  const b = Math.max(to, a + 2);
  return { candles: candles.slice(a, b), from: a, to: b };
}

function drawMainChart() {
  const canvas = $("mainChart");
  if (!canvas || !data) return;
  const pack = (data.charts && data.charts[currentTf]) || {};
  const candlesAll = pack.candles || [];
  const slice = visibleSlice(candlesAll);
  const candles = slice.candles;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const dpr = window.devicePixelRatio || 1;
  const cssW = canvas.clientWidth || 700;
  const cssH = canvas.clientHeight || 360;
  canvas.width = Math.floor(cssW * dpr);
  canvas.height = Math.floor(cssH * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);

  if (candles.length < 2) {
    ctx.fillStyle = "#64748b";
    ctx.font = "12px Inter, sans-serif";
    ctx.fillText("No candle data for " + currentTf, 16, 24);
    if ($("chartHud")) $("chartHud").textContent = `${currentTf.toUpperCase()} · no data`;
    return;
  }

  const pad = { t: 18, r: 56, b: 28, l: 10 };
  const w = cssW - pad.l - pad.r;
  const h = cssH - pad.t - pad.b;
  let min = Math.min(...candles.map((c) => c.l));
  let max = Math.max(...candles.map((c) => c.h));
  const span = max - min || 1;
  min -= span * 0.03;
  max += span * 0.03;
  const xAt = (i) => pad.l + (i / Math.max(candles.length - 1, 1)) * w;
  const yAt = (p) => pad.t + (1 - (p - min) / (max - min)) * h;

  ctx.strokeStyle = "rgba(255,255,255,0.04)";
  ctx.lineWidth = 1;
  for (let g = 0; g < 5; g++) {
    const y = pad.t + (h * g) / 4;
    ctx.beginPath();
    ctx.moveTo(pad.l, y);
    ctx.lineTo(pad.l + w, y);
    ctx.stroke();
    const val = max - ((max - min) * g) / 4;
    ctx.fillStyle = "#64748b";
    ctx.font = "10px JetBrains Mono, monospace";
    ctx.textAlign = "left";
    ctx.fillText(fmt(val, 0), pad.l + w + 6, y + 3);
  }

  const ov = data.overlays || {};
  if (["5m", "15m", "3m", "1m", "30m"].includes(currentTf)) {
    (ov.fvg || []).forEach((z) => {
      const y1 = yAt(z.top), y2 = yAt(z.bot);
      ctx.fillStyle = z.side === "bull" ? "rgba(34,211,238,0.08)" : "rgba(251,113,133,0.08)";
      ctx.fillRect(pad.l, Math.min(y1, y2), w, Math.abs(y2 - y1) || 1);
    });
    (ov.order_blocks || []).forEach((z) => {
      const y1 = yAt(z.top), y2 = yAt(z.bot);
      ctx.fillStyle = "rgba(167,139,250,0.12)";
      ctx.fillRect(pad.l + w * 0.55, Math.min(y1, y2), w * 0.45, Math.abs(y2 - y1) || 1);
    });
    (ov.sr || []).forEach((lv) => {
      const y = yAt(lv.price);
      ctx.strokeStyle = lv.side === "res" ? "rgba(251,191,36,0.45)" : "rgba(52,211,153,0.4)";
      ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + w, y); ctx.stroke();
      ctx.setLineDash([]);
    });
    (ov.liquidity || []).forEach((lv) => {
      const y = yAt(lv.price);
      ctx.strokeStyle = "rgba(244,114,182,0.55)";
      ctx.setLineDash([2, 3]);
      ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + w, y); ctx.stroke();
      ctx.setLineDash([]);
    });
  }

  const cw = Math.max(2, (w / candles.length) * 0.7);
  candles.forEach((c, i) => {
    const x = xAt(i);
    const up = c.c >= c.o;
    ctx.strokeStyle = up ? "#34d399" : "#fb7185";
    ctx.fillStyle = up ? "rgba(52,211,153,0.85)" : "rgba(251,113,133,0.85)";
    ctx.beginPath();
    ctx.moveTo(x, yAt(c.h));
    ctx.lineTo(x, yAt(c.l));
    ctx.stroke();
    const y1 = yAt(Math.max(c.o, c.c));
    const y2 = yAt(Math.min(c.o, c.c));
    ctx.fillRect(x - cw / 2, y1, cw, Math.max(1, y2 - y1));
  });

  if (selectedKey && data.strategy_detail && data.strategy_detail[selectedKey] && currentTf === "5m") {
    const trades = data.strategy_detail[selectedKey].trades || [];
    trades.forEach((tr) => {
      let idx = 0, bd = Infinity;
      candles.forEach((c, i2) => {
        const d = Math.abs(c.t - tr.t);
        if (d < bd) { bd = d; idx = i2; }
      });
      const x = xAt(idx);
      const y = yAt(tr.entry);
      ctx.fillStyle = tr.direction === "BUY" ? "#34d399" : "#fb7185";
      ctx.beginPath();
      if (tr.direction === "BUY") {
        ctx.moveTo(x, y + 7); ctx.lineTo(x - 5, y - 2); ctx.lineTo(x + 5, y - 2);
      } else {
        ctx.moveTo(x, y - 7); ctx.lineTo(x - 5, y + 2); ctx.lineTo(x + 5, y + 2);
      }
      ctx.closePath();
      ctx.fill();
    });
  }

  const last = candles[candles.length - 1];
  const ly = yAt(last.c);
  ctx.strokeStyle = "rgba(34,211,238,0.5)";
  ctx.setLineDash([3, 3]);
  ctx.beginPath(); ctx.moveTo(pad.l, ly); ctx.lineTo(pad.l + w, ly); ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = "#22d3ee";
  ctx.font = "10px JetBrains Mono, monospace";
  ctx.textAlign = "left";
  ctx.fillText(fmt(last.c, 2), pad.l + w + 6, ly + 3);

  ctx.fillStyle = "#64748b";
  ctx.font = "10px JetBrains Mono, monospace";
  ctx.textAlign = "center";
  [0, Math.floor(candles.length / 2), candles.length - 1].forEach((i) => {
    const t = new Date(candles[i].t);
    const label = (currentTf.endsWith("d") || currentTf === "1w")
      ? t.toLocaleDateString(undefined, { month: "short", day: "numeric" })
      : t.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
    ctx.fillText(label, xAt(i), cssH - 8);
  });

  if ($("chartHud")) {
    $("chartHud").textContent = `${currentTf.toUpperCase()} · ${candles.length}/${candlesAll.length} bars · zoom ${Math.round((view.end - view.start) * 100)}%`;
  }
}

function setupChartInteractions() {
  const canvas = $("mainChart");
  if (!canvas) return;
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    const rect = canvas.getBoundingClientRect();
    const px = (e.clientX - rect.left) / Math.max(rect.width, 1);
    const anchor = view.start + px * (view.end - view.start);
    const factor = e.deltaY > 0 ? 1.12 : 0.88;
    const span = Math.max(0.08, Math.min(1, (view.end - view.start) * factor));
    view.start = Math.max(0, Math.min(1 - span, anchor - span * px));
    view.end = view.start + span;
    drawMainChart();
  }, { passive: false });

  canvas.addEventListener("mousedown", (e) => {
    dragging = true;
    dragX = e.clientX;
    dragStart = view.start;
  });
  window.addEventListener("mouseup", () => { dragging = false; });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const rect = canvas.getBoundingClientRect();
    const dx = (e.clientX - dragX) / Math.max(rect.width, 1);
    const span = view.end - view.start;
    let ns = dragStart - dx * span;
    ns = Math.max(0, Math.min(1 - span, ns));
    view.start = ns;
    view.end = ns + span;
    drawMainChart();
  });
}

function setupFilters() {
  document.querySelectorAll(".filter-btn[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".filter-btn[data-filter]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentFilter = btn.dataset.filter;
      if (data) renderLeaderboard();
    });
  });
  document.querySelectorAll(".filter-btn[data-perf]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".filter-btn[data-perf]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      perfMode = btn.dataset.perf;
      if (data) drawBars($("perfChart"), (data.analytics && data.analytics[perfMode]) || [], "#22d3ee");
    });
  });
}

function startStream() {
  if (streamTimer) clearInterval(streamTimer);
  const ms = (data && data.stream && data.stream.interval_ms) || STREAM_MS;
  streamTimer = setInterval(loadData, ms);
}

async function placeLiveOrder(side) {
  const qtyInput = $("liveOrderQty");
  const qty = parseFloat(qtyInput ? qtyInput.value : 0.001) || 0.001;
  const fb = $("liveOrderFeedback");

  if (fb) {
    fb.className = "mt-3 p-3 rounded-lg text-xs font-mono bg-amber-500/20 text-amber-300 border border-amber-500/40 block";
    fb.textContent = `Sending ${side} order for ${qty} BTC to Binance Futures API...`;
  }

  try {
    const res = await fetch("/api/order/place", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: "BTCUSDT", side: side, quantity: qty, type: "MARKET" })
    });
    const result = await res.json();
    if (fb) {
      if (result.error || result.code) {
        fb.className = "mt-3 p-3 rounded-lg text-xs font-mono bg-rose-500/20 text-rose-300 border border-rose-500/40 block";
        fb.textContent = `Order Rejected: ${result.message || result.msg || JSON.stringify(result)}`;
      } else {
        fb.className = "mt-3 p-3 rounded-lg text-xs font-mono bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 block";
        fb.textContent = `Order Executed! OrderID: ${result.orderId} | Symbol: ${result.symbol} | Status: ${result.status} | Qty: ${result.origQty || qty} BTC`;
        setTimeout(loadData, 1500);
      }
    }
  } catch (e) {
    if (fb) {
      fb.className = "mt-3 p-3 rounded-lg text-xs font-mono bg-rose-500/20 text-rose-300 border border-rose-500/40 block";
      fb.textContent = `Request Error: ${e.message || e}`;
    }
  }
}

function initLiveOrderHandlers() {
  if ($("btnLiveLong")) $("btnLiveLong").addEventListener("click", () => placeLiveOrder("BUY"));
  if ($("btnLiveShort")) $("btnLiveShort").addEventListener("click", () => placeLiveOrder("SELL"));
}

function renderFibonacciBot() {
  const bot = data?.fibonacci_bot || {};
  const running = bot.running === true;
  const enabled = bot.live_enabled === true;
  if ($("fibBotStatus")) {
    $("fibBotStatus").textContent = bot.status || "STOPPED";
    $("fibBotStatus").className = `badge ${running ? "badge-mint" : "badge-muted"}`;
  }
  if ($("fibBotAction")) $("fibBotAction").textContent = bot.error || bot.last_action || "Waiting for status…";
  if ($("btnFibonacciStart")) $("btnFibonacciStart").disabled = running;
  if ($("btnFibonacciStop")) $("btnFibonacciStop").disabled = !running;
}

function renderTradingControls() {
  const controls = data?.trading_controls || {};
  const liveOn = controls.live_trading_enabled === true;
  const strategiesOn = controls.all_strategies_enabled === true;
  if ($("liveTradingState")) {
    $("liveTradingState").textContent = `LIVE TRADING ${liveOn ? "ON" : "OFF"}`;
    $("liveTradingState").className = `badge ${liveOn ? "badge-rose" : "badge-muted"}`;
  }
  if ($("allStrategiesState")) {
    $("allStrategiesState").textContent = `ALL STRATEGIES ${strategiesOn ? "ON" : "OFF"}`;
    $("allStrategiesState").className = `badge ${strategiesOn ? "badge-mint" : "badge-muted"}`;
  }
  if ($("btnToggleLiveTrading")) $("btnToggleLiveTrading").textContent = liveOn ? "DISABLE LIVE TRADING" : "ENABLE LIVE TRADING";
  if ($("btnToggleAllStrategies")) $("btnToggleAllStrategies").textContent = strategiesOn ? "DISABLE ALL STRATEGIES" : "ENABLE ALL STRATEGIES";
}

async function toggleTradingControl(kind) {
  const controls = data?.trading_controls || {};
  const enabled = kind === "live" ? controls.live_trading_enabled !== true : controls.all_strategies_enabled !== true;
  const button = kind === "live" ? $("btnToggleLiveTrading") : $("btnToggleAllStrategies");
  if (button) button.disabled = true;
  try {
    const res = await fetch(`/api/trading/${kind === "live" ? "live" : "strategies"}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
    const result = await res.json();
    if (!res.ok || !result.ok) throw new Error(result.message || "Control update failed");
    toast(result.message);
    await loadData();
  } catch (e) {
    toast(`Control update failed: ${e.message || e}`);
    await loadData();
  }
}

async function controlFibonacciBot(action) {
  const button = action === "start" ? $("btnFibonacciStart") : $("btnFibonacciStop");
  if (button) button.disabled = true;
  try {
    const res = await fetch(`/api/bot/fibonacci/${action}`, { method: "POST" });
    const result = await res.json();
    if (!res.ok || !result.ok) throw new Error(result.message || "Bot request failed");
    toast(result.message);
    await loadData();
  } catch (e) {
    toast(`Bot ${action} failed: ${e.message || e}`);
    await loadData();
  }
}

function initFibonacciBotHandlers() {
  if ($("btnFibonacciStart")) $("btnFibonacciStart").addEventListener("click", () => controlFibonacciBot("start"));
  if ($("btnFibonacciStop")) $("btnFibonacciStop").addEventListener("click", () => controlFibonacciBot("stop"));
}

function initTradingControlHandlers() {
  if ($("btnToggleLiveTrading")) $("btnToggleLiveTrading").addEventListener("click", () => toggleTradingControl("live"));
  if ($("btnToggleAllStrategies")) $("btnToggleAllStrategies").addEventListener("click", () => toggleTradingControl("strategies"));
}

function boot() {
  setBoot("Connecting to Binance Futures API…");
  if ($("refreshBtn")) $("refreshBtn").addEventListener("click", loadData);
  window.addEventListener("resize", () => {
    if (!data) return;
    safe(drawMainChart, "resize-chart");
    safe(renderAnalytics, "resize-analytics");
    if (selectedKey) safe(renderDetail, "resize-detail");
  });
  setupFilters();
  setupChartInteractions();
  initLiveOrderHandlers();
  initFibonacciBotHandlers();
  initTradingControlHandlers();
  loadData().finally(startStream);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}
