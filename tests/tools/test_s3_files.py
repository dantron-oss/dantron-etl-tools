"""The file tools read and write an 's3://bucket/key' address as they read and write a local file.

Every test runs against moto's stand-in for S3, in memory. None of them reaches AWS: the fixture
points the AWS settings at empty files, so no profile or key of the machine is read.

The rules pinned here, each with its mirror:

- An address is told from a local path by its scheme; a one-letter scheme is a Windows drive. A
  scheme no backend serves, such as 'ftp://', is refused, naming the supported addresses. An address
  with no bucket, no file name, or a wildcard in the bucket is refused.
- Checking a step's settings never reaches the network, and never needs boto3.
- 'aws_profile', 's3_encryption' and 's3_kms_key_id' are refused when no path in the step is an
  's3://' address; accepted when one is. 's3_kms_key_id' needs 's3_encryption: aws:kms'.
  'permissions: owner_only' is refused with an 's3://' path, and accepted with a local one.
- A relative local path is joined to the run's folder; an address is left as written.
- read_csv, read_excel and read_json read an object to the same rows as the same bytes on disk. A missing
  object, a missing bucket and an empty object are refused, naming the address, never a temporary
  copy. A pattern reads the matching objects in name order; '*' stays within one folder; none
  matching is refused; a lock file beside them is refused.
- list_files lists objects as files: '*' within a folder, '**' across, the path as written.
- A write to S3 uploads exactly the bytes a local write makes: write_csv, write_excel (with a
  template fetched from S3 too) and write_pdf.
- An object already at the path is refused without 'overwrite' and replaced with it. With
  'file_name_from', a matching object this run does not write is refused, and nothing is uploaded;
  'clear_matching_files' removes the matching objects and only those. 'skip_file_when_empty' removes
  last run's object. Receipts name the addresses as given.
- No upload carries an ACL. 's3_encryption' sets the encryption asked for; left out, none is sent.
- AWS errors are refused by name: a missing boto3, an expired SSO sign-in, an expired token, a
  refused access, an unknown profile; AWS's own message is never repeated.
- package_files refuses an address for its folder and for a file; write_pdf refuses a logo there.
- The region is the profile's, then AWS_REGION.
"""

import os
import hashlib
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")

from botocore.exceptions import ClientError  # noqa: E402

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool  # noqa: E402
from dantron_etl.config import apply_defaults, with_base_dir  # noqa: E402
from dantron_etl.registry import get_tool  # noqa: E402
from dantron_etl.tools import _s3  # noqa: E402
from dantron_etl.tools._storage import is_remote  # noqa: E402
from dantron_etl.viewer.files import NamedFile, facts, preview  # noqa: E402

BUCKET = "example-bucket"
ROWS = pl.DataFrame({"partner": ["Partner A", "Partner B", "Partner A"], "amount": [1234.56, 20.0, -5.5]})


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """An empty bucket in moto's S3, with every AWS setting of this machine out of reach."""
    config = tmp_path / "aws_config"
    config.write_bytes(b"[profile reporting]\nregion = us-east-1\n")
    credentials = tmp_path / "aws_credentials"
    credentials.write_bytes(b"[reporting]\naws_access_key_id = testing\naws_secret_access_key = testing\n")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("HOME", str(tmp_path))
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def put(client: Any, key: str, data: bytes) -> None:
    client.put_object(Bucket=BUCKET, Key=key, Body=data)


def got(client: Any, key: str) -> bytes:
    return client.get_object(Bucket=BUCKET, Key=key)["Body"].read()


def keys(client: Any) -> list[str]:
    return sorted(item["Key"] for item in client.list_objects_v2(Bucket=BUCKET).get("Contents", ()))


