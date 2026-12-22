# Databricks notebook source
# MAGIC %md
# MAGIC # Auto-Translate Watcher
# MAGIC
# MAGIC Orchestration wrapper for the in-place DOCX translation pipeline.
# MAGIC Triggered by file-arrival events on the `raw_documents/` Volume folder.
# MAGIC
# MAGIC On each fire:
# MAGIC 1. Scan `raw_documents/` for `.docx` files
# MAGIC 2. Skip files that already have a translated counterpart in `translated_inplace/`
# MAGIC 3. Upsert a `bronze_documents` Delta row per landing (status `TRANSLATING`)
# MAGIC 4. Call the inner translation notebook **once per unpaired file** via `dbutils.notebook.run`
# MAGIC 5. Update `bronze_documents` to `TRANSLATED` (or `FAILED_TRANSLATION` with error)
# MAGIC
# MAGIC No state lives in this notebook — it's restart-safe: re-running it after a crash
# MAGIC just resumes wherever it left off (idempotent on file presence).

# COMMAND ----------

import datetime
import hashlib
import json
import os
import re
import uuid

# COMMAND ----------

# MAGIC %md
# MAGIC ## Parameters

# COMMAND ----------

dbutils.widgets.text("raw_dir",
    "/Volumes/hls_amer_catalog/guanyu_chen/doc-translation/raw_documents",
    "Raw DOCX folder (watched)")
dbutils.widgets.text("translated_dir",
    "/Volumes/hls_amer_catalog/guanyu_chen/doc-translation/translated_inplace",
    "Translated output folder")
dbutils.widgets.text("target_language", "English", "Target language")
dbutils.widgets.text("model_endpoint", "databricks-claude-sonnet-4-6", "FMAPI model endpoint")
dbutils.widgets.text("max_workers", "8", "Concurrent workers per file")
dbutils.widgets.text("max_pages", "0", "Page limit (0 = all)")
dbutils.widgets.text("translator_notebook_path",
    "/Users/guanyu.chen@databricks.com/Translation PoC/DOCX Inplace Translation",
    "Inner translation notebook")
dbutils.widgets.text("bronze_catalog", "hls_amer_catalog", "Catalog for bronze_documents")
dbutils.widgets.text("bronze_schema",  "guanyu_chen",      "Schema for bronze_documents")
dbutils.widgets.text("glossary_delta_table", "",
    "FQN of the translation_glossary Delta mirror (empty = glossary injection off)")
dbutils.widgets.text("pdf_translator_notebook_path", "",
    "Inner PDF translation notebook (empty = PDFs skipped)")
dbutils.widgets.text("warehouse_id", "",
    "SQL warehouse id — required for the PDF path (ai_parse_document)")
dbutils.widgets.text("enable_batching", "true",
    "Group small segments into one model request (cost) — passed to the inner notebooks")
dbutils.widgets.text("batch_size", "8", "Max small segments per batched request")

raw_dir            = dbutils.widgets.get("raw_dir").rstrip("/")
translated_dir     = dbutils.widgets.get("translated_dir").rstrip("/")
target_language    = dbutils.widgets.get("target_language").strip()
model_endpoint     = dbutils.widgets.get("model_endpoint").strip()
max_workers        = dbutils.widgets.get("max_workers").strip()
max_pages          = dbutils.widgets.get("max_pages").strip()
translator_nb_path = dbutils.widgets.get("translator_notebook_path").strip()
bronze_catalog     = dbutils.widgets.get("bronze_catalog").strip()
bronze_schema      = dbutils.widgets.get("bronze_schema").strip()
glossary_delta_table = dbutils.widgets.get("glossary_delta_table").strip()
pdf_translator_nb_path = dbutils.widgets.get("pdf_translator_notebook_path").strip()
warehouse_id       = dbutils.widgets.get("warehouse_id").strip()
# Normalize to exactly "true"/"false" (default on) so the inner notebooks' dropdown widgets
# — whose allowed values are ["true","false"] — never reject a capitalized/odd value like
# "True" or "1" at param binding.
enable_batching    = ("false" if dbutils.widgets.get("enable_batching").strip().lower()
                       in ("false", "0", "no", "off") else "true")
batch_size         = dbutils.widgets.get("batch_size").strip() or "8"

