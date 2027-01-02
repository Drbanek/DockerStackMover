/* One place for the menu, addresses (#page/tab) and automatic refresh.
   seconds: how often the visible tab refreshes itself; 0 = only when opened, because it holds a form. */
const NAV=[
 {id:"dashboard",label:["Přehled","Overview"],can:()=>hasPerm("dashboard_read"),tabs:[
  {id:"summary",label:["Souhrn","Summary"],load:f=>loadSummary(f),seconds:20},
  {id:"stacks",label:["Stacky","Stacks"],load:f=>loadCluster(f),seconds:20},
  {id:"servers",label:["Servery","Servers"],load:f=>loadCluster(f),seconds:20},
  {id:"certs",label:["Certifikáty","Certificates"],load:()=>loadCertOverview(false),seconds:60}]},
 {id:"stacks",label:["Stacky","Stacks"],can:()=>canDeploy()||hasPerm("migrations"),tabs:[
  {id:"list",label:["Seznam","List"],load:()=>loadStacks(),seconds:15},
  {id:"catalog",label:["Katalog aplikací","App catalog"],can:()=>canDeploy(),load:async()=>{deployData=await dpGet(DP);return loadCatalog()},seconds:0},
  {id:"moves",label:["Historie přesunů","Move history"],can:()=>hasPerm("migrations"),load:()=>loadHistory(),seconds:10},
  {id:"new",hidden:true,can:()=>canDeploy(),load:()=>openNewStack(),seconds:0}]},
 {id:"backups",label:["Zálohy","Backups"],can:()=>hasPerm("admin"),tabs:[
  {id:"plans",label:["Plány","Plans"],load:()=>loadRemoteBackups(),seconds:15},
  {id:"restore",label:["Obnova","Restore"],load:()=>loadRemoteBackups(),seconds:0},
  {id:"runs",label:["Průběh","Activity"],load:()=>loadRemoteBackups(),seconds:5},
  {id:"storage",label:["Úložiště","Storage"],load:()=>loadRemoteBackups(),seconds:0},
  {id:"local",label:["Lokální snapshoty","Local snapshots"],load:()=>loadBackups(),seconds:30}]},
 {id:"dns",label:["DNS","DNS"],can:()=>hasPerm("dns_read"),tabs:[
  {id:"managed",label:["Spravované DSM","Managed by DSM"],load:()=>loadManagedDns(),seconds:60},
  {id:"records",label:["Všechny záznamy","All records"],load:()=>loadDnsDomains(),seconds:0}]},
 {id:"servers",label:["Servery","Servers"],can:()=>hasPerm("dashboard_read")||hasPerm("admin"),tabs:[
  {id:"status",label:["Připravenost","Readiness"],can:()=>hasPerm("dashboard_read"),load:()=>loadReadiness(),seconds:120},
  {id:"roles",label:["Role a adresy","Roles and addresses"],can:()=>hasPerm("admin"),load:()=>{loadProvisionSites();if(!endpointSettingsDirty)return loadEndpointSettings()},seconds:0},
  {id:"add",label:["Přidat server","Add server"],can:()=>hasPerm("admin"),load:()=>{loadAppSettings();if(!rbEl("provState").childElementCount)return loadProvisionSites()},seconds:0},
  {id:"agents",label:["Agenti","Agents"],can:()=>hasPerm("admin"),load:()=>loadMaintenance(),seconds:0}]},
 {id:"settings",label:["Nastavení","Settings"],can:()=>hasPerm("admin"),tabs:[
  {id:"integrations",label:["Integrace","Integrations"],load:()=>Promise.all([loadAppSettings(),loadGithubRepos()]),seconds:0},
  {id:"users",label:["Uživatelé","Users"],load:()=>loadUsers(),seconds:0},
  {id:"access",label:["Přístup k DSM","Access to DSM"],load:()=>Promise.all([loadManagementAccess(),loadDsmPublicAccess(),loadSshHosts()]),seconds:0},
  {id:"update",label:["Aktualizace","Update"],load:()=>loadUpdateStatus(),seconds:0}]}
];
const STACK_TABS=[
 {id:"overview",label:["Kontejnery a logy","Containers and logs"],seconds:10},
 {id:"compose",label:["Compose","Compose"],can:()=>canDeploy(),seconds:0},
 {id:"domains",label:["Domény","Domains"],seconds:0},
 {id:"updates",label:["Aktualizace","Updates"],can:()=>canDeploy(),seconds:0},
 {id:"backup",label:["Zálohy","Backups"],can:()=>hasPerm("admin")||hasPerm("migrations"),seconds:0},
 {id:"move",label:["Přesun","Move"],can:()=>hasPerm("migrations"),seconds:0},
 {id:"history",label:["Historie","History"],can:()=>canDeploy(),seconds:0}
];
let navView=null,navTimer=null,navBusy=false,navStarted=false;
const navLabel=x=>x.label[appLang==="en"?1:0];
const navAllowed=x=>!x.can||x.can();
function canDeploy(){return hasPerm("stacks")||hasPerm("admin")}
function go(path){if(location.hash==="#"+path)openView();else location.hash=path}
/* Keep what is on screen while a refresh runs; show the text only in an empty box. */
function loading(box,text){if(box&&!box.dataset.ready)box.innerHTML="<div class='muted'>"+text+"</div>"}
function loaded(box){if(box)box.dataset.ready="1"}
function navLinks(box,items,active,href){
 box.innerHTML="";items.forEach(x=>{const a=document.createElement("a");a.href="#"+href(x);a.textContent=navLabel(x);if(x.id===active){a.className="active";a.setAttribute("aria-current","page")}box.appendChild(a)});
 showActiveTab(box);box.onscroll=()=>fadeTabs(box);
}
/* Keep the open tab in sight and hint by a fade that more of them are aside. */
function showActiveTab(box){
 const now=box.querySelector(".active");if(now&&box.scrollWidth>box.clientWidth)box.scrollLeft=now.offsetLeft-box.offsetLeft-(box.clientWidth-now.offsetWidth)/2;
 fadeTabs(box);
}
function fadeTabs(box){
 box.classList.toggle("moreLeft",box.scrollLeft>4);box.classList.toggle("moreRight",box.scrollLeft+box.clientWidth<box.scrollWidth-4);
}
/* Opening or closing a foldable phone changes the width without loading the page again. */
const navWidths=new ResizeObserver(list=>list.forEach(x=>showActiveTab(x.target)));
["mainNav","subNav","stackTabs"].forEach(id=>navWidths.observe(document.getElementById(id)));
/* On a narrow screen a table turns into cards and every value needs its name. */
function labelCells(table){
 const names=[...table.querySelectorAll("thead th")].map(x=>x.textContent);
 table.classList.add("cardTable");table.querySelectorAll("tbody tr").forEach(tr=>[...tr.children].forEach((td,i)=>{td.dataset.label=names[i]||""}));
}
function resolveView(){
 const pages=NAV.filter(navAllowed);if(!pages.length)return null;
 const [p,t,s]=location.hash.replace(/^#/,"").split("/"),page=pages.find(x=>x.id===p)||pages[0];
 if(page.id==="stacks"&&/^\d+$/.test(t||"")){
  const tabs=STACK_TABS.filter(navAllowed),tab=tabs.find(x=>x.id===s)||tabs[0],id=Number(t);
  return{page:page,stack:id,tab:tab,key:"stack/"+tab.id,load:(f,first)=>loadStackPage(id,tab.id,!first),seconds:tab.seconds};
 }
 const tabs=page.tabs.filter(navAllowed),tab=tabs.find(x=>x.id===(page.id===p?t:""))||tabs[0];
 return{page:page,tab:tab,key:page.id+"/"+tab.id,load:tab.load,seconds:tab.seconds};
}
function openView(){
 if(!navStarted)return;const v=resolveView();if(!v)return;
 clearTimeout(navTimer);clearTimeout(deployLogTimer);const same=navView&&navView.page===v.page&&navView.stack===v.stack;navView=v;
 navLinks(rbEl("mainNav"),NAV.filter(navAllowed),v.page.id,x=>x.id);
 navLinks(rbEl("subNav"),v.stack?[]:v.page.tabs.filter(x=>navAllowed(x)&&!x.hidden),v.tab.id,x=>v.page.id+"/"+x.id);
 if(v.stack)navLinks(rbEl("stackTabs"),STACK_TABS.filter(navAllowed),v.tab.id,x=>"stacks/"+v.stack+"/"+x.id);
 rbEl("stackPage").style.display=v.stack?"":"none";
 document.querySelectorAll(".page").forEach(x=>x.classList.toggle("active",x.dataset.page===v.page.id));
 document.querySelectorAll(".panel").forEach(x=>x.classList.toggle("active",x.dataset.panel===v.key));
 rbEl("pageTitle").textContent=navLabel(v.page);document.title=navLabel(v.page)+" · DockerStackMover";
 if(!same)window.scrollTo(0,0);
 // A finished message stays for one more step (deploy, delete) and then goes away.
 const note=rbEl("dpState");if(note.childElementCount&&!note.querySelector(".muted")){if(note.dataset.seen===note.textContent)note.innerHTML="";else note.dataset.seen=note.textContent}
 runView(false,true);
}
async function runView(force,first){
 const v=navView;if(!v)return;clearTimeout(navTimer);
 if(navBusy===v&&!force)return;navBusy=v;
 const state=rbEl("refreshState");state.textContent=first?"Načítám…":state.textContent;
 let failed=null;
 try{failed=await v.load(!!force,!!first)}catch(e){failed=e}
 if(navBusy===v)navBusy=false;
 if(navView!==v)return;
 const error=failed instanceof Error;
 state.className=error?"certWarn":"muted";
 state.textContent=(error?"Obnova se nepodařila ":"Aktualizováno ")+new Date().toLocaleTimeString("cs-CZ")+(v.seconds?" · samo po "+(v.seconds<60?v.seconds+" s":v.seconds/60+" min"):"");
 state.title=error?failed.message:"";
 if(v.seconds)navTimer=setTimeout(tickView,v.seconds*1000);
}
function tickView(){
 // A hidden browser tab does not load the servers; it catches up when shown again.
 if(document.hidden)return;
 runView(false,false);
}
function refreshView(){return runView(true,false)}
document.addEventListener("visibilitychange",()=>{if(!document.hidden&&navStarted&&navView&&navView.seconds)tickView()});
window.addEventListener("hashchange",openView);
function startNav(){navStarted=true;openView()}
