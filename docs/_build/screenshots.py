"""Take the screenshots of the viewer that docs/tour.md shows, from the lending library demo project.

Run it from the top of the checkout:

    uv run --with playwright==1.64.0 python docs/_build/screenshots.py

or `make screenshots`. Playwright is not one of the library's dependencies: `--with` adds it for
this one command only. Version 1.64.0 drives Chromium build 1248; if that browser is not on this
computer yet, `uv run --with playwright==1.64.0 playwright install chromium-headless-shell` fetches it.

What it does:

1. Copies examples/library to a temporary folder, so nothing is written into the checkout.
2. Starts the viewer on that copy, in this process, on a free port.
3. Drives the pages in a headless browser as a reader would: previews and runs the publish_week
   action, checks and runs the weekly_report chain, opens a pipeline's step, follows one card, opens
   the tool catalog. Every run is started from a page's own buttons.
4. Saves each picture to docs/images/tour/ and lists anything that went wrong in the browser: an
   error in the console, a script error on a page, or a button or a result that never appeared.

It renders and runs; it never changes data itself. It exits 1 when anything went wrong, so it also
serves as a check that the viewer's pages work in a real browser.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page, sync_playwright

CHECKOUT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CHECKOUT / "src"))

from dantron_etl.viewer.project import load_project  # noqa: E402 -- after the checkout's src is on the path
from dantron_etl.viewer.server import start_server  # noqa: E402

EXAMPLE = CHECKOUT / "examples" / "library"
SHOTS = CHECKOUT / "docs" / "images" / "tour"
WIDTH, HEIGHT = 1440, 900
#: How long a run started from a page may take before the script gives up on it, in milliseconds.
RUN_WAIT = 120_000
#: The line in the demo's settings that hands the chain's real run to the action.
CHAIN_LINE = "    chain: weekly_report\n"


class Tour:
    """The browser page, the viewer's address, and what went wrong on the way."""

    def __init__(self, page: Page, base: str) -> None:
        self.page = page
        self.base = base
        self.problems: list[str] = []
        self.where = "start"
        page.on("console", self._console)
        page.on("pageerror", lambda error: self.problems.append(f"{self.where}: script error on the page: {error}"))

    def _console(self, message: Any) -> None:
        if message.type in ("error", "warning"):
            self.problems.append(f"{self.where}: console {message.type}: {message.text}")

    def open(self, path: str, where: str) -> None:
        self.where = where
        self.page.goto(self.base + path)
        self.page.wait_for_load_state("load")

    def step(self, what: str, act: Callable[[], Any]) -> bool:
        """Do ``act``; on a timeout or a browser error, note what was being done and carry on."""
        try:
            act()
            return True
        except BrowserError as error:
            first = str(error).strip().splitlines()[0]
            self.problems.append(f"{self.where}: {what} did not happen: {first}")
            return False

    def shot(self, name: str, *, full: bool = False, clip: dict[str, float] | None = None) -> None:
        """Save the page, or the part ``clip`` names, as docs/images/tour/<name>.png."""
        self.page.wait_for_timeout(300)  # let a transition or a late paint settle
        target = SHOTS / f"{name}.png"
        if full:
            height = min(self.page.evaluate("document.documentElement.scrollHeight"), 1600)
            clip = {"x": 0, "y": 0, "width": WIDTH, "height": height}
            self.page.set_viewport_size({"width": WIDTH, "height": height})
            self.page.screenshot(path=str(target), clip=clip)
            self.page.set_viewport_size({"width": WIDTH, "height": HEIGHT})
        else:
            # A clip may reach below the window: it is cut from the whole page.
            self.page.screenshot(path=str(target), clip=clip, full_page=clip is not None)
        print(f"  saved {target.relative_to(CHECKOUT)} ({target.stat().st_size // 1024} KB)")


def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    with demo_copy() as root, sync_playwright() as playwright:
        server = start_server(load_project(root), port=0)
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": WIDTH, "height": HEIGHT}, color_scheme="light")
            tour = Tour(context.new_page(), server.url.rstrip("/"))
            print(f"The viewer is serving a copy of the demo at {server.url}")
            action(tour)
            chain(tour, root)
            pipeline(tour)
            home(tour)
            catalog(tour)
        finally:
            browser.close()
            server.shutdown()
    if tour.problems:
        print("\nWhat went wrong in the browser:")
        for problem in tour.problems:
            print(f"  - {problem}")
        return 1
    print("\nNo errors in the browser.")
    return 0


