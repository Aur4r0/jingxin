/* 页面监控仅 GET 当前页面；不触发交易所同步或执行策略。 */
(function(){
  let toolbar,auto,status,error,button,interval=15000;
  let timer,controller,inFlight=false,lastRead=new Date(),failed=false,disposed=false;
  const time=date=>date.toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
  function drawState(){if(!status||!auto)return;status.textContent=`${document.hidden?'后台已暂停':auto.checked?'自动刷新已开启':'自动刷新已关闭'} · 页面读取 ${time(lastRead)}${failed?' · 数据可能已过期':''}`;}
  function markRecordAge(){document.querySelectorAll('[data-record-time]').forEach(el=>{const date=new Date(el.dataset.recordTime);if(!Number.isFinite(date.getTime()))return;const old=Date.now()-date.getTime()>10*60*1000;el.classList.toggle('monitor-old',old);el.title=old?'该记录超过 10 分钟未更新，请检查账户配置和后台同步。':'记录时间（北京时间）';el.textContent=date.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+(old?' · 较旧':'');});}
  async function refreshRuntime(){
    if(!toolbar)return;
    let node=document.getElementById('runtimeNotice');
    if(!node){node=document.createElement('div');node.id='runtimeNotice';node.className='pp-runtime-banner';node.setAttribute('role','status');toolbar.after(node);}
    const labelOf=name=>name==='positions'?'持仓同步':name==='fills'?'成交同步':name.startsWith('protection:')?'订单保护':'账户余额';
    const esc=s=>String(s??'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
    const shortTime=ts=>{try{return new Date(ts).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false,hour:'2-digit',minute:'2-digit'});}catch(_){return '';}};
    try{
      const response=await fetch('/api/runtime/status',{credentials:'same-origin',cache:'no-store'});
      if(!response.ok)throw Error();
      const data=await response.json();
      const failures=Object.entries(data).filter(([,v])=>!v.ok);
      node.hidden=!failures.length;
      if(!failures.length){node.innerHTML='';return;}
      const wasOpen=!!node.querySelector('details[open]');
      const names=failures.map(([k])=>labelOf(k));
      const summaryText=failures.length===1?`${names[0]}异常：${failures[0][1].message}`:`${failures.length} 项后台同步待处理（${names.join('、')}）`;
      const items=failures.map(([k,v])=>`<li><span class="pp-rt-tag">${esc(labelOf(k))}</span><span class="pp-rt-msg">${esc(v.message)}</span><time class="pp-rt-time">${esc(shortTime(v.checked_at))}</time></li>`).join('');
      node.innerHTML=`<details class="pp-rt-details"${wasOpen?' open':''}><summary><span class="pp-rt-dot" aria-hidden="true"></span><span class="pp-rt-summary">${esc(summaryText)}</span><span class="pp-rt-actions"><a href="/settings" class="pp-rt-link" onclick="event.stopPropagation()">检查配置</a><span class="pp-rt-toggle">详情</span></span></summary><ul class="pp-rt-list">${items}</ul></details>`;
      document.querySelectorAll('[data-runtime-fallback]').forEach(el=>{el.hidden=true;});
    }catch(_){
      node.hidden=false;
      node.innerHTML='<div class="pp-rt-simple"><span class="pp-rt-dot" aria-hidden="true"></span><span>运行状态暂时无法读取，请检查登录或网络。</span></div>';
    }
  }
  function drawChart(){if(window.renderTradeChart)window.renderTradeChart();const node=document.getElementById('monitorChartData');if(!node || !window.renderOverviewChart)return;const data=JSON.parse(node.textContent).map(d=>({time:d.time || d.timestamp+(d.timestamp.endsWith('Z')?'':'Z'),equity:d.equity ?? d.total_equity}));renderOverviewChart(data);}
  function schedule(){clearTimeout(timer);if(!disposed && auto && auto.checked && !document.hidden)timer=setTimeout(()=>refresh(false),interval);}
  function busy(){const hasSelection=typeof window!=='undefined'&&typeof window.getSelection==='function'&&String(window.getSelection()||'').trim().length>0;return hasSelection || !!document.querySelector('dialog[open],.modal.show,.jx-inspector.is-open,#monitorContent button[data-orig-text]:disabled,#syncFills:disabled,#syncBtn:disabled,#monitorContent details.jx-position-record[open],#monitorContent details.jx-log-record[open],#monitorContent details.jx-note[open],#monitorContent details.tdb-fill[open],#monitorContent details.tdb-method[open],#monitorContent details.tdb-legacy-record[open]') || document.querySelector('#monitorContent')?.contains(document.activeElement);}
  async function refresh(manual=false){
    if(disposed || !toolbar || inFlight || document.hidden || (!manual && busy())){schedule();return;}
    clearTimeout(timer);
    inFlight=true;button.disabled=true;status.textContent='正在读取最新页面数据…';
    const request=new AbortController();controller=request;
    let timedOut=false;const timeout=setTimeout(()=>{timedOut=true;request.abort();},12000);
    try{
      const response=await fetch(location.pathname+location.search,{credentials:'same-origin',cache:'no-store',signal:request.signal});
      if(disposed || document.hidden || (request.signal.aborted && !timedOut))return;
      if(timedOut)throw new Error('读取超时。');
      if(response.status===401 || new URL(response.url).pathname==='/login'){auto.checked=false;throw new Error('登录已失效，请重新登录后刷新。');}
      if(!response.ok)throw new Error(`服务返回 ${response.status}，请稍后重试。`);
      const html=await response.text();
      if(disposed || document.hidden || (request.signal.aborted && !timedOut))return;
      if(timedOut)throw new Error('读取超时。');
      const doc=new DOMParser().parseFromString(html,'text/html');const next=doc.getElementById('monitorContent');if(!next)throw new Error('页面内容不完整，请稍后重试。');
      const chartData=next.querySelector('#monitorChartData');if(chartData)JSON.parse(chartData.textContent);
      // 请求期间用户打开了详情或准备操作时，不替换其正在查看的内容。
      if(busy())return;
      if(window.disposeOverviewChart)window.disposeOverviewChart();
      const monitorEl=document.getElementById('monitorContent');
      const prevMetrics=new Map();
      if(monitorEl && typeof monitorEl.querySelectorAll==='function'){
        monitorEl.querySelectorAll('[data-metric-key]').forEach(el=>{
          const key=el.dataset && el.dataset.metricKey;
          if(key)prevMetrics.set(key,(el.textContent||'').trim());
        });
      }
      monitorEl.replaceChildren(...next.childNodes);
      if(prevMetrics.size && monitorEl && typeof monitorEl.querySelectorAll==='function'){
        monitorEl.querySelectorAll('[data-metric-key]').forEach(el=>{
          const key=el.dataset && el.dataset.metricKey;
          if(!key || !prevMetrics.has(key))return;
          const nextText=(el.textContent||'').trim();
          if(prevMetrics.get(key)!==nextText){
            el.classList.remove('jx-metric-pulse');
            el.classList.add('jx-metric-pulse');
            setTimeout(()=>{if(el.classList)el.classList.remove('jx-metric-pulse');},650);
          }
        });
      }
      if(typeof window.initSegmentedControls==='function')window.initSegmentedControls();
      if(typeof window.refreshSystemConfigReadOnly==='function')window.refreshSystemConfigReadOnly();
      else if(typeof window.syncEnvironmentBadges==='function')window.syncEnvironmentBadges();
      refreshRuntime();lastRead=new Date();failed=false;error.hidden=true;markRecordAge();
      try{drawChart();}catch(_){error.hidden=false;error.textContent='页面数据已更新，图表暂时不可用，请刷新重试。';}
    }catch(e){if(disposed || document.hidden || (request.signal.aborted && !timedOut))return;failed=true;error.hidden=false;error.textContent=(timedOut?'读取超时。':e.message)+' 已保留上次页面数据。';}
    finally{clearTimeout(timeout);if(controller===request){controller=null;inFlight=false;}if(button)button.disabled=false;drawState();schedule();}
  }
  const onRefreshClick=()=>refresh(true);
  const onAutoChange=()=>{if(!auto)return;try{localStorage.setItem('monitor-auto',auto.checked?'on':'off');}catch(_){}drawState();schedule();};
  function bind(){
    clearTimeout(timer);
    if(controller){controller.abort();controller=null;}
    inFlight=false;
    if(button && typeof button.removeEventListener==='function')button.removeEventListener('click',onRefreshClick);
    if(auto && typeof auto.removeEventListener==='function')auto.removeEventListener('change',onAutoChange);
    toolbar=document.querySelector('[data-monitor-interval]');
    if(!toolbar){auto=status=error=button=null;return false;}
    auto=document.getElementById('monitorAuto');
    status=document.getElementById('monitorStatus');
    error=document.getElementById('monitorError');
    button=document.getElementById('monitorRefresh');
    interval=Number(toolbar.dataset.monitorInterval)*1000;
    disposed=false;lastRead=new Date();failed=false;
    try{auto.checked=localStorage.getItem('monitor-auto')!=='off';}catch(_){}
    button.addEventListener('click',onRefreshClick);
    auto.addEventListener('change',onAutoChange);
    try{drawChart();}catch(_){error.hidden=false;error.textContent='图表暂时不可用，请检查网络后刷新。';}
    markRecordAge();drawState();schedule();
    if(typeof document.createElement==='function')refreshRuntime();
    return true;
  }
  window.refreshMonitor=()=>refresh(true);
  window.rebindMonitor=bind;
  document.addEventListener('visibilitychange',()=>{clearTimeout(timer);if(document.hidden)controller?.abort();drawState();if(!document.hidden && auto && auto.checked)refresh(false);});
  window.addEventListener('pagehide',()=>{disposed=true;clearTimeout(timer);controller?.abort();});
  // 从浏览器的往返缓存返回时，原脚本不会重新执行。
  window.addEventListener('pageshow',event=>{if(!event.persisted)return;disposed=false;markRecordAge();drawState();if(auto && auto.checked && !document.hidden)refresh(false);});
  bind();
})();
