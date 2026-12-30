export type RuntimeMode = "desktop" | "web";

export interface BootstrapConfig {
  mode: RuntimeMode;
  baseUrl: string;
  version: string;
  csrfToken?: string;
  adminToken?: string;
  instanceId?: string;
  fp?: string;
  remoteAuthMode?: boolean;
  authUsername?: string;
  authMethod?: "password" | "token" | "local";
}

export interface VaultCapabilities {
  kind: "local" | "remote";
  can_xray: boolean;
  can_shadow_diff: boolean;
  can_edit_synonyms: boolean;
  can_edit_memory: boolean;
  can_sync: boolean;
  can_watch: boolean;
  can_rename: boolean;
}

export interface FolderTreeNode {
  name: string;
  prefix: string;
  mounted?: boolean;
  mount_path?: string;
  available?: boolean;
  children: { name: string; prefix: string }[];
}

export interface SourceMountInfo {
  name: string;
  path: string;
  available: boolean;
}

export interface DomainProfile {
  domain: string;
  entity_hints: string[];
  query_tips: string;
  source?: "auto" | "manual" | string;
  locked?: boolean;
  fingerprint?: string;
  top_dirs_at_gen?: string[];
  doc_count_at_gen?: number;
  wiki_count_at_gen?: number;
  updated_at?: string;
}

export interface LlmProviderPreset {
  id: string;
  label: string;
  protocol: "openai" | "anthropic" | string;
  base_url: string;
  model: string;
}

export interface LlmCompilerStatus {
  provider: string;
  protocol: "openai" | "anthropic" | string;
  base_url: string;
  model: string;
  has_api_key: boolean;
  key_optional?: boolean;
  api_key_masked: string;
  key_source: "saved" | "env" | "local" | "none" | string;
  ready: boolean;
  auto_compile_on_sync: boolean;
  max_items_per_run: number;
  workers?: number;
  max_tokens?: number;
  disable_thinking?: boolean;
  skip_csv?: boolean;
  project_rollup?: boolean;
  supports_vision?: boolean;
  vlm_mode?: "reuse_main" | "custom" | "env" | "none" | string;
  vlm_ready?: boolean;
  vlm_protocol?: string;
  vlm_base_url?: string;
  vlm_model?: string;
  has_vlm_api_key?: boolean;
  vlm_api_key_masked?: string;
  vlm_key_optional?: boolean;
  ocr_http_url?: string;
  ocr_cmd?: string;
  ocr_ready?: boolean;
  asr_cmd?: string;
  asr_ready?: boolean;
  presets: LlmProviderPreset[];
}

export interface CompileJobProgress {
  phase: string;
  done: number;
  total: number;
  pending_total?: number;
  batch_limit?: number;
  current?: string;
  compiled_count?: number;
  refreshed_count?: number;
  failed_count?: number;
  synced?: number;
  processed?: number;
}

export interface AsyncJobRecord {
  job_id: string;
  kind?: "sync" | "compile" | string;
  vault_id: string;
  status: "running" | "done" | "failed" | "skipped" | "cancelled";
  started_at?: string;
  finished_at?: string;
  progress?: CompileJobProgress;
  result?: Record<string, unknown>;
  error?: string;
}

export interface VaultInfo {
  id: string;
  kind: "local" | "remote";
  storage_mode?: "managed" | "in_place" | "remote";
  capabilities: VaultCapabilities;
  name: string;
  layout: string;
  path: string;
  workspace_path?: string;
  sources_path?: string;
  source_available?: boolean;
  source_mounts?: SourceMountInfo[];
  ready: boolean;
  exists: boolean;
  hydrating?: boolean;
  watching?: boolean;
  docs: number;
  source_bytes?: number;
  workspace_bytes?: number;
  pages?: number;
  sections: number;
  wiki_docs: number;
  wiki_sections?: number;
  uncompiled_count?: number;
  stale_count?: number;
  unsynced_count?: number;
  unsynced_sample?: string[];
  enrich_pending_count?: number;
  enrich_profile?: string;
  cluster_count?: number;
  compile_job?: AsyncJobRecord;
  sync_job?: AsyncJobRecord;
  active_memory_notes: number;
  generation_id: string;
  generated_at?: string;
  added_at?: string;
  created_at?: string;
  updated_at?: string;
  sources_dir?: string;
  wiki_dir?: string;
  notes_dir?: string;
  domain_profile?: DomainProfile;
  source_prefixes?: string[];
  folder_tree?: FolderTreeNode[];
  sample_sources?: string[];
  // Remote fields
  remote_vault_id?: string;
  gateway_url?: string;
  mcp_url?: string;
  token_masked?: string;
  has_token?: boolean;
  remote_uid?: string;
  remote_groups?: string[];
  online_error?: string;
  probe_pending?: boolean;
  disconnected?: boolean;
  disconnected_at?: string;
  access_revoked?: boolean;
  access_revoked_at?: string;
  access_revoked_reason?: string;
  instance_id?: string;
  remote_host?: string;
  sensitive?: boolean;
  llm_egress?: LlmEgressPolicy | "undeclared";
  manual_description?: string;
  source_type?: "local" | "ima" | "nas" | "svn" | "feishu" | "dingtalk_wiki" | "dingtalk_minutes" | "dingtalk_chat" | string;
  ima_kb_id?: string;
  ima_last_synced_at?: string;
  ima_stub_count?: number;
  ima_stub_items?: ImaStubItem[];
  nas_connection_id?: string;
  nas_remote_path?: string;
  nas_protocol?: string;
  nas_last_synced_at?: string;
  svn_connection_id?: string;
  svn_remote_path?: string;
  svn_revision?: string;
  svn_last_synced_at?: string;
  feishu_connection_id?: string;
  feishu_space_id?: string;
  feishu_node_token?: string;
  feishu_last_synced_at?: string;
  feishu_stub_count?: number;
  dingtalk_target_id?: string;
  dingtalk_last_synced_at?: string;
  dingtalk_stub_count?: number;
  dingtalk_pending_count?: number;
}

