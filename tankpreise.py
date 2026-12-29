#!/usr/bin/env python3
"""
Tankpreis-Monitor für Uhingen (73066) und Umgebung.

Datenquelle: Tankerkönig-API (Daten der Markttransparenzstelle für Kraftstoffe, MTS-K).
Kostenloser API-Key: https://onboarding.tankerkoenig.de/

Befehle:
  python3 tankpreise.py fetch            # einmal Preise abrufen und speichern
  python3 tankpreise.py report [--days 7] [--end YYYY-MM-DD]
                                         # Wochenauswertung (HTML + Markdown) erzeugen
  python3 tankpreise.py export           # Daten für die iPhone-Web-App (docs/) aktualisieren
  python3 tankpreise.py run              # Dauerbetrieb: stündlich abrufen, montags Report
  python3 tankpreise.py demo             # synthetische Testdaten erzeugen (ohne API)

Gespeichert wird als CSV (eine Datei pro Monat unter data/), damit die Daten auch in
einem Git-Repository (GitHub Actions) sauber versioniert werden können.

Nur Python-Standardbibliothek, keine zusätzlichen Pakete nötig.
"""

from decimal import Decimal, ROUND_HALF_UP
import argparse
from array import array
import bisect
import configparser
import contextlib
import csv
import glob
import gzip
import html
import json
import logging
import math
import os
import random
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
API_BASE = "https://creativecommons.tankerkoenig.de/json"
FUELS = ("e5", "e10", "diesel")
FUEL_NAMES = {"e5": "Super E5", "e10": "Super E10", "diesel": "Diesel"}
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
WD_LONG = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
WD_SCHW = ["Mendig", "Dienschdig", "Mittwoch", "Donnschdig", "Freidig", "Samschdig", "Sonndig"]

log = logging.getLogger("tankpreise")


# --------------------------------------------------------------------------- Konfiguration

def load_config():
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "api": {"key": "", "lat": "48.7047", "lng": "9.5892", "radius_km": "10"},
        "storage": {"data": "data", "docs": "docs"},
        "schedule": {"report_weekday": "0", "report_hour": "6"},
    })
    cfg.read(os.path.join(BASE_DIR, "config.ini"), encoding="utf-8")
    # Umgebungsvariable hat Vorrang (praktisch für Docker/cron)
    if os.environ.get("TANKERKOENIG_API_KEY"):
        cfg["api"]["key"] = os.environ["TANKERKOENIG_API_KEY"]
    return cfg


def resolve(path):
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


def load_bases(cfg):
    """Feste Orte ("Bases") aus bases.json; ohne Datei gilt der Ort aus config.ini."""
    try:
        with open(resolve("bases.json"), encoding="utf-8") as fh:
            bases = json.load(fh)
    except FileNotFoundError:
        bases = [{"id": "A", "name": "Base", "place": "Uhingen", "lat": float(cfg["api"]["lat"]),
                  "lng": float(cfg["api"]["lng"]), "radius_km": float(cfg["api"]["radius_km"])}]
    for b in bases:
        b["radius_km"] = min(float(b["radius_km"]), 25.0)  # API-Maximum: 25 km
    return bases


def distance_km(lat1, lng1, lat2, lng2):
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lng2 - lng1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def base_dist(base, info):
    if info.get("lat") is None or info.get("lng") is None:
        return None
    return distance_km(base["lat"], base["lng"], info["lat"], info["lng"])


# --------------------------------------------------------------------------- Speicherung (CSV)

CSV_FIELDS = ["ts", "station_id", "e5", "e10", "diesel", "is_open"]
KEEP_MONTHS = 3     # so viele Monate (laufender mitgezählt) bleiben unkomprimiert


def _data_path(path):
    """Pfad einer Monatsdatei: unkomprimiert oder (abgeschlossener Monat) als .gz; None, wenn keine da ist."""
    if os.path.exists(path):
        return path
    return path + ".gz" if os.path.exists(path + ".gz") else None


def _open_text(path):
    return gzip.open(path, "rt", encoding="utf-8", newline="") if path.endswith(".gz") else open(path, newline="", encoding="utf-8")


