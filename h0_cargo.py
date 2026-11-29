"""Resolve Cargo's locked local package graph without building dependencies."""
import json
import os
from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess

from h0_syntax import H0Error, NAME


@dataclass(frozen=True)
class Crate:
    source: Path
    dependencies: dict


def command(cargo=None, environment=None):
    work = Path(__file__).resolve().parent / ".work"
    tmp = work / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ if environment is None else environment)
    env.update(TEMP=str(tmp), TMP=str(tmp), TMPDIR=str(tmp))
    env.update(CARGO_HOME=str(work / "cargo"), CARGO_TARGET_DIR=str(work / "cargo-metadata"))
    local = work / "cargo" / "bin" / ("cargo.exe" if os.name == "nt" else "cargo")
    if cargo:
        exe = shutil.which(cargo) or (str(Path(cargo).resolve()) if Path(cargo).is_file() else None)
    elif local.exists():
        exe = str(local)
    else:
        exe = shutil.which("cargo")
    if not exe:
        raise H0Error("Cargo was not found; point --cargo at it or pass a Rust source file")
    if local.exists() and Path(exe).resolve() == local.resolve():
        env["RUSTUP_HOME"] = str(work / "rustup")
    return exe, env


def resolve(manifest, *, package=None, cargo=None, environment=None, inputs=None):
    exe, env = command(cargo, environment)
    proc = subprocess.run([exe, "metadata", "--format-version", "1", "--offline", "--locked",
                           "--manifest-path", str(manifest)], cwd=manifest.parent, env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode:
        raise H0Error(f"{manifest}: cargo metadata failed\n{proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    graph = data.get("resolve")
    if graph is None:
        raise H0Error(f"{manifest}: Cargo did not resolve a package graph")
    packages = {p["id"]: p for p in data["packages"]}
    nodes = {p["id"]: p for p in graph["nodes"]}
    members = data["workspace_members"]
    if package is not None:
        candidates = [i for i in members if packages[i]["name"] == package]
    elif graph["root"]:
        candidates = [graph["root"]]
    else:
        candidates = data["workspace_default_members"]
    if len(candidates) != 1:
        names = ", ".join(sorted(packages[i]["name"] for i in members))
        raise H0Error(f"{manifest}: select a single workspace package with --package ({names})")
    selected = candidates[0]
    crates = {}
    pending = [selected]
    if inputs is not None:
        inputs.add(manifest.resolve())
        inputs.add((Path(data["workspace_root"]) / "Cargo.lock").resolve())

    while pending:
        package_id = pending.pop()
        if package_id in crates:
            continue
        pkg = packages[package_id]
        name = pkg["name"]
        if pkg.get("source") is not None:
            raise H0Error(f"{manifest}: package {name!r} is not a local path dependency")
        pkg_manifest = Path(pkg["manifest_path"]).resolve()
        if inputs is not None:
            inputs.add(pkg_manifest)
        targets = pkg["targets"]
        if any(set(t["kind"]) & {"custom-build", "proc-macro"} for t in targets):
            raise H0Error(f"{pkg_manifest}: build scripts and procedural macros cannot be imported")
        library_kinds = {"lib", "rlib", "dylib", "cdylib", "staticlib"}
        choices = [t for t in targets if set(t["kind"]) & library_kinds]
        if not choices and package_id == selected:
            choices = [t for t in targets if "bin" in t["kind"]]
        if len(choices) != 1:
            raise H0Error(f"{pkg_manifest}: expected one importable library or a single selected binary")
        source = Path(choices[0]["src_path"]).resolve()
        if not source.is_relative_to(pkg_manifest.parent):
            raise H0Error(f"{pkg_manifest}: target source must be inside its package")
        deps = {}
        for dependency in sorted(nodes[package_id]["deps"], key=lambda dep: (dep["name"], dep["pkg"])):
            ordinary = [kind for kind in dependency["dep_kinds"] if kind["kind"] is None]
            if not ordinary:
                continue
            if any(kind["target"] is not None for kind in ordinary):
                raise H0Error(f"{pkg_manifest}: target-conditional dependencies require an explicit Rust port")
            alias, dep_id = dependency["name"], dependency["pkg"]
            if not NAME.fullmatch(alias) or alias in deps:
                raise H0Error(f"{pkg_manifest}: unsupported or ambiguous dependency name {alias!r}")
            deps[alias] = dep_id
            pending.append(dep_id)
        crates[package_id] = Crate(source, deps)
    return selected, crates
