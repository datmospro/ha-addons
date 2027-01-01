#!/usr/bin/env python3
"""Proxy ingress -> Panel de modelos en el PC de Marc.

Solo escucha dentro del add-on (ingress de Home Assistant pone el login).
Reenvia al backend del PC anadiendo el token secreto configurado en las
opciones del add-on; el navegador nunca ve el token ni la IP del PC.
El backend del PC debe exigir ese token y el firewall de Windows solo
debe aceptar conexiones al puerto del panel desde la IP de HA.
"""
import http.client
import json
import logging
import threading
from contextlib import nullcontext
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from recovery import ACTION, ModelRecovery

OPTIONS_PATH = "/data/options.json"
PORT = 8100
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length"}


def load_options():
    try:
        with open(OPTIONS_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


recovery = ModelRecovery(load_options)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _panel(self):
        try:
            body=open("/panel.html","rb").read()
        except OSError:
            body=b"panel.html no encontrado"
        self.send_response(200)
        self.send_header("Content-Type","text/html; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.end_headers();self.wfile.write(body)

    def _activity(self):
        opts = load_options()
        target = [str(opts.get("pc_host") or "").strip(), int(opts.get("pc_port") or 8765)]
        body = json.dumps({"events": recovery.events(target)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/","/index.html"):
            self._panel()
        elif re.fullmatch(r"(?:/api/hassio_ingress/[a-zA-Z0-9_~.-]+)?/api/panel-activity", self.path):
            self._activity()
        else:
            self._proxy()

    def _proxy(self):
        opts = load_options()
        host = str(opts.get("pc_host") or "").strip()
        port = int(opts.get("pc_port") or 8765)
        token = str(opts.get("token") or "").strip()
        if not host or not token:
            body = ("Panel de modelos sin configurar: falta pc_host o token "
                    "en las opciones del add-on.").encode()
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        length = int(self.headers.get("Content-Length") or 0)
        payload = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["X-Panel-Token"] = token
        headers["X-Forwarded-For"] = self.client_address[0]
        conn = http.client.HTTPConnection(host, port, timeout=30)
        try:
            action = ACTION.fullmatch(self.path) if self.command == "POST" else None
            with recovery.lock if action else nullcontext():
                conn.request(self.command, self.path, body=payload, headers=headers)
                resp = conn.getresponse()
                if action and resp.status == 200 and opts.get("restore_last_model", True):
                    try:
                        recovery.manual_action([host, port], action)
                    except OSError as error:
                        logging.warning("No se pudo guardar la acción: %s", error)
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = resp.read(16384)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.write(b"0\r\n\r\n")
        except OSError:
            body = ("No se puede contactar con el Panel de modelos en el PC. "
                    "Comprueba que el PC esta encendido, el panel en marcha "
                    "y el firewall permite la IP de Home Assistant.").encode()
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass
        finally:
            conn.close()

    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=recovery.run, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
