# Databricks notebook source
# MAGIC %md
# MAGIC # Postdeploy setup — doc-translation
# MAGIC
# MAGIC One-shot job, idempotent. Runs as the deploying workspace user (who
# MAGIC owns the Lakebase database + UC catalog/schema/volume).
# MAGIC
# MAGIC Steps:
# MAGIC 1. Resolve the App service principal's UUID (from the deployed app).
# MAGIC 2. Mint a Lakebase OAuth JWT for the deployer (NOT a PAT).
# MAGIC 3. Connect to the Lakebase database and:
# MAGIC    - run `store.ensure_schema()` (idempotent)
# MAGIC    - GRANT USAGE + CREATE on schema `public` to the App SP
# MAGIC    - GRANT SELECT/INSERT/UPDATE/DELETE on the doc_translation tables
# MAGIC    - GRANT USAGE on sequences (BIGSERIAL columns)
# MAGIC    - set default privileges so future tables auto-grant
# MAGIC 4. Create the Delta mirror tables via the SQL warehouse (the App SP
# MAGIC    also needs SELECT/MODIFY on these — granted in step 5).
# MAGIC 5. Pre-create the Volume subdirectories the app expects.
# MAGIC
# MAGIC Re-run anytime. All operations are MERGE / IF NOT EXISTS / EXCLUDED-aware.

# COMMAND ----------

# MAGIC %pip install psycopg[binary,pool] databricks-sdk lxml --quiet
# MAGIC dbutils.library.restartPython()

# COMMAND ----------

import os
import sys
import json

dbutils.widgets.text("uc_catalog",             "", "uc_catalog")
dbutils.widgets.text("uc_schema",              "doc_translation", "uc_schema")
dbutils.widgets.text("uc_volume_name",         "doc-translation", "uc_volume_name")
dbutils.widgets.text("pg_schema",              "doc_translation", "pg_schema")
dbutils.widgets.text("lakebase_project",       "", "lakebase_project")
dbutils.widgets.text("lakebase_branch",        "production", "lakebase_branch")
dbutils.widgets.text("lakebase_database_slug", "databricks-postgres", "lakebase_database_slug")
dbutils.widgets.text("warehouse_id",           "", "warehouse_id")
dbutils.widgets.text("app_name",               "doc-translation", "app_name")
dbutils.widgets.text("secret_scope",           "doc_translation_config", "secret_scope")
dbutils.widgets.text("app_admin_emails",       "", "app_admin_emails")
# Model policy (server/model_policy.py). Text, not a dropdown, so an override like
# "True" can't fail parameter binding; normalized below.
dbutils.widgets.text("require_unity_gateway",      "true", "Only accept Unity AI Gateway model endpoints")
dbutils.widgets.text("translation_model_endpoint", "",     "Deploy-time model endpoint")
dbutils.widgets.text("pipeline_job_id",            "",     "This deployment's pipeline job id")
dbutils.widgets.dropdown("enable_seed_glossary", "false", ["true", "false"],
                         "Load the shipped clinical seed glossary")

uc_catalog        = dbutils.widgets.get("uc_catalog").strip()
uc_schema         = dbutils.widgets.get("uc_schema").strip()
uc_volume_name    = dbutils.widgets.get("uc_volume_name").strip()
pg_schema         = dbutils.widgets.get("pg_schema").strip() or "doc_translation"
lakebase_project  = dbutils.widgets.get("lakebase_project").strip()
lakebase_branch   = dbutils.widgets.get("lakebase_branch").strip() or "production"
lakebase_db_slug  = dbutils.widgets.get("lakebase_database_slug").strip()
warehouse_id      = dbutils.widgets.get("warehouse_id").strip()
app_name          = dbutils.widgets.get("app_name").strip()
secret_scope      = dbutils.widgets.get("secret_scope").strip() or "doc_translation_config"
app_admin_emails  = dbutils.widgets.get("app_admin_emails").strip()
enable_seed_glossary = dbutils.widgets.get("enable_seed_glossary").lower() == "true"
require_unity_gateway = (dbutils.widgets.get("require_unity_gateway").strip().lower()
                         not in ("false", "0", "no", "off"))
translation_model_endpoint = dbutils.widgets.get("translation_model_endpoint").strip()
pipeline_job_id_param = dbutils.widgets.get("pipeline_job_id").strip()

