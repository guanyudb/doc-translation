"""Doc Translation Review — FastAPI backend serving the React SPA in static/.

The review workflow + persistence live in server/ (Lakebase Postgres store,
UC Volume IO, DOCX→HTML render, heuristic confidence, glossary mining +
injection, Delta mirror). This layer exposes them as a JSON API and serves the
built React frontend.

    /api/config                                app-level info (reviewer, target lang)
    /api/pairs                                 list reviewable document pairs
    /api/pairs/{id}                            paragraph-level review detail
    /api/pairs/{id}/preview/{side}             DOCX rendered to HTML (with edits)
    /api/pairs/{id}/paragraphs/{i}/status      certify / flag / pending
    /api/pairs/{id}/paragraphs/{i}/comment     reviewer comment
    /api/pairs/{id}/paragraphs/{i}/edit        edit / revert translated text
    /api/pairs/{id}/certify-all                bulk-certify
    /api/pairs/{id}/publish                    bake edits → versioned reviewed DOCX
    /api/pairs/{id}/promote                    freeze + copy to golden zone + Delta
    /api/pairs/{id}/audit                      append-only event log
    /api/glossary  (+ /import /mine /sync-delta /{id}/approve)   glossary admin

The Streamlit app this replaces is preserved at legacy/streamlit_app.py.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import time
from collections import OrderedDict

from fastapi import FastAPI, HTTPException, UploadFile, File, Body, Path, Request, Form
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from server import config, volume, store, docx_render, auth, delta_sync
from server import confidence as conf_mod
from server import glossary as glossary_mod
from server import prompts as prompts_mod
from server import settings as settings_mod
from server import model_policy
from server import playground as playground_mod
from server import pdf_render, pdf_layout
from server.db import pool

log = logging.getLogger("doc_translation")

app = FastAPI(title="Doc Translation Review")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

# Set by _startup() if the pool can't be opened at boot — surfaced by
# /api/health so operators can tell a broken app from a healthy one (Databricks
# Apps report RUNNING even when the backend can't reach its data layer).
_startup_error: str | None = None


@app.middleware("http")
async def _capture_identity(request: Request, call_next):
    # Databricks Apps forwards the signed-in user as X-Forwarded-Email. Stash
    # the request headers so auth.reviewer() can read them (contextvar-based,
    # so it's correct even under concurrency).
    auth.set_request_headers(dict(request.headers))
    return await call_next(request)


@app.on_event("startup")
def _startup() -> None:
    global _startup_error
    # Open the psycopg pool once. Safe if already open (idempotent proxy).
    # Never block boot on it — but DO record the failure so /api/health can
    # report it (Databricks Apps show RUNNING even when the DB is unreachable).
    try:
        pool.open(wait=True, timeout=30.0)
    except Exception as e:
        _startup_error = f"pool.open failed: {e}"
        log.exception("startup: could not open Lakebase pool")
    # Seed the built-in default prompt if the library is empty. Idempotent; the
    # app SP has INSERT so it can self-seed once the table exists. Best-effort.
    try:
        prompts_mod.seed_default_prompt()
    except Exception:
        log.exception("startup: default prompt seed failed")


@app.get("/api/health")
def health():
    """Readiness probe. Databricks Apps report RUNNING even when the backend
    can't reach Lakebase — this tells them apart. 503 when the pool never
    opened or a probe query fails."""
    detail: dict = {"startup_error": _startup_error}
    try:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        detail["lakebase"] = "ok"
    except Exception as e:
        detail["lakebase"] = f"error: {e}"
        return JSONResponse(status_code=503, content={"status": "unhealthy", **detail})
    if _startup_error:
        return JSONResponse(status_code=503, content={"status": "degraded", **detail})
    return {"status": "ok", **detail}


# ---------------------------------------------------------------------------
# Pair resolution + rendering (cached-ish helpers)
# ---------------------------------------------------------------------------

# Render is relatively expensive (mammoth conversion); cache per (path, size).
# Bounded LRU so a long-running instance reviewing many documents doesn't grow
# memory without limit (each entry is a full rendered doc + paragraph list).
_RENDER_CACHE_MAX = 64
_render_cache: "OrderedDict[str, tuple[str, list[dict]]]" = OrderedDict()
_artifact_cache: "OrderedDict[str, dict]" = OrderedDict()
# stem -> artifact path, so a PDF source-side render doesn't re-list the Volume
# on every edit. Artifacts don't move once written, so this is safe to memoize.
_pdf_artifact_path: dict[str, str] = {}


def _load_artifact(artifact_path: str) -> dict:
    """Download + parse a PDF translation artifact JSON (bounded LRU cache)."""
    raw = volume.read_docx(artifact_path)  # generic download; any path works
    key = f"{artifact_path}:{len(raw)}"
    hit = _artifact_cache.get(key)
    if hit is not None:
        _artifact_cache.move_to_end(key)
        return hit
    art = json.loads(raw.decode("utf-8"))
    _artifact_cache[key] = art
    if len(_artifact_cache) > _RENDER_CACHE_MAX:
        _artifact_cache.popitem(last=False)
    return art


def _render(path: str) -> tuple[str, list[dict]]:
    """Render a document path to (html, paragraphs[]). Format-aware, but the
    `data-pidx`/`data-page` contract is identical for both, so every downstream
    review path (detail, preview, edits, certify) is format-agnostic:

      * ``….pdf.json`` → PDF artifact, TARGET side (translated pane)
      * ``….pdf``      → PDF artifact for that stem, SOURCE side (original pane)
      * ``….docx``     → DOCX via mammoth (docx_render), cached (conversion is
                         expensive; PDF render is cheap string-building)
    """
    low = path.lower()
    if low.endswith(".pdf.json"):
        return pdf_render.render(_load_artifact(path), "target")
    if low.endswith(".pdf"):
        stem = path.rsplit("/", 1)[-1][: -len(".pdf")]
        art_path = _pdf_artifact_path.get(stem) or volume.find_pdf_artifact(stem)
        if not art_path:
            raise HTTPException(404, f"no translation artifact yet for {stem}")
        _pdf_artifact_path[stem] = art_path
        return pdf_render.render(_load_artifact(art_path), "source")
    b = volume.read_docx(path)
    key = f"{path}:{len(b)}"
    hit = _render_cache.get(key)
    if hit is not None:
        _render_cache.move_to_end(key)  # mark most-recently-used
        return hit
    out = docx_render.render(b)
    _render_cache[key] = out
    if len(_render_cache) > _RENDER_CACHE_MAX:
        _render_cache.popitem(last=False)  # evict least-recently-used
    return out


def _word_count(paras: list[dict]) -> int:
    """Approximate word count across paragraph texts — whitespace-delimited
    tokens summed over paragraphs. A document-size indicator for the review
    header and Documents tab, not an exact linguistic metric (whitespace
    tokenization undercounts CJK scripts, which is why we count the TARGET side,
    typically a space-delimited language, at the call site)."""
    return sum(len((p.get("text") or "").split()) for p in paras)


def _list_pairs() -> list[dict]:
    # The Files API can blip; a transient listing failure shouldn't 500 the
    # whole pairs endpoint — degrade to whatever we can list.
    try:
        originals = volume.list_docx(config.RAW_DIR)
    except Exception:
        log.exception("_list_pairs: could not list raw_documents")
        originals = []
    try:
        translated = volume.list_docx(config.TRANSLATED_DIR)
    except Exception:
        log.exception("_list_pairs: could not list translated_inplace")
        translated = []
    pairs = volume.auto_pair(originals, translated)
    # PDF pairs (raw .pdf ↔ .pdf.json artifact) — a parallel workflow that shares
    # the same review model, so they merge into one list the UI renders uniformly.
    try:
        raw_pdfs = volume.list_pdf(config.RAW_DIR)
        artifacts = volume.list_pdf_artifacts(config.TRANSLATED_DIR)
        pairs += volume.auto_pair_pdf(raw_pdfs, artifacts)
    except Exception:
        log.exception("_list_pairs: could not list PDF pairs")
    return pairs


_tb_cache: tuple[float, set[str]] | None = None  # (fetched_at, basenames)
_TB_TTL = 5.0


def _translated_basenames() -> set[str]:
    """Basenames of raw files that already have a translated output (a pair
    exists). Such docs are DONE — the `raw file not in bronze → QUEUED` fallback
    below must not relabel them 'Queued'. Reads the Volume via _list_pairs(), so
    it stays correct even when the SQL warehouse (which backs the bronze status
    read) is unavailable — e.g. reaped — or when a doc was translated >24h ago
    and so falls outside the bronze status query's recency window.

    Cached for a few seconds: this runs on every processing-status poll and the
    pair set changes slowly, so the cache spares repeated Volume listings (a big
    part of the poll's cost) without meaningfully delaying a 'done' transition."""
    global _tb_cache
    now = time.time()
    if _tb_cache is not None and now - _tb_cache[0] < _TB_TTL:
        return _tb_cache[1]
    names: set[str] = set()
    try:
        for p in _list_pairs():
            op = p.get("original_path") or ""
            if op:
                names.add(op.rsplit("/", 1)[-1])
    except Exception:
        log.exception("_translated_basenames: could not list pairs")
    _tb_cache = (now, names)
    return names


def _resolve(pair_id: str) -> dict:
    """Return {pair_id, original_path, translated_path, target_lang}. Prefer the
    Lakebase row (canonical); fall back to a Volume scan + self-healing upsert."""
    db = None
    try:
        db = store.get_pair(pair_id)
    except Exception:
        log.warning("_resolve: Lakebase get_pair(%s) failed; falling back to Volume scan", pair_id, exc_info=True)
        db = None
    if db and db.get("original_path") and db.get("translated_path"):
        return {
            "pair_id": pair_id,
            "original_path": db["original_path"],
            "translated_path": db["translated_path"],
            "target_lang": db.get("target_lang"),
        }
    vol = next((x for x in _list_pairs() if x["pair_id"] == pair_id), None)
    if vol is None:
        raise HTTPException(404, f"pair not found: {pair_id}")
    store.upsert_pair({
        "pair_id": vol["pair_id"],
        "original_path": vol["original_path"],
        "translated_path": vol["translated_path"],
        "target_lang": vol.get("target_lang"),
        "total_paragraphs": None,
    })
    return {
        "pair_id": pair_id,
        "original_path": vol["original_path"],
        "translated_path": vol["translated_path"],
        "target_lang": vol.get("target_lang"),
    }


def _ensure_confidence(pair_id: str, orig_paras, tran_paras, source_lang, target_lang) -> dict[int, dict]:
    stored = store.get_confidence(pair_id)
    missing = []
    n = min(len(orig_paras), len(tran_paras))
    src = (source_lang or "en").lower()
    tgt = (target_lang or "tr").lower()
    for i in range(n):
        if i in stored:
            continue
        b = conf_mod.compute(
            orig_paras[i].get("text") or "",
            tran_paras[i].get("text") or "",
            source_lang=src, target_lang=tgt,
        )
        row = b.to_dict()
        row.update({"paragraph_idx": i, "source_lang": src, "target_lang": tgt})
        missing.append(row)
        stored[i] = row
    if missing:
        try:
            store.bulk_upsert_confidence(pair_id, missing)
        except Exception:
            pass
    return stored


def _confidence_flags(c: dict) -> list[str]:
    flags = []
    if c.get("untranslated_pct", 0) and c["untranslated_pct"] > 0.15:
        flags.append("untranslated-residue")
    lr = c.get("length_ratio")
    if lr is not None and (lr < 0.4 or lr > 3.0):
        flags.append("length-anomaly")
    if c.get("repeated_ngrams", 0) and c["repeated_ngrams"] >= 3:
        flags.append("repetition-loop")
    return flags


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _is_volume_path(s: str | None) -> bool:
    """A UC Volume filesystem path — not something a browser can fetch."""
    return bool(s) and s.startswith("/Volumes/")


def _guess_image_type(path: str) -> str:
    ct, _ = mimetypes.guess_type(path)
    if ct and ct.startswith("image/"):
        return ct
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "gif": "image/gif", "svg": "image/svg+xml", "webp": "image/webp",
        "ico": "image/x-icon", "bmp": "image/bmp",
    }.get(ext, "application/octet-stream")


