"""USAID Development Data Library (data.usaid.gov), rebuilt from Wayback Machine captures.
Flask + SQLite (site.db, built by tools/build.py). Served under a path prefix (X-Forwarded-Prefix)."""
import csv, io, json, os, re, sqlite3, threading, urllib.parse
from markupsafe import Markup, escape
from flask import Flask, render_template, request, abort, send_file, url_for, jsonify
import rebuilt_strip  # the shared "USAID, Rebuilt" bar; owned by the usaid-rebuilt repo, do not edit the copy here

DATA = os.environ.get("DDL_DATA", "/Volumes/8tb-ext/data/usaid-ddl")
SITEDB = os.path.join(DATA, "site.db")
WB = "https://web.archive.org/web/"
PER = 50
csv.field_size_limit(10 ** 8)
app = Flask(__name__)
app.jinja_env.globals.update(rebuilt_css=Markup(rebuilt_strip.css_tag()), rebuilt_strip=Markup(rebuilt_strip.html("usaid-ddl")))


class Prefix:
    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, env, start):
        p = env.get("HTTP_X_FORWARDED_PREFIX", "")
        if p:
            env["SCRIPT_NAME"] = p.rstrip("/")
        return self.wsgi(env, start)


app.wsgi_app = Prefix(app.wsgi_app)
_local = threading.local()


def db():
    # site.db is replaced whole by build.py; reopen when it changes
    mt = os.path.getmtime(SITEDB)
    c = getattr(_local, "c", None)
    if c is None or getattr(_local, "mt", None) != mt:
        c = _local.c = sqlite3.connect(f"file:{SITEDB}?mode=ro", uri=True, check_same_thread=False, timeout=10)
        c.row_factory = sqlite3.Row
        _local.mt = mt
        _local.meta = None
    return c


def meta():
    db()
    if getattr(_local, "meta", None) is None:
        _local.meta = {r["k"]: json.loads(r["v"]) for r in db().execute("select * from meta")}
    return _local.meta


MO = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
      "December"]


@app.template_filter("d")
def fmt_ts(ts):
    if not ts or len(ts) < 8:
        return ""
    return f"{MO[int(ts[4:6])]} {int(ts[6:8])}, {ts[:4]}"


@app.template_filter("iso")
def fmt_iso(s):
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)", s or "")
    return f"{MO[int(m.group(2))]} {int(m.group(3))}, {m.group(1)}" if m else (s or "")


@app.template_filter("n")
def fmt_n(x):
    return f"{x:,}" if isinstance(x, int) else x


@app.template_filter("size")
def fmt_size(b):
    if not b:
        return ""
    for u, f in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if b >= f:
            return f"{b / f:.1f} {u}"
    return f"{b} bytes"


@app.template_filter("js")
def from_json(s):
    try:
        return json.loads(s or "null") or []
    except ValueError:
        return []


@app.template_filter("para")
def para(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"[\uf000-\uf0ff]", "•", s)  # bullets typed in a symbol font show as boxes elsewhere
    parts = [p.strip() for p in re.split(r"\n\s*\n|\r\n\r\n", s) if p.strip()]
    return Markup("".join(f"<p>{escape(p)}</p>" for p in parts))


def themes():
    return meta().get("themes", [])


app.jinja_env.globals.update(meta=meta, themes=themes, WB=WB)


def fts_query(q):
    terms = []
    for w in re.findall(r"[\w'-]+", q, re.U)[:12]:
        w = w.replace('"', "")
        terms.append(f'"{w}"*' if len(w) >= 3 else f'"{w}"')
    return " ".join(terms)


STATUS = ("Data saved", "Partly saved", "Description only")


@app.route("/")
def home():
    recent = db().execute("select id, title, modified, status from ds where status!='Description only' "
                          "order by modified desc limit 8").fetchall()
    return render_template("home.html", recent=recent)


