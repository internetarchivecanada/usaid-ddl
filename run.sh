#!/bin/bash
# usaid-ddl — USAID Development Data Library, rebuilt: Flask + waitress on 127.0.0.1:$PORT, launchd KeepAlive.
# Data on the 8 TB drive: ddl.db (catalogue + copy queue), raw/ (the captures), site.db (built by tools/build.py).
cd /opt/services/usaid-ddl/app || exit 1
export PATH="/opt/homebrew/bin:/usr/bin:/bin"
export DDL_DATA="/Volumes/8tb-ext/data/usaid-ddl"
exec /opt/services/usaid-ddl/venv/bin/waitress-serve --host=127.0.0.1 --port="${PORT:-8400}" --threads=8 app:app
