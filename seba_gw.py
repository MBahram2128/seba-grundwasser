#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.2", "playwright>=1.40"]
# ///
"""
SEBA Hydrocenter – Grundwasser Karlsfeld
========================================

Ruft die Grundwasser-Messstellen der Gemeinde Karlsfeld aus dem SEBA Hydrocenter ab,
speichert den Verlauf lokal (SQLite) und wertet ihn aus.

Zwei Betriebsarten, gleiche Logik:
  * MCP-Server für Claude Desktop:   uv run seba_gw.py mcp
  * Kommandozeile / Aufgabenplanung: uv run seba_gw.py fetch

Weitere Befehle: init, set-token, token-status, refresh-token, history, raw, paths
(`uv run seba_gw.py --help`).

Das HTTP-Abrufen nutzt nur die Python-Standardbibliothek; das Paket `mcp` wird nur
für den MCP-Modus gebraucht.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

__version__ = "1.0.0"

# --------------------------------------------------------------------------------------
# Pfade & Konfiguration
# --------------------------------------------------------------------------------------

APP_NAME = "seba_gw"
TZ_LOCAL = dt.timezone(dt.timedelta(hours=1))  # nur Fallback, unten wird zoneinfo genutzt
try:
    from zoneinfo import ZoneInfo

    TZ_LOCAL = ZoneInfo("Europe/Berlin")  # type: ignore[assignment]
except Exception:  # pragma: no cover - Windows ohne tzdata
    pass


def data_dir() -> Path:
    """Datenordner: %LOCALAPPDATA%\\seba_gw (Windows), ~/Library/Application Support/seba_gw
    (macOS), ~/.local/share/seba_gw (Linux). Überschreibbar mit SEBA_GW_HOME."""
    if os.environ.get("SEBA_GW_HOME"):
        p = Path(os.environ["SEBA_GW_HOME"])
    elif sys.platform == "win32":
        p = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / APP_NAME
    elif sys.platform == "darwin":
        p = Path.home() / "Library" / "Application Support" / APP_NAME
    else:
        p = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


CONFIG_FILE = "config.json"
TOKEN_FILE = "token.json"
DB_FILE = "grundwasser.sqlite"
LOG_FILE = "seba_gw.log"

DEFAULT_CONFIG: dict[str, Any] = {
    "api_base": "https://seba-hydrocenter.com",
    "sensoren": {
        # gok_mnn = Geländeoberkante an der Messstelle in m ü. NN (Angabe Gemeinde/SEBA)
        "95857": {"name": "Krenmoosstraße", "gok_mnn": 488.64, "lage": ""},
        "95856": {"name": "Hochstraße", "gok_mnn": 484.11, "lage": ""},
        "95855": {"name": "Heizkraftwerk", "gok_mnn": 490.59, "lage": ""},
        "95854": {"name": "Frühlingsplatz", "gok_mnn": 492.28, "lage": ""},
        "95858": {"name": "Prinzenpark", "gok_mnn": 495.96, "lage": ""},
    },
    # Werte älter als das gelten als "veraltet / vorübergehend offline"
    "max_alter_stunden": 48,
    # Token wird erneuert, wenn er in weniger als so vielen Stunden abläuft
    "token_puffer_stunden": 24,
    # Einheit laut Gemeinde: mNN - GOK. "auto" erkennt das Vorzeichen selbst:
    #   Werte überwiegend <= 0  -> Wasserspiegel minus Gelände (steigender Wert = steigendes GW)
    #   Werte überwiegend  > 0  -> Flurabstand (steigender Wert = SINKENDES GW)
    # Alternativ fest: "mnn_minus_gok" oder "flurabstand".
    "konvention": "auto",
    # None = automatisch passend zur erkannten Konvention (SEBA Karlsfeld: "m ü. NN")
    "einheit_label": None,
    "haus": {
        "kellerboden_mnn": None,
        # Geländeoberkante am Haus in m ü. NN, falls bekannt (z. B. aus Lageplan/Baugesuch).
        # Dann wird zusätzlich ein grober Abstand Grundwasser <-> Kellerboden geschätzt.
        "gok_mnn": None,
    },
    # Automatische Token-Erneuerung. Siehe README, Abschnitt "Token automatisch erneuern".
    # methode: "playwright" (empfohlen) | "anfrage" | "manuell"
    "auth": {
        "methode": "playwright",
        # Gast-Link der Gemeinde Karlsfeld (öffnet SEBA ohne Passwort)
        "einstiegslink": "https://seba-hydrocenter.com/login?publicUser=gemeinde_karlsfeld",
        # Seite, von der der Link aufgerufen wird (falls SEBA die Herkunft prüft)
        "einstieg_referer": "https://www.karlsfeld.de/Grundwasserpegelstaende.n101.html",
        "playwright_timeout_s": 60,
        "anfrage": {
            "method": "POST",
            "url": "",
            "json": None,
            "form": None,
            "headers": {},
        },
        # Optional: Refresh-Token-Endpunkt (falls der Login einen refresh_token liefert).
        # Platzhalter {refresh_token} wird ersetzt.
        "refresh": {
            "method": "POST",
            "url": "",
            "json": {"refresh_token": "{refresh_token}"},
        },
    },
    "http_timeout_s": 30,
}

BROWSER_HEADERS = {
    "accept": "application/json",
    "accept-language": "de,de-DE;q=0.9,en;q=0.8",
    "content-type": "application/json; charset=utf-8",
    "referer": "https://seba-hydrocenter.com/analysis",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "cookie": "cookieconsent_status=dismiss",
}

log = logging.getLogger(APP_NAME)


def setup_logging(to_stderr: bool = True) -> None:
    """Loggt in Datei und – außer im MCP-Modus – nach stderr. Niemals nach stdout,
    weil stdout im MCP-Modus das Protokoll trägt."""
    log.setLevel(logging.INFO)
    if log.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(data_dir() / LOG_FILE, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if to_stderr:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        sh.setLevel(logging.WARNING)
        log.addHandler(sh)


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> dict[str, Any]:
    path = data_dir() / CONFIG_FILE
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False), encoding="utf-8")
        return _env_overrides(json.loads(json.dumps(DEFAULT_CONFIG)))
    user = json.loads(path.read_text(encoding="utf-8"))
    cfg = _deep_merge(DEFAULT_CONFIG, user)
    # Sensoren werden nicht gemerged, sondern komplett aus der Datei genommen
    if "sensoren" in user:
        cfg["sensoren"] = user["sensoren"]
    return _env_overrides(cfg)


def _env_overrides(cfg: dict[str, Any]) -> dict[str, Any]:
    """Für den Betrieb in GitHub Actions: Einstiegslink kommt aus einem Secret."""
    link = os.environ.get("SEBA_EINSTIEGSLINK", "").strip()
    if link:
        cfg["auth"]["methode"] = "playwright"
        cfg["auth"]["einstiegslink"] = link
    ref = os.environ.get("SEBA_EINSTIEG_REFERER", "").strip()
    if ref:
        cfg["auth"]["einstieg_referer"] = ref
    return cfg


# --------------------------------------------------------------------------------------
# Token-Verwaltung (JWT)
# --------------------------------------------------------------------------------------

JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{10,}")


class TokenError(RuntimeError):
    """Kein gültiger Token vorhanden und automatische Erneuerung nicht möglich."""


def jwt_payload(token: str) -> dict[str, Any]:
    """Dekodiert den Payload eines JWT ohne Signaturprüfung (nur für exp/username)."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Kein gültiges JWT: {e}") from e


