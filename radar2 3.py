#!/usr/bin/env python3
"""
Radar X: noma'lum (speed_limit = 0) statsionar radarlar uchun OSM'dan tezlik topish.

Faqat standart Python kerak (pip install shart emas). Internet kerak.
Ishlatish:
    python radar_speed_osm.py radars.csv

radars.csv ustunlari: id, lat, lng, region, road
(Supabase SQL Editor'da so'rov natijasini "Export CSV" qiling.)

Natija:
    results.csv  - hamma radar va qaror sababi (ko'rib chiqish uchun)
    update.sql   - FAQAT ishonchli topilganlar uchun (zaxira bilan)

Xavfsizlik qoidalari (noto'g'ri tezlik chiqmasligi uchun, shubhada SKIP):
 - maxspeed faqat oddiy son bo'lsa olinadi (20..120)
 - yo'ldan 35 m dan uzoq bo'lsa olinmaydi
 - yaqin atrofda boshqa tezlikli yo'l bo'lsa (chorraha, parallel yo'l) olinmaydi
 - yo'nalish bo'yicha tezliklar (forward/backward) har xil bo'lsa olinmaydi
 - radar matnidagi yo'l raqami (A373, D105...) OSM ref'iga mos kelmasa olinmaydi
"""
import csv, json, math, re, sys, time, uuid, urllib.request, urllib.parse

