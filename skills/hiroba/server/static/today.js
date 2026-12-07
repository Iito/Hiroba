
const $$=s=>[...document.querySelectorAll(s)];
function toast(t){const e=document.getElementById('toast2');e.textContent=t;e.classList.add('show');setTimeout(()=>e.classList.remove('show'),2000)}
let busy=false;
async function send(card,action,note,confirmed){
  busy=true;
  const r=await fetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:card.dataset.path,sha:card.dataset.sha,action,note,confirmed:confirmed===true})});
  busy=false;
  if(!r.ok){toast(r.status===409?'This card changed. Reloading':'Error: '+await r.text());if(r.status===409)setTimeout(()=>location.reload(),900);return}
  card.classList.add('done');card.querySelectorAll('button,input').forEach(x=>x.disabled=true);
  toast({chose:'Decided '+note,accepted:'Accepted',rejected:'Rejected',refresh:'Asked for an update',dismissed:note?'Set aside until the agent answers':'Cleared',read:'Marked read',reopened:'Reopened'}[action]||'Done');
  setTimeout(()=>{card.remove();next()},700)
}
function fmt(card){const multi=card.dataset.multi==='1';const per={};
  card.querySelectorAll('.opt.sel').forEach(b=>{(per[b.dataset.q]=per[b.dataset.q]||[]).push(b.dataset.l)});
  const qs=Object.keys(per).sort((a,b)=>a-b);
  if(!qs.length)return '';
  if(!multi)return per[qs[0]].sort().join('+');
  const need=JSON.parse(card.dataset.qs);const miss=need.find(q=>!per[q]);if(miss)return 'MISSING:'+miss;
  return qs.map(q=>q+':'+per[q].sort().join('+')).join(' ')}
function paint(card){const v=fmt(card);const b=card.querySelector('.sendsel');if(!b)return;
  b.disabled=!v||v.startsWith('MISSING');b.textContent=!v?'Pick an option':v.startsWith('MISSING')?'Answer question '+v.slice(8):(card.classList.contains('go')?'Authorize ':'Send ')+v}
function note(card){const i=card.querySelector('input.nt');return i?i.value.trim():''}
// One finding on a findings card: Fix / Later / Won't fix / Ask (static/finding.js builds the body).
// A verdict collapses the row to "F2 fix · sent · Undo"; Undo sends reopened and brings the row back.
const FWORD={fix:'fix',later:'later',wontfix:"won't fix"};
function lock(row,on){row.querySelectorAll('button').forEach(x=>{x.disabled=on})}
async function fact(b){
  const row=b.closest('.fr'),card=b.closest('.c'),act=b.dataset.fact,i=card.querySelector('input.nt');
  if(row.dataset.busy)return;  // one POST per row at a time: a second click would record a second verdict
  const body=findingBody(card.dataset.path,row.dataset.item,row.dataset.fsha,act,i?i.value:'');
  if(!body){if(i){i.placeholder='Type your question, then Ask again';i.focus()}return}
  busy=true;row.dataset.busy='1';lock(row,true);
  let r;
  try{r=await fetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})}
  catch(e){busy=false;delete row.dataset.busy;lock(row,false);toast('Error: '+e.message);return}
  busy=false;delete row.dataset.busy;lock(row,false);
  if(!r.ok){const t=await r.text();toast(r.status===409?(t.startsWith('already decided')?'Already decided: undo first':'This finding changed. Reloading'):'Error: '+t);if(r.status===409)setTimeout(()=>location.reload(),900);return}
  if(act==='ask'){if(i){i.value='';i.placeholder='Question sent ✓'}toast('Question sent, the finding stays open');return}
  if(act==='undo'){clearTimeout(row._t);row.replaceChildren(...row._orig);row.classList.remove('sent');toast('Reopened');return}
  row._orig=[...row.childNodes];row.classList.add('sent');
  const t=document.createElement('span'),id=document.createElement('b'),u=document.createElement('button');
  id.textContent=row.dataset.item;t.className='fsent';t.append(id,' '+FWORD[act]+' · sent');
  u.className='b sm';u.dataset.fact='undo';u.textContent='Undo';
  row.replaceChildren(t,u);if(i)i.value='';
  // The refresh waits while Undo shows. When it expires the button goes too, so a refresh never drops a visible Undo.
  clearTimeout(row._t);row._t=setTimeout(()=>{u.remove();row.classList.remove('sent')},60000);toast('Sent: '+row.dataset.item+' '+FWORD[act])}
