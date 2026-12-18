"""Controlled multi-turn Tool-Use session runner with folding and budget guards."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field, is_dataclass
import hashlib
import inspect
import json
from pathlib import Path
import re
from typing import Any, Callable, Collection, Mapping, Optional, Sequence, Union

from finance_report_harness.agent_runtime.budget import SessionBudget
from finance_report_harness.agent_runtime.folding import (
    FOLDED_RECEIPT_PREFIX,
    fold_committed_tool_messages,
    message_char_length,
)
from finance_report_harness.llm.errors import AdmissionTimeout, RouteUnavailableError


AGENT_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "doc_outline",
            "description": (
                "Inspect the document's table of contents, section headings, "
                "and table titles before reading specific pages or tables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "enum": ["auto", "pdf", "html"],
                        "description": "Which frozen source format to outline (default: auto).",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_source",
            "description": (
                "Search the raw PDF or HTML/iXBRL source for keywords or regex "
                "patterns and return matching page/line/snippet hits."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keyword or regex pattern."},
                    "mode": {
                        "type": "string",
                        "enum": ["literal", "regex"],
                        "description": "Search mode (default: literal).",
                    },
                    "max_hits": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "description": "Maximum hits to return (default: 30).",
                    },
                    "source": {
                        "type": "string",
                        "enum": ["auto", "pdf", "html"],
                        "description": "Which source format to search (default: auto).",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_pdf_page",
            "description": (
                "Read native text lines with bounding boxes and evidence ref_ids "
                "from a 1-indexed PDF page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "1-indexed PDF page number.",
                    },
                },
                "required": ["page"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pdf_table_grid",
            "description": (
                "Extract structured table grid cells with column boundaries and "
                "evidence ref_ids from a 1-indexed PDF page; pass prev_header_cols "
                "to keep cross-page continuation tables aligned."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "1-indexed PDF page number.",
                    },
                    "bbox": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Optional [x0, y0, x1, y1] region on the page.",
                    },
                    "prev_header_cols": {
                        "type": "array",
                        "items": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 2,
                            "maxItems": 2,
                        },
                        "description": "Column [x0, x1] intervals carried over from the previous page.",
                    },
                },
                "required": ["page"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "html_table_and_ixbrl",
            "description": (
                "Extract expanded HTML tables, header paths, Inline XBRL facts "
                "(concept, period, unit, scale), and evidence ref_ids from HTML/iXBRL."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_id": {
                        "type": "string",
                        "description": "Optional specific table_id from doc_outline.",
                    },
                    "max_tables": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "description": "Maximum number of tables to return (default: 20).",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_crop",
            "description": (
                "Render a high-DPI PNG image crop of a PDF page/region for visual "
                "inspection when columns are glued, shifted, scanned, or fail math reconciliation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "1-indexed PDF page number.",
                    },
                    "bbox": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Optional [x0, y0, x1, y1] crop region in PDF points.",
                    },
                    "dpi": {
                        "type": "integer",
                        "minimum": 72,
                        "maximum": 300,
                        "description": "Render DPI (default: 300, clamped to 72..300).",
                    },
                    "max_dim": {
                        "type": "integer",
                        "minimum": 256,
                        "maximum": 2000,
                        "description": "Maximum pixel width or height (default: 1800, clamped to 256..2000).",
                    },
                },
                "required": ["page"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schema_spec",
            "description": "Return the target extraction schema and reconciliation rules for the graph.",
            "parameters": {
                "type": "object",
                "properties": {
                    "graph": {
                        "type": "string",
                        "enum": ["capacity", "oversea", "supply"],
                        "description": "Target graph schema to inspect.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_facts",
            "description": (
                "Submit grounded candidate facts for immediate anchor & mathematical "
                "reconciliation. Accepted facts are committed and their raw evidence folded; "
                "rejected facts return exact diagnostics for self-correction."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "facts": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Candidate fact records, each grounded by an evidence ref_id.",
                    },
                    "table_totals": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Optional table total rows for vertical sum closure checks.",
                    },
                    "note": {
                        "type": "string",
                        "description": "Short summary label for the submitted batch.",
                    },
                },
                "required": ["facts"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "retract_facts",
            "description": (
                "Retract previously committed facts by their committed_id(s) when self-checking "
                "finds a wrong column, wrong period, duplicate, subset double-count, or alias error. "
                "You can then re-submit corrected facts via submit_facts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "committed_ids": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "description": "List of _committed_id integers returned by submit_facts or completeness audit.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short explanation for retracting these facts.",
                    },
                },
                "required": ["committed_ids"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "declare_coverage",
            "description": (
                "Declare which target sections were inspected and finalize the extraction session."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["complete", "partial", "no_disclosures"],
                        "description": "Overall coverage status.",
                    },
                    "covered_sections": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Sections/tables thoroughly extracted.",
                    },
                    "missing_sections": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Sections still unverified or unavailable.",
                    },
                    "notes": {"type": "string", "description": "Optional coverage notes."},
                },
                "required": ["status"],
                "additionalProperties": False,
            },
        },
    },
]

_DEFAULT_SCHEMA_SPECS: dict[str, dict[str, Any]] = {
    "capacity": {
        "graph": "capacity",
        "fact_types": [
            "product_capacity",
            "plant_base_capacity",
            "construction_project",
            "fundraising_project",
        ],
        "required_fields": ["ref_id"],
        "rules": [
            "Ground every fact with a registered ref_id from the current session.",
            "Do not submit 合计/小计/总计/Total/Subtotal rows as concrete project facts.",
            "Verify planned vs accumulated amounts and progress percentages reconcile.",
            "Call render_crop if columns appear shifted, glued, or fail math reconciliation.",
        ],
    },
    "oversea": {
        "graph": "oversea",
        "fact_types": [
            "segment_revenue",
            "geographic_revenue",
            "operating_metrics",
            "customer_supplier",
        ],
        "required_fields": ["ref_id"],
        "rules": [
            "Ground every fact with an ixbrl_fact, html_cell, or pdf ref_id.",
            "Ignore anonymous customers/suppliers (e.g. Customer A, Supplier 1).",
            "Ensure composition percentages sum <= 100.5% and revenue - cost ~= gross_profit.",
        ],
    },
    "supply": {
        "graph": "supply",
        "fact_types": ["customer", "supplier", "subsidiary", "supply_chain_summary"],
        "required_fields": ["ref_id"],
        "rules": [
            "Ground every named entity and concentration figure with a session ref_id.",
            "Ignore anonymous customers/suppliers (e.g. 第一名, 客户A, 供应商1).",
            "Ensure top-5/composition percentages reconcile <= 100.5%.",
        ],
    },
}

_DEFAULT_SYSTEM_PROMPT = (
    "You are a precision financial filing extraction agent. "
    "Use the provided document inspection tools to locate disclosures, read exact values, "
    "submit grounded facts with registered ref_ids via submit_facts, visually inspect "
    "ambiguous or math-failing tables via render_crop, and finalize with declare_coverage. "
    "On text-layer PDF pages, anchor each fact with a pdf_cell or pdf_line ref_id "
    "(never a bare pdf_crop ref_id alone; when overriding garbled PDF text after render_crop, "
    "pass ref_id=<crop_ref>, text_ref_id=<cell_or_line_ref>, and vision_override=True). "
    "Never fabricate numbers, never repeat identical tool calls, and always fix rejected facts."
)


class _FallbackEvidenceRegistry:
    """Minimal in-memory evidence registry used when finance_report_harness.doc_tools is unavailable."""

    def __init__(self, document_uid: str, source_sha256: str = "") -> None:
        self.document_uid = document_uid
        self.source_sha256 = source_sha256
        self._refs: dict[str, dict[str, Any]] = {}
        self._counter = 0

    def register(self, **kwargs: Any) -> dict[str, Any]:
        self._counter += 1
        ref_id = kwargs.get("ref_id") or f"ref_{self._counter:04d}"
        text = str(kwargs.get("text") or "")
        entry = {
            "ref_id": ref_id,
            "document_uid": str(kwargs.get("document_uid") or self.document_uid),
            "source_sha256": str(kwargs.get("source_sha256") or self.source_sha256),
            "kind": kwargs.get("kind", "pdf_line"),
            "page": kwargs.get("page"),
            "bbox": kwargs.get("bbox"),
            "dom_id": kwargs.get("dom_id"),
            "row": kwargs.get("row"),
            "col": kwargs.get("col"),
            "text": text,
            "text_sha256": kwargs.get("text_sha256") or hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "ixbrl_meta": kwargs.get("ixbrl_meta"),
            "crop_sha256": kwargs.get("crop_sha256"),
            "table_id": kwargs.get("table_id"),
            "source_role": kwargs.get("source_role"),
            "source_title": kwargs.get("source_title"),
        }
        self._refs[ref_id] = entry
        return entry

    def get(self, ref_id: str) -> Optional[dict[str, Any]]:
        return self._refs.get(ref_id)

    def list_refs(self) -> list[dict[str, Any]]:
        return list(self._refs.values())

    def verify_anchor(
        self,
        ref_id: str,
        *,
        raw_value: Optional[str] = None,
        subject: Optional[str] = None,
        allow_crop_without_text: bool = True,
        graph: str = "",
        section: str = "",
        metric: str = "",
        form: str = "",
        industry: str = "",
        is_auxiliary_ref: bool = False,
        **_kwargs: Any,
    ) -> tuple[bool, Optional[str]]:
        ref = self._refs.get(ref_id)
        if ref is None:
            return False, f"unregistered ref_id: {ref_id}"
        if ref.get("kind") == "pdf_crop":
            if not ref.get("crop_sha256"):
                return False, f"crop_sha256 missing for {ref_id}"
            return True, None
        return True, None


def get_tool_schemas() -> list[dict[str, Any]]:
    """Return a deep copy of the OpenAI function tool schemas."""
    return json.loads(json.dumps(AGENT_TOOL_SCHEMAS))


def _canonical_args(args: Any) -> str:
    return json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_file_or_text(path: Optional[Path], text: Optional[str] = None) -> str:
    if path is not None and path.is_file():
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    if text is not None:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ""


def _serialize_ref(ref: Any) -> dict[str, Any]:
    if is_dataclass(ref):
        return asdict(ref)
    if isinstance(ref, Mapping):
        return dict(ref)
    return {
        attr: getattr(ref, attr)
        for attr in (
            "ref_id", "document_uid", "source_sha256", "kind", "page", "bbox",
            "dom_id", "row", "col", "text", "text_sha256", "ixbrl_meta", "crop_sha256",
            "table_id", "source_role", "source_title",
        )
        if hasattr(ref, attr)
    }


def _bind_accepted_kwargs(
    fn: Callable[..., Any],
    candidates: Mapping[str, Any],
) -> dict[str, Any]:
    """Filter keyword arguments to parameters accepted by `fn` without breaking constrained mocks."""
    params = inspect.signature(fn).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    return {
        key: val
        for key, val in candidates.items()
        if has_var_kw
        or (key in params and params[key].kind != inspect.Parameter.POSITIONAL_ONLY)
    }


def _extract_pdf_table_ctx(payload: Mapping[str, Any]) -> tuple[str, str]:
    """Extract trusted `(source_title, joined_column_headers)` from `pdf_table_grid` tool output."""
    target: Mapping[str, Any] = payload
    tables = payload.get("tables")
    if isinstance(tables, Sequence) and not isinstance(tables, (str, bytes)) and tables:
        last_tbl = tables[-1]
        if isinstance(last_tbl, Mapping):
            target = last_tbl
    title = str(target.get("source_title") or "").strip()
    hdrs = target.get("column_headers")
    if isinstance(hdrs, Mapping):
        joined = " | ".join(str(v).strip() for v in hdrs.values() if str(v).strip())
    elif isinstance(hdrs, Sequence) and not isinstance(hdrs, (str, bytes)):
        joined = " | ".join(str(v).strip() for v in hdrs if str(v).strip())
    else:
        joined = str(hdrs or "").strip()
    return title, joined


def _extract_fact_ref_ids(facts: Sequence[Mapping[str, Any]]) -> set[str]:
    refs: set[str] = set()
    for fact in facts:
        if not isinstance(fact, Mapping):
            continue
        for key in ("ref_id", "evidence_ref_id"):
            val = fact.get(key)
            if isinstance(val, str) and val.strip():
                refs.add(val.strip())
        for key in ("ref_ids", "evidence_ref_ids", "evidence_refs"):
            val = fact.get(key)
            if isinstance(val, (list, tuple, set)):
                for item in val:
                    if isinstance(item, str) and item.strip():
                        refs.add(item.strip())
                    elif isinstance(item, Mapping):
                        rid = item.get("ref_id")
                        if isinstance(rid, str) and rid.strip():
                            refs.add(rid.strip())
    return refs


def _extract_crop_png_base64(crop_result: Mapping[str, Any]) -> Optional[str]:
    for key in ("base64_png", "image_base64", "png_base64", "b64_png", "base64", "image_b64"):
        val = crop_result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for key in ("png_bytes", "image_bytes", "bytes"):
        val = crop_result.get(key)
        if isinstance(val, (bytes, bytearray)) and val:
            return base64.b64encode(bytes(val)).decode("ascii")
    return None


def _sanitize_crop_tool_payload(crop_result: Mapping[str, Any]) -> dict[str, Any]:
    """Strip bulky raw image payloads from the tool message JSON."""
    drop_keys = {
        "base64_png", "image_base64", "png_base64", "b64_png", "base64", "image_b64",
        "png_bytes", "image_bytes", "bytes", "data_url",
    }
    cleaned = {}
    for k, v in crop_result.items():
        if k in drop_keys:
            continue
        if isinstance(v, (bytes, bytearray)):
            continue
        cleaned[k] = v
    return cleaned


def _normalize_assistant_message(reply: Mapping[str, Any], step: int) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": reply.get("content") or "",
    }
    tool_calls = reply.get("tool_calls") or []
    if tool_calls:
        normalized = []
        for idx, tc in enumerate(tool_calls):
            fn = tc.get("function") if isinstance(tc, Mapping) else getattr(tc, "function", {})
            fn_name = fn.get("name") if isinstance(fn, Mapping) else getattr(fn, "name", "")
            fn_args = fn.get("arguments") if isinstance(fn, Mapping) else getattr(fn, "arguments", "{}")
            if not isinstance(fn_args, str):
                fn_args = json.dumps(fn_args, ensure_ascii=False, default=str)
            tc_id = (tc.get("id") if isinstance(tc, Mapping) else getattr(tc, "id", None)) or f"call_{step}_{idx}"
            normalized.append({
                "id": str(tc_id),
                "type": "function",
                "function": {
                    "name": str(fn_name or ""),
                    "arguments": fn_args,
                },
            })
        msg["tool_calls"] = normalized
    return msg


def _resolve_manifest_paths(
    manifest: Any,
) -> tuple[Optional[Path], Optional[Path], str, str]:
    """Extract (pdf_path, html_path, document_uid, source_sha256) from a SourceManifest."""
    if manifest is None:
        return None, None, "", ""
    doc_uid = str(getattr(manifest, "document_uid", "") or "")
    frozen = getattr(manifest, "frozen_files", None) or {}
    pdf_path: Optional[Path] = None
    html_path: Optional[Path] = None
    source_sha = ""

    if isinstance(frozen, Mapping):
        primary_html = frozen.get("primary_html")
        if isinstance(primary_html, Mapping) and primary_html.get("local_path"):
            html_path = Path(str(primary_html["local_path"]))
            source_sha = str(primary_html.get("sha256") or source_sha)

        for key, entry in frozen.items():
            if not isinstance(entry, Mapping):
                continue
            local = entry.get("local_path")
            if not local:
                continue
            path = Path(str(local))
            suffix = path.suffix.lower()
            kind = str(entry.get("kind") or "").lower()
            if key == "locator_json" or kind == "parser_json" or suffix == ".json":
                continue
            if (kind == "html_ixbrl" or suffix in (".htm", ".html")) and html_path is None:
                html_path = path
                source_sha = source_sha or str(entry.get("sha256") or "")
            elif (kind == "pdf" or suffix == ".pdf") and pdf_path is None:
                pdf_path = path
                source_sha = source_sha or str(entry.get("sha256") or "")
    return pdf_path, html_path, doc_uid, source_sha


def _build_default_registry(
    document_uid: str,
    source_sha256: str,
    *,
    derived_render: bool = False,
) -> Any:
    try:
        from finance_report_harness.doc_tools.evidence_registry import EvidenceRegistry
        return EvidenceRegistry(
            document_uid=document_uid,
            source_sha256=source_sha256,
            derived_render=derived_render,
        )
    except Exception:
        return _FallbackEvidenceRegistry(document_uid=document_uid, source_sha256=source_sha256)


@dataclass
class AgentSessionResult:
    """Structured output of a completed or budget-stopped agent session."""

    status: str
    document_uid: str
    graph: str
    session_key: str
    committed_facts: list[dict[str, Any]] = field(default_factory=list)
    coverage: Optional[dict[str, Any]] = None
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    usage_summary: dict[str, Any] = field(default_factory=dict)
    route_history: list[dict[str, Any]] = field(default_factory=list)
    proposer_families: list[str] = field(default_factory=list)
    reconciliation_attempts: int = 0
    self_correction_history: list[dict[str, Any]] = field(default_factory=list)
    folding_count: int = 0
    duplicate_calls_blocked: int = 0
    has_vision_context: bool = False
    final_response: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AgentSessionRunner:
    """Controlled multi-turn Tool-Use state machine over raw filing sources."""

    def __init__(
        self,
        llm_client: Any,
        *,
        manifest: Any = None,
        pdf_path: Optional[Union[str, Path]] = None,
        html_path: Optional[Union[str, Path]] = None,
        html_text: Optional[str] = None,
        document_uid: Optional[str] = None,
        graph: str = "capacity",
        session_key: Optional[str] = None,
        budget: Optional[SessionBudget] = None,
        registry: Optional[Any] = None,
        tool_handlers: Optional[Mapping[str, Callable[..., Any]]] = None,
        reconciler: Optional[Callable[..., dict[str, Any]]] = None,
        allowed_tiers: Optional[Collection[str]] = None,
        exclude_model_families: Collection[str] = (),
        avoid_tiers: Collection[str] = (),
        temperature: Optional[float] = 0.0,
        max_completion_tokens: Optional[int] = None,
        system_prompt: Optional[str] = None,
        schema_provider: Optional[Callable[[str], dict[str, Any]]] = None,
        initial_require_vision: Optional[bool] = None,
        allowed_pages: Optional[Collection[int]] = None,
        allowed_table_ids: Optional[Collection[str]] = None,
        require_completeness_audit: bool = False,
        form_type: str = "",
        industry: str = "",
        market: str = "",
        source_metadata: Optional[Mapping[str, Any]] = None,
        exhibit_table_roles: Optional[Mapping[str, str]] = None,
        exhibit_scopes: Optional[Any] = None,
        exclude_exhibit_roles: Collection[str] = (),
    ) -> None:
        m_pdf, m_html, m_uid, m_sha = _resolve_manifest_paths(manifest)
        self.llm_client = llm_client
        self.manifest = manifest
        self.pdf_path: Optional[Path] = Path(pdf_path) if pdf_path is not None else m_pdf
        self.html_path: Optional[Path] = Path(html_path) if html_path is not None else m_html
        self._html_text_cache: Optional[str] = html_text

        resolved_uid = (
            document_uid
            or m_uid
            or (self.pdf_path.stem if self.pdf_path is not None else "")
            or (self.html_path.stem if self.html_path is not None else "")
            or "unknown_document"
        )
        self.document_uid = str(resolved_uid)
        self.graph = str(graph or "capacity")
        self.session_key = str(session_key or f"{self.graph}:{self.document_uid}")
        self.budget = budget if budget is not None else SessionBudget()

        source_sha = (
            m_sha
            or _sha256_file_or_text(self.html_path, self._html_text_cache)
            or _sha256_file_or_text(self.pdf_path)
        )
        self.source_sha256 = source_sha
        is_derived_render = False
        if manifest is not None and self.html_path is None and self._html_text_cache is None:
            frozen = getattr(manifest, "frozen_files", None) or {}
            primary_rec = frozen.get("primary") if isinstance(frozen, Mapping) else None
            if isinstance(primary_rec, Mapping) and primary_rec.get("derived_render"):
                is_derived_render = True
            elif getattr(getattr(manifest, "primary", None), "derived_render", False):
                is_derived_render = True
        self.registry = (
            registry
            if registry is not None
            else _build_default_registry(
                self.document_uid, source_sha, derived_render=is_derived_render
            )
        )

        self.tool_handlers: dict[str, Callable[..., Any]] = dict(tool_handlers or {})
        self.reconciler = reconciler
        self.allowed_tiers = allowed_tiers
        self.allowed_pages: frozenset[int] = (
            frozenset(int(p) for p in allowed_pages if int(p) > 0)
            if allowed_pages
            else frozenset()
        )
        self.allowed_table_ids: frozenset[str] = (
            frozenset(str(t).strip() for t in allowed_table_ids if str(t).strip())
            if allowed_table_ids
            else frozenset()
        )
        self.require_completeness_audit: bool = bool(require_completeness_audit)
        self._completeness_audit_done: bool = False
        self.exclude_model_families = tuple(exclude_model_families or ())
        self.avoid_tiers = tuple(avoid_tiers or ())
        self.temperature = temperature
        self.max_completion_tokens = max_completion_tokens
        self.system_prompt = system_prompt or _DEFAULT_SYSTEM_PROMPT
        self.schema_provider = schema_provider
        self.source_metadata: dict[str, Any] = dict(source_metadata or {})
        self.form_type: str = str(form_type or self.source_metadata.get("form_type") or "")
        self.industry: str = str(industry or self.source_metadata.get("industry") or "")
        self.market: str = str(market or self.source_metadata.get("market") or "")
        self.exhibit_table_roles: Optional[dict[str, str]] = (
            {str(k): str(v) for k, v in exhibit_table_roles.items()}
            if exhibit_table_roles is not None
            else None
        )
        self.exhibit_scopes: Optional[Any] = exhibit_scopes
        self.exclude_exhibit_roles: frozenset[str] = frozenset(
            str(r).strip() for r in (exclude_exhibit_roles or ()) if str(r).strip()
        )

        # PDF-only sessions require vision-capable routing from Step 1 so the
        # session stays sticky on one vision-capable provider and never starts
        # on a text-only model only to switch providers mid-session upon render_crop.
        if initial_require_vision is not None:
            self.has_vision_context: bool = bool(initial_require_vision)
        else:
            self.has_vision_context = bool(
                self.pdf_path is not None
                and self.html_path is None
                and self._html_text_cache is None
            )
        self.committed_facts: list[dict[str, Any]] = []
        self._next_committed_id: int = 1
        self.retracted_facts_history: list[dict[str, Any]] = []
        self.committed_ref_ids: set[str] = set()
        self.coverage: Optional[dict[str, Any]] = None
        self.route_history: list[dict[str, Any]] = []
        self.reconciliation_attempts: int = 0
        self.self_correction_history: list[dict[str, Any]] = []
        self._had_prior_rejection: bool = False
        self._last_rejected_refs: set[str] = set()
        self.folding_count: int = 0
        self.duplicate_calls_blocked: int = 0
        self._seen_tool_calls: set[tuple[str, str]] = set()
        self._call_key_by_tool_call_id: dict[str, tuple[str, str]] = {}
        self._read_html_table_ids: set[str] = set()
        self._pdf_page_last_table_ctx: dict[int, tuple[str, str]] = {}
        self.messages: list[dict[str, Any]] = []

    def _load_html_text(self) -> str:
        if self._html_text_cache is not None:
            return self._html_text_cache
        if self.html_path is not None and self.html_path.is_file():
            self._html_text_cache = self.html_path.read_text(encoding="utf-8", errors="replace")
            return self._html_text_cache
        raise FileNotFoundError("No HTML/iXBRL source configured for this session")

    def _require_pdf_path(self) -> Path:
        if self.pdf_path is None:
            raise FileNotFoundError("No PDF source configured for this session")
        return self.pdf_path

    def _choose_source_format(self, requested: str = "auto") -> str:
        req = (requested or "auto").strip().lower()
        if req in ("pdf", "html"):
            return req
        if self._html_text_cache is not None or self.html_path is not None:
            return "html"
        if self.pdf_path is not None:
            return "pdf"
        return "pdf"

    def _invoke_reconciler(
        self,
        facts: list[dict[str, Any]],
        table_totals: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        fn = self.reconciler
        if fn is None:
            from finance_report_harness.doc_tools.reconciler import reconcile_submitted_facts
            fn = reconcile_submitted_facts
        cand_kwargs: dict[str, Any] = {
            "graph": self.graph,
            "prior_facts": self.committed_facts,
            "form": self.form_type,
            "industry": self.industry,
            "market": self.market,
        }
        if table_totals is not None:
            cand_kwargs["table_totals"] = table_totals
        return fn(facts, self.registry, **_bind_accepted_kwargs(fn, cand_kwargs))

    def _dispatch_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
    ) -> tuple[dict[str, Any], Optional[dict[str, Any]], set[str], str, bool]:
        """Execute one non-duplicate tool call.

        Returns ``(payload_dict, optional_vision_user_msg, newly_committed_refs,
        folding_note, had_rejection)``.
        """
        if tool_name == "render_crop":
            if not self.budget.can_crop():
                return (
                    {
                        "error": "crop_budget_exhausted",
                        "crops_used": self.budget.crops_used,
                        "max_crops": self.budget.max_crops,
                    },
                    None,
                    set(),
                    "",
                    False,
                )
            self.budget.record_crop()
            if "render_crop" in self.tool_handlers:
                raw_crop = self.tool_handlers["render_crop"](**args)
            else:
                from finance_report_harness.doc_tools.pdf_inspector import render_crop
                bbox = tuple(args["bbox"]) if args.get("bbox") is not None else None
                raw_crop = render_crop(
                    self._require_pdf_path(),
                    int(args["page"]),
                    bbox=bbox,
                    dpi=int(args.get("dpi", 300)),
                    max_dim=int(args.get("max_dim", 1800)),
                    registry=self.registry,
                )
            crop_dict = dict(raw_crop) if isinstance(raw_crop, Mapping) else {"result": raw_crop}
            b64_png = _extract_crop_png_base64(crop_dict)
            crop_ref_id = str(
                crop_dict.get("ref_id")
                or (
                    crop_dict.get("evidence_ref", {}).get("ref_id")
                    if isinstance(crop_dict.get("evidence_ref"), Mapping)
                    else ""
                )
                or f"crop_p{args.get('page', 0)}"
            )
            vision_msg: Optional[dict[str, Any]] = None
            if b64_png:
                self.has_vision_context = True
                vision_msg = {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"[Visual crop evidence ref_id={crop_ref_id} "
                                f"page={args.get('page')} bbox={args.get('bbox')}]"
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{b64_png}"},
                        },
                    ],
                }
            payload = _sanitize_crop_tool_payload(crop_dict)
            payload.setdefault("ref_id", crop_ref_id)
            payload["vision_attached"] = bool(vision_msg is not None)
            return payload, vision_msg, set(), "", False

        if tool_name == "submit_facts":
            facts = args.get("facts")
            if not isinstance(facts, list):
                return {"error": "invalid_arguments", "message": "facts must be a list"}, None, set(), "", True
            table_totals = args.get("table_totals")
            note = str(args.get("note") or "").strip()
            self.reconciliation_attempts += 1

            scope_warnings: list[str] = []
            if self.allowed_pages:
                in_scope_facts: list[Any] = []
                dropped_pages: set[int] = set()
                dropped_count = 0
                for fact in facts:
                    if not isinstance(fact, Mapping):
                        in_scope_facts.append(fact)
                        continue
                    fact_page: Optional[int] = None
                    for rk in ("text_ref_id", "ref_id", "evidence_ref_id"):
                        rid = fact.get(rk)
                        if isinstance(rid, str) and rid.strip():
                            ref_obj = self.registry.get(rid.strip()) if hasattr(self.registry, "get") else None
                            pg = getattr(ref_obj, "page", None) if ref_obj is not None else None
                            if isinstance(pg, int) and pg > 0:
                                fact_page = pg
                                break
                    if fact_page is not None and fact_page not in self.allowed_pages:
                        dropped_count += 1
                        dropped_pages.add(fact_page)
                    else:
                        in_scope_facts.append(fact)
                if dropped_count:
                    scope_warnings.append(
                        f"Dropped {dropped_count} fact(s) anchored to non-target page(s) {sorted(dropped_pages)} "
                        f"outside allowed_pages {sorted(self.allowed_pages)}."
                    )
                facts = in_scope_facts
                if not facts:
                    return (
                        {
                            "accepted_count": 0,
                            "rejected_count": 0,
                            "accepted_ref_ids": [],
                            "rejected": [],
                            "warnings": scope_warnings,
                            "summary": {"dropped_out_of_scope_pages": dropped_count},
                            "reconciliation_attempt": self.reconciliation_attempts,
                        },
                        None,
                        set(),
                        "",
                        False,
                    )

            submitted_refs = _extract_fact_ref_ids(facts)
            recon = self._invoke_reconciler(facts, table_totals=table_totals)
            accepted = list(recon.get("accepted") or [])
            rejected = list(recon.get("rejected") or [])
            warnings = [*scope_warnings, *list(recon.get("warnings") or [])]
            summary = dict(recon.get("summary") or {})

            if self._had_prior_rejection and accepted:
                tagged_accepted: list[dict[str, Any]] = []
                for item in accepted:
                    if isinstance(item, Mapping):
                        updated = dict(item)
                        updated.setdefault("self_corrected", True)
                        updated.setdefault("reconciliation_attempt", self.reconciliation_attempts)
                        tagged_accepted.append(updated)
                    else:
                        tagged_accepted.append(item)
                accepted = tagged_accepted

            accepted_refs = _extract_fact_ref_ids(accepted)
            rejected_fact_objs = [
                r.get("fact", r) for r in rejected if isinstance(r, Mapping)
            ]
            rejected_refs = _extract_fact_ref_ids(rejected_fact_objs)
            history_entry: dict[str, Any] = {
                "attempt": self.reconciliation_attempts,
                "accepted_count": len(accepted),
                "rejected_count": len(rejected),
                "submitted_ref_ids": sorted(submitted_refs),
                "accepted_ref_ids": sorted(accepted_refs),
                "rejected_ref_ids": sorted(rejected_refs),
                "self_corrected": bool(self._had_prior_rejection and accepted),
            }
            if self._had_prior_rejection and self._last_rejected_refs:
                history_entry["prior_rejected_ref_ids"] = sorted(self._last_rejected_refs)
            if rejected:
                history_entry["rejected_reasons"] = [
                    str(r.get("code") or r.get("reason") or r.get("errors") or "")
                    for r in rejected[:10]
                    if isinstance(r, Mapping)
                ]
                self._had_prior_rejection = True
                self._last_rejected_refs.update(rejected_refs)
            self.self_correction_history.append(history_entry)

            accepted_committed_ids: list[int] = []
            numbered_accepted: list[dict[str, Any]] = []
            for item in accepted:
                if isinstance(item, Mapping):
                    rec = dict(item)
                    cid_val = self._next_committed_id
                    self._next_committed_id += 1
                    rec["_committed_id"] = cid_val
                    accepted_committed_ids.append(cid_val)
                    numbered_accepted.append(rec)
                else:
                    numbered_accepted.append(item)
            accepted = numbered_accepted

            self.committed_facts.extend(accepted)
            newly_committed = accepted_refs - self.committed_ref_ids
            self.committed_ref_ids.update(accepted_refs)
            fold_note = note or f"{len(accepted)} fact(s) committed"
            payload = {
                "accepted_count": len(accepted),
                "rejected_count": len(rejected),
                "accepted_committed_ids": accepted_committed_ids,
                "accepted_ref_ids": sorted(accepted_refs),
                "rejected": rejected,
                "warnings": warnings,
                "summary": summary,
                "reconciliation_attempt": self.reconciliation_attempts,
            }
            return payload, None, newly_committed, fold_note, bool(rejected)

        if tool_name == "retract_facts":
            raw_ids = args.get("committed_ids")
            if not isinstance(raw_ids, list):
                return {"error": "invalid_arguments", "message": "committed_ids must be a list of integers"}, None, set(), "", True
            target_ids: set[int] = set()
            for x in raw_ids:
                try:
                    iv = int(x)
                    if iv >= 1:
                        target_ids.add(iv)
                except (TypeError, ValueError):
                    continue
            reason = str(args.get("reason") or "").strip()
            kept_facts: list[dict[str, Any]] = []
            retracted_ids: list[int] = []
            for cf in self.committed_facts:
                cid_v = cf.get("_committed_id") if isinstance(cf, Mapping) else None
                if isinstance(cid_v, int) and cid_v in target_ids:
                    retracted_ids.append(cid_v)
                else:
                    kept_facts.append(cf)
            not_found_ids = sorted(target_ids - set(retracted_ids))
            self.committed_facts = kept_facts
            self.committed_ref_ids = _extract_fact_ref_ids(self.committed_facts)
            if retracted_ids:
                self.retracted_facts_history.append({
                    "retracted_ids": sorted(retracted_ids),
                    "reason": reason,
                    "remaining_committed_count": len(self.committed_facts),
                })
            payload = {
                "retracted_ids": sorted(retracted_ids),
                "retracted_count": len(retracted_ids),
                "not_found_ids": not_found_ids,
                "remaining_committed_count": len(self.committed_facts),
            }
            return payload, None, set(), "", False

        if tool_name == "declare_coverage":
            remaining_steps = int(getattr(self.budget, "max_steps", 0)) - int(getattr(self.budget, "steps_used", 0))
            if self.require_completeness_audit and not self._completeness_audit_done and remaining_steps >= 2:
                self._completeness_audit_done = True
                all_refs = self.registry.list_refs() if hasattr(self.registry, "list_refs") else []
                read_pages = {
                    int(pg)
                    for r in all_refs
                    if isinstance((pg := getattr(r, "page", None)), int) and pg > 0
                }
                missing_pages = sorted(self.allowed_pages - read_pages) if self.allowed_pages else []
                read_tables: set[str] = set(self._read_html_table_ids)
                for r in all_refs:
                    dom = getattr(r, "dom_id", None)
                    if dom:
                        base_dom = str(dom).split(":", 1)[0].split("#", 1)[0].strip()
                        if base_dom:
                            read_tables.add(base_dom)
                    ix_m = getattr(r, "ixbrl_meta", None)
                    if isinstance(ix_m, Mapping) and ix_m.get("table_id"):
                        read_tables.add(str(ix_m["table_id"]).strip())
                missing_tables = sorted(self.allowed_table_ids - read_tables) if self.allowed_table_ids else []
                periods_by_section: dict[str, list[str]] = {}
                metrics_by_section: dict[str, list[str]] = {}
                sec_p_sets: dict[str, set[str]] = {}
                sec_m_sets: dict[str, set[str]] = {}
                committed_period_types: set[str] = set()
                committed_years: set[str] = set()
                committed_sub_names_compact: set[str] = set()
                for cf in self.committed_facts:
                    if not isinstance(cf, Mapping):
                        continue
                    sec = str(cf.get("section") or "").strip() or "unknown"
                    pe_s = str(cf.get("period_end") or "").strip()
                    pt_s = str(cf.get("period_type") or "").strip().upper()
                    p_lbl = f"{pe_s} {pt_s}".strip()
                    if p_lbl:
                        sec_p_sets.setdefault(sec, set()).add(p_lbl)
                    if pt_s:
                        committed_period_types.add(pt_s)
                    if len(pe_s) >= 4 and pe_s[:4].isdigit():
                        committed_years.add(pe_s[:4])
                    m_lbl = str(cf.get("metric") or "").strip()
                    if m_lbl:
                        sec_m_sets.setdefault(sec, set()).add(m_lbl)
                    ent_s = str(cf.get("entity") or cf.get("entity_name") or "").strip()
                    if ent_s and sec == "subsidiaries":
                        committed_sub_names_compact.add(re.sub(r"\s+", "", ent_s).casefold())
                for sec, ps in sorted(sec_p_sets.items()):
                    periods_by_section[sec] = sorted(ps)
                for sec, ms in sorted(sec_m_sets.items()):
                    metrics_by_section[sec] = sorted(ms)

                cell_texts = [
                    str(getattr(r, "text", "") or "")
                    for r in all_refs
                    if getattr(r, "kind", "") in {"pdf_cell", "html_cell", "ixbrl_fact"}
                ]
                cell_texts_low = [t.lower() for t in cell_texts if t]
                all_ref_texts = [str(getattr(r, "text", "") or "") for r in all_refs if getattr(r, "text", None)]

                # 1. Comparative period coverage audit (3M Q vs 6/9M YTD, comparative years)
                missing_comparative_periods: list[str] = []
                if self.graph in {"oversea", "capacity"}:
                    has_3m_hdr = any("three months ended" in t or "3 months ended" in t for t in cell_texts_low)
                    has_ytd_hdr = any(
                        "six months ended" in t or "nine months ended" in t or "6 months ended" in t or "9 months ended" in t
                        for t in cell_texts_low
                    )
                    if has_3m_hdr and has_ytd_hdr:
                        if "Q" in committed_period_types and "YTD" not in committed_period_types:
                            missing_comparative_periods.append("YTD (Six/Nine Months Ended columns)")
                        elif "YTD" in committed_period_types and "Q" not in committed_period_types:
                            missing_comparative_periods.append("Q (Three Months Ended columns)")
                    ix_duration_years: set[str] = set()
                    for r in all_refs:
                        ix_m = getattr(r, "ixbrl_meta", None)
                        if not isinstance(ix_m, Mapping):
                            continue
                        p_obj = ix_m.get("period") if isinstance(ix_m.get("period"), Mapping) else {}
                        p_end = str(p_obj.get("end_date") or "").strip()
                        p_start = str(p_obj.get("start_date") or "").strip()
                        if p_start and len(p_end) >= 4 and p_end[:4].isdigit():
                            ix_duration_years.add(p_end[:4])
                    if len(ix_duration_years) >= 2 and committed_years:
                        missed_yrs = sorted(ix_duration_years - committed_years)
                        if missed_yrs:
                            missing_comparative_periods.append(f"comparative year(s) {', '.join(missed_yrs)}")

                # 2. Oversea core consolidated P&L line completeness audit
                missing_financial_performance_metrics: list[str] = []
                if self.graph == "oversea":
                    fp_mets = sec_m_sets.get("financial_performance", set())
                    has_pnl_cells = any(
                        any(k in t for k in ("total revenue", "net sales", "cost of sales", "cost of revenue", "net income", "net earnings", "营业收入", "营业成本", "净利润", "保險收益", "期內溢利", "本年溢利"))
                        for t in cell_texts_low
                    )
                    if has_pnl_cells:
                        if "revenue" not in fp_mets and any(
                            any(k in t for k in ("total revenue", "total net sales", "net sales", "营业收入", "营业总收入", "保險收益"))
                            for t in cell_texts_low
                        ):
                            missing_financial_performance_metrics.append("revenue")
                        if "cost" not in fp_mets and any(
                            any(k in t for k in ("cost of sales", "cost of revenue", "cost of goods sold", "cost of products sold", "营业成本", "銷售成本"))
                            for t in cell_texts_low
                        ):
                            missing_financial_performance_metrics.append("cost")
                        if "operating_income" not in fp_mets and any(
                            any(k in t for k in ("operating income", "operating profit", "operating earnings", "营业利润", "經營溢利", "營運溢利"))
                            for t in cell_texts_low
                        ):
                            missing_financial_performance_metrics.append("operating_income")
                        elif "operating_income" not in fp_mets and "pretax_income" not in fp_mets and any(
                            any(k in t for k in ("income before income taxes", "earnings before income taxes", "profit before tax", "除稅前溢利", "利润总额"))
                            for t in cell_texts_low
                        ):
                            missing_financial_performance_metrics.append("pretax_income")
                        if "net_income" not in fp_mets and any(
                            any(k in t for k in ("net income", "net earnings", "profit for the period", "profit for the year", "净利润", "期內溢利", "本年溢利"))
                            for t in cell_texts_low
                        ):
                            missing_financial_performance_metrics.append("net_income")

                # 3. Supply column, section & subsidiary row-count completeness audit
                missing_subsidiary_columns: list[str] = []
                missing_subsidiary_rows: list[str] = []
                missing_supply_tables: list[str] = []
                if self.graph == "supply":
                    if "subsidiaries" in sec_m_sets:
                        sub_mets = sec_m_sets["subsidiaries"]
                        if any("主要经营地" in t or "主要經營地" in t for t in cell_texts) and "business_place" not in sub_mets:
                            missing_subsidiary_columns.append("business_place (主要经营地)")
                        if any("注册地" in t or "註冊地" in t for t in cell_texts) and "registration_place" not in sub_mets:
                            missing_subsidiary_columns.append("registration_place (注册地)")
                        if any("业务性质" in t or "業務性質" in t or "主营业务" in t or "主營業務" in t for t in cell_texts) and "business_scope" not in sub_mets:
                            missing_subsidiary_columns.append("business_scope (业务性质/主营业务)")
                        if any("取得方式" in t or "设立方式" in t or "設立方式" in t for t in cell_texts) and "investment_method" not in sub_mets:
                            missing_subsidiary_columns.append("investment_method (取得方式)")
                        if self.allowed_pages and committed_sub_names_compact:
                            sub_corp_re = re.compile(
                                r"(?:有限公司|股份有限公司|有限责任公司|Limited|Ltd\.|Inc\.|Corp\.)$",
                                re.I,
                            )
                            detected_subs: list[str] = []
                            seen_det: set[str] = set()
                            for r in all_refs:
                                if getattr(r, "kind", "") != "pdf_cell":
                                    continue
                                if getattr(r, "page", None) not in self.allowed_pages:
                                    continue
                                col_i = getattr(r, "col", None)
                                if isinstance(col_i, int) and col_i > 1:
                                    continue
                                txt_c = str(getattr(r, "text", "") or "").strip()
                                compact_c = re.sub(r"\s+", "", txt_c)
                                if 5 <= len(compact_c) <= 50 and sub_corp_re.search(compact_c):
                                    k_c = compact_c.casefold()
                                    if k_c not in seen_det:
                                        seen_det.add(k_c)
                                        detected_subs.append(txt_c)
                            if len(detected_subs) >= 5:
                                missed_subs = [
                                    nm
                                    for nm in detected_subs
                                    if re.sub(r"\s+", "", nm).casefold() not in committed_sub_names_compact
                                    and not any(
                                        re.sub(r"\s+", "", nm).casefold() in cs or cs in re.sub(r"\s+", "", nm).casefold()
                                        for cs in committed_sub_names_compact
                                    )
                                ]
                                if len(missed_subs) / len(detected_subs) > 0.10:
                                    missing_subsidiary_rows = missed_subs[:15]
                    if (
                        "major_customers" not in sec_m_sets
                        and "supply_chain_summary" not in sec_m_sets
                        and any("前五名客户" in t or "前五大客户" in t or "前五名客戶" in t for t in all_ref_texts)
                    ):
                        missing_supply_tables.append("major_customers / supply_chain_summary (前五名客户)")
                    if (
                        "major_suppliers" not in sec_m_sets
                        and "supply_chain_summary" not in sec_m_sets
                        and any("前五名供应商" in t or "前五大供应商" in t or "前五名供應商" in t for t in all_ref_texts)
                    ):
                        missing_supply_tables.append("major_suppliers / supply_chain_summary (前五名供应商)")
                    if (
                        "persons" not in sec_m_sets
                        and any(
                            any(k in t for k in ("執行董事", "执行董事", "獨立非執行董事", "独立非执行董事", "Directors and Senior Management", "董事及高級管理層", "董事及高级管理层"))
                            for t in all_ref_texts
                        )
                    ):
                        missing_supply_tables.append("persons (董事及高级管理层 / Directors and Senior Management)")

                # 4. Capacity statutory CIP flow completeness audit
                missing_capacity_blocks: list[str] = []
                if self.graph == "capacity":
                    if (
                        any("重要在建工程项目本期变动情况" in t for t in all_ref_texts)
                        and "construction_project" in sec_m_sets
                        and "investment_amount_planned" not in sec_m_sets["construction_project"]
                        and "investment_amount_reported" not in sec_m_sets["construction_project"]
                    ):
                        missing_capacity_blocks.append("重要在建工程项目本期变动情况 (cip_movement flow schedule)")

                # 5. Per-section comparative period audit, coordinate/math hygiene checks & committed ledger digest
                ref_by_id = {
                    str(getattr(r, "ref_id", "")): r
                    for r in all_refs
                    if getattr(r, "ref_id", None)
                }
                row_col0_stub_by_key: dict[tuple[str, int], str] = {}
                years_by_source_key: dict[str, set[str]] = {}
                for r in all_refs:
                    rk = getattr(r, "kind", "")
                    r_row = getattr(r, "row", None)
                    r_col = getattr(r, "col", None)
                    r_txt = str(getattr(r, "text", "") or "").strip()
                    src_k = ""
                    dom_v = getattr(r, "dom_id", None)
                    if dom_v:
                        src_k = str(dom_v).split(":", 1)[0].split("#", 1)[0].strip()
                    elif getattr(r, "page", None):
                        src_k = f"p{getattr(r, 'page')}"
                    if rk in {"pdf_cell", "html_cell"} and isinstance(r_row, int) and r_col == 0 and src_k and r_txt:
                        row_col0_stub_by_key.setdefault((src_k, r_row), r_txt[:40])
                    ix_m = getattr(r, "ixbrl_meta", None)
                    if isinstance(ix_m, Mapping):
                        ix_tid = str(ix_m.get("table_id") or src_k).strip()
                        p_obj = ix_m.get("period") if isinstance(ix_m.get("period"), Mapping) else {}
                        p_end = str(p_obj.get("end_date") or "").strip()
                        p_start = str(p_obj.get("start_date") or "").strip()
                        if ix_tid and p_start and len(p_end) >= 4 and p_end[:4].isdigit():
                            years_by_source_key.setdefault(ix_tid, set()).add(p_end[:4])
                    elif rk in {"pdf_cell", "html_cell"} and src_k and len(r_txt) == 4 and r_txt.isdigit():
                        yr_n = int(r_txt)
                        if 2018 <= yr_n <= 2030:
                            years_by_source_key.setdefault(src_k, set()).add(r_txt)

                per_section_missing_periods: list[str] = []
                if self.graph in {"oversea", "capacity"}:
                    sec_years: dict[str, set[str]] = {}
                    sec_sources: dict[str, set[str]] = {}
                    for cf in self.committed_facts:
                        if not isinstance(cf, Mapping):
                            continue
                        sec = str(cf.get("section") or "").strip()
                        pe_s = str(cf.get("period_end") or "").strip()
                        if sec and len(pe_s) >= 4 and pe_s[:4].isdigit():
                            sec_years.setdefault(sec, set()).add(pe_s[:4])
                        rid = str(cf.get("ref_id") or cf.get("evidence_ref_id") or "").strip()
                        ref_obj = ref_by_id.get(rid)
                        if sec and ref_obj is not None:
                            ix_m = getattr(ref_obj, "ixbrl_meta", None)
                            if isinstance(ix_m, Mapping) and ix_m.get("table_id"):
                                sec_sources.setdefault(sec, set()).add(str(ix_m["table_id"]).strip())
                            elif getattr(ref_obj, "dom_id", None):
                                sec_sources.setdefault(sec, set()).add(
                                    str(getattr(ref_obj, "dom_id")).split(":", 1)[0].split("#", 1)[0].strip()
                                )
                            elif getattr(ref_obj, "page", None):
                                sec_sources.setdefault(sec, set()).add(f"p{getattr(ref_obj, 'page')}")
                    for sec in sorted(sec_years):
                        if sec not in {
                            "products_services", "business_segments", "geographic_markets",
                            "financial_performance", "product_capacity", "plant_base_capacity",
                        }:
                            continue
                        avail_yrs: set[str] = set()
                        for sk in sec_sources.get(sec, ()):
                            avail_yrs.update(years_by_source_key.get(sk, ()))
                        if len(avail_yrs) >= 2:
                            missed = sorted(avail_yrs - sec_years[sec])
                            if missed:
                                msg = f"{sec} missing comparative year(s) {', '.join(missed)}"
                                per_section_missing_periods.append(msg)
                                if msg not in missing_comparative_periods:
                                    missing_comparative_periods.append(msg)

                def _try_float_clean(raw_v: Any) -> Optional[float]:
                    if raw_v is None or isinstance(raw_v, bool):
                        return None
                    if isinstance(raw_v, (int, float)):
                        return float(raw_v)
                    s = str(raw_v).strip()
                    if not s:
                        return None
                    neg = s.startswith("(") and s.endswith(")")
                    if neg:
                        s = s[1:-1].strip()
                    for ch in ("$", "¥", "￥", "€", "£", "%", "％", ",", "，", " "):
                        s = s.replace(ch, "")
                    try:
                        val = float(s)
                        return -abs(val) if neg else val
                    except ValueError:
                        return None

                coordinate_and_math_warnings: list[str] = []
                committed_ledger_digest: list[dict[str, Any]] = []
                ref_val_to_metrics: dict[tuple[str, str, str, str], set[str]] = {}
                sh_pct_sums: dict[tuple[str, str], float] = {}

                for cf in self.committed_facts:
                    if not isinstance(cf, Mapping):
                        continue
                    cid_val = cf.get("_committed_id")
                    sec = str(cf.get("section") or "").strip() or "unknown"
                    ent = str(cf.get("entity") or cf.get("entity_name") or "").strip()
                    met = str(cf.get("metric") or "").strip()
                    pe_s = str(cf.get("period_end") or "").strip()
                    pt_s = str(cf.get("period_type") or "").strip().upper()
                    val_s = str(cf.get("value") if cf.get("value") is not None else "").strip()
                    unit_s = str(cf.get("unit") or "").strip()
                    rid = str(cf.get("ref_id") or cf.get("evidence_ref_id") or "").strip()
                    ref_obj = ref_by_id.get(rid)
                    stub = ""
                    if ref_obj is not None and isinstance(getattr(ref_obj, "row", None), int):
                        dom_v = getattr(ref_obj, "dom_id", None)
                        sk_r = (
                            str(dom_v).split(":", 1)[0].split("#", 1)[0].strip()
                            if dom_v
                            else (f"p{getattr(ref_obj, 'page')}" if getattr(ref_obj, "page", None) else "")
                        )
                        if sk_r:
                            stub = row_col0_stub_by_key.get((sk_r, int(getattr(ref_obj, "row"))), "")
                    if len(committed_ledger_digest) < 80:
                        committed_ledger_digest.append({
                            "id": cid_val,
                            "section": sec,
                            "entity": ent[:50],
                            "metric": met,
                            "period_end": pe_s,
                            "period_type": pt_s,
                            "value": val_s[:40],
                            "unit": unit_s[:20],
                            "ref_id": rid,
                            "row_col0_stub": stub,
                        })

                    num_v = _try_float_clean(cf.get("value"))
                    if rid and num_v is not None and num_v != 0.0:
                        ref_val_to_metrics.setdefault((rid, sec, ent, f"{num_v:.4g}"), set()).add(met)

                    # Dual-script concatenated entity check (CJK + multi-word Latin in one entity)
                    if ent and len(coordinate_and_math_warnings) < 20:
                        cjk_cnt = sum(1 for ch in ent if "\u4e00" <= ch <= "\u9fff")
                        lat_cnt = sum(1 for ch in ent if ("a" <= ch.lower() <= "z"))
                        if cjk_cnt >= 3 and lat_cnt >= 6 and ent.count(" ") >= 2:
                            coordinate_and_math_warnings.append(
                                f"id={cid_val} dual-script concatenated entity '{ent[:60]}' — use single-script name matching chapter language"
                            )
                        # 3-char surname placeholder (e.g. 李先生 / 王女士)
                        if len(ent) == 3 and (ent.endswith("先生") or ent.endswith("女士")):
                            coordinate_and_math_warnings.append(
                                f"id={cid_val} placeholder entity '{ent}' — resolve full name from table_footnotes or text"
                            )
                        # Verbose education_level check
                        if met == "education_level":
                            cjk_val = sum(1 for ch in val_s if "\u4e00" <= ch <= "\u9fff")
                            if (cjk_val >= 1 and len(val_s) > 8) or (cjk_val == 0 and len(val_s) > 30):
                                coordinate_and_math_warnings.append(
                                    f"id={cid_val} verbose education_level '{val_s[:40]}' — use canonical short degree label only"
                                )

                    if sec == "shareholders" and met == "shareholding_percentage" and num_v is not None and num_v > 0:
                        st_k = str(cf.get("share_type") or "").strip()
                        sh_pct_sums[(pe_s, st_k)] = sh_pct_sums.get((pe_s, st_k), 0.0) + num_v

                for (rid, sec, ent, nv_s), mets in ref_val_to_metrics.items():
                    if len(mets) >= 2 and len(coordinate_and_math_warnings) < 20:
                        coordinate_and_math_warnings.append(
                            f"Duplicate (ref_id={rid}, value={nv_s}) across metrics {sorted(mets)} for {sec}/{ent[:30]} — verify columns"
                        )
                for (pe_s, st_k), pct_sum in sh_pct_sums.items():
                    if pct_sum > 105.0 and len(coordinate_and_math_warnings) < 20:
                        coordinate_and_math_warnings.append(
                            f"shareholders shareholding_percentage sums to {pct_sum:.2f}% (>105%) for period={pe_s} share_type='{st_k}' — check duplicates or unsplit share classes"
                        )

                audit_instructions = (
                    "Mandatory 1-pass completeness & self-verification check before final exit: "
                    "(1) Inspect any missing_target_pages or missing_target_tables listed above; "
                    "(2) Check periods_by_section, per_section_missing_periods & missing_comparative_periods — if a target table prints comparative "
                    "prior-year/prior-quarter columns (e.g., all 2-3 comparative years on annual tables, or BOTH 3M Q "
                    "and 6M/9M YTD columns on 10-Q tables) missing above, extract them now; "
                    "(3) Review coordinate_and_math_warnings and committed_ledger_digest — if any committed fact has a wrong column, "
                    "wrong period, duplicate, subset double-count, dual-script name, or unresolved placeholder, call "
                    "`retract_facts(committed_ids=[...], reason=...)` to remove it, then submit the corrected fact(s) via `submit_facts`; "
                    "(4) Extract any missing_financial_performance_metrics, missing_supply_tables, "
                    "missing_subsidiary_columns, missing_subsidiary_rows, or missing_capacity_blocks listed above "
                    "(all target tables remain intact in context — scan down to the bottom row of EVERY table!); "
                    "(5) Check indented sub-segments beneath a segment group heading on segment reporting tables "
                    "(emit BOTH '<Group> - <Sub-segment>' and '<Group>'), finer product, service, fee-type, or "
                    "asset-class revenue breakdowns inside Revenue Disaggregation notes, Segment notes, or MD&A "
                    "disaggregation schedules (NEVER from primary Consolidated Statements of Income/Operations or "
                    "verbatim financial-institution P&L restatement tables), companion A-share 前10名无限售条件股东持股情况 "
                    "or 合并范围的变更 tables, and in-scope MD&A revenue/region disclosures. "
                    "STRICT GUARD: Submit ONLY values physically printed in the source — NEVER compute unprinted "
                    "percentages/margins (such as computing gross_margin % from dollar Gross margin/profit), "
                    "NEVER reuse a current-period cell/prose number for a prior comparative period when that prior "
                    "period's absolute figure is not physically printed (e.g., when prose only states current volume + YoY %), "
                    "never re-add aggregate/residual rows excluded by schema rules, and NEVER submit facts anchored to "
                    "excluded primary financial statements (except consolidated financial_performance totals under O-1), "
                    "verbatim financial-institution P&L restatement tables, or out-of-scope notes/exhibits."
                )
                audit_instructions += " Then call declare_coverage again to finish."
                audit_payload = {
                    "recorded": False,
                    "status": "completeness_audit_required",
                    "committed_count": len(self.committed_facts),
                    "missing_target_pages": missing_pages,
                    "missing_target_tables": missing_tables,
                    "missing_comparative_periods": missing_comparative_periods,
                    "per_section_missing_periods": per_section_missing_periods,
                    "coordinate_and_math_warnings": coordinate_and_math_warnings,
                    "missing_financial_performance_metrics": missing_financial_performance_metrics,
                    "missing_supply_tables": missing_supply_tables,
                    "missing_subsidiary_columns": missing_subsidiary_columns,
                    "missing_subsidiary_rows": missing_subsidiary_rows,
                    "missing_capacity_blocks": missing_capacity_blocks,
                    "periods_by_section": periods_by_section,
                    "metrics_by_section": metrics_by_section,
                    "committed_ledger_digest": committed_ledger_digest,
                    "instructions": audit_instructions,
                }
                return audit_payload, None, set(), "", True
            self.coverage = {
                "status": str(args.get("status") or "complete"),
                "covered_sections": list(args.get("covered_sections") or []),
                "missing_sections": list(args.get("missing_sections") or []),
                "notes": str(args.get("notes") or ""),
            }
            return {"recorded": True, "coverage": self.coverage}, None, set(), "", False

        if tool_name == "schema_spec":
            target_graph = str(args.get("graph") or self.graph)
            if "schema_spec" in self.tool_handlers:
                res = self.tool_handlers["schema_spec"](**args)
                return (dict(res) if isinstance(res, Mapping) else {"spec": res}), None, set(), "", False
            if self.schema_provider is not None:
                return dict(self.schema_provider(target_graph)), None, set(), "", False
            return (
                dict(_DEFAULT_SCHEMA_SPECS.get(target_graph, _DEFAULT_SCHEMA_SPECS["capacity"])),
                None,
                set(),
                "",
                False,
            )

        if tool_name in self.tool_handlers:
            res = self.tool_handlers[tool_name](**args)
            payload = dict(res) if isinstance(res, Mapping) else {"result": res}
            if tool_name == "html_table_and_ixbrl":
                for tbl in payload.get("tables") or ():
                    if isinstance(tbl, Mapping) and tbl.get("table_id"):
                        self._read_html_table_ids.add(str(tbl["table_id"]).strip())
            elif tool_name == "pdf_table_grid" and "page" in args:
                self._pdf_page_last_table_ctx[int(args["page"])] = _extract_pdf_table_ctx(payload)
            return payload, None, set(), "", False

        if tool_name == "doc_outline":
            fmt = self._choose_source_format(str(args.get("source") or "auto"))
            if fmt == "html":
                from finance_report_harness.doc_tools.html_ixbrl import html_outline
                html_txt = self._load_html_text()
                outline_kw = _bind_accepted_kwargs(
                    html_outline,
                    {
                        "exhibit_scopes": self.exhibit_scopes,
                        "exclude_exhibit_roles": self.exclude_exhibit_roles,
                    },
                )
                return {"source": "html", "outline": html_outline(html_txt, **outline_kw)}, None, set(), "", False
            from finance_report_harness.doc_tools.pdf_inspector import pdf_outline
            return {"source": "pdf", "outline": pdf_outline(self._require_pdf_path())}, None, set(), "", False

        if tool_name == "search_source":
            fmt = self._choose_source_format(str(args.get("source") or "auto"))
            query = str(args["query"])
            mode = str(args.get("mode") or "literal")
            max_hits = int(args.get("max_hits", 30))
            if fmt == "html":
                from finance_report_harness.doc_tools.html_ixbrl import search_html
                search_kw = _bind_accepted_kwargs(
                    search_html,
                    {
                        "mode": mode,
                        "max_hits": max_hits,
                        "registry": self.registry,
                        "graph": self.graph,
                        "form": self.form_type,
                        "industry": self.industry,
                        "exhibit_table_roles": self.exhibit_table_roles,
                        "exhibit_scopes": self.exhibit_scopes,
                        "exclude_exhibit_roles": self.exclude_exhibit_roles,
                    },
                )
                hits = search_html(self._load_html_text(), query, **search_kw)
                return {"source": "html", "hits": hits}, None, set(), "", False
            from finance_report_harness.doc_tools.pdf_inspector import search_pdf
            hits = search_pdf(self._require_pdf_path(), query, mode=mode, max_hits=max_hits)
            return {"source": "pdf", "hits": hits}, None, set(), "", False

        if tool_name == "read_pdf_page":
            from finance_report_harness.doc_tools.pdf_inspector import read_pdf_page
            res = read_pdf_page(
                self._require_pdf_path(),
                int(args["page"]),
                **_bind_accepted_kwargs(
                    read_pdf_page,
                    {
                        "registry": self.registry,
                        "graph": self.graph,
                        "form": self.form_type,
                        "industry": self.industry,
                    },
                ),
            )
            return dict(res), None, set(), "", False

        if tool_name == "pdf_table_grid":
            from finance_report_harness.doc_tools.pdf_inspector import pdf_table_grid
            page_num = int(args["page"])
            bbox = tuple(args["bbox"]) if args.get("bbox") is not None else None
            prev_cols = (
                [tuple(pair) for pair in args["prev_header_cols"]]
                if args.get("prev_header_cols") is not None
                else None
            )
            grid_cand: dict[str, Any] = {
                "bbox": bbox,
                "prev_header_cols": prev_cols,
                "registry": self.registry,
                "graph": self.graph,
                "form": self.form_type,
                "industry": self.industry,
            }
            if prev_cols is not None:
                inh_title, inh_headers = self._pdf_page_last_table_ctx.get(page_num - 1, ("", ""))
                grid_cand["inherited_title"] = inh_title
                grid_cand["inherited_headers"] = inh_headers
            res = pdf_table_grid(
                self._require_pdf_path(),
                page_num,
                **_bind_accepted_kwargs(pdf_table_grid, grid_cand),
            )
            res_dict = dict(res)
            self._pdf_page_last_table_ctx[page_num] = _extract_pdf_table_ctx(res_dict)
            return res_dict, None, set(), "", False

        if tool_name == "html_table_and_ixbrl":
            from finance_report_harness.doc_tools.html_ixbrl import extract_html_tables_and_ixbrl
            res = extract_html_tables_and_ixbrl(
                self._load_html_text(),
                **_bind_accepted_kwargs(
                    extract_html_tables_and_ixbrl,
                    {
                        "target_id": args.get("target_id"),
                        "max_tables": int(args.get("max_tables", 20)),
                        "registry": self.registry,
                        "graph": self.graph,
                        "form": self.form_type,
                        "industry": self.industry,
                        "exhibit_table_roles": self.exhibit_table_roles,
                        "exhibit_scopes": self.exhibit_scopes,
                        "exclude_exhibit_roles": self.exclude_exhibit_roles,
                    },
                ),
            )
            for tbl in res.get("tables") or ():
                if isinstance(tbl, Mapping) and tbl.get("table_id"):
                    self._read_html_table_ids.add(str(tbl["table_id"]).strip())
            return dict(res), None, set(), "", False

        return {"error": "unknown_tool", "tool": tool_name}, None, set(), "", True

    def _call_llm(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature_override: Optional[float] = None,
    ):
        eff_temp = self.temperature if temperature_override is None else temperature_override
        chat_kwargs: dict[str, Any] = {
            "tools": tools,
            "temperature": eff_temp,
            "session_key": self.session_key,
            "require_vision": self.has_vision_context,
            "return_route_meta": True,
        }
        if self.allowed_tiers is not None:
            chat_kwargs["allowed_tiers"] = self.allowed_tiers
        if self.exclude_model_families:
            chat_kwargs["exclude_model_families"] = self.exclude_model_families
        if self.avoid_tiers:
            chat_kwargs["avoid_tiers"] = self.avoid_tiers
        if self.max_completion_tokens is not None:
            chat_kwargs["max_completion_tokens"] = self.max_completion_tokens

        chat_fn = self.llm_client.chat
        try:
            sig = inspect.signature(chat_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "deadline" in params or has_var_kw:
                chat_kwargs["deadline"] = self.budget.deadline_monotonic()
        except (TypeError, ValueError):
            pass

        raw = chat_fn(messages, **chat_kwargs)
        if isinstance(raw, tuple) and len(raw) == 3:
            return raw[0], raw[1], raw[2]
        if isinstance(raw, tuple) and len(raw) == 2:
            return raw[0], raw[1], None
        raise ValueError(f"Unexpected llm_client.chat() return value: {type(raw).__name__}")

    def _collect_evidence_refs(self) -> list[dict[str, Any]]:
        list_refs = getattr(self.registry, "list_refs", None)
        if callable(list_refs):
            return [_serialize_ref(ref) for ref in list_refs()]
        return []

    @staticmethod
    def _canonical_payload_sha256(obj: Any) -> str:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _sanitize_route_error(exc: Any) -> str:
        raw = f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
        redacted = re.sub(
            r"(?i)(?:bearer\s+[a-z0-9._-]+|sk-[a-z0-9_-]{6,}|api[_-]?key\s*[:=]\s*[^\s,;\"']+)",
            "[REDACTED]",
            raw,
        )
        redacted = re.sub(r"https?://[^/\s:@]+:[^/\s@]+@", "https://[REDACTED]@", redacted)
        return redacted[:300]

    def _derive_single_permitted_route_defaults(
        self,
        default_tier: Optional[str],
    ) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        from finance_report_harness.llm.openai_client import provider_key
        from finance_report_harness.llm.openai_client import infer_model_family

        cfg = getattr(self.llm_client, "config", None)
        if cfg is None and hasattr(self.llm_client, "_inner"):
            cfg = getattr(getattr(self.llm_client, "_inner", None), "config", None)
        if cfg is None:
            return default_tier, None, None, None

        provs = list(getattr(cfg, "providers", None) or ())
        avoid_set = {str(t).strip() for t in (self.avoid_tiers or ()) if str(t).strip()}
        matched_p = None
        if default_tier:
            cands = [p for p in provs if str(getattr(p, "name", "") or "").strip() == default_tier]
            if len(cands) == 1:
                matched_p = cands[0]
        elif provs:
            cands = [
                p
                for p in provs
                if float(getattr(p, "weight", 0.0) or 0.0) > 0
                and str(getattr(p, "name", "") or "").strip() not in avoid_set
            ]
            if len(cands) == 1:
                matched_p = cands[0]

        if matched_p is not None:
            p_tier = str(getattr(matched_p, "name", "") or "").strip() or default_tier
            p_models = [str(m).strip() for m in (getattr(matched_p, "models", None) or ()) if str(m).strip()]
            p_model = (
                p_models[0]
                if len(p_models) == 1
                else (str(getattr(matched_p, "model", "") or "").strip() or None)
            )
            p_family = infer_model_family(p_model) if p_model else None
            raw_url = str(getattr(matched_p, "base_url", None) or getattr(matched_p, "url", None) or "").strip()
            p_provider = provider_key(raw_url) if raw_url else None
            return p_tier, p_model, p_family, p_provider

        if not provs:
            c_model = str(getattr(cfg, "model", "") or "").strip() or None
            c_family = infer_model_family(c_model) if c_model else None
            c_url = str(getattr(cfg, "base_url", "") or "").strip()
            c_provider = provider_key(c_url) if c_url else None
            return default_tier, c_model, c_family, c_provider

        return default_tier, None, None, None

    def _build_result(
        self,
        status: str,
        *,
        final_response: str = "",
        error: Optional[str] = None,
    ) -> AgentSessionResult:
        proposer_families = sorted({
            str(entry.get("family")).strip()
            for entry in self.route_history
            if entry.get("family") and str(entry.get("family")).strip()
        })
        return AgentSessionResult(
            status=status,
            document_uid=self.document_uid,
            graph=self.graph,
            session_key=self.session_key,
            committed_facts=list(self.committed_facts),
            coverage=dict(self.coverage) if self.coverage is not None else None,
            evidence_refs=self._collect_evidence_refs(),
            usage_summary=self.budget.snapshot(),
            route_history=list(self.route_history),
            proposer_families=proposer_families,
            reconciliation_attempts=self.reconciliation_attempts,
            self_correction_history=list(self.self_correction_history),
            folding_count=self.folding_count,
            duplicate_calls_blocked=self.duplicate_calls_blocked,
            has_vision_context=self.has_vision_context,
            final_response=final_response,
            messages=[dict(m) for m in self.messages],
            error=error,
        )

    def run(self, user_prompt: Optional[str] = None) -> AgentSessionResult:
        """Run the controlled multi-turn Tool-Use extraction loop until completion or budget stop."""
        tools = get_tool_schemas()
        initial_prompt = user_prompt or (
            f"Extract verified {self.graph} facts for document {self.document_uid}. "
            "Inspect the document outline/tables, ground every fact with a ref_id, "
            "submit via submit_facts, visually inspect via render_crop if needed, "
            "and finish by calling declare_coverage."
        )
        self.messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": initial_prompt},
        ]

        final_response = ""
        consecutive_no_commit_turns = 0
        no_tool_call_nudges = 0
        consecutive_json_errors = 0
        consecutive_tool_errors = 0
        while True:
            if not self.budget.can_step():
                status = "partial_verified" if self.committed_facts else "budget_exhausted"
                return self._build_result(status, final_response=final_response)

            self.budget.record_step()
            step_num = self.budget.steps_used
            retry_temp = (
                0.2
                if (no_tool_call_nudges >= 2 or consecutive_json_errors >= 2 or consecutive_tool_errors >= 2)
                else None
            )

            eff_temp = self.temperature if retry_temp is None else retry_temp
            req_sha256 = self._canonical_payload_sha256(
                {"messages": self.messages, "tools": tools, "temperature": eff_temp}
            )
            allowed_list = [str(t).strip() for t in (self.allowed_tiers or ()) if str(t).strip()]
            default_tier = allowed_list[0] if len(allowed_list) == 1 else None
            d_tier, d_model, d_family, d_provider = self._derive_single_permitted_route_defaults(default_tier)
            turn_internal_retry_count = 0

            def _append_internal_retry_attempt(fa: Mapping[str, Any]) -> None:
                nonlocal turn_internal_retry_count
                self.budget.llm_calls += 1
                entry_d: dict[str, Any] = {
                    "request_seq": len(self.route_history) + 1,
                    "step": step_num,
                    "http_retry_count": turn_internal_retry_count,
                    "status": "error",
                    "completion_marker": "error",
                    "error_type": str(fa.get("error_type") or "HTTPAttemptError"),
                    "error": self._sanitize_route_error(fa.get("error") or fa.get("error_type") or "HTTPAttemptError"),
                    "tier": fa.get("tier") or d_tier,
                    "model": fa.get("model") or d_model,
                    "family": fa.get("family") or d_family,
                    "response_model": None,
                    "provider": fa.get("provider") or d_provider,
                    "require_vision": self.has_vision_context,
                    "transient_retry": True,
                    "internal_http_retry": True,
                    "request_sha256": req_sha256,
                    "response_sha256": "",
                }
                turn_internal_retry_count += 1
                if fa.get("admitted_at_monotonic") is not None:
                    entry_d["admitted_at_monotonic"] = fa.get("admitted_at_monotonic")
                if fa.get("completed_at_monotonic") is not None:
                    entry_d["completed_at_monotonic"] = fa.get("completed_at_monotonic")
                self.route_history.append(entry_d)

            def _record_failed_route(exc_obj: Exception) -> None:
                for fa_entry in (getattr(exc_obj, "_failed_route_attempts", None) or ()):
                    if isinstance(fa_entry, Mapping):
                        _append_internal_retry_attempt(fa_entry)
                term_att = getattr(exc_obj, "_terminal_route_attempt", None)
                t_map = term_att if isinstance(term_att, Mapping) else {}
                self.budget.llm_calls += 1
                err_entry: dict[str, Any] = {
                    "request_seq": len(self.route_history) + 1,
                    "step": step_num,
                    "http_retry_count": turn_internal_retry_count,
                    "status": "error",
                    "completion_marker": "error",
                    "error_type": type(exc_obj).__name__,
                    "error": self._sanitize_route_error(exc_obj),
                    "tier": t_map.get("tier") or d_tier,
                    "model": t_map.get("model") or d_model,
                    "family": t_map.get("family") or d_family,
                    "response_model": None,
                    "provider": t_map.get("provider") or d_provider,
                    "require_vision": self.has_vision_context,
                    "request_sha256": req_sha256,
                    "response_sha256": "",
                }
                if t_map.get("admitted_at_monotonic") is not None:
                    err_entry["admitted_at_monotonic"] = t_map.get("admitted_at_monotonic")
                if t_map.get("completed_at_monotonic") is not None:
                    err_entry["completed_at_monotonic"] = t_map.get("completed_at_monotonic")
                self.route_history.append(err_entry)

            try:
                reply, usage, route_meta = self._call_llm(
                    self.messages,
                    tools,
                    temperature_override=retry_temp,
                )
            except RouteUnavailableError as exc:
                _record_failed_route(exc)
                status = "partial_verified" if self.committed_facts else "route_unavailable"
                return self._build_result(status, final_response=final_response, error=str(exc))
            except (AdmissionTimeout, TimeoutError) as exc:
                _record_failed_route(exc)
                if self.budget.remaining_wall_seconds() <= 0:
                    status = "partial_verified" if self.committed_facts else "budget_exhausted"
                    return self._build_result(status, final_response=final_response, error=str(exc))
                raise
            except Exception as exc:
                _record_failed_route(exc)
                raise

            if isinstance(route_meta, Mapping):
                raw_failed_attempts = route_meta.get("failed_attempts") or ()
                r_tier = route_meta.get("tier")
                r_model = route_meta.get("model")
                r_family = route_meta.get("family")
                r_resp_model = route_meta.get("response_model")
                r_provider = route_meta.get("provider")
                r_adm_at = route_meta.get("admitted_at_monotonic")
                r_comp_at = route_meta.get("completed_at_monotonic")
            elif route_meta is not None:
                raw_failed_attempts = getattr(route_meta, "failed_attempts", None) or ()
                r_tier = getattr(route_meta, "tier", None)
                r_model = getattr(route_meta, "model", None)
                r_family = getattr(route_meta, "family", None)
                r_resp_model = getattr(route_meta, "response_model", None)
                r_provider = getattr(route_meta, "provider", None)
                r_adm_at = getattr(route_meta, "admitted_at_monotonic", None)
                r_comp_at = getattr(route_meta, "completed_at_monotonic", None)
            else:
                raw_failed_attempts = ()
                r_tier = d_tier
                r_model = d_model
                r_family = d_family
                r_resp_model = None
                r_provider = d_provider
                r_adm_at = None
                r_comp_at = None

            for fa_entry in raw_failed_attempts:
                if isinstance(fa_entry, Mapping):
                    _append_internal_retry_attempt(fa_entry)

            self.budget.record_usage(usage)
            assistant_msg = _normalize_assistant_message(reply, step_num)
            tool_calls = assistant_msg.get("tool_calls") or []
            completion_marker = "tool_calls" if tool_calls else "stop"
            resp_sha256 = self._canonical_payload_sha256(reply)
            ok_entry: dict[str, Any] = {
                "request_seq": len(self.route_history) + 1,
                "step": step_num,
                "http_retry_count": turn_internal_retry_count,
                "status": "completed",
                "completion_marker": completion_marker,
                "tier": r_tier,
                "model": r_model,
                "family": r_family,
                "response_model": r_resp_model,
                "provider": r_provider,
                "require_vision": self.has_vision_context,
                "request_sha256": req_sha256,
                "response_sha256": resp_sha256,
            }
            if r_adm_at is not None:
                ok_entry["admitted_at_monotonic"] = r_adm_at
            if r_comp_at is not None:
                ok_entry["completed_at_monotonic"] = r_comp_at
            self.route_history.append(ok_entry)

            self.messages.append(assistant_msg)
            final_response = str(assistant_msg.get("content") or "")

            tool_calls = assistant_msg.get("tool_calls") or []
            if not tool_calls:
                if self.require_completeness_audit and self.coverage is None:
                    if len(final_response) > 800:
                        assistant_msg["content"] = final_response[:400] + "\n...[truncated unparsed response]"
                    if no_tool_call_nudges < 3 and self.budget.can_step():
                        no_tool_call_nudges += 1
                        self.messages.append({
                            "role": "user",
                            "content": (
                                "No structured tool call was parsed from your last response, and "
                                "`declare_coverage` has not been called yet. Do NOT output tool calls as "
                                "plain text — invoke `submit_facts` using structured tool calls in compact "
                                "batches of <= 20 facts per call, then call `declare_coverage` when finished."
                            ),
                        })
                        continue
                    status = "partial_verified" if self.committed_facts else "budget_exhausted"
                    return self._build_result(
                        status,
                        final_response=final_response,
                        error="ended_without_declare_coverage",
                    )
                return self._build_result("completed", final_response=final_response)

            no_tool_call_nudges = 0
            pending_vision_messages: list[dict[str, Any]] = []
            turn_committed_refs: set[str] = set()
            turn_fold_notes: list[str] = []
            coverage_declared_this_turn = False
            had_rejection_this_turn = False

            for tc in tool_calls:
                tc_id = tc["id"]
                tool_name = tc["function"]["name"]
                raw_args = tc["function"]["arguments"]
                try:
                    parsed_args = json.loads(raw_args) if raw_args else {}
                    if not isinstance(parsed_args, dict):
                        raise ValueError("tool arguments must be a JSON object")
                except (TypeError, ValueError) as exc:
                    consecutive_json_errors += 1
                    raw_len = len(str(raw_args or ""))
                    if isinstance(raw_args, str) and raw_len > 600:
                        tc["function"]["arguments"] = raw_args[:300] + "...[truncated_invalid_json]"
                    err_payload = {
                        "error": "invalid_json_arguments",
                        "tool": tool_name,
                        "message": (
                            f"{exc}. Tool arguments ({raw_len} chars) failed JSON parsing (likely truncated). "
                            "Immediately resubmit in smaller batches of AT MOST 20 facts per submit_facts call!"
                        ),
                    }
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": tool_name,
                        "content": json.dumps(err_payload, ensure_ascii=False),
                    })
                    had_rejection_this_turn = True
                    continue
                consecutive_json_errors = 0

                call_key = (tool_name, _canonical_args(parsed_args))
                if call_key in self._seen_tool_calls:
                    self.duplicate_calls_blocked += 1
                    dup_payload = {
                        "error": "duplicate_tool_call",
                        "tool": tool_name,
                        "message": (
                            f"Duplicate identical call to '{tool_name}' blocked. "
                            "Reuse the earlier tool result or pass different arguments."
                        ),
                    }
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": tool_name,
                        "content": json.dumps(dup_payload, ensure_ascii=False),
                    })
                    continue

                self._seen_tool_calls.add(call_key)
                self._call_key_by_tool_call_id[tc_id] = call_key
                try:
                    payload, vision_msg, newly_committed, fold_note, had_rej = self._dispatch_tool(
                        tool_name, parsed_args
                    )
                    consecutive_tool_errors = 0
                except Exception as exc:
                    consecutive_tool_errors += 1
                    if isinstance(raw_args, str) and len(raw_args) > 600:
                        tc["function"]["arguments"] = raw_args[:300] + "...[truncated_tool_error]"
                    payload = {
                        "error": "tool_execution_error",
                        "tool": tool_name,
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    }
                    vision_msg = None
                    newly_committed = set()
                    fold_note = ""
                    had_rej = True

                if tool_name == "declare_coverage" and payload.get("status") == "completeness_audit_required":
                    self._seen_tool_calls.discard(call_key)
                if tool_name == "declare_coverage" and not payload.get("error"):
                    coverage_declared_this_turn = True
                if had_rej:
                    had_rejection_this_turn = True
                if vision_msg is not None:
                    pending_vision_messages.append(vision_msg)
                if newly_committed:
                    turn_committed_refs.update(newly_committed)
                    if fold_note:
                        turn_fold_notes.append(fold_note)

                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": tool_name,
                    "content": json.dumps(payload, ensure_ascii=False, default=str),
                })

            if pending_vision_messages:
                self.messages.extend(pending_vision_messages)

            if turn_committed_refs:
                consecutive_no_commit_turns = 0
                summary_note = "; ".join(turn_fold_notes) if turn_fold_notes else "facts committed"
                unfolded_before = {
                    str(m.get("tool_call_id"))
                    for m in self.messages
                    if m.get("role") == "tool"
                    and m.get("tool_call_id")
                    and not (isinstance(m.get("content"), str) and m["content"].lstrip().startswith(FOLDED_RECEIPT_PREFIX))
                }
                folded_msgs, folded_now = fold_committed_tool_messages(
                    self.messages,
                    self.committed_ref_ids,
                    summary_note,
                    require_all_refs_committed=True,
                )
                if message_char_length(folded_msgs) > 240_000:
                    folded_msgs, extra_folded = fold_committed_tool_messages(
                        folded_msgs,
                        self.committed_ref_ids,
                        summary_note,
                        require_all_refs_committed=False,
                        protected_tail_tool_messages=3,
                    )
                    folded_now += extra_folded
                self.messages = folded_msgs
                self.folding_count += folded_now
                if folded_now:
                    for m in self.messages:
                        if (
                            m.get("role") == "tool"
                            and m.get("tool_call_id") in unfolded_before
                            and isinstance(m.get("content"), str)
                            and m["content"].lstrip().startswith(FOLDED_RECEIPT_PREFIX)
                        ):
                            old_key = self._call_key_by_tool_call_id.get(str(m.get("tool_call_id")))
                            if old_key is not None:
                                self._seen_tool_calls.discard(old_key)
            else:
                consecutive_no_commit_turns += 1
                if consecutive_no_commit_turns in (8, 16) and not coverage_declared_this_turn:
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "Focus reminder: you have spent many consecutive turns reading without calling "
                            "submit_facts. Stop browsing unrelated pages, immediately call submit_facts with all "
                            "verified facts from the key tables already inspected, and finish with declare_coverage."
                        ),
                    })

            if coverage_declared_this_turn and not had_rejection_this_turn:
                return self._build_result("completed", final_response=final_response)
