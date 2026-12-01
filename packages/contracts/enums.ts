// M02 enums.ts —— 自动生成，禁止手改（单一事实来源 enums.source.json）
// 同源产物：enums.ts / enums.py 值集合必须完全一致（I2，CI contracts:check 校验）

export type SessionState =
  | "DRAFT" | "RUNNING" | "PAUSED" | "AWAITING_INPUT" | "VALIDATING" | "COMPLETED" | "FAILED" | "CANCELLED";

export type BundleState =
  | "GENERATED" | "INSTALLED" | "DELETED";

export type GridSpec =
  | "2x1" | "1x2" | "2x2" | "2x3" | "2x4" | "3x2" | "4x2" | "4x3" | "4x4" | "5x3";

export type WidgetType =
  | "calendar" | "clock" | "alarm" | "task" | "custom";

export type AttachmentRole =
  | "visual_reference" | "content_extraction" | "data_source" | "style_reference" | "config" | "ignore";

export type Capability =
  | "date" | "timer" | "local_storage" | "static_data" | "theme" | "locale";

export type ModelTier =
  | "cheap" | "standard" | "frontier";

export type UserRole =
  | "user" | "curator";

export type AgentEventKind =
  | "run" | "plan" | "spec" | "attachment" | "routing" | "code" | "guard" | "validation" | "sandbox" | "artifact" | "cost" | "checkpoint" | "interrupted" | "notice" | "error" | "done" | "ask_user" | "reasoning";

export type ReasonCode =
  | "INPUT_INVALID" | "INTENT_OUT_OF_SCOPE" | "GUARD_INPUT_HIT" | "GUARD_OUTPUT_HIT" | "SPEC_CONFLICT" | "CAPABILITY_DENIED" | "CONTRACT_MISMATCH" | "COMPILE_FAILED" | "SANDBOX_TEST_FAILED" | "RETRY_EXHAUSTED" | "BUDGET_EXHAUSTED" | "SANDBOX_UNAVAILABLE" | "HUMAN_REQUIRED" | "MODEL_ERROR" | "SPEC_MISSING" | "CLARIFICATION_REQUIRED" | "CLARIFICATION_LIMIT" | "USER_CANCELLED";

export type QuestionKind =
  | "slot" | "intent" | "target" | "session_query" | "cancel" | "select_task" | "attachment_role" | "target_choice" | "continue_target" | "cancel_target" | "continue_limit";

export type IntentFamily =
  | "GENERATE_SINGLE" | "GENERATE_MULTI" | "MODIFY_SINGLE" | "MODIFY_MULTI" | "CONTINUE_SINGLE" | "CONTINUE_MULTI" | "CANCEL_TASK" | "SESSION_QUERY" | "OUT_OF_SCOPE" | "CLARIFY";

export type ParseLayer =
  | "KEYWORD" | "LOCAL_SLM" | "MAIN_LLM";

export type TraceNodeType =
  | "HTTP_ENTRY" | "INTERPRET" | "COMPLEXITY_ROUTE" | "KEYWORD_PARSE" | "DB_ENRICH" | "CLARIFY" | "LOCAL_PARSE" | "LOCAL_JUDGE" | "RETRY" | "MAIN_LLM_FALLBACK" | "PREPARE" | "RESOLVE_TARGET" | "DISPATCH" | "CALL_MODEL" | "LOAD_CAPABILITY" | "REPAIR" | "WRITE_BACK" | "COST" | "TERMINAL";

export type SpanImportance =
  | "P0" | "P1" | "P2";

export type BriefKind =
  | "initial" | "merged" | "continuation";

export type BriefTaskType =
  | "create" | "modify" | "continue" | "cancel" | "query";

export type ContractPhase =
  | "DRAFT" | "GENERATED" | "VERIFIED" | "PUBLISHED" | "REJECTED" | "DEPRECATED";

export const IMPORT_ALLOWLIST = ["react","@widget/bridge"] as const;
export const EXPORT_DEFAULT = "Widget" as const;
export const BRIDGE_MESSAGES = ["widget:ready","widget:resize","widget:error","host:theme","host:locale","host:tick","host:data"] as const;
export const IFRAME_SANDBOX = ["allow-scripts"] as const;
export const CELL_PX = 80 as const;
export const MAX_ITER = 12 as const;
export const MAX_REPAIR = 2 as const;
export const MAX_CLARIFY = 2 as const;
export const Q1_401_403_409 = {"decision":"扩充枚举","codes":["UNAUTHORIZED","FORBIDDEN","CONFLICT"],"$comment":"M02 §9 Q1 定稿【推导·需评审】：扩充 3 个码进入 ReasonCode 值域之外的扩展集 http_reason_codes"} as const;
export const Q2_ADMIN_ROLE = {"decision":"复用 curator 扩展能力","$comment":"M02 §9 Q2 定稿【推导·需评审】：UserRole 维持两角色，管理员能力由 curator 承载，/api/evals|metrics|audit 权限标注 curator"} as const;
export const Q3_REFRESH_PATH = "POST /api/auth/refresh" as const;
export const Q4_SSE_WINDOW_N = 500 as const;
export const Q4_LEASE_TTL_S = 30 as const;
export const Q4_HEARTBEAT_S = 10 as const;
export const Q4_STATUS = "影子校准中" as const;
export const MAX_REASONING_DELTA_CHARS = 280 as const;
export const MAX_REASONING_SEGMENT_CHARS = 2000 as const;
export const MAX_REASONING_SEGMENTS_PER_RUN = 20 as const;
