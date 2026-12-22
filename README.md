# Doc Translation Review Platform

A compliance-grade platform for translating and reviewing clinical/regulated
**`.docx` and `.pdf`** documents on Databricks — deployed inside your own
workspace and Unity Catalog.

A submitter uploads a source-language document; it's translated automatically;
reviewers certify it paragraph-by-paragraph in a web app; and once fully
certified it's promoted to an immutable "golden" copy with a complete audit
trail. It runs entirely on Databricks primitives — Unity Catalog Volumes,
Lakebase Postgres, Foundation Model API / AI Gateway, Lakeflow, and Databricks
Apps.

## What it does

- **Translate DOCX and PDF through one review experience.** DOCX is translated
  in place at the document level (layout, tables, headers/footers preserved);
  PDF is parsed, translated, and can be re-exported as a **layout-preserving
  translated PDF**. Reviewers can't tell the two apart.
- **Review paragraph-by-paragraph** — edit the translation, certify, flag, or
  comment, with page-level and whole-document bulk certify. A heuristic
  confidence score highlights paragraphs worth a closer look.
- **Re-translate in place** with a different instruction — no re-upload.
- **Download** the translated document at any point, with the current edits applied.
- **Glossary** of approved terminology as managed named lists (batch
  enable/disable, conflict detection, CSV import). A correction a reviewer makes
  once is applied automatically to future translations of that term.
- **Instructions** — a library of named translation prompts; one is chosen (and
  frozen) per document, so editing a prompt never changes what a past document
  was translated with.
- **Choose the model** — a Unity AI Gateway endpoint (`catalog.schema.endpoint`),
  selected from Settings, so model access and usage are governed in Unity Catalog.
  Deployments without Unity AI Gateway can also allow plain serving endpoints.
- **Brand it** — set the app title and logo from Settings (the logo can be an
  `https://` URL, a `data:` URI, or a UC Volume path the app serves).
- **Admin controls** — only the deploying user (or a configured admin list) can
  change Settings or **permanently remove a document**; everyone else reviews.
  Promoted/published documents are protected from deletion.
- **Compliance built in** — every action is audited (append-only, 7-year
  retention), every certified document is content-addressed (SHA-256), and
  promotion locks the document read-only and mirrors it to Delta for archive.

## How it works

```
[Upload .docx / .pdf]
      │
      ▼  Lakeflow translation job, started on upload (one durable, retryable run per file)
      ├─ DOCX → in-place OOXML translation
      └─ PDF  → parse (ai_parse_document) + element translation → .pdf.json artifact
      │
      ▼
[ Review app on Databricks Apps ]  ── live state in Lakebase Postgres
   certify · edit · comment · re-translate · download
      │
      ▼  (100% certified, no flags)
[ Golden Volume ]  SHA-256, read-only  ──►  [ Delta archive ]  audit + publications
```

Two ingestion paths converge on one format-agnostic review UI. Two storage
planes keep the hot path fast and the cold path compliance-grade: **Lakebase
Postgres** holds live review state; **Delta Lake** is the append-only archive,
written only at promotion time.

Documents move through `UNDER_REVIEW → PROMOTING → PUBLISHED → ARCHIVED`. Once
`PUBLISHED`, writes are refused and the attempt is itself audited — so a full
history for any document is one SQL query against the Delta tables.

## Deploy it to your workspace

The repo is a portable Databricks Asset Bundle. Deploy it from a terminal with the
Databricks CLI, or entirely inside the workspace from a Git folder, with Genie Code
doing most of the work.

**What you need:**
- A **Unity Catalog catalog** where you can create a schema (`CREATE SCHEMA`). The
  deploy creates the app's schema and volume. (Admin pre-created the schema? See
  *Using a pre-created schema* below.)
- A **Lakebase Autoscaling project** you can manage (`CAN MANAGE`); creating your own
  is simplest. Note its branch, usually `production`. Its compute must be running when
  you deploy, so turn scale-to-zero off on it (both deploy paths check this).
- A **Serverless or Pro SQL warehouse** on **DBR 17.3+** that you can use (the PDF
  workflow uses `ai_parse_document`).
- A **Unity AI Gateway endpoint** (`catalog.schema.endpoint`) for a chat model that you
  can query. Without Unity AI Gateway, set `require_unity_gateway` to `"false"` and use
  a serving endpoint such as `databricks-claude-sonnet-4-6`.

You don't need MANAGE on the catalog or Can manage on the warehouse. Setup grants the
app's service principal what it needs using your permissions. Anything it can't grant
(typically `USE CATALOG` on the catalog, or `Can use` on a shared warehouse) is printed
at the end as an **admin request**, with the exact fix and who can make it. The app is
fully working once those are done.

### From a terminal (Databricks CLI)

Locally: **Databricks CLI v1.31+**, **git**, and a CLI profile logged in to the
workspace. The frontend ships prebuilt, so Node.js isn't needed.