@contextmanager
def demo_copy() -> Iterator[Path]:
    """A fresh copy of the demo project: nothing in output/ but .gitkeep, and no saved runs."""
    with tempfile.TemporaryDirectory(prefix="tour-") as folder:
        root = Path(folder) / "library"
        shutil.copytree(EXAMPLE, root, ignore=shutil.ignore_patterns("output_files", "__pycache__"))
        for leftover in (root / "output").iterdir():
            if leftover.name != ".gitkeep":
                leftover.unlink()
        yield root


# ---------------------------------------------------------------------------
# The pages, in the order a reader meets them in the tour's story
# ---------------------------------------------------------------------------


def action(tour: Tour) -> None:
    """06 and 07: the publish_week action after a preview, and its real-run dialog; then run it."""
    page = tour.page
    tour.open("/actions/publish_week/", "the action page")
    if not tour.step("the preview starting", lambda: page.click('[data-act="preview"]')):
        return
    finished = ".status.finished, .status.failed, .status.refused"
    if not tour.step("the preview's end", lambda: page.wait_for_selector(finished, timeout=RUN_WAIT)):
        return
    if "finished" not in (page.get_attribute(".status", "class") or ""):
        tour.problems.append(f"the action page: the preview did not finish: {page.inner_text('.status')}")
    tour.shot("06-action-preview", clip=_down_to(page, "pre.output + p.hint", pad=24))

    if page.is_disabled('[data-act="real"]'):
        tour.problems.append("the action page: Run stayed closed after a preview that finished")
        return
    page.click('[data-act="real"]')
    if not tour.step("the real-run dialog", lambda: page.wait_for_selector("dialog.confirm[open]")):
        return
    page.fill("dialog.confirm input", "publish_week")
    tour.shot("07-action-real-run")
    page.click("dialog.confirm button.real")
    tour.step(
        "the real run's end",
        lambda: page.wait_for_function(
            "() => { const s = document.querySelector('.status');"
            " return s.textContent.includes('real run') && !s.textContent.startsWith('Running'); }",
            timeout=RUN_WAIT,
        ),
    )
    if "finished" not in (page.get_attribute(".status", "class") or ""):
        tour.problems.append(f"the action page: the real run did not finish: {page.inner_text('.status')}")


def chain(tour: Tour, root: Path) -> None:
    """04 and 05: the chain page with a Check shown, then its real-run dialog, then a real run."""
    page = tour.page
    tour.open("/weekly_report/", "the chain page")
    page.fill('[data-param="week"]', "2026-11-16")
    page.click('[data-chain-act="check"]')
    if tour.step("the Check result", lambda: page.wait_for_selector(".chainrun .plan .writes")):
        tour.shot("04-chain", clip=_down_to(page, ".chainrun", pad=24, most=1500))

    # The demo hands the chain's real run to its action, so its page has no Real run button. The
    # button is shown on the copy with that line taken out of the settings, and put back after.
    settings = root / "etl-project.yaml"
    written = settings.read_text(encoding="utf-8")
    if CHAIN_LINE not in written:
        tour.problems.append("the chain page: the settings no longer hand the chain to the action")
        return
    settings.write_text(written.replace(CHAIN_LINE, ""), encoding="utf-8")
    try:
        tour.open("/weekly_report/", "the chain page, without the action")
        if not tour.step("the Real run button", lambda: page.click('[data-chain-act="real"]')):
            return
        if not tour.step("the chain's real-run dialog", lambda: page.wait_for_selector("dialog.confirm[open]")):
            return
        page.fill("dialog.confirm input", "weekly_report")
        # The list of writes is long: a taller window shows the dialog whole, heading to buttons.
        page.set_viewport_size({"width": WIDTH, "height": 1100})
        page.locator("dialog.confirm").evaluate("dialog => { dialog.scrollTop = 0; }")
        tour.shot("05-chain-real-run")
        page.set_viewport_size({"width": WIDTH, "height": HEIGHT})
        page.click("dialog.confirm button.real")
        tour.step("the chain's run starting", lambda: page.wait_for_selector("ol.lines li", timeout=RUN_WAIT))
        # When the run ends the page loads itself again, with no progress lines on it.
        tour.step(
            "the chain page loading again after the run",
            lambda: page.wait_for_function("() => !document.querySelector('ol.lines li')", timeout=RUN_WAIT),
        )
        page.wait_for_load_state("load")
        boxes = page.locator(".graph .finished, .graph [class*=finished]").count()
        if boxes == 0:
            tour.problems.append("the chain page: after the real run no box says finished")
    finally:
        settings.write_text(written, encoding="utf-8")