lang_slug = re.sub(r"[^a-z0-9]+", "_", target_language.lower()).strip("_") or "translated"
bronze_fqn = f"{bronze_catalog}.{bronze_schema}.bronze_documents"

# Runtime model override: the app's Settings page writes the chosen FMAPI model
# to {vol_root}/config/settings.json (see server/settings.py). If it's present
# and the app has been configured, it wins over the job-param default so an
# operator can switch models without redeploying the pipeline. The .prompt
# sidecar stays the per-document override for the system prompt; this is the
# global model endpoint.
_vol_root = raw_dir[: -len("/raw_documents")] if raw_dir.endswith("/raw_documents") else raw_dir.rsplit("/", 1)[0]
_settings_path = f"{_vol_root}/config/settings.json"
try:
    if os.path.exists(_settings_path):
        with open(_settings_path, "r", encoding="utf-8") as _fh:
            _s = json.load(_fh)
        if isinstance(_s, dict) and _s.get("is_configured") and (_s.get("model_endpoint") or "").strip():
            if _s["model_endpoint"].strip() != model_endpoint:
                print(f"model_endpoint  : overriding job default with Settings value {_s['model_endpoint'].strip()!r}")
            model_endpoint = _s["model_endpoint"].strip()
except Exception as _e:
    print(f"  (settings.json read skipped: {_e})")

# Model policy (mirrors server/model_policy.py): Gateway-only unless the setup job
# wrote require_unity_gateway=false to config/deployment.json. A missing file
# means the default (Gateway-only). Checked once here; each file then fails with
# this message in bronze_documents (visible in the app) instead of translating.
require_unity_gateway = True
try:
    _dep_path = f"{_vol_root}/config/deployment.json"
    if os.path.exists(_dep_path):
        with open(_dep_path, "r", encoding="utf-8") as _fh:
            _v = json.load(_fh).get("require_unity_gateway")
        if _v is not None:
            require_unity_gateway = str(_v).strip().lower() not in ("false", "0", "no", "off")
except Exception as _e:
    print(f"  (deployment.json read skipped: {_e}; defaulting to Gateway-only)")
_mp = model_endpoint.split(".")
model_policy_error = None
if not model_endpoint:
    model_policy_error = "No model endpoint is configured. Set one in the app's Settings."
elif require_unity_gateway and not (len(_mp) == 3 and all(x.strip() for x in _mp)):
    model_policy_error = (
        f"'{model_endpoint}' is not a Unity AI Gateway endpoint. This deployment only "
        "accepts Unity AI Gateway endpoints, named catalog.schema.endpoint. Update the "
        "model in the app's Settings, or redeploy with require_unity_gateway set to false.")

print(f"raw_dir         : {raw_dir}")
print(f"translated_dir  : {translated_dir}")
print(f"target_language : {target_language} (slug={lang_slug})")
print(f"model_endpoint  : {model_endpoint}")
print(f"model policy    : {'Unity AI Gateway only' if require_unity_gateway else 'Gateway or serving'}"
      f"{'  -> BLOCKED: ' + model_policy_error if model_policy_error else ''}")
