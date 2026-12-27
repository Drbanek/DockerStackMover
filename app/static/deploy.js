/* Stacks: deploy, edit, redeploy, start/stop, logs, history. Uses the helpers from backups.js. */
let deployData=null,deployOpen=null,deployLogTimer=null;
const DP="/api/deploy",dpKinds={create:"nový stack",update:"úprava",current:"stav před úpravou"};
const dpStatus=s=>({1:["running","Běží"],2:["stopped","Zastavený"],3:["running","Nasazuje se"],4:["stopped","Chyba nasazení"]})[s]||["stopped","Neznámý"];
const dpBadge=s=>"<span class='badge "+dpStatus(s)[0]+"'>"+dpStatus(s)[1]+"</span>";
async function dpGet(url){try{return await getJson(url)}catch(e){let m=e.message;try{m=JSON.parse(m).detail||m}catch(_){}throw new Error(m)}}
function dpHide(id){const x=rbEl(id);x.style.display="none";x.innerHTML="";clearTimeout(deployLogTimer);if(id==="dpManage")deployOpen=null}
async function loadDeploy(){
 const box=rbEl("dpList");
 try{deployData=await dpGet(DP)}catch(e){box.innerHTML='<div class="error item">'+esc(e.message)+"</div>";return}
 box.innerHTML=deployData.stacks.length?"":"<div class='muted'>Na NODE zatím neběží žádný stack.</div>";
 deployData.stacks.forEach(s=>{const x=rbItem(s.name,[s.endpoint],[rbButton("Spravovat",()=>openDeployStack(s.id))]);x.querySelector("strong").insertAdjacentHTML("afterend"," "+dpBadge(s.status));box.appendChild(x)});
}
function dpCard(id,title){const card=rbEl(id);card.style.display="block";card.innerHTML="<div class='header'><strong>"+esc(title)+"</strong><div class='rbActions'></div></div><div class='body'></div>";return{card:card,actions:card.querySelector(".rbActions"),body:card.querySelector(".body")}}
async function openDeployStack(id,keepEditor){
 if(!keepEditor)dpHide("dpEditor");clearTimeout(deployLogTimer);
 const c=dpCard("dpManage","Načítám…");let d;
 try{d=await dpGet(DP+"/stacks/"+id)}catch(e){c.body.innerHTML="<div class='error'>"+esc(e.message)+"</div>";c.actions.append(rbButton("Zavřít",()=>dpHide("dpManage")));return}
 deployOpen=d;c.card.querySelector(".header strong").innerHTML=esc(d.name)+" "+dpBadge(d.status)+" <span class='muted'>"+esc(d.endpoint)+"</span>";
 const act=a=>async()=>{if(a==="stop"&&!confirm("Zastavit "+d.name+"?"))return;await rbSend("POST",DP+"/stacks/"+id+"/"+a);await openDeployStack(id);loadDeploy()};
 c.actions.append(rbButton("Upravit",()=>openDeployEditor(d),""),rbButton("Stáhnout nové image",async()=>{if(!confirm("Stáhnout aktuální image a znovu nasadit "+d.name+"? Stack bude krátce nedostupný."))return;await deploySend("PUT",DP+"/stacks/"+id,{compose:d.compose,env:d.env,base:d.base,pull:true},d.name)}),
  d.status===2?rbButton("Spustit",act("start")):rbButton("Zastavit",act("stop")),rbButton("Smazat",()=>openDeployDelete(d),"danger"),rbButton("Zavřít",()=>dpHide("dpManage")));
 c.body.innerHTML="<div id='dpDelete' class='item' style='display:none'></div><h3>Kontejnery</h3><div id='dpContainers'></div><div id='dpLogs' class='item' style='display:none'></div><h3>Domény</h3><div id='dpDomains' class='rbItem'></div><h3>Historie nasazení</h3><div id='dpVersions'></div>";
 const cs=rbEl("dpContainers");if(!d.containers.length)cs.innerHTML="<div class='muted'>Žádné kontejnery</div>";
 d.containers.forEach(k=>cs.appendChild(rbItem(k.name,[k.image,{css:k.state==="running"&&!k.status.includes("unhealthy")||k.status.includes("(0)")?"certOk":"certBad",text:k.status}],[rbButton("Logy",()=>openDeployLogs(id,k))])));
 const dom=rbEl("dpDomains");dom.innerHTML="<div>"+(d.domains.map(h=>"<a href='https://"+esc(h)+"' target='_blank' rel='noopener'>"+esc(h)+"</a>").join("<br>")||"<span class='muted'>Zatím žádná</span>")+"</div>";
 const da=document.createElement("div");da.className="rbActions";
 if(hasPerm("migrations"))da.appendChild(rbButton("Domény a směrování",()=>{showTab("migrations",rbEl("tabButtonMigrations"));return showDetail(id)}));
 if(hasPerm("admin"))da.appendChild(rbButton("Zálohování",()=>deployBackup(d.name)));dom.appendChild(da);
 const vs=rbEl("dpVersions");if(!d.versions.length)vs.innerHTML="<div class='muted'>Historie začne první úpravou v DSM.</div>";
 d.versions.forEach(v=>vs.appendChild(rbItem(rbDate(v.created_at)+" · "+(dpKinds[v.kind]||v.kind),[v.username,{css:({ok:"certOk",failed:"certBad",warning:"certWarn"})[v.status]||"muted",text:v.message||"Probíhá"}],[rbButton("Načíst do editoru",async()=>{const x=await dpGet(DP+"/stacks/"+id+"/versions/"+v.id);const now=await dpGet(DP+"/stacks/"+id);openDeployEditor(Object.assign({},now,x),"Verze z "+rbDate(v.created_at)+". Data ve volumes se tím nevrací.")})])));
 if(!keepEditor)c.card.scrollIntoView({behavior:"smooth",block:"start"});
}
async function deployBackup(name){
 showTab("settings",rbEl("tabButtonSettings"));showSettingsTab("maintenance",Array.from(document.querySelectorAll(".settingsTab")).find(b=>b.textContent.includes("Zálohy")));await loadRemoteBackups();
 if(!remoteBackups||!remoteBackups.destinations.length)return;
 const plan=remoteBackups.policies.find(p=>p.stack_name===name);openPolicyForm(plan);if(!plan){rbEl("rbStack").value=name;rbEl("rbStack").onchange()}
}
function openDeployEditor(d,note){
 const c=dpCard("dpEditor",d?"Upravit "+d.name:"Nový stack");
 c.body.innerHTML=(note?"<div class='certWarn rbHelp'>"+esc(note)+"</div>":"")+(d&&d.git?"<div class='certWarn rbHelp'>Stack je v Portaineru napojený na Git. Uložením odsud se toto napojení zruší.</div>":"")+
  (d?"":"<div class='formgrid settingsGrid'>"+rbField("Název","dpName","placeholder='moje-aplikace' autocomplete='off'")+"<label>NODE<select id='dpNode'></select></label></div>")+
  "<label class='rbWide'>Compose<textarea id='dpCompose' rows='18' spellcheck='false' placeholder='services:&#10;  web:&#10;    image: nginx:1.29&#10;    expose:&#10;      - \"80\"'></textarea></label><label class='rbWide'>Proměnné prostředí, na každém řádku NAZEV=hodnota<textarea id='dpEnv' rows='6' spellcheck='false'></textarea></label>"+
  (d?"<label class='rbCheck rbHelp'><input type='checkbox' id='dpPull'> Stáhnout aktuální verzi image</label>":"")+"<div class='muted rbHelp'>Soukromé image fungují, když je registr přidaný v Portaineru (Registries).</div><div id='dpCheck'></div>";
 if(d){rbEl("dpCompose").value=d.compose;rbEl("dpEnv").value=d.env}else deployData.nodes.forEach(n=>rbEl("dpNode").add(new Option(n.name,n.id)));
 rbEl("dpCompose").onkeydown=e=>{if(e.key==="Tab"&&!e.shiftKey){e.preventDefault();const t=e.target,p=t.selectionStart;t.setRangeText("  ",p,t.selectionEnd,"end")}};
 const body=()=>({stack_id:d?d.id:null,base:d?d.base:undefined,name:d?d.name:rbEl("dpName").value.trim(),endpoint_id:d?d.endpoint_id:Number(rbEl("dpNode").value),compose:rbEl("dpCompose").value,env:rbEl("dpEnv").value,pull:d?rbEl("dpPull").checked:false});
 const check=async()=>{const box=rbEl("dpCheck");box.textContent="Kontroluji…";let r;try{r=await rbSend("POST",DP+"/check",body())}catch(e){r={errors:[e.message],warnings:[]}}
  box.innerHTML=r.errors.map(x=>"<div class='item certBad'>✕ "+esc(x)+"</div>").join("")+r.warnings.map(x=>"<div class='item certWarn'>! "+esc(x)+"</div>").join("")+(r.errors.length||r.warnings.length?"":"<div class='item certOk'>✓ Kontrola nenašla žádný problém</div>");return r};
 const a=document.createElement("div");a.className="actions";a.append(rbButton("Zrušit",()=>dpHide("dpEditor")),rbButton("Zkontrolovat",check),rbButton(d?"Uložit a nasadit":"Nasadit",async()=>{
  const r=await check();if(r.errors.length)return;
  if((r.warnings.length||d)&&!confirm((r.warnings.length?"Kontrola našla upozornění ("+r.warnings.length+"). ":"")+(d?"Nasadit změny? Změněné služby se restartují.":"Nasadit i tak?")))return;
  try{await deploySend(d?"PUT":"POST",DP+"/stacks"+(d?"/"+d.id:""),body(),body().name)}catch(e){rbEl("dpCheck").innerHTML="<div class='item certBad'>✕ "+esc(e.message)+"</div>"}},""));
 c.body.appendChild(a);c.card.scrollIntoView({behavior:"smooth",block:"start"});
}
async function deploySend(method,url,body,name){
 const job=(await rbSend(method,url,body)).job_id,box=rbEl("dpState");
 const show=(css,text)=>{box.innerHTML="<div class='item "+css+"'></div>";box.firstChild.textContent=text};
 show("muted","◌ "+name+": nasazuji, stahování image může trvat několik minut…");rbEl("tab-stacks").scrollIntoView({block:"start"});
 let j={status:"deploying"};
 while(j.status==="deploying"){await new Promise(r=>setTimeout(r,2000));try{j=await dpGet(DP+"/jobs/"+job)}catch(e){show("muted","◌ "+name+": čekám na odpověď DSM…")}}
 show({ok:"certOk",warning:"certWarn",failed:"certBad"}[j.status],({ok:"✓ ",warning:"! ",failed:"✕ "})[j.status]+name+": "+j.message);
 await loadDeploy();const s=deployData.stacks.find(x=>x.name===name);
 // A failed attempt keeps the editor open, so nothing typed is lost.
 if(j.status!=="failed")dpHide("dpEditor");
 if(s)await openDeployStack(s.id,j.status==="failed");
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
  try{const r=await rbSend("DELETE",DP+"/stacks/"+d.id,{confirm:rbEl("dpConfirm").value.trim(),volumes:!!(rbEl("dpVolumes")&&rbEl("dpVolumes").checked)});dpHide("dpManage");dpHide("dpEditor");rbEl("dpState").innerHTML="<div class='item "+(r.failed_volumes.length?"certWarn":"certOk")+"'>"+esc(r.failed_volumes.length?"Stack smazán, ale volumes zůstaly: "+r.failed_volumes.join(", "):"✓ "+d.name+" smazán")+"</div>";await loadDeploy()}
  catch(e){rbEl("dpDeleteState").textContent=e.message}},"danger"));box.appendChild(a);
}
