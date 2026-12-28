# Aktualizace aplikací

DSM hlídá nové verze aplikace na GitHubu a nasadí je tlačítkem, v DSM i přímo v aplikaci. Aplikace k tomu nepotřebuje účet ani token v Portaineru.

## Nastavení

1. Pro soukromý repozitář připrav na GitHubu fine-grained token jen pro čtení s oprávněním *Contents: Read* a *Actions: Read*. Veřejný repozitář token nepotřebuje.
   - **Seznam repozitářů** (**Nastavení → Integrace → Repozitáře na GitHubu**): každý repozitář má vlastní token, u stacku ho jen vybereš. DSM token při uložení ověří.
   - **Token u aplikace** (stack → **Aktualizace** → *Jiný repozitář*) platí jen pro tento stack a má přednost. Hodí se tomu, kdo nespravuje celé DSM.
   - Globální token zadaný v DSM 2.6.0 platí dál pro repozitáře mimo seznam. V seznamu ho můžeš smazat.
2. U stacku otevři **Aktualizace** a vyber repozitář a vyplň proměnnou s verzí a cestu k compose. Například pro IS: `itsit-cz/IS`, `IS_VERSION`, `deploy/docker-compose.yml`.
3. Zvol kanál:
   - **Vydané verze:** GitHub Release s tagem `vX.Y.Z`, nasadí se image `X.Y.Z`.
   - **Vývoj:** poslední změna ve větvi, u které úspěšně doběhlo workflow. Nasadí se image s celým hashem commitu.

Když je vyplněná cesta k compose, vezme se při aktualizaci z repozitáře ve stejné verzi. Ruční úpravy compose se tím ztratí, DSM na ně předem upozorní. Porty pro domény DSM zachová. S prázdnou cestou se mění jen proměnná s verzí.

## Průběh

1. Snapshot dat (stack se krátce zastaví). Ponechávají se dva poslední.
2. Nasazení nové verze a kontrola, že kontejnery běží, nejdéle 5 minut.
3. Při chybě se vrátí předchozí verze. **Data se sama nevrací:** pokud je nová verze už převedla, obnov je v **Zálohy → Lokální snapshoty**.

## Tlačítko v aplikaci

Zapni ho u stacku v **Aktualizace → Tlačítko v aplikaci**. DSM ověří, že je z NODE dostupné, vloží do proměnných stacku klíč a jednou ho znovu nasadí. Klíč platí jen pro tento stack a umí jen dvě věci: zjistit nabízenou verzi a nasadit ji.

| Proměnná | Význam |
|---|---|
| `DSM_UPDATE_URL` | adresa rozhraní |
| `DSM_UPDATE_TOKEN` | klíč |
| `UPDATE_WEBHOOK_URL` | adresa webhooku i s klíčem, pro aplikace, které umí webhook Portaineru |

Compose je musí službě předat, například `DSM_UPDATE_URL: ${DSM_UPDATE_URL:-}`.

~~~
GET  $DSM_UPDATE_URL[?channel=dev|release][&force=1]
     {"current", "channel", "checked_at", "available": {"target", "label", "published_at", "notes"} | null,
      "error", "running", "last": {"status", "message", "created_at"} | null}

POST $DSM_UPDATE_URL   {"target": "1.4.0", "channel": "release"}    oba údaje jsou nepovinné
     202 {"target", "label"}

Authorization: Bearer $DSM_UPDATE_TOKEN
~~~

Nasadit jde jen právě nabízená verze. Jiný kanál, než je nastavený v DSM, smí aplikace použít jen s povolením u stacku. Chyby mají tvar `{"detail": "text"}`.

### Aplikace s webhookem (IS)

IS použije `UPDATE_WEBHOOK_URL` bez úpravy kódu. Musí ale mít prázdné údaje o Portaineru (`PORTAINER_URL`, `PORTAINER_TOKEN` a stejná pole v Administrace → Systém), protože ty mají přednost. Token GitHubu pro zjišťování verzí zatím potřebuje dál. Kanál v DSM nastav stejně jako v IS, nebo povol, aby si ho aplikace přepínala.
