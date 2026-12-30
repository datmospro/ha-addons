from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
os.chdir(os.path.dirname(os.path.abspath(__file__)))
class H(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", ""):
            self.path = "/panel.html"
        return super().do_GET()
    def log_message(self, *a):
        pass
ThreadingHTTPServer(("0.0.0.0", 8101), H).serve_forever()
