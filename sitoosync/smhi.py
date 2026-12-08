"""Väderdata från SMHI:s öppna data (meteorologiska observationer).

Ingen API-nyckel behövs. Datan hämtas per parameter och mätstation i två delar:
- corrected-archive: kvalitetskontrollerad historik, ungefär fram till för 3 månader sedan
- latest-months: de senaste ungefär 4 månaderna, ännu inte färdigkontrollerade

Dokumentation: https://opendata.smhi.se/apidocs/metobs/
"""
from __future__ import annotations

import json
import logging
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ = ZoneInfo("Europe/Stockholm")
except Exception:  # noqa: BLE001
    LOCAL_TZ = timezone.utc

log = logging.getLogger(__name__)

SMHI_BASE_URL = "https://opendata-download-metobs.smhi.se/api/version/1.0"


@dataclass(frozen=True)
class WeatherParameter:
    id: int          # SMHI:s parameternummer
    label: str
    hourly: bool     # True: timvärden som räknas om till dygn i svensk tid
    agg: str         # för timvärden: "sum", "mean" eller "max"


# Kolumnerna i sitoo.WeatherDaily väljs i proceduren sitoo.MergeWeather efter parameternumret.
PARAMETERS: list[WeatherParameter] = [
    WeatherParameter(2, "Medeltemperatur", False, ""),
    WeatherParameter(20, "Maxtemperatur", False, ""),
    WeatherParameter(19, "Mintemperatur", False, ""),
    WeatherParameter(5, "Nederbörd", False, ""),
    WeatherParameter(10, "Solskenstid", True, "sum"),
    WeatherParameter(16, "Molnighet", True, "mean"),
    WeatherParameter(4, "Vindhastighet", True, "mean"),
    WeatherParameter(21, "Byvind", True, "max"),
]

MIN_HOURS_PER_DAY = 20   # ett dygn av timvärden räknas bara om nästan alla timmar finns
MAX_STATION_KM = 100     # stationer längre bort än så används inte


class SmhiError(Exception):
    pass


