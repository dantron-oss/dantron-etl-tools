"""Google Cloud Storage, the storage behind a 'gs://bucket/key' address. google-cloud-storage is imported only when one is used.

It signs in as Google's own tools do (Application Default Credentials): the key file named in
GOOGLE_APPLICATION_CREDENTIALS, else the sign-in 'gcloud auth application-default login' left, else
the identity of the Google Cloud machine the flow runs on. A pipeline file never holds a key. The
project, which few requests need, comes from GOOGLE_CLOUD_PROJECT or from the sign-in.

When STORAGE_EMULATOR_HOST is set, every request goes to that address instead, such as a local
fake-gcs-server, signed in as no one. Google's own library does this.

Every error Google gives becomes a refusal saying which error, the address, and what to do. Google's
own message is never repeated: it can name accounts and projects.

Why: docs/design/run-storage.md#google-cloud-storage-and-azure
"""

import os
import threading
from collections.abc import Mapping, Sequence
from datetime import timezone
from typing import IO, Any, Final

from ..config import ConfigField
from ..errors import ConfigError
from .backend import StoredObject

#: Sends every request to a local emulator, as Google's library reads it.
EMULATOR_VARIABLE: Final[str] = "STORAGE_EMULATOR_HOST"
#: The command that signs this computer in, as Google's tools read it.
SIGN_IN: Final[str] = "gcloud auth application-default login"
#: The environment settings a client depends on: Google's own, the emulator, and the home folder its files are found from.
_SETTINGS: Final[tuple[str, ...]] = (
    "GOOGLE_", "CLOUDSDK_", "GCE_", "NO_GCE_CHECK", "API_ENDPOINT_OVERRIDE", EMULATOR_VARIABLE, "HOME", "USERPROFILE", "APPDATA"
)
#: Each client made so far, by those settings. At most _CLIENTS_KEPT are kept.
_CLIENTS: Final[dict[tuple[Any, ...], Any]] = {}
_CLIENTS_KEPT: Final[int] = 8
_CLIENTS_LOCK: Final = threading.Lock()


class GoogleCloudStorage:
    """The Google Cloud Storage backend: fetch, upload, list and delete objects, signed in as Google's tools are."""

    scheme = "gs"
    title = "Google Cloud Storage"

    def settings(self, writes: bool) -> Mapping[str, ConfigField]:
        # The sign-in and the project come from the environment, so a step has nothing to set.
        return {}

    def field_help(self, writes: bool) -> Mapping[str, str]:
        return {}

    def notes(self, writes: bool) -> tuple[str, ...]:
        found = [
            "A path can be an address in Google Cloud Storage too, such as 'gs://bucket/folder/file', and a pattern "
            "such as 'gs://bucket/in/*.csv'. It signs in as Google's own tools do: the key file named in "
            f"GOOGLE_APPLICATION_CREDENTIALS, else '{SIGN_IN}', else the Google Cloud machine's own identity. The "
            "'gcs' extra must be installed. A missing sign-in, a refused access, a missing bucket or a missing file "
            "stops the run, naming the address.",
        ]
        if writes:
            found.append(
                "Writing to a 'gs://' address works as for 's3://': the same file is built, every check comes first, "
                "and the bucket's own policy decides who may open it, so 'permissions: owner_only' is refused."
            )
        return tuple(found)

    def check_settings(self, tool: str, config: Mapping[str, Any], used: bool) -> None:
        """Nothing to check: this backend takes no step settings."""

    # -- reading -----------------------------------------------------------

    def size(self, tool: str, field: str, address: Any, config: Mapping[str, Any]) -> int | None:
        bucket = _client(tool, address.text).bucket(address.bucket)
        try:
            blob = bucket.get_blob(address.key)
        except Exception as error:  # noqa: BLE001 -- every Google error is told by name below
            raise _refusal(tool, address.text, error, "read") from error
        if blob is not None:
            return int(blob.size)
        # Google answers 'not found' alike for a missing object and a missing bucket. Listing tells them apart.
        _require_bucket(tool, address.text, address.bucket, address.key)
        return None

    def fetch(self, tool: str, field: str, address: Any, config: Mapping[str, Any]) -> bytes:
        blob = _client(tool, address.text).bucket(address.bucket).blob(address.key)
        try:
            return blob.download_as_bytes()
        except Exception as error:  # noqa: BLE001
            if _kind(error) == "missing":
                _require_bucket(tool, address.text, address.bucket, address.key)
                raise ConfigError(f"{tool} found no file at '{address.text}'") from error
            raise _refusal(tool, address.text, error, "read") from error

    def fetch_range(self, tool: str, field: str, address: Any, start: int, length: int, config: Mapping[str, Any]) -> bytes:
        if length <= 0:
            return b""
        blob = _client(tool, address.text).bucket(address.bucket).blob(address.key)
        try:
            return blob.download_as_bytes(start=start, end=start + length - 1)
        except Exception as error:  # noqa: BLE001
            if _names(error) & {"RequestRangeNotSatisfiable"}:
                return b""  # the object ends before ``start``
            if _kind(error) == "missing":
                _require_bucket(tool, address.text, address.bucket, address.key)
                raise ConfigError(f"{tool} found no file at '{address.text}'") from error
            raise _refusal(tool, address.text, error, "read") from error

    def listing(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[Any]:
        where = f"gs://{bucket}/{prefix}"
        client = _client(tool, where)
        found = []
        try:
            for blob in client.list_blobs(bucket, prefix=prefix):
                modified = blob.updated.astimezone(timezone.utc).replace(microsecond=0)
                found.append(StoredObject(key=blob.name, size=int(blob.size), modified=modified))
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, error, "list", bucket=True) from error
        return found

    def folders(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[str]:
        where = f"gs://{bucket}/{prefix}"
        client = _client(tool, where)
        try:
            listed = client.list_blobs(bucket, prefix=prefix, delimiter="/")
            for page in listed.pages:
                for _ in page:
                    pass  # the folders are gathered as the pages are read
            prefixes = sorted(listed.prefixes)
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, error, "list", bucket=True) from error
        return [name for name in (one[len(prefix):].rstrip("/") for one in prefixes) if name]

    # -- writing -----------------------------------------------------------

    def upload(self, tool: str, address: Any, source: IO[bytes], config: Mapping[str, Any]) -> None:
        # No ACL is ever sent: who may open the object is the bucket's policy, not the step's.
        blob = _client(tool, address.text).bucket(address.bucket).blob(address.key)
        try:
            blob.upload_from_file(source)
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, address.text, error, "write", bucket=True) from error

    def delete(self, tool: str, bucket: str, keys: Sequence[str], config: Mapping[str, Any]) -> None:
        client = _client(tool, f"gs://{bucket}/{keys[0]}")
        for key in keys:
            try:
                client.bucket(bucket).delete_blob(key)
            except Exception as error:  # noqa: BLE001
                if _kind(error) == "missing":
                    continue  # already gone, as S3 counts it
                raise _refusal(tool, f"gs://{bucket}/{key}", error, "remove") from error


