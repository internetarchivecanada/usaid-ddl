"""USAID Development Data Library (data.usaid.gov), rebuilt from Wayback Machine captures: inventory and copy.

    python3 tools/ddl.py inventory   # src/ -> $DDL_DATA/ddl.db: datasets (catalogue) + q (files to copy)
    python3 tools/ddl.py run         # copy every queued capture (resumable)
    python3 tools/ddl.py status

Sources (all Wayback Machine captures, newest working capture up to CUTOFF):
  src/datajson/*.json   every distinct saved version of the site's data.json catalogue (2021-2025); together they list
                        every dataset, including ones dropped before the site closed
  src/cdx_*.txt         capture lists for data.usaid.gov and datahub.usaid.gov (CDX, /browse?... variants left out)
For each dataset we copy: its metadata record (/api/views/<id>), its page, its data table (rows.csv, or rows.json when
no CSV was saved), and every attached file (/api/views/<id>/files/<file id>) of it and of any dataset it points to.
Completeness: a file of exactly 1 MiB (1,048,576 bytes) is often a Common Crawl upload cut short; for those, and PDFs
without an end marker, other captures of the same address are tried and a complete one used.
"""
import collections, glob, gzip, hashlib, json, os, re, sqlite3, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SRC = os.path.join(ROOT, "src")
DATA = os.environ.get("DDL_DATA", "/Volumes/8tb-ext/data/usaid-ddl")
CUTOFF = "20250131235959"   # homepage worked on 2025-01-16; redirected to /login from 2025-02-01
UA = "WaybackMachineLabs-DDL-rebuild/1.0"
MiB = 1 << 20
THREADS = int(os.environ.get("DDL_THREADS", "8"))
ID = r"[a-z0-9]{4}-[a-z0-9]{4}"
lock = threading.Lock()
pause_until = 0.0


def log(*a):
    print(time.strftime("%F %T"), *a, flush=True)


def conn():
    os.makedirs(DATA, exist_ok=True)
    c = sqlite3.connect(os.path.join(DATA, "ddl.db"), timeout=120)
    c.execute("pragma journal_mode=wal")
    c.executescript("""
    create table if not exists datasets (id text primary key, host text, title text, description text, theme text,
        keywords text, issued text, modified text, license text, rights text, publisher text, landing text,
        distribution text, first_listed text, last_listed text, record text);
    create table if not exists q (urlkey text primary key, id text, role text, url text, ts text,
        status text default 'todo', tries int default 0, path text, size int, sha1 text, got_ts text, ctype text,
        note text, err text, updated real);
    create index if not exists q_id on q(id);
    create index if not exists q_status on q(status);
    create table if not exists meta (k text primary key, v text);
    """)
    return c


def surt(u):
    s = urllib.parse.urlsplit(u)
    h = (s.hostname or "").lower()
    if h.startswith("www."):
        h = h[4:]
    p = (s.path or "/").lower()
    if len(p) > 1:
        p = p.rstrip("/")
    q = "&".join(sorted(s.query.lower().split("&"))) if s.query else ""
    return ",".join(reversed(h.split("."))) + ")" + p + ("?" + q if q else "")


def store_path(urlkey, url):
    h = hashlib.sha1(urlkey.encode()).hexdigest()
    name = re.sub(r"[?#].*", "", url).rsplit("/", 1)[-1]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else "bin"
    if not re.fullmatch(r"[a-z0-9]{1,5}", ext):
        ext = "bin"
    return os.path.join("raw", h[:2], f"{h}.{ext}")


