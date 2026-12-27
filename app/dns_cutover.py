"""DNS cutover for migrations between sites.

A public host reaches a site either through its own A record or through a CNAME
to the site's PROXY anchor (what DSM creates for managed routes). Planning is
read-only, so pre-flight can report every problem before the source is stopped.
"""
from .core import *
from .core import _dns_record_fqdn

# migration_worker waits this long for public resolvers after the switch.
DNS_PROPAGATION_TIMEOUT = 300


def _clean(value):
    return str(value or "").strip().rstrip(".").lower()


def _site_anchor(endpoint_settings):
    return _clean((get_site(endpoint_settings.get("site")) or {}).get("proxy_dns_hostname"))


async def _cname_leads_to(content, ip):
    try:
        _, record = await vas_find_a_record(content)
    except Exception:
        return False
    return str(record.get("content") or "").strip() == ip


async def _plan_host(host, source_ip, target_ip, source_anchor, target_anchor):
    zone, records = await vas_find_zone(host)
    matches = [r for r in records if _dns_record_fqdn(r, zone) == host
               and str(r.get("type") or "").upper() in ("A", "AAAA", "CNAME")]
    if not matches:
        raise RuntimeError(host + ": v zóně " + zone + " není záznam A ani CNAME")
    if len(matches) > 1:
        raise RuntimeError(host + ": v DNS je víc záznamů A/AAAA/CNAME, automatické přepnutí není jednoznačné")
    record = matches[0]
    record_type = str(record.get("type")).upper()
    content = str(record.get("content") or "").strip()
    change = {"provider": "vas-hosting", "zone": zone, "record_id": record["id"], "host": host,
              "type": record_type, "ttl": int(record.get("ttl") or 60)}
    if record_type == "A":
        if content != source_ip:
            raise RuntimeError(host + ": A záznam ukazuje na " + content + ", očekáváno " + source_ip)
        return {**change, "old_content": content, "new_content": target_ip}
    if record_type == "CNAME":
        current = _clean(content)
        if current != source_anchor and not await _cname_leads_to(current, source_ip):
            raise RuntimeError(host + ": CNAME ukazuje na " + current + ", což není PROXY zdrojové lokality")
        if not target_anchor:
            raise RuntimeError(host + ": cílová lokalita nemá nastavený Proxy DNS hostname")
        if current == target_anchor:
            raise RuntimeError(host + ": CNAME už ukazuje na cílovou PROXY " + target_anchor)
        if not await _cname_leads_to(target_anchor, target_ip):
            raise RuntimeError(target_anchor + ": chybí A záznam na " + target_ip + "; založ ho v záložce DNS")
        return {**change, "old_content": current, "new_content": target_anchor}
    raise RuntimeError(host + ": záznam typu " + record_type + " DSM neumí přepnout")


async def plan_dns_cutover(domains, source_id, target_id):
    """Return {"needed", "reason", "changes"}; raise when the switch cannot be done safely."""
    hosts = []
    for domain in domains or []:
        host = _clean(domain.get("host"))
        if host and host not in hosts:
            hosts.append(host)
    settings = get_endpoint_settings()
    source = settings.get(int(source_id), {})
    target = settings.get(int(target_id), {})
    source_ip, target_ip = source.get("public_ip") or "", target.get("public_ip") or ""

    def skip(reason):
        return {"needed": False, "reason": reason, "changes": []}

    if not hosts:
        return skip("stack nemá doménu")
    if source_ip and source_ip == target_ip:
        return skip("stejná veřejná IP")
    if not vas_hosting_enabled():
        return skip("DNS provider není nakonfigurován")
    if not source_ip or not target_ip:
        return skip("chybí Public IP zdroje nebo cíle")
    changes, errors = [], []
    for host in hosts:
        try:
            changes.append(await _plan_host(host, source_ip, target_ip, _site_anchor(source), _site_anchor(target)))
        except Exception as exc:
            errors.append(str(exc))
    if errors:
        raise RuntimeError(" · ".join(errors))
    return {"needed": True, "reason": source_ip + " → " + target_ip, "changes": changes}


async def _update_cname(change, content, ttl):
    zone, host = change["zone"], change["host"]
    relative = host[:-len(zone) - 1] if host.endswith("." + zone) else host
    api_url, api_key = vas_config()
    async with httpx.AsyncClient(base_url=api_url, headers={"X-API-Key": api_key}, timeout=30) as c:
        r = await c.post("/domains/" + zone + "/dns-records/" + str(change["record_id"]),
                         json={"name": relative, "content": content, "type": "CNAME", "ttl": int(ttl or 60)})
    if r.status_code not in (200, 201, 204):
        raise RuntimeError("Váš Hosting DNS update failed for " + host + ": HTTP " + str(r.status_code) + " " + r.text[:300])
    current = [_clean(x.get("content")) for x in await vas_dns_records(zone)
               if _dns_record_fqdn(x, zone) == host and str(x.get("type") or "").upper() == "CNAME"]
    if current != [_clean(content)]:
        raise RuntimeError("DNS update verification failed for " + host + ": expected " + content + ", got " + str(current))


async def apply_dns_change(change, key, ttl=None):
    """Write change["new_content"] or change["old_content"] and keep DSM ownership metadata in step."""
    content, ttl = change[key], int(ttl or change.get("ttl") or 60)
    if change.get("type", "A") == "CNAME":
        await _update_cname(change, content, ttl)
    else:
        await vas_update_a_record(change["zone"], change["record_id"], change["host"], content, ttl)
    # Otherwise the managed record would be reported as drift and DSM would refuse to delete it.
    with db() as conn:
        conn.execute("UPDATE managed_dns_records SET expected_content=? WHERE zone=? AND provider_record_id=?",
                     (content, change["zone"], str(change["record_id"])))
