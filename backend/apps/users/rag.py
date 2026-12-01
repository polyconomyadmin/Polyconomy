import base64
import io
import os
import re
import time
import hashlib
from pathlib import Path

# ---------------------------------------------------------------------------
# Redirect HuggingFace model cache to D: drive to avoid C: space issues.
# Change this path to any folder on D: (or another drive) with free space.
# Must be set BEFORE importing transformers/sentence_transformers.
# ---------------------------------------------------------------------------
os.environ.setdefault("HF_HOME", r"hf_cache")
os.environ.setdefault("TRANSFORMERS_CACHE", r"\hf_cache\transformers")
os.environ.setdefault("HF_DATASETS_CACHE", r"\hf_cache\datasets")

import faiss  # retained for the visual/CLIP index only
import chromadb
import numpy as np
import pandas as pd
import requests
import torch
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from PIL import Image
from sentence_transformers import SentenceTransformer
from transformers import CLIPModel, CLIPProcessor


# ---------------------------------------------------------------------------
# Timing helper
# ---------------------------------------------------------------------------

class Timer:
    """Simple context manager for timing any block of code."""
    def __init__(self, label: str):
        self.label = label
        self.elapsed: float = 0.0

    def __enter__(self):
        self._start = time.perf_counter()
        return self

    def __exit__(self, *_):
        self.elapsed = time.perf_counter() - self._start
        print(f"  [{self.label}] {self.elapsed:.2f}s")


# ---------------------------------------------------------------------------
# Text cleaning helpers (unchanged from original)
# ---------------------------------------------------------------------------

def clean_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"\n+", " ", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\[\d+\]", "", text)
    text = re.sub(r"\S+@\S+", "", text)
    text = re.sub(r"http\S+", "", text)
    text = re.sub(r"[^\x00-\x7F]+", " ", text)
    text = re.sub(r"[•·]", "", text)
    text = re.sub(r"-\s+", "", text)
    return text.strip()


def normalize_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\n+", "\n", text)
    return text.strip()


def preprocess_text(text: str) -> str:
    text = normalize_text(text)
    text = clean_text(text)
    return text


# ---------------------------------------------------------------------------
# Docling PDF loading
# ---------------------------------------------------------------------------

def _load_cached_doc(
    filename: str,
    text_out_dir: str,
    fig_out_dir: str,
    text_docs: list[dict],
    image_docs: list[dict],
) -> tuple[int, int]:
    """Load a previously-parsed document's text pages and figures from disk
    (the same layout load_pdfs_docling writes on a fresh parse), instead of
    re-running Docling. Returns (n_text_pages, n_figures) loaded."""
    n_text = 0
    if os.path.isdir(text_out_dir):
        for fname in sorted(os.listdir(text_out_dir)):
            if not fname.endswith(".txt"):
                continue
            try:
                page_no = int(fname[len("page_"):-len(".txt")])
            except ValueError:
                continue
            with open(os.path.join(text_out_dir, fname), "r", encoding="utf-8") as f:
                text = f.read()
            if text:
                text_docs.append({"doc": filename, "page": page_no, "text": text})
                n_text += 1

    n_fig = 0
    if os.path.isdir(fig_out_dir):
        for fname in sorted(os.listdir(fig_out_dir)):
            if not fname.endswith(".jpg"):
                continue
            stem = fname[:-len(".jpg")]  # e.g. page_0001_fig_000
            try:
                page_no = int(stem.split("_fig_")[0][len("page_"):])
            except (ValueError, IndexError):
                page_no = 0
            caption_path = os.path.join(fig_out_dir, f"{stem}.txt")
            caption = ""
            if os.path.exists(caption_path):
                with open(caption_path, "r", encoding="utf-8") as f:
                    caption = f.read()
            img = Image.open(os.path.join(fig_out_dir, fname)).convert("RGB")
            image_docs.append({"doc": filename, "page": page_no, "image": img, "caption": caption})
            n_fig += 1

    return n_text, n_fig


