"""Amazon S3, the storage behind an 's3://bucket/key' address. boto3 is imported only when one is used.

The sign-in is the one the AWS command line uses: the profile named in 'aws_profile', or, left
out, the usual chain (AWS_PROFILE, then the others boto3 looks at), SSO included. A pipeline file
never holds a key. The region comes from the profile, or from AWS_REGION.

An S3-compatible store (MinIO, Cloudflare R2, Backblaze B2, Wasabi, DigitalOcean Spaces) is reached
the same way: boto3 sends every request to the address in AWS_ENDPOINT_URL_S3, or AWS_ENDPOINT_URL,
when one is set, or to the 'endpoint_url' in the profile.

Every error AWS gives becomes a refusal saying which error, the address, and what to do. AWS's
own message is never repeated: it can name accounts and roles.

Why: docs/design/tools.md#files-in-cloud-storage
"""

import os
import threading
from collections.abc import Mapping, Sequence
from datetime import timezone
from typing import IO, Any, Final

from ..config import ConfigField
from ..errors import ConfigError
from .backend import StoredObject

AWS_PROFILE: Final[str] = "aws_profile"
S3_ENCRYPTION: Final[str] = "s3_encryption"
S3_KMS_KEY_ID: Final[str] = "s3_kms_key_id"
KMS: Final[str] = "aws:kms"
AES256: Final[str] = "AES256"

#: Error codes meaning the sign-in has run out.
_EXPIRED: Final[frozenset[str]] = frozenset({"ExpiredToken", "ExpiredTokenException", "RequestExpired", "TokenRefreshRequired"})
#: Error codes meaning AWS did not accept the sign-in at all.
_NOT_ACCEPTED: Final[frozenset[str]] = frozenset(
    {"InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidToken", "UnrecognizedClientException", "InvalidClientTokenId"}
)
_DENIED: Final[frozenset[str]] = frozenset({"AccessDenied", "403", "Forbidden", "AllAccessDisabled", "AccountProblem"})
_MISSING: Final[frozenset[str]] = frozenset({"NoSuchKey", "404", "NotFound"})
#: The most keys one delete request may name.
_DELETE_BATCH: Final[int] = 1000
#: The environment settings a client depends on: AWS's own, and the home folder its files are found from.
_SETTINGS: Final[tuple[str, ...]] = ("AWS_", "HOME", "USERPROFILE")
#: Each client made so far, by its profile and those settings. At most _CLIENTS_KEPT are kept.
_CLIENTS: Final[dict[tuple[Any, ...], Any]] = {}
_CLIENTS_KEPT: Final[int] = 8
_CLIENTS_LOCK: Final = threading.Lock()


