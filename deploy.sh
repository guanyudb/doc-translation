#!/usr/bin/env bash
# Doc Translation Review Platform — one-command deploy via DAB.
#
# Usage:
#   ./deploy.sh                  # deploys the 'prod' target
#   ./deploy.sh <target>         # deploys a custom target name
#   ./deploy.sh prod --profile <profile>  # passes through to databricks
#
# Prerequisites (workspace must already have):
#   * A Unity Catalog with CREATE SCHEMA + CREATE VOLUME permission for you
#   * A Lakebase Autoscaling Project (branch + database)
#   * A SQL warehouse (any serverless 2X-Small is fine)
#   * `.databricks/bundle/<target>/variable-overrides.json` populated from
#     `variable-overrides.example.json`
#
# Steps:
#   0. build the frontend into static/ (skipped if already built)
#   1. preview the deploy; stop before anything is deleted or recreated
#      (and stop if the Lakebase compute is suspended)
#   2. bundle deploy
#   3. setup job: grants what the deployer can, lists the rest as admin requests
#   4. bundle run app (source push + start)
#   5. let the app start the pipeline job

set -euo pipefail

TARGET="${1:-prod}"
shift || true
EXTRA_FLAGS="$@"

echo "==> deploying target: $TARGET"

# Sanity check: variable-overrides.json must exist
OVERRIDES=".databricks/bundle/$TARGET/variable-overrides.json"
if [[ ! -f "$OVERRIDES" ]]; then
    echo "ERROR: $OVERRIDES is missing."
    echo "       Run  ./init.sh $TARGET  to create it from the template, then edit it and re-run."
    exit 1
fi


# Step 0 — build the React frontend into static/ (unless already built).
# The Apps runtime has no Node, so the SPA must be prebuilt and shipped as
# static/. Skips the build if static/index.html is newer than the frontend
# sources (cheap re-deploys); pass FORCE_BUILD=1 to always rebuild.
if [[ "${SKIP_BUILD:-0}" != "1" ]]; then
    if [[ ! -f static/index.html || "${FORCE_BUILD:-0}" == "1" ]]; then
        echo "==> step 0: build React frontend"
        ./build.sh
    else
        echo "==> step 0: static/ present — skipping frontend build (FORCE_BUILD=1 to rebuild)"
    fi
fi

# Step 1 — preview the deploy and stop before anything is deleted or recreated.
# A changed name (app, schema, volume) makes the bundle replace the resource, and
# replacing it loses what's in it. lifecycle.prevent_destroy in resources/ blocks
# that at deploy time too; this stops earlier with a readable list.
echo "==> step 1: preview changes"
PLAN_JSON=$(mktemp)
databricks bundle plan -t "$TARGET" -o json $EXTRA_FLAGS > "$PLAN_JSON"
PLAN_JSON="$PLAN_JSON" ALLOW="${ALLOW_DESTRUCTIVE:-0}" python3 <<'PYGATE'
import json, os, sys
plan = json.load(open(os.environ["PLAN_JSON"])).get("plan") or {}
counts, risky = {}, []
for key, entry in plan.items():
    action = entry.get("action") or "skip"
    counts[action] = counts.get(action, 0) + 1
    if action in ("delete", "recreate") and not entry.get("state_only") and not entry.get("gone"):
        risky.append((action, key))
print("    " + (", ".join(f"{n} to {a}" for a, n in sorted(counts.items())) or "no changes"))
for action, key in risky:
    print(f"    !! would {action.upper()}: {key}")
if risky and os.environ.get("ALLOW") != "1":
    print("    Stopped: this deploy would delete or recreate resources, and their data.")
    print("    Usually a name in your config changed. To go ahead anyway: ALLOW_DESTRUCTIVE=1 ./deploy.sh ...")
    sys.exit(2)
PYGATE
rm -f "$PLAN_JSON"

# Step 1b — the Lakebase compute must be running. Databricks creates the app's database
# role on it when the app is created or deployed, and that times out on a suspended
# (scaled-to-zero) compute: "Failed to grant permission on the resource postgres".
echo "==> step 1b: check the Lakebase compute"
OVR="$OVERRIDES" FLAGS="$EXTRA_FLAGS" python3 <<'PYLB'
import json, os, subprocess, sys
d = json.load(open(os.environ["OVR"]))
flags = os.environ.get("FLAGS", "").split()
ep = f"projects/{d.get('lakebase_project', '')}/branches/{d.get('lakebase_branch') or 'production'}/endpoints/primary"
r = subprocess.run(["databricks", "postgres", "get-endpoint", ep, "-o", "json", *flags], capture_output=True, text=True)
if r.returncode != 0:
    print(f"    (couldn't read {ep}; skipping this check: {r.stderr.strip()[:200]})")
    sys.exit(0)