def load_pdfs_docling(
    pdf_dir: str,
    output_dir: str = "./docling_output_v2",
    force_reparse: bool = False,
) -> tuple[list[dict], list[dict]]:
    """
    Returns
    -------
    text_docs  : list of {doc, page, text}
                 – prose + table text per page, for the ChromaDB text index
    image_docs : list of {doc, page, image, caption}
                 – individual figures/pictures extracted by Docling (not whole
                   pages), for the visual FAISS index.
                   image   : PIL.Image (RGB)
                   caption : str  (figure caption detected by Docling, may be "")

    Caching
    -------
    For each PDF, if output_dir/<paper_name>/_DONE exists (written only after
    a fully successful parse) and force_reparse is False, the cached text
    pages + figures are loaded from disk instead of re-running Docling. This
    is what makes repeat server restarts fast — set force_reparse=True (or
    delete the relevant _DONE file / the whole output_dir folder) to force a
    specific PDF to be re-parsed.

    Side effect
    -----------
    Writes extracted content to output_dir for manual inspection AND as the
    cache for future runs:
      output_dir/
        <paper_name>/
          _DONE                – marker written only on a fully successful parse
          text/
            page_<N>.txt      – cleaned text for each page
          figures/
            page_<N>_fig_<M>.jpg   – cropped figure image
            page_<N>_fig_<M>.txt   – corresponding caption (if any)
          full_document.md    – entire document as markdown
    """
    os.makedirs(output_dir, exist_ok=True)
    pipeline_options = PdfPipelineOptions()
    # do_ocr=False and do_table_structure=False disable the two heaviest
    # neural-net stages (EasyOCR and TableFormer). The layout model may still
    # emit std::bad_alloc warnings on large pages, but these are non-fatal —
    # Docling skips those pages and continues. Text and figure extraction
    # from the remaining pages completes successfully.
    pipeline_options.do_ocr = False
    pipeline_options.do_table_structure = False
    pipeline_options.generate_picture_images = True
    converter = DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
        },
    )

    text_docs: list[dict] = []
    image_docs: list[dict] = []

    for filename in sorted(os.listdir(pdf_dir)):
        if not filename.endswith(".pdf"):
            continue
        pdf_path = os.path.join(pdf_dir, filename)

        doc_out_dir = os.path.join(output_dir, os.path.splitext(filename)[0])
        text_out_dir = os.path.join(doc_out_dir, "text")
        fig_out_dir  = os.path.join(doc_out_dir, "figures")
        done_marker  = os.path.join(doc_out_dir, "_DONE")

        if not force_reparse and os.path.exists(done_marker):
            print(f"  Using cached parse for {filename} ({doc_out_dir})")
            n_text, n_fig = _load_cached_doc(filename, text_out_dir, fig_out_dir, text_docs, image_docs)
            print(f"    → loaded {n_text} cached pages, {n_fig} cached figures")
            continue

        print(f"  Parsing {filename} with Docling…")

        result = converter.convert(pdf_path)
        doc = result.document

        # ── Text path ──────────────────────────────────────────────────
        page_texts: dict[int, list[str]] = {}
        for element, _level in doc.iterate_items():
            if not hasattr(element, "text") or not element.text:
                continue
            page_no = 0
            if hasattr(element, "prov") and element.prov:
                page_no = element.prov[0].page_no
            page_texts.setdefault(page_no, []).append(element.text)

        # ── Save full document as markdown ─────────────────────────────
        # (doc_out_dir / text_out_dir / fig_out_dir already computed above)
        os.makedirs(text_out_dir, exist_ok=True)
        os.makedirs(fig_out_dir,  exist_ok=True)

        try:
            md_text = doc.export_to_markdown()
            with open(os.path.join(doc_out_dir, "full_document.md"), "w", encoding="utf-8") as f:
                f.write(md_text)
        except Exception as exc:
            print(f"    ⚠️  Could not save markdown for {filename}: {exc}")

        for page_no, texts in sorted(page_texts.items()):
            combined = preprocess_text(" ".join(texts))
            if combined:
                text_docs.append({"doc": filename, "page": page_no, "text": combined})
                # Save per-page text file
                page_txt_path = os.path.join(text_out_dir, f"page_{page_no:04d}.txt")
                with open(page_txt_path, "w", encoding="utf-8") as f:
                    f.write(combined)

        # ── Visual path: extract figures, not whole pages ───────────────
        n_figures = 0
        for picture in doc.pictures:
            try:
                pil_img = picture.image.pil_image
            except Exception:
                pil_img = None

            if pil_img is None:
                continue

            page_no = 0
            if hasattr(picture, "prov") and picture.prov:
                page_no = picture.prov[0].page_no

            try:
                caption = picture.caption_text(doc) or ""
            except Exception:
                caption = ""

            rgb_img = pil_img.convert("RGB")
            image_docs.append({
                "doc":     filename,
                "page":    page_no,
                "image":   rgb_img,
                "caption": caption,
            })

            # Save figure image and caption to disk
            fig_stem = f"page_{page_no:04d}_fig_{n_figures:03d}"
            rgb_img.save(os.path.join(fig_out_dir, f"{fig_stem}.jpg"), quality=90)
            if caption:
                with open(os.path.join(fig_out_dir, f"{fig_stem}.txt"), "w", encoding="utf-8") as f:
                    f.write(caption)

            n_figures += 1

        print(f"    → {n_figures} figures extracted from {filename}")
        print(f"    → Saved to {doc_out_dir}")

        # Mark this PDF's parse as complete — only now will future runs skip
        # it and load from cache. If anything above raised, this line is
        # never reached, so a crashed/partial parse is correctly re-attempted.
        with open(os.path.join(doc_out_dir, "_DONE"), "w") as f:
            f.write("ok")

    return text_docs, image_docs


