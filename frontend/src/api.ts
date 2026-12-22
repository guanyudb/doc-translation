// Typed client for the Doc Translation Review API. All endpoints are served
// by the FastAPI backend (server_api.py) under /api.

export type Lifecycle = "UNDER_REVIEW" | "PROMOTING" | "PUBLISHED" | "ARCHIVED";
export type ParaStatus = "pending" | "certified" | "flagged";

export interface PairSummary {
  pair_id: string;
  original_path: string;
  translated_path: string;
  source_lang: string | null;
  target_lang: string | null;
  total_paragraphs: number;
  total_words: number | null;
  lifecycle_state: Lifecycle;
  locked: boolean;
  certified: number;
  flagged: number;
  pending: number;
}

export interface Paragraph {
  idx: number;
  page: number;
  source: string;
  translated: string;
  status: ParaStatus;
  comment: string | null;
  edited_text: string | null;
  reviewer: string | null;
  confidence: number | null;
  confidence_flags: string[];
}

export interface PairDetail {
  pair_id: string;
  original_path: string;
  translated_path: string;
  source_lang: string | null;
  target_lang: string | null;
  total_paragraphs: number;
  total_words: number | null;
  lifecycle_state: Lifecycle;
  locked: boolean;
  paragraphs: Paragraph[];
}

export interface AuditEvent {
  event_id: number;
  event_type: string;
  actor: string;
  actor_type: string;
  paragraph_idx: number | null;
  event_at: string;
}

export interface GlossaryEntry {
  entry_id: number;
  source_lang: string;
  target_lang: string;
  model_phrase: string;
  correction: string;
  occurrences: number;
  distinct_reviewers: number;
  approved: boolean;
  source: string;
  list_name: string;
  conflict: boolean;
  last_seen_at: string;
}

export interface GlossaryList {
  list_name: string;
  source: string;
  total: number;
  approved_count: number;
  source_langs: string;
  target_langs: string;
  last_seen_at: string | null;
}

export interface AppConfig {
  reviewer: string;
  is_admin: boolean;
  target_language: string;
  model_endpoint: string;
  is_configured: boolean;
  delta_sync_enabled: boolean;
  title: string;
  logo_url: string | null;
  logo_alt: string | null;
  logo_width: number | null;
  logo_height: number | null;
}

export interface AppSettings {
  model_endpoint: string;
  target_language: string;
  app_title: string;
  logo_url: string | null;
  logo_alt: string | null;
  is_configured: boolean;
  updated_at: string | null;
  updated_by: string | null;
  // Deploy-time policy: when true, only Unity AI Gateway endpoints
  // (catalog.schema.endpoint) are accepted. Read-only; not part of a patch.
  require_unity_gateway?: boolean;
}

export type SettingsPatch = Partial<
  Pick<AppSettings, "model_endpoint" | "target_language" | "app_title" | "logo_url" | "logo_alt">
>;

export interface Prompt {
  prompt_id: number;
  name: string;
  body: string;
  description: string | null;
  created_by: string | null;
  created_at: string | null;
  updated_by: string | null;
  updated_at: string | null;
}

export interface PlaygroundResult {
  translation: string;
  effective_prompt: string;
  used_lang_token: boolean;
  used_source_lang_token: boolean;
  directive_appended: boolean;
  glossary_terms: { source: string; target: string }[];
  route: "serving" | "uc_gateway";
  model_endpoint: string;
  elapsed_ms: number;
  usage: { prompt_tokens: number | null; completion_tokens: number | null } | null;
}

export interface DocumentStatus {
  file_name: string;
  status: string; // QUEUED | TRANSLATING | TRANSLATED | FAILED_TRANSLATION
  target_language: string | null;
  source_language: string | null;
  started_at: string | null;
  ended_at: string | null;
  error: string | null;
}

export interface ProcessingDocument extends DocumentStatus {
  elapsed_seconds: number | null;
}

export interface PipelineStatus {
  job_id: number | null;
  active: boolean;
  started_at_ms: number | null;
  elapsed_seconds: number | null;
}

export interface ProcessingStatus {
  user: string;
  pipeline: PipelineStatus;
  documents: ProcessingDocument[];
  warehouse_configured: boolean;
}

