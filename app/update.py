"""Update mit einem Klick: neueste Version von GitHub laden, einspielen, neu starten.

Was ersetzt wird: Programm (app/), tools/, Starter, FotoArchiv.app, LIESMICH/README/Lizenzen, mitgelieferte Modelle
(models/ wird nur ergänzt/überschrieben – geladene Bildinhalt-Modelle bleiben) und – nur wenn sich die Laufzeit
geändert hat – runtime/.
Was nie angefasst wird: data/ (Katalog, Vorschaubilder, Einstellungen), Musik/, die Fotos selbst.

Ablauf: GitHub-Release prüfen → bei gleicher Laufzeit nur den Quellstand des Releases laden (klein), sonst das
komplette Release-ZIP → in .update/neu entpacken → altes Programm nach .update/vorher-<version> sichern →
Dateien ersetzen → FotoArchiv startet sich neu. Geht etwas schief, bleibt die alte Version unverändert in Betrieb.
"""
import json
import os
import shutil
import stat
import sys
import threading
import time
import traceback
import urllib.request
import zipfile

import common

REPO = os.environ.get("FOTOARCHIV_REPO") or "francoisreinert/FotoArchiv"
API = "https://api.github.com/repos/" + REPO
BASE = common.BASE_DIR
WORK = os.path.join(BASE, ".update")
VERSION_FILE = os.path.join(common.APP_DIR, "VERSION")
# Ordner/Dateien des Pakets (wie tools/make_paket.py); data/ und Musik/ fehlen absichtlich
ERSETZEN = ["app", "tools", "Lizenzen", "screenshots", "FotoArchiv.app"]
DATEIEN = ["FotoArchiv starten (Mac).command", "FotoArchiv starten (Windows).cmd", "Verknüpfung anlegen (Windows).cmd",
           "FotoArchiv.ico", "LIESMICH.txt", "README.md", "DRITTANBIETER.md", "LICENSE"]

JOB = {"running": False, "phase": "", "done": 0, "total": 0, "error": None, "fertig": None}
_check = {"at": 0, "d": None}