# ---------------------------------------------------------------------------
# Chunking (text path – unchanged logic, same interface)
# ---------------------------------------------------------------------------

def chunk_text(text: str, chunk_size: int = 500, overlap: int = 100) -> list[str]:
    words = text.split()
    chunks = []
    start = 0
    while start < len(words):
        chunks.append(" ".join(words[start : start + chunk_size]))
        start += chunk_size - overlap
    return chunks


def chunk_documents(docs: list[dict]) -> list[dict]:
    all_chunks: list[dict] = []
    global_chunk_id = 0
    for doc in docs:
        for i, chunk in enumerate(chunk_text(doc["text"])):
            all_chunks.append(
                {
                    "chunk_id": hashlib.sha256(
                        f"{doc['doc']}|{doc['page']}|{i}".encode("utf-8")
                    ).hexdigest(),
                    "faiss_id": global_chunk_id,  # legacy field; not used for text retrieval
                    "doc": doc["doc"],
                    "page": doc["page"],
                    "chunk": i,
                    "text": chunk,
                }
            )
            global_chunk_id += 1
    return all_chunks


# ---------------------------------------------------------------------------
# Persistent text vector database (ChromaDB)
# ---------------------------------------------------------------------------

TEXT_EMBEDDING_MODEL = "all-MiniLM-L6-v2"
TEXT_COLLECTION_NAME = "research_paper_chunks"


