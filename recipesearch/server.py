"""HTTP server.

Search UI / API (unchanged from the standalone version):
  GET  /                      UI
  GET  /api/search            q, inc, exc (comma lists), ib/xb (book ids), limit, offset
  GET  /api/recipe?id=        full ingredient list for one recipe
  GET  /file?book=ID          the book's PDF (Range supported) so #page=N links work
Management:
  GET    /api/status          libraries, progress, counts
  GET    /api/browse?path=    sub-directories under BOOKS_DIR (for the "add directory" picker)
  POST   /api/libraries       {"path": "/books/..."}  add a directory and start indexing it
  DELETE /api/libraries?id=   remove a library and its recipes from the index (files are untouched)
  POST   /api/scan            {"retry": true}  scan now (optionally retrying failed books)
  GET    /api/pagemap?book=ID           printed-page <-> PDF-page anchors for a book (+ sample recipes)
  POST   /api/pagemap                   {"book_id", "anchors": [[pdf, printed], ...]}  save (empty list clears)
  POST   /api/locate-pages              {"book_id"}  find each recipe's PDF page by searching the PDF text (background)
  POST   /api/pagemap/detect            {"book_id"}  guess the anchor from the PDF's own page numbers
  GET    /api/health          unauthenticated liveness probe
"""
import base64, hmac, json, os, re, signal, sys
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from . import config, db, pagemap
from .engine import Engine, NeedsReindex, inside, log

HERE = os.path.dirname(os.path.abspath(__file__))
WORD = re.compile(r"[^\W_]+", re.U)
OK = "coalesce(b.status,'ok')='ok'"


def phrase(term):
    words = WORD.findall(term)
    return '"' + " ".join(words) + '"' if words else None


def build_match(q, inc, exc):
    pos = []
    for w in WORD.findall(q):
        pos.append(f'"{w}"*')           # prefix match, porter-stemmed index
    for t in inc:
        p = phrase(t)
        if p:
            pos.append(f"ingredients:{p}")
    if not pos:
        return None
    m = " AND ".join(pos)
    negs = [f"ingredients:{p}" for p in map(phrase, exc) if p]
    if negs:
        m = f"({m}) NOT ({' OR '.join(negs)})"
    return m


def search(params):
    C = db.reader()
    q = params.get("q", [""])[0]
    inc = [x for x in params.get("inc", [""])[0].split(",") if x.strip()]
    exc = [x for x in params.get("exc", [""])[0].split(",") if x.strip()]
    ib = [int(x) for x in params.get("ib", [""])[0].split(",") if x.strip().isdigit()]
    xb = [int(x) for x in params.get("xb", [""])[0].split(",") if x.strip().isdigit()]
    limit = min(int(params.get("limit", ["30"])[0]), 100)
    offset = int(params.get("offset", ["0"])[0])
    match = build_match(q, inc, exc)
    if not match:
        return {"total": 0, "results": [], "books": [], "query": ""}
    where = f"recipes_fts match ? and {OK}"
    args = [match]
    if ib:
        where += f" and r.book_id in ({','.join('?' * len(ib))})"
        args += ib
    if xb:
        where += f" and r.book_id not in ({','.join('?' * len(xb))})"
        args += xb
    base = f"from recipes_fts f join recipes r on r.id=f.rowid join books b on b.id=r.book_id where {where}"
    total = C.execute(f"select count(*) {base}", args).fetchone()[0]
    rows = C.execute(
        f"select r.id, r.title, r.page, r.pdf_page, r.yield, r.headnote, r.ingredients_json, b.id as bid, b.title as book, "
        f"b.author, b.format, b.pdf_rel, b.library_id, b.page_map {base} order by bm25(recipes_fts, 10.0, 3.0) limit ? offset ?",
        args + [limit, offset]).fetchall()
    books = C.execute(
        f"select b.id, b.title, count(*) n from recipes_fts f join recipes r on r.id=f.rowid "
        f"join books b on b.id=r.book_id where recipes_fts match ? and {OK} group by b.id order by n desc",
        [match]).fetchall()
    results = []
    for r in rows:
        ing = json.loads(r["ingredients_json"])
        printed, pdf = pagemap.resolve(r["format"], r["page"], pagemap.parse(r["page_map"]), r["pdf_page"])
        has_pdf = bool(r["pdf_rel"] and r["library_id"])
        results.append({
            "id": r["id"], "title": r["title"], "page": r["page"], "yield": r["yield"],
            "description": (r["headnote"] or "").strip(),
            "printed_page": printed, "pdf_page": pdf if has_pdf else None, "format": r["format"],
            "ingredients": ing[:8], "n_ingredients": len(ing),
            "book_id": r["bid"], "book": r["book"], "author": (r["author"] or "").replace("|", ","),
            "has_pdf": has_pdf,
        })
    return {"total": total, "results": results, "query": match,
            "books": [{"id": b["id"], "title": b["title"], "n": b["n"]} for b in books]}


