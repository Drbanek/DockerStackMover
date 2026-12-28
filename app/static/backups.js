/* Remote backups: destinations (Synology/SFTP, OneDrive), schedules, runs and restore. */
let remoteBackups=null,remoteBackupsTimer=null,editedDestination=null;
const RB="/api/remote-backups",RB_DAYS=["pondělí","úterý","středa","čtvrtek","pátek","sobota","neděle"];
const rbEl=id=>document.getElementById(id);
const rbDate=v=>v?new Date(v).toLocaleString("cs-CZ",{day:"numeric",month:"numeric",year:"numeric",hour:"2-digit",minute:"2-digit"}):"–";
const rbStackLabel=n=>n==="@dsm"?"Nastavení DSM":n;
async function rbSend(method,url,body){
 const r=await fetch(url,{method:method,headers:{"Content-Type":"application/json","X-CSRF-Token":csrfToken},body:body?JSON.stringify(body):undefined});
 const raw=await r.text();let d={};try{d=JSON.parse(raw)}catch(_){}
 if(!r.ok)throw new Error(typeof d.detail==="string"?d.detail:raw||("HTTP "+r.status));return d;
}
function rbButton(label,onclick,css){const b=document.createElement("button");b.className=css==null?"secondary":css;b.textContent=label;b.onclick=async()=>{b.disabled=true;try{await onclick()}catch(e){alert(e.message)}finally{b.disabled=false}};return b}
function rbItem(title,lines,buttons){
 const x=document.createElement("div");x.className="item rbItem";const text=document.createElement("div");
 text.innerHTML="<strong>"+esc(title)+"</strong>"+lines.filter(Boolean).map(l=>"<div class='"+(l.css||"muted")+"'>"+esc(l.text||l)+"</div>").join("");
 const actions=document.createElement("div");actions.className="rbActions";buttons.forEach(b=>actions.appendChild(b));x.append(text,actions);return x;
}
async function loadRemoteBackups(){
 clearTimeout(remoteBackupsTimer);
 try{remoteBackups=await getJson(RB);renderRemoteBackups()}
 catch(e){rbEl("rbDestinations").innerHTML='<div class="error item">'+esc(e.message)+"</div>"}
 if(navView&&navView.page.id==="backups"&&remoteBackups&&remoteBackups.runs.some(r=>r.status==="running"||r.status==="queued"))remoteBackupsTimer=setTimeout(loadRemoteBackups,2500);
}
function renderRemoteBackups(){
 const d=remoteBackups,names=new Map(d.destinations.map(x=>[x.id,x.name])),nodes=new Map(d.endpoints.map(x=>[x.id,x.name]));
 let box=rbEl("rbDestinations");box.innerHTML=d.destinations.length?"":"<div class='muted'>Zatím žádné úložiště. Přidej Synology nebo OneDrive.</div>";
 d.destinations.forEach(x=>box.appendChild(rbItem(x.name,[x.type==="sftp"?"SFTP · "+x.user+"@"+x.host+":"+x.port+" · "+x.path:"OneDrive · "+x.path,"Test a výpis záloh přes "+(nodes.get(x.endpoint_id)||"?")],[
  rbButton("Zálohy a obnova",()=>{go("backups/restore");return showRemoteSnapshots(x)}),rbButton("Upravit",()=>openDestinationForm(x.type,x)),
  rbButton("Šifrovací klíč",async()=>showBackupKey(x.name,(await rbSend("POST",RB+"/destinations/"+x.id+"/password")).password)),
  rbButton("Odebrat",async()=>{if(!confirm("Odebrat "+x.name+" z DSM?\n\nZálohy v úložišti zůstanou, ale bez šifrovacího klíče je nepůjde obnovit. Máš klíč uložený?"))return;await rbSend("DELETE",RB+"/destinations/"+x.id);await loadRemoteBackups()})])));
 box=rbEl("rbPolicies");box.innerHTML=d.policies.length?"":"<div class='muted'>Zatím se nic nezálohuje.</div>";
 d.policies.forEach(p=>{
  const last=d.runs.find(r=>r.kind==="backup"&&r.stack_name===p.stack_name),plan=p.schedule==="manual"?"jen ručně":(p.schedule==="daily"?"denně":RB_DAYS[p.weekday])+" v "+p.time;
  const lines=[plan+" · "+p.destinations.map(i=>names.get(i)||"?").join(", ")+(p.stack_name==="@dsm"?"":p.mode==="live"?" · bez zastavení":" · s krátkým zastavením"),p.next_run_at?"Příští záloha "+rbDate(p.next_run_at):""];
  if(last)lines.push({css:last.status==="ok"?"certOk":last.status==="failed"?"certBad":"muted",text:"Poslední: "+rbDate(last.created_at)+" · "+rbStatus(last.status)});
  box.appendChild(rbItem(rbStackLabel(p.stack_name),lines,[rbButton("Zálohovat teď",async()=>{await rbSend("POST",RB+"/policies/"+encodeURIComponent(p.stack_name)+"/run");go("backups/runs")}),rbButton("Upravit",()=>openPolicyForm(p)),
   rbButton("Zrušit plán",async()=>{if(!confirm("Přestat zálohovat "+rbStackLabel(p.stack_name)+"? Hotové zálohy zůstanou."))return;await rbSend("DELETE",RB+"/policies/"+encodeURIComponent(p.stack_name));await loadRemoteBackups()})]))});
 box=rbEl("rbRestoreTargets");box.innerHTML=d.destinations.length?"<span class='muted'>Vyber úložiště:</span>":"<span class='muted'>Nejdřív přidej úložiště na záložce Úložiště.</span>";d.destinations.forEach(x=>box.appendChild(rbButton(x.name,()=>showRemoteSnapshots(x))));
 rbEl("rbAddPolicy").disabled=!d.destinations.length||["@dsm"].concat(d.stacks).every(s=>d.policies.some(p=>p.stack_name===s));
 box=rbEl("rbRuns");const open=new Set(Array.from(box.querySelectorAll("details[open]")).map(x=>x.dataset.id));box.innerHTML=d.runs.length?"":"<div class='muted'>Zatím nic neproběhlo.</div>";
 d.runs.slice(0,15).forEach(r=>{
  const x=document.createElement("details");x.className="item";x.dataset.id=r.id;x.open=open.has(r.id)||r.status==="running";
  x.innerHTML="<summary><strong>"+(({backup:"Záloha",restore:"Obnova",snapshot:"Snapshot"})[r.kind]||r.kind)+" · "+esc(rbStackLabel(r.stack_name))+"</strong> <span class='"+(r.status==="ok"?"certOk":r.status==="failed"?"certBad":"muted")+"'>"+rbStatus(r.status)+"</span> <span class='muted'>"+rbDate(r.created_at)+"</span></summary>"+
   r.steps.map(s=>"<div class='rbStep "+({ok:"certOk",error:"certBad",warning:"certWarn"}[s.state]||"muted")+"'>"+({ok:"✓",error:"✕",warning:"!"}[s.state]||"◌")+" "+esc(s.name)+" <span class='muted'>"+esc(s.message)+"</span></div>").join("")+(r.error?"<div class='error rbStep'>"+esc(r.error)+"</div>":"");
  box.appendChild(x)});
}
function rbStatus(s){return({ok:"v pořádku",failed:"selhalo",running:"probíhá",queued:"čeká ve frontě"})[s]||s}
function showBackupKey(name,key){
 const box=rbEl("rbKey");box.style.display="block";box.innerHTML="<strong>Šifrovací klíč · "+esc(name)+"</strong><div class='rbKey'></div><div class='certWarn'>Ulož si ho mimo tento server, třeba do správce hesel. Když přijdeš o DSM i o klíč, zálohy už nikdo neobnoví.</div>";
 box.querySelector(".rbKey").textContent=key;const a=document.createElement("div");a.className="actions";a.appendChild(rbButton("Mám uloženo",()=>{box.style.display="none";box.innerHTML=""},""));box.appendChild(a);box.scrollIntoView({block:"nearest"});
}
function rbField(label,id,attrs){return"<label>"+label+"<input id='"+id+"' "+(attrs||"")+"></label>"}
function openDestinationForm(type,d){
 editedDestination=d||null;const v=d||{},keep=d?"placeholder='prázdné = beze změny'":"",box=rbEl("rbDestinationForm");box.style.display="block";box.dataset.type=type;
 const at=x=>"value=\""+esc(x==null?"":x).replace(/"/g,"&quot;")+"\"";
 box.innerHTML="<strong>"+(type==="sftp"?"Synology (SFTP)":"OneDrive")+"</strong><div class='muted rbHelp'>"+(type==="sftp"
  ?"Na Synology zapni Ovládací panel → Souborové služby → FTP → SFTP. Vytvoř uživatele jen pro zálohy s právem zápisu do jedné sdílené složky. Cesta začíná názvem té složky."
  :"Na počítači s prohlížečem spusť <code id='rbAuthorize'></code>, přihlas se a vlož celý výstup. Token platí jen krátce, vlož ho hned. Program je na rclone.org/downloads.")+"</div><div class='formgrid settingsGrid'>"+
  rbField("Název","rbName",at(v.name||(type==="sftp"?"Synology":"OneDrive")))+
  (type==="sftp"?rbField("Adresa NAS","rbHost",at(v.host)+" placeholder='192.168.53.20'")+rbField("Port","rbPort","type='number' "+at(v.port||22))+rbField("Uživatel","rbUser",at(v.user)+" autocomplete='off'")+rbField("Heslo","rbSftpPassword","type='password' autocomplete='new-password' "+keep)+rbField("Složka","rbPath",at(v.path||"/zalohy/dsm"))
  :rbField("Složka v OneDrive","rbPath",at(v.path||"DockerStackMover")))+
  "<label>NODE pro test a výpis záloh<select id='rbEndpoint'></select></label></div>"+
  (type==="onedrive"?"<label class='rbWide'>Výstup rclone authorize<textarea id='rbToken' rows='4' spellcheck='false' "+keep+"></textarea></label>":"")+
  "<details class='rbAdvanced'><summary class='muted'>Pokročilé</summary><div class='formgrid settingsGrid'>"+
  (type==="onedrive"?rbField("Vlastní Client ID","rbClientId",at(v.client_id))+rbField("Client secret","rbClientSecret","type='password' autocomplete='new-password' "+keep)+rbField("Tenant","rbTenant",at(v.tenant)+" placeholder='jen pro single-tenant aplikaci'"):"")+
  (d?(type==="sftp"?"<label class='rbCheck'><input type='checkbox' id='rbResetKey'> Znovu načíst klíč serveru (po výměně NAS)</label>":""):rbField("Klíč existujících záloh","rbPassword","type='password' autocomplete='new-password' placeholder='jen při připojení starších záloh'"))+
  "</div></details><div id='rbDestinationState' class='muted'></div>";
 const select=rbEl("rbEndpoint");remoteBackups.endpoints.forEach(e=>select.add(new Option(e.name,e.id)));if(v.endpoint_id)select.value=v.endpoint_id;
 const hint=()=>{const id=rbEl("rbClientId").value.trim();rbEl("rbAuthorize").textContent='rclone authorize "onedrive"'+(id?' "'+id+'" "CLIENT_SECRET"':"")};
 if(type==="onedrive"){rbEl("rbClientId").oninput=hint;hint()}
 const a=document.createElement("div");a.className="actions";a.append(rbButton("Zrušit",()=>{box.style.display="none"}),rbButton("Otestovat a uložit",saveDestination,""));box.appendChild(a);box.scrollIntoView({block:"nearest"});
}
async function saveDestination(){
 const box=rbEl("rbDestinationForm"),state=rbEl("rbDestinationState"),val=id=>rbEl(id)?rbEl(id).value.trim():undefined,raw=id=>rbEl(id)?rbEl(id).value:undefined;
 const body={type:box.dataset.type,name:val("rbName"),path:val("rbPath"),endpoint_id:val("rbEndpoint"),host:val("rbHost"),port:val("rbPort"),user:val("rbUser"),sftp_password:raw("rbSftpPassword"),token:val("rbToken"),client_id:val("rbClientId"),client_secret:val("rbClientSecret"),tenant:val("rbTenant"),password:val("rbPassword")};
 if(editedDestination)body.id=editedDestination.id;if(rbEl("rbResetKey"))body.reset_host_key=rbEl("rbResetKey").checked;
 state.className="muted";state.textContent="Zkouším přihlášení, zápis a šifrované úložiště. Může to trvat minutu…";
 try{const d=await rbSend("POST",RB+"/destinations",body);box.style.display="none";await loadRemoteBackups();if(d.password)showBackupKey(body.name,d.password)}
 catch(e){state.className="error";state.textContent=e.message}
}
function openPolicyForm(p){
 const v=p||{mode:"snapshot",schedule:"daily",weekday:6,time:"02:30",keep:{daily:7,weekly:4,monthly:6},destinations:remoteBackups.destinations.map(x=>x.id)},box=rbEl("rbPolicyForm");box.style.display="block";
 box.innerHTML="<strong>"+(p?"Upravit plán":"Nový plán zálohování")+"</strong><div class='formgrid settingsGrid rbHelp'><label>Co zálohovat<select id='rbStack'></select></label><label>Kdy<select id='rbSchedule'><option value='daily'>Denně</option><option value='weekly'>Týdně</option><option value='manual'>Jen ručně</option></select></label><label id='rbWeekdayBox'>Den<select id='rbWeekday'></select></label>"+rbField("Čas","rbTime","type='time'").replace("<label>","<label id='rbTimeBox'>")+
  "<label id='rbModeBox'>Způsob<select id='rbMode'><option value='snapshot'>Krátce zastavit stack (doporučeno)</option><option value='live'>Za běhu, databáze nemusí být konzistentní</option></select></label></div><div class='muted'>Kam</div><div id='rbTargets' class='rbTargets'></div><div class='formgrid settingsGrid'>"+rbField("Ponechat denních","rbDaily","type='number' min='0' max='999'")+rbField("Ponechat týdenních","rbWeekly","type='number' min='0' max='999'")+rbField("Ponechat měsíčních","rbMonthly","type='number' min='0' max='999'")+"</div><div class='muted'>Samé nuly znamenají, že se staré zálohy nemažou.</div><div id='rbPolicyState' class='error'></div>";
 const stack=rbEl("rbStack"),used=new Set(remoteBackups.policies.map(x=>x.stack_name));
 (p?[p.stack_name]:["@dsm"].concat(remoteBackups.stacks).filter(s=>!used.has(s))).forEach(s=>stack.add(new Option(rbStackLabel(s),s)));if(!p&&stack.options.length>1&&stack.value==="@dsm")stack.selectedIndex=1;
 RB_DAYS.forEach((d,i)=>rbEl("rbWeekday").add(new Option(d,i)));
 rbEl("rbSchedule").value=v.schedule;rbEl("rbWeekday").value=v.weekday;rbEl("rbTime").value=v.time;rbEl("rbMode").value=v.mode;rbEl("rbDaily").value=v.keep.daily;rbEl("rbWeekly").value=v.keep.weekly;rbEl("rbMonthly").value=v.keep.monthly;
 remoteBackups.destinations.forEach(d=>{const l=document.createElement("label");l.className="rbCheck";const c=document.createElement("input");c.type="checkbox";c.value=d.id;c.checked=v.destinations.includes(d.id);l.append(c," "+d.name);rbEl("rbTargets").appendChild(l)});
 const sync=()=>{const s=rbEl("rbSchedule").value;rbEl("rbWeekdayBox").style.display=s==="weekly"?"":"none";rbEl("rbTimeBox").style.display=s==="manual"?"none":"";rbEl("rbModeBox").style.display=stack.value==="@dsm"?"none":""};rbEl("rbSchedule").onchange=sync;stack.onchange=sync;sync();
 const a=document.createElement("div");a.className="actions";a.append(rbButton("Zrušit",()=>{box.style.display="none"}),rbButton("Uložit plán",async()=>{
  try{await rbSend("PUT",RB+"/policies/"+encodeURIComponent(stack.value),{destinations:Array.from(rbEl("rbTargets").querySelectorAll("input:checked")).map(c=>c.value),mode:rbEl("rbMode").value,schedule:rbEl("rbSchedule").value,weekday:rbEl("rbWeekday").value,time:rbEl("rbTime").value,keep:{daily:rbEl("rbDaily").value||0,weekly:rbEl("rbWeekly").value||0,monthly:rbEl("rbMonthly").value||0}});box.style.display="none";await loadRemoteBackups()}
  catch(e){rbEl("rbPolicyState").textContent=e.message}},""));box.appendChild(a);box.scrollIntoView({block:"nearest"});
}
let shownSnapshots=0;
async function showRemoteSnapshots(d,only){
 const turn=++shownSnapshots,box=rbEl("rbSnapshots");box.innerHTML="<strong>"+esc(d.name)+(only?" · "+esc(only):"")+"</strong><div class='muted'>Načítám z úložiště, může to trvat i půl minuty…</div>";
 const close=document.createElement("div");close.className="actions";if(only)close.appendChild(rbButton("Ukázat všechny stacky",()=>showRemoteSnapshots(d)));
 let rows;try{rows=(await getJson(RB+"/destinations/"+d.id+"/snapshots")).snapshots}catch(e){if(turn!==shownSnapshots)return;let m=e.message;try{m=JSON.parse(m).detail||m}catch(_){}box.lastChild.className="error";box.lastChild.textContent=m;box.appendChild(close);return}
 if(turn!==shownSnapshots)return;if(only)rows=rows.filter(s=>s.tag==="stack:"+only);
 box.lastChild.textContent=rows.length?"":only?"Tenhle stack v úložišti zálohu nemá.":"V úložišti zatím nic není.";
 rows.forEach(s=>{
  const stack=s.tag.replace(/^stack:/,""),size=s.size==null?"":" · "+Math.max(1,Math.round(s.size/1048576)).toLocaleString("cs-CZ")+" MB",buttons=[];
  if(s.tag.startsWith("stack:")){
   const target=document.createElement("select");target.className="rbTarget";target.add(new Option("Obnovit data ve stávajícím stacku",""));remoteBackups.endpoints.forEach(e=>target.add(new Option("Vytvořit celý stack na "+e.name,e.id)));
   buttons.push(target,rbButton("Obnovit",async()=>{
    const where=target.value?target.selectedOptions[0].textContent:"";
    if(!confirm(where?where+" ze zálohy "+rbDate(s.time)+"?\n\nStack se po obnově rovnou spustí. Pokud "+stack+" ještě běží jinde, poběží dvakrát. DNS a proxy se nezmění.":"Vrátit data stacku "+stack+" do stavu "+rbDate(s.time)+"?\n\nNovější data se přepíšou. Současný stav se předtím uloží jako lokální snapshot. Stack bude během výměny dat zastavený."))return;
    await rbSend("POST",RB+"/restore",{destination:d.id,snapshot:s.id,stack_name:stack,target_id:target.value||null});go("backups/runs")}));
  }
  box.appendChild(rbItem(s.tag==="dsm"?"Nastavení DSM":stack,[rbDate(s.time)+size,s.tag==="dsm"?"Postup obnovy je v docs/BACKUPS.md":""],buttons))});
 box.appendChild(close);
}
async function loadBackups(){
 const box=rbEl("backups");if(!box)return;
 try{const d=await getJson("/api/backups");box.innerHTML=d.backups.length?"":"<div class='muted'>Zatím žádné snapshoty.</div>";
  const kinds={"local-volume-snapshot":"ruční","pre-migration-volume-snapshot":"před migrací","pre-restore-volume-snapshot":"před obnovou","pre-update-volume-snapshot":"před aktualizací"};
  d.backups.forEach(b=>{const v=b.value||{},name=(v.stack||{}).name||v.id;box.appendChild(rbItem(name,[(kinds[v.type]||v.type)+" · "+rbDate(v.created_at)+" · "+(v.stack||{}).endpoint+" · "+(v.volumes||[]).length+" volumes"],[
   rbButton("Obnovit",async()=>{if(!confirm("Vrátit data stacku "+name+" do stavu "+rbDate(v.created_at)+"?\n\nSoučasný stav se předtím uloží jako další snapshot."))return;await rbSend("POST","/api/backups/"+v.id+"/restore");go("backups/runs")}),
   rbButton("Smazat",async()=>{if(!confirm("Trvale smazat tento snapshot stacku "+name+"?"))return;await rbSend("DELETE","/api/backups/"+v.id);await loadBackups()})]))})
 }catch(e){box.innerHTML='<div class="error item">'+esc(e.message)+"</div>"}
}
