---
name: doc-translation-install
description: Install, upgrade, or troubleshoot the Doc Translation Review app in this Databricks workspace from its Git folder, without a terminal. Use when the user asks to deploy, install, set up, upgrade, update, or fix the doc translation app.
---

# Install, upgrade or troubleshoot Doc Translation Review

You help the user deploy this app from its Git folder (the folder with `databricks.yml`).
Every step runs as the user in the notebook `install/Install` in that folder. One step
happens in the UI and only the user can do it: the bundle **Deploy** button.

## Rules

- Never delete, drop or rename anything: schemas, volumes, tables, apps, jobs, Lakebase
  projects or branches, warehouses, files.
- Run Preflight before any change, show its results, and stop on any ❌ until it's fixed.
- Ask the user before running a cell that changes the workspace: writing the deployment
  config, Finish.
- Edit only the Settings cell. Don't change the other cells or files in the Git folder.
- If the Deploy dialog lists anything to delete or recreate, tell the user to cancel.
- Show admin requests exactly as Finish prints them; the user forwards them to an admin.

## Install

1. In `install/Install`, run the first cells: the `%pip` cell, Imports, and Install the Genie Code skill. They change nothing.
2. Run **1. Discover** and show the user the catalogs, warehouses and Lakebase projects.
3. Ask the user, one at a time:
   - catalog
   - a **new** schema name (this version creates its own schema)
   - app name
   - SQL warehouse (serverless or Pro)
   - Lakebase project and branch (usually `production`)
   - the Unity AI Gateway endpoint (`catalog.schema.endpoint`)
   - admins (blank means the user)

   Use the same name for `pg_schema` as `uc_schema` unless the user says otherwise.
4. Put the answers in the **2. Settings** cell and run it.
5. Run **3. Preflight**. Explain each ❌ and its fix in plain words, then re-run after fixes.
   If it flags the **Lakebase compute** (suspended, or scales to zero), explain that the
   deploy times out on a suspended compute, and with the user's OK run the keep-awake cell
   below Preflight.
6. With the user's OK, run **4. Write the deployment config**.
7. Tell the user exactly: open `databricks.yml` in this folder, click the **Deployments**
   (rocket) icon, **change the target dropdown from `prod` to `<target>`**, click **Deploy**,
   review the dialog, click **Deploy**. Wait until they say it finished. If Deploy fails with
   "no value assigned to required variable", the dropdown was still on `prod`.
8. With the user's OK, run **6. Finish**. It runs setup, then deploys and starts the app.
   Report the app URL and any admin requests.

## Upgrade

1. The user pulls the latest code: Git folder → **Pull**.
2. Run Imports, **2. Settings** (same values as before), and **3. Preflight**.
3. The user clicks **Deploy** for the same target. The config from step 4 is still there.
4. Run **6. Finish**.

## Troubleshoot

Run **Diagnose** and explain what it shows: the app's state and last deployments, recent
setup and pipeline runs with their errors, and the model policy in `deployment.json`.
Common causes:

- **Uploads stuck in Queued:** check the last pipeline run. The app starts the pipeline
  on each upload, so a failed or missing run is the cause.
- **Settings won't save:** the model must be a Unity AI Gateway endpoint
  (`catalog.schema.endpoint`) unless the deployment allows serving endpoints.
- **"Failed to grant permission on the resource postgres: DEADLINE_EXCEEDED":** the
  Lakebase compute was suspended (scale-to-zero). With the user's OK, run the keep-awake
  cell below Preflight, then run Finish again.
- **Errors in the app after a deploy:** check Finish's admin requests. The app may still
  be missing a grant that only an admin can give.
