"""Azure Blob Storage, the storage behind an 'az://container/key' address. Azure's libraries are imported only when one is used.

A Data Lake Storage Gen2 account is reached the same way, through its blob address.

The address names the container, not the storage account. The account, and how to sign in to it,
come from the environment, in this order:

1. AZURE_STORAGE_CONNECTION_STRING: the account and its key or a shared access signature, in one
   text. Its value is a secret, so it lives in the environment, never in a file.
2. AZURE_STORAGE_ACCOUNT_URL, such as 'https://<account>.blob.core.windows.net', signed in as
   DefaultAzureCredential signs in: the machine's managed identity, or 'az login'.
3. AZURE_STORAGE_ACCOUNT_NAME: the same, with the account's usual address made from its name.

With none of them set, a step is refused, naming them.

Every error Azure gives becomes a refusal saying which error, the address, and what to do. Azure's
own message is never repeated: it can name accounts and identities.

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

CONNECTION_STRING: Final[str] = "AZURE_STORAGE_CONNECTION_STRING"
ACCOUNT_URL: Final[str] = "AZURE_STORAGE_ACCOUNT_URL"
ACCOUNT_NAME: Final[str] = "AZURE_STORAGE_ACCOUNT_NAME"
#: The variables that say which storage account, in the order they are read.
ACCOUNT_VARIABLES: Final[tuple[str, ...]] = (CONNECTION_STRING, ACCOUNT_URL, ACCOUNT_NAME)
#: Error codes meaning Azure did not accept the key, the signature or the token.
_NOT_ACCEPTED: Final[frozenset[str]] = frozenset(
    {"AuthenticationFailed", "InvalidAuthenticationInfo", "NoAuthenticationInformation", "InvalidAuthenticationScheme"}
)
#: Error codes meaning the sign-in was accepted but may not do this.
_DENIED: Final[frozenset[str]] = frozenset(
    {
        "AuthorizationFailure",
        "AuthorizationPermissionMismatch",
        "AuthorizationResourceTypeMismatch",
        "AuthorizationServiceMismatch",
        "AuthorizationSourceIPMismatch",
        "AuthorizationProtocolMismatch",
        "InsufficientAccountPermissions",
        "AccountIsDisabled",
        "KeyBasedAuthenticationNotPermitted",
    }
)
#: What a sign-in is asked for: a token for Azure Storage.
_SCOPE: Final[str] = "https://storage.azure.com/.default"
#: The blob a Data Lake account keeps for a folder carries this, set to 'true'. It is not a file.
_FOLDER_MARK: Final[str] = "hdi_isfolder"
#: The environment settings a client depends on: Azure's own, and the home folder 'az login' keeps its sign-in in.
_SETTINGS: Final[tuple[str, ...]] = ("AZURE_", "IDENTITY_ENDPOINT", "MSI_", "HOME", "USERPROFILE")
_CLIENTS: Final[dict[tuple[Any, ...], Any]] = {}
_CLIENTS_KEPT: Final[int] = 8
_CLIENTS_LOCK: Final = threading.Lock()


class AzureBlob:
    """The Azure Blob Storage backend: fetch, upload, list and delete blobs, in the account the environment names."""

    scheme = "az"
    title = "Azure Blob Storage"

    def settings(self, writes: bool) -> Mapping[str, ConfigField]:
        # The account and the sign-in come from the environment, so a step has nothing to set.
        return {}

    def field_help(self, writes: bool) -> Mapping[str, str]:
        return {}

    def notes(self, writes: bool) -> tuple[str, ...]:
        found = [
            "A path can be an address in Azure Blob Storage too, Data Lake Gen2 accounts included, such as "
            "'az://container/folder/file', and a pattern such as 'az://container/in/*.csv'. The storage account comes "
            f"from {CONNECTION_STRING} when it is set; otherwise from {ACCOUNT_URL} or {ACCOUNT_NAME}, signed in as "
            "the machine's managed identity or 'az login'. The 'azure' extra must be installed. A missing sign-in, a "
            "refused access, a missing container or a missing file stops the run, naming the address.",
        ]
        if writes:
            found.append(
                "Writing to an 'az://' address works as for 's3://': the same file is built, every check comes first, "
                "and the container's own access rules decide who may open it, so 'permissions: owner_only' is refused."
            )
        return tuple(found)

    def check_settings(self, tool: str, config: Mapping[str, Any], used: bool) -> None:
        """Nothing to check: this backend takes no step settings."""

    # -- reading -----------------------------------------------------------

    def size(self, tool: str, field: str, address: Any, config: Mapping[str, Any]) -> int | None:
        blob = _container(tool, address.text, address.bucket).get_blob_client(address.key)
        try:
            return int(blob.get_blob_properties().size)
        except Exception as error:  # noqa: BLE001 -- every Azure error is told by name below
            if _code(error) == "BlobNotFound":
                return None
            raise _refusal(tool, address.text, error, "read") from error

    def fetch(self, tool: str, field: str, address: Any, config: Mapping[str, Any]) -> bytes:
        blob = _container(tool, address.text, address.bucket).get_blob_client(address.key)
        try:
            return blob.download_blob().readall()
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, address.text, error, "read") from error

    def fetch_range(self, tool: str, field: str, address: Any, start: int, length: int, config: Mapping[str, Any]) -> bytes:
        if length <= 0:
            return b""
        blob = _container(tool, address.text, address.bucket).get_blob_client(address.key)
        try:
            return blob.download_blob(offset=start, length=length).readall()
        except Exception as error:  # noqa: BLE001
            if _code(error) == "InvalidRange":
                return b""  # the blob ends before ``start``
            raise _refusal(tool, address.text, error, "read") from error

    def listing(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[Any]:
        where = f"az://{bucket}/{prefix}"
        container = _container(tool, where, bucket)
        found = []
        try:
            for blob in container.list_blobs(name_starts_with=prefix or None, include=["metadata"]):
                if (blob.metadata or {}).get(_FOLDER_MARK, "").lower() == "true":
                    continue  # a Data Lake folder, not a file
                modified = blob.last_modified.astimezone(timezone.utc).replace(microsecond=0)
                found.append(StoredObject(key=blob.name, size=int(blob.size), modified=modified))
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, error, "list") from error
        return found

    def folders(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[str]:
        where = f"az://{bucket}/{prefix}"
        folder = _library(tool, "azure-storage-blob").BlobPrefix
        container = _container(tool, where, bucket)
        found = []
        try:
            for item in container.walk_blobs(name_starts_with=prefix or None, delimiter="/"):
                if isinstance(item, folder):
                    found.append(item.name[len(prefix):].rstrip("/"))
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, error, "list") from error
        return [name for name in found if name]

    # -- writing -----------------------------------------------------------

    def upload(self, tool: str, address: Any, source: IO[bytes], config: Mapping[str, Any]) -> None:
        # No access setting is ever sent: who may open the blob is the container's business, not the step's.
        blob = _container(tool, address.text, address.bucket).get_blob_client(address.key)
        try:
            blob.upload_blob(source, overwrite=True)
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, address.text, error, "write") from error

    def delete(self, tool: str, bucket: str, keys: Sequence[str], config: Mapping[str, Any]) -> None:
        container = _container(tool, f"az://{bucket}/{keys[0]}", bucket)
        for key in keys:
            try:
                container.delete_blob(key)
            except Exception as error:  # noqa: BLE001
                if _code(error) == "BlobNotFound":
                    continue  # already gone, as S3 counts it
                raise _refusal(tool, f"az://{bucket}/{key}", error, "remove") from error


def _library(tool: str, package: str) -> Any:
    """``package`` imported, or a refusal naming the extra that brings it."""
    try:
        if package == "azure-identity":
            from azure import identity

            return identity
        from azure.storage import blob

        return blob
    except ImportError as error:
        raise ConfigError(
            f"{tool} needs {package} to reach an 'az://' address, and this environment does not have it installed; "
            f"install the library's 'azure' extra (pip install '<this library>[azure]'), or install '{package}'"
        ) from error


def _container(tool: str, where: str, container: str) -> Any:
    return _client(tool, where).get_container_client(container)


def _client(tool: str, where: str) -> Any:
    """A client for the storage account the environment names, in the order the module's docstring gives.

    A client is made once for each set of Azure settings in the environment, then used again. A
    change to any of them makes a new one.
    """
    blob = _library(tool, "azure-storage-blob")
    key = tuple(sorted((name, value) for name, value in os.environ.items() if name.startswith(_SETTINGS)))
    with _CLIENTS_LOCK:
        found = _CLIENTS.get(key)
        if found is not None:
            return found
        connection = os.environ.get(CONNECTION_STRING, "").strip()
        url = os.environ.get(ACCOUNT_URL, "").strip()
        name = os.environ.get(ACCOUNT_NAME, "").strip()
        if connection:
            try:
                client = blob.BlobServiceClient.from_connection_string(connection)
            except Exception as error:  # noqa: BLE001 -- the text is a secret, so it is never repeated
                raise ConfigError(
                    f"{tool} cannot reach '{where}': {CONNECTION_STRING} does not hold a connection string Azure can "
                    f"read ({type(error).__name__}). Copy it again from the storage account's 'Access keys' page"
                ) from error
        elif url or name:
            identity = _library(tool, "azure-identity")
            address = url or f"https://{name}.blob.core.windows.net"
            try:
                credential = identity.DefaultAzureCredential()
                # Signed in first, once: Azure's own client would try a failed sign-in again for a minute or more.
                # The credential keeps the token, and renews it, for the requests that follow.
                credential.get_token(_SCOPE)
                client = blob.BlobServiceClient(address, credential=credential)
            except Exception as error:  # noqa: BLE001
                raise _refusal(tool, where, error, "reach") from error
        else:
            raise ConfigError(
                f"{tool} cannot reach '{where}': nothing says which Azure storage account it is in. Set "
                f"{ACCOUNT_NAME} to the account's name and sign in with 'az login' (on Azure, the machine's managed "
                f"identity signs in by itself), or set {CONNECTION_STRING}"
            )
        if len(_CLIENTS) >= _CLIENTS_KEPT:
            del _CLIENTS[next(iter(_CLIENTS))]
        _CLIENTS[key] = client
        return client


def _code(error: BaseException) -> str:
    """The error code Azure answered with, or the name of the error when it never answered."""
    code = getattr(error, "error_code", None)
    if code:
        return str(getattr(code, "value", code))
    return type(error).__name__


def _account() -> str:
    """Which variable named the account, as a refusal says it."""
    return next((name for name in ACCOUNT_VARIABLES if os.environ.get(name, "").strip()), ACCOUNT_NAME)


def _refusal(tool: str, where: str, error: BaseException, verb: str) -> ConfigError:
    """The refusal for an Azure error: which error, the address, and what to do. Never Azure's own words."""
    code = _code(error)
    names = {kind.__name__ for kind in type(error).__mro__}
    status = getattr(error, "status_code", None)
    if "CredentialUnavailableError" in names:
        return ConfigError(
            f"{tool} cannot {verb} '{where}': it found no Azure sign-in ({code}). Run 'az login', give the machine a "
            f"managed identity, or set {CONNECTION_STRING}"
        )
    if code in _NOT_ACCEPTED or (code == "ClientAuthenticationError" and "ClientAuthenticationError" in names):
        return ConfigError(
            f"{tool} cannot {verb} '{where}': Azure did not accept the sign-in, or it has expired ({code}). Run 'az "
            f"login' again, or check the key or signature in {_account()}"
        )
    if code in _DENIED or status == 403:
        return ConfigError(
            f"{tool} cannot {verb} '{where}': Azure refused access ({code}). The sign-in {_account()} gives may not "
            f"{verb} there; ask whoever looks after the storage account for access"
        )
    if code == "ContainerNotFound":
        return ConfigError(
            f"{tool} cannot {verb} '{where}': there is no such container in the storage account {_account()} names "
            f"({code}). Check the address and the account"
        )
    if code in {"BlobNotFound", "PathNotFound"}:
        return ConfigError(f"{tool} found no file at '{where}'")
    if names & {"ServiceRequestError", "ServiceResponseError", "ServiceRequestTimeoutError", "ServiceResponseTimeoutError"}:
        return ConfigError(
            f"{tool} cannot {verb} '{where}': it could not reach Azure Storage ({code}). Check the network, and the "
            f"account {_account()} names"
        )
    return ConfigError(f"{tool} cannot {verb} '{where}': Azure Storage answered with error {code}")