export type LlmEgressPolicy = "" | "allow" | "only_local" | "forbid";

export interface TokenRecord {
  id: string;
  label: string;
  uid: string;
  token_preview: string;
  groups: string[];
  allowed_vaults: string[];
  disabled: boolean;
  created_at: string;
  expires_at?: string;
  expired?: boolean;
  /** True when the console still holds this key's raw secret and can copy it in one click. */
  copyable?: boolean;
  llm_egress_policy?: LlmEgressPolicy;
}

export interface IpAccessPolicy {
  mode: "blocklist" | "allowlist";
  allowed_ips: string[];
  blocked_ips: string[];
}

export interface IpClientRecord {
  ip: string;
  first_seen_ts: string;
  first_seen_epoch: number;
  last_seen_ts: string;
  last_seen_epoch: number;
  request_count: number;
  blocked_count: number;
  last_uid: string;
  last_vault_id: string;
  last_client: string;
  last_path: string;
  last_status: string;
  is_loopback: boolean;
  is_current: boolean;
  effective_status: "allowed" | "blocked" | "pending";
  in_allowed_list: boolean;
  in_blocked_list: boolean;
}

export interface IpAccessResponse {
  policy: IpAccessPolicy;
  clients: IpClientRecord[];
  current_client_ip: string;
}

export interface AclRule {
  allow: string[];
  deny: string[];
}

/** Custom user group -> fixed allowed_vaults map. `all` and `reader` are built-in and never listed here. */
export type GroupVaultMap = Record<string, string[]>;

export type ClientMcpTopology = "hub" | "legacy";

export interface ClientInfo {
  id: string;
  name: string;
  vendor: string;
  category?: "ide" | "cli" | "desktop" | string;
  format: string;
  description: string;
  installed: boolean;
  detected_via?: string[];
  config_path: string;
  config_exists: boolean;
  configured_servers: Record<string, {
    server_name: string;
    mode: string;
    command?: string;
    args?: string[];
    url?: string;
    vault_path?: string;
  }>;
  wctx_server_count?: number;
  other_mcp_count?: number;
  sync_status: "idle" | "synced" | "partial" | "unconfigured";
  matched_count: number;
  total_vaults: number;
  hub_configured?: boolean;
  memory_configured?: boolean;
  triggers_supported?: boolean;
  triggers_configured?: boolean;
  trigger_items?: string[];
  command_ok?: boolean;
  command_issues?: string[];
}

export interface GatewayEndpointCandidate {
  url: string;
  ip: string;
  kind: "lan" | "tailscale" | "public" | "other" | string;
  label: string;
  iface?: string;
}

export interface LanGatewayStatus {
  running: boolean;
  mode: "embedded" | "external" | "stopped";
  bind_host: string;
  port: number;
  lan_ips: string[];
  lan_urls: string[];
  endpoint_candidates?: GatewayEndpointCandidate[];
  recommended_url: string;
  has_tokens: boolean;
  active_token_count: number;
  local_vault_count: number;
  port_conflict?: string;
  instance_id?: string;
  fp?: string;
}

export interface McpEngineStatus {
  engine_version: string;
  last_synced_engine_version: string;
  needs_client_reload: boolean;
  stale_process_count: number;
  stale_processes?: { pid: number; started_at: string; command: string }[];
  auto_reloaded_clients?: string[];
}

