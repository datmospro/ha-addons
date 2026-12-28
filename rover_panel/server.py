#!/usr/bin/env python3
"""Sirve panel.html solo a traves de ingress de Home Assistant.

El HTML vive en la carpeta de configuracion propia del add-on (montada en
/addon_config solo lectura), fuera de config/www: no es accesible por
/local/ sin login. Editarlo ahi actualiza el panel sin reconstruir el
add-on. El puerto 8099 no se publica fuera del add-on.

Ademas guarda el estado compartido del panel (ultimo ID detectado,
contadores por maquina e IDs propios) en /data/state.json para que todos
los clientes vean lo mismo: GET /state lo devuelve y POST /state lo
fusiona (maximos y union, nunca retrocede) y devuelve el resultado.
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HTML_PATH = os.environ.get("PANEL_HTML", "/addon_config/panel.html")
STATE_PATH = os.environ.get("PANEL_STATE", "/data/state.json")
PORT = 8099
LOCK = threading.Lock()
EMPTY = {"lastId": 0, "plays": {}, "mineIds": [], "playsResetAt": 0, "favorites": {}, "lastPlayed": {}}


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return dict(EMPTY, plays={}, mineIds=[], favorites={}, lastPlayed={})
    return {
        "lastId": int(data.get("lastId") or 0),
        "plays": {str(k): int(v) for k, v in (data.get("plays") or {}).items()},
        "mineIds": [int(i) for i in (data.get("mineIds") or [])],
        "playsResetAt": int(data.get("playsResetAt") or 0),
        "favorites": {
            str(k): {"fav": bool(v.get("fav")), "ts": int(v.get("ts") or 0)}
            for k, v in (data.get("favorites") or {}).items()
            if isinstance(v, dict)
        },
        "lastPlayed": {
            str(k): int(v) for k, v in (data.get("lastPlayed") or {}).items()
        },
    }


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_PATH)


def merge(state, incoming):
    try:
        state["lastId"] = max(state["lastId"], int(incoming.get("lastId") or 0))
    except (TypeError, ValueError):
        pass
    try:
        reset_at = int(incoming.get("playsResetAt") or 0)
    except (TypeError, ValueError):
        reset_at = 0
    if reset_at > state["playsResetAt"]:
        state["playsResetAt"] = reset_at
        state["plays"] = {}
    if reset_at >= state["playsResetAt"]:
        for name, count in (incoming.get("plays") or {}).items():
            try:
                count = int(count)
            except (TypeError, ValueError):
                continue
            if count > state["plays"].get(str(name), 0):
                state["plays"][str(name)] = count
    mine = set(state["mineIds"])
    for pid in incoming.get("mineIds") or []:
        try:
            mine.add(int(pid))
        except (TypeError, ValueError):
            continue
    state["mineIds"] = sorted(mine)[-500:]
    for name, fav in (incoming.get("favorites") or {}).items():
        if not isinstance(fav, dict):
            continue
        try:
            ts = int(fav.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if ts > state["favorites"].get(str(name), {}).get("ts", 0):
            state["favorites"][str(name)] = {"fav": bool(fav.get("fav")), "ts": ts}
    for name, ts in (incoming.get("lastPlayed") or {}).items():
        try:
            ts = int(ts)
        except (TypeError, ValueError):
            continue
        if ts > state["lastPlayed"].get(str(name), 0):
            state["lastPlayed"][str(name)] = ts
    return state


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/state":
            with LOCK:
                self._json(load_state())
            return
        if path not in ("/", "/index.html", "/panel.html"):
            self.send_error(404)
            return
        try:
            with open(HTML_PATH, "rb") as fh:
                body = fh.read()
        except OSError:
            self.send_error(503, "panel.html no encontrado en la carpeta del add-on")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/state":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            incoming = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, TypeError):
            self.send_error(400)
            return
        with LOCK:
            state = merge(load_state(), incoming if isinstance(incoming, dict) else {})
            save_state(state)
        self._json(state)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
