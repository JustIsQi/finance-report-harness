"""Session-scoped read-only evidence registry and anchor verification."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import re
from typing import Any, Optional

VALID_EVIDENCE_KINDS = frozenset({
    "pdf_line",
    "pdf_cell",
    "pdf_crop",
    "html_cell",
    "html_text",
    "ixbrl_fact",
})

_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９，．％＋－（）",
    "0123456789,.%+-()",
)
_MINUS_TRANS = str.maketrans("−–—﹣", "----")
_CURRENCY_RE = re.compile(r"(?:US|HK|CN|RMB|USD|HKD|EUR|GBP|JPY)?[$¥￥€£]|RMB|USD|HKD|CNY", re.I)
# Matches numeric tokens including optional accounting parentheses, signs, commas, decimals, and trailing %
_NUM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9.])"
    r"(?:\(\s*\d[\d,]*(?:\.\d+)?\s*%?\s*\)|[+-]?\d[\d,]*(?:\.\d+)?%?)"
    r"(?![A-Za-z0-9.])"
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_text(text: str) -> str:
    cleaned = str(text or "").translate(_FULLWIDTH_TRANS).translate(_MINUS_TRANS)
    cleaned = cleaned.replace("\u00a0", " ").replace("\u2009", " ").replace("\u202f", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


def _parse_numeric_token(raw: str) -> Optional[Decimal]:
    """Parse a single numeric token (supporting commas, currency symbols, %, and accounting parens)."""
    s = _normalize_text(raw)
    if not s:
        return None
    s = _CURRENCY_RE.sub("", s).strip()
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    if s.endswith("%"):
        s = s[:-1].strip()
    s = s.replace(",", "").replace(" ", "")
    if not s or not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        return None
    try:
        val = Decimal(s)
    except InvalidOperation:
        return None
    if negative and val > 0:
        val = -val
    return val


def _extract_numeric_tokens(text: str) -> list[tuple[str, Decimal]]:
    """Extract (normalized_token_str, Decimal) pairs from free text."""
    norm = _normalize_text(text)
    if not norm:
        return []
    out: list[tuple[str, Decimal]] = []
    for match in _NUM_TOKEN_RE.finditer(norm):
        tok = match.group(0)
        val = _parse_numeric_token(tok)
        if val is not None:
            digits = tok.replace(",", "").replace(" ", "").strip("()%+-")
            out.append((digits, val))
    return out


def _collect_meta_strings_and_numbers(meta: Optional[dict[str, Any]]) -> tuple[list[str], list[Decimal]]:
    if not isinstance(meta, dict):
        return [], []
    texts: list[str] = []
    nums: list[Decimal] = []
    for key in ("raw_text", "scaled_value", "concept", "unit", "context_ref"):
        val = meta.get(key)
        if val is None:
            continue
        if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
            try:
                nums.append(Decimal(str(val)))
            except InvalidOperation:
                pass
            texts.append(str(val))
        else:
            s = str(val)
            texts.append(s)
            parsed = _parse_numeric_token(s)
            if parsed is not None:
                nums.append(parsed)
            else:
                nums.extend(v for _, v in _extract_numeric_tokens(s))
    return texts, nums


@dataclass
class EvidenceRef:
    ref_id: str
    document_uid: str
    source_sha256: str
    kind: str
    page: Optional[int]
    bbox: Optional[tuple[float, float, float, float]]
    dom_id: Optional[str]
    row: Optional[int]
    col: Optional[int]
    text: str
    text_sha256: str
    ixbrl_meta: Optional[dict[str, Any]] = None
    crop_sha256: Optional[str] = None
    table_id: Optional[str] = None
    source_role: Optional[str] = None
    source_title: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ref_id": self.ref_id,
            "document_uid": self.document_uid,
            "source_sha256": self.source_sha256,
            "kind": self.kind,
            "page": self.page,
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "dom_id": self.dom_id,
            "row": self.row,
            "col": self.col,
            "text": self.text,
            "text_sha256": self.text_sha256,
            "ixbrl_meta": dict(self.ixbrl_meta) if isinstance(self.ixbrl_meta, dict) else self.ixbrl_meta,
            "crop_sha256": self.crop_sha256,
        }
        if self.table_id is not None:
            out["table_id"] = self.table_id
        if self.source_role is not None:
            out["source_role"] = self.source_role
        if self.source_title is not None:
            out["source_title"] = self.source_title
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvidenceRef":
        bbox_raw = data.get("bbox")
        bbox = tuple(float(v) for v in bbox_raw) if bbox_raw is not None else None
        raw_tid = data.get("table_id")
        raw_role = data.get("source_role")
        raw_title = data.get("source_title")
        return cls(
            ref_id=str(data["ref_id"]),
            document_uid=str(data["document_uid"]),
            source_sha256=str(data["source_sha256"]),
            kind=str(data["kind"]),
            page=data.get("page"),
            bbox=bbox,  # type: ignore[arg-type]
            dom_id=data.get("dom_id"),
            row=data.get("row"),
            col=data.get("col"),
            text=str(data.get("text") or ""),
            text_sha256=str(data.get("text_sha256") or _sha256_text(str(data.get("text") or ""))),
            ixbrl_meta=data.get("ixbrl_meta"),
            crop_sha256=data.get("crop_sha256"),
            table_id=str(raw_tid) if raw_tid is not None else None,
            source_role=str(raw_role) if raw_role is not None else None,
            source_title=str(raw_title) if raw_title is not None else None,
        )


class EvidenceRegistry:
    """In-memory session registry assigning deterministic ref_0001.. IDs to read-only evidence."""

    def __init__(
        self,
        document_uid: str,
        source_sha256: str,
        *,
        derived_render: bool = False,
    ) -> None:
        self.document_uid = str(document_uid)
        self.source_sha256 = str(source_sha256)
        self.derived_render = bool(derived_render)
        self._refs: dict[str, EvidenceRef] = {}
        self._page_vision_status: dict[int, bool] = {}
        self._counter = 0
        self._prefix_counters: dict[str, int] = {}

    def record_page_vision_status(self, page: int, needs_vision: bool) -> None:
        """Record whether a 1-indexed PDF page is image/scan-only (`needs_vision=True`)."""
        self._page_vision_status[int(page)] = bool(needs_vision)

    def page_needs_vision(self, page: Optional[int]) -> Optional[bool]:
        """Return recorded `needs_vision` flag for `page`, or None if never inspected."""
        if page is None:
            return None
        return self._page_vision_status.get(int(page))

    def page_has_text_refs(self, page: Optional[int]) -> bool:
        """Return True if any non-empty native text ref (`pdf_line`/`pdf_cell`) exists on `page`."""
        if page is None:
            return False
        target = int(page)
        for ref in self._refs.values():
            if ref.page == target and ref.kind in ("pdf_line", "pdf_cell") and ref.text.strip():
                return True
        return False

    def register(
        self,
        kind: str,
        *,
        text: str = "",
        page: Optional[int] = None,
        bbox: Optional[tuple[float, float, float, float]] = None,
        dom_id: Optional[str] = None,
        row: Optional[int] = None,
        col: Optional[int] = None,
        ixbrl_meta: Optional[dict[str, Any]] = None,
        crop_sha256: Optional[str] = None,
        source_sha256: Optional[str] = None,
        table_id: Optional[str] = None,
        source_role: Optional[str] = None,
        source_title: Optional[str] = None,
        document_uid: Optional[str] = None,
        ref_id_prefix: str = "ref",
    ) -> EvidenceRef:
        if kind not in VALID_EVIDENCE_KINDS:
            raise ValueError(f"Unsupported evidence kind: {kind!r}")
        prefix = str(ref_id_prefix or "ref").strip() or "ref"
        if prefix == "ref":
            self._counter += 1
            while f"ref_{self._counter:04d}" in self._refs:
                self._counter += 1
            ref_id = f"ref_{self._counter:04d}"
        else:
            cnt = self._prefix_counters.get(prefix, 0) + 1
            while f"{prefix}_{cnt:04d}" in self._refs:
                cnt += 1
            self._prefix_counters[prefix] = cnt
            ref_id = f"{prefix}_{cnt:04d}"
        norm_bbox: Optional[tuple[float, float, float, float]] = None
        if bbox is not None:
            if len(bbox) != 4:
                raise ValueError(f"bbox must have 4 coordinates, got {len(bbox)}")
            norm_bbox = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
        text_str = str(text if text is not None else "")
        ref = EvidenceRef(
            ref_id=ref_id,
            kind=kind,
            document_uid=str(document_uid if document_uid is not None else self.document_uid),
            source_sha256=str(source_sha256 if source_sha256 is not None else self.source_sha256),
            page=int(page) if page is not None else None,
            bbox=norm_bbox,
            dom_id=str(dom_id) if dom_id is not None else None,
            row=int(row) if row is not None else None,
            col=int(col) if col is not None else None,
            text=text_str,
            text_sha256=_sha256_text(text_str),
            ixbrl_meta=dict(ixbrl_meta) if isinstance(ixbrl_meta, dict) else ixbrl_meta,
            crop_sha256=str(crop_sha256) if crop_sha256 is not None else None,
            table_id=str(table_id) if table_id is not None else None,
            source_role=str(source_role) if source_role is not None else None,
            source_title=str(source_title) if source_title is not None else None,
        )
        self._refs[ref_id] = ref
        return ref

    def merge_from(self, other_registry: "EvidenceRegistry") -> dict[str, str]:
        remap: dict[str, str] = {}
        for page_k, status_v in getattr(other_registry, "_page_vision_status", {}).items():
            if page_k not in self._page_vision_status:
                self._page_vision_status[page_k] = bool(status_v)
        for orig_id, orig_ref in getattr(other_registry, "_refs", {}).items():
            target_id = orig_id
            if target_id in self._refs:
                prefix = orig_id.rsplit("_", 1)[0] if "_" in orig_id else "ref"
                cnt = (self._counter if prefix == "ref" else self._prefix_counters.get(prefix, 0)) + 1
                while f"{prefix}_{cnt:04d}" in self._refs:
                    cnt += 1
                target_id = f"{prefix}_{cnt:04d}"
                if prefix == "ref":
                    self._counter = cnt
                else:
                    self._prefix_counters[prefix] = cnt
                remap[orig_id] = target_id
            else:
                m = re.fullmatch(r"(.+)_(\d+)", target_id)
                if m:
                    prefix, num = m.group(1), int(m.group(2))
                    if prefix == "ref":
                        self._counter = max(self._counter, num)
                    else:
                        self._prefix_counters[prefix] = max(self._prefix_counters.get(prefix, 0), num)
            copied = EvidenceRef(
                ref_id=target_id,
                document_uid=orig_ref.document_uid,
                source_sha256=orig_ref.source_sha256,
                kind=orig_ref.kind,
                page=orig_ref.page,
                bbox=orig_ref.bbox,
                dom_id=orig_ref.dom_id,
                row=orig_ref.row,
                col=orig_ref.col,
                text=orig_ref.text,
                text_sha256=orig_ref.text_sha256,
                ixbrl_meta=dict(orig_ref.ixbrl_meta) if isinstance(orig_ref.ixbrl_meta, dict) else orig_ref.ixbrl_meta,
                crop_sha256=orig_ref.crop_sha256,
                table_id=orig_ref.table_id,
                source_role=orig_ref.source_role,
                source_title=orig_ref.source_title,
            )
            self._refs[target_id] = copied
        return remap

    def source_role_summary(self) -> dict[str, Any]:
        by_role: dict[str, int] = {}
        unknown_count = 0
        untagged_count = 0
        for ref in self._refs.values():
            role_val = str(ref.source_role or "").strip()
            if not role_val:
                untagged_count += 1
                key = "untagged"
            else:
                key = role_val
                if key == "unknown":
                    unknown_count += 1
            by_role[key] = by_role.get(key, 0) + 1
        return {
            "total_refs": len(self._refs),
            "unknown_count": unknown_count,
            "untagged_count": untagged_count,
            "by_role": by_role,
        }

    def get(self, ref_id: str) -> Optional[EvidenceRef]:
        if not ref_id:
            return None
        return self._refs.get(str(ref_id))

    def list_refs(self) -> list[EvidenceRef]:
        return list(self._refs.values())

    def _verify_wrapped_pdf_continuation(
        self,
        ref: EvidenceRef,
        raw_str: str,
        target_num: Optional[Decimal],
    ) -> bool:
        """Verify values wrapped inside or across vertically adjacent same-column PDF cells/lines."""
        if ref.kind not in ("pdf_cell", "pdf_line") or not isinstance(ref.page, int):
            return False

        compact_raw = re.sub(r"\s+", "", _normalize_text(raw_str)).casefold()
        if not compact_raw and target_num is None:
            return False

        # 1. Intra-cell line-wrap whitespace (e.g. '102.5 9%' -> '102.59%', '境内 自然人' -> '境内自然人')
        if ref.kind == "pdf_cell":
            compact_cell = re.sub(r"\s+", "", _normalize_text(ref.text))
            if target_num is not None:
                if _parse_numeric_token(compact_cell) == target_num:
                    return True
            else:
                if compact_raw and compact_raw in compact_cell.casefold():
                    return True

        # 2. Multi-row same-column pdf_cell continuation (e.g. '5,000,000.0' + '0', wrapped business_scope)
        if ref.kind == "pdf_cell" and isinstance(ref.row, int) and isinstance(ref.col, int):
            cands = [
                cand
                for cand in self._refs.values()
                if cand.kind == "pdf_cell"
                and cand.page == ref.page
                and cand.col == ref.col
                and isinstance(cand.row, int)
                and ref.row < cand.row <= ref.row + 5
                and (not ref.dom_id or not cand.dom_id or cand.dom_id == ref.dom_id)
                and cand.table_id == ref.table_id
                and cand.source_role == ref.source_role
            ]
            cands.sort(key=lambda c: c.row or 0)
            acc = ref.text
            prev_row = ref.row
            steps = 0
            for cand in cands:
                if steps >= 4:
                    break
                c_row = cand.row if cand.row is not None else prev_row
                if c_row - prev_row > 2 or not cand.text.strip():
                    break
                if target_num is not None:
                    if not re.match(r"^[+\-($¥￥€£\s]*\d", ref.text):
                        break
                    if not re.fullmatch(r"[\d.%)\s]{1,8}", cand.text.strip()):
                        break
                acc = acc + cand.text
                prev_row = c_row
                steps += 1
                compact_acc = re.sub(r"\s+", "", _normalize_text(acc))
                if target_num is not None:
                    if _parse_numeric_token(compact_acc) == target_num:
                        return True
                else:
                    if compact_raw and compact_raw in compact_acc.casefold():
                        return True

        # 3. Multi-line same-column narrow pdf_line continuation (e.g. '自有' + '资金' + '及借' + '款')
        if ref.kind == "pdf_line" and ref.bbox is not None and (ref.bbox[2] - ref.bbox[0]) <= 110.0:
            rx0, ry0, _rx1, ry1 = ref.bbox
            cands = [
                cand
                for cand in self._refs.values()
                if cand.kind == "pdf_line"
                and cand.ref_id != ref.ref_id
                and cand.page == ref.page
                and cand.bbox is not None
                and (cand.bbox[2] - cand.bbox[0]) <= 110.0
                and 0.0 <= (cand.bbox[1] - ry0) <= 65.0
                and abs(cand.bbox[0] - rx0) <= 12.0
                and cand.table_id == ref.table_id
                and cand.source_role == ref.source_role
            ]
            cands.sort(key=lambda c: (c.bbox[1] if c.bbox else 0.0, c.bbox[0] if c.bbox else 0.0))
            acc = ref.text
            prev_y1 = ry1
            steps = 0
            for cand in cands:
                if steps >= 4 or cand.bbox is None:
                    break
                if (cand.bbox[1] - prev_y1) > 20.0 or not cand.text.strip():
                    break
                if target_num is not None and not re.fullmatch(r"[\d.%)\s]{1,8}", cand.text.strip()):
                    break
                acc = acc + cand.text
                prev_y1 = max(prev_y1, cand.bbox[3])
                steps += 1
                compact_acc = re.sub(r"\s+", "", _normalize_text(acc))
                if target_num is not None:
                    if _parse_numeric_token(compact_acc) == target_num:
                        return True
                else:
                    if compact_raw and compact_raw in compact_acc.casefold():
                        return True

        return False

    def verify_anchor(
        self,
        ref_id: str,
        *,
        raw_value: Optional[str] = None,
        subject: Optional[str] = None,
        allow_crop_without_text: bool = True,
        graph: Optional[str] = None,
        section: Optional[str] = None,
        metric: Optional[str] = None,
        form: Optional[str] = None,
        industry: Optional[str] = None,
        is_auxiliary_ref: bool = False,
    ) -> tuple[bool, Optional[str]]:
        """Verify that `ref_id` exists and anchors the claimed raw_value / subject."""
        if not ref_id or not str(ref_id).strip():
            return False, "missing_ref_id"
        ref = self.get(str(ref_id))
        if ref is None:
            return False, f"unregistered_ref_id:{ref_id}"
        if graph and not is_auxiliary_ref:
            from finance_report_harness.doc_tools.source_role import evaluate_ref_source_scope

            scope_eval = evaluate_ref_source_scope(
                ref,
                graph=str(graph),
                section=str(section or ""),
                metric=str(metric or ""),
                form=str(form or ""),
                industry=str(industry or ""),
                is_auxiliary_ref=False,
            )
            if not scope_eval.allowed:
                return False, f"out_of_scope_source:{scope_eval.reason or scope_eval.source_role}"

        if ref.kind == "pdf_crop":
            if not ref.crop_sha256 or not str(ref.crop_sha256).strip():
                return False, "missing_crop_sha256"
            if not allow_crop_without_text:
                is_text_page = (
                    self.page_needs_vision(ref.page) is False
                    or self.page_has_text_refs(ref.page)
                )
                if is_text_page:
                    return False, "crop_cannot_solely_anchor_text_page"
            return True, None

        meta_texts, meta_nums = _collect_meta_strings_and_numbers(ref.ixbrl_meta)
        combined_text_norm = _normalize_text(" ".join([ref.text, *meta_texts]))

        if raw_value is not None and str(raw_value).strip() != "":
            raw_str = str(raw_value).strip()
            target_num = _parse_numeric_token(raw_str)
            if target_num is not None:
                text_tokens = _extract_numeric_tokens(ref.text)
                candidate_nums = [val for _, val in text_tokens] + meta_nums
                matched = any(cand == target_num for cand in candidate_nums)
                if not matched:
                    # Also check exact boundary-delimited normalized digit sequence (e.g., "-123" vs "123" with ixbrl sign)
                    norm_raw_digits = _CURRENCY_RE.sub("", _normalize_text(raw_str)).strip("()%+- ").replace(",", "")
                    if target_num < 0 and isinstance(ref.ixbrl_meta, dict) and ref.ixbrl_meta.get("sign") == "-":
                        matched = any(cand == abs(target_num) for cand in candidate_nums)
                    elif target_num >= 0:
                        # Check exact digit string against extracted token strings (preserves token boundaries)
                        matched = any(tok_digits == norm_raw_digits for tok_digits, _ in text_tokens)
                if not matched and self._verify_wrapped_pdf_continuation(ref, raw_str, target_num):
                    matched = True
                if not matched:
                    return False, f"value_not_found_in_anchor:{raw_str}"
            else:
                norm_raw = _normalize_text(raw_str).casefold()
                if norm_raw and norm_raw not in combined_text_norm.casefold():
                    if not self._verify_wrapped_pdf_continuation(ref, raw_str, None):
                        return False, f"value_not_found_in_anchor:{raw_str}"

        if subject is not None and str(subject).strip() != "":
            subj_norm = _normalize_text(str(subject)).casefold()
            compact_subj = re.sub(r"[\s\-_,.:;()（）\[\]【】\"'“”‘’]+", "", subj_norm)
            compact_text = re.sub(r"[\s\-_,.:;()（）\[\]【】\"'“”‘’]+", "", combined_text_norm.casefold())
            if subj_norm not in combined_text_norm.casefold() and (not compact_subj or compact_subj not in compact_text):
                return False, f"subject_not_found_in_anchor:{subject}"

        return True, None
