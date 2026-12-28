"""Pydantic schemas for the self-hosted Acronous agentic stack.

All models use `extra = "ignore"` and permissive defaults so clients sending
additional fields never get a 422. Works with Pydantic v1 and v2.
"""
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class _Permissive(BaseModel):
    class Config:
        extra = "ignore"
        arbitrary_types_allowed = True


class ToolSpec(_Permissive):
    name: str = ""
    description: str = ""
    parameters: Dict[str, Any] = Field(default_factory=dict)
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    category: str = "general"
    self_hosted: bool = True
    enabled: bool = True
    writes_vps: bool = False


class ToolCall(_Permissive):
    name: str = ""
    tool: str = ""
    arguments: Dict[str, Any] = Field(default_factory=dict)
    args: Dict[str, Any] = Field(default_factory=dict)
    call_id: str = ""
    id: str = ""


class ToolResult(_Permissive):
    ok: bool = True
    tool: str = ""
    call_id: str = ""
    output: Any = None
    data: Any = None
    error: str = ""
    code: str = ""
    duration_ms: float = 0.0
    metadata: Dict[str, Any] = Field(default_factory=dict)

    def payload(self) -> Any:
        if self.output is not None:
            return self.output
        if self.data is not None:
            return self.data
        return {"ok": self.ok, "error": self.error}


class Span(_Permissive):
    span_id: str = ""
    parent_id: Optional[str] = None
    name: str = ""
    kind: str = "span"
    start_ms: float = 0.0
    duration_ms: float = 0.0
    input_summary: str = ""
    output_summary: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    status: str = "ok"
    error: str = ""
    meta: Dict[str, Any] = Field(default_factory=dict)
    children: List["Span"] = Field(default_factory=list)


Span.update_forward_refs()


class Trace(_Permissive):
    trace_id: str = ""
    session_id: str = "default"
    name: str = ""
    query: str = ""
    start_ms: float = 0.0
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    status: str = "ok"
    error: str = ""
    spans: List[Span] = Field(default_factory=list)
    meta: Dict[str, Any] = Field(default_factory=dict)


class FolderFile(_Permissive):
    name: str = ""
    path: str = ""
    size: int = 0
    kind: str = "other"
    category: str = "other"
    extension: str = ""
    lines: int = 0
    key_lines: List[str] = Field(default_factory=list)
    is_binary: bool = False
    content: str = ""
    modified: str = ""


class FolderAnalysisRequest(_Permissive):
    folder_name: str = ""
    user_key: str = "shared"
    files: List[Any] = Field(default_factory=list)
    message: str = ""
    session_id: str = "default"
    source: str = "unknown"


class FolderAnalysis(_Permissive):
    folder_name: str = ""
    user_key: str = "shared"
    total_files: int = 0
    total_bytes: int = 0
    categories: Dict[str, int] = Field(default_factory=dict)
    counts: Dict[str, int] = Field(default_factory=dict)
    kinds: Dict[str, int] = Field(default_factory=dict)
    files: List[FolderFile] = Field(default_factory=list)
    tree: str = ""
    tree_lines: List[str] = Field(default_factory=list)
    key_findings: List[str] = Field(default_factory=list)
    recommendations: List[str] = Field(default_factory=list)
    summary: str = ""
    generated_by: str = "deterministic"
    source: str = "inline"


class FolderPlanRequest(_Permissive):
    prompt: str = ""
    folder_name: str = ""
    user_key: str = "shared"
    existing_files: List[Any] = Field(default_factory=list)
    session_id: str = "default"
    source: str = "unknown"
    llm_assist: bool = True


class FolderFileSpec(_Permissive):
    path: str = ""
    purpose: str = ""
    kind: str = "text"
    content_hint: str = ""
    priority: str = "normal"
    safe: bool = True


class FolderPlan(_Permissive):
    folder_name: str = ""
    user_key: str = "shared"
    prompt: str = ""
    rationale: str = ""
    files: List[FolderFileSpec] = Field(default_factory=list)
    directories: List[str] = Field(default_factory=list)
    risks: List[str] = Field(default_factory=list)
    generated_by: str = "deterministic"


class FolderCreateRequest(_Permissive):
    prompt: str = ""
    folder_name: str = ""
    user_key: str = "shared"
    files: List[Dict[str, Any]] = Field(default_factory=list)
    folders: List[str] = Field(default_factory=list)
    existing_files: List[Any] = Field(default_factory=list)
    session_id: str = "default"
    source: str = "unknown"
    llm_assist: bool = True


class FolderManifest(_Permissive):
    folder_name: str = ""
    user_key: str = "shared"
    path: str = ""
    created_at: str = ""
    files: List[Dict[str, Any]] = Field(default_factory=list)
    folders: List[str] = Field(default_factory=list)
    tree: List[str] = Field(default_factory=list)


class AgentTask(_Permissive):
    task_id: str = ""
    role: str = "planner"
    goal: str = ""
    context: str = ""
    max_steps: int = 3
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AgentStep(_Permissive):
    step: int = 0
    node: str = ""
    action: str = ""
    tool: str = ""
    result: str = ""
    duration_ms: float = 0.0
    status: str = "ok"


class AgentResult(_Permissive):
    ok: bool = True
    response: str = ""
    session_id: str = "default"
    trace_id: str = ""
    steps: List[AgentStep] = Field(default_factory=list)
    tools_used: List[str] = Field(default_factory=list)
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    delegates: List[Dict[str, Any]] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    error: str = ""


class McpTool(_Permissive):
    name: str = ""
    description: str = ""
    inputSchema: Dict[str, Any] = Field(default_factory=dict)
    input_schema: Dict[str, Any] = Field(default_factory=dict)


class McpCallRequest(_Permissive):
    name: str = ""
    tool: str = ""
    arguments: Dict[str, Any] = Field(default_factory=dict)
    params: Dict[str, Any] = Field(default_factory=dict)
    api_key: str = ""


class WorkflowTriggerRequest(_Permissive):
    platform: str = ""
    workflow_id: str = ""
    payload: Dict[str, Any] = Field(default_factory=dict)
    webhook_path: str = ""
    timeout_s: float = 8.0


class AgenticRunRequest(_Permissive):
    query: str = ""
    message: str = ""
    session_id: str = "default"
    context: str = ""
    messages: List[Any] = Field(default_factory=list)
    source: str = "unknown"
    api_key: str = ""


__all__ = [
    "ToolSpec", "ToolCall", "ToolResult", "Span", "Trace",
    "FolderFile", "FolderAnalysisRequest", "FolderAnalysis",
    "FolderPlanRequest", "FolderPlan", "FolderFileSpec",
    "FolderCreateRequest", "FolderManifest",
    "AgentTask", "AgentStep", "AgentResult",
    "McpTool", "McpCallRequest", "WorkflowTriggerRequest",
    "AgenticRunRequest",
]
