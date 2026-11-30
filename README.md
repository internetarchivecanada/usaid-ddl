# Development Data Library, Rebuilt

USAID's Development Data Library (data.usaid.gov) was its public open-data catalogue. The last working homepage capture
is from 2025-01-16; from 2025-02-01 the homepage redirects to /login. This rebuild restores the catalogue and every data
table and attached file the Wayback Machine saved.

Live: https://wayback-labs.sf.archive.org/usaid-ddl/ (studio service `usaid-ddl`, port 8400).

## Sources
- `src/datajson/` — every distinct saved version of `data.usaid.gov/data.json` (2021–2025). Two are cut off at exactly
  1 MiB and are skipped; the union of the rest lists 2,040 datasets.
- `src/cdx_*.txt` — CDX capture lists for data.usaid.gov (fetched in 423 pages, `/browse?…` variants filtered out) and
  datahub.usaid.gov.

## Steps
1. `tools/ddl.py inventory` → `$DDL_DATA/ddl.db`: `datasets` (catalogue union) and `q` (captures to copy: metadata
   record `/api/views/<id>`, data table `rows.csv?accessType=DOWNLOAD` or `rows.json`, attached files
   `/api/views/<id>/files/<asset>`, and the records of datasets a catalogue entry points to). Cutoff 2025-01-31.
2. `tools/ddl.py run` — copies raw captures (`id_`), decompresses gzip, rejects HTML error pages, and for any file of
   exactly 1 MiB or PDF without `%%EOF` tries other captures of the same address. Rebuilds `site.db` every 5 minutes.
3. `tools/build.py` → `site.db`: one row per dataset with what was saved (Data saved / Partly saved / Description only),
   its files, columns, and an FTS index.
4. `app/app.py` — Flask: home, `/datasets` (search, theme, saved-or-not, dropped-before-closing), `/dataset/<id>` (table
   download + preview, files, columns, provenance), `/about`.

Data: `/Volumes/8tb-ext/data/usaid-ddl`. Jobs: launchd `com.wbmstudio.usaid-ddl-copy` behind `extdrive-gate`.
