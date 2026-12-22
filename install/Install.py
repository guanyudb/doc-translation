# Databricks notebook source
# MAGIC %md
# MAGIC # Install or upgrade Doc Translation Review, from this Git folder
# MAGIC
# MAGIC Run the cells in order, or ask Genie Code: **@doc-translation-install install the app**.
# MAGIC Everything runs as you. One step happens outside this notebook: the bundle **Deploy**
# MAGIC button (step 5).
# MAGIC
# MAGIC 1. Discover what you can use · 2. Fill in Settings · 3. Preflight (read-only) ·
# MAGIC 4. Write the deployment config · 5. **Deploy (button)** · 6. Finish · Diagnose any time

# COMMAND ----------

# MAGIC %pip install --quiet "databricks-sdk>=0.100" "psycopg[binary]"   # psycopg: only to wake a suspended Lakebase compute

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# Imports. Safe to run any time; changes nothing.
import os
import sys
import types

_nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
REPO_ROOT = "/Workspace" + os.path.dirname(os.path.dirname(_nb))   # the Git folder

from databricks.sdk import WorkspaceClient
w = WorkspaceClient()

# Load the install helpers through the workspace API instead of `import`: on notebook
# compute, a plain import can keep serving an older copy of the file after a Pull.
_lib_path = f"{REPO_ROOT}/install/install_lib.py"
lib = types.ModuleType("doc_translation_install")
sys.modules[lib.__name__] = lib
exec(compile(w.workspace.download(_lib_path).read().decode("utf-8"), _lib_path, "exec"), lib.__dict__)
print(f"Git folder: {REPO_ROOT}\nSigned in as: {w.current_user.me().user_name}")

# COMMAND ----------

# MAGIC %md
# MAGIC ### Install the Genie Code skill (once per user)
# MAGIC Copies `genie/skills/doc-translation-install` into your skills folder. Start a new Genie Code chat afterwards.

# COMMAND ----------

print("Skill installed at", lib.install_skill(w, REPO_ROOT))

# COMMAND ----------

# MAGIC %md
# MAGIC ### 1. Discover

# COMMAND ----------

lib.show(lib.discover(w))

# COMMAND ----------

# MAGIC %md
# MAGIC ### 2. Settings
# MAGIC Fill these in (Genie Code can do it for you). For a new install, use a **new** schema name.

# COMMAND ----------

cfg = lib.InstallConfig(
    app_name="doc-translation",
    target="",                         # blank = the app name
    uc_catalog="",
    uc_schema="doc_translation",
    uc_volume_name="doc-translation",
    pg_schema="doc_translation",
    lakebase_project="",
    lakebase_branch="production",
    warehouse_id="",
    translation_model_endpoint="",     # Unity AI Gateway endpoint: catalog.schema.endpoint
    require_unity_gateway="true",
    translation_target_language="English",
    enable_seed_glossary="true",
    app_admin_emails="",               # blank = you
)
print("target:", cfg.target_name())

# COMMAND ----------

# MAGIC %md
# MAGIC ### 3. Preflight (read-only)

# COMMAND ----------

ready = lib.show_checks(lib.preflight(w, cfg))

# COMMAND ----------

# MAGIC %md
# MAGIC **If Preflight flagged the Lakebase compute:** run the next cell. It turns scale-to-zero
# MAGIC off on the compute and wakes it (a small always-on cost), so the deploy doesn't time out.
# MAGIC Then re-run Preflight.

# COMMAND ----------

lib.show(lib.keep_lakebase_awake(w, cfg))

# COMMAND ----------

# MAGIC %md
# MAGIC ### 4. Write the deployment config
# MAGIC Writes `deploy/targets/<target>.yml` in this Git folder. It isn't committed.

# COMMAND ----------

assert ready, "Fix the preflight failures first."
print("Wrote", lib.write_target(w, REPO_ROOT, cfg))
print(f"Next: Deploy target '{cfg.target_name()}'. The dropdown starts on 'prod'; change it.")

# COMMAND ----------

# MAGIC %md
# MAGIC ### 5. Deploy: in the UI
# MAGIC 1. Open **`databricks.yml`** in this Git folder.
# MAGIC 2. Click the **Deployments** icon (rocket).
# MAGIC 3. **Change the target dropdown**: it starts on `prod`, which has no settings. Choose
# MAGIC    your target (the name printed in step 2), then click **Deploy**.
# MAGIC 4. Review the dialog. **If it lists anything to delete or recreate, cancel.** Otherwise click **Deploy**.
# MAGIC 5. Wait for it to finish, then run step 6.

# COMMAND ----------

# MAGIC %md
# MAGIC ### 6. Finish: run setup, then deploy and start the app

# COMMAND ----------

result = lib.finish(w, cfg)
lib.show(result)
if result["admin_requests"]:
    print("\nForward these to an admin; the app is fully working once they're done.")

# COMMAND ----------

# MAGIC %md
# MAGIC ### Diagnose (any time)

# COMMAND ----------

lib.show(lib.diagnose(w, cfg))