def inventory():
    c = conn()
    # 1. catalogue: union of every data.json version
    cat, first, last = {}, {}, {}
    for f in sorted(glob.glob(os.path.join(SRC, "datajson", "*.json"))):
        ts = os.path.basename(f)[:14]
        if ts > CUTOFF:
            continue
        try:
            d = json.load(open(f))
        except Exception:
            continue  # empty, or cut off at 1 MiB
        for ds in d.get("dataset", []):
            m = re.search(r"(?:data|datahub)\.usaid\.gov/api/views/(" + ID + ")", ds.get("identifier", ""))
            if not m:
                continue
            i = m.group(1)
            cat[i] = ds
            first.setdefault(i, ts)
            last[i] = ts
    newest = max(last.values())
    c.execute("delete from datasets")
    for i, ds in cat.items():
        host = "datahub.usaid.gov" if "datahub" in ds.get("identifier", "") else "data.usaid.gov"
        c.execute("insert into datasets values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (i, host, ds.get("title"), ds.get("description"), json.dumps(ds.get("theme") or []),
                   json.dumps(ds.get("keyword") or []), ds.get("issued"), ds.get("modified"), ds.get("license"),
                   ds.get("rights"), (ds.get("publisher") or {}).get("name"), ds.get("landingPage"),
                   json.dumps(ds.get("distribution") or []), first[i], last[i], json.dumps(ds)))
    c.execute("insert or replace into meta values ('newest_catalogue', ?)", (newest,))
    c.execute("insert or replace into meta values ('catalogue_versions', ?)",
              (json.dumps(sorted(os.path.basename(f)[:14] for f in glob.glob(os.path.join(SRC, "datajson", "*.json")))),))
    # 2. newest 200 capture of every address, up to the cutoff
    best = {}
    for f in glob.glob(os.path.join(SRC, "cdx_*.txt")):
        for line in open(f, encoding="utf-8", errors="replace"):
            p = line.split(" ")
            if len(p) != 7 or p[4] != "200" or p[1] > CUTOFF:
                continue
            if p[0] not in best or p[1] > best[p[0]][0]:
                best[p[0]] = (p[1], p[2], p[3])
    files_by_id = collections.defaultdict(list)
    for k, (ts, url, mime) in best.items():
        m = re.fullmatch(r"gov,usaid,(?:data|datahub)\)/api/views/(" + ID + r")/files/([^?/]+)(\?.*)?", k)
        if m:
            files_by_id[m.group(1)].append((k, ts, url))
    # 3. queue
    q = collections.Counter()

    def add(i, role, k):
        if k in best:
            ts, url, _ = best[k]
            c.execute("insert or ignore into q(urlkey,id,role,url,ts,path) values (?,?,?,?,?,?)",
                      (k, i, role, url, ts, store_path(k, url)))
            q[role] += 1
            return True
        return False

    for i, ds in cat.items():
        hosts = ["data", "datahub"]
        for h in hosts:
            add(i, "metadata", f"gov,usaid,{h})/api/views/{i}")
        # the dataset's own page: /d/<id> or /<category>/<name>/<id>, whichever was captured most recently
        pages = [k for k in (f"gov,usaid,data)/d/{i}", f"gov,usaid,datahub)/d/{i}") if k in best]
        land = ds.get("landingPage") or ""
        if land:
            pages.append(surt(land))
        pk = sorted((k for k in pages if k in best), key=lambda k: best[k][0])
        if pk:
            add(i, "page", pk[-1])
        targets = {i}
        for x in ds.get("distribution") or []:
            u = x.get("downloadURL") or x.get("accessURL") or ""
            m = re.search(r"(?:data|datahub)\.usaid\.gov/(?:d|api/views)/(" + ID + ")", u)
            if m:
                targets.add(m.group(1))
        got_table = False
        for h in hosts:
            for fmt in ("csv", "json"):
                if not got_table and (add(i, "table", f"gov,usaid,{h})/api/views/{i}/rows.{fmt}?accesstype=download")
                                      or add(i, "table", f"gov,usaid,{h})/api/views/{i}/rows.{fmt}")):
                    got_table = True
        for t in targets:
            for k, ts, url in files_by_id.get(t, []):
                add(i, "file", k)
            if t != i:
                add(i, "metadata-linked", f"gov,usaid,data)/api/views/{t}")
    c.commit()
    log(f"{len(cat)} datasets in the catalogue ({sum(1 for v in last.values() if v == newest)} in the newest version, "
        f"{newest}); queued {dict(q)}")


# ---- copying --------------------------------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def fetch(ts, url):
    global pause_until
    target = f"https://web.archive.org/web/{ts}id_/{url}"
    for hop in range(6):
        while time.time() < pause_until:
            time.sleep(1)
        req = urllib.request.Request(target, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
        try:
            r = opener.open(req, timeout=300)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 307, 308) and e.headers.get("Location"):
                loc = e.headers["Location"]
                target = loc if loc.startswith("http") else "https://web.archive.org" + loc
                continue
            if e.code == 429 or e.code >= 500:
                with lock:
                    pause_until = max(pause_until, time.time() + (60 if e.code == 429 else 15))
            raise
        body = r.read()
        cl = r.headers.get("Content-Length")
        if cl and int(cl) != len(body):
            raise IOError(f"short read {len(body)} of {cl}")
        m = re.search(r"/web/(\d{14})id_/", r.geturl() or target)
        body = gunzip(body)
        return body, (m.group(1) if m else ts), r.headers.get("Content-Type", "")
    raise IOError("too many redirects")


