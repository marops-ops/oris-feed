#!/usr/bin/env python3
"""
build_ad_feed.py: lager annonsefeeden (feed.xml for Meta, feed.json for Hunch/programmatisk)
fra datakilden data/source.json. Samme felter og format som dagens feed.
Gjenbruker bilder, XML-bygger og klinikkdata fra scraper.py.
"""
import csv, io, json, os, re, sys, unicodedata
from datetime import datetime, timedelta, timezone

import requests

import scraper as old  # gjenbruker CLINIC_GEO, SLUG_OVERRIDES, scrape_clinic_page, name_match, build_feed

SOURCE = os.environ.get("SOURCE_FILE", "data/source.json")
OUT_DIR = os.environ.get("OUT_DIR", "docs")
LEAD_MIN = int(os.environ.get("LEAD_MINUTES", "30"))
MAX_AGE_H = float(os.environ.get("MAX_SOURCE_AGE_HOURS", "3"))
SKIP_PAGES = os.environ.get("SKIP_PAGES") == "1"
DEFAULT_PRICE = int(os.environ.get("DEFAULT_PRICE", "1423"))
FALLBACK_IMAGE = "https://marops-ops.github.io/oris-feed/fallback.jpg"
BUDGET_URL = os.environ.get("GOOGLE_SHEET_CSV_URL") or (
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vQLUA19wFC-k8Gg-cyn7DcwuA9xFopbUmSrEAh8tXWJ7LX010dnJtStAAHjtyKJovHJRM8n97m8sssF/pub?output=csv")
AD_CODES = ("undersokelsenye", "undersokelsefaste")
# Ny slug eller nytt navn -> gammel slug (brukes til id, radius og klinikkside)
ALIASES = {
    "arendal": "arendal-spesialistklinikk",
    "5-3-strandgaten": "strandgaten",
    "gronnegata": "gronnegata-tannlegesenter",
    "lykkegarden": "lykkegarden-tidligere-trondheim-torg",
    "stoa-tannlegesenter": "stoa-i-arendal",
    "tannteam": "tannteam-spesialistklinikk",
    "ski-asenveien-2-etasje": "ski",
    "ski-asenveien-3-etasje": "ski",
}


def slugify(name):
    n = re.sub(r"^oris dental\s+", "", (name or "").strip(), flags=re.I).lower()
    n = n.replace("æ", "ae").replace("ø", "o").replace("å", "a")
    n = "".join(c for c in unicodedata.normalize("NFKD", n) if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", n).strip("-")


def resolve_slug(clinic):
    for cand in (slugify(clinic["name"]), clinic["slug"]):
        cand = ALIASES.get(cand, cand)
        if cand in old.CLINIC_GEO:
            return cand, True
    return ALIASES.get(clinic["slug"], clinic["slug"]), False


def fmt_phone(p):
    d = re.sub(r"\D", "", p or "")
    return f"{d[0:2]} {d[2:4]} {d[4:6]} {d[6:8]}" if len(d) == 8 else (p or "")


def load_budget():
    try:
        r = requests.get(BUDGET_URL, timeout=15)
        out = {}
        for row in csv.DictReader(io.StringIO(r.text)):
            gid, b = (row.get("g:id") or "").strip(), (row.get("daily_budget") or "").strip()
            if gid and b:
                out[gid] = b
        print(f"Dagsbudsjett hentet for {len(out)} klinikker", flush=True)
        return out
    except Exception as e:  # noqa: BLE001
        print(f"Kunne ikke hente budsjett: {e}", flush=True)
        return {}


def main():
    with open(SOURCE, encoding="utf-8") as f:
        src = json.load(f)
    gen = datetime.fromisoformat(src["generated_at"])
    age_h = (datetime.now(timezone.utc) - gen).total_seconds() / 3600
    if age_h > MAX_AGE_H or src.get("partial"):
        print(f"Datakilden er for gammel eller ufullstendig ({age_h:.1f} t). Feeden er ikke endret.", flush=True)
        sys.exit(1)

    cutoff = datetime.now(timezone.utc) + timedelta(minutes=LEAD_MIN)
    budget = load_budget()
    # Forvarm bildecache: les alle klinikksider på orisdental.no, slik at en behandler
    # får bilde selv om hen bare står på en annen klinikks side enn der timen ligger.
    PAGES = {}
    if not SKIP_PAGES:
        import time as _time
        try:
            idx = requests.get(
                "https://orisdental.no/klinikker",
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"},
                timeout=20,
            )
            all_slugs = sorted(set(re.findall(r"/klinikker/([a-z0-9\-]+)", idx.text)))
        except Exception as e:  # noqa: BLE001
            print(f"Kunne ikke hente klinikkliste fra orisdental.no: {e}", flush=True)
            all_slugs = []
        for sl in all_slugs:
            try:
                pg = old.scrape_clinic_page(sl)
                PAGES[sl] = pg
                for n, u in pg["photos"].items():
                    if u and "Avatar" not in u:
                        old.PHOTO_CACHE.setdefault(n, u)
            except Exception as e:  # noqa: BLE001
                print(f"Bildeside {sl} feilet: {e}", flush=True)
            _time.sleep(0.3)
        print(f"Bildecache: {len(old.PHOTO_CACHE)} navn fra {len(PAGES)} klinikksider", flush=True)

    items, rep = [], {"unmatched": [], "no_slot": [], "no_geo": [], "no_photo": [], "price_fallback": 0, "no_emp": 0}

    for c in src["clinics"]:
        if c.get("external_booking") or re.search(r"(^|\s)test", c["name"].lower()):
            continue
        slug, matched = resolve_slug(c)
        if not matched:
            rep["unmatched"].append(c["name"])

        cands = []
        for code in AD_CODES:
            a = c.get("availability", {}).get(code)
            if not a:
                continue
            for s in a["slots"]:
                st = datetime.fromisoformat(s["start"])
                prof = (s.get("profession") or c["practitioners"].get(s.get("practitioner_id"), {}).get("profession") or "")
                if st.astimezone(timezone.utc) > cutoff and prof.lower() == "tannlege":
                    cands.append((st, s, a))
        if not cands:
            rep["no_slot"].append(c["name"])
            continue
        st, slot, avail = min(cands, key=lambda x: x[0])

        geo = old.CLINIC_GEO.get(slug, {})
        lat = c.get("lat") if c.get("lat") is not None else geo.get("lat")
        lng = c.get("lng") if c.get("lng") is not None else geo.get("lng")
        if lat is None or lng is None:
            rep["no_geo"].append(c["name"])
            continue

        page = {"photos": {}, "treatments": [], "is_akutt": False, "city": "", "canonical_url": ""}
        if not SKIP_PAGES:
            ov = old.SLUG_OVERRIDES.get(slug, "").replace("https://orisdental.no/klinikker/", "")
            page = PAGES.get(ov or slug) or old.scrape_clinic_page(ov or slug)
            for n, u in page["photos"].items():
                old.PHOTO_CACHE.setdefault(n, u)

        pr = c["practitioners"].get(slot.get("practitioner_id"), {})
        raw_name = pr.get("name") or slot.get("practitioner") or "Tilgjengelig behandler"
        name = re.sub(r"^(Tannlege|Tannpleier|Tannlegespesialist)\s+", "", raw_name).strip()
        title = pr.get("profession") or "Tannlege"
        emp = slot.get("employee_no") or pr.get("employee_no")
        if not emp:
            rep["no_emp"] += 1
            emp = (slot.get("practitioner_id") or "x")[:8]

        photo = ""
        for src_map in (page["photos"], old.PHOTO_CACHE):
            for wn, wp in src_map.items():
                if old.name_match(name, wn):
                    photo = wp
                    break
            if photo:
                break
        if not photo or "Avatar" in photo:
            rep["no_photo"].append(name)
            photo = FALLBACK_IMAGE

        price = slot.get("price_num") or avail.get("price")
        if not price:
            t = next((t for t in c.get("treatments", []) if t["code"] in AD_CODES and t.get("price_effective")), None)
            price = int(t["price_effective"]) if t else None
        if not price:
            price = DEFAULT_PRICE
            rep["price_fallback"] += 1

        iso_utc = st.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        dato, kl, ukedag = old.format_oslo_time(iso_utc)
        en = datetime.fromisoformat(slot["end"]) if slot.get("end") else None
        dur = int((en - st).total_seconds() / 60) if en else 30
        display = c["name"] if c["name"].lower().startswith("oris dental") else f"Oris Dental {c['name']}"
        canon = old.SLUG_OVERRIDES.get(slug) or page.get("canonical_url") or f"https://orisdental.no/klinikker/{slug}"
        city = page.get("city") or c.get("city") or ""
        region = c.get("region") or ""
        cid = f"oris-{slug}-{emp}"

        items.append({
            "id": cid,
            "title": f"Ledig time – {display} – {dato} kl. {kl}",
            "description": (f"Book time hos {name} ({title}) ved {display}. "
                            f"Første ledige time: {dato} kl. {kl}. Varighet: {dur} min."),
            "url": canon, "link": canon, "price": str(price), "price_currency": "NOK",
            "clinician_name": name, "clinician_title": title, "clinician_id": str(emp),
            "appointment_date": dato, "appointment_time": kl, "appointment_weekday": ukedag,
            "appointment_weekday_date": f"{ukedag} {dato}", "duration_minutes": str(dur),
            "time_from_iso": iso_utc, "clinic_name": display, "clinic_address": c.get("address") or "",
            "clinic_city": city, "clinic_zip": "", "clinic_phone": fmt_phone(c.get("phone")),
            "clinic_region": region, "latitude": str(lat), "longitude": str(lng),
            "radius_value": str(geo.get("radius", 5)), "radius_unit": geo.get("unit", "km"),
            "product_category": ", ".join(page["treatments"]),
            "custom_label_akutt": "akutt" if page["is_akutt"] else "",
            "daily_budget": budget.get(cid, ""), "photo_url": photo,
        })

    if not items:
        print("Ingen items. Feeden er ikke endret.", flush=True)
        sys.exit(1)

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(old.build_feed(items))
    rows = [{
        "id": i["id"], "title": i["title"], "description": i["description"], "link": i["url"],
        "image_link": i["photo_url"], "availability": "in stock", "condition": "new", "brand": "Oris Dental",
        "google_product_category": "Health & Beauty", "price": f"{i['price']}.00", "price_currency": "NOK",
        "clinician_name": i["clinician_name"], "clinician_title": i["clinician_title"],
        "clinician_id": i["clinician_id"], "appointment_date": i["appointment_date"],
        "appointment_time": i["appointment_time"], "appointment_weekday": i["appointment_weekday"],
        "appointment_weekday_date": i["appointment_weekday_date"],
        "appointment_duration_minutes": i["duration_minutes"], "time_from_iso": i["time_from_iso"],
        "clinic_name": i["clinic_name"], "clinic_address": i["clinic_address"], "clinic_city": i["clinic_city"],
        "clinic_zip": i["clinic_zip"], "clinic_phone": i["clinic_phone"], "clinic_region": i["clinic_region"],
        "latitude": i["latitude"], "longitude": i["longitude"],
        "geo_radius_value": str(int(i["radius_value"]) * 1000), "geo_radius_unit": i["radius_unit"],
        "product_category": i["product_category"], "custom_label_0": i["clinic_city"],
        "custom_label_1": i["clinic_region"], "custom_label_4": i["custom_label_akutt"],
        "daily_budget": i.get("daily_budget", ""),
    } for i in items]
    with open(os.path.join(OUT_DIR, "feed.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)

    lines = ["## Annonsefeed bygget fra datakilden",
             f"- Items i feeden: {len(items)} (klinikker i kilden: {len(src['clinics'])})",
             f"- Kilden er {age_h * 60:.0f} minutter gammel",
             f"- Klinikker uten ledig tannlegetime: {len(rep['no_slot'])} {rep['no_slot'][:8]}",
             f"- Klinikker uten koordinater: {rep['no_geo']}",
             f"- Klinikker som ikke matcher gammel slug (ny id og radius 5 km): {rep['unmatched']}",
             f"- Behandlere uten bilde (reservebilde brukt): {len(rep['no_photo'])} {rep['no_photo'][:8]}",
             f"- Items med reservepris {DEFAULT_PRICE} kr: {rep['price_fallback']}",
             f"- Items uten ansattnummer i timen: {rep['no_emp']}",
             "- Postnummer (clinic_zip) er tomt: finnes ikke i nytt system"]
    text = "\n".join(lines)
    print("\n" + text)
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
