"""land_files' manifest_to: the manifest is written at another path, so the folder gets only the files.

The rules pinned here, each with its mirror:

- Left out, the manifest is in the folder, as before. Given, it is at manifest_to with the same
  content, and the folder holds only the landed files. read_json with key_column: file reads it.
- An existing folder: one holding other files keeps them, byte for byte, and gains only the landed
  files; an empty one gains only the landed files. A landed name already there is refused without
  overwrite, with nothing copied and no manifest written; with overwrite it is replaced.
- Refused before anything is copied: manifest_to inside the folder (the folder itself, a file in it,
  a file in a folder below it, written in other capitals, reached through a link), while a sibling
  whose name only starts like the folder's is accepted; a path holding '.zip!'; manifest_to given
  with 'manifest'; a name that is not a '.json' file name; a folder at manifest_to; its folder
  missing without make_folders (made with it).
- A file already at manifest_to: refused without overwrite; replaced with overwrite when land_files
  wrote it; refused even with overwrite when land_files did not (another step's manifest, or not
  JSON). Nothing is copied when it is refused.
- With manifest_to, overwrite never removes a file from the folder that this run does not land;
  without it, a file the old manifest listed is removed (pinned in test_land_files.py).
- A copy that fails part way removes the files this run copied, writes no manifest at manifest_to,
  and leaves the folder's other files as they were.
- permissions: owner_only makes the manifest at manifest_to the owner's alone, as the landed files;
  without it both get the usual permissions.
- Beside a get_api landing, manifest_to lands without touching it (no landing.json refusal, since no
  manifest.json is written), and a name its manifest lists is still refused.
- In S3: manifest_to may be an 's3://' address; owner_only with one is refused.
"""

import hashlib
import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools import _api_landing, land_files
from dantron_etl.tools.land_files import LandFiles
from dantron_etl.tools.read_json import ReadJson

RATES = b"region,rate\r\nNorth,1.25\r\nSouth,1.30\r\n"
REPORT = bytes(range(256)) * 2
README = b"Reports for Partner A.\n"


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    folder = tmp_path / "inbox"
    folder.mkdir()
    (folder / "rates.csv").write_bytes(RATES)
    (folder / "report.xlsx").write_bytes(REPORT)
    return folder


@pytest.fixture
def delivery(tmp_path: Path) -> Path:
    """A delivery folder that already holds a file someone put there."""
    folder = tmp_path / "delivery"
    folder.mkdir()
    (folder / "readme.txt").write_bytes(README)
    return folder


@pytest.fixture
def records(tmp_path: Path) -> Path:
    folder = tmp_path / "records"
    folder.mkdir()
    return folder


def files(*paths: Path | str, names: list[str] | None = None) -> Ports:
    data: dict[str, Any] = {"path": [str(path) for path in paths]}
    if names is not None:
        data["name"] = names
    return Ports({"files": pl.DataFrame(data, schema={column: pl.String for column in data})})


def run(inputs: Ports, folder: Path | str, **extra: Any) -> pl.DataFrame:
    settings = {key: str(value) if isinstance(value, Path) else value for key, value in extra.items()}
    return run_tool(LandFiles(), inputs, {"folder": str(folder), **settings})["landed"]


def refused(inputs: Ports, folder: Path | str, error: type[Exception] = ConfigError, **extra: Any) -> str:
    with pytest.raises(error) as caught:
        run(inputs, folder, **extra)
    return str(caught.value)


def contents(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())} if folder.exists() else {}


def without_times(manifest: dict[str, Any]) -> dict[str, Any]:
    return {name: {**entry, "received_at": None} for name, entry in manifest.items()}


