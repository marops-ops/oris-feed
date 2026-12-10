#!/usr/bin/env python3
"""
collect.py: henter data fra nytt bookingsystem og skriver EN datakilde (data/source.json).
Alle feeder (Meta XML, Hunch JSON, kapasitet) skal leses fra denne filen.
Rører ikke scraper.py eller dagens feed.

MODE=hourly : kun annonse-behandlinger (undersøkelse), 14 dager
MODE=daily  : alle nettbookbare behandlinger, 28 dager
"""
import json, os, re, sys, time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

BASE = os.environ.get("BOOKING_BASE_URL", "https://booking.orisdental.no").rstrip("/")
MODE = os.environ.get("MODE", "hourly")
PAUSE = float(os.environ.get("PAUSE", "1.0"))
CHUNK_DAYS = int(os.environ.get("CHUNK_DAYS", "14"))
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "5100"))
OUT = os.environ.get("OUT_FILE", "data/source.json")
AD_CODES = {"undersokelsenye", "undersokelsefaste"}
EXCLUDE_NAMES = {"test"}
DAYS = 14 if MODE == "hourly" else 28
OSLO = ZoneInfo("Europe/Oslo")
UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

S = requests.Session()
S.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "nb-NO,nb;q=0.9,en;q=0.8",
})
STATS = {"calls": 0, "retries": 0, "errors": 0, "status": defaultdict(int), "failed": []}
T0 = time.time()


def get(path, params=None):
    """Ett kall om gangen, pause etter hvert kall, nytt forsøk ved 429/5xx."""
    for attempt, wait in enumerate((0, 3, 10, 30)):
        if wait:
            STATS["retries"] += 1
            time.sleep(wait)
        STATS["calls"] += 1
        try:
            r = S.get(BASE + path, params=params, timeout=30)
        except requests.RequestException as e:
            print(f"  feil {path}: {e}", flush=True)
            continue
        STATS["status"][r.status_code] += 1
        if r.status_code == 429 or r.status_code >= 500:
            try:
                time.sleep(min(float(r.headers.get("Retry-After", 0)), 60))
            except ValueError:
                pass
            continue
        time.sleep(PAUSE)
        return r
    STATS["errors"] += 1
    STATS["failed"].append(path + " " + json.dumps(params or {}, ensure_ascii=False))
    time.sleep(PAUSE)
    return None


def clean(html):
    return html.replace('\\"', '"').replace("\\n", "\n")


def num(pattern, text, cast=float):
    m = re.search(pattern, text)
    if not m:
        return None
    try:
        return cast(m.group(1))
    except ValueError:
        return None


def parse_clinics(html):
    h = clean(html)
    starts = [(m.start(), m) for m in re.finditer(
        r'\{"id":"(%s)","name":"([^"]+)","url":"([^"]+)"' % UUID, h)]
    clinics, seen = [], set()
    for i, (pos, m) in enumerate(starts):
        if m.group(1) in seen:
            continue
        seen.add(m.group(1))
        nm = " ".join(m.group(2).split()).lower()
        if nm in EXCLUDE_NAMES or re.search(r"(^|\s)test", nm):
            continue
        end = starts[i + 1][0] if i + 1 < len(starts) else pos + 1500
        chunk = h[pos:min(end, pos + 1500)]
        s = lambda k: (re.search(r'"%s":"([^"]*)"' % k, chunk) or [None, None])[1]
        clinics.append({
            "id": m.group(1), "name": " ".join(m.group(2).split()), "slug": m.group(3),
            "lat": num(r'"(?:lat|latitude)":(-?\d+\.?\d*)', chunk),
            "lng": num(r'"(?:lng|lon|longitude)":(-?\d+\.?\d*)', chunk),
            "address": s("address"), "phone": s("phone"), "email": s("email"),
            "city": s("city"), "region": s("location"),
            "external_booking": bool(re.search(r'"hasExternalBooking":true', chunk)),
        })
    return clinics


