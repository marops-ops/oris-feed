#!/usr/bin/env python3
"""Bygger docs/capacity.json til kapasitetsverktøyet (Oris Kapasitet) fra data/source.json.

Samme format som den gamle skraperen i marops-ops/oris-capacity, men med den nye
datakilden (booking.orisdental.no). Tallet er ledige undersøkelsestimer hos tannlege
de neste 14 dagene. Skriver ikke filen hvis kilden er gammel, delvis eller for liten.
"""
import json, os, sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import build_ad_feed as ba

SOURCE = os.environ.get("SOURCE_FILE", "data/source.json")
OUT_DIR = os.environ.get("OUT_DIR", "docs")
MAX_SOURCE_AGE_HOURS = float(os.environ.get("MAX_SOURCE_AGE_HOURS", "3"))
MIN_CLINICS = int(os.environ.get("MIN_CLINICS", "40"))
OSLO = ZoneInfo("Europe/Oslo")
DAYS = 14
CODES = ("undersokelsenye", "undersokelsefaste")  # nye pasienter først ved lik varighet


def signal(free_hours):
    if free_hours >= 30:
        return "LAVT"
    if free_hours >= 10:
        return "MIDDELS"
    return "HØYT"


def treatment_info(c, code):
    for t in c.get("treatments", []):
        if t.get("code") == code:
            try:
                dur = int(float(str(t.get("duration")).replace(",", ".")))
            except (TypeError, ValueError):
                dur = None
            return (t.get("name") or code).strip(), dur
    return code, None


def pick_service(c, now_utc, end_utc):
    """Velger undersøkelsestypen med kortest varighet (som den gamle skraperen). None hvis klinikken ikke tilbyr noen."""
    best = None
    for order, code in enumerate(CODES):
        a = c.get("availability", {}).get(code)
        if a is None:
            continue
        name, dur = treatment_info(c, code)
        starts = []
        for s in a.get("slots", []):
            st = datetime.fromisoformat(s["start"])
            if not (now_utc < st.astimezone(timezone.utc) < end_utc):
                continue
            prof = (s.get("profession") or c.get("practitioners", {}).get(s.get("practitioner_id"), {}).get("profession") or "")
            if prof.lower() != "tannlege":
                continue
            starts.append(st.astimezone(OSLO))
            if dur is None and s.get("end"):
                dur = int((datetime.fromisoformat(s["end"]) - datetime.fromisoformat(s["start"])).total_seconds() // 60) or None
        dur = dur or 30
        cand = (dur, order, name, starts)
        if best is None or cand[:2] < best[:2]:
            best = cand
    return best


def main():
    src = json.load(open(SOURCE, encoding="utf-8"))
    gen = datetime.fromisoformat(src["generated_at"])
    if gen.tzinfo is None:
        gen = gen.replace(tzinfo=timezone.utc)
    now_utc = datetime.now(timezone.utc)
    age_h = (now_utc - gen).total_seconds() / 3600
    if src.get("partial") or age_h > MAX_SOURCE_AGE_HOURS:
        print(f"Avbryter: kilden er {'delvis' if src.get('partial') else f'{age_h:.1f} t gammel'}. capacity.json endres ikke.", flush=True)
        sys.exit(1)

    end_utc = now_utc + timedelta(days=DAYS)
    today = datetime.now(OSLO).date()
    days = [today + timedelta(days=i) for i in range(DAYS)]

    clinics, no_service, unmatched = [], [], []
    for c in src["clinics"]:
        if c.get("external_booking") or ba.re.search(r"(^|\s)test", c["name"].lower()):
            continue
        picked = pick_service(c, now_utc, end_utc)
        if picked is None:
            no_service.append(c["name"])
            continue
        dur, _, service, starts = picked
        slug, matched = ba.resolve_slug(c)
        if not matched:
            unmatched.append(c["name"])
        by_day = {}
        for st in starts:
            by_day[st.date()] = by_day.get(st.date(), 0) + 1
        daily = []
        for d in days:
            n = by_day.get(d, 0)
            row = {"date": d.isoformat(), "free_slots": n, "free_hours": round(n * dur / 60, 1)}
            if n == 0 and d.weekday() >= 5:
                row["closed"] = True
            daily.append(row)
        total = len(starts)
        hours = round(total * dur / 60, 1)
        clinics.append({
            "name": c["name"].replace("Oris Dental ", "", 1).strip() if c["name"].startswith("Oris Dental ") else c["name"],
            "region": c.get("region") or "", "city": c.get("city") or "", "slug": slug,
            "free_slots": total, "free_hours": hours, "signal": signal(hours),
            "service_used": service, "daily": daily,
        })

    if len(clinics) < MIN_CLINICS:
        print(f"Avbryter: bare {len(clinics)} klinikker (minst {MIN_CLINICS}). capacity.json endres ikke.", flush=True)
        sys.exit(1)

    clinics.sort(key=lambda x: -x["free_hours"])
    out = {
        "generated_at": datetime.now(OSLO).isoformat(), "days_analyzed": DAYS, "total_clinics": len(clinics),
        "summary": {"lavt_count": sum(x["signal"] == "LAVT" for x in clinics),
                    "middels_count": sum(x["signal"] == "MIDDELS" for x in clinics),
                    "hoyt_count": sum(x["signal"] == "HØYT" for x in clinics)},
        "clinics": clinics,
    }
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "capacity.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)

    msg = [f"Kapasitetsdata: {len(clinics)} klinikker, signal {out['summary']}, kilden {age_h * 60:.0f} min gammel",
           f"Uten undersøkelse på nett (ikke med): {len(no_service)} {no_service}",
           f"Ikke koblet til gammelt klinikknavn (ingen kartprikk før koordinater legges inn): {unmatched}"]
    print("\n".join(msg), flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("### Kapasitetsdata\n" + "\n\n".join(msg) + "\n")


if __name__ == "__main__":
    main()
