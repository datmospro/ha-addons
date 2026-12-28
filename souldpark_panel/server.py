#!/usr/bin/env python3
"""Sirve SouldPark.html solo a traves de ingress de Home Assistant.

El HTML vive en la carpeta de configuracion propia del add-on
(app_configs/souldpark, montada en /addon_config solo lectura), fuera de
config/www: no es accesible por /local/ sin login. Editarlo ahi actualiza
el panel sin reconstruir el add-on. El puerto 8099 no se publica fuera.
"""
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HTML_PATH = os.environ.get("SOULDPARK_HTML", "/addon_config/SouldPark.html")
PORT = 8099


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/", "/index.html", "/SouldPark.html"):
            self.send_error(404)
            return
        try:
            with open(HTML_PATH, "rb") as fh:
                body = fh.read()
        except OSError:
            self.send_error(503, "SouldPark.html no encontrado en app_configs/souldpark")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
