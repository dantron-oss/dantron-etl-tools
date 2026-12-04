"""Running pipelines under a scheduler, such as Prefect, and writing the files a deployment needs.

Not imported by ``import`` of the library itself. It never imports a scheduler: the flow it writes
imports Prefect, and this package only writes it, as text.

- :func:`run_task` runs one pipeline for real, alone or as part of a chain, saves the run, and says
  how it went in a few lines of markdown, ending with the command that opens the run in the viewer.
- :func:`run_alone` runs one pipeline for real on its own and saves the run.
- :func:`run_date` is the one date every today() in a chain's run gives, read once in the flow.
- :func:`environment_names` and :func:`extras_needed` say what a pipeline needs where it runs.
- :func:`write_prefect` writes a Prefect flow and deployment for a chain or a pipeline.
"""

from .needs import environment_names, extras_needed
from .prefect_files import POOLS, PrefectFiles, write_prefect
from .task import TaskRun, run_alone, run_date, run_task

__all__ = [
    "POOLS",
    "PrefectFiles",
    "TaskRun",
    "environment_names",
    "extras_needed",
    "run_alone",
    "run_date",
    "run_task",
    "write_prefect",
]