```bash
# 1. Clone
git clone <repo-url> && cd doc-translation && git checkout main

# 2. Look up your workspace values
databricks postgres list-projects  --profile <p>
databricks postgres list-branches  projects/<project> --profile <p>
databricks postgres list-databases projects/<project>/branches/<branch> --profile <p>
databricks warehouses list         --profile <p>

# 3. Create the per-workspace config, then fill it in
./init.sh prod   # creates .databricks/bundle/prod/variable-overrides.json from the template
#   edit: uc_catalog, lakebase_project, lakebase_branch, lakebase_database_slug,
#         warehouse_id, translation_model_endpoint, app_name, (optional) app_admin_emails

# 4. Deploy
./deploy.sh prod --profile <p>
```

`deploy.sh`:
1. previews the deploy and **stops before anything would be deleted or recreated**,
   which usually means a name in your config changed (set `ALLOW_DESTRUCTIVE=1` only if
   you mean it);
2. deploys the bundle: schema, volume, app and jobs;
3. runs setup: Lakebase and Delta tables, volume folders, the app's grants, the upload
   trigger. It prints any admin requests;
4. deploys and starts the app, and prints its URL.

It's safe to re-run. A service principal can deploy too; set `app_admin_emails` so a
person can change Settings.

### From the workspace (Git folder + Genie Code)

No terminal needed; everything runs as you.

1. **Workspace → Create → Git folder**, with this repo's URL.
2. Open **`install/Install`**, attach serverless compute, and run the cells up to
   **Install the Genie Code skill**. Then open a new Genie Code chat.
3. Ask Genie Code: **`@doc-translation-install install the app`**. It looks up your
   options, asks for your choices, runs a read-only preflight, and writes this install's
   config to `deploy/targets/<target>.yml` (gitignored).
4. Deploy: open `databricks.yml` → **Deployments** (rocket icon) → **change the target
   from `prod` to yours** → **Deploy**. If the dialog lists anything to delete or
   recreate, cancel.
5. Tell Genie Code it finished. It runs **Finish**: setup, then deploying and starting
   the app, and gives you the URL and any admin requests.

You can also run the notebook's cells yourself, without Genie Code.

**First run (either way):** open the URL (Databricks SSO) and complete **Settings**.
The model endpoint is pre-filled from your config; pick the default target language.
Only admins (the deployer, or anyone in `app_admin_emails`) can change Settings;
everyone else reviews.

**Smoke test:** upload a `.docx` and a `.pdf`. Each starts translating right away and
appears in the review list a few minutes later. Certify a few paragraphs and
**Download** the result.

**Using a pre-created schema:** if an admin created the schema for you and gave you
MANAGE on it, attach it to your deployment once, before the first deploy:
`databricks bundle deployment bind doc_translation_schema <catalog>.<schema> -t <target> --profile <p>`.
The workspace path can't do this step yet, so use a new schema there.

> The workspace host comes from your CLI profile, not the config file — always
> pass `--profile <p>` (or set `DATABRICKS_HOST`).

## Using the app

**Reviewers** pick a document from the dropdown, read the side-by-side panes
(source left, translation right), and for each paragraph edit / certify / flag /
comment — or bulk-certify a page or the whole document. If there are edits,
**Publish** bakes a versioned reviewed copy. When everything is certified with
no flags, **Promote to Gold** writes the immutable golden copy and locks the
document. The **Audit** tab shows the full history any time.

**Admins** (the deployer, plus anyone in `app_admin_emails`) additionally can:

- Change **Settings** — model endpoint, default language, and branding (title + logo).
- **Re-translate** a document with a different instruction (resets its review state).
- **Delete** a document — permanently removes its source, translation, and
  review state so it drops off the list. Promoted/published documents are
  protected; the deletion is recorded in the audit trail and the compliance
  archive is preserved.

## Configuration

Per-install values live in `.databricks/bundle/<target>/variable-overrides.json`
(CLI; created by `./init.sh`) or `deploy/targets/<target>.yml` (written by the install
notebook). Both are gitignored. Runtime settings are managed in-app from **Settings**
and change without a redeploy.

| Setting | Where | Notes |
|---|---|---|
| Model endpoint | Settings (pre-filled from `translation_model_endpoint`) | A Unity AI Gateway endpoint, `catalog.schema.endpoint`. Grant it to the app's service principal (Playground) and to the deploying user (translations). |
| Model policy | `require_unity_gateway` (config) | `"true"` (default) accepts only Unity AI Gateway endpoints, in Settings, the Playground and the pipeline. `"false"` also allows plain serving endpoints. |
| Default target language | Settings | Pre-selected at upload; each upload can override. Source language is auto-detected. |
| Branding (title, logo) | Settings | Logo = `https://` URL, `data:` URI, or a `/Volumes/…` path the app serves. |
| Admins | `app_admin_emails` (config) | Comma-separated emails; blank = the deploying identity. Set it when a service principal deploys. |
| Seed glossary | `enable_seed_glossary` (config) | Loads ~115 ICH/GCP clinical terms on first deploy. |

## Operations