def recipe(rid):
    r = db.reader().execute("select r.*, b.title as book from recipes r join books b on b.id=r.book_id where r.id=?",
                            (rid,)).fetchone()
    if not r:
        return None
    return {"id": r["id"], "title": r["title"], "book": r["book"], "page": r["page"], "yield": r["yield"],
            "ingredients": json.loads(r["ingredients_json"]),
            "components": json.loads(r["components_json"] or "[]")}


def book_pdf(bid):
    r = db.reader().execute("select b.pdf_rel, l.path from books b join libraries l on l.id=b.library_id where b.id=?",
                            (bid,)).fetchone()
    if not r or not r["pdf_rel"]:
        return None
    p = os.path.join(r["path"], r["pdf_rel"])
    return p if inside(p, r["path"]) and os.path.isfile(p) else None


def _pdf_pages(path):
    try:
        import pymupdf
        with pymupdf.open(path) as d:
            return len(d)
    except Exception:
        return None


def pagemap_info(bid):
    C = db.reader()
    b = C.execute("select id, title, format, pdf_rel, library_id, page_map from books b where id=?", (bid,)).fetchone()
    if not b:
        return None
    anchors = pagemap.parse(b["page_map"])
    path = book_pdf(bid)
    rows = C.execute("select title, page, pdf_page from recipes where book_id=? and (page is not null or pdf_page is not null) order by random() limit 6",
                     (bid,)).fetchall()
    samples = []
    for r in rows:
        printed, pdf = pagemap.resolve(b["format"], r["page"], anchors, r["pdf_page"])
        samples.append({"title": r["title"], "stored": r["page"], "printed_page": printed, "pdf_page": pdf})
    return {"book_id": b["id"], "title": b["title"], "format": b["format"], "has_pdf": bool(path),
            "pdf_pages": _pdf_pages(path) if path else None, "anchors": [list(a) for a in anchors],
            "stored_page_is": "pdf" if b["format"] == "pdf" else "printed", "samples": samples}


def pagemap_save(bid, raw_anchors):
    path = book_pdf(bid)
    if not path:
        raise ValueError("this book has no PDF attached, so there is nothing to map to")
    anchors = pagemap.clean(raw_anchors, _pdf_pages(path))
    with db.write_lock():
        c = db.writer()
        if not c.execute("select 1 from books where id=?", (bid,)).fetchone():
            raise ValueError("unknown book")
        c.execute("update books set page_map=? where id=?", (pagemap.dump(anchors), bid))
        c.commit()
    return pagemap_info(bid)


def browse(path):
    root = os.path.realpath(config.BOOKS_DIR)
    path = os.path.realpath(path or root)
    if not inside(path, root) or not os.path.isdir(path):
        raise ValueError(f"path must be a directory inside {config.BOOKS_DIR}")
    libs = {r["path"] for r in db.reader().execute("select path from libraries")}
    dirs = []
    with os.scandir(path) as it:
        for e in sorted(it, key=lambda e: e.name.lower()):
            if not e.is_dir(follow_symlinks=False) or e.name.startswith(".") or e.name.startswith("@"):
                continue
            n = 0
            try:
                with os.scandir(e.path) as sub:
                    n = sum(1 for x in sub if x.name.lower().endswith((".epub", ".pdf")))
            except OSError:
                pass
            dirs.append({"name": e.name, "path": e.path, "calibre": os.path.isfile(os.path.join(e.path, "metadata.db")),
                         "files": n, "added": os.path.realpath(e.path) in libs})
            if len(dirs) >= 1000:
                break
    here = {"path": path, "calibre": os.path.isfile(os.path.join(path, "metadata.db")), "added": path in libs}
    return {"root": root, "path": path, "parent": os.path.dirname(path) if path != root else None,
            "here": here, "dirs": dirs}


