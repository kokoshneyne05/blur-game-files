const go=document.querySelector('#go'),status=document.querySelector('#status'),progress=document.querySelector('#progress');
go.onclick=async()=>{go.disabled=true;progress.hidden=false;progress.value=0;status.textContent='Загружаю…';
const bytes=new Uint8Array(25165824), started=performance.now();
const ctrl=new AbortController(),timer=setTimeout(()=>ctrl.abort(),120000);
let length=0;
try{
 const r=await fetch('/data-24m.bin',{credentials:'omit',cache:'no-store',signal:ctrl.signal});
 if(!r.ok||!r.body)throw Error('HTTP '+r.status);
 const reader=r.body.getReader();
 for(;;){const {value,done}=await reader.read();if(done)break;if(length+value.length>bytes.length)throw Error('лишние данные'); bytes.set(value,length); length+=value.length;progress.value=length;status.textContent=(length/1048576).toFixed(1)+' из 24 МиБ';}
 const actual=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),b=>b.toString(16).padStart(2,'0')).join('');
 if(length!==bytes.length||actual!=='78e8fecd08b0d4af9e790f614a0902da0dcbb9f90b6e21829edb4821d5f8fd53')throw Error('файл не совпал');
 status.textContent='Готово: скачано 24 из 24 МиБ, файл целый. Время: '+((performance.now()-started)/1000).toFixed(1)+' с.';
}catch(error){ctrl.abort();status.textContent='Не удалось: получено '+(length/1048576).toFixed(2)+' из 24 МиБ ('+(error.name==='AbortError'?'вышло время':error.message)+').';}
finally{clearTimeout(timer);go.disabled=false;}};
