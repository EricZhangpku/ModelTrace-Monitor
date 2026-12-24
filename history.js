let generation=0, pageNumber=1, anchor=0, chosen=new URLSearchParams()
const options=(id,label,pairs,value)=>{
  const control=el(id), prev=value??control.value
  control.innerHTML='<option value="">'+label+'</option>'+pairs.map(([key,text])=>'<option value="'+esc(key)+'">'+esc(text)+'</option>').join('')
  if(pairs.some(([key])=>key===prev))control.value=prev
}
async function fetchJSON(path,opts={}){
 const response=await fetch(path,{headers:auth(),cache:'no-store',...opts})
 if(!response.ok)throw Error('请求失败 · '+response.status)
 return response.json()
}
function clearResults(){
 for(const id of ['csv','json'])el(id).removeAttribute('href')
 for(const id of ['total','chart','chartNote','series','costs'])el(id).textContent=''
 el('events').textContent='正在查询…'
}
async function switchView(view,preset){
 const ticket=++generation
 for(const [name,button] of [['overview','overviewTab'],['history','historyTab'],['experiments','experimentTab']]){
    el(name).hidden=name!==view
    el(button).setAttribute('aria-pressed',name===view)
 }
 window.scrollTo(0,0)
 if(view==='overview'){if(data)overview();return}
 if(view==='history')clearResults()
 const box=el(view==='history'?'events':'archiveList')
 box.textContent='正在读取…'
 try{
    const list=await fetchJSON('/catalog')
    if(ticket!==generation)return
    if(view==='experiments'){renderExperiments(list.experiments);return}
    if(preset)el('searchForm').reset()
    options('experiment','全部实验',list.experiments.map(r=>[r.id,r.project+' · '+date(r.created)+' · '+r.id.slice(0,6)]),preset?.experiment)
    options('target','全部模型',list.configs.map(r=>[groupKey(r),groupKey(r)]),preset?.model)
    options('worker','全部节点',list.workers.map(w=>[w,w]))
    if(preset)el('filter').value=preset.kind||''
    chooseMetric()
    loadPage(1,true)
 }catch(e){if(ticket===generation)box.textContent=e.message}
}
function chooseMetric(){
 const kind=el('filter').value
 el('metric').value=['observed','context_alert'].includes(kind)?'duration':'probability'
}
function parameters(){
 const args=new URLSearchParams()
 const [model,effort]=el('target').value.split(' / ')
 for(const [key,v] of Object.entries({model,effort,kind:el('filter').value,q:el('query').value.trim(),worker:el('worker').value,status:el('status').value,experiment:el('experiment').value})){
    if(v)args.set(key,v)
 }
 for(const id of ['since','until'])if(el(id).value)args.set(id,new Date(el(id).value).getTime()/1000)
 if(args.has('since')&&args.has('until')&&Number(args.get('since'))>=Number(args.get('until')))throw Error('结束时间必须晚于开始时间')
 return args
}
async function loadPage(page=1,reset=false){
 el('batchText').textContent=el('experiment').selectedOptions[0]?.textContent||'全部实验'
 const ticket=++generation
 clearResults()
 try{
    if(reset){chosen=parameters();anchor=0}
    const args=new URLSearchParams(chosen)
    if(anchor)args.set('snapshot',anchor)
    const r=await fetchJSON('/history?'+args+'&page='+page)
    if(ticket!==generation)return
    anchor=r.snapshot;pageNumber=r.page
    const pages=Math.max(1,Math.ceil(r.total/150))
    el('jump').value=r.page;el('jump').max=pages
    el('prev').disabled=r.page===1
    el('last').disabled=el('next').disabled=r.page===pages
    el('pages').textContent='/ '+pages+' 页'
    el('total').textContent=r.total.toLocaleString()+' 条记录'
    el('events').innerHTML=r.jobs.map(eventRow).join('')||'<div class="empty">没有符合条件的记录</div>'
    args.set('snapshot',anchor)
    for(const id of ['csv','json'])el(id).href='/export/'+id+'?'+args
    loadTrend()
    el('costs').textContent=''
    if(el('overhead').open)loadOverhead()
 }catch(e){if(ticket===generation){
    el('events').textContent=e.message;el('chart').textContent=el('chartNote').textContent=el('series').textContent=''
    for(const k of ['prev','next','last'])el(k).disabled=true
 }}
}
let trendId=0
async function loadTrend(){
 const id=++trendId, ticket=generation
 el('chartNote').textContent=el('series').textContent=''
 const metric=el('metric').value
 try{
    const r=await fetchJSON('/trend?'+chosen+'&metric='+metric+'&snapshot='+anchor)
    if(ticket!==generation||id!==trendId)return
    if(!r.points.length){el('chart').innerHTML='<div class="empty">没有可用于此指标的已完成记录</div>';return}
    const percent=['probability','unknown','mismatch'].includes(metric)
    const fmt=v=>percent?pct(v):Number(v.toFixed(2)).toLocaleString()
    let lo=Infinity,hi=-Infinity,max=percent?1:0
    const lines=new Map()
    for(const p of r.points){
        lo=Math.min(lo,p.t);hi=Math.max(hi,p.t);max=Math.max(max,p.value)
        const k=groupKey(p)+(p.bank?" · 库 "+p.bank.slice(0,8):"")
        if(!lines.has(k))lines.set(k,[])
        lines.get(k).push(p)
    }
    const X=t=>hi===lo?520:85+(t-lo)*865/(hi-lo),Y=v=>176-154*v/(max||1)
    let svg='<svg viewBox="0 0 1000 218" role="img" aria-label="各模型结果随时间变化">'
    for(let i=0;i<=4;i++){
        const v=(max||1)*i/4,y=Y(v)
        svg+='<path stroke="#e3eaed" d="M85 '+y+'H950"/><text x="75" y="'+(y+4)+'" text-anchor="end" font-size="12" fill="#536876">'+fmt(v)+'</text>'
    }
    svg+='<g font-size="12" fill="#536876"><text x="85" y="201">'+date(lo)+'</text><text x="950" y="201" text-anchor="end">'+date(hi)+'</text></g>'
    let index=0
    for(const [key,pts] of lines){
        const hue=(163+index++*137)%360,color='hsl('+hue+' 60% 36%)'
        el('series').insertAdjacentHTML('beforeend','<span><b style="color:'+color+'">●</b>'+esc(key)+'</span>')
        svg+='<polyline fill="none" stroke="'+color+'" stroke-width="2" points="'+pts.map(p=>X(p.t)+','+Y(p.value)).join(' ')+'"/>'
        for(const p of pts)svg+='<circle cx="'+X(p.t)+'" cy="'+Y(p.value)+'" r="4" fill="'+color+'"><title>'+esc(key)+' · '+date(p.t)+' · '+fmt(p.value)+' · n='+p.n+'</title></circle>'
    }
    el('chart').innerHTML=svg+'</svg>'
    el('chartNote').textContent='全部匹配的已完成样本按 '+r.width+' 秒分组取均值。悬停查看时间与样本数。'
 }catch(e){if(id===trendId)el('chart').textContent=e.message}
}
function renderExperiments(rows){
 el('archiveList').innerHTML=rows.map(r=>'<section class="panel experiment" data-id="'+esc(r.id)+'"><div class="flex"><h2>'+esc(r.project)+'</h2><b>'+esc(stages[r.stage])+'</b></div><code>'+esc(r.id)+'</code><p>'+date(r.created)+' — '+(r.closed?date(r.closed):'至今')+'</p><p>PID '+esc(r.pid)+' · '+r.total+' 条记录</p>'+(r.context_alerts?'<p class="bad"><strong>答题上下文需复核</strong> · '+number(r.context_alerts)+' 份日志出现 Monitor 工具</p>':'')+(r.note?.includes('short_run_no_final_fingerprint')?'<p>未观察到 Harbor 运行超过 30 分钟，已跳过末轮指纹。</p>':'')+'<button class="action" data-action="overview">查看概览</button> <button class="action primary" data-action="history">查看记录</button></section>').join('')||'<div class="empty">尚无监测记录</div>'
}
el('archiveList').onclick=e=>{
 if(e.target.dataset.action==='overview')selectRun(e.target.closest('section').dataset.id)
 if(e.target.dataset.action==='history')switchView('history',{experiment:e.target.closest('section').dataset.id})
}
el('experimentTab').onclick=el('reloadCatalog').onclick=()=>switchView('experiments')
el('info').onclick=e=>{
 if(e.target.hasAttribute('data-history')){
    el('drawer').close()
    switchView('history',{experiment:data.run?.id,model:selected,kind:e.target.dataset.history})
 }
}
el('searchForm').onsubmit=e=>{e.preventDefault();loadPage(1,true)}
el('searchForm').onchange=e=>{if(e.target.id==='filter')chooseMetric();loadPage(1,true)}
el('clear').onclick=()=>{el('searchForm').reset();chooseMetric();loadPage(1,true)}
el('prev').onclick=()=>loadPage(Math.max(1,pageNumber-1))
el('next').onclick=()=>loadPage(pageNumber+1)
el('last').onclick=()=>loadPage(Number(el('jump').max))
el('jump').onchange=()=>loadPage(Math.max(1,Math.trunc(Number(el('jump').value))))
el('metric').onchange=loadTrend
async function loadOverhead(){
 const ticket=generation
 el('costs').textContent='正在汇总…'
 try{
  const r=await fetchJSON('/overhead?'+chosen+'&snapshot='+anchor)
  if(ticket!==generation)return
  const show=k=>r[k]==null?'—':Number(r[k]).toLocaleString('zh-CN',{maximumFractionDigits:3})
  const lines=[
   [['检测轮次','rounds'],['采样尝试','calls'],['检测失败','failures'],['检测用时（秒）','duration_s']],
   [['输入 token','input_tokens'],['缓存输入','cached_input_tokens'],['输出 token','output_tokens'],['推理输出','reasoning_output_tokens']]
  ]
  el('costs').innerHTML=lines.map(row=>'<p>'+row.map(([label,key])=>label+' <b>'+show(key)+'</b>').join('　')+'</p>').join('')
 }catch(e){if(ticket===generation)el('costs').textContent=e.message}
}
for(const fmt of ['csv','json'])el(fmt).onclick=e=>{
 e.preventDefault()
 if(!el(fmt).hasAttribute('href'))return
 const form=document.createElement('form'),input=document.createElement('input')
 form.method='POST';form.action=el(fmt).href
 input.type='hidden';input.name='access';input.value=sessionStorage.getItem(accessKey)||''
 form.append(input);document.body.append(form);form.submit();form.remove()
}
el('overhead').ontoggle=()=>{if(el('overhead').open)loadOverhead()}
