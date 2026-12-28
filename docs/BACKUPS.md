# Zálohy

DSM zálohuje stacky a vlastní nastavení nástrojem [restic](https://restic.net). Data jdou z NODE rovnou do úložiště, nepřes MGMT. Vše se šifruje už na NODE a nahrávají se jen změny.

Nastavení najdeš v menu **Zálohy**.

## Šifrovací klíč

Každé úložiště má vlastní klíč. DSM ho ukáže po přidání úložiště a kdykoli později tlačítkem **Šifrovací klíč**. Ulož si ho mimo server. Bez klíče zálohy nejde obnovit.

## Synology

1. Ovládací panel → Souborové služby → FTP → zapni **SFTP**.
2. Vytvoř sdílenou složku, např. `zalohy`.
3. Vytvoř uživatele jen pro zálohy. Dej mu zápis do této složky a povol aplikaci SFTP.
4. V DSM přidej úložiště a jako složku zadej `/zalohy/dsm`.

NAS musí být dostupný ze všech NODE, které na něj zálohují (LAN nebo WireGuard). DSM si při prvním připojení uloží klíč serveru a jiný pak odmítne. Po výměně NAS použij v úpravě úložiště volbu **Znovu načíst klíč serveru**.

## OneDrive

1. Na počítači s prohlížečem stáhni [rclone](https://rclone.org/downloads/) a spusť `rclone authorize "onedrive"`.
2. Přihlas se a hned vlož celý výstup do DSM.

Přihlášení se obnovuje při každé záloze. Když se OneDrive 90 dní nepoužije, přihlášení vyprší a je potřeba vložit nový výstup.

Pokud tenant nepovoluje aplikaci rclone, zaregistruj v Microsoft Entra vlastní: Redirect URI typu Web `http://localhost:53682/`, delegovaná oprávnění Microsoft Graph `Files.ReadWrite.All`, `offline_access`, `User.Read`. Client ID, secret a tenant vyplň v části **Pokročilé**.

## Co se zálohuje

- named volumes stacku, compose a proměnné prostředí
- u položky **Nastavení DSM** databáze DSM (lokality, NODE, směrování, uživatelé, tokeny, plány záloh)

Nezálohují se bind mounty. DSM na ně u zálohy upozorní. Nezálohuje se ani hostitelský systém MGMT a jeho klíče WireGuard.

Ve výchozím režimu se stack zastaví jen na vytvoření lokální kopie volumes a do úložiště se nahrává už za provozu. Na `/srv` je dočasně potřeba místo o velikosti dat stacku.

## Obnova stacku

- **Data ve stávajícím stacku:** záloha se nejdřív stáhne, pak se stack zastaví, současný stav se uloží jako lokální snapshot a data se vymění. Při chybě se vrátí původní data. Compose se nemění. Dočasně je potřeba místo na staženou zálohu i pojistný snapshot. Snapshot po kontrole smaž.
- **Celý stack na NODE:** pro případ ztráty NODE. Vytvoří volumes i stack a upraví IP publikovaných portů. DNS a proxy se nemění.

## Obnova samotného DSM

Stačí přístup k úložišti a šifrovací klíč. Nainstaluj DSM, zastav jeho kontejner a na počítači s resticem spusť například pro Synology:

~~~bash
restic -r sftp:uzivatel@nas:/zalohy/dsm restore latest --tag dsm --target ./obnova
~~~

Soubor `obnova/backup/dsm/mover.db` nahraj do volume `dockerstackmover-data` jako `mover.db`, vedle něj `obnova/backup/dsm/secret.key` (bez něj nejdou přečíst uložené tokeny) a kontejner spusť. U OneDrive nastav `rclone config` a použij `-r rclone:onedrive:DockerStackMover`.