def build_text_index(
    chunks: list[dict],
    cache_dir: str | None = None,
) -> tuple[SentenceTransformer, object]:
    """Load/update a persistent ChromaDB collection of text chunks.

    Chunks and their embeddings are stored on disk. Stable IDs plus content
    hashes mean unchanged chunks reuse their stored embeddings, changed chunks
    are re-embedded, and chunks removed from the source papers are deleted.
    ``cache_dir`` is the ChromaDB persistence directory; when omitted,
    ``RAG_VECTOR_DB_DIR`` or ``./chroma_db`` is used.
    """
    db_path = cache_dir or os.environ.get("RAG_VECTOR_DB_DIR", "./chroma_db")
    os.makedirs(db_path, exist_ok=True)
    print(f"Opening persistent ChromaDB text collection at {os.path.abspath(db_path)}…")

    embedder = SentenceTransformer(TEXT_EMBEDDING_MODEL)
    client = chromadb.PersistentClient(path=db_path)
    collection = client.get_or_create_collection(
        name=TEXT_COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )

    existing = collection.get(include=["metadatas"])
    existing_ids = set(existing.get("ids", []))
    existing_metadata = dict(zip(
        existing.get("ids", []), existing.get("metadatas", [])
    ))
    current_ids = set()
    changed_chunks = []

    for chunk in chunks:
        chunk_id = chunk.get("chunk_id") or hashlib.sha256(
            f"{chunk['doc']}|{chunk['page']}|{chunk.get('chunk', 0)}".encode("utf-8")
        ).hexdigest()
        chunk["chunk_id"] = chunk_id
        current_ids.add(chunk_id)
        content_hash = hashlib.sha256(chunk["text"].encode("utf-8")).hexdigest()
        old_meta = existing_metadata.get(chunk_id) or {}
        if chunk_id not in existing_ids or old_meta.get("content_hash") != content_hash:
            changed_chunks.append((chunk, content_hash))

    stale_ids = list(existing_ids - current_ids)
    if stale_ids:
        collection.delete(ids=stale_ids)
        print(f"  Removed {len(stale_ids)} stale chunks from the database.")

    batch_size = 128
    for offset in range(0, len(changed_chunks), batch_size):
        batch = changed_chunks[offset:offset + batch_size]
        texts = [item[0]["text"] for item in batch]
        embeddings = embedder.encode(
            texts, convert_to_numpy=True, show_progress_bar=len(changed_chunks) > batch_size
        ).tolist()
        collection.upsert(
            ids=[item[0]["chunk_id"] for item in batch],
            documents=texts,
            embeddings=embeddings,
            metadatas=[{
                "doc": item[0]["doc"],
                "page": int(item[0]["page"]),
                "chunk": int(item[0].get("chunk", 0)),
                "content_hash": item[1],
            } for item in batch],
        )

    print(
        f"  ChromaDB ready: {collection.count()} chunks total; "
        f"{len(changed_chunks)} added/updated."
    )
    return embedder, collection


# ---------------------------------------------------------------------------
# Visual index (CLIP + FAISS)
# ---------------------------------------------------------------------------

CLIP_MODEL_ID = "openai/clip-vit-base-patch32"

def build_visual_index(
    image_docs: list[dict],
    cache_dir: str | None = None,
) -> tuple[CLIPModel, CLIPProcessor, faiss.Index]:
    """Encode all figures with CLIP and build a FAISS index. If cache_dir is
    given, a valid cached index (same figure count) is loaded instead of
    re-encoding every figure; a freshly-built index is saved there for next
    time. The CLIP model/processor are still loaded either way — that part
    is fast (just weight loading, not a forward pass over every figure)."""
    print("Building visual FAISS index with CLIP…")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = CLIPModel.from_pretrained(CLIP_MODEL_ID).to(device)
    processor = CLIPProcessor.from_pretrained(CLIP_MODEL_ID)
    model.eval()

    index_path = os.path.join(cache_dir, "visual_index.faiss") if cache_dir else None
    if index_path and os.path.exists(index_path):
        try:
            index = faiss.read_index(index_path)
            if index.ntotal == len(image_docs):
                print(f"  Loaded cached visual index ({index.ntotal} figures) from {index_path}")
                return model, processor, index
            print(f"  Cached visual index has {index.ntotal} figures, expected {len(image_docs)} — rebuilding.")
        except Exception as exc:
            print(f"  Could not load cached visual index ({exc}) — rebuilding.")

    import torch.nn.functional as F

    def _to_tensor(output):
        """Extract a plain tensor regardless of transformers version.
        Older versions of transformers return a raw tensor from
        get_image_features / get_text_features; newer versions wrap it in
        BaseModelOutputWithPooling. This handles both cases."""
        if isinstance(output, torch.Tensor):
            return output
        if hasattr(output, "pooler_output") and output.pooler_output is not None:
            return output.pooler_output
        if hasattr(output, "image_embeds") and output.image_embeds is not None:
            return output.image_embeds
        if hasattr(output, "text_embeds") and output.text_embeds is not None:
            return output.text_embeds
        return output[0]  # fallback: first element of output tuple

    embeddings = []
    for item in image_docs:
        inputs = processor(images=item["image"], return_tensors="pt")
        pixel_values = inputs["pixel_values"].to(device)
        with torch.no_grad():
            feat = _to_tensor(model.get_image_features(pixel_values=pixel_values))
            feat = F.normalize(feat, dim=-1)
        embeddings.append(feat.cpu().numpy())

    if not embeddings:
        index = faiss.IndexFlatIP(512)
        if index_path:
            os.makedirs(cache_dir, exist_ok=True)
            faiss.write_index(index, index_path)
        return model, processor, index

    emb_matrix = np.vstack(embeddings).astype("float32")
    index = faiss.IndexFlatIP(emb_matrix.shape[1])
    index.add(emb_matrix)
    print(f"  Indexed {len(image_docs)} figures.")

    if index_path:
        os.makedirs(cache_dir, exist_ok=True)
        faiss.write_index(index, index_path)
        print(f"  Saved visual index cache to {index_path}")

    return model, processor, index


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------