class H(BaseHTTPRequestHandler):
    engine = None

    def log_message(self, *a):
        pass

    # ---------- helpers ----------
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        if not (config.APP_USER and config.APP_PASS):
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(h[6:]).decode("utf-8").partition(":")
                if hmac.compare_digest(user, config.APP_USER) & hmac.compare_digest(pw, config.APP_PASS):
                    return True
            except Exception:
                pass
        body = b"Authentication required"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="RecipeSearch", charset="UTF-8"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    # ---------- routes ----------
    def do_GET(self):
        u = urlparse(self.path)
        p = parse_qs(u.query)
        try:
            if u.path == "/api/health":
                return self.send_json({"ok": True})
            if not self.authed():
                return
            if u.path == "/":
                with open(os.path.join(HERE, "static", "index.html"), "rb") as fh:
                    body = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/search":
                self.send_json(search(p))
            elif u.path == "/api/recipe":
                r = recipe(int(p.get("id", ["0"])[0]))
                self.send_json(r or {"error": "not found"}, 200 if r else 404)
            elif u.path == "/api/status":
                self.send_json(self.engine.status())
            elif u.path == "/api/pagemap":
                info = pagemap_info(int(p.get("book", ["0"])[0]))
                self.send_json(info or {"error": "not found"}, 200 if info else 404)
            elif u.path == "/api/browse":
                try:
                    self.send_json(browse(p.get("path", [""])[0]))
                except ValueError as e:
                    self.send_json({"error": str(e)}, 400)
            elif u.path == "/file":
                self.serve_file(int(p.get("book", ["0"])[0]))
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            if not self.authed():
                return
            body = self.body_json()
            if u.path == "/api/libraries":
                try:
                    self.send_json(self.engine.add_library(body.get("path", "")), 201)
                except ValueError as e:
                    self.send_json({"error": str(e)}, 400)
                except Exception as e:
                    if "UNIQUE" in str(e):
                        self.send_json({"error": "that directory is already added"}, 400)
                    else:
                        raise
            elif u.path == "/api/pagemap":
                try:
                    self.send_json(pagemap_save(int(body.get("book_id", 0)), body.get("anchors") or []))
                except ValueError as e:
                    self.send_json({"error": str(e)}, 400)
            elif u.path == "/api/pagemap/detect":
                path = book_pdf(int(body.get("book_id", 0)))
                if not path:
                    self.send_json({"error": "this book has no PDF attached"}, 400)
                else:
                    self.send_json(pagemap.detect(path))
            elif u.path == "/api/locate-pages":
                try:
                    self.engine.locate_pages(int(body.get("book_id", 0)))
                    self.send_json({"ok": True}, 202)
                except ValueError as e:
                    self.send_json({"error": str(e)}, 400)
            elif u.path == "/api/fix-titles":
                try:
                    mode = self.engine.fix_titles(int(body.get("book_id", 0)), bool(body.get("reindex")))
                    self.send_json({"ok": True, "mode": mode}, 202)
                except NeedsReindex as e:
                    self.send_json({"error": str(e), "needs_reindex": True}, 409)
                except ValueError as e:
                    self.send_json({"error": str(e)}, 400)
            elif u.path == "/api/scan":
                self.engine.request_scan(bool(body.get("retry")))
                self.send_json({"ok": True})
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_DELETE(self):
        u = urlparse(self.path)
        p = parse_qs(u.query)
        try:
            if not self.authed():
                return
            if u.path == "/api/libraries":
                try:
                    self.engine.remove_library(int(p.get("id", ["0"])[0]))
                    self.send_json({"ok": True})
                except ValueError as e:
                    self.send_json({"error": str(e)}, 409)
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def serve_file(self, bid):
        path = book_pdf(bid)
        if not path:
            return self.send_error(404, "no pdf for this book")
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a) if a else max(0, size - int(b))
            end = int(b) if (a and b) else size - 1
            end = min(end, size - 1)
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


def serve():
    legacy = db.init()
    if legacy:
        log("adopted an existing recipes.db; add its Calibre library to attach PDF links (no re-indexing needed)")
    engine = Engine()
    H.engine = engine
    engine.start()
    httpd = ThreadingHTTPServer((config.BIND, config.PORT), H)
    httpd.daemon_threads = True

    def bye(*_):
        engine.shutdown()
        import threading
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    log(f"RecipeSearch on http://{config.BIND}:{config.PORT}  data={config.DATA_DIR} books={config.BOOKS_DIR} "
        f"workers={config.WORKERS} ocr={config.OCR} llm={'on' if config.OLLAMA_URL else 'off'} "
        f"auth={'on' if config.APP_USER else 'off'}")
    httpd.serve_forever()
