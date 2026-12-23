"""Which project roots a client can select, checked against real server processes."""
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

import code_index_mcp
from code_index_mcp import path_containment
from code_index_mcp.server import _parse_args, _resolve_allowed_roots, main
from code_index_mcp.server import mcp as server_app

pytestmark = pytest.mark.filterwarnings("ignore:Use `streamable_http_client`:DeprecationWarning")

HEADER = "Mcp-Project-Path"
REFUSED = (
    "Project path is not allowed by this server. "
    "The server operator can allow more directories with --allowed-root."
)
WARNING = "WARNING: "
HTTP_TRANSPORTS = ["sse", "streamable-http"]
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}

# Every directory holds an id.txt naming it, so a read shows which root is in use.
DIRECTORIES = ["proj", "proj/sub", "proj_other", "sub", "extra", "extra_two", "elsewhere"]

# Server arguments per configuration; {name} is a path inside the test tree.
CONFIGURATIONS = {
    "configured": ["--project-path", "{proj}"],
    "from_env": [],
    "extra_roots": [
        "--project-path", "{proj}", "--allowed-root", "{extra}", "--allowed-root", "{extra_two}",
    ],
    "allowed_root_only": ["--allowed-root", "{extra}"],
    "nothing": [],
    "linked_root": ["--project-path", "{root_link}"],
    "dotted_project": ["--project-path", "{proj}/escape/../sub"],
}

OUTSIDE_PROJ = {
    "outside": "{tree}/elsewhere",
    "slash": "/",
    "prefix_named_sibling": "{tree}/proj_other",
    "link_out": "{tree}/proj/escape",
    "parent": "{tree}",
    "missing": "{tree}/no_such_dir",
    "dotted_through_existing": "{tree}/elsewhere/../proj",
    "dotted_through_missing": "{tree}/no_such_dir/../proj",
    "dotted_through_link": "{tree}/proj/escape/../proj",
}