print(f"translator      : {translator_nb_path}")
print(f"bronze table    : {bronze_fqn}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Ensure bronze_documents Delta table exists

# COMMAND ----------

spark.sql(f"CREATE SCHEMA IF NOT EXISTS {bronze_catalog}.{bronze_schema}")
# Migration for tables created before source_language existed.
try:
    spark.sql(f"ALTER TABLE {bronze_fqn} ADD COLUMNS (source_language STRING)")
except Exception:
    pass  # column already present, or table doesn't exist yet (created below)
# Migration for tables created before per-document prompt selection existed.
try:
    spark.sql(f"""
        ALTER TABLE {bronze_fqn} ADD COLUMNS (
            selected_prompt_id BIGINT, selected_prompt_name STRING, prompt_text_used STRING
        )
    """)
except Exception:
    pass  # columns already present, or table doesn't exist yet (created below)
# Migration for tables created before per-user attribution existed.
try:
    spark.sql(f"ALTER TABLE {bronze_fqn} ADD COLUMNS (submitted_by STRING)")
except Exception:
    pass  # column already present, or table doesn't exist yet (created below)
spark.sql(f"""
    CREATE TABLE IF NOT EXISTS {bronze_fqn} (
        document_id              STRING,
        file_name                STRING,
        input_path               STRING,
        input_hash_sha256        STRING,
        input_size_bytes         BIGINT,
        landed_at                TIMESTAMP,
        first_seen_at            TIMESTAMP,
        translation_status       STRING,
        translation_started_at   TIMESTAMP,
        translation_ended_at     TIMESTAMP,
        translation_output_path  STRING,
        translation_error        STRING,
        translator_run_id        STRING,
        model_endpoint           STRING,
        target_language          STRING,
        source_language          STRING,
        selected_prompt_id       BIGINT,
        selected_prompt_name     STRING,
        prompt_text_used         STRING,
        submitted_by             STRING
    )
    USING DELTA
    COMMENT 'Every .docx landing in raw_documents/; orchestration audit + translation status'
    TBLPROPERTIES (
        delta.deletedFileRetentionDuration = 'interval 2557 days',
        delta.logRetentionDuration         = 'interval 2557 days'
    )
""")
print("ok: bronze_documents present")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Scan raw_documents → keep only files needing translation

# COMMAND ----------

def sha256_file(local_path: str) -> str:
    h = hashlib.sha256()
    with open(local_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def _to_fs(p: str) -> str:
    """dbutils returns paths like 'dbfs:/Volumes/...'. open() wants '/Volumes/...'."""
    return p[len("dbfs:"):] if p.startswith("dbfs:") else p

def _slug(lang: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (lang or "").lower()).strip("_") or "translated"

def _target_for(fs_path: str) -> str:
    """Per-file target language. The app writes a `<name>.docx.lang` sidecar
    next to an uploaded file carrying the reviewer's chosen target. If present,
    it overrides the job-level default; otherwise use the job default."""
    sidecar = fs_path + ".lang"
    try:
        if os.path.exists(sidecar):
            with open(sidecar, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
            if val:
                return val
    except Exception:
        pass
    return target_language


def _prompt_for(fs_path: str) -> dict:
    """Per-file prompt snapshot. The app writes a `<name>.docx.prompt` sidecar
    containing JSON {prompt_id, name, body} — the frozen text of the prompt the
    reviewer chose at upload. Returns {} when there's no sidecar (e.g. a file
    dropped straight into the Volume), in which case the inner notebook falls
    back to its built-in TRANSLATE_SYSTEM."""
    sidecar = fs_path + ".prompt"
    try:
        if os.path.exists(sidecar):
            with open(sidecar, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and (data.get("body") or "").strip():
                return {
                    "id": data.get("prompt_id"),
                    "name": (data.get("name") or "").strip(),
                    "body": data["body"],
                }
    except Exception:
        pass
    return {}


def _submitted_by_for(fs_path: str) -> str | None:
    """Per-file uploader identity. The app writes a `<name>.docx.user` sidecar
    carrying the signed-in reviewer's email (from X-Forwarded-Email) at upload.
    Returns None for files dropped straight into the Volume (no sidecar), which
    then have a NULL submitted_by and won't show in any user's status view."""
    sidecar = fs_path + ".user"
    try:
        if os.path.exists(sidecar):
            with open(sidecar, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
            if val:
                return val
    except Exception:
        pass
    return None

raw_files = []
for entry in dbutils.fs.ls(raw_dir):
    name = entry.name.rstrip("/")
    low = name.lower()
    if low.endswith(".docx"):
        ext = ".docx"
    elif low.endswith(".pdf"):
        ext = ".pdf"
    else:
        continue
    if name.startswith("~$"):  # Word lock files
        continue
    raw_files.append({
        "path":  _to_fs(entry.path),
        "name":  name,
        "ext":   ext,
        "size":  entry.size,
        "modified_ms": entry.modificationTime,
    })

# Filter out already-translated files
unpaired = []
for f in raw_files:
    ext = f["ext"]
    # PDF requires the inner PDF notebook to be configured; skip PDFs if not
    # (leaves them untranslated rather than crashing the run).
    if ext == ".pdf" and not pdf_translator_nb_path:
        print(f"  (skipping {f['name']}: no PDF translator notebook configured)")
        continue
    stem = f["name"][: -len(ext)]
    file_target = _target_for(f["path"])
    file_slug = _slug(file_target)
    # DOCX → an in-place translated .docx; PDF → a .pdf.json translation artifact
    # (rendered identically to a DOCX pair by server/pdf_render.py).
    if ext == ".pdf":
        expected_out = f"{translated_dir}/{stem}_translated_{file_slug}.pdf.json"
    else:
        expected_out = f"{translated_dir}/{stem}_translated_{file_slug}.docx"
    # `dbutils.fs.head` on a Volume from serverless raises an internal
    # error instead of a clean FileNotFoundError, so we can't rely on it.
    # Plain POSIX `os.path.exists` against the FUSE-mounted Volume path
    # is reliable for file presence.
    if os.path.exists(expected_out):
        continue
    unpaired.append({**f, "expected_output": expected_out, "stem": stem,
                     "target_language": file_target,
                     "prompt": _prompt_for(f["path"]),
                     "submitted_by": _submitted_by_for(f["path"])})

print(f"raw files   : {len(raw_files)}")
print(f"already done: {len(raw_files) - len(unpaired)}")
print(f"to translate: {len(unpaired)}")
for f in unpaired:
    print(f"  → {f['name']} ({f['size']:,} bytes)")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Translate each unpaired file via the inner notebook

# COMMAND ----------

if not unpaired:
    print("Nothing to do.")
    dbutils.notebook.exit("noop")

results = []
for f in unpaired:
    name = f["name"]
    fs_path = f["path"]
    print(f"\n=== {name} ===")

    # Hash + audit row BEFORE we kick off
    try:
        h = sha256_file(fs_path)
    except Exception as e:
        print(f"  ! hash failed: {e}")
        h = None

    doc_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{fs_path}:{h or ''}"))
    landed = datetime.datetime.fromtimestamp(f["modified_ms"] / 1000, tz=datetime.timezone.utc)
    first_seen = datetime.datetime.now(datetime.timezone.utc)
    file_target = f.get("target_language") or target_language
    file_target_sql = file_target.replace("'", "''")

    # Per-document prompt snapshot (frozen at upload). Empty dict → NULLs, and
    # the inner notebook falls back to its built-in TRANSLATE_SYSTEM.
    prompt = f.get("prompt") or {}
    prompt_body = prompt.get("body") or ""

    def _sql_str(v: str) -> str:
        # Spark SQL string literals interpret backslash escapes by default, so
        # escape backslashes before single quotes to preserve the text verbatim.
        return "'" + v.replace("\\", "\\\\").replace("'", "''") + "'"

    prompt_id_sql = str(int(prompt["id"])) if prompt.get("id") is not None else "CAST(NULL AS BIGINT)"
    prompt_name_sql = _sql_str(prompt["name"]) if prompt.get("name") else "CAST(NULL AS STRING)"
    prompt_body_sql = _sql_str(prompt_body) if prompt_body else "CAST(NULL AS STRING)"

    submitted_by = f.get("submitted_by")
    submitted_by_sql = _sql_str(submitted_by) if submitted_by else "CAST(NULL AS STRING)"

    # Bronze upsert: TRANSLATING
    spark.sql(f"""
        MERGE INTO {bronze_fqn} AS t
        USING (SELECT
            '{doc_id}' AS document_id,
            '{name}' AS file_name,
            '{fs_path}' AS input_path,
            { "'" + h + "'" if h else "CAST(NULL AS STRING)" } AS input_hash_sha256,
            CAST({f['size']} AS BIGINT) AS input_size_bytes,
            TIMESTAMP '{landed.isoformat()}' AS landed_at,
            TIMESTAMP '{first_seen.isoformat()}' AS first_seen_at,
            'TRANSLATING' AS translation_status,
            current_timestamp() AS translation_started_at,
            '{model_endpoint}' AS model_endpoint,
            '{file_target_sql}' AS target_language,
            {prompt_id_sql} AS selected_prompt_id,
            {prompt_name_sql} AS selected_prompt_name,
            {prompt_body_sql} AS prompt_text_used,
            {submitted_by_sql} AS submitted_by
        ) AS s
        ON t.document_id = s.document_id
        WHEN MATCHED THEN UPDATE SET
            translation_status     = s.translation_status,
            translation_started_at = s.translation_started_at,
            translation_error      = NULL,
            translation_ended_at   = NULL,
            model_endpoint         = s.model_endpoint,
            target_language        = s.target_language,
            selected_prompt_id     = s.selected_prompt_id,
            selected_prompt_name   = s.selected_prompt_name,
            prompt_text_used       = s.prompt_text_used
        WHEN NOT MATCHED THEN INSERT (
            document_id, file_name, input_path, input_hash_sha256, input_size_bytes,
            landed_at, first_seen_at, translation_status, translation_started_at,
            model_endpoint, target_language,
            selected_prompt_id, selected_prompt_name, prompt_text_used, submitted_by
        ) VALUES (
            s.document_id, s.file_name, s.input_path, s.input_hash_sha256, s.input_size_bytes,
            s.landed_at, s.first_seen_at, s.translation_status, s.translation_started_at,
            s.model_endpoint, s.target_language,
            s.selected_prompt_id, s.selected_prompt_name, s.prompt_text_used, s.submitted_by
        )
    """)

    # Direct Volume paths. The inner notebook reads/writes the .docx in
    # whole-file mode (open().read() → BytesIO → ZipFile → BytesIO → open().write()),
    # which is reliable on serverless Volume FUSE — unlike random-access
    # zipfile reads against the FUSE mount, which fail with OSError [Errno 5].
    try:
        if model_policy_error:
            raise RuntimeError(model_policy_error)
        if f["ext"] == ".pdf":
            # PDF path: parse (ai_parse_document on the warehouse) + translate +
            # write the .pdf.json artifact. Same JSON exit contract (carries
            # source_language_code) so the status update below is format-agnostic.
            inner_result = dbutils.notebook.run(
                pdf_translator_nb_path,
                timeout_seconds=7200,
                arguments={
                    "input_path":           fs_path,
                    "output_dir":           translated_dir,
                    "target_language":      file_target,
                    "model_endpoint":       model_endpoint,
                    "warehouse_id":         warehouse_id,
                    "glossary_delta_table": glossary_delta_table,
                    "custom_system_prompt": prompt_body,
                    "max_workers":          max_workers,
                    "enable_batching":      enable_batching,
                    "batch_size":           batch_size,
                    "require_unity_gateway": "true" if require_unity_gateway else "false",
                },
            )
        else:
            inner_result = dbutils.notebook.run(
                translator_nb_path,
                timeout_seconds=7200,
                arguments={
                    "input_path":             fs_path,
                    "output_dir":             translated_dir,
                    "target_language":        file_target,
                    "model_endpoint":         model_endpoint,
                    "max_workers":            max_workers,
                    "max_pages":              max_pages,
                    "skip_if_already_target": "true",
                    "glossary_delta_table":   glossary_delta_table,
                    "custom_system_prompt":   prompt_body,
                    "enable_batching":        enable_batching,
                    "batch_size":             batch_size,
                    "require_unity_gateway":  "true" if require_unity_gateway else "false",
                },
            )
        out_path = f["expected_output"]
        # The inner notebook returns a JSON payload with the auto-detected
        # source language. Parse it defensively — older notebook versions or a
        # non-JSON exit shouldn't fail the run.
        src_lang = None
        try:
            import json as _json
            payload = _json.loads(str(inner_result))
            src_lang = payload.get("source_language_code")
        except Exception:
            pass
        src_lang_sql = f"'{src_lang}'" if src_lang else "CAST(NULL AS STRING)"
        spark.sql(f"""
            UPDATE {bronze_fqn}
            SET translation_status      = 'TRANSLATED',
                translation_ended_at    = current_timestamp(),
                translation_output_path = '{out_path}',
                translator_run_id       = '{str(inner_result)[:64]}',
                source_language         = {src_lang_sql}
            WHERE document_id = '{doc_id}'
        """)
        print(f"  ✓ → {out_path}  (source={src_lang or 'unknown'})")
        results.append({"doc": name, "status": "TRANSLATED", "output": out_path,
                        "source_language": src_lang})
    except Exception as e:
        err = str(e).replace("'", "''")[:1000]
        spark.sql(f"""
            UPDATE {bronze_fqn}
            SET translation_status = 'FAILED_TRANSLATION',
                translation_ended_at = current_timestamp(),
                translation_error = '{err}'
            WHERE document_id = '{doc_id}'
        """)
        print(f"  ✗ FAILED: {e}")
        results.append({"doc": name, "status": "FAILED_TRANSLATION", "error": err})

print(f"\nDone — {len([r for r in results if r['status']=='TRANSLATED'])} ok, "
      f"{len([r for r in results if r['status']=='FAILED_TRANSLATION'])} failed")

dbutils.notebook.exit(str({"processed": len(results), "results": results}))
