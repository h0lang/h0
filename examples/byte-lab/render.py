import base64
from html import escape
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

source = Path(__file__).resolve().parent
output = Path(sys.argv[1])
wasm = base64.b64encode((output / "kernels.wasm").read_bytes()).decode("ascii")
script = (source / "byte-lab.js").read_text(encoding="utf-8")
template = (source / "byte-lab.html").read_text(encoding="utf-8")
kernels = (source / "kernels.h0").read_text(encoding="utf-8")

for text, marker in ((script, "__WASM_BASE64__"), (template, "__H0_SOURCE__"), (template, "__INLINE_SCRIPT__")):
    if text.count(marker) != 1:
        raise ValueError(f"Expected exactly one {marker} in the template")

script = script.replace("__WASM_BASE64__", wasm)
page = template.replace("__H0_SOURCE__", escape(kernels)).replace("__INLINE_SCRIPT__", "\n" + script)
(output / "index.html").write_bytes(page.encode("utf-8"))

sources = (
    "README.md", "build.sh", "render.py", "kernels.h0", "generated-kernels.c",
    "browser-abi.c", "byte-lab.html", "byte-lab.js", "verify-kernels.mjs",
)
license_path = source / "LICENSE"
if not license_path.is_file():
    license_path = source.parents[1] / "LICENSE"
with ZipFile(output / "source.zip", "w", compression=ZIP_DEFLATED) as archive:
    for folder, names in ((source, sources), (output, ("index.html", "kernels.wasm"))):
        for name in names:
            archive.write(folder / name, f"h0-byte-lab/{name}")
    archive.write(license_path, "h0-byte-lab/LICENSE")
