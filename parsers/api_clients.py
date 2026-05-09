"""
API clients for external enrichment:
- CrossRef:  DOI → full paper metadata (best for English/Western journals)
- DataCite:  DOI → full paper metadata (best for Chinese journals / non-CrossRef DOIs)
- OpenAlex:  DOI → full paper metadata (broad open database, good CN coverage)
- ORCID: author profile + works list
- Semantic Scholar: paper search by title
"""
import httpx
from typing import Optional


CROSSREF_BASE = "https://api.crossref.org/works"
DATACITE_BASE = "https://api.datacite.org/dois"
OPENALEX_BASE = "https://api.openalex.org/works"
DOI_ORG_BASE  = "https://doi.org"
ORCID_BASE    = "https://pub.orcid.org/v3.0"
S2_BASE       = "https://api.semanticscholar.org/graph/v1"

HEADERS_JSON  = {"Accept": "application/json"}
HEADERS_ORCID = {"Accept": "application/vnd.orcid+json"}
# OpenAlex asks for a contact email in User-Agent (polite pool → faster responses)
HEADERS_OPENALEX = {
    "Accept": "application/json",
    "User-Agent": "AchievementManager/1.0 (mailto:admin@example.com)",
}
# doi.org content negotiation: returns CSL-JSON regardless of registration agency.
# CNKI's resolver returns an HTML page and also blocks Python user-agents with 403,
# so we set a browser-like UA.
HEADERS_DOI_CN = {
    "Accept": "application/vnd.citationstyles.csl+json",
    "User-Agent": "Mozilla/5.0 (compatible; AchievementManager/1.0)",
}

TIMEOUT = 15.0


# ---------------------------------------------------------------------------
# CrossRef
# ---------------------------------------------------------------------------

async def crossref_lookup_doi(doi: str) -> Optional[dict]:
    """Fetch metadata from CrossRef by DOI."""
    url = f"{CROSSREF_BASE}/{doi}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, headers=HEADERS_JSON)
            if r.status_code != 200:
                return None
            data = r.json().get("message", {})
            return _parse_crossref(data)
        except Exception:
            return None


