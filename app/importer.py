"""Import mit Abgleich: iCloud (automatisch), Google Takeout und beliebige Ordner/ZIPs.

Grundsatz: Es wird nur kopiert, was noch nicht auf der Platte liegt. Erkannt wird das über
  1. gleichen Dateinamen + gleiche Größe,
  2. gleiche Aufnahmezeit (auch bei Zeitzonenversatz) + gleiche Bildmaße,
  3. bei heruntergeladenen/entpackten Dateien zusätzlich über den Bildinhalt (Wahrnehmungs-Hash).
Jede Quelle führt eine Liste bereits erledigter Einträge (Tabelle imports), damit Wiederholungen schnell sind.
Neue Dateien landen in Bilder/<Jahr>/ – die Herkunft wird als Stichwort gespeichert.
"""
import datetime
import json
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile

import common
from common import LIB_ROOT, connect, kind_for_ext, to_rel

TARGET_ROOT = "Bilder"
ICLOUD_DIR = os.path.join(common.DATA_DIR, "icloud")
ACCOUNTS_FILE = os.path.join(ICLOUD_DIR, "accounts.json")
RESUME_FILE = os.path.join(common.DATA_DIR, "import_resume.json")
TMP_DIR = os.path.join(common.DATA_DIR, "_import_tmp")
TRASH_DIRS = {"papierkorb", "trash", "bin", "corbeille", "recently deleted", "zuletzt gelöscht"}
YEAR_DIR = re.compile(r"^(photos from|fotos von|fotos aus|photos de)\s+\d{4}$", re.I)
PAIRS = {}  # (Quellordner, Namensstamm) -> Zielpfad des zuerst übernommenen Partners (Live Photos)


# ------------------------------------------------------------- Fortschritt ----

class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.reset("")

    def reset(self, title):
        # "running" bleibt unverändert: start() setzt es vor dem Thread, sonst sähe die Oberfläche
        # kurz "läuft nicht" und hörte auf, den Fortschritt abzufragen
        PAIRS.clear()
        self.stop = False
        self.title = title
        self.phase = ""
        self.done = 0
        self.total = 0
        self.new = 0
        self.existing = 0
        self.errors = 0
        self.bytes = 0
        self.message = ""
        self.log = []
        self.finished = None
        self.started = time.time()
        self.acc = None      # Konto-ID beim iCloud-Abruf
        self.now = None      # laufender Download: {"name", "done", "total"}

    def note(self, msg):
        with self.lock:
            self.log.append(time.strftime("%H:%M:%S ") + msg)
            self.log = self.log[-60:]

    def snapshot(self):
        with self.lock:
            return {k: getattr(self, k) for k in ("running", "title", "phase", "done", "total", "new", "existing",
                                                  "errors", "bytes", "message", "finished", "started", "acc", "now")} | {"log": self.log[-15:]}


JOB = Job()


# ------------------------------------------------------- Abgleich-Index ----

def _ts(s):
    return datetime.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")


def _hamming(a, b):
    return bin((a ^ b) & 0xFFFFFFFFFFFFFFFF).count("1")


DELETED = "(gelöscht)"  # Pfad-Platzhalter: früher endgültig gelöscht, nicht erneut importieren


class LibraryIndex:
    """Was liegt schon auf der Platte? Aus dem Katalog aufgebaut, beim Import laufend ergänzt."""

    def __init__(self, con):
        self.by_name = {}
        self.by_time = {}
        for path, name, kind, size, taken, w, h, ph in con.execute(
                "SELECT path, name, kind, size, taken, width, height, phash FROM items"):
            self.add(path, name, kind, size, taken, w, h, ph)
        # endgültig Gelöschtes nie wieder holen (trash.purge)
        for name, kind, size, taken, w, h, ph in con.execute(
                "SELECT name, kind, size, taken, width, height, phash FROM deleted_files"):
            self.add(DELETED, name, kind, size, taken, w, h, ph)

    def add(self, path, name, kind, size, taken, w, h, ph):
        if name and size:
            self.by_name[(name.lower(), size)] = path
        if taken and len(taken) >= 19:
            self.by_time.setdefault(taken[14:19], []).append((taken, path, kind, w, h, ph))

    def find(self, *a, **kw):
        """Pfad der vorhandenen Datei oder None (DELETED = früher endgültig gelöscht)."""
        p = self._find(*a, **kw)
        if p == DELETED:
            JOB.note("Übersprungen, früher gelöscht: %s" % a[0])
        return p

    def _find(self, name, size, kind, taken=None, w=None, h=None, phash=None, content_required=False):
        p = self.by_name.get(((name or "").lower(), size))
        if p:
            return p
        if not taken or len(taken) < 19:
            return None
        t = _ts(taken)
        image = kind in ("photo", "raw")
        # Minute:Sekunde als Schlüssel – so passen auch Zeitzonenverschiebungen um ganze Stunden
        for ds in (-2, -1, 0, 1, 2):
            key = (t + datetime.timedelta(seconds=ds)).strftime("%M:%S")
            for (lt, path, lkind, lw, lh, lph) in self.by_time.get(key, ()):
                if (lkind in ("photo", "raw")) != image:
                    continue
                diff = abs((_ts(lt) - t).total_seconds())
                hours_off = round(diff / 3600)
                if abs(diff - hours_off * 3600) > 2 or hours_off > 14:
                    continue
                if w and h and lw and lh and sorted((w, h)) != sorted((lw, lh)):
                    # gleiches Seitenverhältnis bei anderer Größe (z. B. verkleinerte Kopie)
                    if abs(max(w, h) / max(1, min(w, h)) - max(lw, lh) / max(1, min(lw, lh))) > 0.02:
                        continue
                if phash is not None and lph is not None:
                    if _hamming(phash, lph) <= 8:
                        return path
                    continue
                if content_required:
                    continue
                if hours_off == 0 or (w and lw):
                    return path
        return None


