const $ = id => document.getElementById(id);
const NS = 'http://www.w3.org/2000/svg';
const palette = [['#eaf0e4','#a8bf93'],['#edf0e9','#b3c0a9'],['#e9f0ef','#9dbcb4'],['#f1ede4','#c8ba9c'],['#eeeaf1','#b8a5bd']];
let posts=[], total=0, authenticated=false, state={}, collapsed=new Set(), selected=null;
let sequence=0, signature='', scale=.85, tx=0, ty=0, bounds={x:0,y:0,w:1000,h:800}, positions=new Map(), drag=null;
let searchTimer, errorTimer, busy=false;
const heightCache=new Map();
let view='map',newOnly=false;
const drafts=new Map();
let visitBaseline=null, libraryReady=false;
function makeVisitId(){return Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('');}
let visitId=makeVisitId();
async function beginVisit(){
  if(visitBaseline!==null)return;
  const report=await api('visit',{method:'POST',body:JSON.stringify({id:visitId})});
  visitBaseline=report.since;state.category_additions=report;render();
}
async function openLibrary(){await refresh();await load(true);libraryReady=true;await beginVisit();}
function el(tag,text,cls){const n=document.createElement(tag);if(text!=null)n.textContent=text;if(cls)n.className=cls;return n;}
function notify(text){$('error').textContent=text;$('error').hidden=!text;clearTimeout(errorTimer);if(text)errorTimer=setTimeout(()=>$('error').hidden=true,7000);}
function guarded(fn){return async e=>{try{await fn(e);}catch(err){notify(err.message);}};}
function setupDialog(){if(!$('setup').open)$('setup').showModal();}
async function api(path,options={}){
  const r=await fetch('/api/'+path,{credentials:'same-origin',...options,headers:{'Content-Type':'application/json',...options.headers}});
  const data=await r.json();
  if(!r.ok){if(r.status===428){authenticated=false;setupDialog();}throw Error(typeof data.detail==='string'?data.detail:'操作未完成，请检查输入');}
  return data;
}
function showPanel(id){for(const n of document.querySelectorAll('.floating'))n.hidden=n.id!==id||!n.hidden;$('reader').hidden=true;}
for(const name of ['search','tasks','settings'])$('open-'+name).onclick=()=>showPanel(name+'-panel');
for(const b of document.querySelectorAll('[data-close]'))b.onclick=()=>$(b.dataset.close).hidden=true;
function xDialog(message=''){$('x-error').textContent=message;if(!$('x-connect').open)$('x-connect').showModal();}
$('setup').addEventListener('cancel',e=>e.preventDefault());
$('account').onclick=()=>xDialog();
$('close-x').onclick=()=>$('x-connect').close();
$('connect-x').onclick=async()=>{
  const button=$('connect-x');button.disabled=true;$('x-error').textContent='';
  try{const data=await api('setup/x',{method:'POST'});window.location.assign(data.url);}
  catch(err){$('x-error').textContent=err.message;}finally{button.disabled=false;}
};
$('setup-form').onsubmit=async e=>{
  e.preventDefault();$('setup-error').textContent='';$('save-setup').disabled=true;
  try{
    await api('setup',{method:'POST',body:JSON.stringify({deepseek_key:$('deepseek-key').value.trim(),x_client_id:$('x-client-id').value.trim(),x_client_secret:$('x-client-secret').value.trim()})});
    $('setup-form').reset();$('setup').close();xDialog();await openLibrary();
  }catch(err){$('setup-error').textContent=err.message;}finally{$('save-setup').disabled=false;}
};
function bfText(bf){return Object.entries(bf?.sources||{}).map(([n,s])=>`${n==='bookmarks'?'收藏':'转发时间线'}：${s.done?s.reason_label:s.has_cursor?'已保存进度（'+s.seen+' 条）':'未开始'}`).join('\n');}
async function refresh(){
  const previousAdditions=JSON.stringify(state.category_additions||{});
  state=await api('status'+(visitBaseline===null?'':'?visit_since='+visitBaseline));authenticated=true;
  if(previousAdditions!==JSON.stringify(state.category_additions||{}))render();
  $('status').textContent=state.paused?'采集已暂停：'+state.paused:state.running?'任务正在运行…':`已就绪 · ${state.sync_at?'每天 '+state.sync_at+' 更新':'每 '+state.interval_hours+' 小时更新'}`;
  $('activity').hidden=!state.running;
  for(const b of document.querySelectorAll('[data-mode]'))b.disabled=state.running||(b.dataset.mode==='backfill'&&!state.backfill?.enabled);
  $('stop').disabled=!state.running;
  const archive=state.media_archive||{}, counts=archive.counts||{};
  $('media-status').textContent=`已保存 ${counts.ready||0} 张 · 待保存 ${counts.pending||0} 张 · 失败 ${(counts.failed||0)+(counts.blocked||0)} 张${archive.paused?' · 已暂停：'+archive.paused:''}`;
  const meter=state.metering||{};
  $('metering').textContent=!meter.job?'本版本尚未记录 X 采集任务；历史读取和费用请以 X 账单为准。':`最近 X 任务：请求 ${meter.requests||0} 次 · 返回帖子 ${meter.posts||0} 条 · 新增 ${meter.new||0} · 更新 ${meter.updated||0} · 重复 ${meter.unchanged||0} · 跳过 ${meter.skipped||0} · 请求错误 ${meter.errors||0}。${meter.estimated_usd!=null?'参考金额 $'+meter.estimated_usd+'，不含其他资源与去重优惠，实际以 X 账单为准。':'未设置参考单价；实际费用以 X 账单为准。'}`;
  if(document.activeElement!==$('unit-price'))$('unit-price').value=meter.unit_price_usd||'';
  renderFolders();renderBackups();
  const pg=state.organize_progress||{}, p=state.processing||{};
  $('progress').textContent=`${state.running&&pg.total?'整理 '+pg.processed+'/'+pg.total+' · ':''}摘要失败 ${p.text_failed||0} · 图片失败 ${p.vision_failed||0} · 待识别 ${p.vision_pending||0}`;
  $('jobs').textContent=`X ${state.x_configured?'已配置':'未配置'} · 文本 AI ${state.deepseek_configured?'已配置':'未配置'} · 视觉 ${state.vision_enabled?'已启用':'未启用'}\n${bfText(state.backfill)}\n`+(state.jobs||[]).map(j=>`${new Date(j.started*1000).toLocaleString()} · ${j.mode} · ${j.status}\n${j.detail}`).join('\n');
  const value=$('category').value;
  const cats=Object.entries(state.categories||{}).filter(([c])=>c);
  const key=JSON.stringify(cats);
  if($('category').dataset.signature!==key){$('category').replaceChildren(new Option('所有主题',''),...cats.map(([c,n])=>new Option(c+'（'+n+'）',c)));$('category').value=value;$('category').dataset.signature=key;}
  const review=state.review||{}, plan=state.review_plan||{};
  $('weekly-auto').checked=!!state.weekly_enabled;
  const next=Number(state.next_review);
  const due=state.weekly_enabled&&next>0?new Date(next*1000).toLocaleString():'已关闭自动任务';
  const last=review.generated_at&&Number.isInteger(review.reviewed)?'上次增量复核 '+review.reviewed+' 条，更新 '+review.changed+' 条。':'尚未生成本库主题。';
  $('weekly-review-status').textContent=last+' 待增量整理 '+(plan.waiting||0)+' 条；本轮最多 '+(plan.max_this_run||0)+' 条。下次：'+due+'。';
  const job=(state.jobs||[]).find(j=>j.mode==='review'&&j.finished);
  let use={};
  if(job){try{use=JSON.parse(job.metrics||'{}');}catch{}}
  $('weekly-usage').textContent=job?
    '最近任务：'+job.detail+'。'+(use.requests
      ? use.reported_requests?'DeepSeek 返回 '+use.reported_requests+'/'+use.requests+' 次的用量：输入 '+use.prompt_tokens+'、输出 '+use.completion_tokens+' token。'
        :'DeepSeek 未返回用量，不作费用估算。'
      :'本轮未调用 DeepSeek。')
    :'整理只发送本地摘录给 DeepSeek，不读取 X；可能计费。';

}
function filters(){
  const f={q:$('query').value.trim(),kind:$('kind').value,category:$('category').value,reading:$('reading').value,image:$('image-filter').value,sort:$('sort').value,author:$('author-filter').value.trim(),tag:$('tag-filter').value.trim()};
  if($('folder-filter').value)f.folder=$('folder-filter').value;
  if($('after-filter').value)f.after=$('after-filter').value;
  if($('before-filter').value)f.before=$('before-filter').value;
  if($('pinned-filter').checked)f.pinned=true;
  if($('failed-filter').checked)f.failed=true;
  if(newOnly)f.new_since=visitBaseline??state.category_additions?.since??0;
  return f;
}
async function load(reset=false){
  const id=++sequence, f=filters(), key=JSON.stringify(f);
  const resetMap=reset||signature!==key;
  let items=resetMap?[]:[...posts], target=Infinity;
  while(items.length<target){
    const d=await api('posts?'+new URLSearchParams({...f,offset:items.length,limit:100}));
    if(id!==sequence)return;
    if(target===Infinity)target=d.total;
    items.push(...d.items);
    $('count').textContent=`正在加载 ${items.length} / 共 ${target} 条…`;
    if(!d.items.length)break;
  }
  const firstLoad=!signature || !posts.length;
  signature=key;total=Number.isFinite(target)?target:items.length;posts=items;
  $('count').textContent=`已加载 ${posts.length} / 共 ${total} 条${f.q?'匹配内容':''}`;
  $('canvas-count').textContent=f.q?`「${f.q}」· ${total} 条匹配`:`${total} 条内容 · ${Object.keys(state.categories||{}).length} 个主题`;
  $('more').hidden=posts.length>=total;$('empty').hidden=posts.length>0;
  if(firstLoad&&!f.q)collapsed=new Set(posts.map(p=>p.category||'未分类'));
  if(f.q)collapsed.clear();
  results();render();if(resetMap)fit();
  if(selected){const p=posts.find(p=>p.key===selected);if(p&&!$('reader').hidden)read(p);}
}
function title(p){return p.summary||p.text||'无文字内容';}
function results(){
  $('results').replaceChildren();
  if(!posts.length){$('results').append(el('p','没有匹配内容，试试其他关键词。','hint'));return;}
  for(const p of posts){const b=el('button',null,'result');b.append(el('strong',title(p)),el('small',(p.category||'未分类')+' · @'+(p.author||'未知作者')));b.onclick=()=>read(p);$('results').append(b);}
}
function svg(tag,attrs={}){const n=document.createElementNS(NS,tag);for(const [k,v] of Object.entries(attrs))n.setAttribute(k,String(v));return n;}
function link(g,a,b,color){g.append(svg('path',{d:`M ${a.x} ${a.y} C ${(a.x+b.x)/2} ${a.y}, ${(a.x+b.x)/2} ${b.y}, ${b.x} ${b.y}`,class:'link',stroke:color}));}
function node(g,id,x,y,w,h,kind,text,sub,color){
  const fo=svg('foreignObject',{x:x-w/2,y:y-h/2,width:w,height:h});
  const b=el('button',null,'map-node '+kind+(id==='post:'+selected?' selected':''));b.dataset.node=id;
  b.style.setProperty('--tint',color[0]);b.style.setProperty('--line',color[1]);b.setAttribute('aria-label',text);
  const label=el(kind==='post'?'span':'strong',text,kind==='post'?'node-title':'');b.append(label);
  if(kind==='category'){const count=state.category_additions?.counts?.[text]||0;if(count>0){const badge=el('span','新增 '+count+' 条','new-count');badge.title='查看这些新增帖子';badge.onclick=e=>{e.stopPropagation();openNew(text);};label.append(badge);}}
  if(sub)b.append(el('span',sub,kind==='post'?'node-meta':'node-sub'));
  b.onclick=e=>{e.stopPropagation();if(id==='root'){collapsed.clear();render();fit();}else if(id.startsWith('cat:')){const cat=id.slice(4);collapsed.has(cat)?collapsed.delete(cat):collapsed.add(cat);render();focus(id);}else{const p=posts.find(p=>'post:'+p.key===id);if(p)read(p);}};
  fo.append(b);g.append(fo);positions.set(id,{x,y,w,h});
}
function postHeight(p){
  const key=p.key+'|'+title(p)+'|'+p.author;
  if(heightCache.has(key))return heightCache.get(key);
  const b=el('button',null,'map-node post measuring');
  b.append(el('span',title(p),'node-title'),el('span','@'+(p.author||'未知作者')+' · 点击阅读全文','node-meta'));
  document.body.append(b);const h=Math.max(96,Math.ceil(b.getBoundingClientRect().height)+2);b.remove();heightCache.set(key,h);return h;
}
function render(){
  const map=$('map');map.replaceChildren();positions=new Map();
  const links=svg('g'),nodes=svg('g');map.append(links,nodes);
  const groups=new Map();for(const p of posts){const cat=p.category||'未分类';if(!groups.has(cat))groups.set(cat,[]);groups.get(cat).push(p);}
  const cats=[...groups.keys()].sort((a,b)=>groups.get(b).length-groups.get(a).length);
  const sides=[[],[]];let heights=[0,0];
  cats.forEach((cat,i)=>{const side=heights[0]<=heights[1]?0:1;const h=collapsed.has(cat)?126:Math.max(126,groups.get(cat).reduce((n,p)=>n+postHeight(p)+16,0)-16);sides[side].push({cat,h,color:palette[i%palette.length]});heights[side]+=h+42;});
  node(nodes,'root',0,0,174,104,'root','X 收藏',`${total} 个想法 · 无限连接`,palette[0]);
  sides.forEach((branches,side)=>{const sign=side===0?1:-1;let y=-heights[side]/2;
    for(const {cat,h,color} of branches){const cy=y+h/2;const cx=sign*320;
      link(links,{x:sign*87,y:0},{x:cx-sign*112,y:cy},color[1]);
      node(nodes,'cat:'+cat,cx,cy,224,100,'category',cat,`${groups.get(cat).length} 条 · ${collapsed.has(cat)?'展开 ＋':'收起 −'}`,color);
      let rowY=y;
      if(!collapsed.has(cat))groups.get(cat).forEach(p=>{const ph=postHeight(p),py=rowY+ph/2,px=sign*690;link(links,{x:cx+sign*112,y:cy},{x:px-sign*140,y:py},color[1]);node(nodes,'post:'+p.key,px,py,280,ph,'post',title(p),'@'+(p.author||'未知作者')+' · 点击阅读全文',color);rowY+=ph+16;});
      y+=h+42;
    }
  });
  const all=[...positions.values()];const left=Math.min(...all.map(p=>p.x-p.w/2)),top=Math.min(...all.map(p=>p.y-p.h/2));
  bounds={x:left-50,y:top-60,w:Math.max(...all.map(p=>p.x+p.w/2))-left+100,h:Math.max(...all.map(p=>p.y+p.h/2))-top+120};
  apply();renderList();
}
function apply(){$('map').style.transform=`translate(${tx}px,${ty}px) scale(${scale})`;}
function fit(){const w=window.innerWidth,h=window.innerHeight;scale=Math.max(.12,Math.min(.95,(w-80)/bounds.w,(h-160)/bounds.h));tx=w/2-(bounds.x+bounds.w/2)*scale;ty=h/2+20-(bounds.y+bounds.h/2)*scale;apply();}
function focus(id){const p=positions.get(id);if(!p)return;scale=Math.max(scale,.85);const available=$('reader').hidden?window.innerWidth:Math.max(220,window.innerWidth-$('reader').offsetWidth-40);tx=available/2-p.x*scale;ty=window.innerHeight/2-p.y*scale;apply();}
function zoom(factor,x=innerWidth/2,y=innerHeight/2){const next=Math.max(.1,Math.min(2,scale*factor));tx=x-(x-tx)*next/scale;ty=y-(y-ty)*next/scale;scale=next;apply();}
$('fit').onclick=fit;$('zoom-in').onclick=()=>zoom(1.2);$('zoom-out').onclick=()=>zoom(1/1.2);
const wrap=$('map-wrap');
wrap.addEventListener('wheel',e=>{e.preventDefault();zoom(e.deltaY>0?.92:1.08,e.clientX,e.clientY);},{passive:false});
wrap.addEventListener('pointerdown',e=>{if(e.target.closest('button')||e.button!==0)return;drag={x:e.clientX-tx,y:e.clientY-ty};wrap.setPointerCapture(e.pointerId);wrap.classList.add('dragging');});
wrap.addEventListener('pointermove',e=>{if(drag){tx=e.clientX-drag.x;ty=e.clientY-drag.y;apply();}});
for(const event of ['pointerup','pointercancel'])wrap.addEventListener(event,()=>{drag=null;wrap.classList.remove('dragging');});
window.addEventListener('resize',fit);
function textSection(body,heading,text,cls=''){if(!text)return;body.append(el('h2',heading),el('div',text,'prose '+cls));}
function read(p){
  selected=p.key;for(const n of document.querySelectorAll('.floating'))n.hidden=true;$('reader').hidden=false;$('reader-category').textContent=p.category||'未分类';
  const body=$('reader-body');body.replaceChildren();
  body.append(el('div','@'+(p.author||'未知作者')+(p.created_at?' · '+new Date(p.created_at).toLocaleString():''),'reader-meta'));
  body.append(el('h1',(p.text||p.summary||'收藏内容').slice(0,65)));
  renderPersonal(body,p);
  const tags=el('div',null,'tags');for(const t of p.tags||[])tags.append(el('span','#'+t,'tag'));body.append(tags);
  if(p.organize_error)body.append(el('p','摘要尚未完成：'+p.organize_error,'warning'));
  if(p.vision_error)body.append(el('p','图片识别未完成：'+p.vision_error,'warning'));
  body.append(el('h2','原帖图文 · 原始资料'));
  function blocks(target,items){
    for(const block of items){
      if(block.type==='text')target.append(el('div',block.text,'prose original-text'));
      else if(block.type==='image'){
        const figure=el('figure',null,'post-image');
        if(block.state==='ready'&&/^\/api\/media\/[0-9a-f]{64}$/.test(block.local_url||'')){
          const img=el('img');img.src=block.local_url;img.alt=block.alt||'原帖图片';img.loading='lazy';img.decoding='async';
          img.onerror=()=>{img.hidden=true;figure.append(el('p','本地图片读取失败，请补存图片','warning'));};figure.append(img);
        }else figure.append(el('p','图片未保存：'+(block.error||state.media_archive?.paused||'等待下载，可在设置中补存图片'),'warning'));
        if(block.alt)figure.append(el('figcaption',block.alt));target.append(figure);
      }else if(block.type==='quote'){
        const quote=el('div',null,'quoted');quote.append(el('h2',block.relation==='retweeted'?'转发原文':'引用原文'));
        if(block.available)blocks(quote,block.blocks||[]);else quote.append(el('p','接口未提供引用原文，仅保留关联编号 '+block.post_id,'hint'));
        target.append(quote);
      }else if(block.type==='media_note')target.append(el('p',block.text,'hint'));
    }
  }
  if(p.document?.blocks)blocks(body,p.document.blocks);
  else textSection(body,'完整原文',p.text||'这条内容没有文字正文。');
  textSection(body,'AI 摘要 · 自动整理，原文以上方为准',p.summary,'summary-prose');
  const download=el('a','下载这条帖子的图文归档 ↓');download.href='/api/post-archive/'+encodeURIComponent(p.platform)+'/'+encodeURIComponent(p.external_id);body.append(download);
  textSection(body,'图片识别',p.vision);
  const alt=(p.media||[]).map(m=>m.alt_text).filter(Boolean);if(alt.length)textSection(body,'图片说明',alt.join('\n\n'));
  try{const u=new URL(p.url);if(u.protocol==='https:'&&u.hostname==='x.com'){const a=el('a','在 X 查看原帖 ↗');a.href=u.href;a.target='_blank';a.rel='noopener noreferrer';body.append(a);}}catch{}
  render();
}
$('close-reader').onclick=()=>{$('reader').hidden=true;selected=null;render();};$('locate').onclick=()=>{const p=posts.find(p=>p.key===selected);if(p)collapsed.delete(p.category||'未分类');setView('map');render();focus('post:'+selected);};
$('search-form').onsubmit=guarded(async e=>{e.preventDefault();await load(true);});
$('query').oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(guarded(()=>load(true)),300);};
for(const id of ['kind','category','reading','image-filter','folder-filter','sort','after-filter','before-filter','pinned-filter','failed-filter'])$(id).onchange=guarded(()=>load(true));
$('clear-search').onclick=guarded(async()=>{for(const id of ['query','kind','category','reading','image-filter','folder-filter','author-filter','tag-filter','after-filter','before-filter'])$(id).value='';$('pinned-filter').checked=false;$('failed-filter').checked=false;newOnly=false;$('new-only').classList.remove('primary');await load(true);});
$('more').onclick=guarded(()=>load(false));
for(const b of document.querySelectorAll('[data-mode]'))b.onclick=guarded(async()=>{
  const data={mode:b.dataset.mode,force:['both','organize'].includes(b.dataset.mode)&&$('force').checked};
  if(data.mode==='review'&&!window.confirm('将检查主题并按需整理最多 '+(state.review_plan?.max_this_run||0)+' 条帖子。DeepSeek 可能计费，继续？'))return;
  if(data.mode==='backfill'){data.sources=[$('bf-bookmarks').checked?'bookmarks':null,$('bf-timeline').checked?'timeline':null].filter(Boolean);data.max_posts=Number($('bf-posts').value);data.max_requests=Number($('bf-requests').value);if(!data.sources.length||!Number.isInteger(data.max_posts)||data.max_posts<1||!Number.isInteger(data.max_requests)||data.max_requests<1)throw Error('请选择来源并填写正整数限额');}
  await api('jobs',{method:'POST',body:JSON.stringify(data)});await refresh();notify('任务已开始，可在更新菜单查看进度');
});
 $('weekly-auto').onchange=guarded(async()=>{
   const control=$('weekly-auto');control.disabled=true;
   try{await api('review/settings',{method:'PATCH',body:JSON.stringify({enabled:control.checked})});}
   finally{control.disabled=false;await refresh();}
 });
 $('show-ai-prompts').onclick=guarded(async()=>{
   const panel=$('ai-prompts');
   if(!panel.hidden){panel.hidden=true;return;}
   const prompts=await api('review/prompts');
   const names={organize_post:'逐帖摘要和关键词',weekly_topics:'每周：生成主题',weekly_tags:'每周：重新给帖子打标签'};
   panel.replaceChildren();
   for(const [key,name] of Object.entries(names)){panel.append(el('h3',name),el('pre',prompts[key]));}
   panel.hidden=false;
 });
