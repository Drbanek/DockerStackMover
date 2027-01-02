async function loadProxyCandidates(){
 const select=document.getElementById("stackDomainTarget");if(!select||!selectedStackId)return;
 select.innerHTML='<option value="">Načítám…</option>';
 try{const d=await getJson("/api/stacks/"+selectedStackId+"/proxy/candidates");select.innerHTML="";
  (d.candidates||[]).forEach(c=>{const o=document.createElement("option");o.value=c.service+"|"+c.container_port;o.textContent=c.service+":"+c.container_port+(c.container?" · "+c.container:"");select.appendChild(o)});
  if(!select.options.length)select.innerHTML='<option value="">Nebyla nalezena služba s TCP portem</option>';
 }catch(e){select.innerHTML='<option value="">Chyba načtení služeb</option>'}
}
async function saveStackDomain(){
 if(!selectedStackId)return;
 const host=(document.getElementById("stackDomainHost").value||"").trim(),target=(document.getElementById("stackDomainTarget").value||""),state=document.getElementById("stackDomainState");
 if(!host){state.textContent="Zadej doménu.";return}
 const parts=target.split("|"),payload={host:host};if(parts.length===2){payload.service=parts[0];payload.container_port=Number(parts[1])}
 state.textContent="Přidávám směrování, provádím redeploy a synchronizuji Traefik…";
 try{
  const r=await fetch("/api/stacks/"+selectedStackId+"/proxy/routes",{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrfToken},body:JSON.stringify(payload)});
  const raw=await r.text();let d={};try{d=JSON.parse(raw)}catch(_){}
  if(!r.ok)throw new Error(d.detail||raw||("HTTP "+r.status));
  state.textContent="✓ "+d.host+" → "+d.service+":"+d.container_port+" · čekám na veřejné DNS, pak se publikuje Traefik routa a vydá certifikát";
  document.getElementById("stackDomainHost").value="";
  await loadStackPage(selectedStackId,"domains");
 }catch(e){if(state)state.textContent="✕ "+String(e.message||e);else alert("Nové vydání certifikátu selhalo: "+String(e.message||e))}
}
async function deleteStackRoute(routeId,host){
 if(!selectedStackId||!confirm("Smazat směrování "+host+"?"))return;
 const state=document.getElementById("stackDomainState");state.textContent="Mažu směrování…";
 try{const r=await fetch("/api/stacks/"+selectedStackId+"/proxy/routes/"+Number(routeId),{method:"DELETE",headers:{"X-CSRF-Token":csrfToken}});if(!r.ok)throw new Error(await r.text());state.textContent="✓ Směrování smazáno.";await loadStackPage(selectedStackId,"domains")}catch(e){if(state)state.textContent="✕ "+String(e.message||e);else alert("Nové vydání certifikátu selhalo: "+String(e.message||e))}
}
async function adoptLegacyRoute(host){
 if(!selectedStackId)return;
 const state=document.getElementById("stackDomainState");state.textContent="Přebírám "+host+" do DSM správy…";
 try{const r=await fetch("/api/stacks/"+selectedStackId+"/proxy/adopt",{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrfToken},body:JSON.stringify({host:host})});const raw=await r.text();let d={};try{d=JSON.parse(raw)}catch(_){}
  if(!r.ok)throw new Error(d.detail||raw||("HTTP "+r.status));state.textContent="✓ "+d.host+" převzato → "+d.service+":"+d.container_port+" · backend "+d.backend_port;await loadStackPage(selectedStackId,"domains")
 }catch(e){if(state)state.textContent="✕ "+String(e.message||e);else alert("Nové vydání certifikátu selhalo: "+String(e.message||e))}
}
async function syncStackProxy(stackId){const state=document.getElementById("stackDomainState");state.className="muted";state.textContent="Synchronizuji Traefik…";try{const r=await fetch("/api/stacks/"+Number(stackId)+"/proxy/sync",{method:"POST",headers:{"X-CSRF-Token":csrfToken}});const raw=await r.text();let d={};try{d=JSON.parse(raw)}catch(_){}if(!r.ok)throw new Error(d.detail||raw);state.textContent=d.configured?"✓ Traefik synchronizován · "+d.site+" · backend "+d.lan_ip:"Traefik nemá co nastavit"+(d.reason?" · "+d.reason:"")}catch(e){state.className="error";state.textContent="✕ "+e.message}}
let stackRows=[];
async function loadStacks(){
 const box=document.getElementById("stacks");loading(box,"Načítám stacky…");
 try{stackRows=await getJson("/api/inventory")}catch(error){if(!box.dataset.ready)box.innerHTML='<div class="error item">'+esc(error.message)+"</div>";return error}
 loaded(box);stackRows.sort((a,b)=>a.name.localeCompare(b.name));renderStackList();if(hasPerm("dashboard_read"))loadCertOverview(false);
}
function renderStackList(){
 const box=document.getElementById("stacks"),q=document.getElementById("stackFilter").value.trim().toLowerCase(),certs=(certOverview&&certOverview.certs)||[],hosts=s=>certs.filter(c=>Number(c.stack_id)===Number(s.id)).map(c=>c.host);
 const rows=stackRows.filter(s=>!q||[s.name,s.endpoint].concat(hosts(s)).some(x=>String(x).toLowerCase().includes(q)));
 box.innerHTML=rows.map(s=>"<a class='stackRow' href='#stacks/"+Number(s.id)+"'><strong>"+esc(s.name)+"</strong><span class='muted'>"+esc(s.endpoint)+"</span><span>"+dpBadge(s.status)+"</span><span class='stackSsl' data-stack='"+Number(s.id)+"'></span></a>").join("")||"<div class='muted'>"+(stackRows.length?"Nic neodpovídá hledání.":"Na serverech zatím není žádný stack.")+"</div>";
 renderStackSsl(certs);
}
function renderDomains(data){
 const domains=document.getElementById("domains");domains.innerHTML=data.domains.length?"":'<div class="muted">Zatím žádná doména</div>';
 data.domains.forEach(domain=>{
  const actions=[];if(domain.managed&&domain.id&&hasPerm("migrations")){const b=rbButton("Smazat",()=>deleteStackRoute(domain.id,domain.host),"danger");actions.push(b)}else if(domain.legacy&&hasPerm("migrations"))actions.push(rbButton("Převzít do správy",()=>adoptLegacyRoute(domain.host)));
  const item=rbItem("",[],actions),text=item.firstChild,host=String(domain.host||"");
  text.innerHTML="<a class='domain' target='_blank' rel='noopener' href='"+(domain.https?"https":"http")+"://"+esc(host)+"'>"+esc(host)+"</a> <span class='muted'>→ "+esc(domain.managed&&domain.service?domain.service+":"+domain.container_port:"backend "+domain.port+(domain.service?" · "+domain.service:""))+"</span>";
  const cert=document.createElement("div");cert.className="certInfo muted";cert.dataset.host=host.toLowerCase();cert.textContent="Certifikát: načítám…";text.appendChild(cert);domains.appendChild(item)});
 if(data.domains.length)loadStackCerts(data.stack.id);
}
let movePolling=null;
async function openMove(){
 const id=selectedStackId,select=document.getElementById("targetSelect"),form=document.getElementById("moveForm"),box=document.getElementById("preflight");
 // A running or unconfirmed move is picked up again, also after a page reload.
 try{const job=(await getJson("/api/migrations")).find(j=>j.stack_id===id&&["queued","running","rollback"].includes(j.status)||j.status==="success"&&j.result&&!j.result.finalized&&[j.stack_id,j.result.target_stack_id].includes(id));
  if(selectedStackId!==id)return;
  if(job){form.style.display="none";renderMigration(job);if(job.status!=="success"&&movePolling!==job.id)pollMigration(job.id);return}
 }catch(_){}
 form.style.display="";box.innerHTML="";select.innerHTML="<option>Načítám…</option>";
 try{const data=await getJson("/api/stacks/"+id+"/targets");select.innerHTML="";data.targets.forEach(t=>select.add(new Option(t.name,t.id)));if(!data.targets.length)select.add(new Option("Žádný dostupný cílový NODE",""))}
 catch(error){select.innerHTML="";box.innerHTML='<div class="error item">'+esc(error.message)+"</div>";return}
 if(select.value)loadAdvisor(id);
}
const preflightSteps=[["source_target","Zdroj a cíl"],["target_ready","Připravenost cíle"],["stack_name","Kolize názvu stacku"],["ports","Kolize portů"],["volumes","Kolize volumes"],["bind_mounts","Bind mounty"],["proxy_lan_ip","Proxy LAN IP"],["proxy_site","Proxy lokality"],["dns_cutover","DNS cutover"],["data_capacity","Kapacita DATA /srv"]];
function renderPreflightProgress(box){
 box.innerHTML="<div style='margin-top:12px'><strong>Průběh pre-flight kontroly</strong></div>"+preflightSteps.map((x,i)=>"<div id='preflight-step-"+x[0]+"' style='padding:3px 0'><span class='preflightIcon' style='display:inline-block;width:22px'>"+(i===0?"◌":"○")+"</span><span>"+esc(x[1])+"</span><small class='muted preflightDetail' style='margin-left:8px'></small></div>").join("");
}
function updatePreflightStep(id,status,detail){
 const row=document.getElementById("preflight-step-"+id);if(!row)return;
 const icon=row.querySelector(".preflightIcon"),d=row.querySelector(".preflightDetail");
 icon.textContent=status==="done"?"✓":status==="error"?"✕":status==="warning"?"!":"◌";
 icon.style.color=status==="done"?"#86efac":status==="error"?"#f87171":status==="warning"?"#fbbf24":"";
 if(d&&detail)d.textContent=detail;
 if(status==="done"||status==="warning"){let n=row.nextElementSibling;if(n){const ni=n.querySelector(".preflightIcon");if(ni&&ni.textContent==="○")ni.textContent="◌"}}
}
async function runPreflight(){
 const targetId=Number(document.getElementById("targetSelect").value),box=document.getElementById("preflight");
 if(!targetId){box.innerHTML='<div class="error item">Vyber cílový NODE.</div>';return}
 renderPreflightProgress(box);
 try{
  const r=await fetch("/api/stacks/"+selectedStackId+"/preflight-v2/"+targetId+"/stream",{cache:"no-store"});
  if(!r.ok)throw new Error(await r.text());
  const reader=r.body.getReader(),decoder=new TextDecoder();let buf="",data=null;
  while(true){const z=await reader.read();if(z.done)break;buf+=decoder.decode(z.value,{stream:true});const lines=buf.split("\\n");buf=lines.pop();for(const line of lines){if(!line.trim())continue;const e=JSON.parse(line);if(e.type==="progress")updatePreflightStep(e.step,e.status,e.detail||"");else if(e.type==="error")throw new Error(e.detail||"Pre-flight selhal");else if(e.type==="result")data=e.result}}
  if(!data)throw new Error("Pre-flight skončil bez výsledku.");
  const result=document.createElement("div");result.style.marginTop="10px";result.className=data.ready?"ready":"notReady";
  result.textContent=data.ready?"✓ Připraveno k migraci. Můžeš spustit bezpečný přesun.":"✕ Migrace zatím není připravena. Nejdřív oprav neúspěšné kontroly.";box.appendChild(result);
  if(data.ready){const actions=document.createElement("div");actions.className="actions";const migrate=document.createElement("button");migrate.className="success";migrate.textContent="Zahájit bezpečný přesun";migrate.onclick=function(){startMigration(targetId)};actions.appendChild(migrate);box.appendChild(actions)}
 }catch(error){const err=document.createElement("div");err.className="error";err.style.marginTop="8px";err.textContent=error.message;box.appendChild(err)}
}