# ---------------------------------------------------- Dateien untersuchen ----

def file_meta(path, kind):
    """Aufnahmezeit, Maße und Bild-Hash einer lokalen Datei."""
    import media

    if kind == "video":
        im, vm = media.video_frame(path)
        w, h = vm["size"]
        return {"taken": vm.get("dt"), "w": w, "h": h, "phash": media.dhash(im), "lat": vm.get("lat")}
    im, exif, xmp, size, _o = media.open_image(path, kind, max_side=640)
    ex = media.exif_info(exif)
    taken = ex.get("dt")
    if not taken and xmp:
        x = media.parse_xmp(xmp)
        taken = media.parse_dt(x.get("dt_exif") or x.get("dt_photoshop"))
    return {"taken": taken, "w": size[0], "h": size[1], "phash": media.dhash(im), "lat": ex.get("lat")}


def target_root(kind=None):
    """Zielordner für neue Dateien (config „import_targets“: {"photo": "Bilder", "video": "Videos"})."""
    t = common.load_config().get("import_targets") or {}
    root = (t.get("video" if kind == "video" else "photo") or TARGET_ROOT).strip("/\\")
    return root or TARGET_ROOT


def dest_path(taken, name, kind=None):
    folder = os.path.join(LIB_ROOT, target_root(kind), taken[:4] if taken else "Undatiert")
    os.makedirs(folder, exist_ok=True)
    base, ext = os.path.splitext(name)
    # Kein anderer Dateiname mit gleichem Stamm (IMG_1.HEIC/IMG_1.MOV/IMG_1.xmp würden sonst als Paar gelten)
    stems = {os.path.splitext(f)[0].lower() for f in os.listdir(folder)}
    cand, n = base, 1
    while cand.lower() in stems:
        cand = "%s_%d" % (base, n)
        n += 1
    return os.path.join(folder, cand + ext)


def _gps_xmp(v, pos, neg):
    d = abs(v)
    deg = int(d)
    return "%d,%.6f%s" % (deg, (d - deg) * 60, pos if v >= 0 else neg)


def write_sidecar(dest, taken=None, lat=None, lon=None):
    """Datum/Ort, die nur in Googles Begleitdatei standen, als XMP neben das Foto schreiben."""
    attrs = []
    if taken:
        iso = taken.replace(" ", "T")
        attrs += ['exif:DateTimeOriginal="%s"' % iso, 'photoshop:DateCreated="%s"' % iso]
    if lat is not None and lon is not None:
        attrs += ['exif:GPSLatitude="%s"' % _gps_xmp(lat, "N", "S"), 'exif:GPSLongitude="%s"' % _gps_xmp(lon, "E", "W")]
    if not attrs:
        return
    xml = ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
           '<rdf:Description rdf:about="" xmlns:exif="http://ns.adobe.com/exif/1.0/" '
           'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" %s/></rdf:RDF></x:xmpmeta>' % " ".join(attrs))
    with open(os.path.splitext(dest)[0] + ".xmp", "w", encoding="utf-8") as f:
        f.write(xml)


def _check_space(size):
    free = shutil.disk_usage(LIB_ROOT).free
    if free < size + 2 * 1024 ** 3:
        raise OSError("Festplatte fast voll (nur noch %.1f GB frei)" % (free / 1024 ** 3))


# ---------------------------------------------------------------- Ledger ----

class Ledger:
    def __init__(self, con, source):
        self.con = con
        self.source = source
        self.known = {k for (k,) in con.execute("SELECT key FROM imports WHERE source=?", (source,))}

    def has(self, key):
        return key in self.known

    def put(self, key, status, path=None, tag=None, album=None):
        self.known.add(key)
        self.con.execute("INSERT OR REPLACE INTO imports(source, key, status, path, tag, album, at, applied) "
                         "VALUES(?,?,?,?,?,?,?,0)", (self.source, key, status, path, tag, album,
                                                     datetime.datetime.now().isoformat(timespec="seconds")))
        # sofort abschließen: sonst bliebe der Katalog während des nächsten (evtl. minutenlangen)
        # Downloads gesperrt und das Einlesen müsste warten
        self.con.commit()


# -------------------------------------------------------- Ordner und ZIPs ----

class Entry:
    """Eine Mediendatei aus Ordner oder ZIP."""

    def __init__(self, key, name, size, dirname, opener, sidecar=None, container=None):
        self.key, self.name, self.size, self.dirname = key, name, size, dirname
        self.opener = opener            # liefert (lokaler Pfad, temporär?)
        self.sidecar = sidecar          # liefert JSON-Bytes (Google Takeout) oder None
        self.container = container


def _json_index(names):
    """Google-Takeout-Begleitdateien je Ordner: Name -> Liste JSON-Dateinamen."""
    by_dir = {}
    for n in names:
        if n.lower().endswith(".json"):
            d, _, b = n.rpartition("/")
            by_dir.setdefault(d, []).append(b)
    return by_dir


