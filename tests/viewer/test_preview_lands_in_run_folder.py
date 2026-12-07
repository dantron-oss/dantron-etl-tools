"""A preview never changes anything outside the viewer: get_api's land_to lands in the run's own folder.

A project on disk starts with get_api, pointed at a server on this computer, with land_to set. The
rules pinned here, each with its mirror:

- A preview (the viewer's, and 'dantron-etl run' without --write) does not make, write or replace the
  land_to folder. A land_to folder an earlier real run landed in stays byte for byte the same, even
  with overwrite: true. The saved run holds the landed answers, landing.json and the manifest under
  'landed/<step id>', and the rows are the same as a real run's.
- Mirror: a real run (confirmed digest, and 'run --write') lands in land_to as before.
- Mirror: run_pipeline called by a script lands in land_to as before.
- Two get_api steps in one preview land in two folders, never one.
- The step's event in a preview carries a note saying where the answers went; a real run's does not.
  The run's record and page name the run folder copy.
- A local land_to is checked in a preview as a real landing checks it, without writing, and the
  preview still finishes: a manifest there without overwrite, another step's manifest, a file of a
  landed name someone else put there, a missing folder above without make_folders, and a land_to
  that is a file each add a note "the real run will be refused: ...". Mirrors: overwrite, a file of
  another name, make_folders and a clean land_to give no such note; a real run carries none.
- An s3:// land_to in a preview lands on this computer, in the run folder: no call to storage is
  made for landing, nothing is written to the bucket, and a note says the real folder was not checked.
- A step that lands with no step running (no runner) while a preview names a folder is refused.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from dantron_etl import load_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.cli import main
from dantron_etl.preview import PAGE_NAME
from dantron_etl.preview_landing import landed_folder_name, preview_lands_in, running_step
from dantron_etl.tools import _api_landing
from dantron_etl.tools.get_api import GetApi
from dantron_etl.viewer.project import load_entry, load_project
from dantron_etl.viewer.live import LIVE_FOLDER
from dantron_etl.viewer.runs import RUN_FILE, execute, writes, writes_digest

NAME = "rates"
ANSWER = b'{"data": [{"region": "North", "amount": 1234.56}, {"region": "South", "amount": 0.10}]}'
OTHER = b'{"data": [{"region": "North", "amount": 7.5}]}'


def every_file(folder: Path) -> dict[str, bytes]:
    """Each file under ``folder``, by its path inside it, with its bytes."""
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


def step(step_id: str, url: str, land_to: str, **extra: Any) -> str:
    settings = ", ".join(f"{key}: {json.dumps(value)}" for key, value in {"url": url, "records_at": "data", "make_folders": True,
                                                                         "land_to": land_to, **extra}.items())
    return (
        f"  - id: {step_id}\n"
        "    tool: get_api\n"
        f"    config: {{{settings}}}\n"
        f"  - id: {step_id}_check\n"
        "    tool: assert_rows\n"
        "    config: {predicate: 'len([region]) > 0', label: named}\n"
        f"    inputs: {{rows: {step_id}.rows}}\n"
    )


def write_project(root: Path, *steps: str) -> Any:
    (root / "pipelines").mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_bytes(b"")
    (root / "pipelines" / f"{NAME}.yaml").write_bytes(
        ("name: Rates\nsteps:\n" + "".join(steps)).encode("utf-8")
    )
    return load_project(root)


@pytest.fixture
def served(api_server: Any) -> Any:
    api_server.answer("/rates", raw=ANSWER)
    api_server.answer("/other", raw=OTHER)
    return api_server


@pytest.fixture
def project(tmp_path: Path, served: Any) -> Any:
    return write_project(tmp_path / "project", step("fetch", served.url("/rates"), "landed/2026-01"))


def real(project: Any) -> Any:
    entry = project.pipelines[NAME]
    digest = writes_digest(writes(load_entry(project, entry), project.root))
    return execute(project, entry, "real", confirm_digest=digest)


def saved_rows(record: Any) -> Any:
    import polars as pl

    return pl.read_parquet(next(record.directory.rglob("fetch*rows*.parquet")))


def run_json(record: Any) -> dict[str, Any]:
    return json.loads((record.directory / RUN_FILE).read_bytes())


class TestAPreviewLandsInItsOwnRun:
    def test_the_land_to_folder_is_never_made(self, project: Any) -> None:
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.outcome == "finished", record.message
        assert not (project.root / "landed").exists()

    def test_the_run_folder_holds_the_answers_and_the_manifest(self, project: Any) -> None:
        record = execute(project, project.pipelines[NAME], "preview")
        landed = record.directory / "landed" / "fetch"
        assert sorted(every_file(landed)) == ["landing.json", "manifest.json", "page-0001.json"]
        assert (landed / "page-0001.json").read_bytes() == ANSWER
        assert json.loads((landed / "manifest.json").read_bytes())["page-0001.json"]["rows"] == 2

    def test_no_hidden_folder_is_left_beside_the_runs(self, project: Any) -> None:
        execute(project, project.pipelines[NAME], "preview")
        # Beside the run, only the run's live progress file, kept for the viewer (live.py).
        assert sorted(path.name for path in project.runs_folder.iterdir()) == sorted([NAME, LIVE_FOLDER])
        assert [path.name.split(".")[0] for path in (project.runs_folder / LIVE_FOLDER).iterdir()] == ["pipeline"]

    def test_the_rows_are_the_rows_a_real_run_gives(self, project: Any) -> None:
        previewed = execute(project, project.pipelines[NAME], "preview")
        rows = saved_rows(previewed)
        ran = real(project)
        assert ran.outcome == "finished", ran.message
        assert saved_rows(ran).equals(rows)

    def test_a_folder_a_real_run_landed_in_is_left_byte_for_byte(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01", overwrite=True))
        assert real(project).outcome == "finished"
        folder = project.root / "landed" / "2026-01"
        before = every_file(folder)
        assert "manifest.json" in before
        served.routes.pop("/rates")
        served.answer("/rates", raw=OTHER)  # a different answer: a landing would change the files
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.outcome == "finished", record.message
        assert every_file(folder) == before
        assert (record.directory / "landed" / "fetch" / "page-0001.json").read_bytes() == OTHER

    def test_nothing_outside_the_runs_folder_changes(self, tmp_path: Path, served: Any) -> None:
        """The promise docs/concepts.md makes: a preview never changes anything outside the run it saves."""
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01", overwrite=True))
        assert real(project).outcome == "finished"
        runs = project.runs_folder.relative_to(project.root).as_posix()

        def outside() -> dict[str, bytes]:
            return {name: data for name, data in every_file(project.root).items() if not name.startswith(runs)}

        before = outside()
        served.routes.pop("/rates")
        served.answer("/rates", raw=OTHER)
        assert execute(project, project.pipelines[NAME], "preview").outcome == "finished"
        assert outside() == before

    def test_a_folder_holding_a_manifest_does_not_stop_a_preview(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01"))
        assert real(project).outcome == "finished"
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.outcome == "finished", record.message

    def test_two_steps_land_in_two_folders(self, tmp_path: Path, served: Any) -> None:
        project = write_project(
            tmp_path / "p",
            step("fetch", served.url("/rates"), "landed/one"),
            step("fetch_other", served.url("/other"), "landed/two"),
        )
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.outcome == "finished", record.message
        assert (record.directory / "landed" / "fetch" / "page-0001.json").read_bytes() == ANSWER
        assert (record.directory / "landed" / "fetch_other" / "page-0001.json").read_bytes() == OTHER
        assert not (project.root / "landed").exists()

    def test_a_failed_preview_keeps_what_was_landed_in_its_failed_run(self, tmp_path: Path, served: Any) -> None:
        text = step("fetch", served.url("/rates"), "landed/2026-01").replace("len([region]) > 0", "[amount] > 1000")
        project = write_project(tmp_path / "p", text)
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.outcome == "failed"
        assert record.directory.name == f"{NAME}.failed"
        assert (record.directory / "landed" / "fetch" / "page-0001.json").read_bytes() == ANSWER
        assert run_json(record)["landed"] == {"fetch": str(record.directory / "landed" / "fetch")}
        assert not (project.root / "landed").exists()


class TestARealRunStillLandsInLandTo:
    def test_a_confirmed_real_run_lands_in_land_to(self, project: Any) -> None:
        record = real(project)
        assert record.outcome == "finished", record.message
        assert (project.root / "landed" / "2026-01" / "page-0001.json").read_bytes() == ANSWER
        assert not (record.directory / "landed").exists()
        assert "landed" not in run_json(record)

    def test_run_pipeline_called_by_a_script_lands_in_land_to(self, tmp_path: Path, served: Any) -> None:
        folder = tmp_path / "landed"
        spec = load_pipeline(
            {
                "name": "a flow",
                "steps": [
                    {"id": "fetch", "tool": "get_api",
                     "config": {"url": served.url("/rates"), "records_at": "data", "land_to": str(folder)}},
                    {"id": "check", "tool": "assert_rows",
                     "config": {"predicate": "len([region]) > 0", "label": "named"}, "inputs": {"rows": "fetch.rows"}},
                ],
            }
        )
        trace = run_pipeline(spec)
        assert (folder / "page-0001.json").read_bytes() == ANSWER
        assert not any("a preview" in note for note in trace.event("fetch").notes)


class TestTheCommand:
    def test_run_without_write_does_not_touch_land_to(self, project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(project.root)
        assert main(["run", NAME]) == 0
        assert not (project.root / "landed").exists()
        assert (project.runs_folder / NAME / "landed" / "fetch" / "page-0001.json").read_bytes() == ANSWER

    def test_run_with_write_lands_in_land_to(self, project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(project.root)
        assert main(["run", NAME, "--write", "--yes"]) == 0
        assert (project.root / "landed" / "2026-01" / "page-0001.json").read_bytes() == ANSWER


class TestItIsShown:
    NOTE = "a preview: the answers were landed in this run's folder, under 'landed/fetch', not in '"

    def test_the_preview_event_carries_the_note(self, project: Any) -> None:
        events: list[Any] = []
        execute(project, project.pipelines[NAME], "preview", sink=events.append)
        (event,) = [one for one in events if one.step_id == "fetch"]
        assert [note for note in event.notes if note.startswith(self.NOTE)] == [
            f"{self.NOTE}{project.root / 'landed' / '2026-01'}', which a preview never changes"
        ]

    def test_a_real_run_event_has_no_such_note(self, project: Any) -> None:
        entry = project.pipelines[NAME]
        events: list[Any] = []
        digest = writes_digest(writes(load_entry(project, entry), project.root))
        execute(project, entry, "real", confirm_digest=digest, sink=events.append)
        (event,) = [one for one in events if one.step_id == "fetch"]
        assert event.notes == ()

    def test_the_record_and_the_page_point_at_the_run_folder_copy(self, project: Any) -> None:
        record = execute(project, project.pipelines[NAME], "preview")
        copy = record.directory / "landed" / "fetch"
        assert run_json(record)["landed"] == {"fetch": str(copy)}
        page = (record.directory / PAGE_NAME).read_text(encoding="utf-8")
        section = page.split('data-step="fetch"', 1)[1].split("</section>", 1)[0]
        assert "Landed in this run" in section
        assert str(copy).replace("&", "&amp;") in section
        other = page.split('data-step="fetch_check"', 1)[1].split("</section>", 1)[0]
        assert "Landed in this run" not in other

    def test_a_real_run_page_has_no_landed_section(self, project: Any) -> None:
        record = real(project)
        assert "Landed in this run" not in (record.directory / PAGE_NAME).read_text(encoding="utf-8")


REFUSED = "the real run will be refused: "


def previewed_notes(project: Any) -> tuple[str, ...]:
    """The notes on the get_api step's event in a preview, which must still finish."""
    events: list[Any] = []
    record = execute(project, project.pipelines[NAME], "preview", sink=events.append)
    assert record.outcome == "finished", record.message
    (event,) = [one for one in events if one.step_id == "fetch"]
    return event.notes