let certPollTimer=null;
function fmtCertDate(v){if(!v)return"?";const d=new Date(v);return isNaN(d)?String(v):d.toLocaleString("cs-CZ",{day:"numeric",month:"numeric",year:"numeric",hour:"2-digit",minute:"2-digit"})}
function renderCertInfo(box,c,stackId){
 box.innerHTML="";box.className="certInfo";
 const text=document.createElement("span");
 if(c.not_after&&c.valid){
  const iss=String(c.issuer||""),io=(iss.match(/O\s*=\s*([^,\/]+)/)||[])[1]||"",icn=(iss.match(/CN\s*=\s*([^,\/]+)/)||[])[1]||"",issuer=((io?io.trim()+" ":"")+icn.trim()).trim()||iss;
  const days=Number(c.days_left);
  text.className=days<14?"certWarn":"certOk";
  text.textContent="🔒 "+issuer+" · vydán "+fmtCertDate(c.not_before)+" · platný do "+fmtCertDate(c.not_after)+" ("+days+" dní)";
 }else if(c.not_after){
  text.className="certBad";
  text.textContent="⚠ Neplatný certifikát"+(c.default_cert?" (Traefik default – Let's Encrypt nevydal)":"")+" · "+(c.verify||"")+" · platný do "+fmtCertDate(c.not_after);
 }else{text.className="certBad";text.textContent="⚠ Certifikát nenalezen"}
 box.appendChild(text);
 const task=c.task;
 if(task&&task.state){const t=document.createElement("div");t.className=task.state==="error"?"certBad":task.state==="ok"?"certOk":"muted";t.textContent=(task.state==="running"?"⏳ ":task.state==="ok"?"✓ ":"✕ ")+task.message;box.appendChild(t)}
 const running=task&&task.state==="running";
 const btn=document.createElement("button");btn.className="secondary";btn.dataset.permission="migrations";btn.style.marginLeft="10px";btn.textContent="Vygenerovat nový";btn.disabled=!!running;
 if(typeof hasPerm==="function"&&!hasPerm("migrations"))btn.style.display="none";btn.onclick=()=>renewStackCert(stackId,c.host);box.appendChild(btn);
 return running;
}
async function loadStackCerts(stackId){
 clearTimeout(certPollTimer);
 const boxes=Array.from(document.querySelectorAll("#domains .certInfo"));if(!boxes.length)return;
 try{
  const d=await getJson("/api/stacks/"+Number(stackId)+"/proxy/certs");
  if(Number(stackId)!==Number(selectedStackId))return;
  let running=false;
  boxes.forEach(box=>{const c=(d.certs||[]).find(x=>x.host===box.dataset.host);if(c){if(renderCertInfo(box,c,stackId))running=true}else{box.textContent="Certifikát: bez údajů"}});
  if(running)certPollTimer=setTimeout(()=>loadStackCerts(stackId),10000);
 }catch(e){boxes.forEach(b=>{b.className="certInfo certBad";b.textContent="Certifikát: "+String(e.message||e)})}
}
async function renewStackCert(stackId,host){
 if(!confirm("Vygenerovat nový certifikát pro "+host+"?\n\nUložený certifikát se odstraní z acme.json (vytvoří se záloha) a Traefik na této lokalitě se restartuje (krátký výpadek všech webů za touto PROXY).\nLet's Encrypt povoluje max. 5 stejných certifikátů týdně."))return;
 const state=Number(stackId)===Number(selectedStackId)?document.getElementById("stackDomainState"):null;if(state)state.textContent="Spouštím nové vydání certifikátu pro "+host+"…";
 try{const r=await fetch("/api/stacks/"+Number(stackId)+"/proxy/certs/renew",{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrfToken},body:JSON.stringify({host:host})});const raw=await r.text();let d={};try{d=JSON.parse(raw)}catch(_){}
  if(!r.ok)throw new Error(d.detail||raw||("HTTP "+r.status));if(state)state.textContent="⏳ "+host+": "+((d.task||{}).message||"probíhá");if(selectedStackId)loadStackCerts(selectedStackId);loadCertOverview(false)
 }catch(e){if(state)state.textContent="✕ "+String(e.message||e);else alert("Nové vydání certifikátu selhalo: "+String(e.message||e))}
}

