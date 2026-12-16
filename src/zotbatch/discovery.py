"""Multi-source literature discovery, strict deduplication, legal OA PDF waterfall, and Hook guard.

Contract invariants (M1 / 0.1.5):
- Exact dedup ONLY on DOI, arXiv ID, or PDF SHA-256.
- Title-similar items WITHOUT a shared exact DOI/arXiv ID are marked `possible_duplicate`
  and NEVER auto-merged or auto-skipped (preserves preprint + published pairs).
- Legal OA waterfall only: arXiv -> PMC -> OpenAlex OA -> Unpaywall -> optional allowlisted Hook.
- Paywalled items are tagged `zotbatch:needs-pdf`. With `needsPdf: true`, Bridge
  `POST /v1/items/create` creates the root `Needs PDF` collection if needed and adds
  the item to it. Neither the CLI nor MCP calls this endpoint.
- ZOTBATCH_PDF_HOOK is disabled by default; requires explicit `--allow-pdf-hook` AND executable basename
  in `ZOTBATCH_PDF_HOOK_ALLOWLIST` (no `shell=True`), with every invocation logged into audit output.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zotbatch import __version__
from zotbatch.identifiers import normalize_arxiv_id, normalize_doi
from zotbatch.models import (
    AttachmentMode,
    Author,
    ImportPlan,
    MetadataRecord,
    PlanAction,
    PlanItem,
    utc_now_iso,
)
from zotbatch.pdf_extract import ARXIV_RE, DOI_RE, PMID_RE
from zotbatch.providers import (
    HttpGetFn,
    MetadataResolver,
    ResolverConfig,
    default_http_get,
    normalize_title,
    parse_author_name,
)
from zotbatch.zotero_local import ExistingLibraryIndex

NEEDS_PDF_TAG = "zotbatch:needs-pdf"
DEFAULT_UA = f"zotbatch/{__version__} (https://github.com/hhxx1999/zotbatch)"


class PdfHookSecurityError(PermissionError):
    """Raised when ZOTBATCH_PDF_HOOK violates opt-in or allowlist security policy."""


@dataclass
class CandidatePaper:
    """Normalized literature candidate returned by search or identifier resolution."""

    metadata: MetadataRecord
    oa_status: str = "unknown"  # open_access | closed_or_unknown
    oa_pdf_url: str = ""
    pmc_id: str = ""
    cited_by_count: int = 0
    possible_duplicate: bool = False
    possible_duplicate_of: list[str] = field(default_factory=list)
    query_input: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "metadata": self.metadata.to_dict(),
            "oa_status": self.oa_status,
            "oa_pdf_url": self.oa_pdf_url,
            "pmc_id": self.pmc_id,
            "cited_by_count": self.cited_by_count,
            "possible_duplicate": self.possible_duplicate,
            "possible_duplicate_of": list(self.possible_duplicate_of),
            "query_input": self.query_input,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CandidatePaper:
        return cls(
            metadata=MetadataRecord.from_dict(data["metadata"]),
            oa_status=str(data.get("oa_status", "unknown")),
            oa_pdf_url=str(data.get("oa_pdf_url", "")),
            pmc_id=str(data.get("pmc_id", "")),
            cited_by_count=int(data.get("cited_by_count", 0) or 0),
            possible_duplicate=bool(data.get("possible_duplicate", False)),
            possible_duplicate_of=list(data.get("possible_duplicate_of", [])),
            query_input=str(data.get("query_input", "")),
        )


def _norm_doi(doi: str) -> str:
    return normalize_doi(doi)


def _norm_arxiv(arxiv_id: str) -> str:
    return normalize_arxiv_id(arxiv_id)


def _title_similarity(a: str, b: str) -> float:
    na = normalize_title(a)
    nb = normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ba = {na[i : i + 2] for i in range(max(1, len(na) - 1))}
    bb = {nb[i : i + 2] for i in range(max(1, len(nb) - 1))}
    return len(ba & bb) / max(1, len(ba | bb))


def _headers(mailto: str = "") -> dict[str, str]:
    ua = f"zotbatch/{__version__} (mailto:{mailto})" if mailto else DEFAULT_UA
    return {"User-Agent": ua, "Accept": "application/json"}


def _search_openalex(
    query: str,
    *,
    limit: int,
    year_from: int | None,
    mailto: str,
    timeout: float,
    http_get: HttpGetFn,
) -> list[CandidatePaper]:
    params = [f"search={urllib.parse.quote(query)}", f"per-page={limit}"]
    if year_from is not None:
        params.append(f"filter=publication_year:>={year_from}")
    if mailto:
        params.append(f"mailto={urllib.parse.quote(mailto)}")
    url = f"https://api.openalex.org/works?{'&'.join(params)}"
    try:
        status, body = http_get(url, _headers(mailto), timeout)
        if status != 200:
            return []
        payload = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return []

    out: list[CandidatePaper] = []
    for work in payload.get("results") or []:
        title = str(work.get("title") or "").strip()
        if not title:
            continue
        authors = []
        for authorship in work.get("authorships") or []:
            disp = ((authorship.get("author") or {}).get("display_name") or "").strip()
            if disp:
                authors.append(parse_author_name(disp))
        doi = _norm_doi(str(work.get("doi") or ""))
        ids = work.get("ids") or {}
        pmc_raw = str(ids.get("pmcid") or "")
        pmc_id = re.sub(r"^https?://.*/(PMC\d+)/?$", r"\1", pmc_raw, flags=re.IGNORECASE) if "PMC" in pmc_raw.upper() else ""
        primary_loc = work.get("primary_location") or {}
        best_oa = work.get("best_oa_location") or {}
        oa_info = work.get("open_access") or {}
        oa_pdf = str(best_oa.get("pdf_url") or primary_loc.get("pdf_url") or "").strip()
        is_oa = bool(oa_info.get("is_oa")) or bool(oa_pdf)
        source_obj = primary_loc.get("source") or {}
        meta = MetadataRecord(
            title=title,
            item_type="journalArticle",
            authors=authors,
            year=str(work.get("publication_year") or ""),
            publication=str(source_obj.get("display_name") or ""),
            doi=doi,
            url=str(primary_loc.get("landing_page_url") or work.get("id") or ""),
            source="openalex",
            confidence=0.90,
        )
        out.append(
            CandidatePaper(
                metadata=meta,
                oa_status="open_access" if is_oa else "closed_or_unknown",
                oa_pdf_url=oa_pdf,
                pmc_id=pmc_id,
                cited_by_count=int(work.get("cited_by_count") or 0),
                query_input=query,
            )
        )
    return out


def _search_crossref(
    query: str,
    *,
    limit: int,
    year_from: int | None,
    mailto: str,
    timeout: float,
    http_get: HttpGetFn,
) -> list[CandidatePaper]:
    params = [f"query.bibliographic={urllib.parse.quote(query)}", f"rows={limit}"]
    if year_from is not None:
        params.append(f"filter=from-pub-date:{year_from}-01-01")
    url = f"https://api.crossref.org/works?{'&'.join(params)}"
    try:
        status, body = http_get(url, _headers(mailto), timeout)
        if status != 200:
            return []
        items = (json.loads(body.decode("utf-8")).get("message") or {}).get("items") or []
    except Exception:  # noqa: BLE001
        return []

    out: list[CandidatePaper] = []
    for msg in items:
        titles = msg.get("title") or []
        title = str(titles[0]).strip() if titles else ""
        if not title:
            continue
        authors = []
        for a in msg.get("author") or []:
            given = str(a.get("given") or "").strip()
            family = str(a.get("family") or "").strip()
            if family or given:
                authors.append(Author(first_name=given, last_name=family, full_name=f"{given} {family}".strip()))
            elif a.get("name"):
                authors.append(Author(full_name=str(a["name"]).strip()))
        year = ""
        for k in ("published-print", "published-online", "issued"):
            parts = (msg.get(k) or {}).get("date-parts") or []
            if parts and parts[0]:
                year = str(parts[0][0])
                break
        container = msg.get("container-title") or []
        meta = MetadataRecord(
            title=title,
            item_type="journalArticle",
            authors=authors,
            year=year,
            publication=str(container[0]).strip() if container else "",
            doi=_norm_doi(str(msg.get("DOI") or "")),
            url=str(msg.get("URL") or ""),
            source="crossref",
            confidence=0.92,
        )
        out.append(
            CandidatePaper(
                metadata=meta,
                oa_status="closed_or_unknown",
                cited_by_count=int(msg.get("is-referenced-by-count") or 0),
                query_input=query,
            )
        )
    return out


def _search_arxiv(
    query: str,
    *,
    limit: int,
    timeout: float,
    http_get: HttpGetFn,
    year_from: int | None = None,
) -> list[CandidatePaper]:
    search_query = f"all:{query}"
    if year_from is not None:
        search_query += f" AND submittedDate:[{int(year_from)}01010000 TO 999912312359]"
    url = f"https://export.arxiv.org/api/query?search_query={urllib.parse.quote(search_query, safe=':[]')}&start=0&max_results={limit}"
    try:
        status, body = http_get(url, {"User-Agent": DEFAULT_UA}, timeout)
        if status != 200:
            return []
        root = ET.fromstring(body)
    except Exception:  # noqa: BLE001
        return []

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    out: list[CandidatePaper] = []
    for entry in root.findall("atom:entry", ns):
        title_el = entry.find("atom:title", ns)
        title = re.sub(r"\s+", " ", (title_el.text or "")).strip() if title_el is not None else ""
        if not title:
            continue
        id_el = entry.find("atom:id", ns)
        raw_id = (id_el.text or "").strip() if id_el is not None else ""
        m = re.search(r"arxiv\.org/abs/(.+)$", raw_id, re.IGNORECASE)
        arxiv_id = m.group(1).strip() if m else ""
        authors = []
        for a_el in entry.findall("atom:author", ns):
            n_el = a_el.find("atom:name", ns)
            if n_el is not None and n_el.text:
                authors.append(parse_author_name(n_el.text))
        pub_el = entry.find("atom:published", ns)
        year = (pub_el.text or "")[:4] if pub_el is not None else ""
        sum_el = entry.find("atom:summary", ns)
        abstract = re.sub(r"\s+", " ", (sum_el.text or "")).strip() if sum_el is not None else ""
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf" if arxiv_id else ""
        meta = MetadataRecord(
            title=title,
            item_type="preprint",
            authors=authors,
            year=year,
            publication="arXiv",
            arxiv_id=arxiv_id,
            url=f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else raw_id,
            abstract=abstract,
            source="arxiv",
            confidence=0.94,
        )
        out.append(
            CandidatePaper(
                metadata=meta,
                oa_status="open_access" if pdf_url else "closed_or_unknown",
                oa_pdf_url=pdf_url,
                query_input=query,
            )
        )
    return out


def deduplicate_candidates(candidates: list[CandidatePaper]) -> list[CandidatePaper]:
    """Strict dedup: merge ONLY on exact DOI or exact arXiv ID; mark title-similar as possible_duplicate."""
    by_doi: dict[str, CandidatePaper] = {}
    by_arxiv: dict[str, CandidatePaper] = {}
    kept: list[CandidatePaper] = []

    for cand in candidates:
        doi = _norm_doi(cand.metadata.doi)
        arxiv = _norm_arxiv(cand.metadata.arxiv_id)

        existing = by_doi.get(doi) if doi else None
        if existing is None and arxiv:
            existing = by_arxiv.get(arxiv)

        if existing is not None:
            if doi:
                if not _norm_doi(existing.metadata.doi):
                    existing.metadata.doi = cand.metadata.doi
                by_doi[doi] = existing
            if arxiv:
                if not _norm_arxiv(existing.metadata.arxiv_id):
                    existing.metadata.arxiv_id = cand.metadata.arxiv_id
                by_arxiv[arxiv] = existing
            # Enrich OA PDF URL / citations if the duplicate source has better info
            if not existing.oa_pdf_url and cand.oa_pdf_url:
                existing.oa_pdf_url = cand.oa_pdf_url
                existing.oa_status = "open_access"
            if not existing.pmc_id and cand.pmc_id:
                existing.pmc_id = cand.pmc_id
            existing.cited_by_count = max(existing.cited_by_count, cand.cited_by_count)
            continue

        if doi:
            by_doi[doi] = cand
        if arxiv:
            by_arxiv[arxiv] = cand
        kept.append(cand)

    # Mark title-similar pairs WITHOUT merging or dropping either record
    for i in range(len(kept)):
        for j in range(i + 1, len(kept)):
            sim = _title_similarity(kept[i].metadata.title, kept[j].metadata.title)
            if sim >= 0.85:
                id_i = _candidate_reference(kept[i])
                id_j = _candidate_reference(kept[j])
                kept[i].possible_duplicate = True
                kept[j].possible_duplicate = True
                if id_j not in kept[i].possible_duplicate_of:
                    kept[i].possible_duplicate_of.append(id_j)
                if id_i not in kept[j].possible_duplicate_of:
                    kept[j].possible_duplicate_of.append(id_i)

    return kept


def _candidate_reference(candidate: CandidatePaper) -> str:
    doi = _norm_doi(candidate.metadata.doi)
    if doi:
        return f"doi:{doi}"
    arxiv = _norm_arxiv(candidate.metadata.arxiv_id)
    if arxiv:
        return f"arxiv:{arxiv}"
    stable = hashlib.sha256(
        f"{normalize_title(candidate.metadata.title)}|{candidate.metadata.year}|{candidate.metadata.source}".encode()
    ).hexdigest()[:16]
    return f"candidate:{stable}"


def search_literature(
    query: str,
    *,
    limit: int = 10,
    year_from: int | None = None,
    sources: tuple[str, ...] = ("openalex", "crossref", "arxiv"),
    mailto: str | None = None,
    timeout: float = 12.0,
    http_get: HttpGetFn = default_http_get,
) -> list[CandidatePaper]:
    """Search multiple open scholarly APIs and return strictly deduplicated candidates."""
    eff_mailto = mailto if mailto is not None else os.environ.get("ZOTBATCH_MAILTO", "").strip()
    raw: list[CandidatePaper] = []

    if "openalex" in sources:
        raw.extend(
            _search_openalex(query, limit=limit, year_from=year_from, mailto=eff_mailto, timeout=timeout, http_get=http_get)
        )
    if "crossref" in sources:
        raw.extend(
            _search_crossref(query, limit=limit, year_from=year_from, mailto=eff_mailto, timeout=timeout, http_get=http_get)
        )
    if "arxiv" in sources:
        raw.extend(_search_arxiv(query, limit=limit, timeout=timeout, http_get=http_get, year_from=year_from))

    deduped = deduplicate_candidates(raw)
    deduped.sort(key=lambda c: (c.oa_status == "open_access", c.cited_by_count, c.metadata.confidence), reverse=True)
    return deduped[:limit]


def resolve_literature_inputs(
    inputs: list[str],
    *,
    mailto: str | None = None,
    timeout: float = 12.0,
    http_get: HttpGetFn = default_http_get,
) -> list[CandidatePaper]:
    """Resolve user-supplied DOIs, arXiv IDs, PMIDs, or paper titles into CandidatePaper records."""
    eff_mailto = mailto if mailto is not None else os.environ.get("ZOTBATCH_MAILTO", "").strip()
    resolver = MetadataResolver(ResolverConfig(offline=False, timeout=timeout, mailto=eff_mailto), http_get=http_get)
    results: list[CandidatePaper] = []

    for raw in inputs:
        item = raw.strip()
        if not item:
            continue

        doi_m = DOI_RE.search(item)
        arxiv_m = ARXIV_RE.search(item)
        pmid_m = PMID_RE.search(item)

        cand: CandidatePaper | None = None
        if doi_m:
            doi = _norm_doi(doi_m.group(1))
            meta = resolver._fetch_crossref_by_doi(doi) or resolver._fetch_openalex_work(doi=doi)
            if meta is not None:
                oa_hits = _search_openalex(doi, limit=1, year_from=None, mailto=eff_mailto, timeout=timeout, http_get=http_get)
                oa_pdf = oa_hits[0].oa_pdf_url if oa_hits else ""
                pmc_id = oa_hits[0].pmc_id if oa_hits else ""
                cand = CandidatePaper(
                    metadata=meta,
                    oa_status="open_access" if oa_pdf else "closed_or_unknown",
                    oa_pdf_url=oa_pdf,
                    pmc_id=pmc_id,
                    query_input=item,
                )
        elif arxiv_m or re.match(r"^\d{4}\.\d{4,5}(?:v\d+)?$", item):
            aid = arxiv_m.group(1) if arxiv_m else item
            meta = resolver._fetch_arxiv(aid)
            if meta is not None:
                cand = CandidatePaper(
                    metadata=meta,
                    oa_status="open_access",
                    oa_pdf_url=f"https://arxiv.org/pdf/{meta.arxiv_id}.pdf",
                    query_input=item,
                )
        elif pmid_m:
            meta = resolver._fetch_pubmed(pmid_m.group(1))
            if meta is not None:
                cand = CandidatePaper(metadata=meta, oa_status="closed_or_unknown", query_input=item)
        else:
            hits = search_literature(item, limit=1, mailto=eff_mailto, timeout=timeout, http_get=http_get)
            if hits:
                cand = hits[0]
                cand.query_input = item

        if cand is None:
            cand = CandidatePaper(
                metadata=MetadataRecord(title=item, source="unresolved_input", confidence=0.10),
                oa_status="closed_or_unknown",
                query_input=item,
            )
        results.append(cand)

    return deduplicate_candidates(results)


def validate_and_run_pdf_hook(
    *,
    hook_cmd_template: str,
    allow_pdf_hook: bool,
    allowlist: set[str],
    doi: str,
    title: str,
    output_pdf_path: Path,
    timeout: int = 60,
) -> dict[str, Any]:
    """Validate opt-in flag & executable allowlist before running ZOTBATCH_PDF_HOOK (never shell=True)."""
    if not allow_pdf_hook:
        raise PdfHookSecurityError(
            "ZOTBATCH_PDF_HOOK is configured, but external PDF hooks are disabled by default. "
            "Pass --allow-pdf-hook explicitly and configure ZOTBATCH_PDF_HOOK_ALLOWLIST to enable."
        )

    raw_tokens = shlex.split(hook_cmd_template, posix=(os.name != "nt"))
    tokens = [
        t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t
        for t in raw_tokens
    ]
    if not tokens:
        raise PdfHookSecurityError("ZOTBATCH_PDF_HOOK command template is empty.")

    if "{" in tokens[0] or "}" in tokens[0]:
        raise PdfHookSecurityError("Executable token cannot contain placeholders or untrusted metadata.")
    final_executable = tokens[0]
    exe_name = Path(final_executable).name.lower()
    allowed_lower = {a.strip().lower() for a in allowlist if a.strip()}
    if not allowed_lower:
        raise PdfHookSecurityError(
            "ZOTBATCH_PDF_HOOK_ALLOWLIST is empty; specify allowed executable basenames before enabling hooks."
        )
    if exe_name not in allowed_lower:
        raise PdfHookSecurityError(
            f"Executable '{exe_name}' is not in ZOTBATCH_PDF_HOOK_ALLOWLIST ({sorted(allowed_lower)})."
        )

    # Keep the executable path outside substitution: DOI/title are untrusted and may
    # never influence which program is launched.
    cmd = [final_executable] + [
        t.replace("{doi}", doi).replace("{title}", title).replace("{output}", str(output_pdf_path))
        for t in tokens[1:]
    ]
    final_exe_name = Path(cmd[0]).name.lower()
    if final_exe_name not in allowed_lower:
        raise PdfHookSecurityError(
            f"Executable '{final_exe_name}' is not in ZOTBATCH_PDF_HOOK_ALLOWLIST ({sorted(allowed_lower)})."
        )
    output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    succeeded = proc.returncode == 0 and output_pdf_path.is_file() and output_pdf_path.read_bytes()[:4] == b"%PDF"
    return {
        "executable": exe_name,
        "command": cmd,
        "returncode": proc.returncode,
        "pdf_created": succeeded,
        "stderr_excerpt": (proc.stderr or "").strip()[:200],
    }


def _resolve_unpaywall_pdf(doi: str, mailto: str, timeout: float, http_get: HttpGetFn) -> str:
    if not doi or not mailto:
        return ""
    url = f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi, safe='')}?email={urllib.parse.quote(mailto)}"
    try:
        status, body = http_get(url, _headers(mailto), timeout)
        if status != 200:
            return ""
        data = json.loads(body.decode("utf-8"))
        best = data.get("best_oa_location") or {}
        return str(best.get("url_for_pdf") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def download_oa_pdf(
    candidate: CandidatePaper,
    download_dir: Path,
    *,
    mailto: str = "",
    timeout: float = 20.0,
    http_get: HttpGetFn = default_http_get,
    allow_pdf_hook: bool = False,
    pdf_hook_cmd: str | None = None,
    pdf_hook_allowlist: set[str] | None = None,
) -> tuple[Path | None, str, dict[str, Any] | None]:
    """Attempt legal OA PDF download in order: arXiv -> PMC -> OpenAlex OA -> Unpaywall -> optional Hook."""
    urls: list[tuple[str, str]] = []
    if candidate.metadata.arxiv_id:
        aid = re.sub(r"^arXiv:", "", candidate.metadata.arxiv_id, flags=re.IGNORECASE).strip()
        urls.append(("arxiv", f"https://arxiv.org/pdf/{aid}.pdf"))
    if candidate.pmc_id:
        urls.append(("pmc", f"https://www.ncbi.nlm.nih.gov/pmc/articles/{candidate.pmc_id}/pdf/"))
    if candidate.oa_pdf_url:
        urls.append(("openalex_oa", candidate.oa_pdf_url))
    if candidate.metadata.doi and mailto:
        upw = _resolve_unpaywall_pdf(candidate.metadata.doi, mailto, timeout, http_get)
        if upw:
            urls.append(("unpaywall", upw))

    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", candidate.metadata.doi or candidate.metadata.arxiv_id or candidate.metadata.title)[:60].strip("_") or "paper"
    target = download_dir / f"{slug}.pdf"

    seen_urls: set[str] = set()
    for src, url in urls:
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        try:
            status, data = http_get(url, {"User-Agent": _headers(mailto)["User-Agent"], "Accept": "application/pdf"}, timeout)
            if status == 200 and data.startswith(b"%PDF"):
                download_dir.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                return target, src, None
        except Exception:  # noqa: BLE001
            continue

    eff_hook = pdf_hook_cmd if pdf_hook_cmd is not None else os.environ.get("ZOTBATCH_PDF_HOOK", "").strip()
    if eff_hook:
        eff_allowlist = (
            pdf_hook_allowlist
            if pdf_hook_allowlist is not None
            else {x.strip() for x in os.environ.get("ZOTBATCH_PDF_HOOK_ALLOWLIST", "").split(",") if x.strip()}
        )
        audit = validate_and_run_pdf_hook(
            hook_cmd_template=eff_hook,
            allow_pdf_hook=allow_pdf_hook,
            allowlist=eff_allowlist,
            doi=candidate.metadata.doi,
            title=candidate.metadata.title,
            output_pdf_path=target,
        )
        if audit["pdf_created"]:
            return target, "pdf_hook", audit
        return None, "paywall_or_unavailable", audit

    return None, "paywall_or_unavailable", None


def build_fetch_plan(
    candidates: list[CandidatePaper],
    *,
    download_dir: Path,
    attachment_mode: AttachmentMode = "stored",
    root_collection: str | None = None,
    library_index: ExistingLibraryIndex | None = None,
    batch_id: str | None = None,
    download_pdfs: bool = False,
    mailto: str = "",
    http_get: HttpGetFn = default_http_get,
    allow_pdf_hook: bool = False,
    pdf_hook_cmd: str | None = None,
    pdf_hook_allowlist: set[str] | None = None,
) -> tuple[ImportPlan, dict[str, Any]]:
    """Build an ImportPlan from discovered candidates enforcing strict dedup & Option A paywall tagging."""
    effective_batch_id = batch_id or uuid.uuid4().hex[:10]
    index = library_index or ExistingLibraryIndex()
    index_dois = {_norm_doi(key): value for key, value in index.dois.items() if _norm_doi(key)}
    index_arxivs = {_norm_arxiv(key): value for key, value in index.arxiv_ids.items() if _norm_arxiv(key)}
    deduped = deduplicate_candidates(candidates)

    col_path = [seg.strip() for seg in (root_collection or "").replace("\\", "/").split("/") if seg.strip()]
    seen_dois: dict[str, str] = {}
    seen_arxivs: dict[str, str] = {}
    seen_hashes: dict[str, str] = {}

    plan_items: list[PlanItem] = []
    hook_audits: list[dict[str, Any]] = []
    oa_downloaded = 0
    paywall_tagged = 0
    possible_dup_count = 0

    for idx, cand in enumerate(deduped, start=1):
        meta = MetadataRecord.from_dict(cand.metadata.to_dict())
        norm_doi = _norm_doi(meta.doi)
        norm_arxiv = _norm_arxiv(meta.arxiv_id)
        norm_title = normalize_title(meta.title)

        action: PlanAction = "create"
        duplicate_of: str | None = None
        reason = f"Ready to ingest (source={meta.source}, oa={cand.oa_status})"

        # Exact dedup ONLY on DOI / arXiv ID
        if norm_doi and norm_doi in seen_dois:
            action = "skip_duplicate"
            duplicate_of = f"batch:{seen_dois[norm_doi]}"
            reason = f"Exact DOI ({norm_doi}) already queued in batch ({duplicate_of})"
        elif norm_arxiv and norm_arxiv in seen_arxivs:
            action = "skip_duplicate"
            duplicate_of = f"batch:{seen_arxivs[norm_arxiv]}"
            reason = f"Exact arXiv ({norm_arxiv}) already queued in batch ({duplicate_of})"
        elif index.reachable and norm_doi and norm_doi in index_dois:
            action = "skip_duplicate"
            duplicate_of = f"zotero:{index_dois[norm_doi]}"
            reason = f"Exact DOI ({norm_doi}) already exists in Zotero ({duplicate_of})"
        elif index.reachable and norm_arxiv and norm_arxiv in index_arxivs:
            action = "skip_duplicate"
            duplicate_of = f"zotero:{index_arxivs[norm_arxiv]}"
            reason = f"Exact arXiv ({norm_arxiv}) already exists in Zotero ({duplicate_of})"
        else:
            # Title similarity NEVER auto-skips or merges; flag possible_duplicate only
            possible_refs = list(cand.possible_duplicate_of)
            if index.reachable and norm_title and norm_title in index.titles:
                possible_refs.append(f"zotero:{index.titles[norm_title]}")
            if possible_refs:
                possible_dup_count += 1
                note = f"possible_duplicate: similar title exists ({', '.join(dict.fromkeys(possible_refs))}); NOT auto-merged."
                if note not in meta.notes:
                    meta.notes.append(note)
                reason += f" | {note}"

        file_path_str = ""
        sha = hashlib.sha256(f"{norm_doi}|{norm_arxiv}|{norm_title}".encode()).hexdigest()

        if action == "create":
            pdf_path: Path | None = None
            pdf_src = "not_downloaded_dry_run"
            if download_pdfs:
                pdf_path, pdf_src, hook_audit = download_oa_pdf(
                    cand,
                    download_dir,
                    mailto=mailto,
                    http_get=http_get,
                    allow_pdf_hook=allow_pdf_hook,
                    pdf_hook_cmd=pdf_hook_cmd,
                    pdf_hook_allowlist=pdf_hook_allowlist,
                )
                if hook_audit is not None:
                    hook_audits.append(hook_audit)

            if pdf_path is not None:
                pdf_bytes = pdf_path.read_bytes()
                sha = hashlib.sha256(pdf_bytes).hexdigest()
                if sha in seen_hashes:
                    action = "skip_duplicate"
                    duplicate_of = f"batch:{seen_hashes[sha]}"
                    reason = f"Exact downloaded PDF SHA-256 already queued ({duplicate_of})"
                else:
                    file_path_str = str(pdf_path.resolve())
                    oa_downloaded += 1
                    reason += f" | OA PDF acquired via {pdf_src}"
            else:
                # Option A: paywalled or no-PDF item receives zotbatch:needs-pdf tag
                retrievable_later = bool(cand.oa_pdf_url or cand.pmc_id or meta.arxiv_id)
                if download_pdfs or not retrievable_later:
                    if NEEDS_PDF_TAG not in meta.tags:
                        meta.tags.append(NEEDS_PDF_TAG)
                    paywall_tagged += 1
                    reason += f" | No OA PDF available; tagged '{NEEDS_PDF_TAG}'"

        item_id = f"fetch-{idx:04d}-{sha[:8]}"
        if action == "create":
            seen_hashes.setdefault(sha, item_id)
            if norm_doi:
                seen_dois.setdefault(norm_doi, item_id)
            if norm_arxiv:
                seen_arxivs.setdefault(norm_arxiv, item_id)

        plan_items.append(
            PlanItem(
                item_id=item_id,
                file_path=file_path_str,
                relative_path=Path(file_path_str).name if file_path_str else "",
                sha256=sha,
                action=action,
                reason=reason,
                collection_path=list(col_path),
                attachment_mode=attachment_mode,
                metadata=meta,
                duplicate_of=duplicate_of,
            )
        )

    warnings: list[str] = []
    if not index.reachable:
        warnings.append("Zotero Local API unreachable: existing-library DOI/arXiv check skipped.")
    elif index.truncated:
        warnings.append(f"Zotero Local API index truncated at {index.item_count} items.")

    plan = ImportPlan(
        batch_id=effective_batch_id,
        created_at=utc_now_iso(),
        root_dir=str(download_dir),
        attachment_mode=attachment_mode,
        root_collection=root_collection,
        min_confidence=0.0,
        zotero_checked=index.reachable,
        zotero_indexed_items=index.item_count,
        zotero_index_truncated=index.truncated,
        dedup_warnings=warnings,
        items=plan_items,
    )
    audit = {
        "oa_downloaded": oa_downloaded,
        "paywall_tagged": paywall_tagged,
        "possible_duplicate_flagged": possible_dup_count,
        "hook_invocations": hook_audits,
    }
    return plan, audit
