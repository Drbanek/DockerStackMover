/* Stacks: deploy, edit, redeploy, start/stop, logs, history. Uses the helpers from backups.js. */
let deployData=null,deployOpen=null,deployLogTimer=null;
const DP="/api/deploy",dpKinds={create:"nový stack",update:"úprava",current:"stav před úpravou",app:"aktualizace aplikace",key:"klíč pro aktualizace"};
const dpStatus=s=>({1:["running","Běží"],2:["stopped","Zastavený"],3:["running","Nasazuje se"],4:["stopped","Chyba nasazení"]})[s]||["stopped","Neznámý"];
const dpBadge=s=>"<span class='badge "+dpStatus(s)[0]+"'>"+dpStatus(s)[1]+"</span>";
async function dpGet(url){try{return await getJson(url)}catch(e){let m=e.message;try{m=JSON.parse(m).detail||m}catch(_){}throw new Error(m)}}
function dpCard(id,title){const card=rbEl(id);card.innerHTML="<div class='header'><strong>"+esc(title)+"</strong></div><div class='body'></div>";return{card:card,body:card.querySelector(".body")}}
async function openNewStack(){
 const box=rbEl("dpNew");if(box.querySelector("#dpCompose"))return; // keep what was typed
 deployData=await dpGet(DP);openDeployEditor(null);
}
async function loadStackPage(id,tab,silent){
 const fresh=selectedStackId!==id;
 if(fresh){
  selectedStackId=id;selectedDetail=null;deployOpen=null;clearTimeout(certPollTimer);
  rbEl("stackTitle").textContent="Načítám…";["stackMeta","stackActions","containers","volumes","domains","stackBackup","stackUpdates","preflight","advisorBox","dpVersions","dpEditor","stackDomainState"].forEach(x=>{rbEl(x).innerHTML=""});rbEl("dpLogs").style.display="none";rbEl("dpDelete").style.display="none";
 }
 let detail,deploy;
 try{[detail,deploy]=await Promise.all([dpGet("/api/stacks/"+id+"/detail"),canDeploy()?dpGet(DP+"/stacks/"+id):null])}
 catch(e){if(selectedStackId!==id)return;if(!selectedDetail){rbEl("stackTitle").textContent="Stack se nepodařilo načíst";rbEl("stackMeta").innerHTML="<span class='error'>"+esc(e.message)+"</span>"}return e}
 if(selectedStackId!==id)return;
 const entering=!silent||!selectedDetail;selectedDetail=detail;deployOpen=deploy;
 renderStackHead(detail,deploy);
 if(tab==="overview")renderContainers(detail,deploy);
 if(!entering)return;
 if(tab==="compose"&&!(rbEl("dpEditor").dataset.stack===String(id)&&rbEl("dpEditor").dataset.dirty&&rbEl("dpEditor").childElementCount))openDeployEditor(deploy);
 if(tab==="domains"){renderDomains(detail);loadProxyCandidates()}
 if(tab==="updates")loadStackUpdates(id);
 if(tab==="backup")renderStackBackup(detail.stack.name);
 if(tab==="move")openMove();
 if(tab==="history")renderVersions(deploy);
}
function renderStackHead(d,deploy){
 const id=d.stack.id,name=d.stack.name,status=d.stack.status;
 rbEl("stackTitle").innerHTML=esc(name)+" "+dpBadge(status);rbEl("stackMeta").textContent=d.stack.endpoint+" · "+d.containers.filter(c=>c.state==="running").length+" z "+d.containers.length+" kontejnerů běží"+(d.domains.length?" · "+d.domains.map(x=>x.host).join(", "):"");
 const box=rbEl("stackActions");if(!deploy||box.dataset.shown===id+":"+status&&box.childElementCount)return;box.dataset.shown=id+":"+status;box.innerHTML="";
 const act=a=>async()=>{if(a==="stop"&&!confirm("Zastavit "+name+"?"))return;await rbSend("POST",DP+"/stacks/"+id+"/"+a);await loadStackPage(id,navView.tab.id,true)};
 box.append(status===2?rbButton("Spustit",act("start"),""):rbButton("Zastavit",act("stop")),rbButton("Stáhnout nové image",async()=>{if(!confirm("Stáhnout aktuální image a znovu nasadit "+name+"? Stack bude krátce nedostupný."))return;const d=await dpGet(DP+"/stacks/"+id);await deploySend("PUT",DP+"/stacks/"+id,{compose:d.compose,env:d.env,base:d.base,pull:true},name)}),rbButton("Smazat",()=>openDeployDelete(deployOpen),"danger"));
}
function renderContainers(d,deploy){
 const cs=rbEl("containers");cs.innerHTML=d.containers.length?"":"<div class='muted'>Žádné kontejnery</div>";
 d.containers.forEach(k=>cs.appendChild(rbItem(k.name,[k.image,{css:k.state==="running"&&!String(k.status).includes("unhealthy")||String(k.status).includes("(0)")?"certOk":"certBad",text:k.status}],deploy?[rbButton("Logy",()=>openDeployLogs(d.stack.id,k))]:[])));
 rbEl("volumes").innerHTML=d.volumes.map(v=>"<div class='item'><strong>"+esc(v.name)+"</strong></div>").join("")||"<div class='muted'>Stack nemá žádné named volumes.</div>";
}
function renderVersions(d){
 const vs=rbEl("dpVersions");vs.innerHTML=d.versions.length?"":"<div class='muted'>Historie začne první úpravou v DSM.</div>";
 d.versions.forEach(v=>vs.appendChild(rbItem(rbDate(v.created_at)+" · "+(dpKinds[v.kind]||v.kind),[v.username,{css:({ok:"certOk",failed:"certBad",warning:"certWarn"})[v.status]||"muted",text:v.message||"Probíhá"}],[rbButton("Načíst do editoru",async()=>{const x=await dpGet(DP+"/stacks/"+d.id+"/versions/"+v.id),now=await dpGet(DP+"/stacks/"+d.id);openDeployEditor(Object.assign({},now,x),"Verze z "+rbDate(v.created_at)+". Data ve volumes se tím nevrací.");rbEl("dpEditor").dataset.dirty="1";go("stacks/"+d.id+"/compose")})])));
}
async function renderStackBackup(name){
 const box=rbEl("stackBackup");box.innerHTML="<div class='muted'>Načítám…</div>";let plan=null;
 if(hasPerm("admin")){await loadRemoteBackups();if(!selectedDetail||selectedDetail.stack.name!==name)return;plan=remoteBackups&&remoteBackups.policies.find(p=>p.stack_name===name)}
 box.innerHTML="";
 if(hasPerm("admin")&&remoteBackups){
  const last=remoteBackups.runs.find(r=>r.kind==="backup"&&r.stack_name===name),has=remoteBackups.destinations.length;
  box.appendChild(rbItem("Pravidelná záloha",[plan?(plan.schedule==="manual"?"Jen ručně":"Příští "+rbDate(plan.next_run_at)):has?"Stack se zatím nezálohuje.":"Nejdřív přidej úložiště v Zálohy → Úložiště.",last?{css:last.status==="ok"?"certOk":last.status==="failed"?"certBad":"muted",text:"Poslední "+rbDate(last.created_at)+" · "+rbStatus(last.status)}:""],
   (plan?[rbButton("Zálohovat teď",async()=>{await rbSend("POST",RB+"/policies/"+encodeURIComponent(name)+"/run");go("backups/runs")},"")]:[]).concat(has?[rbButton(plan?"Upravit plán":"Nastavit zálohování",()=>deployBackup(name),plan?null:"")]:[rbButton("Přidat úložiště",()=>go("backups/storage"))])));
  if(has)box.appendChild(rbItem("Obnova ze zálohy",["Vrátí data, nebo vytvoří celý stack na jiném NODE."],remoteBackups.destinations.map(d=>rbButton("Zálohy · "+d.name,()=>{go("backups/restore");return showRemoteSnapshots(d,name)}))));
 }
 box.appendChild(rbItem("Lokální snapshot",["Rychlá kopie dat na stejném disku. Stack se krátce zastaví."],[rbButton("Vytvořit snapshot",backupSelectedStack)]));
}
async function deployBackup(name){
 go("backups/plans");await loadRemoteBackups();if(!remoteBackups)return;
 const plan=remoteBackups.policies.find(p=>p.stack_name===name);openPolicyForm(plan);if(!plan){rbEl("rbStack").value=name;rbEl("rbStack").onchange()}
}
function openDeployEditor(d,note){
 const host=d?"dpEditor":"dpNew",other=rbEl(d?"dpNew":"dpEditor");other.innerHTML="";const c=dpCard(host,d?"Compose a proměnné":"Nový stack");c.card.dataset.stack=d?d.id:"";delete c.card.dataset.base;delete c.card.dataset.dirty;c.card.oninput=()=>{c.card.dataset.dirty="1"};
 c.body.innerHTML=(note?"<div class='certWarn rbHelp'>"+esc(note)+"</div>":"")+(d&&d.git?"<div class='certWarn rbHelp'>Stack je v Portaineru napojený na Git. Uložením odsud se toto napojení zruší.</div>":"")+
  (d?"":"<div class='formgrid settingsGrid'>"+rbField("Název","dpName","placeholder='moje-aplikace' autocomplete='off'")+"<label>NODE<select id='dpNode'></select></label></div>")+
  "<label class='rbWide'>Compose<textarea id='dpCompose' rows='18' spellcheck='false' placeholder='services:&#10;  web:&#10;    image: nginx:1.29&#10;    expose:&#10;      - \"80\"'></textarea></label><label class='rbWide'>Proměnné prostředí, na každém řádku NAZEV=hodnota<textarea id='dpEnv' rows='6' spellcheck='false'></textarea></label>"+
  (d?"<label class='rbCheck rbHelp'><input type='checkbox' id='dpPull'> Stáhnout aktuální verzi image</label>":"")+"<div class='muted rbHelp'>Soukromé image fungují, když je registr přidaný v Portaineru (Registries).</div><div id='dpCheck'></div>";
 if(d){rbEl("dpCompose").value=d.compose;rbEl("dpEnv").value=d.env}else deployData.nodes.forEach(n=>rbEl("dpNode").add(new Option(n.name,n.id)));
 rbEl("dpCompose").onkeydown=e=>{if(e.key==="Tab"&&!e.shiftKey){e.preventDefault();const t=e.target,p=t.selectionStart;t.setRangeText("  ",p,t.selectionEnd,"end")}};
 const body=()=>({stack_id:d?d.id:null,base:d?rbEl("dpEditor").dataset.base||d.base:undefined,name:d?d.name:rbEl("dpName").value.trim(),endpoint_id:d?d.endpoint_id:Number(rbEl("dpNode").value),compose:rbEl("dpCompose").value,env:rbEl("dpEnv").value,pull:d?rbEl("dpPull").checked:false});
 const check=async()=>{const box=rbEl("dpCheck");box.textContent="Kontroluji…";let r;try{r=await rbSend("POST",DP+"/check",body())}catch(e){r={errors:[e.message],warnings:[]}}
  box.innerHTML=r.errors.map(x=>"<div class='item certBad'>✕ "+esc(x)+"</div>").join("")+r.warnings.map(x=>"<div class='item certWarn'>! "+esc(x)+"</div>").join("")+(r.errors.length||r.warnings.length?"":"<div class='item certOk'>✓ Kontrola nenašla žádný problém</div>");return r};
 const a=document.createElement("div");a.className="actions";a.append(rbButton(d?"Zahodit změny":"Zrušit",async()=>{if(!d){rbEl("dpNew").innerHTML="";go("stacks/list");return}openDeployEditor(await dpGet(DP+"/stacks/"+d.id))}),rbButton("Zkontrolovat",check),rbButton(d?"Uložit a nasadit":"Nasadit",async()=>{
  const r=await check();if(r.errors.length)return;
  if((r.warnings.length||d)&&!confirm((r.warnings.length?"Kontrola našla upozornění ("+r.warnings.length+"). ":"")+(d?"Nasadit změny? Změněné služby se restartují.":"Nasadit i tak?")))return;
  try{await deploySend(d?"PUT":"POST",DP+"/stacks"+(d?"/"+d.id:""),body(),body().name)}catch(e){rbEl("dpCheck").innerHTML="<div class='item certBad'>✕ "+esc(e.message)+"</div>"}},""));
 c.body.appendChild(a);
}
async function deploySend(method,url,body,name){
 const job=(await rbSend(method,url,body)).job_id,box=rbEl("dpState");
 const show=(css,text)=>{box.innerHTML="<div class='item "+css+"'></div>";box.firstChild.textContent=text};
 show("muted","◌ "+name+": nasazuji, stahování image může trvat několik minut…");window.scrollTo(0,0);
 let j={status:"deploying"};
 while(j.status==="deploying"){await new Promise(r=>setTimeout(r,2000));try{j=await dpGet(DP+"/jobs/"+job);if(j.status==="deploying"&&j.message)show("muted","◌ "+name+": "+j.message+"…")}catch(e){show("muted","◌ "+name+": čekám na odpověď DSM…")}}
 show({ok:"certOk",warning:"certWarn",failed:"certBad"}[j.status],({ok:"✓ ",warning:"! ",failed:"✕ "})[j.status]+name+": "+j.message);
 deployData=await dpGet(DP);const s=deployData.stacks.find(x=>x.name===name);
 // A failed attempt keeps the editor open, so nothing typed is lost.
 if(navView.key==="stack/updates"&&s&&navView.stack===s.id){await loadStackPage(s.id,"updates");return}
 if(j.status==="failed"){if(s&&navView.stack===s.id&&rbEl("dpEditor").childElementCount){const now=await dpGet(DP+"/stacks/"+s.id);rbEl("dpEditor").dataset.base=now.base}return}
 if(navView.key==="stacks/catalog"&&s)closeCatalogForm();
 rbEl("dpEditor").innerHTML="";rbEl("dpNew").innerHTML="";if(s&&(navView.stack===s.id||navView.key==="stacks/new"||navView.key==="stacks/catalog")){if(navView.stack===s.id&&navView.tab.id==="overview")await loadStackPage(s.id,"overview",true);else go("stacks/"+s.id)}
}
function openDeployLogs(id,k){
 const box=rbEl("dpLogs");box.style.display="block";box.innerHTML="<div class='rbItem'><strong>Logy · "+esc(k.name)+"</strong><div class='rbActions'></div></div><pre class='dpLog'></pre>";
 const pre=box.querySelector("pre");let alive=true;
 const load=async()=>{if(!alive||!pre.isConnected)return;const bottom=pre.scrollTop+pre.clientHeight>=pre.scrollHeight-30;try{pre.textContent=(await dpGet(DP+"/stacks/"+id+"/containers/"+k.id+"/logs")).log||"Kontejner zatím nic nevypsal."}catch(e){pre.textContent=e.message}if(bottom)pre.scrollTop=pre.scrollHeight;clearTimeout(deployLogTimer);deployLogTimer=setTimeout(load,3000)};
 box.querySelector(".rbActions").append(rbButton("Zavřít logy",()=>{alive=false;clearTimeout(deployLogTimer);box.style.display="none"}));load();box.scrollIntoView({block:"nearest"});
}
function openDeployDelete(d){
 const box=rbEl("dpDelete");box.style.display="block";
 box.innerHTML="<strong>Smazat "+esc(d.name)+"</strong><div class='muted rbHelp'>Smaže kontejnery, směrování s DNS záznamy, plán zálohování a historii nasazení."+(d.domains.length?" Domény: "+esc(d.domains.join(", "))+".":"")+" Hotové zálohy zůstanou.</div>"+(d.volumes.length?"<label class='rbCheck'><input type='checkbox' id='dpVolumes'> Trvale smazat i data: "+esc(d.volumes.join(", "))+"</label>":"")+"<div class='formgrid settingsGrid rbHelp'>"+rbField("Pro potvrzení napiš název stacku","dpConfirm","autocomplete='off'")+"</div><div id='dpDeleteState' class='error'></div>";
 const a=document.createElement("div");a.className="actions";a.append(rbButton("Zrušit",()=>{box.style.display="none"}),rbButton("Smazat",async()=>{
  try{const r=await rbSend("DELETE",DP+"/stacks/"+d.id,{confirm:rbEl("dpConfirm").value.trim(),volumes:!!(rbEl("dpVolumes")&&rbEl("dpVolumes").checked)});selectedStackId=null;rbEl("dpState").innerHTML="<div class='item "+(r.failed_volumes.length?"certWarn":"certOk")+"'>"+esc(r.failed_volumes.length?"Stack smazán, ale volumes zůstaly: "+r.failed_volumes.join(", "):"✓ "+d.name+" smazán")+"</div>";go("stacks/list")}
  catch(e){rbEl("dpDeleteState").textContent=e.message}},"danger"));box.appendChild(a);
}