$('stop').onclick=guarded(async()=>{const d=await api('stop',{method:'POST'});notify(d.detail);});
$('resume-media').onclick=guarded(async()=>{const d=await api('media/resume',{method:'POST'});notify(d.detail);await refresh();});
$('resume').onclick=guarded(async()=>{await api('resume',{method:'POST'});await refresh();});
$('import').onclick=guarded(async()=>{const f=$('file').files[0];if(!f)throw Error('请先选择 JSON 文件');if(f.size>5000000)throw Error('文件不超过 5 MB');await api('import',{method:'POST',body:await f.text()});await refresh();await load(true);notify('资料已加入图谱');});
$('export').onclick=guarded(async()=>{const data=await api('export');const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));const a=el('a');a.href=url;a.download='knowledge-export.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){for(const p of document.querySelectorAll('.floating'))p.hidden=true;$('reader').hidden=true;}if(e.key==='/'&&!['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)&&!$('setup').open&&!$('x-connect').open){e.preventDefault();$('search-panel').hidden=false;$('query').focus();}});
function setView(value){view=value;$('map-wrap').hidden=view!=='map';$('list-view').hidden=view!=='list';$('toggle-view').textContent=view==='map'?'≡':'⌘';$('toggle-view').setAttribute('aria-label',view==='map'?'切换列表视图':'切换思维导图');renderList();}
$('toggle-view').onclick=()=>setView(view==='map'?'list':'map');
function renderList(){
  const container=$('list-items');container.replaceChildren();
  for(const p of posts){const b=el('button',null,'library-row');const pref=p.preferences||{};
    b.append(el('small',(pref.pinned?'置顶 · ':'')+(pref.read_at?'已读':'未读')+(pref.later?' · 稍后读':'')+' · '+(p.category||'未分类')+' · @'+(p.author||'未知作者')));
    b.append(el('div',title(p),'list-summary'));if(pref.note)b.append(el('small','我的笔记：'+pref.note));b.onclick=()=>read(p);container.append(b);}
}
async function openNew(category){for(const id of ['query','kind','reading','image-filter','folder-filter','author-filter','tag-filter','after-filter','before-filter'])$(id).value='';$('pinned-filter').checked=false;$('failed-filter').checked=false;newOnly=true;$('new-only').classList.add('primary');$('category').value=category||'';for(const panel of document.querySelectorAll('.floating'))panel.hidden=true;$('search-panel').hidden=false;$('reader').hidden=true;try{await load(true);}catch(e){notify(e.message);}}
$('new-only').onclick=guarded(async()=>{newOnly=!newOnly;$('new-only').classList.toggle('primary',newOnly);await load(true);});
async function savePreferences(p,changes){p.preferences=await api('posts/'+encodeURIComponent(p.platform)+'/'+encodeURIComponent(p.external_id)+'/preferences',{method:'PATCH',body:JSON.stringify(changes)});await refresh();await load(true);read(posts.find(item=>item.key===p.key)||p);notify('个人记录已保存');}
function renderPersonal(body,p){
  const pref=p.preferences||{}, actions=el('div',null,'reading-actions');
  for(const [text,changes] of [[pref.pinned?'取消置顶':'置顶',{pinned:!pref.pinned}],[pref.later?'移出稍后读':'稍后读',{later:!pref.later}],[pref.read_at?'标为未读':'标为已读',{read:!pref.read_at}]]){const b=el('button',text);b.onclick=guarded(()=>savePreferences(p,changes));actions.append(b);}body.append(actions);
  const detail=el('details',null,'personal-notes');detail.append(el('summary','我的笔记与收藏夹'));
  const textarea=el('textarea');textarea.id='reader-note';textarea.rows=4;textarea.placeholder='我为什么收藏这条？准备怎么用？';textarea.value=drafts.get(p.key)??pref.note??'';textarea.oninput=()=>drafts.set(p.key,textarea.value);detail.append(textarea);
  const folderChoices=el('div',null,'folder-choices');
  for(const folder of state.folders||[]){const label=el('label',null,'check'),input=el('input');input.type='checkbox';input.value=folder.id;input.checked=(pref.folders||[]).some(f=>f.id===folder.id);label.append(input,document.createTextNode(folder.name));folderChoices.append(label);}detail.append(folderChoices);
  const save=el('button','保存笔记与收藏夹');save.id='save-note';save.onclick=guarded(async()=>{const changes={note:textarea.value,folders:[...folderChoices.querySelectorAll('input:checked')].map(i=>Number(i.value))};await savePreferences(p,changes);drafts.delete(p.key);});detail.append(save);body.append(detail);
}
function renderFolders(){
  const chosen=$('folder-filter').value,key=JSON.stringify(state.folders||[]);
  if($('folder-filter').dataset.signature===key)return;
  $('folder-filter').replaceChildren(new Option('所有收藏夹',''),...(state.folders||[]).map(f=>new Option(f.name+'（'+f.count+'）',f.id)));$('folder-filter').value=chosen;$('folder-filter').dataset.signature=key;
  $('folder-manager').replaceChildren();for(const folder of state.folders||[]){const row=el('div',null,'folder-edit'),input=el('input');input.value=folder.name;input.maxLength=60;const b=el('button','重命名');b.onclick=guarded(async()=>{await api('folders/'+folder.id,{method:'PATCH',body:JSON.stringify({name:input.value})});await refresh();});row.append(input,b);$('folder-manager').append(row);}
}
$('create-folder').onclick=guarded(async()=>{await api('folders',{method:'POST',body:JSON.stringify({name:$('folder-name').value})});$('folder-name').value='';await refresh();notify('收藏夹已创建');});
$('save-price').onclick=guarded(async()=>{await api('metering/price',{method:'PUT',body:JSON.stringify({per_post:$('unit-price').value===''?null:Number($('unit-price').value)})});await refresh();});
function renderBackups(){
  const key=JSON.stringify(state.backups||[]);if($('backup-list').dataset.signature===key)return;$('backup-list').dataset.signature=key;$('backup-list').replaceChildren();
  for(const b of state.backups||[]){const row=el('div',null,'backup-entry');row.append(el('small',new Date(b.created_at*1000).toLocaleString()+' · '+b.posts+' 条 · '+(b.size/1048576).toFixed(1)+' MB'));
    const download=el('a','下载');download.href='/api/backups/'+b.name+'/download';const verify=el('button','验证恢复');verify.onclick=guarded(async()=>{const d=await api('backups/'+b.name+'/verify',{method:'POST'});notify(`验证通过：${d.posts} 条资料、${d.images} 张图片，可恢复`);});
    const restore=el('button','恢复');restore.onclick=guarded(async()=>{if(!window.confirm('恢复将替换当前资料、备注和图片。系统会先完整备份当前状态，恢复后暂停采集。确定恢复这份备份吗？'))return;await api('backups/'+b.name+'/restore',{method:'POST',body:JSON.stringify({confirmation:'RESTORE'})});location.reload();});row.append(download,verify,restore);$('backup-list').append(row);}
}
$('upload-backup').onclick=guarded(async()=>{const file=$('backup-file').files[0];if(!file)throw Error('请先选择备份 ZIP');await api('backups/upload',{method:'POST',body:file,headers:{'Content-Type':'application/zip'}});await refresh();notify('备份已导入并通过校验，尚未覆盖当前资料');});
setInterval(async()=>{if(!authenticated||busy||document.hidden)return;busy=true;try{const wasRunning=state.running;await refresh();if(wasRunning&&!state.running)await load(true);if(libraryReady&&visitBaseline===null)await beginVisit();}catch(err){notify(err.message);}finally{busy=false;}},5000);
render();fit();
(async()=>{
  try{
    const setup=await api('setup');
    if(!setup.configured){setupDialog();return;}
    await openLibrary();
    const outcome=new URLSearchParams(window.location.search).get('x');
    if(outcome){history.replaceState(null,'','/');}
    if(outcome==='retry')xDialog('X 未完成授权，请检查应用设置后重试。');
    else if(outcome==='connected')notify('X 已连接。确认费用后可解除采集暂停。');
    else if(!setup.x_connected)$('account').title='尚未连接 X，点击授权';
  }catch(err){notify(err.message);}
})();
