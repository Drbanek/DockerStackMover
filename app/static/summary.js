/* Overview: what runs, what needs attention and what happened last. */
async function loadSummary(force){
 const problems=[],part=async(allowed,action)=>{if(!allowed)return null;try{return await action()}catch(e){problems.push(e);return null}};
 loading(rbEl("summaryIssues"),"Zjišťuji stav…");loading(rbEl("summaryEvents"),"Načítám…");
 const [cluster,certs,backups,moves,deploy,exposed]=await Promise.all([
  part(true,()=>getJson("/api/cluster"+(force?"?refresh=1":""))),part(true,()=>getJson("/api/proxy/certs")),part(hasPerm("admin"),()=>getJson(RB)),
  part(hasPerm("migrations"),()=>getJson("/api/migrations")),part(canDeploy(),()=>getJson(DP)),part(hasPerm("admin"),()=>getJson("/api/system/exposed-ports"))]);
 const issues=[],add=(level,text,detail,href)=>issues.push({level:level,text:text,detail:detail,href:href}),tiles=[];
 const names=new Map();
 if(cluster){
  const stacks=cluster.stacks,on=stacks.filter(s=>s.status!==2),bad=on.filter(s=>s.status===4||s.problems.length||s.error);
  stacks.forEach(s=>names.set(s.id,s.name));
  bad.forEach(s=>add("bad",s.name,s.status===4?"Poslední nasazení selhalo":s.error||s.problems.join(", "),"stacks/"+s.id));
  tiles.push(["Stacky",on.length-bad.length+" / "+stacks.length,bad.length?"s problémem: "+bad.length:stacks.length-on.length?"zastaveno: "+(stacks.length-on.length):"všechny běží",bad.length?"bad":"ok","dashboard/stacks"]);
  let down=0;
  cluster.nodes.forEach(n=>{if(n.error){down++;add("bad",n.name,"Server neodpovídá: "+n.error,"servers/status");return}
   [["data_disk","DATA /srv"],["system_disk","Systémový disk"]].forEach(([k,l])=>{const p=n[k]&&Number(n[k].percent);if(p>=85)add(p>=95?"bad":"warn",n.name,l+" je zaplněný na "+p.toFixed(0)+" %, volno "+n[k].free_human,"dashboard/servers")});
   const ram=percent(n.ram_total-n.ram_available_estimate,n.ram_total);if(ram>=90)add("warn",n.name,"RAM je využitá na "+ram.toFixed(0)+" %","dashboard/servers")});
  tiles.push(["Servery",cluster.nodes.length-down+" / "+cluster.nodes.length,down?"neodpovídá: "+down:"všechny online",down?"bad":"ok","dashboard/servers"]);
 }
 (exposed||[]).forEach(x=>add("bad",x.name,"Portainer Agent je dostupný z místní sítě ("+x.address+":9001). Oprav firewall podle docs/SECURITY.md","servers/status"));
 if(certs){
  certOverview=certs;const list=certs.certs||[],lvl=list.map(certLevel),bad=lvl.filter(x=>x==="bad").length,warn=lvl.filter(x=>x==="warn").length;
  list.forEach((c,i)=>{if(lvl[i]==="bad"||lvl[i]==="warn")add(lvl[i],c.host,"Certifikát: "+certShort(c).replace(/^[^\wÀ-ž]+/,""),"dashboard/certs")});
  tiles.push(["Certifikáty",list.length-bad-warn+" / "+list.length,bad?"neplatné: "+bad:warn?"brzy vyprší: "+warn:"všechny platné",bad?"bad":warn?"warn":"ok","dashboard/certs"]);
 }
 if(backups){
  const last=p=>backups.runs.find(r=>r.kind==="backup"&&r.stack_name===p.stack_name&&(r.status==="ok"||r.status==="failed")),failed=backups.policies.filter(p=>(last(p)||{}).status==="failed");
  failed.forEach(p=>add("bad",rbStackLabel(p.stack_name),"Poslední záloha selhala: "+(last(p).error||""),"backups/runs"));
  const planned=new Set(backups.policies.map(p=>p.stack_name)),missing=["@dsm"].concat(backups.stacks).filter(s=>!planned.has(s));
  if(missing.length)add("info","Bez plánu zálohování",missing.map(rbStackLabel).join(", "),"backups/plans");
  tiles.push(["Zálohy",backups.policies.length-failed.length+" / "+backups.policies.length,!backups.policies.length?"žádný plán":failed.length?"selhalo: "+failed.length:missing.length?"bez plánu: "+missing.length:"v pořádku",failed.length?"bad":missing.length?"warn":"ok","backups/plans"]);
 }
 const events=[];
 (moves||[]).forEach(j=>{const r=j.result||{},name=r.stack||names.get(j.stack_id)||"Stack "+j.stack_id;
  if(j.status==="success"&&j.result&&!r.finalized)add("warn",name,"Přesun "+r.source+" → "+r.target+" čeká na potvrzení","stacks/moves");
  events.push({at:j.created_at,text:"Přesun · "+name,ok:j.status==="success"?1:j.status==="failed"?0:2,detail:r.target?r.source+" → "+r.target:"",href:"stacks/moves"})});
 if(backups)backups.runs.forEach(r=>events.push({at:r.created_at,text:(({backup:"Záloha · ",restore:"Obnova · ",snapshot:"Snapshot · "})[r.kind]||"")+rbStackLabel(r.stack_name),ok:r.status==="ok"?1:r.status==="failed"?0:2,detail:rbStatus(r.status),href:"backups/runs"}));
 const byName=new Map(deploy?deploy.stacks.map(s=>[s.name,s.id]):[]);
 if(deploy)Object.entries(deploy.updates).forEach(([n,v])=>{if(byName.has(n))add("info",n,"Nová verze "+v+" je připravená k nasazení","stacks/"+byName.get(n)+"/updates")});
 if(deploy)deploy.recent.forEach(v=>events.push({at:v.created_at,text:(v.kind==="app"?"Aktualizace · ":"Nasazení · ")+v.stack_name,ok:v.status==="ok"?1:v.status==="deploying"?2:0,detail:v.username,href:byName.has(v.stack_name)?"stacks/"+byName.get(v.stack_name)+"/history":"stacks/list"}));
 if(tiles.length){rbEl("summaryTiles").innerHTML=tiles.map(t=>"<a class='tile "+t[3]+"' href='#"+t[4]+"'><span>"+t[0]+"</span><strong>"+esc(t[1])+"</strong><small>"+esc(t[2])+"</small></a>").join("")}
 const order={bad:0,warn:1,info:2},icon={bad:"✕",warn:"!",info:"i"};issues.sort((a,b)=>order[a.level]-order[b.level]);
 const box=rbEl("summaryIssues");
 if(cluster||!box.dataset.ready)box.innerHTML=issues.map(i=>"<a class='issue "+i.level+"' href='#"+i.href+"'><b>"+icon[i.level]+"</b><span><strong>"+esc(i.text)+"</strong><small>"+esc(i.detail)+"</small></span></a>").join("")||(cluster?"<div class='allGood'>✓ Všechno běží, nic nevyžaduje zásah.</div>":"<div class='error'>Stav se nepodařilo zjistit.</div>");
 events.sort((a,b)=>String(b.at).localeCompare(String(a.at)));
 rbEl("summaryEvents").innerHTML=events.slice(0,8).map(e=>"<a class='event' href='#"+e.href+"'><b class='"+["certBad","certOk","muted"][e.ok]+"'>"+["✕","✓","◌"][e.ok]+"</b><span><strong>"+esc(e.text)+"</strong><small>"+esc(e.detail)+"</small></span><time>"+rbDate(e.at)+"</time></a>").join("")||"<div class='muted'>Zatím nic.</div>";
 loaded(box);loaded(rbEl("summaryEvents"));
 return problems[0];
}
