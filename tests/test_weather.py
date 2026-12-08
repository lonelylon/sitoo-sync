"""Tester för väderhämtningen från SMHI, mot en låtsas-SMHI (lokal HTTP-server)."""
from __future__ import annotations

import json
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sitoosync import jobs as J
from sitoosync import smhi as W
from sitoosync.config import FIELD_BY_KEY, Config, ConfigError, parse_value

import test_sync as T

LAT, LON = 58.354, 11.222   # Smögen

DAILY_HEAD = (
    "Stationsnamn;Stationsnummer;Stationsnät;Mäthöjd (meter över marken)\n"
    "Måseskär A;81050;SMHI:s stationsnät;2.0\n\n"
    "Parameternamn;Beskrivning;Enhet\n"
    "Lufttemperatur;medelvärde 1 dygn, 1 gång/dygn, kl 00;degree celsius\n\n"
    "Från Datum Tid (UTC);Till Datum Tid (UTC);Representativt dygn;Lufttemperatur;Kvalitet;;Tidsutsnitt:\n"
)
HOURLY_HEAD = (
    "Stationsnamn;Stationsnummer;Stationsnät;Mäthöjd (meter över marken)\n"
    "Måseskär A;81050;SMHI:s stationsnät;2.0\n\n"
    "Parameternamn;Beskrivning;Enhet\n"
    "Solskenstid;summa 1 timme, 1 gång/tim;second\n\n"
    "Datum;Tid (UTC);Solskenstid;Kvalitet;;Tidsutsnitt:\n"
)


def daily_csv(values: dict[date, float]) -> str:
    rows = [f"{d} 00:00:00;{d + timedelta(days=1)} 00:00:00;{d};{v};G" for d, v in sorted(values.items())]
    if rows:
        rows[0] += ";;Kvalitetskontrollerade historiska data"
    return DAILY_HEAD + "\n".join(rows) + "\n"


def hourly_csv(days: list[date], seconds: float) -> str:
    rows = []
    for d in days:
        # Svenskt dygn = 23:00 UTC dagen före till 22:00 UTC (vintertid)
        start = datetime(d.year, d.month, d.day, tzinfo=W.LOCAL_TZ).astimezone(timezone.utc)
        for h in range(24):
            ts = start + timedelta(hours=h)
            rows.append(f"{ts:%Y-%m-%d};{ts:%H:%M:%S};{seconds};G")
    return HOURLY_HEAD + "\n".join(rows) + "\n"


NOW_MS = int(datetime.now(timezone.utc).timestamp() * 1000)
STATIONS = [
    {"key": "81050", "name": "Måseskär A", "latitude": 58.0937, "longitude": 11.3312, "active": True, "to": NOW_MS},
    {"key": "81220", "name": "Smögen", "latitude": 58.3571, "longitude": 11.2276, "active": False, "to": 0},
    {"key": "81350", "name": "Väderöarna A", "latitude": 58.576, "longitude": 11.0661, "active": True,
     "to": NOW_MS},
    {"key": "99999", "name": "Tyst station", "latitude": 58.35, "longitude": 11.22, "active": True,
     "to": NOW_MS - 60 * 86400 * 1000},
]


class FakeSmhi:
    def __init__(self):
        today = date.today()
        self.archive_days = {today - timedelta(days=200 - i): float(i) for i in range(100)}   # slutar för ~100 dagar sedan
        self.latest_days = {today - timedelta(days=120 - i): 1000.0 + i for i in range(118)}  # överlappar arkivet
        self.requests: list[str] = []
        self.fail_parameters: set[int] = set()

    def handle(self, path: str) -> tuple[int, str]:
        self.requests.append(path)
        prefix = "/api/version/1.0"
        p = path[len(prefix):]
        parts = p.strip("/").split("/")
        if parts[0] == "parameter" and len(parts) == 2:
            pid = int(parts[1].split(".")[0])
            if pid in self.fail_parameters:
                return 404, ""
            return 200, json.dumps({"station": STATIONS})
        if parts[0] == "parameter" and parts[2] == "station" and parts[4] == "period":
            pid, period = int(parts[1]), parts[5]
            days = self.archive_days if period == "corrected-archive" else self.latest_days
            if pid in (10, 16, 4, 21):
                return 200, hourly_csv(sorted(days), {10: 1800, 16: 50, 4: 6, 21: 12}[pid])
            return 200, daily_csv(days)
        return 404, ""


