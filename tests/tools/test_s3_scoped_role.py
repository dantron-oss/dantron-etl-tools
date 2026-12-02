"""S3 for an account kept to one folder of a bucket.

Such an account may list, read and write under its own prefix only. S3 then answers a question about
a missing object with 'access denied', and the bucket check needs listing the whole bucket. The
existence check must still tell a new file from a forbidden one, by listing the key itself.

The rules pinned here, each with its mirror:

- A new file under the account's folder is written; an existing one is found by listing, so without
  'overwrite' it is refused and with it replaced.
- A file outside the folder, where listing is refused too, is refused naming access.
- A file under the folder is read.
- The list of what a real run will write shows an S3 address as written, not as a local path.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")
from botocore.exceptions import ClientError  # noqa: E402

from dantron_etl import load_pipeline  # noqa: E402
from dantron_etl.authoring import ConfigError, Ports, run_tool  # noqa: E402
from dantron_etl.tools import _s3  # noqa: E402
from dantron_etl.tools.read_csv import ReadCsv  # noqa: E402
from dantron_etl.tools.write_csv import WriteCsv  # noqa: E402
from dantron_etl.viewer.runs import writes  # noqa: E402

BUCKET = "example-bucket"
FOLDER = "team/"
ROWS = pl.DataFrame({"region": ["North"], "amount": [1.5]})


def denied(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, operation)


class KeptToOneFolder:
    """An S3 client as an account allowed only under FOLDER sees it: no head requests, listing only there."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def head_object(self, **_: Any) -> Any:
        raise denied("HeadObject")

    def head_bucket(self, **_: Any) -> Any:
        raise denied("HeadBucket")

    def list_objects_v2(self, **request: Any) -> Any:
        if not request.get("Prefix", "").startswith(FOLDER):
            raise denied("ListObjectsV2")
        return self.client.list_objects_v2(**request)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)


@pytest.fixture
def scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        monkeypatch.setattr(_s3, "_client", lambda *_: KeptToOneFolder(client))
        yield client


def address(key: str) -> str:
    return f"s3://{BUCKET}/{key}"


def write(key: str, **config: Any) -> list[tuple[str, str]]:
    return run_tool(WriteCsv(), Ports({"rows": ROWS}), {"path": address(key), **config})["written"].rows()


def test_a_new_file_in_the_folder_is_written(scoped: Any) -> None:
    assert write("team/_staging/rt.csv") == [(address("team/_staging/rt.csv"), "written")]
    assert scoped.get_object(Bucket=BUCKET, Key="team/_staging/rt.csv")["Body"].read() == b"region,amount\nNorth,1.5\n"


def test_an_existing_file_is_found_by_listing_refused_without_overwrite_and_replaced_with_it(scoped: Any) -> None:
    scoped.put_object(Bucket=BUCKET, Key="team/rt.csv", Body=b"old")
    scoped.put_object(Bucket=BUCKET, Key="team/rt.csv.bak", Body=b"other")
    with pytest.raises(ConfigError, match="overwrite"):
        write("team/rt.csv")
    assert write("team/rt.csv", overwrite=True) == [(address("team/rt.csv"), "written")]


def test_a_file_with_a_longer_name_beside_it_is_not_taken_for_it(scoped: Any) -> None:
    scoped.put_object(Bucket=BUCKET, Key="team/rt.csv.bak", Body=b"other")
    assert write("team/rt.csv") == [(address("team/rt.csv"), "written")]


def test_outside_the_folder_it_is_refused_naming_access(scoped: Any) -> None:
    with pytest.raises(ConfigError, match="refused access"):
        write("elsewhere/rt.csv")


def test_a_file_in_the_folder_is_read(scoped: Any) -> None:
    scoped.put_object(Bucket=BUCKET, Key="team/in.csv", Body=b"region,amount\nSouth,2.5\n")
    rows = run_tool(ReadCsv(), Ports({}), {"path": address("team/in.csv")})["rows"]
    assert rows.rows() == [("South", 2.5)]


def test_the_run_list_shows_an_s3_address_as_written(tmp_path: Path) -> None:
    flow = load_pipeline(
        {
            "name": "a flow",
            "steps": [
                {"id": "read", "tool": "read_csv", "config": {"path": "in.csv"}},
                {"id": "w", "tool": "write_csv", "config": {"path": address("team/out.csv")}, "inputs": {"rows": "read.rows"}},
            ],
        }
    )
    (found,) = writes(flow, tmp_path)
    assert found.target == address("team/out.csv")
