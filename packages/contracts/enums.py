# M02 enums.py —— 自动生成，禁止手改（单一事实来源 enums.source.json）
# 同源产物：enums.ts / enums.py 值集合必须完全一致（I2，CI contracts:check 校验）
from __future__ import annotations

from enum import StrEnum


class SessionState(StrEnum):
    DRAFT = "DRAFT"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    AWAITING_INPUT = "AWAITING_INPUT"
    VALIDATING = "VALIDATING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

class BundleState(StrEnum):
    GENERATED = "GENERATED"
    INSTALLED = "INSTALLED"
    DELETED = "DELETED"

class GridSpec(StrEnum):
    _2X1 = "2x1"
    _1X2 = "1x2"
    _2X2 = "2x2"
    _2X3 = "2x3"
    _2X4 = "2x4"
    _3X2 = "3x2"
    _4X2 = "4x2"
    _4X3 = "4x3"
    _4X4 = "4x4"
    _5X3 = "5x3"

class WidgetType(StrEnum):
    CALENDAR = "calendar"
    CLOCK = "clock"
    ALARM = "alarm"
    TASK = "task"
    CUSTOM = "custom"

class AttachmentRole(StrEnum):
    VISUAL_REFERENCE = "visual_reference"
    CONTENT_EXTRACTION = "content_extraction"
    DATA_SOURCE = "data_source"
    STYLE_REFERENCE = "style_reference"
    CONFIG = "config"
    IGNORE = "ignore"

class Capability(StrEnum):
    DATE = "date"
    TIMER = "timer"
    LOCAL_STORAGE = "local_storage"
    STATIC_DATA = "static_data"
    THEME = "theme"
    LOCALE = "locale"

class ModelTier(StrEnum):
    CHEAP = "cheap"
    STANDARD = "standard"
    FRONTIER = "frontier"

class UserRole(StrEnum):
    USER = "user"
    CURATOR = "curator"

class AgentEventKind(StrEnum):
    RUN = "run"
    PLAN = "plan"
    SPEC = "spec"
    ATTACHMENT = "attachment"
    ROUTING = "routing"
    CODE = "code"
    GUARD = "guard"
    VALIDATION = "validation"
    SANDBOX = "sandbox"
    ARTIFACT = "artifact"
    COST = "cost"
    CHECKPOINT = "checkpoint"
    INTERRUPTED = "interrupted"
    NOTICE = "notice"
    ERROR = "error"
    DONE = "done"
    ASK_USER = "ask_user"
    REASONING = "reasoning"

class ReasonCode(StrEnum):
    INPUT_INVALID = "INPUT_INVALID"
    INTENT_OUT_OF_SCOPE = "INTENT_OUT_OF_SCOPE"
    GUARD_INPUT_HIT = "GUARD_INPUT_HIT"
    GUARD_OUTPUT_HIT = "GUARD_OUTPUT_HIT"
    SPEC_CONFLICT = "SPEC_CONFLICT"
    CAPABILITY_DENIED = "CAPABILITY_DENIED"
    CONTRACT_MISMATCH = "CONTRACT_MISMATCH"
    COMPILE_FAILED = "COMPILE_FAILED"
    SANDBOX_TEST_FAILED = "SANDBOX_TEST_FAILED"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    SANDBOX_UNAVAILABLE = "SANDBOX_UNAVAILABLE"
    HUMAN_REQUIRED = "HUMAN_REQUIRED"
    MODEL_ERROR = "MODEL_ERROR"
    SPEC_MISSING = "SPEC_MISSING"
    CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
    CLARIFICATION_LIMIT = "CLARIFICATION_LIMIT"
    USER_CANCELLED = "USER_CANCELLED"

class QuestionKind(StrEnum):
    SLOT = "slot"
    INTENT = "intent"
    TARGET = "target"
    SESSION_QUERY = "session_query"
    CANCEL = "cancel"
    SELECT_TASK = "select_task"
    ATTACHMENT_ROLE = "attachment_role"
    TARGET_CHOICE = "target_choice"
    CONTINUE_TARGET = "continue_target"
    CANCEL_TARGET = "cancel_target"
    CONTINUE_LIMIT = "continue_limit"