export interface OverviewResponse {
  version: string;
  config_dir: string;
  vaults_dir?: string;
  tokens_file: string;
  gateway_base_url: string;
  lan_gateway: LanGatewayStatus;
  llm_compiler?: LlmCompilerStatus;
  memory_mcp_enabled?: boolean;
  client_mcp_topology?: ClientMcpTopology;
  mcp_engine_status?: McpEngineStatus;
  wctx_command: string;
  vaults: VaultInfo[];
  tokens: TokenRecord[];
  acl: Record<string, AclRule>;
  group_vaults?: GroupVaultMap;
  ip_policy?: IpAccessPolicy;
  clients: ClientInfo[];
}

export interface DoctorResponse {
  version: string;
  platform: string;
  python: { version: string; executable: string; ok: boolean };
  wctx_cli: { command: string; base_args: string[]; in_path: boolean; which: string };
  tools: {
    pdftotext: { available: boolean; path: string; install_hint: string };
    pdftoppm: { available: boolean; path: string; install_hint: string };
    tailscale?: { available: boolean; path: string };
    ocr_cmd_configured: boolean;
    asr_cmd_configured: boolean;
    vlm_key_configured: boolean;
  };
  ports: { ui_port: number; ui_listening: boolean; gateway_port: number; gateway_listening: boolean };
  checks: { id: string; label: string; ok: boolean; level: "ok" | "warn" | "error" | "info"; detail: string; fix: string }[];
}

export interface LogInvocation {
  id: number;
  ts: string;
  ts_epoch: number;
  client: string;
  mode: string;
  principal_uid: string;
  client_ip?: string;
  vault_id: string;
  tool: string;
  query: string;
  route: string;
  elapsed_ms: number;
  wiki_count: number;
  primary_count: number;
  memory_count: number;
  acl_filtered_count: number;
  missing_concepts: string[];
  hit_sources: string[];
  is_error: boolean;
  error_text: string;
}

export interface LogStatsResponse {
  hours: number;
  total_calls: number;
  stdio_calls?: number;
  http_calls?: number;
  acl_blocked_calls?: number;
  error_count: number;
  error_rate: number;
  zero_hit_count: number;
  p50_ms: number;
  p95_ms: number;
  by_client: { client: string; count: number }[];
  by_vault: { vault_id: string; count: number }[];
  by_tool: { tool: string; count: number }[];
  top_missing_concepts: { term: string; count: number; vaults: string[] }[];
  hourly: {
    hour_offset: number;
    count: number;
    stdio?: number;
    http?: number;
    acl_blocked?: number;
    p50_ms?: number;
  }[];
}

export interface MemoryItem {
  note_id: string;
  kind: string;
  scope?: string;
  project?: string;
  agent?: string;
  status: "active" | "superseded" | "consolidated" | "archived";
  pinned?: boolean;
  importance?: number;
  author: string;
  created_at: string;
  updated_at?: string;
  expires_at?: string;
  supersedes?: string;
  superseded_by?: string;
  consolidated_into?: string;
  why?: string;
  triggers?: string[];
  entities?: string[];
  related_sources: string[];
  tags: string[];
  text: string;
  access_count?: number;
  proof_count?: number;
  evolution?: string[];
  occurred_start?: string;
  occurred_end?: string;
  file: string;
}

export interface MemoryPortraitInfo {
  exists: boolean;
  path: string;
  content: string;
  summary: string;
  updated_at: string;
  manifest?: Record<string, unknown> | null;
}

export interface MemoryPortraitReport extends MemoryPortraitInfo {
  dry_run?: boolean;
  noop?: boolean;
  skipped?: boolean;
  reason?: string;
  cas_conflict?: boolean;
  byte_identical?: boolean;
  wrote_portrait?: boolean;
  wrote_state?: boolean;
  portrait_path?: string;
  summary_chars?: number;
  confirmed_count?: number;
  evidence_ids?: string[];
  deferred_ids?: string[];
  unaddressed_ids?: string[];
  warnings?: string[];
}

export interface MemoryCoreInfo {
  memory_mcp_enabled: boolean;
  memory_root: string;
  active_count: number;
  core_markdown: string;
}

export interface MemoryLintReport {
  vault_id: string;
  vault_name: string;
  total_indexed: number;
  active_count: number;
  expired_archived: string[];
  thin_triggers_count: number;
  duplicate_clusters: { scope: string; project: string; ids: string[]; preview: string[] }[];
  dangling_sources: { id: string; missing_sources: string[] }[];
  stale_episodes: { id: string; created_at: string; text: string }[];
  open_conflicts_count?: number;
  projects?: {
    dormant_days: number;
    active_count: number;
    dormant_count: number;
    archived_count: number;
    newly_dormant: string[];
  };
  core_path: string;
}

