#!/usr/bin/env python3
"""AutoOCR - chapter-aware, resumable wrapper around marker-pdf.

Design goals:
  * One self-contained Python file (stdlib + pypdfium2 + Pillow, all already
    pulled in by the marker-pdf conda environment).
  * Marker is run as a subprocess per chapter / page batch so memory and GPU
    state are released between batches and a crash can be retried / split.
  * A human-editable chapters.json is the source of truth for page ranges.
  * Everything is logged and resumable.

Page numbers in chapters.json are 0-based PDF indices, inclusive, matching
marker's --page_range.  The UI also shows 1-based "viewer" page numbers.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable

try:
    import pypdfium2 as pdfium
except ImportError:  # pragma: no cover - only hit when env is broken
    pdfium = None

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    Image = ImageDraw = ImageFont = None

try:
    from pypdf import PdfReader, PdfWriter
except ImportError:  # pragma: no cover - bind needs pypdf for bookmarks
    PdfReader = PdfWriter = None


DEFAULT_OUT = "OCR_Output"
DEFAULT_MODE = "balanced"      # quality first: PDF text + Surya VLM for math/tables/scans
DEFAULT_MAX_PAGES = 40         # max pages per marker_single subprocess call
DEFAULT_TIMEOUT = 1800         # seconds per marker call
SCHEMA_VERSION = 1


# --------------------------------------------------------------------------- #
# small utilities
# --------------------------------------------------------------------------- #

def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def slugify(text: str, max_len: int = 64) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    return text[:max_len].rstrip("_") or "section"


def safe_component(name: str) -> str:
    """Make a string safe to use as one path component."""
    name = str(name).replace("/", "_").replace("\\", "_").strip()
    name = name.replace("..", "_")
    return name or "section"


class Logger:
    def __init__(self, path: Path | None = None):
        self.path = path
        self._fh = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = path.open("a", encoding="utf-8")

    def __call__(self, msg: str) -> None:
        line = f"[{_dt.datetime.now():%H:%M:%S}] {msg}"
        print(line, flush=True)
        if self._fh is not None:
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception:
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def find_pdfs(path: Path, recursive: bool = False) -> list[Path]:
    path = path.expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"input not found: {path}")
    if path.is_file():
        if path.suffix.lower() != ".pdf":
            raise ValueError(f"input file is not a PDF: {path}")
        return [path]
    pattern = "**/*.pdf" if recursive else "*.pdf"
    pdfs = sorted(p for p in path.glob(pattern) if p.is_file())
    if not pdfs:
        raise FileNotFoundError(f"no PDF files found in {path}")
    return pdfs


def resolve_marker_bin(explicit: str | None = None) -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    found = shutil.which("marker_single")
    if found:
        candidates.append(found)
    sibling = Path(sys.executable).parent / "marker_single"
    candidates.append(str(sibling))
    for c in candidates:
        p = Path(c).expanduser()
        if p.exists() and os.access(p, os.X_OK):
            return str(p.resolve())
        w = shutil.which(c)
        if w:
            return w
    raise FileNotFoundError(
        "marker_single not found. Activate the AutoOCR conda env or pass --marker-bin."
    )


# --------------------------------------------------------------------------- #
# PDF TOC / page inspection
# --------------------------------------------------------------------------- #

FRONTMATTER_RE = re.compile(
    r"^(cover|title\s*page|copyright|contents|table\s+of\s+contents|preface|"
    r"foreword|acknowledg|dedication|advertisement|about\s+the\s+author|"
    r"list\s+of|notation|epigraph|half[- ]title|frontispiece|abbreviations|"
    r"symbols|to\s+the\s+(student|instructor))",
    re.I,
)
BACKMATTER_RE = re.compile(
    r"^(index|bibliography|references|answers|solutions|notes|glossary|"
    r"credits|afterword|epilogue|further\s+reading)\b",
    re.I,
)
APPENDIX_RE = re.compile(r"^(appendix|appendices)\b", re.I)
APPENDIX_LETTER_RE = re.compile(r"^[A-Z][\.:]\s*")
NUMBERED_CHAPTER_RE = re.compile(r"^\s*(?:chapter\s+)?\d{1,3}\b", re.I)
ROMAN_CHAPTER_RE = re.compile(r"^\s*(?:chapter\s+)?[IVX]{1,5}(?=[\.:\s])", re.I)


def classify_title(title: str) -> str:
    t = re.sub(r"\s+", " ", title).strip()
    if FRONTMATTER_RE.match(t):
        return "frontmatter"
    if BACKMATTER_RE.match(t):
        return "backmatter"
    if APPENDIX_RE.match(t) or APPENDIX_LETTER_RE.match(t):
        return "appendix"
    if NUMBERED_CHAPTER_RE.match(t) or ROMAN_CHAPTER_RE.match(t):
        return "chapter"
    return "section"


def _page_text(doc: Any, index: int, max_chars: int = 400) -> str:
    page = None
    textpage = None
    try:
        page = doc[index]
        textpage = page.get_textpage()
        text = textpage.get_text_range() or ""
    except Exception:
        text = ""
    finally:
        for obj in (textpage, page):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


def read_pdf_info(pdf: Path) -> dict[str, Any]:
    if pdfium is None:
        raise RuntimeError("pypdfium2 is not installed in this environment")
    doc = pdfium.PdfDocument(str(pdf))
    try:
        pages = len(doc)
        raw_toc: list[dict[str, Any]] = []
        try:
            bookmarks = list(doc.get_toc())
        except Exception:
            bookmarks = []
        for bm in bookmarks:
            try:
                dest = bm.get_dest()
                idx = dest.get_index() if dest is not None else None
            except Exception:
                idx = None
            if idx is None or idx < 0 or idx >= pages:
                continue
            title = re.sub(r"\s+", " ", (bm.get_title() or "")).strip()
            raw_toc.append({"level": int(bm.level), "title": title, "start": int(idx)})

        # Top-level entries: pypdfium2 level 0 is top level.
        if raw_toc:
            min_level = min(e["level"] for e in raw_toc)
            top_toc = [e for e in raw_toc if e["level"] == min_level]
        else:
            top_toc = []

        # Deduplicate destinations (some PDFs repeat the same page for
        # sub-bookmarks that were promoted to top level).
        seen: set[int] = set()
        deduped: list[dict[str, Any]] = []
        for e in top_toc:
            if e["start"] in seen:
                continue
            seen.add(e["start"])
            deduped.append(e)
        deduped.sort(key=lambda e: e["start"])

        # Small text snippets of first page for previews / sanity checks.
        page_texts = {
            0: _page_text(doc, 0, 300),
            max(0, pages - 1): _page_text(doc, pages - 1, 300),
        }
        return {
            "pages": pages,
            "toc_count": len(raw_toc),
            "top_toc": deduped,
            "all_toc_levels": sorted({e["level"] for e in raw_toc}),
            "page_texts": page_texts,
        }
    finally:
        try:
            doc.close()
        except Exception:
            pass


def detect_text_chapters(pdf: Path) -> list[dict[str, Any]]:
    """Fallback when the PDF has no usable bookmarks: look for CHAPTER N."""
    if pdfium is None:
        return []
    doc = pdfium.PdfDocument(str(pdf))
    starts: list[tuple[int, str]] = []
    try:
        n = len(doc)
        for i in range(n):
            txt = _page_text(doc, i, 300)
            m = re.match(r"^chapter\s+(\d{1,3})\b(.*)", txt, re.I)
            if m:
                head = re.sub(r"\s+", " ", m.group(2)).strip()
                title = f"Chapter {m.group(1)}"
                if head:
                    title += f" {head[:60]}"
                starts.append((i, title))
    finally:
        try:
            doc.close()
        except Exception:
            pass
    if len(starts) < 2:
        return []
    sections = []
    for j, (start, title) in enumerate(starts):
        end = starts[j + 1][0] - 1 if j + 1 < len(starts) else (n - 1)
        if end >= start:
            sections.append({"title": title, "start": start, "end": end, "kind": "chapter"})
    return sections


def _fixed_sections(pages: int, chunk: int = 25) -> list[dict[str, Any]]:
    out = []
    i = 0
    k = 1
    while i < pages:
        end = min(pages - 1, i + chunk - 1)
        out.append({
            "title": f"Part {k:02d} (pages {i}-{end})",
            "start": i,
            "end": end,
            "kind": "fixed",
        })
        i = end + 1
        k += 1
    return out


def build_sections(
    pdf: Path,
    info: dict[str, Any],
    include_frontmatter: bool = True,
) -> list[dict[str, Any]]:
    pages = info["pages"]
    entries: list[dict[str, Any]] = info["top_toc"]

    first_ch = next(
        (i for i, e in enumerate(entries) if classify_title(e["title"]) == "chapter"),
        None,
    )

    sections: list[dict[str, Any]] = []

    if first_ch is not None:
        first_start = entries[first_ch]["start"]
        if include_frontmatter and first_start > 0:
            sections.append({
                "title": "Front Matter",
                "start": 0,
                "end": first_start - 1,
                "kind": "frontmatter",
            })
        for j in range(first_ch, len(entries)):
            start = entries[j]["start"]
            end = entries[j + 1]["start"] - 1 if j + 1 < len(entries) else pages - 1
            if sections and start <= sections[-1]["end"]:
                start = sections[-1]["end"] + 1
            end = min(end, pages - 1)
            if start > end or start >= pages:
                continue
            title = entries[j]["title"] or f"Section {j + 1}"
            sections.append({
                "title": title,
                "start": start,
                "end": end,
                "kind": classify_title(title),
            })
    else:
        text_sections = detect_text_chapters(pdf)
        if text_sections:
            # Optional front matter before the first detected chapter.
            if include_frontmatter and text_sections[0]["start"] > 0:
                sections.append({
                    "title": "Front Matter",
                    "start": 0,
                    "end": text_sections[0]["start"] - 1,
                    "kind": "frontmatter",
                })
            sections.extend(text_sections)
        elif len(entries) >= 2:
            # No numbered chapters, but bookmarks exist: group leading
            # front-matter bookmarks into one section, keep the rest.
            first_nonfm = next(
                (i for i, e in enumerate(entries)
                 if classify_title(e["title"]) != "frontmatter"),
                len(entries),
            )
            start_i = 0
            if include_frontmatter and first_nonfm > 1:
                first_real = entries[first_nonfm]["start"] if first_nonfm < len(entries) else pages
                if first_real > 0:
                    sections.append({
                        "title": "Front Matter",
                        "start": 0,
                        "end": min(pages - 1, first_real - 1),
                        "kind": "frontmatter",
                    })
                    start_i = first_nonfm
            elif not include_frontmatter:
                start_i = first_nonfm
            for j in range(start_i, len(entries)):
                start = entries[j]["start"]
                if sections and start <= sections[-1]["end"]:
                    start = sections[-1]["end"] + 1
                end = (entries[j + 1]["start"] - 1) if j + 1 < len(entries) else pages - 1
                end = min(end, pages - 1)
                if start > end:
                    continue
                title = entries[j]["title"] or f"Section {j + 1}"
                sections.append({
                    "title": title,
                    "start": start,
                    "end": end,
                    "kind": classify_title(title),
                })
        else:
            sections = _fixed_sections(pages)

    # Normalise and make sure everything is covered from first kept page.
    clean: list[dict[str, Any]] = []
    for s in sections:
        start = max(0, int(s["start"]))
        end = min(pages - 1, int(s["end"]))
        if end < start:
            continue
        clean.append({
            "title": str(s.get("title") or "Section"),
            "start": start,
            "end": end,
            "kind": str(s.get("kind") or "section"),
        })
    return clean


def assign_slugs(chapters: list[dict[str, Any]]) -> None:
    used: set[str] = set()
    for i, ch in enumerate(chapters):
        base = slugify(ch.get("title", f"section {i + 1}"), 56)
        slug = f"{i:02d}_{base}"
        n = 2
        while slug in used:
            slug = f"{i:02d}_{base}_{n}"
            n += 1
        used.add(slug)
        ch["slug"] = slug


def make_plan(pdf: Path, include_frontmatter: bool = True) -> dict[str, Any]:
    info = read_pdf_info(pdf)
    chapters = build_sections(pdf, info, include_frontmatter=include_frontmatter)
    assign_slugs(chapters)
    st = pdf.stat()
    return {
        "schema_version": SCHEMA_VERSION,
        "pdf": str(pdf.resolve()),
        "pdf_stem": pdf.stem,
        "pdf_size": st.st_size,
        "pdf_mtime": st.st_mtime,
        "pages": info["pages"],
        "toc_entries": info["toc_count"],
        "created_at": now_iso(),
        "chapters": chapters,
    }


def validate_plan(plan: dict[str, Any]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    chapters = plan.get("chapters")
    if not isinstance(chapters, list) or not chapters:
        return ["plan has no chapters"], warnings
    pages = int(plan.get("pages") or 0)
    prev_end = -1
    for i, ch in enumerate(chapters):
        label = f"chapter #{i + 1} ({ch.get('slug', '?')})"
        try:
            start = int(ch["start"])
            end = int(ch["end"])
        except Exception:
            errors.append(f"{label}: start/end must be integers")
            continue
        if start < 0 or end < start:
            errors.append(f"{label}: invalid range start={start} end={end}")
            continue
        if pages and end >= pages:
            errors.append(f"{label}: end={end} is past last PDF index {pages - 1}")
            continue
        if start <= prev_end:
            errors.append(f"{label}: overlaps or is out of order with previous chapter (starts at {start}, previous ended at {prev_end})")
        elif start > prev_end + 1 and prev_end >= 0:
            warnings.append(f"{label}: gap pages {prev_end + 1}-{start - 1} are not covered")
        if not ch.get("slug"):
            errors.append(f"{label}: missing slug")
        else:
            if safe_component(ch["slug"]) != ch["slug"]:
                errors.append(f"{label}: slug {ch['slug']!r} is not a safe directory name")
        prev_end = max(prev_end, end)
    if pages and prev_end < pages - 1:
        warnings.append(f"pages {prev_end + 1}-{pages - 1} are after the last chapter")
    return errors, warnings


def book_out_dir(out_root: Path, pdf: Path) -> Path:
    return out_root / safe_component(slugify(pdf.stem) or "book")


def load_or_create_plan(
    pdf: Path,
    out_root: Path,
    force_plan: bool = False,
    include_frontmatter: bool = True,
) -> tuple[Path, dict[str, Any], bool]:
    """Return (book_dir, plan, created_new)."""
    book_dir = book_out_dir(out_root, pdf)
    book_dir.mkdir(parents=True, exist_ok=True)
    plan_path = book_dir / "chapters.json"
    if plan_path.exists() and not force_plan:
        plan = read_json(plan_path)
        if not isinstance(plan, dict) or not plan.get("chapters"):
            raise RuntimeError(f"corrupt plan file: {plan_path}")
        return book_dir, plan, False
    plan = make_plan(pdf, include_frontmatter=include_frontmatter)
    write_json(plan_path, plan)
    write_json(book_dir / "source.json", {
        "pdf": plan["pdf"],
        "pages": plan["pages"],
        "pdf_size": plan["pdf_size"],
        "pdf_mtime": plan["pdf_mtime"],
        "updated_at": now_iso(),
    })
    return book_dir, plan, True


# --------------------------------------------------------------------------- #
# bind: merge split PDFs into one logical book
# --------------------------------------------------------------------------- #

def _humanize_pdf_stem(pdf: Path) -> str:
    """Fallback section title when a manifest entry has no explicit title."""
    text = re.sub(r"[_\-]+", " ", pdf.stem)
    text = re.sub(r"\s+", " ", text).strip()
    return text or pdf.stem


def load_bind_manifest(path: Path) -> dict[str, Any]:
    """Read and validate a bind.json manifest, inspecting every source PDF."""
    if pdfium is None:
        raise RuntimeError("pypdfium2 is not installed in this environment")
    p = path.expanduser()
    if p.is_dir():
        p = p / "bind.json"
    p = p.resolve()
    if not p.exists():
        raise FileNotFoundError(f"manifest not found: {p}")
    if not p.is_file():
        raise ValueError(f"manifest is not a file: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"invalid JSON in {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"manifest must be a JSON object: {p}")
    raw_sources = data.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ValueError(f"{p}: 'sources' must be a non-empty list")

    sources: list[dict[str, Any]] = []
    seen: dict[Path, int] = {}
    for i, item in enumerate(raw_sources, 1):
        if isinstance(item, str):
            spec: dict[str, Any] = {"file": item}
        elif isinstance(item, dict):
            spec = item
        else:
            raise ValueError(f"{p}: source #{i} must be a filename or an object")
        raw_file = spec.get("file") or spec.get("pdf")
        if not isinstance(raw_file, str) or not raw_file.strip():
            raise ValueError(f"{p}: source #{i} is missing 'file'")
        src = Path(raw_file).expanduser()
        if not src.is_absolute():
            src = p.parent / src
        src = src.resolve()
        if not src.exists():
            raise FileNotFoundError(f"{p}: source #{i} not found: {src}")
        if not src.is_file():
            raise ValueError(f"{p}: source #{i} is not a file: {src}")
        if src.suffix.lower() != ".pdf":
            raise ValueError(f"{p}: source #{i} is not a PDF: {src}")
        if src in seen:
            raise ValueError(
                f"{p}: source #{i} duplicates source #{seen[src]} ({src}); "
                "remove the duplicate entry (or copy the file if duplication is intentional)"
            )
        seen[src] = i

        title = str(spec.get("title") or "").strip()
        title = re.sub(r"\s+", " ", title) or _humanize_pdf_stem(src)
        kind = str(spec.get("kind") or "").strip() or classify_title(title)

        bookmarks: list[dict[str, Any]] = []
        try:
            doc = pdfium.PdfDocument(str(src))
            try:
                pages = len(doc)
                try:
                    raw_toc = list(doc.get_toc())
                except Exception:
                    raw_toc = []
                for bm in raw_toc:
                    try:
                        dest = bm.get_dest()
                        idx = dest.get_index() if dest is not None else None
                    except Exception:
                        idx = None
                    if idx is None or idx < 0 or idx >= pages:
                        continue
                    bm_title = re.sub(r"\s+", " ", (bm.get_title() or "")).strip()
                    if not bm_title:
                        continue
                    try:
                        level = int(bm.level)
                    except Exception:
                        level = 0
                    bookmarks.append({
                        "level": level,
                        "title": bm_title,
                        "page": int(idx),
                    })
            finally:
                doc.close()
        except Exception as exc:
            raise ValueError(f"{p}: cannot open source PDF #{i} {src}: {exc}") from exc
        if pages <= 0:
            raise ValueError(f"{p}: source #{i} has no pages: {src}")
        sources.append({
            "pdf": src,
            "title": title,
            "kind": kind,
            "pages": pages,
            "bookmarks": bookmarks,
        })

    title = str(data.get("title") or "").strip()
    title = re.sub(r"\s+", " ", title) or p.parent.name or p.stem
    raw_slug = str(data.get("slug") or "").strip()
    slug = slugify(raw_slug or title, 64)
    return {
        "path": p,
        "title": title,
        "slug": slug,
        "sources": sources,
    }


def build_bind_outline(
    sources: list[dict[str, Any]],
    chapters: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Build a PDF outline: manifest sections plus nested source bookmarks.

    Source bookmarks are shifted by each source's cumulative page offset. A
    source's top-level page-0 root (typically its own document title) is
    replaced by the manifest section title; its children are promoted under
    that section so the outline does not duplicate chapter titles.
    """
    outline: list[dict[str, Any]] = []
    source_bookmarks = 0
    for src, ch in zip(sources, chapters):
        start = int(ch["start"])
        outline.append({
            "level": 0,
            "title": ch["title"],
            "page": start,
        })
        bookmarks = src.get("bookmarks") or []
        if not bookmarks:
            continue
        min_level = min(int(b["level"]) for b in bookmarks)
        root_skipped = any(
            int(b["level"]) == min_level and int(b["page"]) == 0
            for b in bookmarks
        )
        offset = 1 if root_skipped else 0
        for b in bookmarks:
            level = int(b["level"])
            page = int(b["page"])
            if level == min_level and page == 0:
                continue
            new_level = max(1, 1 + (level - min_level) - offset)
            outline.append({
                "level": new_level,
                "title": b["title"],
                "page": start + page,
            })
            source_bookmarks += 1
    return outline, source_bookmarks


