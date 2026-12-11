"""Multi-source bibliographic metadata resolution waterfall.

Resolution order:
1. Exact identifiers: CrossRef (DOI) -> OpenAlex (DOI) -> arXiv (arXiv ID) -> PubMed (PMID)
2. Fuzzy title search: OpenAlex title search (covers both EN & indexed ZH journals)
3. Built-in Chinese/English heuristic extractor (first-page text + embedded metadata + filename)
4. Opt-in OpenAI-compatible LLM structured extraction fallback for low-confidence / scanned / no-DOI PDFs
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from zotbatch import __version__
from zotbatch.models import Author, MetadataRecord, ResolvedEntry, ScanRecord

HttpGetFn = Callable[[str, dict[str, str], float], tuple[int, bytes]]
HttpPostJsonFn = Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, bytes]]

YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
NOISE_LINE_RE = re.compile(
    r"^(?:第\s*\d+\s*卷|第\s*\d+\s*期|Vol\.?\s*\d+|No\.?\s*\d+|DOI[:：]|ISSN[:：]|CN\s*\d|"
    r"中图分类号|文献标志码|文章编号|收稿日期|基金项目|作者简介|https?://|arXiv:|©|\d{4}\s*年\s*\d+\s*月)",
    re.IGNORECASE,
)


def default_http_get(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return int(resp.status), resp.read()


def default_http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    merged_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=body, headers=merged_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return int(resp.status), resp.read()


def parse_author_name(name: str) -> Author:
    """Split an author name cleanly for both Western and CJK names."""
    cleaned = re.sub(r"\s+", " ", name).strip().strip(",;，；")
    if not cleaned:
        return Author()
    # Keep CJK names as full_name (single-field creator in Zotero avoids inverted family/given splits)
    if CJK_RE.search(cleaned):
        return Author(full_name=cleaned)
    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",", 1)]
        return Author(first_name=parts[1], last_name=parts[0], full_name=f"{parts[1]} {parts[0]}".strip())
    tokens = cleaned.split(" ")
    if len(tokens) >= 2:
        return Author(first_name=" ".join(tokens[:-1]), last_name=tokens[-1], full_name=cleaned)
    return Author(full_name=cleaned)


def _detect_language(text: str) -> str:
    cjk_count = len(CJK_RE.findall(text))
    if cjk_count >= 6:
        return "zh-CN"
    return "en"


def _strip_filename_noise(file_name: str) -> tuple[str, str]:
    """Extract a cleaned title guess and optional year from a PDF filename."""
    stem = re.sub(r"\.pdf$", "", file_name, flags=re.IGNORECASE)
    stem = re.sub(r"[_]+", " ", stem)
    year = ""
    year_match = YEAR_RE.search(stem)
    if year_match:
        year = year_match.group(1)
    # Remove bracketed prefixes like [2024] or (Nature)
    cleaned = re.sub(r"^[\[\(（【][^\]\)）】]{1,40}[\]\)）】]\s*", "", stem)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_.")
    return cleaned or stem, year


def extract_heuristic_metadata(scan: ScanRecord) -> MetadataRecord:
    """Offline heuristic extractor designed for both English and Chinese PDFs/dissertations/reports."""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in scan.extracted_text.splitlines()]
    lines = [ln for ln in lines if len(ln) >= 4]

    title = ""
    source = "heuristic_filename"
    confidence = 0.25
    notes: list[str] = []

    if scan.embedded_title and len(scan.embedded_title.strip()) >= 6 and not re.match(
        r"^(microsoft word|untitled|document|slide|pdf|powerpoint)",
        scan.embedded_title.strip(),
        re.IGNORECASE,
    ):
        title = scan.embedded_title.strip()
        source = "heuristic_embedded"
        confidence = 0.45

    if not title and lines:
        for ln in lines[:12]:
            if NOISE_LINE_RE.match(ln):
                continue
            if len(ln) > 180:
                continue
            title = ln
            source = "heuristic_first_page"
            confidence = 0.42
            break

    fn_title, fn_year = _strip_filename_noise(scan.file_name)
    if not title:
        title = fn_title
        source = "heuristic_filename"
        confidence = 0.25

    year = fn_year
    if not year:
        y_match = YEAR_RE.search(scan.extracted_text[:1200])
        if y_match:
            year = y_match.group(1)

    authors: list[Author] = []
    if scan.embedded_author:
        for raw in re.split(r"[;,，；、&]|\band\b", scan.embedded_author):
            author = parse_author_name(raw)
            if author.full_name or author.last_name:
                authors.append(author)

    # Detect Chinese thesis / report item type from leading text
    lead = scan.extracted_text[:1500]
    item_type = "journalArticle"
    publication = ""
    if any(k in lead for k in ("硕士学位论文", "博士学位论文", "学位论文", "Master's Thesis", "PhD Thesis")):
        item_type = "thesis"
        uni_match = re.search(r"([\u4e00-\u9fff]{2,15}(?:大学|学院|研究所|研究院))", lead)
        if uni_match:
            publication = uni_match.group(1)
        confidence = max(confidence, 0.50)
    elif any(k in lead for k in ("研究报告", "行业报告", "白皮书", "Technical Report", "White Paper")):
        item_type = "report"
        confidence = max(confidence, 0.45)
    elif scan.identifiers.arxiv_id:
        item_type = "preprint"

    if scan.is_likely_scanned and not scan.ocr_applied:
        confidence = min(confidence, 0.20)
        notes.append("PDF appears scanned (low text yield); enable OCR or LLM fallback for higher accuracy.")

    if not authors:
        notes.append("Authors could not be confidently extracted offline.")

    return MetadataRecord(
        title=title,
        item_type=item_type,
        authors=authors,
        year=year,
        publication=publication,
        doi=scan.identifiers.doi or "",
        arxiv_id=scan.identifiers.arxiv_id or "",
        pmid=scan.identifiers.pmid or "",
        isbn=scan.identifiers.isbn or "",
        language=_detect_language(title + " " + lead[:200]),
        source=source,
        confidence=round(confidence, 3),
        notes=notes,
    )


@dataclass
class ResolverConfig:
    """Configuration for online and LLM metadata providers."""

    offline: bool = False
    timeout: float = 12.0
    mailto: str = ""
    enable_fuzzy_search: bool = True
    enable_llm_fallback: bool = False
    llm_confidence_threshold: float = 0.65
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"

    @classmethod
    def from_env(cls, *, offline: bool = False, enable_llm: bool | None = None) -> ResolverConfig:
        base_url = os.environ.get("ZOTBATCH_LLM_BASE_URL", "").strip()
        api_key = os.environ.get("ZOTBATCH_LLM_API_KEY", "").strip()
        model = os.environ.get("ZOTBATCH_LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
        mailto = os.environ.get("ZOTBATCH_MAILTO", "").strip()
        llm_enabled = bool(base_url and api_key) if enable_llm is None else enable_llm
        return cls(
            offline=offline,
            mailto=mailto,
            enable_llm_fallback=llm_enabled,
            llm_base_url=base_url,
            llm_api_key=api_key,
            llm_model=model,
        )


class MetadataResolver:
    """Multi-source waterfall resolver with injectable HTTP transports."""

    def __init__(
        self,
        config: ResolverConfig | None = None,
        *,
        http_get: HttpGetFn = default_http_get,
        http_post_json: HttpPostJsonFn = default_http_post_json,
    ) -> None:
        self.config = config or ResolverConfig.from_env()
        self.http_get = http_get
        self.http_post_json = http_post_json

    def _headers(self) -> dict[str, str]:
        ua = f"zotbatch/{__version__} (https://github.com/hhxx1999/zotbatch)"
        if self.config.mailto:
            ua = f"zotbatch/{__version__} (mailto:{self.config.mailto})"
        return {"User-Agent": ua, "Accept": "application/json"}

    def _fetch_crossref_by_doi(self, doi: str) -> MetadataRecord | None:
        url = f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='')}"
        try:
            status, body = self.http_get(url, self._headers(), self.config.timeout)
            if status != 200:
                return None
            msg = json.loads(body.decode("utf-8")).get("message", {})
            titles = msg.get("title") or []
            title = str(titles[0]).strip() if titles else ""
            if not title:
                return None
            authors = []
            for a in msg.get("author") or []:
                given = str(a.get("given") or "").strip()
                family = str(a.get("family") or "").strip()
                if family or given:
                    authors.append(Author(first_name=given, last_name=family, full_name=f"{given} {family}".strip()))
                elif a.get("name"):
                    authors.append(Author(full_name=str(a["name"]).strip()))

            year = ""
            for key in ("published-print", "published-online", "issued", "created"):
                parts = (msg.get(key) or {}).get("date-parts") or []
                if parts and parts[0]:
                    year = str(parts[0][0])
                    break

            container = msg.get("container-title") or []
            publication = str(container[0]).strip() if container else ""
            cr_type = str(msg.get("type") or "")
            item_type = "journalArticle"
            if "proceedings" in cr_type:
                item_type = "conferencePaper"
            elif "book" in cr_type:
                item_type = "bookSection" if "chapter" in cr_type else "book"
            elif "dissertation" in cr_type:
                item_type = "thesis"
            elif "posted-content" in cr_type:
                item_type = "preprint"

            return MetadataRecord(
                title=title,
                item_type=item_type,
                authors=authors,
                year=year,
                publication=publication,
                volume=str(msg.get("volume") or ""),
                issue=str(msg.get("issue") or ""),
                pages=str(msg.get("page") or ""),
                doi=str(msg.get("DOI") or doi),
                url=str(msg.get("URL") or ""),
                language=_detect_language(title),
                source="crossref",
                confidence=0.96,
            )
        except Exception:  # noqa: BLE001
            return None

    def _fetch_openalex_work(self, *, doi: str | None = None, title: str | None = None) -> MetadataRecord | None:
        if doi:
            url = f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(doi, safe='')}"
        elif title:
            q = urllib.parse.quote(title[:200])
            url = f"https://api.openalex.org/works?search={q}&per-page=1"
        else:
            return None

        if self.config.mailto:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}mailto={urllib.parse.quote(self.config.mailto)}"

        try:
            status, body = self.http_get(url, self._headers(), self.config.timeout)
            if status != 200:
                return None
            payload = json.loads(body.decode("utf-8"))
            work = payload if doi else ((payload.get("results") or [None])[0])
            if not work or not work.get("title"):
                return None

            resolved_title = str(work["title"]).strip()
            # Guard against unrelated fuzzy matches via token overlap
            if title and not doi and not _titles_compatible(title, resolved_title):
                return None

            authors = []
            for authorship in work.get("authorships") or []:
                disp = ((authorship.get("author") or {}).get("display_name") or "").strip()
                if disp:
                    authors.append(parse_author_name(disp))

            primary_loc = work.get("primary_location") or {}
            source_obj = primary_loc.get("source") or {}
            biblio = work.get("biblio") or {}
            pages = ""
            if biblio.get("first_page"):
                pages = str(biblio["first_page"])
                if biblio.get("last_page") and biblio["last_page"] != biblio["first_page"]:
                    pages = f"{pages}-{biblio['last_page']}"

            raw_doi = str(work.get("doi") or "").replace("https://doi.org/", "").strip()
            return MetadataRecord(
                title=resolved_title,
                item_type="journalArticle",
                authors=authors,
                year=str(work.get("publication_year") or ""),
                publication=str(source_obj.get("display_name") or ""),
                volume=str(biblio.get("volume") or ""),
                issue=str(biblio.get("issue") or ""),
                pages=pages,
                doi=raw_doi or (doi or ""),
                url=str(primary_loc.get("landing_page_url") or work.get("id") or ""),
                language=_detect_language(resolved_title),
                source="openalex_doi" if doi else "openalex_search",
                confidence=0.93 if doi else 0.80,
            )
        except Exception:  # noqa: BLE001
            return None

    def _fetch_arxiv(self, arxiv_id: str) -> MetadataRecord | None:
        clean_id = re.sub(r"^arXiv:", "", arxiv_id, flags=re.IGNORECASE).strip()
        url = f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(clean_id)}"
        try:
            status, body = self.http_get(url, {"User-Agent": self._headers()["User-Agent"]}, self.config.timeout)
            if status != 200:
                return None
            root = ET.fromstring(body)
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            entry = root.find("atom:entry", ns)
            if entry is None:
                return None
            title_el = entry.find("atom:title", ns)
            title = re.sub(r"\s+", " ", (title_el.text or "")).strip() if title_el is not None else ""
            if not title:
                return None
            authors = []
            for a_el in entry.findall("atom:author", ns):
                name_el = a_el.find("atom:name", ns)
                if name_el is not None and name_el.text:
                    authors.append(parse_author_name(name_el.text))
            pub_el = entry.find("atom:published", ns)
            year = (pub_el.text or "")[:4] if pub_el is not None else ""
            summary_el = entry.find("atom:summary", ns)
            abstract = re.sub(r"\s+", " ", (summary_el.text or "")).strip() if summary_el is not None else ""
            return MetadataRecord(
                title=title,
                item_type="preprint",
                authors=authors,
                year=year,
                publication="arXiv",
                arxiv_id=clean_id,
                url=f"https://arxiv.org/abs/{clean_id}",
                abstract=abstract,
                language=_detect_language(title),
                source="arxiv",
                confidence=0.94,
            )
        except Exception:  # noqa: BLE001
            return None

    def _fetch_pubmed(self, pmid: str) -> MetadataRecord | None:
        url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=pubmed&id={urllib.parse.quote(pmid)}&retmode=json"
        try:
            status, body = self.http_get(url, self._headers(), self.config.timeout)
            if status != 200:
                return None
            data = json.loads(body.decode("utf-8"))
            doc = (data.get("result") or {}).get(pmid)
            if not doc or not doc.get("title"):
                return None
            title = str(doc["title"]).strip().rstrip(".")
            authors = [parse_author_name(str(a.get("name") or "")) for a in (doc.get("authors") or []) if a.get("name")]
            year_match = YEAR_RE.search(str(doc.get("pubdate") or ""))
            doi = ""
            for aid in doc.get("articleids") or []:
                if aid.get("idtype") == "doi":
                    doi = str(aid.get("value") or "")
                    break
            return MetadataRecord(
                title=title,
                item_type="journalArticle",
                authors=authors,
                year=year_match.group(1) if year_match else "",
                publication=str(doc.get("fulljournalname") or doc.get("source") or ""),
                volume=str(doc.get("volume") or ""),
                issue=str(doc.get("issue") or ""),
                pages=str(doc.get("pages") or ""),
                doi=doi,
                pmid=pmid,
                url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                language=_detect_language(title),
                source="pubmed",
                confidence=0.92,
            )
        except Exception:  # noqa: BLE001
            return None

    def _fetch_llm_fallback(self, scan: ScanRecord, baseline: MetadataRecord) -> MetadataRecord | None:
        if not (self.config.enable_llm_fallback and self.config.llm_base_url and self.config.llm_api_key):
            return None
        endpoint = self.config.llm_base_url.rstrip("/") + "/chat/completions"
        prompt = (
            "Extract bibliographic metadata from the following academic PDF excerpt and filename. "
            "Return ONLY a valid JSON object with keys: title, item_type (journalArticle|conferencePaper|thesis|report|book|preprint), "
            "authors (list of strings), year (4-digit string or empty), publication, doi, language (zh-CN or en), confidence (0.0-1.0). "
            "Never fabricate fields that are not supported by the text.\n\n"
            f"Filename: {scan.file_name}\n"
            f"Embedded title: {scan.embedded_title}\n"
            f"Embedded author: {scan.embedded_author}\n"
            f"Excerpt:\n{scan.extracted_text[:3000]}"
        )
        payload = {
            "model": self.config.llm_model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "You are a strict bibliographic metadata extractor. Output JSON only."},
                {"role": "user", "content": prompt},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.config.llm_api_key}",
            "User-Agent": self._headers()["User-Agent"],
        }
        try:
            status, body = self.http_post_json(endpoint, payload, headers, self.config.timeout * 2)
            if status != 200:
                return None
            resp = json.loads(body.decode("utf-8"))
            content = resp["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            title = str(parsed.get("title") or "").strip()
            if not title:
                return None
            authors = [parse_author_name(str(a)) for a in (parsed.get("authors") or []) if str(a).strip()]
            conf = max(0.0, min(0.90, float(parsed.get("confidence", 0.72))))
            return MetadataRecord(
                title=title,
                item_type=str(parsed.get("item_type") or baseline.item_type or "journalArticle"),
                authors=authors or baseline.authors,
                year=str(parsed.get("year") or baseline.year or ""),
                publication=str(parsed.get("publication") or baseline.publication or ""),
                doi=str(parsed.get("doi") or baseline.doi or ""),
                arxiv_id=baseline.arxiv_id,
                pmid=baseline.pmid,
                isbn=baseline.isbn,
                language=str(parsed.get("language") or _detect_language(title)),
                source=f"llm:{self.config.llm_model}",
                confidence=round(conf, 3),
                notes=["Resolved via opt-in LLM fallback; review before final citation."],
            )
        except Exception:  # noqa: BLE001
            return None

    def resolve_one(self, scan: ScanRecord) -> ResolvedEntry:
        """Resolve metadata for a single scanned PDF via the multi-source waterfall."""
        baseline = extract_heuristic_metadata(scan)
        if scan.error and not scan.extracted_text and not scan.embedded_title:
            baseline.notes.append(f"PDF extraction warning: {scan.error}")

        resolved: MetadataRecord | None = None
        if not self.config.offline:
            if scan.identifiers.doi:
                resolved = self._fetch_crossref_by_doi(scan.identifiers.doi) or self._fetch_openalex_work(
                    doi=scan.identifiers.doi
                )
            if resolved is None and scan.identifiers.arxiv_id:
                resolved = self._fetch_arxiv(scan.identifiers.arxiv_id)
            if resolved is None and scan.identifiers.pmid:
                resolved = self._fetch_pubmed(scan.identifiers.pmid)
            if resolved is None and self.config.enable_fuzzy_search and len(baseline.title) >= 8:
                resolved = self._fetch_openalex_work(title=baseline.title)

        best = resolved or baseline

        if best.confidence < self.config.llm_confidence_threshold and self.config.enable_llm_fallback:
            llm_meta = self._fetch_llm_fallback(scan, best)
            if llm_meta and llm_meta.confidence > best.confidence:
                best = llm_meta

        # Preserve identifiers discovered during scan if provider omitted them
        if not best.doi and scan.identifiers.doi:
            best.doi = scan.identifiers.doi
        if not best.arxiv_id and scan.identifiers.arxiv_id:
            best.arxiv_id = scan.identifiers.arxiv_id
        if not best.pmid and scan.identifiers.pmid:
            best.pmid = scan.identifiers.pmid
        if not best.isbn and scan.identifiers.isbn:
            best.isbn = scan.identifiers.isbn

        return ResolvedEntry(scan=scan, metadata=best)

    def resolve_batch(self, records: list[ScanRecord]) -> list[ResolvedEntry]:
        """Resolve metadata for a batch of ScanRecords."""
        return [self.resolve_one(rec) for rec in records]


def normalize_title(title: str) -> str:
    """Normalize a title for deduplication and fuzzy comparison (EN + CJK)."""
    lowered = title.lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", lowered)


def _titles_compatible(query_title: str, candidate_title: str) -> bool:
    q_norm = normalize_title(query_title)
    c_norm = normalize_title(candidate_title)
    if not q_norm or not c_norm:
        return False
    if q_norm in c_norm or c_norm in q_norm:
        return True
    # Character bigram Jaccard works uniformly for both CJK and Latin titles
    q_bi = {q_norm[i : i + 2] for i in range(max(1, len(q_norm) - 1))}
    c_bi = {c_norm[i : i + 2] for i in range(max(1, len(c_norm) - 1))}
    overlap = len(q_bi & c_bi) / max(1, len(q_bi | c_bi))
    return overlap >= 0.55
