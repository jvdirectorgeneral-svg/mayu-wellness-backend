(() => {
 const base = location.pathname.replace(/\/$/, ''), key = location.hash.slice(1);
 const form = document.querySelector('form'), title = document.querySelector('h1'), msg = document.querySelector('#message');
 const advisor = document.querySelector('#advisor');
 const handoff = document.querySelector('#handoff');
 if (handoff) {
   handoff.action = base + '/whatsapp';
   handoff.elements.key.value = key;
 }
 function help() {
   if (!advisor) return;
   advisor.href='https://wa.me/593960245139?text='+encodeURIComponent('Hola, quisiera hablar con una asesora de Farmacia Mayu. No pude consultar mi pago de PayPhone. ¿Podemos revisar si hubo un cobro antes de continuar por WhatsApp?');
   advisor.textContent='Consultar por WhatsApp con una asesora';
   advisor.hidden=false;
   advisor.style.display='block';
 }
 let timer, generation = 0;
 form.action = base + '/iniciar';
 form.elements.key.value = key;
 async function status() {
   const current = ++generation;
   if (advisor) advisor.style.display = 'none';
   if (handoff) handoff.hidden = true;
   clearTimeout(timer);
   try {
     const r = await fetch(base + '/estado', {method:'POST', body:new URLSearchParams({key}), cache:'no-store'});
     if (generation !== current) return;
     if (!r.ok) { if(r.status===404 || r.status===422){form.hidden=true;msg.textContent='No se encontró la reserva. Vuelve al Marketplace para continuar.';help();return;} throw Error(); }
     const data = await r.json();
     if (generation !== current) return;
     title.textContent=data.title;
     msg.textContent=data.message;
     document.querySelector('#ref').textContent='Referencia '+data.reference+' · '+data.amount+' USD';
     form.hidden=!data.can_start;
     const transfer = handoff && data.can_transfer === true && data.outcome === 'declined';
     if (transfer) {
       handoff.querySelector('button').textContent = 'Continuar pago por WhatsApp';
       handoff.hidden = false;
       msg.textContent = 'Tu pedido ya está registrado. Puedes continuar con una asesora de Farmacia Mayu. Si ves un débito, espera a que lo verifiquemos antes de pagar.';
     }
     if (!transfer && advisor && (data.outcome === 'declined' || data.started || !data.can_start)
         && /^https:\/\/wa\.me\/593960245139\?text=/.test(data.advisor_url)) {
       advisor.href=data.advisor_url;
       advisor.textContent=data.whatsapp_pending ? 'Abrir pedido en WhatsApp' : data.outcome === 'declined' ? 'Continuar por WhatsApp con una asesora' : '¿Problemas con el pago? Consultar por WhatsApp';
       advisor.hidden=false;
       advisor.style.display='block';
     }
     form.querySelector('button').textContent=data.started?'Continuar con el pago':'Pagar con tarjeta de crédito o débito';
     if(data.remaining_seconds != null) timer=setTimeout(status, Math.max(500, data.remaining_seconds*1000+250));
   } catch (_) {
     if (generation !== current) return;
     form.hidden=true;
     msg.textContent='No se pudo consultar la reserva. Reintentando…';
     help();
     timer=setTimeout(status,5000);
   }
 }
 form.addEventListener('submit',()=>{form.querySelector('button').disabled=true;});
 window.addEventListener('pageshow',()=>{form.querySelector('button').disabled=false;status();});
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)status();});
})();