class S3:
    """The S3 backend: fetch, upload, list and delete objects, signed in through an AWS profile."""

    scheme = "s3"
    title = "Amazon S3"

    def settings(self, writes: bool) -> Mapping[str, ConfigField]:
        found = {
            AWS_PROFILE: ConfigField(
                type="string",
                description="With an 's3://' address: the AWS profile to sign in with, as set up for the AWS command "
                "line. Left out, AWS_PROFILE or AWS's usual sign-in is used.",
                non_empty=True,
            ),
        }
        if writes:
            found[S3_ENCRYPTION] = ConfigField(
                type="string",
                description="With an 's3://' address: how S3 encrypts each file it stores, 'aws:kms' or 'AES256'. "
                "Left out, the bucket's own default applies.",
                enum=(KMS, AES256),
            )
            found[S3_KMS_KEY_ID] = ConfigField(
                type="string",
                description="With 's3_encryption: aws:kms': the KMS key to encrypt with. Left out, the bucket's or "
                "the account's default KMS key.",
                non_empty=True,
            )
        return found

    def field_help(self, writes: bool) -> Mapping[str, str]:
        found = {AWS_PROFILE: "For example 'reporting', the profile you sign in with by 'aws sso login --profile reporting'."}
        if writes:
            found[S3_ENCRYPTION] = "For example 'aws:kms', where the bucket's policy asks for KMS encryption."
            found[S3_KMS_KEY_ID] = "For example 'alias/reporting-key', or the key's ARN."
        return found

    def notes(self, writes: bool) -> tuple[str, ...]:
        found = [
            "A path can be an address in Amazon S3, such as 's3://bucket/folder/file'. A pattern can be too, such "
            "as 's3://bucket/in/*.csv'. The file is fetched and read exactly as a file on this computer would be.",
            "S3 signs in as the AWS command line does. Run 'aws sso login --profile <name>', and name the profile in "
            "'aws_profile'. Left out, AWS_PROFILE or AWS's usual sign-in is used. The region comes from the profile "
            "or AWS_REGION. A pipeline file never holds a key.",
            "An expired sign-in, a refused access, a missing bucket or a missing file stops the run, naming the "
            "address and what to do.",
        ]
        if writes:
            found += [
                "Writing to an 's3://' address builds the same file a local write makes, byte for byte, then uploads "
                "it. Every check comes first: an object already there needs 'overwrite', 'clear_matching_files' "
                "removes the matching objects, and nothing is uploaded until every check has passed.",
                "No ACL is set on an upload: the bucket's own policy decides who may open the file. 'permissions: "
                "owner_only' is refused with an 's3://' address for that reason.",
                "'s3_encryption' sets how S3 encrypts each file: 'aws:kms', with 's3_kms_key_id' to name a key, or "
                "'AES256'. Left out, the bucket's own default applies. A bucket that insists on KMS refuses AES256.",
            ]
        return tuple(found)

    def check_settings(self, tool: str, config: Mapping[str, Any], used: bool) -> None:
        for name in (AWS_PROFILE, S3_ENCRYPTION, S3_KMS_KEY_ID):
            if not used and config.get(name) is not None:
                raise ConfigError(
                    f"{tool} was given '{name}' {config[name]!r}, but no path in this step is an 's3://' address, so "
                    f"it would do nothing. Leave '{name}' out, or name the file by its 's3://' address"
                )
        if config.get(S3_KMS_KEY_ID) is not None and config.get(S3_ENCRYPTION) != KMS:
            raise ConfigError(
                f"{tool} was given '{S3_KMS_KEY_ID}' without '{S3_ENCRYPTION}: {KMS}'; a KMS key is used only when S3 "
                f"encrypts with KMS. Add '{S3_ENCRYPTION}: {KMS}', or leave '{S3_KMS_KEY_ID}' out"
            )

    # -- reading -----------------------------------------------------------

    def size(self, tool: str, field: str, address: Any, config: Mapping[str, Any]) -> int | None:
        client = _client(tool, address.text, config)
        try:
            return int(client.head_object(Bucket=address.bucket, Key=address.key)["ContentLength"])
        except Exception as error:  # noqa: BLE001 -- every AWS error is told by name below
            if _code(error) not in _MISSING and _code(error) not in _DENIED:
                raise _refusal(tool, address.text, config, error, "read") from error
            first = error
        # S3 answers a missing key with 'access denied' when the account may list only part of the bucket,
        # and the bucket check needs listing the whole bucket. Listing the key itself needs only the part
        # it is in, so it tells a missing file from a missing bucket for an account kept to one prefix.
        # Why: docs/design/tools.md#files-in-cloud-storage
        try:
            answer = client.list_objects_v2(Bucket=address.bucket, Prefix=address.key, MaxKeys=1)
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, address.text, config, error, "read", bucket=True) from first
        # Keys come in order, so the key itself, if there, is the first that starts with it.
        for item in answer.get("Contents", ()):
            if item["Key"] == address.key:
                return int(item["Size"])
        return None

    def fetch(self, tool: str, field: str, address: Any, config: Mapping[str, Any]) -> bytes:
        client = _client(tool, address.text, config)
        try:
            return client.get_object(Bucket=address.bucket, Key=address.key)["Body"].read()
        except Exception as error:  # noqa: BLE001
            if _code(error) in _MISSING:
                raise ConfigError(f"{tool} found no file at '{address.text}'") from error
            raise _refusal(tool, address.text, config, error, "read") from error

    def fetch_range(self, tool: str, field: str, address: Any, start: int, length: int, config: Mapping[str, Any]) -> bytes:
        if length <= 0:
            return b""
        client = _client(tool, address.text, config)
        try:
            answer = client.get_object(Bucket=address.bucket, Key=address.key, Range=f"bytes={start}-{start + length - 1}")
            return answer["Body"].read()
        except Exception as error:  # noqa: BLE001
            if _code(error) == "InvalidRange":
                return b""  # the object ends before ``start``
            if _code(error) in _MISSING:
                raise ConfigError(f"{tool} found no file at '{address.text}'") from error
            raise _refusal(tool, address.text, config, error, "read") from error

    def listing(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[Any]:
        where = f"s3://{bucket}/{prefix}"
        client = _client(tool, where, config)
        found = []
        try:
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
                for item in page.get("Contents", ()):
                    modified = item["LastModified"].astimezone(timezone.utc).replace(microsecond=0)
                    found.append(StoredObject(key=item["Key"], size=int(item["Size"]), modified=modified))
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, config, error, "list", bucket=True) from error
        return found

    def folders(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[str]:
        where = f"s3://{bucket}/{prefix}"
        client = _client(tool, where, config)
        found = []
        try:
            pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix, Delimiter="/")
            for page in pages:
                for item in page.get("CommonPrefixes", ()):
                    found.append(item["Prefix"][len(prefix):].rstrip("/"))
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, config, error, "list", bucket=True) from error
        return [name for name in found if name]

    # -- writing -----------------------------------------------------------

    def upload(self, tool: str, address: Any, source: IO[bytes], config: Mapping[str, Any]) -> None:
        # No ACL is ever sent: who may open the object is the bucket's policy, not the step's.
        extra: dict[str, str] = {}
        if config.get(S3_ENCRYPTION) is not None:
            extra["ServerSideEncryption"] = config[S3_ENCRYPTION]
        if config.get(S3_KMS_KEY_ID) is not None:
            extra["SSEKMSKeyId"] = config[S3_KMS_KEY_ID]
        client = _client(tool, address.text, config)
        try:
            client.upload_fileobj(source, address.bucket, address.key, ExtraArgs=extra or None)
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, address.text, config, error, "write") from error

    def delete(self, tool: str, bucket: str, keys: Sequence[str], config: Mapping[str, Any]) -> None:
        where = f"s3://{bucket}/{keys[0]}"
        client = _client(tool, where, config)
        for start in range(0, len(keys), _DELETE_BATCH):
            batch = [{"Key": key} for key in keys[start:start + _DELETE_BATCH]]
            try:
                answer = client.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
            except Exception as error:  # noqa: BLE001
                raise _refusal(tool, where, config, error, "remove") from error
            failed = answer.get("Errors") or []
            if failed:
                raise ConfigError(
                    f"{tool} could not remove 's3://{bucket}/{failed[0].get('Key')}' ({failed[0].get('Code')}); "
                    f"{len(failed)} object(s) were not removed. Check the account may delete objects in the bucket"
                )