def parse_treatments(html):
    h = clean(html)
    starts = [(m.start(), m) for m in re.finditer(
        r'\{"id":"(%s)","url":"([^"]+)","name":"([^"]+)"' % UUID, h)]
    out, seen = [], set()
    for i, (pos, m) in enumerate(starts):
        code = m.group(2)
        if code in seen:
            continue
        end = starts[i + 1][0] if i + 1 < len(starts) else pos + 800
        chunk = h[pos:min(end, pos + 800)]
        if '"priceNumeric"' not in chunk:
            continue
        seen.add(code)
        dur = re.search(r'"duration":("?)([^,"}]+)', chunk)
        out.append({
            "code": code, "group_id": m.group(1), "name": " ".join(m.group(3).split()),
            "price": num(r'"priceNumeric":(\d+\.?\d*)', chunk) or None,
            "duration": dur.group(2) if dur else None,
            "is_online": '"isOnline":true' in chunk,
        })
    return out


def parse_dt(s):
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return d.astimezone(OSLO) if d.tzinfo else d.replace(tzinfo=OSLO)


def fetch_slots(clinic_id, treatment_id, start, end):
    slots, d = [], start
    while d <= end:
        e = min(d + timedelta(days=CHUNK_DAYS - 1), end)
        r = get("/api/booking/appointments", {
            "clinic_id": clinic_id, "start": d.isoformat(), "end": e.isoformat(),
            "treatment_id": treatment_id})
        if r is None:
            return slots, False
        if r.status_code == 200:
            try:
                data = r.json()
                slots.extend(data if isinstance(data, list) else [])
            except ValueError:
                return slots, False
        d = e + timedelta(days=1)
    return slots, True


def slot_price(text):
    """'fra 1560,-' -> 1560"""
    m = re.search(r"(\d[\d\s]*)", str(text or ""))
    try:
        return int(re.sub(r"\s", "", m.group(1))) if m else None
    except ValueError:
        return None


def summarize(slots, today):
    now = datetime.now(timezone.utc)
    seen, rows, pract = set(), [], {}
    for sl in slots:
        if not isinstance(sl, dict) or sl.get("id") in seen:
            continue
        seen.add(sl.get("id"))
        st, en = parse_dt(sl.get("start")), parse_dt(sl.get("end"))
        if not st or st <= now:
            continue
        emp = re.search(r"-E(\d+)-", str(sl.get("id") or ""))
        p = sl.get("practitioner") or {}
        pname = " ".join((p.get("name") or "").split())
        prof = p.get("profession") or ""
        if p.get("id"):
            pract[p["id"]] = {"name": pname, "profession": prof,
                              "employee_no": emp.group(1) if emp else None}
        rows.append({"start": st.isoformat(), "end": en.isoformat() if en else None,
                     "practitioner_id": p.get("id"), "employee_no": emp.group(1) if emp else None,
                     "profession": prof, "practitioner": pname,
                     "price": sl.get("price"), "price_num": slot_price(sl.get("price")),
                     "_d": st.date()})
    rows.sort(key=lambda r: r["start"])
    free = lambda n: sum(1 for r in rows if (r["_d"] - today).days < n)
    f7, f14 = free(7), free(14)
    for r in rows:
        del r["_d"]
    prices = [r["price_num"] for r in rows if r["price_num"]]
    return {"first_slot": rows[0]["start"] if rows else None,
            "price": min(prices) if prices else None,
            "free_7": f7, "free_14": f14,
            "free_28": len(rows), "slots": rows}, pract


def apply_fra_prices(clinics):
    """Pris per behandling: 1) klinikkens egen pris, 2) prices_override.json, 3) laveste pris for
    samme behandling i andre klinikker (fra-pris). Ingen pris funnet: None."""
    override = {}
    if os.path.exists("prices_override.json"):
        try:
            with open("prices_override.json", encoding="utf-8") as f:
                override = {k: float(v) for k, v in json.load(f).items() if not k.startswith("_")}
        except (ValueError, OSError) as e:
            print(f"Kunne ikke lese prices_override.json: {e}", flush=True)
    lows = {}
    for c in clinics:
        for t in c["treatments"]:
            if t["price"]:
                lows[t["code"]] = min(lows.get(t["code"], t["price"]), t["price"])
    for c in clinics:
        for t in c["treatments"]:
            if t["price"]:
                t["price_effective"], t["price_source"] = t["price"], "clinic"
            elif t["code"] in override:
                t["price_effective"], t["price_source"] = override[t["code"]], "override"
            elif t["code"] in lows:
                t["price_effective"], t["price_source"] = lows[t["code"]], "fra_min"
            else:
                t["price_effective"], t["price_source"] = None, None


