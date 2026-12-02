"""'except_matching': files a one-file-per-value writer leaves alone.

A writer whose path holds '*' takes every file its pattern fits as its own. 'except_matching' names
files in that folder that fit the pattern but belong to someone else. The rules pinned here, each with
its mirror:

- A file fitting an entry is never counted as left over (mirror: without the entry, the same file
  stops the run), and never removed by clear_matching_files (mirror: a real left-over file beside it
  is removed). A real left-over file still stops the run with an entry set.
- Names are compared ignoring capitals, as the folder checks compare them. A plain entry leaves out
  that one name; a pattern entry leaves out every name it fits.
- A value of 'file_name_from' giving a name an entry fits is refused before anything is written,
  naming the value, the name and the entry (mirror: a value giving a name no entry fits is written).
- A lock file of a file the step leaves out does not stop the run; a lock file of the step's own
  file still does.
- write_excel's template may fit the path when an entry leaves it out (mirror: refused when not).
- Refused from the settings alone: an entry without 'file_name_from', a blank entry, an entry naming
  a folder, two '*', an entry no name of the pattern can fit, and one every name fits.
- The same on S3, against moto's stand-in: an object an entry fits stays, with and without
  clear_matching_files; a real left-over object is still refused; a value giving a left-out name
  uploads nothing.
- The loader: an owner's pattern no longer claims another step's path when every name that path can
  take fits one of the owner's entries, for a plain name and for a pattern (mirror: an entry that
  covers only some of them, or one set on the other step, still refused). The refusal offers the fix.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import PipelineError, load_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.registry import get_tool

ROWS = pl.DataFrame({"file": ["A", "B", "A"], "amount": [1234.56, 20.0, -5.5]})


def _csv(folder: Path, frame: pl.DataFrame = ROWS, **config: Any) -> Ports:
    return run_tool(get_tool("write_csv"), Ports({"rows": frame}), {"path": str(folder / "X_*.csv"), "file_name_from": "file", **config})


def _excel(folder: Path, frame: pl.DataFrame = ROWS, **config: Any) -> Ports:
    settings = {"path": str(folder / "X_*.xlsx"), "file_name_from": "file", "sheets": [{"port": "rows", "sheet": "Data"}], **config}
    return run_tool(get_tool("write_excel"), Ports({"rows": frame}), settings)


def _pdf(folder: Path, frame: pl.DataFrame = ROWS, **config: Any) -> Ports:
    settings = {
        "path": str(folder / "X_*.pdf"),
        "file_name_from": "file",
        "blocks": [{"kind": "table", "port": "lines", "formats": [{"column": "amount", "decimals": 2}]}],
        **config,
    }
    return run_tool(get_tool("write_pdf"), Ports({"lines": frame}), settings)


WRITERS = {"csv": (_csv, ".csv"), "excel": (_excel, ".xlsx"), "pdf": (_pdf, ".pdf")}


@pytest.fixture(params=list(WRITERS))
def writer(request: pytest.FixtureRequest) -> tuple[Any, str]:
    return WRITERS[request.param]


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


class TestFilesLeftAlone:
    def test_a_file_an_entry_fits_is_not_left_over(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / f"X_2026_backup{ending}").write_bytes(b"kept")

        with pytest.raises(ConfigError) as raised:
            write(tmp_path)
        assert f"'X_2026_backup{ending}'" in str(raised.value), "without the entry it is left over"

        write(tmp_path, except_matching=[f"X_*_backup{ending}"])
        assert _names(tmp_path) == [f"X_2026_backup{ending}", f"X_A{ending}", f"X_B{ending}"]
        assert (tmp_path / f"X_2026_backup{ending}").read_bytes() == b"kept"

    def test_clear_matching_files_leaves_it_and_removes_a_real_left_over(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / f"X_2026_backup{ending}").write_bytes(b"kept")
        (tmp_path / f"X_C{ending}").write_bytes(b"last run")

        write(tmp_path, except_matching=[f"X_*_backup{ending}"], clear_matching_files=True)

        assert _names(tmp_path) == [f"X_2026_backup{ending}", f"X_A{ending}", f"X_B{ending}"]
        assert (tmp_path / f"X_2026_backup{ending}").read_bytes() == b"kept"

    def test_a_real_left_over_still_stops_the_run(self, tmp_path: Path) -> None:
        (tmp_path / "X_2026_backup.csv").write_bytes(b"kept")
        (tmp_path / "X_C.csv").write_bytes(b"last run")

        with pytest.raises(ConfigError) as raised:
            _csv(tmp_path, except_matching=["X_*_backup.csv"])

        assert "'X_C.csv'" in str(raised.value) and "X_2026_backup" not in str(raised.value)
        assert _names(tmp_path) == ["X_2026_backup.csv", "X_C.csv"]

    def test_entries_are_compared_ignoring_capitals(self, tmp_path: Path) -> None:
        (tmp_path / "X_2026_BACKUP.csv").write_bytes(b"kept")
        (tmp_path / "x_keep.CSV").write_bytes(b"kept too")

        _csv(tmp_path, except_matching=["x_*_backup.CSV", "X_KEEP.csv"], clear_matching_files=True)

        assert _names(tmp_path) == ["X_2026_BACKUP.csv", "X_A.csv", "X_B.csv", "x_keep.CSV"]

    def test_a_plain_entry_leaves_out_that_name_only(self, tmp_path: Path) -> None:
        (tmp_path / "X_keep.csv").write_bytes(b"kept")
        (tmp_path / "X_keep2.csv").write_bytes(b"last run")

        _csv(tmp_path, except_matching=["X_keep.csv"], clear_matching_files=True)

        assert _names(tmp_path) == ["X_A.csv", "X_B.csv", "X_keep.csv"]


class TestAValueGivingALeftOutName:
    def test_is_refused_before_anything_is_written(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / f"X_C{ending}").write_bytes(b"last run")
        frame = pl.DataFrame({"file": ["A", "2026_backup"], "amount": [1.0, 2.0]})

        with pytest.raises(DataError) as raised:
            write(tmp_path, frame, except_matching=[f"X_*_backup{ending}"], clear_matching_files=True)

        message = str(raised.value)
        assert "'2026_backup'" in message and f"'X_2026_backup{ending}'" in message and f"'X_*_backup{ending}'" in message
        assert _names(tmp_path) == [f"X_C{ending}"], "nothing written and nothing cleared"

    def test_a_value_no_entry_fits_is_written(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"file": ["2026_backups"], "amount": [1.0]})
        _csv(tmp_path, frame, except_matching=["X_*_backup.csv"])
        assert _names(tmp_path) == ["X_2026_backups.csv"]


class TestLockFiles:
    def test_a_lock_file_of_a_file_left_out_does_not_stop_the_run(self, tmp_path: Path) -> None:
        (tmp_path / "X_1_backup.xlsx").write_bytes(b"kept")
        (tmp_path / "~$X_1_backup.xlsx").write_bytes(b"open")

        with pytest.raises(ConfigError):
            _excel(tmp_path)
        _excel(tmp_path, except_matching=["X_*_backup.xlsx"])

        assert "X_A.xlsx" in _names(tmp_path)

    def test_a_lock_file_of_the_steps_own_file_still_does(self, tmp_path: Path) -> None:
        (tmp_path / "X_A.xlsx").write_bytes(b"last run")
        (tmp_path / "~$X_A.xlsx").write_bytes(b"open")

        with pytest.raises(ConfigError) as raised:
            _excel(tmp_path, except_matching=["X_*_backup.xlsx"], overwrite=True)

        assert "lock file" in str(raised.value)


class TestTemplate:
    def test_a_template_an_entry_leaves_out_may_fit_the_path(self, tmp_path: Path) -> None:
        import openpyxl

        template = tmp_path / "X_layout_template.xlsx"
        book = openpyxl.Workbook()
        book.save(template)

        with pytest.raises(ConfigError) as raised:
            _excel(tmp_path, template=str(template))
        assert "fits its own path" in str(raised.value)

        _excel(tmp_path, template=str(template), except_matching=["X_*_template.xlsx"])
        assert _names(tmp_path) == ["X_A.xlsx", "X_B.xlsx", "X_layout_template.xlsx"]


class TestSettingsThatCannotWork:
    @pytest.mark.parametrize(
        ("entries", "said"),
        [
            (["  "], "blank entry"),
            (["sub/X_*_backup.csv"], "names a folder"),
            (["sub\\X_*_backup.csv"], "names a folder"),
            (["X_*_*.csv"], "at most one '*'"),
            (["X_?.csv"], "at most one '*'"),
            (["Y_*.csv"], "leave out nothing"),
            (["X_*.xlsx"], "leave out nothing"),
            (["Y_keep.csv"], "leave out nothing"),
            (["X_.csv"], "leave out nothing"),
            (["*.csv"], "could write no file"),
            (["x_*"], "could write no file"),
        ],
    )
    def test_an_entry_that_cannot_work_is_refused_by_name(self, tmp_path: Path, entries: list[str], said: str) -> None:
        with pytest.raises(ConfigError) as raised:
            _csv(tmp_path, except_matching=entries)

        assert said in str(raised.value) and "except_matching" in str(raised.value)
        assert _names(tmp_path) == []

    def test_an_empty_entry_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as raised:
            _csv(tmp_path, except_matching=[""])
        assert "except_matching" in str(raised.value)

    @pytest.mark.parametrize("entry", ["X_*_backup.csv", "*_backup.csv", "X_1*.csv", "X_keep.csv", "x_*_BACKUP.CSV"])
    def test_an_entry_fitting_some_names_is_accepted(self, tmp_path: Path, entry: str) -> None:
        _csv(tmp_path, except_matching=[entry])

    @pytest.mark.parametrize("tool", ["write_csv", "write_excel", "write_pdf"])
    def test_without_file_name_from_it_is_refused(self, tmp_path: Path, tool: str) -> None:
        ending = {"write_csv": ".csv", "write_excel": ".xlsx", "write_pdf": ".pdf"}[tool]
        config: dict[str, Any] = {"path": str(tmp_path / f"report{ending}"), "except_matching": [f"report_*{ending}"]}
        frames = {"rows": ROWS}
        if tool == "write_excel":
            config["sheets"] = [{"port": "rows", "sheet": "Data"}]
        if tool == "write_pdf":
            config["blocks"] = [{"kind": "table", "port": "rows", "formats": [{"column": "amount", "decimals": 2}]}]

        with pytest.raises(ConfigError) as raised:
            run_tool(get_tool(tool), Ports(frames), config)

        assert "only used with 'file_name_from'" in str(raised.value)
        assert _names(tmp_path) == []


# ---------------------------------------------------------------------------
# S3, against moto's stand-in
# ---------------------------------------------------------------------------

BUCKET = "example-bucket"


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """An empty bucket in moto's S3, with every AWS setting of this machine out of reach."""
    boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
    moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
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


