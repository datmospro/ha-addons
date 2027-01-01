"""Remember and recover the last model through the existing panel API."""
import http.client
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

MODEL_ID = re.compile(r"[a-z0-9-]+")
ACTION = re.compile(r"(?:/api/hassio_ingress/[a-zA-Z0-9_~.-]+)?/api/models/([a-z0-9-]+)/(load|unload|stop)(?:\?interrupt=1)?$")
ACTIVE = {"ready", "busy", "prefill", "generating"}
INACTIVE = {"off", "unloaded"}


class ModelRecovery:
    def __init__(self, load_options, state_path="/data/last-model.json"):
        self.load_options = load_options
        self.path = Path(state_path)
        self.lock = threading.Lock()
        self.recovering = True
        self.retry_at = 0
        self.failed_probes = 0
        self.probe_target = None
        self.manual_load = None
        self.activity_path = self.path.with_name("panel-activity.json")
        try:
            self.activity = json.loads(self.activity_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.activity = {}

    def record(self, target, kind, model=None):
        event = {"kind": kind, "at": datetime.now(timezone.utc).isoformat()}
        if model:
            event["model"] = model
        history = self.activity.get("events", []) if self.activity.get("target") == target else []
        state = {"target": target, "events": [event, *history[:39]]}
        temporary = self.activity_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(self.activity_path)
        self.activity = state

    def events(self, target):
        return self.activity.get("events", []) if self.activity.get("target") == target else []

    def remember(self, target, model):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"target": target, "model": model}), encoding="utf-8")
        temporary.replace(self.path)

    def remembered(self, target):
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
            value = record.get("model")
            return value if record.get("target") == target and isinstance(value, str) and MODEL_ID.fullmatch(value) else None
        except (OSError, ValueError, AttributeError):
            return None

    def manual_action(self, target, match):
        model, action = match.groups()
        if action == "load":
            self.manual_load = model
        elif self.remembered(target) == model:
            self.remember(target, None)
            self.record(target, "unloaded", model)
        if action != "load" and self.manual_load == model:
            self.manual_load = None
        self.recovering = False

    def request(self, target, token, method, path):
        conn = http.client.HTTPConnection(*target, timeout=3 if path == "/api/session" else 25)
        try:
            conn.request(method, path, headers={"X-Panel-Token": token, "X-Panel-Action": "1"})
            response = conn.getresponse()
            if response.status != 200:
                raise OSError(f"Panel HTTP {response.status}")
            return json.loads(response.read())
        finally:
            conn.close()

    def check(self):
        opts = self.load_options()
        if not opts.get("pc_host") or not opts.get("token"):
            return
        target = [str(opts["pc_host"]).strip(), int(opts.get("pc_port") or 8765)]
        token = str(opts["token"]).strip()
        with self.lock:
            events = self.events(target)
            connection = next((e["kind"] for e in events if e["kind"] in {"online", "offline", "reconnected"}), None)
            if self.probe_target != target:
                self.probe_target = target
                self.failed_probes = 0
            try:
                session = self.request(target, token, "GET", "/api/session")
                if session.get("panel") != "modelos":
                    raise ValueError("Respuesta de sesión inesperada")
            except (OSError, ValueError, AttributeError, http.client.HTTPException):
                self.failed_probes += 1
                if self.failed_probes >= 2:
                    self.recovering = True
                    if connection != "offline":
                        self.record(target, "offline")
                return
            self.failed_probes = 0
            if connection == "offline":
                self.record(target, "reconnected")
            elif connection is None:
                self.record(target, "online")
            try:
                models = self.request(target, token, "GET", "/api/status")["models"]
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                return
            if not isinstance(models, list) or not models or any(m.get("state") == "unknown" for m in models):
                return
            last = self.remembered(target)
            active = [m["id"] for m in models if m.get("loaded") and m.get("state") in ACTIVE]
            current = next((m for m in models if m.get("id") == last), None)
            if active:
                selected = next((m for m in (self.manual_load, last) if m in active), None)
                if selected is None and len(active) == 1:
                    selected = active[0]
                if selected:
                    events = self.events(target)
                    previous = next((e for e in events if e["kind"] in {"reconnected", "requested", "loaded", "still_active", "unloaded"}), {})
                    model_name = next((m.get("name") or m["id"] for m in models if m["id"] == selected), selected)
                    if previous.get("kind") == "reconnected" and selected == last:
                        self.record(target, "still_active", model_name)
                    elif previous.get("kind") not in {"loaded", "still_active"} or previous.get("model") != model_name:
                        self.record(target, "loaded", model_name)
                if selected and selected != last:
                    self.remember(target, selected)
                if selected == self.manual_load:
                    self.manual_load = None
                self.recovering = False
                return
            if not self.recovering:
                if current and current.get("state") in INACTIVE and not current.get("pending"):
                    self.remember(target, None)
                return
            if not opts.get("restore_last_model", True) or not current or time.monotonic() < self.retry_at:
                return
            # Do not compete with another load or an occupied model port.
            if any(m.get("pending") or m.get("loaded") or m.get("state") not in INACTIVE for m in models):
                return
            self.retry_at = time.monotonic() + 60
            try:
                self.request(target, token, "POST", f"/api/models/{last}/load")
                self.record(target, "requested", current.get("name") or last)
                logging.info("Recuperación solicitada para %s", last)
            except (OSError, ValueError, http.client.HTTPException) as error:
                self.record(target, "failed", current.get("name") or last)
                logging.warning("No se pudo recuperar el modelo: %s", error)

    def run(self):
        while True:
            try:
                self.check()
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                logging.warning("Comprobación de recuperación fallida: %s", error)
            time.sleep(10)