class SmhiClient:
    def __init__(self, base_url: str = SMHI_BASE_URL, timeout: int = 120, retries: int = 3,
                 sleep: Callable[[float], None] = time.sleep):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self._sleep = sleep
        self.request_count = 0

    def _fetch(self, path: str) -> bytes | None:
        """GET mot SMHI. None om resursen saknas (404). Försöker igen vid serverfel."""
        url = self.base_url + path
        attempt = 0
        while True:
            attempt += 1
            self.request_count += 1
            req = urllib.request.Request(url, headers={"User-Agent": "sitoo-sync/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                    return resp.read()
            except urllib.error.HTTPError as err:
                if err.code == 404:
                    return None
                if err.code < 500 or attempt > self.retries:
                    raise SmhiError(f"SMHI svarade HTTP {err.code} på {path}") from None
                reason = f"HTTP {err.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                if attempt > self.retries:
                    raise SmhiError(f"Kunde inte nå SMHI ({path}): {err}") from None
                reason = str(err)
            wait = 5 * 3 ** (attempt - 1)
            log.info("SMHI: %s, försöker igen om %s s", reason, wait)
            self._sleep(wait)

    def stations(self, parameter: int) -> list[dict]:
        raw = self._fetch(f"/parameter/{parameter}.json")
        if raw is None:
            raise SmhiError(f"SMHI har ingen parameter {parameter}")
        return list(json.loads(raw.decode("utf-8")).get("station") or [])

    def data_csv(self, parameter: int, station: int, period: str) -> str | None:
        raw = self._fetch(f"/parameter/{parameter}/station/{station}/period/{period}/data.csv")
        if raw is None:
            return None
        try:
            return raw.decode("utf-8-sig")   # SMHI:s filer börjar med en BOM
        except UnicodeDecodeError:
            return raw.decode("latin-1")


# ------------------------------------------------------------ stationer
def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def nearest_station(stations: list[dict], lat: float, lon: float, now_ms: int | None = None,
                    max_km: float = MAX_STATION_KM) -> dict | None:
    """Närmaste station som är aktiv, har rapporterat de senaste två veckorna och ligger högst max_km bort."""
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    best, best_km = None, None
    for s in stations:
        try:
            slat, slon = float(s["latitude"]), float(s["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        if not s.get("active"):
            continue
        to = s.get("to")
        if to is not None and int(to) < now_ms - 14 * 86400 * 1000:
            continue
        km = distance_km(lat, lon, slat, slon)
        if best_km is None or km < best_km:
            best, best_km = s, km
    if best is None or best_km > max_km:
        return None
    return {**best, "distance_km": round(best_km, 1)}


# ------------------------------------------------------------ CSV
def _num(text: str) -> float | None:
    text = text.strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_csv(text: str) -> tuple[str, list[tuple[object, float]]]:
    """Tolkar SMHI:s CSV. Returnerar (enhet, värden).

    Dygnsvärden har kolumnen "Representativt dygn" och ger (date, värde).
    Timvärden har kolumnerna "Datum" och "Tid (UTC)" och ger (datetime i UTC, värde).
    """
    lines = text.splitlines()
    unit = ""
    for i, line in enumerate(lines):
        if line.startswith("Parameternamn") and i + 1 < len(lines):
            cols = lines[i + 1].split(";")
            if len(cols) >= 3:
                unit = cols[2].strip().lower()
            break
    header_idx = None
    for i, line in enumerate(lines):
        cols = [c.strip() for c in line.split(";")]
        if "Kvalitet" in cols and ("Representativt dygn" in cols or ("Datum" in cols and "Tid (UTC)" in cols)):
            header_idx = i
            break
    if header_idx is None:
        return unit, []
    header = [c.strip() for c in lines[header_idx].split(";")]
    value_idx = header.index("Kvalitet") - 1
    values: list[tuple[object, float]] = []
    if "Representativt dygn" in header:
        day_idx = header.index("Representativt dygn")
        for line in lines[header_idx + 1:]:
            cols = line.split(";")
            if len(cols) <= value_idx:
                continue
            v = _num(cols[value_idx])
            try:
                d = date.fromisoformat(cols[day_idx].strip())
            except ValueError:
                continue
            if v is not None:
                values.append((d, v))
    else:
        d_idx, t_idx = header.index("Datum"), header.index("Tid (UTC)")
        for line in lines[header_idx + 1:]:
            cols = line.split(";")
            if len(cols) <= value_idx:
                continue
            v = _num(cols[value_idx])
            try:
                ts = datetime.fromisoformat(f"{cols[d_idx].strip()}T{cols[t_idx].strip()}").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if v is not None:
                values.append((ts, v))
    return unit, values


def to_daily(param: WeatherParameter, unit: str, values: list[tuple[object, float]]) -> dict[date, float]:
    """Dygnsvärden per datum. Timvärden summeras eller medelvärdesbildas per dygn i svensk tid."""
    if not param.hourly:
        return {d: v for d, v in values}
    scale = 1.0
    if param.id == 10:   # solskenstid: redovisas i sekunder, sparas i timmar
        if unit.startswith("sek") or unit.startswith("second") or not unit:
            scale = 1 / 3600
        elif unit.startswith("min"):
            scale = 1 / 60
    per_day: dict[date, list[float]] = {}
    for ts, v in values:
        local = ts.astimezone(LOCAL_TZ).date()  # type: ignore[union-attr]
        per_day.setdefault(local, []).append(v * scale)
    result = {}
    for d, vs in per_day.items():
        if len(vs) < MIN_HOURS_PER_DAY:
            continue
        if param.agg == "sum":
            result[d] = sum(vs)
        elif param.agg == "max":
            result[d] = max(vs)
        else:
            result[d] = sum(vs) / len(vs)
    return result


def parse_location(text: str) -> tuple[float, float] | None:
    """"58.354, 11.222" -> (58.354, 11.222). Tomt -> None. Kastar ValueError vid fel."""
    text = (text or "").strip()
    if not text:
        return None
    parts = [p for p in text.replace(";", " ").replace(",", " ").split() if p]
    # Tillåt decimalkomma: "58,354 11,222" blir fyra delar
    if len(parts) == 4:
        parts = [f"{parts[0]}.{parts[1]}", f"{parts[2]}.{parts[3]}"]
    if len(parts) != 2:
        raise ValueError("ange latitud och longitud, t.ex. 58.354, 11.222")
    lat, lon = float(parts[0]), float(parts[1])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("latitud eller longitud utanför tillåtna värden")
    return lat, lon


def days_since_epoch(d: date) -> int:
    return (d - date(1970, 1, 1)).days


def epoch_day(n: int) -> date:
    return date(1970, 1, 1) + timedelta(days=n)