@pytest.fixture(name="tree", scope="module")
def _tree(tmp_path_factory):
    tree = tmp_path_factory.mktemp("roots").resolve()
    for name in DIRECTORIES:
        (tree / name).mkdir()
        (tree / name / "id.txt").write_text(name)
    try:
        os.symlink(tree / "proj", tree / "root_link", target_is_directory=True)
        os.symlink(tree / "elsewhere", tree / "proj" / "escape", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    return tree


def _environment(workdir, **extra):
    env = {k: v for k, v in os.environ.items() if k not in ("PROJECT_PATH", "PYTHONPATH")}
    source = str(Path(code_index_mcp.__file__).parents[1])
    return {**env, "PYTHONPATH": source, "TMPDIR": str(workdir), "TEMP": str(workdir), **extra}


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until_listening(process, port, log):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and process.poll() is None:
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    pytest.fail(f"server did not start: {log.read_text()}")


@pytest.fixture(name="serve", scope="module")
def _serve(tree, tmp_path_factory):
    """Start each (transport, configuration) once and keep it for the module."""
    servers = {}
    paths = {name: str(tree / name) for name in ("proj", "extra", "extra_two", "root_link")}

    def serve(transport, configuration):
        if (transport, configuration) not in servers:
            workdir = tmp_path_factory.mktemp("server")
            port = _free_port()
            arguments = [part.format(**paths) for part in CONFIGURATIONS[configuration]]
            extra_env = {"PROJECT_PATH": paths["proj"]} if configuration == "from_env" else {}
            log = workdir / "stderr.log"
            with log.open("w") as stderr:
                process = subprocess.Popen(  # pylint: disable=consider-using-with
                    [sys.executable, "-m", "code_index_mcp.server", "--transport", transport,
                     "--port", str(port), "--indexer-path", str(workdir / "index"), *arguments],
                    env=_environment(workdir, **extra_env),
                    cwd=workdir, stdout=stderr, stderr=stderr,
                )
            server = SimpleNamespace(
                transport=transport, url=f"http://127.0.0.1:{port}", log=log, process=process
            )
            servers[transport, configuration] = server
            _wait_until_listening(process, port, log)
        return servers[transport, configuration]

    yield serve
    for server in servers.values():
        server.process.kill()
        server.process.wait()


@asynccontextmanager
async def _session(server, headers=None):
    if server.transport == "sse":
        client = sse_client(server.url + "/sse", headers=headers)
    else:
        client = streamablehttp_client(server.url + "/mcp", headers=headers)
    with anyio.fail_after(60):
        async with client as streams, ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            yield session


async def _current_root(session):
    return (await session.read_resource("files://id.txt")).contents[0].text


async def _select(session, path):
    result = await session.call_tool("set_project_path", {"path": str(path)})
    return result.isError, result.content[0].text


def _root_of_new_session(server, headers=None):
    async def run():
        async with _session(server, headers) as session:
            return await _current_root(session)

    return anyio.run(run)


def _root_after_select(server, path):
    async def run():
        async with _session(server) as session:
            is_error, text = await _select(session, path)
            assert not is_error, text
            return await _current_root(session)

    return anyio.run(run)


def _refusal(server, path):
    async def run():
        async with _session(server) as session:
            is_error, text = await _select(session, path)
            assert is_error, text
            return text

    return anyio.run(run)


def _open_session(server, headers):
    """Send only the request that opens a session; return its status and error body."""
    if server.transport == "sse":
        with httpx.stream("GET", server.url + "/sse", headers=headers, timeout=30) as response:
            return response.status_code, "" if response.is_success else response.read().decode()
    response = _post(server, "/mcp", headers)
    return response.status_code, "" if response.is_success else response.text


def _post(server, path, headers):
    accept = {"accept": "application/json, text/event-stream"}
    return httpx.post(server.url + path, headers={**accept, **headers}, json=INITIALIZE, timeout=30)


def _later_request(server, headers):
    if server.transport == "sse":
        response = _post(server, "/messages/?session_id=" + "0" * 32, headers)
    else:
        response = _post(server, "/mcp", {"mcp-session-id": "0" * 32, **headers})
    return response.status_code, response.text


# --- a configured project ------------------------------------------------------


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
@pytest.mark.parametrize("path, root", [("proj", "proj"), ("proj/sub", "proj/sub"), ("root_link", "proj")])
def test_paths_inside_configured_project_can_be_selected(serve, tree, transport, path, root):
    server = serve(transport, "configured")
    assert _root_of_new_session(server, {HEADER: str(tree / path)}) == root
    assert _root_after_select(server, tree / path) == root


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
@pytest.mark.parametrize("template", OUTSIDE_PROJ.values(), ids=OUTSIDE_PROJ.keys())
def test_header_outside_configured_project_is_refused(serve, tree, transport, template):
    server = serve(transport, "configured")
    headers = {HEADER: template.format(tree=tree)}
    assert _open_session(server, headers) == (403, REFUSED)
    assert _later_request(server, headers) == (403, REFUSED)


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
@pytest.mark.parametrize("template", OUTSIDE_PROJ.values(), ids=OUTSIDE_PROJ.keys())
def test_tool_path_outside_configured_project_is_refused(serve, tree, transport, template):
    server = serve(transport, "configured")

    async def run():
        async with _session(server) as session:
            is_error, text = await _select(session, template.format(tree=tree))
            return is_error, text, await _current_root(session)

    is_error, text, root = anyio.run(run)
    assert is_error
    assert text == f"Error executing tool set_project_path: Error: {REFUSED}"
    assert root == "proj"


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
def test_project_path_from_environment_restricts_roots(serve, tree, transport):
    server = serve(transport, "from_env")
    assert _root_after_select(server, tree / "proj" / "sub") == "proj/sub"
    assert _open_session(server, {HEADER: str(tree / "elsewhere")}) == (403, REFUSED)
    assert REFUSED in _refusal(server, tree / "elsewhere")


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
def test_allowed_roots_do_not_follow_the_selected_project(serve, tree, transport):
    server = serve(transport, "extra_roots")

    async def run():
        async with _session(server) as session:
            for path, expected_error in [
                ("proj/sub", False), ("proj", False), ("extra", False),
                ("elsewhere", True), ("proj", False),
            ]:
                is_error, text = await _select(session, tree / path)
                assert is_error is expected_error, (path, text)

    anyio.run(run)
    assert _root_of_new_session(server) == "proj"


# --- --allowed-root ------------------------------------------------------------


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
@pytest.mark.parametrize("path", ["proj", "extra", "extra_two"])
def test_every_allowed_root_can_be_selected(serve, tree, transport, path):
    server = serve(transport, "extra_roots")
    assert _root_of_new_session(server, {HEADER: str(tree / path)}) == path
    assert _root_after_select(server, tree / path) == path


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
def test_allowed_root_without_project_restricts_to_that_root(serve, tree, transport):
    server = serve(transport, "allowed_root_only")
    assert _root_of_new_session(server, {HEADER: str(tree / "extra")}) == "extra"
    assert _root_after_select(server, tree / "extra") == "extra"
    for path in ("proj", "extra_two"):
        assert _open_session(server, {HEADER: str(tree / path)})[0] == 403
        assert REFUSED in _refusal(server, tree / path)


@pytest.mark.parametrize(
    "value, message", [("missing", "Path does not exist"), ("file", "not a directory"), ("", "empty")]
)
@pytest.mark.parametrize("transport", ["stdio", *HTTP_TRANSPORTS])
def test_invalid_allowed_root_stops_startup(tmp_path, capsys, transport, value, message):
    (tmp_path / "file").write_text("")
    path = str(tmp_path / value) if value else ""
    with pytest.raises(SystemExit) as stopped:
        main(["--transport", transport, "--allowed-root", path])
    assert stopped.value.code not in (0, None)
    error = capsys.readouterr().err
    assert "--allowed-root" in error
    assert message in error


# --- no configured project -------------------------------------------------------


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
@pytest.mark.parametrize("path", ["proj", "elsewhere"])
def test_any_root_can_be_selected_when_nothing_is_configured(serve, tree, transport, path):
    server = serve(transport, "nothing")
    assert _root_of_new_session(server, {HEADER: str(tree / path)}) == path
    assert _root_after_select(server, tree / path) == path


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
@pytest.mark.parametrize("configuration", CONFIGURATIONS)
def test_startup_warns_once_only_when_nothing_is_configured(serve, transport, configuration):
    server = serve(transport, configuration)
    for _ in range(2):
        assert _open_session(server, {})[0] == 200
    warnings = [line for line in server.log.read_text().splitlines() if line.startswith(WARNING)]
    assert len(warnings) == (1 if configuration == "nothing" else 0)
    assert all("--allowed-root" in line for line in warnings)


# --- a configured project that is a link --------------------------------------------


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
def test_symlinked_project_allows_its_real_directory_only(serve, tree, transport):
    server = serve(transport, "linked_root")
    assert _root_of_new_session(server) == "proj"
    for path, root in (("root_link", "proj"), ("proj", "proj"), ("root_link/sub", "proj/sub")):
        assert _root_of_new_session(server, {HEADER: str(tree / path)}) == root
        assert _root_after_select(server, tree / path) == root
    for path in ("proj_other", "root_link/escape", ""):
        assert _open_session(server, {HEADER: str(tree / path)})[0] == 403
        assert REFUSED in _refusal(server, tree / path)


def test_allowed_roots_are_fixed_at_startup(tree, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tree / "extra", target_is_directory=True)
    roots = _resolve_allowed_roots(_parse_args(["--transport", "sse", "--allowed-root", str(link)]))
    link.unlink()
    link.symlink_to(tree / "elsewhere", target_is_directory=True)
    assert path_containment.is_allowed_root(str(tree / "extra"), roots)
    assert not path_containment.is_allowed_root(str(tree / "elsewhere"), roots)


def test_dotted_project_path_allows_the_directory_in_use(serve, tree):
    # The server collapses "escape/.." and uses proj/sub; following the link would give "sub".
    server = serve("streamable-http", "dotted_project")
    assert _root_of_new_session(server) == "proj/sub"
    assert _root_of_new_session(server, {HEADER: str(tree / "proj" / "sub")}) == "proj/sub"


def test_root_spelled_in_other_case_is_allowed(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    other_case = tmp_path / "PROJ"
    if not other_case.exists():
        pytest.skip("file system is case-sensitive")
    assert path_containment.is_allowed_root(str(other_case), (str(root),))


# --- Host and Origin -------------------------------------------------------------


@pytest.mark.parametrize("transport", HTTP_TRANSPORTS)
@pytest.mark.parametrize(
    "headers, status",
    [
        ({}, 200),
        ({"host": "localhost:8000"}, 200),
        ({"host": "localhost"}, 200),  # clients omit the port when it is 80
        ({"host": "localhost:8000", "origin": "http://localhost:8000"}, 200),
        ({"host": "localhost", "origin": "http://localhost"}, 200),
        ({"host": "[::1]:8000", "origin": "http://[::1]:8000"}, 200),
        ({"host": "site.example:8000"}, 421),
        ({"host": "localhost.site.example"}, 421),
        ({"host": "192.0.2.10:8000"}, 421),
        ({"origin": "http://site.example"}, 403),
        ({"origin": "http://localhost.site.example:8000"}, 403),
        ({"origin": "null"}, 403),
    ],
)
def test_only_local_host_and_origin_are_accepted(serve, transport, headers, status):
    assert _open_session(serve(transport, "configured"), headers)[0] == status


def test_host_check_does_not_rely_on_the_sdk_default():
    # Without explicit settings the SDK switches the check off for any other bind address.
    security = server_app.settings.transport_security
    assert security.enable_dns_rebinding_protection
    assert "localhost" in security.allowed_hosts


# --- stdio -----------------------------------------------------------------------


@pytest.mark.parametrize("arguments", [[], ["--allowed-root", "{extra}"]])
def test_stdio_can_select_any_root(tree, tmp_path, arguments):
    command = ["-m", "code_index_mcp.server", "--project-path", str(tree / "proj"),
               "--indexer-path", str(tmp_path / "index")]
    command += [part.format(extra=tree / "extra") for part in arguments]
    log = tmp_path / "stderr.log"

    async def run():
        with log.open("w") as stderr:
            params = StdioServerParameters(
                command=sys.executable, args=command, env=_environment(tmp_path)
            )
            async with stdio_client(params, errlog=stderr) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    assert await _current_root(session) == "proj"
                    for path in ("elsewhere", "elsewhere/../proj_other"):
                        is_error, text = await _select(session, tree / path)
                        assert not is_error, text
                    is_error, text = await _select(session, tree / "no_such_dir")
                    assert is_error
                    assert "Path does not exist" in text
                    return await _current_root(session)

    assert anyio.run(run) == "proj_other"
    lines = [line for line in log.read_text().splitlines() if line.startswith(WARNING)]
    assert len(lines) == len(arguments[:1])
