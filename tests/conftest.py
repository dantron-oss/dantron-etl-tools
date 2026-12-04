"""Fixtures shared by more than one test file.

- ``seeded_sqlite``: a SQLite file built once per session, copied for each test.
- ``postgres_dsn`` and ``postgres_scratch``: the test Postgres server, or a skip when there is none.
- ``gcs_store``, ``azure_store`` and ``cloud_store`` (each in turn): an empty bucket in the Google Cloud
  Storage emulator or a container in Azurite, or a skip when there is none (``compose.yaml`` starts both).
- ``environment_restored``: puts ``os.environ`` back the way it was after a test.
- ``fixture_flow_sandbox``: a folder to run ``pipelines/fixture.yaml`` in, so its sinks never
  write into the checkout.
- ``chain_project``: a project folder to build pipelines and chains in, for the chain tests.
- ``api_server``: a web server on this computer answering fixed JSON, for the get_api, post_api and put_api tests. No test
  reaches the internet.

Markers (registered in ``pyproject.toml``):

- ``postgres`` is added here to every test that reaches the Postgres server. Run
  ``pytest -m "not postgres"`` to leave them out.
- ``slow`` marks a test that takes seconds on its own. Run ``pytest -m "not slow"`` to leave them out.
"""

import json
import os
import shutil
import socket
import struct
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from dantron_etl.paths import project_root

PROJECT_ROOT = project_root(__file__)

#: Where a Postgres server for the tests is. Unset, every Postgres test skips.
POSTGRES_VARIABLE = "DANTRON_TEST_POSTGRES"
#: Where a Google Cloud Storage emulator (fake-gcs-server) answers, such as http://localhost:4443. Unset, those tests skip.
GCS_VARIABLE = "DANTRON_TEST_GCS"
#: The connection string of an Azurite blob service. Unset, the Azure tests skip.
AZURITE_VARIABLE = "DANTRON_TEST_AZURITE"


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def seeded_sqlite(tmp_path_factory: pytest.TempPathFactory) -> Callable[[Path, Callable[[Path], None]], Path]:
    """``seeded_sqlite(path, seed)`` puts a fresh copy of a seeded database at ``path``.

    ``seed(file)`` builds the tables in an empty file. It runs once per session for each seed
    function. Every later call copies that file. A commit costs about a second on some disks, and a
    copy costs almost nothing. Each test still gets its own file, so no test sees another's writes.
    """
    templates: dict[Callable[[Path], None], Path] = {}
    folder = tmp_path_factory.mktemp("sqlite_templates")

    def copy_of(destination: Path, seed: Callable[[Path], None]) -> Path:
        template = templates.get(seed)
        if template is None:
            template = folder / f"template_{len(templates)}.db"
            seed(template)
            templates[seed] = template
        destination.unlink(missing_ok=True)
        shutil.copyfile(template, destination)
        return destination

    return copy_of


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------


@cache
def _postgres_reachable() -> bool:
    """Whether the server named by ``POSTGRES_VARIABLE`` accepts a connection. Asked once."""
    dsn = os.environ.get(POSTGRES_VARIABLE)
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=3):
            return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def postgres_dsn() -> str:
    """The test server's DSN. The test skips when there is no server to reach."""
    if not _postgres_reachable():
        pytest.skip(f"no Postgres to test against: set {POSTGRES_VARIABLE}")
    return os.environ[POSTGRES_VARIABLE]


