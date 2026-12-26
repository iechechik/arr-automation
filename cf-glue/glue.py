#!/usr/bin/env python3
"""cf-glue — HTTP-прокладка между Prowlarr и Cloudflare-треккерами через Solverr.

Prowlarr ходит в http://cf-glue:8888/<site>/<path>?<query> обычным HTTP.
glue держит одну сессию solverr на сайт: проходит Cloudflare-челлендж,
логинится (если задан login) и отдаёт Prowlarr готовую страницу — без
повторного запроса с cookie, который Cloudflare режет (см. Prowlarr#2937).

Конфиг (CFGLUE_CONFIG, по умолчанию /app/config.json):
{
  "solverr_url": "http://solverr:8191/v1",
  "budget_ms": 85000,
  "attempt_timeout_ms": 45000,
  "cache_ttl_s": 3600,
  "port": 8888,
  "sites": {
    "kinozal": {
      "upstream": "https://kinozal.guru",
      "encoding": "cp1251",
      "login": {"path": "/takelogin.php", "fields": {"username": "...", "password": "..."}},
      "logged_out_marker": "takelogin.php"
    }
  }
}
"""
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_PATH = os.environ.get("CFGLUE_CONFIG", "/app/config.json")
PORT = int(os.environ.get("PORT", "8888"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
MAX_CACHE_ENTRIES = 200
MIN_LEFT_MS = 15000       # меньше этого остатка бюджета новую попытку не начинаем
RETRY_RESERVE_MS = 17000  # сколько оставить на повтор, урезая первую попытку

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)-5s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("cf-glue")


class GlueError(Exception):
    pass


def _solverr_call(endpoint, payload, timeout_s):
    """POST to solverr /v1. Returns (solution_dict, None) or (None, error_text)."""
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        # solverr answers 500 with a JSON error body
        raw = e.read()
    except Exception as e:  # noqa: BLE001
        return None, f"transport: {e}"
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None, f"bad solverr json: {raw[:160]!r}"
    if data.get("status") != "ok":
        return None, data.get("message") or "solverr error"
    return data.get("solution") or {}, None


class Site:
    def __init__(self, name, conf, solverr_url, budget_ms, attempt_ms, cache_ttl_s):
        self.name = name
        self.upstream = conf["upstream"].rstrip("/")
        self.encoding = conf.get("encoding", "utf-8")
        self.login = conf.get("login") or None
        self.marker = conf.get("logged_out_marker") or None
        self.solverr_url = solverr_url
        self.budget_ms = int(conf.get("budget_ms") or budget_ms)
        self.attempt_ms = int(conf.get("attempt_timeout_ms") or attempt_ms)
        self.cache_ttl_s = int(conf.get("cache_ttl_s") or cache_ttl_s)
        self.session = f"cfglue_{name}"
        self.lock = threading.Lock()
        self.logged_in = not self.login  # сайтам без логина вход не нужен
        self.login_time = None
        self.last_ok = None
        self.last_error = None
        self.cache = {}  # key -> (ts, status, body_bytes)

    # -- solverr --------------------------------------------------------
    def _call(self, cmd, url, post_data=None, cap_ms=None):
        # одна попытка: не дольше attempt_timeout_ms; cap_ms режет её по остатку бюджета
        to_ms = self.attempt_ms if not cap_ms else min(int(cap_ms), self.attempt_ms)
        to_ms = max(1000, to_ms)
        payload = {
            "cmd": cmd,
            "url": url,
            "maxTimeout": to_ms,
            "session": self.session,
        }
        if post_data is not None:
            payload["postData"] = post_data
        return _solverr_call(self.solverr_url, payload, to_ms / 1000 + 30)

    def _is_logged_out(self, html):
        return bool(self.marker) and self.marker in html

    def _login(self, rid, deadline=None):
        if not self.login:
            raise GlueError("login is not configured for this site")
        url = self.upstream + self.login["path"]
        data = urllib.parse.urlencode(self.login["fields"])
        cap = None
        if deadline is not None:
            cap = int((deadline - time.time()) * 1000)
            if cap < 5000:
                raise GlueError("no time left in the request budget to log in")
        sol, err = self._call("request.post", url, data, cap)
        if err:
            raise GlueError(f"login POST failed: {err}")
        html = sol.get("response") or ""
        if self._is_logged_out(html):
            raise GlueError("login rejected: page still shows the login form")
        self.logged_in = True
        self.login_time = time.time()
        log.info("[%s] %s: login ok (%s)", rid, self.name, sol.get("url"))

    def _left_ms(self, deadline):
        return int((deadline - time.time()) * 1000)

    def _call_retry(self, rid, cmd, target, post_body=None, deadline=None):
        """Solverr call with one retry inside the request budget. A challenge solve
        can be slow or flaky (solverr is shared with other clients); a repeated
        attempt usually works, but Prowlarr waits no longer than 100 s."""
        attempts = 2
        err = None
        for attempt in range(1, attempts + 1):
            cap = self.attempt_ms
            if deadline is not None:
                left = self._left_ms(deadline)
                if left < MIN_LEFT_MS:
                    log.warning("[%s] %s: budget exhausted before attempt %d (%dms left)",
                                rid, self.name, attempt, left)
                    break
                reserve = RETRY_RESERVE_MS if attempt < attempts else 0  # оставить время на повтор
                cap = min(self.attempt_ms, left - reserve)
            sol, err = self._call(cmd, target, post_body, cap)
            if not err:
                return sol
            if attempt < attempts:
                log.warning("[%s] %s: solverr error on %s (%s), retry %d/%d",
                            rid, self.name, target, err, attempt + 1, attempts)
                time.sleep(1)
        raise GlueError(err or "request budget exhausted")

    def _fetch(self, rid, method, target, post_body=None, deadline=None):
        """One solverr roundtrip; transparently logs in again on a login page."""
        cmd = "request.post" if method == "POST" else "request.get"
        sol = self._call_retry(rid, cmd, target, post_body, deadline)
        html = sol.get("response") or ""
        if self._is_logged_out(html):
            log.info("[%s] %s: login page instead of %s -> re-login", rid, self.name, target)
            self.logged_in = False
            self._login(rid, deadline)
            sol = self._call_retry(rid, cmd, target, post_body, deadline)
            html = sol.get("response") or ""
            if self._is_logged_out(html):
                raise GlueError("still a login page after re-login")
        return sol, html

    # -- public ---------------------------------------------------------
    def handle(self, rid, method, rest_path, query, post_body):
        target = self.upstream + rest_path + (("?" + query) if query else "")
        cache_key = (method, target)
        # дедлайн до очереди: ожидание чужого запроса по сайту тоже съедает время Prowlarr
        deadline = time.time() + self.budget_ms / 1000.0

        with self.lock:
            if method == "GET" and self.cache_ttl_s > 0:
                hit = self.cache.get(cache_key)
                if hit and (time.time() - hit[0]) < self.cache_ttl_s:
                    self.last_ok = time.time()
                    return hit[1], hit[2], "hit"
            sol, html = self._fetch(rid, method, target, post_body, deadline)
            status = sol.get("status") or 200
            if not isinstance(status, int) or not (100 <= status <= 599):
                status = 200
            body = html.encode(self.encoding, "replace")
            if (method == "GET" and status == 200 and body
                    and self.cache_ttl_s > 0
                    and not self._is_logged_out(html)):
                if len(self.cache) >= MAX_CACHE_ENTRIES:
                    oldest = min(self.cache, key=lambda k: self.cache[k][0])
                    self.cache.pop(oldest, None)
                self.cache[cache_key] = (time.time(), status, body)
            self.last_ok = time.time()
            return status, body, "miss"

    def health(self):
        return {
            "upstream": self.upstream,
            "logged_in": self.logged_in,
            "login_time": self.login_time,
            "last_ok": self.last_ok,
            "last_error": self.last_error,
            "cache_entries": len(self.cache),
            "session": self.session,
        }


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


CFG = load_config(CONFIG_PATH)
SOLVERR_URL = os.environ.get("SOLVERR_URL") or CFG.get("solverr_url", "http://solverr:8191/v1")
BUDGET_MS = int(CFG.get("budget_ms", 85000))            # весь запрос целиком (< таймаута Prowlarr 100 с)
ATTEMPT_MS = int(CFG.get("attempt_timeout_ms", 45000))  # одна попытка у solverr
CACHE_TTL_S = int(CFG.get("cache_ttl_s", 3600))
if CFG.get("port"):
    PORT = int(CFG["port"])
SITES = {name: Site(name, conf, SOLVERR_URL, BUDGET_MS, ATTEMPT_MS, CACHE_TTL_S)
         for name, conf in CFG["sites"].items()}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cf-glue/1.0"

    def log_message(self, fmt, *args):  # silence default access log
        pass

    def _send(self, status, body, content_type, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _dispatch(self, method):
        rid = uuid.uuid4().hex[:6]
        started = time.time()
        parsed = urllib.parse.urlsplit(self.path)

        if parsed.path == "/healthz" or parsed.path == "/health":
            body = json.dumps({"status": "ok", "sites": {n: s.health() for n, s in SITES.items()}},
                              ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
            return

        parts = parsed.path.lstrip("/").split("/", 1)
        site_name = parts[0]
        rest_path = "/" + (parts[1] if len(parts) > 1 else "")
        site = SITES.get(site_name)
        if not site:
            msg = ("unknown site '%s'; known: %s" % (site_name, ", ".join(sorted(SITES))))
            log.warning("[%s] %s %s -> 404 %s", rid, method, self.path, msg)
            self._send(404, msg.encode(), "text/plain; charset=utf-8")
            return

        post_body = None
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            post_body = raw.decode("utf-8", "replace")

        try:
            status, body, source = site.handle(rid, method, rest_path, parsed.query, post_body)
        except GlueError as e:
            site.last_error = str(e)
            log.error("[%s] %s %s -> 502 %s", rid, method, self.path, e)
            self._send(502, ("cf-glue: %s" % e).encode("utf-8"), "text/plain; charset=utf-8")
            return
        except Exception as e:  # noqa: BLE001
            site.last_error = repr(e)
            log.exception("[%s] %s %s -> 500", rid, method, self.path)
            self._send(500, ("cf-glue: internal error: %s" % e).encode("utf-8"),
                       "text/plain; charset=utf-8")
            return

        elapsed = time.time() - started
        log.info("[%s] %s %s -> %s %d bytes in %.2fs (%s)", rid, method, self.path,
                 status, len(body), elapsed, source)
        charset = "windows-1251" if site.encoding.lower() in ("cp1251", "windows-1251") else site.encoding
        self._send(status, body, f"text/html; charset={charset}",
                   extra={"X-CFGlue-Cache": source})

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")


def main():
    log.info("cf-glue starting: port=%d solverr=%s sites=%s", PORT, SOLVERR_URL,
             ", ".join(sorted(SITES)))
    for name, s in SITES.items():
        log.info("  site %s: upstream=%s encoding=%s login=%s session=%s budget=%dms attempt=%dms cache=%ds",
                 name, s.upstream, s.encoding,
                 s.login["path"] if s.login else "no", s.session, s.budget_ms, s.attempt_ms, s.cache_ttl_s)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