document.addEventListener('click',e=>{
  const fb=e.target.closest('[data-fact]');if(fb){fact(fb);return}
  const o=e.target.closest('.opt');const card=e.target.closest('.c');if(!card)return;
  if(o){const q=o.dataset.q,comb=o.dataset.combine==='1';
    if(!o.classList.contains('sel')&&!comb&&q){card.querySelectorAll('.opt[data-q="'+q+'"]').forEach(b=>b.classList.remove('sel'))}
    o.classList.toggle('sel');paint(card);return}
  const a=e.target.closest('[data-act]');if(!a)return;const act=a.dataset.act;
  if(act==='copy'){navigator.clipboard.writeText(a.dataset.v).then(()=>toast('Copied the go line'));return}
  if(act==='sendsel'){const v=fmt(card);if(!v||v.startsWith('MISSING'))return;const n=note(card);goOrSend(card,'chose',v+(n?' | '+n:''));return}
  if(act==='rec'){const v=card.dataset.rec;const n=note(card);goOrSend(card,'chose',v+(n?' | '+n:''));return}
  if(act==='asked'){const i=card.querySelector('input.nt');const q=i?i.value.trim():'';if(!q){if(i){i.placeholder='Type your question, then Ask again';i.focus()}return}ask(card,q);return}
  if(act==='accepted'&&card.classList.contains('go')){goOrSend(card,'accepted',note(card));return}
  send(card,act,note(card))
});
function goOrSend(card,action,value){
  if(!card.classList.contains('go')){send(card,action,value);return}
  if(card.querySelector('.confirmgo'))return;
  const acts=card.querySelector('.acts');acts.style.display='none';
  const bar=document.createElement('div');bar.className='confirmgo';
  const lbl=document.createElement('span');lbl.innerHTML='\u26a0 <b>Confirm prod go.</b> This authorizes: ';
  const code=document.createElement('code');code.textContent=card.dataset.goline||'the change on this card';lbl.appendChild(code);
  const ok=document.createElement('button');ok.className='b pri';ok.textContent='Confirm prod go';
  const no=document.createElement('button');no.className='b';no.textContent='Cancel';
  bar.appendChild(lbl);bar.appendChild(ok);bar.appendChild(no);acts.after(bar);
  ok.onclick=()=>send(card,action,value,true);
  no.onclick=()=>{bar.remove();acts.style.display=''};
}
async function ask(card,q){busy=true;
  const sel=fmt(card);const pre=(sel&&!sel.startsWith('MISSING'))?'About '+sel+': ':'';
  const r=await fetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:card.dataset.path,sha:card.dataset.sha,action:'asked',note:pre+q})});
  busy=false;
  if(!r.ok){toast(r.status===409?'This card changed. Reloading':'Error: '+await r.text());if(r.status===409)setTimeout(()=>location.reload(),900);return}
  // The card waits for the agent's answer, out of the lane (under "Waiting for an answer"), until the agent rewrites it.
  card.classList.add('done');card.querySelectorAll('button,input').forEach(x=>x.disabled=true);
  toast('Question sent, the card waits for the answer');setTimeout(()=>{card.remove();next()},700)}
function cards(){return $$('.c:not(.done)')}
function next(){const c=cards();const i=c.indexOf(document.activeElement);(c[i+1]||c[0])?.focus()}
document.addEventListener('keydown',e=>{
  if(e.target.matches('input,textarea'))return;
  const c=cards();const card=document.activeElement.closest?.('.c');
  if(e.key==='j'||e.key==='k'){const i=c.indexOf(card);const n=e.key==='j'?c[i+1]||c[0]:c[i-1]||c[c.length-1];n?.focus();e.preventDefault();return}
  if(!card)return;
  if(/^[1-9]$/.test(e.key)){const b=card.querySelectorAll('.opt')[+e.key-1];b?.click();return}
  const map={g:'[data-act=rec]',a:'[data-act=accepted]',s:'[data-act=sendsel]',x:'[data-act=dismissed]',u:'[data-act=refresh]'};
  if(map[e.key]){card.querySelector(map[e.key])?.click();return}
  if(e.key==='r'){if(!card.querySelector('[data-act=rejected]'))return;const i=card.querySelector('input.nt');if(i&&!i.value){i.placeholder='Why reject? Then press r again';i.focus();return}card.querySelector('[data-act=rejected]')?.click();return}
  if(e.key==='n'){card.querySelector('input.nt')?.focus();e.preventDefault();return}
  if(e.key==='o'){const l=card.querySelector('.t a');if(l)location.href=l.href}
});
// Background refresh. It must never move the reader: skip while they scroll or touch, swap only
// what changed, and pin the first visible card to the same screen position afterwards.
let lastTouch=0;['scroll','touchstart','touchmove','wheel'].forEach(t=>addEventListener(t,()=>{lastTouch=Date.now()},{passive:true}));
setInterval(()=>{const f=document.activeElement;if(busy||document.hidden||Date.now()-lastTouch<4000||$$('.opt.sel,.fr.sent').length||(f&&f.matches('input')&&f.value))return;
  fetch(location.href).then(r=>r.text()).then(h=>{if(Date.now()-lastTouch<4000)return;
  const d=new DOMParser().parseFromString(h,'text/html');
  const keep=f&&f.closest?.('.c')?.dataset.path;
  const vis=[...document.querySelectorAll('.c[data-path]')].find(c=>c.getBoundingClientRect().bottom>0);
  const anchor=vis&&{path:vis.dataset.path,top:vis.getBoundingClientRect().top}, y=scrollY;
  let changed=false;
  // A <details> the reader opened stays open: compare without the open attribute, and open the same ones again after the swap.
  // Each group's fold (Older, Already resolved, Waiting) has its own data-key, so opening one doesn't open the others.
  const dk=e=>(e.closest('.c')?.dataset.path||'')+'|'+(e.closest('.fr')?.dataset.item||'')+'|'+(e.classList.contains('more')?e.querySelector('summary').textContent:'')+'|'+(e.dataset.key||'');
  const opened=[...document.querySelectorAll('details[open]')].map(dk);
  const flat=h=>h.replace(/ open=""/g,'');
  ['#lane','#rail'].forEach(s=>{const n=d.querySelector(s),o=document.querySelector(s);if(n&&o&&flat(n.innerHTML)!==flat(o.innerHTML)){o.replaceWith(n);changed=true}});
  if(!changed)return;
  if(opened.length)document.querySelectorAll('details').forEach(e=>{if(opened.includes(dk(e)))e.open=true});
  if(keep){document.querySelector(`.c[data-path="${CSS.escape(keep)}"]`)?.focus({preventScroll:true})}
  const a=anchor&&document.querySelector(`.c[data-path="${CSS.escape(anchor.path)}"]`);
  if(a)scrollBy(0,a.getBoundingClientRect().top-anchor.top);else scrollTo(0,y)})},15000);
window.addEventListener('load',()=>{if(location.hash!=='#nofocus')cards()[0]?.focus({preventScroll:true})});
