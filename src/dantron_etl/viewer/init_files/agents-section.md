## Building data pipelines

This project builds its data pipelines with @@command@@. Before you write or change a pipeline, read
the manual. It ships with the library, so it always matches the version installed:

```bash
@@command@@ manual          # prints the manual
@@command@@ manual --path   # prints where the file is, to open it with your own file tools
```

The rules that matter most:

- A pipeline is a YAML file in `pipelines/`, or in the folders `pipeline_folders` names in
  `etl-project.yaml`. Each step names one of the library's tools and sets it up.
- Do not write code that changes the data. No Python, SQL or other script beside a pipeline may
  reshape rows. When no single tool does the job, try two or three tools in a row. The manual's
  section 2 shows how.
- Give every step a `why`: one plain sentence that someone who does not program can follow. The
  manual's section 4b says how to write one.
- Check a pipeline before you run it: `@@command@@ check pipelines/<name>.yaml`.
- Run a preview first: `@@command@@ run <name>`. It writes nothing. Run with `--write` only when the
  person you are working for asks you to.
- To find a tool: `@@command@@ tools` lists them, `@@command@@ help <tool>` shows one, and
  `@@command@@ functions` lists what a `[column]` formula may use.
