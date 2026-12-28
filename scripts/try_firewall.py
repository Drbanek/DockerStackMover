"""Prove with real packets that the management firewall also covers ports published by Docker.

Needs root, Docker, nft and gcc. Usage: sudo python scripts/try_firewall.py
"""
import os
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = r"""
#include <arpa/inet.h>
#include <unistd.h>
int main(){int s=socket(AF_INET,SOCK_STREAM,0),o=1;struct sockaddr_in a={0};a.sin_family=AF_INET;a.sin_port=htons(9001);
setsockopt(s,SOL_SOCKET,SO_REUSEADDR,&o,sizeof o);bind(s,(void*)&a,sizeof a);listen(s,8);for(;;){int c=accept(s,0,0);write(c,"agent\n",6);close(c);}}
"""


def sh(command, check=True):
    return subprocess.run(command, shell=True, check=check, capture_output=True, text=True)


def network(name, host, peer):
    sh(f"ip netns add {name}; ip link add v-{name} type veth peer name eth0 netns {name}; ip addr add {host}/24 dev v-{name}; ip link set v-{name} up;"
       f"ip -n {name} addr add {peer}/24 dev eth0; ip -n {name} link set eth0 up; ip -n {name} route add default via {host}")


def reachable(name, host, port=9001):
    code = "import socket;s=socket.create_connection(('%s',%d),2);print(s.recv(9).decode())" % (host, port)
    return "agent" in sh(f"ip netns exec {name} {sys.executable} -c \"{code}\"", check=False).stdout


def rules(source, sources):
    """The very same text the application would load."""
    text = open(os.path.join(ROOT, source)).read()
    if source.startswith("agent"):
        body = re.search(r'rules=f"""(.*?)"""', text, re.S)[1]
        return body.replace("{{", "{").replace("}}", "}").replace("{src}", sources).replace("{pts}", "9001, 9100")
    if source.endswith(".sh"):
        body = re.search(r"(table inet dockerstackmover-bootstrap \{.*?\n\})", text, re.S)[1]
        return body.replace("$WG_MAIN_IP", sources).replace("$WG_MANAGER_IP", sources).replace("wg-dsm", "v-mgmt")
    body = re.search(r"(table inet dockerstackmover-bootstrap \{\{.*?\n\}\})\nDSMFW", text, re.S)[1]
    return body.replace("{{", "{").replace("}}", "}").replace("{hub_mgmt_ip}", sources).replace("{manager_mgmt_ip}", sources).replace("wg-dsm", "v-mgmt")


def main():
    failed = False
    with tempfile.TemporaryDirectory() as d:
        open(d + "/s.c", "w").write(SERVER)
        sh(f"cd {d} && gcc -static -o server s.c && tar c server | docker import -c 'CMD [\"/server\"]' - dsm-firewall-test")
        try:
            network("lan", "192.0.2.1", "192.0.2.2"); network("mgmt", "10.200.0.11", "10.200.0.1")
            sh("docker run -d --name dsm-firewall-test -p 9001:9001 dsm-firewall-test"); time.sleep(2)
            if not (reachable("lan", "192.0.2.1") and reachable("mgmt", "10.200.0.11")):
                raise SystemExit("Zkušební kontejner neodpovídá, test nic neříká")
            for source in ("agent/app.py", "app/routes/provisioning.py", "install/bootstrap.sh"):
                text = rules(source, "10.200.0.1"); table = text.split("{")[0].strip()
                subprocess.run(["nft", "-f", "-"], input=text, text=True, check=True)
                lan, mgmt = reachable("lan", "192.0.2.1"), reachable("mgmt", "10.200.0.11")
                sh("nft delete " + table)
                ok = mgmt and not lan; failed |= not ok
                print("%-5s %-30s z LAN: %s, z managementu: %s" % ("OK" if ok else "CHYBA", source, "projde" if lan else "blokováno", "projde" if mgmt else "blokováno"))
            result = sh(f"bash {ROOT}/install/harden-firewall.sh --yes 10.200.0.1", check=False)
            lan, mgmt = reachable("lan", "192.0.2.1"), reachable("mgmt", "10.200.0.11")
            sh("systemctl restart dockerstackmover-firewall"); ok = result.returncode == 0 and mgmt and not lan and not reachable("lan", "192.0.2.1"); failed |= not ok
            print("%-5s install/harden-firewall.sh%s" % ("OK" if ok else "CHYBA", "" if ok else " " + result.stdout + result.stderr))
        finally:
            sh("docker rm -f dsm-firewall-test; docker rmi dsm-firewall-test; ip link del v-lan; ip link del v-mgmt; ip netns del lan; ip netns del mgmt", check=False)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