def retrieve_text(
    query: str,
    embedder: SentenceTransformer,
    index,
    all_chunks: list[dict] | None = None,
    k: int = 3,
) -> tuple[list[dict], float]:
    """Search persistent ChromaDB text chunks by semantic similarity."""
    t0 = time.perf_counter()
    count = index.count()
    if count == 0:
        return [], round(time.perf_counter() - t0, 4)
    q_emb = embedder.encode([query], convert_to_numpy=True).tolist()
    result = index.query(query_embeddings=q_emb, n_results=min(k, count))
    docs = result.get("documents", [[]])[0]
    metas = result.get("metadatas", [[]])[0]
    ids = result.get("ids", [[]])[0]
    chunks = []
    for chunk_id, text, meta in zip(ids, docs, metas):
        meta = meta or {}
        chunks.append({
            "chunk_id": chunk_id,
            "doc": meta.get("doc", "unknown"),
            "page": meta.get("page", 0),
            "chunk": meta.get("chunk", 0),
            "text": text or "",
        })
    return chunks, round(time.perf_counter() - t0, 4)


def retrieve_visual(
    query: str,
    clip_model: CLIPModel,
    clip_processor: CLIPProcessor,
    visual_index: faiss.Index,
    image_docs: list[dict],
    k: int = 1,
    score_threshold: float = 0.22,
) -> tuple[list[dict], float]:
    """Retrieve the top-k most relevant figures for a text query via CLIP."""
    if visual_index.ntotal == 0:
        return [], 0.0

    device = next(clip_model.parameters()).device
    t0 = time.perf_counter()

    import torch.nn.functional as F

    def _to_tensor(output):
        if isinstance(output, torch.Tensor):
            return output
        if hasattr(output, "pooler_output") and output.pooler_output is not None:
            return output.pooler_output
        if hasattr(output, "text_embeds") and output.text_embeds is not None:
            return output.text_embeds
        if hasattr(output, "image_embeds") and output.image_embeds is not None:
            return output.image_embeds
        return output[0]

    inputs = clip_processor(text=[query], return_tensors="pt", padding=True)
    input_ids      = inputs["input_ids"].to(device)
    attention_mask = inputs["attention_mask"].to(device)
    with torch.no_grad():
        feat = _to_tensor(clip_model.get_text_features(input_ids=input_ids, attention_mask=attention_mask))
        feat = F.normalize(feat, dim=-1)
    q_emb = feat.cpu().numpy().astype("float32")

    k_clamped = min(k, visual_index.ntotal)
    scores, idxs = visual_index.search(q_emb, k_clamped)
    elapsed = time.perf_counter() - t0

    # Filter by similarity — drop weak/irrelevant matches
    results = []
    for score, i in zip(scores[0], idxs[0]):
        if score >= score_threshold:
            item = dict(image_docs[i])
            item["score"] = float(score)
            results.append(item)

    return results, round(elapsed, 4)
    # return [image_docs[i] for i in idxs[0]], round(elapsed, 4)


# ---------------------------------------------------------------------------
# Ollama inference (now with optional image support for visual RAG)
# ---------------------------------------------------------------------------

OLLAMA_BASE_URL = "http://127.0.0.1:11434"
OLLAMA_TEXT_MODEL = "llama3.2:latest"
OLLAMA_VISION_MODEL = "llava:latest"


def check_ollama_running() -> bool:
    try:
        r = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=3)
        return r.status_code == 200
    except requests.ConnectionError:
        return False