def _find_json(jsons, base):
    """Begleitdatei zu einer Mediendatei finden (Takeout kürzt und nummeriert Namen eigenwillig)."""
    if not jsons:
        return None
    low = {j.lower(): j for j in jsons}
    b = base.lower()
    for cand in (b + ".json", b + ".supplemental-metadata.json"):
        if cand in low:
            return low[cand]
    m = re.match(r"^(.*)\((\d+)\)(\.[^.]+)$", base)
    if m:  # "IMG_1(1).jpg" -> "IMG_1.jpg(1).json" / "IMG_1.jpg.supplemental-metadata(1).json"
        stem = (m.group(1) + m.group(3)).lower()
        for j in low:
            if j.startswith(stem[:40]) and "(%s)" % m.group(2) in j:
                return low[j]
    for j in low:  # gekürzte Namen
        if len(b) > 30 and j.startswith(b[:40]) and j.endswith(".json"):
            return low[j]
    stem = os.path.splitext(b)[0]
    for cand in (stem + ".json",):
        if cand in low:
            return low[cand]
    return None


def iter_folder_source(root):
    """Alle Mediendateien in einem Ordner (inkl. darin liegender ZIPs) oder in einer ZIP-Datei."""
    if os.path.isfile(root) and root.lower().endswith(".zip"):
        yield from _iter_zip(root)
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in TRASH_DIRS
                       and os.path.abspath(os.path.join(dirpath, d)) != os.path.abspath(common.BASE_DIR)]
        jsons = [f for f in filenames if f.lower().endswith(".json")]
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            if fn.lower().endswith(".zip"):
                yield from _iter_zip(full)
                continue
            if fn.startswith("._") or not kind_for_ext(fn.rsplit(".", 1)[-1].lower() if "." in fn else ""):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            j = _find_json(jsons, fn)
            sidecar = (lambda p=os.path.join(dirpath, j): open(p, "rb").read()) if j else None
            yield Entry("f:%s|%d" % (common.norm(os.path.abspath(full)), size), fn, size,
                        os.path.basename(dirpath), lambda p=full: (p, False), sidecar)


def _iter_zip(zpath):
    try:
        z = zipfile.ZipFile(zpath)
    except (zipfile.BadZipFile, OSError):
        JOB.note("Kein gültiges ZIP: " + os.path.basename(zpath))
        JOB.errors += 1
        return
    try:
        names = z.namelist()
        jsons = _json_index(names)
        for info in z.infolist():
            n = info.filename
            if info.is_dir():
                continue
            d, _, base = n.rpartition("/")
            parts = [p.lower() for p in d.split("/")]
            if any(p in TRASH_DIRS for p in parts) or base.startswith("._"):
                continue
            ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
            if not kind_for_ext(ext):
                continue

            def opener(info=info, ext=ext):
                os.makedirs(TMP_DIR, exist_ok=True)
                fd, tmp = tempfile.mkstemp(suffix="." + ext, prefix="fa_imp_", dir=TMP_DIR)
                with os.fdopen(fd, "wb") as out, z.open(info) as src:
                    shutil.copyfileobj(src, out, 1 << 20)
                return tmp, True
            j = _find_json(jsons.get(d), base)
            sidecar = (lambda jn=(d + "/" + j if d else j): z.read(jn)) if j else None
            # Schlüssel ohne ZIP-Namen: mehrteilige Takeouts (…-001.zip, …-002.zip) und spätere Exporte
            # enthalten dieselben Pfade
            yield Entry("z:%s|%d" % (common.norm(n), info.file_size), base, info.file_size,
                        d.rpartition("/")[2], opener, sidecar, container=os.path.basename(zpath))
    finally:
        z.close()  # sonst lässt Windows die ZIP-Datei nicht verschieben


def parse_takeout_json(data):
    try:
        j = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, AttributeError):
        return {}
    out = {}
    ts = (j.get("photoTakenTime") or {}).get("timestamp") or (j.get("creationTime") or {}).get("timestamp")
    if ts:
        try:
            out["taken"] = datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError, OverflowError):
            pass
    for key in ("geoDataExif", "geoData"):
        g = j.get(key) or {}
        if g.get("latitude") or g.get("longitude"):
            out["lat"], out["lon"] = float(g["latitude"]), float(g["longitude"])
            break
    if j.get("description"):
        out["caption"] = j["description"]
    return out


def import_folder(root, label=None, albums=None, dry=False, move=False):
    """Ordner/ZIP importieren. albums=None: bei Google Takeout automatisch Alben aus Ordnernamen.
    move: neue Dateien verschieben statt kopieren (schon Vorhandenes bleibt in der Quelle liegen)."""
    JOB.reset("Import: " + os.path.basename(root.rstrip("\\/")))
    JOB.running = True
    if not dry:
        _set_resume({"type": "folder", "path": root, "label": label, "albums": albums, "move": move})
    con = connect()
    try:
        JOB.phase = "Dateien suchen"
        entries = list(iter_folder_source(root))
        is_takeout = any(e.sidecar for e in entries[:2000]) or "takeout" in root.lower()
        if albums is None:
            albums = is_takeout
        label = label or ("Google Fotos" if is_takeout else os.path.basename(root.rstrip("\\/")) or root)
        source = "folder:" + label
        tag = "Import " + label
        JOB.total = len(entries)
        JOB.note("%d Mediendateien gefunden%s" % (len(entries), " (Google Takeout)" if is_takeout else ""))
        if not entries:
            JOB.message = "Keine Fotos oder Videos gefunden."
            return
        JOB.phase = "Abgleich mit der Bibliothek" + (" (Vorschau)" if dry else "")
        lib = LibraryIndex(con)
        ledger = Ledger(con, source)
        last_commit = time.time()
        for e in entries:
            if JOB.stop:
                break
            JOB.done += 1
            if ledger.has(e.key):
                JOB.existing += 1
                continue
            album = e.dirname if albums and e.dirname and not YEAR_DIR.match(e.dirname) else None
            try:
                _import_entry(e, lib, ledger, tag, album, dry, move)
            except Exception as ex:  # eine kaputte Datei stoppt den Import nicht
                JOB.errors += 1
                JOB.note("Fehler bei %s: %s" % (e.name, ex))
            if time.time() - last_commit > 2:
                con.commit()
                last_commit = time.time()
        con.commit()
        JOB.message = ("Vorschau: %d neu, %d schon vorhanden" if dry else "Fertig: %d neu kopiert, %d schon vorhanden") % (
            JOB.new, JOB.existing)
        JOB.note(JOB.message)
    finally:
        con.close()
        if not dry:
            _set_resume(None)
        _finish(dry)