export interface MemoryProjectInfo {
  project: string;
  display_name: string;
  status: "active" | "dormant" | "archived";
  stored_status: "active" | "dormant" | "archived";
  reason: string;
  known_paths: string[];
  existing_paths: string[];
  last_active_at: string;
  status_updated_at: string;
  dormant_days: number;
  active_notes: number;
  total_notes: number;
}

export interface MemoryConflictNotePreview {
  id: string;
  kind: string;
  scope: string;
  project: string;
  status: string;
  pinned: boolean;
  trust_tier: number;
  text: string;
  updated_at: string;
}

export interface MemoryConflictRecord {
  conflict_id: string;
  status: string;
  effective_status?: string;
  new_id: string;
  old_id: string;
  scope: string;
  project: string;
  relation: string;
  confidence: number;
  reason: string;
  blocked_reason: string;
  created_at: string;
  resolved_at: string;
  decision: string;
  resolution_reason: string;
  new_note?: MemoryConflictNotePreview;
  old_note?: MemoryConflictNotePreview;
}

export interface MemoryDreamReport {
  dry_run: boolean;
  processed_notes: number;
  buckets: number;
  enriched: { id: string; bucket: string; added_triggers: string[]; added_entities: string[] }[];
  merged: { bucket: string; new_id?: string; source_ids: string[]; merged_text: string }[];
  superseded_ids: string[];
  conflicts: { bucket: string; ids: string[]; summary: string; suggested_keep_id: string }[];
  errors: string[];
  noop?: boolean;
}

export interface MemoryAutofillResult {
  kind: string;
  triggers: string[];
  why: string;
  tags: string[];
  entities: string[];
  pinned: boolean;
}

export interface NetworkDiscoveryResponse {
  self_instance_id: string;
  self_fp: string;
  lan_ips: string[];
  tailscale: {
    available: boolean;
    tool_path: string;
    self_ips: string[];
    peers: { hostname: string; dns_name: string; tailscale_ips: string[]; os: string; online: boolean }[];
    note: string;
  };
  lan_peers: {
    instance_id: string;
    fp: string;
    host: string;
    ip: string;
    gateway_port: number;
    url: string;
    version: string;
    channel: string;
  }[];
  paired_nodes: {
    instance_id: string;
    host: string;
    fp: string;
    urls: string[];
    active_url: string;
    latency_ms: number;
    last_seen_at: string;
  }[];
}

export interface AssistantVaultAuth {
  kind?: "local" | "remote";
  name?: string;
  enabled: boolean;
  authorized: boolean;
  needs_reconfirm: boolean;
  sensitive: boolean;
  llm_egress?: LlmEgressPolicy | "undeclared";
  domain_profile?: DomainProfile;
  manual_description?: string;
  supports_search?: boolean;
  supports_visual?: boolean;
  remote_visual_allowed?: boolean;
  undeclared_confirmed?: boolean;
  needs_undeclared_confirm?: boolean;
  online?: boolean;
  online_error?: string;
  probe_pending?: boolean;
  disconnected?: boolean;
  access_revoked?: boolean;
  boot_eligible?: boolean;
  blocked_reason: string;
  authorized_base_url: string;
  authorized_model: string;
}

export interface AssistantConfigResponse {
  enabled: boolean;
  llm_ready: boolean;
  llm_mode?: "inherit" | "custom";
  provider: string;
  protocol: string;
  base_url: string;
  model: string;
  max_tokens?: number;
  disable_thinking?: boolean;
  has_api_key?: boolean;
  has_dedicated_api_key?: boolean;
  api_key_masked?: string;
  key_source?: string;
  key_optional?: boolean;
  is_local_llm: boolean;
  tool_support_degraded?: boolean;
  remote_probe_skipped?: boolean;
  supports_vision?: boolean;
  vlm_mode?: "inherit_compiler" | "reuse_main" | "custom" | "disabled" | string;
  vlm_ready?: boolean;
  visual_ready_for_session?: boolean;
  vlm_protocol?: string;
  vlm_base_url?: string;
  vlm_model?: string;
  has_vlm_api_key?: boolean;
  vlm_api_key_masked?: string;
  vlm_key_optional?: boolean;
  vaults: Record<string, AssistantVaultAuth>;
}

export interface AssistantCitation {
  n: number;
  layer: "memory" | "wiki" | "primary";
  idx: number;
  source: string;
}

export interface AssistantDoneMeta {
  elapsed_ms: number;
  channel: string;
  chars: number;
  truncated?: boolean;
  llm_called?: boolean;
}

export interface AssistantTurn {
  id: string;
  question: string;
  answer: string;
  citations: AssistantCitation[];
  thinking?: boolean;
  streaming?: boolean;
  error?: string;
  meta?: AssistantDoneMeta;
}

