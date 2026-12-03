import base64
import hashlib
import html
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import webbrowser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests

DEFAULT_CLIENT_ID = "7b49c6b175f84364a7de663672dc41df"

ESI_BASE = "https://esi.evetech.net/latest"
SSO_AUTH_URL = "https://login.eveonline.com/v2/oauth/authorize"
SSO_TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 8765
START_URL = f"http://{CALLBACK_HOST}:{CALLBACK_PORT}/"
CALLBACK_URL = f"http://localhost:{CALLBACK_PORT}/callback"
SSO_SCOPE = "esi-location.read_location.v1"

POLL_INTERVAL = 5
KILLS_CACHE_TTL = 1800

DATASOURCE = {"datasource": "tranquility"}
HEADERS = {
    "User-Agent": "EVE-WH-Scout-Overlay/3.0 (https://github.com/local-wh-tool)"
}

REGION_CLASS_MAP = {
    "A": "C1",
    "B": "C2",
    "C": "C3",
    "D": "C4",
    "E": "C5",
    "F": "C6",
    "G": "C12 Thera",
    "H": "C13 Shattered",
    "K": "Drifter WH",
}

CLASS_COLORS = {
    "C1": "#56CCF2",
    "C2": "#2DD4BF",
    "C3": "#A3E635",
    "C4": "#FBBF24",
    "C5": "#FB923C",
    "C6": "#F87171",
    "C12 Thera": "#C084FC",
    "C13 Shattered": "#C084FC",
    "Drifter WH": "#C084FC",
    "HS": "#4ADE80",
    "LS": "#FACC15",
    "NS": "#F87171",
}

WH_EFFECTS = (
    "Magnetar",
    "Pulsar",
    "Wolf-Rayet",
    "Cataclysmic Variable",
    "Black Hole",
    "Red Giant",
)

DOGMA_WH_TIME = 1382
DOGMA_WH_TOTAL_MASS = 1383
DOGMA_WH_JUMP_MASS = 1385


def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = get_app_dir()
TOKEN_FILE = APP_DIR / "eve_tokens.json"
CONFIG_FILE = APP_DIR / "overlay_config.json"

session = requests.Session()
session.headers.update(HEADERS)

_kills_cache: dict[int, dict] | None = None
_kills_cache_ts: float = 0.0
_wh_specs_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Конфиг оверлея и токены
# ---------------------------------------------------------------------------

def load_overlay_config() -> dict:
    default = {"x": 40, "y": 40, "alpha": 0.86}
    if not CONFIG_FILE.exists():
        return default
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return {
            "x": int(data.get("x", 40)),
            "y": int(data.get("y", 40)),
            "alpha": max(0.35, min(1.0, float(data.get("alpha", 0.86)))),
        }
    except (OSError, ValueError, TypeError):
        return default