class TestWhereTheManifestGoes:
    def test_left_out_it_is_in_the_folder_and_given_it_is_at_manifest_to_with_the_same_content(
        self, inbox: Path, tmp_path: Path, records: Path
    ) -> None:
        run(files(inbox / "report.xlsx"), tmp_path / "in_folder")
        run(files(inbox / "report.xlsx"), tmp_path / "elsewhere", manifest_to=records / "report.json")
        assert sorted(contents(tmp_path / "in_folder")) == ["manifest.json", "report.xlsx"]
        assert contents(tmp_path / "elsewhere") == {"report.xlsx": REPORT}
        in_folder = json.loads((tmp_path / "in_folder" / "manifest.json").read_bytes())
        elsewhere = json.loads((records / "report.json").read_bytes())
        assert without_times(elsewhere) == without_times(in_folder)
        assert elsewhere["report.xlsx"]["received_at"]
        assert contents(records) == {"report.json": (records / "report.json").read_bytes()}, "no partial file is left"

    def test_read_json_reads_the_manifest_at_manifest_to(self, inbox: Path, delivery: Path, records: Path) -> None:
        run(files(inbox / "rates.csv", inbox / "report.xlsx"), delivery, manifest_to=records / "delivery.json")
        read = run_tool(ReadJson(), Ports({}), {"path": str(records / "delivery.json"), "key_column": "file"})["rows"]
        assert read["file"].to_list() == ["rates.csv", "report.xlsx"]
        assert read["sha256"].to_list()[1] == hashlib.sha256(REPORT).hexdigest()


class TestAnExistingFolder:
    def test_one_holding_other_files_keeps_them_and_gains_only_the_landed_file(self, inbox: Path, delivery: Path, records: Path) -> None:
        run(files(inbox / "report.xlsx"), delivery, manifest_to=records / "delivery.json")
        assert contents(delivery) == {"readme.txt": README, "report.xlsx": REPORT}

    def test_an_empty_one_gains_only_the_landed_file(self, inbox: Path, tmp_path: Path, records: Path) -> None:
        (tmp_path / "empty").mkdir()
        run(files(inbox / "report.xlsx"), tmp_path / "empty", manifest_to=records / "delivery.json")
        assert contents(tmp_path / "empty") == {"report.xlsx": REPORT}

    def test_a_landed_name_already_there_is_refused_with_nothing_copied(self, inbox: Path, delivery: Path, records: Path) -> None:
        inputs = files(inbox / "rates.csv", inbox / "report.xlsx", names=["rates.csv", "readme.txt"])
        message = refused(inputs, delivery, DataError, manifest_to=records / "delivery.json")
        assert "refuses to replace" in message and "readme.txt" in message
        assert contents(delivery) == {"readme.txt": README} and contents(records) == {}

    def test_with_overwrite_a_landed_name_already_there_is_replaced(self, inbox: Path, delivery: Path, records: Path) -> None:
        run(files(inbox / "report.xlsx", names=["readme.txt"]), delivery, manifest_to=records / "delivery.json", overwrite=True)
        assert contents(delivery) == {"readme.txt": REPORT}


