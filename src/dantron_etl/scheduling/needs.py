"""What a pipeline needs from the place it runs: the environment variables it reads, and the extras.

A pipeline file never holds a credential. It names the environment variable that does: a table
tool's ``connection``, a web tool's ``url_from`` and ``auth``, a header's ``env``. A scheduler that
runs the pipeline somewhere else must set each of those variables there. This module lists them,
by name only. It never reads a value, except to tell a SQLite connection from a Postgres one.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from ..spec import Pipeline

__all__ = [
    "AWS_VARIABLES",
    "NAMING_SETTINGS",
    "aws_profiles",
    "environment_names",
    "extras_needed",
]

#: The settings that hold the name of an environment variable, wherever they sit in a step's settings:
#: a web tool's ``url_from`` and its ``auth`` members, and the parts of a database ``connection``.
NAMING_SETTINGS = frozenset(
    {
        "url_from",
        "token_from",
        "username_from",
        "password_from",
        "client_id_from",
        "client_secret_from",
        "host_from",
        "port_from",
        "database_from",
        "user_from",
    }
)
#: A table tool's setting: the name of the variable holding the database address, or the address's parts.
CONNECTION = "connection"
#: A web tool's list of headers read from variables; each entry names its variable under ``ENV``.
HEADER_FROM, ENV = "header_from", "env"
#: An address in Amazon S3 starts with this.
S3_PREFIX = "s3://"
#: The variables AWS's own sign-in reads, which a step reaching an 's3://' address needs where it runs,
#: unless the machine has a role that gives it access.
AWS_VARIABLES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION")
#: Database addresses that need no extra package: SQLite.
_SQLITE_SCHEMES = ("sqlite:", "file:")


def environment_names(spec: Pipeline) -> tuple[str, ...]:
    """Every environment variable the pipeline's steps read, by name, sorted. Never a value.

    A step reaching an 's3://' address adds the AWS sign-in variables (:data:`AWS_VARIABLES`).
    """
    found: set[str] = set()
    remote = False
    for step in spec.steps:
        found.update(_named(step.config))
        remote = remote or any(_is_s3(text) for text in _texts(step.config))
    if remote:
        found.update(AWS_VARIABLES)
    return tuple(sorted(found))


def extras_needed(spec: Pipeline, environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The library's extras the pipeline needs installed, sorted: 'postgres' and 's3'.

    A ``connection`` written as parts is Postgres. A ``connection`` naming a variable is Postgres
    unless that variable, in ``environ`` (the process's own when left out), holds a SQLite address:
    a variable that is not set here may well be Postgres where the pipeline runs.
    """
    environ = os.environ if environ is None else environ
    extras: set[str] = set()
    for step in spec.steps:
        for connection in _connections(step.config):
            if isinstance(connection, Mapping):
                extras.add("postgres")
            elif isinstance(connection, str):
                held = environ.get(connection, "").strip().lower()
                if not held.startswith(_SQLITE_SCHEMES):
                    extras.add("postgres")
        if any(_is_s3(text) for text in _texts(step.config)):
            extras.add("s3")
    return tuple(sorted(extras))


def aws_profiles(spec: Pipeline) -> tuple[str, ...]:
    """The AWS profiles the pipeline's steps name with ``aws_profile``, sorted."""
    found = {
        value
        for step in spec.steps
        for key, value in _pairs(step.config)
        if key == "aws_profile" and isinstance(value, str) and value
    }
    return tuple(sorted(found))


def _named(config: Any) -> Iterator[str]:
    """The variable names one step's settings hold."""
    for key, value in _pairs(config):
        if key == CONNECTION and isinstance(value, str) and value:
            yield value
        elif key in NAMING_SETTINGS and isinstance(value, str) and value:
            yield value
        elif key == HEADER_FROM and isinstance(value, list | tuple):
            for entry in value:
                if isinstance(entry, Mapping) and isinstance(entry.get(ENV), str) and entry[ENV]:
                    yield entry[ENV]


def _connections(config: Any) -> Iterator[Any]:
    for key, value in _pairs(config):
        if key == CONNECTION:
            yield value


def _pairs(value: Any) -> Iterator[tuple[str, Any]]:
    """Every (key, value) in a step's settings, at any depth, in lists too."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key), item
            yield from _pairs(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _pairs(item)


def _texts(value: Any) -> Iterable[str]:
    """Every text in a step's settings, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _texts(item)


def _is_s3(text: str) -> bool:
    return text.strip().lower().startswith(S3_PREFIX)
