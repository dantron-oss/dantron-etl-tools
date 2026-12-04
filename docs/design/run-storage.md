# Runs kept in storage that lasts

Notes on `storage/`, `viewer/run_store.py` and the parts of `viewer/runs.py`, `chains/running.py`
and the viewer that use them. A scheduler such as Prefect can run pipelines on short-lived cloud
machines. A run saved in the project's runs folder there is lost when the machine stops. The owner
asked for runs kept in storage that lasts and opened later from any computer, on any platform.
The user's page is [Where runs are kept](../where-runs-are-kept.md).

## One storage layer

The file tools already read and wrote `s3://` addresses through a backend in `tools/_storage.py`.
Runs needed the same thing, and the viewer may not import a tool. So the backend moved to a core
package, `storage/`: the `Backend` protocol and its two records (`storage/backend.py`), the list of
backends by scheme (`register_backend`, `storage_backends`, `backend_for`), and the S3 backend
(`storage/s3.py`). `tools/_storage.py` keeps every function a tool calls and reads the backends from
the core, so a backend added there is served by every file tool and by the runs folder at once.

`tools/_s3.py` stays as a name for the very same module (it puts the core module in its place in
`sys.modules`), so code and tests that reached S3 there, including those that replace how the
client is made, reach the same functions. Every refusal the file tools gave is unchanged, word for
word: the S3 code moved, it was not rewritten.

A backend does seven things for runs and tools alike: the size of an object, fetch it, fetch a byte
range of it, list the objects under a prefix, list the folders directly under a prefix, upload,
delete. Each refuses a failure by name. `folders` was added for runs: listing every object of every
run to find the runs would cost one request per thousand files, and a run can hold hundreds.
`fetch_range` is there because every store does it cheaply and a later reader of a large file will
want it; nothing uses it yet. A backend imports its own library inside its methods, never at the top.

Rejected: a second, smaller protocol for runs. Two protocols for one store drift apart, and a new
store would be written twice.

## Google Cloud Storage and Azure

Two more backends, `storage/gcs.py` (`gs://`) and `storage/azure_blob.py` (`az://`), each with the
service's own library imported inside it and named by its extra (`gcs`, `azure`) when missing.

Neither takes a step setting. S3 has `aws_profile` because people sign in to several AWS accounts on
one computer and pick one by name. Google's Application Default Credentials and Azure's
DefaultAzureCredential have no such name: the sign-in is the machine's or the person's. A setting
that changed nothing would be worse than none, so `runs_storage` and every S3 setting are refused
beside a `gs://` or `az://` address. One can be added later without breaking a file.

An `az://` address names the container, not the account, so the account comes from the environment:
`AZURE_STORAGE_CONNECTION_STRING` first (it works anywhere, Azurite included), then
`AZURE_STORAGE_ACCOUNT_URL` or `AZURE_STORAGE_ACCOUNT_NAME` with DefaultAzureCredential. The
credential is asked for a token when the client is made: Azure's client would otherwise try a
failed sign-in again for more than a minute before giving up. A Data Lake Gen2 account keeps a
zero-byte blob marked `hdi_isfolder` for each folder; listing leaves those out, as they are not files.

Google answers "not found" alike for a missing object and a missing bucket, so a missing object is
checked by listing its own key, which tells them apart. Under `STORAGE_EMULATOR_HOST` Google's
library signs in as no one; the tests run against fake-gcs-server and Azurite, in compose.yaml and in
CI, and skip without them, as the Postgres tests do.

## Where runs are kept

`runs_folder` takes a folder in the project, a full path, or an address a backend serves. Anything
else that looks like an address (`gs://` before that backend is added, `https://`) is refused by
name, listing the addresses served. Before 0.29 it was joined to the project folder and quietly
became a local folder called `gs:`. A one-letter scheme is a Windows drive, as for the file tools.

`runs_storage` holds the storage's sign-in settings, checked against the backend's own settings for
a step (`aws_profile`, `s3_encryption`, `s3_kms_key_id` for S3). It is refused beside a runs folder
that is a folder, as a tool refuses `aws_profile` with no `s3://` path: it would do nothing.

## Saving a run

A run is saved on this computer exactly as before, into a hidden folder, by the same code: the same
files, owner-only, the landed answers of a preview inside it. Then, instead of moving it into its
slot, every file is uploaded, eight at a time, and `complete.json` last, once every upload has
ended well. `complete.json` holds the run's record (its `run.json`) and the size of every file.

Each run has a folder of its own in storage, `<address>/<pipeline>/<run id>/`, never written again.
A folder keeps two slots per pipeline and replaces them; storage cannot rename a folder, so
replacing a slot in place would leave a moment, or after a failed upload a lasting state, in which
the last good run is half overwritten. A folder per run never has that moment, gives each run an
address a scheduler can print and a reader can open later, and lets the cache trust a file it
fetched once. The run id starts with the moment, in UTC, so the newest sorts last.

The last good run is the newest complete run that finished; the last failed run is shown only when
it is newer than that, as a folder deletes the failed slot when a good run lands. A run without
`complete.json` is passed over. Expiring old runs is left to the storage's own lifecycle rules: the
library never deletes a run in storage.

When an upload fails, the run is moved to `.dantron/runs/<pipeline>.unsent/<run id>/` and the save
stops with a refusal naming the address, the reason and that folder. Nothing in storage is removed:
without `complete.json`, what was uploaded is never shown, and a lifecycle rule clears it.

## A chain's run

A chain's run is one JSON file. It is written here as before, uploaded to
`<address>/<chain>.chain/<file>.json`, and removed here. A single upload is stored whole or not at
all, so it needs no `complete.json`. A failed upload is refused naming the file kept here. The
chain's lock stays a file on this computer, in `.dantron/runs/<chain>.chain/`: a lock in storage
would need a compare-and-swap no S3-compatible store offers everywhere, and a lock that only looks
safe is worse than one documented as stopping two runs on one computer.

## Opening a run

Listing reads the run folders under `<address>/<pipeline>/` with one request, then `complete.json`
of the newest until it finds a good run. A `complete.json` read once is kept in memory: a run in
storage never changes.

Opening a run fetches nothing else until the page asks. `PortStore` takes a `fetch` function that
makes one of the run's files ready in a local folder before it is read; the viewer hands it one for
a run in storage. The folder is in a cache outside the project, named from the run's address, so
two runs never meet and a file fetched once is never fetched again. The cache drops a run not opened
for 14 days, then the runs opened longest ago while it holds more than 2 GB. Age and size both: age
alone lets one week of large runs fill a disk, size alone keeps a run nobody will open again.

`dantron-etl view --run <folder or address>` opens one run with no project: a small read-only server
over the same answers the project's viewer gives for a run. Its address is the record's `saved_to`,
which a save returns and the command prints, so a scheduler can print a line that opens each run.

## What stays on this computer

A project with runs in storage keeps its local work in `.dantron/`, which holds a `.gitignore` of
`*`: the runs while they upload, a run whose upload failed, chain locks and the actions' records.
The actions' records stay here because an action is a command the viewer on this computer started
and is watching; its record is a note for that viewer, not a run.
