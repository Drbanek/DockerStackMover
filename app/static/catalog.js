/* Catalog of applications: list with search, installation form. */
let catalogData=null,catalogForm=null;
const CAT="/api/catalog",catalogSource=s=>s==="dsm"?"Katalog DSM":s;
const catalogFold=t=>String(t).normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase();
async function loadCatalog(force){
 if(catalogForm&&!force)return; // keep what was typed
 const box=rbEl("catalogList");loading(box,"Načítám katalog…");
 try{catalogData=await dpGet(CAT+(force===true?"?force=1":""))}catch(e){box.innerHTML="<div class='error'>"+esc(e.message)+"</div>";return}
 const pick=rbEl("catalogCategory"),now=pick.value;pick.innerHTML="<option value=''>Všechny kategorie</option>";
 Array.from(new Set(catalogData.apps.map(a=>a.category))).sort((a,b)=>a.localeCompare(b,"cs")).forEach(c=>pick.add(new Option(c,c)));pick.value=now;if(pick.selectedIndex<0)pick.value="";
 loaded(box);renderCatalog();
}
function renderCatalog(){
 if(!catalogData)return;const box=rbEl("catalogList"),q=catalogFold(rbEl("catalogFilter").value.trim()),cat=rbEl("catalogCategory").value;box.innerHTML="";
 const apps=catalogData.apps.filter(a=>(!cat||a.category===cat)&&(!q||catalogFold(a.name+" "+a.description+" "+a.category).includes(q))).sort((a,b)=>a.category.localeCompare(b.category,"cs")||a.name.localeCompare(b.name,"cs"));
 let last=null;apps.forEach(a=>{
  if(a.category!==last){last=a.category;const h=document.createElement("div");h.className="catalogHead";h.textContent=last;box.appendChild(h)}
  box.appendChild(rbItem(a.name,[a.description,"Verze "+a.version+(a.source==="dsm"?"":" · "+a.source)],(a.website?[rbButton("Web aplikace",()=>{window.open(a.website,"_blank","noopener")})]:[]).concat([rbButton("Nainstalovat",()=>openCatalogForm(a),"")])))});
 if(!apps.length)box.innerHTML="<div class='muted'>Nic takového v katalogu není. Vlastní aplikaci nasadíš přes Seznam → Nový stack.</div>";
 catalogData.sources.filter(s=>s.error).forEach(s=>{const x=document.createElement("div");x.className="item certWarn";x.textContent=s.repo+": "+s.error;box.appendChild(x)});
}
function closeCatalogForm(){catalogForm=null;rbEl("catalogInstall").innerHTML="";rbEl("catalogBrowse").style.display="";return loadCatalog()}
function openCatalogForm(a){
 catalogForm=a;rbEl("catalogBrowse").style.display="none";const c=dpCard("catalogInstall","Nainstalovat "+a.name),needs=a.domain==="required",names=new Set((deployData&&deployData.stacks||[]).map(s=>s.name));
 let name=a.id,n=2;while(names.has(name))name=a.id+"-"+n++;
 const q=x=>String(x).replace(/'/g,"&#39;"),plain=a.fields.filter(f=>f.type!=="secret"),secret=a.fields.filter(f=>f.type==="secret");
 c.body.innerHTML="<div class='muted'>"+esc(a.description)+" Verze "+esc(a.version)+", zdroj: "+esc(catalogSource(a.source))+".</div>"+(a.source==="dsm"?"":"<div class='certWarn rbHelp'>Šablona je z připojeného repozitáře. Před instalací si projdi její compose.</div>")+
  "<div class='formgrid settingsGrid rbHelp'>"+rbField("Název stacku","catName","value='"+q(esc(name))+"' autocomplete='off' spellcheck='false'")+"<label>NODE<select id='catNode'></select></label>"+(catalogData.domains||needs?rbField(needs?"Doména":"Doména (nepovinné)","catDomain","placeholder='"+q(esc(a.id))+".firma.cz' autocomplete='off' spellcheck='false'"):"")+"</div>"+
  (needs&&!catalogData.domains?"<div class='certBad rbHelp'>Aplikace potřebuje doménu a k jejímu přidání nemáš oprávnění.</div>":"")+"<div class='formgrid settingsGrid' id='catFields'></div>"+
  (secret.length?"<div class='muted rbHelp'>Hesla vygeneruje DSM ("+esc(secret.map(f=>f.label.toLowerCase()).join(", "))+"). Po instalaci je najdeš v záložce Compose mezi proměnnými.</div>":"")+
  (a.notes?"<div class='item rbHelp'><strong>Po instalaci</strong><div class='muted'>"+esc(a.notes)+"</div></div>":"")+"<details class='rbHelp'><summary>Zobrazit compose</summary><pre class='dpLog'></pre></details><div id='catState'></div>";
 c.body.querySelector("pre").textContent=a.compose;catalogData.nodes.forEach(x=>rbEl("catNode").add(new Option(x.name,x.id)));
 const inputs={};plain.forEach(f=>{const l=document.createElement("label");l.textContent=f.label;let i;if(f.type==="select"){i=document.createElement("select");Object.entries(f.options).forEach(([v,t])=>i.add(new Option(t,v)));i.value=f.default}else{i=document.createElement("input");i.value=f.default;i.spellcheck=false}l.appendChild(i);rbEl("catFields").appendChild(l);inputs[f.name]=i});
 const body=()=>({source:a.source,id:a.id,name:rbEl("catName").value.trim(),endpoint_id:Number(rbEl("catNode").value),domain:rbEl("catDomain")?rbEl("catDomain").value.trim():"",values:Object.fromEntries(Object.entries(inputs).map(([k,i])=>[k,i.value]))});
 const show=r=>{rbEl("catState").innerHTML=r.errors.map(x=>"<div class='item certBad'>✕ "+esc(x)+"</div>").join("")+r.warnings.map(x=>"<div class='item certWarn'>! "+esc(x)+"</div>").join("")};
 const check=async()=>{rbEl("catState").textContent="Kontroluji…";let r;try{r=await rbSend("POST",CAT+"/check",body())}catch(e){r={errors:[e.message],warnings:[]}}show(r);return r};
 const act=document.createElement("div");act.className="actions";act.append(rbButton("Zpět do katalogu",closeCatalogForm),rbButton("Upravit před nasazením",async()=>{
  const r=await check();if(r.errors.length)return;if(rbEl("dpNew").dataset.dirty&&!confirm("V Nový stack máš něco rozepsané. Přepsat?"))return;
  const b=body();deployData=await dpGet(DP);openDeployEditor(null);rbEl("dpName").value=b.name;rbEl("dpNode").value=b.endpoint_id;rbEl("dpCompose").value=r.compose;rbEl("dpEnv").value=r.env;catalogForm=null;rbEl("catalogInstall").innerHTML="";rbEl("catalogBrowse").style.display="";go("stacks/new");
  if(b.domain)alert("Doménu "+b.domain+" pak přidej u stacku v záložce Domény.")}),rbButton("Nainstalovat",async()=>{
  const r=await check();if(r.errors.length||r.warnings.length&&!confirm("Kontrola našla upozornění ("+r.warnings.length+"). Nainstalovat i tak?"))return;
  try{await deploySend("POST",CAT+"/install",body(),body().name)}catch(e){show({errors:[e.message],warnings:[]})}},""));
 c.body.appendChild(act);window.scrollTo(0,0);
}
