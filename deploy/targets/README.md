# Per-install deployment targets

Each `<target>.yml` here defines one install's deployment target and its settings
(catalog, schema, Lakebase project, warehouse, model endpoint, ...). The bundle includes
every `.yml` file in this folder, so the target shows up in `databricks bundle` commands
and in the workspace's Deployments panel.

- **In the workspace:** `install/Install` writes the file for you (step 4).
- **From a terminal:** write it by hand, or keep using
  `.databricks/bundle/<target>/variable-overrides.json` with `./deploy.sh <target>`.

These files hold workspace-specific values, so they're gitignored. If you keep your own
fork of this repo, you can commit them.

Example (`deploy/targets/my-install.yml`):

```yaml
targets:
  my-install:
    presets:
      name_prefix: ""
    variables:
      app_name: "doc-translation"
      uc_catalog: "main"
      uc_schema: "doc_translation"
      lakebase_project: "doc-translation"
      warehouse_id: "0123456789abcdef"
      translation_model_endpoint: "main.ai_gateway.claude-sonnet"
```