export interface AgentCitation {
  n: number;
  vault_id: string;
  vault_name: string;
  layer: "memory" | "wiki" | "primary" | string;
  source: string;
  line_start?: number | null;
  line_end?: number | null;
  page_num?: number | null;
  note_id?: string;
  heading?: string;
  snippet?: string;
  errata_pins?: { note_id?: string; text: string }[];
  visual_assets?: string[];
  origin_sources?: string[];
}

export interface AgentToolStep {
  round?: number;
  id?: string;
  tool?: string;
  vault?: string;
  args?: Record<string, unknown>;
  status: string;
  hits?: number;
  note?: string;
  error?: string;
  reason?: string;
}

export interface ResearchPlanSubQuestion {
  query: string;
  focus_terms?: string[];
}

export interface ResearchPlan {
  title: string;
  outline: string[];
  sub_questions: ResearchPlanSubQuestion[];
}

export interface ResearchPlanResponse extends ResearchPlan {
  vault_ids: string[];
  excluded_vaults: { id: string; name: string; error: string }[];
  incognito: boolean;
}

export interface VisualCandidate {
  vault_id: string;
  vault_name?: string;
  source: string;
  asset?: string;
  page_num?: number | null;
  citation_n?: number | null;
  heading?: string;
}

export interface WorkspaceBlock {
  block_id: string;
  type: string;
  text: string;
  level?: number;
  title?: string;
  rows?: (string | number | boolean | null)[][];
  meta?: Record<string, unknown>;
}

export interface WorkspaceDiffHunk {
  hunk_id: string;
  op: "replace" | "delete" | "insert" | string;
  block_id: string;
  anchor_block_id?: string | null;
  index?: number;
  before?: WorkspaceBlock | null;
  after?: WorkspaceBlock | null;
  status: "pending" | "accepted" | "rejected" | string;
}

export interface WorkspaceArtifactInfo {
  aid: string;
  ext: "docx" | "xlsx" | "pptx" | "md" | "pdf" | string;
  rev?: number;
  bytes?: number;
  updated_at?: string;
  title?: string;
  filename?: string;
}

export interface WorkspaceSnapshotInfo {
  rev: number;
  title?: string;
  updated_at?: string;
  restored_from_rev?: number;
}

export interface WorkspaceState {
  status?: string;
  ws_id: string;
  conv_id?: string | null;
  ephemeral: boolean;
  rev: number;
  title: string;
  doc_type?: string;
  blocks: WorkspaceBlock[];
  pending_hunks: WorkspaceDiffHunk[];
  artifacts: WorkspaceArtifactInfo[];
  snapshots: (WorkspaceSnapshotInfo | number)[];
  updated_at?: string;
}

export interface OfficeDocxRun {
  run_idx: number;
  text: string;
  bold?: boolean;
  italic?: boolean;
  color?: string | null;
}

export interface OfficeDocxOutlineItem {
  level: number;
  text: string;
  para_idx: number;
  para_id?: string;
  style?: string;
}

export interface OfficeDocxParagraph {
  para_idx: number;
  para_id?: string;
  style?: string;
  is_heading?: boolean;
  level?: number;
  text: string;
  runs?: OfficeDocxRun[];
}

export interface OfficeXlsxSheet {
  name: string;
  sheet_index: number;
  headers: string[];
  rows: (string | number | boolean | null)[][];
  row_count: number;
  total_row_count?: number;
  truncated?: boolean;
  merges?: string[];
  formulas?: {
    cell: string;
    row: number;
    col: number;
    formula: string;
    cached_value?: unknown;
  }[];
  formula_cells?: Record<string, string>;
  has_formulas?: boolean;
}

export interface OfficePptxSlide {
  slide_idx: number;
  slide_number: number;
  title: string;
  text_boxes: {
    shape_idx: number;
    is_title?: boolean;
    paragraphs: {
      para_idx: number;
      para_id?: string;
      text: string;
      runs?: OfficeDocxRun[];
    }[];
  }[];
  tables?: string[][][];
  notes?: string;
}

export interface OfficeInspectResult {
  format: "docx" | "xlsx" | "pptx" | string;
  file_name?: string;
  outline?: OfficeDocxOutlineItem[];
  paragraphs?: OfficeDocxParagraph[];
  paragraph_count?: number;
  tables?: { table_idx: number; rows: string[][] }[];
  table_count?: number;
  media?: unknown[];
  sheet_count?: number;
  sheets?: OfficeXlsxSheet[];
  slide_count?: number;
  slides?: OfficePptxSlide[];
}

export interface OfficePreviewResponse {
  status: string;
  kind?: "docx" | "xlsx" | "pptx" | string;
  aid?: string;
  rev?: number;
  inspect?: OfficeInspectResult | null;
  preview_urls?: string[];
  page_count?: number;
  fallback_reason?: string;
  message?: string;
  degraded?: boolean;
}

