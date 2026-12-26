"""A process-local Tape draft. The host chooses the entry path once at launch."""
from dataclasses import dataclass
from hashlib import sha256
import json
import secrets

from h0_glyphs import strip_comment
from h0_link import load
from h0_syntax import H0Error
from h0_tape import Tape, tape_source


MAX_SOURCE = 512 * 1024
MAX_REQUEST = 4 * 1024 * 1024


@dataclass(frozen=True)
class Section:
    ordinal: int
    name: str
    row: int
    header: str
    start: int
    end: int

    def summary(self):
        return {"ordinal": self.ordinal, "name": self.name, "line": self.row,
                "header": self.header, "editable": self.start < self.end}


class Draft:
    def __init__(self, path, source):
        encoded = source.encode("utf-8")
        if len(encoded) > MAX_SOURCE:
            raise ValueError("Tape draft exceeds 512 KiB")
        self.source = source
        self.digest = sha256(encoded).hexdigest()
        self.path = path
        self.code = source.removeprefix("\ufeff")
        self.lines = self.code.splitlines(keepends=True)
        if not tape_source(self.code):
            raise ValueError("Expected Tape source")
        tape = Tape(self.code, path, flat=True)
        self.sections = []
        for i, (header, parts) in enumerate(zip(tape.headers(), tape.sections, strict=True)):
            row, column, _ = parts[0]
            if i and self.sections[-1].row == row:
                raise ValueError("Use one section per physical line")
            raw = self.lines[row - 1]
            mapping = tape.columns.get(row)
            first = mapping[column] if mapping else column
            end = len(strip_comment(raw).rstrip())
            start = end
            if header.lines and not header.external:
                _, pos, _ = header.lines[0]
                at = mapping[pos] if mapping else pos
                if at > first and raw[at - 1] == " ":
                    start = at
            self.sections.append(Section(i, header.name, row, raw[first:start].rstrip(), start, end))
        self.links = set()

    def check(self, *, links=False):
        # Use the ordinary linker and validator, including imported modules.
        unit = load(self.path, self.code)
        local = [fn for fn in unit if not (fn.pos >> 64)]
        if [(fn.args[0], fn.pos >> 32) for fn in local] != [(s.name, s.row) for s in self.sections]:
            raise ValueError("Use explicit headers with one section per physical line")
        if links:
            from h0_opt import nodes
            names = {fn.args[0] for fn in local}
            self.links = {(fn.args[0], n.args[0]) for fn in local for n in nodes(fn)
                          if n.kind == "call" and n.args[0] in names}

    def select(self, selector):
        if type(selector) is int and 0 <= selector < len(self.sections):
            return self.sections[selector]
        if isinstance(selector, str):
            for s in self.sections:
                if s.name == selector or str(s.ordinal) == selector:
                    return s
        raise ValueError("Expected a name or ordinal from index")

    def replace(self, section, body):
        if not isinstance(body, str) or not body.strip() or body != body.strip():
            raise ValueError("Provide a nonempty body without outer whitespace")
        if body.splitlines() != [body] or strip_comment(body) != body:
            raise ValueError("Provide one physical body line without trailing comments")
        lines = self.lines.copy()
        row = lines[section.row - 1]
        lines[section.row - 1] = row[:section.start] + body + row[section.end:]
        prefix = self.source[:len(self.source) - len(self.code)]
        candidate = Draft(self.path, prefix + "".join(lines))
        if candidate.digest == self.digest:
            raise ValueError("Unchanged body")
        if (len(candidate.sections) != len(self.sections)
                or candidate.sections[section.ordinal].header != section.header
                or candidate.sections[section.ordinal].start != section.start):
            raise ValueError("Change only the selected body")
        candidate.check(links=True)
        return candidate


