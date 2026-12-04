# Where runs are kept

Every run, preview or real, is saved so the viewer can show it: every step, its row counts, and the
rows at every port. `runs_folder` in `etl-project.yaml` says where. It can be one of three kinds of
place:

- a folder in the project, such as `output_files/runs` (the default);
- a full path, such as a mounted drive or a network share;
- an address in storage that lasts, such as `s3://bucket/etl-runs`.

A folder is fine when runs happen on your own computer. When they happen on a machine that goes away
when it stops, such as a short-lived cloud worker that Prefect starts, the runs go with it. Keep them
on a mounted drive or in storage instead, and the viewer opens them later, from any computer.

## A folder in the project

```yaml project
runs_folder: output_files/runs
```

Each pipeline keeps its last good run and its last failed one, in `<runs folder>/<pipeline>/` and
`<runs folder>/<pipeline>.failed/`. A good run replaces the one before it.

## A full path: a mounted drive or a share

```yaml project
runs_folder: /mnt/etl-runs
```

A full path is used as written. It can be any drive the computer has mounted: a network share, a
Windows share (`'\\server\share\etl-runs'`, or a drive letter such as `'R:\etl-runs'`), Amazon EFS,
Azure Files, Google Filestore, or a Kubernetes or Docker volume. Quote a Windows path in YAML.

Signing in is the drive's business: the run is saved there like any other file. Every computer that
mounts the same drive sees the same runs.

## Amazon S3, and stores that speak its language

```yaml project
runs_folder: s3://example-bucket/etl-runs
runs_storage:
  aws_profile: reporting
```

Each run is saved on this computer first, exactly as it is saved to a folder. Then every file is
uploaded to a folder of the run's own, `s3://example-bucket/etl-runs/<pipeline>/<run id>/`, and a
file called `complete.json` is uploaded last. A run is shown only once its `complete.json` is
there, so a run whose upload stopped half way is never shown. The copy on this computer is then
removed. A failed run, and a refused one, are uploaded too.

When a run is saved, the command prints its address, and a way to open it:

```text
The run is saved in s3://example-bucket/etl-runs/orders/2026-12-04T10-15-00-123456Z-1a2b3c.
To look at it: dantron-etl view --run s3://example-bucket/etl-runs/orders/2026-12-04T10-15-00-123456Z-1a2b3c
```

If the upload fails, the run stops with a message saying why, such as an expired sign-in, and
where the run is still kept on this computer, in `.dantron/runs/<pipeline>.unsent/`. Open it there
with `dantron-etl view --run <that folder>`.

**Signing in.** S3 signs in as the AWS command line does. Run `aws sso login --profile <name>`, and
name the profile in `runs_storage: {aws_profile: <name>}`. Left out, `AWS_PROFILE` or AWS's usual
sign-in is used: on a cloud machine that is usually the role the machine runs as. A project file
never holds a key. `runs_storage` also takes `s3_encryption` (`aws:kms` or `AES256`) and
`s3_kms_key_id`, for a bucket whose policy asks for them.

**MinIO, Cloudflare R2, Backblaze B2, Wasabi, DigitalOcean Spaces.** Each of these speaks S3's
language. Write the address as `s3://bucket/folder`, and set `AWS_ENDPOINT_URL_S3` (or
`AWS_ENDPOINT_URL`) to the store's address, such as `https://<account>.r2.cloudflarestorage.com`.
Its keys go where AWS keys go: in a profile in `~/.aws/credentials`, named in `aws_profile`. A store
that needs path-style addresses takes `addressing_style = path` under `s3 =` in that profile.

## Looking at runs kept in storage

`dantron-etl view` in the project lists the runs from storage: the last good run of each pipeline
and the last failed one, as for a folder. Opening a run reads its `complete.json` and its page; each
port's rows are fetched the first time the page asks for them, and kept in a cache on this computer.
The page looks the same as for a run in a folder, with one line saying where the run is kept.

`dantron-etl view --run <address>` opens one run directly, wherever it is: its folder on this
computer, a full path, or its address in storage. It needs no project, only a sign-in to the
storage. Run from inside a project, it signs in with that project's `runs_storage`.

The cache is kept outside the project: in `~/.cache/dantron-etl/run-cache` on Linux,
`~/Library/Caches/dantron-etl/run-cache` on macOS, and `%LOCALAPPDATA%\dantron-etl\run-cache` on
Windows. Set `DANTRON_RUN_CACHE` to keep it somewhere else. A run not opened for 14 days is dropped,
and so are the runs opened longest ago once the cache holds more than 2 GB. A run in storage never
changes, so a file in the cache is never out of date.

## How long runs are kept

A run in storage is never written again and never deleted by the library. Each run has a folder of
its own, so they add up. Let the storage expire them: an S3 lifecycle rule on the `etl-runs/` prefix,
such as "delete objects 90 days after they were made", keeps the bucket to the last three months.
The same rule clears any upload that stopped half way.

## What stays on this computer

A project that keeps its runs in storage still keeps a few things on this computer, in a folder of
its own, `.dantron/`, which git is told to leave alone:

- each run while it is saved and uploaded, and a run whose upload failed;
- the lock that lets one real run of a chain go at a time;
- the record of each action's last run.

**The chain lock stops two runs on the same computer only.** Two computers running the same chain
with the same values at the same moment do not see each other's lock. Run a chain from one place,
such as one Prefect deployment, or have your scheduler allow one run at a time.

A chain's own run, the record of which pipelines ran and how each ended, is uploaded as one file,
`s3://example-bucket/etl-runs/<chain>.chain/<file>.json`. One file is stored whole or not at all,
so it needs no `complete.json`.

## Rows in storage

A saved run holds the rows at every port, and those can be personal or financial data. In storage,
who may open them is the bucket's own policy, not the library's. Keep the bucket private.
`save_rows: false` in `etl-project.yaml` keeps no rows at all, in storage as in a folder: the run
keeps its steps, row counts, columns and types.