class TestRefusedBeforeAnythingIsCopied:
    @pytest.mark.parametrize("inside", ["manifest.json", "sub/manifest.json", "."])
    def test_a_manifest_to_inside_the_folder(self, inbox: Path, delivery: Path, inside: str) -> None:
        (delivery / "sub").mkdir()
        message = refused(files(inbox / "report.xlsx"), delivery, manifest_to=delivery / inside)
        assert "inside the landing folder" in message and "leave manifest_to out" in message
        assert sorted(path.name for path in delivery.iterdir()) == ["readme.txt", "sub"]
        assert not any((delivery / "sub").iterdir())

    def test_inside_the_folder_written_in_other_capitals(self, inbox: Path, delivery: Path) -> None:
        upper = str(delivery).replace("delivery", "DELIVERY")
        assert "inside the landing folder" in refused(files(inbox / "report.xlsx"), delivery, manifest_to=f"{upper}/m.json")
        assert contents(delivery) == {"readme.txt": README}

    @pytest.mark.skipif(os.name == "nt", reason="making a link needs extra rights on Windows")
    def test_inside_the_folder_through_a_link(self, inbox: Path, delivery: Path, tmp_path: Path) -> None:
        (tmp_path / "shortcut").symlink_to(delivery, target_is_directory=True)
        assert "inside the landing folder" in refused(files(inbox / "report.xlsx"), delivery, manifest_to=tmp_path / "shortcut" / "m.json")
        assert contents(delivery) == {"readme.txt": README}

    def test_a_sibling_whose_name_starts_like_the_folders_is_accepted(self, inbox: Path, delivery: Path, tmp_path: Path) -> None:
        (tmp_path / "delivery_records").mkdir()
        run(files(inbox / "report.xlsx"), delivery, manifest_to=tmp_path / "delivery_records" / "m.json")
        assert (tmp_path / "delivery_records" / "m.json").is_file()

    def test_a_path_in_a_zip_archive(self, inbox: Path, delivery: Path, tmp_path: Path) -> None:
        message = refused(files(inbox / "report.xlsx"), delivery, manifest_to=f"{tmp_path}/records.zip!m.json")
        assert "'.zip!'" in message and "inside a zip archive" in message
        assert contents(delivery) == {"readme.txt": README}

    def test_given_with_manifest(self, inbox: Path, delivery: Path, records: Path) -> None:
        message = refused(files(inbox / "report.xlsx"), delivery, manifest="files.json", manifest_to=records / "m.json")
        assert "'manifest'" in message and "'manifest_to'" in message and "Give one of them" in message

    @pytest.mark.parametrize(("name", "said"), [("m.csv", "does not end in '.json'"), ("landing.json", "the name get_api keeps")])
    def test_a_name_no_manifest_can_have(self, inbox: Path, delivery: Path, records: Path, name: str, said: str) -> None:
        assert said in refused(files(inbox / "report.xlsx"), delivery, manifest_to=records / name)

    def test_a_folder_at_manifest_to(self, inbox: Path, delivery: Path, records: Path) -> None:
        (records / "m.json").mkdir()
        assert "it is a folder, not a file" in refused(files(inbox / "report.xlsx"), delivery, manifest_to=records / "m.json")
        assert contents(delivery) == {"readme.txt": README}

    def test_its_folder_missing_is_refused_and_made_with_make_folders(self, inbox: Path, delivery: Path, tmp_path: Path) -> None:
        target = tmp_path / "records" / "2026-01" / "m.json"
        message = refused(files(inbox / "report.xlsx"), delivery, manifest_to=target)
        assert "does not exist" in message and "make_folders: true" in message
        assert contents(delivery) == {"readme.txt": README} and not (tmp_path / "records").exists()
        run(files(inbox / "report.xlsx"), delivery, manifest_to=target, make_folders=True)
        assert target.is_file()

    def test_a_file_in_the_way_of_its_folder_is_refused_with_make_folders(self, inbox: Path, delivery: Path, tmp_path: Path) -> None:
        (tmp_path / "records").write_bytes(b"a file")
        message = refused(files(inbox / "report.xlsx"), delivery, manifest_to=tmp_path / "records" / "m.json", make_folders=True)
        assert "is a file, not a folder" in message and "'manifest_to'" in message
        assert contents(delivery) == {"readme.txt": README}


class TestAManifestAlreadyAtManifestTo:
    def test_refused_without_overwrite_and_replaced_with_it(self, inbox: Path, delivery: Path, records: Path) -> None:
        run(files(inbox / "rates.csv"), delivery, manifest_to=records / "m.json")
        message = refused(files(inbox / "report.xlsx"), delivery, manifest_to=records / "m.json")
        assert "a manifest is already there" in message and "overwrite: true" in message
        assert sorted(contents(delivery)) == ["rates.csv", "readme.txt"]
        run(files(inbox / "report.xlsx"), delivery, manifest_to=records / "m.json", overwrite=True)
        assert list(json.loads((records / "m.json").read_bytes())) == ["report.xlsx"]

    def test_overwrite_never_removes_a_file_this_run_does_not_land(self, inbox: Path, delivery: Path, records: Path) -> None:
        run(files(inbox / "rates.csv"), delivery, manifest_to=records / "m.json")
        run(files(inbox / "report.xlsx"), delivery, manifest_to=records / "m.json", overwrite=True)
        assert contents(delivery) == {"rates.csv": RATES, "readme.txt": README, "report.xlsx": REPORT}

    @pytest.mark.parametrize(
        "there",
        [
            json.dumps({"page-0001.json": {"request": None, "source": "x", "method": "GET", "status": 200, "received_at": "",
                                           "bytes": 1, "sha256": "0", "rows": 0, "page": 1}}).encode(),
            b"not json",
        ],
        ids=["another_steps_manifest", "not_json"],
    )
    def test_one_land_files_did_not_write_is_refused_even_with_overwrite(
        self, inbox: Path, delivery: Path, records: Path, there: bytes
    ) -> None:
        (records / "m.json").write_bytes(there)
        for overwrite in (False, True):
            message = refused(files(inbox / "report.xlsx"), delivery, manifest_to=records / "m.json", overwrite=overwrite)
            assert "was not written by land_files" in message
        assert (records / "m.json").read_bytes() == there and contents(delivery) == {"readme.txt": README}


