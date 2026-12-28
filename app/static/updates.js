/* Stack page, tab Updates: source, offered version, start, key for the application. */
const upUrl=id=>DP+"/stacks/"+id+"/updates";
const upVersion=v=>/^[0-9a-f]{40}$/.test(v||"")?v.slice(0,7):v==="latest"?"neznámá (latest)":v;
async function loadStackUpdates(id){
 const box=rbEl("stackUpdates");box.innerHTML="<div class='muted'>Načítám…</div>";let d;
 try{d=await dpGet(upUrl(id))}catch(e){box.innerHTML="<div class='error'>"+esc(e.message)+"</div>";return}
 if(selectedStackId!==id)return;renderStackUpdates(id,d);
}
function renderStackUpdates(id,d){
 const box=rbEl("stackUpdates");box.innerHTML="";const o=d.options,c=d.check;
 if(!o){box.innerHTML="<div class='muted rbHelp'>DSM může hlídat nové verze na GitHubu a nasadit je tlačítkem, tady i přímo v aplikaci.</div>";openUpdateForm(id,d,box);return}
 const a=c&&c.available,running=d.last&&d.last.status==="deploying";
 const state=rbItem(a?"Nová verze "+a.label:c&&c.error?"Kontrola se nepodařila":"Aplikace je aktuální",[
  c?"Běží "+upVersion(c.current)+" · kanál "+({dev:"vývoj",catalog:"katalog aplikací"}[o.channel]||"vydané verze")+" · zkontrolováno "+rbDate(c.checked_at):"",
  c&&c.error?{css:"certBad",text:c.error}:"",c&&c.customised?{css:"certWarn",text:"Compose v DSM se liší od repozitáře. Aktualizace ho nahradí a ruční úpravy se ztratí. Aby zůstaly, smaž v nastavení cestu k compose."}:"",
  d.last?{css:({ok:"certOk",failed:"certBad",warning:"certWarn"})[d.last.status]||"muted",text:"Poslední aktualizace "+rbDate(d.last.created_at)+" · "+d.last.username+" · "+d.last.message}:""],
  [rbButton("Zkontrolovat",async()=>{await rbSend("POST",upUrl(id)+"/check");await loadStackUpdates(id)})].concat(a&&!running?[rbButton("Aktualizovat na "+a.label,async()=>{
   if(!confirm("Aktualizovat "+selectedDetail.stack.name+" na "+a.label+"?\n\n"+(o.snapshot?"Nejdřív se uloží snapshot dat, stack se kvůli tomu krátce zastaví. ":"Snapshot dat je vypnutý. ")+"Když nová verze nenaběhne, DSM vrátí předchozí. Data se sama nevrací."))return;
   await deploySend("POST",upUrl(id)+"/run",{target:a.target},selectedDetail.stack.name)},"")]:[]));
 box.appendChild(state);
 if(a&&a.notes.length){const n=document.createElement("div");n.className="item";n.innerHTML="<strong>Co je nového</strong>"+a.notes.map(x=>"<div class='upNote'>"+esc(x.title)+(x.date?" <span class='muted'>"+rbDate(x.date)+"</span>":"")+(x.body?"<div class='muted upBody'>"+esc(x.body)+"</div>":"")+"</div>").join("");box.appendChild(n)}
 if(o.channel==="catalog"){
  box.appendChild(rbItem("Zdroj",["Aplikace z katalogu · "+catalogSource(o.catalog)+" · "+o.template,"Nabízí se jen verze, které katalog označí za ověřené. Před aktualizací se uloží snapshot dat."],[rbButton("Přestat sledovat",async()=>{if(!confirm("Přestat sledovat nové verze?"))return;await rbSend("DELETE",upUrl(id));await loadStackUpdates(id)})]));return;
 }
 const lines=d.key?["Aplikace smí zjistit nabízenou verzi a spustit aktualizaci. K ničemu jinému klíč neslouží.",d.reads.length?{css:"certOk",text:"Compose klíč předává aplikaci přes "+d.reads.join(", ")+"."}:{css:"certWarn",text:"Compose zatím klíč aplikaci nepředává. Přidej službě do environment: DSM_UPDATE_URL: ${DSM_UPDATE_URL:-} a DSM_UPDATE_TOKEN: ${DSM_UPDATE_TOKEN:-}"}]:["Aplikace pak nepotřebuje přístup do Portaineru. DSM vloží klíč do proměnných stacku a jednou ho znovu nasadí."];
 if(d.url_error)lines.push({css:"certWarn",text:d.url_error});else lines.push("Adresa DSM pro aplikaci: "+d.url);
 const make=async()=>{if(!confirm((d.key?"Vytvořit nový klíč? Dosavadní přestane platit. ":"")+"Stack se teď znovu nasadí, aby klíč dostal."))return;await deploySend("POST",upUrl(id)+"/key",null,selectedDetail.stack.name)};
 box.appendChild(rbItem("Tlačítko v aplikaci · "+(d.key?"zapnuté":"vypnuté"),lines,d.key?[rbButton("Nový klíč",make),rbButton("Zneplatnit",async()=>{if(!confirm("Zneplatnit klíč? Tlačítko v aplikaci přestane fungovat."))return;await rbSend("DELETE",upUrl(id)+"/key");await loadStackUpdates(id)},"danger")]:[rbButton("Zapnout",make)]));
 const s=document.createElement("div");box.appendChild(rbItem("Zdroj",[o.repo+(o.path?" · "+o.path:" · compose se nemění"),"Proměnná "+o.variable+(o.snapshot?" · snapshot před aktualizací":" · bez snapshotu"),"Token GitHubu: "+({app:"vlastní pro tuto aplikaci",repo:"od repozitáře v Nastavení",global:"starší globální z Nastavení"}[d.github_token]||"žádný, stačí pro veřejný repozitář")],(d.github_token==="app"?[rbButton("Smazat token",async()=>{if(!confirm("Smazat token GitHubu této aplikace? Použije se token repozitáře z Nastavení, pokud tam je."))return;await rbSend("DELETE",upUrl(id)+"/github-token");await loadStackUpdates(id)})]:[]).concat([rbButton("Upravit",()=>{s.innerHTML="";openUpdateForm(id,d,s)}),
  rbButton("Přestat sledovat",async()=>{if(!confirm("Přestat sledovat nové verze? Klíč aplikace přestane platit."))return;await rbSend("DELETE",upUrl(id));await loadStackUpdates(id)})])));box.appendChild(s);
}
function openUpdateForm(id,d,parent){
 const o=d.options||Object.assign({branch:"main",workflow:"ci.yml",channel:"release",snapshot:true,app_channel:false},d.suggest),f=document.createElement("div");f.className="item";
 const at=x=>"value=\""+esc(x==null?"":x).replace(/"/g,"&quot;")+"\" spellcheck='false'";
 f.innerHTML="<strong>Odkud brát nové verze</strong>"+
  "<div class='formgrid settingsGrid rbHelp'>"+(d.repos.length?"<label>Repozitář na GitHubu<select id='upRepoPick'>"+d.repos.map(r=>"<option>"+esc(r)+"</option>").join("")+"<option value=''>Jiný repozitář…</option></select></label>":"")+rbField(d.repos.length?"Jiný repozitář":"Repozitář na GitHubu","upRepo",at(o.repo)+" placeholder='itsit-cz/IS'")+rbField("Proměnná s verzí v compose","upVariable",at(o.variable)+" placeholder='IS_VERSION'")+rbField("Cesta k compose v repozitáři","upPath",at(o.path)+" placeholder='prázdné = compose neměnit'")+
  "<label>Které verze<select id='upChannel'><option value='release'>Vydané verze (Releases)</option><option value='dev'>Vývoj, každá hotová změna ve větvi</option></select></label></div><div class='formgrid settingsGrid' id='upDev'>"+rbField("Větev","upBranch",at(o.branch))+rbField("Workflow, které staví image","upWorkflow",at(o.workflow))+"</div><div id='upTokenBox'><div class='formgrid settingsGrid'>"+rbField("Token GitHubu jen pro tuto aplikaci","upToken","type='password' autocomplete='new-password' placeholder='"+(d.github_token==="app"?"prázdné = beze změny":"veřejný repozitář ho nepotřebuje")+"'")+"</div><div class='muted rbHelp'>Stačí fine-grained token jen pro tento repozitář s oprávněním Contents a Actions pro čtení. Má přednost před tokenem z Nastavení.</div></div>"+
  "<label class='rbCheck rbHelp'><input type='checkbox' id='upSnapshot'> Před aktualizací uložit snapshot dat (doporučeno)</label><label class='rbCheck'><input type='checkbox' id='upAppChannel'> Aplikace smí sama přepínat mezi vydanými verzemi a vývojem</label><div id='upError' class='error rbHelp'></div>";
 let pick=null;const a=document.createElement("div");a.className="actions";if(d.options)a.appendChild(rbButton("Zrušit",()=>{parent.innerHTML=""}));
 a.appendChild(rbButton("Uložit a zkontrolovat",async()=>{rbEl("upError").textContent="";try{await rbSend("PUT",upUrl(id),{repo:pick&&pick.value||rbEl("upRepo").value,variable:rbEl("upVariable").value,path:rbEl("upPath").value,channel:rbEl("upChannel").value,branch:rbEl("upBranch").value,workflow:rbEl("upWorkflow").value,snapshot:rbEl("upSnapshot").checked,app_channel:rbEl("upAppChannel").checked,github_token:rbEl("upToken").value});await loadStackUpdates(id)}catch(e){rbEl("upError").textContent=e.message}},""));
 f.appendChild(a);parent.appendChild(f);rbEl("upChannel").value=o.channel;rbEl("upSnapshot").checked=o.snapshot;rbEl("upAppChannel").checked=o.app_channel;
 pick=rbEl("upRepoPick");if(pick){pick.value=d.repos.find(r=>r.toLowerCase()===o.repo.toLowerCase())||"";pick.onchange=()=>sync()}
 const sync=()=>{const listed=!!(pick&&pick.value);rbEl("upRepo").closest("label").style.display=listed?"none":"";rbEl("upTokenBox").style.display=listed&&d.github_token!=="app"?"none":"";rbEl("upDev").style.display=rbEl("upChannel").value==="dev"||rbEl("upAppChannel").checked?"":"none"};rbEl("upChannel").onchange=sync;rbEl("upAppChannel").onchange=sync;sync();
}

/* Settings, list of repositories */
async function loadGithubRepos(){
 const box=rbEl("ghRepos");let d;try{d=await getJson("/api/github/repos")}catch(e){box.innerHTML="<div class='error'>"+esc(e.message)+"</div>";return}
 box.innerHTML=d.repos.length||d.global_token?"":"<div class='muted'>Zatím žádný repozitář.</div>";
 d.repos.forEach(r=>box.appendChild(rbItem(r.repo,[(r.token?"Token je uložený":"Bez tokenu, veřejný repozitář")+(r.catalog?" · katalog aplikací":""),r.stacks.length?"Používá: "+r.stacks.join(", "):"Zatím ho nepoužívá žádný stack"],[rbButton("Upravit",()=>openRepoForm(r)),
  rbButton("Odebrat",async()=>{if(!confirm("Odebrat "+r.repo+" i s tokenem?"+(r.stacks.length?"\n\nNové verze přestanou zjišťovat: "+r.stacks.join(", "):"")))return;await rbSend("DELETE","/api/github/repos?repo="+encodeURIComponent(r.repo));await loadGithubRepos()})])));
 if(d.global_token)box.appendChild(rbItem("Ostatní repozitáře",["Starší globální token. Použije se pro repozitáře, které v seznamu nejsou."],[rbButton("Smazat token",async()=>{if(!confirm("Smazat globální token GitHubu?"))return;await rbSend("DELETE","/api/github/global-token");await loadGithubRepos()})]));
}
function openRepoForm(r){
 const box=rbEl("ghRepoForm");box.innerHTML="";const f=document.createElement("div");f.className="item rbHelp";
 f.innerHTML="<strong>"+(r?esc(r.repo):"Nový repozitář")+"</strong><div class='formgrid settingsGrid rbHelp'>"+(r?"":rbField("Repozitář","ghRepo","placeholder='itsit-cz/IS' spellcheck='false'"))+rbField("Token GitHubu","ghToken","type='password' autocomplete='new-password' placeholder='"+(r&&r.token?"prázdné = beze změny":"veřejný repozitář ho nepotřebuje")+"'")+"</div><div class='muted rbHelp'>Fine-grained token jen pro tento repozitář s oprávněním Contents a Actions pro čtení.</div><label class='rbCheck rbHelp'><input type='checkbox' id='ghCatalog'> Obsahuje šablony aplikací (složka catalog), přidat do katalogu</label><div id='ghError' class='error rbHelp'></div>";
 const a=document.createElement("div");a.className="actions";a.append(rbButton("Zrušit",()=>{box.innerHTML=""}),rbButton("Ověřit a uložit",async()=>{rbEl("ghError").textContent="";try{
  const x=await rbSend("PUT","/api/github/repos",{repo:r?r.repo:rbEl("ghRepo").value,token:rbEl("ghToken").value,catalog:rbEl("ghCatalog").checked});box.innerHTML=(x.apps===undefined?"":"<div class='"+(x.catalog_error?"certWarn":"certOk")+" rbHelp'>Do katalogu přibylo aplikací: "+x.apps+(x.catalog_error?". "+esc(x.catalog_error):"")+"</div>")+(x.missing.length?"<div class='certWarn rbHelp'>Uloženo, ale tokenu chybí oprávnění "+x.missing.join(" a ")+" pro čtení.</div>":"");await loadGithubRepos()}catch(e){rbEl("ghError").textContent=e.message}},""));
 f.appendChild(a);box.appendChild(f);rbEl("ghCatalog").checked=!!(r&&r.catalog);
}