def _pair_dest(partner, name):
    if not partner:
        return None
    d = os.path.dirname(partner)
    dest = os.path.join(d, os.path.splitext(os.path.basename(partner))[0] + os.path.splitext(name)[1])
    return None if os.path.exists(dest) else dest


def _photo_sibling(path):
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    try:
        return any(os.path.splitext(f)[0].lower() == stem and kind_for_ext(f.rsplit(".", 1)[-1].lower()) in ("photo", "raw")
                   for f in os.listdir(os.path.dirname(path)) if "." in f)
    except OSError:
        return False


def _copy(src, dest, name):
    """Wie shutil.copy2, aber mit Fortschritt (JOB.bytes, Phase) – große Videos brauchen Minuten."""
    phase = JOB.phase
    JOB.phase = "Kopiere %s (%.1f GB)" % (name, os.path.getsize(src) / 1e9) if os.path.getsize(src) > 50e6 else phase
    try:
        with open(src, "rb") as fi, open(dest, "wb") as fo:
            while True:
                b = fi.read(8 << 20)
                if not b:
                    break
                fo.write(b)
                JOB.bytes += len(b)
                if JOB.stop:
                    raise InterruptedError("abgebrochen")
        shutil.copystat(src, dest)
    except BaseException:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise
    finally:
        JOB.phase = phase


def _seen_as(path):
    return ("früher endgültig gelöscht", "") if path == DELETED else ("schon vorhanden", path)


def _import_entry(e, lib, ledger, tag, album, dry, move=False):
    """Eine Datei übernehmen. Liefert (Ergebnis, Pfad in der Bibliothek). move: verschieben statt kopieren."""
    kind = kind_for_ext(e.name.rsplit(".", 1)[-1].lower())
    side = parse_takeout_json(e.sidecar()) if e.sidecar else {}
    # Schnelltest ohne Auspacken: gleicher Name und gleiche Größe
    quick = lib.find(e.name, e.size, kind)
    if quick:
        JOB.existing += 1
        if not dry:
            ledger.put(e.key, "exists", quick, tag, album)
        return _seen_as(quick)
    local, temp = e.opener()
    try:
        try:
            m = file_meta(local, kind)
        except Exception:
            m = {"taken": None, "w": None, "h": None, "phash": None}
        taken = m["taken"] or side.get("taken")
        match = lib.find(e.name, e.size, kind, taken, m["w"], m["h"], m["phash"])
        if match:
            JOB.existing += 1
            if not dry:
                ledger.put(e.key, "exists", match, tag, album)
            return _seen_as(match)
        JOB.new += 1
        if dry:
            return "neu", ""
        _check_space(e.size)
        # Live Photo (Foto + gleichnamiges Video in der Quelle): beide in denselben Ordner mit gleichem Namensstamm,
        # das Video nicht in den Videoordner
        pkey = None if temp else (os.path.dirname(local).lower(), os.path.splitext(e.name)[0].lower())
        dest = _pair_dest(PAIRS.get(pkey), e.name) if pkey else None
        if not dest:
            dest = dest_path(taken, e.name, "photo" if kind == "video" and pkey and _photo_sibling(local) else kind)
        if pkey:
            PAIRS[pkey] = dest
        if temp or move:
            shutil.move(local, dest)
            local = None
        else:
            _copy(local, dest, e.name)
        if taken and not m["taken"]:
            ts = time.mktime(_ts(taken).timetuple())
            os.utime(dest, (ts, ts))
        need_date = side.get("taken") if not m["taken"] else None
        need_gps = side.get("lat") is not None and not m.get("lat")
        if need_date or need_gps:
            write_sidecar(dest, need_date, side.get("lat") if need_gps else None, side.get("lon") if need_gps else None)
        rel = to_rel(dest)
        lib.add(rel, os.path.basename(dest), kind, e.size, taken, m["w"], m["h"], m["phash"])
        ledger.put(e.key, "imported", rel, tag, album)
        if temp or move:
            JOB.bytes += e.size  # beim Kopieren zählt _copy laufend mit
        if JOB.new <= 30 or JOB.new % 50 == 0:
            JOB.note("Neu: %s → %s" % (e.name, rel.rsplit("/", 1)[0]))
        return "neu", rel
    finally:
        if temp and local and os.path.exists(local):
            os.remove(local)


def _finish(dry):
    JOB.running = False
    JOB.finished = time.time()
    JOB.phase = ""
    if not dry and (JOB.new or JOB.existing):
        import indexer

        # neue Dateien einlesen; läuft der Index gerade, wird danach nochmal gelaufen
        if not indexer.start_background():
            indexer.PROGRESS.rerun = True


