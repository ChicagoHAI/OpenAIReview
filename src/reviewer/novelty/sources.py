"""Candidate prior-work retrieval from public scholarly search APIs.

Only the standard library is used (``urllib`` + ``xml.etree``), matching how
``reviewer.parsers`` already fetches arXiv HTML.

Sources
-------
* ``arxiv``            export.arxiv.org Atom API (no key; ~1 request / 3 s).
* ``semantic_scholar`` Graph API ``/paper/search`` (optional ``S2_API_KEY``
                       raises the rate limit; unauthenticated works but 429s).
* ``openalex``         ``/works?search=`` (no key; ``OPENALEX_MAILTO`` puts
                       you in the polite pool). Abstracts arrive as an
                       inverted index and are reconstructed here.

Responses are cached on disk (keyed by URL hash) for seven days.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from dataclasses import replace
from difflib import SequenceMatcher
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .bm25 import STOPWORDS
from .types import CandidatePaper

USER_AGENT = "openaireview-novelty/0.1 (+https://github.com/ChicagoHAI/OpenAIReview)"
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_ID = re.compile(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?", re.I)


# ---------------------------------------------------------------------------
# HTTP with cache + polite retry
# ---------------------------------------------------------------------------

class HttpClient:
    def __init__(self, cache_dir: str | Path | None = None, min_interval: float = 1.0,
                 timeout: float = 30.0, retries: int = 3, cache_ttl: float = 7 * 86400):
        self.cache_dir = Path(cache_dir).expanduser() / "http" if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval = min_interval
        self.timeout = timeout
        self.retries = retries
        self.cache_ttl = cache_ttl
        self._last: dict[str, float] = {}

    def get(self, url: str, headers: dict | None = None, host_interval: float | None = None) -> str:
        cache_file = None
        if self.cache_dir:
            cache_file = self.cache_dir / (hashlib.sha256(url.encode()).hexdigest() + ".txt")
            if cache_file.exists() and time.time() - cache_file.stat().st_mtime < self.cache_ttl:
                return cache_file.read_text()
        host = url.split("/")[2]
        interval = self.min_interval if host_interval is None else host_interval
        hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
        for attempt in range(self.retries):
            wait = interval - (time.monotonic() - self._last.get(host, 0.0))
            if wait > 0:
                time.sleep(wait)
            self._last[host] = time.monotonic()
            try:
                with urlopen(Request(url, headers=hdrs), timeout=self.timeout) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                if cache_file:
                    cache_file.write_text(body)
                return body
            except HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries - 1:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(min(30.0, float(retry_after)) if retry_after and retry_after.isdigit()
                               else 5.0 * 2 ** attempt)
                    continue
                raise
            except URLError:
                if attempt < self.retries - 1:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise
        raise RuntimeError(f"unreachable: {url}")


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def normalize_title(title: str) -> str:
    t = re.sub(r"\$[^$]*\$", " ", title.lower())
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def title_similarity(a: str, b: str) -> float:
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb, autojunk=False).ratio()


def extract_arxiv_id(text: str) -> str:
    m = _ARXIV_ID.search(text or "")
    return m.group(1) if m else ""


def arxiv_id_from_doi(doi: str) -> str:
    """DataCite DOIs for arXiv preprints encode the arXiv identifier."""
    doi = (doi or "").lower().removeprefix("https://doi.org/")
    prefix = "10.48550/arxiv."
    return extract_arxiv_id(doi[len(prefix):]) if doi.startswith(prefix) else ""


def reconstruct_inverted_abstract(inv: dict | None) -> str:
    """OpenAlex ships abstracts as ``{word: [positions]}``."""
    if not inv:
        return ""
    slots: dict[int, str] = {}
    for word, positions in inv.items():
        for p in positions:
            slots[p] = word
    return " ".join(slots[i] for i in sorted(slots))


def _year(date_str: str) -> int | None:
    m = re.match(r"(\d{4})", date_str or "")
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

class Source:
    name = "base"

    def __init__(self, http: HttpClient):
        self.http = http

    def search(self, query: str, limit: int = 25, before: str | None = None) -> list[CandidatePaper]:
        raise NotImplementedError


class ArxivSource(Source):
    name = "arxiv"
    BASE = "https://export.arxiv.org/api/query"

    def search(self, query, limit=25, before=None):
        terms = [t for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]+", query)
                 if t.lower() not in STOPWORDS][:12]
        if not terms:
            return []
        # arXiv's engine is strictly boolean; ANDing more than ~4 terms
        # usually returns nothing, so use the leading (most specific) terms.
        sq = " AND ".join(f"all:{t}" for t in terms[:4])
        if before:
            d = before.replace("-", "")
            sq = f"({sq}) AND submittedDate:[190001010000 TO {d}2359]"
        url = f"{self.BASE}?" + urlencode({
            "search_query": sq, "start": 0, "max_results": limit,
            "sortBy": "relevance", "sortOrder": "descending",
        })
        return self.parse(self.http.get(url, host_interval=3.0))

    def get_paper(self, arxiv_id: str) -> CandidatePaper | None:
        url = f"{self.BASE}?" + urlencode({"id_list": arxiv_id, "max_results": 1})
        return next(iter(self.parse(self.http.get(url, host_interval=3.0))), None)

    @staticmethod
    def parse(xml_text: str) -> list[CandidatePaper]:
        root = ET.fromstring(xml_text)
        out = []
        for e in root.findall(f"{_ATOM}entry"):
            raw_id = (e.findtext(f"{_ATOM}id") or "").strip()
            version = raw_id.split("/abs/")[-1]
            aid = extract_arxiv_id(version)
            exact_version = version if re.fullmatch(_ARXIV_ID, version) and re.search(r"v\d+$", version) else ""
            title = re.sub(r"\s+", " ", e.findtext(f"{_ATOM}title") or "").strip()
            if not title or not aid:
                continue
            first_published = (e.findtext(f"{_ATOM}published") or "")[:10]
            # Atom returns the latest version's summary, but published is the
            # first submission. Only a v1 summary can inherit that date.
            updated = (e.findtext(f"{_ATOM}updated") or "")[:10]
            published = first_published if exact_version.endswith("v1") else updated
            doi = ""
            for child in e:
                if child.tag.endswith("doi"):
                    doi = (child.text or "").strip().lower()
            out.append(CandidatePaper(
                paper_id=f"arxiv:{aid}", title=title,
                abstract=re.sub(r"\s+", " ", e.findtext(f"{_ATOM}summary") or "").strip(),
                year=_year(published), published=published,
                url=f"https://arxiv.org/abs/{exact_version or aid}",
                authors=[(a.findtext(f"{_ATOM}name") or "").strip()
                         for a in e.findall(f"{_ATOM}author")][:20],
                sources=["arxiv"], arxiv_id=aid, doi=doi,
                first_published=first_published, arxiv_version=exact_version,
            ))
        return out


class SemanticScholarSource(Source):
    name = "semantic_scholar"
    BASE = "https://api.semanticscholar.org/graph/v1/paper/search"
    FIELDS = "title,abstract,year,publicationDate,externalIds,url,authors"

    def search(self, query, limit=25, before=None):
        params = {"query": query[:300], "limit": min(limit, 100), "fields": self.FIELDS}
        if before:
            params["publicationDateOrYear"] = f":{before}"
        headers = {}
        key = os.environ.get("S2_API_KEY") or os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
        if key:
            headers["x-api-key"] = key
        body = self.http.get(f"{self.BASE}?{urlencode(params)}", headers=headers,
                             host_interval=1.0 if key else 3.0)
        return self.parse(body)

    @staticmethod
    def parse(body: str) -> list[CandidatePaper]:
        out = []
        for p in json.loads(body).get("data") or []:
            ext = p.get("externalIds") or {}
            doi = (ext.get("DOI") or "").lower()
            aid = extract_arxiv_id(ext.get("ArXiv") or "") or arxiv_id_from_doi(doi)
            pid = (f"arxiv:{aid}" if aid else f"doi:{doi}" if doi else f"s2:{p.get('paperId')}")
            if not p.get("title"):
                continue
            out.append(CandidatePaper(
                paper_id=pid, title=p["title"].strip(), abstract=(p.get("abstract") or "").strip(),
                year=p.get("year"), published=p.get("publicationDate") or "",
                url=p.get("url") or "", authors=[a.get("name", "") for a in (p.get("authors") or [])][:20],
                sources=["semantic_scholar"], arxiv_id=aid, doi=doi,
            ))
        return out


class OpenAlexSource(Source):
    name = "openalex"
    BASE = "https://api.openalex.org/works"

    def search(self, query, limit=25, before=None):
        params = {"search": query[:300], "per-page": min(limit, 200),
                  "select": "id,doi,title,publication_date,publication_year,"
                            "abstract_inverted_index,authorships,ids,primary_location,locations"}
        if before:
            params["filter"] = f"to_publication_date:{before}"
        mailto = os.environ.get("OPENALEX_MAILTO")
        if mailto:
            params["mailto"] = mailto
        return self.parse(self.http.get(f"{self.BASE}?{urlencode(params, quote_via=quote)}",
                                        host_interval=0.2))

    @staticmethod
    def parse(body: str) -> list[CandidatePaper]:
        out = []
        for w in json.loads(body).get("results") or []:
            title = (w.get("title") or "").strip()
            if not title:
                continue
            doi = (w.get("doi") or "").lower().replace("https://doi.org/", "")
            loc = (w.get("primary_location") or {}).get("landing_page_url") or ""
            locations = [loc] + [x.get("landing_page_url") or "" for x in w.get("locations") or []]
            aid = arxiv_id_from_doi(doi) or next(
                (aid for url in locations if "arxiv.org/" in url
                 and (aid := extract_arxiv_id(url))), "")
            pid = f"arxiv:{aid}" if aid else f"doi:{doi}" if doi else f"openalex:{w.get('id', '').rsplit('/', 1)[-1]}"
            out.append(CandidatePaper(
                paper_id=pid, title=title,
                abstract=reconstruct_inverted_abstract(w.get("abstract_inverted_index")),
                year=w.get("publication_year"), published=w.get("publication_date") or "",
                url=loc or (f"https://doi.org/{doi}" if doi else w.get("id", "")),
                authors=[(a.get("author") or {}).get("display_name", "")
                         for a in (w.get("authorships") or [])][:20],
                sources=["openalex"], arxiv_id=aid, doi=doi,
            ))
        return out


SOURCES = {cls.name: cls for cls in (ArxivSource, SemanticScholarSource, OpenAlexSource)}


# ---------------------------------------------------------------------------
# Merge / filter
# ---------------------------------------------------------------------------

def arxiv_id_cutoff(arxiv_id: str) -> str | None:
    """Last day of the month encoded in a new-style arXiv id (YYMM.NNNNN)."""
    m = re.match(r"^(\d{2})(\d{2})\.\d{4,5}", arxiv_id or "")
    if not m:
        return None
    year, month = 2000 + int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        return None
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return (nxt - timedelta(days=1)).isoformat()


def infer_cutoff(papers: list[CandidatePaper], self_title: str = "",
                 self_arxiv_id: str = "", self_title_threshold: float = 0.9,
                 allow_month_fallback: bool = True) -> str | None:
    """Infer from an arXiv ID or an unambiguous exact title."""
    if self_arxiv_id:
        candidates = [p for p in papers if (extract_arxiv_id(p.arxiv_id) or
                                             arxiv_id_from_doi(p.doi)) == self_arxiv_id]
    else:
        title = normalize_title(self_title)
        candidates = [p for p in papers if title and normalize_title(p.title) == title]
        if len({p.arxiv_id for p in candidates if p.arxiv_id}) > 1:
            return None
        # An exact title may still be ambiguous when author sets disagree.
        author_sets = [{a.casefold() for a in p.authors if a} for p in candidates if p.authors]
        if any(not a.intersection(b) for i, a in enumerate(author_sets) for b in author_sets[i+1:]):
            return None
    dates = []
    for p in candidates:
        val = p.first_published or p.published
        try:
            dates.append(date.fromisoformat(val[:10]).isoformat())
        except ValueError:
            continue
    return min(dates) if dates else (arxiv_id_cutoff(self_arxiv_id) if allow_month_fallback else None)


def dedupe_candidates(papers: list[CandidatePaper], title_threshold: float = 0.93) -> list[CandidatePaper]:
    """Merge eligible versions without separating an abstract from its date."""
    def keys(p):
        return [(kind, val) for kind, val in (
            ("id", p.paper_id), ("arxiv", p.arxiv_id), ("doi", p.doi),
            ("title", normalize_title(p.title))) if val]

    def same_paper(p, q):
        return (p.paper_id == q.paper_id
                or bool(p.arxiv_id and p.arxiv_id == q.arxiv_id)
                or bool(p.doi and p.doi == q.doi)
                or (normalize_title(p.title) == normalize_title(q.title) != ""
                    and (not p.authors or not q.authors
                         or set(map(str.casefold, p.authors)) & set(map(str.casefold, q.authors)))))

    groups: dict[int, list[CandidatePaper]] = {}
    aliases: dict[tuple[str, str], set[int]] = {}
    for idx, original in enumerate(papers):
        p = replace(original, arxiv_id=extract_arxiv_id(original.arxiv_id)
                    or arxiv_id_from_doi(original.doi))
        matches = []
        ids = {p.arxiv_id} if p.arxiv_id else set()
        for i in sorted({i for key in keys(p) for i in aliases.get(key, ())}):
            group = groups[i]
            group_ids = {q.arxiv_id for q in group if q.arxiv_id}
            if ids and group_ids and ids != group_ids:
                continue
            if any(same_paper(p, q) for q in group):
                matches.append(i)
                ids.update(group_ids)
        target = matches[0] if matches else idx
        groups.setdefault(target, []).append(p)
        for key in keys(p):
            aliases.setdefault(key, set()).add(target)
        for i in matches[1:]:
            for q in groups.pop(i):
                groups[target].append(q)
                for key in keys(q):
                    aliases[key].discard(i)
                    aliases[key].add(target)

    merged = []
    for group in groups.values():
        selected = max(group, key=lambda p: (len(p.abstract), p.published, p.year or 0,
                                              p.abstract, p.paper_id, p.arxiv_version))
        aid = selected.arxiv_id or next((q.arxiv_id for q in group if q.arxiv_id), "")
        doi = selected.doi or next((q.doi for q in group if q.doi), "")
        dates = [q.first_published or q.published for q in group if q.first_published or q.published]
        merged.append(replace(
            selected, arxiv_id=aid, doi=doi, paper_id=f"arxiv:{aid}" if aid else selected.paper_id,
            authors=list(selected.authors), sources=sorted({s for q in group for s in q.sources}),
            first_published=min(dates) if dates else ""))
    return merged


def filter_candidates(
    papers: list[CandidatePaper],
    self_title: str = "",
    self_arxiv_id: str = "",
    before: str | None = None,
    self_title_threshold: float = 0.9,
) -> tuple[list[CandidatePaper], list[CandidatePaper]]:
    """Drop individual source versions that are self, undated, late or empty."""
    kept, dropped = [], []
    cutoff = date.fromisoformat(before) if before else None
    normalized = normalize_title(self_title)
    for p in papers:
        aid = extract_arxiv_id(p.arxiv_id) or arxiv_id_from_doi(p.doi)
        is_self = ((self_arxiv_id and aid == self_arxiv_id)
                   or (normalized and normalized == normalize_title(p.title)))
        too_new = False
        if cutoff:
            try:
                evidence_date = date.fromisoformat(p.published[:10])
                too_new = evidence_date > cutoff
            except ValueError:
                too_new = not p.year or p.year >= cutoff.year
        (dropped if is_self or too_new or not p.abstract.strip() else kept).append(p)
    return kept, dropped


def search_all(
    queries: list[str],
    sources: list[str],
    per_query: int = 25,
    before: str | None = None,
    cache_dir: str | Path | None = None,
    log=print,
    max_consecutive_failures: int = 2,
) -> list[CandidatePaper]:
    http = HttpClient(cache_dir=cache_dir)
    results: list[CandidatePaper] = []
    for name in sources:
        if name not in SOURCES:
            raise ValueError(f"Unknown source {name!r}; choose from {', '.join(SOURCES)}")
        src = SOURCES[name](http)
        n_before = len(results)
        failures = 0
        for q in queries:
            try:
                results.extend(src.search(q, limit=per_query, before=before))
                failures = 0
            except Exception as e:  # one flaky API must not sink the run
                failures += 1
                print(f"  Warning: {name} search failed for {q[:60]!r}: {e}", file=sys.stderr)
                if failures >= max_consecutive_failures:
                    hint = (" (set S2_API_KEY for a higher rate limit)"
                            if name == "semantic_scholar" else "")
                    print(f"  Skipping remaining {name} queries after {failures} "
                          f"consecutive failures{hint}", file=sys.stderr)
                    break
        log(f"  {name}: {len(results) - n_before} results")
    return results
