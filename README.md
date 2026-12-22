# AutoOCR

A single-file, chapter-aware wrapper around
[`marker_single`](https://github.com/datalab-to/marker) for turning one PDF or
a directory of PDFs into per-chapter marker output without exhausting GPU
memory.

`autoocr.py` only orchestrates marker; the actual OCR is still marker-pdf.
All state lives in plain files (`chapters.json`, logs, per-chapter metadata),
so runs are inspectable, editable and resumable.

## Install

The wrapper itself needs only:

- Python 3.10+
- `pypdfium2` and `Pillow` (both are installed by `marker-pdf`)
- `marker-pdf` in the same environment, providing `marker_single`
- `pypdf` (pure Python; used by `bind` to write PDF outline bookmarks)

If you are creating the environment from scratch:

```bash
conda create -n AutoOCR python=3.12 -y
conda activate AutoOCR
pip install marker-pdf pypdf
# pypdfium2 and Pillow come with marker-pdf; verify with:
python autoocr.py doctor
```

Known working versions in the environment used to develop this:

- Python 3.13.0, marker-pdf 2.2.1, surya-ocr 0.24.1, indra-ocr 1.3.1
- torch 2.14.0+cu130, pypdfium2 5.10.1, Pillow 13.0.0, pypdf 7.4.2
- NVIDIA RTX 2080 Super Max-Q, 8 GB VRAM, compute capability 7.5

## Quick start

```bash
# 1. Create/check the chapter plan (reads the PDF's top-level bookmarks).
python autoocr.py plan ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf

# 2. Render a contact sheet and text snippets for every chapter boundary.
python autoocr.py preview ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf --open

# 3. Edit chapters.json if a range is wrong, then inspect again if needed.
#    (start/end are 0-based PDF page indices, inclusive - same as marker.)

# 4. OCR everything. Resumable; Ctrl-C is clean and skips finished chapters.
#    balanced = high quality: keeps the PDF's embedded text and uses the VLM
#    for math/tables/scans. Needs podman/docker + GPU (first run pulls ~9 GB).
python autoocr.py run ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf --mode balanced

# 5. Check progress / assemble the whole book.
python autoocr.py status ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf
python autoocr.py stitch ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf
```

By default output goes under `./OCR_Output/<pdf-stem>/` relative to the
current directory. Pass `--out /some/dir` to change it.

Starting with one chapter or a chapter you care about:

```bash
python autoocr.py run ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf \
    --only 2 --mode balanced
```

`--only` takes 1-based chapter numbers from `plan`/`status`, e.g. `--only 2`
or `--only 1,3-5`. `--dry-run` prints what would run without starting marker.

## What you get

```text
OCR_Output/
└── griffiths_4ed/
    ├── chapters.json                 # editable plan: page ranges + titles
    ├── source.json                   # source PDF path/size/mtime
    ├── autoocr.log                   # per-book run log
    ├── preview/
    │   ├── chapters_contact_sheet.png
    │   └── chapters_preview.txt
    ├── chapters/
    │   └── 01_1_vector_analysis/
    │       ├── chapter.md            # merged markdown for this chapter
    │       ├── chapter_meta.json     # marker metadata per marker call
    │       ├── _autoocr.json         # done/failed state, parts, timings
    │       └── <images / side files referenced by chapter.md>
    ├── .work/                        # temp per-batch marker output
    └── book.md                       # all chapters stitched (when complete)
```

`chapters.json` is the source of truth. Each chapter has:

```json
{"title": "2 Electrostatics", "start": 77, "end": 130,
 "kind": "chapter", "slug": "02_2_electrostatics"}
```

`start` and `end` are **0-based inclusive PDF page indices**, exactly what
`marker_single --page_range` expects. `preview` and `plan` also print the
1-based viewer page numbers so you can cross-check with a PDF reader. Edit
`start`/`end` freely (keep chapters non-overlapping and ordered), or change
`slug` to change the folder name. Do not run two books with the same PDF
basename into the same `--out` root; their folders would collide.

Other useful commands:

```bash
# Print extracted text for 0-based PDF page indices (sanity-check a boundary).
python autoocr.py show ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf --pages 19-21

# Recreate chapters.json from bookmarks (discards manual range edits).
python autoocr.py plan ../TestRuns/GriffElectroDyn/griffiths_4ed.pdf --force

# Redo one chapter even if marked done; keep marker's per-batch raw output.
python autoocr.py run book.pdf --only 2 --force --keep-parts

# Stop a leftover Surya vLLM container (normally autoocr stops its own).
python autoocr.py stop-server

# All PDFs in a folder (non-recursive by default; add --recursive).
python autoocr.py run ./textbooks --out ./OCR_Output --mode fast
```

## A folder of PDFs

`--input` accepts either one PDF or a directory of PDFs (add `--recursive`
to include subdirectories). Each PDF is treated as its own book: it gets its
own `<pdf-stem>/` output folder, its own `chapters.json`, preview, status and
`book.md`.

That is usually what you want when the folder holds several textbooks. If a
single textbook is split into multiple PDFs (e.g. one PDF per chapter or
volume), use `bind` first (next section) rather than treating each part as a
separate book. Rename PDFs to avoid duplicate basenames in the same `--out`
root. `plan`, `preview`, `show`, `run`, `status` and `stitch` all accept the
same folder input.

## Binding split PDFs into one book

When a textbook is split into one PDF per chapter, preface, appendix, index,
etc., write a small `bind.json` manifest listing the source PDFs in reading
order. `bind` merges them page-for-page into one full-book PDF and creates the
normal `chapters.json` plan (one section per source PDF, with cumulative
0-based page ranges). It does not run OCR.

Example layout:

```text
BooksStitching/TheoryOfSimpleLiquids/
├── bind.json
├── Book/
│   ├── Title-Page.pdf
│   ├── Chapter-1-Introduction.pdf
│   └── ...
├── theory_of_simple_liquids.pdf   # generated by bind
└── (OCR output goes to AutoOCR/OCR_Output/theory_of_simple_liquids/)
```

`bind.json`:

```json
{
  "title": "Theory of Simple Liquids",
  "sources": [
    {"file": "Book/Title-Page.pdf", "title": "Title Page", "kind": "frontmatter"},
    {"file": "Book/Preface.pdf", "title": "Preface", "kind": "frontmatter"},
    {"file": "Book/Chapter-1-Introduction.pdf", "title": "Chapter 1: Introduction", "kind": "chapter"},
    {"file": "Book/Appendix-A.pdf", "title": "Appendix A: Useful Formulas", "kind": "appendix"},
    {"file": "Book/Index.pdf", "title": "Index", "kind": "backmatter"}
  ]
}
```

```bash
# Inspect the sections/page ranges that would be produced (writes nothing).
python autoocr.py bind BooksStitching/TheoryOfSimpleLiquids/bind.json --dry-run

# Merge the PDFs and create the plan.
python autoocr.py bind BooksStitching/TheoryOfSimpleLiquids/bind.json

# Then inspect boundaries and OCR as usual, using the merged PDF path printed by bind.
python autoocr.py preview BooksStitching/TheoryOfSimpleLiquids/theory_of_simple_liquids.pdf
python autoocr.py run BooksStitching/TheoryOfSimpleLiquids/theory_of_simple_liquids.pdf --mode balanced
```

Manifest rules:

- `title` becomes the book slug (unless `"slug"` is provided).
- `sources` is an ordered list. Each entry is either a filename string or an
  object with `file`, optional `title`, and optional `kind`.
- Relative file paths are resolved from the manifest's directory.
- Every page of each listed source PDF is included. Leave an unwanted file
  (for example a duplicate appendix PDF) out of `sources`; duplicate entries
  for the same path are rejected.
- If a source `title` is omitted, it falls back to the filename; `kind` falls
  back to the same auto-classification as `plan` (`chapter`, `frontmatter`,
  `appendix`, `backmatter`, `section`).
- By default the merged PDF is written next to the manifest as `<slug>.pdf`,
  and the plan goes to `OCR_Output/<slug>/chapters.json`. Use `--pdf-dir` to
  put the merged PDF elsewhere and `--out` to change the output root.
- `--force` rebuilds an existing merged PDF and `chapters.json`. Existing
  per-chapter OCR output is left untouched, so delete or re-run those chapters
  yourself if the page ranges changed.

`bind` also writes a PDF outline (bookmarks) into the merged PDF: one
top-level bookmark for every manifest section, plus the nested bookmarks from
each source PDF shifted to its merged page position. A source's own top-level
page-0 root bookmark (usually its chapter/document title) is replaced by the
manifest section title so chapter titles are not duplicated; bookmarks whose
destinations cannot be resolved are skipped. The plan and OCR output still
come from the manifest (`chapters.json`), not from these outline bookmarks.

`bind` records the manifest path and per-source page spans in the plan under
`"bind"` (including how many source bookmarks each PDF contributed), and also
writes `source.json` with the same provenance so a bound book can be audited
easily. `pypdf` is required to write the outline; if it is missing, `bind`
stops before writing anything and prints the `pip install pypdf` command.

## How chapter ranges are chosen

1. **Top-level PDF bookmarks** are used (`pypdfium2` `get_toc()`). The first
   numbered chapter (e.g. `1 Vector Analysis`) starts the chapter list.
   Leading bookmarks become one `Front Matter` section unless
   `--no-frontmatter` is passed. Following bookmarks (appendices, index) each
   get their own section; each chapter runs until the page before the next
   bookmark starts.
   For Griffiths 4th ed. this yields 17 sections: Front Matter, 12 chapters,
   Appendices A/B/C, Index.
2. **Text fallback** if there are no usable bookmarks: pages beginning with
   `CHAPTER N` are detected.
3. **Bookmark fallback** if there are bookmarks but none are numbered
   chapters: leading front-matter bookmarks are grouped, the rest become
   sections.
4. **Fixed chunks** of 25 pages as a last resort.

If a plan is clearly wrong, edit `chapters.json` by hand; the tool never
rewrites an existing plan unless you pass `--force` to `plan`.

## How batching and crash recovery work

- Each chapter is processed in batches of at most `--max-pages` pages
  (default **40**). Every batch is a separate `marker_single` subprocess, so
  Python/ONNX/CUDA memory is released between batches and between chapters.
  In VLM modes a single vLLM server container is kept alive across batches
  for the whole `autoocr run` invocation and stopped at the end (see Modes).
- If a marker call fails (non-zero exit, timeout, or no markdown produced),
  the wrapper **halves the page range and retries recursively** until it
  succeeds or reaches a single page. A single page gets one retry.
- If a chapter still fails, it is marked `failed` in `_autoocr.json`, the
  error and partial work stay under `.work/`, and the run continues with the
  next chapter. Re-running resumes it. Completed chapters are skipped unless
  `--force` is given.
- `--timeout` (default 1800 s) kills a stuck marker call and its whole
  process group. Ctrl-C also terminates the marker child, so GPU memory is
  not left occupied.
- Each marker call's stdout/stderr is saved to `.work/<slug>/<start>_<end>/marker.log`
  (and the final part logs remain if `--keep-parts` is used).
- Image/side files from all parts are copied into the chapter folder; if
  marker reuses a filename across parts, it is renamed and the markdown link
  is rewritten. `chapter.md` concatenates the parts in page order.

For an 8 GB GPU, if you see CUDA OOM, lower `--max-pages` (e.g. 20) and
increase `--timeout` if needed. Do **not** run two AutoOCR/marker processes
in parallel on the same GPU.

## Modes: quality first (balanced / vllm), fast fallback

`autoocr.py` passes `--mode` straight to marker. Quality is the priority;
a textbook can take a few hours.

| `--mode` | What runs | Server needed? | Notes |
|---|---|---|---|
| `balanced` (default) | PDF text layer where present; Surya 2.5 VLM for math/tables/scans and pages needing OCR | **Yes** | Best overall quality for normal textbooks: embedded text is preserved exactly and the VLM handles equations. Requires the vLLM container (or `SURYA_INFERENCE_URL`). |
| `vllm` | Full-page Surya VLM on every page | **Yes** | Highest quality on scanned/hard pages and the most consistent layout, but slowest; same server requirement. |
| `fast` | Indra ONNX layout + OCR, self-contained | No | Offline fallback that works with just the conda env. Math/equations can be lossy. |
| `no_ocr` | Text layer + ONNX layout only | No | Very fast, skips OCR; misses math and scanned regions. |
| `auto` | Marker picks: balanced on GPU, fast on CPU | Depends | On this machine GPU means balanced + server. |

`balanced` is the recommended default for digital textbooks and `vllm` for
scans where even the text layer is unreliable. Only use `fast` if you cannot
run the vLLM container.

### What autoocr sets up automatically

For container-based modes, `autoocr.py` fixes the things that otherwise make
Surya's vLLM backend fail on a medium/older GPU:

- Qualifies the image name (`vllm/vllm-openai:v0.25.1` ->
  `docker.io/vllm/vllm-openai:v0.25.1`) so rootless **podman** does not fail
  with `short-name resolution enforced but cannot prompt without a TTY`.
- On GPUs without bfloat16 support (compute capability < 8.0, e.g. Turing
  RTX 2080), sets `VLLM_DTYPE=float16`.
- On GPUs with <= 16 GB VRAM, sets `VLLM_GPU_TYPE=t4` (smaller scheduler
  profile: max 16 sequences / 4096 batched tokens) to avoid OOM at startup.
- Sets `SURYA_INFERENCE_KEEP_ALIVE=1` for the duration of `autoocr run` so the
  vLLM container is started once and reused across every batch/chapter/book,
  then stopped at the end. On an 8 GB RTX 2080 Super, container startup takes
  about 5-6 minutes (encoder-cache profiling dominates); inference itself is
  fast. If a server was already running before the command, it is attached to
  and left running. Set `SURYA_INFERENCE_KEEP_ALIVE=0` to disable reuse, or
  set it to `1` yourself to manage the server's lifetime.
- First run downloads the `vllm-openai` image (~8.8 GB compressed, ~19 GB on
  disk) and the Surya model (~1.4 GB).

If the VLM server cannot be reached in `balanced` mode, marker silently falls
back to Indra. `autoocr.py` detects that warning and logs
`WARN: Surya VLM server was unavailable; marker fell back to Indra OCR...`,
and stores it under `warnings` in `_autoocr.json` / `chapter_meta.json` so
`status` shows it. A chapter with that warning should be re-run with
`--force` once the server works.

You can also manage the server yourself and set `SURYA_INFERENCE_URL`;
see `surya/inference` for the `llama-server` alternative. `autoocr.py`
refuses `balanced`/`vllm`/`auto` early if neither a URL nor a local
Docker/Podman/`llama-server` is available. Check with
`python autoocr.py doctor`.

## Inspecting chapter boundaries

`preview` renders a contact sheet of the first and last page of every section
with the section title and page numbers, plus a text preview
(`chapters_preview.txt`) containing extracted text from those pages. This is
usually enough to verify chapter boundaries without opening the PDF. For a
closer look use `show --pages A-B` (0-based indices, same as the plan) or
edit `chapters.json` and run `preview` again.

## Troubleshooting

- **`marker_single not found`**: activate the conda environment or pass
  `--marker-bin /path/to/marker_single`.
- **Balanced/vllm immediately errors**: no server prerequisite detected; use
  `--mode fast` or start a server and set `SURYA_INFERENCE_URL`.
- **First balanced/vllm run seems to hang for ~5-6 minutes**: expected on a
  small GPU; vLLM is profiling its image encoder cache. The container is then
  reused for the rest of the run (later batches take only seconds per startup).
  Watch progress with `podman ps` / `podman logs -f surya-vllm-<port>`, and see
  `autoocr.log` for `ok pages ...` lines.
- **`status` shows `WARN: Surya VLM server was unavailable...`**: marker fell
  back to Indra for that chapter (lower quality). Fix the server, then re-run
  `python autoocr.py run book.pdf --mode balanced --force --only N`.
- **Podman image pull / short name errors**: autoocr qualifies the image and
  sets Turing float16 / small-GPU settings automatically; run
  `python autoocr.py doctor` to see the active env overrides.
- **A chapter is `failed`**: read `autoocr.log` and the `marker.log` under
  `.work/`; fix the cause (e.g. lower `--max-pages`), then rerun the same
  command (it resumes failed/pending chapters) or `--only N`.
- **Stopped mid-chapter**: just rerun; finished chapters are skipped, the
  incomplete chapter restarts its work directory.
- **bad page range in plan**: edit `chapters.json`; keep `start`/`end`
  ordered and non-overlapping. `run` validates before starting.
- **inspecting a PDF without a text layer**: `show` will print little; rely
  on the preview contact sheet.
- **marker output has no images**: marker's `fast` mode did not emit image
  files for the Griffiths test pages; if it does, they are copied and linked
  automatically.

## Deliberate limitations

- Single-process sequential execution (GPU memory safety over speed).
- Section detection uses top-level PDF bookmarks; deeply nested or
  inconsistent bookmark trees are not interpreted semantically.
- Bookmark destinations that cannot be resolved are skipped.
- No automatic table-of-contents OCR; manual `chapters.json` edits cover
  unusual books.
- `book.md` includes front matter only if the plan has a `Front Matter`
  section and it has been converted; images are linked relative to
  `chapters/<slug>/`.