def refusals(notes: tuple[str, ...]) -> list[str]:
    return [note for note in notes if note.startswith(REFUSED)]


class TestAPreviewSaysWhatTheRealRunWillMeet:
    """A local land_to is checked as a real landing checks it, without writing; the preview is never refused."""

    def landed_once(self, tmp_path: Path, served: Any, **extra: Any) -> Any:
        """A project whose land_to an earlier real run landed in, then given ``extra`` settings."""
        root = tmp_path / "p"
        write_project(root, step("fetch", served.url("/rates"), "landed/2026-01"))
        assert real(load_project(root)).outcome == "finished"
        return write_project(root, step("fetch", served.url("/rates"), "landed/2026-01", **extra))

    def test_a_manifest_already_there_without_overwrite(self, tmp_path: Path, served: Any) -> None:
        project = self.landed_once(tmp_path, served)
        folder = project.root / "landed" / "2026-01"
        before = every_file(folder)
        (note,) = refusals(previewed_notes(project))
        assert f"'{folder}': it already holds a manifest.json" in note
        assert "set overwrite: true" in note
        assert every_file(folder) == before

    def test_mirror_a_manifest_already_there_with_overwrite(self, tmp_path: Path, served: Any) -> None:
        project = self.landed_once(tmp_path, served, overwrite=True)
        assert refusals(previewed_notes(project)) == []

    def test_mirror_a_clean_land_to_gives_no_such_note(self, project: Any) -> None:
        notes = previewed_notes(project)
        assert refusals(notes) == []
        assert len(notes) == 1  # only where the answers went
        assert not (project.root / "landed").exists()

    def test_another_steps_manifest(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01", overwrite=True))
        folder = project.root / "landed" / "2026-01"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_bytes(b"{}")
        (note,) = refusals(previewed_notes(project))
        assert "has no landing.json beside it, so get_api did not write it" in note
        assert sorted(every_file(folder)) == ["manifest.json"]

    def test_a_file_of_the_same_name_someone_else_put_there(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01"))
        folder = project.root / "landed" / "2026-01"
        folder.mkdir(parents=True)
        (folder / "page-0001.json").write_bytes(b"by hand")
        (note,) = refusals(previewed_notes(project))
        assert "refuses to land 'page-0001.json'" in note and "a file of that name is already there" in note
        assert every_file(folder) == {"page-0001.json": b"by hand"}

    def test_mirror_a_file_of_another_name_is_no_matter(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01"))
        folder = project.root / "landed" / "2026-01"
        folder.mkdir(parents=True)
        (folder / "notes.txt").write_bytes(b"by hand")
        assert refusals(previewed_notes(project)) == []

    def test_the_folder_above_is_missing_without_make_folders(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01", make_folders=False))
        (note,) = refusals(previewed_notes(project))
        assert "the folder" in note and "it goes in does not exist" in note and "make_folders: true" in note
        assert not (project.root / "landed").exists()

    def test_mirror_the_folder_above_is_missing_with_make_folders(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed/2026-01", make_folders=True))
        assert refusals(previewed_notes(project)) == []
        assert not (project.root / "landed").exists()

    def test_land_to_is_a_file(self, tmp_path: Path, served: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "landed"))
        (project.root / "landed").write_bytes(b"a file")
        (note,) = refusals(previewed_notes(project))
        assert "it is a file, not a folder" in note
        assert (project.root / "landed").read_bytes() == b"a file"

    def test_a_real_run_carries_no_such_note(self, tmp_path: Path, served: Any) -> None:
        project = self.landed_once(tmp_path, served, overwrite=True)
        entry = project.pipelines[NAME]
        events: list[Any] = []
        digest = writes_digest(writes(load_entry(project, entry), project.root))
        assert execute(project, entry, "real", confirm_digest=digest, sink=events.append).outcome == "finished"
        assert all(not one.notes for one in events)


class TestS3LandTo:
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

    def test_a_preview_writes_nothing_to_the_bucket(
        self, tmp_path: Path, served: Any, bucket: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "s3://example-bucket/landed/2026-01"))
        events: list[Any] = []
        calls: list[str] = []
        for name in ("stored_size", "read_bytes", "upload", "remove_if_there"):
            monkeypatch.setattr(_api_landing, name, lambda *args, name=name, **kw: calls.append(name))
        record = execute(project, project.pipelines[NAME], "preview", sink=events.append)
        assert record.outcome == "finished", record.message
        assert calls == []  # no call to storage for landing: not a write, not a look at the folder
        assert bucket.list_objects_v2(Bucket="example-bucket").get("KeyCount") == 0
        assert (record.directory / "landed" / "fetch" / "page-0001.json").read_bytes() == ANSWER
        (event,) = [one for one in events if one.step_id == "fetch"]
        assert event.notes[1] == (
            "the real folder 's3://example-bucket/landed/2026-01' was not checked: a preview makes no call to S3. "
            "A real run checks it before any request"
        )

    def test_a_real_run_lands_in_the_bucket(self, tmp_path: Path, served: Any, bucket: Any) -> None:
        project = write_project(tmp_path / "p", step("fetch", served.url("/rates"), "s3://example-bucket/landed/2026-01"))
        assert real(project).outcome == "finished"
        keys = [item["Key"] for item in bucket.list_objects_v2(Bucket="example-bucket")["Contents"]]
        assert "landed/2026-01/page-0001.json" in keys


class TestTheFolderOfTheStep:
    def test_a_safe_step_id_is_the_folder_name(self) -> None:
        assert landed_folder_name("fetch_rates-2") == "fetch_rates-2"

    def test_two_ids_that_differ_only_in_unsafe_characters_get_two_names(self) -> None:
        one, two = landed_folder_name("fetch rates"), landed_folder_name("fetch/rates")
        assert one != two
        assert one.startswith("fetch_rates-") and two.startswith("fetch_rates-")
        assert "/" not in two and " " not in one

    def test_a_preview_folder_with_no_step_running_is_refused(self, tmp_path: Path, served: Any) -> None:
        config = {"url": served.url("/rates"), "records_at": "data", "land_to": str(tmp_path / "real")}
        with preview_lands_in(tmp_path / "run"), pytest.raises(ConfigError, match="no step is running"):
            run_tool(GetApi(), Ports({}), config)
        assert not (tmp_path / "real").exists()

    def test_with_a_step_running_it_lands_in_the_step_folder(self, tmp_path: Path, served: Any) -> None:
        config = {"url": served.url("/rates"), "records_at": "data", "land_to": str(tmp_path / "real")}
        with preview_lands_in(tmp_path / "run"), running_step("fetch"):
            result = run_tool(GetApi(), Ports({}), config)
        assert (tmp_path / "run" / "fetch" / "page-0001.json").read_bytes() == ANSWER
        assert not (tmp_path / "real").exists()
        assert result["rows"].height == 2