def main():
    r = get("/clinics")
    if r is None or r.status_code != 200:
        print("Fikk ikke klinikkliste. Avbryter uten å skrive fil.", flush=True)
        sys.exit(1)
    clinics = parse_clinics(r.text)
    if not clinics:
        print("Fant ingen klinikker i svaret. Avbryter uten å skrive fil.", flush=True)
        sys.exit(1)
    print(f"{len(clinics)} klinikker. Modus: {MODE}", flush=True)

    today = date.today()
    end = today + timedelta(days=DAYS - 1)
    partial = False
    for n, c in enumerate(clinics, 1):
        c["treatments"], c["availability"], c["practitioners"] = [], {}, {}
        if c["external_booking"]:
            continue
        if time.time() - T0 > MAX_SECONDS:
            partial = True
            print("Tidsgrense nådd, lagrer det vi har.", flush=True)
            break
        pr = get(f"/clinics/{c['slug']}")
        if pr is None or pr.status_code != 200:
            continue
        treatments = [t for t in parse_treatments(pr.text) if t["is_online"]]
        c["treatments"] = treatments
        wanted = [t for t in treatments if MODE == "daily" or t["code"] in AD_CODES]
        for t in wanted:
            slots, ok = fetch_slots(c["id"], t["group_id"], today, end)
            summ, pract = summarize(slots, today)
            summ["complete"] = ok
            c["availability"][t["code"]] = summ
            c["practitioners"].update(pract)
        print(f"[{n}/{len(clinics)}] {c['name']}: {len(wanted)} behandlinger, "
              f"{sum(a['free_28'] for a in c['availability'].values())} timer", flush=True)

    apply_fra_prices(clinics)
    out = {"generated_at": datetime.now(timezone.utc).isoformat(), "mode": MODE,
           "window_days": DAYS, "partial": partial, "source": BASE, "clinics": clinics,
           "stats": {"calls": STATS["calls"], "retries": STATS["retries"], "errors": STATS["errors"],
                     "status": dict(STATS["status"]), "failed_calls": STATS["failed"], "seconds": int(time.time() - T0)}}
    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    report(out)


def report(out):
    cl = out["clinics"]
    no_geo = [c["name"] for c in cl if c["lat"] is None or c["lng"] is None]
    src = defaultdict(int)
    for c in cl:
        for t in c["treatments"]:
            src[t["price_source"] or "ingen"] += 1
    no_price_codes = sorted({t["code"] for c in cl for t in c["treatments"] if t["price_source"] is None})
    no_slots = sum(1 for c in cl for a in c["availability"].values() if not a["free_28"])
    lines = ["## Datakilde fra nytt bookingsystem",
             f"- Modus: {out['mode']}, vindu {out['window_days']} dager" + (" (ufullstendig, tidsgrense)" if out["partial"] else ""),
             f"- Klinikker: {len(cl)}, uten koordinater: {len(no_geo)} {no_geo[:10]}",
             f"- Priskilde per behandling: {dict(src)}",
             f"- Behandlinger uten noen pris (trenger override): {no_price_codes}",
             f"- Mislykkede kall: {out['stats']['failed_calls'][:10]}",
             f"- Klinikk/behandling-kombinasjoner uten ledige timer: {no_slots}",
             f"- Kall: {out['stats']['calls']}, nye forsøk: {out['stats']['retries']}, feil: {out['stats']['errors']}",
             f"- Statuskoder: {out['stats']['status']}",
             f"- Tid: {out['stats']['seconds']} s"]
    text = "\n".join(lines)
    print("\n" + text)
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