e = json.loads(r.stdout or "{}")
st, spec = e.get("status") or {}, e.get("spec") or {}
fix = (f"databricks postgres update-endpoint {ep} spec.no_suspension "
       f"--json '{{\"spec\": {{\"no_suspension\": true}}}}' {' '.join(flags)}").strip()
if st.get("current_state") != "ACTIVE":
    print(f"    Stopped: the Lakebase compute is {st.get('current_state') or 'not running'} (scaled to zero).")
    print("    Databricks creates the app's database role on it during the deploy, which times out on a")
    print("    suspended compute. This turns scale-to-zero off, which also wakes it; then re-run:")
    print(f"      {fix}")
    sys.exit(3)
if st.get("suspend_timeout_duration") and not spec.get("no_suspension"):
    print(f"    Warning: the compute scales to zero after {st['suspend_timeout_duration']} idle. If it's")
    print(f"    suspended while the app starts, the deploy times out. To turn that off:\n      {fix}")
else:
    print("    ok: running, scale-to-zero off")
PYLB

# Step 2 — bundle deploy (the plan above already passed the gate).
# A lock means someone else is deploying this target right now. If a crashed
# run left a stale lock, re-run with FORCE_LOCK=1.
echo "==> step 2: bundle deploy"
databricks bundle deploy -t "$TARGET" --auto-approve ${FORCE_LOCK:+--force-lock} $EXTRA_FLAGS

# Step 3 — setup job: Lakebase DDL, the app's grants (or admin requests), Delta tables, volume dirs, trigger
echo "==> step 3: postdeploy_setup"
databricks bundle run -t "$TARGET" doc_translation_postdeploy_setup $EXTRA_FLAGS

# Step 4 — App source push + start
echo "==> step 4: deploy + start app"
databricks bundle run -t "$TARGET" doc_translation_app $EXTRA_FLAGS

# Step 5 — grant the app SP CAN_MANAGE_RUN on the translation pipeline job.
# The app triggers this job to re-translate a DOCX (POST /retranslate); without
# run permission that fails. `bundle deploy` (step 2) resets job permissions, so
# this MUST run after it. Best-effort — a failure here only affects DOCX
# re-translate, not the core deploy.
echo "==> step 5: grant app SP run permission on the translation pipeline job"
OVR="$OVERRIDES" FLAGS="$EXTRA_FLAGS" python3 <<'PYGRANT' || echo "    (grant step failed — DOCX re-translate may need a manual grant)"
import json, os, subprocess, sys
d = json.load(open(os.environ["OVR"]))
flags = os.environ.get("FLAGS", "").split()
app = d.get("app_name", "doc-translation")
raw_dir = (f"/Volumes/{d.get('uc_catalog','')}/{d.get('uc_schema','doc_translation')}"
           f"/{d.get('uc_volume_name','doc-translation')}/raw_documents")

def cli(*args):
    return subprocess.run(["databricks", *args, *flags], capture_output=True, text=True)

r = cli("apps", "get", app, "-o", "json")
sp = (json.loads(r.stdout).get("service_principal_client_id")
      if r.returncode == 0 and r.stdout.strip() else None)
if not sp:
    print("    [warn] could not resolve app SP; skipping"); sys.exit(0)
jobs = json.loads(cli("jobs", "list", "-o", "json").stdout or "[]")
job_id = None
for j in jobs:
    if (j.get("settings") or {}).get("name") != "doc-translation · auto-translate pipeline":
        continue
    full = json.loads(cli("jobs", "get", str(j["job_id"]), "-o", "json").stdout or "{}")
    for t in ((full.get("settings") or {}).get("tasks") or []):
        bp = (t.get("notebook_task") or {}).get("base_parameters") or {}
        if bp.get("raw_dir") == raw_dir:
            job_id = j["job_id"]; break
    if job_id:
        break
if not job_id:
    print("    [warn] pipeline job not found by raw_dir; skipping"); sys.exit(0)
acl = {"access_control_list": [{"service_principal_name": sp, "permission_level": "CAN_MANAGE_RUN"}]}
r = cli("permissions", "update", "jobs", str(job_id), "--json", json.dumps(acl))
print(f"    granted app SP CAN_MANAGE_RUN on pipeline job {job_id}" if r.returncode == 0
      else f"    [warn] grant failed: {r.stderr[:200]}")
PYGRANT

echo "==> done. App URL is in the output above."
