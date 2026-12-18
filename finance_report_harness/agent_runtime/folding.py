"""Working-memory folding for committed tool evidence and vision crops."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional, Sequence

FOLDED_RECEIPT_PREFIX = "[Folded committed evidence:"
_NON_FOLDABLE_TOOL_NAMES = frozenset({
    "submit_facts",
    "declare_coverage",
    "schema_spec",
    "doc_outline",
    "search_source",
})
_REF_ID_TAG_RE = re.compile(r"\bref_id=([A-Za-z0-9_.:-]+)")
_REF_TOKEN_RE = re.compile(r"\bref_\d+\b")


def _collect_refs_from_json(value: Any, out: set[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in ("ref_id", "evidence_ref_id") and isinstance(item, str) and item.strip():
                out.add(item.strip())
            elif key in ("ref_ids", "evidence_ref_ids") and isinstance(item, list):
                for entry in item:
                    if isinstance(entry, str) and entry.strip():
                        out.add(entry.strip())
            else:
                _collect_refs_from_json(item, out)
    elif isinstance(value, list):
        for item in value:
            _collect_refs_from_json(item, out)


def _extract_metadata_refs(msg: Mapping[str, Any]) -> set[str]:
    refs: set[str] = set()
    for key in ("ref_id", "evidence_ref_id"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            refs.add(val.strip())
    for key in ("ref_ids", "_ref_ids", "evidence_ref_ids"):
        val = msg.get(key)
        if isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                if isinstance(item, str) and item.strip():
                    refs.add(item.strip())
    return refs


def _has_image_part(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for part in content:
        if isinstance(part, Mapping) and part.get("type") in ("image_url", "input_image"):
            return True
    return False


def _extract_refs_from_text(text: str) -> set[str]:
    refs: set[str] = set()
    for match in _REF_ID_TAG_RE.findall(text):
        refs.add(match)
    for match in _REF_TOKEN_RE.findall(text):
        refs.add(match)
    return refs


def _is_submit_facts_payload(parsed: Any) -> bool:
    return (
        isinstance(parsed, Mapping)
        and "accepted" in parsed
        and "rejected" in parsed
    ) or (
        isinstance(parsed, Mapping)
        and "accepted_count" in parsed
        and "rejected_count" in parsed
    )


def _extract_tool_message_refs(msg: Mapping[str, Any]) -> set[str]:
    name = str(msg.get("name") or "").strip()
    if name in _NON_FOLDABLE_TOOL_NAMES:
        return set()
    content = msg.get("content")
    if isinstance(content, str) and content.lstrip().startswith(FOLDED_RECEIPT_PREFIX):
        return set()

    refs = _extract_metadata_refs(msg)
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                parsed = None
            if parsed is not None:
                if _is_submit_facts_payload(parsed):
                    return set()
                _collect_refs_from_json(parsed, refs)
        refs.update(_extract_refs_from_text(content))
    elif isinstance(content, (dict, list)):
        if _is_submit_facts_payload(content):
            return set()
        _collect_refs_from_json(content, refs)
    return refs


def _extract_user_image_message_refs(msg: Mapping[str, Any]) -> set[str]:
    content = msg.get("content")
    if isinstance(content, str) and content.lstrip().startswith(FOLDED_RECEIPT_PREFIX):
        return set()
    meta_refs = _extract_metadata_refs(msg)
    has_image = _has_image_part(content)
    if not has_image and not meta_refs:
        return set()

    refs = set(meta_refs)
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, Mapping):
                continue
            refs.update(_extract_metadata_refs(part))
            text = part.get("text")
            if isinstance(text, str):
                refs.update(_extract_refs_from_text(text))
    elif isinstance(content, str):
        refs.update(_extract_refs_from_text(content))
    return refs


_TABLE_META_TOOL_NAMES = frozenset({
    "pdf_table_grid",
    "html_table_and_ixbrl",
})
_UNIT_HINT_RE = re.compile(
    r"(?:单位|币种|Unit|Currency|in\s+thousands|in\s+millions|in\s+billions|万元|亿元|千元|元|港元|美元|USD|RMB|HKD)[^\n;；。]{0,40}",
    re.IGNORECASE,
)


def _extract_table_continuity_meta(msg: Mapping[str, Any]) -> dict[str, Any]:
    """Extract compact page/table/header/unit/col_bounds hints for cross-page alignment."""
    tool_name = str(msg.get("name") or "").strip()
    if tool_name not in _TABLE_META_TOOL_NAMES:
        return {}
    content = msg.get("content")
    parsed: Any = None
    if isinstance(content, Mapping):
        parsed = content
    elif isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                parsed = None
    if not isinstance(parsed, Mapping):
        return {}

    meta: dict[str, Any] = {}
    if parsed.get("page") is not None:
        meta["page"] = parsed.get("page")
    if parsed.get("table_id"):
        meta["table_id"] = str(parsed["table_id"])[:64]

    tables = parsed.get("tables")
    table_obj: Optional[Mapping[str, Any]] = None
    if isinstance(tables, list) and tables and isinstance(tables[0], Mapping):
        table_obj = tables[0]
        if "table_id" not in meta and table_obj.get("table_id"):
            meta["table_id"] = str(table_obj["table_id"])[:64]

    col_bounds = parsed.get("col_bounds")
    if col_bounds is None and table_obj is not None:
        col_bounds = table_obj.get("col_bounds")
    if isinstance(col_bounds, list) and col_bounds:
        compact_bounds = []
        for pair in col_bounds[:16]:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                try:
                    compact_bounds.append([round(float(pair[0]), 1), round(float(pair[1]), 1)])
                except (TypeError, ValueError):
                    continue
        if compact_bounds:
            meta["col_bounds"] = compact_bounds

    headers: list[str] = []
    for src in (parsed, table_obj):
        if not isinstance(src, Mapping):
            continue
        hp = src.get("header_paths")
        if isinstance(hp, list) and hp and not headers:
            for item in hp[:12]:
                if isinstance(item, list):
                    joined = " / ".join(str(x).strip() for x in item if str(x).strip())
                else:
                    joined = str(item).strip()
                if joined:
                    headers.append(joined[:48])
        rows = src.get("rows")
        if isinstance(rows, list) and rows and not headers:
            first_row = rows[0]
            if isinstance(first_row, list):
                for cell in first_row[:12]:
                    txt = (
                        str(cell.get("text") or "").strip()
                        if isinstance(cell, Mapping)
                        else str(cell).strip()
                    )
                    if txt:
                        headers.append(txt[:48])
            elif isinstance(first_row, Mapping):
                cells = first_row.get("cells")
                if isinstance(cells, list):
                    for cell in cells[:12]:
                        txt = (
                            str(cell.get("text") or "").strip()
                            if isinstance(cell, Mapping)
                            else str(cell).strip()
                        )
                        if txt:
                            headers.append(txt[:48])
    if headers:
        meta["headers"] = headers[:12]

    unit_val = parsed.get("unit") or (table_obj.get("unit") if table_obj else None)
    if isinstance(unit_val, str) and unit_val.strip():
        meta["unit"] = unit_val.strip()[:48]
    elif isinstance(parsed.get("units"), Mapping) and parsed["units"]:
        unit_vals = [str(v).strip() for v in list(parsed["units"].values())[:4] if str(v).strip()]
        if unit_vals:
            meta["unit"] = ",".join(unit_vals)[:48]
    else:
        for src in (parsed, table_obj):
            if not isinstance(src, Mapping):
                continue
            for key in ("caption", "title", "context", "header_text"):
                val = src.get(key)
                if isinstance(val, str):
                    m = _UNIT_HINT_RE.search(val)
                    if m:
                        meta["unit"] = m.group(0).strip()[:48]
                        break
            if "unit" in meta:
                break

    return meta


def _format_receipt(
    matched_refs: Sequence[str],
    summary_note: str,
    continuity_meta: Optional[Mapping[str, Any]] = None,
) -> str:
    note = (summary_note or "committed").strip()
    if continuity_meta:
        meta_json = json.dumps(continuity_meta, ensure_ascii=False, separators=(",", ":"))
        if len(meta_json) > 360:
            meta_json = meta_json[:357] + "..."
        return f"{FOLDED_RECEIPT_PREFIX} {', '.join(matched_refs)} | {note} | meta={meta_json}]"
    return f"{FOLDED_RECEIPT_PREFIX} {', '.join(matched_refs)} | {note}]"


def fold_committed_tool_messages(
    messages: list[dict],
    committed_ref_ids: set[str],
    summary_note: str,
    *,
    require_all_refs_committed: bool = False,
    protected_tail_tool_messages: int = 0,
) -> tuple[list[dict], int]:
    """Fold verbose tool outputs and vision crop messages whose refs are committed.

    Replaces raw page/table ``tool`` messages and attached base64 ``image_url``
    ``user`` messages tagged with committed ``ref_id``s with compact one-line
    receipts while preserving active uncommitted cross-page table context.

    When ``require_all_refs_committed=True``, a multi-ref ``tool`` message (such
    as a full PDF page or HTML table) is only folded once ALL of its registered
    ``ref_id``s are in ``committed_ref_ids``, preventing premature table erasure
    between compact ``submit_facts`` batches.

    Returns ``(new_messages, folded_count)`` without mutating ``messages``.
    """
    committed = {str(r).strip() for r in (committed_ref_ids or ()) if str(r).strip()}
    if not committed:
        return [dict(m) for m in messages], 0

    protected_indices: set[int] = set()
    if protected_tail_tool_messages > 0:
        foldable_tool_idxs = [
            idx
            for idx, m in enumerate(messages)
            if m.get("role") == "tool" and _extract_tool_message_refs(m)
        ]
        protected_indices.update(foldable_tool_idxs[-int(protected_tail_tool_messages) :])

    folded_messages: list[dict] = []
    folded_count = 0

    for idx, msg in enumerate(messages):
        role = msg.get("role")
        if role == "tool":
            if idx in protected_indices:
                folded_messages.append(dict(msg))
                continue
            refs = _extract_tool_message_refs(msg)
            matched = sorted(refs & committed)
            can_fold = (bool(refs) and refs.issubset(committed)) if require_all_refs_committed else bool(matched)
            if can_fold and matched:
                continuity_meta = _extract_table_continuity_meta(msg)
                replacement = {
                    "role": "tool",
                    "tool_call_id": msg.get("tool_call_id"),
                    "content": _format_receipt(matched, summary_note, continuity_meta),
                }
                if "name" in msg:
                    replacement["name"] = msg["name"]
                folded_messages.append(replacement)
                folded_count += 1
                continue
        elif role == "user":
            refs = _extract_user_image_message_refs(msg)
            matched = sorted(refs & committed)
            if matched:
                folded_messages.append({
                    "role": "user",
                    "content": _format_receipt(matched, summary_note),
                })
                folded_count += 1
                continue
        folded_messages.append(dict(msg))

    return folded_messages, folded_count


def message_char_length(messages: Sequence[Mapping[str, Any]]) -> int:
    """Measure total serialized character length of a conversation's messages."""
    return len(json.dumps(list(messages), ensure_ascii=False, default=str))