def test_a_copy_that_fails_removes_its_copies_writes_no_manifest_and_leaves_the_rest(
    inbox: Path, delivery: Path, records: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put = land_files.put_file

    def damaged(tool: str, path: str, data: bytes, config: Any) -> None:
        put(tool, path, data[:-1] if path.endswith("report.xlsx") else data, config)

    monkeypatch.setattr(land_files, "put_file", damaged)
    message = refused(files(inbox / "rates.csv", inbox / "report.xlsx"), delivery, manifest_to=records / "m.json")
    assert "the copy does not match what was read" in message
    assert contents(delivery) == {"readme.txt": README} and contents(records) == {}


@pytest.mark.skipif(os.name == "nt", reason="Windows has no owner-only permission for a file")
def test_owner_only_makes_the_manifest_at_manifest_to_the_owners_alone(inbox: Path, tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        for name, extra in (("mine", {"permissions": "owner_only"}), ("shared", {})):
            (tmp_path / name).mkdir()
            run(files(inbox / "report.xlsx"), tmp_path / name, manifest_to=tmp_path / f"{name}.json", **extra)
    finally:
        os.umask(old)

    def mode(path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    assert (mode(tmp_path / "mine.json"), mode(tmp_path / "mine" / "report.xlsx")) == (0o600, 0o600)
    assert (mode(tmp_path / "shared.json"), mode(tmp_path / "shared" / "report.xlsx")) == (0o644, 0o644)


class TestBesideAGetApiLanding:
    @pytest.fixture
    def answers(self, tmp_path: Path) -> Path:
        folder = tmp_path / "answers"
        answer = _api_landing.Answer(0, None, 1, "GET", "https://api.example.com/rates", 200, "2026-02-01T06:00:00Z", b'{"data": []}', 0)
        settings = _api_landing.landing_settings("GET", "json", "data", [(None, None)])
        _api_landing.land("get_api", str(folder), [answer], ["page-0001.json"], settings, {})
        return folder

    def test_it_lands_beside_it_and_leaves_it_alone(self, inbox: Path, answers: Path, records: Path) -> None:
        before = contents(answers)
        run(files(inbox / "report.xlsx"), answers, manifest_to=records / "m.json")
        assert contents(answers) == {**before, "report.xlsx": REPORT}

    def test_a_name_its_manifest_lists_is_refused_even_with_overwrite(self, inbox: Path, answers: Path, records: Path) -> None:
        before = contents(answers)
        for overwrite in (False, True):
            inputs = files(inbox / "report.xlsx", names=["page-0001.json"])
            assert "lists that name" in refused(inputs, answers, DataError, manifest_to=records / "m.json", overwrite=overwrite)
        assert contents(answers) == before and contents(records) == {}


class TestS3:
    @pytest.fixture
    def bucket(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
        boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        (tmp_path / "aws_config").write_bytes(b"[default]\nregion = us-east-1\n")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws_config"))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws_credentials"))
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        with moto.mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket="example-bucket")
            yield client

    def test_a_manifest_to_in_s3(self, inbox: Path, delivery: Path, bucket: Any) -> None:
        run(files(inbox / "report.xlsx"), delivery, manifest_to="s3://example-bucket/records/m.json")
        assert contents(delivery) == {"readme.txt": README, "report.xlsx": REPORT}
        stored = json.loads(bucket.get_object(Bucket="example-bucket", Key="records/m.json")["Body"].read())
        assert list(stored) == ["report.xlsx"]
        assert "a manifest is already there" in refused(files(inbox / "rates.csv"), delivery, manifest_to="s3://example-bucket/records/m.json")

    # Windows refuses owner_only first, in its own words, before the address is looked at.
    @pytest.mark.skipif(os.name == "nt", reason="owner_only is refused on Windows before the address is looked at")
    def test_owner_only_with_an_s3_manifest_to_is_refused(self, inbox: Path, delivery: Path) -> None:
        message = refused(files(inbox / "report.xlsx"), delivery, manifest_to="s3://example-bucket/records/m.json", permissions="owner_only")
        assert "who may open an object in a bucket" in message
        assert contents(delivery) == {"readme.txt": README}
