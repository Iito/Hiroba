
const B = document.body.dataset;
const $ = id => document.getElementById(id);
function toast(t){const e=$('toast');e.textContent=t;e.classList.add('show');setTimeout(()=>e.classList.remove('show'),1800)}
async function post(url, body){
  const r = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(!r.ok){toast(await r.text());return false} return true;
}
function go(url){location.href = url || location.href}
async function takeover(allow,id){if(await post('/api/takeover',{path:B.path,id,allow})){toast(allow?'Handed over':'Refused');setTimeout(()=>go(),400)}}
// Archive takes the card out of the queue; the page stays, offering the undo.
async function archiveCard(){
  if(!await post('/api/archive',{path:B.path,sha:B.sha})) return;
  const box=document.createElement('div'); box.className='upd archived';
  const undo=document.createElement('button'); undo.className='sm'; undo.textContent='Undo';
  undo.onclick=async()=>{if(await post('/api/unarchive',{path:B.path})){toast('Restored');setTimeout(()=>go(),400)}};
  box.append('Archived. ', undo);
  document.querySelector('.crumbs').after(box);
  document.querySelector('.crumbs .arch').disabled=true;
  const bar=$('vbar'); if(bar) bar.remove();
}
async function reopen(){if(await post('/api/decision',{path:B.path,action:'reopened',note:'',sha:B.sha})){toast('Reopened');setTimeout(()=>go(),400)}}
async function ack(){if(await post('/api/decision',{path:B.path,action:'dismissed',note:'',sha:B.sha})){toast('Done');setTimeout(()=>go(B.next||'/'),400)}}
let asked = '';
const HINT = {rejected:'Why? (optional) Then press it again', refresh:'What should be re-checked? (optional) Then press Update again', dismissed:'Why not now? (optional) Then press Not now again', asked:'Your question or instruction, then press Ask again'};
// A decided card is read-only (B.locked) and shows what was chosen, not the recommendation.
const picked = new Set(JSON.parse((B.locked==='1'?B.chosen:B.rec)||'[]'));
function fmtChoice(ids){if(B.multi!=='1')return ids.slice().sort().join('+');const per={};
  ids.forEach(i=>{const q=i.match(/^\d+/)[0];(per[q]=per[q]||[]).push(i.slice(q.length))});
  return Object.keys(per).sort((a,b)=>a-b).map(q=>q+':'+per[q].sort().join('+')).join(' ')}
function missingQ(ids){if(B.multi!=='1')return null;const qs=JSON.parse(B.qs||'[]');return qs.find(q=>!ids.some(i=>i.match(/^\d+/)[0]===q))||null}
function paint(){document.querySelectorAll('button.opt').forEach(b=>b.classList.toggle('sel',picked.has(b.dataset.l)));
  document.querySelectorAll('li.optli').forEach(li=>{const on=picked.has(li.dataset.optid);li.classList.toggle('sel',on);if(li.getAttribute('role'))li.setAttribute('aria-checked',on?'true':'false')});
  const g=$('gosel'); if(g){const l=[...picked]; g.textContent=l.length?(B.isgo==='1'?'✓ Authorize ':'✓ Go ')+fmtChoice(l):'Pick options ↓'; g.disabled=false; g.classList.toggle('need',!l.length);const r=$('gorec'); if(r)r.hidden=l.length>0&&fmtChoice(l)===r.dataset.rec}}
function padBars(){const bars=[...document.querySelectorAll('.bar')].filter(b=>getComputedStyle(b).display!=='none');
  const h=Math.max(0,...bars.map(b=>b.offsetHeight)); const m=document.querySelector('main'); if(m) m.style.paddingBottom=(h+24)+'px'}
