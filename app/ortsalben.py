"""Orts-Alben: Fotos mit GPS in einem Umkreis kommen von selbst in ein Album.

config "place_albums": [{"album": 12, "name": "Ferienhaus", "lat": 54.18, "lon": 7.89, "km": 3}]
Läuft am Ende von indexer.run (also nach jedem Import) und regelmäßig aus importer.auto_loop (z. B. nach „Ort ändern“).
Es wird nur ergänzt. Draußen bleiben: von Hand aus dem Album Genommenes, Privates, Papierkorb, Dokumente,
zugeklappte Reihenbilder, Duplikat-/RAW-Kopien und die Videohälften von Live Photos.
"""
import math

import common


def rules():
    return [r for r in (common.load_config().get("place_albums") or [])
            if all(isinstance(r.get(k), (int, float)) for k in ("album", "lat", "lon", "km"))]


def _km(la1, lo1, la2, lo2):
    a, b, c, d = map(math.radians, (la1, lo1, la2, lo2))
    h = math.sin((c - a) / 2) ** 2 + math.cos(a) * math.cos(c) * math.sin((d - b) / 2) ** 2
    return 12742 * math.asin(min(1, math.sqrt(h)))


def apply(con):
    """Regeln anwenden. Liefert die ids der neu zugeordneten Fotos je Album."""
    out = {}
    for r in rules():
        if not con.execute("SELECT 1 FROM albums WHERE id=?", (r["album"],)).fetchone():
            continue
        dla = r["km"] / 111.0
        dlo = r["km"] / (111.0 * max(0.01, math.cos(math.radians(r["lat"]))))
        new = [i for i, la, lo in con.execute(
            "SELECT id, lat, lon FROM items WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? "
            "AND COALESCE(hidden,0) IN (0,5) AND COALESCE(priv_eff,0)=0 AND dup_of IS NULL AND raw_of IS NULL "
            "AND NOT (kind='video' AND COALESCE(live,0)=1) "
            "AND id NOT IN (SELECT item_id FROM album_items WHERE album_id=?) "
            "AND id NOT IN (SELECT item_id FROM album_removed WHERE album_id=?)",
            (r["lat"] - dla, r["lat"] + dla, r["lon"] - dlo, r["lon"] + dlo, r["album"], r["album"])).fetchall()
            if _km(r["lat"], r["lon"], la, lo) <= r["km"]]
        con.executemany("INSERT OR IGNORE INTO album_items(album_id, item_id) VALUES(?,?)", [(r["album"], i) for i in new])
        con.commit()
        out[r["album"]] = new
    return out