export interface AgentArtifactEvent {
  kind?: string;
  ws_id?: string;
  rev?: number;
  title?: string;
  content?: string;
  blocks?: WorkspaceBlock[];
  aid?: string;
  artifact_id?: string;
  ext?: string;
  status?: string;
  forced_reason?: string;
}

export interface SelectionRewriteRequest {
  block_id: string;
  quote: string;
  instruction: string;
}

export interface AgentTurn {
  id: string;
  turn_id?: string;
  mode?: "fast" | "deep_research";
  question: string;
  answer: string;
  citations: AgentCitation[];
  toolSteps: AgentToolStep[];
  visual_candidates?: VisualCandidate[];
  retrieval_mode?: string;
  degraded_reason?: string;
  thinking?: boolean;
  streaming?: boolean;
  error?: string;
  error_code?: string;
  excluded_vaults?: { id: string; name: string; error: string }[];
  meta?: AssistantDoneMeta & {
    retrieval_mode?: string;
    degraded_reason?: string;
    rounds?: number;
    tool_calls?: number;
    conv_id?: string;
    turn_id?: string;
    incognito?: boolean;
    ephemeral_ws_id?: string;
    workspace_id?: string;
    workspace_rev?: number;
    visual_candidates?: VisualCandidate[];
    artifact?: AgentArtifactEvent;
    excluded_vaults?: { id: string; name: string; error: string }[];
    evidence_truncated?: boolean;
    evidence_kept_count?: number;
    research_plan?: {
      title?: string;
      outline?: string[];
      sub_questions?: string[];
    };
  };
}

export interface ImportUrlResultItem {
  url: string;
  normalized_url?: string;
  url_hash?: string;
  status: "imported" | "skipped_duplicate" | "error";
  title?: string;
  rel_path?: string;
  chars?: number;
  reason?: string;
  error?: string;
}

export interface ImportUrlResponse {
  ok: boolean;
  vault_id: string;
  imported_count: number;
  skipped_count: number;
  error_count: number;
  target_folder: string;
  items: ImportUrlResultItem[];
}

export interface ImportContentResponse {
  ok: boolean;
  vault_id: string;
  status: "imported" | "skipped_duplicate" | string;
  imported_count: number;
  skipped_count: number;
  title: string;
  rel_path: string;
  target_folder: string;
  content_format: "html" | "markdown" | string;
  content_hash: string;
  source_url_hash?: string;
  normalized_url?: string;
  chars?: number;
  reason?: string;
}

export interface AgentConversationSummary {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  model_signature: { base_url: string; model: string };
  vault_ids: string[];
  turn_count: number;
  last_status: string;
}

export interface AgentConversationDetail {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  model_signature: { base_url: string; model: string };
  vault_ids: string[];
  is_sensitive: boolean;
  turns: {
    turn_id: string;
    question: string;
    answer: string;
    status: string;
    retrieval_mode?: string;
    tool_trace?: AgentToolStep[];
    citations?: AgentCitation[];
    error?: string;
    elapsed_ms?: number;
  }[];
}

export interface CitationReadResponse {
  status: "ok" | "unauthorized" | "blocked" | "offline" | "not_found" | "invalid";
  vault_id?: string;
  source?: string;
  mode?: "lines" | "outline";
  start_line?: number;
  end_line?: number;
  page_num?: number;
  content?: string;
  text?: string;
  truncated?: boolean;
  next_start?: number | null;
  sections?: { heading: string; line_start?: number; line_end?: number; page_num?: number }[];
  errata_pins?: { note_id?: string; text: string }[];
  total_lines?: number | null;
  total_pages?: number | null;
  resolved_page_num?: number | null;
  highlight_start?: number | null;
  highlight_end?: number | null;
  has_original_file?: boolean;
  source_file_kind?: "pdf" | "image" | "markdown" | "text" | "office" | "axure" | "other" | string;
  source_file_name?: string;
  origin_sources?: string[];
  can_open_native?: boolean;
  pdftoppm_available?: boolean;
  is_remote?: boolean;
  error?: string;
}

export interface RpSitemapNode {
  page_id: string;
  page_idx: number | null;
  title: string;
  children: RpSitemapNode[];
}

export interface RpDynamicPanelState {
  idx: number;
  id: string;
  name: string;
}

export interface RpDynamicPanelInfo {
  id: string;
  name: string;
  states: RpDynamicPanelState[];
}

export interface RpLinkItem {
  kind: "page" | "url";
  target_page_idx?: number;
  url?: string;
  label?: string;
}

export interface RpLinkHotspot extends RpLinkItem {
  x: number;
  y: number;
  w: number;
  h: number;
  nx: number;
  ny: number;
  nw: number;
  nh: number;
}

