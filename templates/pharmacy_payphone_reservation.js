(() => {
 const base = location.pathname.replace(/\/$/, ''), key = location.hash.slice(1);
 const form = document.querySelector('form'), title = document.querySelector('h1'), msg = document.querySelector('#message');
 let timer;
 form.action = base + '/iniciar';
 form.elements.key.value = key;
 async function status() {
   clearTimeout(timer);
   try {
     const r = await fetch(base + '/estado', {method:'POST', body:new URLSearchParams({key}), cache:'no-store'});
     if (!r.ok) { if(r.status===404 || r.status===422){form.hidden=true;msg.textContent='No se encontró la reserva. Vuelve al Marketplace para continuar.';return;} throw Error(); }
     const data = await r.json();
     title.textContent=data.title;
     msg.textContent=data.message;
     document.querySelector('#ref').textContent='Referencia '+data.reference+' · '+data.amount+' USD';
     form.hidden=!data.can_start;
     form.querySelector('button').textContent=data.started?'Continuar con el pago':'Pagar con tarjeta de crédito o débito';
     if(data.remaining_seconds != null) timer=setTimeout(status, Math.max(500, data.remaining_seconds*1000+250));
   } catch (_) { form.hidden=true;msg.textContent='No se pudo consultar la reserva. Reintentando…';timer=setTimeout(status,5000); }
 }
 form.addEventListener('submit',()=>{form.querySelector('button').disabled=true;});
 window.addEventListener('pageshow',()=>{form.querySelector('button').disabled=false;status();});
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)status();});
})();
