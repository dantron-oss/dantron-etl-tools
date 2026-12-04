"""Files in Google Cloud Storage ('gs://') and Azure Blob Storage ('az://'), read and written by the file tools.

The tests that need storage run against the services' own local emulators: fake-gcs-server for
Google, Azurite for Azure (compose.yaml starts both). Without them those tests skip; the others need
only the libraries, and a small web server on this computer that answers every request the same way.
No test reaches a real cloud.

The rules pinned here, each with its mirror:

- A write to 'gs://' or 'az://' uploads exactly the bytes a local write makes (write_csv, write_excel), and
  read_csv and read_excel read the object to the same rows. A pattern stacks every object it matches, in
  name order. An object already there is refused without 'overwrite'; with it, it is replaced.
- list_files lists each object with its name, folder and size; '**' crosses folders. A backend lists the
  folders directly under a prefix, and fetches a byte range (none past the end, none for no length).
- land_files lands into a folder in storage and from a source there; get_api lands its answers in
  storage and replays them from there.
- A missing bucket or container is refused by name on a read, a write and a listing; a missing file
  is refused as a missing file, not as a missing bucket.
- A refused access is refused by name, and so is a sign-in that is not accepted or has expired, and no
  sign-in at all, each naming what to do. Azure's own words, and a connection string's text, are never
  repeated.
- Azure's account comes from AZURE_STORAGE_CONNECTION_STRING first; with none of the three variables set,
  the step is refused naming them. With a connection string, azure-identity is not needed. Mirror: an
  account named by AZURE_STORAGE_ACCOUNT_NAME needs it, and its absence is refused naming the extra.
- A missing library is refused naming the extra to install ('gcs', 'azure'). Checking a step's settings
  reaches no network and needs neither library.
- A Data Lake folder (a blob marked hdi_isfolder) is not listed as a file. Mirror: an empty blob is.
- Each backend's lines are in the file tools' help, and an address no backend serves is refused naming
  all three that are. 'permissions: owner_only' is refused with 'gs://' and 'az://' as with 's3://'.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.config import apply_defaults
from dantron_etl.registry import get_tool
from dantron_etl.storage import Address, backend_for
from dantron_etl.storage import azure_blob, gcs

ROWS = pl.DataFrame({"party": ["Partner A", "Partner B", "Partner A"], "amount": [1234.56, 20.0, -5.5]})
#: An account key for the web server below: any base64 text will do, since that server checks nothing.
FAKE_KEY = "ZmFrZWtleQ=="


def run(tool: str, frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> Ports:
    return run_tool(get_tool(tool), Ports(frames), config)


def refused(tool: str, frames: dict[str, pl.DataFrame], config: dict[str, Any], error: type[Exception] = ConfigError) -> str:
    with pytest.raises(error) as caught:
        run(tool, frames, config)
    return str(caught.value)


@pytest.fixture(autouse=True)
def fresh_clients() -> Iterator[None]:
    gcs._CLIENTS.clear()
    azure_blob._CLIENTS.clear()
    yield
    gcs._CLIENTS.clear()
    azure_blob._CLIENTS.clear()


class Answering:
    """A web server on this computer that answers every request with one status, headers and body."""

    def __init__(self, status: int, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.paths: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                owner.paths.append(self.path)
                self.send_response(status)
                for name, value in {"Content-Type": "application/json", **(headers or {})}.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_HEAD = do_DELETE = _reply  # noqa: N815 - the names http.server calls

            def log_message(self, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def answering() -> Iterator[Any]:
    made: list[Answering] = []

    def start(status: int, headers: dict[str, str] | None = None, body: bytes = b"") -> Answering:
        made.append(Answering(status, headers, body))
        return made[-1]

    yield start
    for server in made:
        server.close()


def google_signed_out(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """No Google sign-in to find: no key file, no gcloud folder, and no asking the machine who it is."""
    for name in ("STORAGE_EMULATOR_HOST", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "API_ENDPOINT_OVERRIDE"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE", "APPDATA", "CLOUDSDK_CONFIG"):
        monkeypatch.setenv(name, str(home))
    # Google's library reads NO_GCE_CHECK once, when it is imported, so the setting it read is changed here.
    monkeypatch.setattr("google.auth.compute_engine._metadata._NO_GCE_CHECK", True)


def without(monkeypatch: pytest.MonkeyPatch, *modules: str) -> None:
    """Make each module look not installed: importing it fails, even when it was imported before."""
    for name in modules:
        monkeypatch.setitem(sys.modules, name, None)
        parent, _, child = name.rpartition(".")
        if parent in sys.modules and sys.modules[parent] is not None:
            monkeypatch.delattr(sys.modules[parent], child, raising=False)


def azure_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in azure_blob.ACCOUNT_VARIABLES:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Reading and writing
# ---------------------------------------------------------------------------


class TestReadAndWrite:
    def test_write_csv_uploads_the_bytes_a_local_write_makes_and_read_csv_reads_them(self, cloud_store: Any, tmp_path: Path) -> None:
        run("write_csv", {"rows": ROWS}, {"path": cloud_store.address("out/kept.csv")})
        run("write_csv", {"rows": ROWS}, {"path": str(tmp_path / "kept.csv")})
        assert cloud_store.got("out/kept.csv") == (tmp_path / "kept.csv").read_bytes()
        assert run("read_csv", {}, {"path": cloud_store.address("out/kept.csv")})["rows"].equals(ROWS)

    def test_write_excel_and_read_excel_go_through_storage(self, cloud_store: Any, tmp_path: Path) -> None:
        sheets = [{"port": "rows", "sheet": "Data"}]
        run("write_excel", {"rows": ROWS}, {"path": cloud_store.address("out/report.xlsx"), "sheets": sheets})
        run("write_excel", {"rows": ROWS}, {"path": str(tmp_path / "report.xlsx"), "sheets": sheets})
        assert cloud_store.got("out/report.xlsx") == (tmp_path / "report.xlsx").read_bytes()
        back = run("read_excel", {}, {"path": cloud_store.address("out/report.xlsx"), "sheet": "Data"})["rows"]
        assert back.equals(ROWS)

    def test_a_pattern_stacks_every_object_it_matches_in_name_order(self, cloud_store: Any) -> None:
        cloud_store.put("in/2026-02.csv", b"party,amount\nPartner B,20.00\n")
        cloud_store.put("in/2026-01.csv", b"party,amount\nPartner A,1234.56\n")
        cloud_store.put("in/notes.txt", b"not a csv")
        found = run("read_csv", {}, {"paths_matching": cloud_store.address("in/*.csv"), "file_column": "file"})["rows"]
        assert found["party"].to_list() == ["Partner A", "Partner B"]
        assert found["file"].to_list() == ["2026-01.csv", "2026-02.csv"]

    def test_an_object_already_there_is_refused_without_overwrite_and_replaced_with_it(self, cloud_store: Any) -> None:
        cloud_store.put("out/kept.csv", b"old")
        message = refused("write_csv", {"rows": ROWS}, {"path": cloud_store.address("out/kept.csv")})
        assert "refuses to overwrite" in message and cloud_store.address("out/kept.csv") in message
        assert cloud_store.got("out/kept.csv") == b"old"
        run("write_csv", {"rows": ROWS}, {"path": cloud_store.address("out/kept.csv"), "overwrite": True})
        assert cloud_store.got("out/kept.csv").startswith(b"party,amount")


# ---------------------------------------------------------------------------
# Listing, folders and byte ranges
# ---------------------------------------------------------------------------


class TestListing:
    def test_list_files_lists_each_object_with_its_name_folder_and_size(self, cloud_store: Any) -> None:
        cloud_store.put("out/North/2026-01.pdf", b"12345")
        cloud_store.put("out/South/2026-01.pdf", b"123")
        cloud_store.put("out/South/2026-02.pdf", b"1")
        found = run("list_files", {}, {"paths_matching": cloud_store.address("out/*/2026-01.pdf")})["rows"]
        assert found["path"].to_list() == [cloud_store.address("out/North/2026-01.pdf"), cloud_store.address("out/South/2026-01.pdf")]
        assert found["folder"].to_list() == ["North", "South"] and found["bytes"].to_list() == [5, 3]
        deep = run("list_files", {}, {"paths_matching": cloud_store.address("**/*.pdf")})["rows"]
        assert deep.height == 3

    def test_the_backend_lists_the_folders_directly_under_a_prefix(self, cloud_store: Any) -> None:
        for key in ("runs/orders/a/complete.json", "runs/orders/b/run.json", "runs/orders/b/x/deep.json", "runs/other.json"):
            cloud_store.put(key, b"{}")
        backend = backend_for(cloud_store.scheme)
        assert backend.folders("t", "f", cloud_store.bucket, "runs/orders/", {}) == ["a", "b"]
        assert backend.folders("t", "f", cloud_store.bucket, "runs/", {}) == ["orders"]
        assert backend.folders("t", "f", cloud_store.bucket, "nothing/", {}) == []

    def test_the_backend_fetches_a_byte_range(self, cloud_store: Any) -> None:
        cloud_store.put("data/a.bin", b"0123456789")
        backend = backend_for(cloud_store.scheme)
        where = Address(cloud_store.address("data/a.bin"), cloud_store.scheme, cloud_store.bucket, "data/a.bin")
        assert backend.fetch_range("t", "f", where, 2, 3, {}) == b"234"
        assert backend.fetch_range("t", "f", where, 8, 10, {}) == b"89"
        assert backend.fetch_range("t", "f", where, 20, 5, {}) == b""
        assert backend.fetch_range("t", "f", where, 0, 0, {}) == b""
        assert backend.size("t", "f", where, {}) == 10
        # Mirror: nothing at the address is no size, not a refusal; a write needs that to go ahead.
        missing = Address(cloud_store.address("data/none.bin"), cloud_store.scheme, cloud_store.bucket, "data/none.bin")
        assert backend.size("t", "f", missing, {}) is None

    def test_a_data_lake_folder_is_not_listed_as_a_file(self, azure_store: Any) -> None:
        azure_store.put("in/2026-01", b"", hdi_isfolder="true")
        azure_store.put("in/2026-01/rates.csv", b"region,amount\nNorth,1234.56\n")
        azure_store.put("in/empty.csv", b"")
        found = run("list_files", {}, {"paths_matching": azure_store.address("in/*")})["rows"]
        # Mirror: an empty blob with no folder mark is a file, and is listed.
        assert found["name"].to_list() == ["empty.csv"]
        deep = run("list_files", {}, {"paths_matching": azure_store.address("in/**")})["rows"]
        assert sorted(deep["path"].to_list()) == [azure_store.address("in/2026-01/rates.csv"), azure_store.address("in/empty.csv")]


# ---------------------------------------------------------------------------
# Landing
# ---------------------------------------------------------------------------


class TestLanding:
    def test_land_files_lands_into_storage_and_from_a_source_there(self, cloud_store: Any, tmp_path: Path) -> None:
        source = tmp_path / "scan.bin"
        source.write_bytes(b"\x00\x01binary\xff")
        folder = cloud_store.address("landed/2026-01")
        frame = pl.DataFrame({"path": [str(source)]})
        run("land_files", {"files": frame}, {"folder": folder})
        assert cloud_store.keys("landed/") == ["landed/2026-01/manifest.json", "landed/2026-01/scan.bin"]
        assert cloud_store.got("landed/2026-01/scan.bin") == b"\x00\x01binary\xff"
        assert "already holds manifest.json" in refused("land_files", {"files": frame}, {"folder": folder})
        # From a source in storage, to a folder here.
        landed = run("land_files", {"files": pl.DataFrame({"path": [f"{folder}/scan.bin"]})}, {"folder": str(tmp_path / "here")})
        assert (tmp_path / "here" / "scan.bin").read_bytes() == b"\x00\x01binary\xff"
        assert landed["landed"]["source"].to_list() == [f"{folder}/scan.bin"]

    def test_a_missing_source_in_storage_is_refused(self, cloud_store: Any, tmp_path: Path) -> None:
        frame = pl.DataFrame({"path": [cloud_store.address("inbox/gone.csv")]})
        message = refused("land_files", {"files": frame}, {"folder": str(tmp_path / "here")}, DataError)
        assert cloud_store.address("inbox/gone.csv") in message

    def test_get_api_lands_in_storage_and_replays_from_there(self, cloud_store: Any, api_server: Any) -> None:
        api_server.answer("/rates", raw=b'{"data": [{"region": "North", "amount": 1234.56}, {"region": "South", "amount": 20.0}]}')
        land_to = cloud_store.address("landed/rates")
        config = {"url": api_server.url("/rates"), "records_at": "data", "land_to": land_to}
        live = run("get_api", {}, config)["rows"]
        assert cloud_store.keys("landed/rates/") == [
            "landed/rates/landing.json", "landed/rates/manifest.json", "landed/rates/page-0001.json"
        ]
        replay = {"url": api_server.url("/rates"), "records_at": "data", "replay_from": land_to}
        assert run("get_api", {}, replay)["rows"].equals(live)


# ---------------------------------------------------------------------------
# What is not there
# ---------------------------------------------------------------------------


class TestNotThere:
    def test_a_missing_bucket_is_refused_on_a_read_a_write_and_a_listing(self, cloud_store: Any) -> None:
        name = "container" if cloud_store.scheme == "az" else "bucket"
        gone = f"{cloud_store.scheme}://no-such-{cloud_store.bucket}"
        for tool, frames, config in (
            ("read_csv", {}, {"path": f"{gone}/in/a.csv"}),
            ("write_csv", {"rows": ROWS}, {"path": f"{gone}/out/a.csv"}),
            ("list_files", {}, {"paths_matching": f"{gone}/in/*.csv"}),
        ):
            message = refused(tool, frames, config)
            assert f"there is no such {name}" in message and gone in message, (tool, message)

    def test_mirror_a_missing_file_in_a_bucket_that_is_there_is_a_missing_file(self, cloud_store: Any) -> None:
        message = refused("read_csv", {}, {"path": cloud_store.address("in/none.csv")})
        assert f"found no file at '{cloud_store.address('in/none.csv')}'" in message
        assert "no such" not in message


# ---------------------------------------------------------------------------
# Access and signing in
# ---------------------------------------------------------------------------


class TestGoogleSignIn:
    @pytest.fixture(autouse=True)
    def library(self) -> None:
        pytest.importorskip("google.cloud.storage", reason="the Google Cloud tests need the dev extra")

    def test_a_refused_access_is_named_without_googles_words(self, answering: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        said = "Google refused access (Forbidden)"
        body = json.dumps({"error": {"code": 403, "message": "caller-account@example.iam is not allowed"}}).encode()
        server = answering(403, body=body)
        monkeypatch.setenv("STORAGE_EMULATOR_HOST", server.base)
        message = refused("read_csv", {}, {"path": "gs://example-bucket/in/a.csv"})
        assert said in message and "gs://example-bucket/in/a.csv" in message
        assert "caller-account" not in message
        message = refused("write_csv", {"rows": ROWS}, {"path": "gs://example-bucket/out/a.csv"})
        assert said in message

    def test_no_sign_in_is_refused_naming_how_to_sign_in(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        google_signed_out(monkeypatch, tmp_path)
        message = refused("read_csv", {}, {"path": "gs://example-bucket/in/a.csv"})
        assert "found no Google sign-in (DefaultCredentialsError)" in message
        assert gcs.SIGN_IN in message and "GOOGLE_APPLICATION_CREDENTIALS" in message

    def test_an_expired_sign_in_is_refused_naming_how_to_sign_in_again(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answering: Any
    ) -> None:
        google_signed_out(monkeypatch, tmp_path)
        # Google's token service, here, says the sign-in is no longer good; storage is here too, never Google.
        server = answering(400, body=b'{"error": "invalid_grant", "error_description": "Token has been expired or revoked."}')
        signed_in = tmp_path / "adc.json"
        signed_in.write_bytes(json.dumps({
            "type": "authorized_user", "client_id": "example-client", "client_secret": "example-secret",
            "refresh_token": "example-refresh", "token_uri": f"{server.base}/token",
        }).encode())
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(signed_in))
        monkeypatch.setenv("API_ENDPOINT_OVERRIDE", server.base)
        message = refused("read_csv", {}, {"path": "gs://example-bucket/in/a.csv"})
        assert "Google did not accept the sign-in, or it has expired (RefreshError)" in message and gcs.SIGN_IN in message
        assert "revoked" not in message
        assert all(path == "/token" for path in server.paths)


class TestAzureSignIn:
    @pytest.fixture(autouse=True)
    def library(self) -> None:
        pytest.importorskip("azure.storage.blob", reason="the Azure tests need the dev extra")

    def connect(self, monkeypatch: pytest.MonkeyPatch, endpoint: str, key: str = FAKE_KEY) -> None:
        azure_unset(monkeypatch)
        monkeypatch.setenv(
            azure_blob.CONNECTION_STRING,
            f"DefaultEndpointsProtocol=http;AccountName=example;AccountKey={key};BlobEndpoint={endpoint};",
        )

    def test_a_wrong_key_is_refused_access_by_name(self, azure_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        good = os.environ[azure_blob.CONNECTION_STRING]
        parts = dict(part.split("=", 1) for part in good.split(";") if "=" in part)
        bad = good.replace(parts["AccountKey"], "d3JvbmdrZXlmb3J0ZXN0cw==")
        monkeypatch.setenv(azure_blob.CONNECTION_STRING, bad)
        message = refused("read_csv", {}, {"path": azure_store.address("in/a.csv")})
        assert "Azure refused access (AuthorizationFailure)" in message and azure_store.address("in/a.csv") in message
        assert "d3Jvbmdr" not in message

    def test_a_sign_in_azure_does_not_accept_is_named(self, answering: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        server = answering(403, {"x-ms-error-code": "AuthenticationFailed"}, b"")
        self.connect(monkeypatch, f"{server.base}/example")
        message = refused("read_csv", {}, {"path": "az://reports/in/a.csv"})
        assert "Azure did not accept the sign-in, or it has expired (AuthenticationFailed)" in message
        assert azure_blob.CONNECTION_STRING in message and FAKE_KEY not in message

    def test_a_missing_permission_is_refused_access(self, answering: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        server = answering(403, {"x-ms-error-code": "AuthorizationPermissionMismatch"}, b"")
        self.connect(monkeypatch, f"{server.base}/example")
        message = refused("write_csv", {"rows": ROWS}, {"path": "az://reports/out/a.csv"})
        assert "Azure refused access (AuthorizationPermissionMismatch)" in message

    def test_no_account_named_is_refused_naming_the_variables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        azure_unset(monkeypatch)
        message = refused("read_csv", {}, {"path": "az://reports/in/a.csv"})
        assert "nothing says which Azure storage account" in message
        assert azure_blob.ACCOUNT_NAME in message and azure_blob.CONNECTION_STRING in message and "az login" in message

    def test_a_connection_string_azure_cannot_read_is_refused_without_repeating_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        azure_unset(monkeypatch)
        monkeypatch.setenv(azure_blob.CONNECTION_STRING, "AccountKey=example-secret-text")
        message = refused("read_csv", {}, {"path": "az://reports/in/a.csv"})
        assert azure_blob.CONNECTION_STRING in message and "example-secret-text" not in message

    def test_an_account_with_no_sign_in_is_refused_naming_az_login(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from azure.core.exceptions import ClientAuthenticationError
        from azure.identity import CredentialUnavailableError

        asked: list[str] = []

        class SignedOut:
            def get_token(self, *args: Any, **kwargs: Any) -> Any:
                asked.append("token")
                raise CredentialUnavailableError("tried: environment, managed identity, az login")

            get_token_info = get_token

        class Expired(SignedOut):
            def get_token(self, *args: Any, **kwargs: Any) -> Any:
                raise ClientAuthenticationError("the refresh token for someone@example has expired")

            get_token_info = get_token

        azure_unset(monkeypatch)
        # Nothing listens here: the sign-in is asked for before any request is sent.
        monkeypatch.setenv(azure_blob.ACCOUNT_URL, "https://127.0.0.1:9/")
        monkeypatch.setattr("azure.identity.DefaultAzureCredential", SignedOut)
        message = refused("read_csv", {}, {"path": "az://reports/in/a.csv"})
        assert "found no Azure sign-in (CredentialUnavailableError)" in message and "az login" in message
        # Asked once, before any request: Azure's own client would ask again and again for a minute or more.
        assert asked == ["token"]
        azure_blob._CLIENTS.clear()
        monkeypatch.setattr("azure.identity.DefaultAzureCredential", Expired)
        message = refused("read_csv", {}, {"path": "az://reports/in/a.csv"})
        assert "Azure did not accept the sign-in, or it has expired (ClientAuthenticationError)" in message
        assert "someone@example" not in message

    def test_the_account_name_makes_the_usual_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[str] = []
        real = azure_blob._library(".", "azure-storage-blob").BlobServiceClient

        class Recording(real):  # type: ignore[misc,valid-type]
            def __init__(self, url: str, *args: Any, **kwargs: Any) -> None:
                seen.append(url)
                super().__init__(url, *args, **kwargs)

        class SignedIn:
            def get_token(self, *args: Any, **kwargs: Any) -> Any:
                from azure.core.credentials import AccessToken

                return AccessToken("example-token", 4102444800)

        azure_unset(monkeypatch)
        monkeypatch.setenv(azure_blob.ACCOUNT_NAME, "examplereports")
        monkeypatch.setattr("azure.identity.DefaultAzureCredential", SignedIn)
        monkeypatch.setattr("azure.storage.blob.BlobServiceClient", Recording)
        azure_blob._client("read_csv", "az://reports/a.csv")
        # Mirror: a connection string, when set too, comes first.
        monkeypatch.setenv(azure_blob.CONNECTION_STRING, f"DefaultEndpointsProtocol=https;AccountName=other;AccountKey={FAKE_KEY}")
        assert "other" in azure_blob._client("read_csv", "az://reports/a.csv").url
        assert seen[0] == "https://examplereports.blob.core.windows.net"
        assert "examplereports" not in " ".join(seen[1:])


# ---------------------------------------------------------------------------
# The libraries
# ---------------------------------------------------------------------------


class TestLibraries:
    def test_without_google_cloud_storage_the_gcs_extra_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        without(monkeypatch, "google.cloud.storage")
        message = refused("read_csv", {}, {"path": "gs://example-bucket/in/a.csv"})
        assert "needs google-cloud-storage" in message and "'gcs' extra" in message

    def test_without_azure_storage_blob_the_azure_extra_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        without(monkeypatch, "azure.storage.blob")
        message = refused("read_csv", {}, {"path": "az://reports/in/a.csv"})
        assert "needs azure-storage-blob" in message and "'azure' extra" in message

    def test_an_account_by_name_needs_azure_identity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pytest.importorskip("azure.storage.blob", reason="the Azure tests need the dev extra")
        azure_unset(monkeypatch)
        monkeypatch.setenv(azure_blob.ACCOUNT_NAME, "examplereports")
        without(monkeypatch, "azure.identity")
        message = refused("read_csv", {}, {"path": "az://reports/in/a.csv"})
        assert "needs azure-identity" in message and "'azure' extra" in message

    def test_mirror_a_connection_string_needs_no_azure_identity(self, azure_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        without(monkeypatch, "azure.identity")
        run("write_csv", {"rows": ROWS}, {"path": azure_store.address("out/a.csv")})
        assert azure_store.keys() == ["out/a.csv"]

    def test_checking_the_settings_reaches_no_network_and_needs_no_library(self, monkeypatch: pytest.MonkeyPatch) -> None:
        without(monkeypatch, "google.cloud.storage", "azure.storage.blob", "azure.identity")
        for scheme in ("gs", "az"):
            for tool, config in (
                ("read_csv", {"paths_matching": f"{scheme}://b/in/*.csv", "file_column": "file"}),
                ("write_csv", {"path": f"{scheme}://b/out/a.csv"}),
                ("list_files", {"paths_matching": f"{scheme}://b/**/*.pdf"}),
                ("land_files", {"folder": f"{scheme}://b/landed/2026-01"}),
            ):
                get_tool(tool).validate_config(apply_defaults(get_tool(tool).config_template(), config))


# ---------------------------------------------------------------------------
# Help, and the addresses served
# ---------------------------------------------------------------------------


class TestHelp:
    def test_each_backends_lines_are_in_the_file_tools_help(self) -> None:
        for tool in ("read_csv", "read_excel", "read_json", "list_files", "write_csv", "write_excel"):
            notes = " ".join(get_tool(tool).help().notes)
            assert "'gs://bucket/folder/file'" in notes and "'az://container/folder/file'" in notes, tool
            assert "GOOGLE_APPLICATION_CREDENTIALS" in notes and azure_blob.CONNECTION_STRING in notes, tool
        writes = " ".join(get_tool("write_csv").help().notes)
        assert "Writing to a 'gs://' address" in writes and "Writing to an 'az://' address" in writes
        # Mirror: a reading tool says nothing of writing.
        assert "Writing to a 'gs://' address" not in " ".join(get_tool("read_csv").help().notes)

    def test_an_address_no_backend_serves_is_refused_naming_all_three(self) -> None:
        message = refused("read_csv", {}, {"path": "ftp://host/in/a.csv"})
        for served in ("'s3://' (Amazon S3)", "'gs://' (Google Cloud Storage)", "'az://' (Azure Blob Storage)"):
            assert served in message

    @pytest.mark.skipif(sys.platform == "win32", reason="owner_only is refused on Windows for its own reason")
    @pytest.mark.parametrize("scheme", ["gs", "az"])
    def test_owner_only_is_refused_with_an_address(self, scheme: str) -> None:
        message = refused("write_csv", {"rows": ROWS}, {"path": f"{scheme}://b/a.csv", "permissions": "owner_only"})
        assert f"'permissions: owner_only' on '{scheme}://b/a.csv'" in message

    @pytest.mark.parametrize("scheme", ["gs", "az"])
    def test_an_s3_setting_with_only_a_gs_or_az_path_is_refused(self, scheme: str) -> None:
        message = refused("write_csv", {"rows": ROWS}, {"path": f"{scheme}://b/a.csv", "aws_profile": "reporting"})
        assert "no path in this step is an 's3://' address" in message