def _boto3(tool: str) -> Any:
    try:
        import boto3
    except ImportError as error:
        raise ConfigError(
            f"{tool} needs boto3 to reach an 's3://' address, and this environment does not have it installed; "
            f"install the library's 's3' extra (pip install '<this library>[s3]'), or install 'boto3'"
        ) from error
    return boto3


def _client(tool: str, where: str, config: Mapping[str, Any]) -> Any:
    """An S3 client signed in as the step says: its profile, or AWS's usual sign-in.

    A client is made once for each profile and each set of AWS settings in the environment, then used
    again: making one reads AWS's data files and takes about a tenth of a second, and a run kept in S3
    uploads hundreds of files. A client renews a sign-in that renews, such as SSO, by itself; a change
    to any AWS_ setting, or to the home folder its files are found from, makes a new one.
    """
    boto3 = _boto3(tool)
    profile = config.get(AWS_PROFILE)
    key = (profile, tuple(sorted((name, value) for name, value in os.environ.items() if name.startswith(_SETTINGS))))
    with _CLIENTS_LOCK:
        found = _CLIENTS.get(key)
        if found is not None:
            return found
        try:
            session = boto3.Session(profile_name=profile)
            region = session.region_name or os.environ.get("AWS_REGION") or None
            client = session.client("s3", region_name=region)
        except Exception as error:  # noqa: BLE001
            raise _refusal(tool, where, config, error, "reach") from error
        if len(_CLIENTS) >= _CLIENTS_KEPT:
            del _CLIENTS[next(iter(_CLIENTS))]
        _CLIENTS[key] = client
        return client