def _keys(client: Any) -> list[str]:
    return sorted(item["Key"] for item in client.list_objects_v2(Bucket=BUCKET).get("Contents", ()))


def _s3_csv(frame: pl.DataFrame = ROWS, **config: Any) -> Ports:
    settings = {"path": f"s3://{BUCKET}/out/X_*.csv", "file_name_from": "file", **config}
    return run_tool(get_tool("write_csv"), Ports({"rows": frame}), settings)


class TestInStorage:
    def test_an_object_an_entry_fits_stays_without_clearing(self, aws: Any) -> None:
        aws.put_object(Bucket=BUCKET, Key="out/X_2026_backup.csv", Body=b"kept")

        with pytest.raises(ConfigError):
            _s3_csv()
        _s3_csv(except_matching=["X_*_backup.csv"])

        assert _keys(aws) == ["out/X_2026_backup.csv", "out/X_A.csv", "out/X_B.csv"]

    def test_clear_matching_files_leaves_it_and_removes_a_real_left_over(self, aws: Any) -> None:
        aws.put_object(Bucket=BUCKET, Key="out/X_2026_backup.csv", Body=b"kept")
        aws.put_object(Bucket=BUCKET, Key="out/X_C.csv", Body=b"last run")

        _s3_csv(except_matching=["X_*_BACKUP.csv"], clear_matching_files=True)

        assert _keys(aws) == ["out/X_2026_backup.csv", "out/X_A.csv", "out/X_B.csv"]
        assert aws.get_object(Bucket=BUCKET, Key="out/X_2026_backup.csv")["Body"].read() == b"kept"

    def test_a_real_left_over_is_still_refused(self, aws: Any) -> None:
        aws.put_object(Bucket=BUCKET, Key="out/X_2026_backup.csv", Body=b"kept")
        aws.put_object(Bucket=BUCKET, Key="out/X_C.csv", Body=b"last run")

        with pytest.raises(ConfigError) as raised:
            _s3_csv(except_matching=["X_*_backup.csv"])

        assert "'X_C.csv'" in str(raised.value) and "backup" not in str(raised.value)
        assert _keys(aws) == ["out/X_2026_backup.csv", "out/X_C.csv"]

    def test_a_value_giving_a_left_out_name_uploads_nothing(self, aws: Any) -> None:
        aws.put_object(Bucket=BUCKET, Key="out/X_C.csv", Body=b"last run")
        frame = pl.DataFrame({"file": ["A", "2026_backup"], "amount": [1.0, 2.0]})

        with pytest.raises(DataError) as raised:
            _s3_csv(frame, except_matching=["X_*_backup.csv"], clear_matching_files=True)

        assert "'2026_backup'" in str(raised.value)
        assert _keys(aws) == ["out/X_C.csv"]

    def test_a_lock_object_of_an_object_left_out_does_not_stop_the_run(self, aws: Any) -> None:
        aws.put_object(Bucket=BUCKET, Key="out/X_1_backup.xlsx", Body=b"kept")
        aws.put_object(Bucket=BUCKET, Key="out/~$X_1_backup.xlsx", Body=b"open")
        settings = {"path": f"s3://{BUCKET}/out/X_*.xlsx", "file_name_from": "file", "sheets": [{"port": "rows", "sheet": "Data"}]}

        with pytest.raises(ConfigError):
            run_tool(get_tool("write_excel"), Ports({"rows": ROWS}), settings)
        run_tool(get_tool("write_excel"), Ports({"rows": ROWS}), {**settings, "except_matching": ["X_*_backup.xlsx"]})

        assert "out/X_A.xlsx" in _keys(aws)


