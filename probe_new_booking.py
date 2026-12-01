#!/usr/bin/env python3
"""Leser-test mot nytt bookingsystem. Endrer ingenting, skriver ingen feed."""
import os, re, sys, time, json, statistics
from datetime import date, timedelta
import requests

BASE = os.environ.get("PROBE_BASE_URL", "https://sw.orisdental.no").rstrip("/")
MAX_CALLS = int(os.environ.get("PROBE_MAX_CALLS", "60"))
PAUSE = float(os.environ.get("PROBE_PAUSE", "1.0"))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "nb-NO,nb;q=0.9,en;q=0.8",
}
S = requests.Session()
S.headers.update(HEADERS)
LOG = []


def call(label, path, params=None):
    url = BASE + path
    t0 = time.perf_counter()
    status, size, err, rl = None, 0, "", {}
    body = ""
    try:
        r = S.get(url, params=params, timeout=30)
        status, body, size = r.status_code, r.text, len(r.content)
        rl = {k: v for k, v in r.headers.items()
              if re.search(r"rate|retry-after|limit|remaining", k, re.I)}
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    ms = int((time.perf_counter() - t0) * 1000)
    LOG.append({"label": label, "status": status, "ms": ms, "bytes": size, "rl": rl, "err": err})
    print(f"{label:<14} status={status} ms={ms} bytes={size} rl={rl or '-'} {err}", flush=True)
    time.sleep(PAUSE)
    return status, body


def clean(html):
    return html.replace('\\"', '"').replace("\\n", "\n")


def main():
    st, html = call("clinics", "/clinics")
    clinics = []
    if st == 200:
        h = clean(html)
        seen = set()
        for m in re.finditer(r'\{"id":"([0-9a-f-]{36})","name":"([^"]+)","url":"([^"]+)"', h):
            if m.group(1) not in seen:
                seen.add(m.group(1))
                clinics.append({"id": m.group(1), "name": m.group(2), "slug": m.group(3)})
    print(f"Fant {len(clinics)} klinikker", flush=True)

    treat = {}
    for c in clinics[:3]:
        st, html = call("clinic-page", f"/clinics/{c['slug']}")
        if st != 200:
            continue
        h = clean(html)
        for m in re.finditer(
                r'\{"id":"([0-9a-f-]{36})","url":"([^"]+)","name":"([^"]+)","price":[^,]*,"priceNumeric":([0-9.]+)', h):
            if m.group(2) in ("undersokelsenye", "undersokelsefaste", "akutt", "knekt", "rens"):
                treat.setdefault(c["id"], []).append(m.group(1))
                break

    start = date.today()
    end = start + timedelta(days=14)
    pairs = [(c, treat[c["id"]][0]) for c in clinics if c["id"] in treat]
    if not pairs and clinics:
        print("Ingen behandling funnet, hopper over timekall", flush=True)
    slots_total = 0
    i = 0
    while pairs and len([x for x in LOG if x["label"] == "appointments"]) < MAX_CALLS:
        c, tid = pairs[i % len(pairs)]
        i += 1
        st, body = call("appointments", "/api/booking/appointments", {
            "clinic_id": c["id"], "start": start.isoformat(), "end": end.isoformat(), "treatment_id": tid})
        if st == 200:
            try:
                data = json.loads(body)
                slots_total += len(data) if isinstance(data, list) else 0
            except ValueError:
                pass
        if st == 429:
            time.sleep(10)

    summary(clinics, slots_total)


def summary(clinics, slots_total):
    codes = {}
    for x in LOG:
        codes[str(x["status"])] = codes.get(str(x["status"]), 0) + 1
    appt = [x["ms"] for x in LOG if x["label"] == "appointments" and x["status"] == 200]
    rl_seen = {}
    for x in LOG:
        rl_seen.update(x["rl"])
    lines = [
        "## Test av nytt bookingsystem",
        f"- Adresse: {BASE}",
        f"- Totalt antall kall: {len(LOG)} (pause {PAUSE} s)",
        f"- Statuskoder: {codes}",
        f"- Klinikker funnet: {len(clinics)}",
        f"- Ledige timer totalt i svarene: {slots_total}",
    ]
    if appt:
        s = sorted(appt)
        lines.append(f"- Responstid timekall (ms): median {int(statistics.median(s))}, "
                     f"p95 {s[int(len(s) * 0.95) - 1] if len(s) > 1 else s[0]}, maks {s[-1]}")
    lines.append(f"- Rate limit-headere: {rl_seen or 'ingen sett'}")
    if codes.get("429"):
        lines.append(f"- OBS: {codes['429']} kall ble avvist med 429 (for mange kall)")
    if not appt:
        lines.append("- OBS: ingen vellykkede timekall. Sjekk om GitHub får tilgang til adressen.")
    text = "\n".join(lines)
    print("\n" + text)
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
    sys.exit(0)