class Session:
    def __init__(self, path, diagnostic):
        with path.open("rb") as entry:
            data = entry.read(MAX_SOURCE + 1)
        self.original = data
        self.draft = Draft(path, data.decode("utf-8"))
        self.origin = self.draft.digest
        self.refs = {}
        self.diagnostic = diagnostic
        self.problem = self.validate(links=True)

    def validate(self, *, links=False):
        try:
            self.draft.check(links=links)
        except (H0Error, OSError, ValueError, RecursionError) as exc:
            return self.diagnostic(exc, self.draft.path)
        return None

    def request(self, packet):
        if not isinstance(packet, dict):
            raise ValueError("Expected a JSON object")
        op = packet.get("op")
        draft = self.draft
        reply = {"source_sha256": draft.digest}
        if op == "index":
            offset = packet.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ValueError("Expected a nonnegative offset")
            return dict(reply, count=len(draft.sections), diagnostic=self.problem,
                        sections=[s.summary() for s in draft.sections[offset:offset + 32]])
        if op == "focus":
            section = draft.select(packet.get("selector"))
            if section.start >= section.end:
                raise ValueError("Expected an explicit header, a space and a body")
            key = secrets.token_hex(8)
            if len(self.refs) >= 32:
                self.refs.pop(next(iter(self.refs)))
            self.refs[key] = section
            name = section.name
            neighbors = [s.summary() for s in draft.sections if s.name != name and (
                (name, s.name) in draft.links or (s.name, name) in draft.links)]
            return dict(reply, ref=key, **section.summary(), diagnostic=self.problem,
                        body=draft.lines[section.row - 1][section.start:section.end],
                        neighbors=neighbors[:24], omitted_neighbors=max(0, len(neighbors) - 24))
        if op == "propose":
            ref = packet.get("ref")
            if not isinstance(ref, str) or ref not in self.refs:
                return dict(reply, accepted=False, status="stale_ref")
            result = packet.get("reply", "receipt")
            if result not in ("receipt", "source", "patch"):
                raise ValueError("Expected receipt, source or patch")
            try:
                updated = draft.replace(self.refs[ref], packet.get("body"))
            except (H0Error, OSError, ValueError, RecursionError) as exc:
                return dict(reply, accepted=False, diagnostic=self.diagnostic(exc, draft.path))
            edits = None
            if result == "patch":
                from h0_patch import ranges
                edits = ranges(draft.source.encode("utf-8"), updated.source.encode("utf-8"))
            self.draft, self.problem = updated, None
            self.refs.clear()
            return dict(base_source_sha256=draft.digest, source_sha256=updated.digest,
                        accepted=True, check_only=True, edits=edits,
                        source=updated.source if result == "source" else None)
        if op == "snapshot":
            patch = packet.get("patch_only", False)
            if type(patch) is not bool:
                raise ValueError("Expected boolean patch_only")
            self.problem = self.validate()
            if patch:
                from h0_patch import ranges
                edits = ranges(self.original, draft.source.encode("utf-8")) if self.problem is None else None
                return dict(reply, base_source_sha256=self.origin, edits=edits, source=None,
                            check=dict(valid=self.problem is None, source_sha256=draft.digest, check_only=True,
                                       diagnostic=self.problem))
            return dict(reply, base_source_sha256=self.origin, source=draft.source,
                        valid=self.problem is None, diagnostic=self.problem)
        raise ValueError("Expected index, focus, propose or snapshot")


def serve(path, reader, writer, diagnostic):
    session = Session((path / "main.h0" if path.is_dir() else path).resolve(), diagnostic)
    while line := reader.readline(MAX_REQUEST + 1):
        try:
            if len(line) > MAX_REQUEST:
                while line and not line.endswith(b"\n"):
                    line = reader.readline(MAX_REQUEST + 1)
                raise ValueError("Request exceeds 4 MiB")
            reply = session.request(json.loads(line.decode("utf-8")))
        except (ValueError, RecursionError) as exc:
            reply = dict(status="invalid_request", diagnostic=diagnostic(exc, path))
        writer.write(json.dumps(reply, ensure_ascii=False, separators=(",", ":")) + "\n")
        writer.flush()
    return 0
