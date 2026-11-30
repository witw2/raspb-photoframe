"""REST API + static web GUI, on the standard library HTTP server."""
import hmac
import io
import ipaddress
import json
import logging
import mimetypes
import os
import shutil
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import imaging
from .library import PhotoError, clean_name

log = logging.getLogger(__name__)

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
CONTROL_ACTIONS = ("next", "prev", "pause", "resume", "toggle")
PAGE_MAX = 500
VECTOR_UPLOAD_MAX = 256 * 1024 * 1024
META_KEYS = ("from", "to", "onthisday", "month", "camera", "daytime")   # date / camera / time-of-day filters
FILTERS = ("all", "enabled", "hidden")


def parse_networks(spec):
    """'192.168.1.0/24, 100.64.0.0/10' -> list of networks. 'any' -> None (no check)."""
    spec = (spec or "").strip()
    if spec.lower() == "any":
        return None
    nets = []
    for part in spec.replace(";", ",").split(","):
        if part.strip():
            nets.append(ipaddress.ip_network(part.strip(), strict=False))
    return nets


def is_local_client(addr, extra_networks):
    """True for loopback / private / link-local addresses, or ones in extra_networks."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_private:
        return True
    return any(ip.version == n.version and ip in n for n in extra_networks)


class App:
    def __init__(self, library, settings, renderer, player, token="", max_upload_mb=60,
                 allow="", stats=None, health=None, vectors=None, people=None, meta=None, photomap=None):
        self.library = library
        self.settings = settings
        self.renderer = renderer
        self.player = player
        self.stats = stats
        self.health = health
        self.vectors = vectors
        self.people = people
        self.meta = meta
        self.photomap = photomap
        self.token = token
        self.max_upload = max_upload_mb * 1024 * 1024
        self.extra_networks = parse_networks(allow)  # None = allow everyone

    def photo_json(self, name, info, position=None, stat=False):
        q = quote(name, safe="")
        if stat is False:
            stat = self.stats.get(name) if self.stats else None
        return {
            "name": name,
            "enabled": info["enabled"],
            "size": info["size"],
            "added": info["added"],
            "modified": info["mtime"],
            "position": position,
            "shown": stat["shown"] if stat else 0,
            "last_shown": stat["last"] if stat else None,
            "seconds_shown": round(stat["seconds"]) if stat else 0,
            "url": "/api/photos/%s/file" % q,
            # t= changes when a thumbnail is remade, so browsers never keep a broken one
            "thumb": "/api/photos/%s/thumb?v=%d&t=%s" % (q, int(info["mtime"]), self.renderer.thumb_tag(name)),
        }

    def photo(self, name):
        names = self.library.names()
        p = self.photo_json(name, self.library.get(name), names.index(name) + 1 if name in names else None)
        if self.people:
            p["people"] = self.people.in_photo(name)
        if self.meta:
            p["meta"] = self.meta.info(name)
        return p


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # The default backlog of 5 is too small on a Pi Zero: while the CPU is busy
    # (thumbnails, slideshow), a burst of browser requests overflowed it and
    # connections were reset ("network error" in the browser).
    request_queue_size = 128

    def __init__(self, addr, app):
        super().__init__(addr, Handler)
        self.app = app


class Handler(BaseHTTPRequestHandler):
    server_version = "PhotoFrame/1.0"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    # ---- plumbing ------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Filename")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")

    def _dispatch(self, method):
        app = self.server.app
        url = urlsplit(self.path)
        self.query = parse_qs(url.query)
        parts = [unquote(p) for p in url.path.split("/") if p]
        try:
            if app.extra_networks is not None and not is_local_client(
                    self.client_address[0], app.extra_networks):
                log.warning("Refused %s from non-local address %s", self.path, self.client_address[0])
                self.close_connection = True
                raise PhotoError(403, "Only available on the local network")
            if method == "GET" and (not parts or parts == ["index.html"]):
                return self._send_file(os.path.join(WEB_DIR, "index.html"),
                                       "text/html; charset=utf-8", "no-cache")
            # interactive API docs (Swagger UI) + the OpenAPI description it reads
            if method == "GET" and parts in (["docs"], ["api", "docs"]):
                return self._send_file(os.path.join(WEB_DIR, "docs.html"),
                                       "text/html; charset=utf-8", "no-cache")
            if method == "GET" and parts in (["openapi.json"], ["api", "openapi.json"]):
                return self._send_file(os.path.join(WEB_DIR, "openapi.json"),
                                       "application/json; charset=utf-8", "no-cache")
            if not parts or parts[0] != "api":
                raise PhotoError(404, "Not found")
            self._check_auth(app)
            self._route(app, method, parts[1:])
        except PhotoError as e:
            if e.status >= 500:
                log.error("%s %s: %s", method, self.path, e.message)
            self._json({"error": e.message}, e.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("Error handling %s %s", method, self.path)
            self._json({"error": "Internal server error"}, 500)

    def _check_auth(self, app):
        if not app.token:
            return
        auth = self.headers.get("Authorization", "")
        given = auth[7:] if auth.startswith("Bearer ") else self.query.get("token", [""])[0]
        if not hmac.compare_digest(given.encode(), app.token.encode()):
            raise PhotoError(401, "Missing or wrong token")

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1024 * 1024:
            raise PhotoError(413, "Request body too large")
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            raise PhotoError(400, "Body must be valid JSON")

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, path, ctype=None, cache="no-cache", download_name=None):
        try:
            f = open(path, "rb")
        except FileNotFoundError:
            raise PhotoError(404, "Not found")
        with f:
            st = os.fstat(f.fileno())
            etag = '"%x-%x"' % (int(st.st_mtime * 1000), st.st_size)
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", ctype or mimetypes.guess_type(path)[0]
                             or "application/octet-stream")
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            if download_name:
                self.send_header("Content-Disposition",
                                 "inline; filename*=UTF-8''%s" % quote(download_name, safe=""))
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(f, self.wfile, 64 * 1024)

    # ---- routes --------------------------------------------------------
    def _route(self, app, method, r):
        lib, player = app.library, app.player
        n = len(r)

        if n == 0 and method == "GET":
            return self._json({"docs": "/docs", "openapi": "/openapi.json", "endpoints": [
                "GET /api/status", "GET /api/photos?offset=&limit=&q=&filter=all|enabled|hidden",
                "POST /api/photos",
                "GET|PATCH|DELETE /api/photos/{name}", "GET /api/photos/{name}/file",
                "GET /api/photos/{name}/thumb", "POST /api/photos/{name}/show",
                "POST /api/photos/bulk", "PUT /api/order", "GET|PATCH /api/settings",
                "POST /api/control/{next|prev|pause|resume|toggle}", "POST /api/rescan",
                "GET /api/health", "GET /api/stats", "GET /api/stats/photos?sort=most|least|recent|longest|never",
                "POST /api/stats/reset", "GET|PUT|DELETE /api/vectors", "GET /api/vectors/missing",
                "POST /api/search", "GET /api/photos/{name}/similar",
                "PUT|DELETE /api/playlist"]})

        if r == ["status"] and method == "GET":
            st = player.status()
            st["max_upload_mb"] = app.max_upload // (1024 * 1024)
            st["search"] = app.vectors.summary(self._client_ip()) if app.vectors else None
            if st["search"] is not None and app.people:
                st["search"]["people"] = app.people.summary()
            if st["search"] is not None and app.photomap:
                st["search"]["map_missing"] = app.photomap.missing()
            st["current_thumb"] = None
            if st["current"]:
                try:
                    st["current_thumb"] = app.photo_json(st["current"], lib.get(st["current"]))["thumb"]
                except PhotoError:
                    pass
            return self._json(st)

        if r == ["settings"]:
            if method == "GET":
                return self._json(app.settings.get())
            if method in ("PATCH", "PUT"):
                return self._json(app.settings.update(self._read_json()))

        if n == 2 and r[0] == "control" and method == "POST":
            if r[1] not in CONTROL_ACTIONS:
                raise PhotoError(404, "Unknown action %s (use %s)" % (r[1], ", ".join(CONTROL_ACTIONS)))
            player.command(r[1])
            return self._json({"ok": True, "action": r[1]})

        if r == ["health"] and method == "GET":
            if not app.health:
                raise PhotoError(404, "Health information is not available")
            return self._json(app.health.collect())

        if r and r[0] == "stats":
            if not app.stats:
                raise PhotoError(404, "Statistics are not available")
            if r == ["stats"] and method == "GET":
                summary = app.stats.summary(self._int_param("days", 14, 1, 60))
                for item in summary["recent"]:
                    try:
                        item["thumb"] = app.photo_json(item["name"], lib.get(item["name"]))["thumb"]
                    except PhotoError:
                        item["thumb"] = None
                return self._json(summary)
            if r == ["stats", "photos"] and method == "GET":
                offset = self._int_param("offset", 0, 0, 10 ** 9)
                limit = self._int_param("limit", 50, 1, PAGE_MAX)
                sort = self.query.get("sort", ["most"])[0]
                try:
                    total, page = app.stats.rows(sort, self.query.get("q", [""])[0], offset, limit)
                except ValueError as e:
                    raise PhotoError(400, str(e))
                names = lib.names()
                index = {n: i for i, n in enumerate(names, 1)}
                return self._json({
                    "total": total, "offset": offset, "limit": limit, "sort": sort,
                    "photos": [app.photo_json(n, i, index.get(n), stat=s if s.get("shown") else None)
                               for n, i, s in page]})
            if r == ["stats", "reset"] and method == "POST":
                app.player.flush_stats()
                app.stats.reset()
                return self._json({"ok": True, "since": app.stats.since})

        if r and r[0] == "map":
            pm = app.photomap
            if not pm:
                raise PhotoError(404, "The map is not available")
            if r == ["map"] and method == "GET":
                body = pm.response()
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return
            if r == ["map", "layout"] and method == "PUT":
                length = int(self.headers.get("Content-Length") or 0)
                if length > 64 * 1024 * 1024:
                    raise PhotoError(413, "Too much at once")
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                except ValueError:
                    raise PhotoError(400, "Body must be valid JSON")
                return self._json({"points": pm.put_layout(body if isinstance(body, dict) else {})})
            if r == ["map", "progress"] and method == "GET":
                return self._json(pm.progress())
            if r == ["map", "layout"] and method == "GET":   # what the PC placed last time
                return self._json({"order": pm.layout_order()})
            if len(r) == 3 and r[1] == "atlas" and method == "GET" and r[2].endswith(".jpg"):
                try:
                    page = int(r[2][:-4])
                except ValueError:
                    raise PhotoError(404, "No such atlas page")
                return self._send_file(pm.atlas_path(page), "image/jpeg", "public, max-age=31536000, immutable")
            raise PhotoError(404 if method == "GET" else 405, "No route for %s /api/%s" % (method, "/".join(r)))

        if r == ["meta"] and method == "GET":
            if not app.meta:
                raise PhotoError(404, "Not available")
            return self._json(app.meta.overview())

        if r and r[0] == "people":
            return self._people(app, method, r[1:])

        if r and r[0] in ("vectors", "search"):
            return self._vectors(app, method, r)

        if r == ["playlist"]:
            if method == "PUT":
                body = self._read_json()
                names = body.get("names") if isinstance(body, dict) else None
                if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
                    raise PhotoError(400, 'Expected {"names": [...], "label": "..."}')
                count = player.set_selection(names, body.get("label", ""))
                return self._json({"playing": count, "label": player.selection()["label"]})
            if method == "DELETE":
                player.clear_selection()
                return self._json({"ok": True})
            if method == "GET":
                return self._json({"selection": player.selection()})

        if r == ["varied", "check"] and method == "GET":
            from .player import VARIED_CANDIDATES, VARIED_RECENT
            vec = self._need_vectors(app)
            shown = [n for n, _ in list(app.stats.recent)] if app.stats else []
            data = vec.compare_orders(self._int_param("count", 16, 4, 40), VARIED_CANDIDATES,
                                      VARIED_RECENT, shown)
            info = dict(lib.items())
            for key in ("plain", "varied", "shown"):
                for p in data[key]["photos"]:
                    if p["name"] in info:
                        p["thumb"] = app.photo_json(p["name"], info[p["name"]], stat=None)["thumb"]
            return self._json(data)

        if r == ["rescan"] and method == "POST":
            return self._json({"changed": lib.scan(), "count": len(lib.names())})

        if r == ["order"] and method == "PUT":
            body = self._read_json()
            names = body.get("names") if isinstance(body, dict) else body
            if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
                raise PhotoError(400, 'Expected {"names": [...]} in the new order')
            lib.reorder(names)
            return self._json({"order": lib.names()})

        if r == ["photos"]:
            if method == "GET":
                return self._list_photos(app)
            if method == "POST":
                return self._upload(app)

        if r == ["photos", "bulk"] and method == "POST":
            body = self._read_json()
            names = body.get("names") if isinstance(body, dict) else None
            action = body.get("action") if isinstance(body, dict) else None
            if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
                raise PhotoError(400, 'Expected {"action": ..., "names": [...]}')
            if action == "delete":
                count = lib.delete(names)
            elif action in ("enable", "disable"):
                count = lib.set_enabled(names, action == "enable")
            else:
                raise PhotoError(400, "action must be delete, enable or disable")
            return self._json({"action": action, "affected": count})

        if n >= 2 and r[0] == "photos":
            name = r[1]
            if n == 2:
                if method == "GET":
                    return self._json(app.photo(name))
                if method == "DELETE":
                    lib.delete([name])
                    return self._json({"deleted": name})
                if method == "PATCH":
                    body = self._read_json()
                    if not isinstance(body, dict):
                        raise PhotoError(400, "Expected a JSON object")
                    lib.get(name)
                    if "enabled" in body:
                        if not isinstance(body["enabled"], bool):
                            raise PhotoError(400, "enabled must be true or false")
                        lib.set_enabled([name], body["enabled"])
                    if "position" in body:
                        pos = body["position"]
                        if isinstance(pos, bool) or not isinstance(pos, int):
                            raise PhotoError(400, "position must be an integer (1 = first)")
                        names = [x for x in lib.names() if x != name]
                        names.insert(max(0, min(len(names), pos - 1)), name)
                        lib.reorder(names)
                    if "name" in body:
                        name = lib.rename(name, body["name"])
                    return self._json(app.photo(name))
            if n == 3 and method == "GET" and r[2] == "file":
                lib.get(name)
                return self._send_file(lib.path(name), cache="no-cache", download_name=name)
            if n == 3 and method == "GET" and r[2] == "thumb":
                path = app.renderer.thumb(name)
                cache = "public, max-age=31536000, immutable" if "v" in self.query else "no-cache"
                return self._send_file(path, "image/jpeg", cache)
            if n == 3 and method == "GET" and r[2] == "similar":
                lib.get(name)
                vec = self._need_vectors(app).vector_of(name)
                if vec is None:
                    raise PhotoError(409, "%s has no vector yet" % name)
                return self._search_results(app, vec, None, exclude=name)
            if n == 3 and method == "POST" and r[2] == "thumb":
                lib.get(name)
                app.renderer.remake_thumb(name)
                return self._json(app.photo(name))
            if n == 3 and method == "POST" and r[2] == "show":
                lib.get(name)
                player.command("show", name)
                return self._json({"ok": True, "showing": name})

        raise PhotoError(404 if method == "GET" else 405, "No route for %s /api/%s" % (method, "/".join(r)))

    # ---- vectors & search ----------------------------------------------
    def _need_vectors(self, app):
        if not app.vectors:
            raise PhotoError(404, "Vector search is not available")
        return app.vectors

    def _vectors(self, app, method, r):
        vec = self._need_vectors(app)
        if r == ["vectors"]:
            if method == "GET":
                return self._json(vec.status())
            if method == "DELETE":
                vec.clear()
                return self._json(vec.status())
            if method == "PUT":
                length = int(self.headers.get("Content-Length") or 0)
                if length > VECTOR_UPLOAD_MAX:
                    self.close_connection = True
                    raise PhotoError(413, "Too much at once; send at most %d MB per request"
                                     % (VECTOR_UPLOAD_MAX // 1048576))
                data = self.rfile.read(length) if length else b""
                added, replaced = vec.put(self.query.get("model", [""])[0],
                                          self._int_param("dim", 0, 0, 10 ** 6), data,
                                          self.query.get("replace", ["0"])[0] in ("1", "true", "yes"))
                return self._json(dict(vec.status(), added=added, replaced=replaced))
        if r == ["vectors", "helper"] and method == "POST":
            body = self._read_json()
            run = vec.helper_checkin(self._client_ip(), body if isinstance(body, dict) else {},
                                     self._int_param("wait", 0, 0, 30))
            return self._json({"run": run})
        if r == ["vectors", "run"] and method == "POST":
            vec.request_run()
            return self._json({"ok": True})
        if r == ["vectors", "file"] and method == "GET":   # all vectors, for the PC's map layout
            return self._send_file(vec.vec_path, "application/octet-stream", "no-cache")
        if r == ["vectors", "missing"] and method == "GET":
            return self._json({"missing": vec.missing(self._int_param("limit", 1000, 1, 10 ** 6)),
                               "status": vec.status()})
        if r == ["search"] and method == "POST":
            body = self._read_json()
            v = body.get("vector") if isinstance(body, dict) else None
            if not isinstance(v, list) or not v or not all(
                    isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
                raise PhotoError(400, 'Expected {"vector": [numbers], "model": "..."}')
            for key in ("limit", "offset", "filter", "min_score", "person") + META_KEYS:
                if key in body:
                    self.query[key] = [str(body[key])]
            return self._search_results(app, v, body.get("model"))
        raise PhotoError(404 if method == "GET" else 405, "No route for %s /api/%s" % (method, "/".join(r)))

    # ---- people ----------------------------------------------------------
    def _people(self, app, method, r):
        pp = app.people
        if not pp:
            raise PhotoError(404, "People are not available")
        if r == [] and method == "GET":
            return self._json({"people": pp.list(self.query.get("ignored", ["0"])[0] in ("1", "true")),
                               "summary": pp.summary()})
        if r == ["todo"] and method == "GET":
            return self._json({"photos": pp.todo(self._int_param("limit", 1000, 1, 10 ** 6))})
        if r == ["export"] and method == "GET":
            return self._json(pp.export())
        if r == ["import"] and method == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            if length > 64 * 1024 * 1024:
                raise PhotoError(413, "Too much at once")
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except ValueError:
                raise PhotoError(400, "Body must be valid JSON")
            return self._json({"imported": pp.import_(body if isinstance(body, dict) else {}),
                               "summary": pp.summary()})
        if r == ["crops"] and method == "PUT":
            length = int(self.headers.get("Content-Length") or 0)
            if length > 64 * 1024 * 1024:
                raise PhotoError(413, "Too much at once")
            return self._json({"added": pp.put_crops(self.rfile.read(length) if length else b"")})
        if len(r) == 2 and r[0] == "faces":
            if method == "GET":
                data = pp.crop(r[1])
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                return
            if method == "DELETE":
                pp.remove_face(r[1])
                return self._json({"ok": True})
        if len(r) >= 1:
            pid = r[0]
            if len(r) == 1 and method == "GET":
                return self._json(pp.get(pid))
            if len(r) == 1 and method == "PATCH":
                body = self._read_json()
                return self._json(pp.update(pid, body if isinstance(body, dict) else {}))
            if r[1:] == ["merge"] and method == "POST":
                body = self._read_json()
                return self._json(pp.merge(pid, (body or {}).get("into")))
            if r[1:] == ["photos"] and method == "GET":
                names = self._meta_filter(app, pp.photos_of(pid))
                offset = self._int_param("offset", 0, 0, 10 ** 9)
                limit = self._int_param("limit", 60, 1, PAGE_MAX)
                info = dict(app.library.items())
                return self._json({"total": len(names), "offset": offset, "limit": limit,
                                   "version": app.library.version,
                                   "names": names if self.query.get("names", ["0"])[0] == "1" else None,
                                   "photos": [app.photo_json(n, info[n]) for n in names[offset:offset + limit] if n in info]})
            if r[1:] == ["faces"] and method == "GET":
                faces = pp.faces_of(pid)
                offset = self._int_param("offset", 0, 0, 10 ** 9)
                limit = self._int_param("limit", 120, 1, 1000)
                return self._json({"total": len(faces), "faces": faces[offset:offset + limit]})
        raise PhotoError(404 if method == "GET" else 405, "No route for %s /api/people/%s" % (method, "/".join(r)))

    def _meta_filter(self, app, names):
        """Apply ?from=&to=&onthisday=&camera=&daytime= when given."""
        q = {k: self.query.get(k, [""])[0] for k in META_KEYS}
        if not app.meta or not any(q.values()):
            return names
        return app.meta.filter(names, q)

    def _client_ip(self):
        ip = self.client_address[0]
        return ip[7:] if ip.startswith("::ffff:") else ip

    def _search_results(self, app, vector, model, exclude=None):
        """Score photos and answer with one page, best match first."""
        offset = self._int_param("offset", 0, 0, 10 ** 9)
        limit = self._int_param("limit", 60, 1, PAGE_MAX)
        flt = self.query.get("filter", ["all"])[0]
        if flt not in FILTERS:
            raise PhotoError(400, "filter must be all, enabled or hidden")
        try:
            min_score = float(self.query.get("min_score", ["-1"])[0])
        except ValueError:
            raise PhotoError(400, "min_score must be a number")
        items = app.library.items()
        person = self.query.get("person", [""])[0]
        if person and app.people:
            only = set(app.people.photos_of(person))
            items = [(n, i) for n, i in items if n in only]
        info = {n: i for n, i in items}
        position = {n: p for p, (n, _) in enumerate(items, 1)}
        names = [n for n, i in items if n != exclude and (
            flt == "all" or (flt == "enabled") == bool(i["enabled"]))]
        names = self._meta_filter(app, names)
        scored = [(n, s) for n, s in app.vectors.search(vector, model, names) if s >= min_score]
        page = scored[offset:offset + limit]
        photos = []
        for n, s in page:
            p = app.photo_json(n, info[n], position.get(n))
            p["score"] = round(s, 4)
            photos.append(p)
        return self._json({"version": app.library.version, "total": len(scored), "offset": offset, "limit": limit,
                           "model": app.vectors.model, "photos": photos})

    def _discard(self, length):
        while length > 0:
            chunk = self.rfile.read(min(256 * 1024, length))
            if not chunk:
                break
            length -= len(chunk)

    def _int_param(self, key, default, lo, hi):
        raw = self.query.get(key, [None])[0]
        if raw in (None, ""):
            return default
        try:
            return max(lo, min(hi, int(raw)))
        except ValueError:
            raise PhotoError(400, "%s must be an integer" % key)

    def _list_photos(self, app):
        """GET /api/photos?offset=0&limit=100&q=text&filter=all|enabled|hidden"""
        offset = self._int_param("offset", 0, 0, 10 ** 9)
        limit = self._int_param("limit", 100, 1, PAGE_MAX)
        q = self.query.get("q", [""])[0].strip().lower()
        flt = self.query.get("filter", ["all"])[0]
        if flt not in ("all", "enabled", "hidden"):
            raise PhotoError(400, "filter must be all, enabled or hidden")
        version = app.library.version
        matches = []
        for pos, (name, info) in enumerate(app.library.items(), 1):
            if q and q not in name.lower():
                continue
            if (flt == "enabled" and not info["enabled"]) or (flt == "hidden" and info["enabled"]):
                continue
            matches.append((pos, name, info))
        keep = [n for _, n, _ in matches]
        person = self.query.get("person", [""])[0]
        if person and app.people:
            only = set(app.people.photos_of(person))
            keep = [n for n in keep if n in only]
        keep = self._meta_filter(app, keep)
        if len(keep) != len(matches):
            keep = set(keep)
            matches = [m for m in matches if m[1] in keep]
        page = matches[offset:offset + limit]
        return self._json({
            "version": version,
            "total": len(matches),
            "offset": offset,
            "limit": limit,
            "names": [n for _, n, _ in matches] if self.query.get("names", ["0"])[0] == "1" else None,
            "photos": [app.photo_json(n, i, pos) for pos, n, i in page],
        })

    def _upload(self, app):
        lib = app.library
        length = self.headers.get("Content-Length")
        if length is None:
            raise PhotoError(411, "Content-Length required")
        length = int(length)
        if length > app.max_upload:
            self.close_connection = True
            raise PhotoError(413, "File too large (limit %d MB)" % (app.max_upload // 1048576))
        overwrite = self.query.get("overwrite", ["0"])[0] in ("1", "true", "yes")
        ctype = self.headers.get("Content-Type", "")
        stored = []
        if ctype.startswith("multipart/form-data"):
            body = self.rfile.read(length)
            msg = BytesParser(policy=policy.HTTP).parsebytes(
                b"Content-Type: " + ctype.encode("latin-1") + b"\r\n\r\n" + body)
            del body
            for part in msg.iter_parts():
                filename = part.get_filename()
                if not filename:
                    continue
                data = part.get_payload(decode=True) or b""
                stored.append(lib.save_upload(io.BytesIO(data), len(data), filename,
                                              overwrite, imaging.verify_image))
            if not stored:
                raise PhotoError(400, "No files found in the form data")
        else:
            name = self.query.get("name", [""])[0] or unquote(self.headers.get("X-Filename", ""))
            try:
                if not name:
                    raise PhotoError(400, "Give the file name as ?name=photo.jpg or an X-Filename header")
                clean_name(name)  # reject bad types before receiving the file...
            except PhotoError:
                # ...but read (and discard) the body first: answering while the browser
                # is still sending makes it report "network error" instead of our message
                self._discard(length)
                raise
            stored.append(lib.save_upload(self.rfile, length, name, overwrite, imaging.verify_image))
        return self._json({"uploaded": [app.photo(n) for n in stored]}, 201)
