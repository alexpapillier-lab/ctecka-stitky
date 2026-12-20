#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scan-to-print mód. Čte kód ze sériového portu, vyhledá produkt v Supabase
a vytiskne štítek. Rozpozná EAN, náš kód produktu i kód dodavatele
(MobileSentrix / Apple part number).
Výstup: JSON řádky  {"status": "ok"|"error"|"info", "msg": "..."}
"""
import sys, os, json, time, signal, ssl
import urllib.request, urllib.parse, urllib.error
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Používá se stdlib urllib (ne requests) – na iMacu není requests nainstalovaný
# a stdlib je vždy k dispozici, takže scan mód nespadne na chybějící knihovně.

SUPABASE_URL = "https://osinlzagjimyrzjpdxai.supabase.co"
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Im9zaW5semFnamlteXJ6anBkeGFpIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODE2MDUzMDcsImV4cCI6MjA5NzE4MTMwN30.aWkcUv9jpwbqQ3fSHZ_damRGwSqxC_YtH3siySoMgq4"
HEADERS = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}

# Nové sloupce dovozce/je_displej/potrebuje_sn v DB ještě nemusí existovat –
# PostgREST na neznámý sloupec vrátí HTTP 400. Proto se při startu jednou
# zjistí, který SELECT funguje (viz _ensure_select), a ten se pak používá.
SELECT_FULL  = "select=code,name,ean,part_number,show_weee,dovozce,je_displej,potrebuje_sn"
SELECT_BASIC = "select=code,name,ean,part_number,show_weee"
SELECT = None   # nastaví _ensure_select()


def emit(status, msg, **extra):
    """JSON řádek pro appku. Volitelná pole (code, name, source, barcode, kind)
    používá appka v7+ pro velkou kartu výsledku. Musí to být jen stringy –
    appka v6 čte řádek jako [String: String] a jinak by ho zahodila."""
    out = {"status": status, "msg": msg}
    out.update({k: str(v) for k, v in extra.items() if v is not None})
    print(json.dumps(out, ensure_ascii=False), flush=True)
    # Chyby a úspěšné tisky ze scan módu hlásit i na dálku (viz label_printer.nahlas).
    if status in ("error", "ok"):
        try:
            from label_printer import nahlas
            nahlas("chyba" if status == "error" else "tisk", "scan: " + msg)
        except Exception:
            pass


def _default_ctx():
    # Když je k dispozici certifi, použij jeho aktuální CA balík (plné ověření).
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()

_CTX = _default_ctx()
_UNVERIFIED = ssl._create_unverified_context()


def _fetch(url):
    # Nejdřív ověřené spojení; na Big Sur má starý Python zastaralé CA certy,
    # takže při chybě ověření spojení zopakuj bez kontroly certifikátu
    # (TLS šifrování zůstává). Ostatní chyby (síť) se propagují nahoru.
    # POZOR: urllib chybu certifikátu obvykle zabalí do URLError(reason=SSLError),
    # takže `except ssl.SSLError` ji minul a záloha se nikdy nespustila. Proto
    # chytáme vše a rozhodujeme podle typu (viz label_printer.je_ssl_chyba).
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=6, context=_CTX) as r:
            return json.loads(r.read())
    except Exception as e:
        if not (isinstance(e, ssl.SSLError) or isinstance(getattr(e, "reason", None), ssl.SSLError)):
            raise
        with urllib.request.urlopen(req, timeout=6, context=_UNVERIFIED) as r:
            return json.loads(r.read())


def _ensure_select():
    """Jednou zjistí, jestli DB už má nové sloupce (SELECT_FULL), jinak
    použije SELECT_BASIC. Výsledek si pamatuje v globální SELECT. Síťová
    chyba se propaguje a SELECT zůstane None → zkusí se znovu příště."""
    global SELECT
    if SELECT is not None:
        return SELECT
    try:
        _fetch(f"{SUPABASE_URL}/rest/v1/products?{SELECT_FULL}&limit=1")
        SELECT = SELECT_FULL
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        SELECT = SELECT_BASIC
    return SELECT


def _get(query):
    return _fetch(f"{SUPABASE_URL}/rest/v1/products?{_ensure_select()}&{query}")


def lookup(barcode):
    """
    Najde produkt podle EAN, našeho kódu, nebo kódu dodavatele.
    Vrací (produkty, zdroj). Více produktů = nejednoznačné.
    """
    q = urllib.parse.quote(barcode, safe="")
    for field, label in (("ean", "EAN"), ("code", "kód produktu")):
        found = _get(f"{field}=eq.{q}&limit=2")
        if found:
            return found, label

    # Kód dodavatele: přesná shoda, pak částečná (pole může nést více kódů)
    found = _get(f"part_number=eq.{q}&limit=5")
    if found:
        return found, "kód dodavatele"

    found = _get(f"part_number=like.*{q}*&limit=5")
    # like.*X* by chytlo i kód, který je jen podřetězcem jiného – ověř po tokenech
    exact = [p for p in found if barcode in (p.get("part_number") or "").split()]
    if exact:
        return exact, "kód dodavatele"

    return [], None


# Seznam produktů, který appka (v7+) ukládá po každém úspěšném načtení z DB.
# Když není internet, scan hledá tady – tisk sám o sobě internet nepotřebuje.
CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "products_cache.json")


def lookup_cache(barcode):
    """Stejné pořadí jako lookup(): EAN → kód → kód dodavatele (po tokenech).
    Vrací (produkty, zdroj, uloženo_kdy) nebo ([], None, None)."""
    try:
        with open(CACHE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return [], None, None
    products = data.get("products") or []
    saved = (data.get("saved_at") or "")[:16].replace("T", " ")
    for field, label in (("ean", "EAN"), ("code", "kód produktu")):
        found = [p for p in products if (p.get(field) or "") == barcode]
        if found:
            return found[:2], label, saved
    found = [p for p in products if barcode in (p.get("part_number") or "").split()]
    if found:
        return found[:5], "kód dodavatele", saved
    return [], None, saved


def je_odkaz(barcode):
    b = barcode.lower()
    return "://" in b or b.startswith("www.")


def domena(barcode):
    b = barcode.split("://", 1)[-1]
    return b.split("/", 1)[0][:40]


def print_it(product):
    from label_printer import render_label_image, print_label, default_length, importer_text_for
    name = product["name"]
    show_weee = product.get("show_weee")
    # Hodnoty z DB mají přednost; None (sloupec chybí / nevyplněno) → podle názvu.
    je_displej = product.get("je_displej")
    length_mm = default_length(name) if je_displej is None else (125 if je_displej else 62)
    # Scan mód tiskne na 300 DPI kvůli rychlosti (zhruba 2× rychlejší než 600).
    # Render i tisk musí být na stejném DPI.
    img = render_label_image(
        product["code"], name,
        length_mm=length_mm,
        importer_text=importer_text_for(name, product.get("dovozce")),
        show_weee=True if show_weee is None else show_weee,
        dpi_600=False,
    )
    return print_label(img, dpi_600=False)


def find_serial_port():
    import glob
    candidates = glob.glob("/dev/tty.usb*") + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/cu.usb*")
    return candidates[0] if candidates else None


def handle(barcode):
    emit("info", f"Naskenováno: {barcode}")

    if je_odkaz(barcode):
        emit("error", f"Naskenován QR kód s odkazem ({domena(barcode)}), ne čárový kód produktu",
             barcode=barcode, kind="qr")
        return

    offline = None
    try:
        products, source = lookup(barcode)
    except Exception as e:
        products, source, saved = lookup_cache(barcode)
        if saved is None:
            emit("error", f"Chyba spojení s databází: {e}", barcode=barcode, kind="offline")
            return
        offline = saved
        emit("info", f"Bez internetu – hledám v uloženém seznamu z {saved}")

    if not products:
        # repr ukáže i neviditelné znaky, pokud je čtečka přidává
        kde = f" (uložený seznam z {offline})" if offline else ""
        emit("error", f"Produkt nenalezen: {barcode!r} (délka {len(barcode)}){kde}",
             barcode=barcode, kind="nenalezen")
        return

    if len(products) > 1:
        codes = ", ".join(p["code"] for p in products)
        emit("error", f"{barcode} má více produktů ({codes}) – vyber ručně",
             barcode=barcode, kind="vice")
        return

    product = products[0]
    emit("info", f"Nalezeno přes {source}: {product['code']} – {product['name']}")
    extra = dict(code=product["code"], name=product["name"], source=source, barcode=barcode,
                 offline="1" if offline else None)
    try:
        ok, err = print_it(product)
    except Exception as e:
        emit("error", f"Tisk selhal: {e}", kind="tisk", **extra)
        return
    if ok:
        emit("ok", f"Vytištěno: {product['name']}", **extra)
    else:
        emit("error", f"Tisk selhal: {err}", kind="tisk", **extra)


def _drzitele(port):
    """PID procesů, které mají port otevřený (přes lsof; tty i cu varianta)."""
    import subprocess
    cesty = {port, port.replace("/dev/tty.", "/dev/cu."), port.replace("/dev/cu.", "/dev/tty.")}
    pids = set()
    for c in cesty:
        if not os.path.exists(c):
            continue
        try:
            out = subprocess.run(["/usr/sbin/lsof", "-t", c], capture_output=True, text=True, timeout=5).stdout
            pids |= {int(x) for x in out.split() if x.isdigit()}
        except Exception:
            pass
    pids.discard(os.getpid())
    return pids


def _prikaz(pid):
    import subprocess
    try:
        return subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def uvolni_port(port):
    """Ukončí staré scan_print.py, které drží port. Vrátí popis cizích držitelů."""
    cizi = []
    stare = []
    for pid in _drzitele(port):
        cmd = _prikaz(pid)
        if "scan_print.py" in cmd:
            stare.append(pid)
        else:
            cizi.append(f"{os.path.basename(cmd.split(' ')[0]) or '?'} (pid {pid})")
    for pid in stare:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    for _ in range(20):                       # počkej max 2 s, pak natvrdo
        if not any(_zije(p) for p in stare):
            break
        time.sleep(0.1)
    for pid in stare:
        if _zije(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    if stare:
        time.sleep(0.3)
        emit("info", f"Ukončen starý skenovací proces (pid {', '.join(map(str, stare))}), který držel čtečku")
    return cizi


def _zije(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def hlidej_rodice():
    """Když appka skončí (⌘Q, pád), tenhle proces by běžel dál, držel čtečku
    a dál tiskl. Hlídá proto rodiče a s ním skončí."""
    import threading
    rodic = os.getppid()
    def smycka():
        while True:
            time.sleep(2)
            if os.getppid() != rodic:
                os._exit(0)
    threading.Thread(target=smycka, daemon=True).start()


def run():
    import serial
    port = find_serial_port()
    if not port:
        emit("error", "Sériový port nenalezen – zkontroluj připojení čtečky")
        sys.exit(1)

    try:
        ser = serial.Serial(port, baudrate=9600, timeout=0.1)
    except Exception as e:
        # Port drží jiný proces – typicky scan_print.py, který zůstal běžet po
        # zavřené appce. Ten ukonči a zkus to znovu; cizí program jen pojmenuj.
        if getattr(e, "errno", None) != 16 and "Errno 16" not in str(e):
            emit("error", f"Nelze otevřít port {port}: {e}")
            sys.exit(1)
        cizi = uvolni_port(port)
        try:
            ser = serial.Serial(port, baudrate=9600, timeout=0.1)
        except Exception as e2:
            kdo = f" – drží ho {', '.join(cizi)}" if cizi else ""
            emit("error", f"Čtečka je obsazená jiným programem{kdo}. Zavři ho, nebo čtečku odpoj a znovu zapoj.",
                 kind="port")
            sys.exit(1)

    emit("info", f"Připojeno: {port} – skenuj produkt")

    buf = b""
    while True:
        chunk = ser.read(64)
        if chunk:
            buf += chunk
            # Zpracuj KAŽDÝ kompletní řádek zvlášť (oddělený \r nebo \n).
            # Nedokončený zbytek zůstane v bufferu na příště – takže i rychlé
            # skenování za sebou = jeden štítek na každý sken (nic se neslepí).
            buf = _process_lines(buf)
        time.sleep(0.05)


def _process_lines(buf):
    """Vytiskne každý ukončený kód z bufferu, vrátí nedokončený zbytek."""
    while True:
        idx = -1
        for sep in (b"\r", b"\n"):
            i = buf.find(sep)
            if i != -1 and (idx == -1 or i < idx):
                idx = i
        if idx == -1:
            return buf                      # žádný celý řádek – zbytek nech na příště
        line, buf = buf[:idx], buf[idx + 1:]
        barcode = line.decode("utf-8", errors="ignore").strip()
        if barcode:
            handle(barcode)


signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

if __name__ == "__main__":
    # Jednou při startu zjisti, které sloupce DB má. Když je síť zrovna
    # nedostupná, nepadej – zjistí se to při prvním skenu.
    try:
        _ensure_select()
    except Exception as e:
        emit("info", f"Databáze zatím nedostupná ({e}) – zkusím znovu při skenu")

    # Ruční test bez čtečky:  python3 scan_print.py 107082001032
    if len(sys.argv) > 1:
        handle(sys.argv[1])
    else:
        hlidej_rodice()
        run()