class Store:
    """Preisdaten unter data/: Änderungsprotokoll, Abrufzeitpunkte, Stammdaten, Öffnungszeiten."""

    def __init__(self, cfg):
        self.dir = resolve(cfg["storage"]["data"])
        os.makedirs(self.dir, exist_ok=True)
        self.stations_file = os.path.join(self.dir, "stations.json")
        self.hours_file = os.path.join(self.dir, "opening_times.json")

    def hours(self):
        try:
            with open(self.hours_file, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}

    def save_hours(self, hours):
        with open(self.hours_file, "w", encoding="utf-8") as fh:
            json.dump(hours, fh, ensure_ascii=False, indent=1, sort_keys=True)

    def stations(self):
        try:
            with open(self.stations_file, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}

    # Gespeichert wird ein Änderungsprotokoll: changes-YYYY-MM.csv enthält eine Zeile nur,
    # wenn sich bei einer Tankstelle Preis oder Öffnungsstatus geändert hat (erste Zeilen des
    # Monats: kompletter Stand). polls-YYYY-MM.txt listet die Zeitpunkte aller Abrufe.
    # Ältere prices-YYYY-MM.csv (vollständige Stände je Abruf) werden weiterhin gelesen.
    # Monate vor den letzten drei liegen als .gz vor (compress_closed_months, läuft nach dem Abruf);
    # gelesen werden beide Formen.

    def _state(self):
        try:
            with open(os.path.join(self.dir, "state.json"), encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {"month": None, "s": {}}

    def save_snapshot(self, ts, stations, utc=None):
        """Speichert einen Abruf (Liste von Tankerkönig-Station-Dicts) zum Zeitpunkt ts (Berliner Ortszeit);
        utc = echter Abrufzeitpunkt, für den Mindestabstand (eindeutig auch am Ende der Sommerzeit)."""
        ts_s = ts.strftime("%Y-%m-%dT%H:%M:00")
        month = f"{ts:%Y-%m}"
        known = self.stations()
        before = json.dumps(known, ensure_ascii=False, indent=1, sort_keys=True)
        cur = {}
        for s in stations:
            known[s["id"]] = {
                "name": s.get("name"), "brand": s.get("brand"), "street": s.get("street"),
                "house_number": s.get("houseNumber"), "post_code": str(s.get("postCode") or ""),
                "place": s.get("place"), "lat": s.get("lat"), "lng": s.get("lng"),
                # nur das Datum: sonst ändert jeder Abruf die ganze Datei, und das Repository wächst
                # allein dadurch um rund 7 MB im Monat (gemessen Nov. 2026)
                "dist_km": s.get("dist"), "last_seen": f"{ts:%Y-%m-%d}",
            }
            p = {f: _price(s.get(f)) for f in FUELS}
            cur[s["id"]] = ["" if p[f] is None else f"{p[f]:.3f}" for f in FUELS] + [1 if s.get("isOpen") else 0]
        state = self._state()
        for sid in state["s"]:          # nicht mehr gemeldet -> als geschlossen vermerken
            cur.setdefault(sid, ["", "", "", 0])
        path = os.path.join(self.dir, f"changes-{month}.csv")
        full = state["month"] != month or not os.path.exists(path)
        rows = [[ts_s, sid] + v for sid, v in sorted(cur.items()) if full or state["s"].get(sid) != v]
        with open(path, "a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if full and fh.tell() == 0:
                w.writerow(CSV_FIELDS)
            w.writerows(rows)
        with open(os.path.join(self.dir, f"polls-{month}.txt"), "a", encoding="utf-8") as fh:
            fh.write(ts_s + "\n")
        with open(os.path.join(self.dir, "state.json"), "w", encoding="utf-8") as fh:
            json.dump({"month": month, "ts": ts_s, **({"utc": utc.isoformat(timespec="seconds")} if utc else {}), "s": cur},
                      fh, separators=(",", ":"))
        after = json.dumps(known, ensure_ascii=False, indent=1, sort_keys=True)
        if after != before:             # Stammdaten nur schreiben, wenn sich etwas geändert hat
            with open(self.stations_file, "w", encoding="utf-8") as fh:
                fh.write(after)
        return len(rows)

    def compress_closed_months(self, current=None, keep=KEEP_MONTHS):
        """Monate vor den letzten `keep` Monaten (laufender Monat mitgezählt) als .gz ablegen: etwa 85 %
        kleiner, gelesen wird beides. Im Dezember bleiben also Dezember, November und Oktober unverändert,
        September und älter werden komprimiert. Gleicher Inhalt ergibt dieselben Bytes (feste Zeit im
        gzip-Kopf). Gibt die komprimierten Dateien zurück."""
        current = current or self._state().get("month") or f"{datetime.now():%Y-%m}"
        y, m0 = map(int, current.split("-"))
        k = y * 12 + m0 - 1 - (keep - 1)
        oldest_kept = f"{k // 12:04d}-{k % 12 + 1:02d}"
        done = []
        for path in sorted(glob.glob(os.path.join(self.dir, "*-[0-9][0-9][0-9][0-9]-[0-9][0-9].*"))):
            m = re.search(r"/(changes|polls|prices)-(\d{4}-\d{2})\.(csv|txt)$", path)
            if not m or m.group(2) >= oldest_kept:
                continue
            with open(path, "rb") as fh:
                raw = fh.read()
            tmp = path + ".gz.tmp"
            with open(tmp, "wb") as fh, gzip.GzipFile(filename=os.path.basename(path), mode="wb", fileobj=fh, mtime=0, compresslevel=9) as gz:
                gz.write(raw)
            with gzip.open(tmp, "rb") as fh:
                if fh.read() != raw:    # Gegenprobe, bevor das Original gelöscht wird
                    os.remove(tmp)
                    raise RuntimeError(f"Komprimieren von {path} fehlgeschlagen")
            os.replace(tmp, path + ".gz")
            os.remove(path)
            done.append(os.path.basename(path))
        return done

    def _months(self, start, end):
        months = set()
        for path in glob.glob(os.path.join(self.dir, "*-[0-9][0-9][0-9][0-9]-[0-9][0-9].*")):
            m = re.search(r"(\d{4}-\d{2})\.(csv|txt)(\.gz)?$", path)
            if m and not (start and m.group(1) < f"{start:%Y-%m}" or end and m.group(1) > f"{end:%Y-%m}"):
                months.add(m.group(1))
        return sorted(months)

    def _events(self, start, end):
        """Alle gespeicherten Stände (Ereignisse) und Abrufzeitpunkte der betroffenen Monate."""
        events, polls = [], set()
        for month in self._months(start, end):
            for name in (f"prices-{month}.csv", f"changes-{month}.csv"):
                path = _data_path(os.path.join(self.dir, name))
                if not path:
                    continue
                legacy = name.startswith("prices")
                with _open_text(path) as fh:
                    for r in csv.reader(fh):
                        if r[0] == "ts":
                            continue
                        ts = datetime.fromisoformat(r[0])
                        events.append((ts, r[1], tuple(float(x) if x else None for x in r[2:5]), r[5] == "1"))
                        if legacy:
                            polls.add(ts)
            pp = _data_path(os.path.join(self.dir, f"polls-{month}.txt"))
            if pp:
                with _open_text(pp) as fh:
                    polls.update(datetime.fromisoformat(x.strip()) for x in fh if x.strip())
        events.sort(key=lambda e: e[0])
        return events, sorted(polls)

    def rows(self, start=None, end=None):
        """Stündliche Stände im Zeitraum [start, end): je Stunde der erste Abruf, für jede
        Tankstelle der zu diesem Zeitpunkt gültige Preis."""
        events, polls = self._events(start, end)
        sample, seen = [], set()
        for t in polls:
            hour = t.replace(minute=0, second=0)
            if hour not in seen:
                seen.add(hour)
                sample.append(t)
        out, state, i = [], {}, 0
        for t in sample:
            while i < len(events) and events[i][0] <= t:
                state[events[i][1]] = events[i][2:]
                i += 1
            if (start and t < start) or (end and t >= end):
                continue
            for sid, (prices, is_open) in state.items():
                row = {"ts": t, "sid": sid, "is_open": is_open}
                row.update(zip(FUELS, prices))
                out.append(row)
        return out

    def changes(self, start=None, end=None):
        """Preisänderungen (Schätzzeitpunkt, sid, Sorte, alt, neu, von, bis) im Zeitraum, nur zwischen
        zwei Abrufen, bei denen die Tankstelle geöffnet war. Die Änderung geschah irgendwann zwischen
        vorherigem Abruf (von) und entdeckendem Abruf (bis); Schätzzeitpunkt = Mitte."""
        events, polls = self._events(start, end)
        state, out = {}, []
        for ts, sid, prices, is_open in events:
            old = state.get(sid)
            if old and old[1] and is_open and not (start and ts < start or end and ts >= end):
                i = bisect.bisect_left(polls, ts)
                prev = polls[i - 1] if i > 0 else None
                est = ts - (ts - prev) / 2 if prev and ts - prev <= timedelta(hours=2) else ts
                for f, a, b in zip(FUELS, old[0], prices):
                    if a is not None and b is not None and abs(a - b) > 1e-9:
                        out.append((est, sid, f, a, b, prev if est != ts else ts, ts))
            state[sid] = (prices, is_open)
        return out


BRAND_FIX = {"ARAL": "Aral", "ESSO": "Esso", "AVIA": "Avia", "AVIA XPRESS": "Avia XPress",
             "AGIP ENI": "Eni", "TS AM E-CENTER": "Tankstelle am E-Center"}
PLACE_FIX = {"goeppingen": "Göppingen", "ebersbach a. d. f.": "Ebersbach a. d. Fils"}


def _tidy(text):
    """GROSSSCHRIFT -> Normalschrift, 'Strasse' -> 'Straße'."""
    text = (text or "").strip()
    if sum(c.isupper() for c in text) > max(3, sum(c.islower() for c in text)):
        text = text.title()
    return re.sub(r"(?i)strasse\b", lambda m: "Straße" if m.group()[0] == "S" else "straße", text)


def nice_station(info):
    """Einheitliche Schreibweise für Marke, Straße und Ort (Rohdaten bleiben unverändert)."""
    info = info or {}
    brand = (info.get("brand") or info.get("name") or "Tankstelle").strip()
    if brand.lower().startswith("freie tankstelle"):
        brand = "Freie Tankstelle"
    brand = BRAND_FIX.get(brand.upper(), brand)
    house = re.sub(r"\s*\([^)]*$", "", (info.get("house_number") or "").strip())
    street = " ".join(x for x in (_tidy(info.get("street")), house) if x)
    place = _tidy(info.get("place"))
    place = PLACE_FIX.get(place.lower(), place)
    return {"brand": brand, "street": street, "place": place}


def station_label(st):
    if not st:
        return "Unbekannte Tankstelle"
    n = nice_station(st)
    return f"{n['brand']} {n['street']}, {n['place']}".strip()


def _price(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


# --------------------------------------------------------------------------- Abruf

def _api_key(cfg):
    key = cfg["api"]["key"].strip()
    if not key:
        raise SystemExit(
            "Kein API-Key konfiguriert. Kostenlos registrieren unter "
            "https://onboarding.tankerkoenig.de/ und in config.ini eintragen "
            "oder TANKERKOENIG_API_KEY setzen.")
    return key


def _api_get(endpoint, params, retries=4):
    url = f"{API_BASE}/{endpoint}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "tankpreise-uhingen/1.0"})
    delay = 5
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            if not data.get("ok"):
                raise RuntimeError(data.get("message", "API meldet Fehler"))
            return data
        except Exception as e:  # Netzwerk- oder API-Fehler -> erneut versuchen
            log.warning("Abruf %s fehlgeschlagen (Versuch %d/%d): %s", endpoint, attempt, retries, e)
            if attempt == retries:
                raise
            time.sleep(delay)
            delay *= 2


LIST_PAUSE = 3   # Sekunden zwischen den Umkreis-Abfragen der Bases: keine Anfragen im Sekundentakt an Tankerkönig


def fetch(cfg, pause=LIST_PAUSE):
    """Ruft alle Bases ab; Tankstellen im Überlappungsbereich zählen nur einmal."""
    merged = {}
    for i, b in enumerate(load_bases(cfg)):
        if i:
            time.sleep(pause)
        params = {"lat": b["lat"], "lng": b["lng"], "rad": b["radius_km"],
                  "sort": "dist", "type": "all", "apikey": _api_key(cfg)}
        for s in _api_get("list.php", params).get("stations", []):
            merged.setdefault(s["id"], s)
    return list(merged.values())


# --------------------------------------------------------------------------- Öffnungszeiten

HOURS_MAX_AGE = timedelta(days=7)   # Öffnungszeiten ändern sich selten
HOURS_PER_RUN = 2                   # Obergrenze an Detail-Abfragen pro Lauf
HOURS_RETRY = timedelta(hours=6)    # nach einem Fehlversuch frühestens so spät erneut

_DAY_TOKENS = [
    ("montag", 0), ("dienstag", 1), ("mittwoch", 2), ("donnerstag", 3), ("freitag", 4),
    ("samstag", 5), ("sonnabend", 5), ("sonntag", 6), ("sonn", 6),
    ("mo", 0), ("di", 1), ("mi", 2), ("do", 3), ("fr", 4), ("sa", 5), ("so", 6),
]


def parse_days(text):
    """'Mo-Fr' -> [0..4], 'Sa, So' -> [5, 6], 'täglich' -> alle. None, wenn unklar."""
    t = (text or "").lower().replace("ä", "ae")
    if "taeglich" in t or "durchgehend" in t or "mo-so" in t.replace(" ", "").replace(".", ""):
        days = set(range(7))
        if "aus" in t and "sonn" in t:      # "täglich ausser Sonn- und Feiertagen"
            days.discard(6)
        return sorted(days)
    if "werktag" in t:
        return list(range(6))
    found = []  # (position, tag)
    for word, day in _DAY_TOKENS:
        for m in re.finditer(rf"\b{word}", t):
            if not any(a <= m.start() < b for a, b, _ in found):
                found.append((m.start(), m.start() + len(word), day))
    if not found:
        return None
    found.sort()
    days = set()
    for i, (a, b, d) in enumerate(found):
        days.add(d)
        # "Mo-Fr" / "Mo bis Fr": alle Tage dazwischen ergänzen
        if i + 1 < len(found) and re.fullmatch(r"[\s.]*(-|–|bis)[\s.]*", t[b:found[i + 1][0]]):
            nxt = found[i + 1][2]
            k = d
            while k != nxt:
                days.add(k)
                k = (k + 1) % 7
    return sorted(days)


def _hhmm(t):
    return (t or "")[:5]


def normalize_hours(st):
    """Tankerkönig-Detaildaten -> kompaktes Format für App und Speicherung."""
    slots = []
    for o in st.get("openingTimes") or []:
        slots.append({"text": (o.get("text") or "").strip(), "start": _hhmm(o.get("start")),
                      "end": _hhmm(o.get("end")), "days": parse_days(o.get("text"))})
    return {"wholeDay": bool(st.get("wholeDay")), "slots": slots,
            "overrides": [str(x) for x in (st.get("overrides") or [])][:5]}


def update_opening_times(cfg, store, station_ids, now=None):
    """Holt Öffnungszeiten für neue Tankstellen und frischt alte wöchentlich auf.
    Ein Fehlversuch wird mit Zeitpunkt vermerkt ("tried"): Die Tankstelle kommt frühestens nach
    HOURS_RETRY wieder dran und stellt sich hinten an – eine dauerhaft fehlerhafte Tankstelle
    blockiert so nicht mehr alle anderen."""
    now = now or datetime.now()
    hours = store.hours()
    ts = lambda sid, k: hours.get(sid, {}).get(k, "")
    due = [sid for sid in station_ids
           if (not ts(sid, "fetched") or now - datetime.fromisoformat(ts(sid, "fetched")) > HOURS_MAX_AGE)
           and (not ts(sid, "tried") or now - datetime.fromisoformat(ts(sid, "tried")) > HOURS_RETRY)]
    # Älteste zuerst (auch der letzte Fehlversuch zählt), damit sich die Abfragen über die Woche verteilen
    due.sort(key=lambda sid: max(ts(sid, "fetched"), ts(sid, "tried")))
    done, changed = 0, False
    for sid in due[:HOURS_PER_RUN]:
        time.sleep(10)                    # Abstand zu den Umkreisabfragen und zwischen den Detail-Abfragen
        try:
            st = _api_get("detail.php", {"id": sid, "apikey": _api_key(cfg)}, retries=1).get("station") or {}
        except Exception as e:
            # Kein zweiter Versuch und Abbruch für diesen Lauf: lieber später erneut,
            # als Tankerkönig mit Anfragen zu überhäufen
            log.warning("Öffnungszeiten: Abbruch nach Fehler bei %s: %s", sid, e)
            hours[sid] = {**hours.get(sid, {}), "tried": now.isoformat(timespec="minutes")}
            changed = True
            _api_status(store, detail_error=str(e)[:300], station=sid, fetched_this_run=done)
            break
        hours[sid] = {"fetched": now.isoformat(timespec="minutes"), **normalize_hours(st)}
        done += 1
        changed = True
    if changed:
        store.save_hours(hours)
    if done:
        log.info("Öffnungszeiten für %d Tankstellen aktualisiert.", done)


MIN_INTERVAL = timedelta(minutes=5)   # Tankerkönig: höchstens ein Abruf alle 5 Minuten


def _api_status(store, **info):
    with open(os.path.join(store.dir, "api_status.json"), "w", encoding="utf-8") as fh:
        json.dump({"ts": datetime.now().isoformat(timespec="minutes"), **info}, fh, ensure_ascii=False, indent=1)


BERLIN = ZoneInfo("Europe/Berlin")


def _real_age(last, now):
    """Abstand zweier Berliner Ortszeiten. Normalerweise einfach die Differenz; liegt `last` scheinbar
    nach `now`, wurde die Uhr zurückgestellt (Ende der Sommerzeit): `now` ist dann die zweite, `last`
    die erste 2-Uhr-Stunde, und gerechnet wird über UTC."""
    age = now - last
    if age >= timedelta(0):
        return age
    a = last.replace(tzinfo=BERLIN, fold=0).astimezone(timezone.utc)
    b = now.replace(tzinfo=BERLIN, fold=1).astimezone(timezone.utc)
    return b - a


def _gh_output(**kv):
    """Ergebnis an den GitHub-Ablauf melden (nur dort gesetzt)."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            for k, v in kv.items():
                fh.write(f"{k}={v}\n")


def cmd_fetch(cfg, min_interval=MIN_INTERVAL, now_utc=None):
    """Ruft ab, außer der letzte Abruf ist jünger als min_interval. Gibt zurück, ob abgerufen wurde.
    Gestartet wird etwa alle 15 Minuten (cron-job.org, der Zeitplan von GitHub als Rückfall, der Knopf
    in der App). Läufe aus dem GitHub-Zeitplan rufen frühestens 10, alle anderen 5 Minuten nach dem
    letzten Abruf ab: So fängt ein verspäteter Lauf einen ausgelassenen auf, ohne doppelt abzurufen.
    Der Abstand wird über die echte Zeit (UTC, in state.json) bestimmt. Die Daten tragen Berliner
    Ortszeit; am Ende der Sommerzeit kommt 2–3 Uhr zweimal – der Abruf wird dann kurz nach dem letzten
    gespeichert, damit die Reihenfolge der Daten stimmt (statt eine Stunde lang gar nicht abzurufen)."""
    store = Store(cfg)
    now_utc = now_utc or datetime.now(timezone.utc)
    now = now_utc.astimezone(BERLIN).replace(tzinfo=None)
    state = store._state()
    last = state.get("ts")
    last_t = datetime.fromisoformat(last) if last else None
    min_interval = max(min_interval, MIN_INTERVAL)
    if state.get("utc"):
        age = now_utc - datetime.fromisoformat(state["utc"])
    else:                                 # ältere state.json ohne UTC-Zeit
        age = _real_age(last_t, now) if last_t else None
    if age is not None and age < min_interval - timedelta(seconds=30):
        log.info("Letzter Abruf um %s liegt weniger als %d Minuten zurück – übersprungen.",
                 last[11:16], min_interval.total_seconds() // 60)
        _gh_output(fetched="false")
        return False
    ts = now if not last_t or now.replace(second=0, microsecond=0) > last_t else last_t + timedelta(minutes=1)
    try:
        stations = fetch(cfg)
    except Exception as e:
        _api_status(store, list_error=str(e)[:300])
        raise
    n = store.save_snapshot(ts, stations, utc=now_utc)
    log.info("%d Tankstellen gespeichert.", n)
    try:                                 # einmal im Monat: den Monat vor den letzten drei verkleinern
        if done := store.compress_closed_months():
            log.info("Komprimiert: %s", ", ".join(done))
    except Exception as e:
        log.warning("Komprimieren übersprungen: %s", e)
    # Fehler bei den Öffnungszeiten dürfen den Preisabruf nie scheitern lassen
    try:
        update_opening_times(cfg, store, [s["id"] for s in stations])
    except Exception as e:
        log.warning("Öffnungszeiten übersprungen: %s", e)
    _gh_output(fetched="true")
    return True


# --------------------------------------------------------------------------- Auswertung

def load_week(store, start, end, base=None, rows=None, st=None):
    """Preiszeilen im Zeitraum; mit base nur Tankstellen im Umkreis dieser Base. rows/st: schon gelesene
    Zeilen (store.rows(start, end)) und Stammdaten, damit mehrere Bases die Rohdaten nur einmal lesen."""
    st = store.stations() if st is None else st
    out = []
    for r in store.rows(start, end) if rows is None else rows:
        info = st.get(r["sid"], {})
        d = base_dist(base, info) if base else info.get("dist_km")
        if base and (d is None or d > base["radius_km"] + 0.05):
            continue
        out.append(dict(r, dist=d, label=station_label(info)))
    return out


def analyse(rows):
    """Berechnet alle Kennzahlen je Kraftstoff."""
    res = {}
    for f in FUELS:
        vals = [r for r in rows if r[f] is not None]
        if not vals:
            continue
        prices = [r[f] for r in vals]

        by_station = defaultdict(list)
        by_hour = defaultdict(list)
        by_wd = defaultdict(list)
        by_day = defaultdict(list)
        ts_mean = defaultdict(list)
        for r in vals:
            by_station[r["sid"]].append(r)
            by_day[r["ts"].date()].append(r[f])
            ts_mean[r["ts"]].append(r[f])

        # Tageszeit/Wochentag relativ zum jeweiligen Tagesmittel der Station bewerten,
        # damit Stationen mit generell hohem Preisniveau das Ergebnis nicht verzerren.
        st_day_mean = {}
        for sid, rs in by_station.items():
            d = defaultdict(list)
            for r in rs:
                d[r["ts"].date()].append(r[f])
            st_day_mean[sid] = {k: statistics.mean(v) for k, v in d.items()}
        st_mean = {sid: statistics.mean(r[f] for r in rs) for sid, rs in by_station.items()}
        for r in vals:
            by_hour[r["ts"].hour].append(r[f] - st_day_mean[r["sid"]][r["ts"].date()])
            by_wd[r["ts"].weekday()].append(r[f] - st_mean[r["sid"]])

        stations = []
        for sid, rs in by_station.items():
            ps = [r[f] for r in rs]
            changes = sum(1 for a, b in zip(ps, ps[1:]) if abs(a - b) > 1e-9)
            stations.append({
                "sid": sid, "label": rs[0]["label"], "dist": rs[0]["dist"],
                "mean": statistics.mean(ps), "min": min(ps), "max": max(ps),
                "n": len(ps), "changes": changes,
            })
        stations.sort(key=lambda s: s["mean"])

        cheapest = min(vals, key=lambda r: r[f])
        priciest = max(vals, key=lambda r: r[f])
        hour_avg = {h: statistics.mean(v) for h, v in sorted(by_hour.items())}
        wd_avg = {w: statistics.mean(v) for w, v in sorted(by_wd.items())}

        res[f] = {
            "mean": statistics.mean(prices),
            "median": statistics.median(prices),
            "min": cheapest[f], "min_at": cheapest["ts"], "min_station": cheapest["label"],
            "max": priciest[f], "max_at": priciest["ts"], "max_station": priciest["label"],
            "stations": stations,
            "hour_avg": hour_avg,
            "best_hour": min(hour_avg, key=hour_avg.get),
            "worst_hour": max(hour_avg, key=hour_avg.get),
            "wd_avg": wd_avg,
            "best_wd": min(wd_avg, key=wd_avg.get) if len(wd_avg) > 1 else None,
            "day_avg": {d: statistics.mean(v) for d, v in sorted(by_day.items())},
            "series": [(t, statistics.mean(v)) for t, v in sorted(ts_mean.items())],
            "n": len(prices),
        }
    return res


def analyse_changes(changes, days):
    """Preisänderungen je Sorte: Anzahl Erhöhungen/Senkungen je Stunde, häufigste Viertelstunden
    für Erhöhungen bzw. Senkungen und mittlere Höhe (avg_up/avg_down, in €)."""
    res = {}
    for f in FUELS:
        ev = [(c[0], c[4] - c[3]) for c in changes if c[2] == f]
        if not ev:
            continue
        up_h, down_h = [0] * 24, [0] * 24
        up_q, down_q = defaultdict(int), defaultdict(int)
        for ts, d in ev:
            q = ts.hour * 4 + ts.minute // 15
            if d > 0:
                up_h[ts.hour] += 1; up_q[q] += 1
            else:
                down_h[ts.hour] += 1; down_q[q] += 1
        stations = len({c[1] for c in changes if c[2] == f})
        res[f] = {"up_h": up_h, "down_h": down_h, "n": len(ev),
                  "per_day": len(ev) / max(stations, 1) / max(days, 1),
                  "top_up": sorted(up_q, key=up_q.get, reverse=True)[:3],
                  "top_down": sorted(down_q, key=down_q.get, reverse=True)[:3],
                  "avg_up": statistics.mean([d for _, d in ev if d > 0] or [0]),
                  "avg_down": statistics.mean([d for _, d in ev if d < 0] or [0])}
    return res


def qlabel(q):
    """Viertelstunde des Tages -> '12:00–12:15'."""
    a = q * 15
    return f"{a // 60:02d}:{a % 60:02d}–{(a + 15) // 60 % 24:02d}:{(a + 15) % 60:02d}"


def svg_updown(up, down, width=720, height=200):
    """Erhöhungen (rot, nach oben) und Senkungen (grün, nach unten) je Stunde."""
    pad_l, pad_r, pad_t, pad_b = 40, 12, 12, 24
    m = max(up + down) or 1
    zero = pad_t + (height - pad_t - pad_b) / 2
    sc = (height - pad_t - pad_b) / 2 / m
    bw = (width - pad_l - pad_r) / 24
    parts = [f'<line x1="{pad_l}" x2="{width - pad_r}" y1="{zero}" y2="{zero}" class="axis"/>',
             f'<text x="{pad_l - 6}" y="{pad_t + 8}" text-anchor="end">↑{m}</text>',
             f'<text x="{pad_l - 6}" y="{height - pad_b}" text-anchor="end">↓{m}</text>']
    for h in range(24):
        x = pad_l + h * bw + bw * 0.15
        if up[h]:
            parts.append(f'<rect x="{x:.1f}" y="{zero - up[h] * sc:.1f}" width="{bw * .7:.1f}" height="{up[h] * sc:.1f}" class="up"><title>{h} Uhr: {up[h]} Erhöhungen</title></rect>')
        if down[h]:
            parts.append(f'<rect x="{x:.1f}" y="{zero:.1f}" width="{bw * .7:.1f}" height="{down[h] * sc:.1f}" class="down"><title>{h} Uhr: {down[h]} Senkungen</title></rect>')
        if h % 3 == 0:
            parts.append(f'<text x="{x + bw * .35:.1f}" y="{height - 6}" text-anchor="middle">{h}</text>')
    return f'<svg viewBox="0 0 {width} {height}" class="chart">{"".join(parts)}</svg>'


# --------------------------------------------------------------------------- Report-Ausgabe

def eur(v, sign=False):
    # Anzeige in den Reports: immer auf zwei Nachkommastellen gerundet (Rohdaten bleiben genau)
    if v is None:
        return "–"
    d = Decimal(str(round(v, 6))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)   # 2,035 → 2,04
    s = f"{d:+.2f}" if sign else f"{d:.2f}"
    return s.replace(".", ",") + " €"


def ct(v):
    return f"{v * 100:+.1f} ct".replace(".", ",")


def svg_line(series, width=720, height=220):
    if len(series) < 2:
        return "<p><em>Zu wenige Datenpunkte für einen Verlauf.</em></p>"
    pad_l, pad_r, pad_t, pad_b = 52, 12, 12, 28
    t0, t1 = series[0][0].timestamp(), series[-1][0].timestamp()
    vs = [v for _, v in series]
    lo, hi = min(vs), max(vs)
    if hi - lo < 0.01:
        lo, hi = lo - 0.005, hi + 0.005
    X = lambda t: pad_l + (t.timestamp() - t0) / (t1 - t0 or 1) * (width - pad_l - pad_r)
    Y = lambda v: pad_t + (hi - v) / (hi - lo) * (height - pad_t - pad_b)
    pts = " ".join(f"{X(t):.1f},{Y(v):.1f}" for t, v in series)
    grid = []
    for i in range(5):
        v = lo + (hi - lo) * i / 4
        y = Y(v)
        grid.append(f'<line x1="{pad_l}" x2="{width - pad_r}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/>'
                    f'<text x="{pad_l - 6}" y="{y + 4:.1f}" text-anchor="end">{eur(v)}</text>')
    day = series[0][0].replace(hour=0, minute=0, second=0)
    while day <= series[-1][0]:
        if day >= series[0][0]:
            x = X(day)
            grid.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{pad_t}" y2="{height - pad_b}" class="grid"/>'
                        f'<text x="{x + 3:.1f}" y="{height - 10}">{WEEKDAYS[day.weekday()]} {day:%d.%m.}</text>')
        day += timedelta(days=1)
    return (f'<svg viewBox="0 0 {width} {height}" class="chart">{"".join(grid)}'
            f'<polyline points="{pts}" class="line"/></svg>')


def svg_bars(values, labels, width=720, height=200):
    """Balken für Abweichungen (positiv = teurer, negativ = günstiger)."""
    if not values:
        return ""
    pad_l, pad_r, pad_t, pad_b = 52, 12, 12, 24
    m = max(abs(v) for v in values) or 0.001
    zero = pad_t + (height - pad_t - pad_b) / 2
    scale = (height - pad_t - pad_b) / 2 / m
    bw = (width - pad_l - pad_r) / len(values)
    parts = [f'<line x1="{pad_l}" x2="{width - pad_r}" y1="{zero}" y2="{zero}" class="axis"/>',
             f'<text x="{pad_l - 6}" y="{pad_t + 8}" text-anchor="end">{ct(m)}</text>',
             f'<text x="{pad_l - 6}" y="{height - pad_b}" text-anchor="end">{ct(-m)}</text>']
    vmin = min(values)
    for i, (v, lab) in enumerate(zip(values, labels)):
        x = pad_l + i * bw + bw * 0.15
        h = abs(v) * scale
        y = zero - h if v > 0 else zero
        cls = "best" if v == vmin else ("up" if v > 0 else "down")
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw * 0.7:.1f}" height="{max(h, 0.5):.1f}" '
                     f'class="{cls}"><title>{lab}: {ct(v)}</title></rect>'
                     f'<text x="{x + bw * 0.35:.1f}" y="{height - 6}" text-anchor="middle">{lab}</text>')
    return f'<svg viewBox="0 0 {width} {height}" class="chart">{"".join(parts)}</svg>'


CSS = """
:root{--bg:#f2f2f7;--fg:#1c1c1e;--muted:#6e6e73;--card:#fff;--line:#e5e5ea;--grid:#e1e0d9;--axis:#c3c2b7;
  --lo:#2a78d6;--hi:#e34948;--acc:#8a5b00}
@media (prefers-color-scheme:dark){:root{--bg:#000;--fg:#f2f2f7;--muted:#98989f;--card:#1c1c1e;--line:#2c2c2e;--grid:#2c2c2a;--axis:#383835;
  --lo:#3987e5;--hi:#e66767;--acc:#f5b800}}
body{background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,system-ui,sans-serif;max-width:920px;margin:0 auto;padding:16px;-webkit-font-smoothing:antialiased}
h1{margin-bottom:0;letter-spacing:-.02em} h2{letter-spacing:-.01em} .sub{color:var(--muted);margin-top:4px}
section{background:var(--card);border-radius:18px;padding:16px;margin:20px 0}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
.kpi b{display:block;font-size:22px;letter-spacing:-.02em} .kpi span{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse;font-size:14px} th,td{padding:4px 6px;border-bottom:1px solid var(--line);text-align:left}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.chart{width:100%;height:auto} .chart text{fill:var(--muted);font-size:11px}
.grid{stroke:var(--grid);stroke-width:1} .axis{stroke:var(--axis)}
.line{fill:none;stroke:var(--lo);stroke-width:2;stroke-linejoin:round}
.up{fill:var(--hi)} .down{fill:var(--lo)} .best{fill:var(--lo)}
.good{color:var(--fg)} .bad{color:var(--fg)}
.tablewrap{overflow-x:auto}
.fazit{box-shadow:inset 4px 0 0 #f2b300} .fazit h2{margin-top:0} .fazit ul{margin:0;padding-left:20px} .fazit li{margin:4px 0}
.fz-hoch{display:none} html.hoch .fz-schw{display:none} html.hoch .fz-hoch{display:block}
"""


def _ctn(v):
    """0.012 -> '1,2 ct' (ohne Vorzeichen)."""
    return f"{abs(v) * 100:.1f} ct".replace(".", ",")


def _und(items, und):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" {und} " + items[-1]


def _brezel(e):
    """Ersparnis in Euro, in Brezeln ausgedrückt."""
    return ("des langt für a Vesper" if e >= 8 else "des langt für zwoi Butterbrezla ond en Kaffee" if e >= 4
            else "des isch a Butterbrezel" if e >= 1.8 else "Kleinvieh macht au Mischt")


def fazit(res, prev, chg):
    """Kurzes Wochenfazit in zwei Fassungen: (schwäbisch, hochdeutsch), je eine Liste von Sätzen.
    Die App zeigt die Fassung passend zum Schalter „Auf Schwäbisch“."""
    sw, hd = [], []
    fuels = list(res)

    # Entwicklung gegenüber der Vorwoche, gruppiert nach Richtung
    moves = {"down": [], "up": [], "same": []}
    for f in fuels:
        p = prev.get(f)
        if p:
            d = res[f]["mean"] - p["mean"]
            k = "same" if abs(d) < 0.0005 else "down" if d < 0 else "up"
            moves[k].append(FUEL_NAMES[f] + ("" if k == "same" else f" ({'−' if d < 0 else '+'}{_ctn(d)})"))
    if any(moves.values()):
        ps, ph = [], []
        for k, ws, wh in (("down", "billiger worda", "günstiger geworden"), ("up", "deirer worda", "teurer geworden"),
                          ("same", "gleich blieba", "gleich geblieben")):
            if moves[k]:
                one = len(moves[k]) == 1
                ps.append(f"{_und(moves[k], 'ond')} {'isch' if one else 'sind'} {ws}")
                ph.append(f"{_und(moves[k], 'und')} {'ist' if one else 'sind'} {wh}")
        sw.append(_satz("Im Vergleich zur Vorwoch", ps))
        hd.append(_satz("Im Vergleich zur Vorwoche", ph))
    else:
        sw.append("Für en Vergleich mit dr Vorwoch hen mr no z'wenig Daten.")
        hd.append("Für einen Vergleich mit der Vorwoche fehlen noch Daten.")

    timed = [f for f in fuels if len(res[f]["day_avg"]) > 1]
    if timed:
        # Günstigste Uhrzeit, Sorten mit gleicher Stunde zusammengefasst
        by_best = defaultdict(list)
        for f in timed:
            by_best[res[f]["best_hour"]].append(FUEL_NAMES[f])
        worst = {res[f]["worst_hour"] for f in timed}
        if len(by_best) == 1:
            bh = next(iter(by_best))
            ws = f", am deirschde zwischa {next(iter(worst))} ond {next(iter(worst)) + 1} Uhr" if len(worst) == 1 else ""
            wh = f", am teuersten zwischen {next(iter(worst))} und {next(iter(worst)) + 1} Uhr" if len(worst) == 1 else ""
            sw.append(f"Am billigschde war's zwischa {bh} ond {bh + 1} Uhr{ws}.")
            hd.append(f"Am günstigsten war es zwischen {bh} und {bh + 1} Uhr{wh}.")
        else:
            sw.append("Am billigschde war's " + ", ".join(
                f"bei {_und(n, 'ond')} zwischa {h} ond {h + 1} Uhr" for h, n in by_best.items()) + ".")
            hd.append("Am günstigsten war es " + ", ".join(
                f"bei {_und(n, 'und')} zwischen {h} und {h + 1} Uhr" for h, n in by_best.items()) + ".")

        # Was die richtige Uhrzeit bei einer Tankfüllung bringt
        spread = max(res[f]["hour_avg"][res[f]["worst_hour"]] - res[f]["hour_avg"][res[f]["best_hour"]] for f in timed)
        e = spread * 50
        if e >= 0.5:
            eu = f"{e:.2f} €".replace(".", ",")
            sw.append(f"Wer uff d'Uhr guckt, spart bei 50 Liter bis zu {eu} – {_brezel(e)}.")
            hd.append(f"Wer auf die Uhrzeit achtet, spart bei 50 Litern bis zu {eu}.")

    # Günstigster Wochentag
    by_wd = defaultdict(list)
    for f in fuels:
        if res[f]["best_wd"] is not None:
            by_wd[res[f]["best_wd"]].append(FUEL_NAMES[f])
    if len(by_wd) == 1:
        w = next(iter(by_wd))
        sw.append(f"Dr billigschde Dag war dr {WD_SCHW[w]}.")
        hd.append(f"Günstigster Wochentag war der {WD_LONG[w]}.")
    elif by_wd:
        sw.append("Dr billigschde Dag war " + ", ".join(f"bei {_und(n, 'ond')} dr {WD_SCHW[w]}" for w, n in by_wd.items()) + ".")
        hd.append("Günstigster Wochentag war " + ", ".join(f"bei {_und(n, 'und')} der {WD_LONG[w]}" for w, n in by_wd.items()) + ".")

    # Günstigste Tankstelle im Schnitt
    by_st = defaultdict(list)
    for f in fuels:
        by_st[res[f]["stations"][0]["label"]].append(FUEL_NAMES[f])
    if len(by_st) == 1:
        lab = next(iter(by_st))
        sw.append(f"Im Schnitt am billigschde war {lab}.")
        hd.append(f"Im Schnitt am günstigsten war {lab}.")
    else:
        sw.append("Im Schnitt am billigschde war " + "; ".join(f"bei {_und(n, 'ond')} {l}" for l, n in by_st.items()) + ".")
        hd.append("Im Schnitt am günstigsten war " + "; ".join(f"bei {_und(n, 'und')} {l}" for l, n in by_st.items()) + ".")

    # Wann die Preise meist erhöht werden
    c = next((chg[f] for f in fuels if (chg or {}).get(f) and chg[f]["top_up"]), None)
    if c and c["n"] >= 5:
        ups = [qlabel(q) for q in sorted(c["top_up"][:2])]
        sw.append(f"Obacht: Nauf ganget d'Preis meischtens um {_und(ups, 'ond')} Uhr.")
        hd.append(f"Erhöht wurde meist um {_und(ups, 'und')} Uhr.")

    # Faustregel, wenn das Muster eindeutig ist
    if timed:
        bhs = {res[f]["best_hour"] for f in timed}
        whs = {res[f]["worst_hour"] for f in timed}
        if all(17 <= h <= 23 for h in bhs) and all(5 <= h <= 10 for h in whs):
            sw.append("Faustregel: Abends tanka – morgens d'Finger weg vo dr Zapfsäul.")
            hd.append("Faustregel: abends tanken, morgens lieber nicht.")
    return sw, hd


def _satz(anfang, teile):
    """'Im Vergleich zur Vorwoche' + ['X ist günstiger geworden', 'Y ist teurer geworden'] ->
    'Im Vergleich zur Vorwoche ist X günstiger geworden, Y ist teurer geworden.' (Verb an zweiter Stelle)."""
    first = teile[0]
    for verb in (" isch ", " sind ", " ist "):
        if verb in first:
            subj, rest = first.split(verb, 1)
            return f"{anfang}{verb}{subj} {rest}" + "".join(", " + t for t in teile[1:]) + "."
    return f"{anfang}: " + ", ".join(teile) + "."


def render_report(res, prev, start, end, base, chg=None):
    iy, iw, _ = start.isocalendar()   # ISO-Jahr: die Woche ab 31.12.2029 ist KW 1/2030
    title = f"Tankpreise {base['name']} ({base['place']}) – KW {iw}/{iy}"
    period = f"{start:%d.%m.%Y} – {(end - timedelta(seconds=1)):%d.%m.%Y}"
    area = f"Umkreis {base['radius_km']:g} km um {base['place']}"
    md = [f"# {title}", "", f"Zeitraum: {period} · {area}", ""]
    h = [f"<!doctype html><html lang='de'><head><meta charset='utf-8'>"
         f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
         f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>"
         f"<h1>{html.escape(title)}</h1><p class='sub'>Zeitraum: {period} · {html.escape(area)}</p>"]

    if not res:
        h.append("<p>Keine Daten im Zeitraum vorhanden.</p></body></html>")
        md.append("Keine Daten im Zeitraum vorhanden.")
        return "".join(h), "\n".join(md)

    fz_sw, fz_hd = fazit(res, prev, chg)
    for cls, head, items in (("fz-schw", "Fazit vo dr Woch", fz_sw), ("fz-hoch", "Fazit der Woche", fz_hd)):
        h.append(f"<section class='fazit {cls}'><h2>{head}</h2><ul>"
                 + "".join(f"<li>{html.escape(x)}</li>" for x in items) + "</ul></section>")
    md += ["## Fazit vo dr Woch", ""] + [f"- {x}" for x in fz_sw] + [""]

    for f, r in res.items():
        name = FUEL_NAMES[f]
        p = prev.get(f)
        trend = ""
        trend_md = ""
        if p:
            d = r["mean"] - p["mean"]
            cls = "bad" if d > 0 else "good"
            trend = f"<span class='{cls}'>{ct(d)} ggü. Vorwoche</span>"
            trend_md = f" ({ct(d)} ggü. Vorwoche)"
        best_st = r["stations"][0]
        hour_vals = [r["hour_avg"].get(hh) for hh in range(24)]
        hours_present = [hh for hh in range(24) if hour_vals[hh] is not None]

        h.append(f"<section><h2>{name}</h2><div class='kpis'>"
                 f"<div class='kpi'><b>{eur(r['mean'])}</b><span>Ø Preis {trend}</span></div>"
                 f"<div class='kpi'><b class='good'>{eur(r['min'])}</b><span>Tiefstpreis: "
                 f"{html.escape(r['min_station'])}, {WEEKDAYS[r['min_at'].weekday()]} {r['min_at']:%d.%m. %H:%M}</span></div>"
                 f"<div class='kpi'><b class='bad'>{eur(r['max'])}</b><span>Teuerster Preis: "
                 f"{html.escape(r['max_station'])}, {WEEKDAYS[r['max_at'].weekday()]} {r['max_at']:%d.%m. %H:%M}</span></div>"
                 f"<div class='kpi'><b>{r['best_hour']:02d}–{r['best_hour'] + 1:02d} Uhr</b>"
                 f"<span>Günstigste Tageszeit (Ø {ct(r['hour_avg'][r['best_hour']])} ggü. Tagesmittel)</span></div>"
                 f"</div>")
        h.append("<h3>Durchschnittspreis im Wochenverlauf</h3>" + svg_line(r["series"]))
        h.append("<h3>Abweichung nach Tageszeit</h3>"
                 + svg_bars([r["hour_avg"][hh] for hh in hours_present], [str(hh) for hh in hours_present]))
        if r["best_wd"] is not None:
            wds = sorted(r["wd_avg"])
            h.append("<h3>Abweichung nach Wochentag</h3>"
                     + svg_bars([r["wd_avg"][w] for w in wds], [WEEKDAYS[w] for w in wds], height=160))
        c, chg_md = (chg or {}).get(f), None
        if c:
            ups = ", ".join(qlabel(q) for q in c["top_up"]) or "–"
            downs = ", ".join(qlabel(q) for q in c["top_down"]) or "–"
            h.append(f"<h3>Wann ändern sich die Preise?</h3>{svg_updown(c['up_h'], c['down_h'])}"
                     f"<p class='sub'>{c['n']} Änderungen beobachtet (Ø {c['per_day']:.1f} je Tankstelle und Tag). "
                     f"Erhöhungen meist {ups} Uhr (Ø {ct(c['avg_up'])}), "
                     f"Senkungen meist {downs} Uhr (Ø {ct(c['avg_down'])}).</p>")
            chg_md = (f"- Preiserhöhungen meist: **{ups} Uhr**, Senkungen meist: {downs} Uhr "
                      f"({c['n']} Änderungen, Ø {c['per_day']:.1f} je Tankstelle und Tag)")
        h.append("<h3>Tankstellen-Ranking (nach Ø Preis)</h3><div class='tablewrap'><table><tr><th>#</th>"
                 "<th>Tankstelle</th><th class='n'>km</th><th class='n'>Ø</th><th class='n'>Min</th>"
                 "<th class='n'>Max</th><th class='n'>Änderungen*</th></tr>")
        for i, s in enumerate(r["stations"], 1):
            h.append(f"<tr><td>{i}</td><td>{html.escape(s['label'])}</td>"
                     f"<td class='n'>{(s['dist'] or 0):.1f}</td><td class='n'>{eur(s['mean'])}</td>"
                     f"<td class='n'>{eur(s['min'])}</td><td class='n'>{eur(s['max'])}</td>"
                     f"<td class='n'>{s['changes']}</td></tr>")
        h.append("</table></div><p class='sub'>* beobachtete Preisänderungen zwischen stündlichen "
                 "Abrufen (tatsächliche Anzahl ist meist höher).</p></section>")

        md += [f"## {name}", "",
               f"- Ø Preis: **{eur(r['mean'])}**{trend_md}, Median {eur(r['median'])}",
               f"- Tiefstpreis: **{eur(r['min'])}** bei {r['min_station']} "
               f"({WEEKDAYS[r['min_at'].weekday()]} {r['min_at']:%d.%m. %H:%M})",
               f"- Teuerster Preis: {eur(r['max'])} bei {r['max_station']} "
               f"({WEEKDAYS[r['max_at'].weekday()]} {r['max_at']:%d.%m. %H:%M})",
               f"- Günstigste Tageszeit: **{r['best_hour']:02d}–{r['best_hour'] + 1:02d} Uhr** "
               f"({ct(r['hour_avg'][r['best_hour']])}), teuerste: {r['worst_hour']:02d}–{r['worst_hour'] + 1:02d} Uhr "
               f"({ct(r['hour_avg'][r['worst_hour']])})"]
        if r["best_wd"] is not None:
            md.append(f"- Günstigster Wochentag: {WEEKDAYS[r['best_wd']]} ({ct(r['wd_avg'][r['best_wd']])})")
        md.append(f"- Günstigste Tankstelle im Schnitt: **{best_st['label']}** ({eur(best_st['mean'])}, "
                  f"{(best_st['dist'] or 0):.1f} km)")
        if chg_md:
            md.append(chg_md)
        md += ["", "| # | Tankstelle | km | Ø | Min | Max |", "|---|---|---:|---:|---:|---:|"]
        for i, s in enumerate(r["stations"][:10], 1):
            md.append(f"| {i} | {s['label']} | {(s['dist'] or 0):.1f} | {eur(s['mean'])} | "
                      f"{eur(s['min'])} | {eur(s['max'])} |")
        md.append("")

    h.append("<p class='sub'>Datenquelle: Tankerkönig / MTS-K (CC BY 4.0). Erstellt am "
             f"{datetime.now():%d.%m.%Y %H:%M}.</p></body></html>")
    md.append("Datenquelle: Tankerkönig / MTS-K (CC BY 4.0)")
    return "".join(h), "\n".join(md)


def last_monday(now=None):
    """Montag 00:00 der laufenden Woche = Ende der letzten vollständigen Kalenderwoche."""
    now = now or datetime.now()
    return (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def write_reports(cfg, store, start, end, bases=None, skip_empty=False):
    """Schreibt die Reports für [start, end) je Base nach docs/reports/<Base-ID>/report_JJJJ-KWnn.*
    (Woche nach ISO von `start`). skip_empty: ohne Daten im Zeitraum nichts schreiben (gibt False zurück)."""
    days = (end - start).days
    y, w, _ = start.isocalendar()
    st = store.stations()
    cur_rows = store.rows(start, end)
    if skip_empty and not cur_rows:
        return False
    prev_rows = store.rows(start - timedelta(days=days), start)
    chg_all = store.changes(start, end)
    for b in bases or load_bases(cfg):
        res = analyse(load_week(store, start, end, b, cur_rows, st))
        prev = analyse(load_week(store, start - timedelta(days=days), start, b, prev_rows, st))
        inside = {sid for sid, info in st.items()
                  if (d := base_dist(b, info)) is not None and d <= b["radius_km"] + 0.05}
        chg = analyse_changes([c for c in chg_all if c[1] in inside], days)
        html_s, md_s = render_report(res, prev, start, end, b, chg)
        out_dir = os.path.join(resolve(cfg["storage"]["docs"]), "reports", b["id"])
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"report_{y}-KW{w:02d}")
        with open(path + ".html", "w", encoding="utf-8") as fh:
            fh.write(html_s)
        with open(path + ".md", "w", encoding="utf-8") as fh:
            fh.write(md_s)
        log.info("Report geschrieben: %s.html / .md", path)
    return True


def cmd_report(cfg, days=7, end=None):
    """Wochenreport je Base unter docs/reports/<Base-ID>/."""
    if end is None:  # Standard: letzte vollständige Kalenderwoche (Mo–So), auch wenn der Lauf erst Di oder Mi kommt
        end = last_monday()
    write_reports(cfg, Store(cfg), end - timedelta(days=days), end)
    cmd_export(cfg)


def ensure_report(cfg, now=None):
    """Erstellt den Report der letzten vollständigen Woche (Mo–So), falls er fehlt und es Daten gibt.
    Fängt ausgefallene Montagsläufe auf; gibt zurück, ob ein Report erstellt wurde."""
    now = now or datetime.now()
    monday = last_monday(now)
    if now < monday + timedelta(hours=6):          # Montag vor 6 Uhr: dem regulären Lauf Vorrang lassen
        monday -= timedelta(days=7)
    start = monday - timedelta(days=7)
    y, w, _ = start.isocalendar()
    docs = resolve(cfg["storage"]["docs"])
    missing = [b for b in load_bases(cfg)
               if not os.path.exists(os.path.join(docs, "reports", b["id"], f"report_{y}-KW{w:02d}.html"))]
    if not missing:
        return False
    if not Store(cfg).rows(start, monday):          # Woche ohne Daten (vor Beginn der Aufzeichnung)
        return False
    log.info("Wochenreport KW %d/%d fehlt – wird nachgeholt.", w, y)
    cmd_report(cfg, 7, monday)
    return True


# --------------------------------------------------------------------------- Export für die Web-App

# --------------------------------------------------------------------------- Preisprognose
# Lernendes Modell ohne Fremddienste. Jede Tankstelle hat ein typisches Tagesprofil: die Abweichung
# vom eigenen Tagesmittel je Viertelstunde. Mit wenigen Daten "leiht" sich das Profil das Muster der
# Marke bzw. aller Tankstellen (Schrumpfung), mit mehr Daten zählt das eigene.
# Prognose = letzter Preis − Profil(damals) + Profil(Zielzeit) [+ gedämpfter Trend, wenn er hilft].
# Freigegeben wird sie nur, wenn sie im Rückblick-Test die Annahme "Preis bleibt gleich" klar schlägt.

FC_STEP_MIN = 15
FC_SLOTS = 24 * 60 // FC_STEP_MIN      # 96 Viertelstunden je Tag
FC_TRAIN_DAYS = 21                     # so weit zurück wird gelernt
FC_PRIOR = 2.0                         # Gewicht des Marken-/Gesamtmusters (in "Tagen")
FC_MIN_TRAIN_DAYS = 2                  # mindestens so viele Tage zum Lernen …
FC_MIN_TEST_STEPS = FC_SLOTS           # … plus 1 voller Tag zum Prüfen (inkl. 12-Uhr-Erhöhung)
FC_HORIZON_H = 24                      # Prognose für die nächsten 24 Stunden
FC_EVAL_H = 12                         # Güte wird für 1–12 Stunden voraus bewertet
FC_MAX_GAP = timedelta(minutes=70)     # länger ohne Abruf -> Lücke statt Fortschreiben
FC_MIN_GAIN = 0.10                     # muss "Preis bleibt gleich" um mindestens 10 % schlagen
# Ab diesen Zeitpunkten gelten neue Regeln, das alte Tagesmuster taugt nicht mehr: gelernt wird nur danach
# (die Prognose pausiert dann gut 3 Tage, bis genug neue Daten da sind).
FC_BREAKS = [
    datetime(2027, 1, 1),        # 12-Uhr-Regel (Kraftstoffpreisanpassungsgesetz) entfällt
    datetime(2027, 1, 6, 12),    # erster gesetzlicher Höchstpreis (Kraftstoffhöchstpreisgesetz)
]


def fc_grid(store, start, end):
    """Preise (1/1000 €) je Tankstelle und Sorte auf einem 15-Minuten-Raster; -1 = geschlossen/unbekannt."""
    events, polls = store._events(start, end)
    t0 = start.replace(minute=start.minute - start.minute % FC_STEP_MIN, second=0, microsecond=0)
    n = int((end - t0) / timedelta(minutes=FC_STEP_MIN)) + 1
    grid, state, ei, pi, last_poll = {}, {}, 0, 0, None
    for k in range(n):
        cut = t0 + timedelta(minutes=FC_STEP_MIN * k + FC_STEP_MIN / 2)   # Mitte der Viertelstunde
        while ei < len(events) and events[ei][0] <= cut:
            state[events[ei][1]] = events[ei][2:]
            ei += 1
        while pi < len(polls) and polls[pi] <= cut:
            last_poll = polls[pi]
            pi += 1
        if last_poll is None or cut - last_poll > FC_MAX_GAP:
            continue
        for sid, (prices, is_open) in state.items():
            if not is_open:
                continue
            arrs = grid.get(sid)
            if arrs is None:
                arrs = grid[sid] = [array("i", [-1]) * n for _ in FUELS]
            for j, v in enumerate(prices):
                if v is not None:
                    arrs[j][k] = round(v * 1000)
    return t0, n, grid


def _easter(y):
    """Ostersonntag (gregorianisch, Gauß/Meeus)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = divmod(b, 4)
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    return date(y, (h + l_ - 7 * m + 114) // 31, (h + l_ - 7 * m + 114) % 31 + 1)


_HOLIDAYS = {}


def holidays_bw(y):
    """Gesetzliche Feiertage in Baden-Württemberg."""
    if y not in _HOLIDAYS:
        e = _easter(y)
        _HOLIDAYS[y] = {date(y, 1, 1), date(y, 1, 6), e - timedelta(days=2), e + timedelta(days=1), date(y, 5, 1),
                        e + timedelta(days=39), e + timedelta(days=50), e + timedelta(days=60), date(y, 10, 3),
                        date(y, 11, 1), date(y, 12, 25), date(y, 12, 26)}
    return _HOLIDAYS[y]


def fc_day_type(d):
    """0 = Werktag, 1 = Wochenende, Feiertag, Heiligabend oder Silvester (dort ändern sich die Preise anders)."""
    return 1 if d.weekday() >= 5 or d in holidays_bw(d.year) or (d.month == 12 and d.day in (24, 31)) else 0


class FcModel:
    """Typische Preisänderung je Viertelstunde des Tages – je Tankstelle/Sorte und getrennt nach Werktag
    und Wochenende/Feiertag. Mit wenig Daten gestützt auf das Muster der Marke bzw. aller Tankstellen;
    für Wochenende/Feiertag auf das eigene Gesamtmuster plus die Abweichung, die alle Tankstellen an
    solchen Tagen zeigen. Gelernt aus den Rasterpunkten [0, k_end). Die Prognose summiert diese
    Änderungen vom letzten bekannten Preis bis zur Zielzeit auf.
    Rückblick-Test Nov./Dez. 2026 (5 Gebiete, alle 31 h bzw. über Weihnachten alle 6 h): Fehler 3,14 statt
    3,15 ct, freigegeben 179 statt 172 von 190 Stichproben, über Weihnachten 73 statt 52 von 95."""

    N_DT = 2

    def __init__(self, t0, grid, brands, k_end):
        self.slot0 = (t0.hour * 60 + t0.minute) // FC_STEP_MIN
        n = max((len(a) for arrs in grid.values() for a in arrs), default=0)
        # Tagesart je Rasterpunkt, mit Reserve für Prognosen bis zu zwei Tage über das Ende hinaus
        dts, self.dt = {}, []
        for k in range(n + 2 * FC_SLOTS + 1):
            d = (t0 + timedelta(minutes=FC_STEP_MIN * k)).date()
            self.dt.append(dts[d] if d in dts else dts.setdefault(d, fc_day_type(d)))
        ND = self.N_DT
        raw, pool, gdt = {}, {}, {}
        for sid, arrs in grid.items():
            for j, a in enumerate(arrs):
                s, c = [0.0] * FC_SLOTS, [0] * FC_SLOTS
                sd, cd = [[0.0] * FC_SLOTS for _ in range(ND)], [[0] * FC_SLOTS for _ in range(ND)]
                for k in range(k_end - 1):
                    if a[k] >= 0 and a[k + 1] >= 0:
                        sl, dd, v = (self.slot0 + k) % FC_SLOTS, self.dt[k], a[k + 1] - a[k]
                        s[sl] += v
                        c[sl] += 1
                        sd[dd][sl] += v
                        cd[dd][sl] += 1
                if not any(c):
                    continue
                raw[(sid, j)] = (s, c, sd, cd)
                for key in ("b:" + brands.get(sid, ""), "g:"):
                    ps, pc = pool.setdefault((key, j), ([0.0] * FC_SLOTS, [0] * FC_SLOTS))
                    for i in range(FC_SLOTS):
                        ps[i] += s[i]
                        pc[i] += c[i]
                gs, gc = gdt.setdefault(j, ([[0.0] * FC_SLOTS for _ in range(ND)], [[0] * FC_SLOTS for _ in range(ND)]))
                for dd in range(ND):
                    for i in range(FC_SLOTS):
                        gs[dd][i] += sd[dd][i]
                        gc[dd][i] += cd[dd][i]
        # Abweichung aller Tankstellen je Tagesart vom Gesamtmuster
        shift = {}
        for j, (gs, gc) in gdt.items():
            ps, pc = pool[("g:", j)]
            shift[j] = [[gs[dd][i] / gc[dd][i] - ps[i] / pc[i] if gc[dd][i] else 0.0 for i in range(FC_SLOTS)]
                        for dd in range(ND)]
        self.prof = {}
        for (sid, j), (s, c, sd, cd) in raw.items():
            gs, gc = pool[("g:", j)]
            g = [gs[i] / gc[i] if gc[i] else 0.0 for i in range(FC_SLOTS)]
            bs, bc = pool[("b:" + brands.get(sid, ""), j)]
            b = [(bs[i] + FC_PRIOR * g[i]) / (bc[i] + FC_PRIOR) for i in range(FC_SLOTS)]
            m = [(s[i] + FC_PRIOR * b[i]) / (c[i] + FC_PRIOR) for i in range(FC_SLOTS)]
            self.prof[(sid, j)] = [[(sd[dd][i] + FC_PRIOR * (m[i] + shift[j][dd][i])) / (cd[dd][i] + FC_PRIOR)
                                    for i in range(FC_SLOTS)] for dd in range(ND)]
        self._key, self._cum = None, None

    def _cumulative(self, sid, j):
        """Aufsummierte erwartete Änderungen über die ganze Zeitachse (für eine Tankstelle/Sorte zwischengespeichert)."""
        if self._key != (sid, j):
            p, cum = self.prof[(sid, j)], [0.0]
            for k, dd in enumerate(self.dt):
                cum.append(cum[-1] + p[dd][(self.slot0 + k) % FC_SLOTS])
            self._key, self._cum = (sid, j), cum
        return self._cum

    def predict(self, sid, j, a, k, h):
        """(Prognose, letzter Preis) für Rasterpunkt k + h, bekannt sind Daten bis einschließlich k."""
        if (sid, j) not in self.prof:
            return None, None
        ka = k
        while ka >= 0 and k - ka < FC_SLOTS and a[ka] < 0:
            ka -= 1
        if ka < 0 or a[ka] < 0:
            return None, None
        cum = self._cumulative(sid, j)
        return a[ka] + cum[k + h] - cum[ka], a[ka]


def fc_build(store, now=None):
    """Lernt das Modell, prüft es an den letzten Tagen und erstellt die 24-Stunden-Prognose."""
    now = now or datetime.now()
    st = store.stations()
    brands = {sid: nice_station(info)["brand"] for sid, info in st.items()}
    since = max([now - timedelta(days=FC_TRAIN_DAYS)] + [b for b in FC_BREAKS if b <= now])
    t0, n, grid = fc_grid(store, since, now)
    first = min((k for arrs in grid.values() for a in arrs for k in range(n) if a[k] >= 0), default=None)
    res = {"t0": t0, "n": n, "grid": grid, "days": 0.0, "errors": {}, "model": None, "available_from": None}
    if first is None:
        return res
    k_last = n - 1
    res["days"] = (k_last - first) / FC_SLOTS
    # Geprüft wird immer über ganze Tage (1 oder 2), damit die ruhige Nacht nicht allein zählt
    test = min(2, (k_last + 1 - first - FC_MIN_TRAIN_DAYS * FC_SLOTS) // FC_SLOTS) * FC_SLOTS
    if test < FC_MIN_TEST_STEPS:
        res["available_from"] = t0 + timedelta(minutes=FC_STEP_MIN * (first + FC_MIN_TRAIN_DAYS * FC_SLOTS + FC_MIN_TEST_STEPS))
    else:
        # Rückblick-Test: lernen bis k_split, dann alle 2 Stunden 1–12 Stunden voraus prognostizieren
        k_split = k_last + 1 - test
        m = FcModel(t0, grid, brands, k_split)
        for sid, arrs in grid.items():
            e = [[0.0, 0.0, 0] for _ in range(FC_EVAL_H)]   # Fehler Modell, Fehler "bleibt gleich", Anzahl
            for j, a in enumerate(arrs):
                for o in range(k_split, k_last, 8):
                    for hh in range(1, FC_EVAL_H + 1):
                        h = hh * 60 // FC_STEP_MIN
                        if o + h > k_last:
                            break
                        if a[o + h] < 0:
                            continue
                        pm, naive = m.predict(sid, j, a, o, h)
                        if pm is None:
                            continue
                        r = e[hh - 1]
                        r[0] += abs(pm - a[o + h]); r[1] += abs(naive - a[o + h]); r[2] += 1
            res["errors"][sid] = e
        res["model"] = FcModel(t0, grid, brands, n)   # für die echte Prognose mit allen Daten
    return res


def fc_export(fc, inside, now):
    """forecast.json für eine Base: Güte aus dem Rückblick-Test und – wenn gut genug – die Prognose."""
    out = {"generated": now.isoformat(timespec="minutes"), "days": round(fc["days"], 1), "ok": False,
           "available_from": fc["available_from"].isoformat(timespec="minutes") if fc["available_from"] else None}
    if not fc["errors"]:
        return out
    agg = [[0.0, 0.0, 0] for _ in range(FC_EVAL_H)]
    for sid in inside:
        for hh, r in enumerate(fc["errors"].get(sid, [])):
            agg[hh][0] += r[0]; agg[hh][1] += r[1]; agg[hh][2] += r[2]
    cnt = sum(a[2] for a in agg)
    if not cnt:
        return out
    mae = [round(a[0] / a[2] / 10, 2) if a[2] else None for a in agg]     # in Cent
    naive = [round(a[1] / a[2] / 10, 2) if a[2] else None for a in agg]
    m_all, n_all = sum(a[0] for a in agg) / cnt, sum(a[1] for a in agg) / cnt
    out.update({"quality": {"mae": mae, "naive": naive, "mae_avg": round(m_all / 10, 2), "naive_avg": round(n_all / 10, 2), "n": cnt},
                "trend": False})
    out["ok"] = cnt >= 300 and m_all <= (1 - FC_MIN_GAIN) * n_all
    if not out["ok"] or fc["model"] is None:
        return out
    t0, n, grid, m = fc["t0"], fc["n"], fc["grid"], fc["model"]
    t_last = t0 + timedelta(minutes=FC_STEP_MIN * (n - 1))
    start = (t_last + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    # Über den nächsten Regelwechsel hinaus (FC_BREAKS) gilt das gelernte Muster nicht: dort keine Werte
    stop = min([b for b in FC_BREAKS if b > t_last], default=None)
    out["start"], out["step_min"] = start.isoformat(timespec="minutes"), 60
    stations = {}
    for sid in inside:
        arrs = grid.get(sid)
        if not arrs:
            continue
        for j, f in enumerate(FUELS):
            vals = []
            for i in range(FC_HORIZON_H):
                t = start + timedelta(hours=i)
                if stop and t >= stop:
                    vals.append(None)
                    continue
                h = round((t - t_last) / timedelta(minutes=FC_STEP_MIN))
                v, _ = m.predict(sid, j, arrs[j], n - 1, h)
                vals.append(None if v is None else round(v))
            if any(v is not None for v in vals):
                stations.setdefault(sid, {})[f] = vals
    out["stations"] = stations
    return out


def _cents(v):
    """2.109 -> 2109 (spart in der App-Datei gut ein Drittel Platz)."""
    return None if v is None else round(v * 1000)


def _month0(t):
    return t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_month(m):
    return (m.replace(day=28) + timedelta(days=4)).replace(day=1)


def _minhist_path(docs, bid, m):
    return os.path.join(docs, "data", bid, f"min-{m:%Y-%m}.json")


def export_minhist(store, docs, bases, st, now, start=None):
    """Günstigster und mittlerer Preis je Base, Sorte und Viertelstunde, monatsweise in
    docs/data/<Base>/min-JJJJ-MM.json – für den Vergleich im Tankbuch der App.
    Inkrementell: neu berechnet werden die letzten 2 Tage, ein fehlender Monat komplett.
    Mit `start` wird genau [start, now] berechnet (Neuaufbau, siehe cmd_rebuild)."""
    step = timedelta(minutes=FC_STEP_MIN)
    month0 = _month0
    path = lambda b, m: _minhist_path(docs, b["id"], m)
    if start is None:
        start = now - timedelta(days=2)
        for m in {month0(now), month0(start)}:
            if any(not os.path.exists(path(b, m)) for b in bases):
                start = min(start, m)
    start = start.replace(minute=start.minute - start.minute % FC_STEP_MIN, second=0, microsecond=0)
    # Raster schon 2 Stunden früher beginnen: Am Monatsanfang fehlt sonst der letzte Abruf des Vormonats,
    # und die erste Viertelstunde bliebe leer. Geschrieben wird erst ab start.
    t0, n, grid = fc_grid(store, start - timedelta(hours=2), now)
    member = {}
    for b in bases:
        for sid, info in st.items():
            d = base_dist(b, info)
            if d is not None and d <= b["radius_km"] + 0.05:
                member.setdefault(sid, []).append(b["id"])
    files = {}
    def month_file(b, m):
        key = (b["id"], m)
        if key not in files:
            slots = int((_next_month(m) - m) / step)
            try:
                with open(path(b, m), encoding="utf-8") as fh:
                    obj = json.load(fh)
            except (FileNotFoundError, ValueError):
                obj = {"v": 1, "start": m.isoformat(timespec="minutes"), "step": FC_STEP_MIN, "ids": [],
                       **{f: {"min": [None] * slots, "avg": [None] * slots, "at": [None] * slots} for f in FUELS}}
            files[key] = obj
        return files[key]
    for k in range(n):
        t = t0 + step * k
        if t < start:
            continue
        m = month0(t)
        i = int((t - m) / step)
        best, tot = {}, {}
        for sid, arrs in grid.items():
            for bid in member.get(sid, ()):
                for j, a in enumerate(arrs):
                    v = a[k]
                    if v < 0:
                        continue
                    key = (bid, j)
                    if key not in best or v < best[key][0]:
                        best[key] = (v, sid)
                    tt = tot.setdefault(key, [0, 0]); tt[0] += v; tt[1] += 1
        if not best:
            continue
        for b in bases:
            obj = month_file(b, m)
            for j, f in enumerate(FUELS):
                if (b["id"], j) not in best:
                    continue
                v, sid = best[(b["id"], j)]
                if sid not in obj["ids"]:
                    obj["ids"].append(sid)
                s_, c_ = tot[(b["id"], j)]
                obj[f]["min"][i], obj[f]["avg"][i], obj[f]["at"][i] = v, round(s_ / c_), obj["ids"].index(sid)
    for (bid, m), obj in files.items():
        obj["names"] = {sid: station_label(st.get(sid)) for sid in obj["ids"]}
        os.makedirs(os.path.dirname(path({"id": bid}, m)), exist_ok=True)
        with open(path({"id": bid}, m), "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))


INACTIVE_DAYS = 14


def inactive_stations(rows, current, now, days=INACTIVE_DAYS):
    """Tankstellen, die im ganzen Zeitraum (stündliche Stände der letzten `days` Tage) nie geöffnet
    waren – aufgegeben, nicht mehr gemeldet oder lange zu. Sie erscheinen nicht mehr in der App und
    kommen von selbst zurück, sobald sie wieder öffnen. Schutz: nur mit Daten über fast den ganzen
    Zeitraum und nie mehr als 10 % der Tankstellen (sonst stimmt eher mit den Daten etwas nicht)."""
    if not rows or min(r["ts"] for r in rows) > now - timedelta(days=days - 1):
        return set()
    opened = {r["sid"] for r in rows if r["is_open"]} | {sid for sid, r in current.items() if r["is_open"]}
    dead = {sid for sid in current if sid not in opened}
    if len(dead) > 0.1 * max(1, len(current)):
        log.warning("%d von %d Tankstellen wären ausgeblendet – Schutzgrenze, nichts ausgeblendet.", len(dead), len(current))
        return set()
    if dead:
        log.info("Ausgeblendet (seit %d Tagen nie geöffnet): %d Tankstellen.", days, len(dead))
    return dead


def cmd_export(cfg):
    """Schreibt die Daten für die Web-App: docs/data/bases.json und je Base
    docs/data/<ID>/latest.json, history.json und reports.json."""
    store = Store(cfg)
    docs = resolve(cfg["storage"]["docs"])
    st = store.stations()
    hours = store.hours()
    now = datetime.now()
    bases = load_bases(cfg)

    rows14 = store.rows(now - timedelta(days=14))
    week_start = (now - timedelta(days=7)).replace(second=0, microsecond=0)
    changes7 = store.changes(week_start)
    # Aktueller Stand: letzter Abruf aus state.json (bei Altdaten: letzter gespeicherter Stand)
    state = store._state()
    if state.get("ts"):
        last_ts = datetime.fromisoformat(state["ts"])
        current = {sid: {**{f: float(v[i]) if v[i] else None for i, f in enumerate(FUELS)}, "is_open": v[3] == 1}
                   for sid, v in state["s"].items()}
    else:
        last_ts = max((r["ts"] for r in rows14), default=None)
        current = {r["sid"]: r for r in rows14 if r["ts"] == last_ts}
    times = sorted({r["ts"] for r in rows14 if r["ts"] >= week_start})
    idx = {t: i for i, t in enumerate(times)}
    t_fc = time.time()
    fc = fc_build(store, now)
    log.info("Prognosemodell: %.1f Tage Daten, gelernt und geprüft in %.1f s.", fc["days"], time.time() - t_fc)

    dead = inactive_stations(rows14, current, now)

    index = []
    for b in bases:
        inside = {sid for sid, info in st.items()
                  if (d := base_dist(b, info)) is not None and d <= b["radius_km"] + 0.05} - dead
        out_dir = os.path.join(docs, "data", b["id"])
        os.makedirs(out_dir, exist_ok=True)

        # Aktuelle Preise: letzter Abruf
        latest = {"updated": last_ts.isoformat() if last_ts else None, "stations": []}
        for sid, r in current.items():
            if sid not in inside:
                continue
            info = st[sid]
            latest["stations"].append({
                "id": sid, **nice_station(info), "plz": str(info.get("post_code") or ""),
                "lat": info.get("lat"), "lng": info.get("lng"),
                "open": r["is_open"], **{f: r[f] for f in FUELS},
                "hours": {k: v for k, v in hours[sid].items() if k not in ("fetched", "tried")}
                if "fetched" in hours.get(sid, {}) else None,
            })

        # Verlauf der letzten 7 Tage je Tankstelle (Preise in 1/1000 €) + Ø der Vorwoche
        series, prev_sum = {}, {}
        for r in rows14:
            if r["sid"] not in inside:
                continue
            if r["ts"] >= week_start:
                d = series.setdefault(r["sid"], {f: [None] * len(times) for f in FUELS})
                for f in FUELS:
                    if r["is_open"] and r[f] is not None:
                        d[f][idx[r["ts"]]] = _cents(r[f])
            else:
                p = prev_sum.setdefault(r["sid"], {f: [] for f in FUELS})
                for f in FUELS:
                    if r["is_open"] and r[f] is not None:
                        p[f].append(r[f])
        history = {
            "updated": latest["updated"],
            "ts": [t.isoformat(timespec="minutes") for t in times],
            "stations": series,
            "prev": {sid: {f: _cents(statistics.mean(v)) for f, v in p.items() if v}
                     for sid, p in prev_sum.items()},
        }

        # Preisänderungen der letzten 7 Tage je Tankstelle und Sorte, flache Liste aus Dreiergruppen:
        # [entdeckt (Minuten seit Fensterbeginn), Länge des Zeitraums seit dem vorherigen Abruf in Minuten,
        #  Änderung in 1/1000 €, ...] – die Änderung geschah irgendwann in diesem Zeitraum
        chg = {"v": 2, "start": week_start.isoformat(timespec="minutes"), "stations": {}}
        for est, sid, f, a, bb, frm, to in changes7:
            if sid in inside:
                lst = chg["stations"].setdefault(sid, {}).setdefault(f, [])
                lst += [int((to - week_start).total_seconds() // 60), int((to - frm).total_seconds() // 60), _cents(bb) - _cents(a)]

        reports = []
        for path in sorted(glob.glob(os.path.join(docs, "reports", b["id"], "report_*.html")), reverse=True):
            name = os.path.basename(path)
            reports.append({"file": f"reports/{b['id']}/{name}",
                            "title": name[7:-5].replace("-KW", " · KW ")})

        forecast = fc_export(fc, inside, now)
        for fname, obj in (("latest.json", latest), ("history.json", history),
                           ("changes.json", chg), ("forecast.json", forecast), ("reports.json", reports)):
            with open(os.path.join(out_dir, fname), "w", encoding="utf-8") as fh:
                json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))
        index.append({**b, "stations": len(latest["stations"]), "updated": latest["updated"]})
        log.info("%s (%s): %d Tankstellen exportiert.", b["name"], b["place"], len(latest["stations"]))

    with open(os.path.join(docs, "data", "bases.json"), "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, separators=(",", ":"))
    t_mh = time.time()
    export_minhist(store, docs, bases, st, now)
    log.info("Preisverlauf fürs Tankbuch aktualisiert (%.1f s).", time.time() - t_mh)
    # Dateien des alten Ein-Ort-Formats entfernen
    for old in ("latest.json", "summary.json", "history.json", "reports.json"):
        try:
            os.remove(os.path.join(docs, "data", old))
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------- Neuaufbau

def base_starts(store, bases, st):
    """Seit wann jede Base vollständig abgerufen wird. Gespeichert wird das nicht direkt: Maßgeblich ist das
    erste Auftauchen der Tankstellen, die nur im Umkreis dieser Base liegen (die übrigen liefern auch die
    anderen Bases). Hat eine Base keine eigenen Tankstellen, gilt der Beginn der Aufzeichnung."""
    events, polls = store._events(None, None)
    if not polls:
        return {}
    first_seen = {}
    for ts, sid, _, _ in events:
        first_seen.setdefault(sid, ts)
    inside = {b["id"]: {sid for sid, info in st.items()
                        if (d := base_dist(b, info)) is not None and d <= b["radius_km"] + 0.05} for b in bases}
    out = {}
    for b in bases:
        own = inside[b["id"]] - set().union(*(v for k, v in inside.items() if k != b["id"]))
        seen = [first_seen[sid] for sid in own if sid in first_seen]
        out[b["id"]] = min(seen) if seen else polls[0]
    return out


def cmd_rebuild(cfg, force=False, now=None, reports_only=False):
    """Baut fortlaufende App-Dateien aus den Rohdaten in data/ neu auf – nach einem Verlust des
    Zweigs app-daten oder für eine neue Base:
    - Monatsverläufe min-JJJJ-MM.json: fehlende Monate (mit force: alle) komplett neu,
    - Wochenreports: fehlende Wochen (mit force: alle), je Base erst ab der ersten ganzen Woche, in der sie
      vollständig abgerufen wurde (base_starts) – davor wären ihre Daten lückenhaft.
    reports_only: nur die Wochenreports, auch vorhandene (nach einer Korrektur am Report); Monatsverläufe bleiben.
    Danach der normale Export (latest/history/…, reports.json)."""
    now = now or datetime.now()
    store = Store(cfg)
    docs = resolve(cfg["storage"]["docs"])
    bases = load_bases(cfg)
    st = store.stations()
    months = store._months(None, None)
    if not months:
        log.info("Keine Rohdaten – nichts neu aufzubauen.")
        return
    first = datetime.strptime(months[0], "%Y-%m")
    step = timedelta(minutes=FC_STEP_MIN)
    m = first
    while m <= now:
        nxt = _next_month(m)
        todo = [] if reports_only else [b for b in bases if force or not os.path.exists(_minhist_path(docs, b["id"], m))]
        if todo:
            for b in todo:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(_minhist_path(docs, b["id"], m))
            t = time.time()
            export_minhist(store, docs, todo, st, min(nxt - step, now), start=m)
            log.info("Monatsverlauf %s neu aufgebaut für %s (%.1f s).", f"{m:%Y-%m}",
                     ", ".join(b["id"] for b in todo), time.time() - t)
        m = nxt
    end = last_monday(now)
    starts = base_starts(store, bases, st)
    first_week = {}
    for b in bases:
        wk = last_monday(starts[b["id"]])
        if starts[b["id"]] > wk + timedelta(days=1):   # begann die Base erst nach dem Montag: ab der nächsten Woche
            wk += timedelta(days=7)
        first_week[b["id"]] = wk
        log.info("%s: Wochenreports ab KW %d/%d möglich.", b["id"], wk.isocalendar()[1], wk.isocalendar()[0])
    # Woche für Woche, alle fehlenden Bases zusammen: die Rohdaten jeder Woche werden nur einmal gelesen
    wk = last_monday(min(starts.values())) if reports_only else min(first_week.values())
    while wk + timedelta(days=7) <= end:
        y, w, _ = wk.isocalendar()
        have = {b["id"] for b in bases if os.path.exists(
            os.path.join(docs, "reports", b["id"], f"report_{y}-KW{w:02d}.html"))}
        if reports_only:      # vorhandene immer, auch aus der Anlaufzeit einer Base
            todo = [b for b in bases if b["id"] in have or wk >= first_week[b["id"]]]
        else:
            todo = [b for b in bases if wk >= first_week[b["id"]] and (force or b["id"] not in have)]
        if todo:
            write_reports(cfg, store, wk, wk + timedelta(days=7), todo, skip_empty=True)
        wk += timedelta(days=7)
    cmd_export(cfg)


# --------------------------------------------------------------------------- Dauerbetrieb

def cmd_run(cfg):
    """Einfacher Scheduler: jede volle Stunde abrufen, wöchentlich Report erstellen."""
    wd = int(cfg["schedule"]["report_weekday"])
    rh = int(cfg["schedule"]["report_hour"])
    log.info("Dauerbetrieb gestartet (Abruf stündlich, Report %s %02d:00 Uhr).", WEEKDAYS[wd], rh)
    while True:
        now = datetime.now()
        try:
            cmd_fetch(cfg)
            cmd_export(cfg)
        except Exception as e:
            log.error("Abruf fehlgeschlagen: %s", e)
        if now.weekday() == wd and now.hour == rh:
            try:
                cmd_report(cfg)
            except Exception as e:
                log.error("Report fehlgeschlagen: %s", e)
        nxt = (datetime.now() + timedelta(hours=1)).replace(minute=0, second=30, microsecond=0)
        time.sleep(max(1, (nxt - datetime.now()).total_seconds()))


# --------------------------------------------------------------------------- Demo-Daten

def cmd_demo(cfg, weeks=2):
    """Erzeugt realistisch wirkende Testdaten, um die Auswertung ohne API-Key zu prüfen."""
    rnd = random.Random(42)
    brands = ["Aral", "Shell", "JET", "Esso", "Avia", "TotalEnergies", "bft", "Freie Tankstelle", "Eni", "MTB"]
    stations = []
    for b in load_bases(cfg):
        for i in range(14):
            ang, r = rnd.uniform(0, 2 * math.pi), b["radius_km"] * math.sqrt(rnd.random())
            lat = b["lat"] + r * math.cos(ang) / 111.0
            lng = b["lng"] + r * math.sin(ang) / (111.0 * math.cos(b["lat"] * math.pi / 180))
            brand = rnd.choice(brands)
            stations.append({"id": f"demo-{b['id']}-{i}", "name": f"{brand} {b['place']}", "brand": brand,
                             "street": rnd.choice(["Hauptstr.", "Stuttgarter Str.", "Ulmer Str.", "Bahnhofstr."]),
                             "houseNumber": str(rnd.randint(1, 120)), "postCode": "70000",
                             "place": f"{b['place']}-Umgebung", "lat": lat, "lng": lng, "dist": r,
                             "off": rnd.choice([-0.03, -0.02, -0.01, 0, 0.01, 0.02, 0.04])})
    store = Store(cfg)
    end = datetime.now().replace(minute=0, second=0, microsecond=0)
    t = end - timedelta(weeks=weeks)
    base = {"e5": 1.78, "e10": 1.72, "diesel": 1.66}
    while t < end:
        # Typisches Muster: morgens teuer, abends (18–22 Uhr) günstig, leichter Wochentrend
        h = t.hour
        daily = 0.06 * math.exp(-((h - 7) ** 2) / 6) - 0.05 * math.exp(-((h - 20) ** 2) / 5)
        trend = 0.01 * math.sin((t - end).total_seconds() / 86400 / 4)
        snap = []
        for s in stations:
            st = dict(s)
            st["isOpen"] = 6 <= h <= 21 or s["brand"] in ("Aral", "Shell")
            for f in FUELS:
                noise = random.Random(f"{s['id']}{t:%Y%m%d%H}").choice([0, 0, 0.01, -0.01])
                p = base[f] + daily + trend + s["off"] + noise
                st[f] = round(p, 2) + 0.009 if st["isOpen"] else None
            snap.append(st)
        store.save_snapshot(t, snap)
        t += timedelta(minutes=15)
    log.info("Demo-Daten für %d Wochen erzeugt.", weeks)


# --------------------------------------------------------------------------- CLI

def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Tankpreis-Monitor Uhingen (73066)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    fp = sub.add_parser("fetch", help="Preise einmalig abrufen und speichern")
    fp.add_argument("--min-interval", type=int, default=5, help="Mindestabstand zum letzten Abruf in Minuten")
    rp = sub.add_parser("report", help="Wochenauswertung erstellen")
    rp.add_argument("--days", type=int, default=7)
    rp.add_argument("--end", help="Ende des Zeitraums (exklusiv), YYYY-MM-DD; Standard: letzter Montag")
    ep = sub.add_parser("export", help="Daten für die Web-App (docs/data) aktualisieren")
    ep.add_argument("--ensure-report", action="store_true", help="fehlenden Wochenreport der Vorwoche nachholen")
    bp = sub.add_parser("rebuild", help="Monatsverläufe und Wochenreports aus den Rohdaten neu aufbauen")
    bp.add_argument("--force", action="store_true", help="auch vorhandene Dateien neu erzeugen")
    bp.add_argument("--reports", action="store_true", help="nur die Wochenreports, auch vorhandene, neu erzeugen")
    sub.add_parser("run", help="Dauerbetrieb (stündlicher Abruf + Wochenreport)")
    dp = sub.add_parser("demo", help="Testdaten erzeugen")
    dp.add_argument("--weeks", type=int, default=2)
    a = ap.parse_args()
    cfg = load_config()
    if a.cmd == "fetch":
        cmd_fetch(cfg, timedelta(minutes=a.min_interval))
    elif a.cmd == "report":
        end = datetime.strptime(a.end, "%Y-%m-%d") if a.end else None
        cmd_report(cfg, a.days, end)
    elif a.cmd == "export":
        if not (a.ensure_report and ensure_report(cfg)):   # ein nachgeholter Report exportiert selbst
            cmd_export(cfg)
    elif a.cmd == "rebuild":
        cmd_rebuild(cfg, a.force, reports_only=a.reports)
    elif a.cmd == "run":
        cmd_run(cfg)
    elif a.cmd == "demo":
        cmd_demo(cfg, a.weeks)


if __name__ == "__main__":
    sys.exit(main())