function toggleOpt(l){
  if(B.locked==='1')return;
  if(picked.has(l)){picked.delete(l);paint();return}
  const btn=[...document.querySelectorAll('button.opt')].find(b=>b.dataset.l===l);
  if(btn&&btn.dataset.combine!=='1'&&btn.dataset.q){document.querySelectorAll('button.opt[data-q="'+btn.dataset.q+'"]').forEach(b=>picked.delete(b.dataset.l))}
  picked.add(l);paint();}
// The options of question q (a number, or '' on a one-question card), where the reviewer should look: the
// bullets in the text when they are pickable there, else the block at the bottom.
function optTarget(q){
  const lis=[...document.querySelectorAll('li.optli')].filter(li=>!q||li.dataset.q===q);
  if(lis.length){const set=new Set(lis);const lst=lis[0].closest('ul,ol');return lst&&[...lst.children].filter(c=>c.classList.contains('optli')).every(c=>set.has(c))?lst:lis[0]}
  return document.querySelector('#decide .qgrp[data-q="'+q+'"]')||document.querySelector('#decide .opts')||$('decide')}
function flash(el){el.classList.remove('flash');void el.offsetWidth;el.classList.add('flash');setTimeout(()=>el.classList.remove('flash'),1600)}
// Scroll the options of question q to the middle of what the fixed top and bottom bars leave visible, and flash them.
function showChoices(q){
  const el=optTarget(q||''); if(!el)return;
  const tb=$('topbar'),top=tb&&getComputedStyle(tb).position==='fixed'?tb.offsetHeight:0;
  const bot=Math.max(0,...[...document.querySelectorAll('.bar')].filter(b=>getComputedStyle(b).display!=='none').map(b=>b.offsetHeight));
  const r=el.getBoundingClientRect(),room=innerHeight-top-bot;
  const want=r.height>room-16?top+8:top+(room-r.height)/2;
  scrollBy({top:r.top-want,behavior:'smooth'});flash(el)}
// Option bullets in the rendered text (`- **(a) Title.** why`) become pick targets, in step with the buttons.
// Only when they match the server's own list exactly (data-optmap): else the text stays as written.
function enhanceOptions(){
  let map;try{map=JSON.parse(B.optmap||'[]')}catch(e){return}
  if(!map.length||!window.pairOptionBullets)return;
  const found=[];
  // A report has buttons only for its ## Questions section: an example bullet in the analysis stays plain text.
  const qh=B.ctype==='reports'?[...document.querySelectorAll('#view .md h1,#view .md h2,#view .md h3,#view .md h4')].find(h=>/^questions$/i.test(h.textContent.trim())):null;
  document.querySelectorAll('#view .md li').forEach(li=>{
    if(li.closest('#decide'))return;
    const f=li.firstElementChild;const lead=[...li.childNodes].find(n=>n.nodeType!==3||n.textContent.trim());
    const m=f&&f.tagName==='STRONG'&&lead===f&&f.textContent.match(/^\(([a-z])\)/);
    if(m)found.push({li,l:m[1],code:!!li.closest('pre,code'),before:!!(qh&&!(qh.compareDocumentPosition(li)&Node.DOCUMENT_POSITION_FOLLOWING))})});
  const ids=pairOptionBullets(found,map);if(!ids)return;
  const rec=new Set(JSON.parse(B.rec||'[]')),lock=B.locked==='1',chosen=new Set(JSON.parse(B.chosen||'[]'));
  found.filter(x=>!x.code&&!x.before).forEach((x,k)=>{
    const li=x.li,m=map[k],id=ids[k];
    li.classList.add('optli');li.dataset.optid=id;li.dataset.q=m[2];li.dataset.combine=m[3]?'1':'0';
    if(!lock){li.tabIndex=0;li.setAttribute('role',m[3]?'checkbox':'radio');li.setAttribute('aria-checked','false')}
    else li.classList.add('locked');
    if(li.parentElement)li.parentElement.classList.add('optlist');
    const box=document.createElement('span');box.className='optbox';box.setAttribute('aria-hidden','true');li.prepend(box);
    // tags sit on their own line above the title, so they never squeeze it
    const tags=[];if(rec.has(id)){li.classList.add('rec');tags.push(['rectag','recommended'])}
    if(lock&&chosen.has(id))tags.push(['mine','your pick']);
    if(tags.length){const t=document.createElement('span');t.className='opttags';tags.forEach(([c,x])=>{const e=document.createElement('span');e.className=c;e.textContent=x;t.append(e)});box.after(t)}
    if(lock)return;
    li.addEventListener('click',e=>{if(e.target.closest('a,button,input,textarea'))return;if(String(getSelection()).trim())return;toggleOpt(id)});
    li.addEventListener('keydown',e=>{if(e.target!==li||(e.key!==' '&&e.key!=='Enter'))return;e.preventDefault();e.stopPropagation();toggleOpt(id)})});
  paint()}
