"""Von Hand ins Album Gelegtes zum Teilen bereitlegen: FotoArchiv → iCloud Drive → iPhone-Kurzbefehl → geteiltes Album.

Apple lässt Programme am Mac nicht in geteilte Alben schreiben; auf dem iPhone kann es der Kurzbefehl „In geteiltem
Album posten“. config "album_post": {"12": "Familie posten"} = Album-ID → Ordner unter iCloud Drive/FotoArchiv.
Nur was über die Oberfläche hinzugefügt wird (server.r_album_add → queue), nie automatische Zuordnungen, nie Privates
oder als heikel Bestätigtes. Der Kurzbefehl löscht die Datei nach dem Posten; verschwundene Datei = gepostet.
"""
import datetime
import os
import sys
import time

import common

EVERY = 60
MAX_WAITING = 100
ROOT = os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs/FotoArchiv")
STATE = {"last": None, "error": None}
SQL = ("CREATE TABLE IF NOT EXISTS album_post(album_id INTEGER, item_id INTEGER, state TEXT, file TEXT, at TEXT, "
       "PRIMARY KEY(album_id, item_id))")


def targets():
    out = {}
    for k, v in (common.load_config().get("album_post") or {}).items():
        v = os.path.basename(str(v))
        if str(k).isdigit() and v not in ("", ".", ".."):
            out[int(k)] = os.path.join(ROOT, v)
    return out


def overview(con, shared):
    """Für die Import-Seite: je Album (geteilt laut Fotos-App oder eingeschaltet) Schalter, Ordner und Zähler."""
    tg = targets()
    ids = [x["id"] for x in shared] + [a for a in tg if a not in {x["id"] for x in shared}]
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name='album_post'").fetchone()
    out = []
    for aid in ids:
        r = con.execute("SELECT name FROM albums WHERE id=?", (aid,)).fetchone()
        if not r:
            continue
        n = dict(con.execute("SELECT state, COUNT(*) FROM album_post WHERE album_id=? GROUP BY state", (aid,)).fetchall()) if has else {}
        out.append({"id": aid, "name": r[0], "on": aid in tg, "ordner": os.path.basename(tg.get(aid, "")),
                    "wartet": n.get("wartet", 0), "bereit": n.get("bereit", 0), "gepostet": n.get("gepostet", 0),
                    "fehler": sum(v for k, v in n.items() if k.startswith("fehler"))})
    return out


def switch(con, aid, on):
    """Bereitlegen für dieses Album ein-/ausschalten. Schon bereitliegende Dateien bleiben liegen."""
    cfg = common.load_config()
    posts = dict(cfg.get("album_post") or {})
    if on:
        r = con.execute("SELECT name FROM albums WHERE id=?", (aid,)).fetchone()
        if not r:
            return False
        name = "".join(c for c in r[0] if c.isalnum() or c in " -_").strip()[:60] or "Album"
        if str(aid) not in posts:
            posts[str(aid)] = name if name not in posts.values() else "%s %d" % (name, aid)
    else:
        posts.pop(str(aid), None)
    cfg["album_post"] = posts
    common.save_config(cfg)
    return True


def available():
    return sys.platform == "darwin" and os.path.isdir(os.path.dirname(ROOT))


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def queue(con, aid, ids):
    """Vor dem Einfügen aufrufen: nur Fotos, die noch nicht im Album sind, werden vorgemerkt."""
    if aid not in targets():
        return
    con.execute(SQL)
    for i in ids:
        if not con.execute("SELECT 1 FROM album_items WHERE album_id=? AND item_id=?", (aid, i)).fetchone():
            con.execute("INSERT INTO album_post VALUES(?,?,'wartet',NULL,?) ON CONFLICT(album_id, item_id) DO UPDATE "
                        "SET state='wartet', at=excluded.at WHERE state NOT IN ('bereit','gepostet')", (aid, i, _now()))


