(function(){const sw=document.getElementById('lan-sw');if(!sw)return;const msg=document.getElementById('lan-msg');
sw.addEventListener('change',async()=>{const want=sw.checked,away=sw.dataset.here!=='1';
if(!want&&away&&!confirm('Turn off Other machines? This browser is on another machine, so it is cut off at once, and only the hub\'s own machine can turn it back on.')){sw.checked=true;return}
sw.disabled=true;msg.textContent='';
try{const r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({other_machines:want})});
if(r.ok){if(!want&&away){msg.textContent='Off. This browser can no longer reach the hub.';return}location.reload();return}
sw.checked=!want;msg.textContent=r.status===401?'Sign in first: open /login in this browser.':await r.text()}
catch(e){sw.checked=!want;msg.textContent='Could not reach the hub.'}
sw.disabled=false})})()