def cmd_bind(args: argparse.Namespace) -> int:
    manifest = load_bind_manifest(Path(args.manifest))
    manifest_path: Path = manifest["path"]
    sources: list[dict[str, Any]] = manifest["sources"]
    total_pages = sum(int(s["pages"]) for s in sources)

    out_root = Path(args.out).expanduser().resolve()
    pdf_dir = (
        Path(args.pdf_dir).expanduser().resolve()
        if args.pdf_dir else manifest_path.parent
    )
    bound_pdf = pdf_dir / f"{manifest['slug']}.pdf"
    book_dir = book_out_dir(out_root, bound_pdf)
    plan_path = book_dir / "chapters.json"
    if bound_pdf.resolve() in {s["pdf"] for s in sources}:
        raise ValueError(
            f"merged PDF would overwrite a source PDF: {bound_pdf}; "
            "use --pdf-dir to choose another location or set a different title/slug"
        )

    chapters: list[dict[str, Any]] = []
    bind_sources: list[dict[str, Any]] = []
    pos = 0
    for s in sources:
        start = pos
        end = pos + int(s["pages"]) - 1
        chapters.append({
            "title": s["title"],
            "start": start,
            "end": end,
            "kind": s["kind"],
        })
        bind_sources.append({
            "file": str(s["pdf"]),
            "title": s["title"],
            "kind": s["kind"],
            "pages": s["pages"],
            "start": start,
            "end": end,
            "bookmarks": len(s.get("bookmarks") or []),
        })
        pos = end + 1
    assign_slugs(chapters)
    outline_items, source_bookmark_count = build_bind_outline(sources, chapters)

    if args.dry_run:
        print(f"manifest: {manifest_path}")
        print(f"title: {manifest['title']}  slug: {manifest['slug']}")
        print(f"sources: {len(sources)}  pages: {total_pages}")
        print(f"would write pdf: {bound_pdf}")
        print(f"would write plan: {plan_path}")
        print(f"outline bookmarks: {len(outline_items)} "
              f"({len(chapters)} sections + {source_bookmark_count} source sub-bookmarks)")
        for i, ch in enumerate(chapters):
            print(f"  [{i + 1:02d}] {ch['slug']:42s} "
                  f"PDF {ch['start']:>3d}-{ch['end']:<3d} "
                  f"{ch.get('kind', ''):11s} {ch.get('title', '')}")
        return 0

    existing = [p for p in (bound_pdf, plan_path) if p.exists()]
    if existing and not args.force:
        raise FileExistsError(
            "refusing to overwrite existing bind output (pass --force to rebuild): "
            + ", ".join(str(p) for p in existing)
        )
    if PdfReader is None or PdfWriter is None:
        raise RuntimeError(
            "pypdf is required for bind bookmarks; install it with: pip install pypdf"
        )

    pdf_dir.mkdir(parents=True, exist_ok=True)
    tmp_pdf = bound_pdf.with_name(bound_pdf.name + ".tmp.pdf")
    tmp_outline = bound_pdf.with_name(bound_pdf.name + ".outline.pdf")
    out_doc = None
    try:
        out_doc = pdfium.PdfDocument.new()
        for s in sources:
            doc = pdfium.PdfDocument(str(s["pdf"]))
            try:
                out_doc.import_pages(doc, pages=None)
            finally:
                doc.close()
        if len(out_doc) != total_pages:
            raise RuntimeError(
                f"merged page count mismatch: expected {total_pages}, got {len(out_doc)}"
            )
        out_doc.save(str(tmp_pdf))
    except Exception:
        for p in (tmp_pdf, tmp_outline):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        raise
    finally:
        if out_doc is not None:
            out_doc.close()

    try:
        reader = PdfReader(str(tmp_pdf))
        writer = PdfWriter(clone_from=reader)
        stack: list[tuple[int, Any]] = []
        for item in outline_items:
            level = int(item["level"])
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = stack[-1][1] if stack else None
            node = writer.add_outline_item(
                title=item["title"],
                page_number=int(item["page"]),
                parent=parent,
            )
            stack.append((level, node))
        with tmp_outline.open("wb") as fh:
            writer.write(fh)
        tmp_outline.replace(tmp_pdf)
    except Exception:
        for p in (tmp_pdf, tmp_outline):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        raise

    check_doc = pdfium.PdfDocument(str(tmp_pdf))
    try:
        merged_pages = len(check_doc)
        outline_count = len(list(check_doc.get_toc()))
    finally:
        check_doc.close()
    if merged_pages != total_pages:
        tmp_pdf.unlink(missing_ok=True)
        raise RuntimeError(
            f"saved PDF page count mismatch: expected {total_pages}, got {merged_pages}"
        )
    if outline_count != len(outline_items):
        tmp_pdf.unlink(missing_ok=True)
        raise RuntimeError(
            f"saved PDF outline mismatch: expected {len(outline_items)}, got {outline_count}"
        )
    tmp_pdf.replace(bound_pdf)

    st = bound_pdf.stat()
    plan = {
        "schema_version": SCHEMA_VERSION,
        "pdf": str(bound_pdf.resolve()),
        "pdf_stem": bound_pdf.stem,
        "pdf_size": st.st_size,
        "pdf_mtime": st.st_mtime,
        "pages": total_pages,
        "toc_entries": len(outline_items),
        "created_at": now_iso(),
        "chapters": chapters,
        "bind": {
            "manifest": str(manifest_path),
            "sources": bind_sources,
        },
    }
    errors, _warnings = validate_plan(plan)
    if errors:
        raise RuntimeError("generated plan is invalid: " + "; ".join(errors))
    write_json(plan_path, plan)
    write_json(book_dir / "source.json", {
        "pdf": plan["pdf"],
        "pages": plan["pages"],
        "pdf_size": plan["pdf_size"],
        "pdf_mtime": plan["pdf_mtime"],
        "updated_at": now_iso(),
        "bind_manifest": str(manifest_path),
        "sources": bind_sources,
    })

    print(f"bound {len(sources)} PDFs -> {total_pages} pages")
    print(f"  pdf:  {bound_pdf}")
    print(f"  plan: {plan_path}")
    print(f"  sections: {len(chapters)} (PDF 0-{total_pages - 1})")
    print(f"  outline bookmarks: {len(outline_items)} "
          f"({len(chapters)} sections + {source_bookmark_count} source sub-bookmarks)")
    if (book_dir / "chapters").exists():
        print("  note: existing chapter OCR output was left untouched; --force regenerated the PDF and plan")
    print("next:")
    print("  " + " ".join(shlex.quote(str(x)) for x in (
        sys.executable, str(Path(__file__).resolve()), "preview", str(bound_pdf),
        "--out", str(out_root),
    )))
    print("  " + " ".join(shlex.quote(str(x)) for x in (
        sys.executable, str(Path(__file__).resolve()), "run", str(bound_pdf),
        "--mode", DEFAULT_MODE, "--out", str(out_root),
    )))
    return 0