def list_ollama_models() -> list[str]:
    try:
        r = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=5)
        r.raise_for_status()
        return [m["name"] for m in r.json().get("models", [])]
    except Exception as exc:
        print(f"Could not list Ollama models: {exc}")
        return []


def _pil_to_base64(img: Image.Image, max_side: int = 512) -> str:
    """Resize and convert a PIL image to a base-64 JPEG string."""
    img.thumbnail((max_side, max_side), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def generate_answer_ollama(
    question: str,
    context: str,
    model: str = OLLAMA_TEXT_MODEL,
    temperature: float = 0.1,
    images: list[Image.Image] | None = None,
    captions: list[str] | None = None,
) -> tuple[str, dict]:
    """
    Call Ollama with text context and (optionally) extracted figures + captions.

    When images are supplied the request is routed to a multimodal model
    (set OLLAMA_VISION_MODEL) that accepts the Ollama `images` field.
    Captions are injected into the text prompt so even text-only models
    benefit from figure metadata.

    Returns (answer_text, timing_dict).
    """
    caption_block = ""
    if captions:
        caption_block = "\n\nFigure captions from retrieved images:\n" + "\n".join(
            f"- {c}" for c in captions if c
        )

    MAX_CHARS = 4000
    context = context[:MAX_CHARS]

    prompt = (
        "You are a helpful, natural conversational assistant with expertise in economics.\n"
        "First identify what the user is trying to do. Respond naturally to greetings, thanks, "
        "goodbyes, small talk, and requests about your capabilities; do not force those messages "
        "into a research-paper answer.\n"
        "For questions that are clearly about the user's research papers or economics topics "
        "covered by the papers, use the retrieved passages and figures as your primary evidence. "
        "Do not claim the papers say something that is not supported by the provided context. "
        "If the context is insufficient, say that the provided papers do not establish the answer, "
        "and optionally distinguish any general-knowledge explanation from what the papers say.\n"
        "For unrelated everyday or general-knowledge questions, answer helpfully using general "
        "knowledge rather than bending the answer to fit irrelevant retrieved passages. Be clear "
        "when you are answering generally rather than summarising the papers.\n"
        "Keep the response concise but complete, adapt the tone to the user's message, and avoid "
        "unnecessary jargon. For yes/no questions, include a brief explanation.\n\n"
        f"Retrieved paper context (may be irrelevant to this question):\n{context}{caption_block}\n\n"
        f"User message:\n{question}\n\n"
        "Answer the user directly."
    )

    payload: dict = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": temperature, "num_predict": 1000},
    }

    if images:
        payload["images"] = [_pil_to_base64(img) for img in images]

    t0 = time.perf_counter()
    try:
        response = requests.post(
            f"{OLLAMA_BASE_URL}/api/generate",
            json=payload,
            timeout=180,
        )
        if response.status_code == 400 and images:
            # Payload too large for the vision model — retry without images.
            # The text context alone will be used for the answer.
            print("  ⚠️  LLaVA 400 error (payload too large) — retrying without images.")
            fallback_payload = {k: v for k, v in payload.items() if k != "images"}
            fallback_payload["model"] = OLLAMA_TEXT_MODEL
            response = requests.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json=fallback_payload,
                timeout=180,
            )
        response.raise_for_status()
        data = response.json()
    except requests.Timeout:
        return "Error: Ollama request timed out.", {}
    except Exception as exc:
        return f"Error calling Ollama: {exc}", {}
    finally:
        total_s = time.perf_counter() - t0

    answer = data.get("response", "").strip()
    if not answer:
        print("⚠️ Empty response from Ollama")
        print(data)

    prompt_tokens = data.get("prompt_eval_count", 0)
    eval_tokens   = data.get("eval_count", 0)
    eval_ns       = data.get("eval_duration", 0)
    tokens_per_s  = (eval_tokens / eval_ns * 1e9) if eval_ns else 0.0

    timing = {
        "total_s":       round(total_s, 2),
        "prompt_tokens": prompt_tokens,
        "eval_tokens":   eval_tokens,
        "tokens_per_s":  round(tokens_per_s, 1),
    }
    return answer, timing