let pendingGo=null;
function armGo(action,note){pendingGo={action,note};const p=$('goconfirm');p.querySelector('.gl').textContent=B.goline||'the change on this card';p.style.display='flex';setTimeout(padBars,0);p.scrollIntoView({block:'center'})}
function cancelGo(){pendingGo=null;$('goconfirm').style.display='none'}
async function confirmGo(){if(!pendingGo)return;const g=pendingGo;pendingGo=null;$('goconfirm').style.display='none';
  if(await post('/api/decision',{path:B.path,action:g.action,note:g.note,sha:B.sha,confirmed:true})){toast('Prod go confirmed');setTimeout(()=>go(B.next||'/'),500)}}
async function choose(letters){
  if(B.locked==='1')return;
  const l=(letters||[...picked]).slice().sort(); if(!l.length && B.hasopts==='1'){toast('Pick an option first');showChoices(B.multi==='1'?JSON.parse(B.qs||'[]')[0]:'');return}
  const miss=missingQ(l); if(miss){toast('Answer question '+miss+' too');showChoices(miss);return}
  const extra=[($('dnote')&&$('dnote').value.trim())||'', $('note').value.trim()].filter(Boolean).join(' / ');
  const note=(l.length?fmtChoice(l):'go')+(extra?' | '+extra:'');
  if(B.isgo==='1'){armGo('chose',note);return}
  if(await post('/api/decision',{path:B.path,action:'chose',note,sha:B.sha})){toast(l.length?'Decided: '+fmtChoice(l):'Go');setTimeout(()=>go(B.next||'/'),400)}
}
async function decide(action){
  if(action!=='accepted' && asked!==action){
    asked=action; $('reasonbox').style.display='block'; setTimeout(padBars,0); $('note').placeholder=HINT[action]; $('note').focus(); return}
  const q=$('note').value.trim();
  if(action==='accepted'&&B.isgo==='1'){armGo('accepted',q||'go');return}
  if(action==='asked'){
    if(!q){toast('Type your question first');return}
    const picks=(B.hasopts==='1'&&picked.size)?'About '+fmtChoice([...picked])+': ':'';
    const dn=($('dnote')&&$('dnote').value.trim())||'';
    if(await post('/api/decision',{path:B.path,action:'asked',note:picks+q+(dn?' / '+dn:''),sha:B.sha})){
      toast('Question sent');setTimeout(()=>go(B.next||'/'),500)}
    return}
  if(await post('/api/decision',{path:B.path,action,note:[q, ($('dnote')&&$('dnote').value.trim())||''].filter(Boolean).join(' / '),sha:B.sha})){
    toast({accepted:'Accepted',rejected:'Rejected',refresh:'Update requested',dismissed:'Set aside'}[action]); setTimeout(()=>go(B.next||'/'),400)}
}
async function markRead(){if(await post('/api/decision',{path:B.path,action:'read',note:'',sha:B.sha})){toast('Marked read');setTimeout(()=>go(B.next||'/'),400)}}
// One finding on a findings card (static/finding.js builds the body). The page reloads to show the new state.
async function fclick(b){
  const row=b.closest('[data-item]'),act=b.dataset.fact,n=$('fnote')?$('fnote').value:'';
  if(row.dataset.busy)return;  // one POST per finding at a time: a second click would record a second verdict
  const body=findingBody(B.path,row.dataset.item,row.dataset.fsha,act,n);
  if(!body){toast('Type your question in the note box first');if($('fnote'))$('fnote').focus();return}
  const btns=[...row.querySelectorAll('button')];
  row.dataset.busy='1';btns.forEach(x=>{x.disabled=true});
  const ok=await post('/api/decision',body);
  delete row.dataset.busy;
  if(ok){toast({fix:'Fix',later:'Later',wontfix:"Won't fix",ask:'Question sent',undo:'Reopened'}[act]+' · '+row.dataset.item);setTimeout(()=>go(),400)}
  else btns.forEach(x=>{x.disabled=false});
}
document.addEventListener('click',e=>{const b=e.target.closest('[data-fact]');if(b)fclick(b)});
function edit(on){document.body.classList.toggle('editing',on!==false);setTimeout(padBars,0);if(on!==false){($('ed-draft')||$('ed-raw')).focus();preview()}}
async function save(){
  const d=$('ed-draft'), p=$('ed-plat');
  if(d&&p&&d.value!==d.defaultValue&&p.value===p.defaultValue) p.value = B.kind==='slack' ? toMrkdwn(d.value) : d.value;
  const body = $('ed-raw') ? {path:B.path,sha:B.sha,content:$('ed-raw').value}
                           : {path:B.path,sha:B.sha,draft:$('ed-draft').value,platform:$('ed-plat')?$('ed-plat').value:''};
  if(await post('/api/save',body)){toast('Saved, now pending');setTimeout(()=>go(),400)}
}
// an email card copies its body without the Subject line (plat-body): a text that starts `Subject:` pastes as a link on iOS
function copyText(){const e=$('plat-body')||$('plat-src');navigator.clipboard.writeText(e.textContent).then(()=>toast(e.id==='plat-body'?'Copied the body':'Copied'))}
// Markdown -> Slack mrkdwn, good enough to start from; review before saving.
function toMrkdwn(md){
  const map = JSON.parse(B.mentions||'{}');
  return md
    .replace(/\*\*(.+?)\*\*/g,'*$1*')
    .replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g,'<$2|$1>')
    .replace(/^(\s*)[-*] /gm,'$1• ')
    .replace(/(^|[^\w<])@([A-Za-z][\w.-]*)/g,(m,p,n)=>map[n]?p+'<@'+map[n]+'>':m);
}
function sync(){
  if(!$('ed-plat')) return;
  $('ed-plat').value = B.kind==='slack' ? toMrkdwn($('ed-draft').value) : $('ed-draft').value;
  preview(); toast('Platform text updated from draft');
}
function esc(s){return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
// static/preview.js renders the text as the destination app shows it (format from Settings).
function platHtml(t){
  const names = Object.fromEntries(Object.entries(JSON.parse(B.mentions||'{}')).map(([n,i])=>[i,n]));
  return window.platformRender ? platformRender(B.fmt||'text',t,{names,sender:B.sender||'You',platform:B.kind}) : '<pre>'+esc(t)+'</pre>';
}
function preview(){
  const src = $('ed-plat') ? $('ed-plat').value : null;
  if(src!==null && $('ed-prev')) $('ed-prev').innerHTML = platHtml(src);
}
// Drafts quote outside text (Slack, GitHub), so raw HTML in them is shown as text, never run,
// only Markdown's own tags and attributes survive, and web images show as links: a script here could press Accept.
const SAFE_URL=/^(https?:|mailto:)/i;
function renderMd(){
  if(!window.marked) return;
  document.querySelectorAll('.md').forEach(e=>{
    const src=e.querySelector('.md-src'); if(!src) return;
    // parsed into an inert template and cleaned there (static/preview.js cleanMd): set straight on the
    // page, an <img onerror> would run before any filter saw it
    const frag=window.renderGfm?renderGfm(src.textContent):null;
    if(!frag){e.textContent=src.textContent;return}
    e.replaceChildren(frag);
    // a GitHub PR or issue link reads as its number; web links open in a new tab
    e.querySelectorAll('a[href]').forEach(a=>{
      const h=a.getAttribute('href');
      if(!SAFE_URL.test(h)){a.removeAttribute('href');return}
      if(/^https?:\/\//i.test(h)){a.target='_blank';a.rel='noopener'}
      const m=h.match(/^https:\/\/github\.com\/[^/]+\/[^/]+\/(?:pull|issues)\/(\d+)/);
      if(m) a.textContent='#'+m[1];
    });
    // ```mermaid fences become diagrams; the source text is kept as-is, mermaid draws it
    e.querySelectorAll('pre > code.language-mermaid').forEach(c=>{
      const d=document.createElement('div'); d.className='mermaid-diagram'; d.textContent=c.textContent;
      c.parentNode.replaceWith(d);
    });
  });
  renderMermaid();
}
// mermaid.min.js is ~2.7 MB, so it loads only on a page that has a diagram. securityLevel strict:
// labels are sanitized and click handlers are off, since a diagram may come from outside text.
// Tapping a diagram opens it full screen: pinch or the +/- buttons zoom, drag scrolls, Esc or x closes.
function zoomDiagram(n){
  const svg=n.querySelector('svg'); if(!svg) return;
  const vb=(svg.getAttribute('viewBox')||'').split(/[ ,]+/).map(Number);
  const base=vb[2]||svg.getBoundingClientRect().width;
  const ov=document.createElement('div'); ov.className='mz';
  ov.innerHTML="<div class='mz-bar'><button data-z='-1' aria-label='Zoom out'>&minus;</button>"+
    "<span class='mz-pct'></span><button data-z='1' aria-label='Zoom in'>+</button>"+
    "<button data-z='0' aria-label='Fit'>Fit</button><button class='mz-x' aria-label='Close'>&times;</button></div><div class='mz-in'></div>";
  const box=ov.querySelector('.mz-in'), c=svg.cloneNode(true);
  c.removeAttribute('style'); c.removeAttribute('width'); c.removeAttribute('height'); box.appendChild(c);
  document.body.appendChild(ov); document.body.style.overflow='hidden';
  const fit=()=>Math.min(1,(box.clientWidth-16)/base);
  let k=fit();
  const set=v=>{k=Math.max(0.2,Math.min(6,v)); c.style.width=(base*k)+'px'; ov.querySelector('.mz-pct').textContent=Math.round(k*100)+'%'};
  set(k);
  const close=()=>{ov.remove(); document.body.style.overflow=''; removeEventListener('keydown',key)};
  const key=e=>{if(e.key==='Escape') close(); if(e.key==='+'||e.key==='=') set(k*1.25); if(e.key==='-') set(k/1.25)};
  addEventListener('keydown',key);
  ov.querySelector('.mz-x').onclick=close;
  ov.querySelectorAll('[data-z]').forEach(b=>b.onclick=()=>{const z=+b.dataset.z; set(z>0?k*1.25:z<0?k/1.25:fit())});
  box.addEventListener('wheel',e=>{if(e.ctrlKey||e.metaKey){e.preventDefault(); set(k*(e.deltaY<0?1.1:1/1.1))}},{passive:false});
  // pinch: two fingers scale from the distance when they touched down
  let d0=0,k0=k; const dist=t=>Math.hypot(t[0].clientX-t[1].clientX,t[0].clientY-t[1].clientY);
  box.addEventListener('touchstart',e=>{if(e.touches.length===2){d0=dist(e.touches); k0=k}},{passive:true});
  box.addEventListener('touchmove',e=>{if(e.touches.length===2&&d0){e.preventDefault(); set(k0*dist(e.touches)/d0)}},{passive:false});
  box.addEventListener('touchend',()=>{d0=0},{passive:true});
}
function renderMermaid(){
  const nodes=[...document.querySelectorAll('.mermaid-diagram:not([data-processed])')];
  if(!nodes.length) return;
  const go=()=>{
    const t=document.documentElement.dataset.theme;
    const dark=t?t==='dark':matchMedia('(prefers-color-scheme: dark)').matches;
    mermaid.initialize({startOnLoad:false,securityLevel:'strict',theme:dark?'dark':'default'});
    mermaid.run({nodes}).then(()=>nodes.forEach(n=>{
      n.title='Tap to zoom'; n.addEventListener('click',()=>zoomDiagram(n));
    })).catch(()=>{});
  };
  if(window.mermaid) return go();
  const sc=document.createElement('script'); sc.src='/_static/mermaid.min.js'; sc.onload=go;
  document.head.appendChild(sc);
}
document.addEventListener('DOMContentLoaded',()=>{
  renderMd();
  enhanceOptions();
  paint(); padBars(); window.addEventListener('resize',padBars);
  if(window.ResizeObserver) document.querySelectorAll('.bar').forEach(b=>new ResizeObserver(padBars).observe(b));
  document.querySelectorAll('.platprev[data-src]').forEach(e=>e.innerHTML=platHtml(e.dataset.src));
  ['ed-plat','ed-draft'].forEach(i=>$(i)&&$(i).addEventListener('input',preview));
  if(B.sha) setInterval(async()=>{
    try{const r=await fetch('/api/sha?path='+encodeURIComponent(B.path));const j=await r.json();
      if(j.sha!==B.sha) $('changed').style.display='block'}catch(e){}
  },8000);
});
document.addEventListener('keydown',e=>{
  const typing = /TEXTAREA|INPUT/.test(document.activeElement.tagName);
  if((e.metaKey||e.ctrlKey) && e.key==='Enter' && document.body.classList.contains('editing')){e.preventDefault();save();return}
  if(e.key==='Escape'){edit(false);document.activeElement.blur();return}
  if(e.key==='Enter' && document.activeElement.id==='note' && !e.shiftKey && asked){e.preventDefault();decide(asked);return}
  if(typing||e.metaKey||e.ctrlKey||e.altKey) return;
  if(!B.path && e.key==='j'){const a=document.querySelector('.row');a&&go(a.href)}
  if(!B.path) return;
  // decisions, findings and reports have no whole-card Accept or Reject (a findings card or report has no Update either)
  // (B.ctype is the card's type: "findings" or "reports", empty for a platform of that name the reviewer configured)
  const CARDWIDE=B.kind==='decisions'||B.ctype==='findings'||B.ctype==='reports';
  if(B.kind==='decisions'||(B.ctype==='reports'&&B.hasopts==='1')){
    const opts=[...document.querySelectorAll('button.opt')];
    if(/^[1-9]$/.test(e.key) && opts[+e.key-1]){toggleOpt(opts[+e.key-1].dataset.l);return}
    if(e.key==='g'){B.hasopts==='1'?choose(JSON.parse(B.rec||'[]').length?JSON.parse(B.rec):null):choose([]);return}
    if(e.key==='Enter' && !typing){choose();return}
    if(e.key==='n'){decide('dismissed');return}
  }
  if(e.key==='a' && !CARDWIDE) decide('accepted');
  else if(e.key==='r' && !CARDWIDE) decide('rejected');
  else if(e.key==='u' && !B.ctype) decide('refresh');
  else if(e.key==='e'){e.preventDefault();edit(true)}
  else if(e.key==='j' && B.next) go(B.next);
  else if(e.key==='k' && B.prev) go(B.prev);
  else if(e.key==='c' && $('plat-src')) copyText();
});
