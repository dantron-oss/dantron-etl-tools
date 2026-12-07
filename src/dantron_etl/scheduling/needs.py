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
    "AZURE_VARIABLES",
    "GOOGLE_VARIABLES",
    "NAMING_SETTINGS",
    "STORAGE_NEEDS",
    "aws_profiles",
    "environment_names",
    "extras_needed",
    "named_variables",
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
#: The variable Google's sign-in reads for a key file, which a step reaching a 'gs://' address needs where
#: it runs, unless the machine has a service account of its own.
GOOGLE_VARIABLES = ("GOOGLE_APPLICATION_CREDENTIALS",)
#: The variable naming the Azure storage account and its key, which a step reaching an 'az://' address
#: needs where it runs, unless the machine signs in with a managed identity (then AZURE_STORAGE_ACCOUNT_NAME).
AZURE_VARIABLES = ("AZURE_STORAGE_CONNECTION_STRING",)
#: For each kind of address: the extra its library comes in, and the variables its sign-in reads.
STORAGE_NEEDS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    S3_PREFIX: ("s3", AWS_VARIABLES),
    "gs://": ("gcs", GOOGLE_VARIABLES),
    "az://": ("azure", AZURE_VARIABLES),
}
#: Database addresses that need no extra package: SQLite.
_SQLITE_SCHEMES = ("sqlite:", "file:")


def environment_names(spec: Pipeline, runs_store: str | None = None) -> tuple[str, ...]:
    """Every environment variable the pipeline's steps read, by name, sorted. Never a value.

    An address in storage, in a step or in ``runs_store`` (where the project keeps its runs), adds
    the variables that storage's sign-in reads (:data:`STORAGE_NEEDS`).
    """
    found = set(named_variables(step.config for step in spec.steps))
    for prefix in _storage_used(spec, runs_store):
        found.update(STORAGE_NEEDS[prefix][1])
    return tuple(sorted(found))


def named_variables(configs: Iterable[Any]) -> tuple[str, ...]:
    """The environment variables that steps' settings name, sorted: the settings in :data:`NAMING_SETTINGS`,
    a ``connection`` and a ``header_from`` entry's ``env``. Never a value.

    Each item of ``configs`` is one step's settings, loaded or as written in the file. The variables a
    storage address's sign-in reads are not among them: :func:`environment_names` adds those.
    """
    found: set[str] = set()
    for config in configs:
        found.update(_named(config))
    return tuple(sorted(found))


def extras_needed(
    spec: Pipeline, environ: Mapping[str, str] | None = None, runs_store: str | None = None
) -> tuple[str, ...]:
    """The library's extras the pipeline needs installed, sorted: 'postgres', and 's3', 'gcs' or 'azure'.

    A ``connection`` written as parts is Postgres. A ``connection`` naming a variable is Postgres
    unless that variable, in ``environ`` (the process's own when left out), holds a SQLite address:
    a variable that is not set here may well be Postgres where the pipeline runs. An address in
    storage, in a step or in ``runs_store`` (where the project keeps its runs), adds that storage's extra.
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
    extras.update(STORAGE_NEEDS[prefix][0] for prefix in _storage_used(spec, runs_store))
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


def _storage_used(spec: Pipeline, runs_store: str | None) -> set[str]:
    """The start of each kind of storage address the steps' settings or ``runs_store`` hold, such as 'gs://'."""
    texts = [text for step in spec.steps for text in _texts(step.config)]
    if runs_store:
        texts.append(runs_store)
    found = set()
    for text in texts:
        start = text.strip().lower()
        found.update(prefix for prefix in STORAGE_NEEDS if start.startswith(prefix))
    return found