export interface RpPageSummary {
  page_idx: number;
  page_id: string;
  title: string;
  trail: string[];
  bounds: { x: number; y: number; w: number; h: number };
  dynamic_panels: RpDynamicPanelInfo[];
  annotations: string[];
  links: RpLinkItem[];
  link_hotspots: RpLinkHotspot[];
  widget_count: number;
}

export interface RpPreviewResponse {
  status: string;
  kind?: string;
  file_name?: string;
  title?: string;
  container?: string;
  axure_version?: string;
  page_count?: number;
  sitemap?: RpSitemapNode[];
  pages?: RpPageSummary[];
  warnings?: string[];
  error?: string;
}

export interface WorkbenchJumpPayload {
  nonce: number;
  vaultId: string;
  query: string;
  source: string;
  lineStart: number | null;
  lineEnd: number | null;
  pageNum: number | null;
}

export interface ImaStubItem {
  media_id: string;
  title: string;
  rel_path: string;
}

export interface ImaKbItem {
  kb_id: string;
  name: string;
  description?: string;
  knowledge_count: number;
  is_shared?: boolean;
  connected_vault_id?: string;
}

export interface ImaStatusResponse {
  connected?: boolean;
  has_credentials: boolean;
  client_id_masked?: string;
  api_key_masked?: string;
  updated_at?: string;
  vaults?: {
    vault_id: string;
    name: string;
    ima_kb_id: string;
    last_synced_at?: string;
  }[];
  kbs?: ImaKbItem[];
}

export interface DingTalkProfile {
  profile: string;
  corp_id: string;
  corp_name: string;
  user_id: string;
  user_name: string;
  is_current: boolean;
  is_org_current: boolean;
  token_valid: boolean;
  region: string;
}

export type DingTalkTab = "account" | "wiki" | "minutes" | "chat";

export type DingTalkPrivacyMode = "off" | "only_local" | "forbid";

export interface DingTalkConnectedVault {
  vault_id: string;
  name: string;
  source_type: "dingtalk_wiki" | "dingtalk_minutes" | "dingtalk_chat" | string;
  target_id: string;
  last_synced_at?: string;
  lookback_days?: number;
  dm_skipped_count?: number;
  fetch_mode?: string;
  last_partial_at?: string;
  redaction_state?: string;
  sensitive?: boolean;
  llm_egress?: LlmEgressPolicy | string;
  last_status?: string;
  sync_status?: string;
  error?: string;
}

export interface DingTalkGroupItem {
  conversation_id: string;
  name: string;
  member_count?: number;
  conversation_type?: string;
}

export interface DingTalkGroupsResponse {
  groups: DingTalkGroupItem[];
  complete: boolean;
}

export interface DingTalkConnectFilter {
  scope?: "mine" | "shared" | "all";
  days?: number;
  tag_id?: string;
  chat_scope_mode?: "allowlist" | "all_groups";
  conversation_ids?: string[];
}

export interface DingTalkConnectPayload {
  source_type: "dingtalk_wiki" | "dingtalk_minutes" | "dingtalk_chat";
  target_id?: string;
  name?: string;
  filter?: DingTalkConnectFilter;
  sync_now?: boolean;
  async?: boolean;
  sensitive?: boolean;
  llm_egress?: LlmEgressPolicy;
}

export interface DingTalkPrivacyPayload {
  vault_id: string;
  sensitive?: boolean;
  llm_egress?: LlmEgressPolicy;
}

export interface DingTalkPrivacyResponse {
  ok: boolean;
  vault_id?: string;
  sensitive?: boolean;
  llm_egress?: LlmEgressPolicy | string;
  redaction_state?: string;
  redaction_epoch?: number;
  status?: DingTalkStatusResponse;
}

export type DingTalkSyncInterval = "off" | "1h" | "1d" | "1w" | "1m";

export interface DingTalkStatusResponse {
  bin_installed: boolean;
  bin_version: string;
  bin_path: string;
  authenticated: boolean;
  profiles: DingTalkProfile[];
  active_profile: string;
  active_corp_name?: string;
  active_user_name?: string;
  needs_profile_pick: boolean;
  connected_vaults: DingTalkConnectedVault[];
  is_remote_client: boolean;
  login_state: string;
  auto_sync_interval?: DingTalkSyncInterval;
  auto_sync_interval_sec?: number;
  auto_sync_last_run_at?: string;
  auto_sync_next_run_at?: string;
  auto_sync_running?: boolean;
  auto_sync_last_error?: string;
}

