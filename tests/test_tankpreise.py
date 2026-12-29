"""Tests für tankpreise.py (nur Standardbibliothek): python -m unittest discover -s tests"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tankpreise as tp  # noqa: E402


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def station(sid, lat, lng, e5, is_open=True):
    return {"id": sid, "name": f"Tankstelle {sid}", "brand": "Testmarke", "street": "Hauptstr.", "houseNumber": "1",
            "postCode": "73066", "place": "Uhingen", "lat": lat, "lng": lng, "dist": 1.0, "isOpen": is_open,
            "e5": e5, "e10": round(e5 - 0.06, 3), "diesel": round(e5 - 0.1, 3)}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = tp.load_config()
        self.cfg["storage"]["data"] = os.path.join(self.tmp, "data")
        self.cfg["storage"]["docs"] = os.path.join(self.tmp, "docs")
        self.cfg["api"]["key"] = "test"
        self.store = tp.Store(self.cfg)
        self.out = os.path.join(self.tmp, "gh_output")
        self.env = mock.patch.dict(os.environ, {"GITHUB_OUTPUT": self.out})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp)

    def fill(self, start, end, step=timedelta(hours=1)):
        """Einfache Daten: zwei Tankstellen bei Uhingen, Preis wechselt mittags."""
        t = start
        while t < end:
            noon = 0.05 if 12 <= t.hour < 18 else 0.0
            self.store.save_snapshot(t, [station("a", 48.70, 9.59, round(1.70 + noon, 3)),
                                         station("b", 48.71, 9.60, round(1.75 + noon, 3), t.hour >= 6)])
            t += step


UTC = timezone.utc


class FetchInterval(Base):
    def run_fetch(self, now_utc, minutes=10):
        with mock.patch.object(tp, "fetch", return_value=[station("a", 48.70, 9.59, 1.7)]) as f, \
             mock.patch.object(tp, "update_opening_times"):
            done = tp.cmd_fetch(self.cfg, timedelta(minutes=minutes), now_utc=now_utc)
        return done, f.called

    def test_normal_interval(self):
        self.assertTrue(self.run_fetch(datetime(2027, 3, 1, 9, 3, tzinfo=UTC))[0])      # 10:03 Berlin
        self.assertEqual(self.store._state()["ts"], "2027-03-01T10:03:00")
        self.assertFalse(self.run_fetch(datetime(2027, 3, 1, 9, 8, tzinfo=UTC))[0])     # 5 Minuten: zu früh
        self.assertTrue(self.run_fetch(datetime(2027, 3, 1, 9, 18, tzinfo=UTC))[0])

    def test_end_of_summer_time(self):
        # 31.10.2027: 02:48 Sommerzeit (00:48 UTC), dann 02:03 Winterzeit (01:03 UTC, real 15 Minuten später)
        self.assertTrue(self.run_fetch(datetime(2027, 10, 31, 0, 48, tzinfo=UTC))[0])
        self.assertTrue(self.run_fetch(datetime(2027, 10, 31, 1, 3, tzinfo=UTC))[0])
        self.assertEqual(self.store._state()["ts"], "2027-10-31T02:49:00")     # Reihenfolge bleibt erhalten
        self.assertTrue(self.run_fetch(datetime(2027, 10, 31, 1, 18, tzinfo=UTC))[0])
        self.assertEqual(self.store._state()["ts"], "2027-10-31T02:50:00")
        # Mindestabstand gilt auch in der doppelten Stunde (Befund der zweiten Prüfung: 2:18, 2:19, 2:20 liefen alle)
        self.assertFalse(self.run_fetch(datetime(2027, 10, 31, 1, 19, tzinfo=UTC), minutes=5)[0])
        self.assertFalse(self.run_fetch(datetime(2027, 10, 31, 1, 20, tzinfo=UTC), minutes=5)[0])
        self.assertTrue(self.run_fetch(datetime(2027, 10, 31, 2, 3, tzinfo=UTC))[0])   # 03:03 Winterzeit
        self.assertEqual(self.store._state()["ts"], "2027-10-31T03:03:00")
        polls = _read(os.path.join(self.cfg["storage"]["data"], "polls-2027-10.txt")).split()
        self.assertEqual(polls, sorted(polls))

    def test_summer_time_too_early(self):
        # 02:58 Sommerzeit, 02:00 Winterzeit = real nur 2 Minuten später -> übersprungen
        self.run_fetch(datetime(2027, 10, 31, 0, 58, tzinfo=UTC))
        self.assertFalse(self.run_fetch(datetime(2027, 10, 31, 1, 0, tzinfo=UTC), minutes=5)[0])

    def test_old_state_without_utc(self):
        """state.json von vor der Umstellung (ohne UTC-Zeit): Abstand aus der Ortszeit."""
        self.store.save_snapshot(datetime(2027, 3, 1, 10, 3), [station("a", 48.70, 9.59, 1.7)])
        self.assertNotIn("utc", self.store._state())
        self.assertFalse(self.run_fetch(datetime(2027, 3, 1, 9, 8, tzinfo=UTC))[0])
        self.assertTrue(self.run_fetch(datetime(2027, 3, 1, 9, 18, tzinfo=UTC))[0])
        self.assertEqual(self.store._state()["utc"], "2027-03-01T09:18:00+00:00")

    def test_real_age(self):
        self.assertEqual(tp._real_age(datetime(2027, 10, 31, 2, 48), datetime(2027, 10, 31, 2, 3)), timedelta(minutes=15))
        self.assertEqual(tp._real_age(datetime(2027, 3, 1, 9, 0), datetime(2027, 3, 1, 9, 20)), timedelta(minutes=20))


class OpeningTimes(Base):
    def test_failing_station_does_not_block(self):
        now = datetime(2027, 3, 1, 10, 0)
        calls = []

        def api(endpoint, params, retries=4):
            calls.append(params["id"])
            if params["id"] == "kaputt":
                raise RuntimeError("HTTP 500")
            return {"ok": True, "station": {"wholeDay": True, "openingTimes": []}}

        with mock.patch.object(tp, "_api_get", side_effect=api), mock.patch.object(tp.time, "sleep"):
            tp.update_opening_times(self.cfg, self.store, ["kaputt", "x", "y"], now)
            self.assertEqual(calls, ["kaputt"])
            self.assertIn("tried", self.store.hours()["kaputt"])
            tp.update_opening_times(self.cfg, self.store, ["kaputt", "x", "y"], now + timedelta(minutes=15))
            self.assertEqual(calls, ["kaputt", "x", "y"])
            # nach der Wartezeit kommt die fehlerhafte wieder dran
            tp.update_opening_times(self.cfg, self.store, ["kaputt", "x", "y"], now + timedelta(hours=7))
            self.assertEqual(calls[-1], "kaputt")
        h = self.store.hours()
        self.assertNotIn("fetched", h["kaputt"])
        self.assertTrue(h["x"]["wholeDay"])

    def test_success_clears_tried(self):
        now = datetime(2027, 3, 1, 10, 0)
        self.store.save_hours({"a": {"tried": "2027-02-01T10:00"}})
        with mock.patch.object(tp, "_api_get", return_value={"ok": True, "station": {"wholeDay": True}}), \
             mock.patch.object(tp.time, "sleep"):
            tp.update_opening_times(self.cfg, self.store, ["a"], now)
        self.assertEqual(self.store.hours()["a"]["fetched"], "2027-03-01T10:00")
        self.assertNotIn("tried", self.store.hours()["a"])


class Reports(Base):
    def test_last_monday(self):
        self.assertEqual(tp.last_monday(datetime(2026, 12, 23, 15, 0)), datetime(2026, 12, 21))
        self.assertEqual(tp.last_monday(datetime(2026, 12, 21, 5, 37)), datetime(2026, 12, 21))
        self.assertEqual(tp.last_monday(datetime(2026, 12, 27, 23, 59)), datetime(2026, 12, 21))

    def test_report_midweek_covers_full_week(self):
        self.fill(datetime(2026, 12, 7), datetime(2026, 12, 23, 15))
        with mock.patch.object(tp, "datetime", wraps=datetime) as dt, mock.patch.object(tp, "cmd_export"):
            dt.now.return_value = datetime(2026, 12, 23, 15, 0)       # Mittwoch
            tp.cmd_report(self.cfg)
        md = _read(os.path.join(self.cfg["storage"]["docs"], "reports", "F", "report_2026-KW51.md"))
        self.assertIn("Zeitraum: 14.12.2026 – 20.12.2026", md)
        self.assertIn("KW 51/2026", md)

    def test_title_uses_iso_year(self):
        base = tp.load_bases(self.cfg)[0]
        _, md = tp.render_report({}, {}, datetime(2029, 12, 31), datetime(2030, 1, 7), base)
        self.assertIn("KW 1/2030", md.splitlines()[0])


class ReportChanges(Base):
    def test_average_change_in_cent(self):
        """Mittlere Erhöhung/Senkung im Report in ct (Beispieldaten: mittags +5 ct, 18 Uhr −5 ct)."""
        self.fill(datetime(2026, 11, 23), datetime(2026, 12, 7))
        tp.write_reports(self.cfg, self.store, datetime(2026, 11, 30), datetime(2026, 12, 7))
        html = _read(os.path.join(self.cfg["storage"]["docs"], "reports", "F", "report_2026-KW49.html"))
        self.assertRegex(html, r"Erhöhungen meist [^(]*\(Ø \+5,0 ct\)")
        self.assertRegex(html, r"Senkungen meist [^(]*\(Ø -5,0 ct\)")

    def test_rebuild_reports_only(self):
        """--reports erneuert vorhandene Wochenreports, lässt fertige Monatsverläufe aber unverändert."""
        self.fill(datetime(2026, 11, 23), datetime(2026, 12, 9, 10))
        now, docs = datetime(2026, 12, 9, 10, 0), self.cfg["storage"]["docs"]
        rep, month = os.path.join(docs, "reports", "F", "report_2026-KW49.html"), os.path.join(docs, "data", "F", "min-2026-11.json")
        with mock.patch.object(tp, "datetime", wraps=datetime) as dt:
            dt.now.return_value = now
            tp.cmd_rebuild(self.cfg, now=now)
            good = _read(rep)
            _write(rep, "<p>alt</p>")
            os.utime(month, (1, 1))
            before = _read(month)
            tp.cmd_rebuild(self.cfg, now=now, reports_only=True)
        self.assertEqual(_read(rep), good)
        self.assertEqual((_read(month), os.path.getmtime(month)), (before, 1))


class Rebuild(Base):
    def test_rebuild_restores_months_and_reports(self):
        self.fill(datetime(2026, 11, 23), datetime(2026, 12, 9, 10))
        now = datetime(2026, 12, 9, 10, 0)
        with mock.patch.object(tp, "datetime", wraps=datetime) as dt:
            dt.now.return_value = now
            tp.cmd_rebuild(self.cfg, now=now)
        docs = self.cfg["storage"]["docs"]
        for b in tp.load_bases(self.cfg):
            for m in ("2026-11", "2026-12"):
                self.assertTrue(os.path.exists(os.path.join(docs, "data", b["id"], f"min-{m}.json")), (b["id"], m))
        f = os.path.join(docs, "reports", "F")
        self.assertEqual(sorted(os.listdir(f)), ["report_2026-KW48.html", "report_2026-KW48.md",
                                                 "report_2026-KW49.html", "report_2026-KW49.md"])
        nov = json.loads(_read(os.path.join(docs, "data", "F", "min-2026-11.json")))
        i = int((datetime(2026, 11, 24, 13) - datetime(2026, 11, 1)) / timedelta(minutes=15))
        self.assertEqual(nov["e5"]["min"][i], 1750)                    # mittags 1,75 €
        reports = json.loads(_read(os.path.join(docs, "data", "F", "reports.json")))
        self.assertEqual(len(reports), 2)

    def test_rebuild_starts_base_when_it_was_added(self):
        """Eine später hinzugekommene Base (erkennbar an ihren eigenen Tankstellen) bekommt keine Reports
        für Wochen, in denen ihr Umkreis nur teilweise abgerufen wurde; vorhandene bleiben unverändert."""
        t, end = datetime(2026, 11, 23), datetime(2026, 12, 16, 10)
        while t < end:
            snap = [station("a", 48.70, 9.59, 1.70)]
            if t >= datetime(2026, 12, 2, 9):                      # Mittwoch KW49: Base G kommt dazu
                snap.append(station("ost", 48.69, 9.95, 1.80))      # nur im Umkreis von G
            self.store.save_snapshot(t, snap)
            t += timedelta(hours=1)
        now = datetime(2026, 12, 16, 10, 0)
        g = os.path.join(self.cfg["storage"]["docs"], "reports", "G")
        os.makedirs(g)
        _write(os.path.join(g, "report_2026-KW50.html"), "<p>alt</p>")
        self.assertEqual(tp.base_starts(self.store, tp.load_bases(self.cfg), self.store.stations())["G"],
                         datetime(2026, 12, 2, 9))
        with mock.patch.object(tp, "datetime", wraps=datetime) as dt:
            dt.now.return_value = now
            tp.cmd_rebuild(self.cfg, now=now)
        self.assertEqual(_read(os.path.join(g, "report_2026-KW50.html")), "<p>alt</p>")   # nicht überschrieben
        self.assertFalse(os.path.exists(os.path.join(g, "report_2026-KW49.html")))     # G erst ab Mittwoch
        _write(os.path.join(g, "report_2026-KW49.html"), "<p>alt</p>")                  # --reports: vorhandene auch aus der Anlaufzeit
        with mock.patch.object(tp, "datetime", wraps=datetime) as dt:
            dt.now.return_value = now
            tp.cmd_rebuild(self.cfg, now=now, reports_only=True)
        self.assertNotIn("alt", _read(os.path.join(g, "report_2026-KW49.html")))
        self.assertNotIn("alt", _read(os.path.join(g, "report_2026-KW50.html")))
        self.assertFalse(os.path.exists(os.path.join(g, "report_2026-KW48.html")))
        f = os.path.join(self.cfg["storage"]["docs"], "reports", "F")
        self.assertTrue(os.path.exists(os.path.join(f, "report_2026-KW48.html")))
        self.assertTrue(os.path.exists(os.path.join(f, "report_2026-KW50.html")))


class Forecast(unittest.TestCase):
    def test_holidays(self):
        self.assertEqual(tp._easter(2027), date(2027, 3, 28))
        self.assertEqual(tp._easter(2028), date(2028, 4, 16))
        self.assertIn(date(2027, 5, 27), tp.holidays_bw(2027))       # Fronleichnam
        self.assertEqual(tp.fc_day_type(date(2026, 12, 24)), 1)       # Heiligabend (Donnerstag)
        self.assertEqual(tp.fc_day_type(date(2026, 12, 28)), 0)       # Montag
        self.assertEqual(tp.fc_day_type(date(2027, 1, 2)), 1)         # Samstag

    def test_model_learns_day_types(self):
        """Werktags +10 um 12 Uhr, am Wochenende keine Änderung: die Prognose muss beides treffen."""
        t0 = datetime(2026, 11, 2)                                  # Montag
        n = 21 * tp.FC_SLOTS
        a, p = [], 1700
        for k in range(n):
            t = t0 + timedelta(minutes=15 * k)
            if t.hour == 0 and t.minute == 0:
                p = 1700
            if t.hour == 12 and t.minute == 0 and tp.fc_day_type(t.date()) == 0:
                p += 10
            a.append(p)
        m = tp.FcModel(t0, {"s": [a]}, {}, n)
        k_fri = 18 * tp.FC_SLOTS + 10 * 4      # Freitag 20.11. 10:00
        k_sat = 19 * tp.FC_SLOTS + 10 * 4      # Samstag 21.11. 10:00
        pf, _ = m.predict("s", 0, a, k_fri, 4 * 4)
        ps, _ = m.predict("s", 0, a, k_sat, 4 * 4)
        self.assertAlmostEqual(pf - a[k_fri], 10, delta=2)
        self.assertAlmostEqual(ps - a[k_sat], 0, delta=2)

    def test_forecast_stops_at_rule_change(self):
        """Eine am 31.12. erstellte Prognose reicht nicht mit dem alten Muster in den 1.1. hinein."""
        t0, n = datetime(2026, 12, 10), 22 * tp.FC_SLOTS          # bis 31.12. 23:45
        a = [1700 + (10 if 48 <= k % tp.FC_SLOTS < 80 else 0) for k in range(n)]
        fc = {"t0": t0, "n": n, "grid": {"s": [a, a, a]}, "model": tp.FcModel(t0, {"s": [a, a, a]}, {}, n),
              "days": 22.0, "available_from": None, "errors": {"s": [[1.0, 10.0, 50] for _ in range(tp.FC_EVAL_H)]}}
        out = tp.fc_export(fc, {"s"}, t0 + timedelta(minutes=15 * (n - 1)))
        self.assertTrue(out["ok"])
        self.assertEqual(out["start"], "2027-01-01T00:00")
        self.assertTrue(all(v is None for v in out["stations"]["s"]["e5"]) if "s" in out["stations"] else True)
        fc["n"] = n - 8                                             # zwei Stunden früher: 21:45
        out = tp.fc_export(fc, {"s"}, t0 + timedelta(minutes=15 * (n - 9)))
        vals = out["stations"]["s"]["e5"]
        self.assertEqual(out["start"], "2026-12-31T22:00")
        self.assertTrue(vals[0] is not None and vals[1] is not None and all(v is None for v in vals[2:]))

    def test_breaks(self):
        self.assertEqual(max([datetime(2027, 1, 3) - timedelta(days=tp.FC_TRAIN_DAYS)]
                             + [b for b in tp.FC_BREAKS if b <= datetime(2027, 1, 3)]), datetime(2027, 1, 1))


if __name__ == "__main__":
    unittest.main()