def apply_ledger(con):
    """Nach dem Einlesen: Herkunft als Stichwort und Takeout-Alben an die Fotos hängen."""
    rows = con.execute("SELECT source, key, path, tag, album, status FROM imports "
                       "WHERE applied=0 AND path IS NOT NULL").fetchall()
    if not rows:
        return
    ids = {p: i for i, p in con.execute("SELECT id, path FROM items")}
    albums = {}
    for aid, name in con.execute("SELECT id, name FROM albums WHERE parent IS NULL"):
        albums.setdefault(name, aid)
    done, changed = [], set()
    for source, key, path, tag, album, status in rows:
        iid = ids.get(path)
        if iid is None:
            if path == DELETED:
                done.append((source, key))
            continue
        # Herkunft nur bei wirklich neu kopierten Fotos vermerken
        if tag and status == "imported":
            cur = (con.execute("SELECT usertags FROM items WHERE id=?", (iid,)).fetchone() or [None])[0]
            tags = [t for t in (cur or "").split(", ") if t]
            if tag.lower() not in {t.lower() for t in tags}:
                tags.append(tag)
                con.execute("UPDATE items SET usertags=? WHERE id=?", (", ".join(tags), iid))
        if album:
            aid = albums.get(album)
            if aid is None:
                aid = albums[album] = con.execute("INSERT INTO albums(name, source) VALUES(?, 'import')",
                                                  (album,)).lastrowid
            con.execute("INSERT OR IGNORE INTO album_items(album_id, item_id) VALUES(?,?)", (aid, iid))
        changed.add(iid)
        done.append((source, key))
    con.executemany("UPDATE imports SET applied=1 WHERE source=? AND key=?", done)
    con.commit()
    return sorted(changed)


# ------------------------------------------------------------------ iCloud ----

_sessions = {}   # Konto-ID -> angemeldeter PyiCloudService (nur im Speicher)
_pending = {}    # Konto-ID -> Dienst, der noch auf den 2FA-Code wartet


