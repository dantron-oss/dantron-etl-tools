"""Storage that lasts, named by an address such as 's3://bucket/folder/file.csv'.

The part before '://' says which service, and each service is a backend. The file tools read and
write through it, and so do saved runs when a project keeps them in storage. Amazon S3 ('s3://'),
Google Cloud Storage ('gs://') and Azure Blob Storage ('az://') are built in. A backend is added by writing a class that does what :class:`Backend` asks and passing one
to :func:`register_backend`; every file tool and the runs folder then take its addresses.

Nothing here imports a service's own library. A backend imports it inside the method that needs it.

Why: docs/design/run-storage.md#one-storage-layer
"""

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from .azure_blob import AzureBlob
from .backend import Address, Backend, StoredObject
from .gcs import GoogleCloudStorage
from .s3 import S3

__all__ = [
    "STORAGE_SCHEME",
    "Address",
    "Backend",
    "StoredObject",
    "backend_for",
    "is_remote",
    "register_backend",
    "storage_backends",
    "supported_addresses",
]

#: A scheme of two letters or more, then '://'. One letter is a Windows drive, as in 'C://data'.
STORAGE_SCHEME: Final[re.Pattern[str]] = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+)://")

#: Each storage service, by its scheme.
_BACKENDS: Final[dict[str, Backend]] = {}


def register_backend(backend: Backend) -> None:
    """Add a storage service, so its addresses are served. A second backend for one scheme replaces the first."""
    _BACKENDS[backend.scheme.lower()] = backend


def storage_backends() -> Mapping[str, Backend]:
    """Every storage service, by its scheme, in the order they were added."""
    return MappingProxyType(_BACKENDS)


def backend_for(scheme: str) -> Backend | None:
    """The backend that serves ``scheme`` (such as 's3'), or None when none does."""
    return _BACKENDS.get(scheme.lower())


def supported_addresses() -> str:
    """The addresses that can be served, as a refusal lists them: "'s3://' (Amazon S3)"."""
    return ", ".join(f"'{scheme}://' ({backend.title})" for scheme, backend in _BACKENDS.items())


def is_remote(path: object) -> bool:
    """Whether ``path`` is an address in a storage service, such as 's3://bucket/key', rather than a file here."""
    return isinstance(path, str) and STORAGE_SCHEME.match(path) is not None


register_backend(S3())
register_backend(GoogleCloudStorage())
register_backend(AzureBlob())
