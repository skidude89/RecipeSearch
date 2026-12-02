"""Background engine: keeps the index in step with the library directories.

  scan thread      every SCAN_INTERVAL seconds (and on demand) compares each library with the database and marks
                   new / changed books 'queued', vanished books 'missing'.
  dispatch thread  feeds queued books to a pool of extraction subprocesses (EPUBs first, slow OCR'd PDFs last).

Book status: queued -> processing -> ok | error;  ok -> missing (file gone) -> ok (file back).
Rows from a pre-existing recipes.db have status NULL (treated as ok) until their Calibre library is added.
"""
import json, os, re, subprocess, sys, threading, time, traceback, uuid
from concurrent.futures import ThreadPoolExecutor

from . import __version__

from . import config, db, library, llm, vocab

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def _norm(s):
    return re.sub(r"\W+", "", (s or "").lower())


def inside(path, root):
    """True if path (resolved) is root or below it."""
    try:
        p, r = os.path.realpath(path), os.path.realpath(root)
        return os.path.commonpath([p, r]) == r
    except ValueError:
        return False


class NeedsReindex(ValueError):
    pass


class Engine:
    def __init__(self):
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.scanning = False
        self.scan_requested = True            # scan once at startup
        self.submitted = set()                # book ids handed to the pool
        self.active = {}                      # book id -> progress info
        self.procs = {}
        self.fix_results = {}                 # book id -> outcome of the last manual title fix
        self.page_results = {}                # book id -> outcome of the last "find PDF pages" run
        self.pool = ThreadPoolExecutor(config.WORKERS, thread_name_prefix="ingest")
        self.vocab_lock = threading.Lock()

    # ---------- lifecycle ----------
    def start(self):
        with db.write_lock():
            c = db.writer()
            n = c.execute("update books set status='queued' where status='processing'").rowcount   # crashed mid-ingest
            c.commit()
        if n:
            log(f"re-queued {n} books interrupted by the last shutdown")
        threading.Thread(target=self._scan_loop, name="scanner", daemon=True).start()
        threading.Thread(target=self._dispatch_loop, name="dispatcher", daemon=True).start()

    def shutdown(self):
        self.stop.set()
        self.wake.set()
        for p in list(self.procs.values()):
            try:
                p.kill()
            except Exception:
                pass
        self.pool.shutdown(wait=False, cancel_futures=True)

    def request_scan(self, retry_failed=False):
        if retry_failed:
            with db.write_lock():
                c = db.writer()
                c.execute("update books set status='queued', error=null where status='error'")
                c.commit()
        self.scan_requested = True
        self.wake.set()

    def fix_titles(self, book_id, reindex=False):
        """Re-run the LLM title repair for one book in the background.
        Returns "titles" (repair started) or "reindex" (book queued for a full re-index, which repairs titles at the end).
        Raises NeedsReindex when the book has no saved untitled lists and reindex was not confirmed, ValueError otherwise."""
        if not llm.enabled():
            raise ValueError("title repair is off: set OLLAMA_URL")
        c = db.reader()
        row = c.execute("select title, status, library_id, rel_path, checks_v from books where id=?", (book_id,)).fetchone()
        if not row:
            raise ValueError("no such book")
        has_data = c.execute("select 1 from orphans where book_id=? union all select 1 from title_checks where book_id=? limit 1",
                             (book_id, book_id)).fetchone()
        if row["checks_v"] and not has_data:
            raise ValueError("nothing to fix: no untitled ingredient lists or suspicious titles were found in this book")
        if not row["checks_v"]:
            if not row["library_id"] or not row["rel_path"]:
                raise ValueError("this book's library isn't attached, so it can't be re-indexed (add its directory first)")
            if not reindex:
                raise NeedsReindex("this book was indexed before suspicious titles were tracked, so there is nothing saved to check")
            with self.lock:
                if book_id in self.submitted or book_id in self.active:
                    raise ValueError("this book is already being processed")
            with db.write_lock():
                w = db.writer()
                w.execute("update books set status='queued', error=null where id=?", (book_id,))
                w.commit()
            log(f"re-index queued for [{book_id}] {row['title'][:60]} (title fix)")
            self.wake.set()
            return "reindex"
        with self.lock:
            if book_id in self.submitted or book_id in self.active:
                raise ValueError("this book is already being processed")
            self.submitted.add(book_id)
            self.active[book_id] = {"stage": "titles", "i": 0, "n": 0, "t0": time.time(), "title": row["title"]}

        def job():
            try:
                out = llm.repair_book(book_id, log, redo=True)
                self.fix_results[book_id] = ({"error": "Ollama is unreachable"} if out is None
                                             else {"added": out.added, "fixed": out.fixed, "checked": out.checked})
                if out is not None:
                    log(f"title fix [{book_id}] {row['title'][:60]}: {out.fixed} titles corrected "
                        f"(of {out.checked} checked), {out.added} recipes added")
            except Exception as e:
                log(f"title fix [{book_id}] failed: {e}")
                self.fix_results[book_id] = {"error": f"{type(e).__name__}: {e}"}
            finally:
                with self.lock:
                    self.submitted.discard(book_id)
                    self.active.pop(book_id, None)
        threading.Thread(target=job, name="titlefix", daemon=True).start()
        return "titles"

    def locate_pages(self, book_id):
        """Find each recipe's PDF page by searching the PDF's text (no LLM). Runs in the background."""
        c = db.reader()
        row = c.execute("select b.title, b.format, b.pdf_rel, l.path from books b left join libraries l on l.id=b.library_id "
                        "where b.id=?", (book_id,)).fetchone()
        if not row:
            raise ValueError("no such book")
        if row["format"] == "pdf":
            raise ValueError("this book was indexed from its PDF, so its pages already are PDF pages")
        if not row["pdf_rel"] or not row["path"]:
            raise ValueError("this book has no PDF attached to search")
        full = os.path.join(row["path"], row["pdf_rel"])
        if not inside(full, row["path"]) or not os.path.isfile(full):
            raise ValueError("the PDF file is missing")
        with self.lock:
            if book_id in self.submitted or book_id in self.active:
                raise ValueError("this book is already being processed")
            self.submitted.add(book_id)
            info = self.active[book_id] = {"stage": "pages", "i": 0, "n": 0, "t0": time.time(), "title": row["title"]}

        def prog(stage, i=0, n=0):
            info.update(stage=stage, i=i, n=n)

        def job():
            try:
                from . import pagemap
                recs = [dict(r) for r in db.reader().execute("select id, title, ingredients_json from recipes where book_id=?", (book_id,))]
                for r in recs:
                    r["ingredients"] = json.loads(r["ingredients_json"])
                found = pagemap.locate(full, recs, prog)
                with db.write_lock():
                    w = db.writer()
                    w.execute("update recipes set pdf_page=null where book_id=?", (book_id,))
                    w.executemany("update recipes set pdf_page=? where id=?", [(pg, recs[i]["id"]) for i, pg in found.items()])
                    w.commit()
                self.page_results[book_id] = {"found": len(found), "total": len(recs)}
                log(f"page lookup [{book_id}] {row['title'][:60]}: {len(found)}/{len(recs)} recipes located")
            except Exception as e:
                log(f"page lookup [{book_id}] failed: {e}")
                self.page_results[book_id] = {"error": f"{type(e).__name__}: {e}"}
            finally:
                with self.lock:
                    self.submitted.discard(book_id)
                    self.active.pop(book_id, None)
        threading.Thread(target=job, name="pagefind", daemon=True).start()

    # ---------- libraries ----------
    def add_library(self, path):
        path = os.path.realpath(path)
        if not os.path.isdir(path):
            raise ValueError("not a directory")
        if not inside(path, config.BOOKS_DIR):
            raise ValueError(f"directory must be inside {config.BOOKS_DIR}")
        with db.write_lock():
            c = db.writer()
            for row in c.execute("select path from libraries"):
                if inside(path, row["path"]) or inside(row["path"], path):
                    raise ValueError(f"overlaps an existing library ({row['path']})")
            kind = library.detect_kind(path)
            cur = c.execute("insert into libraries(path,kind,added_at) values(?,?,?)", (path, kind, time.time()))
            c.commit()
            lid = cur.lastrowid
        log(f"added {kind} library {path}")
        self.request_scan()
        return {"id": lid, "path": path, "kind": kind}

    def remove_library(self, lid):
        with db.write_lock():
            c = db.writer()
            for (bid,) in c.execute("select id from books where library_id=?", (lid,)).fetchall():
                with self.lock:
                    if bid in self.submitted:
                        raise ValueError("books from this library are being processed; try again shortly")
                db.delete_book(c, bid)
            c.execute("delete from libraries where id=?", (lid,))
            c.commit()

    # ---------- scanning ----------
    def _scan_loop(self):
        next_scan = 0
        while not self.stop.is_set():
            due = config.SCAN_INTERVAL > 0 and time.time() >= next_scan
            if self.scan_requested or due:
                self.scan_requested = False
                self.scan_all()
                next_scan = time.time() + config.SCAN_INTERVAL if config.SCAN_INTERVAL > 0 else 0
            self.wake.wait(5)
            self.wake.clear()

    def scan_all(self):
        self.scanning = True
        try:
            for lib in db.reader().execute("select * from libraries where enabled=1").fetchall():
                if self.stop.is_set():
                    return
                try:
                    self.scan_library(lib)
                except Exception as e:
                    log(f"scan of {lib['path']} failed: {e}")
                    self._set_lib_error(lib["id"], f"{type(e).__name__}: {e}")
        finally:
            self.scanning = False

    def _set_lib_error(self, lid, msg):
        with db.write_lock():
            c = db.writer()
            c.execute("update libraries set last_scan=?, last_error=? where id=?", (time.time(), msg, lid))
            c.commit()

    def scan_library(self, lib):
        path, kind, lid = lib["path"], lib["kind"], lib["id"]
        if not os.path.isdir(path):
            return self._set_lib_error(lid, "directory not found (is the volume mounted?)")
        kind = library.detect_kind(path)           # a folder can become a Calibre library and vice versa
        refs = library.scan(path, kind)
        stats = {"new": 0, "changed": 0, "adopted": 0, "missing": 0}
        with db.write_lock():
            c = db.writer()
            existing = {r["key"]: r for r in c.execute("select * from books where library_id=?", (lid,))}
            legacy = {}
            if kind == "calibre":
                legacy = {r["key"]: r for r in c.execute("select * from books where library_id is null")}
            seen = set()
            for ref in refs:
                seen.add(ref.key)
                if not library.settled(ref, config.SETTLE_SECONDS):
                    continue
                row = existing.get(ref.key)
                if row is None:
                    old = legacy.get(ref.key)
                    if old and (_norm(old["title"]) == _norm(ref.title)
                                or (old["source"] or "").lower().endswith(ref.rel.lower())):
                        # a book already indexed by the standalone version: keep its recipes, just attach it
                        c.execute("update books set library_id=?, rel_path=?, pdf_rel=?, sig=?, status='ok' where id=?",
                                  (lid, ref.rel, ref.pdf_rel, ref.sig, old["id"]))
                        stats["adopted"] += 1
                    else:
                        c.execute("insert into books(title,author,format,source,n_recipes,library_id,key,rel_path,pdf_rel,status)"
                                  " values(?,?,?,?,0,?,?,?,?,'queued')",
                                  (ref.title, ref.author, ref.fmt, ref.rel, lid, ref.key, ref.rel, ref.pdf_rel))
                        stats["new"] += 1
                    continue
                if (row["rel_path"], row["pdf_rel"]) != (ref.rel, ref.pdf_rel):
                    c.execute("update books set rel_path=?, pdf_rel=? where id=?", (ref.rel, ref.pdf_rel, row["id"]))
                if row["status"] == "missing":
                    c.execute("update books set status=? where id=?", ("ok" if row["sig"] == ref.sig else "queued", row["id"]))
                elif row["status"] in ("ok", "error", None) and row["sig"] and row["sig"] != ref.sig:
                    c.execute("update books set status='queued', format=? where id=?", (ref.fmt, row["id"]))
                    stats["changed"] += 1
                elif not row["sig"] and row["status"] in ("ok", None):
                    c.execute("update books set sig=? where id=?", (ref.sig, row["id"]))
            gone = [r for k, r in existing.items() if k not in seen and r["status"] != "missing"]
            if gone and not refs:
                # an empty listing almost always means an unmounted share, not a deleted library
                c.execute("update libraries set last_scan=?, last_error=? where id=?",
                          (time.time(), "library listing came back empty; not removing anything", lid))
                c.commit()
                return
            for r in gone:
                c.execute("update books set status='missing' where id=?", (r["id"],))
                stats["missing"] += 1
            c.execute("update libraries set kind=?, last_scan=?, last_error=null where id=?", (kind, time.time(), lid))
            c.commit()
        if any(stats.values()):
            log(f"scan {path}: " + ", ".join(f"{v} {k}" for k, v in stats.items() if v))

    # ---------- ingest ----------
    def _dispatch_loop(self):
        while not self.stop.is_set():
            try:
                with self.lock:
                    free = config.WORKERS - len(self.submitted)
                if free > 0:
                    rows = db.reader().execute(
                        "select id from books where status='queued' order by (format='pdf'), id limit ?",
                        (free,)).fetchall()
                    for r in rows:
                        with self.lock:
                            if r["id"] in self.submitted or len(self.submitted) >= config.WORKERS:
                                continue
                            self.submitted.add(r["id"])
                        self.pool.submit(self._ingest, r["id"])
            except Exception:
                log("dispatcher error:\n" + traceback.format_exc())
            self.stop.wait(2)

    def _ensure_vocab(self):
        with self.vocab_lock:
            vp = config.vocab_path()
            if os.path.exists(vp):
                return
            paths = []
            for r in db.reader().execute(
                    "select l.path, b.rel_path from books b join libraries l on l.id=b.library_id "
                    "where b.format='epub' and b.status in ('ok') and b.rel_path is not null"):
                paths.append(os.path.join(r["path"], r["rel_path"]))
            if paths:
                try:
                    vocab.build(paths, vp, config.WORKERS, log)
                except Exception:
                    log("vocabulary build failed:\n" + traceback.format_exc())

    def _ingest(self, book_id):
        info = {"stage": "starting", "i": 0, "n": 0, "t0": time.time(), "title": ""}
        sig = None
        try:
            row = db.reader().execute(
                "select b.*, l.path as lib_path, l.kind as lib_kind from books b join libraries l on l.id=b.library_id "
                "where b.id=?", (book_id,)).fetchone()
            if not row or row["status"] != "queued":
                return
            info["title"] = row["title"]
            with self.lock:
                self.active[book_id] = info
            with db.write_lock():
                c = db.writer()
                c.execute("update books set status='processing' where id=?", (book_id,))
                c.commit()
            self._ensure_vocab()
            full = os.path.join(row["lib_path"], row["rel_path"])
            st = os.stat(full)
            sig = f"{st.st_size}:{int(st.st_mtime)}"
            job_id = uuid.uuid4().hex[:12]
            jf, out = (os.path.join(config.tmp_dir(), f"{job_id}.{x}") for x in ("job.json", "out.json"))
            with open(jf, "w", encoding="utf-8") as fh:
                json.dump({"path": full, "fmt": row["format"], "out": out, "vocab_path": config.vocab_path(),
                           "ocr": config.OCR, "ocr_lang": config.OCR_LANG,
                           "pdf_path": (os.path.join(row["lib_path"], row["pdf_rel"]) if row["format"] == "epub" and row["pdf_rel"] else None), "read_meta": row["lib_kind"] == "folder",
                           "ocr_cache": os.path.join(config.ocr_dir(), f"{row['id']}-{st.st_size}-{int(st.st_mtime)}.json")}, fh)
            env = dict(os.environ, PYTHONPATH=APP_DIR, PYTHONIOENCODING="utf-8")
            p = subprocess.Popen([sys.executable, "-m", "recipesearch.worker", jf], cwd=APP_DIR, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            self.procs[book_id] = p
            err_lines = []
            threading.Thread(target=lambda: err_lines.extend(p.stderr.read().splitlines()[-15:]), daemon=True).start()
            for line in p.stdout:
                parts = line.split()
                if len(parts) == 4 and parts[0] == "PROGRESS":
                    info.update(stage=parts[1], i=int(parts[2]), n=int(parts[3]))
            code = p.wait()
            self.procs.pop(book_id, None)
            if self.stop.is_set():
                return
            if code != 0 or not os.path.exists(out):
                raise RuntimeError("extractor failed: " + (" | ".join(err_lines[-3:]) or f"exit code {code}"))
            with open(out, encoding="utf-8") as fh:
                res = json.load(fh)
            for f in (jf, out):
                try:
                    os.remove(f)
                except OSError:
                    pass
            self._apply(row, sig, res)
            out = None
            if llm.enabled() and (res["n_orphans"] or any(r.get("ctx") for r in res["recipes"])):
                info["stage"] = "titles"
                out = llm.repair_book(book_id, log)
            log(f"indexed [{book_id}] {row['title'][:60]}: {len(res['recipes'])} recipes"
                + (f" +{out.added} llm, {out.fixed} titles fixed" if out and (out.added or out.fixed) else "") + f" ({res['text_source']}, {res['secs']:.0f}s)")
        except Exception as e:
            if not self.stop.is_set():
                log(f"book {book_id} failed: {e}")
                with db.write_lock():
                    c = db.writer()
                    c.execute("update books set status='error', error=?, sig=coalesce(?,sig) where id=?",
                              (str(e)[:500], sig, book_id))
                    c.commit()
        finally:
            with self.lock:
                self.submitted.discard(book_id)
                self.active.pop(book_id, None)

    def _apply(self, row, sig, res):
        recs = res["recipes"]
        n = len(recs)
        avg = sum(len(r["ingredients"]) for r in recs) / max(1, n)
        orph = res["n_orphans"]
        if row["format"] == "pdf" and res["nblocks"] < 200:
            flag = "scan-or-empty"
        elif orph >= 10 and orph > 0.3 * (n + orph):
            flag = f"titles-missing({orph})"
        elif n < 10:
            flag = "few-recipes"
        elif avg < 3.5 or avg > 25:
            flag = "odd-ingredient-count"
        else:
            flag = ""
        with db.write_lock():
            c = db.writer()
            db.delete_book_recipes(c, row["id"])
            for o in res["orphans"]:
                c.execute("insert into orphans(book_id,page,before_json,ingredients_json,after_json) values(?,?,?,?,?)",
                          (row["id"], o["page"], json.dumps(o["before"], ensure_ascii=False),
                           json.dumps(o["ingredients"], ensure_ascii=False), json.dumps(o["after"], ensure_ascii=False)))
            for r in recs:
                rid = db.insert_recipe(c, row["id"], r)
                x = r.get("ctx")
                if x:
                    c.execute("insert into title_checks(recipe_id,book_id,title0,why,raw,context_json) values(?,?,?,?,?,?)",
                              (rid, row["id"], r["title"], x["why"], x["raw"], json.dumps(x, ensure_ascii=False)))
            c.execute("update books set title=coalesce(nullif(?,''),title), author=coalesce(nullif(?,''),author),"
                      " n_recipes=?, avg_ing=?, flag=?, secs=?, status='ok', error=null, text_source=?, ingested_at=?, sig=?,"
                      " checks_v=1 where id=?",
                      (res.get("title"), res.get("author"), n, round(avg, 1), flag, round(res["secs"], 1),
                       res["text_source"], time.time(), sig, row["id"]))
            c.commit()

    # ---------- status ----------
    def status(self):
        c = db.reader()
        libs = []
        counts = {}
        for r in c.execute("select library_id, coalesce(status,'ok') s, count(*) n, sum(n_recipes) rec from books group by 1,2"):
            d = counts.setdefault(r["library_id"], {"recipes": 0})
            d[r["s"]] = r["n"]
            d["recipes"] += r["rec"] or 0
        for lib in c.execute("select * from libraries order by id"):
            d = counts.get(lib["id"], {})
            libs.append({"id": lib["id"], "path": lib["path"], "kind": lib["kind"], "last_scan": lib["last_scan"],
                         "last_error": lib["last_error"], "books": sum(v for k, v in d.items() if k != "recipes"),
                         "ok": d.get("ok", 0), "queued": d.get("queued", 0), "processing": d.get("processing", 0),
                         "error": d.get("error", 0), "missing": d.get("missing", 0), "recipes": d.get("recipes", 0)})
        errors = [{"id": r["id"], "title": r["title"], "error": r["error"]}
                  for r in c.execute("select id,title,error from books where status='error' order by id desc limit 20")]
        with self.lock:
            active = [{"id": k, "title": v["title"], "stage": v["stage"], "i": v["i"], "n": v["n"],
                       "secs": int(time.time() - v["t0"])} for k, v in self.active.items()]
        tot = c.execute("select count(*) b, coalesce(sum(n_recipes),0) r from books where coalesce(status,'ok')='ok'").fetchone()
        unattached = c.execute("select count(*) from books where library_id is null").fetchone()[0]
        return {"libraries": libs, "active": active, "errors": errors, "scanning": self.scanning,
                "books": tot["b"], "recipes": tot["r"], "unattached_books": unattached,
                "fix_results": {str(k): v for k, v in self.fix_results.items()},
                "page_results": {str(k): v for k, v in self.page_results.items()},
                "workers": config.WORKERS, "ocr": config.OCR, "llm": llm.enabled(),
                "scan_interval": config.SCAN_INTERVAL, "books_dir": config.BOOKS_DIR,
                "version": __version__}
