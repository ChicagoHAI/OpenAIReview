"""End-to-end novelty assessment.

    submission ──► extract claims ──► search queries ──► arXiv / S2 / OpenAlex
                                                               │
                         drop self & post-dated work · dedupe ◄┘
                                          │
                     chunk (title+abstract, optional full text)
                                          │
                  ┌──────────── BM25 index ◄──┴──► embed ──► ANN / exact index
                  │                                              │
       per claim: top-N lexical                     top-N dense (cosine)
                  └──────────► Reciprocal Rank Fusion ◄──────────┘
                                          │
                     top-k evidence per claim (≤ 2 chunks per paper)
                                          │
                  optional LLM judge: anticipated / partial / novel
                                          │
                     NoveltyReport (JSON + Markdown)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import warnings
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from .ann import build_index, cached_index
from .bm25 import BM25, STOPWORDS, tokenize
from .chunking import chunk_document, contribution_candidates, extract_claims
from .embeddings import Embedder, get_embedder
from .fusion import reciprocal_rank_fusion
from .sources import (
    ArxivSource, HttpClient, arxiv_id_cutoff, arxiv_id_from_doi, dedupe_candidates,
    extract_arxiv_id, filter_candidates, infer_cutoff, search_all,
)
from .types import CandidatePaper, Chunk, ClaimAssessment, Hit, NoveltyReport

VERDICT_WEIGHT = {"anticipated": 0.0, "partial": 0.5, "novel": 1.0}

_GENERIC = STOPWORDS | {
    "paper", "work", "study", "propose", "proposed", "present", "introduce", "first",
    "novel", "new", "approach", "method", "framework", "model", "results", "show",
    "demonstrate", "achieve", "significantly", "outperform", "state", "art",
    "experiments", "extensive", "existing", "prior", "previous", "best", "knowledge",
    "contribution", "contributions", "main", "able", "effective", "efficient",
    "examine", "examines", "investigate", "investigates", "whether", "study", "studies",
    "find", "finds", "found", "evidence", "suggest", "suggests", "using", "approximately",
}


def _default_model() -> str:
    from ..cli import DEFAULT_MODEL
    return os.environ.get("MODEL") or DEFAULT_MODEL


@dataclass
class NoveltyConfig:
    sources: list[str] = field(default_factory=lambda: ["arxiv", "semantic_scholar", "openalex"])
    per_query: int = 25
    max_queries: int = 8
    llm_queries: bool | None = None  # default: enabled when judging
    max_claims: int = 12
    before: str | None = None          # ISO date; ignore work published after this
    self_arxiv_id: str = ""
    embedder: str = "auto"
    ann: str = "auto"
    exact_threshold: int = 5000
    chunk_tokens: int = 200
    pool: int = 100                     # candidates per retriever before fusion
    top_k: int = 5                      # evidence chunks kept per claim
    max_per_paper: int = 2
    rrf_k: int = 60
    bm25_weight: float = 1.0
    dense_weight: float = 1.0
    full_text: int = 0                  # fetch up to N successful arXiv full texts
    judge: bool = True
    judge_top: int = 3                  # excerpts shown to the judge per claim
    model: str = field(default_factory=_default_model)
    judge_retries: int = 2  # additional attempts after the first call
    reasoning_effort: str | None = None
    cache_dir: str | None = "~/.cache/openaireview/novelty"
    corpus_dir: str | None = None

    def __post_init__(self) -> None:
        if self.llm_queries is None:
            self.llm_queries = self.judge


# ---------------------------------------------------------------------------
# Query generation
# ---------------------------------------------------------------------------

def _keywords(text: str, n: int = 7) -> list[str]:
    body = text.split("\n", 1)[-1]  # drop the contextual header
    words = re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", body)
    out, seen = [], set()
    for w in words:
        lw = w.lower()
        if lw in _GENERIC or lw in seen:
            continue
        seen.add(lw)
        out.append(w)
        if len(out) >= n:
            break
    return out


def build_queries(title: str, claims: list[Chunk], max_queries: int = 8) -> list[str]:
    """Heuristic queries: the title, then keyword distillations of each claim."""
    queries: list[str] = []
    clean_title = re.sub(r"\s*\[[A-Z]+\]\s*$", "", title or "").strip()
    if clean_title:
        queries.append(clean_title)
    for c in claims:
        kw = _keywords(c.text)
        if len(kw) >= 3:
            q = " ".join(kw)
            if q.lower() not in {x.lower() for x in queries}:
                queries.append(q)
        if len(queries) >= max_queries:
            break
    return queries


def llm_expand_queries(title: str, claims: list[Chunk], cfg: NoveltyConfig, n: int = 5):
    """Ask the LLM for extra queries, especially older/alternative terminology --
    the classic way lexical search misses prior work."""
    from ..client import chat
    from ..prompts import NOVELTY_QUERY_PROMPT

    prompt = NOVELTY_QUERY_PROMPT.format(
        n=n, title=title, claims="\n".join(f"- {c.text.split(chr(10), 1)[-1][:500]}" for c in claims[:6]))
    text, usage = chat([{"role": "user", "content": prompt}], model=cfg.model,
                       max_tokens=1024, reasoning_effort=cfg.reasoning_effort)
    m = re.search(r"\[.*\]", text or "", re.DOTALL)
    try:
        qs = [q.strip() for q in json.loads(m.group(0)) if isinstance(q, str) and q.strip()] if m else []
    except json.JSONDecodeError:
        qs = []
    return qs[:n], usage


def llm_extract_claims(title: str, content: str, cfg: NoveltyConfig):
    """Select actual, source-grounded contributions before judging novelty."""
    from ..client import chat
    from ..prompts import NOVELTY_CLAIMS_PROMPT

    candidates = contribution_candidates(content, title)
    if not candidates:
        return [], {"prompt_tokens": 0, "completion_tokens": 0}
    prompt = NOVELTY_CLAIMS_PROMPT.format(
        n=cfg.max_claims, title=title,
        sentences="\n".join(f"[{i}] {c.text}" for i, c in enumerate(candidates, 1)))
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    for attempt in range(2):
        try:
            text, usage = chat([{"role": "user", "content": prompt}], model=cfg.model,
                               max_tokens=1024, reasoning_effort=cfg.reasoning_effort)
            for k in usage_total:
                usage_total[k] += usage.get(k, 0)
            m = re.search(r"\[.*\]", text or "", re.DOTALL)
            ids = json.loads(m.group(0)) if m else None
            if not isinstance(ids, list) or any(type(i) is not int or not 1 <= i <= len(candidates) for i in ids):
                raise ValueError("expected a JSON array of valid candidate IDs")
            return [candidates[i - 1] for i in dict.fromkeys(ids)][:cfg.max_claims], usage_total
        except Exception as e:
            if attempt == 1:
                raise RuntimeError("LLM contribution extraction failed; no novelty score was produced") from e
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Persistent corpus (where ANN pays off)
# ---------------------------------------------------------------------------

def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        name = tmp.name
    try:
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _read_jsonl(path: Path, cls):
    return [cls(**json.loads(line)) for line in path.read_text().splitlines() if line.strip()]


def _jsonl(items) -> bytes:
    return ("\n".join(json.dumps(item, sort_keys=True, ensure_ascii=False) for item in items)
            + "\n").encode()


def _snapshot_hash(chunks: list[Chunk], vectors: np.ndarray) -> str:
    h = hashlib.sha256(_jsonl(c.to_dict() for c in chunks))
    h.update(str(vectors.shape).encode())
    h.update(np.ascontiguousarray(vectors).tobytes())
    return h.hexdigest()


class CorpusStore:
    """Persist source versions separately from the cutoff-specific index."""
    SCHEMA = 2

    def __init__(self, path: str | Path, embedder_name: str):
        self.path = Path(path).expanduser()
        self.embedder_name = embedder_name
        self.records: dict[tuple, CandidatePaper] = {}
        self.papers: dict[str, CandidatePaper] = {}
        self.chunks: list[Chunk] = []
        self.vectors: np.ndarray | None = None
        self._passages: dict[str, np.ndarray] = {}
        self._load()

    @staticmethod
    def _record_key(p: CandidatePaper) -> tuple:
        # An exact arXiv version is stable even if its metadata is corrected.
        version = p.arxiv_version or (p.published, p.year)
        return (tuple(sorted(p.sources)), p.paper_id, version)

    def merge_records(self, papers: list[CandidatePaper]) -> list[CandidatePaper]:
        for p in papers:
            self.records[self._record_key(p)] = deepcopy(p)
        return list(self.records.values())

    def _load(self) -> None:
        meta_f = self.path / "meta.json"
        if not meta_f.exists():
            return
        try:
            meta = json.loads(meta_f.read_text())
            if meta.get("schema") != self.SCHEMA:
                warnings.warn("Legacy novelty corpus cannot guarantee evidence dates; rebuilding it.",
                              RuntimeWarning)
                return
            self.merge_records(_read_jsonl(self.path / "records.jsonl", CandidatePaper))
            self.papers = {p.paper_id: p for p in _read_jsonl(self.path / "papers.jsonl", CandidatePaper)}
            self.chunks = _read_jsonl(self.path / "chunks.jsonl", Chunk)
            vec_f = self.path / "vectors.npy"
            if meta.get("embedder") == self.embedder_name and vec_f.exists():
                vecs = np.load(vec_f, allow_pickle=False)
                if (vecs.ndim == 2 and vecs.shape[0] == len(self.chunks)
                        and _snapshot_hash(self.chunks, vecs) == meta.get("snapshot_hash")):
                    self.vectors = vecs
        except (OSError, ValueError, TypeError, KeyError) as e:
            warnings.warn(f"Cannot reuse novelty corpus snapshot; rebuilding vectors ({e}).", RuntimeWarning)
            self.papers = {}
            self.chunks = []
            self.vectors = None

    def add(self, papers: list[CandidatePaper], chunks: list[Chunk], embedder: Embedder) -> None:
        # Chunk IDs can stay the same when an abstract changes.
        old = self._passages
        if self.vectors is not None:
            old.update((c.text, v) for c, v in zip(self.chunks, self.vectors))
        missing = list(dict.fromkeys(c.text for c in chunks if c.text not in old))
        if missing:
            new = embedder.embed(missing, kind="passage")
            if new.ndim != 2 or len(new) != len(missing):
                raise ValueError("Embeddings do not align with corpus chunks")
            if old and new.shape[1] != next(iter(old.values())).shape[0]:
                old.clear()
                missing = list(dict.fromkeys(c.text for c in chunks))
                new = embedder.embed(missing, kind="passage")
            old.update(zip(missing, new))
        self.papers = {p.paper_id: deepcopy(p) for p in papers}
        self.chunks = list(chunks)
        self.vectors = (np.stack([old[c.text] for c in chunks]).astype(np.float32)
                        if chunks else np.zeros((0, embedder.dim), dtype=np.float32))

    def save(self) -> None:
        import io

        self.path.mkdir(parents=True, exist_ok=True)
        for name, papers in (("records", self.records.values()), ("papers", self.papers.values())):
            _atomic_write(self.path / f"{name}.jsonl", _jsonl(p.to_dict(include_text=True) for p in papers))
        _atomic_write(self.path / "chunks.jsonl", _jsonl(c.to_dict() for c in self.chunks))
        digest = None
        if self.vectors is not None:
            buf = io.BytesIO()
            np.save(buf, self.vectors, allow_pickle=False)
            _atomic_write(self.path / "vectors.npy", buf.getvalue())
            digest = _snapshot_hash(self.chunks, self.vectors)
        _atomic_write(self.path / "meta.json", json.dumps(
            {"schema": self.SCHEMA, "embedder": self.embedder_name, "n_chunks": len(self.chunks),
             "n_papers": len(self.papers), "snapshot_hash": digest}, indent=2).encode())


# ---------------------------------------------------------------------------
# Hybrid retrieval
# ---------------------------------------------------------------------------

class HybridRetriever:
    def __init__(self, chunks: list[Chunk], vectors: np.ndarray, cfg: NoveltyConfig,
                 cache_path: Path | None = None):
        self.chunks = chunks
        self.vectors = vectors
        self.cfg = cfg
        if cache_path is None:
            self.bm25 = BM25.from_texts([c.text for c in chunks])
            self.index = build_index(vectors, backend=cfg.ann, exact_threshold=cfg.exact_threshold)
            return
        # Rebuild when the ordered chunks or vectors change.
        digest = _snapshot_hash(chunks, vectors)
        index_path = cache_path / "indexes" / ("v1-" + digest)
        lexical = index_path / "bm25.json"
        try:
            self.bm25 = BM25.from_dict(json.loads(lexical.read_text()))
            if self.bm25.n_docs != len(chunks):
                raise ValueError("cached lexical index dimensions changed")
        except (OSError, ValueError, TypeError, KeyError):
            self.bm25 = BM25.from_texts([c.text for c in chunks])
            _atomic_write(lexical, json.dumps(self.bm25.to_dict()).encode())
        self.index = cached_index(vectors, cfg.ann, cfg.exact_threshold, index_path)

    def search(self, query_text: str, query_vec: np.ndarray, top_k: int | None = None) -> tuple[list[Hit], float | None]:
        cfg = self.cfg
        pool = min(cfg.pool, len(self.chunks))
        if pool == 0:
            return [], None
        lexical = self.bm25.top_k(tokenize(query_text.split("\n", 1)[-1]), pool)
        ids, sims = self.index.search(query_vec[None, :], pool)
        # faiss pads with -1 when it finds fewer than k neighbours; drop those.
        pairs = [(i, s) for i, s in zip(ids[0].tolist(), sims[0].tolist()) if i >= 0]
        dense_ids, dense_sims = [i for i, _ in pairs], [s for _, s in pairs]

        bm25_rank = {d: r for r, (d, _) in enumerate(lexical, 1)}
        bm25_score = dict(lexical)
        dense_rank = {d: r for r, d in enumerate(dense_ids, 1)}
        fused = reciprocal_rank_fusion(
            [[d for d, _ in lexical], dense_ids], k=cfg.rrf_k,
            weights=[cfg.bm25_weight, cfg.dense_weight])

        hits: list[Hit] = []
        per_paper: dict[str, int] = defaultdict(int)
        for doc, score in fused:
            ch = self.chunks[doc]
            if per_paper[ch.doc_id] >= cfg.max_per_paper:
                continue
            per_paper[ch.doc_id] += 1
            hits.append(Hit(
                chunk=ch, fused_score=score,
                dense_score=float(self.vectors[doc] @ query_vec),  # exact cosine, even for BM25-only hits
                bm25_score=bm25_score.get(doc), dense_rank=dense_rank.get(doc),
                bm25_rank=bm25_rank.get(doc)))
            if len(hits) >= (cfg.top_k if top_k is None else top_k):
                break

        z = None
        if len(dense_sims) >= 5:
            rest = np.asarray(dense_sims[1:], dtype=np.float64)
            sd = rest.std()
            z = float((dense_sims[0] - rest.mean()) / sd) if sd > 1e-9 else None
        return hits, z


# ---------------------------------------------------------------------------
# LLM judge
# ---------------------------------------------------------------------------

def judge_claim(assessment: ClaimAssessment, papers: dict[str, CandidatePaper],
                cfg: NoveltyConfig) -> dict:
    from ..client import chat
    from ..prompts import NOVELTY_JUDGE_PROMPT

    shown = assessment.hits[: cfg.judge_top]
    evidence = []
    for i, h in enumerate(shown, 1):
        p = papers.get(h.chunk.doc_id)
        meta = _evidence_label(p, h.chunk) if p else h.chunk.doc_id
        evidence.append(f"[{i}] {meta}\n{h.chunk.text.split(chr(10), 1)[-1][:1500]}")
    prompt = NOVELTY_JUDGE_PROMPT.format(
        current_date=date.today().isoformat(),
        claim=assessment.claim.text.split("\n", 1)[-1],
        evidence="\n\n".join(evidence) or "(none retrieved)")
    text, usage = chat([{"role": "user", "content": prompt}], model=cfg.model,
                       max_tokens=2048, reasoning_effort=cfg.reasoning_effort)
    parsed = parse_judge_response(text)
    assessment.evidence_chunk_id = None
    idx = parsed.get("evidence_index")
    if isinstance(idx, int) and 1 <= idx <= len(shown):
        assessment.evidence_chunk_id = shown[idx - 1].chunk.chunk_id
    assessment.verdict = parsed.get("verdict")
    assessment.explanation = parsed.get("explanation", "")
    assessment.key_difference = parsed.get("key_difference", "")
    return usage


def parse_judge_response(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    data: dict = {}
    if m:
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    verdict = str(data.get("verdict", "")).strip().lower()
    if verdict not in VERDICT_WEIGHT and verdict != "not_a_contribution":
        verdict = None
    idx = data.get("evidence_index")
    try:
        idx = int(idx) if idx is not None else None
    except (TypeError, ValueError):
        idx = None
    return {"verdict": verdict, "evidence_index": idx,
            "explanation": str(data.get("explanation", "") or ""),
            "key_difference": str(data.get("key_difference", "") or "")}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def candidate_chunks(p: CandidatePaper, max_tokens: int) -> list[Chunk]:
    chunks = chunk_document(f"## Abstract\n\n{p.abstract}", doc_id=p.paper_id,
                            title=p.title, max_tokens=max_tokens)
    for c in chunks:
        c.kind = "abstract"
        c.chunk_id = f"{p.paper_id}#abs{c.position}"
    if p.full_text:
        body = chunk_document(p.full_text, doc_id=p.paper_id, title=p.title, max_tokens=max_tokens)
        for c in body:
            c.chunk_id = f"{p.paper_id}#body{c.position}"
        chunks.extend(body)
    return chunks


def _evidence_label(p: CandidatePaper, chunk: Chunk) -> str:
    if "#body" in chunk.chunk_id and p.full_text_version:
        return f"{p.title} (arXiv {p.full_text_version}, {p.full_text_published or 'date unknown'})"
    return f"{p.title} ({p.published or p.year or 'n.d.'})"


def _fetch_full_text(p: CandidatePaper, before: str | None, http: HttpClient, log=print) -> str:
    """Fetch a dated arXiv version, using PDF if HTML is unavailable."""
    from urllib.parse import quote
    from ..parsers import parse_arxiv_html, _fetch_arxiv_pdf

    aid = p.arxiv_id or arxiv_id_from_doi(p.doi)
    try:
        if not aid and p.doi:
            headers = {}
            key = os.environ.get("S2_API_KEY") or os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
            if key:
                headers["x-api-key"] = key
            url = ("https://api.semanticscholar.org/graph/v1/paper/DOI:"
                   + quote(p.doi, safe="") + "?fields=externalIds")
            data = json.loads(http.get(url, headers=headers, host_interval=1 if key else 3))
            aid = extract_arxiv_id((data.get("externalIds") or {}).get("ArXiv") or "")
        if not aid:
            return ""
        version, published = p.arxiv_version, p.published
        if not version or not published:
            record = ArxivSource(http).get_paper(aid)
            if record is None or record.arxiv_id != aid:
                return ""
            version, published = record.arxiv_version, record.published
            if not version or not published or (before and published > before):
                version, published = aid + "v1", record.first_published
        if not version:
            return ""
        if before:
            try:
                if date.fromisoformat(published) > date.fromisoformat(before):
                    return ""
            except ValueError:
                return ""
        # Version must be pinned, even without a cutoff.
        if extract_arxiv_id(version) != aid or not re.search(r"v\d+$", version):
            return ""
        try:
            _, text = parse_arxiv_html(f"https://arxiv.org/html/{version}")
            if not text.strip():
                raise ValueError("empty HTML")
        except Exception:
            _, text = _fetch_arxiv_pdf(f"https://arxiv.org/abs/{version}", ocr="pymupdf")
        if not text.strip():
            return ""
        p.full_text_version, p.full_text_published = version, published
        return text
    except Exception as e:
        log(f"  Warning: full text unavailable for {p.paper_id}: {e}")
        return ""


def _aggregate_papers(claims: list[ClaimAssessment], papers: dict[str, CandidatePaper],
                      limit: int = 15) -> list[dict]:
    score: dict[str, float] = defaultdict(float)
    best_sim: dict[str, float] = defaultdict(lambda: -1.0)
    n_claims: dict[str, set] = defaultdict(set)
    for ci, ca in enumerate(claims):
        for h in ca.hits:
            pid = h.chunk.doc_id
            score[pid] += h.fused_score
            best_sim[pid] = max(best_sim[pid], h.dense_score if h.dense_score is not None else -1.0)
            n_claims[pid].add(ci)
    out = []
    for pid, s in sorted(score.items(), key=lambda kv: -kv[1])[:limit]:
        p = papers.get(pid)
        out.append({
            "paper_id": pid, "title": p.title if p else pid, "year": p.year if p else None,
            "url": p.url if p else "", "fused_score": round(s, 5),
            "max_similarity": round(best_sim[pid], 4), "claims_matched": len(n_claims[pid]),
        })
    return out


def run_novelty(title: str, content: str, slug: str, cfg: NoveltyConfig,
                log=print) -> NoveltyReport:
    title = re.sub(r"\s*\[[A-Z]+\]\s*$", "", title or "").strip()  # drop " [PDF]" format tag
    title = re.sub(r"\s+", " ", title)  # incl. non-breaking spaces from HTML titles
    report = NoveltyReport(paper_slug=slug, title=title,
                           config={k: v for k, v in asdict(cfg).items()})
    self_arxiv = cfg.self_arxiv_id or extract_arxiv_id(slug)
    before = date.fromisoformat(cfg.before).isoformat() if cfg.before else arxiv_id_cutoff(self_arxiv)

    embedder = get_embedder(cfg.embedder, cache_dir=cfg.cache_dir)
    log(f"  Embedder: {embedder.name}")
    corpus = CorpusStore(cfg.corpus_dir, embedder.name) if cfg.corpus_dir else None

    # 1. Extract claims
    if cfg.judge:
        claims, usage = llm_extract_claims(title, content, cfg)
        report.total_prompt_tokens += usage.get("prompt_tokens", 0)
        report.total_completion_tokens += usage.get("completion_tokens", 0)
    else:
        claims = extract_claims(content, title=title, max_claims=cfg.max_claims)
    report.extracted_claims = len(claims)
    log(f"  {len(claims)} claims extracted")
    if not claims:
        report.score_basis = "no claims found"
        return report

    # 2. Web search
    queries = build_queries(title, claims, cfg.max_queries)
    if cfg.llm_queries:
        try:
            extra, usage = llm_expand_queries(title, claims, cfg)
            report.total_prompt_tokens += usage.get("prompt_tokens", 0)
            report.total_completion_tokens += usage.get("completion_tokens", 0)
            if not extra:
                log("  Warning: no LLM search queries returned; using heuristic queries.")
            for q in extra:
                if q.casefold() not in {x.casefold() for x in queries}:
                    queries.append(q)
            report.config["llm_queries_generated"] = len(extra)
        except Exception as e:
            log(f"  Warning: LLM query expansion failed; using heuristic queries ({e}).")
            report.config["llm_queries_generated"] = 0
    report.queries = queries
    log(f"  Searching {', '.join(cfg.sources)} with {len(queries)} queries...")
    raw = search_all(queries, cfg.sources, per_query=cfg.per_query, before=before,
                     cache_dir=cfg.cache_dir, log=log)
    # Infer the cutoff before merging versions.
    if not cfg.before:
        exact = infer_cutoff(raw, self_title=title, self_arxiv_id=self_arxiv,
                             allow_month_fallback=False)
        if exact:
            before = exact
        elif before:
            # An arXiv ID gives a month, not an exact day.
            before = (date.fromisoformat(before).replace(day=1) - timedelta(days=1)).isoformat()
            log("  Warning: only the submission month is known; excluding that entire month.")
    if before:
        how = "--before" if cfg.before else "the paper's own publication date"
        log(f"  Cutoff: ignoring work published after {before} ({how})")
    else:
        log("  Warning: no reliable publication date known for this paper, so later work is NOT "
            "excluded. Pass --before YYYY-MM-DD (e.g. the submission date).")
    report.config["effective_before"] = before

    # 3. Filter versions before deduplication.
    records = corpus.merge_records(raw) if corpus else raw
    eligible, dropped = filter_candidates(records, self_title=title,
                                          self_arxiv_id=self_arxiv, before=before)
    kept = sorted(dedupe_candidates(eligible), key=lambda p: p.paper_id)
    log(f"  {len(raw)} fresh hits -> {len(kept)} usable unique papers "
        f"({len(dropped)} source records dropped: self, post-dated/undated, or empty)")
    papers = {p.paper_id: p for p in kept}
    report.candidates = kept

    def build_chunks() -> list[Chunk]:
        return [c for p in kept for c in candidate_chunks(p, cfg.chunk_tokens)]

    chunks = build_chunks()
    if not chunks:
        report.claims = [ClaimAssessment(claim=c) for c in claims]
        report.score_basis = "no prior work retrieved"
        log("  No prior work retrieved -- check network access and --sources.")
        if corpus:
            corpus.add(kept, [], embedder)
            corpus.save()
        return report

    query_vecs = embedder.embed([c.text for c in claims], kind="query")
    if corpus and corpus.vectors is not None and corpus.vectors.shape[1] != query_vecs.shape[1]:
        log("  Embedding dimension changed; refreshing stored vectors.")
        corpus.vectors = None

    def make_retriever(chs: list[Chunk]) -> HybridRetriever:
        if corpus:
            corpus.add(kept, chs, embedder)
            return HybridRetriever(corpus.chunks, corpus.vectors, cfg, cache_path=corpus.path)
        return HybridRetriever(chs, embedder.embed([c.text for c in chs], kind="passage"), cfg)

    retriever = make_retriever(chunks)

    # 4. Fetch full text for ranked papers
    if cfg.full_text > 0:
        prelim = [ClaimAssessment(claim=c, hits=retriever.search(c.text, v, top_k=2 * cfg.pool)[0])
                  for c, v in zip(claims, query_vecs)]
        top = [r["paper_id"] for r in _aggregate_papers(prelim, papers, limit=len(papers))]
        fetched_versions: set[str] = set()
        http = HttpClient(cache_dir=cfg.cache_dir)
        for pid in top:
            if len(fetched_versions) >= cfg.full_text:
                break
            p = papers[pid]
            p.full_text = _fetch_full_text(p, before, http, log)
            if p.full_text and p.full_text_version in fetched_versions:
                p.full_text = p.full_text_version = p.full_text_published = ""
            if p.full_text:
                fetched_versions.add(p.full_text_version)
        fetched = len(fetched_versions)
        report.config["full_text_fetched"] = fetched
        log(f"  Full text: fetched {fetched} of {cfg.full_text} requested papers")
        if fetched:
            chunks = build_chunks()
            retriever = make_retriever(chunks)
    log(f"  Index: {len(retriever.chunks)} chunks, BM25 + {retriever.index.backend} "
        f"(RRF k={cfg.rrf_k})")
    if corpus:
        corpus.save()

    # 5. Retrieve evidence per claim
    for claim, qv in zip(claims, query_vecs):
        hits, z = retriever.search(claim.text, qv)
        report.claims.append(ClaimAssessment(
            claim=claim, hits=hits, similarity_z=z,
            max_similarity=max((h.dense_score for h in hits if h.dense_score is not None),
                               default=None)))

    # 6. Judge
    if cfg.judge:
        log(f"  Judging {len(report.claims)} claims with {cfg.model}...")
        for ca in report.claims:
            for _ in range(cfg.judge_retries + 1):
                try:
                    usage = judge_claim(ca, papers, cfg)
                    report.total_prompt_tokens += usage.get("prompt_tokens", 0)
                    report.total_completion_tokens += usage.get("completion_tokens", 0)
                    if ca.verdict is not None:
                        ca.judge_error = ""
                        break
                    ca.judge_error = "unparsed judge verdict"
                except Exception as e:
                    ca.judge_error = f"{type(e).__name__}: judge call failed"
            else:
                ca.verdict = ca.evidence_chunk_id = None
                ca.explanation = ca.key_difference = ""
                log(f"  Warning: skipping {ca.claim.chunk_id} after {cfg.judge_retries + 1} attempts: {ca.judge_error}")

    # 7. Score valid contribution verdicts
    judged = [ca for ca in report.claims if ca.verdict in VERDICT_WEIGHT]
    report.judged_claims = len(judged)
    if cfg.judge:
        report.score_basis = (f"llm_judge: judged {len(judged)} of {report.extracted_claims} claims; "
                              "novel=1, partial=0.5, anticipated=0")
        if judged:
            report.novelty_score = sum(VERDICT_WEIGHT[c.verdict] for c in judged) / len(judged)
        else:
            report.score_basis += "; no valid contribution verdicts"
        log(f"  Judged {len(judged)} of {report.extracted_claims} claims")
    else:
        sims = [c.max_similarity for c in report.claims if c.max_similarity is not None]
        if sims:
            report.novelty_score = float(np.clip(1.0 - np.mean(sims), 0.0, 1.0))
            report.score_basis = (f"retrieval_only: 1 - mean max cosine ({embedder.name}); "
                                  "uncalibrated, compare only across runs with the same embedder")
    report.related_papers = _aggregate_papers(report.claims, papers)
    return report


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

def render_markdown(report: NoveltyReport) -> str:
    lines = [f"# Novelty report: {report.title}", ""]
    if report.novelty_score is not None:
        lines += [f"**Novelty score:** {report.novelty_score:.2f}  ", f"_{report.score_basis}_", ""]
    if report.config.get("judge"):
        lines += [f"**Judged {report.judged_claims} of {report.extracted_claims} extracted claims.**", ""]
        if report.novelty_score is None:
            lines += [f"No novelty score available: {report.score_basis}.", ""]
    cutoff = report.config.get("effective_before")
    lines += [f"Prior work considered: published on or before **{cutoff}**." if cutoff else
              "⚠️ No cutoff date: work published *after* this paper may appear below "
              "(pass `--before`).", ""]
    verdicts = defaultdict(int)
    for c in report.claims:
        verdicts[c.verdict or "unjudged"] += 1
    lines += ["| verdict | claims |", "|---|---|"] + [f"| {k} | {v} |" for k, v in verdicts.items()]
    lines += ["", "## Closest prior work", "", "| # | paper | year | claims matched | max cos |",
              "|---|---|---|---|---|"]
    for i, r in enumerate(report.related_papers[:10], 1):
        t = f"[{r['title']}]({r['url']})" if r["url"] else r["title"]
        lines.append(f"| {i} | {t} | {r['year'] or ''} | {r['claims_matched']} | {r['max_similarity']:.3f} |")
    lines += ["", "## Claims", ""]
    order = {"anticipated": 0, "partial": 1, "novel": 2, None: 3}
    papers = {p.paper_id: p for p in report.candidates}
    for c in sorted(report.claims, key=lambda c: order.get(c.verdict, 3)):
        tag = (c.verdict or "unjudged").upper()
        sim = f"max cos {c.max_similarity:.3f}" if c.max_similarity is not None else ""
        lines += [f"### [{tag}] {c.claim.section or 'Claim'} ({sim})", "",
                  "> " + c.claim.text.split("\n", 1)[-1], ""]
        if c.judge_error:
            lines += [f"Judge skipped: {c.judge_error}.", ""]
        if c.explanation:
            lines += [c.explanation, ""]
        if c.key_difference:
            lines += [f"**What is new:** {c.key_difference}", ""]
        for h in c.hits[:3]:
            p = papers.get(h.chunk.doc_id)
            name = _evidence_label(p, h.chunk) if p else h.chunk.doc_id
            star = " ⟵ cited by judge" if h.chunk.chunk_id == c.evidence_chunk_id else ""
            snippet = h.chunk.text.split("\n", 1)[-1][:280]
            lines.append(f"- **{name}**{star} — cos {h.dense_score:.3f}, "
                         f"bm25 rank {h.bm25_rank or '–'}, dense rank {h.dense_rank or '–'}  \n  {snippet}…")
        lines.append("")
    lines += ["## Search queries", ""] + [f"- `{q}`" for q in report.queries]
    return "\n".join(lines) + "\n"