def version():
    try:
        with open(VERSION_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return "?"


def _rt_version(base=BASE):
    try:
        with open(os.path.join(base, "runtime", "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def entwicklerkopie():
    """Eigene Arbeitskopie (Git oder mit lokalen Teilen): nie per Knopf überschreiben."""
    return any(os.path.exists(os.path.join(BASE, x)) for x in (".git", "CLAUDE.md", os.path.join("app", "farm.py")))


def _get(url, accept="application/vnd.github+json", timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "FotoArchiv-Update", "Accept": accept})
    return urllib.request.urlopen(req, timeout=timeout)


def _vt(v):
    """„v1.8.3“ → (1, 8, 3) zum Vergleichen."""
    out = []
    for p in str(v).lstrip("vV").split("."):
        n = "".join(c for c in p if c.isdigit())
        out.append(int(n) if n else 0)
    return tuple(out)


def check(force=False):
    if not force and _check["d"] and time.time() - _check["at"] < 3600:
        return _check["d"]
    d = {"version": version(), "entwickler": entwicklerkopie()}
    try:
        with _get(API + "/releases/latest") as r:
            rel = json.load(r)
        tag = rel.get("tag_name") or ""
        asset = next((a for a in rel.get("assets", []) if a.get("name", "").endswith(".zip")), None)
        rt_neu = ""
        try:
            with _get("https://raw.githubusercontent.com/%s/%s/runtime/VERSION" % (REPO, tag), "text/plain") as r:
                rt_neu = r.read().decode().strip()
        except Exception:
            pass
        klein = bool(rt_neu) and rt_neu == _rt_version()
        d.update(neu=tag.lstrip("vV"), name=rel.get("name") or tag, notizen=(rel.get("body") or "")[:3000],
                 seite=rel.get("html_url"), tag=tag,
                 verfuegbar=_vt(tag) > _vt(d["version"]) if d["version"] != "?" else True,
                 quelle=("zipball" if klein else "asset"),
                 groesse=None if klein else (asset or {}).get("size"),
                 asset=(asset or {}).get("url"))
    except Exception as ex:
        d["fehler"] = "GitHub nicht erreichbar: %s" % ex
    _check.update(at=time.time(), d=d)
    return d


def _laden(url, ziel, accept):
    JOB.update(phase="Lädt neue Version …", done=0, total=0)
    with _get(url, accept, timeout=60) as r, open(ziel + ".part", "wb") as f:
        JOB["total"] = int(r.headers.get("Content-Length") or 0)
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
            JOB["done"] += len(b)
    os.replace(ziel + ".part", ziel)


def _entpacken(zpath, ziel):
    JOB.update(phase="Entpacken …", done=0, total=0)
    with zipfile.ZipFile(zpath) as z:
        infos = z.infolist()
        JOB["total"] = len(infos)
        for i in infos:
            name = i.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise RuntimeError("Ungültiger Pfad im Paket: %s" % name)
            z.extract(i, ziel)
            mode = (i.external_attr >> 16) & 0o777
            if mode and not i.is_dir():
                p = os.path.join(ziel, *name.split("/"))
                os.chmod(p, mode | stat.S_IRUSR | stat.S_IWUSR)
            JOB["done"] += 1
    # Wurzel finden: der Ordner mit app/server.py (ZIP: „FotoArchiv/“, Quellstand: „<repo>-<sha>/“)
    for d, dirs, _f in os.walk(ziel):
        if os.path.exists(os.path.join(d, "app", "server.py")):
            return d
        if d.count(os.sep) - ziel.count(os.sep) > 2:
            dirs[:] = []
    raise RuntimeError("Im Paket fehlt app/server.py")


def _einspielen(neu, alt_version):
    JOB.update(phase="Einspielen …", done=0, total=0)
    sicher = os.path.join(WORK, "vorher-" + (alt_version if alt_version != "?" else time.strftime("%Y%m%d-%H%M%S")))
    if os.path.exists(sicher):
        shutil.rmtree(sicher, ignore_errors=True)
    os.makedirs(sicher)
    shutil.copytree(common.APP_DIR, os.path.join(sicher, "app"), ignore=shutil.ignore_patterns("__pycache__"))
    for d in ERSETZEN:
        src = os.path.join(neu, d)
        if not os.path.isdir(src):
            continue
        dst = os.path.join(BASE, d)
        if os.path.isdir(dst):
            shutil.rmtree(dst, ignore_errors=True)  # alte Dateien weg (sonst bleiben entfernte Module liegen)
        shutil.copytree(src, dst)
    for f in DATEIEN:
        src = os.path.join(neu, f)
        if os.path.isfile(src):
            if f.endswith(".cmd"):  # Windows-Starter brauchen CRLF (der Quellstand hat evtl. nur LF)
                with open(src, "rb") as fh:
                    b = fh.read().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                with open(os.path.join(BASE, f), "wb") as fh:
                    fh.write(b)
            else:
                shutil.copy2(src, os.path.join(BASE, f))
    # models/: nur ergänzen/überschreiben (geladene Bildinhalt-Modelle bleiben)
    src = os.path.join(neu, "models")
    if os.path.isdir(src):
        for d, _dirs, files in os.walk(src):
            rel = os.path.relpath(d, src)
            os.makedirs(os.path.join(BASE, "models", rel), exist_ok=True)
            for f in files:
                shutil.copy2(os.path.join(d, f), os.path.join(BASE, "models", rel, f))
    # runtime/: nur aus dem kompletten Paket (der Quellstand enthält nur runtime/VERSION)
    if os.path.exists(os.path.join(neu, "runtime")) and len(os.listdir(os.path.join(neu, "runtime"))) > 1:
        shutil.rmtree(os.path.join(BASE, "runtime"), ignore_errors=True)
        shutil.copytree(os.path.join(neu, "runtime"), os.path.join(BASE, "runtime"))
    if not os.path.exists(VERSION_FILE):  # ältere Releases ohne app/VERSION: Tag eintragen
        with open(VERSION_FILE, "w", encoding="utf-8") as fh:
            fh.write(JOB.get("ziel_version") or "")


def _run(d, neustart):
    try:
        if os.path.exists(os.path.join(WORK, "neu")):
            shutil.rmtree(os.path.join(WORK, "neu"), ignore_errors=True)
        os.makedirs(os.path.join(WORK, "neu"), exist_ok=True)
        zpath = os.path.join(WORK, "paket.zip")
        if d["quelle"] == "zipball":
            _laden(API + "/zipball/" + d["tag"], zpath, "application/vnd.github+json")
        else:
            _laden(d["asset"], zpath, "application/octet-stream")
        neu = _entpacken(zpath, os.path.join(WORK, "neu"))
        JOB["ziel_version"] = d.get("neu")
        _einspielen(neu, version())
        shutil.rmtree(os.path.join(WORK, "neu"), ignore_errors=True)
        try:
            os.remove(zpath)
        except OSError:
            pass
        _check.update(at=0, d=None)
        JOB.update(phase="Fertig – FotoArchiv startet neu …", fertig=time.time())
        print(" Update auf %s eingespielt – Neustart." % d.get("neu"))
        neustart()
    except Exception as ex:
        traceback.print_exc()
        JOB.update(error="Update fehlgeschlagen: %s – die bisherige Version läuft weiter." % ex)
    finally:
        JOB["running"] = False


def start(neustart):
    """neustart: Funktion, die FotoArchiv neu startet (server._restart)."""
    if JOB["running"]:
        return {"ok": True, "laeuft": True}
    if entwicklerkopie():
        return {"ok": False, "error": "Das ist eine Entwicklerkopie – Updates hier über Git, nicht per Knopf."}
    d = check(force=True)
    if d.get("fehler"):
        return {"ok": False, "error": d["fehler"]}
    if not d.get("verfuegbar"):
        return {"ok": False, "error": "Schon die neueste Version (%s)." % d["version"]}
    if d["quelle"] == "asset" and not d.get("asset"):
        return {"ok": False, "error": "Im Release fehlt das Paket."}
    frei = shutil.disk_usage(BASE).free
    if frei < 3 * (d.get("groesse") or 100 << 20):
        return {"ok": False, "error": "Zu wenig freier Platz für das Update."}
    JOB.update(running=True, phase="Startet …", done=0, total=0, error=None, fertig=None)
    threading.Thread(target=_run, args=(d, neustart), daemon=True).start()
    return {"ok": True}


if __name__ == "__main__":  # python app/update.py → nur prüfen
    print(json.dumps(check(force=True), indent=1, ensure_ascii=False)[:1500])
    sys.exit(0)