def _library(tool: str) -> Any:
    try:
        from google.cloud import storage
    except ImportError as error:
        raise ConfigError(
            f"{tool} needs google-cloud-storage to reach a 'gs://' address, and this environment does not have it "
            f"installed; install the library's 'gcs' extra (pip install '<this library>[gcs]'), or install "
            f"'google-cloud-storage'"
        ) from error
    return storage


def _client(tool: str, where: str) -> Any:
    """A client signed in as Google's tools are, or to the emulator STORAGE_EMULATOR_HOST names.

    A client is made once for each set of Google settings in the environment, then used again: finding
    the sign-in reads files and may ask the machine who it is. A change to any of them makes a new one.
    """
    storage = _library(tool)
    key = tuple(sorted((name, value) for name, value in os.environ.items() if name.startswith(_SETTINGS)))
    with _CLIENTS_LOCK:
        found = _CLIENTS.get(key)
        if found is not None:
            return found
        try:
            if os.environ.get(EMULATOR_VARIABLE):
                client = storage.Client()  # signed in as no one, as Google's library does for the emulator
            else:
                import google.auth

                credentials, project = google.auth.default(scopes=storage.Client.SCOPE)
                client = storage.Client(project=project, credentials=credentials)
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, error, "reach") from error
        if len(_CLIENTS) >= _CLIENTS_KEPT:
            del _CLIENTS[next(iter(_CLIENTS))]
        _CLIENTS[key] = client
        return client


def _require_bucket(tool: str, where: str, bucket: str, key: str) -> None:
    """Refuse a bucket that is not there. Listing the key itself needs only the folder it is in."""
    try:
        next(iter(_client(tool, where).list_blobs(bucket, prefix=key, max_results=1)), None)
    except Exception as error:  # noqa: BLE001
        if _kind(error) == "denied":
            return  # the bucket answers, so it is there; the object is what is missing
        raise _refusal(tool, where, error, "read", bucket=True) from error


def _names(error: BaseException) -> set[str]:
    return {kind.__name__ for kind in type(error).__mro__}


def _kind(error: BaseException) -> str:
    """What went wrong, in one word, from the kind of error Google's library raised."""
    names = _names(error)
    if "DefaultCredentialsError" in names:
        return "no sign-in"
    if names & {"RefreshError", "Unauthorized"}:
        return "not accepted"
    if "Forbidden" in names:
        return "denied"
    if "NotFound" in names:
        return "missing"
    if names & {"TransportError", "ConnectionError", "Timeout", "ConnectTimeout", "ReadTimeout", "ServiceUnavailable"}:
        return "unreachable"
    return "other"


def _refusal(tool: str, where: str, error: BaseException, verb: str, *, bucket: bool = False) -> ConfigError:
    """The refusal for a Google error: which error, the address, and what to do. Never Google's own words."""
    code = type(error).__name__
    kind = _kind(error)
    if kind == "no sign-in":
        return ConfigError(
            f"{tool} cannot {verb} '{where}': it found no Google sign-in ({code}). Run '{SIGN_IN}', or set "
            f"GOOGLE_APPLICATION_CREDENTIALS to a service account's key file. On Google Cloud, give the machine a "
            f"service account"
        )
    if kind == "not accepted":
        return ConfigError(
            f"{tool} cannot {verb} '{where}': Google did not accept the sign-in, or it has expired ({code}). Run "
            f"'{SIGN_IN}' again, or check the key file GOOGLE_APPLICATION_CREDENTIALS names"
        )
    if kind == "denied":
        return ConfigError(
            f"{tool} cannot {verb} '{where}': Google refused access ({code}). The account signed in may not {verb} "
            f"there; ask whoever looks after the bucket for access, or sign in as another account"
        )
    if kind == "missing" and bucket:
        return ConfigError(f"{tool} cannot {verb} '{where}': there is no such bucket ({code}). Check the address")
    if kind == "missing":
        return ConfigError(f"{tool} found no file at '{where}'")
    if kind == "unreachable":
        return ConfigError(
            f"{tool} cannot {verb} '{where}': it could not reach Google Cloud Storage ({code}). Check the network"
            + (f", and {EMULATOR_VARIABLE}" if os.environ.get(EMULATOR_VARIABLE) else "")
        )
    return ConfigError(f"{tool} cannot {verb} '{where}': Google Cloud Storage answered with error {code}")
