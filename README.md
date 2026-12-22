# AutoOCR

AutoOCR is a lightweight, single-file wrapper around
[`marker-pdf`](https://github.com/datalab-to/marker) for converting entire
books into chapter-by-chapter markdown on a single consumer or workstation
GPU without running out of memory.

Instead of sending a whole textbook to marker at once, AutoOCR first splits
the PDF into editable sections using its bookmarks (or a sensible fallback
when there are none), then converts each chapter page range separately in
bounded batches. Each batch runs in its own subprocess so Python, ONNX and
CUDA memory are released between batches. Failed batches are automatically
split in half and retried, and completed chapters are recorded on disk, so a
long OCR run is resumable and easy to debug. Marker's output is kept in a normal folder structure, with one folder per
chapter and an optional stitched `book.md` for the whole book.

`autoocr.py` only wraps marker, all states live in plain files (`chapters.json`, logs, per-chapter metadata),
so runs are inspectable, editable and resumable.

## Installation

Requirements:

- Python 3.10+
- `marker-pdf` (provides `marker_single`, `pypdfium2` and `Pillow`)
- `pypdf` (pure Python; used by `bind` to write PDF outline bookmarks)

```bash
conda create -n AutoOCR python=3.12 -y
conda activate AutoOCR
pip install marker-pdf pypdf
python autoocr.py doctor
```

For the higher-quality VLM modes (`balanced` and `vllm`), AutoOCR also needs
a GPU and either Podman/Docker or an existing Surya vLLM server. `fast` mode
runs locally with just the Python environment.

## Quick start

```bash
# 1. Create/check the chapter plan (reads the PDF's top-level bookmarks).
python autoocr.py plan book.pdf

# 2. Render a contact sheet and text snippets for every chapter boundary.
python autoocr.py preview book.pdf --open

# 3. Edit chapters.json if a range is wrong, then inspect again if needed.
#    (start/end are 0-based PDF page indices, inclusive - same as marker.)

# 4. OCR everything. Resumable; Ctrl-C is clean and skips finished chapters.
python autoocr.py run book.pdf --mode balanced

# 5. Check progress / assemble the whole book.
python autoocr.py status book.pdf
python autoocr.py stitch book.pdf
```

Output goes under `./OCR_Output/<pdf-stem>/` by default. Pass `--out /some/dir`
to change it.

To start with one chapter:

```bash
python autoocr.py run book.pdf --only 2 --mode balanced
```

`--only` takes 1-based chapter numbers from `plan`/`status`, e.g. `--only 2`
or `--only 1,3-5`. `--dry-run` prints what would run without starting marker.

## What you get

```text
OCR_Output/
└── book/
    ├── chapters.json                 # editable plan: page ranges + titles
    ├── source.json                   # source PDF path/size/mtime
    ├── autoocr.log                   # per-book run log
    ├── preview/
    │   ├── chapters_contact_sheet.png # picture of first/last page of each chapter
    │   └── chapters_preview.txt
    ├── chapters/
    │   └── 01_1_introduction/
    │       ├── chapter.md            # merged markdown for this chapter
    │       ├── chapter_meta.json     # marker metadata per marker call
    │       ├── _autoocr.json         # done/failed state, parts, timings
    │       └── <images / side files referenced by chapter.md>
    ├── .work/                        # temp per-batch marker output
    └── book.md                       # all chapters stitched (when complete)
```

`chapters.json` is the source of truth. Each chapter has:

```json
{"title": "1 Introduction", "start": 10, "end": 30,
 "kind": "chapter", "slug": "01_1_introduction"}
```

`start` and `end` are **0-based inclusive PDF page indices**, exactly what
`marker_single --page_range` expects. `preview` and `plan` also print the
1-based viewer page numbers so you can cross-check with a PDF reader. Edit
`start`/`end` freely (keep chapters non-overlapping and ordered), or change
`slug` to change the folder name. Avoid running two books with the same PDF
basename into the same `--out` root; their folders would collide.

Other useful commands:

```bash
# Print extracted text for 0-based PDF page indices (sanity-check a boundary).
python autoocr.py show book.pdf --pages 19-21

# Recreate chapters.json from bookmarks (discards manual range edits).
python autoocr.py plan book.pdf --force

# Redo one chapter even if marked done; keep marker's per-batch raw output.
python autoocr.py run book.pdf --only 2 --force --keep-parts

# Stop a leftover Surya vLLM container (normally autoocr stops its own).
python autoocr.py stop-server

# All PDFs in a folder (non-recursive by default; add --recursive).
python autoocr.py run ./books --out ./OCR_Output --mode fast
```

## A folder of PDFs

`--input` accepts either one PDF or a directory of PDFs (add `--recursive`
to include subdirectories). Each PDF is treated as its own book with its own
`<pdf-stem>/` output folder, plan, preview, status and `book.md`.

Use this when a folder contains several separate textbooks. If a single book
is split across multiple PDFs (one per chapter, volume, etc.), use `bind`
first so it is treated as one book. Rename PDFs to avoid duplicate basenames
in the same `--out` root.

## Binding split PDFs into one book

If a book is split into one PDF per chapter, preface, appendix or index,
write a small `bind.json` manifest listing the PDFs in reading order. `bind`
merges them into one full-book PDF and creates the normal `chapters.json`
plan (one section per source PDF, with cumulative 0-based page ranges). It
does not run OCR.

Example layout:

```text
my_book/
├── bind.json
├── parts/
│   ├── 00_title.pdf
│   ├── 01_chapter_1.pdf
│   ├── 02_chapter_2.pdf
│   └── 03_index.pdf
└── my_book.pdf                    # generated by bind
```

```json
{
  "title": "My Book",
  "sources": [
    {"file": "parts/00_title.pdf", "title": "Title Page", "kind": "frontmatter"},
    {"file": "parts/01_chapter_1.pdf", "title": "Chapter 1: Introduction", "kind": "chapter"},
    {"file": "parts/02_chapter_2.pdf", "title": "Chapter 2: Methods", "kind": "chapter"},
    {"file": "parts/03_index.pdf", "title": "Index", "kind": "backmatter"}
  ]
}
```

```bash
# Inspect the sections/page ranges that would be produced (writes nothing).
python autoocr.py bind my_book/bind.json --dry-run

# Merge the PDFs and create the plan.
python autoocr.py bind my_book/bind.json

# Then inspect boundaries and OCR as usual, using the merged PDF path printed by bind.
python autoocr.py preview my_book/my_book.pdf
python autoocr.py run my_book/my_book.pdf --mode balanced
```

Manifest rules:

- `title` becomes the book slug (unless `"slug"` is provided).
- `sources` is an ordered list. Each entry is either a filename string or an
  object with `file`, optional `title`, and optional `kind`.
- Relative paths are resolved from the manifest's directory. Duplicate source
  paths are rejected.
- Every page of each listed source is included. Leave unwanted files out of
  `sources`.
- Missing `title` falls back to the filename; missing `kind` is classified
  automatically (`chapter`, `frontmatter`, `appendix`, `backmatter`, `section`).
- By default the merged PDF is written next to the manifest as `<slug>.pdf`
  and the plan goes to `OCR_Output/<slug>/chapters.json`. Use `--pdf-dir` to
  put the merged PDF elsewhere and `--out` to change the output root.
- `--force` rebuilds the merged PDF and plan. Existing chapter OCR output is
  left untouched, so re-run chapters whose page ranges changed.

`bind` also writes a PDF outline: one top-level bookmark per manifest
section, plus nested bookmarks copied from each source PDF and shifted to
their merged page positions. A source PDF's page-0 root bookmark is replaced
by the manifest section title to avoid duplicate chapter titles; unresolved
destinations are skipped. The plan still comes from `chapters.json`.
`source.json` records the manifest and per-source spans for provenance.

`pypdf` is required to write the outline. If it is missing, `bind` stops
before writing anything and prints the install command.

## How chapter ranges are chosen

1. **Top-level PDF bookmarks** (`pypdfium2` `get_toc()`). The first numbered
   chapter starts the chapter list; leading bookmarks become one `Front Matter`
   section unless `--no-frontmatter` is passed. Chapters run until the page
   before the next bookmark.
2. **Text fallback** if there are no usable bookmarks: pages beginning with
   `CHAPTER N` are detected.
3. **Bookmark fallback** if bookmarks exist but none are numbered chapters:
   leading front-matter bookmarks are grouped, the rest become sections.
4. **Fixed 25-page chunks** as a last resort.

If a plan is clearly wrong, edit `chapters.json` by hand. AutoOCR never
rewrites an existing plan unless you pass `--force` to `plan`.

## Batching and recovery

- Each chapter runs in batches of at most `--max-pages` pages (default
  **40**). Every batch is a separate `marker_single` subprocess, releasing
  memory between batches. In VLM modes one vLLM server is reused across the
  whole run and stopped at the end.
- If marker fails (non-zero exit, timeout, or no markdown), the batch range is
  halved and retried recursively down to a single page (which gets one retry).
- A chapter that still fails is marked `failed` in `_autoocr.json`, its logs
  and partial work remain under `.work/`, and the run continues. Re-running
  resumes pending/failed chapters; completed chapters are skipped unless
  `--force` is given.
- `--timeout` (default 1800 s) kills a stuck marker call and its process
  group. Ctrl-C also terminates the marker child so GPU memory is not left
  occupied.
- Each marker call logs to `.work/<slug>/<start>_<end>/marker.log`. Use
  `--keep-parts` to keep per-batch outputs.
- Images and side files from all parts are copied into the chapter folder;
  duplicate filenames are renamed and markdown links rewritten. `chapter.md`
  concatenates parts in page order.

Chapters run sequentially to avoid GPU OOM. If you see CUDA memory errors,
lower `--max-pages` (for example to 20) and increase `--timeout` if needed.
Do not run two AutoOCR/marker processes in parallel on the same GPU.

## Modes

`autoocr.py` passes `--mode` directly to marker.

| `--mode` | What runs | Server needed? | Notes |
|---|---|---|---|
| `balanced` (default) | PDF text layer where present; Surya 2.5 VLM for math/tables/scans and pages needing OCR | **Yes** | Best overall quality for normal textbooks: embedded text is preserved and the VLM handles equations. Uses the vLLM container or `SURYA_INFERENCE_URL`. |
| `vllm` | Full-page Surya VLM on every page | **Yes** | Highest quality on scanned/hard pages and most consistent layout, but slowest. |
| `fast` | Indra ONNX layout + OCR, self-contained | No | Offline fallback using only the Python environment. Math/equations can be lossy. |
| `no_ocr` | Text layer + ONNX layout only | No | Very fast; skips OCR and misses math/scanned regions. |
| `auto` | Marker chooses balanced on GPU, fast on CPU | Depends | Useful when the same command may run with or without a GPU. |

`balanced` is the recommended default for digital textbooks, and `vllm` for
scans where even the text layer is unreliable. Use `fast` if you cannot
run the VLM container.

### Automatic container setup

For container-based modes, `autoocr.py` handles several common failure points.

- The first run downloads the vLLM image and Surya model; container startup
  can take several minutes while vLLM profiles its encoder cache. Later
  batches reuse the running server.
- Keeps the vLLM container alive for the whole `autoocr run` invocation and
  stops it at the end. If a server was already running, AutoOCR attaches to it
  and leaves it running. Set `SURYA_INFERENCE_KEEP_ALIVE=0` to disable reuse.

If the VLM server cannot be reached in `balanced` mode, marker silently falls
back to Indra. AutoOCR detects the warning and records it under `warnings` in
`_autoocr.json` / `chapter_meta.json`, and `status` displays it. Re-run such a
chapter with `--force` once the server works.

You can manage the server yourself and set `SURYA_INFERENCE_URL`; see
Surya's inference documentation for the `llama-server` alternative. AutoOCR
refuses `balanced`/`vllm`/`auto` early if neither a URL nor a local
Docker/Podman/`llama-server` is available. Check with
`python autoocr.py doctor`.

## Inspecting chapter boundaries

`preview` renders a contact sheet of the first and last page of every section
with titles and page numbers, plus `chapters_preview.txt` containing text
snippets from those pages. This is usually enough to verify boundaries
without opening the PDF. For a closer look use `show --pages A-B` (0-based
indices, same as the plan), or edit `chapters.json` and run `preview` again.

## Troubleshooting

- **`marker_single not found`**: activate the conda environment or pass
  `--marker-bin /path/to/marker_single`.
- **Balanced/vllm immediately errors**: no server prerequisite was detected.
  Use `--mode fast`, or start a server and set `SURYA_INFERENCE_URL`.
- **First balanced/vllm run takes several minutes**: expected while vLLM
  profiles its image encoder cache. The server is reused afterwards. Watch
  `podman ps` / `podman logs -f surya-vllm-<port>`, and look for `ok pages ...`
  lines in `autoocr.log`.
- **`status` shows `WARN: Surya VLM server was unavailable...`**: marker fell
  back to Indra for that chapter (lower quality). Fix the server, then run
  `python autoocr.py run book.pdf --mode balanced --force --only N`.
- **Podman image pull / short-name errors**: AutoOCR qualifies the image name
  and applies GPU-specific overrides automatically. Run
  `python autoocr.py doctor` to see the active settings.
- **A chapter is `failed`**: read `autoocr.log` and the `marker.log` under
  `.work/`; fix the cause (e.g. lower `--max-pages`) and rerun the same
  command (it resumes pending/failed chapters) or use `--only N`.
- **Stopped mid-chapter**: rerun the command; completed chapters are skipped
  and the incomplete chapter restarts its work directory.
- **Bad page range in plan**: edit `chapters.json` and keep `start`/`end`
  ordered and non-overlapping. `run` validates before starting.
- **Inspecting a PDF without a text layer**: `show` prints little; rely on
  the preview contact sheet.
- **Marker output has no images**: if marker's `fast` mode does not emit image
  files, AutoOCR still produces markdown; when images exist, they are copied
  and linked automatically.