def mask(token: str | None) -> str:
    if not token:
        return "—"
    return f"{token[:10]}…{token[-6:]}"


@dataclass
class TokenInfo:
    token: str
    refresh_token: str | None
    exp: dt.datetime
    username: str | None

    @property
    def remaining(self) -> dt.timedelta:
        return self.exp - dt.datetime.now(dt.timezone.utc)


def _token_path() -> Path:
    return data_dir() / TOKEN_FILE


def save_token(token: str, refresh_token: str | None = None) -> TokenInfo:
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    payload = jwt_payload(token)
    if "exp" not in payload:
        raise ValueError("Token enthält kein exp-Claim.")
    data = {
        "token": token,
        "refresh_token": refresh_token,
        "gespeichert": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    p = _token_path()
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    info = read_token()
    assert info is not None
    log.info("Token gespeichert (%s), gültig bis %s", mask(token), info.exp.isoformat())
    return info


def read_token() -> TokenInfo | None:
    p = _token_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        payload = jwt_payload(data["token"])
        return TokenInfo(
            token=data["token"],
            refresh_token=data.get("refresh_token"),
            exp=dt.datetime.fromtimestamp(int(payload["exp"]), dt.timezone.utc),
            username=payload.get("username"),
        )
    except Exception as e:  # noqa: BLE001
        log.error("Token-Datei unlesbar: %s", e)
        return None


def _http(method: str, url: str, *, headers: dict[str, str] | None = None,
          body: bytes | None = None, timeout: float = 30) -> tuple[int, str, str]:
    """Einfache HTTP-Anfrage. Gibt (Status, finale URL, Text) zurück."""
    req = urllib.request.Request(url, data=body, method=method.upper())
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            return resp.status, resp.geturl(), text
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", errors="replace") if e.fp else ""
        return e.code, url, text


def _run_template(tpl: dict[str, Any], cfg: dict[str, Any], refresh_token: str | None = None
                  ) -> tuple[str | None, str | None]:
    """Führt die konfigurierte Login-/Refresh-Anfrage aus und sucht im Ergebnis
    (JSON, Text oder Redirect-URL) nach einem JWT und einem refresh_token."""
    url = (tpl.get("url") or "").strip()
    if not url:
        return None, None

    def subst(obj: Any) -> Any:
        if isinstance(obj, str):
            return obj.replace("{refresh_token}", refresh_token or "")
        if isinstance(obj, dict):
            return {k: subst(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [subst(v) for v in obj]
        return obj

    headers = {k: v for k, v in BROWSER_HEADERS.items()}
    headers.update(tpl.get("headers") or {})
    body: bytes | None = None
    if tpl.get("json") is not None:
        body = json.dumps(subst(tpl["json"])).encode()
        headers["content-type"] = "application/json"
    elif tpl.get("form") is not None:
        body = urllib.parse.urlencode(subst(tpl["form"])).encode()
        headers["content-type"] = "application/x-www-form-urlencoded"
    else:
        headers.pop("content-type", None)

    status, final_url, text = _http(tpl.get("method", "POST"), subst(url), headers=headers,
                                    body=body, timeout=cfg["http_timeout_s"])
    log.info("Auth-Anfrage %s %s -> HTTP %s", tpl.get("method", "POST"), url.split("?")[0], status)
    if status >= 400:
        return None, None

    new_refresh = None
    try:
        data = json.loads(text)
        for k, v in _walk_items(data):
            if isinstance(v, str) and "refresh" in k.lower() and not JWT_RE.fullmatch(v):
                new_refresh = v
    except json.JSONDecodeError:
        pass
    m = JWT_RE.search(text) or JWT_RE.search(final_url)
    return (m.group(0) if m else None), new_refresh


def _token_via_playwright_sync(cfg: dict[str, Any]) -> str | None:
    """Öffnet den Einstiegslink der Gemeinde in einem unsichtbaren Chromium und liest den
    Bearer-Token mit, den die SEBA-Web-App selbst an ihre API schickt. Fallback: JWT in
    localStorage, sessionStorage oder Cookies suchen."""
    from playwright.sync_api import sync_playwright  # erst hier importieren (optional)

    auth = cfg.get("auth") or {}
    link = (auth.get("einstiegslink") or "").strip()
    if not link:
        log.error("auth.methode = playwright, aber auth.einstiegslink ist leer.")
        return None
    api = urllib.parse.urlparse(cfg["api_base"])
    timeout_ms = int(float(auth.get("playwright_timeout_s", 60)) * 1000)
    found: list[str] = []

    def on_request(req: Any) -> None:
        u = urllib.parse.urlparse(req.url)
        a = req.headers.get("authorization", "")
        if u.netloc == api.netloc and "/api/" in u.path and a.lower().startswith("bearer "):
            tok = a[7:].strip()
            if JWT_RE.fullmatch(tok) and tok not in found:
                found.append(tok)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(locale="de-DE", timezone_id="Europe/Berlin")
            ctx.add_cookies([{"name": "cookieconsent_status", "value": "dismiss",
                              "domain": api.hostname or "", "path": "/"}])
            page = ctx.new_page()
            page.on("request", on_request)
            referer = (auth.get("einstieg_referer") or "").strip() or None
            page.goto(link, wait_until="domcontentloaded", timeout=timeout_ms, referer=referer)
            # Warten, bis die App ihre ersten API-Aufrufe macht
            deadline = time.monotonic() + timeout_ms / 1000
            while not found and time.monotonic() < deadline:
                page.wait_for_timeout(500)
                if time.monotonic() > deadline - timeout_ms / 2000 and "/analysis" not in page.url:
                    # Halbe Zeit ohne API-Aufruf: Analyse-Seite aufrufen, die lädt Sensorwerte
                    page.goto(f"{api.scheme}://{api.netloc}/analysis",
                              wait_until="domcontentloaded", timeout=timeout_ms)
            if not found:
                blob = page.evaluate(
                    "() => JSON.stringify([Object.entries(localStorage),"
                    " Object.entries(sessionStorage)])")
                blob += json.dumps([c.get("value", "") for c in ctx.cookies()])
                found += JWT_RE.findall(blob)
        finally:
            browser.close()

    # Den am längsten gültigen Token nehmen
    best, best_exp = None, 0
    for tok in found:
        try:
            exp = int(jwt_payload(tok).get("exp", 0))
        except ValueError:
            continue
        if exp > best_exp:
            best, best_exp = tok, exp
    log.info("Playwright: %s", f"Token gefunden ({mask(best)})" if best else "kein Token gefunden")
    return best


def token_via_playwright(cfg: dict[str, Any]) -> str | None:
    """Wrapper: läuft in eigenem Thread, weil die Sync-API von Playwright nicht innerhalb
    einer laufenden asyncio-Schleife (MCP-Server) gestartet werden darf."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        with ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(_token_via_playwright_sync, cfg).result()
    except ImportError:
        log.error("Playwright fehlt. Einmalig ausführen: uv run --script seba_gw.py install-browser")
    except Exception as e:  # noqa: BLE001
        log.error("Playwright-Tokenabruf fehlgeschlagen: %s", e)
    return None


def renew_token(cfg: dict[str, Any], current: TokenInfo | None) -> TokenInfo | None:
    """Versucht, automatisch einen neuen Token zu holen. None, wenn nicht möglich."""
    auth = cfg.get("auth") or {}
    if auth.get("methode") == "playwright":
        tok = token_via_playwright(cfg)
        if tok and jwt_payload(tok).get("exp", 0) > time.time() + 3600:
            return save_token(tok)
        log.error("Playwright lieferte keinen (neueren) gültigen Token.")
        return None
    if current and current.refresh_token and (auth.get("refresh") or {}).get("url"):
        tok, ref = _run_template(auth["refresh"], cfg, current.refresh_token)
        if tok:
            return save_token(tok, ref or current.refresh_token)
        log.warning("Refresh-Token-Erneuerung fehlgeschlagen, versuche Login-Anfrage.")
    if auth.get("methode") == "anfrage":
        tok, ref = _run_template(auth.get("anfrage") or {}, cfg)
        if tok:
            return save_token(tok, ref)
        log.error("Login-Anfrage lieferte keinen Token.")
    return None


ANLEITUNG_TOKEN = (
    "Automatisch: in config.json auth.methode = \"playwright\" und auth.einstiegslink setzen. "
    "Von Hand:SEBA Hydrocenter über den Link der Gemeinde "
    "Karlsfeld öffnen → F12 → Reiter Netzwerk → Filter „sensor_values“ → eine Anfrage anklicken → "
    "unter Request Headers den Wert hinter „authorization: Bearer “ kopieren → dann "
    "`uv run seba_gw.py set-token` ausführen (oder in Claude: „SEBA-Token setzen“ und einfügen)."
)


def _token_from_env(info: TokenInfo | None) -> TokenInfo | None:
    """GitHub Actions: Token aus dem Secret SEBA_TOKEN übernehmen, wenn er neuer ist."""
    env_tok = os.environ.get("SEBA_TOKEN", "").strip()
    if not env_tok:
        return info
    if env_tok.lower().startswith("bearer "):
        env_tok = env_tok[7:].strip()
    try:
        exp = int(jwt_payload(env_tok)["exp"])
    except (ValueError, KeyError):
        log.error("Secret SEBA_TOKEN ist kein gültiger Token.")
        return info
    if info is None or exp > info.exp.timestamp():
        return save_token(env_tok)
    return info


def get_valid_token(cfg: dict[str, Any], force_renew: bool = False) -> TokenInfo:
    info = _token_from_env(read_token())
    puffer = dt.timedelta(hours=float(cfg.get("token_puffer_stunden", 24)))
    if info and not force_renew and info.remaining > puffer:
        return info
    renewed = renew_token(cfg, info)
    if renewed:
        return renewed
    if info and info.remaining > dt.timedelta(minutes=5) and not force_renew:
        log.warning("Token läuft bald ab (%s) und konnte nicht automatisch erneuert werden.",
                    info.exp.astimezone(TZ_LOCAL).strftime("%d.%m.%Y %H:%M"))
        return info
    raise TokenError(
        ("Der SEBA-Token ist abgelaufen" if info else "Es ist noch kein SEBA-Token hinterlegt")
        + " und konnte nicht automatisch erneuert werden. " + ANLEITUNG_TOKEN
    )


# --------------------------------------------------------------------------------------
# Abruf & Parsing
# --------------------------------------------------------------------------------------

VALUE_KEYS = {"value", "val", "v", "wert", "y", "measurement", "measured_value",
              "last_value", "lastvalue", "current_value", "currentvalue"}
TIME_KEYS = {"timestamp", "time", "ts", "date", "datetime", "t", "x", "measured_at",
             "measuredat", "created_at", "date_time", "last_value_timestamp",
             "lastvaluetimestamp", "last_timestamp", "lasttimestamp", "zeitpunkt"}


def _walk_items(obj: Any, prefix: str = "") -> Iterable[tuple[str, Any]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k), v
            yield from _walk_items(v, str(k))
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_items(v, prefix)


def parse_time(v: Any) -> dt.datetime | None:
    try:
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            x = float(v)
            if x > 1e12:      # Millisekunden
                x /= 1000.0
            if not (9.0e8 < x < 4.0e9):
                return None
            return dt.datetime.fromtimestamp(x, dt.timezone.utc)
        if isinstance(v, str):
            s = v.strip()
            if re.fullmatch(r"\d{10,13}", s):
                return parse_time(int(s))
            s = s.replace("Z", "+00:00")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?.*", s):
                s = s.replace(" ", "T", 1)
            d = dt.datetime.fromisoformat(s)
            if d.tzinfo is None:  # SEBA liefert i. d. R. lokale Zeit, wenn ohne Zone
                d = d.replace(tzinfo=TZ_LOCAL)
            return d.astimezone(dt.timezone.utc)
    except Exception:  # noqa: BLE001
        return None
    return None


def parse_value(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", ".")
        try:
            return float(s)
        except ValueError:
            return None
    return None


def extract_points(obj: Any) -> list[tuple[dt.datetime, float]]:
    """Sucht im JSON nach Messpunkten. Erkennt
       * Objekte mit Wert- und Zeit-Schlüssel ({"timestamp":…, "value":…} u. ä.)
       * Paare [zeit, wert] (typisch für Diagramm-Daten)
    """
    pts: list[tuple[dt.datetime, float]] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            lower = {str(k).lower(): k for k in o}
            vkey = next((lower[k] for k in lower if k in VALUE_KEYS), None)
            tkey = next((lower[k] for k in lower if k in TIME_KEYS), None)
            if tkey is None:
                tkey = next((lower[k] for k in lower
                             if ("time" in k or "date" in k) and "update" not in k), None)
            if vkey is not None and tkey is not None:
                t, val = parse_time(o[tkey]), parse_value(o[vkey])
                if t is not None and val is not None:
                    pts.append((t, val))
            for v in o.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            # [zeit, wert] oder [zeit, wert, statuskennung] (SEBA: [ms, m ü. NN, 32768])
            if 2 <= len(o) <= 4 and not any(isinstance(x, (dict, list)) for x in o):
                t, val = parse_time(o[0]), parse_value(o[1])
                if t is not None and val is not None:
                    pts.append((t, val))
                    return
            for v in o:
                walk(v)

    walk(obj)
    return sorted(set(pts))


def extract_unit(obj: Any) -> str | None:
    for k, v in _walk_items(obj):
        if k.lower() in {"unit", "einheit", "unit_name", "unitname", "unit_symbol"} \
                and isinstance(v, str) and v.strip():
            return v.strip()
    return None


class ApiError(RuntimeError):
    pass


def fetch_sensor_raw(cfg: dict[str, Any], sensor_id: str, token: TokenInfo) -> Any:
    url = f"{cfg['api_base'].rstrip('/')}/api/sensor_values?ids={urllib.parse.quote(sensor_id)}"
    headers = dict(BROWSER_HEADERS)
    headers["authorization"] = f"Bearer {token.token}"
    last_err = ""
    for attempt in range(3):
        status, _, text = _http("GET", url, headers=headers, timeout=cfg["http_timeout_s"])
        if status == 200:
            try:
                return json.loads(text)
            except json.JSONDecodeError as e:
                raise ApiError(f"Antwort für Sensor {sensor_id} ist kein JSON: {e}") from e
        if status in (401, 403):
            raise PermissionError(f"HTTP {status}")
        last_err = f"HTTP {status}: {text[:200]}"
        time.sleep(2 * (attempt + 1))
    raise ApiError(f"Sensor {sensor_id}: {last_err}")


# --------------------------------------------------------------------------------------
# Speicher (SQLite)
# --------------------------------------------------------------------------------------

def db() -> sqlite3.Connection:
    con = sqlite3.connect(data_dir() / DB_FILE)
    con.execute("""CREATE TABLE IF NOT EXISTS messwerte (
        sensor_id TEXT NOT NULL,
        zeit_utc  TEXT NOT NULL,
        wert      REAL NOT NULL,
        abgerufen_utc TEXT NOT NULL,
        PRIMARY KEY (sensor_id, zeit_utc))""")
    con.execute("""CREATE TABLE IF NOT EXISTS abrufe (
        zeit_utc TEXT NOT NULL, sensor_id TEXT NOT NULL, ok INTEGER NOT NULL, meldung TEXT)""")
    return con


def store(con: sqlite3.Connection, sensor_id: str, pts: list[tuple[dt.datetime, float]]) -> int:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    cur = con.executemany(
        "INSERT OR IGNORE INTO messwerte(sensor_id, zeit_utc, wert, abgerufen_utc) VALUES (?,?,?,?)",
        [(sensor_id, t.astimezone(dt.timezone.utc).isoformat(), v, now) for t, v in pts],
    )
    con.commit()
    return cur.rowcount or 0


def series(con: sqlite3.Connection, sensor_id: str, since: dt.datetime | None = None
           ) -> list[tuple[dt.datetime, float]]:
    q = "SELECT zeit_utc, wert FROM messwerte WHERE sensor_id=?"
    args: list[Any] = [sensor_id]
    if since:
        q += " AND zeit_utc >= ?"
        args.append(since.astimezone(dt.timezone.utc).isoformat())
    q += " ORDER BY zeit_utc"
    return [(dt.datetime.fromisoformat(t), v) for t, v in con.execute(q, args)]


# --------------------------------------------------------------------------------------
# Auswertung
# --------------------------------------------------------------------------------------

@dataclass
class StationResult:
    sensor_id: str
    name: str
    lage: str = ""
    wert: float | None = None
    zeit: dt.datetime | None = None
    alter: dt.timedelta | None = None
    veraltet: bool = False
    fehler: str | None = None
    d24: float | None = None
    d7: float | None = None
    d30: float | None = None
    min30: float | None = None
    max30: float | None = None
    min_all: float | None = None
    max_all: float | None = None
    min_all_zeit: dt.datetime | None = None
    max_all_zeit: dt.datetime | None = None
    mittel_all: float | None = None
    verlauf_start: dt.datetime | None = None
    gok: float | None = None

    def flur(self, level: float | None) -> float | None:
        """Flurabstand (m unter GOK) für eine absolute Höhe in m ü. NN."""
        if self.gok is None or level is None:
            return None
        return round(self.gok - level, 3)
    einheit_api: str | None = None
    rohdaten: Any = None
    neue_werte: int = 0
    punkte_gesamt: int = 0
    verlauf_tage: float | None = None


@dataclass
class Report:
    abgerufen: dt.datetime
    stationen: list[StationResult]
    konvention: str
    token_exp: dt.datetime | None
    token_hinweis: str | None = None
    hinweise: list[str] = field(default_factory=list)


def _value_at(pts: list[tuple[dt.datetime, float]], target: dt.datetime,
              tol: dt.timedelta) -> float | None:
    best = None
    for t, v in pts:
        d = abs(t - target)
        if d <= tol and (best is None or d < best[0]):
            best = (d, v)
    return best[1] if best else None


def detect_convention(cfg: dict[str, Any], values: list[float]) -> str:
    """mnn = absolute Höhe des Wasserspiegels in m ü. NN (SEBA Karlsfeld, Werte ~490),
    mnn_minus_gok = Wasserspiegel minus Gelände (≤ 0), flurabstand = Tiefe unter Gelände (> 0)."""
    k = cfg.get("konvention", "auto")
    if k in ("mnn", "mnn_minus_gok", "flurabstand"):
        return k
    if not values:
        return "mnn"
    med = sorted(values)[len(values) // 2]
    if med > 50:
        return "mnn"
    return "flurabstand" if med > 0 else "mnn_minus_gok"


UNIT_LABELS = {"mnn": "m ü. NN", "mnn_minus_gok": "m (mNN − GOK)", "flurabstand": "m unter GOK"}


def unit_label(cfg: dict[str, Any], konv: str) -> str:
    return cfg.get("einheit_label") or UNIT_LABELS.get(konv, "m")


def run_fetch(cfg: dict[str, Any]) -> Report:
    """Holt alle Sensoren, speichert, wertet aus. Wirft TokenError, wenn kein Token geht."""
    token = get_valid_token(cfg)
    con = db()
    now = dt.datetime.now(dt.timezone.utc)
    max_alter = dt.timedelta(hours=float(cfg.get("max_alter_stunden", 48)))
    results: list[StationResult] = []
    renewed_after_401 = False

    for sid, meta in cfg["sensoren"].items():
        meta = meta if isinstance(meta, dict) else {"name": str(meta)}
        r = StationResult(sensor_id=sid, name=meta.get("name", sid), lage=meta.get("lage", ""),
                          gok=parse_value(meta.get("gok_mnn")))
        try:
            try:
                raw = fetch_sensor_raw(cfg, sid, token)
            except PermissionError:
                if renewed_after_401:
                    raise
                log.warning("401/403 von SEBA – versuche Token-Erneuerung.")
                token = get_valid_token(cfg, force_renew=True)
                renewed_after_401 = True
                raw = fetch_sensor_raw(cfg, sid, token)
            pts = extract_points(raw)
            r.einheit_api = extract_unit(raw)
            if not pts:
                r.rohdaten = raw
                raise ApiError("Antwort enthielt keine erkennbaren Messwerte "
                               f"(Rohdaten: data/rohdaten_{sid}.json bzw. `seba_gw.py raw {sid}`)")
            r.neue_werte = store(con, sid, pts)
            con.execute("INSERT INTO abrufe VALUES (?,?,1,?)", (now.isoformat(), sid, None))
        except TokenError:
            raise
        except Exception as e:  # noqa: BLE001
            r.fehler = str(e)
            con.execute("INSERT INTO abrufe VALUES (?,?,0,?)", (now.isoformat(), sid, str(e)[:500]))
            log.error("Sensor %s (%s): %s", sid, r.name, e)
        con.commit()

        hist = series(con, sid)
        r.punkte_gesamt = len(hist)
        if hist:
            r.zeit, r.wert = hist[-1]
            r.alter = now - r.zeit
            r.veraltet = r.alter > max_alter
            r.verlauf_tage = (hist[-1][0] - hist[0][0]).total_seconds() / 86400
            tmin = min(hist, key=lambda p: p[1])
            tmax = max(hist, key=lambda p: p[1])
            r.min_all, r.min_all_zeit = tmin[1], tmin[0]
            r.max_all, r.max_all_zeit = tmax[1], tmax[0]
            r.mittel_all = round(sum(v for _, v in hist) / len(hist), 3)
            r.verlauf_start = hist[0][0]
            last30 = [v for t, v in hist if t >= r.zeit - dt.timedelta(days=30)]
            r.min30, r.max30 = min(last30), max(last30)
            for attr, days, tol in (("d24", 1, dt.timedelta(hours=6)),
                                    ("d7", 7, dt.timedelta(days=1)),
                                    ("d30", 30, dt.timedelta(days=3))):
                ref = _value_at(hist, r.zeit - dt.timedelta(days=days), tol)
                if ref is not None:
                    setattr(r, attr, round(r.wert - ref, 3))
        results.append(r)

    konv = detect_convention(cfg, [r.wert for r in results if r.wert is not None])
    rep = Report(abgerufen=now, stationen=results, konvention=konv, token_exp=token.exp)
    if token.remaining < dt.timedelta(hours=float(cfg.get("token_puffer_stunden", 24))):
        rep.token_hinweis = ("Token läuft am "
                             + token.exp.astimezone(TZ_LOCAL).strftime("%d.%m.%Y um %H:%M")
                             + " ab und konnte nicht automatisch erneuert werden. " + ANLEITUNG_TOKEN)
    return rep


# --------------------------------------------------------------------------------------
# Darstellung
# --------------------------------------------------------------------------------------

def _fmt(v: float | None, signed: bool = False, nd: int = 2) -> str:
    if v is None:
        return "—"
    s = f"{v:+.{nd}f}" if signed else f"{v:.{nd}f}"
    return s.replace(".", ",")


def _fmt_age(td: dt.timedelta | None) -> str:
    if td is None:
        return "—"
    h = td.total_seconds() / 3600
    return f"{h:.0f} h" if h < 48 else f"{h / 24:.1f} Tage".replace(".", ",")


def _trend_word(delta: float | None, konv: str) -> str:
    if delta is None:
        return "—"
    if abs(delta) < 0.01:
        return "gleichbleibend"
    rising_water = delta > 0 if konv in ("mnn", "mnn_minus_gok") else delta < 0
    return "Grundwasser steigt" if rising_water else "Grundwasser fällt"


def _keller_estimate(cfg: dict[str, Any], wert: float, konv: str) -> float | None:
    haus = cfg.get("haus") or {}
    gok, kb = haus.get("gok_mnn"), haus.get("kellerboden_mnn")
    if kb is None:
        return None
    if konv == "mnn":
        spiegel = wert
    elif gok is None:
        return None
    else:
        spiegel = gok + wert if konv == "mnn_minus_gok" else gok - wert
    return spiegel - kb  # negativ = unter Kellerboden


def render_report(rep: Report, cfg: dict[str, Any]) -> str:
    unit = unit_label(cfg, rep.konvention)
    loc = lambda d: d.astimezone(TZ_LOCAL).strftime("%d.%m.%Y %H:%M")  # noqa: E731
    day = lambda d: d.astimezone(TZ_LOCAL).strftime("%d.%m.%Y") if d else "—"  # noqa: E731
    erklaerung = {
        "mnn": "Die Werte sind die absolute Höhe des Grundwasserspiegels in m ü. NN (kein "
               "Flurabstand). Steigender Wert = steigendes Grundwasser. Absolute Höhen "
               "verschiedener Messstellen nicht direkt vergleichen (Grundwassergefälle).",
        "mnn_minus_gok": "Werte ≤ 0 = Wasserspiegel unter Gelände; ein steigender Wert bedeutet "
                         "steigendes Grundwasser.",
        "flurabstand": "Die Werte sind positiv und werden als Flurabstand gelesen (Tiefe unter "
                       "Gelände): ein steigender Wert bedeutet SINKENDES Grundwasser.",
    }[rep.konvention]
    lines = [
        f"## Grundwasser Karlsfeld (SEBA Hydrocenter) – Abruf {loc(rep.abgerufen)}",
        "",
        f"Einheit aller Werte: **{unit}**. " + erklaerung,
        "",
        f"| Messstelle | Stand [{unit}] | Flurabstand [m u. GOK] | Messzeit | Alter | Δ 24 h | Δ 7 T "
        "| Δ 30 T | Trend (7 T) | Mittel seit Beginn | Höchststand (Datum) | Status |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    stale, errors = [], []
    for r in rep.stationen:
        # Flurabstand nur bei absoluten Höhen (m ü. NN) und bekannter GOK der Messstelle
        flur = lambda lvl, r=r: (_fmt(r.flur(lvl)) if rep.konvention == "mnn"  # noqa: E731
                                 and r.flur(lvl) is not None else "—")
        flur_kl = lambda lvl, r=r: (f" ({_fmt(r.flur(lvl))} u. GOK)"  # noqa: E731
                                    if rep.konvention == "mnn" and r.flur(lvl) is not None else "")
        if r.wert is None:
            status = "❌ keine Daten" + (f" ({r.fehler[:80]})" if r.fehler else "")
            errors.append(r.name)
            lines.append(f"| {r.name} ({r.sensor_id}) | — | — | — | — | — | — | — | — | — | — | {status} |")
            continue
        if r.veraltet:
            status = "⚠️ veraltet / vorübergehend offline"
            stale.append(r.name)
            stand = f"~~{_fmt(r.wert)}~~"
        else:
            status = "✅ aktuell" + (" (Abruf-Fehler, letzter Wert aus Speicher)" if r.fehler else "")
            stand = f"**{_fmt(r.wert)}**"
        lines.append(
            f"| {r.name} ({r.sensor_id}) | {stand} | {flur(r.wert)} | {loc(r.zeit)} | "
            f"{_fmt_age(r.alter)} | "
            f"{_fmt(r.d24, True)} | {_fmt(r.d7, True)} | {_fmt(r.d30, True)} | "
            f"{_trend_word(r.d7 if r.d7 is not None else r.d24, rep.konvention) if not r.veraltet else '—'} | "
            f"{_fmt(r.mittel_all)}{flur_kl(r.mittel_all)} (seit {day(r.verlauf_start)}) | "
            f"{_fmt(r.max_all if rep.konvention != 'flurabstand' else r.min_all)}"
            f"{flur_kl(r.max_all) if rep.konvention == 'mnn' else ''} "
            f"({day(r.max_all_zeit if rep.konvention != 'flurabstand' else r.min_all_zeit)}) | {status} |"
        )

    aktuelle = [r for r in rep.stationen if r.wert is not None and not r.veraltet]
    lines.append("")
    if aktuelle:
        d7s = [r.d7 for r in aktuelle if r.d7 is not None]
        if rep.konvention != "mnn":  # absolute Höhen verschiedener Orte nicht mitteln
            mean = sum(r.wert for r in aktuelle) / len(aktuelle)  # type: ignore[misc]
            lines.append(f"**Mittel der {len(aktuelle)} aktuellen Messstellen:** {_fmt(mean)} {unit}")
        if d7s:
            m7 = sum(d7s) / len(d7s)
            lines.append(f"**Mittlere Änderung 7 Tage ({len(d7s)} aktuelle Messstellen):** "
                         f"{_fmt(m7, True)} m ({_trend_word(m7, rep.konvention)})")
        for r in aktuelle:
            if r.wert is None:
                continue
            fa = r.flur(r.wert) if rep.konvention == "mnn" else None
            if fa is not None and fa < 0:
                lines.append(f"🚨 {r.name}: Wasserspiegel {_fmt(-fa)} m ÜBER Geländeoberkante "
                             f"({_fmt(r.gok)} m ü. NN) – Messwert/GOK prüfen!")
            if rep.konvention != "mnn":
                est = _keller_estimate(cfg, r.wert, rep.konvention)
            else:
                est = _keller_estimate(cfg, r.wert, "mnn")
            if est is not None:
                lines.append(
                    f"{r.name}: Wasserspiegel {_fmt(abs(est))} m {'unter' if est < 0 else 'ÜBER'} "
                    f"Kellerboden ({_fmt(cfg['haus']['kellerboden_mnn'])} m ü. NN) – nur Näherung, "
                    "Grundwassergefälle zwischen Messstelle und Haus nicht berücksichtigt.")
            # Nur aussagekräftig, wenn der Verlauf mindestens ~90 Tage abdeckt
            if (r.max_all is not None and r.verlauf_tage is not None and r.verlauf_tage >= 90):
                hi_is_wet = rep.konvention != "flurabstand"
                extreme = r.max_all if hi_is_wet else r.min_all
                if extreme is not None and abs(r.wert - extreme) < 0.05:
                    lines.append(f"⚠️ {r.name}: Stand liegt am bisher höchsten Grundwasserstand "
                                 f"seit {day(r.verlauf_start)}.")
    if stale:
        lines.append(f"⚠️ Veraltet (> {cfg.get('max_alter_stunden', 48)} h, nicht als aktuell gewertet): "
                     + ", ".join(stale))
    if errors:
        lines.append("❌ Ohne Daten: " + ", ".join(errors))
    units_api = {r.einheit_api for r in rep.stationen if r.einheit_api}
    if units_api:
        lines.append("Einheit laut API: " + ", ".join(sorted(units_api)))
    if rep.token_exp:
        lines.append(f"SEBA-Token gültig bis {loc(rep.token_exp)}.")
    if rep.token_hinweis:
        lines.append("🔑 " + rep.token_hinweis)
    lines.append("")
    lines.append("Quelle: SEBA Hydrocenter (seba-hydrocenter.com), Gastzugang Gemeinde Karlsfeld. "
                 "Δ, Mittel und Höchststand aus der von SEBA gelieferten Zeitreihe.")
    return "\n".join(lines)


def report_dict(rep: Report, cfg: dict[str, Any]) -> dict[str, Any]:
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    return {
        "abgerufen": iso(rep.abgerufen),
        "einheit": unit_label(cfg, rep.konvention),
        "konvention": rep.konvention,
        "token_gueltig_bis": iso(rep.token_exp),
        "token_hinweis": rep.token_hinweis,
        "stationen": [{
            "sensor_id": r.sensor_id, "name": r.name, "wert": r.wert, "zeit": iso(r.zeit),
            "alter_h": round(r.alter.total_seconds() / 3600, 1) if r.alter else None,
            "veraltet": r.veraltet, "fehler": r.fehler, "delta_24h": r.d24, "delta_7t": r.d7,
            "delta_30t": r.d30, "min_30t": r.min30, "max_30t": r.max30,
            "mittel_gesamt": r.mittel_all, "verlauf_seit": iso(r.verlauf_start),
            "hoechststand": r.max_all, "hoechststand_zeit": iso(r.max_all_zeit),
            "tiefststand": r.min_all, "tiefststand_zeit": iso(r.min_all_zeit),
            "gok_mnn": r.gok,
            "flurabstand_m": r.flur(r.wert) if rep.konvention == "mnn" else None,
            "flurabstand_mittel_m": r.flur(r.mittel_all) if rep.konvention == "mnn" else None,
            "flurabstand_hoechststand_m": r.flur(r.max_all) if rep.konvention == "mnn" else None,
        } for r in rep.stationen],
    }


def render_history(cfg: dict[str, Any], sensor: str | None, tage: int) -> str:
    con = db()
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=tage)
    unit = cfg.get("einheit_label") or "wie API (Karlsfeld: m ü. NN)"
    out = [f"## Verlauf der letzten {tage} Tage (Tageswerte, letzter Wert je Tag) – Einheit {unit}", ""]
    ids = [s for s in cfg["sensoren"] if sensor in (None, "", s)
           or (sensor or "").lower() in str(cfg["sensoren"][s]).lower()]
    if not ids:
        return f"Unbekannte Messstelle: {sensor}"
    for sid in ids:
        meta = cfg["sensoren"][sid]
        name = meta.get("name", sid) if isinstance(meta, dict) else str(meta)
        daily: dict[str, float] = {}
        for t, v in series(con, sid, since):
            daily[t.astimezone(TZ_LOCAL).strftime("%d.%m.%Y")] = v
        out.append(f"**{name} ({sid})** – {len(daily)} Tage mit Daten")
        if daily:
            out.append("| Tag | Stand |")
            out.append("|---|---|")
            out += [f"| {d} | {_fmt(v)} |" for d, v in daily.items()]
        out.append("")
    return "\n".join(out)


def render_token_status(cfg: dict[str, Any]) -> str:
    info = read_token()
    auth = (cfg.get("auth") or {}).get("methode", "manuell")
    if not info:
        return "Kein SEBA-Token gespeichert. " + ANLEITUNG_TOKEN
    rem = info.remaining
    state = "abgelaufen" if rem.total_seconds() <= 0 else f"noch {_fmt_age(rem)} gültig"
    return (f"Token {mask(info.token)} (Benutzer {info.username or '?'}) gültig bis "
            f"{info.exp.astimezone(TZ_LOCAL).strftime('%d.%m.%Y %H:%M')} – {state}. "
            f"Automatische Erneuerung: {auth}"
            + (", Refresh-Token vorhanden" if info.refresh_token else "") + ".")


# --------------------------------------------------------------------------------------
# Ausgabe-Dateien (für GitHub Actions / Abruf vom Handy)
# --------------------------------------------------------------------------------------

def import_csv(path: Path) -> int:
    """Übernimmt einen früher exportierten Verlauf (sensor_id;zeit_utc;wert) in die DB."""
    if not path.exists():
        return 0
    import csv
    con = db()
    rows = []
    with path.open(encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh, delimiter=";"):
            try:
                rows.append((row["sensor_id"], row["zeit_utc"], float(row["wert"]), row["zeit_utc"]))
            except (KeyError, ValueError):
                continue
    cur = con.executemany("INSERT OR IGNORE INTO messwerte VALUES (?,?,?,?)", rows)
    con.commit()
    return cur.rowcount or 0


def write_outputs(out: Path, rep: Report, cfg: dict[str, Any]) -> None:
    import csv
    data = report_dict(rep, cfg)
    data["bericht_markdown"] = render_report(rep, cfg)
    (out / "latest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "latest.md").write_text(data["bericht_markdown"] + "\n", encoding="utf-8")
    con = db()
    tmp = out / "verlauf.csv.tmp"
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["sensor_id", "name", "zeit_utc", "wert"])
        names = {sid: (m.get("name", sid) if isinstance(m, dict) else str(m))
                 for sid, m in cfg["sensoren"].items()}
        # Nur ein Wert pro Tag (der letzte), damit die Datei im Repository klein bleibt.
        # Die volle Auflösung liefert SEBA bei jedem Abruf ohnehin komplett mit.
        daily: dict[tuple[str, str], tuple[str, float]] = {}
        for sid, t, v in con.execute(
                "SELECT sensor_id, zeit_utc, wert FROM messwerte ORDER BY sensor_id, zeit_utc"):
            daily[(sid, t[:10])] = (t, v)
        for (sid, _), (t, v) in daily.items():
            w.writerow([sid, names.get(sid, sid), t, round(v, 3)])
    tmp.replace(out / "verlauf.csv")
    for r in rep.stationen:  # Diagnose: Rohantwort ablegen, wenn das Format nicht erkannt wurde
        p = out / f"rohdaten_{r.sensor_id}.json"
        if r.rohdaten is not None:
            p.write_text(json.dumps(r.rohdaten, ensure_ascii=False, indent=2), encoding="utf-8")
        elif p.exists():
            p.unlink()


# --------------------------------------------------------------------------------------
# MCP-Server
# --------------------------------------------------------------------------------------

def run_mcp() -> None:
    setup_logging(to_stderr=False)
    try:
        from mcp.server.mcpserver import MCPServer as _Server  # mcp >= 2
    except ImportError:
        from mcp.server.fastmcp import FastMCP as _Server  # mcp 1.x

    server = _Server(
        "seba-grundwasser-karlsfeld",
        instructions=(
            "Grundwasserstände der Gemeinde Karlsfeld aus dem SEBA Hydrocenter. Einheit immer "
            "'m (mNN − GOK)' angeben. Stationen mit Status 'veraltet' nie als aktuellen Wert nennen."
        ),
    )

    @server.tool()
    def grundwasser_karlsfeld_aktuell() -> str:
        """Ruft jetzt die aktuellen Grundwasserstände der 5 Karlsfelder Messstellen
        (Krenmoosstraße, Hochstraße, Heizkraftwerk, Frühlingsplatz, Prinzenpark) aus dem
        SEBA Hydrocenter ab, speichert sie und liefert eine Auswertung mit Stand, Messzeit,
        Alter, Änderung über 24 h / 7 / 30 Tage, Trend und Aktualitätsstatus.
        Einheit: m (mNN − GOK). Werte älter als 48 h sind als veraltet markiert."""
        cfg = load_config()
        try:
            rep = run_fetch(cfg)
        except TokenError as e:
            return f"🔑 {e}"
        except Exception as e:  # noqa: BLE001
            log.exception("Abruf fehlgeschlagen")
            return f"Abruf fehlgeschlagen: {e}"
        return render_report(rep, cfg) + "\n\n```json\n" + json.dumps(
            report_dict(rep, cfg), ensure_ascii=False, indent=1) + "\n```"

    @server.tool()
    def grundwasser_karlsfeld_verlauf(messstelle: str = "", tage: int = 30) -> str:
        """Zeigt den lokal gespeicherten Verlauf (ein Wert pro Tag) einer oder aller
        Messstellen. messstelle: Name oder Sensor-ID, leer = alle. tage: Zeitraum (1–3650)."""
        cfg = load_config()
        return render_history(cfg, messstelle or None, max(1, min(int(tage), 3650)))

    @server.tool()
    def seba_token_status() -> str:
        """Zeigt, bis wann der SEBA-Zugangstoken gültig ist und ob er automatisch erneuert wird."""
        return render_token_status(load_config())

    @server.tool()
    def seba_token_setzen(token: str) -> str:
        """Speichert einen neuen SEBA-Bearer-Token (aus dem Netzwerk-Tab des Browsers,
        mit oder ohne 'Bearer '-Präfix) und zeigt sein Ablaufdatum."""
        try:
            info = save_token(token)
        except Exception as e:  # noqa: BLE001
            return f"Token nicht gespeichert: {e}"
        return ("Token gespeichert, gültig bis "
                + info.exp.astimezone(TZ_LOCAL).strftime("%d.%m.%Y %H:%M") + ".")

    server.run()


# --------------------------------------------------------------------------------------
# Kommandozeile
# --------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="seba_gw.py",
                                description="Grundwasser Karlsfeld aus dem SEBA Hydrocenter")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Konfiguration anlegen und Pfade anzeigen")
    sub.add_parser("paths", help="Pfade von Konfiguration, Token, Datenbank und Log anzeigen")
    f = sub.add_parser("fetch", help="Abrufen, speichern, Bericht ausgeben")
    f.add_argument("--json", action="store_true", help="Ergebnis als JSON statt Text")
    f.add_argument("--out-dir", help="Ergebnisse (latest.json, latest.md, verlauf.csv) in diesen "
                                     "Ordner schreiben und Verlauf von dort übernehmen (GitHub Actions)")
    st = sub.add_parser("set-token", help="Token speichern (ohne Argument: Eingabe verdeckt)")
    st.add_argument("token", nargs="?")
    sub.add_parser("token-status", help="Gültigkeit des Tokens anzeigen")
    sub.add_parser("refresh-token", help="Automatische Erneuerung jetzt testen")
    h = sub.add_parser("history", help="Gespeicherten Verlauf anzeigen")
    h.add_argument("messstelle", nargs="?", default=None)
    h.add_argument("--tage", type=int, default=30)
    r = sub.add_parser("raw", help="Rohantwort der API für einen Sensor ausgeben (Diagnose)")
    r.add_argument("sensor_id")
    sub.add_parser("mcp", help="Als MCP-Server (stdio) für Claude Desktop starten")
    sub.add_parser("install-browser", help="Chromium für Playwright einmalig installieren")
    args = p.parse_args(argv)

    if args.cmd == "install-browser":
        import subprocess
        return subprocess.call([sys.executable, "-m", "playwright", "install", "chromium"])

    if args.cmd == "mcp":
        run_mcp()
        return 0

    setup_logging(to_stderr=True)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows-Konsole: Umlaute/Emojis
    cfg = load_config()

    if args.cmd in ("init", "paths"):
        d = data_dir()
        for n in (CONFIG_FILE, TOKEN_FILE, DB_FILE, LOG_FILE):
            print(f"{n:22} {d / n}{'' if (d / n).exists() else '  (noch nicht vorhanden)'}")
        return 0
    if args.cmd == "set-token":
        tok = args.token
        if not tok:
            import getpass
            tok = getpass.getpass("Bearer-Token einfügen (Eingabe unsichtbar): ")
        try:
            info = save_token(tok)
        except Exception as e:  # noqa: BLE001
            print(f"Fehler: {e}", file=sys.stderr)
            return 1
        print("Gespeichert. Gültig bis", info.exp.astimezone(TZ_LOCAL).strftime("%d.%m.%Y %H:%M"),
              f"(Benutzer {info.username}).")
        return 0
    if args.cmd == "token-status":
        print(render_token_status(cfg))
        return 0
    if args.cmd == "refresh-token":
        info = renew_token(cfg, read_token())
        if info:
            print("Erneuert. Gültig bis", info.exp.astimezone(TZ_LOCAL).strftime("%d.%m.%Y %H:%M"))
            return 0
        print("Automatische Erneuerung nicht möglich oder nicht konfiguriert. " + ANLEITUNG_TOKEN)
        return 2
    if args.cmd == "history":
        print(render_history(cfg, args.messstelle, args.tage))
        return 0
    if args.cmd == "raw":
        try:
            tok = get_valid_token(cfg)
            print(json.dumps(fetch_sensor_raw(cfg, args.sensor_id, tok), indent=2, ensure_ascii=False))
        except (TokenError, ApiError, PermissionError) as e:
            print(f"Fehler: {e}", file=sys.stderr)
            return 2
        return 0
    if args.cmd == "fetch":
        out = Path(args.out_dir) if args.out_dir else None
        if out:
            out.mkdir(parents=True, exist_ok=True)
            n = import_csv(out / "verlauf.csv")
            log.info("Verlauf importiert: %s Werte", n)
        try:
            rep = run_fetch(cfg)
        except TokenError as e:
            print(f"🔑 {e}", file=sys.stderr)
            return 2
        if out:
            write_outputs(out, rep, cfg)
            print(render_report(rep, cfg))
            # Im Automatik-Betrieb nur bei Totalausfall rot werden (dann mailt GitHub)
            return 0 if any(s.fehler is None for s in rep.stationen) else 4
        if args.json:
            print(json.dumps(report_dict(rep, cfg), ensure_ascii=False, indent=2))
        else:
            print(render_report(rep, cfg))
        if rep.token_hinweis:
            return 2
        if any(s.wert is None or s.veraltet for s in rep.stationen):
            return 3
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
