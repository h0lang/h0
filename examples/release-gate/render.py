"""Produce a single offline page and content hashes for its inline code."""
import base64
import sys
import zipfile
import zlib
from pathlib import Path

root = Path(__file__).resolve().parent
output = Path(sys.argv[1])
wasm = (output / "integrity.wasm").read_bytes()
sample = (root / "sample.json").read_bytes()
code = (root / "app.js").read_text(encoding="utf-8")
style = (root / "style.css").read_text(encoding="utf-8")
code = code.replace("__WASM__", base64.b64encode(wasm).decode())
code = code.replace("__SAMPLE__", base64.b64encode(sample).decode())
code = code.replace("__EXPECTED__", f"{zlib.crc32(sample):08X}")
page = (root / "page.html").read_text(encoding="utf-8")
page = page.replace("<!--STYLE-->", style).replace("<!--SCRIPT-->", code)
page = page.replace("__MODULE_SIZE__", f"{len(wasm):,}")
(output / "index.html").write_bytes(page.encode("utf-8"))

license_path = root / "LICENSE"
if not license_path.is_file():
    license_path = root.parents[1] / "LICENSE"
sources = (
    "README.md", "integrity.h0", "generated-crc.c", "extract.py", "browser.c",
    "build.sh", "render.py", "verify.mjs", "app.js", "style.css", "page.html", "sample.json",
)
files = [root / name for name in sources]
files.extend([license_path, output / "integrity.wasm", output / "index.html"])
with zipfile.ZipFile(output / "release-gate-source.zip", "w") as bundle:
    for path in files:
        member = zipfile.ZipInfo("h0-release-gate/" + path.name)
        member.compress_type = zipfile.ZIP_DEFLATED
        bundle.writestr(member, path.read_bytes())