class IntentFamily(StrEnum):
    GENERATE_SINGLE = "GENERATE_SINGLE"
    GENERATE_MULTI = "GENERATE_MULTI"
    MODIFY_SINGLE = "MODIFY_SINGLE"
    MODIFY_MULTI = "MODIFY_MULTI"
    CONTINUE_SINGLE = "CONTINUE_SINGLE"
    CONTINUE_MULTI = "CONTINUE_MULTI"
    CANCEL_TASK = "CANCEL_TASK"
    SESSION_QUERY = "SESSION_QUERY"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    CLARIFY = "CLARIFY"

class ParseLayer(StrEnum):
    KEYWORD = "KEYWORD"
    LOCAL_SLM = "LOCAL_SLM"
    MAIN_LLM = "MAIN_LLM"

class TraceNodeType(StrEnum):
    HTTP_ENTRY = "HTTP_ENTRY"
    INTERPRET = "INTERPRET"
    COMPLEXITY_ROUTE = "COMPLEXITY_ROUTE"
    KEYWORD_PARSE = "KEYWORD_PARSE"
    DB_ENRICH = "DB_ENRICH"
    CLARIFY = "CLARIFY"
    LOCAL_PARSE = "LOCAL_PARSE"
    LOCAL_JUDGE = "LOCAL_JUDGE"
    RETRY = "RETRY"
    MAIN_LLM_FALLBACK = "MAIN_LLM_FALLBACK"
    PREPARE = "PREPARE"
    RESOLVE_TARGET = "RESOLVE_TARGET"
    DISPATCH = "DISPATCH"
    CALL_MODEL = "CALL_MODEL"
    LOAD_CAPABILITY = "LOAD_CAPABILITY"
    REPAIR = "REPAIR"
    WRITE_BACK = "WRITE_BACK"
    COST = "COST"
    TERMINAL = "TERMINAL"

class SpanImportance(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"

class BriefKind(StrEnum):
    INITIAL = "initial"
    MERGED = "merged"
    CONTINUATION = "continuation"

class BriefTaskType(StrEnum):
    CREATE = "create"
    MODIFY = "modify"
    CONTINUE = "continue"
    CANCEL = "cancel"
    QUERY = "query"

class ContractPhase(StrEnum):
    DRAFT = "DRAFT"
    GENERATED = "GENERATED"
    VERIFIED = "VERIFIED"
    PUBLISHED = "PUBLISHED"
    REJECTED = "REJECTED"
    DEPRECATED = "DEPRECATED"

IMPORT_ALLOWLIST = ("react", "@widget/bridge")
EXPORT_DEFAULT = "Widget"
BRIDGE_MESSAGES = ("widget:ready", "widget:resize", "widget:error", "host:theme", "host:locale", "host:tick", "host:data")
IFRAME_SANDBOX = ("allow-scripts",)
CELL_PX = 80
MAX_ITER = 12
MAX_REPAIR = 2
MAX_CLARIFY = 2
Q1_401_403_409 = {"decision":"扩充枚举","codes":["UNAUTHORIZED","FORBIDDEN","CONFLICT"],"$comment":"M02 §9 Q1 定稿【推导·需评审】：扩充 3 个码进入 ReasonCode 值域之外的扩展集 http_reason_codes"}
Q2_ADMIN_ROLE = {"decision":"复用 curator 扩展能力","$comment":"M02 §9 Q2 定稿【推导·需评审】：UserRole 维持两角色，管理员能力由 curator 承载，/api/evals|metrics|audit 权限标注 curator"}
Q3_REFRESH_PATH = "POST /api/auth/refresh"
Q4_SSE_WINDOW_N = 500
Q4_LEASE_TTL_S = 30
Q4_HEARTBEAT_S = 10
Q4_STATUS = "影子校准中"
MAX_REASONING_DELTA_CHARS = 280
MAX_REASONING_SEGMENT_CHARS = 2000
MAX_REASONING_SEGMENTS_PER_RUN = 20