async function j<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText}${body ? `: ${body}` : ""}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  config: () => fetch("/api/config").then(j<AppConfig>),

  settings: () => fetch("/api/settings").then(j<AppSettings>),

  saveSettings: (patch: SettingsPatch) =>
    fetch("/api/settings", {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(patch),
    }).then(j<AppSettings>),

  pairs: () => fetch("/api/pairs").then(j<PairSummary[]>),

  pair: (id: string) => fetch(`/api/pairs/${encodeURIComponent(id)}`).then(j<PairDetail>),

  // HTML preview for one side ("original" | "translated"). Returns raw HTML.
  previewUrl: (id: string, side: "original" | "translated") =>
    `/api/pairs/${encodeURIComponent(id)}/preview/${side}`,

  preview: (id: string, side: "original" | "translated") =>
    fetch(api.previewUrl(id, side)).then((r) => r.text()),

  setStatus: (id: string, idx: number, status: ParaStatus) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/paragraphs/${idx}/status`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ status }),
    }).then(j<Paragraph>),

  setComment: (id: string, idx: number, comment: string) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/paragraphs/${idx}/comment`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ comment }),
    }).then(j<Paragraph>),

  setEdit: (id: string, idx: number, edited_text: string | null) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/paragraphs/${idx}/edit`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ edited_text }),
    }).then(j<Paragraph>),

  certifyAll: (id: string) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/certify-all`, { method: "POST" }).then(
      j<{ certified: number }>
    ),

  certifyPage: (id: string, page: number) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/certify-page`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ page }),
    }).then(j<{ certified: number; page: number }>),

  upload: (
    file: File,
    targetLanguage: string,
    promptId: number,
    onConflict: "rename" | "replace" = "rename"
  ) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("target_language", targetLanguage);
    fd.append("prompt_id", String(promptId));
    fd.append("on_conflict", onConflict);
    return fetch("/api/upload", { method: "POST", body: fd }).then(
      j<{
        ok: boolean;
        name: string;
        message: string;
        target_language: string;
        renamed_from: string | null;
        prompt_id: number;
        prompt_name: string;
      }>
    );
  },

  documents: () =>
    fetch("/api/documents").then(j<{ documents: DocumentStatus[]; warehouse_configured: boolean }>),

  processingStatus: () => fetch("/api/processing-status").then(j<ProcessingStatus>),

  publish: (id: string) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/publish`, { method: "POST" }).then(
      j<{ output_path: string; edits_applied: number; version: number }>
    ),

  // Same-origin GET (carries the app SSO cookie); the response is an attachment,
  // so navigating an anchor to it downloads the translated file with edits applied.
  translatedDownloadUrl: (id: string) =>
    `/api/pairs/${encodeURIComponent(id)}/download/translated`,

  // Admin-only: permanently remove a document (raw + translated + sidecars +
  // review state). Rejected server-side (409) for promoted/published pairs.
  deletePair: (id: string) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}`, { method: "DELETE" }).then(
      j<{ pair_id: string; files_deleted: string[]; state_rows: Record<string, number> }>
    ),

  // Re-translate a pair with a different Instruction (prompt), in place. Resets
  // the document's review state; open to reviewers.
  retranslate: (id: string, promptId: number) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/retranslate`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ prompt_id: promptId }),
    }).then(j<{ ok: boolean; kind: string; message: string }>),

  promote: (id: string) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/promote`, { method: "POST" }).then(
      j<{ ok: boolean; delta_synced: boolean; message: string }>
    ),

  audit: (id: string) =>
    fetch(`/api/pairs/${encodeURIComponent(id)}/audit`).then(j<AuditEvent[]>),

  glossary: (opts?: { source?: string; approved?: boolean; list_name?: string }) => {
    const q = new URLSearchParams();
    if (opts?.source) q.set("source", opts.source);
    if (opts?.approved !== undefined) q.set("approved", String(opts.approved));
    if (opts?.list_name) q.set("list_name", opts.list_name);
    const qs = q.toString();
    return fetch(`/api/glossary${qs ? `?${qs}` : ""}`).then(j<GlossaryEntry[]>);
  },

  glossaryLists: () =>
    fetch("/api/glossary/lists").then(
      j<{ lists: GlossaryList[]; conflict_count: number }>
    ),

  // `synced` reflects whether the change was pushed to the Delta mirror the
  // translation job reads (auto-sync on approval; false if the warehouse was down).
  approveGlossary: (id: number, approved: boolean) =>
    fetch(`/api/glossary/${id}/approve`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ approved }),
    }).then(j<GlossaryEntry & { synced?: boolean }>),

  // Approve/unapprove many at once — by explicit ids or a whole list.
  approveGlossaryBatch: (opts: { approved: boolean; entry_ids?: number[]; list_name?: string }) =>
    fetch("/api/glossary/approve-batch", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(opts),
    }).then(j<{ updated: number; synced?: boolean }>),

  deleteGlossaryList: (name: string) =>
    fetch(`/api/glossary/lists/${encodeURIComponent(name)}`, { method: "DELETE" }).then(
      j<{ deleted: number }>
    ),

  renameGlossaryList: (name: string, newName: string) =>
    fetch(`/api/glossary/lists/${encodeURIComponent(name)}/rename`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ new_name: newName }),
    }).then(j<{ renamed: number }>),

  importGlossary: (file: File, listName?: string) => {
    const fd = new FormData();
    fd.append("file", file);
    if (listName) fd.append("list_name", listName);
    return fetch("/api/glossary/import", { method: "POST", body: fd }).then(
      j<{ imported: number; list_name: string }>
    );
  },

  mineGlossary: () =>
    fetch("/api/glossary/mine", { method: "POST" }).then(j<{ mined: number }>),

  syncGlossary: () =>
    fetch("/api/glossary/sync-delta", { method: "POST" }).then(
      j<{ rows: number; skipped: boolean }>
    ),

  // ---- Translation prompts ("Instructions") ----
  prompts: () => fetch("/api/prompts").then(j<Prompt[]>),

  promptTemplate: () => fetch("/api/prompts/template").then(j<{ body: string }>),

  createPrompt: (data: { name: string; body: string; description?: string | null }) =>
    fetch("/api/prompts", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(data),
    }).then(j<Prompt>),

  updatePrompt: (id: number, data: { name: string; body: string; description?: string | null }) =>
    fetch(`/api/prompts/${id}`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(data),
    }).then(j<Prompt>),

  deletePrompt: (id: number) =>
    fetch(`/api/prompts/${id}`, { method: "DELETE" }).then(j<{ ok: boolean }>),

  clonePrompt: (id: number, name?: string) =>
    fetch(`/api/prompts/${id}/clone`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ name: name ?? null }),
    }).then(j<Prompt>),

  // Prompt playground: translate one pasted paragraph with a chosen/edited prompt.
  // `prompt_body` (ad-hoc/edited) wins over `prompt_id` server-side.
  playground: (data: {
    source_text: string;
    target_lang: string;
    source_lang?: string | null;
    prompt_id?: number | null;
    prompt_body?: string | null;
  }) =>
    fetch("/api/playground", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(data),
    }).then(j<PlaygroundResult>),
};
