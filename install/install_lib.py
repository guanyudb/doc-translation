"""Install helpers for the in-workspace path: a Git folder plus Genie Code.

Everything here runs as the signed-in user through the Databricks SDK. The one
step that stays in the UI is the bundle Deploy button (Genie Code can run Python,
but bundle deploys run from the workspace's Deployments panel).

Used by the notebook install/Install (run it cell by cell) and by the Genie Code
skill in genie/skills/doc-translation-install/SKILL.md.
"""
from __future__ import annotations

import io
import json
import re
from dataclasses import asdict, dataclass
from datetime import timedelta

from databricks.sdk.service.apps import AppDeployment, AppDeploymentMode, EnvVar
from databricks.sdk.service.workspace import ImportFormat

BUNDLE_NAME = "doc-translation"
SETUP_JOB = "doc-translation · postdeploy setup"
PIPELINE_JOB = "doc-translation · auto-translate pipeline"
SKILL = "doc-translation-install"
RESERVED_TARGETS = {"prod", "pdftry"}   # already defined in databricks.yml


@dataclass
class InstallConfig:
    app_name: str = "doc-translation"
    target: str = ""                      # this install's deployment target; blank = app_name
    uc_catalog: str = ""
    uc_schema: str = "doc_translation"    # a new schema: this version of the app creates it
    uc_volume_name: str = "doc-translation"
    pg_schema: str = "doc_translation"
    lakebase_project: str = ""
    lakebase_branch: str = "production"
    lakebase_database_slug: str = "databricks-postgres"
    warehouse_id: str = ""
    translation_model_endpoint: str = ""  # Unity AI Gateway endpoint: catalog.schema.endpoint
    require_unity_gateway: str = "true"
    translation_target_language: str = "English"
    enable_seed_glossary: str = "true"
    app_admin_emails: str = ""            # blank = you, the deployer

    def target_name(self) -> str:
        return (self.target or self.app_name).strip()


@dataclass
class Check:
    name: str
    status: str   # "ok" | "warn" | "fail"
    detail: str
    fix: str = ""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _me(w) -> str:
    return w.current_user.me().user_name


def _is_gateway_name(name: str) -> bool:
    parts = (name or "").strip().split(".")
    return len(parts) == 3 and all(p.strip() for p in parts)


def _effective(w, securable_type: str, full_name: str, principal: str):
    """Privileges `principal` holds on the object (direct or inherited), or None
    if the object doesn't exist or isn't visible."""
    try:
        d = w.api_client.do(
            "GET", f"/api/2.1/unity-catalog/effective-permissions/{securable_type}/{full_name}",
            query={"principal": principal})
    except Exception:
        return None
    return {p.get("privilege") for a in d.get("privilege_assignments", []) for p in a.get("privileges", [])}


def _exists(w, path: str) -> bool:
    try:
        w.workspace.get_status(path)
        return True
    except Exception:
        return False


def bundle_root(w, target: str) -> str:
    """Where the bundle keeps this deployment's state and files (per deployer)."""
    return f"/Workspace/Users/{_me(w)}/.bundle/{BUNDLE_NAME}/{target}"


def _find_job(w, name: str, match: dict):
    """Job id of the job named `name` whose task parameters include `match`."""
    for j in w.jobs.list(name=name):
        job = w.jobs.get(j.job_id)
        for t in (job.settings.tasks or []):
            params = (t.notebook_task.base_parameters or {}) if t.notebook_task else {}
            if all(params.get(k) == v for k, v in match.items()):
                return job.job_id
    return None