@app.route("/datasets")
def datasets():
    q = (request.args.get("q") or "").strip()
    theme = request.args.get("theme", "")
    have = request.args.get("have", "")
    have = have if have in STATUS else ""
    sort = request.args.get("sort", "")
    page = max(1, min(100, request.args.get("page", 1, type=int) or 1))
    where, args = ["1=1"], []
    if theme:
        where.append("exists (select 1 from json_each(ds.theme) where value=?)")
        args.append(theme)
    if have:
        where.append("ds.status=?")
        args.append(have)
    if sort == "gone":
        where.append("ds.in_final=0")
    w = " and ".join(where)
    try:
        if q:
            base = f"from fts join ds on ds.rowid=fts.rowid where fts match ? and {w}"
            a = [fts_query(q)] + args
            total = db().execute(f"select count(*) {base}", a).fetchone()[0]
            rows = db().execute(f"select ds.* {base} order by bm25(fts, 10.0, 2.0, 4.0, 2.0, 1.0) limit ? offset ?",
                                a + [PER, (page - 1) * PER]).fetchall()
        else:
            total = db().execute(f"select count(*) from ds where {w}", args).fetchone()[0]
            order = "title" if sort == "title" else "modified desc"
            rows = db().execute(f"select * from ds where {w} order by {order} limit ? offset ?",
                                args + [PER, (page - 1) * PER]).fetchall()
    except sqlite3.OperationalError:
        rows, total = [], 0
    return render_template("datasets.html", q=q, theme=theme, have=have, sort=sort, rows=rows, total=total, page=page,
                           per=PER)


def preview(path, n=25):
    try:
        with open(os.path.join(DATA, path), encoding="utf-8-sig", errors="replace", newline="") as f:
            r = csv.reader(f)
            head = next(r, [])
            body = [row for _, row in zip(range(n), r)]
        return head, body
    except (OSError, csv.Error):
        return [], []


@app.route("/dataset/<id>")
def dataset(id):
    if not re.fullmatch(r"[a-z0-9]{4}-[a-z0-9]{4}", id):
        abort(404)
    d = db().execute("select * from ds where id=?", (id,)).fetchone()
    if not d:
        abort(404)
    files = db().execute("select * from files where id=? order by saved desc, owner=? desc, filename", (id, id)).fetchall()
    links = []
    for l in json.loads(d["links"] or "[]"):
        if re.fullmatch(r"[a-z0-9]{4}-[a-z0-9]{4}", l):
            t = db().execute("select id, title from ds where id=?", (l,)).fetchone()
            links.append(("ds", l, t["title"] if t else None))
        else:
            links.append(("url", l, None))
    head, body = preview(d["table_path"]) if d["table_path"] and d["table_fmt"] == "csv" else ([], [])
    return render_template("dataset.html", d=d, files=files, links=links, head=head, body=body)


def _send(path, name, mimetype=None):
    p = os.path.join(DATA, path)
    if not os.path.exists(p):
        abort(404)
    return send_file(p, as_attachment=True, download_name=name, mimetype=mimetype, max_age=86400 * 7)


@app.route("/dataset/<id>/data.<fmt>")
def table(id, fmt):
    d = db().execute("select table_path, table_fmt, title from ds where id=?", (id,)).fetchone()
    if not d or not d["table_path"] or d["table_fmt"] != fmt:
        abort(404)
    return _send(d["table_path"], f"{id}.{fmt}", "text/csv" if fmt == "csv" else "application/json")


@app.route("/dataset/<id>/file/<owner>/<asset>")
def file(id, owner, asset):
    f = db().execute("select * from files where id=? and owner=? and asset=? and saved=1", (id, owner, asset)).fetchone()
    if not f:
        abort(404)
    return _send(f["path"], f["filename"] or f"{asset}.bin")


@app.route("/about")
def about():
    return render_template("about.html")


# ------------------------------------------------------------------ search across all USAID rebuilds
def found(q, total, results, more, capped=False):
    """What the search across all rebuilds (/usaid-rebuilt/search/) asks each one for: how many matches (capped: the
    count stopped there, the real number is higher) and the first few."""
    r = jsonify(q=q, total=total, capped=capped, more=more, results=results)
    r.headers["Cache-Control"] = "public, max-age=600"
    r.headers["X-Robots-Tag"] = "noindex"
    return r


@app.route("/search.json")
def search_json():
    q = (request.args.get("q") or "").strip()[:200]
    fq = fts_query(q)
    rows, total = [], 0
    if fq:
        try:
            total = db().execute("select count(*) from fts where fts match ?", (fq,)).fetchone()[0]
            rows = db().execute("select ds.* from fts join ds on ds.rowid=fts.rowid where fts match ? "
                                "order by bm25(fts, 10.0, 2.0, 4.0, 2.0, 1.0) limit 5", (fq,)).fetchall()
        except sqlite3.OperationalError:
            rows, total = [], 0
    res = [dict(title=r["title"], url=url_for("dataset", id=r["id"]), note="Dataset · " + (r["status"] or "")) for r in rows]
    return found(q, total, res, url_for("datasets", q=q))


@app.errorhandler(404)
def nf(e):
    return render_template("404.html"), 404