@pytest.fixture(scope="session")
def postgres_scratch(postgres_dsn: str) -> Iterator[Callable[[str], Any]]:
    """``postgres_scratch(schema)`` gives an autocommit connection that owns ``schema``.

    The schema is dropped and made fresh the first time it is asked for, and dropped again at the
    end of the session. The server may hold real data elsewhere, so a test only ever names its own
    scratch schema.
    """
    import psycopg

    opened: dict[str, Any] = {}

    def connection_for(schema: str) -> Any:
        if schema not in opened:
            connection = psycopg.connect(postgres_dsn, connect_timeout=5, autocommit=True)
            connection.execute(f"drop schema if exists {schema} cascade")
            connection.execute(f"create schema {schema}")
            opened[schema] = connection
        return opened[schema]

    try:
        yield connection_for
    finally:
        for schema, connection in opened.items():
            connection.execute(f"drop schema if exists {schema} cascade")
            connection.close()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark every test that reaches the Postgres server, so ``-m "not postgres"`` can leave it out.

    A test reaches it by asking for ``postgres_dsn`` (directly or through another fixture), or
    through a two-engine fixture declared with ``params=["sqlite", "postgres"]`` that asks for the
    server only when its parameter is ``"postgres"``. A test parametrized directly with the word
    ``"postgres"`` (a SQL dialect name, say) needs no server and is not marked.
    """
    for item in items:
        if "postgres_dsn" in getattr(item, "fixturenames", ()) or _runs_a_two_engine_fixture_on_postgres(item):
            item.add_marker(pytest.mark.postgres)


def _runs_a_two_engine_fixture_on_postgres(item: pytest.Item) -> bool:
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return False
    definitions = item._fixtureinfo.name2fixturedefs  # type: ignore[attr-defined]
    for name, value in callspec.params.items():
        if not (isinstance(value, str) and value == "postgres"):
            continue
        declared = definitions.get(name, ())
        if declared and declared[-1].params is not None and "postgres" in declared[-1].params:
            return True
    return False


# ---------------------------------------------------------------------------
# Google Cloud Storage and Azure Blob Storage, through their local emulators
# ---------------------------------------------------------------------------


@cache
def _gcs_reachable() -> bool:
    """Whether the emulator named by ``GCS_VARIABLE`` answers. Asked once."""
    host = os.environ.get(GCS_VARIABLE, "").rstrip("/")
    if not host:
        return False
    try:
        with urllib.request.urlopen(f"{host}/storage/v1/b", timeout=3) as answer:  # noqa: S310 - a local emulator
            return answer.status == 200
    except Exception:
        return False


def _azurite_endpoint(connection: str) -> tuple[str, int] | None:
    """The host and port of the blob endpoint a connection string names."""
    parts = dict(part.split("=", 1) for part in connection.split(";") if "=" in part)
    found = urlsplit(parts.get("BlobEndpoint", ""))
    if not found.hostname:
        return None
    return found.hostname, found.port or (443 if found.scheme == "https" else 80)


@cache
def _azurite_reachable() -> bool:
    """Whether the Azurite named by ``AZURITE_VARIABLE`` accepts a connection. Asked once."""
    endpoint = _azurite_endpoint(os.environ.get(AZURITE_VARIABLE, ""))
    if endpoint is None:
        return False
    try:
        with socket.create_connection(endpoint, timeout=3):
            return True
    except OSError:
        return False


class CloudStore:
    """One empty bucket (Google) or container (Azure) in an emulator, for one test.

    ``address(key)`` is the address a pipeline writes, such as 'gs://<bucket>/out/a.csv'. ``keys``,
    ``got``, ``put`` and ``remove`` reach the emulator directly through the service's own library,
    never through this library's code, so a test checks what is really there.
    """

    def __init__(self, scheme: str, bucket: str, client: Any) -> None:
        self.scheme = scheme
        self.bucket = bucket
        self._client = client

    @property
    def root(self) -> str:
        return f"{self.scheme}://{self.bucket}"

    def address(self, key: str) -> str:
        return f"{self.root}/{key}"

    def key_of(self, address: str) -> str:
        return address[len(self.root) + 1:]

    def keys(self, prefix: str = "") -> list[str]:
        if self.scheme == "gs":
            return sorted(blob.name for blob in self._client.list_blobs(self.bucket, prefix=prefix))
        return sorted(blob.name for blob in self._client.list_blobs(name_starts_with=prefix or None))

    def got(self, key: str) -> bytes:
        if self.scheme == "gs":
            return self._client.bucket(self.bucket).blob(key).download_as_bytes()
        return self._client.get_blob_client(key).download_blob().readall()

    def put(self, key: str, data: bytes, **metadata: str) -> None:
        if self.scheme == "gs":
            blob = self._client.bucket(self.bucket).blob(key)
            blob.metadata = metadata or None
            blob.upload_from_string(data)
        else:
            self._client.get_blob_client(key).upload_blob(data, overwrite=True, metadata=metadata or None)

    def remove(self, key: str) -> None:
        if self.scheme == "gs":
            self._client.bucket(self.bucket).delete_blob(key)
        else:
            self._client.delete_blob(key)

    def empty(self) -> None:
        for key in self.keys():
            self.remove(key)


def _forget_cloud_clients() -> None:
    """Forget the clients the backends made, so the next one reads the environment the test set."""
    from dantron_etl.storage import azure_blob, gcs

    gcs._CLIENTS.clear()
    azure_blob._CLIENTS.clear()


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def gcs_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[CloudStore]:
    """An empty bucket in the Google Cloud Storage emulator, reached as a pipeline reaches it. Skips without one."""
    storage = pytest.importorskip("google.cloud.storage", reason="the Google Cloud tests need the dev extra")
    if not _gcs_reachable():
        pytest.skip(f"no Google Cloud Storage emulator to test against: set {GCS_VARIABLE}")
    for name in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "API_ENDPOINT_OVERRIDE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", os.environ[GCS_VARIABLE].rstrip("/"))
    _forget_cloud_clients()
    client = storage.Client()
    bucket = _unique("etl-test")
    client.create_bucket(bucket)
    store = CloudStore("gs", bucket, client)
    try:
        yield store
    finally:
        store.empty()
        client.bucket(bucket).delete()
        _forget_cloud_clients()


@pytest.fixture
def azure_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[CloudStore]:
    """An empty container in Azurite, reached as a pipeline reaches it. Skips without one."""
    blob = pytest.importorskip("azure.storage.blob", reason="the Azure tests need the dev extra")
    if not _azurite_reachable():
        pytest.skip(f"no Azurite to test against: set {AZURITE_VARIABLE}")
    for name in ("AZURE_STORAGE_ACCOUNT_URL", "AZURE_STORAGE_ACCOUNT_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", os.environ[AZURITE_VARIABLE])
    _forget_cloud_clients()
    service = blob.BlobServiceClient.from_connection_string(os.environ[AZURITE_VARIABLE])
    container = _unique("etl-test")
    client = service.create_container(container)
    store = CloudStore("az", container, client)
    try:
        yield store
    finally:
        client.delete_container()
        _forget_cloud_clients()


@pytest.fixture(params=["gs", "az"])
def cloud_store(request: pytest.FixtureRequest) -> CloudStore:
    """An empty bucket in each emulator in turn: Google's ('gs'), then Azure's ('az')."""
    return request.getfixturevalue("gcs_store" if request.param == "gs" else "azure_store")


# ---------------------------------------------------------------------------
# The environment
# ---------------------------------------------------------------------------


@pytest.fixture
def environment_restored() -> Iterator[None]:
    """Put ``os.environ`` back as it was, whatever the test exported.

    A worked example that needs a database exports a variable whose name the test cannot know in
    advance, so the whole environment is saved and restored.
    """
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)


# ---------------------------------------------------------------------------
# The fixture flow
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def fixture_flow_sandbox(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A folder to run ``pipelines/fixture.yaml`` from, so its sinks write here and not in the checkout.

    The flow's paths are relative to the working folder: it reads ``pipelines/fixture/entries.csv``
    and writes two files under ``output_files/``. This folder holds a copy of the inputs and an empty
    ``output_files/``. Run the flow with ``contextlib.chdir(fixture_flow_sandbox)``.
    """
    sandbox = tmp_path_factory.mktemp("fixture_flow")
    shutil.copytree(PROJECT_ROOT / "pipelines" / "fixture", sandbox / "pipelines" / "fixture")
    (sandbox / "output_files").mkdir()
    return sandbox


