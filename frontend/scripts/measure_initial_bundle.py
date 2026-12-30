"""Measure all static entry dependencies, optionally including one lazy route."""
import gzip
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[2] / "backend/creditdss/static"
manifest = json.loads((root / ".vite/manifest.json").read_text())
keys = set()
files = set()

def collect(key):
    if key in keys:
        return
    keys.add(key)
    chunk = manifest[key]
    files.add(chunk["file"])
    files.update(chunk.get("css", []))
    for dependency in chunk.get("imports", []):
        collect(dependency)

collect("index.html")
for argument in sys.argv[1:]:
    collect(argument)

def size(paths):
    data = [(root / path).read_bytes() for path in sorted(paths)]
    return {"files": len(data), "bytes": sum(map(len, data)),
            "gzip_bytes": sum(len(gzip.compress(item, compresslevel=6, mtime=0)) for item in data)}

print(json.dumps({"js": size([f for f in files if f.endswith(".js")]),
                  "css": size([f for f in files if f.endswith(".css")]),
                  "all_js": size([str(f.relative_to(root)) for f in root.glob("assets/*.js")])}, indent=2))