async def crossref_search_title(title: str, limit: int = 5) -> list[dict]:
    """Search CrossRef by title."""
    params = {
        "query.title": title,
        "rows": limit,
        "select": "DOI,title,author,published,published-print,published-online,container-title,volume,issue,page,publisher,funder",
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(CROSSREF_BASE, params=params, headers=HEADERS_JSON)
            if r.status_code != 200:
                return []
            items = r.json().get("message", {}).get("items", [])
            return [_parse_crossref(item) for item in items]
        except Exception:
            return []


def _parse_crossref(item: dict) -> dict:
    authors = []
    corresponding_author = None
    for a in item.get("author", []):
        name_parts = []
        if a.get("given"):
            name_parts.append(a["given"])
        if a.get("family"):
            name_parts.append(a["family"])
        if name_parts:
            name = " ".join(name_parts)
            authors.append(name)
            if a.get("is-corresponding"):
                corresponding_author = name

    # Date selection: finest granularity wins (day > month > year).
    # Equal granularity → priority: published > published-print > published-online.
    best_parts = None
    best_priority = 99
    for priority, date_key in enumerate(("published", "published-print", "published-online")):
        date_obj = item.get(date_key)
        if not date_obj:
            continue
        parts_list = date_obj.get("date-parts") or []
        if not parts_list or not parts_list[0]:
            continue
        try:
            parts = [int(p) for p in parts_list[0] if p is not None]
        except (TypeError, ValueError):
            continue
        if not parts:
            continue
        if best_parts is None or len(parts) > len(best_parts) or (
            len(parts) == len(best_parts) and priority < best_priority
        ):
            best_parts = parts
            best_priority = priority

    year = None
    pub_date = None
    if best_parts:
        year = best_parts[0]
        if len(best_parts) >= 3:
            pub_date = f"{best_parts[0]:04d}-{best_parts[1]:02d}-{best_parts[2]:02d}"
        elif len(best_parts) == 2:
            pub_date = f"{best_parts[0]:04d}-{best_parts[1]:02d}"
        else:
            pub_date = str(best_parts[0])

    titles = item.get("title", [])
    title = titles[0] if titles else None

    journals = item.get("container-title", [])
    journal = journals[0] if journals else None

    funding = []
    for f in item.get("funder", []):
        name = f.get("name", "")
        awards = f.get("award", [])
        awards = [str(a).strip() for a in awards if str(a).strip()]
        if name:
            funding.append({"funder": name, "award_numbers": awards})

    return {
        "doi": item.get("DOI"),
        "title": title,
        "authors": authors,
        "corresponding_author": corresponding_author,
        "year": year,
        "pub_date": pub_date,
        "journal": journal,
        "volume": item.get("volume"),
        "issue": item.get("issue"),
        "pages": item.get("page"),
        "publisher": item.get("publisher"),
        "url": item.get("URL"),
        "abstract": item.get("abstract"),
        "funding": funding,
        "source": "crossref",
    }


# ---------------------------------------------------------------------------
# DataCite  (DOI registration agency used by many Chinese universities/journals)
# ---------------------------------------------------------------------------

async def datacite_lookup_doi(doi: str) -> Optional[dict]:
    """
    Fetch metadata from DataCite by DOI.
    Many Chinese journals register DOIs through DataCite rather than CrossRef.
    """
    url = f"{DATACITE_BASE}/{doi}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, headers=HEADERS_JSON)
            if r.status_code != 200:
                return None
            attrs = r.json().get("data", {}).get("attributes", {})
            return _parse_datacite(attrs)
        except Exception:
            return None


def _parse_datacite(attrs: dict) -> Optional[dict]:
    if not attrs:
        return None

    # Title
    titles = attrs.get("titles") or []
    title = titles[0].get("title") if titles else None
    if not title:
        return None

    # Authors
    authors = []
    for c in attrs.get("creators") or []:
        name = c.get("name") or ""
        # DataCite stores "Family, Given" — convert to "Given Family"
        if "," in name:
            parts = [p.strip() for p in name.split(",", 1)]
            name = f"{parts[1]} {parts[0]}".strip() if len(parts) == 2 else name
        if name:
            authors.append(name)

    # Year and pub_date
    year = None
    pub_date = None
    pub_year = attrs.get("publicationYear")
    if pub_year:
        try:
            year = int(pub_year)
        except (ValueError, TypeError):
            pass

    import re as _re
    for date_entry in (attrs.get("dates") or []):
        dtype = date_entry.get("dateType", "")
        if dtype in ("Issued", "Published", "Submitted", "Accepted"):
            d = str(date_entry.get("date", "")).strip()
            if d and _re.match(r'\d{4}', d):
                pub_date = d
                try:
                    year = int(d[:4])
                except (ValueError, TypeError):
                    pass
                break
    if not pub_date and year:
        pub_date = str(year)

    # Journal / container
    journal = None
    for rel in attrs.get("relatedItems") or []:
        if rel.get("relationType") in ("IsPartOf", "IsPublishedIn"):
            j_titles = rel.get("titles") or []
            if j_titles:
                journal = j_titles[0].get("title")
                break

    # Fallback: publisher as journal for journal articles
    publisher = attrs.get("publisher")
    if not journal:
        resource_type = (attrs.get("types") or {}).get("resourceTypeGeneral", "")
        if resource_type == "JournalArticle":
            journal = publisher

    doi_val = attrs.get("doi")

    return {
        "doi": doi_val,
        "title": title,
        "authors": authors,
        "corresponding_author": None,
        "year": year,
        "pub_date": pub_date,
        "journal": journal,
        "volume": None,
        "issue": None,
        "pages": None,
        "publisher": publisher,
        "url": attrs.get("url"),
        "abstract": None,
        "funding": [],
        "source": "datacite",
    }


# ---------------------------------------------------------------------------
# OpenAlex  (open academic graph, strong coverage of Chinese papers)
# ---------------------------------------------------------------------------

async def openalex_lookup_doi(doi: str) -> Optional[dict]:
    """
    Fetch metadata from OpenAlex by DOI.
    OpenAlex indexes both CrossRef and DataCite records and has good coverage
    of Chinese-language journals.
    """
    url = f"{OPENALEX_BASE}/doi:{doi}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, headers=HEADERS_OPENALEX)
            if r.status_code != 200:
                return None
            return _parse_openalex(r.json())
        except Exception:
            return None


def _parse_openalex(item: dict) -> Optional[dict]:
    if not item or item.get("error"):
        return None

    # Title
    title = item.get("title")
    if not title:
        return None

    # Authors
    authors = []
    for authorship in item.get("authorships") or []:
        name = (authorship.get("author") or {}).get("display_name")
        if name:
            authors.append(name)

    # Year and pub_date
    year = item.get("publication_year")
    pub_date = item.get("publication_date")  # "YYYY-MM-DD" from OpenAlex
    if not year and pub_date:
        try:
            year = int(pub_date[:4])
        except (ValueError, TypeError):
            pass

    # Journal
    journal = None
    venue = item.get("primary_location") or {}
    source = venue.get("source") or {}
    if source.get("display_name"):
        journal = source["display_name"]

    # Bibliographic details
    biblio = item.get("biblio") or {}

    doi_val = item.get("doi", "")
    if doi_val.startswith("https://doi.org/"):
        doi_val = doi_val[len("https://doi.org/"):]

    return {
        "doi": doi_val or None,
        "title": title,
        "authors": authors,
        "corresponding_author": None,
        "year": year,
        "pub_date": pub_date,
        "journal": journal,
        "volume": biblio.get("volume"),
        "issue": biblio.get("issue"),
        "pages": (
            f"{biblio['first_page']}–{biblio['last_page']}"
            if biblio.get("first_page") and biblio.get("last_page")
            else biblio.get("first_page")
        ),
        "publisher": (source.get("host_organization_name") or
                      (item.get("primary_location") or {}).get("source", {}).get("publisher")),
        "url": item.get("primary_location", {}).get("landing_page_url"),
        "abstract": None,
        "funding": [],
        "source": "openalex",
    }


# ---------------------------------------------------------------------------
# doi.org Content Negotiation
# (covers any DOI registration agency — CNKI, CQVIP, Wanfang, CrossRef, etc.)
# ---------------------------------------------------------------------------

async def doiorg_lookup_doi(doi: str) -> Optional[dict]:
    """
    Fetch CSL-JSON metadata directly from doi.org via content negotiation.
    doi.org acts as a universal resolver: it queries the registration agency
    (CrossRef, DataCite, mEDRA, CNKI, etc.) and returns a unified CSL-JSON
    response. Useful as a last resort when the three dedicated APIs all miss.

    CNKI DOIs return an HTML "多重解析地址选择页面" instead of JSON — we
    detect this case by content-type and fall back to HTML parsing.
    """
    url = f"{DOI_ORG_BASE}/{doi}"
    async with httpx.AsyncClient(
        timeout=TIMEOUT,
        follow_redirects=True,
    ) as client:
        try:
            r = await client.get(url, headers=HEADERS_DOI_CN)
            if r.status_code != 200:
                return None
            content_type = r.headers.get("content-type", "")
            if "html" in content_type:
                return _parse_cnki_doi_html(r.text, doi)
            data = r.json()
            return _parse_csl_json(data)
        except Exception:
            return None


def _parse_cnki_doi_html(html: str, doi: str) -> Optional[dict]:
    """
    Parse the CNKI "多重解析地址选择页面" HTML that doi.org returns for
    CNKI-registered DOIs instead of CSL-JSON.

    The page contains labeled table rows like:
        <label>题名：</label>标题文本
        <label>作者：</label>张三;李四;王五;
        <label>出版年:</label>2024
    """
    import re as _re

    def _extract_label(label: str) -> Optional[str]:
        m = _re.search(
            _re.escape(label) + r'</label>\s*([^<]+)',
            html,
        )
        return m.group(1).strip() if m else None

    title = _extract_label("题名：")
    if not title:
        return None

    authors_raw = _extract_label("作者：") or ""
    authors = [a.strip() for a in _re.split(r'[;；]', authors_raw) if a.strip()]

    year_raw = _extract_label("出版年:") or _extract_label("出版年：") or ""
    year = None
    m = _re.search(r'\b((?:19|20)\d{2})\b', year_raw)
    if m:
        year = int(m.group(1))

    journal = _extract_label("来源：") or None

    return {
        "doi": doi,
        "title": title,
        "authors": authors,
        "year": year,
        "journal": journal,
        "volume": None,
        "issue": None,
        "pages": None,
        "publisher": _extract_label("出版机构："),
        "url": None,
        "abstract": None,
        "funding": [],
        "source": "doi.org(cnki)",
    }


def _parse_csl_json(item: dict) -> Optional[dict]:
    """Parse a CSL-JSON object returned by doi.org content negotiation."""
    if not item:
        return None

    title = item.get("title")
    if not title:
        return None

    # Authors: CSL stores [{family, given}, ...] or [{literal: "Name"}, ...]
    authors = []
    for a in item.get("author") or []:
        if a.get("literal"):
            authors.append(a["literal"].strip())
        else:
            parts = []
            if a.get("given"):
                parts.append(a["given"])
            if a.get("family"):
                parts.append(a["family"])
            if parts:
                authors.append(" ".join(parts))

    # Year and pub_date: CSL uses {"issued": {"date-parts": [[2021, 3, 15]]}}
    year = None
    pub_date = None
    issued = item.get("issued") or {}
    date_parts = issued.get("date-parts") or []
    if date_parts and date_parts[0]:
        try:
            parts = [int(p) for p in date_parts[0] if p is not None]
            if parts:
                year = parts[0]
                if len(parts) >= 3:
                    pub_date = f"{parts[0]:04d}-{parts[1]:02d}-{parts[2]:02d}"
                elif len(parts) == 2:
                    pub_date = f"{parts[0]:04d}-{parts[1]:02d}"
                else:
                    pub_date = str(parts[0])
        except (ValueError, TypeError):
            pass

    journal = item.get("container-title") or item.get("publisher")
    doi_val = item.get("DOI") or item.get("doi")

    # Funding: CSL-JSON may include funder array (same shape as CrossRef)
    funding = []
    for f in item.get("funder") or []:
        name = f.get("name", "")
        awards = [str(a).strip() for a in f.get("award") or [] if str(a).strip()]
        if name:
            funding.append({"funder": name, "award_numbers": awards})

    return {
        "doi": doi_val,
        "title": title,
        "authors": authors,
        "corresponding_author": None,
        "year": year,
        "pub_date": pub_date,
        "journal": journal,
        "volume": item.get("volume"),
        "issue": item.get("issue"),
        "pages": item.get("page"),
        "publisher": item.get("publisher"),
        "url": item.get("URL"),
        "abstract": item.get("abstract"),
        "funding": funding,
        "source": "doi.org",
    }


# ---------------------------------------------------------------------------
# ORCID
# ---------------------------------------------------------------------------

async def orcid_get_profile(orcid_id: str) -> Optional[dict]:
    """Fetch ORCID profile (name, affiliation)."""
    url = f"{ORCID_BASE}/{orcid_id}/person"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, headers=HEADERS_ORCID)
            if r.status_code != 200:
                return None
            data = r.json()
            name_data = data.get("name", {})
            given = name_data.get("given-names", {}).get("value", "")
            family = name_data.get("family-name", {}).get("value", "")
            name = f"{given} {family}".strip()

            affiliations = []
            for emp in data.get("employments", {}).get("affiliation-group", []):
                for summ in emp.get("summaries", []):
                    org = summ.get("employment-summary", {}).get("organization", {})
                    if org.get("name"):
                        affiliations.append(org["name"])

            return {
                "orcid": orcid_id,
                "name": name,
                "affiliation": affiliations[0] if affiliations else None,
            }
        except Exception:
            return None