# ---------------------------------------------------------------------------
# The loader: one step's pattern and another step's file
# ---------------------------------------------------------------------------


def _flow(tmp_path: Path, owner: dict[str, Any], other: dict[str, Any], owner_first: bool = True) -> dict[str, Any]:
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "data.csv").write_bytes(b"k,amount\nA,1\n")
    first, second = (owner, other) if owner_first else (other, owner)
    return {
        "name": "two_writers",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(tmp_path / "data.csv")}},
            {"id": first["id"], "tool": "write_csv", "config": first["config"], "inputs": {"rows": "read.rows"}},
            {"id": second["id"], "tool": "write_csv", "config": second["config"], "inputs": {"rows": f"{first['id']}.rows"}},
        ],
    }


def _owner(tmp_path: Path, *entries: str) -> dict[str, Any]:
    config: dict[str, Any] = {"path": str(tmp_path / "out" / "X_*.csv"), "file_name_from": "k", "clear_matching_files": True}
    if entries:
        config["except_matching"] = list(entries)
    return {"id": "each", "config": config}


def _per_value(tmp_path: Path, name: str, *entries: str) -> dict[str, Any]:
    config: dict[str, Any] = {"path": str(tmp_path / "out" / name), "file_name_from": "k"}
    if entries:
        config["except_matching"] = list(entries)
    return {"id": "backup", "config": config}