ENDPOINTS = [
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
RADIUS = 60          # Overpass qidiruv radiusi (m)
MAX_DIST = 35        # shu masofadan uzoq yo'l qabul qilinmaydi (m)
AMBIG_DIST = 25      # shu masofa ichidagi boshqa tezlikli yo'l = noaniq (m)
SLEEP = 1.5          # so'rovlar orasidagi pauza (s)
BATCH = "osm_" + time.strftime("%Y%m%d") + "_v2"


def seg_dist(plat, plng, a, b):
    """Nuqtadan kesmagacha masofa (metr), kichik hudud uchun yassi yaqinlashuv."""
    k = 111320.0
    cx = math.cos(math.radians(plat))
    px, py = plng * k * cx, plat * k
    ax, ay = a[1] * k * cx, a[0] * k
    bx, by = b[1] * k * cx, b[0] * k
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def way_dist(plat, plng, geom):
    pts = [(g["lat"], g["lon"]) for g in geom]
    if len(pts) == 1:
        return seg_dist(plat, plng, pts[0], pts[0])
    return min(seg_dist(plat, plng, pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def parse_speed(v):
    if v is None:
        return None
    v = v.strip()
    if re.fullmatch(r"\d{2,3}", v):
        n = int(v)
        return n if 20 <= n <= 120 else None
    return None  # "UZ:urban", "50 mph", "none" va h.k. - taxmin qilmaymiz


def way_speed(tags):
    """Yo'lning yagona tezligi; yo'nalishlar farq qilsa yoki noaniq bo'lsa None."""
    vals = set()
    for key in ("maxspeed", "maxspeed:forward", "maxspeed:backward"):
        if key in tags:
            s = parse_speed(tags[key])
            if s is None:
                return None
            vals.add(s)
    return vals.pop() if len(vals) == 1 else None


def road_refs(text):
    """Radar matnidagi yo'l raqamlari: A373, D105, M39, 60V012 ..."""
    t = (text or "").upper().replace(" ", "")
    refs = set(re.findall(r"\b[AMDP]-?\d{1,3}\b", (text or "").upper()))
    refs |= set(re.findall(r"\d{2}V\d{3}", t))
    return {r.replace("-", "") for r in refs}


def norm_ref(r):
    return re.sub(r"[^A-Z0-9]", "", (r or "").upper())


def overpass_batch(rows):
    """Bir nechta radar uchun bitta so'rov. Xatoda kutib qayta uriniladi, xato ekranga chiqadi."""
    parts = "".join(
        f'way(around:{RADIUS},{float(r["lat"])},{float(r["lng"])})["highway"];' for r in rows)
    q = f'[out:json][timeout:40];({parts});out tags geom;'
    data = urllib.parse.urlencode({"data": q}).encode()
    last = None
    for attempt in range(4):
        ep = ENDPOINTS[attempt % len(ENDPOINTS)]
        try:
            req = urllib.request.Request(ep, data=data, headers={
                "User-Agent": "radarx-speed-check/1.0", "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)["elements"]
        except Exception as e:  # noqa
            last = e
            wait = 10 * (2 ** attempt)
            print(f"   xato: {e}. {wait} soniyadan keyin qayta uriniladi ({attempt + 1}/4)", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"Overpass xato: {last}")


def decide(row, els):
    lat, lng = float(row["lat"]), float(row["lng"])
    cands = []
    for e in els:
        if "geometry" not in e:
            continue
        d = way_dist(lat, lng, e["geometry"])
        if d > RADIUS:
            continue
        tags = e.get("tags", {})
        cands.append({"id": e["id"], "d": d, "tags": tags, "speed": way_speed(tags)})
    cands.sort(key=lambda c: c["d"])
    if not cands:
        return "SKIP", None, None, "yaqin yo'l topilmadi"
    near = [c for c in cands if c["d"] <= MAX_DIST]
    if not near:
        return "SKIP", None, None, f"eng yaqin yo'l {cands[0]['d']:.0f} m uzoqda"

    wanted = {norm_ref(r) for r in road_refs(row.get("road"))}
    best = near[0]
    # radar matnida yo'l raqami bo'lsa, shu raqamli yo'lni afzal ko'ramiz
    if wanted:
        match = [c for c in near if norm_ref(c["tags"].get("ref")) in wanted
                 or any(norm_ref(x) in wanted for x in re.split(r"[;,]", c["tags"].get("ref", "")))]
        if not match:
            return "SKIP", None, None, f"matndagi yo'l raqami {sorted(wanted)} OSM bilan mos emas"
        best = match[0]

    if best["speed"] is None:
        return "SKIP", None, best["id"], "yo'lda aniq maxspeed yo'q yoki yo'nalishlar farq qiladi"

    # noaniqlik: yaqin atrofda boshqa tezlikli yo'l (faqat kichik yo'llar emas, hammasi)
    for c in cands:
        if c["id"] == best["id"] or c["d"] > AMBIG_DIST:
            continue
        if c["speed"] is not None and c["speed"] != best["speed"]:
            return "SKIP", None, best["id"], f"yaqinida boshqa tezlikli yo'l bor ({c['speed']})"
    return "OK", best["speed"], best["id"], f"{best['d']:.0f} m, ref={best['tags'].get('ref', '-')}"


def main():
    if len(sys.argv) < 2:
        sys.exit("Ishlatish: python radar_speed_osm.py radars.csv")
    rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8-sig")))
    print(f"{len(rows)} ta radar. Har 5 tasi bitta so'rov bilan olinadi.")
    out, ok = [], []
    CHUNK = 5
    for start in range(0, len(rows), CHUNK):
        chunk = rows[start:start + CHUNK]
        try:
            els = overpass_batch(chunk)
            err = None
        except Exception as e:  # noqa
            els, err = [], str(e)
        for row in chunk:
            if err:
                status, speed, way_id, why = "ERROR", None, None, err
            else:
                try:
                    status, speed, way_id, why = decide(row, els)
                except Exception as e:  # noqa
                    status, speed, way_id, why = "ERROR", None, None, str(e)
            out.append({"id": row["id"], "region": row.get("region", ""), "status": status,
                        "speed": speed or "", "way_id": way_id or "", "reason": why,
                        "road": row.get("road", "")})
            if status == "OK":
                ok.append((row["id"], speed, way_id))
        done = min(start + CHUNK, len(rows))
        if done % 25 == 0 or err or done == len(rows):
            print(f"{done}/{len(rows)}  topildi: {len(ok)}" + (f"  (XATO: {err})" if err else ""), flush=True)
        time.sleep(2)

    with open("results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys()))
        w.writeheader()
        w.writerows(out)

    stamp = time.strftime("%Y%m%d")
    with open("update.sql", "w", encoding="utf-8") as f:
        f.write(f"-- Radar X: OSM tezliklari ({len(ok)} ta). Batch: {BATCH}\n")
        f.write("-- Avval results.csv ni ko'zdan kechiring!\n\nbegin;\n\n")
        f.write(f"create table if not exists public.radars_speed_backup_{stamp} as\n"
                f"select id, speed_limit, speed_limit_source from public.radars;\n\n")
        if ok:
            vals = ",\n".join(f"  ('{i}'::uuid, {s}, {w})" for i, s, w in ok)
            f.write(f"create temp table _new_limits(radar_id uuid, new_limit int, way_id bigint) on commit drop;\n"
                    f"insert into _new_limits values\n{vals};\n\n")
            f.write(f"insert into public.radar_limit_backfill(batch_id, radar_id, new_limit, way_id)\n"
                    f"select '{BATCH}', n.radar_id, n.new_limit, n.way_id\n"
                    f"from _new_limits n join public.radars r on r.id = n.radar_id\n"
                    f"where r.speed_limit = 0;\n\n")
            f.write("update public.radars r\n"
                    "set speed_limit = n.new_limit, speed_limit_source = 'osm', updated_at = now()\n"
                    "from _new_limits n\n"
                    "where r.id = n.radar_id and r.speed_limit = 0;\n\n")
        f.write("commit;\n\n")
        f.write(f"-- QAYTARISH (kerak bo'lsa):\n"
                f"-- update public.radars r set speed_limit = 0, speed_limit_source = null\n"
                f"-- from public.radar_limit_backfill b where b.batch_id = '{BATCH}'\n"
                f"--   and b.radar_id = r.id and b.rolled_back = false;\n"
                f"-- update public.radar_limit_backfill set rolled_back = true where batch_id = '{BATCH}';\n")
    skipped = len(out) - len(ok)
    from collections import Counter
    for k,v in Counter(o['reason'].split(',')[0][:70] if o['status']!='OK' else 'OK' for o in out).most_common(8):
        print(f'  {v:4d}  {k}')
    print(f"Tayyor. Ishonchli: {len(ok)}, o'tkazib yuborilgan: {skipped}. results.csv va update.sql yozildi.")


if __name__ == "__main__":
    main()