async def orcid_get_works(orcid_id: str) -> list[dict]:
    """Fetch all works from an ORCID profile."""
    url = f"{ORCID_BASE}/{orcid_id}/works"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, headers=HEADERS_ORCID)
            if r.status_code != 200:
                return []
            groups = r.json().get("group", [])
            works = []
            for group in groups:
                for summary in group.get("work-summary", []):
                    title_data = summary.get("title", {})
                    title = title_data.get("title", {}).get("value") if title_data else None
                    year_data = summary.get("publication-date", {})
                    year = None
                    if year_data and year_data.get("year"):
                        year = year_data["year"].get("value")

                    doi = None
                    for ext_id in summary.get("external-ids", {}).get("external-id", []):
                        if ext_id.get("external-id-type") == "doi":
                            doi = ext_id.get("external-id-value")
                            break

                    work_type = summary.get("type", "")
                    works.append({
                        "title": title,
                        "year": int(year) if year else None,
                        "doi": doi,
                        "type": work_type,
                        "source": "orcid",
                    })
            return works
        except Exception:
            return []


async def orcid_search_author(name: str, limit: int = 10) -> list[dict]:
    """Search ORCID for authors by name."""
    url = f"{ORCID_BASE}/search/"
    params = {"q": f'family-name:{name.split()[-1]} given-names:{name.split()[0] if len(name.split()) > 1 else ""}', "rows": limit}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, headers=HEADERS_ORCID, params=params)
            if r.status_code != 200:
                return []
            results = r.json().get("result", [])
            out = []
            for item in results:
                orcid_id = item.get("orcid-identifier", {}).get("path")
                if orcid_id:
                    out.append({"orcid": orcid_id})
            return out
        except Exception:
            return []