def _accounts():
    try:
        with open(ACCOUNTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save_accounts(accs):
    os.makedirs(ICLOUD_DIR, exist_ok=True)
    with open(ACCOUNTS_FILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(accs, f, ensure_ascii=False, indent=2)
    os.replace(ACCOUNTS_FILE + ".tmp", ACCOUNTS_FILE)


def _account_id(apple_id):
    return re.sub(r"[^a-z0-9]+", "_", apple_id.lower()).strip("_")


def _cookie_dir(acc_id):
    d = os.path.join(ICLOUD_DIR, acc_id)
    os.makedirs(d, exist_ok=True)
    return d


def accounts():
    out = []
    for a in _accounts():
        a = dict(a)
        a["connected"] = a["id"] in _sessions
        a["next"] = next_run(a)
        out.append(a)
    return out


def _service(acc_id, apple_id, password=None):
    from pyicloud_ipd.base import PyiCloudService

    return PyiCloudService("com", apple_id, lambda: password, cookie_directory=_cookie_dir(acc_id))


def icloud_log(apple_id, text):
    """Anmeldeverlauf in data/icloud/anmeldung.log (ohne Passwort/Code)."""
    try:
        with open(os.path.join(ICLOUD_DIR, "anmeldung.log"), "a", encoding="utf-8") as f:
            f.write("%s  %s  %s\n" % (datetime.datetime.now().isoformat(sep=" ", timespec="seconds"), apple_id, text))
    except OSError:
        pass


def _login_reason(ex):
    """Apples Antwort aus der Ausnahmekette holen und verständlich machen."""
    parts, code = [], None
    e = ex
    while e is not None:
        code = code or getattr(e, "code", None)
        txt = getattr(e, "reason", None) or (e.args[0] if e.args and isinstance(e.args[0], str) else str(e))
        try:  # Apple: {"serviceErrors": [{"code": "-20101", "message": "..."}]}
            txt = "; ".join("%s %s" % (x.get("code"), x.get("message")) for x in json.loads(txt)["serviceErrors"])
        except Exception:
            txt = " ".join(str(txt).split())[:200]
        if txt not in parts:
            parts.append(txt)
        e = e.__cause__ or e.__context__
    raw = " | ".join(parts) + (" (HTTP %s)" % code if code else "")
    name = type(ex).__name__
    if name == "PyiCloudServiceUnavailableException" or code == "503":
        hint = "Apple lehnt Anmeldungen gerade ab (zu viele Versuche?). Bitte 30–60 Minuten warten und dann einmal neu versuchen."
    elif "srp" in raw.lower() and "initiate" in raw.lower():
        hint = "Apple kennt diese Apple-ID so nicht oder lehnt die Anmeldung ab. Apple-ID genau prüfen (E-Mail-Adresse)."
    elif "Invalid email/password" in raw:
        hint = "Apple meldet: Apple-ID oder Passwort falsch. Bei vielen Fehlversuchen sperrt Apple kurz – dann auf appleid.apple.com/iforgot prüfen."
    elif "authentication token" in raw:
        hint = ("Passwort stimmt, aber iCloud gibt die Daten nicht frei. Meist ist „Erweiterter Datenschutz“ an oder "
                "„Auf iCloud-Daten im Web zugreifen“ aus (iPhone: Einstellungen › Name › iCloud).")
    else:
        hint = "Anmeldung fehlgeschlagen."
    return hint, raw


def login(apple_id, password, label):
    """Anmelden. Antwort: 'ok' oder 'code' (2FA-Code nötig). Das Passwort wird nicht gespeichert."""
    acc_id = _account_id(apple_id)
    try:
        api = _service(acc_id, apple_id, password)
    except Exception as ex:
        hint, raw = _login_reason(ex)
        icloud_log(apple_id, "FEHLER %s  [%s]" % (hint, raw))
        return {"status": "error", "error": hint + " (Apple: %s)" % raw[:200]}
    icloud_log(apple_id, "Passwort ok, " + ("Code nötig" if api.requires_2fa else "angemeldet"))
    accs = [a for a in _accounts() if a["id"] != acc_id]
    old = next((a for a in _accounts() if a["id"] == acc_id), {})
    accs.append({"id": acc_id, "apple_id": apple_id, "label": label or old.get("label") or apple_id,
                 "last_run": old.get("last_run"), "since": old.get("since")})
    _save_accounts(accs)
    if api.requires_2fa:
        _pending[acc_id] = {"api": api, "sms": None}
        return {"status": "code", "id": acc_id, "phones": _phones(api), "pushed": _push(api)}
    if getattr(api, "requires_2sa", False):
        return {"status": "error", "error": "Dieses Konto nutzt noch die alte „Bestätigung in zwei Schritten“. "
                                            "Bitte in den Apple-ID-Einstellungen auf Zwei-Faktor-Authentifizierung umstellen."}
    _sessions[acc_id] = api
    return {"status": "ok", "id": acc_id}


def _push(api):
    # Apple verschickt den Code an die Geräte erst nach ausdrücklicher Anforderung
    try:
        return bool(api.trigger_push_notification())
    except Exception:
        return False


def _phones(api):
    try:
        return [{"id": d.id, "number": d.obfuscated_number} for d in api.get_trusted_phone_numbers()]
    except Exception:
        return []


def resend_code(acc_id, phone_id=None):
    """Code nochmal an die Geräte schicken oder per SMS an eine hinterlegte Nummer."""
    p = _pending.get(acc_id)
    if p is None:
        return {"status": "error", "error": "Bitte zuerst neu anmelden."}
    if phone_id is None:
        p["sms"] = None
        return {"status": "code", "id": acc_id, "pushed": _push(p["api"])}
    if not p["api"].send_2fa_code_sms(int(phone_id)):
        return {"status": "error", "error": "SMS konnte nicht angefordert werden."}
    p["sms"] = int(phone_id)
    return {"status": "code", "id": acc_id, "sms": True}


def submit_code(acc_id, code):
    p = _pending.get(acc_id)
    if p is None:
        return {"status": "error", "error": "Bitte zuerst neu anmelden."}
    api, code = p["api"], re.sub(r"\D", "", code or "")
    if len(code) != 6:
        return {"status": "error", "error": "Der Code hat 6 Ziffern."}
    ok = api.validate_2fa_code_sms(p["sms"], code) if p["sms"] is not None else api.validate_2fa_code(code)
    icloud_log(getattr(api, "apple_id", acc_id), "Code " + ("ok" if ok else "falsch/abgelaufen"))
    if not ok:
        return {"status": "error", "error": "Code falsch oder abgelaufen – bitte nochmal oder neuen Code anfordern."}
    _pending.pop(acc_id, None)
    _sessions[acc_id] = api
    return {"status": "ok", "id": acc_id}


def _connect(acc):
    """Gespeicherte Sitzung nutzen (hält meist 1–2 Monate). None = Anmeldung abgelaufen; kein Netz/Apple gestört = Ausnahme."""
    api = _sessions.get(acc["id"])
    if api is not None:
        try:  # läuft FotoArchiv wochenlang, kann die Sitzung inzwischen abgelaufen sein (ohne Passwort: nur Prüfung)
            api.data = {}
            api.password_provider = lambda: None
            api.authenticate()
        except Exception:
            _sessions.pop(acc["id"], None)
            raise
        if api.data and not api.requires_2fa:
            return api
        _sessions.pop(acc["id"], None)
        return None
    api = _service(acc["id"], acc["apple_id"], None)
    if not api.data or api.requires_2fa:
        return None
    _sessions[acc["id"]] = api
    return api


def remove_account(acc_id):
    _sessions.pop(acc_id, None)
    _pending.pop(acc_id, None)
    _save_accounts([a for a in _accounts() if a["id"] != acc_id])
    shutil.rmtree(os.path.join(ICLOUD_DIR, acc_id), ignore_errors=True)


def next_run(a):
    """Wann der automatische Abruf dieses Kontos wieder dran ist (None = aus oder noch nie abgerufen)."""
    last, hours = max(a.get("last_try") or "", a.get("last_run") or ""), auto_hours()
    if not last or not hours:
        return None
    try:
        t = datetime.datetime.fromisoformat(last) + datetime.timedelta(hours=hours)
    except ValueError:
        return None
    return max(t, datetime.datetime.now()).isoformat(timespec="seconds")


def _mark_try(acc_id, started, error, since, ok, full=False):
    """Letzten Versuch am Konto vermerken (die Import-Seite zeigt ihn sofort an)."""
    accs = _accounts()
    for a in accs:
        if a["id"] == acc_id:
            a["last_try"] = started
            a["last_error"] = error
            if ok:
                a["last_run"] = started
                a["last_new"], a["last_checked"], a["last_errors"] = JOB.new, JOB.done, JOB.errors
                if full:
                    a["last_full"] = started
                if since:
                    a["since"] = since
    _save_accounts(accs)


DELTA_MARGIN_DAYS = 30   # Delta: Aufnahmen bis so lange vor dem letzten Abruf immer ansehen
DELTA_STOP = 200         # … danach aufhören, wenn so viele bekannte ältere Aufnahmen am Stück kamen
FULL_EVERY_DAYS = 30     # voller Abgleich spätestens alle 30 Tage (findet auch spät hinzugefügte alte Fotos)


def run_icloud(acc_id, since=None, full=False):
    """Neue Fotos aus iCloud holen (eigene und geteilte Bibliothek).
    Apple liefert neueste Aufnahmen zuerst. Delta (Standard nach dem ersten Lauf): hört auf, sobald DELTA_STOP bereits
    bekannte Aufnahmen am Stück älter als (letzter Abruf − DELTA_MARGIN_DAYS) sind. full=True oder >30 Tage seit dem
    letzten vollen Abgleich: alles durchsehen."""
    from pyicloud_ipd.item_type import AssetItemType
    from pyicloud_ipd.version_size import AssetVersionSize

    acc = next((a for a in _accounts() if a["id"] == acc_id), None)
    if not acc:
        return
    JOB.reset("iCloud: " + acc["label"])
    JOB.running = True
    JOB.acc = acc_id
    now = datetime.datetime.now()
    last_full = acc.get("last_full") or (None if not acc.get("last_run") else acc.get("last_run"))
    if not full and (not last_full or since or
                     now - datetime.datetime.fromisoformat(last_full) > datetime.timedelta(days=FULL_EVERY_DAYS)):
        full = True
    cutoff = None
    if not full:
        cutoff = datetime.datetime.fromisoformat(acc["last_run"]) - datetime.timedelta(days=DELTA_MARGIN_DAYS)
    JOB.title = "iCloud: %s%s" % (acc["label"], " – voller Abgleich" if full else "")
    _set_resume({"type": "icloud", "id": acc_id, "since": since, "full": full})
    con = connect()
    started = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        JOB.phase = "Verbinden"
        api = _connect(acc)
        if api is None:
            JOB.message = "Anmeldung abgelaufen – bitte bei „%s“ neu anmelden." % acc["label"]
            JOB.errors += 1
            _mark_try(acc_id, started, LOGIN_EXPIRED, None, ok=False)
            icloud_log(acc["apple_id"], LOGIN_EXPIRED)
            return
        # Apple meldet zeitweise „has not finished indexing yet“, obwohl es kurz danach geht – ein paar Mal nachfassen
        for attempt in range(6):
            try:
                photos = api.photos
                break
            except Exception as ex:
                if "finished indexing" not in str(ex) or attempt == 5 or JOB.stop:
                    raise
                JOB.phase = "Apple bereitet die Mediathek vor – neuer Versuch in 20 s (%d/5)" % (attempt + 1)
                time.sleep(20)
        libs = photos.private_libraries or {"PrimarySync": photos}
        source = "icloud:" + acc_id
        tag = "iCloud " + acc["label"]
        ledger = Ledger(con, source)
        lib = LibraryIndex(con)
        since_dt = _ts(since + " 00:00:00") if since else None
        for zone, plib in libs.items():
            if JOB.stop:
                break
            shared = zone.startswith("SharedSync")
            album = plib.all
            JOB.phase = ("Abgleich " if full else "Neues suchen: ") + ("geteilte Bibliothek" if shared else "eigene Bibliothek") \
                + (" – geladen wird nur Neues" if full else "")
            try:
                n = len(album)
            except Exception:
                n = 0
            if full:   # sonst wird nur das Neueste angesehen – „616 von 69.399“ sähe nach Abbruch aus
                JOB.total += n
            JOB.note("%s: %s Einträge" % ("Geteilte Bibliothek" if shared else "Eigene Bibliothek", n or "?"))
            last_commit = time.time()
            old_run = 0
            for asset in album:
                if JOB.stop:
                    break
                JOB.done += 1
                key = asset.id
                if ledger.has(key):
                    JOB.existing += 1
                    if cutoff:
                        try:
                            old = asset.created.replace(tzinfo=None) < cutoff
                        except Exception:
                            old = False
                        old_run = old_run + 1 if old else 0
                        if old_run >= DELTA_STOP:
                            JOB.note("Ab hier nur noch Bekanntes (Aufnahmen vor %s) – Rest übersprungen" % cutoff.strftime("%d.%m.%Y"))
                            break
                    continue
                old_run = 0
                try:
                    _icloud_asset(api, asset, ledger, lib, tag + (" (geteilt)" if shared else ""), since_dt,
                                  AssetItemType, AssetVersionSize)
                except Exception as ex:
                    JOB.errors += 1
                    JOB.note("Fehler bei %s: %s" % (getattr(asset, "id", "?"), ex))
                if time.time() - last_commit > 2:
                    con.commit()
                    last_commit = time.time()
            con.commit()
        _mark_try(acc_id, started, None, since, ok=not JOB.stop, full=full)
        JOB.message = ("Abgebrochen: " if JOB.stop else "Fertig: ") + "%d neu geholt, %d schon vorhanden" % (JOB.new, JOB.existing)
        if JOB.errors:
            JOB.message += ", %d Fehler" % JOB.errors
        JOB.note(JOB.message)
    except Exception as ex:
        msg = str(ex)
        if "finished indexing" in msg:
            msg = ("Apple stellt die Foto-Mediathek für den Zugriff übers Netz gerade erst bereit („indexing“). Das passiert "
                   "z. B. nach dem Einschalten von „Auf iCloud-Daten im Web zugreifen“ oder von iCloud für Windows und dauert "
                   "einige Stunden, selten 1–2 Tage. Es hilft, icloud.com/photos einmal im Browser zu öffnen. "
                   "Danach einfach wieder „Neue holen“ – nichts geht verloren.")
        JOB.message = "Fehler: %s" % msg
        JOB.errors += 1
        _mark_try(acc_id, started, msg, None, ok=False)
    finally:
        con.close()
        _set_resume(None)
        _finish(False)


def _icloud_asset(api, asset, ledger, lib, tag, since_dt, AssetItemType, AssetVersionSize):
    created = asset.created.replace(tzinfo=None)
    if since_dt and created < since_dt:
        JOB.existing += 1   # älter als gewünscht: zählt als "nicht nötig", wird aber nicht vermerkt
        return
    versions = asset.versions
    ver = versions.get(AssetVersionSize.ORIGINAL)
    if ver is None:
        return
    name = asset.filename
    kind = "video" if asset.item_type == AssetItemType.MOVIE else kind_for_ext(name.rsplit(".", 1)[-1].lower()) or "photo"
    taken = created.strftime("%Y-%m-%d %H:%M:%S")
    try:
        w, h = asset.dimensions
    except (KeyError, TypeError):
        w = h = None
    # Abgleich nur mit Metadaten – spart das Herunterladen von allem, was schon da ist
    match = lib.find(name, ver.size, kind, taken, w, h)
    if match:
        JOB.existing += 1
        ledger.put(asset.id, "exists", match, tag)
        return
    _check_space(ver.size)
    ext = os.path.splitext(name)[1] or "." + asset.item_type_extension.lower()
    os.makedirs(TMP_DIR, exist_ok=True)
    JOB.now = {"name": name, "done": 0, "total": ver.size or 0}
    fd, tmp = tempfile.mkstemp(suffix=ext, prefix="fa_icloud_", dir=TMP_DIR)
    try:
        with os.fdopen(fd, "wb") as out:
            resp = asset.download(api.photos.session, ver.url)
            for chunk in resp.iter_content(1 << 20):
                if JOB.stop:
                    raise InterruptedError("abgebrochen")
                out.write(chunk)
                JOB.now["done"] += len(chunk)
        try:
            m = file_meta(tmp, kind)
        except Exception:
            m = {"taken": None, "w": w, "h": h, "phash": None}
        file_taken = m["taken"] or taken
        match = lib.find(name, ver.size, kind, file_taken, m["w"], m["h"], m["phash"], content_required=True)
        if match:
            JOB.existing += 1
            ledger.put(asset.id, "exists", match, tag)
            return
        dest = dest_path(file_taken, name)  # ohne Art: Live-Photo-Videos bleiben neben ihrem Foto
        shutil.move(tmp, dest)
        ts = time.mktime(_ts(file_taken).timetuple())
        os.utime(dest, (ts, ts))
        rel = to_rel(dest)
        lib.add(rel, os.path.basename(dest), kind, ver.size, file_taken, m["w"], m["h"], m["phash"])
        ledger.put(asset.id, "imported", rel, tag)
        JOB.new += 1
        JOB.bytes += ver.size
        if JOB.new <= 30 or JOB.new % 50 == 0:
            JOB.note("Neu: %s → %s" % (name, rel.rsplit("/", 1)[0]))
    finally:
        JOB.now = None
        if os.path.exists(tmp):
            os.remove(tmp)


# --------------------------------------------- iCloud automatisch abrufen ----

LOGIN_EXPIRED = "Anmeldung abgelaufen – bitte neu anmelden"
AUTO_HOURS = 6       # Abstand je Konto (config "icloud_auto_hours", 0 = aus)
AUTO_CHECK = 600     # so oft wird nachgesehen, ob ein Konto dran ist


def auto_hours():
    try:
        return max(0.0, float(common.load_config().get("icloud_auto_hours", AUTO_HOURS)))
    except (TypeError, ValueError):
        return float(AUTO_HOURS)


def auto_due(now=None):
    """Konto-ID, das am längsten nicht abgerufen wurde und wieder dran ist (sonst None)."""
    hours = auto_hours()
    if not hours:
        return None
    now = now or datetime.datetime.now()
    due = []
    for a in _accounts():
        if a["id"] in _pending:   # wartet gerade auf den Bestätigungscode
            continue
        last = max(a.get("last_try") or "", a.get("last_run") or "")
        try:
            if last and now - datetime.datetime.fromisoformat(last) < datetime.timedelta(hours=hours):
                continue
        except ValueError:
            pass
        due.append((last, a["id"]))
    return min(due)[1] if due else None


def auto_check():
    import indexer

    if JOB.running or indexer.PROGRESS.running:
        return None
    acc_id = auto_due()
    return acc_id if acc_id and start(run_icloud, acc_id) else None


def auto_loop():
    time.sleep(90)
    while True:
        try:
            started = auto_check()
            if not started and not JOB.running and common.load_config().get("place_albums"):
                import ortsalben

                con = connect()
                try:
                    ortsalben.apply(con)
                finally:
                    con.close()
        except Exception as ex:
            started = None
            print(" iCloud-Abruf:", ex)
        time.sleep(60 if started else AUTO_CHECK)   # gleich nach dem nächsten Konto sehen


# ------------------------------------------------------------- Starten ----

def _set_resume(info):
    """Merken, welcher Import läuft. Wird FotoArchiv mittendrin beendet (Fenster zu, Neustart, Platte
    an anderen Computer), bleibt die Datei stehen und der Import wird beim nächsten Start fortgesetzt."""
    try:
        if info is None:
            if os.path.exists(RESUME_FILE):
                os.remove(RESUME_FILE)
        else:
            with open(RESUME_FILE, "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False)
    except OSError:
        pass


def resume_pending():
    """Beim Start: Reste abgebrochener Downloads löschen und einen unterbrochenen Import fortsetzen."""
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    try:
        with open(RESUME_FILE, encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        return None
    if info.get("type") == "icloud" and any(a["id"] == info.get("id") for a in _accounts()):
        start(run_icloud, info["id"], info.get("since"), bool(info.get("full")))
        return "iCloud"
    if info.get("type") == "folder" and os.path.exists(info.get("path") or ""):
        start(import_folder, info["path"], info.get("label"), info.get("albums"), False, bool(info.get("move")))
        return info["path"]
    _set_resume(None)
    return None


def start(fn, *args, **kw):
    if JOB.running:
        return False
    JOB.running = True
    threading.Thread(target=fn, args=args, kwargs=kw, daemon=True).start()
    return True