def run(tool: str, frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> Ports:
    return run_tool(get_tool(tool), Ports(frames), config)


def refused(error: type[Exception], tool: str, frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        run(tool, frames, config)
    return str(caught.value)


def s3(key: str) -> str:
    return f"s3://{BUCKET}/{key}"


# ---------------------------------------------------------------------------
# Addresses and settings, checked without the network
# ---------------------------------------------------------------------------


class TestAddresses:
    def test_a_scheme_makes_an_address_and_a_drive_letter_does_not(self) -> None:
        assert is_remote("s3://b/k.csv") and is_remote("S3://b/k.csv") and is_remote("gs://b/k.csv")
        assert not is_remote("C://data/k.csv") and not is_remote("data/k.csv") and not is_remote(None)

    @pytest.mark.parametrize("scheme", ["ftp", "abfss", "wasbs"])
    def test_storage_not_built_yet_is_refused_naming_what_is(self, scheme: str) -> None:
        message = refused(ConfigError, "read_csv", {}, {"path": f"{scheme}://container/in/a.csv"})
        assert f"'{scheme}://' storage, which is not supported yet" in message and "'s3://' (Amazon S3)" in message

    @pytest.mark.parametrize(
        ("path", "said"),
        [("s3://", "names no bucket"), ("s3://b*/a.csv", "names no bucket"), ("s3://b/", "not a file"), ("s3://b/in/", "not a file")],
    )
    def test_an_address_with_no_bucket_or_no_file_is_refused(self, path: str, said: str) -> None:
        assert said in refused(ConfigError, "write_csv", {"rows": ROWS}, {"path": path})

    def test_checking_the_settings_reaches_no_network_and_needs_no_boto3(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "boto3", None)
        for tool, config in (
            ("read_csv", {"paths_matching": "s3://b/in/*.csv", "file_column": "file", "aws_profile": "reporting"}),
            ("write_csv", {"path": "s3://b/out/a.csv", "s3_encryption": "aws:kms", "s3_kms_key_id": "alias/k"}),
            ("write_excel", {"path": "s3://b/out/a.xlsx", "template": "s3://b/t/r.xlsx", "sheets": [{"port": "rows", "sheet": "Data"}]}),
            ("list_files", {"paths_matching": "s3://b/**/*.pdf"}),
        ):
            get_tool(tool).validate_config(apply_defaults(get_tool(tool).config_template(), config))

    @pytest.mark.parametrize("name", ["aws_profile", "s3_encryption", "s3_kms_key_id"])
    def test_an_s3_setting_with_no_s3_path_is_refused(self, tmp_path: Path, name: str) -> None:
        value = {"aws_profile": "reporting", "s3_encryption": "AES256", "s3_kms_key_id": "alias/k"}[name]
        message = refused(ConfigError, "write_csv", {"rows": ROWS}, {"path": str(tmp_path / "a.csv"), name: value})
        assert f"'{name}'" in message and "no path in this step is an 's3://' address" in message

    def test_a_kms_key_needs_kms_encryption(self) -> None:
        message = refused(ConfigError, "write_csv", {"rows": ROWS}, {"path": "s3://b/a.csv", "s3_kms_key_id": "alias/k"})
        assert "'s3_kms_key_id' without 's3_encryption: aws:kms'" in message
        message = refused(
            ConfigError, "write_csv", {"rows": ROWS}, {"path": "s3://b/a.csv", "s3_kms_key_id": "alias/k", "s3_encryption": "AES256"}
        )
        assert "without 's3_encryption: aws:kms'" in message

    @pytest.mark.skipif(os.name == "nt", reason="on Windows owner_only is refused for every path, before the address is looked at")
    def test_owner_only_is_refused_with_an_s3_path(self) -> None:
        message = refused(ConfigError, "write_csv", {"rows": ROWS}, {"path": "s3://b/a.csv", "permissions": "owner_only"})
        assert "'permissions: owner_only' on 's3://b/a.csv'" in message and "bucket's own policy" in message

    @pytest.mark.skipif(sys.platform == "win32", reason="owner_only is refused on Windows for its own reason")
    def test_owner_only_with_a_local_path_is_accepted(self, tmp_path: Path) -> None:
        run("write_csv", {"rows": ROWS}, {"path": str(tmp_path / "a.csv"), "permissions": "owner_only"})
        assert (tmp_path / "a.csv").is_file()

    def test_a_relative_path_is_joined_to_the_run_folder_and_an_address_is_not(self, tmp_path: Path) -> None:
        template = get_tool("read_csv").config_template()
        assert with_base_dir(template, {"path": "in/a.csv"}, tmp_path)["path"] == str(tmp_path / "in/a.csv")
        assert with_base_dir(template, {"path": "s3://b/in/a.csv"}, tmp_path)["path"] == "s3://b/in/a.csv"


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


CSV = b"partner,amount\nPartner A,1234.56\nPartner B,20.0\n"


class TestReadCsv:
    def test_an_object_reads_to_the_rows_its_bytes_give_on_disk(self, aws: Any, tmp_path: Path) -> None:
        put(aws, "in/ledger.csv", CSV)
        (tmp_path / "ledger.csv").write_bytes(CSV)
        remote = run("read_csv", {}, {"path": s3("in/ledger.csv")})["rows"]
        assert remote.equals(run("read_csv", {}, {"path": str(tmp_path / "ledger.csv")})["rows"])
        assert remote["amount"].to_list() == [1234.56, 20.0]

    def test_a_missing_object_a_missing_bucket_and_an_empty_object_are_refused(self, aws: Any) -> None:
        assert f"found no file at '{s3('in/none.csv')}'" in refused(ConfigError, "read_csv", {}, {"path": s3("in/none.csv")})
        message = refused(ConfigError, "read_csv", {}, {"path": "s3://no-bucket/in/a.csv"})
        assert "'s3://no-bucket/in/a.csv'" in message and "no such bucket" in message
        put(aws, "in/empty.csv", b"")
        assert "found no bytes in" in refused(ConfigError, "read_csv", {}, {"path": s3("in/empty.csv")})

    def test_a_pattern_stacks_the_matching_objects_in_name_order_and_records_each(self, aws: Any) -> None:
        put(aws, "in/bank_2026-02.csv", b"amount\n2.5\n")
        put(aws, "in/bank_2026-01.csv", b"amount\n1\n")
        put(aws, "in/deeper/bank_2026-03.csv", b"amount\n3\n")
        put(aws, "in/notes.txt", b"not read")
        result = run("read_csv", {}, {"paths_matching": s3("in/bank_*.csv"), "file_column": "file"})
        assert result["rows"].to_dict(as_series=False) == {"amount": [1.0, 2.5], "file": ["bank_2026-01.csv", "bank_2026-02.csv"]}
        assert [(one.name, one.sha256, one.rows) for one in result.files_read] == [
            ("bank_2026-01.csv", hashlib.sha256(b"amount\n1\n").hexdigest(), 1),
            ("bank_2026-02.csv", hashlib.sha256(b"amount\n2.5\n").hexdigest(), 1),
        ]

    def test_a_pattern_matching_nothing_is_refused(self, aws: Any) -> None:
        put(aws, "in/deeper/bank_2026-03.csv", b"amount\n3\n")
        message = refused(ConfigError, "read_csv", {}, {"paths_matching": s3("in/bank_*.csv"), "file_column": "file"})
        assert "found no file matching" in message and s3("in/bank_*.csv") in message

    def test_read_json_reads_an_object_and_records_it(self, aws: Any, tmp_path: Path) -> None:
        manifest = b'{"prior.xlsx": {"amount": 1234.56}, "current.xlsx": {"amount": 20.10}}'
        put(aws, "in/manifest.json", manifest)
        (tmp_path / "manifest.json").write_bytes(manifest)
        config = {"key_column": "file", "column_types": [{"column": "amount", "type": "Decimal", "places": 2}]}
        remote = run("read_json", {}, {"path": s3("in/manifest.json"), **config})
        assert remote["rows"].equals(run("read_json", {}, {"path": str(tmp_path / "manifest.json"), **config})["rows"])
        assert remote["rows"]["file"].to_list() == ["prior.xlsx", "current.xlsx"]
        assert [(one.name, one.sha256) for one in remote.files_read] == [(s3("in/manifest.json"), hashlib.sha256(manifest).hexdigest())]

    def test_read_json_refuses_a_missing_or_empty_object(self, aws: Any) -> None:
        assert f"found no file at '{s3('in/none.json')}'" in refused(ConfigError, "read_json", {}, {"path": s3("in/none.json")})
        put(aws, "in/empty.json", b"")
        assert "found no bytes in" in refused(ConfigError, "read_json", {}, {"path": s3("in/empty.json")})

    def test_read_json_stacks_a_pattern_of_objects_in_name_order(self, aws: Any) -> None:
        put(aws, "in/orders_2026-02.json", b'[{"amount": 2}]')
        put(aws, "in/orders_2026-01.json", b'[{"amount": 1}]')
        put(aws, "in/deeper/orders_2026-03.json", b'[{"amount": 3}]')
        result = run("read_json", {}, {"paths_matching": s3("in/orders_*.json"), "file_column": "file"})
        assert result["rows"].to_dict(as_series=False) == {
            "amount": [1, 2],
            "file": ["orders_2026-01.json", "orders_2026-02.json"],
        }
        assert [one.name for one in result.files_read] == ["orders_2026-01.json", "orders_2026-02.json"]

    def test_a_lock_file_beside_the_matches_is_refused(self, aws: Any) -> None:
        put(aws, "in/sales.xlsx", b"x")
        put(aws, "in/~$sales.xlsx", b"x")
        message = refused(ConfigError, "read_excel", {}, {"paths_matching": s3("in/*.xlsx"), "file_column": "file", "sheet": "Data"})
        assert "'~$sales.xlsx'" in message and "lock file" in message


def workbook(path: Path, rows: list[list[Any]], sheet: str = "Data") -> bytes:
    import xlsxwriter

    with xlsxwriter.Workbook(str(path)) as book:
        tab = book.add_worksheet(sheet)
        for at, row in enumerate(rows):
            tab.write_row(at, 0, row)
    return path.read_bytes()


class TestReadExcel:
    def test_an_object_and_a_pattern_read_as_the_file_would(self, aws: Any, tmp_path: Path) -> None:
        data = workbook(tmp_path / "sales.xlsx", [["region", "amount"], ["North", 1234.56], ["South", 20]])
        put(aws, "in/sales_2026-01.xlsx", data)
        put(aws, "in/sales_2026-02.xlsx", data)
        local = run("read_excel", {}, {"path": str(tmp_path / "sales.xlsx"), "sheet": "Data"})["rows"]
        assert run("read_excel", {}, {"path": s3("in/sales_2026-01.xlsx"), "sheet": "Data"})["rows"].equals(local)
        stacked = run("read_excel", {}, {"paths_matching": s3("in/sales_*.xlsx"), "sheet": "Data", "file_column": "file"})
        assert stacked["rows"]["file"].to_list() == ["sales_2026-01.xlsx"] * 2 + ["sales_2026-02.xlsx"] * 2
        assert [one.sha256 for one in stacked.files_read] == [hashlib.sha256(data).hexdigest()] * 2

    def test_a_refusal_names_the_address_not_the_copy_fetched(self, aws: Any, tmp_path: Path) -> None:
        put(aws, "in/sales.xlsx", workbook(tmp_path / "sales.xlsx", [["region"], ["North"]]))
        message = refused(ConfigError, "read_excel", {}, {"path": s3("in/sales.xlsx"), "sheet": "Other"})
        assert f"no sheet named 'Other' in '{s3('in/sales.xlsx')}'" in message and "fetched_" not in message
        assert f"found no file at '{s3('in/none.xlsx')}'" in refused(ConfigError, "read_excel", {}, {"path": s3("in/none.xlsx"), "sheet": "Data"})


class TestListFiles:
    def test_star_stays_in_one_folder_and_two_stars_cross_folders(self, aws: Any) -> None:
        put(aws, "out/A/2026-11.pdf", b"%PDF a")
        put(aws, "out/B/deep/2026-11.pdf", b"%PDF bb")
        put(aws, "out/B/notes.txt", b"n")
        one = run("list_files", {}, {"paths_matching": s3("out/*/2026-11.pdf")})["rows"]
        assert one.select("path", "name", "folder", "bytes").rows() == [(s3("out/A/2026-11.pdf"), "2026-11.pdf", "A", 6)]
        every = run("list_files", {}, {"paths_matching": s3("out/**/*.pdf")})["rows"]
        assert every["path"].to_list() == [s3("out/A/2026-11.pdf"), s3("out/B/deep/2026-11.pdf")]
        assert every["folder"].to_list() == ["A", "B/deep"]
        assert every["modified"].dtype == pl.Datetime("us", "UTC")

    def test_nothing_matching_is_refused_unless_allowed_and_patterns_from_takes_addresses(self, aws: Any) -> None:
        assert "found no file matching" in refused(ConfigError, "list_files", {}, {"paths_matching": s3("none/*.pdf")})
        empty = run("list_files", {}, {"paths_matching": s3("none/*.pdf"), "allow_empty": True})
        assert empty["rows"].height == 0 and empty["unmatched"]["pattern"].to_list() == [s3("none/*.pdf")]
        put(aws, "in/a.csv", b"x")
        patterns = pl.DataFrame({"pattern": [s3("in/*.csv"), s3("late/*.pdf")], "item": ["inputs", "late"]})
        listed = run("list_files", {"patterns": patterns}, {"patterns_from": "patterns", "aws_profile": "reporting"})
        assert listed["rows"].select("path", "item").rows() == [(s3("in/a.csv"), "inputs")]
        assert listed["unmatched"]["item"].to_list() == ["late"]


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


class TestTheSameBytes:
    def test_write_csv_uploads_the_bytes_a_local_write_makes(self, aws: Any, tmp_path: Path) -> None:
        receipt = run("write_csv", {"rows": ROWS}, {"path": s3("out/ledger.csv")})["written"]
        run("write_csv", {"rows": ROWS}, {"path": str(tmp_path / "ledger.csv")})
        assert got(aws, "out/ledger.csv") == (tmp_path / "ledger.csv").read_bytes()
        assert receipt.rows() == [(s3("out/ledger.csv"), "written")]

    def test_write_excel_uploads_the_bytes_a_local_write_makes_from_a_template_in_s3_too(self, aws: Any, tmp_path: Path) -> None:
        template = workbook(tmp_path / "template.xlsx", [["Cover"]], sheet="Cover")
        put(aws, "templates/report.xlsx", template)
        (tmp_path / "local").mkdir()
        sheets = [{"port": "rows", "sheet": "Data"}]
        run("write_excel", {"rows": ROWS}, {"path": s3("out/report.xlsx"), "sheets": sheets, "template": s3("templates/report.xlsx")})
        run("write_excel", {"rows": ROWS}, {"path": str(tmp_path / "local/report.xlsx"), "sheets": sheets, "template": str(tmp_path / "template.xlsx")})
        assert got(aws, "out/report.xlsx") == (tmp_path / "local/report.xlsx").read_bytes()
        run("write_excel", {"rows": ROWS}, {"path": s3("out/plain.xlsx"), "sheets": sheets})
        run("write_excel", {"rows": ROWS}, {"path": str(tmp_path / "local/plain.xlsx"), "sheets": sheets})
        assert got(aws, "out/plain.xlsx") == (tmp_path / "local/plain.xlsx").read_bytes()

    def test_write_pdf_uploads_the_bytes_a_local_write_makes(self, aws: Any, tmp_path: Path) -> None:
        blocks = [{"kind": "table", "port": "lines", "formats": [{"column": "amount", "decimals": 2}]}]
        run("write_pdf", {"lines": ROWS}, {"path": s3("out/statement.pdf"), "blocks": blocks})
        run("write_pdf", {"lines": ROWS}, {"path": str(tmp_path / "statement.pdf"), "blocks": blocks})
        assert got(aws, "out/statement.pdf") == (tmp_path / "statement.pdf").read_bytes()


class TestBeforeAnUpload:
    def test_an_object_already_there_is_refused_without_overwrite_and_replaced_with_it(self, aws: Any) -> None:
        put(aws, "out/ledger.csv", b"last month")
        message = refused(ConfigError, "write_csv", {"rows": ROWS}, {"path": s3("out/ledger.csv")})
        assert f"refuses to overwrite the file already at '{s3('out/ledger.csv')}'" in message
        assert got(aws, "out/ledger.csv") == b"last month"
        run("write_csv", {"rows": ROWS}, {"path": s3("out/ledger.csv"), "overwrite": True})
        assert got(aws, "out/ledger.csv").startswith(b"partner,amount")

    @pytest.mark.parametrize(
        ("tool", "frames", "config"),
        [
            ("write_excel", {"rows": ROWS}, {"sheets": [{"port": "rows", "sheet": "Data"}]}),
            ("write_pdf", {"lines": ROWS}, {"blocks": [{"kind": "table", "port": "lines", "formats": [{"column": "amount", "decimals": 2}]}]}),
        ],
    )
    def test_every_writer_refuses_an_object_already_there(self, aws: Any, tool: str, frames: dict[str, Any], config: dict[str, Any]) -> None:
        ending = ".xlsx" if tool == "write_excel" else ".pdf"
        put(aws, f"out/report{ending}", b"last month")
        assert "refuses to overwrite" in refused(ConfigError, tool, frames, {**config, "path": s3(f"out/report{ending}")})
        assert got(aws, f"out/report{ending}") == b"last month"
        run(tool, frames, {**config, "path": s3(f"out/report{ending}"), "overwrite": True})
        assert got(aws, f"out/report{ending}") != b"last month"

    def test_a_matching_object_this_run_does_not_write_stops_every_upload(self, aws: Any) -> None:
        put(aws, "out/regions/report_Partner C.csv", b"old")
        config = {"path": s3("out/regions/report_*.csv"), "file_name_from": "partner"}
        message = refused(ConfigError, "write_csv", {"rows": ROWS}, config)
        assert "'report_Partner C.csv'" in message and "clear_matching_files" in message
        assert keys(aws) == ["out/regions/report_Partner C.csv"]

    def test_clear_matching_files_removes_the_matching_objects_and_no_others(self, aws: Any) -> None:
        for key in ("out/regions/report_Partner C.csv", "out/regions/other.csv", "out/regions/deeper/report_x.csv", "out/report_y.csv"):
            put(aws, key, b"old")
        config = {"path": s3("out/regions/report_*.csv"), "file_name_from": "partner", "clear_matching_files": True}
        receipt = run("write_csv", {"rows": ROWS}, config)["written"]
        assert keys(aws) == [
            "out/regions/deeper/report_x.csv",
            "out/regions/other.csv",
            "out/regions/report_Partner A.csv",
            "out/regions/report_Partner B.csv",
            "out/report_y.csv",
        ]
        assert receipt["path"].to_list() == [s3("out/regions/report_Partner A.csv"), s3("out/regions/report_Partner B.csv")]
        assert got(aws, "out/regions/report_Partner A.csv") == b"amount\n1234.56\n-5.5\n"

    def test_a_file_this_run_writes_again_needs_overwrite(self, aws: Any) -> None:
        put(aws, "out/regions/report_Partner A.csv", b"old")
        put(aws, "out/regions/report_Partner B.csv", b"old")
        config = {"path": s3("out/regions/report_*.csv"), "file_name_from": "partner"}
        assert "refuses to overwrite 'report_Partner A.csv'" in refused(ConfigError, "write_csv", {"rows": ROWS}, config)
        run("write_csv", {"rows": ROWS}, {**config, "overwrite": True})
        assert got(aws, "out/regions/report_Partner B.csv") == b"amount\n20.0\n"

    def test_skip_file_when_empty_removes_last_runs_object(self, aws: Any) -> None:
        put(aws, "out/report.xlsx", b"last month")
        config = {
            "path": s3("out/report.xlsx"),
            "overwrite": True,
            "skip_file_when_empty": "rows",
            "sheets": [{"port": "rows", "sheet": "Data", "allow_empty": True}],
        }
        receipt = run("write_excel", {"rows": ROWS.head(0)}, config)["written"]
        assert receipt.rows() == [(s3("out/report.xlsx"), "removed")]
        assert keys(aws) == []

    def test_write_pdf_allow_empty_removes_last_runs_object_and_with_none_says_skipped(self, aws: Any) -> None:
        put(aws, "out/findings.pdf", b"last week")
        block = {"kind": "table", "port": "rows", "allow_empty": True}
        config = {"path": s3("out/findings.pdf"), "overwrite": True, "allow_empty": True, "blocks": [block]}
        empty = ROWS.head(0).select(pl.col(pl.String))
        assert run("write_pdf", {"rows": empty}, config)["written"].rows() == [(s3("out/findings.pdf"), "removed")]
        assert keys(aws) == []
        assert run("write_pdf", {"rows": empty}, config)["written"].rows() == [(s3("out/findings.pdf"), "skipped")]

    def test_a_missing_template_and_a_path_naming_the_template_are_refused(self, aws: Any) -> None:
        sheets = [{"port": "rows", "sheet": "Data"}]
        message = refused(ConfigError, "write_excel", {"rows": ROWS}, {"path": s3("out/a.xlsx"), "sheets": sheets, "template": s3("t/none.xlsx")})
        assert f"cannot find the template '{s3('t/none.xlsx')}'" in message and keys(aws) == []
        message = refused(ConfigError, "write_excel", {"rows": ROWS}, {"path": s3("t/r.xlsx"), "sheets": sheets, "template": s3("t/r.xlsx")})
        assert "refuses to write to its own template" in message

    def test_a_tab_the_template_lacks_is_refused_before_anything_is_uploaded(self, aws: Any, tmp_path: Path) -> None:
        put(aws, "t/r.xlsx", workbook(tmp_path / "r.xlsx", [["Cover"]], sheet="Cover"))
        config = {
            "path": s3("out/a.xlsx"),
            "template": s3("t/r.xlsx"),
            "sheets": [{"port": "rows", "sheet": "Data"}],
            "keep_template_tabs": ["Summary"],
        }
        assert "'Summary'" in refused(ConfigError, "write_excel", {"rows": ROWS}, config)
        assert keys(aws) == ["t/r.xlsx"]


class TestWhatAnUploadCarries:
    @pytest.fixture
    def sent(self, aws: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
        """The parameters of every PutObject request the tools send."""
        captured: list[dict[str, Any]] = []
        made = boto3.session.Session.client

        def client(session: Any, *args: Any, **kwargs: Any) -> Any:
            built = made(session, *args, **kwargs)
            built.meta.events.register("before-parameter-build.s3.PutObject", lambda params, **_: captured.append(dict(params)))
            return built

        monkeypatch.setattr(boto3.session.Session, "client", client)
        return captured

    def test_no_upload_carries_an_acl_or_an_encryption_not_asked_for(self, aws: Any, sent: list[dict[str, Any]]) -> None:
        run("write_csv", {"rows": ROWS}, {"path": s3("out/a.csv")})
        assert len(sent) == 1 and sent[0]["Key"] == "out/a.csv"
        assert not {"ACL", "GrantRead", "GrantFullControl", "ServerSideEncryption", "SSEKMSKeyId"} & set(sent[0])

    def test_encryption_is_sent_as_asked(self, aws: Any, sent: list[dict[str, Any]]) -> None:
        run("write_csv", {"rows": ROWS}, {"path": s3("out/a.csv"), "s3_encryption": "AES256"})
        run("write_csv", {"rows": ROWS}, {"path": s3("out/b.csv"), "s3_encryption": "aws:kms", "s3_kms_key_id": "alias/reporting-key"})
        assert sent[0]["ServerSideEncryption"] == "AES256" and "SSEKMSKeyId" not in sent[0]
        assert (sent[1]["ServerSideEncryption"], sent[1]["SSEKMSKeyId"]) == ("aws:kms", "alias/reporting-key")
        assert "ACL" not in sent[0] and "ACL" not in sent[1]
        assert aws.head_object(Bucket=BUCKET, Key="out/a.csv")["ServerSideEncryption"] == "AES256"


# ---------------------------------------------------------------------------
# AWS errors, refused by name
# ---------------------------------------------------------------------------


def failing(error: BaseException) -> Any:
    """A client whose every call raises ``error``."""

    class Client:
        def __getattr__(self, name: str) -> Any:
            def call(*args: Any, **kwargs: Any) -> Any:
                raise error

            return call

    return Client()


def client_error(code: str, message: str = "User arn:aws:iam::111111111111:user/someone is not allowed") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "HeadObject")


class TestAwsErrors:
    def test_a_missing_boto3_is_refused_naming_the_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "boto3", None)
        message = refused(ConfigError, "read_csv", {}, {"path": "s3://b/in/a.csv"})
        assert "needs boto3" in message and "'s3' extra" in message

    def test_an_expired_sso_sign_in_says_to_sign_in_again(self, aws: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "aws_config").write_bytes(
            b"[profile sso-reporting]\nsso_start_url = https://example.invalid/start\nsso_region = us-east-1\n"
            b"sso_account_id = 111111111111\nsso_role_name = Reader\nregion = us-east-1\n"
        )
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            monkeypatch.delenv(name, raising=False)
        message = refused(ConfigError, "read_csv", {}, {"path": s3("in/a.csv"), "aws_profile": "sso-reporting"})
        assert "AWS profile 'sso-reporting' has expired or was never made" in message
        assert "'aws sso login --profile sso-reporting'" in message and s3("in/a.csv") in message

    @pytest.mark.parametrize(
        ("code", "said"),
        [
            ("ExpiredToken", "has expired or was never made"),
            ("AccessDenied", "AWS refused access (AccessDenied)"),
            ("403", "AWS refused access (403)"),
            ("InvalidAccessKeyId", "AWS did not accept"),
            ("SlowDown", "S3 answered with error SlowDown"),
        ],
    )
    def test_an_aws_error_is_named_and_its_own_message_is_not_repeated(self, monkeypatch: pytest.MonkeyPatch, code: str, said: str) -> None:
        monkeypatch.setattr(_s3, "_client", lambda *args: failing(client_error(code)))
        message = refused(ConfigError, "read_csv", {}, {"path": "s3://b/in/a.csv", "aws_profile": "reporting"})
        assert said in message and "'s3://b/in/a.csv'" in message
        assert "111111111111" not in message and "someone" not in message

    @pytest.mark.parametrize(("bucket_there", "said"), [(False, "there is no such bucket"), (True, "found no file at")])
    def test_a_bare_not_found_lists_the_key_so_a_missing_bucket_is_not_called_a_missing_file(
        self, monkeypatch: pytest.MonkeyPatch, bucket_there: bool, said: str
    ) -> None:
        """S3 answers a HEAD request with a bare 404 for a missing key and a missing bucket alike; listing
        the key tells them apart, and needs only the key's own folder."""

        class Client:
            def head_object(self, **kwargs: Any) -> Any:
                raise client_error("404")

            def list_objects_v2(self, **kwargs: Any) -> Any:
                if not bucket_there:
                    raise client_error("NoSuchBucket")
                return {"KeyCount": 0}

        monkeypatch.setattr(_s3, "_client", lambda *args: Client())
        assert said in refused(ConfigError, "read_csv", {}, {"path": "s3://b/in/a.csv"})

    def test_an_expired_token_on_upload_is_refused_naming_the_profile_to_sign_in_with(self, aws: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_PROFILE", "reporting")
        refusal = _s3._refusal("write_csv", s3("out/a.csv"), {}, client_error("ExpiredTokenException"), "write")
        assert "Run 'aws sso login --profile reporting'" in str(refusal)

    def test_an_unknown_profile_is_refused_by_name(self, aws: Any) -> None:
        message = refused(ConfigError, "read_csv", {}, {"path": s3("in/a.csv"), "aws_profile": "nobody"})
        assert "no AWS profile named 'nobody'" in message

    def test_no_sign_in_at_all_says_how_to_sign_in(self, aws: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from botocore.exceptions import NoCredentialsError

        monkeypatch.setattr(_s3, "_client", lambda *args: failing(NoCredentialsError()))
        message = refused(ConfigError, "read_csv", {}, {"path": s3("in/a.csv")})
        assert "found no AWS sign-in" in message and "'aws sso login'" in message


class TestTheRegion:
    def test_the_profiles_region_comes_first_then_aws_region(self, aws: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AWS_DEFAULT_REGION")
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        assert _s3._client("read_csv", "s3://b/k", {}).meta.region_name == "eu-west-1"
        (tmp_path / "aws_config").write_bytes(b"[profile reporting]\nregion = us-west-2\n")
        assert _s3._client("read_csv", "s3://b/k", {"aws_profile": "reporting"}).meta.region_name == "us-west-2"


# ---------------------------------------------------------------------------
# What stays on this computer, and what the viewer says
# ---------------------------------------------------------------------------


class TestLocalOnly:
    def test_package_files_refuses_an_address_for_its_folder_and_for_a_file(self, tmp_path: Path) -> None:
        files = pl.DataFrame({"path": [str(tmp_path / "a.csv")]})
        message = refused(ConfigError, "package_files", {"files": files}, {"folder": "s3://b/bundles/2026-11"})
        assert "config field 'folder'" in message and "'s3://b/bundles/2026-11'" in message
        message = refused(DataError, "package_files", {"files": pl.DataFrame({"path": ["s3://b/out/a.csv"]})}, {"folder": str(tmp_path / "bundle")})
        assert "'s3://b/out/a.csv'" in message and "this computer only" in message

    def test_package_files_takes_a_local_folder_and_file(self, tmp_path: Path) -> None:
        (tmp_path / "a.csv").write_bytes(b"x\n1\n")
        run("package_files", {"files": pl.DataFrame({"path": [str(tmp_path / "a.csv")]})}, {"folder": str(tmp_path / "bundle")})
        assert (tmp_path / "bundle" / "a.csv").is_file()

    def test_write_pdf_refuses_a_logo_in_storage(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "s.pdf"), "logo": "s3://b/assets/logo.png", "blocks": [{"kind": "table", "port": "lines"}]}
        assert "reads 'logo' from this computer only" in refused(ConfigError, "write_pdf", {"lines": ROWS}, config)

    def test_the_viewer_says_a_file_is_in_storage_and_does_not_look_inside(self, tmp_path: Path) -> None:
        named = NamedFile("write", "path", "write_csv", "s3://b/out/a.csv", None, {})
        said = " ".join(facts(named, tmp_path)["said"])
        assert "in cloud storage, at s3://b/out/a.csv" in said and "placeholder" not in said
        assert "cloud storage" in preview(named)["note"]
