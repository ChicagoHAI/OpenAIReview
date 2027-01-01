"""Offline reproductions of reviewer feedback on PR #117.

Stub search and LLM/network calls; exercise the real chunking, ranking,
cutoff, report rendering, CLI and persistent corpus paths.
"""
import json
import os
import time

import pytest

np = pytest.importorskip("numpy")

from reviewer.novelty import pipeline as pl
from reviewer.novelty import sources as S
from reviewer.novelty import embeddings as E
from reviewer.novelty.ann import cached_index
from reviewer.novelty.types import CandidatePaper, Chunk, ClaimAssessment, Hit

TITLE = "Routing with Dynamic Depth"
PAPER = """# Routing with Dynamic Depth

## Abstract

We propose a sparse token router that allocates experts by learned dynamic depth.
We establish a bound on the inference cost of dynamic expert allocation.
This work investigates the broad field of neural network inference.

## Introduction

The remainder of this paper is organized as follows.
Section 2 presents the organization of the rest of this paper and its outline.
We introduce an adaptive depth controller with a differentiable budget constraint.
"""
USAGE = {"prompt_tokens": 3, "completion_tokens": 2}


def cfg(**kw):
    values = dict(embedder="hashing", judge=False, ann="exact", cache_dir=None, before="2022-01-15")
    values.update(kw)
    return pl.NoveltyConfig(**values)


def fake_chat(monkeypatch, responses=None):
    """Provide separate extraction/query/judge responses and capture judge prompts."""
    from reviewer import client

    prompts = []
    verdicts = iter(responses) if responses is not None else None

    def chat(messages, **kwargs):
        prompt = messages[0]["content"]
        if "CANDIDATE SENTENCES" in prompt:
            assert "remainder of this paper" not in prompt
            assert "Section 2 presents" not in prompt
            return "[1, 2, 3]" if verdicts else "[1]", USAGE
        if "literature-search" in prompt:
            return '["adaptive conditional computation", "dynamic routing"]', USAGE
        prompts.append(prompt)
        val = next(verdicts) if verdicts is not None else "anticipated"
        if isinstance(val, Exception):
            raise val
        if val == "malformed":
            return "not JSON", USAGE
        return json.dumps({"verdict": val, "evidence_index": 1, "explanation": "e"}), USAGE

    monkeypatch.setattr(client, "chat", chat)
    return prompts


def paper(pid="arxiv:2101.00001", text="Prior token routing result.", **kw):
    fields = dict(abstract=text, published="2021-01-10", year=2021, sources=["arxiv"])
    fields.update(kw)
    return CandidatePaper(pid, "Prior token routing", **fields)


@pytest.mark.parametrize("mode", ["forward", "reverse", "warm"])
def test_cutoff_filters_versions_before_merging(monkeypatch, tmp_path, mode):
    pre = paper(text="PRE_CUTOFF evidence about routing.", arxiv_id="2101.00001")
    later = paper("doi:10.1/journal", text="FUTURE_RESULT that must never reach the judge, much longer.",
                  published="2024-05-01", year=2024, sources=["openalex"])
    raw = [later, pre] if mode == "reverse" else [pre, later]
    options = {}
    if mode == "warm":
        options["corpus_dir"] = str(tmp_path / "corpus")
        monkeypatch.setattr(pl, "search_all", lambda *a, **k: raw)
        pl.run_novelty(TITLE, PAPER, "s", cfg(before="2025-01-01", **options))
        raw = [pre]
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: raw)
    prompts = fake_chat(monkeypatch)
    rep = pl.run_novelty(TITLE, PAPER, "s", cfg(judge=True, **options))
    assert rep.candidates[0].abstract == pre.abstract
    assert rep.candidates[0].published == pre.published
    assert prompts and "PRE_CUTOFF" in prompts[0]
    assert "FUTURE_RESULT" not in "\n".join(prompts)
    assert "FUTURE_RESULT" not in json.dumps(rep.to_dict())
    assert "FUTURE_RESULT" not in pl.render_markdown(rep)


