import base64
from html import escape
from pathlib import Path
import sys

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