for k, v in [("uc_catalog", uc_catalog), ("warehouse_id", warehouse_id),
             ("app_name", app_name), ("lakebase_project", lakebase_project)]:
    if not v:
        raise SystemExit(f"missing required parameter: {k}")
print(f"catalog={uc_catalog}.{uc_schema}.{uc_volume_name}")
print(f"lakebase project={lakebase_project} branch={lakebase_branch}")
print(f"warehouse_id={warehouse_id}")
print(f"app_name={app_name}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Resolve the App service principal
# MAGIC
# MAGIC The app's config comes from the bundle (resources/app.yml `config`), so
# MAGIC there are no secrets to seed. Grants the deployer can't make are collected
# MAGIC as admin requests and printed at the end instead of failing the job.

# COMMAND ----------

from databricks.sdk import WorkspaceClient
w = WorkspaceClient()

# Apps's SP is created automatically and accessible via the apps API.
app = w.apps.get(name=app_name)
sp_uuid = app.service_principal_client_id
if not sp_uuid:
    raise SystemExit(f"could not resolve service_principal_client_id for app {app_name!r}")
print(f"app SP UUID: {sp_uuid}")

# Grants this job can't make with the deployer's own permissions. Printed at the
# end and returned in the job output, so the deploy finishes and tells you exactly
# what to ask an admin for, instead of stopping halfway.
admin_asks = []
def _ask(what, fix, who):
    admin_asks.append({"what": what, "fix": fix, "who": who})
    print(f"  NEEDS AN ADMIN: {what}\n      ask: {who}\n      fix: {fix}")

def _pipeline_job_id():
    """This deployment's pipeline job: the id the bundle passes in, else the
    legacy lookup by name + raw_dir (installs deployed before the parameter)."""
    try:
        return int(pipeline_job_id_param)
    except (TypeError, ValueError):
        pass
    want_raw = f"/Volumes/{uc_catalog}/{uc_schema}/{uc_volume_name}/raw_documents"
    for j in w.jobs.list():
        if not (j.settings and j.settings.name == "doc-translation · auto-translate pipeline"):
            continue
        for t in (w.jobs.get(j.job_id).settings.tasks or []):
            nb = getattr(t, "notebook_task", None)
            if ((getattr(nb, "base_parameters", None) or {}) if nb else {}).get("raw_dir") == want_raw:
                return j.job_id
    return None

# Grant the app SP CAN_MANAGE_RUN on the translation pipeline job so the app can
# trigger a re-translate (POST /api/pairs/{id}/retranslate for DOCX runs the
# job). The job's name isn't unique across deployments in a shared workspace, so
# match on the notebook task's raw_dir parameter to find THIS deployment's job.
try:
    _pj_id = _pipeline_job_id()
    if _pj_id:
        w.api_client.do(
            "PATCH", f"/api/2.0/permissions/jobs/{_pj_id}",
            body={"access_control_list": [
                {"service_principal_name": sp_uuid, "permission_level": "CAN_MANAGE_RUN"}
            ]},
        )
        print(f"  granted app SP CAN_MANAGE_RUN on pipeline job {_pj_id}")
    else:
        print("  [warn] pipeline job not found — skipped SP run grant")
except Exception as _e:
    print(f"  [warn] could not grant SP run perm on pipeline job: {_e}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Mint a Lakebase OAuth JWT for the deployer (NOT a PAT)
# MAGIC
# MAGIC Postdeploy connects to Lakebase as the DEPLOYING USER to run the schema
# MAGIC DDL + GRANTs. The App SP is registered as a Postgres role + given its PG*
# MAGIC env vars by the app's `postgres:` resource binding at `bundle deploy`
# MAGIC time (resources/app.yml), so there's nothing to register here — the
# MAGIC GRANTs below just target that already-registered role.

# COMMAND ----------

# Lakebase Autoscaling Project — POST /api/2.0/postgres/credentials for the
# deployer's short-lived JWT, and resolve the read/write host from the
# endpoint metadata.
endpoint = f"projects/{lakebase_project}/branches/{lakebase_branch}/endpoints/primary"
resp = w.api_client.do("POST", "/api/2.0/postgres/credentials", body={"endpoint": endpoint})
pg_token = resp["token"]
epresp = w.api_client.do("GET", f"/api/2.0/postgres/{endpoint}")
hosts = (epresp.get("status") or {}).get("hosts") or {}
pg_host = hosts.get("host") or hosts.get("read_write_pooled_host")
if not pg_host:
    raise SystemExit(
        f"could not resolve Lakebase host from endpoint metadata.\n"
        f"GET /api/2.0/postgres/{endpoint} returned: {epresp}"
    )
pg_db = "databricks_postgres"  # Lakebase Projects default

print(f"pg_host: {pg_host}")
print(f"pg_db:   {pg_db}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Schema migration + GRANTs

# COMMAND ----------

import psycopg

pg_user = w.current_user.me().user_name
conninfo = f"dbname={pg_db} user={pg_user} host={pg_host} port=5432 sslmode=require"

# The schema DDL is the shared server/schema.sql (single source of truth, also
# read by server/store.py) — read it from the bundle-synced workspace files
# rather than duplicating it here.
def _read_schema_sql(schema_name):
    import os
    candidates = []
    try:
        nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
        root = os.path.dirname(os.path.dirname(nb))  # <bundle>/files
        candidates += ["/Workspace" + root + "/server/schema.sql", root + "/server/schema.sql"]
    except Exception:
        pass
    candidates += [
        os.path.join(os.getcwd(), "server", "schema.sql"),
        os.path.join(os.getcwd(), "..", "server", "schema.sql"),
    ]
    for cp in candidates:
        try:
            with open(cp) as fh:
                return fh.read().replace("{schema}", schema_name)
        except Exception:
            continue
    raise SystemExit("postdeploy: could not read server/schema.sql — is the bundle synced?")

DDL = _read_schema_sql(pg_schema)

GRANTS_SQL = f"""
GRANT CONNECT ON DATABASE {pg_db} TO "{sp_uuid}";
GRANT USAGE, CREATE ON SCHEMA public TO "{sp_uuid}";
GRANT USAGE ON SCHEMA {pg_schema} TO "{sp_uuid}";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {pg_schema} TO "{sp_uuid}";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {pg_schema} TO "{sp_uuid}";
ALTER DEFAULT PRIVILEGES IN SCHEMA {pg_schema}
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{sp_uuid}";
ALTER DEFAULT PRIVILEGES IN SCHEMA {pg_schema}
  GRANT USAGE, SELECT ON SEQUENCES TO "{sp_uuid}";
GRANT UPDATE ON {pg_schema}.review_pairs TO "{sp_uuid}";
"""

with psycopg.connect(conninfo, password=pg_token) as conn:
    with conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute(GRANTS_SQL)
    conn.commit()
print("ok: Lakebase schema + grants applied")

# Seed the built-in default prompt so the upload dialog always has a choice
# (prompt selection is required). Idempotent — only inserts when the table is
# empty. The body text mirrors server/prompts.py:DEFAULT_PROMPT_BODY and the
# notebook's TRANSLATE_SYSTEM fallback; keep the three in sync.
DEFAULT_PROMPT_NAME = "Medical / clinical (default)"
DEFAULT_PROMPT_BODY = (
    "You are a professional medical and clinical document translator working on FDA "
    "regulatory submissions. Translate the user's text to {lang}.\n"
    "STRICT RULES:\n"
    "1. Return ONLY the translated text. No commentary, no quotes, no labels, no explanations.\n"
    "2. Preserve numbers, units, percentages, dates, dosages, and proper nouns exactly.\n"
    "3. Preserve URLs, email addresses, file paths, and code-like tokens unchanged.\n"
    "4. Keep medical terminology accurate and consistent.\n"
    "5. If the input is already in {lang}, return it unchanged.\n"
    "6. If the input is empty, whitespace, or only punctuation/numbers, return it unchanged.\n"
    "7. Do not add or remove leading/trailing whitespace beyond what the source has."
)
with psycopg.connect(conninfo, password=pg_token) as conn:
    with conn.cursor() as cur:
        cur.execute(f"SELECT 1 FROM {pg_schema}.translation_prompts LIMIT 1")
        if cur.fetchone():
            print("prompts already present; seed skipped")
        else:
            cur.execute(f"""
                INSERT INTO {pg_schema}.translation_prompts
                    (name, body, description, created_by, updated_by)
                VALUES (%s, %s, %s, 'system', 'system')
                ON CONFLICT (name) DO NOTHING
            """, (DEFAULT_PROMPT_NAME, DEFAULT_PROMPT_BODY,
                  "Built-in FDA / clinical translation prompt. Seeded automatically."))
            conn.commit()
            print("ok: default translation prompt seeded")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Optional: load the shipped clinical seed glossary
# MAGIC
# MAGIC Controlled by the `enable_seed_glossary` parameter (default off). Loads
# MAGIC public ICH/GCP-standard JA→EN clinical terminology from
# MAGIC `setup/seed_glossary/*.csv` as `source='seed'` rows. Idempotent: the
# MAGIC UNIQUE constraint makes re-runs a no-op. Customer-mined `tenant` entries
# MAGIC and `customer` imports are never overwritten (ON CONFLICT keeps `source`).

# COMMAND ----------

if enable_seed_glossary:
    import csv, glob

    seed_dir = os.path.join(os.path.dirname(os.getcwd()), "setup", "seed_glossary")
    # Notebook CWD varies; resolve the seed dir relative to this file's repo.
    candidates = [
        seed_dir,
        os.path.join(os.getcwd(), "setup", "seed_glossary"),
        os.path.join(os.getcwd(), "seed_glossary"),
    ]
    seed_files: list[str] = []
    for c in candidates:
        seed_files = sorted(glob.glob(os.path.join(c, "*.csv")))
        if seed_files:
            break

    total = 0
    if not seed_files:
        print("WARNING: enable_seed_glossary=true but no seed CSVs found; skipping")
    else:
        with psycopg.connect(conninfo, password=pg_token) as conn:
            with conn.cursor() as cur:
                for path in seed_files:
                    with open(path, encoding="utf-8-sig", newline="") as fh:
                        rows = [r for r in csv.DictReader(fh)]
                    batch = []
                    for r in rows:
                        sl = (r.get("source_lang") or "").strip().lower()
                        tl = (r.get("target_lang") or "").strip().lower()
                        mp = (r.get("model_phrase") or r.get("source_phrase") or "").strip()
                        co = (r.get("correction") or r.get("target_phrase") or "").strip()
                        if sl and tl and mp and co:
                            batch.append((sl, tl, mp, co))
                    if batch:
                        cur.executemany(f"""
                            INSERT INTO {pg_schema}.translation_glossary
                                (source_lang, target_lang, model_phrase, correction,
                                 occurrences, distinct_reviewers, approved, source)
                            VALUES (%s, %s, %s, %s, 1, 1, TRUE, 'seed')
                            ON CONFLICT (source_lang, target_lang, model_phrase, correction)
                            DO NOTHING
                        """, batch)
                        total += len(batch)
                        print(f"  {os.path.basename(path)}: {len(batch)} entries")
            conn.commit()
        print(f"ok: seed glossary loaded ({total} entries offered; duplicates ignored)")
else:
    print("seed glossary disabled (enable_seed_glossary=false)")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Delta mirror tables + grants

# COMMAND ----------

DELTA_FQN = f"{uc_catalog}.{uc_schema}"

def _exec(stmt):
    """Run one statement against the configured SQL warehouse."""
    from databricks.sdk.service.sql import StatementState
    import time as _t
    r = w.statement_execution.execute_statement(
        statement=stmt, warehouse_id=warehouse_id, wait_timeout="30s",
    )
    deadline = _t.monotonic() + 120
    while True:
        s = r.status.state if r.status else None
        if s == StatementState.SUCCEEDED:
            return
        if s in (StatementState.FAILED, StatementState.CANCELED, StatementState.CLOSED):
            err = r.status.error.message if (r.status and r.status.error) else "(no message)"
            raise RuntimeError(f"Delta stmt {s}: {err}\nSQL: {stmt[:300]}")
        if _t.monotonic() > deadline:
            raise RuntimeError(f"Delta stmt timed out")
        _t.sleep(0.4)
        r = w.statement_execution.get_statement(r.statement_id)

_exec(f"CREATE SCHEMA IF NOT EXISTS {DELTA_FQN}")
_exec(f"""
    CREATE TABLE IF NOT EXISTS {DELTA_FQN}.audit_events (
        event_id BIGINT, pair_id STRING, event_type STRING, actor STRING,
        actor_type STRING, paragraph_idx INT,
        before_value STRING, after_value STRING,
        correlation_id STRING, client_ip STRING, client_ua STRING,
        event_at TIMESTAMP, ingested_at TIMESTAMP
    ) USING DELTA
    TBLPROPERTIES (
        delta.appendOnly = 'true',
        delta.deletedFileRetentionDuration = 'interval 2557 days',
        delta.logRetentionDuration         = 'interval 2557 days'
    )
""")
_exec(f"""
    CREATE TABLE IF NOT EXISTS {DELTA_FQN}.golden_publications (
        publication_id BIGINT, pair_id STRING,
        golden_original_path STRING, golden_translated_path STRING,
        golden_original_hash STRING, golden_translated_hash STRING,
        total_paragraphs INT, certified_paragraphs INT, edits_applied INT,
        distinct_reviewers ARRAY<STRING>,
        published_by STRING, published_at TIMESTAMP, ingested_at TIMESTAMP
    ) USING DELTA
""")
_exec(f"""
    CREATE TABLE IF NOT EXISTS {DELTA_FQN}.silver_review_snapshots (
        snapshot_id STRING, pair_id STRING, snapshot_at TIMESTAMP,
        paragraph_idx INT, status STRING, comment STRING, edited_text STRING,
        reviewer STRING, updated_at TIMESTAMP, ingested_at TIMESTAMP
    ) USING DELTA PARTITIONED BY (pair_id)
""")
# Read mirror of translation_glossary — the translation pipeline reads this at
# startup to build its prompt-injection automaton (it can't reach Lakebase).
_exec(f"""
    CREATE TABLE IF NOT EXISTS {DELTA_FQN}.translation_glossary (
        entry_id BIGINT, source_lang STRING, target_lang STRING,
        model_phrase STRING, correction STRING,
        occurrences INT, distinct_reviewers INT,
        last_seen_at TIMESTAMP, created_at TIMESTAMP,
        approved BOOLEAN, source STRING, ingested_at TIMESTAMP
    ) USING DELTA
""")

# Pre-create bronze_documents so the App SP can be granted SELECT here. The
# watcher also CREATE-IF-NOT-EXISTS this table on its first run — but if the
# app tries to read pipeline status before any translation has happened, the
# table wouldn't exist and (more importantly) the SP wouldn't be granted on a
# watcher-owned table. Creating it here with the full schema + the SELECT grant
# makes the /api/documents status view work from the first deploy.
_exec(f"""
    CREATE TABLE IF NOT EXISTS {DELTA_FQN}.bronze_documents (
        document_id STRING, file_name STRING, input_path STRING,
        input_hash_sha256 STRING, input_size_bytes BIGINT,
        landed_at TIMESTAMP, first_seen_at TIMESTAMP,
        translation_status STRING, translation_started_at TIMESTAMP,
        translation_ended_at TIMESTAMP, translation_output_path STRING,
        translation_error STRING, translator_run_id STRING,
        model_endpoint STRING, target_language STRING, source_language STRING,
        selected_prompt_id BIGINT, selected_prompt_name STRING, prompt_text_used STRING,
        submitted_by STRING
    ) USING DELTA
    TBLPROPERTIES (
        delta.deletedFileRetentionDuration = 'interval 2557 days',
        delta.logRetentionDuration         = 'interval 2557 days'
    )
""")
# Migrate deployments created before per-document prompt selection existed.
# Delta's ADD COLUMNS is not idempotent (no IF NOT EXISTS), so this errors when
# the columns already exist — expected on a fresh table (created with them above)
# and on any re-run. Tolerate exactly that case; re-raise anything else.
try:
    _exec(f"""
        ALTER TABLE {DELTA_FQN}.bronze_documents ADD COLUMNS (
            selected_prompt_id BIGINT, selected_prompt_name STRING, prompt_text_used STRING
        )
    """)
    print("ok: bronze_documents prompt columns added")
except RuntimeError as ex:
    if "already exist" in str(ex).lower():
        print("bronze_documents prompt columns already present; skipped")
    else:
        raise

# Migrate deployments created before per-user attribution existed. Same
# non-idempotent ADD COLUMNS caveat as above — tolerate the already-exists case.
try:
    _exec(f"ALTER TABLE {DELTA_FQN}.bronze_documents ADD COLUMNS (submitted_by STRING)")
    print("ok: bronze_documents submitted_by column added")
except RuntimeError as ex:
    if "already exist" in str(ex).lower():
        print("bronze_documents submitted_by column already present; skipped")
    else:
        raise

# The app's access, granted with the deployer's own permissions where possible.
# Anything the deployer can't grant becomes an admin request (printed at the end)
# instead of stopping setup halfway.
def _owner(kind, name):
    """Who can make a grant on this object, for the admin request."""
    try:
        if kind == "catalog":
            return w.catalogs.get(name).owner
        if kind == "warehouse":
            return w.warehouses.get(name).creator_name
    except Exception:
        pass
    return None

def _app_has(securable_type, full_name, privileges):
    """True if the app's service principal already holds every privilege (direct or inherited)."""
    try:
        eff = w.api_client.do(
            "GET", f"/api/2.1/unity-catalog/effective-permissions/{securable_type}/{full_name}",
            query={"principal": sp_uuid})
    except Exception:
        return False
    held = {p.get("privilege") for a in eff.get("privilege_assignments", []) for p in a.get("privileges", [])}
    return "ALL_PRIVILEGES" in held or set(privileges) <= held

def _grant(securable_type, full_name, privileges, stmt, who):
    if _app_has(securable_type, full_name, privileges):
        print(f"  already granted: {', '.join(privileges)} on {securable_type} {full_name}")
        return
    try:
        _exec(stmt)
        print(f"  ok: {stmt}")
    except RuntimeError as e:
        if "PERMISSION_DENIED" in str(e) or "does not have" in str(e).lower():
            _ask(f"The app's service principal ({sp_uuid}) needs {', '.join(privileges)} on {securable_type} {full_name}",
                 stmt, who)
        else:
            raise

_cat_owner = _owner("catalog", uc_catalog)
_grant("catalog", uc_catalog, ["USE_CATALOG"],
       f"GRANT USE CATALOG ON CATALOG {uc_catalog} TO `{sp_uuid}`",
       f"the owner of catalog {uc_catalog}" + (f" ({_cat_owner})" if _cat_owner else "") + ", or anyone with MANAGE on it")
# One schema-level grant covers every table and volume in the schema, including later ones.
_grant("schema", DELTA_FQN, ["USE_SCHEMA", "SELECT", "MODIFY", "READ_VOLUME", "WRITE_VOLUME"],
       f"GRANT USE SCHEMA, SELECT, MODIFY, READ VOLUME, WRITE VOLUME ON SCHEMA {DELTA_FQN} TO `{sp_uuid}`",
       f"the owner of schema {DELTA_FQN}, or anyone with MANAGE on it")

# SQL warehouse: the app runs its Delta reads and writes on it.
try:
    w.api_client.do("PATCH", f"/api/2.0/permissions/warehouses/{warehouse_id}",
                    body={"access_control_list": [{"service_principal_name": sp_uuid, "permission_level": "CAN_USE"}]})
    print(f"  ok: app can use SQL warehouse {warehouse_id}")
except Exception:
    _wh_owner = _owner("warehouse", warehouse_id)
    _ask(f"The app's service principal ({sp_uuid}) needs Can use on SQL warehouse {warehouse_id}",
         f"SQL warehouse {warehouse_id} → Permissions → add service principal {sp_uuid} with Can use",
         "the warehouse owner" + (f" ({_wh_owner})" if _wh_owner else "") + ", or anyone with Can manage on it")

# Model endpoint: the Playground calls it as the app (translations run as the deployer).
if translation_model_endpoint:
    _mp = translation_model_endpoint.split(".")
    if len(_mp) == 3 and all(x.strip() for x in _mp):
        try:
            if _app_has("model_service", translation_model_endpoint, ["EXECUTE"]):
                print(f"  already granted: EXECUTE on {translation_model_endpoint}")
            else:
                w.api_client.do("PATCH", f"/api/2.1/unity-catalog/permissions/model_service/{translation_model_endpoint}",
                                body={"changes": [{"principal": sp_uuid, "add": ["EXECUTE"]}]})
                print(f"  ok: app can call Unity AI Gateway endpoint {translation_model_endpoint}")
        except Exception:
            _ask(f"The app's service principal ({sp_uuid}) needs EXECUTE on Unity AI Gateway endpoint {translation_model_endpoint}",
                 f"databricks grants update model_service {translation_model_endpoint} "
                 f"--json '{{\"changes\":[{{\"principal\":\"{sp_uuid}\",\"add\":[\"EXECUTE\"]}}]}}'",
                 "the endpoint's owner, or anyone with MANAGE on it or its schema")
    else:
        try:
            _ep = w.serving_endpoints.get(translation_model_endpoint)
            w.api_client.do("PATCH", f"/api/2.0/permissions/serving-endpoints/{_ep.id}",
                            body={"access_control_list": [{"service_principal_name": sp_uuid, "permission_level": "CAN_QUERY"}]})
            print(f"  ok: app can query serving endpoint {translation_model_endpoint}")
        except Exception:
            print(f"  note: couldn't grant the app Can query on {translation_model_endpoint} "
                  "(Databricks-hosted foundation model endpoints are usually open to all users)")
print("ok: app grants done" + (f"; {len(admin_asks)} need an admin (listed at the end)" if admin_asks else ""))

# COMMAND ----------

# MAGIC %md
# MAGIC ## Initial glossary → Delta mirror
# MAGIC
# MAGIC Full-refresh the Delta copy from Lakebase so the translation pipeline
# MAGIC has terminology available on its very first run (before any promotion
# MAGIC has triggered `delta_sync`). Reads directly from Lakebase here (we hold
# MAGIC a psycopg connection) and INSERT OVERWRITEs the Delta table.

# COMMAND ----------

with psycopg.connect(conninfo, password=pg_token) as conn:
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT entry_id, source_lang, target_lang, model_phrase, correction,
                   occurrences, distinct_reviewers, last_seen_at, created_at,
                   approved, source
            FROM {pg_schema}.translation_glossary
        """)
        g_cols = [d.name for d in cur.description]
        g_rows = [dict(zip(g_cols, r)) for r in cur.fetchall()]

if not g_rows:
    _exec(f"DELETE FROM {DELTA_FQN}.translation_glossary")
    print("glossary mirror: 0 rows (empty)")
else:
    def _lit(v):
        if v is None:
            return "NULL"
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, (int, float)):
            return repr(v)
        # datetime → ISO literal; everything else → escaped string
        import datetime as _dt
        if isinstance(v, _dt.datetime):
            return f"TIMESTAMP '{v.isoformat()}'"
        return "'" + str(v).replace("'", "''") + "'"

    CH = 500
    for i in range(0, len(g_rows), CH):
        chunk = g_rows[i : i + CH]
        vals = ",".join(
            "(" + ",".join([
                _lit(e["entry_id"]), _lit(e["source_lang"]), _lit(e["target_lang"]),
                _lit(e["model_phrase"]), _lit(e["correction"]),
                _lit(e["occurrences"]), _lit(e["distinct_reviewers"]),
                _lit(e["last_seen_at"]), _lit(e["created_at"]),
                _lit(e["approved"]), _lit(e.get("source") or "tenant"),
                "current_timestamp()",
            ]) + ")"
            for e in chunk
        )
        verb = "INSERT OVERWRITE" if i == 0 else "INSERT INTO"
        _exec(f"""
            {verb} {DELTA_FQN}.translation_glossary
            (entry_id, source_lang, target_lang, model_phrase, correction,
             occurrences, distinct_reviewers, last_seen_at, created_at,
             approved, source, ingested_at)
            VALUES {vals}
        """)
    print(f"glossary mirror: {len(g_rows)} rows synced to Delta")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Pre-create Volume subdirectories

# COMMAND ----------

vol_root = f"/Volumes/{uc_catalog}/{uc_schema}/{uc_volume_name}"
for sub in ("raw_documents", "translated_inplace", "translated_reviewed", "golden",
            "glossary_imports"):
    p = f"{vol_root}/{sub}"
    try:
        w.files.create_directory(p)
        print(f"created: {p}")
    except Exception as e:
        print(f"exists/skipped: {p} ({type(e).__name__})")

# Deploy-time policy for the app (server/model_policy.py) and the pipeline watcher.
# Rewritten on every run so a redeploy with a changed variable takes effect.
import io
_deployment = {
    "require_unity_gateway": require_unity_gateway,
    "translation_model_endpoint": translation_model_endpoint,
}
try:
    w.files.create_directory(f"{vol_root}/config")
except Exception:
    pass
w.files.upload(f"{vol_root}/config/deployment.json",
               io.BytesIO(json.dumps(_deployment, indent=2).encode("utf-8")), overwrite=True)
print(f"ok: wrote {vol_root}/config/deployment.json {_deployment}")
_parts = translation_model_endpoint.split(".")
if (require_unity_gateway and translation_model_endpoint
        and not (len(_parts) == 3 and all(x.strip() for x in _parts))):
    print(f"WARNING: translation_model_endpoint {translation_model_endpoint!r} is not a Unity AI "
          "Gateway endpoint (catalog.schema.endpoint). Translations will fail until Settings "
          "uses one, or redeploy with require_unity_gateway set to false.")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Attach the file-arrival trigger to the translation pipeline
# MAGIC
# MAGIC The bundle creates the pipeline job WITHOUT the trigger — Apps' Jobs
# MAGIC API validates the file-arrival URL against an existing Volume +
# MAGIC subdirectory at create time, which races with the bundle's own
# MAGIC volume creation. We add the trigger here, after the subdirs exist.
# MAGIC Idempotent: re-running this just resets the trigger.

# COMMAND ----------

from databricks.sdk.service.jobs import (
    TriggerSettings, FileArrivalTriggerConfiguration, PauseStatus, JobSettings,
    JobAccessControlRequest, JobPermissionLevel,
)

_trigger_job_id = _pipeline_job_id()
if not _trigger_job_id:
    print("WARNING: pipeline job not found — was bundle deploy run?")
else:
    pj = w.jobs.get(_trigger_job_id)
    trigger_url = f"{vol_root}/raw_documents/"
    w.jobs.update(
        job_id=pj.job_id,
        new_settings=JobSettings(
            trigger=TriggerSettings(
                pause_status=PauseStatus.UNPAUSED,
                file_arrival=FileArrivalTriggerConfiguration(
                    url=trigger_url,
                    min_time_between_triggers_seconds=60,
                    wait_after_last_change_seconds=60,
                ),
            ),
        ),
    )
    print(f"ok: attached file-arrival trigger to job {pj.job_id} watching {trigger_url}")

    # The App SP calls the Jobs API to drive the Processing Status view (is a run
    # active + how long). jobs.list()/list_runs() only return jobs the caller can
    # see, so the SP needs at least CAN_VIEW. update_permissions MERGES (unlike
    # set_permissions, which would replace the owner ACL), so existing grants are
    # preserved. Best-effort: the doc list still renders if this fails.
    try:
        w.jobs.update_permissions(
            job_id=pj.job_id,
            access_control_list=[JobAccessControlRequest(
                service_principal_name=sp_uuid,
                permission_level=JobPermissionLevel.CAN_VIEW,
            )],
        )
        print(f"ok: granted App SP {sp_uuid} CAN_VIEW on job {pj.job_id}")
    except Exception as ex:
        print(f"WARNING: could not grant App SP CAN_VIEW on job {pj.job_id}: {ex}")

# COMMAND ----------

print(f"\npostdeploy complete · app SP {sp_uuid} · catalog {uc_catalog} · schema {uc_schema}")

# COMMAND ----------

if admin_asks:
    print("\n=== Admin requests: the app is fully working once these are done ===")
    for i, req in enumerate(admin_asks, 1):
        print(f"{i}. {req['what']}\n   Ask: {req['who']}\n   Fix: {req['fix']}")
else:
    print("\nAll of the app's grants are in place; nothing needs an admin.")

# COMMAND ----------

# dbutils.notebook.exit raises an exception — kept outside the main flow.
dbutils.notebook.exit(json.dumps({
    "ok": True,
    "admin_requests": admin_asks,
    "app_sp_uuid": sp_uuid,
    "uc_catalog":  uc_catalog,
    "uc_schema":   uc_schema,
    "uc_volume":   uc_volume_name,
    "lakebase_mode": "project",
}))
