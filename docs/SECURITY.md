# Bezpečnost DSM

## Firewall na NODE a PROXY

Porty 9001 (Portainer Agent) a 9100 (Node Agent) smí být dostupné jen pro DSM přes WireGuard. Do verze 2.8.0 pravidla **nechránila port 9001**, protože Docker zveřejněné porty přesměruje dřív, než se pravidla uplatní. Kdo je v místní síti, mohl se k agentovi připojit.

Servery připravené ve verzi 2.9.0 a novější jsou v pořádku. Na dřívějších spusť jednou na každém NODE a PROXY:

~~~bash
curl -fsSL https://raw.githubusercontent.com/Drbanek/DockerStackMover/main/install/harden-firewall.sh -o harden-firewall.sh
sudo bash harden-firewall.sh
~~~

Skript nová pravidla zapne, počká na tvoje potvrzení, že je server v DSM online, a bez něj se do 90 sekund vrátí k původním. Když se Portainer k serveru připojuje jinak než přes WireGuard, přidej jeho adresu: `sudo bash harden-firewall.sh 192.168.1.9`.

DSM otevřený port 9001 samo zkouší a hlásí ho v **Přehledu**. Vidí jen servery, na jejichž místní síť dosáhne; u vzdálených lokalit skript spusť i bez hlášení.

## Uložené tokeny a hesla

Tokeny Portaineru, GitHubu a agentů, klíč k DNS, přístupy k úložištím a proměnné v historii nasazení jsou v databázi šifrované. Klíč je v souboru `secret.key` vedle ní, nebo v proměnné `MOVER_SECRET_KEY`. Kdo má celý volume, má i klíč; samotná databáze nestačí.

- Ztráta klíče znamená zadat tokeny znovu. Záloha DSM ho obsahuje, sama je šifrovaná.
- Po aktualizaci na 2.9.0 se nejde vrátit ke starší verzi bez nového zadání tokenů, starší verze zašifrované údaje nepřečte.

## Přihlášení

- 10 neúspěšných pokusů z jedné adresy, nebo 30 na jeden účet, zastaví přihlášení na 15 minut. Adresu, ze které se uživatel dříve přihlásil, útok odjinud nezablokuje.
- Přihlášení vyprší po 8 hodinách. Změna hesla, zablokování nebo smazání uživatele ukončí jeho ostatní přihlášení hned.
- Přístup z internetu nech omezený na své adresy (**Nastavení → Přístup k DSM**).

## Co je potřeba vědět

- **Oprávnění nasazovat stacky je v praxi plný přístup k NODE.** Kontejner si může připojit libovolnou složku serveru. Dávej ho jen lidem, kterým bys dal i správu serveru.
- **Certifikát Portaineru DSM neověřuje**, protože ho má Portainer vlastní. Spojení proto veď jen po síti správy.
- **První spuštění:** dokud není založený správce, může ho založit kdokoliv, kdo na DSM dosáhne. Dokonči nastavení hned po instalaci a zveřejni DSM až potom.

## Kontroly

Při každé změně a jednou týdně CI ověřuje firewall skutečnými pakety a hledá známé zranitelnosti v knihovnách.
