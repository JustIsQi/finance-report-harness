"""Load local filing metadata, verify the original documents, and export JSON."""

import argparse
from dataclasses import asdict
from datetime import date
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sys
import tempfile

from dotenv import load_dotenv

from .llm.openai_client import get_shared_client
from .source_extractor import SourceExtractionRequest, extract_from_native_source

GRAPHS = ("supply", "capacity", "oversea")
SUFFIXES = {".pdf", ".html", ".htm", ".xhtml"}


def resolve_source(root: Path, row: dict) -> Path:
    source = Path(str(row.get("source_file") or ""))
    company = Path(str(row.get("company_dir") or ""))
    if source.suffix.lower() not in SUFFIXES:
        raise ValueError("Expected a PDF or HTML source_file")
    if any(p.is_absolute() or ".." in p.parts for p in (source, company)):
        raise ValueError("Expected relative paths under the input directory")
    candidates = [root / source]
    if company != Path("."):
        candidates.append(root / company / source)
    files = {p.resolve() for p in candidates if p.is_file()}
    if len(files) != 1:
        raise ValueError(f"Missing or ambiguous source: {source}")
    path = files.pop()
    if not path.is_relative_to(root) or path.suffix.lower() not in SUFFIXES:
        raise ValueError("Invalid source or path outside input directory")
    return path


def load_reports(root: Path, selected: str | None = None, limit: int | None = None):
    index = root / "INDEX.json"
    if index.is_symlink():
        raise ValueError("INDEX.json must be a local file")
    if index.is_file():
        manifest = json.loads(index.read_text(encoding="utf-8-sig"))
        rows = manifest.get("filings") if isinstance(manifest, dict) else manifest
        if not isinstance(rows, list):
            raise ValueError("Expected an array of filings")
    else:
        rows = [
            {"source_file": str(p.relative_to(root))}
            for p in sorted(root.rglob("*"))
            if p.is_file()
            and p.suffix.lower() in SUFFIXES
            and not p.stem.lower().endswith(("_ex21", "_ex8"))
            and not any(part.startswith(".") for part in p.relative_to(root).parts)
        ]
    reports = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid filing metadata")
        if selected and selected not in (
            row.get("doc_id"),
            row.get("stock_code"),
            row.get("source_file"),
        ):
            continue
        release = str(row.get("release_date") or "")
        if release and date.fromisoformat(release) < date(2021, 1, 1):
            continue
        path = resolve_source(root, row)
        if path in seen:
            raise ValueError(f"Duplicate filing: {path.name}")
        seen.add(path)
        with path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        expected = str(row.get("source_sha256") or "").lower()
        if expected and digest != expected:
            raise ValueError(f"SHA-256 mismatch: {path.name}")
        is_pdf = path.suffix.lower() == ".pdf"
        # Allow only report identity and period fields into the extraction request.
        metadata = {
            key: str(row.get(key) or "").strip()
            for key in (
                "market",
                "issuer_name",
                "stock_code",
                "form_type",
                "report_period_end",
            )
        }
        metadata.update(
            doc_id=digest[:24],
            release_date=release,
            industry=str(row.get("industry_group") or row.get("industry") or ""),
            source_type="pdf" if is_pdf else "html_ixbrl",
            pdf_path=path if is_pdf else None,
            html_path=None if is_pdf else path,
        )
        reports.append((path, digest, metadata))
        if limit and len(reports) >= limit:
            break
    if not reports:
        raise ValueError(
            "No matching reports. Check --data-dir, INDEX.json and --select"
        )
    return reports


def save(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as f:
        temp = Path(f.name)
        try:
            json.dump(
                data, f, ensure_ascii=False, indent=2, default=str, allow_nan=False
            )
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def positive(value):
    if int(value) < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return int(value)


def main(argv=None):
    load_dotenv(Path.cwd() / ".env", interpolate=False)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "extract"))
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=os.getenv("DATA_DIR") or Path.home() / "Downloads" / "datas",
    )
    parser.add_argument("--output", type=Path, default=Path("results"))
    parser.add_argument("--graph", choices=(*GRAPHS, "all"), default="all")
    parser.add_argument("--select", help="Exact document ID, stock code or source_file")
    parser.add_argument("--limit", type=positive)
    parser.add_argument("--passes", type=positive, default=1)
    args = parser.parse_args(argv)
    try:
        root = args.data_dir.expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Expected a data directory")
        reports = load_reports(root, args.select, args.limit)
        if args.command == "check":
            for path, digest, meta in reports:
                print(path.relative_to(root), meta["stock_code"], digest[:12])
            print(f"{len(reports)} source files checked")
            return 0
        client = get_shared_client()
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    failed = False
    for path, digest, meta in reports:
        key = sha256(path.relative_to(root).as_posix().encode()).hexdigest()[:12]
        for graph in GRAPHS if args.graph == "all" else (args.graph,):
            request = SourceExtractionRequest(graph=graph, **meta)
            try:
                result = extract_from_native_source(
                    request, llm_client=client, consensus_passes=args.passes
                )
                dest = args.output.expanduser() / f"{key}-{digest[:16]}-{graph}.json"
                save(
                    dest,
                    {
                        "source": path.relative_to(root).as_posix(),
                        "source_sha256": digest,
                        **asdict(result),
                    },
                )
                print(result.status, dest)
                failed |= result.status != "completed"
            except Exception as exc:
                failed = True
                print(f"{path.name} {graph}: {type(exc).__name__}", file=sys.stderr)
    return int(failed)
