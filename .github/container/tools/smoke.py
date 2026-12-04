import hashlib
import io
import json
import socket
import subprocess
import sys
import tarfile
import time
import tempfile
from pathlib import Path


def docker(*args, data=None):
    return subprocess.run(["docker", *args], input=data, capture_output=True,
                          check=True, timeout=20).stdout


def request(i, method, params=None):
    message = {"jsonrpc": "2.0", "id": i, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message).encode() + b"\n"


def redis_smoke(image):
    server = docker("run", "-d", "--network", "host", image, "h0-redis").decode().strip()
    try:
        deadline = time.monotonic() + 10
        port = b""
        while not port and time.monotonic() < deadline:
            port = docker("logs", server).strip()
            if not port:
                time.sleep(0.25)
        with socket.create_connection(("127.0.0.1", int(port)), timeout=5) as connection:
            with connection.makefile("rb") as reply:
                connection.sendall(b"*1\r\n$4\r\nPING\r\n")
                assert reply.readline() == b"+PONG\r\n"
                connection.sendall(b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$2\r\nH0\r\n")
                assert reply.readline() == b"+OK\r\n"
                connection.sendall(b"*2\r\n$3\r\nGET\r\n$1\r\nk\r\n")
                assert [reply.readline(), reply.readline()] == [b"$2\r\n", b"H0\r\n"]
    finally:
        docker("rm", "-f", server)


def json_bindings_smoke(image):
    checks = 0

    def check(args, expected=None, *, invalid=False, mount=None):
        nonlocal checks
        command = ["docker", "run", "--rm", "-i", "--network", "none"]
        if mount is not None:
            command += ["--mount", f"type=bind,source={mount},target=/values.json,readonly"]
        result = subprocess.run(command + [image, "h0-jq", *args], input=b"",
                                capture_output=True, timeout=20)
        if invalid:
            assert result.returncode == 2 and not result.stdout and result.stderr, (
                args, result.returncode, result.stdout, result.stderr)
        else:
            assert result.returncode == 0 and not result.stderr, (
                args, result.returncode, result.stderr)
            assert json.dumps(json.loads(result.stdout), sort_keys=True) == json.dumps(expected, sort_keys=True), (args, result.stdout, expected)
        checks += 1

    for value in [None, False, True, 0, -3.5, "한😀글", [1, None], {"nested": [False, "x"]}]:
        encoded = json.dumps(value, ensure_ascii=False)
        check(["-nc", "--argjson", "x", " \t" + encoded + "\r\n", "$x"], value)
    for encoded in ["", " \t\r\n", "1 2", "true false", "null []", '"first" "second"',
                    "{} garbage", "[1] trailing", '{"unfinished":', "1x", "truefalse"]:
        check(["-nc", "--argjson", "x", encoded, "$x"], invalid=True)
    with tempfile.TemporaryDirectory(prefix="h0-json-bindings-") as directory:
        path = Path(directory) / "values.json"
        for content, expected in [("", []), (" \t\r\n", []),
                                  ('1\nfalse\nnull\n{"text":"한😀글"}\n',
                                   [1, False, None, {"text": "한😀글"}])]:
            path.write_text(content, encoding="utf-8")
            path.chmod(0o644)
            check(["-nc", "--slurpfile", "x", "/values.json", "$x"], expected, mount=path)
        for content in ['{"unfinished":', '1\n{"unfinished":', 'null\n[1,]', 'true\ngarbage']:
            path.write_text(content, encoding="utf-8")
            check(["-nc", "--slurpfile", "x", "/values.json", "$x"], invalid=True, mount=path)
    assert checks == 26
    print("Passed 26 JSON option binding regressions in the image.", flush=True)


def image_payloads_smoke(image):
    container = docker("create", "--network", "none", image).decode().strip()
    try:
        def read(path):
            raw = docker("cp", container + ":" + path, "-")
            with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
                members = archive.getmembers()
                assert len(members) == 1 and members[0].isfile()
                return archive.extractfile(members[0]).read()

        manifest = json.loads(read("/usr/share/doc/h0-tools/manifest.json"))
        assert {tool["name"] for tool in manifest["tools"]} == {
            "h0-grep", "h0-jq", "h0-md", "h0-mcp", "h0-redis"}
        for tool in manifest["tools"]:
            raw = read("/usr/bin/" + tool["name"])
            assert len(raw) == tool["size_bytes"]
            assert hashlib.sha256(raw).hexdigest() == tool["sha256"]
            if tool["name"] == "h0-grep":
                assert tool["version"] == "v0.2.1"
                assert tool["sha256"] == "77da8a18c3c4986461d779c7944bd051d5f69d21f30aad97fce6a173ffe4f7ff"
    finally:
        docker("rm", container)
    print("Passed all five image payload hashes and the pinned grep 0.2.1 identity.", flush=True)


def main(image):
    def run(args, data=None):
        return docker("run", "--rm", "-i", "--network", "none", image, *args, data=data)

    image_payloads_smoke(image)
    assert run(["h0-grep", "--version"]) == b"h0-grep 0.2.1\n"
    assert run(["h0-grep", "-Fn", "ERROR"], b"ok\nERROR failed\n") == b"2:ERROR failed\n"
    assert run(["h0-grep", "-Eon", "[0-9]+"], b"id=12 next=7\n") == b"1:12\n1:7\n"
    assert run(["h0-grep", "-Ew", "[^a]{0,2}"], b" a\n") == b" a\n"
    assert run(["h0-grep", "-Eow", "[^a]{0,2}"], b" a\n") == b""
    assert run(["h0-grep", "-Ewc", "[^a]{0,2}"], b" a\n") == b"1\n"
    print("Passed six grep version and search regressions in the image.", flush=True)
    assert run(["h0-jq", "-c", "[.items[].ms] | add"], b'{"items":[{"ms":8},{"ms":17}]}\n') == b"25\n"
    assert run(["h0-jq", "--version"]) == b"h0-jq 0.2.4\n"
    for expression, expected in [
        ('{"z":1,"a":2,"m":3}|keys', b'["a","m","z"]\n'),
        ('{"2":0,"10":0,"1":0}|keys', b'["1","10","2"]\n'),
        ('{"z":0,"A":1,"a":2}|keys', b'["A","a","z"]\n'),
        ('{}|keys', b'[]\n'),
        ('[10,20,30]|keys', b'[0,1,2]\n'),
        ('[]|keys', b'[]\n'),
    ]:
        assert run(["h0-jq", "-nc", expression]) == expected
    assert run(["h0-jq", "-c", "keys"], b'{"z":1,"a":2}\n') == b'["a","z"]\n'
    print("Passed seven object/array keys checks in the image.", flush=True)

    assert run(["h0-jq", "length"], '"한😀글"'.encode("utf-8")) == b"3\n"
    for raw_lines in (b"alpha\nbeta\n", b"alpha\r\nbeta", b"a" * 131073):
        assert json.loads(run(["h0-jq", "-Rsc", "."], raw_lines)) == raw_lines.decode()
    assert run(["h0-md"], b"# H0\n\n**test**\n") == b"<h1>H0</h1>\n<p><strong>test</strong></p>\n"
    init = request(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                   "clientInfo": {"name": "container-smoke", "version": "1"}})
    initialized = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
    call = request(2, "tools/call", {"name": "h0_sha256", "arguments": {"input": "H0"}})
    responses = [json.loads(line) for line in run(["h0-mcp"], init + initialized + call).splitlines()]
    assert [item["id"] for item in responses] == [1, 2]
    assert responses[1]["result"]["content"][0]["text"] == hashlib.sha256(b"H0").hexdigest()
    json_bindings_smoke(image)
    redis_smoke(image)
    print("Passed functional checks for h0-grep, h0-jq, h0-md, h0-mcp and h0-redis.")


if __name__ == "__main__":
    main(sys.argv[1])