def gunzip(b):
    if b[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(b)
        except Exception:
            pass
    return b


def suspect(b):
    """Why this copy may be incomplete, or None."""
    if len(b) == MiB:
        return "exactly 1 MiB"
    if b[:4] == b"%PDF" and b"%%EOF" not in b[-4096:]:
        return "PDF without its end marker"
    return None


def other_captures(url, have_ts):
    u = re.sub(r"^https?://", "", url)
    qs = urllib.parse.urlencode({"url": u, "fl": "timestamp,mimetype,digest,length", "filter": "statuscode:200", "to": CUTOFF})
    req = urllib.request.Request("https://web.archive.org/cdx/search/cdx?" + qs, headers={"User-Agent": UA})
    rows = [l.split() for l in urllib.request.urlopen(req, timeout=120).read().decode().splitlines() if l.strip()]
    rows = [r for r in rows if len(r) == 4 and r[0] != have_ts]
    n = collections.Counter(r[2] for r in rows)
    best = {}
    for r in sorted(rows, key=lambda r: r[0], reverse=True):
        best.setdefault(r[2], r)
    return [r[0] for r in sorted(best.values(), key=lambda r: (-n[r[2]], -int(r[0])))]


def looks_html(b):
    h = b[:600].lstrip().lower()
    return h.startswith((b"<!doctype html", b"<html")) or b"<head" in h[:300]


def one(row):
    urlkey, role, url, ts, path = row
    c = conn()
    note = None
    try:
        body, got, ctype = fetch(ts, url)
        if role not in ("page",) and looks_html(body):
            raise IOError("got an HTML page")
        why = suspect(body)
        if why:
            note = f"capture {got}: {why}"
            for alt in other_captures(url, got)[:5]:
                try:
                    b2, g2, ct2 = fetch(alt, url)
                except Exception:
                    continue
                if not suspect(b2) and not looks_html(b2):
                    body, got, ctype = b2, g2, ct2
                    note += f"; used complete capture {g2}"
                    break
            else:
                note += "; no other complete capture, kept it"
        full = os.path.join(DATA, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full + ".part", "wb") as f:
            f.write(body)
        os.replace(full + ".part", full)
        c.execute("update q set status='done', size=?, sha1=?, got_ts=?, ctype=?, note=?, err=null, updated=? where urlkey=?",
                  (len(body), hashlib.sha1(body).hexdigest(), got, ctype[:100], note, time.time(), urlkey))
    except Exception as e:
        err = f"{type(e).__name__}: {e}"[:300]
        final = isinstance(e, urllib.error.HTTPError) and e.code in (403, 404, 410)
        c.execute("update q set tries=tries+1, err=?, updated=?, status=case when ? or tries+1>=5 then 'failed' else 'todo' end "
                  "where urlkey=?", (err, time.time(), 1 if final else 0, urlkey))
    c.commit()
    c.close()


def run():
    c = conn()
    last = 0
    while True:
        rows = c.execute("select urlkey,role,url,ts,path from q where status='todo' order by tries, "
                         "case role when 'metadata' then 0 when 'table' then 1 when 'file' then 2 else 3 end, random() limit 400").fetchall()
        if not rows:
            log("queue empty; done")
            status(c)
            rebuild_site()
            return
        with ThreadPoolExecutor(THREADS) as ex:
            list(ex.map(one, rows))
        if time.time() - last > 300:
            status(c)
            rebuild_site()
            last = time.time()


def rebuild_site():
    """Refresh site.db so the site shows what has been copied so far."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import build
        build.main()
    except Exception as e:
        log("site rebuild failed:", type(e).__name__, e)


def status(c=None):
    c = c or conn()
    for role, st, n, b in c.execute("select role, status, count(*), coalesce(sum(size),0) from q group by 1,2 order by 1,2"):
        print(f"  {role:16} {st:7} {n:7,} {b / 1e9:8.2f} GB")
    fixed = c.execute("select count(*) from q where note like '%used complete capture%'").fetchone()[0]
    kept = c.execute("select count(*) from q where note like '%kept it%'").fetchone()[0]
    log(f"swapped to a complete capture {fixed}; possibly incomplete, kept {kept}")


if __name__ == "__main__":
    {"inventory": inventory, "run": run, "status": status}[sys.argv[1]]()
