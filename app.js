const TFS=["15m"];
let data=null, tickers=null, aether=null, currentTf="15m", selectedKey=null, _refreshing=false, _refreshSeq=0, strategyStates={};
const $=id=>document.getElementById(id);
const fmt=(n,d=2)=> n==null||n===""||isNaN(Number(n))?"—":Number(n).toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d});
const esc=s=>String(s??"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
function toast(m,ok=false){const e=$("toast"); if(!e)return; e.textContent=m; e.style.background=ok?"rgba(16,185,129,0.92)":"rgba(127,29,29,0.92)"; e.classList.remove("hidden"); setTimeout(()=>e.classList.add("hidden"),4000);}
function setBoot(m,err){const e=$("bootStatus"); if(e){e.textContent=m; e.className=err?"boot error":"boot";}}
async function fetchJSON(url, opts={}){
  const c=new AbortController(); const t=setTimeout(()=>c.abort(),30000);
  try{
    const r=await fetch(url,{cache:"no-store",signal:c.signal,...opts});
    clearTimeout(t);
    const ct=r.headers.get("content-type")||"";
    const j=ct.includes("application/json")?await r.json():JSON.parse(await r.text());
    if(!r.ok) throw new Error(j.message||j.error||`HTTP ${r.status}`);
    return j;
  }catch(e){clearTimeout(t); throw e;}
}
async function loadData(){
  if(_refreshing) return;
  _refreshing=true; const seq=++_refreshSeq;
  const btn=$("refreshBtn"); if(btn){btn.disabled=true; btn.textContent="Syncing…";}
  setBoot("Syncing XRPUSDT and startup health…");
  const t0=performance.now();
  try{
    const [platRes, marketRes, stratRes] = await Promise.allSettled([
      fetchJSON("/gumloop/data/platform"),
      fetchJSON("/api/aetherforge/market"),
      fetchJSON("/api/strategy/status")
    ]);
    if(platRes.status==="fulfilled") data=platRes.value;
    else throw new Error("platform: "+(platRes.reason?.message||platRes.reason));
    if(marketRes.status==="fulfilled"){
      const m=marketRes.value; tickers=m.tickers||{};
      const staleCnt=Object.values(tickers).filter(v=>v.price==null||v.stale).length;
      const okCnt=1-staleCnt;
      try{ aether=await fetchJSON("/api/aetherforge/health"); }catch{}
      if(stratRes.status==="fulfilled") {
        const strategy=stratRes.value.strategy||{};
        strategyStates={XRPUSDT:strategy};
      }
      if(data && data.settings){
        const mode=data.settings.mode||"PAPER";
        if($("modeBadge")){$("modeBadge").textContent=mode; $("modeBadge").className=mode==="LIVE"?"badge badge-rose":mode==="TESTNET"?"badge badge-amber":"badge badge-muted";}
        if($("sbMode"))$("sbMode").textContent="MODE: "+mode;
      }
      if(aether){
        if($("sbData")){$("sbData").textContent="DATA: "+(aether.market?.healthy?"HEALTHY":"STALE"); $("sbData").className=aether.market?.healthy?"badge badge-mint":"badge badge-amber";}
        if($("sbRecon")){$("sbRecon").textContent="RECON: "+(aether.recon?.healthy?"HEALTHY":"WARNING"); $("sbRecon").className=aether.recon?.healthy?"badge badge-mint":"badge badge-rose";}
        if($("sbEx"))$("sbEx").textContent="EXCHANGE: "+(data.account_real?.ok?"CONNECTED":"DISCONNECTED");
        if($("sbRisk")){$("sbRisk").textContent="RISK: "+(aether.runtime?.new_entries_halted?"BLOCKED":"ARMED"); $("sbRisk").className=aether.runtime?.new_entries_halted?"badge badge-amber":"badge badge-mint";}
      }
      const ms=Math.round(performance.now()-t0);
      if($("latency"))$("latency").textContent=ms+" ms";
      if($("lastRefresh"))$("lastRefresh").textContent=new Date().toLocaleTimeString()+` · ${okCnt}/1 market`;
      if($("liveBadge")){$("liveBadge").textContent=data.account_real?.ok?"Live":"Error"; $("liveBadge").className=data.account_real?.ok?"badge badge-mint":"badge badge-rose";}
      if(staleCnt>0) toast("XRPUSDT market data is stale — retrying next sync", false);
      else if(seq===_refreshSeq) toast("XRPUSDT refreshed", true);
      setBoot(`${data.startup?.status||"READ_ONLY"} · XRPUSDT · ${data.cycle?.id||""} · ${ms}ms`);
    } else {
      try{ aether=await fetchJSON("/api/aetherforge/health"); }catch{}
      if(data){ if($("lastRefresh"))$("lastRefresh").textContent=new Date().toLocaleTimeString()+" · tickers failed"; setBoot("Tickers failed: "+(marketRes.reason?.message||"unknown"),true); }
    }
    renderAll();
    await Promise.allSettled([renderOrders(), renderHistory(), renderAI(), renderRisk(), renderHealthSync()]);
  }catch(e){ console.error(e); setBoot("Sync failed: "+(e.message||e),true); toast("Sync failed: "+(e.message||e).slice(0,120)); }finally{ _refreshing=false; if(btn){btn.disabled=false; btn.textContent="Sync";} }
}
function renderAll(){
  if(!data)return;
  try{ renderSafety(); renderAccount(); renderCoinCards(); renderMarkets(); renderStrategies(); renderLiveConsole(); renderChart(); }catch(e){console.error("renderAll",e);}
}
function renderSafety(){}
function renderAccount(){
  const acc=data.account_real||{};
  if($("accWalletBal"))$("accWalletBal").textContent="$"+fmt(acc.total_wallet_balance,2)+" USDT";
  if($("accAvailBal"))$("accAvailBal").textContent="$"+fmt(acc.available_balance,2);
  if($("accMarginBal"))$("accMarginBal").textContent="$"+fmt(acc.margin_balance,2);
  if($("accUnrealizedPnl")){ const pnl=Number(acc.unrealized_pnl||0); $("accUnrealizedPnl").textContent=(pnl>=0?"+":"")+"$"+fmt(pnl,2); $("accUnrealizedPnl").className="mono font-semibold "+(pnl>=0?"text-neon-mint":"text-neon-rose");}
  if($("accOpenPositions"))$("accOpenPositions").textContent=String((acc.positions||[]).length);
  if($("accPositionSummary")){ const pos=acc.positions||[]; $("accPositionSummary").textContent=pos.length?pos.map(p=>`${p.symbol} ${Number(p.positionAmt)>0?"LONG":"SHORT"} ${fmt(Math.abs(Number(p.positionAmt)),3)}`).join("; "):"No open positions — flat.";}
  if($("accCanTradeBadge")){$("accCanTradeBadge").textContent="CAN TRADE: "+(acc.can_trade?"YES":"NO"); $("accCanTradeBadge").className="badge "+(acc.can_trade?"badge-mint":"badge-rose");}
  if($("liveTradingText"))$("liveTradingText").textContent=data.live_trading_enabled?"Live order execution ACTIVE — real Binance orders will be placed.":"Live off — PAPER simulation only. Enable in controls to place real orders.";
  if($("eqVal"))$("eqVal").textContent="$"+fmt(acc.total_wallet_balance,2);
  if($("todayPnl")){ const th=data.trade_history||{}; const v=Number(th.today_closed_result_usdt||0); $("todayPnl").textContent="Today: "+(v>=0?"+":"")+"$"+fmt(v,2)+" · "+(th.today_closed_trades?.length||0)+" closed"; $("todayPnl").className="text-xs mono "+(v>=0?"up":"down");}
  if($("riskVal")){ const c=data.trading_controls||{}; $("riskVal").textContent="Risk 1% · Mode "+(c.mode||"PAPER")+" · XRPUSDT";}
  if($("exposureVal"))$("exposureVal").textContent="XRPUSDT · "+(data.live_trading_enabled?"LIVE":"READ-ONLY")+" · balance $"+fmt(acc.total_wallet_balance,2);
  if($("btnToggleLiveTrading")){
    $("btnToggleLiveTrading").textContent="DISABLE LIVE";
    $("btnToggleLiveTrading").disabled=!data.live_trading_enabled;
  }
}
function renderCoinCards(){
  const root=$("coinCards"); if(!root)return;
  const symbols=["XRPUSDT"];
  const engines=(aether&&aether.runtime&&aether.runtime.symbols)||[];
  const engMap=Object.fromEntries(engines.map(e=>[e.symbol,e]));
  if(root.children.length===0){
    root.innerHTML=symbols.map(sym=>`<article id="card-${sym}" class="glass p-4" data-sym="${sym}"></article>`).join("");
  }
  symbols.forEach(sym=>{
    const card=$("card-"+sym); if(!card)return;
    const t=tickers&&tickers[sym]||{}; const e=engMap[sym]||{};
    const st=data.strategy||strategyStates[sym]||{};
    const strat=st.strategy_id||e.strategy_id||"HTF_SWEEP_CISD_SAFE";
    const isRunning=st.running===true;
    const sig=e.last_signal? `${esc(e.last_signal.side)} @ ${new Date(e.last_signal.candle_timestamp).toLocaleString()}`:"No signal";
    const price=t.price!=null? "$"+fmt(t.price,4):"<span class='text-amber-400'>loading…</span>";
    const chg=t.change_pct!=null? (Number(t.change_pct)>=0?"+":"")+fmt(t.change_pct,2)+"%":"—";
    const stale=t.stale||t.price==null;
    const pos=(data.account_real.positions||[]).find(p=>p.symbol===sym);
    const posTxt=pos? `${Number(pos.positionAmt)>0?"LONG":"SHORT"} ${fmt(Math.abs(Number(pos.positionAmt)),4)} PnL ${fmt(pos.unrealizedProfit,2)}`:"FLAT";
    card.className=`glass p-4 border border-cyan-400/30 ${stale?'opacity-75':''}`;
    card.innerHTML=`
      <div class="flex justify-between items-start">
        <div>
          <p class="label">${sym} ${stale?'<span class="badge badge-amber ml-1">STALE</span>':''}</p>
          <p class="text-xl font-bold mono">${price}</p>
          <p class="text-xs ${Number(t.change_pct)>=0?'up':'down'}">${chg} · H ${fmt(t.high,2)} L ${fmt(t.low,2)}</p>
        </div>
        <div class="text-right">
          <span class="badge ${isRunning?'badge-mint':st.error?'badge-rose':'badge-muted'}">${isRunning?'RUNNING':data.startup?.status||'STOPPED'}</span>
        </div>
      </div>
      <div class="mt-2 text-xs space-y-1">
        <div>Strategy: <span class="mono font-bold">${esc(strat)}</span></div>
        <div>Timeframe: <span class="mono">15m</span> · Version <span class="mono">${esc(st.strategy_version||"1.0")}</span></div>
        <div>Vol: <span class="mono">${t.volume!=null?fmt(t.volume,1):"—"}</span></div>
        <div>Signal: <span class="mono">${sig}</span></div>
        <div>Position: <span class="mono">${esc(posTxt)}</span></div>
        <div>Last processed: <span class="mono">${st.last_processed_timestamp?new Date(st.last_processed_timestamp).toLocaleString():"—"}</span></div>
      </div>
      <div class="mt-3 flex gap-2 items-center">
        <button class="px-3 py-1.5 rounded text-xs font-bold bg-cyan-500 text-slate-900 hover:bg-cyan-400" onclick="startStrategy('${sym}','${strat}')" ${!data.trading_controls?.trading_gate?.enabled||isRunning?'disabled':''}>RESUME</button>
        <button class="px-3 py-1.5 rounded text-xs font-bold bg-rose-500 text-white hover:bg-rose-400" onclick="stopStrategy('${sym}')" ${!isRunning?'disabled':''}>STOP</button>
        ${st.error?`<span class="text-[10px] text-rose-400 ml-1">${esc(st.error)}</span>`:''}
      </div>`;
  });
}
function renderMarkets(){
  const root=$("marketsGrid"); if(!root)return;
  if(!tickers){ root.innerHTML=`<div class="empty">Syncing tickers…</div>`; return; }
  root.innerHTML=Object.entries(tickers).map(([sym,t])=>`<article class="glass p-4 ${t.stale?'border-amber-400/30':''}"><p class="label">${sym} ${t.stale?'<span class="badge badge-amber">STALE</span>':''}</p><p class="text-2xl font-bold mono">${t.price!=null?"$"+fmt(t.price,sym==="XRPUSDT"?4:2):"—"}</p><p class="text-xs ${Number(t.change_pct)>=0?'up':'down'}">${t.change_pct!=null?fmt(t.change_pct,2)+"%":"—"} · H ${fmt(t.high,2)} L ${fmt(t.low,2)} Vol ${t.volume!=null?fmt(t.volume,1):"—"}</p></article>`).join("");
}
function renderStrategies(){
  const body=$("stratBody"); if(!body)return;
  const st=data.strategy||{};
  body.innerHTML=`<tr>
    <td class="mono">${esc(st.strategy_id||"HTF_SWEEP_CISD_SAFE")}</td>
    <td>XRPUSDT</td>
    <td>${esc(st.strategy_version||"1.0")}</td>
    <td><span class="badge ${st.running?'badge-mint':data.startup?.ready?'badge-muted':'badge-rose'}">${st.running?'RUNNING':data.startup?.status||'STOPPED'}</span></td>
    <td class="mono">15m</td>
    <td class="mono">${st.last_processed_timestamp?new Date(st.last_processed_timestamp).toLocaleString():"—"}</td>
    <td class="text-[11px] text-rose-300">${esc(st.error||data.startup?.reason||"")}</td>
  </tr>`;
}
async function renderOrders(){
  const root=$("ordersList"); if(!root)return;
  root.innerHTML=`<div class="empty">Loading orders…</div>`;
  try{
    const sym=$("orderSym")?$("orderSym").value:""; const j=await fetchJSON("/api/aetherforge/orders"+(sym?"?symbol="+sym:""));
    const orders=j.orders||[]; if(!orders.length){ root.innerHTML=`<div class="empty">No orders yet. Local DB tracks (symbol,strategy,orderId) — no duplicates.</div>`; return; }
    root.innerHTML=orders.map(o=>`<div class="glass p-3 text-xs mono flex justify-between"><span>${esc(o.symbol||"")} ${esc(o.side||"")} ${esc(o.type||"")} qty ${fmt(o.requested_qty,4)} filled ${fmt(o.filled_qty,4)}</span><span class="badge ${o.status==='FILLED'?'badge-mint':'badge-muted'}">${esc(o.status||"")}</span></div>`).join("");
  }catch(e){ root.innerHTML=`<div class="empty">Orders unavailable: ${esc(e.message||e)}</div>`;}
}
async function renderHistory(){
  const root=$("historyList"); if(!root)return;
  root.innerHTML=`<div class="empty">Loading history…</div>`;
  try{
    const j=await fetchJSON("/api/aetherforge/trades");
    const trades=j.trades||[]; if(!trades.length){ root.innerHTML=`<div class="empty">No trades yet. Lifecycle: SIGNAL_DETECTED → CLOSED. Balance & PnL above are live from Binance.</div>`; return; }
    root.innerHTML=trades.slice(0,30).map(t=>`<div class="glass p-3 text-xs"><div class="flex justify-between"><span class="font-bold mono">${esc(t.symbol)} ${esc(t.strategy_id)} ${esc(t.side)}</span><span class="badge ${t.status==='CLOSED'?'badge-mint':t.status==='ACTIVE'?'badge-cyan':'badge-muted'}">${esc(t.status)}</span></div><div class="mono">id ${esc(t.trade_id).slice(0,12)} · req ${fmt(t.requested_quantity,4)} filled ${fmt(t.filled_quantity,4)} entry ${fmt(t.entry_price,3)} SL ${fmt(t.stop_price,3)} TP ${fmt(t.target_price,3)}</div><div class="text-slate-500">${t.signal_time? new Date(t.signal_time).toLocaleString(): "—"} ${t.error? "· err "+esc(t.error):""}</div></div>`).join("");
  }catch(e){ root.innerHTML=`<div class="empty">History error: ${esc(e.message||e)}</div>`;}
}
async function renderAI(){
  try{
    const j=await fetchJSON("/api/aetherforge/ai"); const ai=j.ai||{};
    if($("aiStatus"))$("aiStatus").textContent=ai.enabled?"ENABLED "+ai.model_version:"ISOLATED "+ai.model_version+" · AI cannot call create_order directly — must pass Risk → PositionManager";
    const preds=ai.last_predictions||{};
      if($("aiPreds"))$("aiPreds").innerHTML=Object.keys(preds).length? Object.entries(preds).map(([k,v])=>`<div class="glass p-2 text-xs mono flex justify-between"><span>${k} → ${esc(v.signal)} conf ${fmt(v.confidence,2)}</span><span class="badge badge-cyan">${esc(v.model_version)}</span></div>`).join(""):`<div class="empty">No strategy-generated AI predictions.</div>`;
  }catch(e){ if($("aiStatus"))$("aiStatus").textContent="AI unavailable: "+(e.message||e); }
}
async function renderRisk(){
  const root=$("riskPanel"); if(!root)return;
  root.innerHTML=`<div class="empty">Loading risk…</div>`;
  try{
    const j=await fetchJSON("/api/aetherforge/risk"); const r=j.risk||{}; const lim=r.limits||{};
    root.innerHTML=`<div class="glass p-4"><p class="label">Daily PnL</p><p class="mono font-bold text-lg ${Number(r.daily_pnl)<0?'down':'up'}">${Number(r.daily_pnl)>=0?"+":""}$${fmt(r.daily_pnl,2)}</p><p class="text-xs text-slate-500">limit ${fmt(lim.daily_loss_limit,3)} · equity $${fmt(r.equity,2)}</p></div><div class="glass p-4"><p class="label">Open Positions</p><p class="mono font-bold text-lg">${r.open_positions ?? "0"} / 1</p><p class="text-xs text-slate-500">max 1 · notional $${fmt(r.gross_notional,2)} / $${fmt(lim.max_notional_usdt,0)}</p></div><div class="glass p-4"><p class="label">Risk Per Trade</p><p class="mono font-bold">${fmt(lim.risk_per_trade,3)} (${(Number(lim.risk_per_trade)*100).toFixed(1)}%)</p><p class="text-xs text-slate-500">max notional $${fmt(lim.max_notional_usdt,0)} · trades today ${r.daily_trades||0}/${lim.max_daily_trades||20}</p></div>`;
  }catch(e){ root.innerHTML=`<div class="empty">Risk unavailable: ${esc(e.message||e)}</div>`;}
}
async function renderHealthSync(){
  const root=$("healthGrid"); if(!root)return;
  if(!aether){ root.innerHTML=`<div class="empty">Syncing health…</div>`; return; }
  const accOk=data?.account_real?.ok;
  const startup=data?.startup||{};
  const items=[["Backend",startup.ready?"HEALTHY":"READ-ONLY"],["Database",data?.runtime?"READY":"UNAVAILABLE"],["Exchange", accOk?"CONNECTED":accOk===false?"DISCONNECTED":"CONNECTING"],["Market Data",aether.market?.healthy?"HEALTHY":"STALE"],["Order Manager",startup.ready?"READY":"BLOCKED"],["Position Manager",accOk?"READY":"BLOCKED"],["Reconciliation",aether.recon?.healthy?"HEALTHY":"WARNING"],["Account Lease",data?.trading_controls?.trading_gate?.enabled?"OWNED":"NOT OWNED"],["Risk Engine",aether.runtime?.new_entries_halted?"BLOCKED":"ARMED"]];
  root.innerHTML=items.map(([k,v])=>`<div class="glass p-3 flex justify-between items-center"><span class="text-sm">${k}</span><span class="badge ${v==="HEALTHY"||v==="ARMED"||v==="CONNECTED"||v==="READY"||v==="ISOLATED"?"badge-mint":v==="WARNING"||v==="BLOCKED"?"badge-amber":"badge-rose"}">${v}</span></div>`).join("");
}
function renderLiveConsole(){
  const root=$("liveConsoleList"); if(!root)return; const items=Array.isArray(data.live_console)? data.live_console:[]; if(!items.length){ root.innerHTML=`<div class="empty">No live events yet.</div>`; return; } root.innerHTML=items.slice(-8).reverse().map(e=>`<div class="console-entry"><div class="meta"><span class="badge badge-cyan">${esc((e.event_type||"").toUpperCase())}</span><span class="mono text-[10px]">${esc(e.timestamp||"")}</span></div><div class="msg">${esc(e.message||"")}</div></div>`).join("");
}
function renderChart(){
  const canvas=$("mainChart"); if(!canvas||!data)return;
  const ctx=canvas.getContext("2d"); if(!ctx)return;
  const dpr=window.devicePixelRatio||1; const w=canvas.clientWidth||600, h=canvas.height||280; canvas.width=Math.floor(w*dpr); canvas.height=Math.floor(h*dpr); ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,w,h);
  ctx.fillStyle="#0f1626"; ctx.fillRect(0,0,w,h);
  ctx.strokeStyle="rgba(255,255,255,0.06)"; for(let i=1;i<4;i++){ctx.beginPath();ctx.moveTo(0,h*i/4);ctx.lineTo(w,h*i/4);ctx.stroke();}
  ctx.fillStyle="#64748b"; ctx.font="12px Inter"; ctx.fillText("Live chart needs real Futures klines — connect data feed for candles.",16,24);
  if(tickers && tickers["XRPUSDT"]?.price) { ctx.fillStyle="#22d3ee"; ctx.font="bold 13px JetBrains Mono"; ctx.fillText("XRP $"+fmt(tickers["XRPUSDT"].price,4)+" · "+fmt(tickers["XRPUSDT"].change_pct,2)+"%",16,44); }
  if($("chartHud"))$("chartHud").textContent=data.live_trading_enabled?"LIVE strategy execution":"Trading is fail-closed · "+(tickers?"XRPUSDT market data":"no market data");
}
function setupNav(){
  document.querySelectorAll("[data-nav]").forEach(btn=>{
    btn.addEventListener("click",()=>{
      document.querySelectorAll("[data-nav]").forEach(b=>b.classList.remove("active"));
      btn.classList.add("active");
      const v=btn.dataset.nav;
      document.querySelectorAll("[id^='view-']").forEach(s=>s.classList.add("hidden"));
      const target=$("view-"+v); if(target)target.classList.remove("hidden");
      if(v==="risk") renderRisk();
      if(v==="orders") renderOrders();
      if(v==="history") renderHistory();
      if(v==="health") renderHealthSync();
      if(v==="ai") renderAI();
      if(v==="markets") renderMarkets();
      if(v==="strategies") renderStrategies();
    });
  });
}
function setupTf(){
  const bar=$("tfBar"); if(!bar)return; bar.innerHTML=TFS.map(tf=>`<button class="tf-btn ${tf===currentTf?'active':''}" data-tf="${tf}">${tf.toUpperCase()}</button>`).join(""); bar.querySelectorAll(".tf-btn").forEach(b=>b.addEventListener("click",()=>{currentTf=b.dataset.tf; setupTf(); renderChart(); toast("Timeframe "+currentTf.toUpperCase(), true);}));
}
async function toggleLive(){
  const enabled=!(data&&data.live_trading_enabled); const btn=$("btnToggleLiveTrading"); if(btn)btn.disabled=true;
  try{ const r=await fetchJSON("/api/trading/live",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled})}); toast(r.message||"Updated", true); await loadData(); }catch(e){ toast("Control failed: "+(e.message||e)); }finally{ if(btn)btn.disabled=false; }
}
async function haltEntries(){
  const btn=$("btnKill"); if(btn)btn.disabled=true;
  try{ const r=await fetchJSON("/aetherforge/kill"); toast(r.halted?"New entries HALTED":"Halted: "+r.halted, true); await loadData(); }catch(e){ toast(e.message); }finally{ if(btn)btn.disabled=false; }
}
async function startStrategy(sym, stratId){
  if(!strategyStates[sym]) strategyStates[sym]={};
  strategyStates[sym].loading=true; renderCoinCards();
  try{ const r=await fetchJSON("/api/strategy/start",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({symbol:sym,strategy_id:stratId})}); toast(r.message||"Resumed from persisted state", true); }catch(e){ toast("Resume failed: "+e.message); }
  strategyStates[sym].loading=false; await loadData();
}
async function stopStrategy(sym){
  if(!strategyStates[sym]) strategyStates[sym]={};
  strategyStates[sym].loading=true; renderCoinCards();
  try{ const r=await fetchJSON("/api/strategy/stop",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({symbol:sym})}); toast(r.message||"Stopped", true); }catch(e){ toast("Stop failed: "+e.message); }
  strategyStates[sym].loading=false; await loadData();
}
function boot(){
  setupNav(); setupTf();
  if($("refreshBtn"))$("refreshBtn").addEventListener("click",loadData);
  if($("btnToggleLiveTrading"))$("btnToggleLiveTrading").addEventListener("click",toggleLive);
  if($("btnKill"))$("btnKill").addEventListener("click",haltEntries);
  if($("orderRefresh"))$("orderRefresh").addEventListener("click",renderOrders);
  if($("orderSym"))$("orderSym").addEventListener("change",renderOrders);
  loadData();
  setInterval(()=>{ if(document.visibilityState==="visible" && !_refreshing) loadData(); },10000);
  document.addEventListener("visibilitychange",()=>{ if(document.visibilityState==="visible") loadData(); });
  window.addEventListener("online", loadData);
}
if(document.readyState==="loading") document.addEventListener("DOMContentLoaded",boot); else boot();