### Updating a deployed app (after changes land on `main`)

Upgrade as the person who deployed it, from the same clone (or Git folder) and target.

```bash
git checkout main && git pull
./deploy.sh <target> --profile <p>      # e.g. ./deploy.sh prod --profile <profile>
```

In the workspace: Git folder → **Pull**, deploy the same target, then ask Genie Code to
finish the upgrade (or run **Finish**).

Each run:
- rebuilds the React SPA into `static/` (only when the frontend changed; `FORCE_BUILD=1` forces it),
- previews the deploy and stops before anything would be deleted or recreated,
- `bundle deploy`: updates the app and jobs,
- re-runs **setup**: applies any additive schema migrations, re-checks the app's grants,
  and **re-attaches the upload trigger** that a bare `bundle deploy` wipes,
- deploys the new app source and restarts the app (~30s; no data involved).

**Upgrading from a version before December 2026:**
- **Model:** only Unity AI Gateway endpoints are accepted by default. If your install
  uses a plain serving endpoint (such as `databricks-claude-sonnet-4-6`), translations
  stop until you switch Settings to a Gateway endpoint, or set
  `"require_unity_gateway": "false"` in your config and redeploy.
- **Config:** the app's settings now come from the bundle instead of a secret scope.
  Your `variable-overrides.json` keeps working; `secret_scope` and
  `workspace_user_email` are no longer used, and the old secret scope can be deleted.
- **Downtime:** the app is unavailable for about 2 minutes during the first upgrade.

### Does a redeploy change your data? — No.

A redeploy updates **code and configuration only** — your data is preserved:

| Data | On redeploy |
|---|---|
| **Documents** — UC Volume (raw / translated / golden files) | **Untouched.** A deploy never deletes or overwrites Volume contents. |
| **Review state** — Lakebase Postgres (pairs, certifications, edits, comments, glossary, prompts) | **Preserved.** Schema changes are **additive only** (`CREATE TABLE IF NOT EXISTS`, `ALTER … ADD COLUMN IF NOT EXISTS`) — new columns/tables are added; existing rows are never dropped or reset. |
| **Audit + publication archive** — Delta (`audit_events`, `golden_publications`, `bronze_documents`) | **Untouched** (append-only). |
| **In-app Settings** — model endpoint, target language, branding (`config/settings.json` on the Volume) | **Preserved.** Stored on the Volume and re-read after the app restarts; your saved values override the deploy-time defaults, so **you never re-enter Settings after a redeploy**. |
| **Bundle variables** | Re-read from your config on each deploy. These are deploy-time *defaults* (the in-app Settings above take precedence over them). Config, not data. |

So you can redeploy as often as you like without losing documents, review
progress, the glossary/prompt libraries, the audit trail, or your Settings —
and reviewers won't be sent back through first-run setup.

The only things that **remove** data are **never** part of a redeploy:
- **`bundle destroy`** (teardown, below) — removes the app, jobs, and the UC schema/volume.
- The in-app admin **Delete** action — permanently removes one chosen document (an explicit, audited user action).

### Teardown

The app, jobs, schema and volume are protected against deletion
(`lifecycle.prevent_destroy`), so `databricks bundle destroy` refuses to remove them.
To tear down on purpose, remove the `lifecycle` blocks from `resources/*.yml` in your
clone, run `databricks bundle destroy -t <target> --profile <p>`, then drop the Delta
tables and the Postgres schema separately (the bundle doesn't track them). This is
destructive: it removes the app **and its data**.

**Common issues:**

| Symptom | Fix |
|---|---|
| Deploy stops: "would DELETE" or "would RECREATE" | A name in your config changed (app, schema or volume), so the bundle would replace the resource and lose what's in it. Put the old name back. |
| Workspace Deploy fails: `no value assigned to required variable` | The target dropdown is still on `prod`. Choose your install's target. |
| Setup prints admin requests | Forward each one to the owner it names; the app is fully working once they're done. |
| Uploads stuck on "Queued" | The app starts the pipeline job on each upload; check that job's latest run for the error. |
| Settings won't save: "not a Unity AI Gateway endpoint" | Use `catalog.schema.endpoint`, or redeploy with `require_unity_gateway: "false"`. |
| PDF upload never finishes | Warehouse must be Serverless/Pro on DBR 17.3+ (needs `ai_parse_document`). |
| `Failed to grant permission on the resource postgres: DEADLINE_EXCEEDED` | The Lakebase compute was suspended (scale-to-zero). Turn it off: `databricks postgres update-endpoint projects/<p>/branches/<b>/endpoints/primary spec.no_suspension --json '{"spec": {"no_suspension": true}}' --profile <p>`, then re-run the deploy (or Finish). |
| Lakebase endpoint "not found" | Set `lakebase_branch` to your project's actual branch (new projects default to `production`, not `main`). |
| `Invalid update mask` when re-deploying | Upgrade the Databricks CLI. |

---

Everything runs inside your Databricks workspace and Unity Catalog, governed by
your own permissions and service principal.
