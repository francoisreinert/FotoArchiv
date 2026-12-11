"""Mac: geteilte iCloud-Alben aus der Fotos-App nachziehen (nur lesend).

Die Fotos-App führt in Photos.sqlite, was in den geteilten Alben liegt (die Bilder selbst meist nur in iCloud).
Für jedes geteilte Album, zu dem es hier ein gleichnamiges Album gibt, werden passende Fotos des Archivs zugeordnet:
gleiche Aufnahmesekunde + Seitenverhältnis (Video: Länge) + gleicher Dateiname. Es wird nur ergänzt, nie entfernt;
Nur wenn eingeschaltet (config "mac_shared_albums"; macOS fragt dabei evtl. nach Zugriff auf Fotos).
Von Hand aus dem Album Genommenes, Privates und Papierkorb bleiben draußen. Was im Archiv fehlt, wird nur gezählt.
"""
import datetime
import os
import re
import sqlite3
import sys
import time

import common

EVERY = 3600
PHOTOS_DB = os.path.expanduser("~/Pictures/Photos Library.photoslibrary/database/Photos.sqlite")
STATE = {"last": None, "error": None, "albums": []}
EPOCH = 978307200   # Apple-Zeit beginnt 2001
OPAQUE = re.compile(r"^[0-9a-f]{40,44}$")   # Kopien aus iCloud für Windows


def available():
    return sys.platform == "darwin" and os.path.exists(PHOTOS_DB)


def enabled():
    return bool(common.load_config().get("mac_shared_albums"))


def shared_assets():
    """{Albumname: [(video, utc, breite, höhe, name, dauer)]}; gleichnamige geteilte Alben werden ausgelassen."""
    con = sqlite3.connect("file:%s?mode=ro" % PHOTOS_DB.replace("?", "%3f").replace("#", "%23"), uri=True, timeout=20)
    try:
        out = {}
        shares = con.execute("SELECT Z_PK, ZTITLE FROM ZSHARE WHERE COALESCE(ZTRASHEDSTATE,0)=0 AND ZTITLE<>''").fetchall()
        titles = [common.norm(t) for _, t in shares]
        for pk, title in shares:
            if titles.count(common.norm(title)) == 1:
                out[common.norm(title)] = con.execute(
                    "SELECT a.ZKIND=1, a.ZDATECREATED+?, a.ZWIDTH, a.ZHEIGHT, x.ZORIGINALFILENAME, a.ZDURATION FROM ZASSET a "
                    "LEFT JOIN ZADDITIONALASSETATTRIBUTES x ON x.ZASSET=a.Z_PK WHERE a.ZCOLLECTIONSHARE=? "
                    "AND COALESCE(a.ZTRASHEDSTATE,0)=0 AND a.ZDATECREATED IS NOT NULL", (EPOCH, pk)).fetchall()
        return out
    finally:
        con.close()


def _stem(name):
    return os.path.splitext(common.norm(name or "").lower())[0]


def matches(asset, by_time):
    """Einträge des Archivs, die sicher dasselbe Bild sind."""
    video, utc, w, h, name, dur = asset
    base, stem = datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(utc)), _stem(name)
    if not w or not h or not stem:
        return []
    pat = re.compile(re.escape(stem) + r"([-_ (].*|\d)?$")
    local = datetime.datetime.fromtimestamp(utc).astimezone().utcoffset().total_seconds()
    named, opaque = [], []
    for off in {local, 0, 3600, 7200}:
        for s in (0, -1, 1):
            key = (base + datetime.timedelta(seconds=off + s)).strftime("%Y-%m-%d %H:%M:%S")
            for it in by_time.get(key, ()):
                iid, iw, ih, kind, iname, idur, hidden, dup, priv = it
                if (kind == "video") != bool(video) or hidden == 2 or priv:
                    continue
                if video:
                    if abs((idur or 0) - (dur or 0)) >= 1:
                        continue
                elif not iw or not ih or min(abs(iw / ih - w / h), abs(ih / iw - w / h)) >= .04:
                    continue
                st = _stem(iname)
                if pat.match(st):
                    named.append(it)
                elif s == 0 and OPAQUE.match(st):
                    opaque.append(it)
    return named or opaque


def sync():
    """Einmal abgleichen. Liefert Anzahl neu zugeordneter Fotos."""
    shared = shared_assets()
    con = common.connect()
    try:
        albums = {}
        for aid, name in con.execute("SELECT id, name FROM albums WHERE COALESCE(kind,'')<>'doc'"):
            albums.setdefault(common.norm(name), []).append(aid)
        todo = {t: (albums[t][0], a) for t, a in shared.items() if len(albums.get(t, [])) == 1 and a}
        if not todo:
            STATE.update(albums=[], error=None, last=datetime.datetime.now().isoformat(timespec="seconds"))
            return 0
        utc = [a[1] for _, l in todo.values() for a in l]
        day = lambda t, d: (datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=t, days=d)).strftime("%Y-%m-%d")
        by_time, main = {}, {}
        for r in con.execute("SELECT id, width, height, kind, name, duration, COALESCE(hidden,0), dup_of, "
                             "COALESCE(priv_eff,0), taken FROM items WHERE taken BETWEEN ? AND ?",
                             (day(min(utc), -1), day(max(utc), 2))):
            by_time.setdefault((r[9] or "")[:19], []).append(r[:9])
            main[r[0]] = (r[7], r[6], r[8])
        report, total = [], 0
        for title, (aid, assets) in todo.items():
            have = {r[0] for r in con.execute("SELECT item_id FROM album_items WHERE album_id=?", (aid,))}
            gone = {r[0] for r in con.execute("SELECT item_id FROM album_removed WHERE album_id=?", (aid,))}
            new, missing = set(), 0
            for a in assets:
                hit = matches(a, by_time)
                ids = {m[0] for m in hit} | {m[7] for m in hit if m[7]}
                if not ids:
                    missing += 1
                elif not ids & (have | new):
                    # Hauptfoto statt Duplikat-Kopie; Hauptfoto darf weder privat noch gelöscht sein
                    cand = [i for i in sorted({m[7] or m[0] for m in hit})
                            if i not in gone and (i not in main or (main[i][1] != 2 and not main[i][2]))]
                    if cand:
                        new.add(cand[0])
            con.executemany("INSERT OR IGNORE INTO album_items(album_id, item_id) VALUES(?,?)", [(aid, i) for i in new])
            con.commit()
            total += len(new)
            report.append({"name": title, "id": aid, "soll": len(assets), "neu": len(new), "fehlt": missing})
        STATE.update(albums=report, error=None, last=datetime.datetime.now().isoformat(timespec="seconds"))
        return total
    finally:
        con.close()


def loop():
    import importer
    import indexer

    time.sleep(150)
    while True:
        if enabled() and available() and not importer.JOB.running and not indexer.PROGRESS.running:
            try:
                n = sync()
                if n:
                    print(" Geteilte Alben: %d Fotos zugeordnet" % n)
            except Exception as ex:
                STATE["error"] = str(ex)
                print(" Geteilte Alben:", ex)
        time.sleep(EVERY)