def _plain(tmp_path: Path, name: str) -> dict[str, Any]:
    return {"id": "backup", "config": {"path": str(tmp_path / "out" / name)}}


class TestTheLoader:
    @pytest.mark.parametrize("owner_first", [True, False])
    def test_a_pattern_every_name_of_which_an_entry_fits_loads(self, tmp_path: Path, owner_first: bool) -> None:
        other = _per_value(tmp_path, "X_*_backup.csv")
        with pytest.raises(PipelineError) as raised:
            load_pipeline(_flow(tmp_path, _owner(tmp_path), other, owner_first))
        message = str(raised.value)
        assert "step 'backup'" in message and "list 'X_*_backup.csv' in 'except_matching' of step 'each'" in message

        load_pipeline(_flow(tmp_path, _owner(tmp_path, "x_*_BACKUP.csv"), other, owner_first))
        load_pipeline(_flow(tmp_path, _owner(tmp_path, "X_*backup.csv"), other, owner_first))

    @pytest.mark.parametrize("entry", ["X_*_old.csv", "X_2*_backup.csv", "X_1_backup.csv"])
    def test_an_entry_covering_only_some_of_its_names_is_still_refused(self, tmp_path: Path, entry: str) -> None:
        with pytest.raises(PipelineError):
            load_pipeline(_flow(tmp_path, _owner(tmp_path, entry), _per_value(tmp_path, "X_*_backup.csv")))

    @pytest.mark.parametrize("owner_first", [True, False])
    def test_a_plain_name_an_entry_fits_loads(self, tmp_path: Path, owner_first: bool) -> None:
        other = _plain(tmp_path, "X_2026_backup.csv")
        with pytest.raises(PipelineError):
            load_pipeline(_flow(tmp_path, _owner(tmp_path), other, owner_first))

        load_pipeline(_flow(tmp_path, _owner(tmp_path, "X_*_backup.csv"), other, owner_first))
        load_pipeline(_flow(tmp_path, _owner(tmp_path, "x_2026_BACKUP.csv"), other, owner_first))

    def test_a_plain_name_no_entry_fits_is_still_refused(self, tmp_path: Path) -> None:
        with pytest.raises(PipelineError):
            load_pipeline(_flow(tmp_path, _owner(tmp_path, "X_*_backup.csv"), _plain(tmp_path, "X_2026_old.csv")))
        with pytest.raises(PipelineError):
            load_pipeline(_flow(tmp_path, _owner(tmp_path, "X_2026_backup.csv"), _plain(tmp_path, "X_2027_backup.csv")))
        # The '*' stands for at least one character, at run time and here alike.
        with pytest.raises(PipelineError):
            load_pipeline(_flow(tmp_path, _owner(tmp_path, "X_*_backup.csv"), _plain(tmp_path, "X__backup.csv")))

    def test_an_entry_on_the_other_step_does_not_help(self, tmp_path: Path) -> None:
        """The step whose pattern claims the file is the one that must say the file is not its own."""
        other = _per_value(tmp_path, "X_*_backup.csv", "X_*_old_backup.csv")
        with pytest.raises(PipelineError) as raised:
            load_pipeline(_flow(tmp_path, _owner(tmp_path), other))
        assert "'except_matching' of step 'each'" in str(raised.value)

    def test_the_narrower_step_as_owner_needs_its_own_entry(self, tmp_path: Path) -> None:
        """Each step as owner: here the narrower step's pattern claims the broader step's plain file."""
        broad = {"id": "each", "config": {"path": str(tmp_path / "out" / "X_2026_backup_all.csv")}}
        narrow = _per_value(tmp_path, "X_*_all.csv")
        with pytest.raises(PipelineError) as raised:
            load_pipeline(_flow(tmp_path, broad, narrow))
        assert "'except_matching' of step 'backup'" in str(raised.value)

        load_pipeline(_flow(tmp_path, broad, _per_value(tmp_path, "X_*_all.csv", "X_*_backup_all.csv")))
