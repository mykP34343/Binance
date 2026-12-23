const TFS=["15m","1h"];
const STRATEGY1_DISPLAY_NAME="Strategy 1: HTF Sweep CISD";
let data=null, tickers=null, aether=null, backtestReport=null, fridayResearchReport=null, strategy2=null, gateChecklist=null, chartPayload=null, metricsPayload=null, attributionPayload=null, currentTf="15m", selectedKey=null, _refreshing=false, _refreshSeq=0, strategyStates={}, researchStrategies=[], errorIssues=[];
const syncDiagnostics={state:"CONNECTING",lastSuccessfulAt:null,lastError:null,retries:0};
const $=id=>document.getElementById(id);
const fmt=(n,d=2)=> n==null||n===""||isNaN(Number(n))?"—":Number(n).toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d});
const esc=s=>String(s??"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
function toast(m,ok=false){const e=$("toast"); if(!e)return; e.textContent=m; e.className="toast"+(ok?" ok":" err"); setTimeout(()=>e.classList.add("hidden"),4000);}
function setBoot(m,err){const e=$("bootStatus"); if(e){e.textContent=m; e.className=err?"boot error":"boot";}}
async function fetchJSON(url, opts={}){
  const {timeoutMs=15000,...fetchOptions}=opts;
  const c=new AbortController(); const t=setTimeout(()=>c.abort(),timeoutMs);
  try{
    const r=await fetch(url,{cache:"no-store",signal:c.signal,...fetchOptions});
    const ct=r.headers.get("content-type")||"";
    const j=ct.includes("application/json")?await r.json():JSON.parse(await r.text());
    if(!r.ok) throw new Error(j.message||j.error||`HTTP ${r.status}`);
    return j;
  }catch(e){
    if(e.name==="AbortError")throw new Error(`Request timed out after ${Math.round(timeoutMs/1000)}s: ${url}`);
    throw e;
  }finally{clearTimeout(t);}
}
async function fetchWithRetry(url,{timeoutMs=15000}={}){
  const attempts=2;
  let failure;
  for(let attempt=1;attempt<=attempts;attempt++){
    try{return await fetchJSON(url,{timeoutMs});}
    catch(e){
      failure=e;
      if(attempt<attempts){
        syncDiagnostics.retries++;
        await new Promise(resolve=>setTimeout(resolve,300*attempt));
      }
    }
  }
  throw failure;
}
function renderSyncStatus(){
  const badge=$("syncBadge");
  if(badge){
    badge.textContent=syncDiagnostics.state;
    const color=syncDiagnostics.state==="HEALTHY"?"text-neon-mint":
      syncDiagnostics.state==="SYNCING"||syncDiagnostics.state==="DEGRADED"?"text-neon-amber":"text-neon-rose";
    badge.className="v mono "+color;
  }
  if($("syncRetries"))$("syncRetries").textContent=String(syncDiagnostics.retries);
  if($("lastRefresh"))$("lastRefresh").textContent=syncDiagnostics.lastSuccessfulAt?new Date(syncDiagnostics.lastSuccessfulAt).toLocaleTimeString():"Never";
}
async function loadData(manual=false){
  if(_refreshing) return;
  _refreshing=true; const seq=++_refreshSeq; const wasState=syncDiagnostics.state;
  const btn=$("refreshBtn"); if(btn){btn.disabled=true; btn.textContent="Syncing…";}
  syncDiagnostics.state="SYNCING"; syncDiagnostics.retries=0; renderSyncStatus();
  setBoot("Syncing XRPUSDT and startup health…");
  const t0=performance.now();
  try{
    const [platRes, marketRes, stratRes, backtestRes, fridayRes, healthRes, errorsRes, s2Res, gatesRes, chartRes, metricsRes, attrRes] = await Promise.allSettled([
      fetchWithRetry("/gumloop/data/platform",{timeoutMs:15000}),
      fetchWithRetry("/api/aetherforge/market",{timeoutMs:15000}),
      fetchJSON("/api/strategy/status"),
      fetchJSON("/api/research/backtest/latest"),
      fetchJSON("/api/research/friday/latest"),
      fetchWithRetry("/api/aetherforge/health",{timeoutMs:15000}),
      fetchJSON("/api/aetherforge/errors"),
      fetchJSON("/api/strategy2/status"),
      fetchJSON("/api/system/gates"),
      fetchJSON(`/api/chart/klines?symbol=XRPUSDT&interval=${encodeURIComponent(currentTf)}&limit=90`),
      fetchJSON("/api/metrics"),
      fetchJSON("/api/analytics/attribution")
    ]);
    backtestReport=backtestRes.status==="fulfilled"?backtestRes.value.report:null;
    if(fridayRes.status==="fulfilled") fridayResearchReport=fridayRes.value.report||null;
    if(s2Res.status==="fulfilled") strategy2=s2Res.value.strategy2||null;
    if(gatesRes.status==="fulfilled") gateChecklist=gatesRes.value;
    if(chartRes.status==="fulfilled" && chartRes.value.ok) chartPayload=chartRes.value;
    if(metricsRes.status==="fulfilled" && metricsRes.value.ok) metricsPayload=metricsRes.value;
    if(attrRes.status==="fulfilled" && attrRes.value.ok) attributionPayload=attrRes.value;
    if(platRes.status==="fulfilled") data=platRes.value;
    if(marketRes.status==="fulfilled"){
      tickers=marketRes.value.tickers||{};
    }
    if(healthRes.status==="fulfilled")aether=healthRes.value;
    if(errorsRes.status==="fulfilled")errorIssues=errorsRes.value.issues||[];
    if(stratRes.status==="fulfilled") {
      const strategy=stratRes.value.strategy||{};
      strategyStates={XRPUSDT:strategy};
      researchStrategies=Array.isArray(stratRes.value.research_strategies)?stratRes.value.research_strategies:[];
    }

    const failureMessage=(name,result)=>`${name}: ${result.reason?.message||result.reason||"request failed"}`;
    const criticalFailures=[];
    const warnings=[];
    if(platRes.status!=="fulfilled")criticalFailures.push(failureMessage("platform",platRes));
    if(marketRes.status!=="fulfilled")criticalFailures.push(failureMessage("market",marketRes));
    if(healthRes.status!=="fulfilled")warnings.push(failureMessage("health",healthRes));
    if(stratRes.status!=="fulfilled")warnings.push(failureMessage("strategy",stratRes));
    if(errorsRes.status!=="fulfilled")warnings.push(failureMessage("error center",errorsRes));
    if(backtestRes.status!=="fulfilled")warnings.push(failureMessage("backtest",backtestRes));
    if(fridayRes.status!=="fulfilled")warnings.push(failureMessage("Friday research",fridayRes));
    if(s2Res.status!=="fulfilled")warnings.push(failureMessage("Strategy 2",s2Res));
    const ms=Math.round(performance.now()-t0);
    if(data && data.settings){
      const mode=data.settings.mode||"PAPER";
      if($("modeBadge")){$("modeBadge").textContent=mode; $("modeBadge").className=mode==="LIVE"?"badge badge-rose":mode==="TESTNET"?"badge badge-amber":"badge badge-muted";}
      if($("sbMode"))$("sbMode").textContent="MODE: "+mode;
      if($("sbEx")){
        $("sbEx").textContent=mode==="PAPER"?"EXCHANGE: PAPER ISOLATED":data.account_real?.ok?"EXCHANGE: CONNECTED":"EXCHANGE: DISCONNECTED";
        $("sbEx").className=mode==="PAPER"||data.account_real?.ok?"badge badge-mint":"badge badge-rose";
      }
      if($("liveBadge")){
        const execution=data.strategy_status?.execution||"LIVE EXECUTION OFF";
        $("liveBadge").textContent=execution;
        $("liveBadge").className=execution==="LIVE ORDERS ENABLED"?"badge badge-rose":["PAPER ACTIVE","PAPER MANAGING"].includes(execution)?"badge badge-mint":["PAPER OFF","PAPER BLOCKED"].includes(execution)?"badge badge-amber":"badge badge-muted";
      }
      if($("signalStatusLabel"))$("signalStatusLabel").textContent="STRATEGY 1 · SIGNALS "+(data.strategy_status?.signals||"OFF");
    }
    if(aether){
      if($("sbData")){$("sbData").textContent="DATA: "+(aether.market?.healthy?"HEALTHY":"STALE"); $("sbData").className=aether.market?.healthy?"badge badge-mint":"badge badge-amber";}
      if($("sbRecon")){$("sbRecon").textContent="RECON: "+(aether.recon?.healthy?"HEALTHY":"WARNING"); $("sbRecon").className=aether.recon?.healthy?"badge badge-mint":"badge badge-rose";}
      if($("sbRisk")){
        const riskState=aether.runtime?.new_entries_halted?"BLOCKED":data?.strategy?.running?"ACTIVE":"OFF";
        $("sbRisk").textContent="RISK: "+riskState;
        $("sbRisk").className=riskState==="ACTIVE"?"badge badge-mint":riskState==="BLOCKED"?"badge badge-amber":"badge badge-muted";
      }
    }
    if($("latency"))$("latency").textContent=ms+" ms";
    if((platRes.status==="fulfilled"||Boolean(data))&&marketRes.status==="fulfilled"){
      syncDiagnostics.lastSuccessfulAt=Date.now();
    }
    if(criticalFailures.length){
      syncDiagnostics.lastError={at:Date.now(),message:criticalFailures.join(" · ")};
    }else{
      syncDiagnostics.lastError=null;
    }
    if(criticalFailures.length||warnings.length){
      syncDiagnostics.state=criticalFailures.length?(data?"DEGRADED":"ERROR"):"DEGRADED";
      const failures=[...criticalFailures,...warnings];
      setBoot("Sync incomplete: "+failures.join(" · "),true);
      renderErrorCenter();
      if(manual||(wasState!=="ERROR"&&wasState!=="DEGRADED"))toast("Sync incomplete: "+failures[0],false);
    }else{
      syncDiagnostics.state="HEALTHY";
      setBoot(`${data?.startup?.status||"READ_ONLY"} · XRPUSDT · ${data?.cycle?.id||""} · ${ms}ms`);
      if(manual&&seq===_refreshSeq)toast("XRPUSDT refreshed",true);
    }
    renderSyncStatus();
    renderAll();
    await Promise.allSettled([renderOrders(), renderHistory(), renderAI(), renderRisk(), renderHealthSync()]);
  }catch(e){
    console.error(e); syncDiagnostics.state=data?"DEGRADED":"ERROR";
    syncDiagnostics.lastError={at:Date.now(),message:e.message||String(e)};
    renderSyncStatus(); setBoot("Sync failed: "+(e.message||e),true);
    if(manual||(wasState!=="ERROR"&&wasState!=="DEGRADED"))toast("Sync failed: "+(e.message||e).slice(0,120));
    renderErrorCenter();
  }finally{ _refreshing=false; if(btn){btn.disabled=false; btn.textContent="Sync";} }
}
function renderAll(){
  if(!data)return;
  const safe=fn=>{try{fn();}catch(e){console.error("render error",e);}};
  safe(renderSafety); safe(renderAccount); safe(renderCoinCards); safe(renderResearchStrategyCards);
  safe(renderMarkets); safe(renderStrategies); safe(renderLiveConsole); safe(renderChart);
  safe(renderBacktest); safe(renderFridayResearch); safe(renderStrategy2); safe(renderErrorCenter);
}
function renderBacktest(){
  const badge=$("backtestBadge"), summary=$("backtestSummary"), metrics=$("backtestMetrics"), assumptions=$("backtestAssumptions");
  if(!badge||!summary||!metrics||!assumptions)return;
  if(!backtestReport){
    badge.textContent="NO RUN"; badge.className="badge badge-muted";
    summary.textContent="No historical replay report. Run `python -m aetherforge.backtest --csv <15m-candles.csv>`.";
    metrics.innerHTML="";
    assumptions.textContent="Offline historical replay only. Live chart and PAPER runtime have separate execution paths.";
    return;
  }
  const m=backtestReport.metrics||{};
  badge.textContent="REPLAY "+esc(backtestReport.run_id||"");
  badge.className="badge badge-cyan";
  const strategyName=backtestReport.strategy_id==="HTF_SWEEP_CISD_SAFE"?STRATEGY1_DISPLAY_NAME:backtestReport.strategy_id||"Strategy";
  summary.textContent=`${strategyName} v${backtestReport.strategy_version||"—"} · ${backtestReport.symbol||"—"} · ${fmt(backtestReport.bars,0)} bars`;
  metrics.innerHTML=[
    ["Net PnL","$"+fmt(m.net_pnl,2)],
    ["Return",fmt(m.return_pct,2)+"%"],
    ["Max drawdown",fmt(m.max_drawdown_pct,2)+"%"],
    ["Trades",fmt(m.trades,0)],
    ["Win rate",fmt(m.win_rate_pct,2)+"%"],
    ["Fees","$"+fmt(m.fees_paid,2)],
    ["Funding","$"+fmt(m.funding_paid,2)],
    ["Profit factor",m.profit_factor==null?"—":fmt(m.profit_factor,2)]
  ].map(([label,value])=>`<div class="glass p-2"><span class="text-slate-400 block">${label}</span><span>${value}</span></div>`).join("");
  assumptions.textContent=`Reproducible run ${backtestReport.run_id} · data SHA-256 ${backtestReport.data_hash} · config SHA-256 ${backtestReport.config_hash} · same-bar stop/target resolves stop-first.`;
}
function renderSafety(){}
function renderAccount(){
  const mode=data.settings?.mode||"PAPER";
  const isPaper=mode==="PAPER";
  const acc=isPaper?data.paper_account||{}:data.account_real||{};
  const ok=isPaper?(acc.ok===true||(acc&&acc.total_wallet_balance!=null)):acc.ok===true;
  if($("accountLabel"))$("accountLabel").textContent=isPaper?"PAPER VIRTUAL ACCOUNT":"BINANCE FUTURES ACCOUNT";
  if($("accWalletBal"))$("accWalletBal").textContent=ok?"$"+fmt(acc.total_wallet_balance,2)+" USDT":"$—";
  if($("accAvailBal"))$("accAvailBal").textContent=ok?"$"+fmt(acc.available_balance,2):"—";
  if($("accMarginBal"))$("accMarginBal").textContent=ok?"$"+fmt(acc.margin_balance,2):"—";
  if($("accUnrealizedPnl")){ const pnl=Number(acc.unrealized_pnl||0); $("accUnrealizedPnl").textContent=ok?(pnl>=0?"+":"")+"$"+fmt(pnl,2):"—"; $("accUnrealizedPnl").className="mono font-semibold "+(ok?(pnl>=0?"text-neon-mint":"text-neon-rose"):"text-slate-400");}
  if($("accOpenPositions"))$("accOpenPositions").textContent=ok?String((acc.positions||[]).length):"—";
  if($("accPositionSummary")){ const pos=acc.positions||[]; $("accPositionSummary").textContent=!ok?isPaper?"Virtual account is unavailable.":"Exchange positions unavailable; account state is not verified.":pos.length?pos.map(p=>`${p.symbol} ${Number(p.positionAmt)>0?"LONG":"SHORT"} ${fmt(Math.abs(Number(p.positionAmt)),3)}`).join("; "):isPaper?"No open virtual positions.":"No open positions reported by verified account.";}
  if($("accCanTradeBadge")){$("accCanTradeBadge").textContent=isPaper?"VIRTUAL ONLY":"CAN TRADE: "+(ok?(acc.can_trade?"YES":"NO"):"UNKNOWN"); $("accCanTradeBadge").className="badge "+(isPaper?"badge-cyan":ok?(acc.can_trade?"badge-mint":"badge-rose"):"badge-muted");}
  if($("liveTradingText")){
    const reason=data.startup?.reason?` ${data.startup.reason}`:"";
    $("liveTradingText").textContent=data.live_trading_enabled
      ?"LIVE order execution is enabled."
      :mode==="PAPER"
        ?data.strategy?.running
          ?"PAPER simulation is active. Orders, positions, fees and PnL are virtual; Binance account state is not used."
          :"PAPER simulation is off. Start the strategy after startup checks pass."+reason
        :`Live orders are disabled. Current mode: ${mode}.${reason}`;
  }
  if($("eqVal"))$("eqVal").textContent=ok?"$"+fmt(acc.total_wallet_balance,2):"$—";
  if($("todayPnl")){ const th=data.trade_history||{}; const v=Number(th.today_closed_result_usdt||0); $("todayPnl").textContent=ok?"Today: "+(v>=0?"+":"")+"$"+fmt(v,2)+" · "+(th.today_closed_trades?.length||0)+" closed":"Today: unavailable · account not verified"; $("todayPnl").className="text-xs mono "+(ok?(v>=0?"up":"down"):"text-slate-400");}
  if($("riskVal")){ const c=data.trading_controls||{}; $("riskVal").textContent="Risk 1% · Mode "+(c.mode||"PAPER")+" · XRPUSDT";}
  if($("exposureVal"))$("exposureVal").textContent="XRPUSDT · "+mode+" · "+(data.strategy_status?.execution||"EXECUTION OFF")+" · balance "+(ok?"$"+fmt(acc.total_wallet_balance,2):"unavailable");
  if($("btnToggleLiveTrading")){
    $("btnToggleLiveTrading").textContent=data.live_trading_enabled?"DISABLE LIVE":"LIVE OFF · RESTART REQUIRED";
    $("btnToggleLiveTrading").disabled=!data.live_trading_enabled;
  }
}
function renderPositions(){
  const root=$("positionsList"); if(!root)return;
  const isPaper=(data?.settings?.mode||"PAPER")==="PAPER";
  const acc=isPaper?data?.paper_account||{}:data?.account_real||{};
  if(!acc.ok){ root.innerHTML=`<div class="empty">${isPaper?"Paper position service is unavailable.":"Exchange positions unavailable. No position state is verified because the account read failed."}</div>`; return; }
  const positions=acc.positions||[];
  if(!positions.length){ root.innerHTML=`<div class="empty">${isPaper?"No open virtual positions.":"No open positions reported by the verified exchange account."}</div>`; return; }
  root.innerHTML=positions.map(p=>`<article class="glass p-3 text-xs"><div class="flex justify-between"><span class="font-bold mono">${esc(p.symbol||"—")} ${Number(p.positionAmt)>0?"LONG":"SHORT"}</span><span class="badge badge-cyan">${fmt(p.quantity??Math.abs(Number(p.positionAmt||0)),4)} qty · ${isPaper?"PAPER":"BROKER"}</span></div><div class="grid grid-cols-2 md:grid-cols-4 gap-2 mt-2 mono"><span>Entry ${fmt(p.entryPrice,4)}</span><span>Mark ${fmt(p.markPrice,4)}</span><span>Unrealized PnL $${fmt(p.unrealized_pnl??p.unrealizedProfit,2)}</span><span>Leverage ${fmt(p.leverage,0)}x</span></div></article>`).join("");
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
    const stratId=st.strategy_id||e.strategy_id||"HTF_SWEEP_CISD_SAFE";
    const isRunning=st.running===true;
    const entriesPaused=st.entries_paused===true;
    const mode=data.settings?.mode||"PAPER";
    const account=mode==="PAPER"?data.paper_account||{}:data.account_real||{};
    const sig=e.last_signal? `${esc(e.last_signal.side)} @ ${new Date(e.last_signal.candle_timestamp).toLocaleString()}`:"No signal";
    const price=t.price!=null? "$"+fmt(t.price,4):"<span class='text-neon-amber'>loading…</span>";
    const chg=t.change_pct!=null? (Number(t.change_pct)>=0?"+":"")+fmt(t.change_pct,2)+"%":"—";
    const stale=t.stale||t.price==null;
    const pos=account.ok?(account.positions||[]).find(p=>p.symbol===sym):null;
    const posTxt=!account.ok?"UNAVAILABLE":pos? `${Number(pos.positionAmt)>0?"LONG":"SHORT"} ${fmt(Math.abs(Number(pos.positionAmt)),4)} PnL ${fmt(pos.unrealizedProfit,2)}`:"FLAT";
    const statusLabel=mode==="PAPER"?(isRunning?(entriesPaused?"PAPER · MANAGING":"PAPER · SIMULATING"):"PAPER · OFF"):isRunning?"SIGNALS ACTIVE":data.startup?.status||"STOPPED";
    card.className=`glass p-4 border border-neon-cyan/30 ${stale?'opacity-75':''}`;
    card.innerHTML=`
      <div class="flex justify-between items-start">
        <div>
          <p class="label">${sym} ${stale?'<span class="badge badge-amber ml-1">STALE</span>':''}</p>
          <p class="text-xl font-bold mono">${price}</p>
          <p class="text-xs ${Number(t.change_pct)>=0?'up':'down'}">${chg} · H ${fmt(t.high,2)} L ${fmt(t.low,2)}</p>
        </div>
        <div class="text-right">
          <span class="badge ${isRunning?'badge-mint':st.error?'badge-rose':'badge-muted'}">${statusLabel}</span>
        </div>
      </div>
      <div class="mt-2 text-xs space-y-1">
        <div>Strategy: <span class="mono font-bold">${esc(STRATEGY1_DISPLAY_NAME)}</span></div>
        <div>Timeframe: <span class="mono">15m</span> · Version <span class="mono">${esc(st.strategy_version||"1.0")}</span></div>
        <div>Vol: <span class="mono">${t.volume!=null?fmt(t.volume,1):"—"}</span></div>
        <div>Signal: <span class="mono">${sig}</span></div>
        <div>Position: <span class="mono">${esc(posTxt)}</span></div>
        <div>Last processed: <span class="mono">${st.last_processed_timestamp?new Date(st.last_processed_timestamp).toLocaleString():"—"}</span></div>
      </div>
      <div class="mt-3 flex gap-2 items-center">
        <button class="btn-primary text-xs" onclick="startStrategy('${sym}','${stratId}')" ${!data.startup?.ready||!data.runtime?.trading_enabled||(isRunning&&!entriesPaused)?'disabled':''}>${mode==="PAPER"?(entriesPaused?"RESUME SIGNALS":isRunning?"PAPER ACTIVE":"START PAPER"):"RESUME"}</button>
        <button class="btn-halt text-xs" onclick="stopStrategy('${sym}')" ${!isRunning||entriesPaused?'disabled':''}>${mode==="PAPER"?entriesPaused?"POSITION MANAGED":"PAUSE ENTRIES":"STOP"}</button>
        ${st.error?`<span class="text-[10px] text-neon-amber ml-1">${esc(st.error)}</span>`:''}
      </div>`;
  });
}
function renderMarkets(){
  const root=$("marketsGrid"); if(!root)return;
  if(!tickers){ root.innerHTML=`<div class="empty">Syncing tickers…</div>`; return; }
  root.innerHTML=Object.entries(tickers).map(([sym,t])=>`<article class="glass p-4 ${t.stale?'border-neon-amber/30':''}"><p class="label">${sym} ${t.stale?'<span class="badge badge-amber">STALE</span>':''}</p><p class="text-2xl font-bold mono">${t.price!=null?"$"+fmt(t.price,sym==="XRPUSDT"?4:2):"—"}</p><p class="text-xs ${Number(t.change_pct)>=0?'up':'down'}">${t.change_pct!=null?fmt(t.change_pct,2)+"%":"—"} · H ${fmt(t.high,2)} L ${fmt(t.low,2)} Vol ${t.volume!=null?fmt(t.volume,1):"—"}</p></article>`).join("");
}
function renderStrategies(){
  const body=$("stratBody"); if(!body)return;
  const st=data.strategy||{};
  const rawErr=st.error||data.startup?.reason||"";
  const errCell=rawErr.length>60
    ?`<span class="strat-error" title="${esc(rawErr)}" data-full="${esc(rawErr)}">${esc(rawErr.slice(0,60))}…</span>`
    :esc(rawErr||"—");
  const activeRow=`<tr>
    <td class="mono">${esc(STRATEGY1_DISPLAY_NAME)}</td>
    <td>XRPUSDT</td>
    <td>${esc(st.strategy_version||"1.0")}</td>
    <td><span class="badge ${st.running?'badge-mint':data.startup?.ready?'badge-muted':'badge-rose'}">${data.settings?.mode==="PAPER"?(st.running?"PAPER · SIMULATING":"PAPER · OFF"):st.running?'SIGNALS ACTIVE':data.startup?.status||'STOPPED'}</span></td>
    <td class="mono">15m</td>
    <td class="mono">${st.last_processed_timestamp?new Date(st.last_processed_timestamp).toLocaleString():"—"}</td>
    <td class="text-[11px] text-amber-200">${errCell}</td>
  </tr>`;
  const s2=strategy2;
  const s2Badge=s2?(s2.running?(s2.entries_paused?"PAUSED":"ACTIVE"):"STOPPED"):"NOT INITIALIZED";
  const s2BadgeCls=s2?(s2.running?(s2.entries_paused?"badge-amber":"badge-mint"):"badge-muted"):"badge-amber";
  const s2Mode=s2?(s2.live_confirmed&&s2.stop_unvalidated_ack?"LIVE-CONFIRMED":"PAPER/READ-ONLY"):"GATED";
  const s2Row=`<tr>
    <td class="mono">Strategy 2: Friday 24h Long</td>
    <td>${esc(s2?.symbol||"XRPUSDT")}</td>
    <td>1.0</td>
    <td><span class="badge ${s2BadgeCls}">${esc(s2Badge)}</span> <span class="badge badge-muted ml-1">${esc(s2Mode)}</span></td>
    <td class="mono">${esc(s2?.timeframe||"1h")}</td>
    <td class="mono">${esc(s2?.last_signal_week||"—")}</td>
    <td class="text-[11px] text-amber-200">${esc(s2?.error||(s2?"Tradeable runtime (15% stop; LIVE requires confirmation flags).":"Awaiting startup preflight / initialization."))}</td>
  </tr>`;
  const researchRows=researchStrategies.map(strategy=>`<tr>
    <td class="mono">${esc(strategy.name||strategy.strategy_id)}</td>
    <td>${esc(strategy.symbol||"—")}</td>
    <td>${esc(strategy.version||"—")}</td>
    <td><span class="badge badge-amber">OFFLINE BACKTEST</span></td>
    <td class="mono">${esc(strategy.timeframe||"—")}</td>
    <td class="mono">—</td>
    <td class="text-[11px] text-slate-400">CSV comparison tool inside Strategy 2 tab (does not submit orders).</td>
  </tr>`).join("");
  body.innerHTML=activeRow+s2Row+researchRows;
}
function renderResearchStrategyCards(){
  const root=$("researchStrategyCards"); if(!root)return;
  const s2=strategy2;
  const s2Running=s2?.running===true;
  const s2Paused=s2?.entries_paused===true;
  const s2HasPos=!!(s2?.position&&s2.position.active);
  const s2Label=!s2?"NOT INITIALIZED":s2Running?(s2Paused?"PAUSED":"ACTIVE"):"STOPPED";
  const s2Cls=!s2?"badge-amber":s2Running?(s2Paused?"badge-amber":"badge-mint"):"badge-muted";
  const s2Gate=s2?(s2.live_confirmed&&s2.stop_unvalidated_ack?"LIVE confirmation flags set":"LIVE requires STRATEGY2_LIVE_CONFIRMATION & STRATEGY2_STOP_UNVALIDATED_ACK"):"Awaiting startup initialization (check System Health gates)";
  root.innerHTML=`<article class="glass p-3 border border-neon-cyan/30">
    <div class="flex items-start justify-between gap-2">
      <div><p class="label text-neon-cyan">STRATEGY 2 · 1H RUNTIME</p><p class="font-bold">Strategy 2: Friday 24h Long</p></div>
      <span class="badge ${s2Cls}">${esc(s2Label)}</span>
    </div>
    <p class="text-xs text-slate-300 mt-2">XRPUSDT · 1h · Friday 19:00 UTC signal · 15% stop · +4% &amp; fill+1h partials · 24h exit</p>
    <p class="text-[11px] text-slate-400 mt-1">Last week: ${esc(s2?.last_signal_week||"—")} · Position: ${s2HasPos?"LONG "+fmt(s2.position.remaining_qty,4):"FLAT"} · ${esc(s2Gate)}</p>
  </article>`;
}
function renderStrategy2(){
  const badge=$("s2ModeBadge"), st=$("s2Status"), err=$("s2Error"),
        week=$("s2LastWeek"), next=$("s2NextSignal"), pos=$("s2PositionSummary"),
        startBtn=$("s2Start"), stopBtn=$("s2Stop"), note=$("s2ControlNote");
  if(!badge) return;
  if(!strategy2){
    badge.textContent="NOT INITIALIZED";
    badge.className="badge badge-muted";
    if(st) st.textContent="—";
    if(err) err.textContent="";
    if(week) week.textContent="—";
    if(next) next.textContent="—";
    if(pos) pos.textContent="—";
    if(startBtn) startBtn.disabled=true;
    if(stopBtn) stopBtn.disabled=true;
    return;
  }
  const running=strategy2.running===true;
  const paused=strategy2.entries_paused===true;
  const hasPos=!!(strategy2.position && strategy2.position.active);
  const mode=strategy2.live_confirmed?"LIVE-CONFIRMED":"PAPER/READ-ONLY";
  badge.textContent=running?(paused?"PAUSED":"ACTIVE"):"STOPPED";
  badge.className="badge "+(running?(paused?"badge-amber":"badge-mint"):"badge-muted");
  if(st) st.textContent=mode+" · "+strategy2.symbol+" · "+strategy2.timeframe;
  if(err) err.textContent=strategy2.error||"";
  if(week) week.textContent=strategy2.last_signal_week||"—";
  if(next) next.textContent=strategy2.next_signal_at_ms
    ? new Date(strategy2.next_signal_at_ms).toUTCString().replace(" GMT"," UTC")
    : "—";
  if(pos) pos.textContent=hasPos
    ? `LONG ${fmt(strategy2.position.remaining_qty,4)} / orig ${fmt(strategy2.position.original_qty,4)} `+
      `@ ${fmt(strategy2.position.entry_price,4)} · stop ${fmt(strategy2.position.stop_price,4)} · `+
      `P1 ${strategy2.position.partial_1_done?"done":"pending"} · P2 ${strategy2.position.partial_2_done?"done":"pending"}`
    : "FLAT";
  if(startBtn) startBtn.disabled = running && !paused;
  if(stopBtn) stopBtn.disabled = !running && !hasPos;
  if(note) note.textContent = !strategy2.live_confirmed
    ? "Currently NOT LIVE-confirmed for Strategy 2. Set STRATEGY2_LIVE_CONFIRMATION=true and STRATEGY2_STOP_UNVALIDATED_ACK=true to arm."
    : strategy2.stop_unvalidated_ack
      ? "LIVE confirmation flags are set."
      : "STRATEGY2_LIVE_CONFIRMATION is set, but STRATEGY2_STOP_UNVALIDATED_ACK=true is still required for LIVE.";
}
function renderFridayResearch(){
  const root=$("fridayResearchResult"); if(!root)return;
  const report=fridayResearchReport;
  if(!report){
    root.innerHTML=`<div class="empty">No Strategy 2 research run yet. Upload an hourly OHLC CSV to run the offline comparison.</div>`;
    return;
  }
  const best=report.best_config;
  const configRows=(report.configs||[]).map(result=>`<tr>
    <td>${result.stop_loss_pct==null?"None":fmt(result.stop_loss_pct,0)+"%"}</td>
    <td class="mono">${esc(result.config)}</td>
    <td>${fmt(result.events,0)}</td>
    <td>${fmt(result.trades,0)}</td>
    <td>${fmt(result.total_return_pct,2)}%</td>
    <td>${fmt(result.max_drawdown_pct,2)}%</td>
    <td>${fmt(result.event_win_rate_pct,1)}%</td>
  </tr>`).join("");
  root.innerHTML=`<div class="glass p-3 text-xs">
    <p class="font-bold text-slate-100">Run ${esc(report.run_id)} · ${fmt(report.bars,0)} hourly bars · ${fmt(report.complete_events,0)} complete events</p>
    <p class="text-slate-400 mt-1">${fmt(report.skipped_incomplete_windows,0)} incomplete Friday window(s) skipped · CSV SHA-256 ${esc(report.data_hash)}</p>
    ${best?`<p class="mt-2">Top configuration: <span class="font-bold">${best.stop_loss_pct==null?"No stop":fmt(best.stop_loss_pct,0)+"% stop"} · ${esc(best.config)}</span> · return ${fmt(best.total_return_pct,2)}% · max drawdown ${fmt(best.max_drawdown_pct,2)}%</p>`:`<p class="mt-2">No complete Friday 19:00 UTC 24-hour windows were found in this CSV.</p>`}
  </div>
  ${configRows?`<div class="table-wrapper rounded border border-white/5"><table class="w-full text-xs"><thead><tr><th>Stop</th><th>Configuration</th><th>Events</th><th>Trades</th><th>Total return</th><th>Max drawdown</th><th>Event win rate</th></tr></thead><tbody>${configRows}</tbody></table></div>`:""}
  <p class="text-[11px] text-slate-500">Offline historical simulation only. It does not submit orders or represent live/PAPER trading. Assumptions: ${esc(JSON.stringify(report.assumptions||{}))}</p>`;
}
async function runFridayResearch(){
  const input=$("fridayCsvInput"), button=$("runFridayResearch");
  const file=input?.files?.[0];
  if(!file){toast("Choose an hourly OHLC CSV first.");return;}
  if(file.size>10_000_000){toast("CSV exceeds the 10 MB limit.");return;}
  if(button){button.disabled=true;button.textContent="RUNNING…";}
  try{
    const csv=await file.text();
    const response=await fetchJSON("/api/research/friday/run",{
      method:"POST",headers:{"Content-Type":"text/csv"},body:csv
    });
    fridayResearchReport=response.report;
    renderFridayResearch();
    toast("Strategy 2 offline backtest completed.",true);
  }catch(e){
    toast("Strategy 2 backtest failed: "+(e.message||e));
  }finally{
    if(button){button.disabled=false;button.textContent="RUN STRATEGY 2 BACKTEST";}
  }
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
  const attrRoot=$("attributionPanel");
  if(attrRoot){
    const strats=(attributionPayload&&attributionPayload.strategies)||{};
    const entries=Object.entries(strats);
    attrRoot.innerHTML=entries.length?entries.map(([sid,s])=>`<div class="glass p-3 text-xs"><div class="flex justify-between"><span class="font-bold mono">${esc(sid)}</span><span class="badge ${Number(s.net_pnl)>=0?'badge-mint':'badge-rose'}">$${fmt(s.net_pnl,2)}</span></div><div class="grid grid-cols-2 md:grid-cols-4 gap-2 mt-2 mono"><span>Trades ${fmt(s.trades,0)}</span><span>WR ${fmt(s.win_rate_pct,1)}%</span><span>DD ${fmt(s.max_drawdown_pct,2)}%</span><span>PF ${s.profit_factor==null?"—":fmt(s.profit_factor,2)}</span><span>Fees $${fmt(s.fees_usdt,4)}</span><span>Funding $${fmt(s.funding_usdt,4)}</span><span>Slip ${s.avg_slippage_bps==null?"—":fmt(s.avg_slippage_bps,2)+" bps"}</span><span>Exp $${fmt(s.expectancy,2)}</span></div></div>`).join(""):`<div class="glass p-3 text-xs text-slate-400">No closed trades yet for per-strategy attribution.</div>`;
  }
  root.innerHTML=`<div class="empty">Loading history…</div>`;
  try{
    const j=await fetchJSON("/api/aetherforge/trades");
    const trades=j.trades||[];     if(!trades.length){ root.innerHTML=`<div class="empty">No verified trades are recorded yet. Account and PnL details are shown only when exchange account reads succeed.</div>`; return; }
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
    if(r.available===false){
      root.innerHTML=`<div class="glass p-4"><p class="label">Paper Account</p><p class="mono font-bold text-lg">Unavailable</p><p class="text-xs text-slate-500">${esc(r.reason||"No paper account is running.")}</p></div><div class="glass p-4"><p class="label">Risk Limits</p><p class="mono font-bold">${fmt(lim.risk_per_trade,3)} (${(Number(lim.risk_per_trade)*100).toFixed(1)}%)</p><p class="text-xs text-slate-500">Daily loss ${fmt(lim.daily_loss_limit,3)} · max notional $${fmt(lim.max_notional_usdt,0)}</p></div><div class="glass p-4"><p class="label">Simulation</p><p class="mono font-bold">DISABLED</p><p class="text-xs text-slate-500">No paper positions, PnL, or trades are being reported.</p></div>`;
      return;
    }
    root.innerHTML=`<div class="glass p-4"><p class="label">Daily PnL</p><p class="mono font-bold text-lg ${Number(r.daily_pnl)<0?'down':'up'}">${Number(r.daily_pnl)>=0?"+":""}$${fmt(r.daily_pnl,2)}</p><p class="text-xs text-slate-500">limit ${fmt(lim.daily_loss_limit,3)} · equity $${fmt(r.equity,2)}</p></div><div class="glass p-4"><p class="label">Open Positions</p><p class="mono font-bold text-lg">${r.open_positions ?? "0"} / 1</p><p class="text-xs text-slate-500">max 1 · notional $${fmt(r.gross_notional,2)} / $${fmt(lim.max_notional_usdt,0)}</p></div><div class="glass p-4"><p class="label">Risk Per Trade</p><p class="mono font-bold">${fmt(lim.risk_per_trade,3)} (${(Number(lim.risk_per_trade)*100).toFixed(1)}%)</p><p class="text-xs text-slate-500">max notional $${fmt(lim.max_notional_usdt,0)} · trades today ${r.daily_trades||0}/${lim.max_daily_trades||20}</p></div>`;
  }catch(e){ root.innerHTML=`<div class="empty">Risk unavailable: ${esc(e.message||e)}</div>`;}
}
async function renderHealthSync(){
  const gateRoot=$("gateChecklist");
  if(gateRoot && gateChecklist && Array.isArray(gateChecklist.gates)){
    gateRoot.innerHTML=gateChecklist.gates.map(g=>`<div class="glass p-3 flex justify-between items-center gap-2 text-xs"><div><p class="font-bold mono">${esc(g.gate)}</p><p class="text-[10px] text-slate-400">${esc(g.detail||"")}</p></div><span class="badge ${g.ok?'badge-mint':'badge-amber'}">${esc(String(g.value??(g.ok?"OK":"BLOCKED")))}</span></div>`).join("");
  }
  const metricsRoot=$("metricsPanel");
  if(metricsRoot && metricsPayload){
    const c=metricsPayload.clock||{}; const rl=metricsPayload.rate_limiter||{}; const ws=metricsPayload.streams||{};
    const m=metricsPayload.metrics||{}; const lat=(m.distributions&&m.distributions.api_latency_ms)||{};
    metricsRoot.innerHTML=`Clock drift: ${c.synced?c.offset_ms+"ms":"not synced"} · Weight: ${rl.used_weight_1m??0}/${rl.weight_limit_1m??2400} · Breaker: ${rl.breaker_open?"OPEN":"CLOSED"} · Streams: ${ws.backend||"rest_fallback"} (${ws.connected?"connected":"polling"}) · API avg/p95: ${lat.avg??"—"}/${lat.p95??"—"} ms · Uptime: ${m.uptime_seconds??0}s`;
  }
  const root=$("healthGrid"); if(!root)return;
  if(!aether){ root.innerHTML=`<div class="empty">Syncing health…</div>`; return; }
  const isPaper=(data?.settings?.mode||"PAPER")==="PAPER";
  const account=isPaper?data?.paper_account:data?.account_real;
  const accOk=account?.ok===true;
  const startup=data?.startup||{};
  const updated=Number(aether.market?.last_update_ms||0);
  const updateText=updated?new Date(updated).toLocaleString():"No market refresh recorded";
  const marketErrors=Object.entries(aether.market?.errors||{}).map(([key,value])=>`${key}: ${value}`).join("; ");
  const riskState=aether.runtime?.new_entries_halted?"BLOCKED":data.live_trading_enabled?"ARMED":"OFF";
  const mode=data.settings?.mode||"PAPER";
  const orderState=data.live_trading_enabled?"LIVE READY":mode==="PAPER"?(data.strategy?.running?"PAPER ACTIVE":"PAPER OFF"):"BLOCKED";
  const items=[["Backend",startup.ready?"HEALTHY":"READ-ONLY"],["Database",data?.runtime?"READY":"UNAVAILABLE"],["Account",isPaper?(accOk?"VIRTUAL":"UNAVAILABLE"):(accOk?"CONNECTED":"DISCONNECTED")],["Market Data",aether.market?.healthy?"HEALTHY":"STALE"],["Market Feed Updated",updateText],["Market Feed Errors",marketErrors||"None reported"],["Order Execution",orderState],["Signal Processing",data.strategy_status?.signals||"OFF"],["Positions",isPaper?(accOk?"VIRTUAL":"UNAVAILABLE"):(accOk?"CONNECTED":"UNAVAILABLE")],["Reconciliation",aether.recon?.healthy?"HEALTHY":"WARNING"],["Last Successful Sync",syncDiagnostics.lastSuccessfulAt?new Date(syncDiagnostics.lastSuccessfulAt).toLocaleString():"Never"],["Sync Status",syncDiagnostics.state],["Sync Retries",String(syncDiagnostics.retries)],["Account Lease",data?.runtime?.trading_enabled?"GATE OPEN":"GATE CLOSED"],["Risk Engine",riskState]];
  const mint=new Set(["HEALTHY","ARMED","CONNECTED","READY","ISOLATED","VIRTUAL","ACTIVE","GATE OPEN"]);
  const amber=new Set(["WARNING","STALE","BLOCKED","GATE CLOSED","PAPER OFF","OFF","READ-ONLY","DEGRADED"]);
  const clay=new Set(["DISCONNECTED","UNAVAILABLE","ERROR"]);
  root.innerHTML=items.map(([k,v])=>{
    const value=String(v);
    const badge=mint.has(value)||value==="PAPER ACTIVE"?"badge-mint":amber.has(value)?"badge-amber":clay.has(value)?"badge-rose":"badge-muted";
    return `<div class="glass p-3 flex justify-between items-center gap-3"><span class="text-sm">${k}</span><span class="badge ${badge}">${esc(value)}</span></div>`;
  }).join("");
}
function _fmtTs(ts){
  if(ts==null||ts==="") return "Time unavailable";
  const n=Number(ts);
  if(Number.isFinite(n)&&n>0){
    if(n>1e12) return new Date(n).toLocaleString();
    return new Date(n*1000).toLocaleString();
  }
  const d=new Date(ts);
  return isNaN(d.getTime())?"Time unavailable":d.toLocaleString();
}
function renderErrorCenter(){
  const root=$("errorCenter"); if(!root)return;
  const items=[...errorIssues];
  if(syncDiagnostics.lastError)items.unshift({
    event_type:"UI_SYNC_FAILURE",timestamp:syncDiagnostics.lastError.at,
    cause:syncDiagnostics.lastError.message,
    suggested_action:"Check backend/API availability and market-data connectivity, then retry Sync."
  });
  if(!items.length){
    root.innerHTML=`<div class="glass p-4 text-sm text-neon-mint">No recent persisted errors or sync failures.</div>`;
    return;
  }
  root.innerHTML=items.slice(0,40).map(issue=>{
    const time=_fmtTs(issue.timestamp);
    return `<article class="glass p-3 border border-neon-amber/20"><div class="flex flex-wrap justify-between gap-2"><span class="badge badge-amber">${esc(issue.event_type||"ERROR")}</span><span class="mono text-[10px] text-slate-400">${esc(time)}</span></div><p class="text-sm mt-2">${esc(issue.cause||"No cause details were recorded.")}</p><p class="text-xs text-neon-cyan mt-2">Suggested action: ${esc(issue.suggested_action||"Review the system event and verify service health.")}</p></article>`;
  }).join("");
}
function renderLiveConsole(){
  const root=$("liveConsoleList"); if(!root)return; const items=Array.isArray(data.live_console)? data.live_console:[]; if(!items.length){ root.innerHTML=`<div class="empty">No live events yet.</div>`; return; } root.innerHTML=items.slice(-8).reverse().map(e=>`<div class="console-entry"><div class="meta"><span class="badge badge-cyan">${esc((e.event_type||"").toUpperCase())}</span><span class="mono text-[10px]">${esc(e.timestamp||"")}</span></div><div class="msg">${esc(e.message||"")}</div></div>`).join("");
}
function renderChart(){
  const canvas=$("mainChart"); if(!canvas||!data)return;
  const ctx=canvas.getContext("2d"); if(!ctx)return;
  const rect=canvas.getBoundingClientRect();
  const dpr=Math.min(window.devicePixelRatio||1,2);
  const w=Math.max(1,Math.floor(rect.width||canvas.clientWidth||600));
  const h=Math.max(1,Math.floor(rect.height||280));
  canvas.width=Math.floor(w*dpr); canvas.height=Math.floor(h*dpr);
  ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,w,h);
  ctx.fillStyle="#101110"; ctx.fillRect(0,0,w,h);
  ctx.strokeStyle="rgba(220,228,221,0.08)"; for(let i=1;i<4;i++){ctx.beginPath();ctx.moveTo(0,h*i/4);ctx.lineTo(w,h*i/4);ctx.stroke();}
  const candles=(chartPayload&&Array.isArray(chartPayload.candles))?chartPayload.candles:[];
  if(!candles.length){
    ctx.fillStyle="#858e88"; ctx.font="12px Inter"; ctx.fillText("Waiting for live Futures klines…",16,24);
    if(tickers && tickers["XRPUSDT"]?.price) { ctx.fillStyle="#8bcf9b"; ctx.font="bold 13px JetBrains Mono"; ctx.fillText("XRP $"+fmt(tickers["XRPUSDT"].price,4)+" · "+fmt(tickers["XRPUSDT"].change_pct,2)+"%",16,44); }
    if($("chartHud"))$("chartHud").textContent=`${currentTf} · ${data.strategy_status?.signals||"SIGNALS OFF"} · ${data.strategy_status?.execution||"EXECUTION OFF"}`;
    return;
  }
  const padL=8, padR=62, padT=20, padB=18;
  const pw=Math.max(10,w-padL-padR), ph=Math.max(10,h-padT-padB);
  const lo=Math.min(...candles.map(c=>c.l)), hi=Math.max(...candles.map(c=>c.h));
  const span=Math.max(hi-lo,1e-6);
  const yFor=p=>padT+((hi-p)/span)*ph;
  const step=pw/candles.length;
  const bodyW=Math.max(2,Math.floor(step*0.68));
  candles.forEach((c,i)=>{
    const cx=padL+i*step+step/2;
    const up=c.c>=c.o;
    ctx.strokeStyle=up?"#56d48b":"#cf975e";
    ctx.fillStyle=up?"#56d48b":"#cf975e";
    ctx.beginPath(); ctx.moveTo(cx,yFor(c.h)); ctx.lineTo(cx,yFor(c.l)); ctx.stroke();
    const yO=yFor(c.o), yC=yFor(c.c);
    const top=Math.min(yO,yC), bh=Math.max(1,Math.abs(yC-yO));
    ctx.fillRect(cx-bodyW/2,top,bodyW,bh);
  });
  const markers=(chartPayload&&Array.isArray(chartPayload.markers))?chartPayload.markers:[];
  markers.forEach(m=>{
    if(!m.entry||m.entry<lo||m.entry>hi) return;
    const y=yFor(m.entry);
    ctx.strokeStyle=m.side==="LONG"?"rgba(86,212,139,0.5)":"rgba(207,151,94,0.5)";
    ctx.setLineDash([4,4]); ctx.beginPath(); ctx.moveTo(padL,y); ctx.lineTo(w-padR,y); ctx.stroke(); ctx.setLineDash([]);
    ctx.fillStyle=m.side==="LONG"?"#56d48b":"#cf975e";
    ctx.font="10px JetBrains Mono";
    ctx.fillText(`${m.strategy_id==="FRIDAY_24H_LONG"?"S2":"S1"} ${m.side}`,padL+4,Math.max(12,y-3));
  });
  ctx.fillStyle="#b2b9b3"; ctx.font="10px JetBrains Mono";
  ctx.fillText(fmt(hi,4),w-padR+4,padT+8);
  ctx.fillText(fmt((hi+lo)/2,4),w-padR+4,padT+ph/2+4);
  ctx.fillText(fmt(lo,4),w-padR+4,padT+ph);
  const last=candles[candles.length-1];
  if($("chartHud"))$("chartHud").textContent=`XRPUSDT · ${currentTf} · O ${fmt(last.o,4)} H ${fmt(last.h,4)} L ${fmt(last.l,4)} C ${fmt(last.c,4)} · ${candles.length} bars · ${markers.length} trade marker(s)`;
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
      if(v==="errors") renderErrorCenter();
      if(v==="ai") renderAI();
      if(v==="markets") renderMarkets();
      if(v==="strategies") renderStrategies();
      if(v==="strategy2") renderStrategy2();
      if(v==="positions") renderPositions();
    });
  });
  const strategy2Nav=$("navStrategy2");
  ["openStrategy2","openStrategy2FromStrategies"].forEach(id=>{
    const button=$(id);
    if(button&&strategy2Nav)button.addEventListener("click",()=>strategy2Nav.click());
  });
}
function setupTf(){
  const bar=$("tfBar"); if(!bar)return; bar.innerHTML=TFS.map(tf=>`<button class="tf-btn ${tf===currentTf?'active':''}" data-tf="${tf}">${tf.toUpperCase()}</button>`).join(""); bar.querySelectorAll(".tf-btn").forEach(b=>b.addEventListener("click",async()=>{currentTf=b.dataset.tf; setupTf(); try{const j=await fetchJSON(`/api/chart/klines?symbol=XRPUSDT&interval=${encodeURIComponent(currentTf)}&limit=90`); if(j.ok) chartPayload=j;}catch(e){} renderChart(); toast("Timeframe "+currentTf.toUpperCase(), true);}));
}
async function toggleLive(){
  const enabled=!(data&&data.live_trading_enabled); const btn=$("btnToggleLiveTrading"); if(btn)btn.disabled=true;
  try{ const r=await fetchJSON("/api/trading/live",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled})}); toast(r.message||"Updated", true); await loadData(); }catch(e){ toast("Control failed: "+(e.message||e)); }finally{ if(btn)btn.disabled=false; }
}
async function haltEntries(){
  if(!confirm("Halt all new entries? Trading remains blocked until operator review and restart."))return;
  const btn=$("btnKill"); if(btn)btn.disabled=true;
  try{ const r=await fetchJSON("/aetherforge/kill",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}); toast(r.halted?"New entries HALTED":"Halted: "+r.halted, true); await loadData(false); }catch(e){ toast(e.message); }finally{ if(btn)btn.disabled=false; }
}
async function startStrategy(sym, stratId){
  if(!strategyStates[sym]) strategyStates[sym]={};
  strategyStates[sym].loading=true; renderCoinCards();
  try{ const r=await fetchJSON("/api/strategy/start",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({symbol:sym,strategy_id:stratId})}); toast(r.message||"Resumed from persisted state", true); }catch(e){ toast("Resume failed: "+e.message); }
  strategyStates[sym].loading=false; await loadData(false);
}
async function stopStrategy(sym){
  if(!strategyStates[sym]) strategyStates[sym]={};
  strategyStates[sym].loading=true; renderCoinCards();
  try{ const r=await fetchJSON("/api/strategy/stop",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({symbol:sym})}); toast(r.message||"Stopped", true); }catch(e){ toast("Stop failed: "+e.message); }
  strategyStates[sym].loading=false; await loadData(false);
}
function boot(){
  setupNav(); setupTf();
  if($("refreshBtn"))$("refreshBtn").addEventListener("click",()=>loadData(true));
  if($("btnToggleLiveTrading"))$("btnToggleLiveTrading").addEventListener("click",toggleLive);
  if($("btnKill"))$("btnKill").addEventListener("click",haltEntries);
  if($("orderRefresh"))$("orderRefresh").addEventListener("click",renderOrders);
  if($("orderSym"))$("orderSym").addEventListener("change",renderOrders);
  if($("runFridayResearch"))$("runFridayResearch").addEventListener("click",runFridayResearch);
  if($("s2Start")) $("s2Start").addEventListener("click", async () => {
    if(!confirm("Resume Strategy 2 entries? (LIVE requires confirmation flags)")) return;
    try{
      const r=await fetchJSON("/api/strategy2/start",{
        method:"POST",headers:{"Content-Type":"application/json"},body:"{}"
      });
      toast(r.message||"Strategy 2 started", true);
    }catch(e){ toast("S2 start failed: "+(e.message||e)); }
    loadData(true);
  });
  if($("s2Stop")) $("s2Stop").addEventListener("click", async () => {
    if(!confirm("Pause new Strategy 2 entries? Open position protection remains active.")) return;
    try{
      const r=await fetchJSON("/api/strategy2/stop",{
        method:"POST",headers:{"Content-Type":"application/json"},body:"{}"
      });
      toast(r.message||"Strategy 2 paused", true);
    }catch(e){ toast("S2 stop failed: "+(e.message||e)); }
    loadData(true);
  });
  document.addEventListener("click",event=>{
    const error=event.target instanceof Element?event.target.closest(".strat-error"):null;
    if(error)alert(error.dataset.full||"");
  });
  loadData(false);
  setInterval(()=>{ if(document.visibilityState==="visible" && !_refreshing) loadData(false); },10000);
  document.addEventListener("visibilitychange",()=>{ if(document.visibilityState==="visible") loadData(false); });
  window.addEventListener("online",()=>loadData(false));
}
if(document.readyState==="loading") document.addEventListener("DOMContentLoaded",boot); else boot();