def test_same_id_abstract_replacement_warm_and_fresh_evidence(monkeypatch, tmp_path):
    corpus = tmp_path / "warm"
    original = paper(text="STALE result about routers. " * 100, arxiv_id="2101.00001")
    replacement = paper(text="UPDATED token routing result.", arxiv_id="2101.00001")
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [original])
    pl.run_novelty(TITLE, PAPER, "s", cfg(corpus_dir=str(corpus), chunk_tokens=40))
    before = json.loads((corpus / "meta.json").read_text())
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [replacement])
    prompts = fake_chat(monkeypatch)
    warm = pl.run_novelty(TITLE, PAPER, "s", cfg(judge=True, corpus_dir=str(corpus), chunk_tokens=40))
    warm_prompts = list(prompts)
    prompts.clear()
    fresh = pl.run_novelty(TITLE, PAPER, "s", cfg(judge=True, corpus_dir=str(tmp_path / "fresh"),
                                                   chunk_tokens=40))
    assert warm.candidates[0].abstract == replacement.abstract
    assert warm.related_papers == fresh.related_papers
    assert warm.to_dict()["claims"] == fresh.to_dict()["claims"]
    assert warm_prompts == prompts
    assert "UPDATED" in warm_prompts[0]
    assert "STALE" not in json.dumps(warm.to_dict())
    assert "STALE" not in pl.render_markdown(warm)
    assert before["n_chunks"] > json.loads((corpus / "meta.json").read_text())["n_chunks"]
    np.testing.assert_array_equal(np.load(corpus / "vectors.npy"),
                                  np.load(tmp_path / "fresh" / "vectors.npy"))


