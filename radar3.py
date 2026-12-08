import csv, json, math, re, sys, time, urllib.request, urllib.parse
from collections import Counter
EP = ["https://overpass.private.coffee/api/interpreter", "https://overpass-api.de/api/interpreter",
      "https://maps.mail.ru/osm/tools/overpass/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]
RADIUS, MAXD, AMBIG, CHUNK = 60, 35, 25, 5
BATCH = "osm_" + time.strftime("%Y%m%d") + "_v3"

def seg(plat, plng, a, b):
    k = 111320.0; cx = math.cos(math.radians(plat))
    px, py = plng*k*cx, plat*k
    ax, ay, bx, by = a[1]*k*cx, a[0]*k, b[1]*k*cx, b[0]*k
    dx, dy = bx-ax, by-ay
    if dx == 0 and dy == 0: return math.hypot(px-ax, py-ay)
    t = max(0, min(1, ((px-ax)*dx+(py-ay)*dy)/(dx*dx+dy*dy)))
    return math.hypot(px-(ax+t*dx), py-(ay+t*dy))

def wdist(plat, plng, g):
    p = [(x["lat"], x["lon"]) for x in g]
    if len(p) == 1: return seg(plat, plng, p[0], p[0])
    return min(seg(plat, plng, p[i], p[i+1]) for i in range(len(p)-1))

def ps(v):
    v = (v or "").strip()
    if re.fullmatch(r"\d{2,3}", v):
        n = int(v)
        return n if 20 <= n <= 120 else None
    return None

def wspeed(t):
    vals = set()
    for k in ("maxspeed", "maxspeed:forward", "maxspeed:backward"):
        if k in t:
            s = ps(t[k])
            if s is None: return None
            vals.add(s)
    return vals.pop() if len(vals) == 1 else None

def refs(text):
    u = (text or "").upper()
    r = set(re.findall(r"\b[AMDP]-?\d{1,3}\b", u)) | set(re.findall(r"\d{2}V\d{3}", u.replace(" ", "")))
    return {x.replace("-", "") for x in r}

def nr(x): return re.sub(r"[^A-Z0-9]", "", (x or "").upper())

import random

def batch(rows):
    parts = "".join(f'way(around:{RADIUS},{float(r["lat"])},{float(r["lng"])})["highway"];' for r in rows)
    data = urllib.parse.urlencode({"data": f"[out:json][timeout:25];({parts});out tags geom;"}).encode()
    eps = EP[:]
    random.shuffle(eps)
    last = None
    for rnd in range(2):
        for ep in eps:
            try:
                rq = urllib.request.Request(ep, data=data, headers={
                    "User-Agent": "radarx-osm-speeds/1.0 (github.com/anvarboi/silk-road-skywatch)",
                    "Accept": "application/json"})
                with urllib.request.urlopen(rq, timeout=45) as r:
                    j = json.loads(r.read().decode("utf-8", "replace"))
                if "elements" not in j or "runtime error" in str(j.get("remark", "")).lower():
                    raise RuntimeError(str(j.get("remark", "bo'sh javob"))[:60])
                return j["elements"]
            except Exception as e:
                last = e
                print(f"   xato ({ep.split('/')[2]}): {str(e)[:60]}", flush=True)
                time.sleep(2)
        time.sleep(20 * (rnd + 1))
    raise RuntimeError(f"Overpass xato: {last}")

def decide(row, els):
    lat, lng = float(row["lat"]), float(row["lng"])
    c = []
    for e in els:
        if "geometry" not in e: continue
        d = wdist(lat, lng, e["geometry"])
        if d <= RADIUS:
            c.append({"id": e["id"], "d": d, "t": e.get("tags", {}), "s": wspeed(e.get("tags", {}))})
    c.sort(key=lambda x: x["d"])
    if not c: return "SKIP", None, None, "yaqin yol topilmadi"
    near = [x for x in c if x["d"] <= MAXD]
    if not near: return "SKIP", None, None, "eng yaqin yol 35 m dan uzoq"
    want = {nr(x) for x in refs(row.get("road"))}
    best = near[0]
    if want:
        m = [x for x in near if any(nr(p) in want for p in re.split(r"[;,]", x["t"].get("ref", "")))]
        if not m: return "SKIP", None, None, "yol raqami OSM bilan mos emas"
        best = m[0]
    if best["s"] is None: return "SKIP", None, best["id"], "yolda aniq maxspeed yoq"
    for x in c:
        if x["id"] != best["id"] and x["d"] <= AMBIG and x["s"] is not None and x["s"] != best["s"]:
            return "SKIP", None, best["id"], "yaqinida boshqa tezlikli yol bor"
    return "OK", best["s"], best["id"], f"{best['d']:.0f} m"

def main():
    rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8-sig")))
    print(f"{len(rows)} ta radar. Har 5 tasi bitta sorov bilan.", flush=True)
    out, ok = [], []
    for st in range(0, len(rows), CHUNK):
        ch = rows[st:st+CHUNK]
        try: els, err = batch(ch), None
        except Exception as e: els, err = [], str(e)
        for row in ch:
            if err: s, sp, w, why = "ERROR", None, None, "server javob bermadi"
            else:
                try: s, sp, w, why = decide(row, els)
                except Exception as e: s, sp, w, why = "ERROR", None, None, str(e)[:60]
            out.append({"id": row["id"], "region": row.get("region", ""), "status": s, "speed": sp or "",
                        "way_id": w or "", "reason": why, "road": row.get("road", "")})
            if s == "OK": ok.append((row["id"], sp, w))
        d = min(st+CHUNK, len(rows))
        if d % 25 == 0 or err or d == len(rows):
            print(f"{d}/{len(rows)}  topildi: {len(ok)}" + (" (XATO)" if err else ""), flush=True)
        time.sleep(2)
    with open("results.csv", "w", newline="", encoding="utf-8-sig") as f:
        wr = csv.DictWriter(f, fieldnames=list(out[0].keys())); wr.writeheader(); wr.writerows(out)
    stamp = time.strftime("%Y%m%d")
    with open("update.sql", "w", encoding="utf-8") as f:
        f.write(f"-- OSM tezliklari ({len(ok)} ta). Batch: {BATCH}\n-- Avval results.csv ni ko'rib chiqing!\n\nbegin;\n\n")
        f.write(f"create table if not exists public.radars_speed_backup_{stamp} as\nselect id, speed_limit, speed_limit_source from public.radars;\n\n")
        if ok:
            vals = ",\n".join(f"  ('{i}'::uuid, {s}, {w})" for i, s, w in ok)
            f.write(f"create temp table _new_limits(radar_id uuid, new_limit int, way_id bigint) on commit drop;\ninsert into _new_limits values\n{vals};\n\n")
            f.write(f"insert into public.radar_limit_backfill(batch_id, radar_id, new_limit, way_id)\nselect '{BATCH}', n.radar_id, n.new_limit, n.way_id\nfrom _new_limits n join public.radars r on r.id = n.radar_id\nwhere r.speed_limit = 0;\n\n")
            f.write("update public.radars r\nset speed_limit = n.new_limit, speed_limit_source = 'osm', updated_at = now()\nfrom _new_limits n\nwhere r.id = n.radar_id and r.speed_limit = 0;\n\n")
        f.write("commit;\n\n")
        f.write(f"-- QAYTARISH:\n-- update public.radars r set speed_limit = 0, speed_limit_source = null\n-- from public.radar_limit_backfill b where b.batch_id = '{BATCH}' and b.radar_id = r.id and b.rolled_back = false;\n-- update public.radar_limit_backfill set rolled_back = true where batch_id = '{BATCH}';\n")
    for k, v in Counter(o["reason"] if o["status"] != "OK" else "OK" for o in out).most_common(8):
        print(f"  {v:4d}  {k}")
    print(f"Tayyor. Ishonchli: {len(ok)} / {len(out)}.")

main()