/* ---- SSL overview: dashboard card, dashboard stack cards, stack table column ---- */
let certOverview=null,certOverviewPromise=null,certOverviewTimer=null;
function certIssuer(c){const iss=String(c.issuer||""),io=(iss.match(/O\s*=\s*([^,\/]+)/)||[])[1]||"",icn=(iss.match(/CN\s*=\s*([^,\/]+)/)||[])[1]||"";return((io?io.trim()+" ":"")+icn.trim()).trim()||iss}
function certLevel(c){if(c.task&&c.task.state==="running")return"pending";if(!c.valid)return"bad";if(c.days_left!=null&&c.days_left<14)return"warn";return"ok"}
function certShort(c){if(c.task&&c.task.state==="running")return"⏳ "+c.task.message;if(c.error)return"✕ "+c.error;if(!c.not_after)return"⚠ certifikát nenalezen";if(!c.valid)return"⚠ neplatný"+(c.default_cert?" (Traefik default)":"");return"🔒 do "+new Date(c.not_after).toLocaleDateString("cs-CZ")+" ("+c.days_left+" dní)"}
async function loadCertOverview(force){
 if(certOverviewPromise&&!force)return certOverviewPromise;
 const box=document.getElementById("dashboardCerts");if(box&&!certOverview)box.innerHTML='<div class="muted">Kontroluji certifikáty na PROXY serverech…</div>';if(force)rbEl("refreshState").textContent="Kontroluji certifikáty na PROXY serverech…";
 certOverviewPromise=(async()=>{
  try{certOverview=await getJson("/api/proxy/certs"+(force?"?refresh=1":""));renderCertOverview();if(force)rbEl("refreshState").textContent="Zkontrolováno "+new Date().toLocaleTimeString("cs-CZ")}
  catch(e){if(box&&!certOverview)box.innerHTML='<div class="error item">'+esc(e.message||e)+'</div>';document.querySelectorAll(".stackSsl").forEach(td=>td.innerHTML="<span class='certBad'>chyba</span>")}
  finally{certOverviewPromise=null}
 })();
 return certOverviewPromise;
}
function renderCertOverview(){
 const certs=(certOverview&&certOverview.certs)||[];
 const box=document.getElementById("dashboardCerts");
 if(box){
  if(!certs.length){box.innerHTML='<div class="muted">Žádné domény se SSL.</div>'}
  else{
   const bad=certs.filter(c=>certLevel(c)==="bad").length,warn=certs.filter(c=>certLevel(c)==="warn").length;
   let html="<div class='certSummary'><span class='certOk'>"+(certs.length-bad-warn)+" v pořádku</span>"+(warn?" · <span class='certWarn'>"+warn+" brzy vyprší</span>":"")+(bad?" · <span class='certBad'>"+bad+" neplatných</span>":"")+"<span class='muted'> · kontrola "+fmtCertDate(certOverview.checked_at)+"</span></div>";
   html+="<div class='tableWrap'><table class='certTable'><thead><tr><th>DOMÉNA</th><th>STACK</th><th>VYDAVATEL</th><th>VYDÁN</th><th>PLATNÝ DO</th><th>ZBÝVÁ</th><th>STAV</th><th></th></tr></thead><tbody>";
   certs.forEach((c,i)=>{const lvl=certLevel(c);const stateTxt=lvl==="pending"?"⏳ "+esc(c.task.message):lvl==="bad"?"⚠ "+(c.error?esc(c.error):c.default_cert?"Traefik default – nevydán":esc(c.verify||"neplatný")):lvl==="warn"?"brzy vyprší":"✓ platný";const taskNote=c.task&&c.task.state==="error"?"<div class='certBad'>✕ "+esc(c.task.message)+"</div>":c.task&&c.task.state==="ok"?"<div class='certOk'>✓ "+esc(c.task.message)+"</div>":"";
    const real=c.not_after&&!c.default_cert;html+="<tr class='cert-"+lvl+"'><td><a href='https://"+esc(c.host)+"' target='_blank' rel='noopener'>"+esc(c.host)+"</a></td><td><a href='#"+(c.stack_id?"stacks/"+Number(c.stack_id):"stacks")+"'>"+esc(c.stack||"—")+"</a></td><td>"+esc(real?certIssuer(c):"—")+"</td><td>"+esc(real?fmtCertDate(c.not_before):"—")+"</td><td>"+esc(real?fmtCertDate(c.not_after):"—")+"</td><td>"+(real&&c.days_left!=null?esc(c.days_left)+" dní":"—")+"</td><td class='cert"+(lvl==="ok"?"Ok":lvl==="warn"?"Warn":lvl==="bad"?"Bad":"Pending")+"'>"+stateTxt+taskNote+"</td><td>"+(c.stack_id&&(typeof hasPerm!=="function"||hasPerm("migrations"))?"<button class='secondary' data-renew='"+i+"'"+(lvl==="pending"?" disabled":"")+">Vygenerovat nový</button>":"")+"</td></tr>"});
   html+="</tbody></table></div>";
   if(certOverview.errors&&certOverview.errors.length)html+="<div class='error rbHelp'>"+certOverview.errors.map(esc).join("<br>")+"</div>";
   box.innerHTML=html;labelCells(box.querySelector("table"));
   box.querySelectorAll("[data-renew]").forEach(b=>{const c=certs[Number(b.dataset.renew)];b.onclick=()=>renewStackCert(c.stack_id,c.host)});
  }
 }
 // dashboard stack cards: colour domain pills and add expiry line
 document.querySelectorAll(".stackCard .stackDomains .domain[data-host]").forEach(p=>{const c=certs.find(x=>x.host===p.dataset.host);p.classList.remove("cert-ok","cert-warn","cert-bad","cert-pending");if(!c)return;p.classList.add("cert-"+certLevel(c));p.title=certShort(c)});
 document.querySelectorAll(".stackCard[data-stack]").forEach(card=>{const own=certs.filter(c=>Number(c.stack_id)===Number(card.dataset.stack));let line=card.querySelector(".stackSslLine");if(!own.length){if(line)line.remove();return}if(!line){line=document.createElement("div");line.className="stackSslLine";card.appendChild(line)}line.innerHTML=stackSslSummary(own)});
 renderStackSsl(certs);
 clearTimeout(certOverviewTimer);
 if(certs.some(c=>c.task&&c.task.state==="running"))certOverviewTimer=setTimeout(()=>loadCertOverview(false),10000);
}
function renderStackSsl(certs){
 document.querySelectorAll(".stackSsl[data-stack]").forEach(td=>{const own=certs.filter(c=>Number(c.stack_id)===Number(td.dataset.stack));td.innerHTML=own.length?stackSslSummary(own):"<span class='muted'>—</span>"});
}
function stackSslSummary(own){
 const lvls=own.map(certLevel);const worst=lvls.includes("bad")?"bad":lvls.includes("warn")?"warn":lvls.includes("pending")?"pending":"ok";
 const cls=worst==="ok"?"certOk":worst==="warn"?"certWarn":worst==="bad"?"certBad":"muted";
 if(own.length===1)return"<span class='"+cls+"' title='"+esc(own[0].host)+"'>"+esc(certShort(own[0]))+"</span>";
 const valid=own.filter(c=>c.days_left!=null&&c.valid).map(c=>c.days_left);const min=valid.length?Math.min.apply(null,valid):null;
 const badCount=lvls.filter(l=>l==="bad").length;
 return"<span class='"+cls+"' title='"+esc(own.map(c=>c.host+": "+certShort(c)).join("\n"))+"'>"+(badCount?"⚠ "+badCount+"/"+own.length+" neplatné":"🔒 "+own.length+" domén")+(min!=null?" · nejbližší za "+min+" dní":"")+"</span>";
}
