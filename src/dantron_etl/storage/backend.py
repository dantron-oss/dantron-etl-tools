"""What a storage service must do: the Backend protocol, and the two small records it deals in.

Why: docs/design/run-storage.md#one-storage-layer
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import IO, Any, Protocol

from ..config import ConfigField

__all__ = ["Address", "Backend", "StoredObject"]


@dataclass(frozen=True)
class Address:
    """One object's address, split: the scheme, the bucket (or container), and the key within it."""

    text: str
    scheme: str
    bucket: str
    key: str


@dataclass(frozen=True)
class StoredObject:
    """One object a listing found: its key, its size in bytes, and when it last changed, in UTC."""

    key: str
    size: int
    modified: datetime


class Backend(Protocol):
    """What a storage service must do for the file tools and for saved runs.

    Every method refuses a failure by name with a ConfigError: no such bucket, access refused, not
    signed in. ``tool`` is who is asking, as a refusal names it, such as 'read_csv' or 'The runs
    folder'. ``config`` holds the service's own settings, such as the profile to sign in with. A
    backend imports its service's library only inside a method, never at the top of its module.
    """

    #: The scheme before '://', such as 's3'.
    scheme: str
    #: How the service is named in a refusal, such as 'Amazon S3'.
    title: str

    def settings(self, writes: bool) -> Mapping[str, ConfigField]:
        """The step settings this service reads, such as the profile to sign in with."""
        ...

    def notes(self, writes: bool) -> tuple[str, ...]:
        """The lines a tool's help gives about this service: how to name a file there and sign in."""
        ...

    def field_help(self, writes: bool) -> Mapping[str, str]:
        """An example for each of this service's settings."""
        ...

    def check_settings(self, tool: str, config: Mapping[str, Any], used: bool) -> None:
        """Refuse settings that do not fit together, or that are given when no address uses them."""
        ...

    def size(self, tool: str, field: str, address: Address, config: Mapping[str, Any]) -> int | None:
        """The object's size in bytes, or None when there is no object at the address."""
        ...

    def fetch(self, tool: str, field: str, address: Address, config: Mapping[str, Any]) -> bytes:
        """The object's bytes."""
        ...

    def fetch_range(
        self, tool: str, field: str, address: Address, start: int, length: int, config: Mapping[str, Any]
    ) -> bytes:
        """``length`` bytes of the object from byte ``start``, or fewer where the object ends first."""
        ...

    def listing(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[StoredObject]:
        """Every object in the bucket whose key starts with ``prefix``."""
        ...

    def folders(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[str]:
        """The name of each folder directly under ``prefix`` (which ends in '/'), without the prefix or a '/'."""
        ...

    def upload(self, tool: str, address: Address, source: IO[bytes], config: Mapping[str, Any]) -> None:
        """Store what ``source`` holds, from its start, at the address."""
        ...

    def delete(self, tool: str, bucket: str, keys: Sequence[str], config: Mapping[str, Any]) -> None:
        """Remove the objects with these keys."""
        ...