def start_smhi(fake: FakeSmhi):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            status, body = fake.handle(self.path)
            data = body.encode("utf-8-sig" if body.startswith("Stationsnamn") else "utf-8")
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class ParseTests(unittest.TestCase):
    def test_daily_csv_uses_representative_day(self):
        d = date(2025, 1, 1)
        unit, values = W.parse_csv(daily_csv({d: 3.4, d + timedelta(days=1): -2.5}))
        self.assertEqual(unit, "degree celsius")
        self.assertEqual(values, [(d, 3.4), (d + timedelta(days=1), -2.5)])

    def test_hourly_sunshine_summed_per_local_day_in_hours(self):
        d = date(2025, 1, 15)
        unit, values = W.parse_csv(hourly_csv([d], 1800))
        self.assertEqual(len(values), 24)
        daily = W.to_daily(next(p for p in W.PARAMETERS if p.id == 10), unit, values)
        self.assertEqual(list(daily), [d])
        self.assertAlmostEqual(daily[d], 12.0)

    def test_incomplete_hourly_day_skipped(self):
        d = date(2025, 1, 15)
        unit, values = W.parse_csv(hourly_csv([d], 1800))
        daily = W.to_daily(next(p for p in W.PARAMETERS if p.id == 16), unit, values[:10])
        self.assertEqual(daily, {})

    def test_cloud_cover_is_mean(self):
        d = date(2025, 1, 15)
        unit, values = W.parse_csv(hourly_csv([d], 50))
        daily = W.to_daily(next(p for p in W.PARAMETERS if p.id == 16), unit, values)
        self.assertAlmostEqual(daily[d], 50.0)

    def test_gust_is_daily_max(self):
        d = date(2025, 1, 15)
        unit, values = W.parse_csv(hourly_csv([d], 5))
        values[7] = (values[7][0], 17.5)
        daily = W.to_daily(next(p for p in W.PARAMETERS if p.id == 21), unit, values)
        self.assertEqual(daily[d], 17.5)
        mean = W.to_daily(next(p for p in W.PARAMETERS if p.id == 4), unit, values)
        self.assertAlmostEqual(mean[d], (23 * 5 + 17.5) / 24)

    def test_empty_and_odd_csv(self):
        self.assertEqual(W.parse_csv("")[1], [])
        self.assertEqual(W.parse_csv(DAILY_HEAD + "trasig rad\n2025-01-01;x;2025-01-01;;G\n")[1], [])

    def test_nearest_active_station(self):
        s = W.nearest_station(STATIONS, LAT, LON, now_ms=NOW_MS)
        self.assertEqual(s["key"], "81350")   # Smögen är nedlagd och den tysta har inte rapporterat
        self.assertGreater(s["distance_km"], 20)
        self.assertIsNone(W.nearest_station([], LAT, LON))
        self.assertIsNone(W.nearest_station(STATIONS, 65.0, 20.0, now_ms=NOW_MS))   # inget inom 100 km

    def test_parse_location(self):
        self.assertEqual(W.parse_location("58.354, 11.222"), (58.354, 11.222))
        self.assertEqual(W.parse_location("58,354 11,222"), (58.354, 11.222))
        self.assertIsNone(W.parse_location(" "))
        with self.assertRaises(ValueError):
            W.parse_location("Smögen")
        with self.assertRaises(ValueError):
            W.parse_location("158, 11")

    def test_location_setting(self):
        f = FIELD_BY_KEY["weather_location"]
        self.assertEqual(parse_value(f, "58,354 11,222"), "58.3540, 11.2220")
        with self.assertRaises(ConfigError):
            parse_value(f, "Smögen")
        values = {x.key: "x" for x in [k for k in FIELD_BY_KEY.values() if k.required]}
        values.update({"site_ids": "1", "mssql_port": 1433, "weather_location": "58.354, 11.222"})
        cfg = Config.from_values(values)
        self.assertEqual(cfg.weather_location, (58.354, 11.222))
        self.assertIn("weather", [j.name for j in J.build_jobs(cfg)])
        values["weather_location"] = ""
        self.assertNotIn("weather", [j.name for j in J.build_jobs(Config.from_values(values))])


class WeatherJobTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSmhi()
        self.server = start_smhi(self.fake)
        url = f"http://127.0.0.1:{self.server.server_address[1]}/api/version/1.0"
        self.db = T.FakeDb()
        self.cfg = T.make_cfg(weather_location=(LAT, LON), orders_from_date="2000-01-01")
        self.ctx = J.Context(cfg=self.cfg, api=None, db=self.db,
                             smhi=W.SmhiClient(url, timeout=10, sleep=lambda s: None))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def periods(self):
        return [r.rsplit("/", 2)[1] for r in self.fake.requests if "/period/" in r]

    def temp(self):
        t = self.db.tables["WeatherDaily"]
        return {d: v[2] for d, v in t.items() if 2 in v}

    def test_first_run_archive_then_latest_without_overwriting_archive(self):
        J.sync_weather(self.ctx)
        self.assertEqual(self.periods().count("corrected-archive"), len(W.PARAMETERS))
        temp = self.temp()
        last_archive = max(self.fake.archive_days)
        self.assertEqual(temp[last_archive.isoformat()], self.fake.archive_days[last_archive])
        newest = max(self.fake.latest_days)
        self.assertEqual(temp[newest.isoformat()], self.fake.latest_days[newest])
        self.assertEqual(len(temp), len(set(self.fake.archive_days) | set(self.fake.latest_days)))
        self.assertEqual(self.db.tables["WeatherStations"][2]["Name"], "Väderöarna A")
        self.assertIn(10, {p for v in self.db.tables["WeatherDaily"].values() for p in v})

    def test_second_run_only_latest_months(self):
        J.sync_weather(self.ctx)
        self.fake.requests.clear()
        self.fake.latest_days[max(self.fake.archive_days)] = -99.0   # preliminärt värde för en arkiverad dag
        J.sync_weather(self.ctx)
        self.assertNotIn("corrected-archive", self.periods())
        self.assertEqual(self.periods().count("latest-months"), len(W.PARAMETERS))
        last_archive = max(self.fake.archive_days)
        self.assertNotEqual(self.temp()[last_archive.isoformat()], -99.0)

    def test_archive_refetched_after_30_days_or_new_location(self):
        J.sync_weather(self.ctx)
        self.db.set_value("weather:archive", J.now_ts() - 31 * 86400)
        self.fake.requests.clear()
        J.sync_weather(self.ctx)
        self.assertIn("corrected-archive", self.periods())
        self.fake.requests.clear()
        self.ctx.cfg = T.make_cfg(weather_location=(58.0, 11.3), orders_from_date="2000-01-01")
        J.sync_weather(self.ctx)
        self.assertIn("corrected-archive", self.periods())

    def test_new_parameter_gets_its_archive(self):
        J.sync_weather(self.ctx)
        # Som en installation från innan byvind fanns: parametern har ingen sparad station
        del self.db.state["weather:station:21"]
        self.fake.requests.clear()
        J.sync_weather(self.ctx)
        archived = [r for r in self.fake.requests if r.endswith("corrected-archive/data.csv")]
        self.assertEqual(len(archived), 1)
        self.assertIn("/parameter/21/", archived[0])

    def test_start_from_oldest_order(self):
        cutoff = max(self.fake.archive_days) - timedelta(days=10)
        ts = int(datetime(cutoff.year, cutoff.month, cutoff.day, 12, tzinfo=timezone.utc).timestamp())
        self.db.tables["Orders"] = {1: {"orderdate": ts}}
        J.sync_weather(self.ctx)
        self.assertEqual(min(self.temp()), cutoff.isoformat())

    def test_failing_parameter_does_not_stop_others(self):
        self.fake.fail_parameters = {10}
        rows = J.sync_weather(self.ctx)
        self.assertGreater(rows, 0)
        self.assertNotIn(10, self.db.tables["WeatherStations"])
        # Arkivet räknas inte som klart, så nästa körning försöker igen
        self.assertIsNone(self.db.get_state("weather:archive")[0])

    def test_all_failing_raises(self):
        self.fake.fail_parameters = {p.id for p in W.PARAMETERS}
        with self.assertRaises(W.SmhiError):
            J.sync_weather(self.ctx)

    def test_no_station_nearby_is_not_an_error(self):
        self.ctx.cfg = T.make_cfg(weather_location=(65.0, 20.0), orders_from_date="2000-01-01")
        self.assertEqual(J.sync_weather(self.ctx), 0)
        self.assertNotIn("/period/", " ".join(self.fake.requests))
        self.assertIsNotNone(self.db.get_state("weather:archive")[0])

    def test_disabled_without_location(self):
        self.ctx.cfg = T.make_cfg()
        self.assertEqual(J.sync_weather(self.ctx), 0)
        self.assertEqual(self.fake.requests, [])


if __name__ == "__main__":
    unittest.main()