# ---------------------------------------------------------------------------
# Lightweight conversational routing
# ---------------------------------------------------------------------------

_GREETING_RE = re.compile(
    r"^(?:hi|hello|hey|hiya|howdy|good morning|good afternoon|good evening|"
    r"how are you|how's it going|whats up|what's up)[!.?,\s]*$", re.I
)
_THANKS_RE = re.compile(
    r"^(?:thanks|thank you|cheers|many thanks|thx|ty)(?: so much| a lot)?[!.?,\s]*$", re.I
)
_GOODBYE_RE = re.compile(
    r"^(?:bye|goodbye|see you|see ya|take care|talk later)[!.?,\s]*$", re.I
)
_CAPABILITIES_RE = re.compile(
    r"^(?:what can you do|how can you help(?: me)?|what are you able to do|"
    r"who are you|what are you)\??$", re.I
)


def _direct_conversational_reply(question: str) -> str | None:
    """Avoid retrieval for pure social turns and simple capability questions."""
    message = question.strip()
    if not message:
        return "What would you like to know?"
    if _GREETING_RE.fullmatch(message):
        return "Hello! How can I help you today? You can ask me about the research papers or anything else you'd like to discuss."
    if _THANKS_RE.fullmatch(message):
        return "You're welcome! Let me know if there's anything else I can help with."
    if _GOODBYE_RE.fullmatch(message):
        return "Goodbye! Feel free to come back whenever you need help."
    if _CAPABILITIES_RE.fullmatch(message):
        return "I can answer questions about your uploaded research papers, explain economics concepts, summarise findings, and help with general questions too. When I refer to the papers, I'll distinguish what they support from general knowledge."
    return None


# ---------------------------------------------------------------------------
# Full visual-RAG pipeline per question
# ---------------------------------------------------------------------------

