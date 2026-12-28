#!/usr/bin/env bash
# Oprava management firewallu na NODE a PROXY připravených před DSM 2.9.0.
#
# Starší pravidla nechránila port 9001 (Portainer Agent): Docker zveřejněné porty
# přesměruje dřív, než se pravidla uplatní. Skript změní jen vlastní tabulku DSM,
# pravidel Dockeru a hostitele se nedotkne. Bez potvrzení se do 90 s vrátí zpět.
#
#   sudo bash harden-firewall.sh                 povolí 10.200.0.1 přes WireGuard
#   sudo bash harden-firewall.sh 192.168.1.9     povolí uvedené adresy na všech rozhraních
set -Eeuo pipefail
[[ $EUID -eq 0 ]] || { echo "Spusť přes sudo."; exit 1; }
YES=0; [[ "${1:-}" == --yes ]] && { YES=1; shift; }

command -v nft >/dev/null || { echo "Chybí nftables: apt-get install -y nftables"; exit 1; }
if (( $# )); then
  for ip in "$@"; do [[ "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "Neplatná IPv4 adresa: $ip"; exit 1; }; done
  ALLOW="ip saddr { $(IFS=,; echo "$*") }"
else
  ip link show wg-dsm >/dev/null 2>&1 || { echo "Server nemá WireGuard wg-dsm. Zadej adresu, ze které se připojuje Portainer: $0 IP"; exit 1; }
  ALLOW='iifname "wg-dsm" ip saddr 10.200.0.1'
fi

DIR=/etc/dockerstackmover; FILE=$DIR/firewall.nft; TABLE="inet dockerstackmover-bootstrap"
install -d -m 755 "$DIR"
NEW=$(mktemp); OLD=$(mktemp); trap 'rm -f "$NEW" "$OLD"' EXIT
nft list table $TABLE >"$OLD" 2>/dev/null || : >"$OLD"
cat >"$NEW" <<EOF
table $TABLE {
 # Docker redirects published ports before the input hook, so the check has to come earlier.
 chain guard {
  type filter hook prerouting priority -150; policy accept;
  fib daddr type != local accept
  ct state established,related accept
  iifname "lo" accept
  $ALLOW tcp dport { 9001, 9100 } accept
  tcp dport { 9001, 9100 } drop
 }
}
EOF
restore() { nft delete table $TABLE 2>/dev/null || true; [[ ! -s "$OLD" ]] || nft -f "$OLD"; }
nft -c -f "$NEW"
nft delete table $TABLE 2>/dev/null || true
nft -f "$NEW" || { restore; echo "Pravidla se nepodařilo načíst, vrátil jsem původní."; exit 1; }

if (( ! YES )); then
  echo "Pravidla platí. Otevři DSM → Servery → Připravenost, dej Načíst znovu a ověř, že je server Online."
  ANSWER=""; read -r -t 90 -p "Je server v DSM online? Napiš ano do 90 sekund: " ANSWER || true
  [[ "$ANSWER" == ano ]] || { restore; echo; echo "Nepotvrzeno, vrátil jsem původní pravidla."; exit 1; }
fi

[[ ! -f "$FILE" ]] || cp -a "$FILE" "$FILE.bak"
install -m 644 "$NEW" "$FILE"
cat >/etc/systemd/system/dockerstackmover-firewall.service <<EOF
[Unit]
Description=DockerStackMover management firewall
After=network-online.target docker.service
Wants=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c '$(command -v nft) delete table $TABLE >/dev/null 2>&1 || true; $(command -v nft) -f $FILE'
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable dockerstackmover-firewall.service >/dev/null 2>&1
echo "Hotovo. Porty 9001 a 9100 jsou dostupné jen pro DSM, i po restartu serveru."
