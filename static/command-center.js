(() => {
  if (location.protocol === 'file:') return
  const $ = id => document.getElementById(id)
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => '&#'+c.charCodeAt(0)+';')
  const show = x => esc(Array.isArray(x) ? x.join(' · ') : x)
  const labels = {intake:'采集', knowledge:'知识', analysis:'分析', prd:'PRD', rules:'业务规则',
    prototype:'交互原型', test_cases:'验收用例', review:'评审', delivery_pack:'交付包', evidence:'上线凭证',
    proposed:'需介入',designing:'设计中',reviewing:'评审中',awaiting_confirm:'待确认',delivering:'准备交付',
    waiting_evidence:'待凭证',live:'已上线',draft:'草稿',confirmed:'已确认',rejected:'已退回',superseded:'旧版',
    queued:'排队',running:'执行中',done:'完成',failed:'失败',stale:'已隔离',cancelled:'已取消',
    knowledge_lookup:'查档',analyze:'分析',design:'设计',qa_cases:'编写用例',cross_review:'交叉评审',
    change_impact:'变更分析',adjust_current:'调整当前版本',next_version:'纳入下一版本',defer:'暂缓'}
  const buckets = ['待审批','处理中','待上线','已结束']
  const bucket = r => r.pending_count ? 0 : r.status==='waiting_external' ? 2 :
    ['completed','cancelled'].includes(r.status) ? 3 : 1
  const entry = document.createElement('button')
  entry.id='ccEntry'
  entry.innerHTML='审批中心 <b id="ccBadge"></b>'
  $('agents').querySelector('.bar').after(entry)
  function dialog(id) {
    const el=document.createElement('dialog')
    el.id=id
    document.body.append(el)
    return el
  }
  const center=dialog('ccCenter'), modal=dialog('ccModal')
  center.innerHTML=`<header><strong>审批中心</strong><small id="ccPrivacy"></small>
    <button data-act="settings">模型设置</button><button data-act="close">返回工作台</button>
    <button class="use" data-act="new">＋ 新需求</button></header>
    <div id="ccAlert" role="alert"></div>
    <div id="ccGrid"><aside id="ccList"></aside><section id="ccRun"></section></div>`
  let selected='', current, last='', listing='', config, busy=false, focusArtifact='', fetching=false
  const api=async (url,data)=>{
    const res=await fetch('/api/'+url,data===undefined ? {} :
      {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})
    const body=await res.json()
    if(!res.ok) throw Error(body.error || '请求失败，请检查输入或刷新')
    return body
  }
  function privacy(c) {
    config=c
    window.cowAI=c.provider==='mock'?'模拟 AI':'真实 AI'
    $('ccPrivacy').textContent=c.provider==='mock'?'模拟模式 · 不外发数据':'真实 AI · 发送至所选服务'
    for(const el of [$('chTip'),document.querySelector('#agents .base')]){
      if(el) el.textContent=$('ccPrivacy').textContent
    }
    for(const id of ['storageNote','dbHome','saveInfo']){
      if($(id)) $(id).textContent=$(id).textContent.replace(/模拟 AI|真实 AI/,window.cowAI)
    }
  }
  function error(e){
    const el=modal.open?$('ccMessage'):$('ccAlert')
    if(el) el.textContent=e.message
  }
  async function handle(fn){
    if(busy) return
    busy=true
    $('ccAlert').textContent=''
    try { await fn() } catch(e){ error(e) } finally { busy=false }
  }
  function list(data) {
    $('ccBadge').textContent=data.pending_count||''
    if(!center.open) return
    const runs=data.runs
    if(!runs.length) selected=''
    if(!selected) selected=runs.find(r=>r.pending_count)?.id||runs[0]?.id||''
    const key=JSON.stringify(runs)+selected
    if(listing===key) return
    listing=key
    $('ccList').innerHTML=buckets.map((name,i)=>{
      const group=runs.filter(r=>bucket(r)===i)
      if(!group.length) return ''
      return `<h4>${name}　${group.length}</h4>`+group.map(r=>`<button data-run="${r.id}" class="${selected===r.id?'active':''}">
        ${esc(r.title)}<small>${esc(r.phase)} </small></button>`).join('')
    }).join('')
    if(!runs.length){
      $('ccList').innerHTML='<h4>待审批　0</h4>'
      $('ccRun').innerHTML=`<div class="ccEmpty"><h2>暂无待审批</h2>
        <button class="use" data-act="new">＋ 新需求</button>
        <button data-act="existing">选择已有需求</button>
        <small>试用示例</small><button data-act="demo_small">库存导出</button>
        <button data-act="demo_tea">夏日茶铺</button></div>`
    }
  }
  async function refresh(){
    if(fetching) return
    fetching=true
    try {
      const data=await api('overview')
      list(data)
      if(center.open && selected && !busy){
        const rid=selected, r=await api('runs/'+rid)
        if(selected===rid && !busy && last!==JSON.stringify(r)) render(r)
      }
    } catch(e){error(e)} finally {fetching=false}
  }
  function open(){
    if(!center.open){
      selected=last=listing=''
      $('ccRun').replaceChildren()
      center.showModal()
    }
    refresh()
  }
  function panel(title,fields,submit,callback){
    modal.innerHTML=`<form><header><strong>${title}</strong><button type="button" data-close>✕</button></header>
    ${fields}<p id="ccMessage" role="alert"></p><button class="use">${submit}</button></form>`
    modal.querySelector('[data-close]').onclick=()=>modal.close()
    modal.querySelector('form').onsubmit=e=>{
      e.preventDefault()
      handle(async()=>{await callback(Object.fromEntries(new FormData(e.target)));modal.close()})
    }
    modal.showModal()
  }
  function settings(){
    const c=config
    panel('AI 模型设置',`<label>服务<select name="provider"><option value="mock">模拟模式 · 不外发数据</option>
      <option value="openai_compatible" ${c.provider==='mock'?'':'selected'}>真实 AI · OpenAI 兼容</option></select></label>
      <small>真实模式会向指定服务发送需求、对话和成果。请核实地址，密钥保存在本机。</small>
      <label>服务地址<input name="base_url" value="${esc(c.base_url)}" placeholder="https://…/v1"></label>
      <label>模型<input name="model" value="${esc(c.model)}"></label>
      <label>API 密钥<input type="password" autocomplete="new-password" name="api_key" placeholder="${c.api_key?'******** 已保存，留空保留':'未设置'}"></label>
      <details><summary>高级设置</summary><label>温度<input type="number" min="0" max="2" step="0.1" name="temperature" value="${c.temperature}"></label>
      <label>超时秒数<input type="number" min="1" max="300" name="timeout" value="${c.timeout}"></label></details>
      <button type="button" id="ccTest">测试连接</button>`,'保存设置', async f=>privacy(await api('ai/config',numbers(f))))
    function numbers(f){return {...f,temperature:+f.temperature,timeout:+f.timeout}}
    $('ccTest').onclick=()=>handle(async()=>{
      $('ccMessage').textContent='连接中…'
      await api('ai/test',numbers(Object.fromEntries(new FormData(modal.querySelector('form')))))
      $('ccMessage').textContent='连接成功'
    })
  }
  async function launch(data){
    const r=await api('runs',data)
    selected=r.id
    render(r)
    list(await api('overview'))
  }
  const fromRow=x=>launch({req_id:x.id,title:x.title,goal:x.last||x.title,
      sources:[x.next,...x.messages.filter(m=>m.by!=='我的笔记').slice(-8).map(m=>m.text),...(x.docs||[]).filter(d=>d.state==='已确认').map(d=>d.body)].filter(Boolean)})
  window.cowLaunch=x=>{open();handle(()=>fromRow(x))}
  async function post(path,data){
    const r=await api('runs/'+current.id+'/'+path,data)
    render(r)
    list(await api('overview'))
  }
  function options(values){
    return values.map(x=>`<option value="${esc(x)}">${esc(x)}</option>`).join('')
  }
  function card(d,r){
    const p=d.payload, kind=d.kind
    let fields='', button='确认', title=d.title, summary=''
    if(kind==='artifact_confirm'){
      title='审批成果'
      function rule(item){
        const doc=r.artifacts.findLast(a=>a.item_id===item.id&&a.kind==='rules'&&a.state==='draft')
        const text=doc?.content.trim()||item.scope||''
        return esc(text.length>64?text.slice(0,64)+'…':text)
      }
      fields=r.items.filter(i=>Object.hasOwn(p.versions,i.code)).map(i=>`<div class="ccChoice" data-code="${esc(i.code)}">
        <label><span>${esc(i.title)} · v${i.current_version}<small>${rule(i)}</small>${i.dep_codes.length?`<small>依赖 ${show(i.dep_codes.map(code=>r.items.find(x=>x.code===code)?.title||code))}</small>`:''}</span>
        <select aria-label="${esc(i.title)} 审批">
          <option value="yes">通过</option><option value="later">稍后</option>
          ${options(window.cowReasons.map(x=>'退回 · '+x))}<option value="custom">退回 · 自填</option>
        </select></label>
        <input hidden placeholder="修改意见" disabled></div>`).join('')
    } else if(kind==='scope_and_conflict'){
      title='确认范围'
      summary=`<p>${esc(d.summary)}</p><b>${show(p.conflicts)}</b>`
      fields=p.items.map(i=>`<div>${esc(i.title)} · ${esc(i.scope)}</div>`).join('')
      button='确认方案'
    } else if(kind==='budget_pause'){
      fields='<label>追加调用次数<select name="add_calls"><option>6</option><option>12</option><option selected>24</option><option>48</option><option value="custom">自填</option></select></label><input type="number" min="1" max="100000" name="amount" hidden disabled>'
      button='追加并继续'
    } else if(kind==='rework_escalation'){
      fields=`<p>${show(p.issues)}</p><select name="feedback">${options(['按评审意见逐项修正',...window.cowReasons])}<option value="custom">自填</option></select><input name="detail" hidden disabled placeholder="修改意见">`
      button='退回修改'
    } else {
      summary=`<p>${esc(d.summary)}</p><b>${show(p.impact)}</b>`
      fields=`涉及 ${show(p.affected_codes)}`
    }
    if(['scope_and_conflict','change_request'].includes(kind)) fields+='<nav>'+p.options.map(x=>
      `<label class="ccOption"><input type="radio" name="choice" required value="${esc(x)}"> ${esc(Object.hasOwn(labels,x)?labels[x]:x)}</label>`).join('')+'</nav>'
    if(kind==='change_request') fields+=`<select hidden disabled name="reason" aria-label="暂缓原因">${options(['下次评审再定','等待更多反馈','本期排期已满'])}<option value="custom">自填</option></select><input name="detail" hidden disabled placeholder="暂缓原因">`
    return `<form data-id="${d.id}"><h3>${esc(title)}</h3>${summary}${fields}
      <p class="ccWarn"></p><button class="use">${button}</button>
      <details><summary>决策依据</summary><small>建议　${show(p.recommendation)}<br>来源　${show(p.sources)}<br>影响　${show(p.impact)}<br>不处理　${show(p.consequence)}${p.diff?'<br>已改　'+show(p.diff):''}</small></details></form>`
  }
  function validate(form){
    const toggle=(el,on)=>{el.hidden=el.disabled=!on;el.required=on}
    const f=form.elements, submit=form.querySelector('button')
    if(f.reason) toggle(f.reason,f.choice.value==='defer')
    if(f.detail) toggle(f.detail,f.feedback?.value==='custom'||(!f.reason?.disabled&&f.reason?.value==='custom'))
    if(f.amount) toggle(f.amount,f.add_calls.value==='custom')
    const rows=[...form.querySelectorAll('[data-code]')]
    if(!rows.length){
      const {amount,detail,...result}=Object.fromEntries(new FormData(form))
      if(result.add_calls) result.add_calls=+(amount||result.add_calls)
      if(detail) result[f.reason?'reason':'feedback']=detail
      return result
    }
    const yes=[], no=[]
    for(const row of rows){
      const code=row.dataset.code, value=row.querySelector('select').value, input=row.querySelector('input')
      toggle(input,value==='custom')
      if(value==='yes') yes.push(code)
      else if(value!=='later') no.push([code,value==='custom'?input.value.trim():value.replace(/^退回 · /,'')])
    }
    const missing=current.items.filter(i=>yes.includes(i.code)).flatMap(i=>i.dep_codes).filter(code=>
      !yes.includes(code)&&!current.items.some(i=>i.code===code&&['confirmed','delivering','waiting_evidence','live'].includes(i.status)))
    form.querySelector('.ccWarn').textContent=missing.length?'请先通过上游 '+[...new Set(missing)].map(code=>current.items.find(i=>i.code===code)?.title||code).join('、')+'，或将关联项改为稍后':''
    submit.disabled=!!missing.length||!(yes.length+no.length)
    submit.textContent=no.length?(yes.length?`通过 ${yes.length} 项 · 退回 ${no.length} 项`:'退回修改'):yes.length===rows.length?(yes.length===1?'通过':'全部通过'):`通过 ${yes.length} 项`
    return {confirm:yes,reject:Object.fromEntries(no)}
  }
  function preview(id){
    const a=current.artifacts.find(a=>a.id===id)
    if(!a) return
    focusArtifact=id
    const view=$('ccView')
    const item=current.items.find(i=>i.id===a.item_id)
    $('ccVersion').textContent=[item?.title,labels[a.kind],'v'+a.version,labels[a.state]].filter(Boolean).join(' · ')
    const picker=$('ccItem')
    if(picker&&a.item_id&&[...picker.options].some(o=>o.value===a.item_id)){
      picker.value=a.item_id
      for(const group of center.querySelectorAll('[data-group]')) group.hidden=group.dataset.group!==a.item_id
    }
    view.replaceChildren()
    if(a.kind==='prototype'){
      const frame=document.createElement('iframe')
      frame.setAttribute('sandbox','allow-scripts')
      frame.title='原型预览'
      frame.srcdoc=`<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:">`+a.content
      view.append(frame)
    } else view.textContent=a.content
    center.querySelectorAll('[data-art]').forEach(b=>b.classList.toggle('active',b.dataset.art===id))
  }
  function render(r){
    if(current?.id!==r.id||current.phase!==r.phase){focusArtifact='';$('ccRun').scrollTop=0}
    current=r
    last=JSON.stringify(r)
    const closed=['completed','cancelled'].includes(r.status), paused=r.status==='paused'
    const pending=r.decisions.filter(d=>d.status==='pending')
    const tasks=r.tasks.filter(t=>['failed','running','queued'].includes(t.status))
    const arts=r.artifacts.slice().reverse()
    const byItem=id=>r.items.find(i=>i.id===id)?.code||''
    const oldForms=[...center.querySelectorAll('form')]
    const tabs=group=>group.map(a=>`<button data-art="${a.id}">${esc(byItem(a.item_id))} ${labels[a.kind]} v${a.version} · ${labels[a.state]}</button>`).join('')
    const seen=new Set()
    const history=[],recent=[]
    for(const a of arts){
      const key=a.item_id+':'+a.kind
      if(seen.has(key)||['superseded','rejected'].includes(a.state)) history.push(a)
      else recent.push(a)
      seen.add(key)
    }
    const products=r.items.filter(i=>recent.some(a=>a.item_id===i.id))
    const rank=['prd','prototype','rules','test_cases','review','delivery_pack']
    const productTabs=products.map((item,index)=>{
      const docs=recent.filter(a=>a.item_id===item.id).sort((a,b)=>rank.indexOf(a.kind)-rank.indexOf(b.kind))
      return `<nav data-group="${item.id}" ${index?'hidden':''}>${docs.map(a=>`<button data-art="${a.id}">${labels[a.kind]}</button>`).join('')}</nav>`
    }).join('')
    const project=recent.filter(a=>!a.item_id)
    const same=r.id===$('ccRun').dataset.run
    const expanded=same&&$('ccLog')?.open
    const more=same&&$('ccMore')?.open
    $('ccRun').dataset.run=r.id
    const budget=pending.some(d=>d.kind==='budget_pause')
    $('ccRun').innerHTML=`<h2>${esc(r.title)}</h2>
      ${!pending.length||paused&&!budget?`<b>${esc(r.phase)}</b>`:''}
      ${tasks.filter(t=>t.status==='failed').map(t=>`<p class="ccWarn">${esc(t.error)}</p>`).join('')}
      ${paused&&!budget?'<button data-act="resume">恢复</button>':''}
      ${pending.filter(d=>!paused||d.kind==='budget_pause').map(d=>card(d,r)).join('')}
      ${!closed&&!paused&&r.items.some(i=>i.status==='waiting_evidence')?'<button class="use" data-act="evidence">补录上线凭证</button>':''}
      ${!closed&&!paused&&r.items.some(i=>['waiting_evidence','delivering','live'].includes(i.status))?'<button data-act="change">变更需求</button>':''}
      <details id="ccMore" ${more?'open':''}><summary>进度与管理</summary>
      <small>上线 ${r.live_count}/${r.total_count}　自动返工 ${r.auto_reworks}　AI 调用 ${r.call_count}/${r.max_calls}</small>
      ${tasks.map(t=>`<small>${esc(byItem(t.item_id))} ${esc(t.role)} · ${labels[t.action]} · ${labels[t.status]}</small>`).join('')}
      ${r.items.map(i=>`<div>${esc(i.code)}　${esc(i.title)} v${i.current_version}　<b>${labels[i.status]}</b></div>`).join('')}
      ${closed?'':`<nav>${paused?'':'<button data-act="pause">暂停</button>'}<button data-act="cancel">取消推进</button></nav>`}
      </details>
      ${products.length>1?`<select id="ccItem" aria-label="查看子项成果">${products.map(i=>`<option value="${i.id}">${esc(i.title)}</option>`).join('')}</select>`:''}
      ${productTabs}
      <small id="ccVersion"></small><div id="ccView"></div>
      ${project.length?`<details><summary>需求分析与来源</summary><nav>${tabs(project)}</nav></details>`:''}
      ${history.length?`<details ${history.some(a=>a.id===focusArtifact)?'open':''}><summary>历史版本 · ${history.length}</summary><nav>${tabs(history)}</nav></details>`:''}
      <details id="ccLog" ${expanded?'open':''}><summary>AI 协作记录 · ${r.events.length} 条</summary>
      ${r.events.slice().reverse().map(e=>`<p>${new Date(e.created_at*1000).toLocaleTimeString()}　${esc(e.actor)} · ${esc(byItem(e.item_id))} ${esc(labels[e.summary]||e.summary)}</p>`).join('')}</details>`
    center.querySelectorAll('form').forEach(form=>{
      const old=oldForms.find(f=>f.dataset.id===form.dataset.id)
      if(old){form.replaceWith(old);form=old}
      form.oninput=()=>validate(form)
      form.onsubmit=e=>{e.preventDefault();handle(()=>post('decisions/'+form.dataset.id,validate(form)))}
      validate(form)
    })
    if($('ccItem')) $('ccItem').onchange=e=>{
      preview(recent.find(a=>a.item_id===e.target.value&&a.kind==='prd')?.id||recent.find(a=>a.item_id===e.target.value)?.id)
    }
    if(!arts.some(a=>a.id===focusArtifact)) focusArtifact=''
    const first=products.find(i=>i.status==='awaiting_confirm')||products[0]
    const primary=recent.find(a=>a.item_id===first?.id&&a.kind==='prd')||recent.find(a=>a.item_id===first?.id)
    preview(focusArtifact||primary?.id||(!pending.length?project[0]?.id:null))
  }
  function newRun(){
    panel('新需求',`<input name="goal" autofocus required pattern=".*\\S.*" maxlength="1500" placeholder="一句话描述需求">
      <details><summary>补充信息</summary><input name="title" placeholder="名称（选填）"><input name="sources" placeholder="来源（选填）"></details>`,
      '开始推进',f=>launch({title:f.title.trim()||f.goal.trim().slice(0,50),goal:f.goal.trim(),sources:f.sources.trim()?[f.sources.trim()]:[]}))
    modal.querySelector('form').append(document.createElement('hr'))
    const existing=document.createElement('button')
    existing.type='button'
    existing.textContent='选择已有需求'
    existing.onclick=existingRun
    modal.querySelector('form').append(existing)
    for(const [template,label] of [['demo_small','库存导出'],['demo_tea','夏日茶铺']]){
      const b=document.createElement('button')
      b.type='button'
      b.textContent='示例 · '+label
      b.onclick=()=>handle(async()=>{await launch({template});modal.close()})
      modal.querySelector('form').append(b)
    }
  }
  function existingRun(){
    if(modal.open) modal.close()
    const rows=window.cowRows()
    panel('已有需求',`<select name="index">${rows.map((x,i)=>`<option value="${i}">${esc(x.id)} · ${esc(x.title)}</option>`).join('')}</select><small>使用最近讨论和已确认成果，不含笔记</small>`,
      '开始推进',f=>fromRow(rows[f.index]))
  }
  entry.onclick=open
  $('ccOffice').hidden=false
  $('ccOffice').onclick=open
  $('ccThread').hidden=false
  $('ccThread').onclick=open
  window.cowNew=()=>{open();newRun()}
  window.dispatchEvent(new Event('cowready'))
  center.onclick=e=>e.target.closest("form") ? undefined : handle(async()=>{
    const b=e.target.closest('button')
    if(!b) return
    const {run,act,art}=b.dataset
    if(run){const r=await api('runs/'+run);selected=run;render(r);list(await api('overview'))}
    if(art) preview(art)
    if(act==='close') center.close()
    if(act==='settings'){privacy(await api('ai/config'));settings()}
    if(act?.startsWith('demo_')) await launch({template:act})
    if(act==='new') newRun()
    if(act==='existing') existingRun()
    if(act==='change') panel('变更需求','<textarea name="text" required placeholder="改什么？"></textarea><input name="source" placeholder="来源（默认 PM）">','分析影响',f=>post(act,{text:f.text,source:f.source.trim()||'PM'}))
    if(act==='evidence') panel('补录上线凭证',`<select name="item_code">${current.items.filter(i=>i.status==='waiting_evidence').map(i=>`<option value="${esc(i.code)}">${esc(i.title)} · ${esc(i.scope)}</option>`).join('')}</select>
      <input required name="channel" placeholder="生产渠道"><input required name="summary" placeholder="生效版本和时间"><textarea required name="proof" placeholder="凭证编号、链接或记录原文"></textarea>`,'核实并标记上线',f=>post(act,f))
    if(['pause','resume'].includes(act)||act==='cancel'&&confirm('确定取消本次自动推进？')) await post('control',{action:act})
  })
  api('ai/config').then(privacy).catch(error)
  if(!location.hash||location.hash==='#home') open()
  else refresh()
  setInterval(refresh,1800)
})()
