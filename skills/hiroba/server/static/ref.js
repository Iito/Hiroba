
async function refPost(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const t = await r.text();
  if(!r.ok){ alertBox(t || r.status); return null }
  try{ return JSON.parse(t) }catch(e){ return {} }
}
function alertBox(msg){ const el=document.getElementById('rf-err'); if(el){ el.textContent=msg; el.style.display='block' } }
function refForm(id){ const f=document.getElementById(id); const o={}; for(const el of f.querySelectorAll('[name]')) o[el.name]=el.value; return o }
async function refSave(formId, extra){
  const o = Object.assign(refForm(formId), extra||{});
  if(o.version!==undefined) o.version = o.version===''? null : Number(o.version);
  const res = await refPost('/api/refui/save', o);
  if(res) location.href = '/ref/' + res.kind + '/' + res.id;
}
async function refRestore(ref, v){ if(await refPost('/api/refui/restore', {ref:ref, version:v})) location.reload() }
async function refVerify(ref){ if(await refPost('/api/refui/verify', {ref:ref})) location.reload() }
async function refUnlink(f, rel, t){ if(await refPost('/api/refui/unlink', {ref:f, from:f, rel:rel, to:t})) location.reload() }
// Search runs by POST so the words never reach a URL, the address bar or the hub's log. Trade-off: a search is not a
// page in the browser's history, so Back leaves the Reference instead of undoing a search.
async function refSearch(){
  const f = refForm('rf-search');
  const res = await refPost('/api/refui/search', {q:f.q, kind:f.kind, retired:f.retired==='1'});
  if(res && typeof res.html==='string') document.getElementById('rf-rows').innerHTML = res.html;
}
function refTab(a){
  document.querySelector('#rf-search [name=kind]').value = a.dataset.kind;
  for(const t of document.querySelectorAll('.rf .tabs a')) t.classList.toggle('on', t===a);
  refSearch();
  return false;
}
// An entry's body as Markdown, through the cards' renderer (preview.js, loaded after this file): raw HTML stays text.
document.addEventListener('DOMContentLoaded', () => {
  const src = document.getElementById('rf-src'), box = document.getElementById('rf-body');
  if(src && box && window.marked && window.platformRender){
    box.innerHTML = window.platformRender('markdown', src.textContent);
    box.classList.add('rendered');
    // ```mermaid fences become diagrams, drawn as on a card (app.js renderMermaid)
    box.querySelectorAll('pre > code.language-mermaid').forEach(c=>{
      const d=document.createElement('div'); d.className='mermaid-diagram'; d.textContent=c.textContent;
      c.parentNode.replaceWith(d);
    });
    if(window.renderMermaid) window.renderMermaid();
  }
});
