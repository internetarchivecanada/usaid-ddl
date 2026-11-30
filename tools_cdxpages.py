"""Fetch the paged CDX list for data.usaid.gov, skipping the catalogue's endless /browse?… variants."""
import os, sys, time, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
OUT = os.path.expanduser("~/tmp/usaid-ddl/src/cdxpages")
N = 423
def one(i):
    p = f"{OUT}/{i:04d}.txt"
    if os.path.exists(p) and os.path.getsize(p) > 0:
        return i, "have"
    q = urllib.parse.urlencode({"url": "data.usaid.gov", "matchType": "host", "page": i,
        "fl": "urlkey,timestamp,original,mimetype,statuscode,digest,length", "filter": "!urlkey:.*\\)/browse.*"})
    for t in range(6):
        try:
            b = urllib.request.urlopen(urllib.request.Request("https://web.archive.org/cdx/search/cdx?" + q,
                headers={"User-Agent": "WaybackMachineLabs-DDL-rebuild/1.0"}), timeout=600).read()
            open(p + ".part", "wb").write(b); os.replace(p + ".part", p)
            return i, len(b)
        except Exception as e:
            time.sleep(10 * 2 ** t)
    return i, "failed"
with ThreadPoolExecutor(4) as ex:
    for i, r in ex.map(one, range(N)):
        if i % 25 == 0: print(i, r, flush=True)
print("done", sum(1 for f in os.listdir(OUT) if f.endswith(".txt")))