# ---------------------------------------------------------------------------
# Chains
# ---------------------------------------------------------------------------


class ChainProject:
    """A project folder for chain tests: CSV files, pipelines that copy them, and chain files.

    ``copy`` writes a pipeline that reads each of its ``reads`` files, stacks them, and writes the
    result to ``writes``. Every CSV has the columns ``id`` and ``amount``.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "pipelines").mkdir(parents=True)
        (root / "chains").mkdir()
        (root / "etl-project.yaml").write_text("", encoding="utf8")

    def source(self, path: str, rows: int = 2) -> Path:
        """A CSV file of ``rows`` rows at ``path``, from the project folder."""
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("id,amount\n" + "".join(f"{n},{n * 10}\n" for n in range(1, rows + 1)), encoding="utf8")
        return target

    def copy(self, name: str, reads: list[str], writes: str | None = None, **extra: Any) -> None:
        """A pipeline that stacks the files it reads and writes them to ``writes``."""
        import yaml

        steps: list[dict[str, Any]] = [
            {"id": f"read_{at}", "tool": "read_csv", "config": {"path": path}} for at, path in enumerate(reads)
        ]
        last = "read_0.rows"
        for at in range(1, len(reads)):
            steps.append({"id": f"stack_{at}", "tool": "union", "inputs": {"top": last, "bottom": f"read_{at}.rows"}})
            last = f"stack_{at}.rows"
        if writes is not None:
            folder = (self.root / writes).parent
            folder.mkdir(parents=True, exist_ok=True)
            steps.append(
                {"id": "write", "tool": "write_csv", "config": {"path": writes, "overwrite": True}, "inputs": {"rows": last}}
            )
        steps += extra.get("more_steps", [])
        self.pipeline(name, yaml.safe_dump({"name": extra.get("title", name), "steps": steps}, sort_keys=False))

    def pipeline(self, name: str, text: str) -> Path:
        path = self.root / "pipelines" / f"{name}.yaml"
        path.write_text(text, encoding="utf8")
        return path

    def chain(self, name: str, text: str) -> Path:
        path = self.root / "chains" / f"{name}.yaml"
        path.write_text(text, encoding="utf8")
        return path

    def settings(self, text: str) -> None:
        (self.root / "etl-project.yaml").write_text(text, encoding="utf8")

    def month_end(self) -> None:
        """The worked example of docs/design/chains.md: four pipelines and the chain that runs them."""
        self.source("inbox/ledger.csv", rows=3)
        self.source("inbox/customers.csv", rows=2)
        self.copy("load_ledger", ["inbox/ledger.csv"], "stage/ledger.csv")
        self.copy("load_customers", ["inbox/customers.csv"], "stage/customers.csv")
        self.copy("clean_ledger", ["stage/ledger.csv"], "clean/ledger_${rules.period}.csv")
        self.copy("clean_customers", ["stage/customers.csv"], "clean/customers.csv")
        self.copy("revenue", ["clean/ledger_${rules.period}.csv", "clean/customers.csv"], "reports/revenue_${rules.period}.csv")
        self.chain(
            "month_end",
            "title: Month-end close\n"
            "parameters:\n"
            "  period: '2026-11'\n"
            "pipelines:\n"
            "  - name: load_ledger\n"
            "  - name: load_customers\n"
            "  - name: clean_ledger\n"
            "    after: [load_ledger]\n"
            "  - name: clean_customers\n"
            "    after: [load_customers]\n"
            "  - name: revenue\n"
            "    after: [clean_ledger, clean_customers]\n",
        )

    def project(self) -> Any:
        from dantron_etl.viewer.project import load_project

        return load_project(self.root)


@pytest.fixture
def chain_project(tmp_path: Path) -> ChainProject:
    """An empty project folder with ``pipelines/`` and ``chains/``. See :class:`ChainProject`."""
    return ChainProject(tmp_path / "project")


# ---------------------------------------------------------------------------
# A web API on this computer
# ---------------------------------------------------------------------------


class ApiServer:
    """A small web server on 127.0.0.1 that answers each address with what a test told it to.

    ``answer(target, ...)`` sets the answer for one path and query, such as ``/rates?page=1``. Several
    answers for one target are given in turn, the last repeated. Every request is kept in
    ``requests`` as (method, target, headers, body), so a test can see what was sent. An answer with
    ``drop`` gives no answer at all: 'close' closes the connection, 'reset' resets it.
    """

    def __init__(self) -> None:
        self.routes: dict[str, list[tuple[int, dict[str, str], bytes, float, str | None]]] = {}
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                server.requests.append((self.command, self.path, dict(self.headers.items()), body))
                queue = server.routes.get(self.path)
                if not queue:
                    status, headers, answer, delay, drop = 404, {}, b"no such address", 0.0, None
                else:
                    status, headers, answer, delay, drop = queue.pop(0) if len(queue) > 1 else queue[0]
                if drop is not None:
                    if drop == "reset":
                        # Linger on, for no time: closing then resets the connection rather than ending it.
                        # Windows' linger holds two unsigned shorts; elsewhere two ints.
                        linger = struct.pack("HH" if os.name == "nt" else "ii", 1, 0)
                        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    self.close_connection = True
                    return
                if delay:
                    time.sleep(delay)  # an answer slower than the client's timeout
                try:
                    self.send_response(status)
                    headers = {"Content-Type": "application/json", **headers}
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(answer)))
                    self.end_headers()
                    self.wfile.write(answer)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    if not delay:
                        raise
                    # The client stopped waiting for a slow answer and went away, as the test meant it to.

            do_GET = _reply  # noqa: N815 - the name http.server calls
            do_POST = _reply  # noqa: N815
            do_PUT = _reply  # noqa: N815

            def log_message(self, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def url(self, target: str = "") -> str:
        return self.base + target

    def answer(
        self,
        target: str,
        body: Any = None,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
        delay: float = 0.0,
        drop: str | None = None,
    ) -> None:
        """Add an answer for ``target``: ``body`` as JSON, or ``raw`` bytes as they are, after ``delay`` seconds.

        With ``drop``, 'close' or 'reset', no answer comes: the connection is closed or reset instead.
        """
        payload = raw if raw is not None else json.dumps(body).encode()
        self.routes.setdefault(target, []).append((status, headers or {}, payload, delay, drop))

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def api_server() -> Iterator[ApiServer]:
    """A web server on this computer for one test. See :class:`ApiServer`."""
    server = ApiServer()
    try:
        yield server
    finally:
        server.close()
