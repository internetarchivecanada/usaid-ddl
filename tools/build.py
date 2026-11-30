"""Build site.db for the Development Data Library rebuild from ddl.db (catalogue + copies). Quick; re-run any time.

    python3 tools/build.py

Tables
  ds       one row per dataset: catalogue fields, plus what the saved metadata record adds (category, attribution,
           column list, row-count of the saved table) and what was saved (table, files)
  files    every saved or known file of a dataset: attachments, the dataset's own file (blob), linked datasets' files
  fts      search over title, description, keywords, attribution and column names
  meta     counts
"""
import collections, csv, html, io, json, os, re, sqlite3, sys, urllib.parse

DATA = os.environ.get("DDL_DATA", "/Volumes/8tb-ext/data/usaid-ddl")
ID = r"[a-z0-9]{4}-[a-z0-9]{4}"
csv.field_size_limit(10 ** 8)


def load_json(path):
    try:
        return json.load(open(os.path.join(DATA, path), encoding="utf-8", errors="replace"))
    except Exception:
        return None


def main():
    src = sqlite3.connect(os.path.join(DATA, "ddl.db"), timeout=120)
    src.row_factory = sqlite3.Row
    out_path = os.path.join(DATA, "site.db.new")
    if os.path.exists(out_path):
        os.remove(out_path)
    o = sqlite3.connect(out_path)
    o.executescript("""
    create table ds (id text primary key, title text, description text, theme text, keywords text, issued text,
        modified text, license text, rights text, attribution text, category text, kind text, first_listed text,
        last_listed text, in_final int, columns text, table_path text, table_url text, table_ts text, table_size int,
        table_fmt text, table_rows int, n_files int, n_files_saved int, links text, meta_ts text, meta_url text,
        status text, note text);
    create table files (id text, owner text, asset text, filename text, name text, path text, url text, ts text,
        size int, saved int, note text);
    create index f_id on files(id);
    create table meta (k text primary key, v text);
    """)
    q = collections.defaultdict(list)
    for r in src.execute("select * from q"):
        q[r["id"]].append(r)
    # every saved file capture, by the dataset id in its address (a file can belong to several catalogue entries)
    file_caps = collections.defaultdict(dict)
    meta_by_id = {}
    for r in src.execute("select * from q where status='done'"):
        m = re.search(r"/api/views/(" + ID + r")/files/([0-9a-fA-F-]{20,}|[^?/]+)", r["url"])
        if m and r["role"] == "file":
            aid = m.group(2).lower()
            cur = file_caps[m.group(1)].get(aid)
            if not cur or (r["size"] or 0) > (cur["size"] or 0):
                file_caps[m.group(1)][aid] = r
        if r["role"] in ("metadata", "metadata-linked"):
            mm = re.search(r"/api/views/(" + ID + ")$", r["url"].split("?")[0])
            if mm:
                meta_by_id[mm.group(1)] = r
    newest = src.execute("select v from meta where k='newest_catalogue'").fetchone()[0]
    themes = collections.Counter()
    st = collections.Counter()
    for d in src.execute("select * from datasets"):
        i = d["id"]
        rec = load_json(meta_by_id[i]["path"]) if i in meta_by_id else None
        rec = rec if isinstance(rec, dict) else {}
        dist = json.loads(d["distribution"] or "[]")
        links = []
        for x in dist:
            u = html.unescape(x.get("downloadURL") or x.get("accessURL") or "")
            m = re.search(r"(?:data|datahub)\.usaid\.gov/(?:d|api/views)/(" + ID + ")", u)
            if m and m.group(1) != i:
                links.append(m.group(1))
            elif u and "usaid.gov" not in u:
                links.append(u)
        links = list(dict.fromkeys(links))
        # files: attachments named in the metadata records of this dataset and the datasets it points to
        flist = []
        for owner in [i] + [l for l in links if re.fullmatch(ID, l)]:
            orec = rec if owner == i else (load_json(meta_by_id[owner]["path"]) if owner in meta_by_id else None) or {}
            if not isinstance(orec, dict):
                orec = {}
            named = {}
            for a in (orec.get("metadata") or {}).get("attachments") or []:
                aid = (a.get("assetId") or a.get("blobId") or "").lower()
                if aid:
                    named[aid] = (a.get("filename") or "", a.get("name") or a.get("filename") or "")
            if orec.get("blobId"):
                named.setdefault(orec["blobId"].lower(), (orec.get("blobFilename") or "", orec.get("blobFilename") or "data file"))
            for aid, r in file_caps.get(owner, {}).items():
                named.setdefault(aid, (urllib.parse.parse_qs(urllib.parse.urlsplit(html.unescape(r["url"])).query).get("filename", [""])[0], ""))
            for aid, (fn, name) in named.items():
                r = file_caps.get(owner, {}).get(aid)
                flist.append((i, owner, aid, fn, name or fn, r["path"] if r else None, html.unescape(r["url"]) if r else
                              f"https://data.usaid.gov/api/views/{owner}/files/{aid}?download=true&filename={urllib.parse.quote(fn)}",
                              r["got_ts"] if r else None, r["size"] if r else None, 1 if r else 0, r["note"] if r else None))
        seen = set()
        for f in flist:
            if (f[1], f[2]) in seen:
                continue
            seen.add((f[1], f[2]))
            o.execute("insert into files values (?,?,?,?,?,?,?,?,?,?,?)", f)
        n_files = len(seen)
        n_saved = len({(f[1], f[2]) for f in flist if f[9]})
        # data table
        t = next((r for r in q.get(i, []) if r["role"] == "table" and r["status"] == "done"), None)
        rows = None
        if t:
            fmt = "csv" if "/rows.csv" in t["url"] else "json"
            if fmt == "csv":
                try:
                    with open(os.path.join(DATA, t["path"]), "rb") as fh:
                        rows = max(0, sum(1 for _ in fh) - 1)
                except OSError:
                    rows = None
        cols = [{"name": c.get("name"), "field": c.get("fieldName"), "type": c.get("dataTypeName"),
                 "description": c.get("description")} for c in rec.get("columns") or [] if c.get("fieldName", "").startswith(":") is False]
        kind = {"tabular": "Data table", "blobby": "File", "href": "Catalogue entry with links"}.get(rec.get("viewType"), "")
        has_data = bool(t) or n_saved > 0
        missing = (n_files - n_saved) + (1 if rec.get("viewType") == "tabular" and not t else 0)
        status = ("Partly saved" if missing else "Data saved") if has_data else "Description only"
        st[status] += 1
        th = list(dict.fromkeys(x.strip() for x in json.loads(d["theme"] or "[]") if x and x.strip()))
        for x in th:
            themes[x] += 1
        o.execute("insert into ds values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (i, d["title"], d["description"], json.dumps(th), d["keywords"], d["issued"], d["modified"],
                   (rec.get("license") or {}).get("name") or d["license"], d["rights"], rec.get("attribution"),
                   rec.get("category"), kind, d["first_listed"], d["last_listed"], 1 if d["last_listed"] == newest else 0,
                   json.dumps(cols), t["path"] if t else None, html.unescape(t["url"]) if t else None,
                   t["got_ts"] if t else None, t["size"] if t else None, ("csv" if t and "/rows.csv" in t["url"] else "json") if t else None,
                   rows, n_files, n_saved, json.dumps(links), meta_by_id[i]["got_ts"] if i in meta_by_id else None,
                   html.unescape(meta_by_id[i]["url"]) if i in meta_by_id else None, status, t["note"] if t else None))
    o.execute("create virtual table fts using fts5(title, description, keywords, attribution, columns, content='ds', "
              "content_rowid='rowid', tokenize='unicode61 remove_diacritics 2')")
    o.execute("insert into fts(rowid, title, description, keywords, attribution, columns) "
              "select rowid, coalesce(title,''), coalesce(description,''), coalesce(keywords,''), coalesce(attribution,''), "
              "coalesce(columns,'') from ds")
    copy = dict(src.execute("select status, count(*) from q group by 1").fetchall())
    meta = {"datasets": o.execute("select count(*) from ds").fetchone()[0],
            "in_final": o.execute("select count(*) from ds where in_final=1").fetchone()[0],
            "status": dict(st), "themes": themes.most_common(), "newest_catalogue": newest,
            "tables": o.execute("select count(*) from ds where table_path is not null").fetchone()[0],
            "files_saved": o.execute("select count(*) from files where saved=1").fetchone()[0],
            "files_known": o.execute("select count(*) from files").fetchone()[0],
            "bytes": (o.execute("select coalesce(sum(size),0) from files where saved=1").fetchone()[0] +
                      o.execute("select coalesce(sum(table_size),0) from ds").fetchone()[0]),
            "copy_todo": copy.get("todo", 0)}
    for k, v in meta.items():
        o.execute("insert into meta values (?,?)", (k, json.dumps(v)))
    o.commit()
    o.close()
    os.replace(out_path, os.path.join(DATA, "site.db"))
    print(json.dumps(meta, indent=1)[:1500])


if __name__ == "__main__":
    main()