# --------------------------------------------------------------------------- #
# preview / inspect
# --------------------------------------------------------------------------- #

def _font(size: int = 14):
    if ImageFont is None:
        return None
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _shorten(text: str, limit: int = 46) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def cmd_preview(args: argparse.Namespace) -> int:
    if pdfium is None or Image is None:
        print("error: pypdfium2 and Pillow are required for preview", file=sys.stderr)
        return 2
    out_root = Path(args.out).expanduser().resolve()
    pdfs = find_pdfs(Path(args.input), recursive=args.recursive)
    dpi = max(30, min(150, args.dpi))
    font = _font(13)
    big_font = _font(15)

    for pdf in pdfs:
        book_dir, plan, _ = load_or_create_plan(pdf, out_root, include_frontmatter=not args.no_frontmatter)
        errors, warnings = validate_plan(plan)
        if errors:
            for e in errors:
                print(f"WARN invalid plan: {e}")
        preview_dir = book_dir / "preview"
        preview_dir.mkdir(parents=True, exist_ok=True)

        lines: list[str] = []
        cells: list[tuple[dict[str, Any], int, str, str]] = []
        doc = pdfium.PdfDocument(str(pdf))
        try:
            for i, ch in enumerate(plan["chapters"]):
                start, end = int(ch["start"]), int(ch["end"])
                title = ch.get("title", "")
                slug = ch.get("slug", f"{i:02d}")
                lines.append(
                    f"[{i + 1:02d}] {title}  |  PDF index {start}-{end}  "
                    f"(viewer pages {start + 1}-{end + 1}, {end - start + 1} pp)  [{ch.get('kind', '')}]"
                )
                snippet_first = _page_text(doc, start, 180)
                snippet_last = _page_text(doc, end, 180) if end != start else ""
                lines.append(f"     first p{start}: {snippet_first or '(no text layer)'}")
                if end != start:
                    lines.append(f"     last  p{end}: {snippet_last or '(no text layer)'}")
                if start == end:
                    cells.append((ch, start, "only page", "_"))
                else:
                    cells.append((ch, start, "first page", "_"))
                    cells.append((ch, end, "last page", "_"))

            # Render contact sheet of all boundary pages.
            cell_w, cell_h = 330, 500
            img_h = 415
            cols = 4
            rows = max(1, (len(cells) + cols - 1) // cols)
            sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), "white")
            draw = ImageDraw.Draw(sheet)
            scale = dpi / 72.0
            for pos, (ch, page_idx, tag, _) in enumerate(cells):
                col, row = pos % cols, pos // cols
                x0, y0 = col * cell_w, row * cell_h
                draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + cell_h - 1], outline=(180, 180, 180))
                try:
                    page = doc[page_idx]
                    bitmap = page.render(scale=scale)
                    try:
                        im = bitmap.to_pil().convert("RGB")
                    except Exception:
                        im = None
                    try:
                        bitmap.close()
                    except Exception:
                        pass
                    try:
                        page.close()
                    except Exception:
                        pass
                except Exception:
                    im = None
                if im is not None:
                    im.thumbnail((cell_w - 16, img_h - 10), Image.LANCZOS)
                    ix = x0 + (cell_w - im.width) // 2
                    iy = y0 + 6 + (img_h - 10 - im.height) // 2
                    sheet.paste(im, (ix, iy))
                else:
                    draw.text((x0 + 12, y0 + 20), "(render failed)", fill=(180, 0, 0), font=font)

                ty = y0 + img_h + 2
                draw.text(
                    (x0 + 8, ty),
                    f"{ch.get('slug', '')}  [{tag}: p{page_idx}]",
                    fill=(0, 0, 0), font=big_font,
                )
                draw.text(
                    (x0 + 8, ty + 20),
                    f"PDF {ch['start']}-{ch['end']}  |  viewer {ch['start'] + 1}-{ch['end'] + 1}",
                    fill=(40, 40, 40), font=font,
                )
                draw.text(
                    (x0 + 8, ty + 38),
                    _shorten(ch.get("title", ""), 44),
                    fill=(90, 90, 90), font=font,
                )
            sheet.save(preview_dir / "chapters_contact_sheet.png")
        finally:
            try:
                doc.close()
            except Exception:
                pass

        (preview_dir / "chapters_preview.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
        print(f"\nWrote {preview_dir / 'chapters_contact_sheet.png'}")
        print(f"Wrote {preview_dir / 'chapters_preview.txt'}")
        if warnings:
            for w in warnings:
                print(f"WARN: {w}")
        print("Tip: edit chapters.json (0-based inclusive start/end), then run 'autoocr.py run'.")
        if args.open:
            try:
                subprocess.Popen(
                    ["xdg-open", str(preview_dir / "chapters_contact_sheet.png")],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except Exception as exc:
                print(f"could not open image: {exc}")
    return 0


def parse_page_spec(spec: str, pages: int | None = None) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a, b = int(a), int(b)
            if b < a:
                raise ValueError(f"bad range {part}")
            out.extend(range(a, b + 1))
        else:
            out.append(int(part))
    if pages is not None:
        for i in out:
            if i < 0 or i >= pages:
                raise ValueError(f"page index {i} out of range 0..{pages - 1}")
    return out


def cmd_show(args: argparse.Namespace) -> int:
    if pdfium is None:
        print("error: pypdfium2 is required", file=sys.stderr)
        return 2
    pdf = Path(args.pdf).expanduser().resolve()
    doc = pdfium.PdfDocument(str(pdf))
    try:
        pages = len(doc)
        indices = parse_page_spec(args.pages, pages) if args.pages else list(range(pages))
        for i in indices:
            print(f"\n===== PDF index {i} (viewer page {i + 1}) =====")
            print(_page_text(doc, i, args.chars))
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return 0


# --------------------------------------------------------------------------- #
# marker execution
# --------------------------------------------------------------------------- #

def run_marker_batch(
    marker_bin: str,
    pdf: Path,
    start: int,
    end: int,
    raw_out: Path,
    mode: str,
    extra_marker_args: list[str],
    timeout: int,
    disable_images: bool,
    log: Logger,
) -> dict[str, Any]:
    if raw_out.exists():
        shutil.rmtree(raw_out)
    raw_out.mkdir(parents=True, exist_ok=True)
    page_range = str(start) if start == end else f"{start}-{end}"

    cmd = [
        marker_bin, str(pdf),
        "--output_dir", str(raw_out),
        "--page_range", page_range,
        "--mode", mode,
        "--output_format", "markdown",
        "--disable_tqdm",
    ]
    if disable_images:
        cmd.append("--disable_image_extraction")
    cmd.extend(extra_marker_args)

    log(f"$ {shlex.join(cmd)}")
    t0 = time.time()
    timed_out = False
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=os.environ.copy(),
        start_new_session=True,
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            output, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
            output, _ = proc.communicate()
        rc = -9
    except BaseException:
        # Includes KeyboardInterrupt: never leave an orphaned marker process
        # holding GPU memory after the wrapper is interrupted.
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        raise
    duration = time.time() - t0
    output = output or ""
    (raw_out / "marker.log").write_text(output, encoding="utf-8", errors="replace")

    marker_out = raw_out / pdf.stem
    md_files = sorted(marker_out.glob("*.md")) if marker_out.is_dir() else []
    ok = (rc == 0) and bool(md_files)
    low = output.lower()
    fallback = ("falling back to indra" in low
                or "surya inference server unavailable" in low)
    result = {
        "ok": ok,
        "returncode": rc,
        "timed_out": timed_out,
        "duration_s": round(duration, 2),
        "start": start,
        "end": end,
        "out_dir": str(marker_out),
        "md_file": str(md_files[0]) if md_files else None,
        "raw_out": str(raw_out),
        "fallback_to_indra": fallback,
    }
    if ok:
        log(f"  ok pages {start}-{end} in {duration:.1f}s")
        if fallback:
            log("  WARN: Surya VLM server was unavailable; marker fell back to "
                "Indra OCR for some pages (lower accuracy).")
    else:
        log(f"  FAILED pages {start}-{end} (rc={rc}, timed_out={timed_out}) after {duration:.1f}s")
        tail = "\n".join(output.strip().splitlines()[-15:])
        if tail:
            log("  marker output tail:\n    " + tail.replace("\n", "\n    "))
    return result


def convert_range_recursive(
    marker_bin: str,
    pdf: Path,
    start: int,
    end: int,
    work_dir: Path,
    mode: str,
    extra_marker_args: list[str],
    timeout: int,
    disable_images: bool,
    log: Logger,
    depth: int = 0,
) -> list[dict[str, Any]]:
    """Convert a page range; on failure split in half and retry recursively."""
    key = f"{start:04d}_{end:04d}"
    raw_out = work_dir / key
    attempts = 2 if start == end else 1
    last_err: dict[str, Any] | None = None
    for attempt in range(attempts):
        res = run_marker_batch(
            marker_bin, pdf, start, end, raw_out, mode,
            extra_marker_args, timeout, disable_images, log,
        )
        if res["ok"]:
            return [res]
        last_err = res
        if attempt + 1 < attempts:
            log(f"  retrying single page {start} once...")
            time.sleep(2.0)

    if start == end:
        raise RuntimeError(
            f"marker failed on single page {start} (rc={last_err['returncode'] if last_err else '?'})"
        )
    mid = (start + end) // 2
    log(f"  splitting range {start}-{end} into {start}-{mid} and {mid + 1}-{end}")
    left = convert_range_recursive(
        marker_bin, pdf, start, mid, work_dir, mode,
        extra_marker_args, timeout, disable_images, log, depth + 1,
    )
    right = convert_range_recursive(
        marker_bin, pdf, mid + 1, end, work_dir, mode,
        extra_marker_args, timeout, disable_images, log, depth + 1,
    )
    return left + right


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def finalize_chapter(
    chapter_dir: Path,
    ch: dict[str, Any],
    parts: list[dict[str, Any]],
    mode: str,
    log: Logger,
) -> dict[str, Any]:
    """Merge successful marker part outputs into the chapter folder."""
    if chapter_dir.exists():
        shutil.rmtree(chapter_dir)
    chapter_dir.mkdir(parents=True, exist_ok=True)

    md_texts: list[str] = []
    marker_metas: list[dict[str, Any]] = []
    copied_files: list[str] = []
    part_summaries: list[dict[str, Any]] = []

    for p in parts:
        out_dir = Path(p["out_dir"])
        md_file = Path(p["md_file"])
        text = md_file.read_text(encoding="utf-8", errors="replace")

        # Copy images / other side files into the chapter root. Rename on
        # (extremely unlikely) filename collision so links stay valid.
        for f in sorted(out_dir.iterdir()):
            if not f.is_file():
                continue
            if f.suffix.lower() == ".md" or f.name.endswith("_meta.json"):
                continue
            dest = chapter_dir / f.name
            dest_name = f.name
            if dest.exists():
                if _sha256(dest) != _sha256(f):
                    dest_name = f"p{p['start']:04d}_{f.name}"
                    dest = chapter_dir / dest_name
                    text = text.replace(f.name, dest_name)
                else:
                    continue
            shutil.copy2(f, dest)
            copied_files.append(dest_name)

        md_texts.append(text.strip())

        meta_file = out_dir / f"{md_file.stem}_meta.json"
        if meta_file.exists():
            try:
                marker_metas.append({
                    "start": p["start"],
                    "end": p["end"],
                    "meta": json.loads(meta_file.read_text(encoding="utf-8")),
                })
            except Exception:
                marker_metas.append({"start": p["start"], "end": p["end"], "meta": None})
        part_summaries.append({
            "start": p["start"],
            "end": p["end"],
            "duration_s": p.get("duration_s"),
            "returncode": p.get("returncode"),
            "fallback_to_indra": bool(p.get("fallback_to_indra")),
        })

    md = "\n\n".join(t for t in md_texts if t) + "\n"
    (chapter_dir / "chapter.md").write_text(md, encoding="utf-8")

    warnings: list[str] = []
    if any(bool(p.get("fallback_to_indra")) for p in parts):
        warnings.append("Surya VLM server was unavailable during this chapter; "
                        "marker fell back to Indra OCR for some pages.")
    meta = {
        "title": ch.get("title"),
        "slug": ch.get("slug"),
        "start": ch.get("start"),
        "end": ch.get("end"),
        "mode": mode,
        "marker_parts": marker_metas,
        "files": copied_files,
        "warnings": warnings,
        "created_at": now_iso(),
    }
    write_json(chapter_dir / "chapter_meta.json", meta)
    info = {
        "status": "done",
        "title": ch.get("title"),
        "slug": ch.get("slug"),
        "start": ch.get("start"),
        "end": ch.get("end"),
        "mode": mode,
        "parts": part_summaries,
        "finished_at": now_iso(),
        "files": copied_files,
        "warnings": warnings,
        "marker_version": _pkg_version("marker-pdf"),
    }
    write_json(chapter_dir / "_autoocr.json", info)
    log(f"  wrote {chapter_dir / 'chapter.md'} ({len(md)} chars, {len(copied_files)} side files)")
    return info


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return None


def _query_nvidia_gpu() -> tuple[float | None, int | None]:
    """Return (compute capability, total VRAM MB) for GPU 0, or (None, None)."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=compute_cap,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return None, None
        first = out.stdout.strip().splitlines()[0]
        cap_s, mem_s = (x.strip() for x in first.split(",", 1))
        return float(cap_s), int(float(mem_s))
    except Exception:
        return None, None


def prepare_mode_environment(mode: str) -> list[str]:
    """Fix runtime-specific env issues before invoking marker; return notes.

    - Podman (unlike Docker) refuses unqualified image names in non-interactive
      runs with short-name-mode enforcing, which makes surya's vLLM backend fail
      with "short-name resolution enforced but cannot prompt without a TTY".
      Qualify the image with docker.io.
    - Surya's vLLM defaults assume a 24 GB GPU and bfloat16; pre-Ampere GPUs
      (compute capability < 8.0) cannot run bfloat16 in vLLM, and <=16 GB cards
      need the smaller T4 scheduling profile to avoid startup/concurrency OOMs.
      Only fill in env vars the user has not set explicitly.
    """
    notes: list[str] = []
    m = (mode or "").lower()
    if m in ("no_ocr", "fast", "indra"):
        return notes
    if os.environ.get("SURYA_INFERENCE_URL"):
        return notes
    if os.environ.get("SURYA_INFERENCE_BACKEND", "").lower() == "llamacpp":
        return notes

    configured = os.environ.get("SURYA_CONTAINER_RUNTIME")
    if configured:
        runtime = configured if Path(configured).expanduser().is_file() else shutil.which(configured)
    else:
        runtime = shutil.which("docker") or shutil.which("podman")

    if runtime and "podman" in Path(runtime).name.lower():
        image = os.environ.get("VLLM_DOCKER_IMAGE", "vllm/vllm-openai:v0.25.1")
        first = image.split("/", 1)[0]
        if "/" not in image or not ("." in first or ":" in first or first == "localhost"):
            qualified = "docker.io/" + (image if "/" in image else f"library/{image}")
            os.environ["VLLM_DOCKER_IMAGE"] = qualified
            notes.append(f"VLLM_DOCKER_IMAGE: {image!r} -> {qualified!r} (podman requires a qualified name)")

    cap, mem_mb = _query_nvidia_gpu()
    if cap is not None and cap < 8.0 and not os.environ.get("VLLM_DTYPE"):
        os.environ["VLLM_DTYPE"] = "float16"
        notes.append(f"VLLM_DTYPE=float16 (GPU compute capability {cap:g} has no bfloat16)")
    if mem_mb is not None and mem_mb <= 16384 and not os.environ.get("VLLM_GPU_TYPE"):
        os.environ["VLLM_GPU_TYPE"] = "t4"
        notes.append(f"VLLM_GPU_TYPE=t4 ({mem_mb} MB VRAM <= 16 GB)")
    return notes


def _surya_vllm_sentinel() -> Path:
    return Path.home() / ".cache" / "datalab" / "surya" / "vllm_server.json"


def _read_surya_vllm_sentinel() -> dict[str, Any] | None:
    try:
        data = json.loads(_surya_vllm_sentinel().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _container_is_running(name: str, runtime: str) -> bool:
    try:
        r = subprocess.run(
            [runtime, "inspect", "-f", "{{.State.Running}}", name],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0 and r.stdout.strip().lower() == "true"
    except Exception:
        return False


def begin_server_session(mode: str) -> tuple[list[str], Callable[[], None] | None]:
    """Keep one Surya vLLM container alive across marker batches in this run.

    Starting the vLLM container takes minutes on a small GPU (notably encoder
    cache profiling), while marker's default is to stop it after every call.
    Keep it alive for this autoocr run and stop it at the end, unless a server
    already existed before we started (then it may belong to the user) or the
    user explicitly configured keep-alive.
    """
    notes: list[str] = []
    m = (mode or "").lower()
    if m in ("no_ocr", "fast", "indra"):
        return notes, None
    if os.environ.get("SURYA_INFERENCE_URL"):
        return notes, None
    if os.environ.get("SURYA_INFERENCE_BACKEND", "").lower() == "llamacpp":
        return notes, None

    existing_keepalive = os.environ.get("SURYA_INFERENCE_KEEP_ALIVE")
    if existing_keepalive is not None:
        if existing_keepalive.strip().lower() not in ("", "0", "false", "no"):
            notes.append("SURYA_INFERENCE_KEEP_ALIVE is set; leaving server lifecycle to the user")
        return notes, None

    configured = os.environ.get("SURYA_CONTAINER_RUNTIME")
    if configured:
        runtime = configured if Path(configured).expanduser().is_file() else shutil.which(configured)
    else:
        runtime = shutil.which("docker") or shutil.which("podman")
    if not runtime:
        return notes, None

    sentinel = _read_surya_vllm_sentinel()
    existing = False
    if sentinel and sentinel.get("cleanup_kind") == "docker" and sentinel.get("cleanup_id"):
        rt = sentinel.get("runtime") or runtime
        existing = _container_is_running(str(sentinel["cleanup_id"]), str(rt))
    if existing:
        notes.append("SURYA_INFERENCE_KEEP_ALIVE=1 (attached to existing vLLM server; left running)")
        os.environ["SURYA_INFERENCE_KEEP_ALIVE"] = "1"
        return notes, None

    os.environ["SURYA_INFERENCE_KEEP_ALIVE"] = "1"
    notes.append("SURYA_INFERENCE_KEEP_ALIVE=1 (one vLLM server reused across batches; "
                 "stopped at end; first start can look silent for ~5-6 min on an 8 GB GPU)")

    def cleanup() -> None:
        data = _read_surya_vllm_sentinel()
        if not data:
            return
        name = str(data.get("cleanup_id") or "")
        rt = str(data.get("runtime") or runtime)
        if name and data.get("cleanup_kind") == "docker":
            try:
                subprocess.run([rt, "stop", name], capture_output=True, timeout=60)
            except Exception:
                pass
            if _container_is_running(name, rt):
                # Leave the sentinel in place so a later run/stop-server can
                # attach to or stop the surviving container.
                return
        try:
            _surya_vllm_sentinel().unlink(missing_ok=True)
        except OSError:
            pass

    return notes, cleanup


def cmd_stop_server(args: argparse.Namespace) -> int:
    """Stop a Surya container recorded in Surya's sentinel file."""
    data = _read_surya_vllm_sentinel()
    if not data:
        print("no Surya vLLM server sentinel found; nothing to stop")
        return 0
    name = str(data.get("cleanup_id") or "")
    kind = data.get("cleanup_kind")
    if not name or kind != "docker":
        print(f"sentinel does not describe a container: {data}")
        return 1
    rt = str(data.get("runtime") or shutil.which("podman") or shutil.which("docker") or "docker")
    try:
        subprocess.run([rt, "stop", name], capture_output=True, timeout=60)
    except Exception as exc:
        print(f"error stopping {name}: {exc}", file=sys.stderr)
        return 1
    if _container_is_running(name, rt):
        print(f"error: {name} is still running", file=sys.stderr)
        return 1
    try:
        _surya_vllm_sentinel().unlink(missing_ok=True)
    except OSError:
        pass
    print(f"stopped {name}")
    return 0


def check_mode_environment(mode: str) -> str | None:
    """Return an error string if the mode's inference server prerequisites are missing."""
    m = (mode or "").lower()
    if m in ("no_ocr", "fast", "indra"):
        return None
    if m not in ("balanced", "vllm", "surya", "accurate", "auto"):
        return f"unknown mode {mode!r}; expected no_ocr|fast|balanced|vllm|auto"
    if os.environ.get("SURYA_INFERENCE_URL"):
        return None
    backend = os.environ.get("SURYA_INFERENCE_BACKEND", "").lower()
    llama_bin = os.environ.get("LLAMA_CPP_BINARY", "llama-server")
    if backend == "llamacpp" and (shutil.which(llama_bin) or Path(llama_bin).exists()):
        return None
    if shutil.which("docker") or shutil.which("podman"):
        return None
    return (
        f"marker mode {mode!r} needs the Surya VLM inference server, but no "
        "SURYA_INFERENCE_URL is set and no docker/podman/llama-server is available. "
        "Use --mode fast (self-contained, works without a server), or start an "
        "inference server and set SURYA_INFERENCE_URL (see README.md)."
    )


def parse_only(spec: str | None, count: int) -> set[int] | None:
    if not spec:
        return None
    wanted: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a, b = int(a), int(b)
            if b < a:
                raise ValueError(f"bad chapter range {part}")
            wanted.update(range(a, b + 1))
        else:
            wanted.add(int(part))
    bad = sorted(i for i in wanted if i < 1 or i > count)
    if bad:
        raise ValueError(f"--only chapter numbers out of range: {bad} (plan has {count})")
    return wanted


def cmd_run(args: argparse.Namespace) -> int:
    mode = args.mode
    out_root = Path(args.out).expanduser().resolve()
    pdfs = find_pdfs(Path(args.input), recursive=args.recursive)
    extra_args: list[str] = []
    for a in (args.marker_arg or []):
        extra_args.extend(shlex.split(a))

    marker_bin = ""
    mode_notes: list[str] = []
    server_cleanup: Callable[[], None] | None = None
    if not args.dry_run:
        marker_bin = resolve_marker_bin(args.marker_bin)
        mode_err = check_mode_environment(mode)
        if mode_err:
            print(f"error: {mode_err}", file=sys.stderr)
            return 2
        mode_notes = prepare_mode_environment(mode)
        keepalive_notes, server_cleanup = begin_server_session(mode)
        mode_notes.extend(keepalive_notes)

    any_failed = False
    try:
      for pdf in pdfs:
        book_t0 = time.time()
        book_dir, plan, newly_planned = load_or_create_plan(
            pdf, out_root,
            force_plan=False,
            include_frontmatter=not args.no_frontmatter,
        )
        log = Logger(book_dir / "autoocr.log")
        try:
            log(f"=== {pdf.name}: {plan.get('pages')} pages, "
                f"{len(plan.get('chapters', []))} sections -> {book_dir}")
            for note in mode_notes:
                log(f"env: {note}")
            if newly_planned:
                log("created chapters.json automatically (run 'preview' to inspect)")
            errors, warnings = validate_plan(plan)
            for w in warnings:
                log(f"WARN: {w}")
            if errors:
                for e in errors:
                    log(f"ERROR in chapters.json: {e}")
                any_failed = True
                continue

            chapters = plan["chapters"]
            try:
                only = parse_only(args.only, len(chapters))
            except ValueError as exc:
                log(f"ERROR: {exc}")
                any_failed = True
                continue

            if args.dry_run:
                for idx, ch in enumerate(chapters):
                    num = idx + 1
                    if only is not None and num not in only:
                        continue
                    slug = safe_component(ch["slug"])
                    chapter_dir = book_dir / "chapters" / slug
                    state = read_json(chapter_dir / "_autoocr.json", {}) or {}
                    done = state.get("status") == "done" and (chapter_dir / "chapter.md").exists()
                    action = "skip (done)" if done and not args.force else "would run"
                    log(f"[dry-run] [{num:02d}/{len(chapters):02d}] {action}: "
                        f"{ch['title']} (PDF index {ch['start']}-{ch['end']}, mode={mode})")
                continue

            for idx, ch in enumerate(chapters):
                num = idx + 1
                if only is not None and num not in only:
                    continue
                slug = safe_component(ch["slug"])
                chapter_dir = book_dir / "chapters" / slug
                state_path = chapter_dir / "_autoocr.json"
                state = read_json(state_path, {}) or {}
                md_path = chapter_dir / "chapter.md"
                if (
                    not args.force
                    and state.get("status") == "done"
                    and md_path.exists()
                    and md_path.stat().st_size > 0
                ):
                    log(f"[{num:02d}/{len(chapters):02d}] skip (done): {ch['title']}")
                    continue

                start, end = int(ch["start"]), int(ch["end"])
                log(f"[{num:02d}/{len(chapters):02d}] {ch['title']} "
                    f"(PDF index {start}-{end}, {end - start + 1} pp)")
                work_dir = book_dir / ".work" / slug
                if work_dir.exists():
                    shutil.rmtree(work_dir)
                work_dir.mkdir(parents=True, exist_ok=True)

                # Pre-split the chapter into batches of at most max_pages.
                ranges: list[tuple[int, int]] = []
                cur = start
                while cur <= end:
                    nxt = min(end, cur + args.max_pages - 1)
                    ranges.append((cur, nxt))
                    cur = nxt + 1

                parts: list[dict[str, Any]] = []
                t0 = time.time()
                try:
                    for (a, b) in ranges:
                        parts.extend(convert_range_recursive(
                            marker_bin, pdf, a, b, work_dir, mode,
                            extra_args, args.timeout, args.disable_image_extraction,
                            log,
                        ))
                    info = finalize_chapter(chapter_dir, ch, parts, mode, log)
                    if not args.keep_parts:
                        shutil.rmtree(work_dir, ignore_errors=True)
                    time.sleep(0.5)  # let subprocess resources settle
                except Exception as exc:
                    log(f"  ERROR converting {ch['slug']}: {exc}")
                    chapter_dir.mkdir(parents=True, exist_ok=True)
                    write_json(state_path, {
                        "status": "failed",
                        "title": ch.get("title"),
                        "slug": ch.get("slug"),
                        "start": start,
                        "end": end,
                        "mode": mode,
                        "error": str(exc),
                        "failed_at": now_iso(),
                        "completed_parts": [
                            {"start": p["start"], "end": p["end"]} for p in parts
                        ],
                        "work_dir": str(work_dir),
                    })
                    any_failed = True
                    continue

            # Stitch completed chapters into book.md if everything is done.
            try:
                all_done = all(
                    (book_dir / "chapters" / safe_component(c["slug"]) / "chapter.md").exists()
                    for c in chapters
                )
                if all_done:
                    write_book_md(book_dir, plan)
                    log(f"wrote {book_dir / 'book.md'}")
                elif only is None:
                    log("not all chapters are done yet; skipping book.md")
            except Exception as exc:
                log(f"WARN could not stitch book.md: {exc}")
        finally:
            log(f"=== finished {pdf.name} in {time.time() - book_t0:.1f}s total")
            log.close()
    finally:
        if server_cleanup is not None:
            server_cleanup()

    return 1 if any_failed else 0


def write_book_md(book_dir: Path, plan: dict[str, Any]) -> Path:
    img_md_re = re.compile(r"(!\[[^\]]*\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
    html_src_re = re.compile(r"(<img[^>]+src=[\"'])([^\"']+)([\"'])")

    def rewrite(text: str, prefix: str) -> str:
        def repl(m: re.Match[str]) -> str:
            url = m.group(2)
            if re.match(r"^(https?:|data:|file:|/|#)", url):
                return m.group(0)
            return f"{m.group(1)}{prefix}{url}{m.group(3)}"
        text = img_md_re.sub(repl, text)
        text = html_src_re.sub(
            lambda m: m.group(0) if re.match(r"^(https?:|data:|file:|/|#)", m.group(2))
            else f"{m.group(1)}{prefix}{m.group(2)}{m.group(3)}",
            text,
        )
        return text

    chunks: list[str] = []
    for ch in plan["chapters"]:
        slug = safe_component(ch["slug"])
        md_path = book_dir / "chapters" / slug / "chapter.md"
        if not md_path.exists():
            continue
        body = rewrite(md_path.read_text(encoding="utf-8"), f"chapters/{slug}/").strip()
        chunks.append(f"# {ch.get('title', slug)}\n\n{body}\n")
    out = book_dir / "book.md"
    out.write_text("\n\n---\n\n".join(chunks) + "\n", encoding="utf-8")
    return out


def cmd_stitch(args: argparse.Namespace) -> int:
    out_root = Path(args.out).expanduser().resolve()
    pdfs = find_pdfs(Path(args.input), recursive=args.recursive)
    for pdf in pdfs:
        book_dir = book_out_dir(out_root, pdf)
        plan = read_json(book_dir / "chapters.json")
        if not isinstance(plan, dict):
            print(f"error: no plan at {book_dir / 'chapters.json'}", file=sys.stderr)
            return 1
        out = write_book_md(book_dir, plan)
        print(f"wrote {out}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    out_root = Path(args.out).expanduser().resolve()
    pdfs = find_pdfs(Path(args.input), recursive=args.recursive)
    for pdf in pdfs:
        book_dir, plan, created = load_or_create_plan(
            pdf, out_root,
            force_plan=args.force,
            include_frontmatter=not args.no_frontmatter,
        )
        plan_path = book_dir / "chapters.json"
        errors, warnings = validate_plan(plan)
        print(f"\n{plan['pdf']}")
        print(f"  pages={plan['pages']}  toc_entries={plan.get('toc_entries')}  "
              f"plan={'created' if created else 'existing'}  -> {plan_path}")
        for i, ch in enumerate(plan["chapters"]):
            print(f"  [{i + 1:02d}] {ch['slug']:42s} "
                  f"PDF {ch['start']:>3d}-{ch['end']:<3d} "
                  f"(viewer {ch['start'] + 1:>3d}-{ch['end'] + 1:<3d})  "
                  f"{ch.get('kind', ''):11s} {ch.get('title', '')}")
        for w in warnings:
            print(f"  WARN: {w}")
        for e in errors:
            print(f"  ERROR: {e}")
        print(f"  next: edit {plan_path} if needed, then run 'preview' and 'run'.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    out_root = Path(args.out).expanduser().resolve()
    pdfs = find_pdfs(Path(args.input), recursive=args.recursive)
    for pdf in pdfs:
        book_dir = book_out_dir(out_root, pdf)
        plan = read_json(book_dir / "chapters.json")
        if not isinstance(plan, dict):
            print(f"{pdf.name}: no plan yet")
            continue
        print(f"\n{plan['pdf']} -> {book_dir}")
        for i, ch in enumerate(plan["chapters"]):
            slug = safe_component(ch.get("slug", safe_component(f"section_{i}")))
            st = read_json(book_dir / "chapters" / slug / "_autoocr.json", {}) or {}
            status = st.get("status", "pending")
            extra = ""
            if status == "failed":
                extra = f"  error={st.get('error', '')[:80]}"
            elif st.get("warnings"):
                extra = "  WARN: " + " | ".join(str(w) for w in st["warnings"])
            print(f"  [{i + 1:02d}] {status:8s} {slug:42s} "
                  f"PDF {ch['start']}-{ch['end']}  {ch.get('title', '')}{extra}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    print("AutoOCR environment check")
    print(f"  python: {sys.version.split()[0]} ({sys.executable})")
    try:
        marker = resolve_marker_bin(args.marker_bin)
        print(f"  marker_single: {marker}")
        try:
            out = subprocess.run([marker, "--version"], capture_output=True, text=True, timeout=15)
            ver = (out.stdout or out.stderr).strip()
            if ver:
                print(f"  marker version: {ver.splitlines()[0]}")
        except Exception as exc:
            print(f"  marker version: ({exc})")
    except Exception as exc:
        print(f"  marker_single: NOT FOUND ({exc})")
    for pkg in ("marker-pdf", "surya-ocr", "indra-ocr", "torch", "vllm", "pypdfium2", "pillow", "pdftext"):
        v = _pkg_version(pkg)
        if v:
            print(f"  {pkg}: {v}")
    print(f"  pypdfium2 import: {'ok' if pdfium is not None else 'MISSING'}")
    print(f"  Pillow import: {'ok' if Image is not None else 'MISSING'}")
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            out = subprocess.run(
                [smi, "--query-gpu=name,memory.total,memory.used,compute_cap", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=15,
            )
            for line in out.stdout.strip().splitlines():
                print(f"  GPU: {line}")
        except Exception as exc:
            print(f"  GPU query failed: {exc}")
    else:
        print("  GPU: nvidia-smi not found")
    for label, val in (
        ("SURYA_INFERENCE_URL", os.environ.get("SURYA_INFERENCE_URL")),
        ("SURYA_INFERENCE_BACKEND", os.environ.get("SURYA_INFERENCE_BACKEND")),
        ("SURYA_CONTAINER_RUNTIME", os.environ.get("SURYA_CONTAINER_RUNTIME")),
        ("VLLM_DOCKER_IMAGE", os.environ.get("VLLM_DOCKER_IMAGE")),
        ("VLLM_GPU_TYPE", os.environ.get("VLLM_GPU_TYPE")),
        ("VLLM_DTYPE", os.environ.get("VLLM_DTYPE")),
    ):
        if val:
            print(f"  env {label}={val}")
    for tool in ("docker", "podman", "llama-server"):
        print(f"  {tool}: {shutil.which(tool) or 'not found'}")
    print("\nModes:")
    print("  fast    : self-contained ONNX (default here) - no server, CPU/GPU-light")
    print("  no_ocr  : text layer only, no OCR")
    print("  balanced: routes math/tables/scans to Surya VLM; needs a server")
    print("  vllm    : full-page Surya VLM; needs a server")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def add_common_input(p: argparse.ArgumentParser) -> None:
    p.add_argument("input", help="PDF file, or a directory of PDFs")
    p.add_argument("--out", default=DEFAULT_OUT, help=f"output root (default: {DEFAULT_OUT})")
    p.add_argument("--recursive", action="store_true", help="recurse into subdirectories for PDFs")
    p.add_argument("--no-frontmatter", action="store_true", help="exclude front matter from auto-plan")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="autoocr.py",
        description="Chapter-aware, resumable marker-pdf wrapper for textbooks.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Typical flow:\n"
            "  python autoocr.py plan book.pdf        # inspect/edit chapters.json\n"
            "  python autoocr.py preview book.pdf     # contact sheet of chapter boundaries\n"
            "  python autoocr.py run book.pdf --mode balanced\n"
            "  python autoocr.py status book.pdf\n"
        ),
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("bind", help="merge split PDFs listed in a bind.json manifest into one book + plan")
    p.add_argument("manifest", help="bind.json file, or a directory containing bind.json")
    p.add_argument("--out", default=DEFAULT_OUT, help=f"output root (default: {DEFAULT_OUT})")
    p.add_argument("--pdf-dir", default=None,
                   help="directory for the merged PDF (default: the manifest's directory)")
    p.add_argument("--force", action="store_true", help="overwrite an existing merged PDF and chapters.json")
    p.add_argument("--dry-run", action="store_true", help="show the sections/paths without writing anything")
    p.set_defaults(func=cmd_bind)

    p = sub.add_parser("plan", help="create chapters.json from PDF bookmarks")
    add_common_input(p)
    p.add_argument("--force", action="store_true", help="overwrite an existing chapters.json")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("preview", help="render boundary pages contact sheet + text preview")
    add_common_input(p)
    p.add_argument("--dpi", type=int, default=60, help="thumbnail render DPI (default: 60)")
    p.add_argument("--open", action="store_true", help="open contact sheet with xdg-open")
    p.set_defaults(func=cmd_preview)

    p = sub.add_parser("show", help="print extracted text of PDF page indices (0-based)")
    p.add_argument("pdf", help="PDF file")
    p.add_argument("--pages", default=None, help="0-based page indices, e.g. 19-22,25 (default: all)")
    p.add_argument("--chars", type=int, default=400, help="max chars per page (default: 400)")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("run", help="OCR chapters with marker_single")
    add_common_input(p)
    p.add_argument("--mode", default=DEFAULT_MODE,
                   choices=["no_ocr", "fast", "balanced", "vllm", "auto"],
                   help="marker mode (default: balanced, uses the Surya VLM server; "
                        "use fast for a self-contained fallback)")
    p.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES,
                   help=f"max pages per marker subprocess call (default: {DEFAULT_MAX_PAGES})")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                   help=f"per-call timeout in seconds (default: {DEFAULT_TIMEOUT})")
    p.add_argument("--only", default=None, help="1-based chapter numbers to run, e.g. 1,3-5")
    p.add_argument("--force", action="store_true", help="redo chapters marked done")
    p.add_argument("--keep-parts", action="store_true", help="keep per-batch work directory")
    p.add_argument("--disable-image-extraction", action="store_true",
                   help="pass --disable_image_extraction to marker")
    p.add_argument("--marker-bin", default=None, help="path to marker_single")
    p.add_argument("--marker-arg", action="append", default=[],
                   help="extra marker argument(s), repeatable; shell-quoted")
    p.add_argument("--dry-run", action="store_true", help="show which chapters would run, without calling marker")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="show chapter completion status")
    add_common_input(p)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("stitch", help="assemble completed chapters into book.md")
    add_common_input(p)
    p.set_defaults(func=cmd_stitch)

    p = sub.add_parser("doctor", help="check environment, marker, GPU, server prerequisites")
    p.add_argument("--marker-bin", default=None)
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("stop-server", help="stop the Surya vLLM container recorded by Surya")
    p.set_defaults(func=cmd_stop_server)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
