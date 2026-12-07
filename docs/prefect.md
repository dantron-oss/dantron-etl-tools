# Running under Prefect

Prefect runs a chain, or one pipeline, on a schedule, somewhere other than your own computer. One
command writes the two files it needs. The library itself never needs Prefect: install Prefect
where the flow runs.

## Converting a chain or a pipeline

From inside the project:

```bash
dantron-etl prefect weekly_report --pool process
```

It writes two files next to `etl-project.yaml`:

- **`weekly_report_flow.py`**, the flow. For a chain, one task per pipeline, each started once the
  pipelines it runs `after` have finished. For a pipeline, one task. The chain's parameters are the
  flow's parameters, with the chain file's defaults, so Prefect's form shows them. The date today()
  gives and the moment run_started() gives are read once, in the flow, and every task gets the same
  ones. A value a chain takes from a pipeline (`from_pipelines`) is read once that pipeline has
  finished, and the chain is checked again with it, as `run --write` does.
- **`prefect.yaml`**, the deployment: the work pool, where the code comes from, and the
  environment variables the pipelines read.

Both files are yours to read and change. Running the command again refuses to replace either one;
add `--overwrite` to replace both. For a second chain in the same project, move `prefect.yaml` aside,
run the command for it, and copy the new entry under `deployments:` into the first file.

Each task runs its pipeline for real and saves the run, exactly as `dantron-etl run <name> --write`
does. It then posts a short report to Prefect as an artifact, shown on the flow run's Artifacts tab:

- how the run ended, and the reason when it did not finish;
- each writer, what it writes, and how many rows it was given;
- the line that opens the saved run in the viewer, such as
  `dantron-etl view --run output_files/runs/revenue`.

A pipeline that fails posts its report first, then fails. The pipelines waiting for it do not
start, and the flow ends as failed.

The command prints what to run next:

```bash
prefect work-pool create process-pool --type process   # once
prefect worker start --pool process-pool               # keep it running
prefect deploy --name weekly_report
prefect deployment run 'weekly_report/weekly_report'
```

`--pool` names the kind of work pool. `--repository https://github.com/team/reports.git` makes
each flow run clone the code from git first. A repository address holding a password or token is
refused: the file is committed, so a private repository's token comes from a Prefect Secret block
instead.

### Credentials

A pipeline file never holds a credential; it names the environment variable that does. The
command lists every one the pipelines read, by name only: each table step's `connection` (or the
variables its parts name), each web step's `url_from`, `auth` and `header_from`, and the AWS
variables when a step, or the runs folder, reaches an `s3://` address
(`GOOGLE_APPLICATION_CREDENTIALS` for `gs://`, `AZURE_STORAGE_CONNECTION_STRING` for `az://`). In `prefect.yaml`, each variable takes its
value from a Prefect Secret block named after it in lowercase with dashes:

```yaml fragment
env:
  TARGET_DB: "{{ prefect.blocks.secret.target-db }}"
```

Make each block once, in the Prefect UI (Blocks, then Secret), or from Python:

```python
from prefect.blocks.system import Secret

Secret(value="postgresql://...").save("target-db")
```

Prefect sets the variables when a flow run starts. A value is never written into either file, even
when the variable is set where you ran the command.

The project's env file (`env_file: .env` in `etl-project.yaml`) is not read by the flow. Only the
`dantron-etl` command reads it, on your own computer; the flow calls the Python API, which uses the
environment Prefect gives it. The env file is kept out of git, so a clone on a worker does not have it
anyway: give each variable a Secret block as above.

### Opening a run in the viewer

Every run is saved where the project's `runs_folder` says, as when you run it yourself. Copy the
line from the task's artifact, run it on a computer with the library and access to that folder or
address, and the viewer opens that run.

## Your own server or laptop: `--pool process`

- **Pool type:** `process`. A worker you start runs each flow on the machine it runs on.
- **Code:** the worker works in the project folder the command was run in. Run the command on that
  machine, or give `--repository` to clone the code instead.
- **Install:** the worker's Python needs the library, at the version the command prints.
- **Runs:** the project's own runs folder is fine. `dantron-etl view` on that machine lists them.
- **Credentials:** from the Secret blocks, or set the variables in the worker's own environment and
  delete the `env` lines.

## Docker: `--pool docker`

- **Pool type:** `docker`. A worker starts a new container for each flow run.
- **Code:** `prefect deploy` builds an image of the project folder with Prefect's own Dockerfile and
  pushes it. Change `image_name` (marked `CHANGE-ME`) to your registry. A worker on the same machine
  can use the image without a push. Leave the runs folder and data files out of the image with a
  `.dockerignore`.
- **Install:** `EXTRA_PIP_PACKAGES` installs the library when each container starts. To build it into
  the image instead, put the same line in a `requirements.txt` in the project folder and delete
  `EXTRA_PIP_PACKAGES`.
- **Runs:** a container's folders are gone when it ends. Set `runs_folder` to a folder on a volume
  mounted into every container, or to cloud storage.
- **Credentials:** the Secret blocks, as above.

## Kubernetes: `--pool kubernetes`

- **Pool type:** `kubernetes`. A worker in the cluster starts a job for each flow run.
- **Code and install:** an image, as for Docker. The cluster must be able to pull it.
- **Runs:** a volume every job mounts, or cloud storage.
- **Credentials:** the Secret blocks, or Kubernetes secrets the job's environment reads.

## Prefect's own machines: `--pool managed`

- **Pool type:** `prefect:managed`, on Prefect Cloud. Prefect starts the machine; no worker to run.
- **Code:** cloned from git. Give `--repository`; without it, `prefect.yaml` holds a `CHANGE-ME`
  address to fill in.
- **Install:** `pip_packages` installs the library at the version the command prints, with the extras
  the pipelines need.
- **Runs:** the machine keeps nothing. Set `runs_folder` to cloud storage.
- **Credentials:** the Secret blocks.

## AWS ECS: `--pool ecs`

- **Pool type:** `ecs:push`. Prefect Cloud starts an ECS task for each flow run; no worker to run.
- **Code and install:** an image, as for Docker, pushed to a registry ECS can pull from, such as ECR.
- **Runs:** an S3 address, `runs_folder: s3://bucket/runs`.
- **Credentials:** the Secret blocks. For S3, a task role that grants access is better than keys:
  then delete the `AWS_` lines.

## Google Cloud Run: `--pool cloud-run`

- **Pool type:** `cloud-run:push`. Prefect Cloud starts a Cloud Run job for each flow run.
- **Code and install:** an image, as for Docker, in Artifact Registry.
- **Runs:** a Cloud Storage address, `runs_folder: gs://bucket/runs`.
- **Credentials:** the Secret blocks, or the job's service account.

## Azure Container Instances: `--pool aci`

- **Pool type:** `azure-container-instance:push`. Prefect Cloud starts a container group for each
  flow run.
- **Code and install:** an image, as for Docker, in a registry Azure can pull from.
- **Runs:** an Azure Storage address, `runs_folder: az://container/runs`.
- **Credentials:** the Secret blocks, or the container group's managed identity.

## From Python

`dantron_etl.scheduling` holds what the written flow calls: `run_task` runs one pipeline for real,
alone or in a chain, saves the run and returns its report; `run_alone` runs a pipeline on its own;
`run_date` is a chain's one date; `environment_names` lists the variables a loaded pipeline reads;
`write_prefect` is the command.