def test_arxiv_updated_summary_date_and_doi_resolution():
    xml = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <id>https://arxiv.org/abs/2101.00001v2</id>
    <title>Prior token routing</title><summary>NEWER_RESULT</summary>
    <published>2021-01-05T00:00:00Z</published><updated>2024-01-10T00:00:00Z</updated>
    </entry></feed>"""
    [p] = S.ArxivSource.parse(xml)
    assert p.first_published == "2021-01-05" and p.published == "2024-01-10"
    assert p.arxiv_version == "2101.00001v2"
    assert S.filter_candidates([p], before="2022-01-15")[0] == []
    [q] = S.OpenAlexSource.parse(json.dumps({"results": [
        {"id": "W1", "title": "Routing", "doi": "https://doi.org/10.48550/arXiv.2101.00001",
         "publication_date": "2021-01-05", "abstract_inverted_index": {"routing": [0]}}
    ]}))
    assert q.arxiv_id == "2101.00001"


def test_unknown_same_year_and_ambiguous_cutoff():
    p = paper(published="", year=2022)
    q = paper("s2:2", published="", year=2021)
    r = paper("s2:3", published="", year=None)
    assert S.filter_candidates([p, q, r], before="2022-01-15")[0] == [q]
    similar = CandidatePaper("s2:wrong", TITLE + " and More", published="2019-01-01")
    assert S.infer_cutoff([similar], self_title=TITLE) is None
    wrong = CandidatePaper("arxiv:2001.00002", TITLE, arxiv_id="2001.00002", published="2020-01-01")
    assert S.infer_cutoff([wrong], self_title=TITLE, self_arxiv_id="2201.00001") == "2022-01-31"


def test_fulltext_doi_lookup_pins_v1_and_falls_back_to_pdf(monkeypatch):
    from reviewer import parsers
    calls = []

    class Http:
        def get(self, url, **kw):
            calls.append(url)
            return json.dumps({"externalIds": {"ArXiv": "2101.00001"}})

    later = paper(arxiv_id="2101.00001", arxiv_version="2101.00001v3",
                  first_published="2021-01-10", published="2024-01-01", year=2024)
    monkeypatch.setattr(S.ArxivSource, "get_paper", lambda self, aid: later)

    def html(url):
        calls.append(url)
        raise RuntimeError("no HTML")

    def pdf(url, ocr=None):
        calls.append(url)
        assert ocr == "pymupdf"
        return "Prior paper", "A dated preprint result."

    monkeypatch.setattr(parsers, "parse_arxiv_html", html)
    monkeypatch.setattr(parsers, "_fetch_arxiv_pdf", pdf)
    p = paper("doi:10.1/journal", doi="10.1/journal", sources=["openalex"])
    assert pl._fetch_full_text(p, "2022-01-15", Http()) == "A dated preprint result."
    assert p.full_text_version == "2101.00001v1" and p.full_text_published == "2021-01-10"
    assert "DOI:10.1%2Fjournal" in calls[0]
    assert calls[1:] == ["https://arxiv.org/html/2101.00001v1", "https://arxiv.org/abs/2101.00001v1"]


@pytest.mark.parametrize("failed", [True, False], ids=["failed-fetch", "duplicate-version"])
def test_fulltext_counts_successful_unique_versions(monkeypatch, failed):
    candidates = [CandidatePaper(f"s2:{i}", f"Prior route {i}", abstract=f"Routing expert {i}.",
                                year=2021, published="2021-01-01", doi=f"10.1/{i}")
                  for i in range(5)]
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: candidates)
    attempts = []

    def fetch(p, before, http, log):
        attempts.append(p.paper_id)
        if failed and len(attempts) == 1:
            return ""
        p.full_text_version = "2101.00001v1" if len(attempts) <= 2 else "2101.00002v1"
        p.full_text_published = "2021-01-01"
        return "## Method\n\nA full text routing result."

    monkeypatch.setattr(pl, "_fetch_full_text", fetch)
    rep = pl.run_novelty(TITLE, PAPER, "s", cfg(full_text=2, top_k=1))
    assert rep.config["full_text_fetched"] == 2
    assert len(attempts) == 3
    assert len({p.full_text_version for p in rep.candidates if p.full_text}) == 2


def test_judge_retry_skip_and_denominator(monkeypatch):
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [paper()])
    prompts = fake_chat(monkeypatch, [RuntimeError("temporary"), "novel",
                                      "malformed", "malformed", "malformed",
                                      "not_a_contribution"])
    rep = pl.run_novelty(TITLE, PAPER, "s", cfg(judge=True))
    assert len(prompts) == 6
    assert rep.novelty_score == 1.0
    assert (rep.extracted_claims, rep.judged_claims) == (3, 1)
    assert rep.claims[1].judge_error == "unparsed judge verdict"
    assert rep.claims[2].verdict == "not_a_contribution"
    assert "judged 1 of 3" in rep.score_basis
    assert "Judged 1 of 3" in pl.render_markdown(rep)
    assert rep.to_dict()["judged_claims"] == 1


def test_all_judge_failures_do_not_fall_back(monkeypatch):
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [paper()])
    fake_chat(monkeypatch, ["malformed"] * 9)
    rep = pl.run_novelty(TITLE, PAPER, "s", cfg(judge=True))
    assert rep.judged_claims == 0 and rep.novelty_score is None
    assert "no valid contribution verdicts" in rep.score_basis


def test_judge_default_and_model_precedence(monkeypatch):
    monkeypatch.setenv("MODEL", "custom-model")
    assert pl.NoveltyConfig().model == "custom-model"
    assert pl.NoveltyConfig(model="explicit").model == "explicit"
    assert pl.NoveltyConfig().llm_queries is True
    assert pl.NoveltyConfig(judge=False).llm_queries is False
    assert pl.NoveltyConfig(judge=True, llm_queries=False).llm_queries is False


def test_auto_embedding_does_not_silently_hash(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    def missing():
        raise ImportError("no local model")

    monkeypatch.setattr(E, "SentenceTransformerEmbedder", missing)
    with pytest.raises(RuntimeError, match="--embedder hashing"):
        E.get_embedder("auto")
    assert isinstance(E.get_embedder("hashing"), E.HashingEmbedder)


def test_zero_cosine_is_not_missing():
    ch = Chunk("c", "p", "text")
    assessment = ClaimAssessment(ch, hits=[Hit(ch, 0.1, dense_score=0.0)])
    result = pl._aggregate_papers([assessment], {})
    assert result[0]["max_similarity"] == 0.0


def test_http_cache_expires(tmp_path, monkeypatch):
    calls = []

    class Resp:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return f"response {len(calls)}".encode()

    def get(*args, **kw):
        calls.append(1)
        return Resp()

    monkeypatch.setattr(S, "urlopen", get)
    client = S.HttpClient(cache_dir=tmp_path, cache_ttl=10, min_interval=0)
    url = "https://example.com/test"
    assert client.get(url) == client.get(url) == "response 1"
    [cache] = list((tmp_path / "http").glob("*.txt"))
    expired = time.time() - 20
    os.utime(cache, (expired, expired))
    assert client.get(url) == "response 2"


def test_unchanged_corpus_reuses_bm25_index(monkeypatch, tmp_path):
    from reviewer.novelty.bm25 import BM25
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [paper()])
    config = cfg(corpus_dir=str(tmp_path))
    first = pl.run_novelty(TITLE, PAPER, "s", config)

    def fail(*a, **k):
        raise AssertionError("BM25 should have loaded its persisted index")

    monkeypatch.setattr(BM25, "from_texts", fail)
    second = pl.run_novelty(TITLE, PAPER, "s", config)
    assert first.related_papers == second.related_papers


@pytest.mark.parametrize("backend", ["hnswlib", "faiss"])
def test_ann_cache_roundtrip(tmp_path, monkeypatch, backend):
    pytest.importorskip(backend)
    vectors = np.eye(10, dtype=np.float32)
    first = cached_index(vectors, backend, 0, tmp_path)
    assert first.backend == backend

    def fail(*args, **kw):
        raise AssertionError("unchanged ANN graph should be loaded, not rebuilt")

    monkeypatch.setattr("reviewer.novelty.ann.build_index", fail)
    second = cached_index(vectors, backend, 0, tmp_path)
    assert second.backend == backend
    ids, scores = second.search(vectors[:1], 1)
    assert ids[0, 0] == 0 and scores[0, 0] == pytest.approx(1.0)


def test_cli_defaults_and_json_markdown_match(monkeypatch, tmp_path):
    import sys
    from reviewer import cli

    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [paper()])
    prompts = fake_chat(monkeypatch)
    monkeypatch.setattr(cli, "_load_paper", lambda args: (TITLE, PAPER, False, "s"))
    monkeypatch.setattr(sys, "argv", ["openaireview", "novelty", "file.md",
                                     "--embedder", "hashing", "--ann", "exact", "--no-cache",
                                     "--before", "2022-01-15", "--model", "explicit",
                                     "--output-dir", str(tmp_path)])
    cli.main()
    report = json.loads((tmp_path / "s.novelty.json").read_text())
    assert report["config"]["model"] == "explicit"
    assert report["config"]["llm_queries"] is True
    assert report["judged_claims"] == report["extracted_claims"] == 1
    assert "Judged 1 of 1" in (tmp_path / "s.novelty.md").read_text()
    assert prompts


def test_inferred_month_without_exact_date_excludes_same_month(monkeypatch):
    pre = paper(text="Prior work on routing.")
    later = paper("s2:same-month", text="Potential later result in the same month.",
                  published="2022-01-20", year=2022)
    later.title = "Another routing paper"
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [pre, later])
    rep = pl.run_novelty(TITLE, PAPER, "s", cfg(before=None, self_arxiv_id="2201.00001"))
    assert rep.config["effective_before"] == "2021-12-31"
    assert [p.paper_id for p in rep.candidates] == [pre.paper_id]


def test_warm_fulltext_reuses_passage_vectors(monkeypatch, tmp_path):
    embedder = E.HashingEmbedder()
    embed = embedder.embed
    calls = []

    def tracked(texts, kind="passage"):
        if kind == "passage":
            calls.extend(texts)
        return embed(texts, kind=kind)

    def fetch(p, before, http, log):
        p.full_text_version, p.full_text_published = "2101.00001v1", "2021-01-10"
        return "## Method\n\nA prior routing method."

    monkeypatch.setattr(embedder, "embed", tracked)
    monkeypatch.setattr(pl, "get_embedder", lambda *a, **k: embedder)
    monkeypatch.setattr(pl, "_fetch_full_text", fetch)
    monkeypatch.setattr(pl, "search_all", lambda *a, **k: [paper()])
    config = cfg(corpus_dir=str(tmp_path), full_text=1)
    pl.run_novelty(TITLE, PAPER, "s", config)
    assert calls
    calls.clear()
    pl.run_novelty(TITLE, PAPER, "s", config)
    assert not calls