# ---------------------------------------------------------------------------
# Semantic Scholar
# ---------------------------------------------------------------------------

async def s2_search_paper(title: str, limit: int = 5) -> list[dict]:
    """Search Semantic Scholar by title."""
    url = f"{S2_BASE}/paper/search"
    params = {
        "query": title,
        "limit": limit,
        "fields": "title,authors,year,externalIds,abstract,venue,publicationDate",
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, params=params)
            if r.status_code != 200:
                return []
            data = r.json().get("data", [])
            out = []
            for item in data:
                authors = [a.get("name", "") for a in item.get("authors", [])]
                ext_ids = item.get("externalIds", {})
                doi = ext_ids.get("DOI")
                out.append({
                    "title": item.get("title"),
                    "authors": authors,
                    "year": item.get("year"),
                    "doi": doi,
                    "journal": item.get("venue"),
                    "abstract": item.get("abstract"),
                    "source": "semantic_scholar",
                })
            return out
        except Exception:
            return []


async def crossref_search_journal(name: str) -> Optional[dict]:
    """
    Search CrossRef for a journal by name. Returns {issn, publisher, title} if found.
    Uses the /journals?query= endpoint.
    """
    params = {"query": name, "rows": 3}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(f"{CROSSREF_BASE[:-6]}/journals", params=params, headers=HEADERS_JSON)
            if r.status_code != 200:
                return None
            items = r.json().get("message", {}).get("items", [])
            if not items:
                return None
            # Pick the best match (first result, or one whose title is closest)
            name_lower = name.lower()
            best = None
            for item in items:
                title = item.get("title", "")
                if title.lower() == name_lower:
                    best = item
                    break
            if not best:
                best = items[0]
            issns = best.get("ISSN", [])
            pub = best.get("publisher", "")
            return {
                "title": best.get("title"),
                "issn": issns[0] if issns else None,
                "issn_list": issns,
                "publisher": pub,
            }
        except Exception:
            return None


async def s2_lookup_doi(doi: str) -> Optional[dict]:
    """Look up a paper by DOI on Semantic Scholar."""
    url = f"{S2_BASE}/paper/DOI:{doi}"
    params = {"fields": "title,authors,year,externalIds,abstract,venue"}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url, params=params)
            if r.status_code != 200:
                return None
            item = r.json()
            authors = [a.get("name", "") for a in item.get("authors", [])]
            return {
                "title": item.get("title"),
                "authors": authors,
                "year": item.get("year"),
                "doi": doi,
                "journal": item.get("venue"),
                "abstract": item.get("abstract"),
                "source": "semantic_scholar",
            }
        except Exception:
            return None