def _code(error: BaseException) -> str:
    """The error code AWS answered with, or the name of the error when it never answered."""
    response = getattr(error, "response", None)
    if isinstance(response, Mapping):
        code = response.get("Error", {}).get("Code")
        if code:
            return str(code)
    return type(error).__name__


def _sign_in(config: Mapping[str, Any]) -> str:
    profile = config.get(AWS_PROFILE) or os.environ.get("AWS_PROFILE")
    return f"aws sso login --profile {profile}" if profile else "aws sso login"


def _refusal(tool: str, where: str, config: Mapping[str, Any], error: BaseException, verb: str, *, bucket: bool = False) -> ConfigError:
    """The refusal for an AWS error: which error, the address, and what to do. Never AWS's own words."""
    code = _code(error)
    profile = config.get(AWS_PROFILE)
    named = f"AWS profile '{profile}'" if profile else "the AWS sign-in"
    if code == "ProfileNotFound":
        return ConfigError(
            f"{tool} cannot reach '{where}': there is no AWS profile named '{profile or os.environ.get('AWS_PROFILE')}' "
            f"set up on this computer. Check 'aws_profile', or set the profile up with 'aws configure sso'"
        )
    if code == "NoCredentialsError":
        return ConfigError(
            f"{tool} cannot {verb} '{where}': it found no AWS sign-in. Sign in with '{_sign_in(config)}', and name the "
            f"profile in 'aws_profile' or in AWS_PROFILE"
        )
    if code in _EXPIRED or code in {"SSOTokenLoadError", "UnauthorizedSSOTokenError", "TokenRetrievalError", "SSOError"}:
        return ConfigError(
            f"{tool} cannot {verb} '{where}': {named} has expired or was never made ({code}). Run "
            f"'{_sign_in(config)}', then run the flow again"
        )
    if code in _NOT_ACCEPTED:
        return ConfigError(
            f"{tool} cannot {verb} '{where}': AWS did not accept {named} ({code}). Sign in again with "
            f"'{_sign_in(config)}', or check which profile the step uses"
        )
    if code in _DENIED:
        return ConfigError(
            f"{tool} cannot {verb} '{where}': AWS refused access ({code}). The account {named} signs in as may not "
            f"{verb} there; ask whoever looks after the bucket for access, or use another profile"
        )
    if code == "NoSuchBucket" or (bucket and code in _MISSING):
        return ConfigError(f"{tool} cannot {verb} '{where}': there is no such bucket ({code}). Check the address")
    if code in _MISSING:
        return ConfigError(f"{tool} found no file at '{where}'")
    if code in {"EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError"}:
        return ConfigError(f"{tool} cannot {verb} '{where}': it could not reach S3 ({code}). Check the network and the region")
    return ConfigError(f"{tool} cannot {verb} '{where}': S3 answered with error {code}")