def show(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


# ---------------------------------------------------------------------------
# steps
# ---------------------------------------------------------------------------

def install_skill(w, repo_root: str) -> str:
    """Copy the Genie Code skill into your skills folder, so Genie Code can follow it."""
    src = f"{repo_root}/genie/skills/{SKILL}/SKILL.md"
    dst_dir = f"/Users/{_me(w)}/.assistant/skills/{SKILL}"
    with w.workspace.download(src) as fh:
        data = fh.read()
    w.workspace.mkdirs(dst_dir)
    w.workspace.upload(f"{dst_dir}/SKILL.md", io.BytesIO(data), format=ImportFormat.AUTO, overwrite=True)
    return f"{dst_dir}/SKILL.md"


def discover(w) -> dict:
    """What you can pick from: catalogs, SQL warehouses, Lakebase projects."""
    out: dict = {"you": _me(w)}
    out["catalogs"] = sorted(c.name for c in w.catalogs.list() if c.name and not c.name.startswith("__"))
    out["warehouses"] = [
        {"id": x.id, "name": x.name, "serverless": bool(x.enable_serverless_compute),
         "type": x.warehouse_type.value if x.warehouse_type else None,
         "state": x.state.value if x.state else None}
        for x in w.warehouses.list()]
    try:
        projects = w.api_client.do("GET", "/api/2.0/postgres/projects").get("projects", [])
        out["lakebase_projects"] = [p.get("name", "").split("/")[-1] for p in projects]
    except Exception as e:
        out["lakebase_projects"] = f"could not list: {e}"
    return out


def preflight(w, cfg: InstallConfig) -> list[Check]:
    """Read-only checks of everything the deploy needs. Changes nothing."""
    checks: list[Check] = []
    add = lambda *a: checks.append(Check(*a))
    me = _me(w)
    target = cfg.target_name()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", target) or target in RESERVED_TARGETS:
        add("Target", "fail", f"target name {target!r} isn't usable",
            "Use lowercase letters, digits, - or _, and not 'prod' or 'pdftry'.")
    deployed = _exists(w, bundle_root(w, target))
    add("Deployment", "ok", f"{'upgrade of your existing' if deployed else 'new'} deployment '{target}'")

    # Catalog and schema
    cat = _effective(w, "catalog", cfg.uc_catalog, me)
    if cat is None:
        add("Catalog", "fail", f"catalog {cfg.uc_catalog!r} not found or not visible to you",
            "Pick a catalog you can use (see Discover).")
    elif not ({"USE_CATALOG", "ALL_PRIVILEGES"} & cat):
        add("Catalog", "fail", f"you don't have USE CATALOG on {cfg.uc_catalog}",
            "Ask the catalog's owner for USE CATALOG.")
    else:
        add("Catalog", "ok", f"you can use {cfg.uc_catalog}")
    fqn = f"{cfg.uc_catalog}.{cfg.uc_schema}"
    schema_exists = _effective(w, "schema", fqn, me) is not None
    if schema_exists and not deployed:
        add("Schema", "fail", f"{fqn} already exists; this version of the app creates its own schema",
            "Choose a new schema name.")
    elif schema_exists:
        add("Schema", "ok", f"{fqn} belongs to your deployment")
    elif cat and ({"CREATE_SCHEMA", "ALL_PRIVILEGES"} & cat):
        add("Schema", "ok", f"{fqn} will be created")
    else:
        add("Schema", "fail", f"you can't create schemas in {cfg.uc_catalog}",
            "Ask the catalog's owner for CREATE SCHEMA, or pick another catalog.")

    # SQL warehouse
    try:
        wh = w.warehouses.get(cfg.warehouse_id)
        kind = "serverless" if wh.enable_serverless_compute else (wh.warehouse_type.value if wh.warehouse_type else "?")
        good = bool(wh.enable_serverless_compute) or kind == "PRO"
        add("SQL warehouse", "ok" if good else "warn", f"{wh.name} ({kind})",
            "" if good else "PDF translation needs a serverless or Pro warehouse.")
    except Exception as e:
        add("SQL warehouse", "fail", f"warehouse {cfg.warehouse_id!r} not found: {str(e)[:120]}",
            "Pick a warehouse you can use (see Discover).")

    # Lakebase
    base = f"/api/2.0/postgres/projects/{cfg.lakebase_project}"
    try:
        proj = w.api_client.do("GET", base)
        eps = w.api_client.do("GET", f"{base}/branches/{cfg.lakebase_branch}/endpoints").get("endpoints", [])
        states = [((e.get("status") or {}).get("current_state") or "?") for e in eps]
        add("Lakebase", "ok" if eps else "fail",
            f"project {cfg.lakebase_project}, branch {cfg.lakebase_branch}, endpoints {states}",
            "" if eps else "Check the branch name (new projects use 'production').")
        owner = (proj.get("status") or {}).get("owner") or proj.get("creator")
        if owner and owner != me:
            add("Lakebase access", "warn", f"the project belongs to {owner}",
                "The app's database binding needs CAN MANAGE on the project; ask its owner, or create your own project.")
    except Exception as e:
        add("Lakebase", "fail", f"project {cfg.lakebase_project!r} / branch {cfg.lakebase_branch!r} not found: {str(e)[:120]}",
            "Create a Lakebase project (you'll own it) or fix the name.")

    # Model endpoint
    ep = cfg.translation_model_endpoint.strip()
    gateway_only = cfg.require_unity_gateway.strip().lower() not in ("false", "0", "no", "off")
    if not ep:
        add("Model", "fail", "no model endpoint set", "Set a Unity AI Gateway endpoint: catalog.schema.endpoint.")
    elif gateway_only and not _is_gateway_name(ep):
        add("Model", "fail", f"{ep!r} is not a Unity AI Gateway endpoint",
            "Use catalog.schema.endpoint, or set require_unity_gateway to 'false'.")
    else:
        try:
            if _is_gateway_name(ep):
                w.api_client.do("POST", "/ai-gateway/mlflow/v1/responses",
                                body={"model": ep, "input": "Reply OK.", "max_output_tokens": 16})
            else:
                w.api_client.do("POST", f"/serving-endpoints/{ep}/invocations",
                                body={"messages": [{"role": "user", "content": "Reply OK."}], "max_tokens": 16})
            add("Model", "ok", f"{ep} answered a test call")
        except Exception as e:
            add("Model", "fail", f"{ep} test call failed: {str(e)[:150]}",
                "Check the name, and that you can query it (EXECUTE on a Gateway endpoint).")

    # App
    try:
        app = w.apps.get(cfg.app_name)
        creator = app.creator or "?"
        if deployed or creator == me:
            add("App", "ok", f"app {cfg.app_name} exists ({'yours' if creator == me else creator}); it will be updated")
        else:
            add("App", "fail", f"app {cfg.app_name} already exists, created by {creator}",
                "Choose another app name, or ask its owner to upgrade it.")
    except Exception:
        add("App", "ok", f"app {cfg.app_name} will be created")
    return checks


def show_checks(checks: list[Check]) -> bool:
    mark = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    for c in checks:
        print(f"{mark.get(c.status, '?')} {c.name}: {c.detail}" + (f"\n     → {c.fix}" if c.fix else ""))
    failed = [c for c in checks if c.status == "fail"]
    print("\nReady to deploy." if not failed else f"\n{len(failed)} check(s) to fix before deploying.")
    return not failed


def write_target(w, repo_root: str, cfg: InstallConfig) -> str:
    """Write deploy/targets/<target>.yml in this Git folder. The bundle Deploy
    button can only pick a target, so this install's settings live in one."""
    target = cfg.target_name()
    values = {k: v for k, v in asdict(cfg).items() if k != "target"}
    lines = [
        "# Written by install/Install: this install's settings, used by the bundle Deploy button.",
        "# Not committed (see .gitignore). Re-run the notebook to change it.",
        "targets:",
        f"  {target}:",
        "    presets:",
        '      name_prefix: ""',
        "    variables:",
    ] + [f"      {k}: {json.dumps(str(v))}" for k, v in values.items()]
    path = f"{repo_root}/deploy/targets/{target}.yml"
    w.workspace.mkdirs(f"{repo_root}/deploy/targets")
    w.workspace.upload(path, io.BytesIO(("\n".join(lines) + "\n").encode("utf-8")),
                       format=ImportFormat.AUTO, overwrite=True)
    return path


def _app_from_state(w, target: str):
    """The app as the bundle deployed it: (source_code_path, command, env vars), read
    from the deployment's state. A plain code-path deploy would start the app without
    its settings; this sends them the way `databricks bundle run` does."""
    path = f"{bundle_root(w, target)}/state/resources.json"
    try:
        with w.workspace.download(path) as fh:
            state = json.load(fh)
        app = state["state"]["resources.apps.doc_translation_app"]["state"]
    except Exception as e:
        raise RuntimeError(f"Couldn't read the deployment state at {path}. Did Deploy finish "
                           f"for target {target!r}? ({e})")
    cfg = app.get("config") or {}
    env = [EnvVar(name=e["name"], value=e.get("value"), value_from=e.get("value_from"))
           for e in cfg.get("env") or []]
    return app["source_code_path"], cfg.get("command"), env


def finish(w, cfg: InstallConfig) -> dict:
    """After the Deploy button: run the setup job, then deploy and start the app."""
    target = cfg.target_name()
    w.apps.get(cfg.app_name)  # raises if the bundle hasn't been deployed
    src, command, env = _app_from_state(w, target)
    setup_id = _find_job(w, SETUP_JOB, {"app_name": cfg.app_name, "uc_schema": cfg.uc_schema})
    if not setup_id:
        raise RuntimeError("Setup job not found. Did the Deploy finish for this target?")
    print("Running setup (a few minutes)…")
    run = w.jobs.run_now(job_id=setup_id).result(timeout=timedelta(minutes=30))
    out = w.jobs.get_run_output(run_id=run.tasks[0].run_id)
    if not (run.state and run.state.result_state and run.state.result_state.value == "SUCCESS"):
        raise RuntimeError(f"Setup failed: {(out.error or '')[:500]}\nRun: {run.run_page_url}")
    result = json.loads(out.notebook_output.result) if (out.notebook_output and out.notebook_output.result) else {}
    compute = w.apps.get(cfg.app_name).compute_status
    state = compute.state.value if compute and compute.state else "STOPPED"
    if state in ("STOPPED", "ERROR"):
        print("Starting the app's compute (a few minutes)…")
        w.apps.start(cfg.app_name).result(timeout=timedelta(minutes=20))
    elif state != "ACTIVE":
        print(f"Waiting for the app's compute ({state.lower()})…")
        w.apps.wait_get_app_active(name=cfg.app_name, timeout=timedelta(minutes=20))
    print("Deploying the app's code…")
    w.apps.deploy(app_name=cfg.app_name, app_deployment=AppDeployment(
        source_code_path=src, mode=AppDeploymentMode.SNAPSHOT, command=command, env_vars=env,
    )).result(timeout=timedelta(minutes=20))
    app = w.apps.get(cfg.app_name)
    return {"app_url": app.url, "setup_run": run.run_page_url,
            "admin_requests": result.get("admin_requests", [])}


def diagnose(w, cfg: InstallConfig) -> dict:
    """App state, last deployments, recent setup and pipeline runs, and the model policy."""
    info: dict = {}
    try:
        app = w.apps.get(cfg.app_name)
        deps = list(w.apps.list_deployments(cfg.app_name))[:2]
        info["app"] = {
            "url": app.url,
            "compute": app.compute_status.state.value if app.compute_status and app.compute_status.state else None,
            "status": app.app_status.state.value if app.app_status and app.app_status.state else None,
            "message": app.app_status.message if app.app_status else None,
            "last_deployments": [{"id": d.deployment_id, "state": d.status.state.value if d.status and d.status.state else None,
                                  "message": d.status.message if d.status else None} for d in deps]}
    except Exception as e:
        info["app"] = f"not found: {e}"
    raw_dir = f"/Volumes/{cfg.uc_catalog}/{cfg.uc_schema}/{cfg.uc_volume_name}/raw_documents"
    for label, name, match in (("setup_runs", SETUP_JOB, {"app_name": cfg.app_name}),
                               ("pipeline_runs", PIPELINE_JOB, {"raw_dir": raw_dir})):
        jid = _find_job(w, name, match)
        runs = list(w.jobs.list_runs(job_id=jid, limit=3)) if jid else []
        info[label] = [{"state": r.state.life_cycle_state.value if r.state and r.state.life_cycle_state else None,
                        "result": r.state.result_state.value if r.state and r.state.result_state else None,
                        "message": r.state.state_message if r.state else None, "url": r.run_page_url} for r in runs]
    try:
        resp = w.files.download(f"/Volumes/{cfg.uc_catalog}/{cfg.uc_schema}/{cfg.uc_volume_name}/config/deployment.json")
        info["deployment.json"] = json.loads(resp.contents.read())
    except Exception:
        info["deployment.json"] = None
    return info