def save_overlay_config(x: int, y: int, alpha: float) -> None:
    try:
        CONFIG_FILE.write_text(
            json.dumps({"x": x, "y": y, "alpha": round(alpha, 2)}, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def decode_jwt_payload(token: str) -> dict:
    payload_b64 = token.split(".")[1]
    padding = "=" * (-len(payload_b64) % 4)
    raw = base64.urlsafe_b64decode(payload_b64 + padding)
    return json.loads(raw.decode("utf-8"))


def save_tokens(data: dict) -> None:
    TOKEN_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


def load_tokens() -> dict | None:
    if not TOKEN_FILE.exists():
        return None
    try:
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def parse_token_response(client_id: str, resp_json: dict, old_refresh: str = "") -> dict:
    access_token = resp_json["access_token"]
    refresh_token = resp_json.get("refresh_token", old_refresh)
    payload = decode_jwt_payload(access_token)
    char_id = int(payload["sub"].split(":")[-1])
    char_name = payload.get("name", f"Char {char_id}")
    expires_at = payload.get("exp", int(time.time()) + int(resp_json.get("expires_in", 1199)))
    return {
        "client_id": client_id,
        "character_id": char_id,
        "character_name": char_name,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": expires_at,
    }


def build_login_page(auth_url: str) -> bytes:
    safe_url = html.escape(auth_url, quote=True)
    page = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>WH Scout — вход через EVE SSO</title>
  <style>
    body {{
      margin: 0; min-height: 100vh; display: grid; place-items: center;
      background: #0d1117; color: #e6edf3; font-family: system-ui, sans-serif;
    }}
    .card {{
      max-width: 400px; padding: 28px; border-radius: 12px;
      background: #161b22; border: 1px solid #30363d; text-align: center;
    }}
    h1 {{ margin: 0 0 10px; font-size: 20px; }}
    p {{ margin: 0 0 22px; color: #8b949e; font-size: 14px; line-height: 1.5; }}
    a.btn {{
      display: inline-block; padding: 12px 20px; border-radius: 8px;
      background: #238636; color: #fff; text-decoration: none; font-weight: 600;
    }}
    a.btn:hover {{ background: #2ea043; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>WH Scout</h1>
    <p>Нажмите кнопку ниже для авторизации персонажа в EVE Online.</p>
    <a class="btn" href="{safe_url}">Войти через EVE SSO</a>
  </div>
</body>
</html>"""
    return page.encode("utf-8")


class ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True


def run_sso_login(stop_event: threading.Event, client_id: str = DEFAULT_CLIENT_ID) -> dict | None:
    code_verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    expected_state = secrets.token_urlsafe(16)

    params = {
        "response_type": "code",
        "redirect_uri": CALLBACK_URL,
        "client_id": client_id,
        "scope": SSO_SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": expected_state,
    }
    auth_url = f"{SSO_AUTH_URL}?{urllib.parse.urlencode(params)}"
    login_html = build_login_page(auth_url)
    auth_result: dict[str, str | None] = {"code": None, "error": None}

    class CallbackHandler(BaseHTTPRequestHandler):
        def _send_html(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/":
                self._send_html(200, login_html)
                return
            if parsed.path != "/callback":
                self._send_html(404, b"<h3>Not Found</h3>")
                return

            qs = urllib.parse.parse_qs(parsed.query)
            state = qs.get("state", [None])[0]
            code = qs.get("code", [None])[0]
            error = qs.get("error", [None])[0]

            if error:
                auth_result["error"] = error
                self._send_html(400, f"<h3>Ошибка: {html.escape(error)}</h3>".encode("utf-8"))
            elif state != expected_state or not code:
                auth_result["error"] = "invalid_state_or_code"
                self._send_html(400, "<h3>Ошибка проверки state/code.</h3>".encode("utf-8"))
            else:
                auth_result["code"] = code
                self._send_html(
                    200,
                    "<h3>Авторизация успешна. Эту вкладку можно закрыть.</h3>".encode("utf-8"),
                )

        def log_message(self, format: str, *args) -> None:
            pass

    server = ReusableHTTPServer((CALLBACK_HOST, CALLBACK_PORT), CallbackHandler)
    server.timeout = 0.5
    webbrowser.open(START_URL)

    try:
        while not stop_event.is_set() and auth_result["code"] is None and auth_result["error"] is None:
            server.handle_request()
    finally:
        server.server_close()

    if stop_event.is_set():
        return None
    if auth_result["error"]:
        raise RuntimeError(f"EVE SSO: {auth_result['error']}")

    r = session.post(
        SSO_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": auth_result["code"],
            "client_id": client_id,
            "code_verifier": code_verifier,
        },
        timeout=15,
    )
    r.raise_for_status()
    tokens = parse_token_response(client_id, r.json())
    save_tokens(tokens)
    return tokens


def refresh_access_token(tokens: dict) -> dict:
    client_id = tokens.get("client_id") or DEFAULT_CLIENT_ID
    r = session.post(
        SSO_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
        timeout=15,
    )
    r.raise_for_status()
    updated = parse_token_response(client_id, r.json(), tokens["refresh_token"])
    save_tokens(updated)
    return updated


# ---------------------------------------------------------------------------
# EVE ESI + Anoik.is
# ---------------------------------------------------------------------------

def esi_get(path: str) -> dict | list:
    r = session.get(f"{ESI_BASE}{path}", params=DATASOURCE, timeout=15)
    r.raise_for_status()
    return r.json()


def esi_post(path: str, payload: list) -> dict | list:
    r = session.post(f"{ESI_BASE}{path}", params=DATASOURCE, json=payload, timeout=15)
    r.raise_for_status()
    return r.json()


def get_system_kills(system_id: int) -> dict:
    global _kills_cache, _kills_cache_ts
    with _cache_lock:
        now = time.time()
        if _kills_cache is None or (now - _kills_cache_ts) > KILLS_CACHE_TTL:
            raw = esi_get("/universe/system_kills/")
            _kills_cache = {item["system_id"]: item for item in raw}
            _kills_cache_ts = now
        return _kills_cache.get(
            system_id, {"ship_kills": 0, "pod_kills": 0, "npc_kills": 0}
        )


def get_wh_type_specs(codes: list[str]) -> dict[str, dict]:
    with _cache_lock:
        missing = [c for c in codes if c not in _wh_specs_cache]

    if missing:
        query_names = [f"Wormhole {code}" for code in missing]
        ids_resp = esi_post("/universe/ids/", query_names)
        inv_types = ids_resp.get("inventory_types", [])

        def fetch_type(item: dict) -> tuple[str, dict]:
            code = item["name"].replace("Wormhole ", "").strip().upper()
            type_data = esi_get(f"/universe/types/{item['id']}/")
            attrs = {
                a["attribute_id"]: a["value"]
                for a in type_data.get("dogma_attributes", [])
            }
            return code, {
                "lifetime_h": attrs.get(DOGMA_WH_TIME, 0) / 60 if DOGMA_WH_TIME in attrs else None,
                "total_mass_m": attrs.get(DOGMA_WH_TOTAL_MASS, 0) / 1e6 if DOGMA_WH_TOTAL_MASS in attrs else None,
                "jump_mass_m": attrs.get(DOGMA_WH_JUMP_MASS, 0) / 1e6 if DOGMA_WH_JUMP_MASS in attrs else None,
            }

        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = dict(pool.map(fetch_type, inv_types))

        with _cache_lock:
            _wh_specs_cache.update(fetched)

    with _cache_lock:
        return {c: _wh_specs_cache[c] for c in codes if c in _wh_specs_cache}


def get_planets_summary(planets: list[dict]) -> tuple[str, int]:
    if not planets:
        return "Нет планет", 0

    total_moons = sum(len(p.get("moons", [])) for p in planets)

    def fetch_planet_type_id(planet: dict) -> int:
        data = esi_get(f"/universe/planets/{planet['planet_id']}/")
        return data["type_id"]

    with ThreadPoolExecutor(max_workers=10) as pool:
        type_ids = list(pool.map(fetch_planet_type_id, planets))

    unique_ids = list(set(type_ids))
    names_resp = esi_post("/universe/names/", unique_ids)
    id_to_name = {
        item["id"]: item["name"].replace("Planet (", "").rstrip(")")
        for item in names_resp
    }
    counts = Counter(id_to_name.get(tid, str(tid)) for tid in type_ids)
    summary = ", ".join(f"{ptype}×{cnt}" for ptype, cnt in sorted(counts.items()))
    return summary, total_moons


def get_anoikis_data(system_name: str) -> dict:
    url = f"https://anoik.is/systems/{system_name}"
    result = {"statics": [], "effect": None, "source_ok": False}

    try:
        r = session.get(url, timeout=15)
        if r.status_code != 200:
            return result
        text = html.unescape(re.sub(r"<[^>]+>", " ", r.text))
        text = re.sub(r"\s+", " ", text)
    except requests.RequestException:
        return result

    result["source_ok"] = True

    static_block = re.search(
        r"((?:[A-Z]\d{3}\s*>\s*[a-z0-9]+\s*,?\s*)+)\bstatics?\b",
        text,
        flags=re.IGNORECASE,
    )
    if static_block:
        pairs = re.findall(
            r"([A-Z]\d{3})\s*>\s*([a-z0-9]+)",
            static_block.group(1),
            flags=re.IGNORECASE,
        )
        result["statics"] = [(code.upper(), dest.upper()) for code, dest in pairs]

    header_part = text.split("Celestials")[0]
    for eff in WH_EFFECTS:
        if re.search(rf"\b{re.escape(eff)}\b", header_part, flags=re.IGNORECASE):
            result["effect"] = eff
            break

    return result


def fetch_system_info(sys_id: int) -> dict:
    sys_data = esi_get(f"/universe/systems/{sys_id}/")
    sys_name = sys_data["name"]
    const_data = esi_get(f"/universe/constellations/{sys_data['constellation_id']}/")
    region_data = esi_get(f"/universe/regions/{const_data['region_id']}/")
    region_name = region_data["name"]
    sec = float(sys_data.get("security_status", 0.0))

    is_wh = bool(re.match(r"^[A-Z]-R\d{5}$", region_name))

    if is_wh:
        badge = REGION_CLASS_MAP.get(region_name[0].upper(), "WH")
        badge_color = CLASS_COLORS.get(badge, "#4CC9F0")
    else:
        sec_rounded = round(sec, 1)
        if sec_rounded >= 0.5:
            sec_group = "HS"
        elif sec_rounded > 0.0:
            sec_group = "LS"
        else:
            sec_group = "NS"
        badge = f"{sec_group} {sec:.2f}"
        badge_color = CLASS_COLORS[sec_group]

    star_spec = ""
    if "star_id" in sys_data:
        try:
            star_data = esi_get(f"/universe/stars/{sys_data['star_id']}/")
            star_spec = star_data.get("spectral_class", "")
        except requests.RequestException:
            pass

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_kills = pool.submit(get_system_kills, sys_id)
        f_planets = pool.submit(get_planets_summary, sys_data.get("planets", [])) if is_wh else None
        f_anoik = pool.submit(get_anoikis_data, sys_name) if is_wh else None

        kills = f_kills.result()
        planets_summary, moons_count = f_planets.result() if f_planets else ("", 0)
        anoik = f_anoik.result() if f_anoik else {"statics": [], "effect": None, "source_ok": True}

    statics_detailed = []
    if is_wh and anoik["statics"]:
        specs = get_wh_type_specs([c for c, _ in anoik["statics"]])
        for code, dest in anoik["statics"]:
            sp = specs.get(code, {})
            statics_detailed.append({
                "code": code,
                "dest": dest,
                "total_mass": f"{sp['total_mass_m']:.0f}M" if sp.get("total_mass_m") else "?",
                "jump_mass": f"{sp['jump_mass_m']:.0f}M" if sp.get("jump_mass_m") else "?",
                "life": f"{sp['lifetime_h']:.0f}ч" if sp.get("lifetime_h") else "?",
            })

    return {
        "id": sys_id,
        "name": sys_name,
        "is_wh": is_wh,
        "badge": badge,
        "badge_color": badge_color,
        "effect": anoik["effect"],
        "region": region_name,
        "constellation": const_data["name"],
        "star": star_spec,
        "statics": statics_detailed,
        "anoik_ok": anoik["source_ok"],
        "kills": kills,
        "planets_count": len(sys_data.get("planets", [])),
        "planets_summary": planets_summary,
        "moons_count": moons_count,
        "updated_at": datetime.now().strftime("%H:%M:%S"),
    }


def resolve_system_id_by_name(name: str) -> int | None:
    resp = esi_post("/universe/ids/", [name.strip()])
    systems = resp.get("systems", [])
    return systems[0]["id"] if systems else None


# ---------------------------------------------------------------------------
# Полупрозрачный оверлей (Tkinter)
# ---------------------------------------------------------------------------

class WHScoutOverlay:
    BG = "#0B0F14"
    HEADER_BG = "#121821"
    CARD_BG = "#10161F"
    BORDER = "#243040"
    TEXT = "#E6EDF3"
    MUTED = "#8B949E"
    ACCENT = "#4CC9F0"
    WARN = "#FBBF24"
    DANGER = "#F87171"

    def __init__(self) -> None:
        cfg = load_overlay_config()
        self.alpha = cfg["alpha"]
        self.collapsed = False
        self.search_open = False
        self.current_info: dict | None = None
        self.live_info: dict | None = None
        self.char_name = "—"

        self.ui_queue: queue.Queue = queue.Queue()
        self.worker_stop = threading.Event()
        self.worker_thread: threading.Thread | None = None

        self.root = tk.Tk()
        self.root.title("WH Scout")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self.alpha)
        self.root.configure(bg=self.BORDER)
        self.root.geometry(f"+{cfg['x']}+{cfg['y']}")

        self._drag_x = 0
        self._drag_y = 0

        self._build_ui()
        self.start_tracker(force_reauth=False)
        self.root.after(100, self._poll_queue)

    def _build_ui(self) -> None:
        # Внешняя тонкая рамка 1px
        self.outer = tk.Frame(self.root, bg=self.BG, padx=0, pady=0)
        self.outer.pack(fill="both", expand=True, padx=1, pady=1)

        # Верхняя панель (перетаскивание + управление)
        self.header = tk.Frame(self.outer, bg=self.HEADER_BG, height=26)
        self.header.pack(fill="x")

        self.dot_lbl = tk.Label(
            self.header, text="●", bg=self.HEADER_BG, fg=self.ACCENT,
            font=("Segoe UI", 9, "bold"), padx=6,
        )
        self.dot_lbl.pack(side="left")

        self.title_lbl = tk.Label(
            self.header, text="WH SCOUT", bg=self.HEADER_BG, fg=self.TEXT,
            font=("Segoe UI", 8, "bold"),
        )
        self.title_lbl.pack(side="left")

        self.mini_lbl = tk.Label(
            self.header, text="", bg=self.HEADER_BG, fg=self.MUTED,
            font=("Segoe UI", 8), padx=6,
        )
        self.mini_lbl.pack(side="left", fill="x", expand=True)

        btn_cfg = {
            "bg": self.HEADER_BG,
            "fg": self.MUTED,
            "activebackground": "#1E293B",
            "activeforeground": self.TEXT,
            "bd": 0,
            "highlightthickness": 0,
            "font": ("Segoe UI", 8, "bold"),
            "cursor": "hand2",
            "padx": 5,
            "pady": 2,
        }

        tk.Button(self.header, text="×", command=self.close, **btn_cfg).pack(side="right")
        self.collapse_btn = tk.Button(self.header, text="▾", command=self.toggle_collapse, **btn_cfg)
        self.collapse_btn.pack(side="right")
        tk.Button(self.header, text="+", command=lambda: self.adjust_alpha(0.06), **btn_cfg).pack(side="right")
        tk.Button(self.header, text="−", command=lambda: self.adjust_alpha(-0.06), **btn_cfg).pack(side="right")

        for w in (self.header, self.dot_lbl, self.title_lbl, self.mini_lbl):
            w.bind("<ButtonPress-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<ButtonRelease-1>", self._end_drag)
            w.bind("<Double-Button-1>", lambda _e: self.toggle_collapse())

        # Основной контент
        self.body = tk.Frame(self.outer, bg=self.BG, padx=10, pady=8, width=336)
        self.body.pack(fill="both", expand=True)

        # Строка 1: Название системы + Бейдж класса + Эффект
        top_row = tk.Frame(self.body, bg=self.BG)
        top_row.pack(fill="x")

        self.sys_name_lbl = tk.Label(
            top_row, text="Ожидание...", bg=self.BG, fg=self.TEXT,
            font=("Segoe UI", 14, "bold"),
        )
        self.sys_name_lbl.pack(side="left")

        self.badge_lbl = tk.Label(
            top_row, text="", bg=self.BG, fg=self.BG,
            font=("Segoe UI", 8, "bold"), padx=6, pady=1,
        )
        self.badge_lbl.pack(side="left", padx=(8, 0))

        self.effect_lbl = tk.Label(
            top_row, text="", bg=self.BG, fg=self.WARN,
            font=("Segoe UI", 8, "bold"),
        )
        self.effect_lbl.pack(side="right")

        # Строка 2: Регион / Созвездие / Звезда
        self.meta_lbl = tk.Label(
            self.body, text="Подключение к EVE ESI...", bg=self.BG, fg=self.MUTED,
            font=("Segoe UI", 8), anchor="w",
        )
        self.meta_lbl.pack(fill="x", pady=(1, 6))

        # Блок статиков (показывается только в WH)
        self.statics_frame = tk.Frame(self.body, bg=self.CARD_BG, padx=8, pady=5)
        self.statics_header = tk.Label(
            self.statics_frame, text="СТАТИКИ", bg=self.CARD_BG, fg=self.MUTED,
            font=("Segoe UI", 7, "bold"), anchor="w",
        )
        self.statics_header.pack(fill="x")
        self.statics_rows = tk.Frame(self.statics_frame, bg=self.CARD_BG)
        self.statics_rows.pack(fill="x", pady=(2, 0))

        # Киллы за 1ч
        self.kills_lbl = tk.Label(
            self.body, text="", bg=self.BG, fg=self.MUTED,
            font=("Consolas", 8), anchor="w",
        )
        self.kills_lbl.pack(fill="x", pady=(6, 0))

        # Планеты (только в WH)
        self.planets_lbl = tk.Label(
            self.body, text="", bg=self.BG, fg=self.MUTED,
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=316,
        )

        # Строка ручного поиска (скрыта по умолчанию)
        self.search_frame = tk.Frame(self.body, bg=self.BG)
        self.search_var = tk.StringVar()
        self.search_entry = tk.Entry(
            self.search_frame, textvariable=self.search_var,
            bg=self.CARD_BG, fg=self.TEXT, insertbackground=self.TEXT,
            relief="flat", font=("Consolas", 9),
            highlightthickness=1, highlightbackground=self.BORDER, highlightcolor=self.ACCENT,
        )
        self.search_entry.pack(side="left", fill="x", expand=True, ipady=2)
        self.search_entry.bind("<Return>", lambda _e: self._run_manual_search())
        tk.Button(
            self.search_frame, text="OK", command=self._run_manual_search,
            bg="#1E293B", fg=self.TEXT, bd=0, font=("Segoe UI", 8, "bold"),
            padx=8, pady=2, cursor="hand2",
        ).pack(side="left", padx=(4, 0))

        # Нижняя панель действий + статус
        tk.Frame(self.body, bg=self.BORDER, height=1).pack(fill="x", pady=(8, 5))

        footer = tk.Frame(self.body, bg=self.BG)
        footer.pack(fill="x")

        link_cfg = {
            "bg": self.BG,
            "fg": self.ACCENT,
            "activebackground": self.BG,
            "activeforeground": self.TEXT,
            "bd": 0,
            "highlightthickness": 0,
            "font": ("Segoe UI", 8),
            "cursor": "hand2",
            "padx": 3,
        }

        self.anoik_btn = tk.Button(footer, text="Anoik", command=self._open_anoik, **link_cfg)
        self.anoik_btn.pack(side="left")

        self.zkill_btn = tk.Button(footer, text="zKill", command=self._open_zkill, **link_cfg)
        self.zkill_btn.pack(side="left", padx=(4, 0))

        self.search_btn = tk.Button(footer, text="Поиск", command=self._toggle_search, **link_cfg)
        self.search_btn.pack(side="left", padx=(4, 0))

        self.back_live_btn = tk.Button(
            footer, text="↺ Live", command=self._restore_live,
            bg=self.BG, fg=self.WARN, activebackground=self.BG, activeforeground=self.TEXT,
            bd=0, highlightthickness=0, font=("Segoe UI", 8, "bold"), cursor="hand2", padx=4,
        )

        tk.Button(
            footer, text="SSO", command=lambda: self.start_tracker(force_reauth=True),
            bg=self.BG, fg=self.MUTED, activebackground=self.BG, activeforeground=self.TEXT,
            bd=0, highlightthickness=0, font=("Segoe UI", 8), cursor="hand2", padx=3,
        ).pack(side="right")

        self.status_lbl = tk.Label(
            self.body, text="", bg=self.BG, fg=self.MUTED,
            font=("Segoe UI", 7), anchor="w",
        )
        self.status_lbl.pack(fill="x", pady=(3, 0))

    # --- Управление окном ---

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()

    def _on_drag(self, event: tk.Event) -> None:
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.root.geometry(f"+{x}+{y}")

    def _end_drag(self, _event: tk.Event) -> None:
        save_overlay_config(self.root.winfo_x(), self.root.winfo_y(), self.alpha)

    def adjust_alpha(self, delta: float) -> None:
        self.alpha = max(0.35, min(1.0, self.alpha + delta))
        self.root.attributes("-alpha", self.alpha)
        save_overlay_config(self.root.winfo_x(), self.root.winfo_y(), self.alpha)

    def toggle_collapse(self) -> None:
        self.collapsed = not self.collapsed
        if self.collapsed:
            self.body.pack_forget()
            self.collapse_btn.configure(text="▸")
        else:
            self.body.pack(fill="both", expand=True)
            self.collapse_btn.configure(text="▾")
        self._update_mini_bar()

    def _update_mini_bar(self) -> None:
        if not self.collapsed:
            self.mini_lbl.configure(text=f"• {self.char_name}", fg=self.MUTED)
            return

        if not self.current_info:
            self.mini_lbl.configure(text="• ожидание...", fg=self.MUTED)
            return

        info = self.current_info
        if info["is_wh"]:
            st = " ".join(f"{s['code']}→{s['dest']}" for s in info["statics"])
            text = f"{info['name']} [{info['badge']}]" + (f"  {st}" if st else "")
        else:
            text = f"{info['name']} [{info['badge']}]"
        self.mini_lbl.configure(text=text, fg=info["badge_color"])

    def _toggle_search(self) -> None:
        self.search_open = not self.search_open
        if self.search_open:
            self.search_frame.pack(fill="x", pady=(6, 0), before=self.status_lbl.master.winfo_children()[-3])
            self.search_entry.focus_set()
        else:
            self.search_frame.pack_forget()

    def _run_manual_search(self) -> None:
        query = self.search_var.get().strip()
        if not query:
            return
        self.status_lbl.configure(text=f"Поиск {query}...", fg=self.ACCENT)

        def task() -> None:
            try:
                sys_id = resolve_system_id_by_name(query)
                if not sys_id:
                    self.ui_queue.put(("status", f"Система '{query}' не найдена", self.DANGER))
                    return
                info = fetch_system_info(sys_id)
                self.ui_queue.put(("manual_system", info))
            except requests.RequestException as exc:
                self.ui_queue.put(("status", f"Ошибка ESI: {exc}", self.DANGER))

        threading.Thread(target=task, daemon=True).start()

    def _restore_live(self) -> None:
        self.back_live_btn.pack_forget()
        if self.live_info:
            self._render_system(self.live_info, is_manual=False)

    def _open_anoik(self) -> None:
        if self.current_info and self.current_info["is_wh"]:
            webbrowser.open(f"https://anoik.is/systems/{self.current_info['name']}")

    def _open_zkill(self) -> None:
        if self.current_info:
            webbrowser.open(f"https://zkillboard.com/system/{self.current_info['id']}/")

    def close(self) -> None:
        self.worker_stop.set()
        save_overlay_config(self.root.winfo_x(), self.root.winfo_y(), self.alpha)
        self.root.destroy()

    # --- Отрисовка данных системы ---

    def _render_system(self, info: dict, is_manual: bool = False) -> None:
        self.current_info = info
        if not is_manual:
            self.live_info = info
            self.back_live_btn.pack_forget()
        elif self.live_info and self.live_info["id"] != info["id"]:
            self.back_live_btn.pack(side="left", padx=(6, 0))

        self.dot_lbl.configure(fg=info["badge_color"])
        self.sys_name_lbl.configure(text=info["name"])
        self.badge_lbl.configure(text=info["badge"], bg=info["badge_color"], fg="#0B0F14")

        if info["effect"]:
            self.effect_lbl.configure(text=f"✦ {info['effect']}")
        else:
            self.effect_lbl.configure(text="")

        meta_parts = [info["region"], info["constellation"]]
        if info["star"]:
            meta_parts.append(info["star"])
        self.meta_lbl.configure(text=" • ".join(meta_parts))

        # Статики
        for child in self.statics_rows.winfo_children():
            child.destroy()

        if info["is_wh"]:
            self.statics_frame.pack(fill="x", before=self.kills_lbl)
            if info["statics"]:
                for st in info["statics"]:
                    row = tk.Frame(self.statics_rows, bg=self.CARD_BG)
                    row.pack(fill="x", pady=1)

                    dest_color = CLASS_COLORS.get(st["dest"], self.ACCENT)
                    tk.Label(
                        row, text=f"{st['code']} → {st['dest']}",
                        bg=self.CARD_BG, fg=dest_color,
                        font=("Consolas", 9, "bold"), width=11, anchor="w",
                    ).pack(side="left")

                    tk.Label(
                        row, text=f"{st['total_mass']:>5} | {st['jump_mass']:>4} | {st['life']}",
                        bg=self.CARD_BG, fg=self.TEXT,
                        font=("Consolas", 8), anchor="e",
                    ).pack(side="right")
            else:
                msg = "Anoik.is недоступен" if not info["anoik_ok"] else "Статики не найдены"
                tk.Label(
                    self.statics_rows, text=msg, bg=self.CARD_BG, fg=self.MUTED,
                    font=("Segoe UI", 8), anchor="w",
                ).pack(fill="x")
        else:
            self.statics_frame.pack_forget()

        # Киллы
        k = info["kills"]
        pvp = k["ship_kills"] + k["pod_kills"]
        kills_color = self.DANGER if pvp >= 3 else (self.WARN if pvp > 0 else self.MUTED)
        self.kills_lbl.configure(
            text=f"1ч киллы:  Ship {k['ship_kills']}  •  Pod {k['pod_kills']}  •  NPC {k['npc_kills']}",
            fg=kills_color,
        )

        # Планеты (только для WH)
        if info["is_wh"]:
            self.planets_lbl.configure(
                text=f"Планеты ({info['planets_count']}, лун {info['moons_count']}): {info['planets_summary']}"
            )
            self.planets_lbl.pack(fill="x", pady=(4, 0), after=self.kills_lbl)
            self.anoik_btn.configure(state="normal", fg=self.ACCENT)
        else:
            self.planets_lbl.pack_forget()
            self.anoik_btn.configure(state="disabled", fg="#3A4654")

        tag = "поиск" if is_manual else f"live {info['updated_at']}"
        self.status_lbl.configure(text=f"{self.char_name}  |  {tag}", fg=self.MUTED)
        self._update_mini_bar()

    # --- Фоновый трекер ---

    def start_tracker(self, force_reauth: bool = False) -> None:
        self.worker_stop.set()
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=1.2)

        self.worker_stop = threading.Event()
        stop_ev = self.worker_stop
        self.worker_thread = threading.Thread(
            target=self._tracker_loop,
            args=(stop_ev, force_reauth),
            daemon=True,
        )
        self.worker_thread.start()

    def _tracker_loop(self, stop_ev: threading.Event, force_reauth: bool) -> None:
        client_id = os.environ.get("EVE_CLIENT_ID") or DEFAULT_CLIENT_ID
        tokens = None if force_reauth else load_tokens()

        try:
            if not tokens:
                self.ui_queue.put(("status", "Ожидание входа через EVE SSO в браузере...", self.WARN))
                tokens = run_sso_login(stop_ev, client_id)
                if not tokens or stop_ev.is_set():
                    return
            elif time.time() >= tokens["expires_at"] - 60:
                try:
                    tokens = refresh_access_token(tokens)
                except requests.RequestException:
                    self.ui_queue.put(("status", "Повторный вход через EVE SSO...", self.WARN))
                    tokens = run_sso_login(stop_ev, tokens.get("client_id") or client_id)
                    if not tokens or stop_ev.is_set():
                        return
        except Exception as exc:
            self.ui_queue.put(("status", f"Ошибка SSO: {exc}", self.DANGER))
            return

        char_id = tokens["character_id"]
        char_name = tokens["character_name"]
        loc_url = f"{ESI_BASE}/characters/{char_id}/location/"
        self.ui_queue.put(("char", char_name))
        self.ui_queue.put(("status", f"Слежение за {char_name}...", self.ACCENT))

        last_sys_id: int | None = None
        etag: str | None = None

        while not stop_ev.is_set():
            try:
                if time.time() >= tokens["expires_at"] - 60:
                    tokens = refresh_access_token(tokens)

                req_headers = {"Authorization": f"Bearer {tokens['access_token']}"}
                if etag:
                    req_headers["If-None-Match"] = etag

                r = session.get(loc_url, params=DATASOURCE, headers=req_headers, timeout=15)

                if r.status_code == 304:
                    stop_ev.wait(POLL_INTERVAL)
                    continue

                if r.status_code == 401:
                    tokens = refresh_access_token(tokens)
                    continue

                r.raise_for_status()
                etag = r.headers.get("ETag")
                sys_id = r.json()["solar_system_id"]

                if sys_id != last_sys_id:
                    last_sys_id = sys_id
                    self.ui_queue.put(("status", "Загрузка данных системы...", self.ACCENT))
                    info = fetch_system_info(sys_id)
                    if not stop_ev.is_set():
                        self.ui_queue.put(("live_system", info))

                stop_ev.wait(POLL_INTERVAL)

            except requests.RequestException as exc:
                self.ui_queue.put(("status", f"Сеть/ESI: {exc}", self.DANGER))
                stop_ev.wait(15)
            except Exception as exc:
                self.ui_queue.put(("status", f"Ошибка: {exc}", self.DANGER))
                stop_ev.wait(15)

    def _poll_queue(self) -> None:
        try:
            while True:
                event, *payload = self.ui_queue.get_nowait()
                if event == "char":
                    self.char_name = payload[0]
                    self._update_mini_bar()
                elif event == "status":
                    text, color = payload
                    self.status_lbl.configure(text=text, fg=color)
                elif event == "live_system":
                    self._render_system(payload[0], is_manual=False)
                elif event == "manual_system":
                    self._render_system(payload[0], is_manual=True)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    WHScoutOverlay().run()