def pipeline(tour: Tour) -> None:
    """02 and 03: a pipeline's run with the join step open on its card_not_found side, then one card."""
    page = tour.page
    tour.open("/loans_by_branch/", "the loans_by_branch pipeline's page")
    if not tour.step("the flow drawing", lambda: page.wait_for_selector("#node-with_member")):
        return
    # Give the flow more of the height, as a reader would by dragging the bar between the panes.
    grip = page.locator(".grip-h").bounding_box()
    if grip:
        page.mouse.move(grip["x"] + grip["width"] / 2, grip["y"] + grip["height"] / 2)
        page.mouse.down()
        page.mouse.move(grip["x"] + grip["width"] / 2, HEIGHT * 0.6, steps=8)
        page.mouse.up()
    page.click('[data-zoom="reset"]')
    page.click("#node-with_member")
    _centre(page, "#node-with_member")
    panel = '.stepdata[data-step="with_member"]'
    if not tour.step("the join step's rows", lambda: page.wait_for_selector(f"{panel}:not([hidden])")):
        return
    if not _open_port(tour, panel, "left_only"):
        return
    tour.shot("02-pipeline")

    page.click(".picker input.pick")
    page.fill(".picker input.pick", "1104")
    if not tour.step("the card to follow", lambda: page.click('.picks button[data-pick="1104"]')):
        return
    _open_port(tour, panel, "joined")
    rows = f"{panel} details[open] table.data tbody tr"
    tour.step(
        "only card 1104's rows",
        lambda: page.wait_for_function(
            "selector => { const rows = [...document.querySelectorAll(selector)];"
            " return rows.length > 0 && rows.every(row => row.textContent.includes('1104')); }",
            arg=rows,
        ),
    )
    tour.shot("03-follow-a-card")


def home(tour: Tour) -> None:
    """01: the home page, after a preview started from it."""
    page = tour.page
    tour.open("/", "the home page")
    button = '[data-run="preview"][data-pipeline="load_members"]'
    def preview() -> None:
        # The page loads itself again when the preview ends.
        with page.expect_navigation(timeout=RUN_WAIT):
            page.click(button)

    tour.step("a preview started from the home page", preview)
    page.wait_for_load_state("load")
    tour.shot("01-home", full=True)


def catalog(tour: Tour) -> None:
    """08: the tool catalog, open on make_groups."""
    page = tour.page
    tour.open("/catalog/", "the catalog page")
    tour.step("the make_groups entry", lambda: page.get_by_role("link", name="make_groups", exact=True).first.click())
    page.mouse.move(WIDTH - 1, HEIGHT - 1)  # no hover highlight left in the list
    tour.shot("08-catalog")


def _open_port(tour: Tour, panel: str, port: str) -> bool:
    """Close the open ports of a step's panel and open ``port``, as a reader clicks its heading."""
    page = tour.page
    wanted = page.locator(f"{panel} details", has=page.locator("summary .pill", has_text=port)).first
    if wanted.count() == 0:
        tour.problems.append(f"{tour.where}: the step shows no {port} port")
        return False
    for opened in page.locator(f"{panel} details[open]").all():
        opened.locator("summary").first.click()
    wanted.locator("summary").first.click()
    return tour.step(f"the {port} rows", lambda: wanted.locator("table.data tbody tr").first.wait_for())


def _centre(page: Page, selector: str) -> None:
    """Scroll the flow so ``selector`` sits in the middle of it, as dragging the canvas would."""
    page.locator(selector).evaluate("node => node.scrollIntoView({block: 'center', inline: 'center'})")


def _down_to(page: Page, selector: str, pad: int, most: int = HEIGHT) -> dict[str, float] | None:
    """A clip from the top of the page down to the bottom of ``selector``, at most ``most`` high."""
    page.evaluate("window.scrollTo(0, 0)")
    box = page.locator(selector).first.bounding_box()
    if box is None:
        return None
    return {"x": 0, "y": 0, "width": WIDTH, "height": min(most, box["y"] + box["height"] + pad)}


if __name__ == "__main__":
    sys.exit(main())
