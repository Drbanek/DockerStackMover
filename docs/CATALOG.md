# Katalog aplikací

**Stacky → Katalog aplikací.** Vybereš aplikaci, zadáš název, NODE a doménu a DSM vytvoří běžný stack. Hesla vygeneruje, najdeš je u stacku v záložce **Compose** mezi proměnnými. **Upravit před nasazením** otevře výsledné compose v editoru; takový stack pak katalog nesleduje a doménu mu přidáš ručně.

Základní katalog je součástí DSM (`app/catalog_apps`). Každou jeho aplikaci CI při změně a jednou týdně opravdu spustí a ověří, že odpovídá.

## Aktualizace

Stack z katalogu ukáže v záložce **Aktualizace** novou verzi, jakmile ji katalog označí za ověřenou. Mění se jen `APP_VERSION`, compose zůstává, takže se neztratí tvoje úpravy. Před aktualizací se uloží snapshot dat. Nové verze základního katalogu přicházejí s aktualizací DSM.

## Vlastní katalog

V **Nastavení → Integrace → Repozitáře na GitHubu** přidej repozitář a zaškrtni **Obsahuje šablony aplikací**. Může být i soukromý, token potřebuje oprávnění *Contents: Read*. DSM ho načítá každých 30 minut, hned přes **Obnovit** v katalogu. Připojuj jen repozitáře, kterým důvěřuješ: šablona určuje, co se na NODE spustí.

~~~
catalog/
  moje-aplikace/
    app.yml
    compose.yml
~~~

`app.yml`:

~~~yaml
name: Moje aplikace
description: Jedna věta, k čemu je.
category: Interní
version: 1.4.0            # ověřená verze, tvar 1.2.3
service: web              # služba v compose, na kterou vede doména
port: 8080                # port uvnitř kontejneru
domain: required          # nebo optional
website: https://example.com
notes: Co udělat po instalaci.
one_major_at_a_time: true # hlavní verze se nesmí přeskočit
versions: ["1.3.2"]       # další ověřené verze pro postupný přechod
fields:
  - {name: DB_PASSWORD, label: Heslo databáze, type: secret, length: 32}
  - {name: ADMIN_USER, label: Jméno správce, type: text, default: spravce, pattern: "[a-z]+"}
  - {name: MODE, label: Režim, type: select, default: a, options: {a: První, b: Druhý}}
~~~

Pravidla pro `compose.yml`:

- Verze image je `${APP_VERSION}`, doména `${APP_DOMAIN}` (jen s `domain: required`). Každá další proměnná má pole v `app.yml`.
- Data patří do pojmenovaných volumes, jinak je DSM nezálohuje ani nepřesune.
- Pro web stačí `expose`, port pro doménu doplní DSM.
- Hesla do šablony nepiš, od toho je `type: secret`.