export interface DingTalkLoginStatusResponse {
  session_id: string;
  mode_used: "device" | "loopback" | string;
  mode_forced?: boolean;
  intl?: boolean;
  state: "IDLE" | "STARTING" | "WAITING_SCAN" | "PAT_PENDING" | "AUTHENTICATED" | "EXPIRED" | "CANCELLED" | "FAILED" | string;
  verification_uri: string;
  user_code: string;
  qr_svg_data_uri: string;
  pat_auth_uri?: string;
  pat_user_code?: string;
  pat_message?: string;
  pat_qr_svg_data_uri?: string;
  expires_at: number;
  profiles: DingTalkProfile[];
  needs_profile_pick: boolean;
  error?: string;
}

export interface DingTalkWikiSpace {
  workspace_id: string;
  name: string;
  space_type: string;
  description?: string;
}

export interface DingTalkMinutesPreviewResponse {
  count: number;
  complete: boolean;
  sample_items: {
    task_uuid: string;
    title: string;
    recorded_at: string;
    status: string;
  }[];
  tags: { tag_id: string; name: string }[];
}

export interface WebUpdateStatus {
  phase:
    | "idle"
    | "checking"
    | "available"
    | "downloading"
    | "installing"
    | "restarting"
    | "installed_restart_required"
    | "failed";
  current_version: string;
  target_version: string;
  downloaded: number;
  total: number;
  percent?: number | null;
  error?: string;
  can_restart?: boolean;
  message?: string;
}

export interface WebUpdateCheckResponse {
  supported: boolean;
  can_auto_install: boolean;
  can_restart: boolean;
  install_method: string;
  reason: string;
  manual_command: string;
  current_version: string;
  available: boolean;
  latest_version: string;
  date: string;
  notes: string;
  wheel_available: boolean;
  status: WebUpdateStatus;
}

export interface NasConnectionItem {
  id: string;
  name: string;
  protocol: "auto" | "synology" | "webdav" | string;
  base_url: string;
  username: string;
  has_password: boolean;
  password_masked: string;
  insecure_tls: boolean;
  vault_count: number;
  updated_at: string;
}

export interface NasConnectedVault {
  vault_id: string;
  name: string;
  connection_id: string;
  protocol: string;
  remote_path: string;
  last_synced_at: string;
}

export interface NasBrowseEntry {
  name: string;
  path: string;
  is_dir: boolean;
  size: number;
  mtime: string;
  etag?: string;
}

export interface NasStatusResponse {
  connections: NasConnectionItem[];
  connected_vaults: NasConnectedVault[];
}

export interface SvnConnectionItem {
  id: string;
  name: string;
  repo_url: string;
  username: string;
  has_password: boolean;
  password_masked: string;
  insecure_tls: boolean;
  last_revision: string;
  vault_count: number;
  updated_at: string;
}

export interface SvnConnectedVault {
  vault_id: string;
  name: string;
  connection_id: string;
  remote_path: string;
  revision: string;
  last_synced_at: string;
}

export interface SvnBrowseEntry {
  name: string;
  path: string;
  is_dir: boolean;
  size: number;
  mtime: string;
  etag?: string;
  rev: string;
}

export interface SvnStatusResponse {
  connections: SvnConnectionItem[];
  connected_vaults: SvnConnectedVault[];
}

export interface FeishuConnectionItem {
  id: string;
  name: string;
  domain: "feishu" | "lark" | string;
  app_id_masked: string;
  has_secret: boolean;
  has_user_auth: boolean;
  auth_mode: "user" | "tenant" | string;
  user_name: string;
  vault_count: number;
  updated_at: string;
}

export interface FeishuConnectedVault {
  vault_id: string;
  name: string;
  connection_id: string;
  space_id: string;
  node_token: string;
  last_synced_at: string;
}

export interface FeishuSpaceItem {
  space_id: string;
  name: string;
  description?: string;
  space_type?: string;
  visibility?: string;
}

export interface FeishuNodeItem {
  space_id: string;
  node_token: string;
  obj_token: string;
  obj_type: string;
  node_type?: string;
  parent_node_token?: string;
  title: string;
  has_child: boolean;
  obj_edit_time?: string;
  obj_create_time?: string;
}

export interface FeishuStatusResponse {
  connections: FeishuConnectionItem[];
  connected_vaults: FeishuConnectedVault[];
  redirect_uri?: string;
}

export interface FeishuQrLoginStatusResponse {
  session_id: string;
  mode: "full" | "user_only" | string;
  state:
    | "awaiting_app_scan"
    | "awaiting_user_scan"
    | "succeeded"
    | "failed"
    | "cancelled"
    | string;
  step: number;
  total_steps: number;
  domain: "feishu" | "lark" | string;
  verification_uri?: string;
  user_code?: string;
  qr_svg_data_uri?: string;
  connection_id?: string;
  user_name?: string;
  message?: string;
  error?: string;
  status?: FeishuStatusResponse;
}