def query_rag_internal(
    question: str,
    # text index
    text_embedder: SentenceTransformer,
    text_index,
    all_chunks: list[dict],
    # visual index
    clip_model: CLIPModel,
    clip_processor: CLIPProcessor,
    visual_index: faiss.Index,
    image_docs: list[dict],
    # config
    k_text: int = 3,
    k_visual: int = 1,
    text_model: str = OLLAMA_TEXT_MODEL,
    vision_model: str = OLLAMA_VISION_MODEL,
    use_visual: bool = True,
) -> tuple[str, list[str], dict]:
    """
    Two-path RAG:
      1. Retrieve top-k text chunks  (SentenceTransformer → ChromaDB text)
      2. Retrieve top-k figures      (CLIP text encoder → visual FAISS)
      3. If visual results exist: send text + figures to multimodal LLM
         Otherwise: send text only to text-only LLM
    Returns (answer, source_docs, timings).
    """
    try:
        direct_reply = _direct_conversational_reply(question)
        if direct_reply is not None:
            return direct_reply, [], {
                "retrieval_text_s": 0.0,
                "retrieval_visual_s": 0.0,
                "retrieval_s": 0.0,
                "generation_s": 0.0,
                "total_s": 0.0,
                "prompt_tokens": 0,
                "eval_tokens": 0,
                "tokens_per_s": 0,
                "used_vision": False,
                "n_images_sent": 0,
                "figure_captions": [],
                "route": "conversation",
            }

        # ── Text retrieval ─────────────────────────────────────────────
        text_chunks, text_ret_s = retrieve_text(
            question, text_embedder, text_index, all_chunks, k=k_text
        )
        source_docs = [c["doc"] for c in text_chunks]
        context = "\n\n".join(c["text"] for c in text_chunks)

        # ── Visual retrieval ───────────────────────────────────────────
        vis_items, vis_ret_s = [], 0.0
        if use_visual:
            vis_items, vis_ret_s = retrieve_visual(
                question, clip_model, clip_processor, visual_index, image_docs, k=k_visual
            )
            for vi in vis_items:
                if vi["doc"] not in source_docs:
                    source_docs.append(vi["doc"])

        # ── Generation ────────────────────────────────────────────────
        images = [vi["image"] for vi in vis_items] if vis_items else None
        model = vision_model if images else text_model

        captions = [vi.get("caption", "") for vi in vis_items] if vis_items else None
        answer, gen_timing = generate_answer_ollama(
            question, context, model=model, images=images, captions=captions
        )

        timings = {
            "retrieval_text_s":   text_ret_s,
            "retrieval_visual_s": vis_ret_s,
            "retrieval_s":        round(text_ret_s + vis_ret_s, 4),
            "generation_s":       gen_timing.get("total_s", 0),
            "total_s":            round(text_ret_s + vis_ret_s + gen_timing.get("total_s", 0), 2),
            "prompt_tokens":      gen_timing.get("prompt_tokens", 0),
            "eval_tokens":        gen_timing.get("eval_tokens", 0),
            "tokens_per_s":       gen_timing.get("tokens_per_s", 0),
            "used_vision":        bool(images),
            "n_images_sent":      len(images) if images else 0,
            "figure_captions":    [vi.get("caption", "") for vi in vis_items],
        }
        return answer, source_docs, timings

    except Exception as exc:
        print("RAG error:", exc)
        return "Error generating response", [], {}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def query_rag(frontend_question):
    if not check_ollama_running():
        raise RuntimeError(
            "Ollama is not running! Start it with:  ollama serve\n"
            "Then pull a model with:  ollama pull llama3.2\n"
            "For visual RAG also run: ollama pull llava"
        )

    available_models = list_ollama_models()
    print(f"Available Ollama models: {available_models}")

    USE_VISUAL = OLLAMA_VISION_MODEL in available_models
    if not USE_VISUAL:
        print(
            f"⚠️  Vision model '{OLLAMA_VISION_MODEL}' not found. "
            "Visual RAG disabled — run `ollama pull llava` to enable it."
        )

    if OLLAMA_TEXT_MODEL not in available_models:
        raise RuntimeError(
            f"Text model '{OLLAMA_TEXT_MODEL}' not pulled yet.\n"
            f"Run:  ollama pull {OLLAMA_TEXT_MODEL}"
        )

    print(f"Using text model : {OLLAMA_TEXT_MODEL}")
    print(f"Using vision model: {OLLAMA_VISION_MODEL}  (enabled={USE_VISUAL})\n")

    # ── PDF loading via Docling ──────────────────────────────────────────
    DOCLING_OUTPUT_DIR = "./docling_output"
    with Timer("PDF loading (Docling)"):
        text_docs, image_docs = load_pdfs_docling("../papers", output_dir=DOCLING_OUTPUT_DIR)
    print(f"  Docling output saved to: {os.path.abspath(DOCLING_OUTPUT_DIR)}")

    print(f"  Text pages loaded : {len(text_docs)}")
    print(f"  Image pages loaded: {len(image_docs)}")

    # ── Chunking ─────────────────────────────────────────────────────────
    with Timer("Chunking"):
        all_chunks = chunk_documents(text_docs)
    print(f"  Total text chunks: {len(all_chunks)}")

    # ── Persistent text vector database ─────────────────────────────────────────────────
    with Timer("Text embedding + persistent ChromaDB"):
        text_embedder, text_vector_collection = build_text_index(all_chunks)

    # ── Visual FAISS index (CLIP) ─────────────────────────────────────────
    with Timer("Visual embedding + FAISS index (CLIP)"):
        clip_model, clip_processor, visual_faiss_index = build_visual_index(image_docs)

    DOC_MAPPING = {f"{i}.pdf": f"PE{i}" for i in range(1, 11)}
    PAPER_MAPPING = {f"paper{i}.pdf": f"EI{i}" for i in range(1, 8)}

    rows = []
    qa_loop_start = time.perf_counter()

    answer, source_docs, timings = query_rag_internal(
        question=frontend_question,
        text_embedder=text_embedder,
        text_index=text_vector_collection,
        all_chunks=all_chunks,
        clip_model=clip_model,
        clip_processor=clip_processor,
        visual_index=visual_faiss_index,
        image_docs=image_docs,
        text_model=OLLAMA_TEXT_MODEL,
        vision_model=OLLAMA_VISION_MODEL,
        use_visual=USE_VISUAL,
    )

    return answer
