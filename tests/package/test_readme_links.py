"""README.md works on PyPI as well as on GitHub.

PyPI shows the README as the package's page, where a link relative to the repository leads nowhere
and an image relative to it does not load. So every link and image in it is a full address. Each one
into this repository must name a file that is really here, so the page never links to nothing.
"""

from __future__ import annotations

import re

from dantron_etl.paths import project_root

ROOT = project_root(__file__)
REPOSITORY = "https://github.com/dantron-oss/dantron-etl-tools/blob/main/"
RAW = "https://raw.githubusercontent.com/dantron-oss/dantron-etl-tools/main/"
_LINK = re.compile(r"(!?)\[[^\]]*\]\(([^)\s]+)\)")


def _links() -> list[tuple[bool, str]]:
    text = (ROOT / "README.md").read_text(encoding="utf8")
    return [(bang == "!", target) for bang, target in _LINK.findall(text)]


def test_the_readme_has_links_and_an_image_to_check() -> None:
    found = _links()
    assert any(image for image, _ in found)
    assert sum(1 for image, target in found if not image and target.startswith(REPOSITORY)) > 10


def test_every_link_and_image_is_a_full_address() -> None:
    relative = [target for _, target in _links() if not re.match(r"https?://|#|mailto:", target)]
    assert not relative, f"PyPI cannot follow these; write them in full: {relative}"


def test_every_address_into_the_repository_names_a_file_that_is_here() -> None:
    missing = []
    for image, target in _links():
        base = RAW if image else REPOSITORY
        if target.startswith(base):
            path = target[len(base) :].split("#")[0]
            if not (ROOT / path).exists():
                missing.append(target)
        elif target.startswith(("https://github.com/dantron-oss/dantron-etl-tools/", RAW)):
            missing.append(f"{target} (an image must use {RAW}, a link {REPOSITORY})")
    assert not missing, missing


def test_the_version_the_readme_installs_is_this_version() -> None:
    """The README is PyPI's page for each release, so the version it tells you to install is that one."""
    from dantron_etl import __version__

    text = (ROOT / "README.md").read_text(encoding="utf8")
    named = set(re.findall(r"dantron-etl-tools==([0-9][0-9.]*[0-9])", text)) | set(re.findall(r"`==([0-9][0-9.]*[0-9])`", text))
    assert named == {__version__}, f"README.md names {sorted(named)}; this is {__version__}"