def _in_shared(con, aid, row):
    """Liegt genau dieses Foto laut Fotos-App schon im gleichnamigen geteilten Album?"""
    import macalben

    if not macalben.available():
        return False
    name = common.norm((con.execute("SELECT name FROM albums WHERE id=?", (aid,)).fetchone() or [""])[0])
    by_time = {(row["taken"] or "")[:19]: [(row["id"], row["width"], row["height"], row["kind"], row["name"],
                                           row["duration"], 0, None, 0)]}
    return any(macalben.matches(a, by_time) for a in macalben.shared_assets().get(name, []))


def _write(row, folder):
    import share

    src = common.to_abs(row["path"])
    stem, ext = os.path.splitext(row["name"])
    video = row["kind"] == "video"
    fname = "fa%d_%s%s" % (row["id"], stem, ext if video else ".jpg")
    part = os.path.join(folder, "." + fname + ".part")
    try:
        if video:
            import shutil

            shutil.copyfile(src, part)
        else:
            data = share._as_jpeg(src, row["kind"], None, row["userrot"] or 0)
            with open(part, "wb") as f:
                f.write(data)
        os.replace(part, os.path.join(folder, fname))
    finally:
        if os.path.exists(part):
            os.remove(part)
    return fname


def step():
    tg = targets()
    if not tg or not available():
        return
    con = common.connect()
    try:
        con.execute(SQL)

        def put(aid, iid, state, file=None):
            con.execute("UPDATE album_post SET state=?, file=?, at=? WHERE album_id=? AND item_id=?",
                        (state, file, _now(), aid, iid))
            con.commit()

        for aid, folder in tg.items():
            os.makedirs(folder, exist_ok=True)
            there = set(os.listdir(folder))
            member = {r[0] for r in con.execute("SELECT item_id FROM album_items WHERE album_id=?", (aid,))}
            for iid, f in con.execute("SELECT item_id, file FROM album_post WHERE album_id=? AND state='bereit'", (aid,)).fetchall():
                if f not in there and "." + f + ".icloud" not in there:
                    put(aid, iid, "gepostet", f)
                elif iid not in member:   # wieder aus dem Album genommen, bevor es gepostet wurde
                    if f in there:
                        os.remove(os.path.join(folder, f))
                    put(aid, iid, "zurückgezogen")
            room = MAX_WAITING - con.execute("SELECT COUNT(*) FROM album_post WHERE album_id=? AND state='bereit'", (aid,)).fetchone()[0]
            for (iid,) in con.execute("SELECT item_id FROM album_post WHERE album_id=? AND state='wartet' ORDER BY at LIMIT ?",
                                      (aid, max(0, room))).fetchall():
                cur = con.execute("SELECT id, path, name, kind, taken, width, height, duration, userrot, COALESCE(hidden,0) AS hid, "
                                  "COALESCE(priv_eff,0) AS priv, COALESCE(nude_fix,0) AS heikel FROM items WHERE id=?", (iid,))
                cols, vals = [d[0] for d in cur.description], cur.fetchone()
                row = dict(zip(cols, vals)) if vals else None
                if not row or iid not in member or row["hid"] == 2:
                    put(aid, iid, "zurückgezogen")
                elif row["priv"] or row["heikel"]:
                    put(aid, iid, "nicht geteilt (privat/heikel)")
                elif row["taken"] and _in_shared(con, aid, row):
                    put(aid, iid, "vorhanden")
                else:
                    try:
                        put(aid, iid, "bereit", _write(row, folder))
                    except Exception as ex:
                        put(aid, iid, "fehler: %s" % ex)
        STATE.update(last=_now(), error=None)
    finally:
        con.close()


def loop():
    while True:
        try:
            step()
        except Exception as ex:
            if STATE["error"] != str(ex):
                print(" Album-Post:", ex, flush=True)
            STATE.update(last=_now(), error=str(ex))
        time.sleep(EVERY)
