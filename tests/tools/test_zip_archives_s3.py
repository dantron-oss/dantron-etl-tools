"""A file inside a zip archive kept in S3, 's3://bucket/sent/2026-03.zip!ledger.csv', is read as one on disk.

Every test runs against moto's stand-in for S3, in memory; none reaches AWS. The rules pinned here,
each with its mirror:

- read_csv and read_excel read a file inside an archive in S3 to the same frame as the same archive on
  disk, at the archive's top or in a folder inside it.
- A pattern over archives in S3 reads every matching file inside each, in name order, and file_column
  names the archive and the path inside. A pattern matching no archive is refused, saying so.
- A missing archive in S3 is refused naming its address; a missing file inside lists what is there.
- list_files lists the files inside archives in S3, the path as written.
"""

import io
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import xlsxwriter
from polars.testing import assert_frame_equal

boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")

from dantron_etl.authoring import ConfigError, Ports, run_tool  # noqa: E402
from dantron_etl.registry import get_tool  # noqa: E402

BUCKET = "example-bucket"
CSV = b"account,amount\n4000,1234.56\n1000,-1234.56\n"


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """An empty bucket in moto's S3, with every AWS setting of this machine out of reach."""
    config = tmp_path / "aws_config"
    config.write_bytes(b"[profile reporting]\nregion = us-east-1\n")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no_credentials"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("HOME", str(tmp_path))
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def packed(members: dict[str, bytes]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return data.getvalue()


def put(client: Any, key: str, data: bytes) -> None:
    client.put_object(Bucket=BUCKET, Key=key, Body=data)


def run(tool: str, inputs: Ports | None = None, **config: Any) -> Ports:
    return run_tool(get_tool(tool), inputs or Ports({}), config)


@pytest.mark.parametrize("inside", ["ledger.csv", "reports/ledger.csv"])
def test_read_csv_reads_a_file_inside_an_archive_in_s3_as_on_disk(aws: Any, tmp_path: Path, inside: str) -> None:
    data = packed({inside: CSV})
    put(aws, "sent/2026-03.zip", data)
    (tmp_path / "2026-03.zip").write_bytes(data)
    from_s3 = run("read_csv", path=f"s3://{BUCKET}/sent/2026-03.zip!{inside}")["rows"]
    assert_frame_equal(from_s3, run("read_csv", path=f"{tmp_path / '2026-03.zip'}!{inside}")["rows"])
    assert from_s3.height == 2


def test_read_excel_reads_a_workbook_inside_an_archive_in_s3(aws: Any) -> None:
    book = io.BytesIO()
    with xlsxwriter.Workbook(book, {"in_memory": True}) as workbook:
        workbook.add_worksheet("Ledger").write_row(0, 0, ["account"])
    put(aws, "sent/2026-03.zip", packed({"ledger.xlsx": book.getvalue()}))
    rows = run("read_excel", path=f"s3://{BUCKET}/sent/2026-03.zip!ledger.xlsx", sheet="Ledger")["rows"]
    assert rows.columns == ["account"]


def test_a_pattern_reads_every_matching_file_in_every_archive(aws: Any) -> None:
    put(aws, "sent/2026-01.zip", packed({"ledger.csv": CSV, "notes.txt": b"x"}))
    put(aws, "sent/2026-02.zip", packed({"ledger.csv": CSV}))
    out = run("read_csv", paths_matching=f"s3://{BUCKET}/sent/*.zip!*.csv", file_column="file")
    assert out["rows"]["file"].unique(maintain_order=True).to_list() == ["2026-01.zip!ledger.csv", "2026-02.zip!ledger.csv"]
    assert [read.name for read in out.files_read] == ["2026-01.zip!ledger.csv", "2026-02.zip!ledger.csv"]


def test_a_pattern_matching_no_archive_is_refused(aws: Any) -> None:
    put(aws, "sent/2026-01.zip", packed({"ledger.csv": CSV}))
    with pytest.raises(ConfigError, match="found no archive matching"):
        run("read_csv", paths_matching=f"s3://{BUCKET}/other/*.zip!*.csv", file_column="file")


def test_a_missing_archive_and_a_missing_file_inside_are_refused_by_name(aws: Any) -> None:
    with pytest.raises(ConfigError, match="2026-03.zip"):
        run("read_csv", path=f"s3://{BUCKET}/sent/2026-03.zip!ledger.csv")
    put(aws, "sent/2026-03.zip", packed({"ledger.csv": CSV}))
    with pytest.raises(ConfigError, match="found no file 'other.csv' inside the archive .* It holds 'ledger.csv'"):
        run("read_csv", path=f"s3://{BUCKET}/sent/2026-03.zip!other.csv")


def test_list_files_lists_files_inside_archives_in_s3(aws: Any) -> None:
    put(aws, "sent/2026-01.zip", packed({"ledger.csv": CSV, "reports/": b"", "reports/b.csv": b"a\n"}))
    rows = run("list_files", paths_matching=f"s3://{BUCKET}/sent/*.zip!**/*.csv")["rows"]
    assert rows.select("path", "folder", "bytes").rows() == [
        (f"s3://{BUCKET}/sent/2026-01.zip!ledger.csv", "2026-01.zip", len(CSV)),
        (f"s3://{BUCKET}/sent/2026-01.zip!reports/b.csv", "2026-01.zip!reports", 2),
    ]