# path -> (fetched_at, bytes, content_type). The logo loads once per page load,
# not per poll, but a small TTL cache keeps it off the Files API across viewers.
_logo_cache: dict[str, tuple[float, bytes, str]] = {}
_LOGO_TTL = 600.0


@app.get("/api/branding/logo")
def branding_logo():
    """Serve a logo stored in a UC Volume. A Volume path (`/Volumes/...`) can't
    be loaded by an <img> in the browser, so when `logo_url` is one, /api/config
    rewrites it to this route and the app streams the bytes here (read via the
    app SP's Volume access). http(s):// and data: logos pass through /api/config
    unchanged and never reach this route."""
    path = settings_mod.load().get("logo_url")
    if not _is_volume_path(path):
        raise HTTPException(404, "no Volume-backed logo configured")
    now = time.time()
    hit = _logo_cache.get(path)
    if hit and now - hit[0] < _LOGO_TTL:
        _, data, ct = hit
    else:
        try:
            data = volume.read_docx(path)  # generic byte download; any path
        except Exception:
            raise HTTPException(404, f"logo not found in Volume: {path}")
        ct = _guess_image_type(path)
        _logo_cache[path] = (now, data, ct)
    return Response(content=data, media_type=ct,
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/config")
def get_config():
    # Runtime settings (Volume-backed) override the deploy-time env defaults for
    # branding / target language / model, and carry the first-run gate flag.
    s = settings_mod.load()
    # A Volume-path logo can't be fetched by the browser directly — point the
    # navbar <img> at the streaming route instead. http(s)/data URLs pass through.
    logo_url = s["logo_url"]
    if _is_volume_path(logo_url):
        logo_url = "/api/branding/logo"
    return {
        "reviewer": auth.reviewer(),
        "is_admin": auth.is_admin(),
        "target_language": s["target_language"],
        "model_endpoint": s["model_endpoint"],
        "require_unity_gateway": model_policy.gateway_required(),
        "is_configured": s["is_configured"],
        "delta_sync_enabled": delta_sync.enabled(),
        "title": s["app_title"],
        "logo_url": logo_url,
        "logo_alt": s["logo_alt"],
        "logo_width": config.APP_LOGO_WIDTH,
        "logo_height": config.APP_LOGO_HEIGHT,
    }


# ---------------------------------------------------------------------------
# Settings (first-run setup + admin) — Volume-backed, read by the pipeline too
# ---------------------------------------------------------------------------

@app.get("/api/settings")
def get_settings():
    """Full settings document for the Settings page (force-reads the Volume so
    an admin sees the persisted truth, not a possibly-stale cache)."""
    return {**settings_mod.load(force=True),
            "require_unity_gateway": model_policy.gateway_required(force=True)}


def _require_admin() -> None:
    """403 unless the signed-in user is an app admin (deployer). Used to gate
    app-configuration endpoints; the translation/review workflow stays open to
    all reviewers."""
    if not auth.is_admin():
        raise HTTPException(403, "Only the app's admin (the deploying user) can change Settings.")


@app.put("/api/settings")
def put_settings(patch: dict = Body(...)):
    """Persist a partial settings update and mark the app configured. Accepts
    any of: model_endpoint, target_language, app_title, logo_url, logo_alt.
    Admin-only (deployer) — app configuration, not part of the review workflow."""
    _require_admin()
    if not isinstance(patch, dict):
        raise HTTPException(400, "body must be a JSON object")
    try:
        saved = settings_mod.save(patch, actor=auth.reviewer())
    except model_policy.ModelPolicyError as e:
        raise HTTPException(400, str(e))
    _logo_cache.clear()  # a changed logo path/file should take effect at once
    return saved


# ---------------------------------------------------------------------------
# Pairs
# ---------------------------------------------------------------------------

def _bronze_source_langs() -> dict[str, str]:
    """{file_name: source_language} from bronze_documents — the source language the
    pipeline auto-detected per document (both DOCX and PDF). Best-effort + fail-fast
    so a cold/absent warehouse can't slow the pairs list; used only to backfill a
    missing review_pairs.source_lang so the Documents tab shows 'ja → english'
    instead of '? → english'."""
    if not delta_sync.enabled():
        return {}
    try:
        fqn = f"{delta_sync.DELTA_CATALOG}.{delta_sync.DELTA_SCHEMA}.bronze_documents"
        out = delta_sync._execute(
            f"SELECT file_name, source_language FROM {fqn} WHERE source_language IS NOT NULL",
            timeout_s=8.0, wait_timeout="5s")
        data = (out.get("result") or {}).get("data_array") or []
        return {r[0]: r[1] for r in data if r[0] and r[1]}
    except Exception:
        log.warning("list_pairs: bronze source-language backfill skipped", exc_info=True)
        return {}


@app.get("/api/pairs")
def list_pairs():
    pairs = _list_pairs()
    prog = {p["pair_id"]: p for p in store.list_pairs_with_progress()}
    # Backfill source language for pairs whose review_pairs row hasn't recorded one
    # yet (e.g. never opened). The pipeline detected it into bronze_documents; fill
    # it in the response AND persist it, so the Documents tab shows it and we don't
    # re-query bronze once every pair is filled. Only touches bronze when needed.
    bronze_src = _bronze_source_langs() if any(
        not prog.get(p["pair_id"], {}).get("source_lang") for p in pairs) else {}
    out = []
    for p in pairs:
        d = prog.get(p["pair_id"], {})
        src = d.get("source_lang")
        if not src and bronze_src:
            src = bronze_src.get(p["original_path"].rsplit("/", 1)[-1])
            if src:
                try:
                    store.upsert_pair({
                        "pair_id": p["pair_id"],
                        "original_path": p["original_path"],
                        "translated_path": p["translated_path"],
                        "target_lang": p.get("target_lang") or d.get("target_lang"),
                        "source_lang": src,
                        "total_paragraphs": None,
                    })
                except Exception:
                    log.warning("list_pairs: could not persist source_lang for %s", p["pair_id"], exc_info=True)
        total = int(d.get("total_paragraphs") or 0)
        cert = int(d.get("certified") or 0)
        flg = int(d.get("flagged") or 0)
        out.append({
            "pair_id": p["pair_id"],
            "original_path": p["original_path"],
            "translated_path": p["translated_path"],
            "source_lang": src,
            "target_lang": p.get("target_lang") or d.get("target_lang"),
            "total_paragraphs": total,
            "total_words": (int(d["total_words"]) if d.get("total_words") is not None else None),
            "lifecycle_state": d.get("lifecycle_state") or "UNDER_REVIEW",
            "locked": (d.get("lifecycle_state") in ("PUBLISHED", "PROMOTING", "ARCHIVED")),
            "certified": cert,
            "flagged": flg,
            "pending": max(0, total - cert - flg),
        })
    return out


@app.get("/api/pairs/{pair_id}")
def get_pair_detail(pair_id: str):
    match = _resolve(pair_id)
    orig_html, orig_paras = _render(match["original_path"])
    tran_html, tran_paras = _render(match["translated_path"])
    source_lang = docx_render.detect_lang(orig_paras)
    total = max(len(orig_paras), len(tran_paras))
    # Count the TARGET side (the reviewed artifact, usually a space-delimited
    # language); fall back to the source if the translation is somehow empty.
    total_words = _word_count(tran_paras) or _word_count(orig_paras)

    store.upsert_pair({
        "pair_id": pair_id,
        "original_path": match["original_path"],
        "translated_path": match["translated_path"],
        "target_lang": match["target_lang"],
        "source_lang": source_lang,  # persist the detected source so /api/pairs (Documents tab) shows it, not "?"
        "total_paragraphs": total,
        "total_words": total_words,  # persist so /api/pairs (Documents tab) can show it without re-rendering
    })

    fb = {r["paragraph_idx"]: r for r in store.get_feedback(pair_id)}
    edits = store.get_edits(pair_id)
    conf = _ensure_confidence(pair_id, orig_paras, tran_paras, source_lang, match["target_lang"])
    locked = store.is_locked(pair_id)

    paragraphs = []
    for i in range(total):
        row = fb.get(i, {})
        c = conf.get(i, {})
        paragraphs.append({
            "idx": i,
            "page": (orig_paras[i]["page"] if i < len(orig_paras) else
                     (tran_paras[i]["page"] if i < len(tran_paras) else 1)),
            "source": orig_paras[i]["text"] if i < len(orig_paras) else "",
            "translated": tran_paras[i]["text"] if i < len(tran_paras) else "",
            "status": row.get("status") or "pending",
            "comment": row.get("comment"),
            "edited_text": edits.get(i),
            "reviewer": row.get("reviewer"),
            "confidence": c.get("confidence"),
            "confidence_flags": _confidence_flags(c),
        })

    return {
        "pair_id": pair_id,
        "original_path": match["original_path"],
        "translated_path": match["translated_path"],
        "source_lang": source_lang,
        "target_lang": match["target_lang"],
        "total_paragraphs": total,
        "total_words": total_words,
        "lifecycle_state": (store.get_pair(pair_id) or {}).get("lifecycle_state", "UNDER_REVIEW"),
        "locked": locked,
        "paragraphs": paragraphs,
    }


@app.get("/api/pairs/{pair_id}/preview/{side}", response_class=HTMLResponse)
def preview(pair_id: str, side: str):
    if side not in ("original", "translated"):
        raise HTTPException(400, "side must be 'original' or 'translated'")
    match = _resolve(pair_id)
    path = match["original_path"] if side == "original" else match["translated_path"]
    html, _ = _render(path)
    if side == "translated":
        edits = store.get_edits(pair_id)
        if edits:
            html = docx_render.apply_edits_overlay(html, edits)
    return HTMLResponse(html)


@app.get("/api/pairs/{pair_id}/download/translated")
def download_translated(pair_id: str):
    """Download the translated document with the current reviewer edits applied,
    generated on demand (no need to publish first). PDF pairs → a layout-
    preserving translated PDF; DOCX pairs → the translated .docx."""
    match = _resolve(pair_id)
    edits = store.get_edits(pair_id)
    lang = (match.get("target_lang") or "tr").lower()
    if _is_pdf_pair(match):
        raw_pdf = volume.read_docx(f"{config.RAW_DIR}/{pair_id}.pdf")
        artifact = _load_artifact(match["translated_path"])
        data = pdf_layout.apply_edits_to_pdf(raw_pdf, artifact, edits)
        media = "application/pdf"
        fname = f"{pair_id}_translated_{lang}.pdf"
    else:
        tran_bytes = volume.read_docx(match["translated_path"])
        data, _ = docx_render.apply_edits_to_docx(tran_bytes, edits)
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        fname = f"{pair_id}_translated_{lang}.docx"
    return Response(
        content=data, media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.delete("/api/pairs/{pair_id}")
def delete_pair(pair_id: str):
    """Admin-only: permanently remove a document — its raw source, translated
    output, per-file sidecars, and Lakebase review state — so it drops off the
    review list. Promoted/published (locked) reviews are refused to protect the
    signed-off record. The Delta mirror (audit_events / golden_publications) is
    an append-only compliance archive and is deliberately NOT touched; the
    deletion itself is recorded as a DOCUMENT_DELETED audit event."""
    _require_admin()
    match = _resolve(pair_id)  # 404 if unknown

    state = (store.get_pair(pair_id) or {}).get("lifecycle_state") or "UNDER_REVIEW"
    if state in ("PUBLISHED", "PROMOTING"):
        raise HTTPException(
            409, f"'{pair_id}' is {state} (signed off) and cannot be deleted. "
                 "Promoted/published documents are protected.")

    actor = auth.reviewer()
    # Build the full set of files belonging to this document. Start from the
    # resolved paths, but ALSO sweep the directories by pair_id — the resolved
    # original_path can be stale/mismatched, and relying on it alone has left the
    # real raw file behind (files.delete then 404s on the wrong path, silently).
    orig = match.get("original_path")
    tran = match.get("translated_path")
    targets: set[str] = set()
    if orig:
        targets.update([orig, f"{orig}.user", f"{orig}.lang", f"{orig}.prompt", f"{orig}.error"])
    if tran:
        targets.add(tran)
    # Authoritative sweep: the raw file + sidecars actually named after this pair.
    try:
        for f in volume.list_ext(config.RAW_DIR,
                                 (".docx", ".pdf", ".user", ".lang", ".prompt", ".error")):
            n = f["name"]
            if n in (f"{pair_id}.docx", f"{pair_id}.pdf") \
               or n.startswith(f"{pair_id}.docx.") or n.startswith(f"{pair_id}.pdf."):
                targets.add(f"{config.RAW_DIR}/{n}")
    except Exception:
        log.warning("delete_pair: could not sweep raw dir for %s", pair_id, exc_info=True)
    # Translated outputs for this stem (docx: <stem>_translated_<lang>.docx; pdf: <stem>.pdf.json).
    try:
        for f in volume.list_ext(config.TRANSLATED_DIR, (".docx", ".json")):
            n = f["name"]
            if n.startswith(f"{pair_id}_translated_") or n == f"{pair_id}.pdf.json":
                targets.add(f"{config.TRANSLATED_DIR}/{n}")
    except Exception:
        log.warning("delete_pair: could not sweep translated dir for %s", pair_id, exc_info=True)

    deleted_files: list[str] = []
    failed_files: list[str] = []
    for p in sorted(targets):
        try:
            config.w().files.delete(p)
            deleted_files.append(p)
        except Exception as e:
            msg = str(e)
            # A genuinely-absent file is fine; anything else is a real failure to
            # surface (silently swallowing it left orphaned raw files behind).
            if any(s in msg for s in ("NOT_FOUND", "does not exist", "RESOURCE_DOES_NOT_EXIST", "404")):
                continue
            failed_files.append(p)
            log.warning("delete_pair: could not delete %s: %s", p, e)

    # Purge the bronze status row (DOCX) — it's the record the upload dialog reads
    # to warn "already exists", so a leftover row makes a re-upload of a deleted
    # doc wrongly prompt to replace. Unlike the status poll this is a deliberate,
    # infrequent action, so give the warehouse time to wake and actually delete it
    # (don't fail-fast) — otherwise the ghost row lingers.
    name = f"{pair_id}.docx"
    if delta_sync.enabled() and not _is_pdf_pair(match):
        try:
            fqn = f"{delta_sync.DELTA_CATALOG}.{delta_sync.DELTA_SCHEMA}.bronze_documents"
            delta_sync._execute(
                f"DELETE FROM {fqn} WHERE file_name = {delta_sync._esc(name)}",
                timeout_s=60.0, wait_timeout="30s")
        except Exception:
            log.warning("delete_pair: could not purge bronze row for %s", name, exc_info=True)

    # Lakebase review state (review_pairs + cascades + golden_publications + audit).
    try:
        counts = store.delete_pair_state(pair_id)
    except Exception:
        log.exception("delete_pair: delete_pair_state failed for %s", pair_id)
        raise HTTPException(500, "review state could not be cleared")

    # Record the deletion AFTER clearing state (delete_pair_state wipes this
    # pair's prior audit rows). audit_events has no FK, so a row for a now-gone
    # pair is fine and leaves the required trail of who removed what.
    try:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                store._emit_audit(cur, pair_id=pair_id, event_type="DOCUMENT_DELETED",
                                  actor=actor,
                                  after={"lifecycle_state": state, "deleted_files": deleted_files})
            conn.commit()
    except Exception:
        log.warning("delete_pair: could not write deletion audit for %s", pair_id, exc_info=True)

    # Invalidate caches so the document drops off the list/panel immediately.
    global _tb_cache
    _tb_cache = None
    _pdf_artifact_path.pop(pair_id, None)

    if failed_files:
        log.error("delete_pair: %d file(s) could not be deleted for %s: %s",
                  len(failed_files), pair_id, failed_files)
    return {"pair_id": pair_id, "files_deleted": deleted_files,
            "files_failed": failed_files, "state_rows": counts}


def _pipeline_job_id_for_deployment() -> int | None:
    """Resolve THIS deployment's pipeline job. The job name isn't unique across
    deployments sharing a workspace, so match on the task's `raw_dir` parameter
    (== config.RAW_DIR). Falls back to the sole name match — the normal
    single-deployment customer case (where the name is unambiguous)."""
    try:
        candidates = [j.job_id for j in config.w().jobs.list()
                      if j.settings and j.settings.name == PIPELINE_JOB_NAME]
    except Exception:
        log.exception("retranslate(docx): could not list jobs")
        return None
    for jid in candidates:
        try:
            j = config.w().jobs.get(jid)
            for t in (j.settings.tasks or []):
                nb = getattr(t, "notebook_task", None)
                bp = (getattr(nb, "base_parameters", None) or {}) if nb else {}
                if bp.get("raw_dir") == config.RAW_DIR:
                    return jid
        except Exception:
            continue
    return candidates[0] if len(candidates) == 1 else None


def _start_pipeline_best_effort() -> bool:
    """Start this deployment's pipeline job now. Uploads call this instead of
    relying only on the file-arrival trigger, which needs file events on the
    storage location and never fires where they can't be provisioned. The job
    allows one run at a time and queues the rest, so a run started here plus a
    trigger-fired run never process the same file twice. Best-effort: the
    trigger remains the fallback."""
    job_id = _pipeline_job_id_for_deployment()
    if job_id is None:
        log.warning("pipeline job not found; relying on the file-arrival trigger")
        return False
    try:
        config.w().jobs.run_now(job_id=job_id)
        return True
    except Exception:
        log.exception("could not start pipeline job %s; relying on the file-arrival trigger", job_id)
        return False


def _retranslate_via_job(pair_id: str, match: dict, prompt: dict, *, ext: str) -> dict:
    """Rewrite the `.prompt` sidecar with the chosen instruction, run THIS
    deployment's pipeline job, then drop the old translated output so the watcher
    treats the doc as unpaired and re-translates it. Works for both formats — the
    watcher dispatches .docx (in-place) and .pdf (parse + artifact) alike.

    We resolve the job by `raw_dir` (not by name, which isn't unique across
    deployments) and run it directly — re-touching the raw file wouldn't work
    because a same-path overwrite doesn't re-fire the file-arrival trigger.
    `ext` is '.docx' or '.pdf' — the sidecar/output naming follows the source."""
    snapshot = json.dumps({
        "prompt_id": prompt["prompt_id"], "name": prompt["name"], "body": prompt["body"],
    })
    volume.upload_docx(f"{config.RAW_DIR}/{pair_id}{ext}.prompt", snapshot.encode("utf-8"))
    job_id = _pipeline_job_id_for_deployment()
    if job_id is None:
        raise HTTPException(500, "could not resolve this deployment's translation pipeline job")
    # Trigger BEFORE destroying anything — if run_now raises (e.g. the app SP
    # lacks Manage Run on the job), the existing translation + review state stay
    # intact rather than leaving the pair stranded (404). run_now is async and the
    # job takes seconds to start, so the deletes below land before the watcher
    # scans — it then sees the doc as unpaired and re-translates it.
    config.w().jobs.run_now(job_id=job_id)
    try:
        store.delete_pair_state(pair_id)
    except Exception:
        log.exception("retranslate: couldn't reset review state for %s", pair_id)
    try:
        config.w().files.delete(match["translated_path"])
    except Exception:
        log.exception("retranslate: couldn't delete old output %s", match["translated_path"])
    return {"ok": True, "kind": ext.lstrip("."),
            "message": "Re-translating via the pipeline — the updated translation appears when the job completes (usually 1–3 min)."}


@app.post("/api/pairs/{pair_id}/retranslate")
def retranslate(pair_id: str, prompt_id: int = Body(..., embed=True)):
    """Re-translate a pair with a different Instruction, in place. Resets this
    document's review state (certifications + edits) — the translation is
    regenerated, so prior attestations no longer apply. Open to all reviewers;
    refused on locked/published pairs. Target language is unchanged (re-upload
    to change it)."""
    match = _resolve(pair_id)
    if store.is_locked(pair_id):
        raise HTTPException(409, "This document is published/locked — re-translation isn't allowed.")
    prompt = prompts_mod.get_prompt(prompt_id)
    if prompt is None:
        raise HTTPException(400, f"unknown prompt_id: {prompt_id}")
    # Both formats re-translate via the durable pipeline job: rewrite the prompt
    # sidecar, run_now, then drop the old output so the watcher re-translates it.
    # State reset + output deletion happen only after the run is accepted
    # (crash-safe — see _retranslate_via_job).
    ext = ".pdf" if _is_pdf_pair(match) else ".docx"
    return _retranslate_via_job(pair_id, match, prompt, ext=ext)


def _para_response(pair_id: str, idx: int) -> dict:
    """Re-read one paragraph's review row for the client after a mutation."""
    fb = {r["paragraph_idx"]: r for r in store.get_feedback(pair_id)}
    edits = store.get_edits(pair_id)
    conf = store.get_confidence(pair_id)
    row = fb.get(idx, {})
    c = conf.get(idx, {})
    match = _resolve(pair_id)
    _, orig_paras = _render(match["original_path"])
    _, tran_paras = _render(match["translated_path"])
    return {
        "idx": idx,
        "page": orig_paras[idx]["page"] if idx < len(orig_paras) else 1,
        "source": orig_paras[idx]["text"] if idx < len(orig_paras) else "",
        "translated": tran_paras[idx]["text"] if idx < len(tran_paras) else "",
        "status": row.get("status") or "pending",
        "comment": row.get("comment"),
        "edited_text": edits.get(idx),
        "reviewer": row.get("reviewer"),
        "confidence": c.get("confidence"),
        "confidence_flags": _confidence_flags(c),
    }


@app.post("/api/pairs/{pair_id}/paragraphs/{idx}/status")
def set_status(pair_id: str, idx: int = Path(..., ge=0), status: str = Body(..., embed=True)):
    if status not in ("pending", "certified", "flagged"):
        raise HTTPException(400, "invalid status")
    try:
        store.upsert_feedback(pair_id, idx, status, None, auth.reviewer())
    except store.PairLockedError as e:
        raise HTTPException(409, str(e))
    return _para_response(pair_id, idx)


@app.post("/api/pairs/{pair_id}/paragraphs/{idx}/comment")
def set_comment(pair_id: str, idx: int = Path(..., ge=0), comment: str = Body(..., embed=True)):
    try:
        store.upsert_feedback(pair_id, idx, None, comment, auth.reviewer())
    except store.PairLockedError as e:
        raise HTTPException(409, str(e))
    return _para_response(pair_id, idx)


@app.post("/api/pairs/{pair_id}/paragraphs/{idx}/edit")
def set_edit(pair_id: str, idx: int = Path(..., ge=0), edited_text: str | None = Body(None, embed=True)):
    try:
        store.upsert_edit(pair_id, idx, edited_text, auth.reviewer())
    except store.PairLockedError as e:
        raise HTTPException(409, str(e))
    return _para_response(pair_id, idx)


@app.post("/api/pairs/{pair_id}/certify-all")
def certify_all(pair_id: str):
    match = _resolve(pair_id)
    _, orig_paras = _render(match["original_path"])
    _, tran_paras = _render(match["translated_path"])
    total = max(len(orig_paras), len(tran_paras))
    try:
        n = store.bulk_upsert_feedback(
            pair_id, list(range(total)), "certified", auth.reviewer(),
            skip_commented=True,
        )
    except store.PairLockedError as e:
        raise HTTPException(409, str(e))
    return {"certified": n}


@app.post("/api/pairs/{pair_id}/certify-page")
def certify_page(pair_id: str, page: int = Body(..., embed=True)):
    """Certify every paragraph on a single page (the page containing the
    active paragraph). Uses the source-side page numbers from docx_render."""
    match = _resolve(pair_id)
    _, orig_paras = _render(match["original_path"])
    idxs = [p["idx"] for p in orig_paras if p.get("page") == page]
    if not idxs:
        return {"certified": 0, "page": page}
    try:
        n = store.bulk_upsert_feedback(
            pair_id, idxs, "certified", auth.reviewer(), skip_commented=True,
        )
    except store.PairLockedError as e:
        raise HTTPException(409, str(e))
    return {"certified": n, "page": page}


# PDF translation now runs on the SAME durable file-arrival job as DOCX (the
# watcher dispatches .pdf to setup/pdf_inplace_translation, which writes the
# .pdf.json artifact and a bronze_documents row). So PDFs need no in-app thread
# or in-memory status here — their QUEUED/TRANSLATING/TRANSLATED status comes
# from bronze_documents (like DOCX), with the raw→QUEUED fallback below covering
# the brief window before the watcher writes the first bronze row.


@app.post("/api/upload")
def upload_document(
    file: UploadFile = File(...),
    target_language: str = Form("English"),
    on_conflict: str = Form("rename"),  # "rename" (default) | "replace"
    prompt_id: int = Form(...),
):
    """Accept a source .docx or .pdf, write it to raw_documents/.

    DOCX: the file-arrival trigger kicks off the Lakeflow translation job.
    PDF: an in-app background task parses (ai_parse_document) + translates and
    writes a `.pdf.json` artifact. Either way the pair shows up in /api/pairs
    once translation completes, and the review UI treats them identically.

    Three per-file sidecars are written alongside the .docx so the pipeline
    picks up the reviewer's choices without changing the bundle default:
      * `.lang`   — the target language (source language is auto-detected).
      * `.user`   — the uploader's email (X-Forwarded-Email), surfaced in the
        Processing view so a reviewer can filter to their own uploads.
      * `.prompt` — a JSON snapshot {prompt_id, name, body} of the chosen prompt.
        The full body is FROZEN here so editing/deleting the prompt later never
        changes what this document was translated with.

    Same-name uploads are handled explicitly (on_conflict): 'rename' (default)
    auto-suffixes to keep both documents; 'replace' overwrites and clears the
    prior review state so certifications don't carry over to new content."""
    name = (file.filename or "").strip()
    low = name.lower()
    if not (low.endswith(".docx") or low.endswith(".pdf")):
        raise HTTPException(400, "only .docx and .pdf files are supported")
    if name.startswith("~$") or "/" in name or "\\" in name:
        raise HTTPException(400, "invalid filename")
    is_pdf = low.endswith(".pdf")
    ext = ".pdf" if is_pdf else ".docx"
    # Sync endpoint runs in FastAPI's threadpool (all the volume/DB calls below
    # block), so read the upload via the underlying sync file object.
    data = file.file.read()
    if not data:
        raise HTTPException(400, "empty file")

    # Prompt selection is required (enforced in the UI too). Resolve + snapshot.
    prompt = prompts_mod.get_prompt(prompt_id)
    if prompt is None:
        raise HTTPException(400, f"unknown prompt_id: {prompt_id}")

    # ---- Same-name collision handling -------------------------------------
    # pair_id is derived from the filename stem (volume.auto_pair), so an
    # upload that reuses a name would silently overwrite the source AND inherit
    # the existing pair's review state — certifications and edits made against
    # different content. That's a correctness hazard, not just confusing, so we
    # refuse by default and require an explicit choice:
    #   * rename (default)  — auto-suffix to keep both documents distinct
    #   * replace           — caller passes on_conflict=replace, knowing the
    #                         existing review state applies to new content
    stem = name[: -len(ext)]
    existing = {f["name"] for f in volume.list_docx(config.RAW_DIR)}
    try:
        existing |= {f["name"] for f in volume.list_pdf(config.RAW_DIR)}
    except Exception:
        pass
    renamed_from = None
    if name in existing:
        if on_conflict == "replace":
            # Caller explicitly asked to overwrite. Drop the stale review state
            # so certifications don't carry over to different content.
            try:
                store.delete_pair_state(stem)
            except Exception:
                pass
        else:
            n = 2
            while f"{stem}_{n}{ext}" in existing:
                n += 1
            renamed_from, name = name, f"{stem}_{n}{ext}"

    dest = f"{config.RAW_DIR}/{name}"
    # Write the sidecars FIRST so they're already present when the .docx lands
    # and the file-arrival trigger fires. The watcher only scans .docx files.
    try:
        volume.upload_docx(f"{config.RAW_DIR}/{name}.lang", target_language.encode("utf-8"))
    except Exception:
        pass
    # Uploader identity (from X-Forwarded-Email). The watcher reads this sidecar
    # into bronze_documents.submitted_by so the Processing view can filter to the
    # current user. Best-effort — a missing sidecar just yields NULL submitted_by.
    try:
        volume.upload_docx(f"{config.RAW_DIR}/{name}.user", auth.reviewer().encode("utf-8"))
    except Exception:
        pass
    # Frozen prompt snapshot — the pipeline reads this, not the live table.
    snapshot = json.dumps({
        "prompt_id": prompt["prompt_id"],
        "name": prompt["name"],
        "body": prompt["body"],
    })
    volume.upload_docx(f"{config.RAW_DIR}/{name}.prompt", snapshot.encode("utf-8"))
    # The document last — its arrival in raw_documents/ fires the file-arrival
    # Lakeflow job, which translates BOTH .docx (in-place) and .pdf (parse +
    # artifact) as durable, retryable, audited job runs. (PDF previously ran on
    # an in-app daemon thread that a restart could silently drop — now it's a job.)
    volume.upload_docx(dest, data)

    # The document is written last, so the pipeline sees it with all its sidecars.
    how = ("Translation has started" if _start_pipeline_best_effort()
           else "Translation runs on file arrival")
    if renamed_from:
        message = (
            f"A document named {renamed_from} already exists, so this was uploaded "
            f"as {name} to keep them separate. {how}; it will appear in the list "
            f"once it completes (usually 1–3 min)."
        )
    elif on_conflict == "replace":
        message = (
            f"Replaced {name} and cleared its previous review state. {how}; it "
            f"will reappear once it completes."
        )
    else:
        message = (f"Uploaded. {how}; the pair will appear in the list once it "
                   f"completes (usually 1–3 min).")

    return {
        "ok": True,
        "name": name,
        "path": dest,
        "target_language": target_language,
        "renamed_from": renamed_from,
        "prompt_id": prompt["prompt_id"],
        "prompt_name": prompt["name"],
        "message": message,
    }


@app.get("/api/documents")
def list_documents():
    """Pipeline status for every raw document: what's landed, translating,
    translated, or failed. Reads the bronze_documents Delta table (populated by
    the watcher) and cross-references raw_documents/ so a just-uploaded file
    that hasn't reached bronze yet shows as QUEUED rather than vanishing."""
    rows: list[dict] = []
    bronze_names: set[str] = set()

    # Bronze status via the SQL warehouse (defensive: source_language column
    # only exists after the first pipeline run on the updated watcher).
    if delta_sync.enabled():
        fqn = f"{delta_sync.DELTA_CATALOG}.{delta_sync.DELTA_SCHEMA}.bronze_documents"
        for cols in (
            "file_name, translation_status, target_language, source_language, "
            "translation_started_at, translation_ended_at, translation_error",
            # Fallback for pre-migration tables without source_language.
            "file_name, translation_status, target_language, "
            "translation_started_at, translation_ended_at, translation_error",
        ):
            try:
                out = delta_sync._execute(
                    f"SELECT {cols} FROM {fqn} ORDER BY first_seen_at DESC LIMIT 200"
                )
                data = (out.get("result") or {}).get("data_array") or []
                has_src = "source_language" in cols
                for r in data:
                    name = r[0]
                    bronze_names.add(name)
                    if has_src:
                        rows.append({
                            "file_name": name, "status": r[1], "target_language": r[2],
                            "source_language": r[3], "started_at": r[4],
                            "ended_at": r[5], "error": r[6],
                        })
                    else:
                        rows.append({
                            "file_name": name, "status": r[1], "target_language": r[2],
                            "source_language": None, "started_at": r[3],
                            "ended_at": r[4], "error": r[5],
                        })
                break  # first query variant that succeeds wins
            except Exception:
                continue

    # Raw files (DOCX + PDF) not yet in bronze → QUEUED (uploaded, waiting on the
    # trigger). Skip any that already have a translated output — those are done,
    # not queued, even if bronze can't be read (warehouse down) or the row aged
    # out of the status query's 24h window.
    try:
        done = _translated_basenames()
        raw = volume.list_docx(config.RAW_DIR)
        try:
            raw = raw + volume.list_pdf(config.RAW_DIR)
        except Exception:
            pass
        for f in raw:
            if f["name"] not in bronze_names and f["name"] not in done:
                rows.append({
                    "file_name": f["name"], "status": "QUEUED", "target_language": None,
                    "source_language": None, "started_at": None, "ended_at": None,
                    "error": None,
                })
    except Exception:
        pass

    return {"documents": rows, "warehouse_configured": delta_sync.enabled()}


# --- Processing status (per-user, Jobs-API-driven) --------------------------

PIPELINE_JOB_NAME = "doc-translation · auto-translate pipeline"
_pipeline_job_id: int | None = None
_pipeline_job_looked_up = False


def _pipeline_job_id_cached() -> int | None:
    """The shared translation pipeline's job id, resolved by name once and
    memoized (it's stable for the app's lifetime). None if not found."""
    global _pipeline_job_id, _pipeline_job_looked_up
    if _pipeline_job_looked_up:
        return _pipeline_job_id
    _pipeline_job_looked_up = True
    try:
        for j in config.w().jobs.list():
            if j.settings and j.settings.name == PIPELINE_JOB_NAME:
                _pipeline_job_id = j.job_id
                break
    except Exception:
        _pipeline_job_id = None
    return _pipeline_job_id


def _pipeline_status() -> dict:
    """Whether the shared pipeline is actively running right now, and for how
    long — driven by the Jobs API. Best-effort: any failure returns an inactive
    pipeline so the document list still renders. Note the run is a shared batch
    across all users, so this is a global signal, not per-user."""
    job_id = _pipeline_job_id_cached()
    out = {"job_id": job_id, "active": False, "started_at_ms": None, "elapsed_seconds": None}
    if job_id is None:
        return out
    try:
        runs = list(config.w().jobs.list_runs(job_id=job_id, active_only=True))
    except Exception:
        return out
    if not runs:
        return out
    out["active"] = True
    starts = [r.start_time for r in runs if getattr(r, "start_time", None)]
    if starts:
        earliest = min(starts)  # epoch millis
        out["started_at_ms"] = earliest
        out["elapsed_seconds"] = max(0, int(time.time() * 1000 - earliest) // 1000)
    return out


@app.get("/api/processing-status")
def processing_status():
    """Documents the CURRENT user has submitted that are queued/translating,
    plus their recently finished/failed ones (last 24h), each with an elapsed
    time. The pipeline block reports whether the shared translation job is
    actively running (Jobs API). See /api/documents for the workspace-wide view.

    Per-user scoping is by bronze_documents.submitted_by (captured at upload via
    the `.user` sidecar). Freshly-uploaded files not yet in bronze are attributed
    by reading that same sidecar, so a user sees their upload as QUEUED at once."""
    user = auth.reviewer()
    rows: list[dict] = []
    bronze_names: set[str] = set()

    if delta_sync.enabled():
        fqn = f"{delta_sync.DELTA_CATALOG}.{delta_sync.DELTA_SCHEMA}.bronze_documents"
        # elapsed_seconds computed in SQL to avoid fragile timestamp-string
        # parsing: for in-flight rows measure to now, else start→end.
        q = f"""
            SELECT file_name, translation_status, target_language, source_language,
                   translation_started_at, translation_ended_at, translation_error,
                   CAST(
                     unix_timestamp(
                       CASE WHEN translation_status = 'TRANSLATING'
                            THEN current_timestamp()
                            ELSE coalesce(translation_ended_at, current_timestamp()) END
                     ) - unix_timestamp(translation_started_at)
                   AS BIGINT) AS elapsed_seconds
            FROM {fqn}
            WHERE submitted_by = {delta_sync._esc(user)}
              AND (translation_status IN ('QUEUED', 'TRANSLATING')
                   OR translation_ended_at >= current_timestamp() - INTERVAL 24 HOURS)
            ORDER BY first_seen_at DESC
            LIMIT 200
        """
        # Defensive: submitted_by only exists after the migration/first watcher
        # run. On any failure we leave bronze rows empty (never fall back to an
        # unscoped query that would leak other users' documents) — the sidecar
        # path below still surfaces this user's freshly-uploaded files.
        try:
            # This polls every few seconds and is best-effort: a short server
            # wait + client deadline means a cold/reaped warehouse fails fast to
            # the Volume fallback below (which still shows fresh QUEUED uploads)
            # instead of blocking the panel for up to a minute.
            out = delta_sync._execute(q, timeout_s=8.0, wait_timeout="5s")
            data = (out.get("result") or {}).get("data_array") or []
            for r in data:
                name = r[0]
                bronze_names.add(name)
                elapsed = None
                if r[7] is not None:
                    try:
                        elapsed = max(0, int(r[7]))
                    except (TypeError, ValueError):
                        elapsed = None
                rows.append({
                    "file_name": name, "status": r[1], "target_language": r[2],
                    "source_language": r[3], "started_at": r[4], "ended_at": r[5],
                    "error": r[6], "elapsed_seconds": elapsed,
                })
        except Exception:
            pass

    # Raw files (DOCX + PDF) not yet in bronze → QUEUED, but only the ones THIS
    # user uploaded (attributed via the `.user` sidecar written at upload time).
    # Skip any that already have a translated output — those are done, not queued,
    # even if bronze can't be read (warehouse down) or the row aged out of 24h.
    try:
        done = _translated_basenames()
        raw = volume.list_docx(config.RAW_DIR)
        try:
            raw = raw + volume.list_pdf(config.RAW_DIR)
        except Exception:
            pass
        for f in raw:
            if f["name"] in bronze_names or f["name"] in done:
                continue
            owner = volume.read_text(f"{config.RAW_DIR}/{f['name']}.user")
            if owner != user:
                continue
            rows.append({
                "file_name": f["name"], "status": "QUEUED", "target_language": None,
                "source_language": None, "started_at": None, "ended_at": None,
                "error": None, "elapsed_seconds": None,
            })
    except Exception:
        pass
    # `pipeline` is part of the response contract but no client reads it, so we
    # skip the per-poll Jobs API calls _pipeline_status() would make (a needless
    # round-trip on a 5s poll). The workspace-wide /api/documents view is where
    # pipeline activity would be surfaced if ever needed.
    return {
        "user": user,
        "pipeline": {"job_id": None, "active": False, "started_at_ms": None, "elapsed_seconds": None},
        "documents": rows,
        "warehouse_configured": delta_sync.enabled(),
    }


def _is_pdf_pair(match: dict) -> bool:
    return (match.get("translated_path") or "").lower().endswith(".pdf.json")


def _copy_to_golden_pdf(pair_id: str, target_lang: str,
                        orig_bytes: bytes, tran_bytes: bytes) -> dict:
    """PDF analogue of volume.copy_to_golden (which is .docx-named)."""
    lang = (target_lang or "tr").lower()
    base = f"{volume.GOLDEN_DIR}/{pair_id}"
    g_orig = f"{base}/{pair_id}_original.pdf"
    g_tran = f"{base}/{pair_id}_translated_{lang}.pdf"
    volume.upload_docx(g_orig, orig_bytes)
    volume.upload_docx(g_tran, tran_bytes)
    return {
        "golden_original_path": g_orig,
        "golden_translated_path": g_tran,
        "golden_original_hash": volume.sha256(orig_bytes),
        "golden_translated_hash": volume.sha256(tran_bytes),
    }


def _publish_pdf(pair_id: str, match: dict) -> dict:
    """Bake edits (if any) into a layout-preserving translated PDF. Unlike DOCX,
    PDF publish is allowed with zero edits — it produces the translated PDF
    deliverable (the layout-preserving 'put it back' output)."""
    version = store.next_publish_version(pair_id)
    lang = (match.get("target_lang") or "tr").lower()
    target_path = f"{volume.REVIEWED_DIR}/{pair_id}_reviewed_{lang}_v{version}.pdf"
    all_edits = store.get_edits(pair_id)
    raw_pdf = volume.read_docx(f"{config.RAW_DIR}/{pair_id}.pdf")
    artifact = _load_artifact(match["translated_path"])
    new_bytes = pdf_layout.apply_edits_to_pdf(raw_pdf, artifact, all_edits)
    volume.upload_docx(target_path, new_bytes)
    applied = len(all_edits)
    store.record_publish(pair_id, target_path, applied, auth.reviewer())
    return {"output_path": target_path, "edits_applied": applied, "version": version}


@app.post("/api/pairs/{pair_id}/publish")
def publish(pair_id: str):
    match = _resolve(pair_id)
    if _is_pdf_pair(match):
        return _publish_pdf(pair_id, match)
    pending = store.get_pending_edits(pair_id)
    if not pending:
        raise HTTPException(400, "no pending edits to publish")
    version = store.next_publish_version(pair_id)
    target_path = volume.reviewed_path(pair_id, match["target_lang"], version)
    all_edits = store.get_edits(pair_id)
    tran_bytes = volume.read_docx(match["translated_path"])
    new_bytes, applied = docx_render.apply_edits_to_docx(tran_bytes, all_edits)
    volume.upload_docx(target_path, new_bytes)
    store.record_publish(pair_id, target_path, applied, auth.reviewer())
    return {"output_path": target_path, "edits_applied": applied, "version": version}


@app.post("/api/pairs/{pair_id}/promote")
def promote(pair_id: str):
    match = _resolve(pair_id)
    actor = auth.reviewer()
    ready, reason = store.is_ready_for_gold(pair_id)
    if not ready:
        raise HTTPException(409, f"not ready for gold: {reason}")

    prog = store.progress_for(pair_id)
    publish_history = store.list_publish_log(pair_id)
    reviewers = store.get_distinct_reviewers(pair_id)

    store.begin_gold_promotion(pair_id, actor)
    try:
        if _is_pdf_pair(match):
            orig_bytes = volume.read_docx(f"{config.RAW_DIR}/{pair_id}.pdf")
            if publish_history:
                tran_bytes = volume.read_docx(publish_history[0]["output_path"])
            else:
                artifact = _load_artifact(match["translated_path"])
                tran_bytes = pdf_layout.apply_edits_to_pdf(
                    orig_bytes, artifact, store.get_edits(pair_id))
            copy_info = _copy_to_golden_pdf(
                pair_id, match.get("target_lang") or "tr", orig_bytes, tran_bytes)
        else:
            orig_bytes = volume.read_docx(match["original_path"])
            tran_source = publish_history[0]["output_path"] if publish_history else match["translated_path"]
            tran_bytes = volume.read_docx(tran_source)
            copy_info = volume.copy_to_golden(
                pair_id=pair_id,
                target_lang=match["target_lang"] or "tr",
                original_bytes=orig_bytes,
                translated_bytes=tran_bytes,
            )
        result = store.complete_gold_promotion(
            pair_id=pair_id, actor=actor,
            golden_original_path=copy_info["golden_original_path"],
            golden_translated_path=copy_info["golden_translated_path"],
            golden_original_hash=copy_info["golden_original_hash"],
            golden_translated_hash=copy_info["golden_translated_hash"],
            total_paragraphs=prog["total"],
            certified_paragraphs=prog["certified"],
            edits_applied=sum(p["edits_applied"] for p in publish_history),
            distinct_reviewers=reviewers,
        )
    except Exception as e:
        try:
            store.abort_gold_promotion(pair_id, actor, str(e))
        except Exception:
            pass
        raise HTTPException(500, f"promotion failed: {e}")

    delta_synced, message = False, "Promoted (Delta sync skipped — no warehouse)."
    try:
        sync = delta_sync.sync_pair_to_delta(pair_id, publication_id=result["publication_id"])
        if not sync.get("skipped"):
            delta_synced = True
            c = sync["counts"]
            message = (f"Promoted · publication #{result['publication_id']} · "
                       f"Delta: {c['audit_events']} events, {c['silver_review_snapshots']} snapshots")
    except Exception as sync_err:
        message = f"Promoted (Delta sync deferred: {sync_err})"
    return {"ok": True, "delta_synced": delta_synced, "message": message}


@app.get("/api/pairs/{pair_id}/audit")
def audit(pair_id: str):
    events = store.list_audit_events(pair_id, limit=500)
    return [{
        "event_id": e["event_id"],
        "event_type": e["event_type"],
        "actor": e["actor"],
        "actor_type": e.get("actor_type") or "human",
        "paragraph_idx": e.get("paragraph_idx"),
        "event_at": str(e["event_at"]),
    } for e in events]


# ---------------------------------------------------------------------------
# Glossary
# ---------------------------------------------------------------------------

@app.get("/api/glossary")
def glossary_list(source: str | None = None, approved: bool | None = None,
                  list_name: str | None = None):
    entries = glossary_mod.list_glossary(
        source=source, list_name=list_name,
        approved_only=bool(approved) if approved else False,
        limit=5000,
    )
    conflicts = glossary_mod.conflicting_entry_ids()
    return [{
        "entry_id": e["entry_id"],
        "source_lang": e["source_lang"],
        "target_lang": e["target_lang"],
        "model_phrase": e["model_phrase"],
        "correction": e["correction"],
        "occurrences": e["occurrences"],
        "distinct_reviewers": e["distinct_reviewers"],
        "approved": e["approved"],
        "source": e.get("source") or "tenant",
        "list_name": e.get("list_name") or "(unnamed)",
        "conflict": e["entry_id"] in conflicts,
        "last_seen_at": str(e["last_seen_at"]),
    } for e in entries]


@app.get("/api/glossary/lists")
def glossary_lists():
    """Per-list summary for the 2-layer glossary UI, plus a global conflict count."""
    summaries = glossary_mod.list_summary()
    return {
        "lists": [{
            "list_name": s["list_name"],
            "source": s["source"],
            "total": s["total"],
            "approved_count": s["approved_count"],
            "source_langs": s.get("source_langs") or "",
            "target_langs": s.get("target_langs") or "",
            "last_seen_at": str(s["last_seen_at"]) if s.get("last_seen_at") else None,
        } for s in summaries],
        "conflict_count": len(glossary_mod.conflicting_entry_ids()),
    }


def _sync_glossary_best_effort() -> bool:
    """Push the glossary to its Delta mirror after an approval change, so an
    approved term reaches the translation job (which reads Delta, not Lakebase)
    without waiting for a manual 'Sync to Delta'. Best-effort: a cold/absent
    warehouse must not fail the approval — the manual button stays as a fallback.
    Returns True if the mirror was actually refreshed."""
    try:
        res = delta_sync.sync_glossary_to_delta()
        return not bool(res.get("skipped"))
    except Exception:
        log.warning("glossary: auto-sync to Delta failed; the approval is saved but "
                    "won't reach translations until a manual Sync to Delta", exc_info=True)
        return False


@app.post("/api/glossary/approve-batch")
def glossary_approve_batch(
    approved: bool = Body(..., embed=True),
    entry_ids: list[int] | None = Body(None, embed=True),
    list_name: str | None = Body(None, embed=True),
):
    """Approve/unapprove many entries at once — by explicit ids or a whole list.
    Auto-syncs the glossary to Delta so the change reaches the translation job."""
    n = glossary_mod.set_approval_batch(entry_ids=entry_ids, list_name=list_name,
                                        approved=approved, actor=auth.reviewer())
    return {"updated": n, "synced": _sync_glossary_best_effort()}


@app.delete("/api/glossary/lists/{name}")
def glossary_delete_list(name: str):
    return {"deleted": glossary_mod.delete_list(name)}


@app.post("/api/glossary/lists/{name}/rename")
def glossary_rename_list(name: str, new_name: str = Body(..., embed=True)):
    try:
        return {"renamed": glossary_mod.rename_list(name, new_name)}
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.post("/api/glossary/{entry_id}/approve")
def glossary_approve(entry_id: int, approved: bool = Body(..., embed=True)):
    glossary_mod.toggle_approval(entry_id, approved, actor=auth.reviewer())
    synced = _sync_glossary_best_effort()  # push the change to Delta for the job
    entries = {e["entry_id"]: e for e in glossary_mod.list_glossary(approved_only=False, limit=5000)}
    e = entries.get(entry_id)
    if not e:
        raise HTTPException(404, "entry not found")
    return {
        "entry_id": e["entry_id"], "source_lang": e["source_lang"], "target_lang": e["target_lang"],
        "model_phrase": e["model_phrase"], "correction": e["correction"],
        "occurrences": e["occurrences"], "distinct_reviewers": e["distinct_reviewers"],
        "approved": e["approved"], "source": e.get("source") or "tenant",
        "last_seen_at": str(e["last_seen_at"]), "synced": synced,
    }


@app.post("/api/glossary/import")
def glossary_import(file: UploadFile = File(...), list_name: str = Form("")):
    # Sync endpoint (ingest does blocking DB work) → runs in the threadpool;
    # read via the underlying sync file object. The CSV lands in a named list
    # (defaults to "Imported" when the caller doesn't provide one).
    data = file.file.read()
    n = glossary_mod.ingest_glossary_csv(
        data, source="customer", approved=True, list_name=(list_name or None))
    return {"imported": n, "list_name": (list_name or "Imported")}


@app.post("/api/glossary/mine")
def glossary_mine():
    n = glossary_mod.mine_glossary()
    return {"mined": n}


@app.post("/api/glossary/sync-delta")
def glossary_sync():
    res = delta_sync.sync_glossary_to_delta()
    return {"rows": res.get("rows", 0), "skipped": bool(res.get("skipped"))}


# ---------------------------------------------------------------------------
# Translation prompts ("Instructions") — full CRUD over named system prompts.
# One is chosen per document at upload time (snapshotted into a .prompt sidecar).
# ---------------------------------------------------------------------------

def _prompt_out(p: dict) -> dict:
    return {
        "prompt_id": p["prompt_id"],
        "name": p["name"],
        "body": p["body"],
        "description": p.get("description"),
        "created_by": p.get("created_by"),
        "created_at": str(p["created_at"]) if p.get("created_at") else None,
        "updated_by": p.get("updated_by"),
        "updated_at": str(p["updated_at"]) if p.get("updated_at") else None,
    }


@app.get("/api/prompts")
def prompts_list():
    return [_prompt_out(p) for p in prompts_mod.list_prompts()]


@app.get("/api/prompts/template")
def prompts_template():
    """The built-in default prompt text — the editor pre-fills new prompts with
    it (seeded-editable) and offers a 'reset to default template' action."""
    return {"body": prompts_mod.DEFAULT_PROMPT_BODY}


@app.get("/api/prompts/{prompt_id}")
def prompts_get(prompt_id: int):
    p = prompts_mod.get_prompt(prompt_id)
    if p is None:
        raise HTTPException(404, "prompt not found")
    return _prompt_out(p)


@app.post("/api/prompts")
def prompts_create(
    name: str = Body(..., embed=True),
    body: str = Body(..., embed=True),
    description: str | None = Body(None, embed=True),
):
    try:
        p = prompts_mod.create_prompt(
            name=name, body=body, description=description, actor=auth.reviewer())
    except prompts_mod.DuplicateNameError:
        raise HTTPException(409, f"a prompt named '{name.strip()}' already exists")
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return _prompt_out(p)


@app.put("/api/prompts/{prompt_id}")
def prompts_update(
    prompt_id: int,
    name: str = Body(..., embed=True),
    body: str = Body(..., embed=True),
    description: str | None = Body(None, embed=True),
):
    try:
        p = prompts_mod.update_prompt(
            prompt_id, name=name, body=body, description=description, actor=auth.reviewer())
    except prompts_mod.DuplicateNameError:
        raise HTTPException(409, f"a prompt named '{name.strip()}' already exists")
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    if p is None:
        raise HTTPException(404, "prompt not found")
    return _prompt_out(p)


@app.delete("/api/prompts/{prompt_id}")
def prompts_delete(prompt_id: int):
    if not prompts_mod.delete_prompt(prompt_id, actor=auth.reviewer()):
        raise HTTPException(404, "prompt not found")
    return {"ok": True}


@app.post("/api/prompts/{prompt_id}/clone")
def prompts_clone(prompt_id: int, name: str | None = Body(None, embed=True)):
    try:
        p = prompts_mod.clone_prompt(prompt_id, new_name=name, actor=auth.reviewer())
    except prompts_mod.DuplicateNameError:
        raise HTTPException(409, f"a prompt named '{(name or '').strip()}' already exists")
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    if p is None:
        raise HTTPException(404, "prompt not found")
    return _prompt_out(p)


# ---------------------------------------------------------------------------
# Prompt playground — translate one paragraph to iterate on a prompt (all reviewers)
# ---------------------------------------------------------------------------

@app.post("/api/playground")
def playground_run(
    source_text: str = Body(..., embed=True),
    target_lang: str | None = Body(None, embed=True),
    source_lang: str | None = Body(None, embed=True),
    prompt_id: int | None = Body(None, embed=True),
    prompt_body: str | None = Body(None, embed=True),
):
    """Translate a single pasted paragraph with a chosen or ad-hoc prompt, returning the
    translation AND the exact effective system prompt (so authors can see how language +
    glossary were injected). No document, no state — ephemeral."""
    text = (source_text or "").strip()
    if not text:
        raise HTTPException(400, "source_text is required")
    if len(text) > playground_mod.MAX_SOURCE_CHARS:
        raise HTTPException(400, f"source_text too long (max {playground_mod.MAX_SOURCE_CHARS} chars)")

    # prompt_body (ad-hoc/edited) wins over a saved prompt_id.
    body = (prompt_body or "").strip()
    if not body:
        if prompt_id is None:
            raise HTTPException(400, "provide prompt_body or prompt_id")
        p = prompts_mod.get_prompt(prompt_id)
        if p is None:
            raise HTTPException(404, "prompt not found")
        body = p["body"]

    s = settings_mod.load()
    try:
        model_endpoint = model_policy.check(s.get("model_endpoint"))
    except model_policy.ModelPolicyError as e:
        raise HTTPException(400, str(e))
    target = (target_lang or s.get("target_language") or "").strip()
    if not target:
        raise HTTPException(400, "target_lang is required")
    src = (source_lang or "").strip() or None

    try:
        result = playground_mod.run_translation(
            prompt_body=body, source_text=text, source_lang=src,
            target_lang=target, model_endpoint=model_endpoint)
    except Exception as ex:
        log.exception("playground: model call failed")
        raise HTTPException(502, f"translation failed: {ex}")

    # Best-effort audit (never block the response on it) — see settings.save pattern.
    try:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                store._emit_audit(
                    cur, pair_id=None, event_type=store.EventType.PLAYGROUND_RUN,
                    actor=auth.reviewer(),
                    after={"prompt_id": prompt_id, "source_lang": src, "target_lang": target,
                           "chars": len(text), "route": result.get("route"),
                           "elapsed_ms": result.get("elapsed_ms")})
            conn.commit()
    except Exception:
        pass

    return result


# ---------------------------------------------------------------------------
# Static SPA (mounted last so /api/* wins)
# ---------------------------------------------------------------------------

if os.path.isdir(STATIC_DIR):
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
