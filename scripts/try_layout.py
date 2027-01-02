"""Walk through every page of DSM on the screen sizes of iPhone Duo and report what does not fit.

Checks: nothing wider than the screen, targets big enough for a finger, fields that iOS does not
zoom into, no script errors, and a phone opened and closed in the middle of typing.

Usage: python scripts/try_layout.py [webkit|chromium] [folder for pictures]
"""
import os
import re
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]
PORT = 8098
URL = "http://127.0.0.1:%d/" % PORT
# What Safari gives to a page: https://webkit.org/blog/18486/webkit-features-for-safari-27-1/
SCREENS = {"zavreny-vyska": (382, 580), "zavreny-sirka": (594, 368), "otevreny-vyska": (669, 867), "otevreny-sirka": (951, 585), "dve-okna": (385, 571)}
PAGES = ["dashboard/summary", "dashboard/stacks", "dashboard/servers", "dashboard/certs", "stacks/list", "stacks/catalog", "stacks/moves", "stacks/new",
         *("stacks/14/" + t for t in ("overview", "compose", "domains", "updates", "backup", "move", "history")), *("backups/" + t for t in ("plans", "restore", "runs", "storage", "local")),
         "dns/managed", "dns/records", *("servers/" + t for t in ("status", "roles", "add", "agents")), *("settings/" + t for t in ("integrations", "users", "access", "update"))]
# Forms that open only after a click: (page, button).
FORMS = [("stacks/catalog", "#catalogList .rbItem:has-text('Nextcloud') button:has-text('Nainstalovat')"), ("backups/plans", "#rbAddPolicy"), ("backups/storage", "button:has-text('+ Synology')"),
         ("settings/integrations", "button:has-text('+ Přidat repozitář')"), ("settings/users", "button:has-text('+ Nový uživatel')"), ("dns/records", "#newDnsButton"), ("stacks/14/overview", "#stackActions button.danger")]
MEASURE = """() => {
  const W = document.documentElement.clientWidth, found = [];
  const seen = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== "hidden" };
  const name = e => (e.id ? "#" + e.id : e.tagName.toLowerCase() + "." + (e.getAttribute("class") || "")) + " „" + (e.textContent || e.placeholder || "").trim().slice(0, 24) + "“";
  if (document.documentElement.scrollWidth > W) found.push("stránka je širší než displej: " + document.documentElement.scrollWidth + " > " + W);
  for (const e of document.querySelectorAll("body *")) {
    if (!seen(e) || e.closest(".overlay")) continue;
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    if (r.right > W + 1 && !e.closest(".subnav,pre,textarea")) found.push("přesahuje okraj: " + name(e));
    if (e.matches("button,select,input:not([type=checkbox]):not([type=radio]),nav a") && r.height < 43.5) found.push("malé na prst: " + name(e) + " " + Math.round(r.height) + " px");
    if (e.matches("input:not([type=checkbox]):not([type=radio]),select,textarea") && r.width < 100) found.push("úzké pole: " + name(e) + " " + Math.round(r.width) + " px");
    if (e.matches("input:not([type=checkbox]):not([type=radio]),select,textarea") && parseFloat(s.fontSize) < 16) found.push("iOS přiblíží stránku: " + name(e));
  }
  const tab = document.querySelector("#stackTabs .active,#subNav .active");
  if (tab && seen(tab)) { const r = tab.getBoundingClientRect(); if (r.left < 0 || r.right > W + 1) found.push("otevřená záložka není vidět: " + name(tab)); }
  const menu = document.getElementById("mainNav"); if (menu.scrollWidth > menu.clientWidth + 1) found.push("hlavní menu se nevejde");
  return [...new Set(found)].slice(0, 6);
}"""


def login(page):
    page.goto(URL); page.fill("#loginPass", "long-password"); page.click("#loginOverlay button"); page.wait_for_selector("#loginOverlay", state="hidden")


def main():
    engine, pictures = sys.argv[1] if len(sys.argv) > 1 else "webkit", sys.argv[2] if len(sys.argv) > 2 else ""
    from layout_server import RECORDS
    problems = []
    with sync_playwright() as p:
        browser = getattr(p, engine).launch(**({"executable_path": os.environ["CHROME"], "args": ["--no-sandbox"]} if os.environ.get("CHROME") else {}))
        for screen, (width, height) in SCREENS.items():
            context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=2, has_touch=True, is_mobile=True)
            page = context.new_page(); errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("dialog", lambda d: d.dismiss())
            page.route(re.compile(r"/api/dns/domains$"), lambda r: r.fulfill(json=[{"name": "example.cz"}]))
            page.route(re.compile(r"/api/dns/domains/.+/records"), lambda r: r.fulfill(json=RECORDS))
            login(page)
            for path in PAGES:
                page.goto(URL + "#" + path); page.wait_for_timeout(600)
                problems += [screen + " " + path + ": " + x for x in page.evaluate(MEASURE)]
                if pictures:
                    page.screenshot(path=os.path.join(pictures, screen + "-" + path.replace("/", "_") + ".png"))
            for path, button in FORMS:
                page.goto(URL + "#" + path); page.wait_for_timeout(600); page.locator(button).first.click(); page.wait_for_timeout(300)
                problems += [screen + " " + path + " (formulář): " + x for x in page.evaluate(MEASURE)]
                if pictures:
                    page.screenshot(path=os.path.join(pictures, screen + "-formular-" + path.replace("/", "_") + ".png"))
                page.goto("about:blank"); page.goto(URL); page.wait_for_timeout(300)
            if screen == "zavreny-vyska":
                # Opening and closing the phone must not lose what is being typed.
                page.goto(URL + "#stacks/14/compose"); page.wait_for_timeout(600); page.fill("#dpCompose", "services: {rozepsano: {}}")
                for w, h in (SCREENS["otevreny-sirka"], SCREENS["otevreny-vyska"], SCREENS["zavreny-sirka"], SCREENS["zavreny-vyska"]):
                    page.set_viewport_size({"width": w, "height": h}); page.wait_for_timeout(300)
                    problems += ["otevření telefonu %dx%d: %s" % (w, h, x) for x in page.evaluate(MEASURE)]
                    if "rozepsano" not in page.input_value("#dpCompose") or not page.url.endswith("#stacks/14/compose"):
                        problems.append("otevření telefonu %dx%d: rozepsaný text se ztratil" % (w, h))
            problems += [screen + ": chyba skriptu " + e for e in errors]
            print(screen, "%dx%d" % (width, height), "hotovo", flush=True)
            context.close()
        browser.close()
    print("\n".join(problems) or "Vše se vejde: %d stránek a %d formulářů na %d rozměrech (%s)" % (len(PAGES), len(FORMS), len(SCREENS), engine))
    return 1 if problems else 0


if __name__ == "__main__":
    server = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "layout_server.py"), str(PORT)], cwd=ROOT, env={**os.environ, "PYTHONPATH": ROOT})
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(URL + "health", timeout=2); break
            except OSError:
                time.sleep(0.5)
        code = main()
    finally:
        server.terminate()
    sys.exit(code)
