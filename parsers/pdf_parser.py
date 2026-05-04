"""
PDF metadata extraction using PyMuPDF.
Extracts: title, authors, DOI, abstract, year, journal, patent number, funding.
"""
import re
import datetime
import fitz  # PyMuPDF
from pathlib import Path
from typing import Optional


DOI_RE = re.compile(r'10\.\d{4,9}/[-._;()/:a-zA-Z0-9]+', re.IGNORECASE)

# ---------------------------------------------------------------------------
# Fullwidth normalization (CNKI PDFs encode everything as fullwidth)
# ---------------------------------------------------------------------------

def _normalize_fullwidth(text: str) -> str:
    """
    Convert fullwidth ASCII variants (U+FF01–U+FF5E) to halfwidth,
    and ideographic space (U+3000) to regular space.
    CNKI PDFs use fullwidth for all Latin letters, digits, and punctuation.
    """
    out = []
    for ch in text:
        cp = ord(ch)
        if 0xFF01 <= cp <= 0xFF5E:      # fullwidth ! through ~
            out.append(chr(cp - 0xFEE0))
        elif cp == 0x3000:               # ideographic space → regular space
            out.append(' ')
        else:
            out.append(ch)
    return ''.join(out)
YEAR_RE = re.compile(r'\b(?:19|20)\d{2}\b')  # non-capturing → findall returns full match
# Matches year in Chinese date context (e.g. "2025年"), avoiding ISSN-like false positives
_YEAR_CN_DATE_RE = re.compile(r'((?:19|20)\d{2})年')
# Matches year in English month-year context (e.g. "September 2025", "Sep. 2025")
_YEAR_EN_DATE_RE = re.compile(
    r'(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|'
    r'Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)'
    r'[,.]?\s*((?:19|20)\d{2})\b',
    re.IGNORECASE,
)
PATENT_ZL_RE = re.compile(r'ZL\s*[\d\s]{8,18}(?:\.[0-9Xx])?')   # 中国授权专利号 (ZL...)
PATENT_CN_RE = re.compile(r'CN\s*\d{6,}[A-Z]?\d*', re.IGNORECASE)  # 公开号 (CN...)
PATENT_US_RE = re.compile(r'US\s*\d{6,}', re.IGNORECASE)
PATENT_EP_RE = re.compile(r'EP\s*\d{6,}', re.IGNORECASE)

# 专利授权公告日 (field code 45 or keyword)
PATENT_GRANT_DATE_RE = re.compile(
    r'(?:\(45\)[^\n]{0,20}|授权(?:公告)?日[期]?\s*[：:\s]*|批准日[期]?\s*[：:\s]*)'
    r'(\d{4}[年.\-/]\s*\d{1,2}[月.\-/]?\s*\d{0,2}\s*日?)',
    re.IGNORECASE,
)

# 专利发明人：支持"发明人：张三；李四"或"Inventor(s): John Smith, Jane Doe"
PATENT_INVENTOR_CN_RE = re.compile(
    r'发明(?:人|者)\s*[：:]\s*([^\n。]{4,200})',
)
PATENT_INVENTOR_EN_RE = re.compile(
    r'[Ii]nventors?\s*[:\s]\s*([A-Z][a-zA-Z\s,;\.]{5,200}?)(?:\n|\(|申请|Applicant)',
)

# Chinese-specific patterns
# Lines that look like journal/volume info rather than title
_CN_JOURNAL_VOL_RE = re.compile(
    r'(?:第\s*\d+\s*[卷期册]|Vol\.\s*\d|No\.\s*\d|ISSN\s*\d|CN\s*\d{2}|'
    r'收稿日期|收稿|基金项目|文章编号|作者简介|通讯作者|通信作者|'
    r'doi[\s.:]+10\.|DOI[\s.:]+10\.|©|版权|www\.|http)',
    re.IGNORECASE,
)
# Superscript-like digits/symbols after Chinese chars (author affiliations markers)
_CN_AUTHOR_MARKER_RE = re.compile(r'[①②③④⑤⑥⑦⑧⑨⑩\*†‡§]|\d(?=[,，\s]|$)')
# Chinese author line: 2-4 Chinese chars per name, separated by spaces/commas
_CN_AUTHOR_LINE_RE = re.compile(
    r'^[\u4e00-\u9fff]{2,4}(?:\s*[,，、\s]\s*[\u4e00-\u9fff]{2,4}){1,15}\s*$'
)
# Database/tool names to ignore in PDF author metadata
_BAD_AUTHOR_TOKENS = frozenset({
    'cnki', 'unknown', 'author', 'adobe', 'microsoft', 'pdf', 'latex',
    'tex', 'user', 'administrator', 'admin', 'owner', 'root',
})

# ---------------------------------------------------------------------------
# Grant / funding number patterns
# ---------------------------------------------------------------------------

# Section keywords that signal acknowledgements text
_ACK_SECTION = re.compile(
    r'(?:acknowledge?ment|funding|support|致\s*谢|资\s*助|基\s*金|项\s*目\s*资\s*助)',
    re.IGNORECASE,
)

# Individual grant-number patterns: (pattern, funder_hint)
# Each pattern should either have no groups (full match is the number)
# or exactly one capturing group for the number part.
_GRANT_PATTERNS = [
    # ---- Chinese national/provincial ----
    # NSFC 国家自然科学基金: 8-digit numbers, may be comma-listed after "No."
    # Matches first number; _scan_trailing_siblings handles the rest
    (re.compile(r'(?:No\.?\s*|编号\s*|项目号\s*|Grant\s+No\.?\s*)(\d{8})\b'), 'NSFC'),
    # Standalone 8-digit pure-number (in a list context near NSFC keywords)
    (re.compile(r'(?<=,\s)(\d{8})\b'), 'NSFC'),
    # 8-digit number in parentheses (CNKI funding style: 国家自然科学基金（61973160）)
    (re.compile(r'[（(](\d{8})[）)]'), 'NSFC'),
    # 国家重点研发计划: 20xxYFB/YFC/YFA/... + 7+ digits
    (re.compile(r'\b(20\d{2}[A-Z]{2,5}\d{6,})\b'), '重点研发计划'),
    # 省级基金 – common letter prefixes: BK, LZ, ZR, U, etc.
    (re.compile(r'\b([A-Z]{1,3}\d{7,10})\b'), '省部级基金'),

    # ---- US ----
    # NSF: NSF-1234567, NSF CCF-1234567, NSF Grant IIS-1234567 → capture the grant code
    (re.compile(r'\bNSF[-\s]+(?:[Gg]rant\s+)?([A-Z]{2,5}[-\s]?\d{6,7})\b', re.IGNORECASE), 'NSF'),
    # NIH: R01GM123456 or 1R01GM123456-01
    (re.compile(r'\b\d?[A-Z]\d{2}[A-Z]{2}\d{6}(?:-\d{2})?\b'), 'NIH'),
    # DOE: DE-SC0012345, DE-FG02-91ER...
    (re.compile(r'\bDE-[A-Z]{2}\d{5,}\b', re.IGNORECASE), 'DOE'),
    # DARPA / ONR / AFOSR / ARO
    (re.compile(r'(?:DARPA|ONR|AFOSR|ARO)\s+(?:[Gg]rant\s+)?([A-Z0-9][-A-Z0-9]{5,18})\b', re.IGNORECASE), 'US-Defense'),

    # ---- EU ----
    # H2020 / Horizon Europe grant agreement: 6-9 digit number
    (re.compile(r'(?:H2020|Horizon\s*(?:2020|Europe)|[Gg]rant\s+[Aa]greement)[^\d]{0,40}(\d{6,9})\b', re.IGNORECASE), 'EU'),
    # ERC named grants: ERC-STG-123456
    (re.compile(r'\bERC[-\s](?:STG|COG|ADG|SyG|POC)[-\s]\d{5,7}\b', re.IGNORECASE), 'ERC'),

    # ---- Generic ----
    # "Grant No. ABC-1234" or "Grant #1234567" or "Award No. ..."
    (re.compile(r'(?:[Gg]rant|[Aa]ward)\s+(?:[Nn]o\.?\s*|#\s*)([A-Z0-9][-A-Z0-9/]{3,20})\b'), 'Grant'),
    # "supported by ... No./Number XXXXXX"
    (re.compile(r'[Nn]umber[:\s]+([A-Z0-9][-A-Z0-9]{4,18})\b'), 'Grant'),
]

# Funder name keywords to identify the funder from surrounding text
_FUNDER_KEYWORDS = [
    ('国家自然科学基金', 'NSFC'),
    ('National Natural Science Foundation of China', 'NSFC'),
    ('国家重点研发计划', '国家重点研发计划'),
    ('科技部', '科技部'),
    ('国家科技重大专项', '国家科技重大专项'),
    ('National Science Foundation', 'NSF'),
    ('National Institutes of Health', 'NIH'),
    ('European Research Council', 'ERC'),
    ('H2020', 'EU H2020'),
    ('Horizon Europe', 'Horizon Europe'),
    ('Natural Sciences and Engineering Research Council', 'NSERC'),
    ('Deutsche Forschungsgemeinschaft', 'DFG'),
    ('Japan Society for the Promotion of Science', 'JSPS'),
    ('Engineering and Physical Sciences Research Council', 'EPSRC'),
]


def extract_pdf_metadata(file_path: str | Path) -> dict:
    """Extract metadata from a PDF file."""
    result = {
        "title": None,
        "authors": [],           # list of str (in order)
        "corresponding_author": None,  # name of corresponding author if detectable
        "doi": None,
        "year": None,
        "abstract": None,
        "journal": None,
        "patent_number": None,       # 授权专利号 (ZL...) or first found number
        "publication_number": None,  # 公开号 (CN...)，与授权号区分
        "patent_office": None,
        "grant_date": None,          # 授权公告日
        "inventors": [],         # patent inventors (separate from paper authors)
        "funding": [],           # list of {funder, award_numbers}
        "raw_text_preview": "",
    }

    try:
        doc = fitz.open(str(file_path))

        # --- Built-in PDF metadata ---
        meta = doc.metadata
        # Normalize fullwidth characters in metadata fields too (CNKI uses them)
        pdf_title_raw = _normalize_fullwidth((meta.get("title") or "").strip())
        pdf_author_raw = _normalize_fullwidth((meta.get("author") or "").strip())

        # ── Title ──────────────────────────────────────────────────────────────
        # Contaminated-title detection + author extraction must happen before
        # the author-field check, so embedded authors are available as fallback.
        embedded_authors: list[str] = []
        if pdf_title_raw and not _is_contaminated_title(pdf_title_raw):
            result["title"] = pdf_title_raw
        elif pdf_title_raw:
            # CNKI often embeds author names at the end of the title field.
            # Split out a clean title AND the embedded author names.
            clean_title, embedded_authors = _split_contaminated_title(pdf_title_raw)
            if clean_title:
                result["title"] = clean_title
            # embedded_authors used below as fallback

        # ── Authors ───────────────────────────────────────────────────────────
        # Priority 1: explicit PDF author metadata field
        if pdf_author_raw and not _is_bad_author_metadata(pdf_author_raw):
            parsed = _parse_author_string(pdf_author_raw)
            if parsed:
                result["authors"] = parsed
        # Priority 2: names salvaged from a contaminated title (CNKI format)
        if not result["authors"] and embedded_authors:
            result["authors"] = embedded_authors

        # --- Extract text: first 3 pages + last 2 pages (for acknowledgements) ---
        all_pages = list(range(len(doc)))
        pages_to_read = sorted(set(all_pages[:3] + all_pages[-2:]))
        pages_text = [doc[i].get_text() for i in pages_to_read]
        # Normalize fullwidth characters (CNKI PDFs use fullwidth ASCII throughout)
        full_text = _normalize_fullwidth("\n".join(pages_text))
        result["raw_text_preview"] = full_text[:3000]

        # Full document text for acknowledgements search
        full_doc_text = _normalize_fullwidth(
            "\n".join(doc[i].get_text() for i in all_pages)
        )

        # --- DOI ---
        # 两种常见排版问题统一在这里处理：
        # 1) 宇航学报等：DOI各段间有空格 "10. 3873/j. issn. 1000-1328. 2025. 01. 008"
        #    → 把 DOI: 标签后面的内容中的空格全部去掉
        # 2) 陆军工程大学学报等：DOI跨行 "10.12018/j.\n  issn.2097-0730.20250427001"
        #    → 把 DOI片段末尾换行接下一行合并
        doi_search_text = re.sub(
            r'(DOI\s*[:\uff1a]\s*)(10[\d .]+/[^\n]{4,60})',
            lambda m: m.group(1) + re.sub(r' +', '', m.group(2)),
            full_text,
            flags=re.IGNORECASE,
        )
        doi_search_text = re.sub(
            r'(10\.\d{4,9}/[-._;()/:a-zA-Z0-9]*[./])\n\s*([a-zA-Z0-9])',
            r'\1\2',
            doi_search_text,
        )
        doi_match = DOI_RE.search(doi_search_text)
        if doi_match:
            result["doi"] = _clean_doi(doi_match.group())

        # --- Patent number ---
        # 优先识别 ZL（授权专利号），再识别 CN（公开号）
        zl_m = PATENT_ZL_RE.search(full_text)
        if zl_m:
            result["patent_number"] = re.sub(r'\s+', '', zl_m.group())
            result["patent_office"] = "CN"
        cn_m = PATENT_CN_RE.search(full_text)
        if cn_m:
            cn_num = cn_m.group().replace(" ", "")
            if result["patent_number"]:
                # ZL 已作为授权号，CN 存为公开号
                result["publication_number"] = cn_num
            else:
                # 仅有公开号时，暂存为 patent_number（待授权后可更新）
                result["patent_number"] = cn_num
                result["publication_number"] = cn_num
                result["patent_office"] = "CN"
        # US / EP（无 ZL/CN 分区问题）
        if not result["patent_number"]:
            for pat_re, office in [
                (PATENT_US_RE, "US"),
                (PATENT_EP_RE, "EP"),
            ]:
                m = pat_re.search(full_text)
                if m:
                    result["patent_number"] = m.group().replace(" ", "")
                    result["patent_office"] = office
                    break

        # --- Patent grant date (授权公告日) ---
        if result["patent_number"]:
            gd_m = PATENT_GRANT_DATE_RE.search(full_text)
            if gd_m:
                result["grant_date"] = re.sub(r'\s+', '', gd_m.group(1))

        # --- Patent inventors ---
        if result["patent_number"]:
            result["inventors"] = _extract_patent_inventors(full_doc_text)

        # --- Year ---
        # Priority 1: Chinese date context "YYYY年" (avoids ISSN false positives like 2095-8110)
        _cn_ym = _YEAR_CN_DATE_RE.search(full_text[:1000])
        if _cn_ym:
            result["year"] = int(_cn_ym.group(1))
        else:
            # Priority 2: English month-year context "September 2025"
            _en_ym = _YEAR_EN_DATE_RE.search(full_text[:1000])
            if _en_ym:
                result["year"] = int(_en_ym.group(1))
            else:
                # Fallback: general year pattern, filtered to valid range
                _cur_year = datetime.date.today().year
                year_matches = [y for y in YEAR_RE.findall(full_text[:1000])
                                if 1900 <= int(y) <= _cur_year + 2]
                if year_matches:
                    result["year"] = int(year_matches[0])

        # --- Title ---
        if not result["title"]:
            if result["patent_number"]:
                # Patent PDFs have structured fields — use dedicated extractor
                result["title"] = _extract_patent_title(full_doc_text) or _extract_title_heuristic(full_text)
            else:
                result["title"] = _extract_title_heuristic(full_text)

        # --- Authors from text (fallback: Chinese then English) ---
        if not result["authors"]:
            result["authors"] = _extract_authors_from_text(full_text, result["title"])
        if not result["authors"]:
            result["authors"] = _extract_english_authors_from_text(full_text, result["title"])

        # --- Abstract ---
        result["abstract"] = _extract_abstract(full_text)

        # --- Journal heuristic ---
        result["journal"] = _extract_journal(full_text)

        # --- Funding / Grant numbers ---
        result["funding"] = _extract_funding(full_doc_text)

        # --- Corresponding author ---
        result["corresponding_author"] = _extract_corresponding_author(
            full_doc_text, result["authors"]
        )

        doc.close()
    except Exception as e:
        result["error"] = str(e)

    return result


# ---------------------------------------------------------------------------
# Funding extraction
# ---------------------------------------------------------------------------

def _extract_funding(text: str) -> list[dict]:
    """
    Extract funding information from the full document text.
    Returns list of {funder: str, award_numbers: list[str]}.
    """
    # 1. Find the acknowledgement section(s) — search last 40% of doc first
    ack_text = _extract_ack_section(text)
    # Also scan first 2000 chars (some papers put funding on page 1 footer)
    search_text = (ack_text or "") + "\n" + text[:2000]

    if not search_text.strip():
        return []

    # 2. Identify funder names present in the text
    funder_map: dict[str, list[str]] = {}  # funder_label → [award numbers]
    for keyword, label in _FUNDER_KEYWORDS:
        if keyword.lower() in search_text.lower():
            if label not in funder_map:
                funder_map[label] = []

    # 3. Run grant-number patterns over the ack text
    raw_numbers: list[tuple[str, str]] = []  # (number, funder_hint)
    for pattern, hint in _GRANT_PATTERNS:
        for m in pattern.finditer(search_text):
            # Use the first capturing group if present, else full match
            num = m.group(1) if m.lastindex else m.group(0)
            num = num.strip()
            if _is_plausible_grant(num):
                raw_numbers.append((num, hint))

    # 4. Assign numbers to funders using proximity / hint matching
    assigned: set[str] = set()
    for num, hint in raw_numbers:
        if num in assigned:
            continue
        assigned.add(num)
        # Try to match hint to a known funder
        target_label = _resolve_funder(hint, funder_map)
        if target_label not in funder_map:
            funder_map[target_label] = []
        if num not in funder_map[target_label]:
            funder_map[target_label].append(num)

    # 5. Build output — skip funders with no numbers only if others have numbers
    result = []
    has_any_numbers = any(v for v in funder_map.values())
    for funder, numbers in funder_map.items():
        if numbers or not has_any_numbers:
            result.append({"funder": funder, "award_numbers": numbers})

    return result


def _extract_ack_section(text: str) -> Optional[str]:
    """Extract the acknowledgements / funding section."""
    # Try to find the section header and grab ~1500 chars after it
    m = _ACK_SECTION.search(text)
    if not m:
        return None
    start = m.start()
    snippet = text[start: start + 1500]
    # Stop at the next major section header
    stop = re.search(
        r'\n(?:References|Bibliography|Appendix|REFERENCES|附录|参考文献)',
        snippet
    )
    if stop:
        snippet = snippet[:stop.start()]
    return snippet


def _is_plausible_grant(num: str) -> bool:
    """Filter out false positives like years, page numbers, etc."""
    if not num:
        return False
    # Pure year
    if re.fullmatch(r'(?:19|20)\d{2}', num):
        return False
    # Too short or too long
    if len(num) < 5 or len(num) > 30:
        return False
    # Must contain at least one digit
    if not re.search(r'\d', num):
        return False
    return True


def _resolve_funder(hint: str, known_funders: dict) -> str:
    """Map a hint string to a known funder label, or return the hint itself."""
    hint_lower = hint.lower()
    # Exact match first
    for label in known_funders:
        if label.lower() == hint_lower:
            return label
    # Whole-word containment: avoid NSF → NSFC false positive
    for label in known_funders:
        label_lower = label.lower()
        # hint must appear as a complete token in label, or label in hint
        if re.search(r'\b' + re.escape(hint_lower) + r'\b', label_lower):
            return label
        if re.search(r'\b' + re.escape(label_lower) + r'\b', hint_lower):
            return label
    return hint


# ---------------------------------------------------------------------------
# Corresponding author detection
# ---------------------------------------------------------------------------

# Patterns that explicitly name a corresponding author
_CORR_EXPLICIT = re.compile(
    r'[Cc]orrespond(?:ing|ence)\s+[Aa]uthor[s]?[:\s]+([A-Z][a-zA-Z\s\-\.]{3,60}?)(?:\.|,|\n|;|E-?mail)',
)
_CORR_EMAIL_LABEL = re.compile(
    r'\*\s*(?:[Cc]orrespond|[Tt]o whom)[^\n]{0,80}\n([A-Z][a-zA-Z\s\-\.]{3,50})',
)
# Chinese: 通讯作者/通信作者
_CORR_CN = re.compile(
    r'通[讯信]作者[：:]\s*([^\n。；,，]{2,30})',
)
# Email with leading asterisk: "*email@..." → look up which author has * after name
_CORR_STAR_EMAIL_RE = re.compile(
    r'\*\s*[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}'
)

def _extract_corresponding_author(text: str, known_authors: list[str]) -> Optional[str]:
    """
    Detect which author is the corresponding author.
    Returns the author name string (matching one in known_authors if possible),
    or None if not detectable.
    """
    candidates: list[str] = []

    # 1. Explicit English statements
    for pattern in (_CORR_EXPLICIT, _CORR_EMAIL_LABEL):
        m = pattern.search(text)
        if m:
            candidates.append(m.group(1).strip())

    # 2. Chinese label
    m = _CORR_CN.search(text)
    if m:
        candidates.append(m.group(1).strip())

    # 3. Heuristic: asterisk (*) immediately after an author name in the author line
    #    Common pattern: "John Smith*, Jane Doe" or "Smith J*, Doe J"
    if not candidates:
        # Look in the first 800 chars (author line area)
        snippet = text[:800]
        # Find names with * directly attached (works even when known_authors is empty)
        star_names = re.findall(r'([A-Z][a-zA-Z\-]+(?:\s+[A-Z][a-zA-Z\-]+){0,2})\s*\*', snippet)
        candidates.extend(star_names)

    # 4. Heuristic: "*email@..." pattern — the corresponding author is whoever
    #    has * after their name in the nearby author line
    if not candidates and _CORR_STAR_EMAIL_RE.search(text[:1500]):
        snippet = text[:800]
        star_names = re.findall(r'([A-Z][a-zA-Z\-]+(?:\s+[A-Z][a-zA-Z\-]+){0,2})\s*\*', snippet)
        candidates.extend(star_names)

    if not candidates:
        return None

    # Try to match a candidate to a known author name (fuzzy: substring match)
    for cand in candidates:
        cand_clean = cand.strip().lower()
        if not cand_clean:
            continue
        # Exact or near-exact match
        for author in known_authors:
            if cand_clean == author.lower():
                return author
        # Partial match: candidate is a substring of known author or vice versa
        for author in known_authors:
            auth_lower = author.lower()
            if cand_clean in auth_lower or auth_lower in cand_clean:
                return author
        # Return raw candidate if no match
        return candidates[0].strip()

    return None


# ---------------------------------------------------------------------------
# Existing helpers
# ---------------------------------------------------------------------------

def _parse_author_string(raw: str) -> list[str]:
    if not raw:
        return []
    for sep in [";", " and ", " AND ", "，", "、"]:
        if sep in raw:
            return [a.strip() for a in raw.split(sep) if a.strip()]
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) == 2 and all(len(p.split()) <= 2 for p in parts):
        return [raw.strip()]
    return parts


def _clean_doi(doi: str) -> str:
    return re.sub(r'[.,;)\]]+$', '', doi).strip()


def _is_bad_author_metadata(raw: str) -> bool:
    """Return True if the PDF author field is a tool/database name, not real authors."""
    if not raw:
        return True
    low = raw.lower().strip()
    return any(tok in low for tok in _BAD_AUTHOR_TOKENS)


# Affiliation marker characters that appear after Chinese author names in CNKI PDFs
# e.g. "张三1", "李四①", "王五*"
_AFFIL_MARKER_RE = re.compile(r'[①②③④⑤⑥⑦⑧⑨⑩\*†‡§,，\d]+')

# A single 2-4 char Chinese name optionally followed by affiliation markers
_ONE_CN_NAME = r'[\u4e00-\u9fff]{2,4}[①②③④⑤⑥⑦⑧⑨⑩\*†‡§\d]*'


def _is_contaminated_title(title: str) -> bool:
    """
    Return True if the PDF metadata title field looks corrupted — e.g. CNKI embeds
    author names after the real title in the PDF title field.

    Heuristics:
    - Ends with a run of 2–4-char Chinese names (≥2 names), optionally with
      affiliation markers (digits/circles/asterisks): "...标题 张三1 李四2 王五"
    - Contains a newline (multi-field concatenation)
    - Extremely long (> 300 chars)
    """
    if not title:
        return True
    if len(title) > 300:
        return True
    if '\n' in title:
        return True
    # Trailing Chinese name cluster: 2+ names of 2-4 chars each,
    # each optionally followed by affiliation markers (digits, circles, *)
    if re.search(
        _ONE_CN_NAME + r'(?:\s+' + _ONE_CN_NAME + r'){1,}$',
        title.strip()
    ):
        return True
    return False


def _split_contaminated_title(title: str) -> tuple[Optional[str], list[str]]:
    """
    When a CNKI PDF title field embeds author names at the end, split them out.

    Handles:
    - "标题 张三 李四 王五"          (space-separated, no markers)
    - "标题 张三1 李四2 王五1"       (with affiliation-number markers)
    - "标题 张三① 李四② 王五*"      (with circle/asterisk markers)
    - "标题\\n张三 李四\\n王五"       (newline-separated, one or more names per line)
    - "标题\\n张三\\n李四\\n王五"     (one name per line)

    Returns (clean_title, [author_names]) with markers stripped from names.
    Returns (None, []) if the pattern is not recognised.
    """
    if not title:
        return None, []

    def _extract_cn_names_from_segment(seg: str) -> list[str]:
        """Strip markers and return all 2-4 char Chinese name tokens from a segment."""
        cleaned = _AFFIL_MARKER_RE.sub(' ', seg)
        tokens = re.split(r'[\s,，、]+', cleaned)
        return [t for t in tokens if re.fullmatch(r'[\u4e00-\u9fff]{2,4}', t)]

    # ── Case 1: newline-separated fields ─────────────────────────────────────
    if '\n' in title:
        parts = [p.strip() for p in title.split('\n') if p.strip()]
        if not parts:
            return None, []
        clean = parts[0]
        authors: list[str] = []
        for part in parts[1:]:
            names = _extract_cn_names_from_segment(part)
            # Accept single-name lines AND multi-name lines
            authors.extend(names)
        return clean, authors

    # ── Case 2: single line with trailing author names ────────────────────────
    # Pattern: <title body ≥8 chars> <whitespace> <name+marker> repeated 2+ times
    m = re.search(
        r'^(.{8,}?)\s+(' + _ONE_CN_NAME + r'(?:[\s,，、]+' + _ONE_CN_NAME + r'){1,})\s*$',
        title.strip(),
        re.DOTALL,
    )
    if m:
        clean = m.group(1).strip()
        names = _extract_cn_names_from_segment(m.group(2))
        if len(names) >= 2:
            return clean, names

    return None, []


def _extract_title_heuristic(text: str) -> Optional[str]:
    """
    Extract the paper title from PDF text.

    CNKI Chinese paper structure (after fullwidth normalization):
      Vol/Issue line  → Vol./No./卷/期 markers → skip
      Date line       → short, year+month      → skip
      Chinese journal → short Chinese-only      → skip (handled by journal extractor)
      English journal → short ASCII-only        → skip
      Vol/Issue (EN)  → Vol./No. markers        → skip
      DOI line        → doi: prefix             → skip
      TITLE           ← we want this
      subtitle (opt)
      authors

    Strategy: skip header lines (journal info, vol/issue, doi) and take
    the first substantive line that looks like a title.
    """
    lines = [l.strip() for l in text.split("\n") if l.strip()]

    def chinese_ratio(s: str) -> float:
        cn = sum(1 for c in s if '\u4e00' <= c <= '\u9fff')
        return cn / max(len(s), 1)

    def is_header_line(line: str) -> bool:
        """True if the line is journal header info, not the paper title."""
        # Vol/Issue/DOI markers
        if _CN_JOURNAL_VOL_RE.search(line):
            return True
        # Purely numeric / date-like lines
        if re.fullmatch(r'[\d\s年月日\-–—·./]+', line):
            return True
        # Short lines that are mostly ASCII (English journal name / date / vol)
        # e.g. "Navigation Positioning &Timing", "May 2021"
        if len(line) <= 50 and chinese_ratio(line) < 0.3 and len(line) < 60:
            # But allow longer English titles (> 40 chars are likely real titles)
            if len(line) <= 40:
                return True
        return False

    # Strategy 1: find DOI line, then take first valid title line after it
    doi_idx = None
    for i, line in enumerate(lines[:25]):
        if re.match(r'doi\s*:', line, re.IGNORECASE):
            doi_idx = i
            break

    # Also detect "文章编号" lines (CNKI format: 文章编号:... doi.10.xxxxx)
    if doi_idx is None:
        for i, line in enumerate(lines[:25]):
            if re.search(r'(?:文章编号|doi[\s.:]+10\.)', line, re.IGNORECASE):
                doi_idx = i
                break

    if doi_idx is not None:
        # Title starts at the first non-header substantive line after the DOI.
        # Collect consecutive title lines until we hit an author/affiliation line.
        title_parts = []
        for line in lines[doi_idx + 1: doi_idx + 10]:
            if len(line) < 4:
                break
            if is_header_line(line):
                continue
            # Author lines: Chinese names separated by commas/spaces (2-4 chars each)
            # or affiliation lines starting with（
            if re.match(r'^[（(（]', line):  # affiliation
                break
            # If we already have title parts and this line looks like authors, stop
            if title_parts:
                # 含较多 ASCII（如 "协同SLAM 方法"）的行很可能是副标题续行，不是作者行
                ascii_count = len(re.findall(r'[A-Za-z0-9]', line))
                if ascii_count / max(len(line), 1) > 0.2:
                    title_parts.append(line)
                    continue
                cn_only = re.sub(r'[^\u4e00-\u9fff,，、\s]', '', line).strip()
                # Collapse intra-name spaces before checking author pattern
                cn_only_collapsed = _collapse_cn_spaces(cn_only)
                # Collapse consecutive commas (e.g. "曾文轩1,2" → "曾文轩,," after digit stripping)
                cn_only_collapsed = re.sub(r',+', ',', cn_only_collapsed).strip(',')
                if _CN_AUTHOR_LINE_RE.match(cn_only_collapsed):
                    break
                # Also stop at English author lines (LASTNAME Firstname, ...)
                if re.match(r'^[A-Z]{2,}\s+[A-Z]', line):
                    break
            title_parts.append(line)
        if title_parts:
            return ' '.join(title_parts)

    # Strategy 2: fallback — scan first 30 lines, skip header lines
    candidates = []
    for line in lines[:30]:
        if not (10 < len(line) < 300):
            continue
        if is_header_line(line):
            continue
        candidates.append(line)

    return candidates[0] if candidates else None


def _collapse_cn_spaces(s: str) -> str:
    """
    Collapse spaces that were inserted between Chinese characters in CNKI PDFs.
    e.g. "袁 诚" → "袁诚", but preserves spaces used as name separators.
    Strategy: remove spaces only when surrounded by Chinese characters on both sides.
    """
    return re.sub(r'(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])', '', s)


def _extract_authors_from_text(text: str, title: Optional[str]) -> list[str]:
    """
    Try to extract author names from PDF text for Chinese papers.
    Looks for a line of short Chinese names (2-4 chars each) appearing
    shortly after the title.
    """
    lines = [l.strip() for l in text.split("\n") if l.strip()]

    # Find the title line index to start searching after it
    title_idx = 0
    if title:
        title_prefix = title[:10] if len(title) >= 10 else title
        for i, line in enumerate(lines[:40]):
            if title_prefix in line or (len(line) > 5 and line in title):
                title_idx = i
                break

    # Search the next ~15 lines after title for an author-like line
    search_lines = lines[title_idx + 1: title_idx + 16]
    for line in search_lines:
        # Skip affiliation lines (start with （ or contain 大学/学院/研究)
        if re.search(r'^[（(]|大学|学院|研究[院所]|公司|学校', line):
            continue
        # Collapse intra-name spaces inserted by CNKI (e.g. "李 炯" → "李炯")
        line_collapsed = _collapse_cn_spaces(line)
        # 先按逗号/顿号分割，再从每段里提取中文名，避免逗号被一起删掉导致名字粘连
        parts = re.split(r'[,，、]+', line_collapsed)
        names = []
        for part in parts:
            # 去掉上标数字、圆圈序号、星号等附属标记，保留中文字符
            clean = re.sub(r'[①②③④⑤⑥⑦⑧⑨⑩\*†‡§\d\s]+', '', part).strip()
            if re.fullmatch(r'[\u4e00-\u9fff]{2,4}', clean):
                names.append(clean)
        if 1 < len(names) <= 20:
            return names

    return []


def _extract_english_authors_from_text(text: str, title: Optional[str]) -> list[str]:
    """
    Extract English author names from paper text.
    Looks for a comma-separated list of "Firstname [Middle] Lastname" shortly after
    the title — handles asterisks and superscript digits as affiliation markers.
    """
    lines = [l.strip() for l in text.split("\n") if l.strip()]

    # Find where the title ends to start searching
    title_idx = 0
    if title:
        title_prefix = title[:20] if len(title) >= 20 else title
        for i, line in enumerate(lines[:30]):
            if title_prefix.lower() in line.lower():
                title_idx = i
                break

    # One English name token: "Firstname" or "Firstname Lastname" or "F. Lastname"
    # optionally followed by affiliation markers
    _ONE_EN_NAME = r'[A-Z][a-zA-Z\-]{1,15}(?:\s+[A-Z][a-zA-Z\-]{1,15}){0,2}'
    _MARKER = r'[*†‡§\d,，]+'
    _EN_AUTHOR_LINE_RE = re.compile(
        r'^(' + _ONE_EN_NAME + r')' + r'(?:' + _MARKER + r')?'
        r'(?:\s*,\s*(?:' + _ONE_EN_NAME + r')(?:' + _MARKER + r')?){1,20}$'
    )

    for line in lines[title_idx + 1: title_idx + 12]:
        # Skip affiliation-like lines
        if re.search(r'[Uu]niversity|[Cc]ollege|[Ii]nstitute|[Dd]epartment|[Ll]ab|©|@|http', line):
            continue
        # Must not be mostly Chinese
        if sum(1 for c in line if '\u4e00' <= c <= '\u9fff') > 2:
            continue
        # Test if it matches the author line pattern
        if _EN_AUTHOR_LINE_RE.match(line):
            # Split on commas and clean markers from each name
            parts = re.split(r'\s*,\s*', line)
            names = []
            for part in parts:
                name = re.sub(r'[*†‡§\d\s]+$', '', part.strip()).strip()
                # Validate: 2-4 words, each capitalized
                tokens = name.split()
                if 1 <= len(tokens) <= 4 and all(t[0].isupper() for t in tokens if t):
                    names.append(name)
            if len(names) >= 2:
                return names

    return []


def _extract_abstract(text: str) -> Optional[str]:
    m = re.search(
        r'(?:Abstract|ABSTRACT|摘\s*要)[：:\s]*(.+?)'
        r'(?:\n\n|\n(?:Keywords|关键词|Key\s*[Ww]ords|Introduction|1\s*\.|INTRODUCTION))',
        text, re.DOTALL | re.IGNORECASE
    )
    if m:
        abstract = re.sub(r'\s+', ' ', m.group(1).strip())
        return abstract[:2000] if abstract else None
    return None


def _extract_cn_journal_from_header(line: str) -> Optional[str]:
    """
    Try to extract a Chinese journal name embedded in a long combined header line.
    e.g. '第33 卷第12 期    中国惯性技术学报    Vol.33 No.12'
    Returns the Chinese journal name if found, else None.
    """
    # Find sequences of >= 4 consecutive Chinese characters
    candidates = re.findall(r'[\u4e00-\u9fff]{4,25}', line)
    for cand in candidates:
        # Skip common non-journal Chinese phrases
        if re.search(r'[年月日]', cand):
            continue
        return cand
    return None


def _extract_patent_title(text: str) -> Optional[str]:
    """
    Extract the invention title from a patent PDF.

    Handles:
      - Chinese patents (CNIPA): field code (54) or label "发明名称"
      - US patents: "Title:" / "Title of Invention:"
      - EP/PCT patents: "(54) Title:" / "Title of Invention"

    Returns the cleaned title string, or None if not found.
    """
    # ----------------------------------------------------------------
    # 1. Field-code patterns — most reliable across CN / US / EP / PCT
    # ----------------------------------------------------------------
    # Chinese: "(54) 发明名称\n一种用于…"  or  "(54)发明名称：一种…"
    # The title may span multiple lines until the next field code "(xx)"
    _CN_54 = re.compile(
        r'\(54\)\s*(?:发明名称|名\s*称)?\s*[：:\n]\s*'
        r'([\u4e00-\u9fff A-Za-z0-9，,（）()\-—·\s]{4,200}?)'
        r'(?=\s*[\n\r]\s*\(|\s*[\n\r]\s*申请|$)',
        re.DOTALL,
    )
    m = _CN_54.search(text)
    if m:
        title = re.sub(r'\s+', ' ', m.group(1)).strip()
        if len(title) >= 4:
            return title

    # Simpler fallback: "发明名称" label anywhere on first 3000 chars
    _CN_NAME = re.compile(
        r'(?:发明名称|名\s*称)\s*[：:]\s*'
        r'([\u4e00-\u9fff A-Za-z0-9，,（）()\-—·]{4,200})',
    )
    m = _CN_NAME.search(text[:3000])
    if m:
        title = re.sub(r'\s+', ' ', m.group(1)).strip()
        if len(title) >= 4:
            return title

    # ----------------------------------------------------------------
    # 2. US / EP / PCT — English title patterns
    # ----------------------------------------------------------------
    _EN_TITLE = re.compile(
        r'(?:Title\s+of\s+Invention|TITLE\s+OF\s+INVENTION|'
        r'\(54\)\s*[A-Z]|Title\s*[:\-])\s*'
        r'([A-Z][A-Za-z0-9\s\-,.:;()\'\"]{5,200}?)'
        r'(?=\n[A-Z(]|\n\n)',
        re.DOTALL,
    )
    m = _EN_TITLE.search(text[:3000])
    if m:
        title = re.sub(r'\s+', ' ', m.group(1)).strip()
        if len(title) >= 5:
            return title

    # ----------------------------------------------------------------
    # 3. Last-resort: first substantial Chinese line after patent number
    #    (covers scanned/image-based CNIPs where OCR places title early)
    # ----------------------------------------------------------------
    lines = [l.strip() for l in text[:2000].split('\n') if l.strip()]
    for line in lines[2:20]:   # skip first two lines (usually header)
        cn_chars = sum(1 for c in line if '\u4e00' <= c <= '\u9fff')
        # Must be mostly Chinese, 6–80 chars, not a date/number line
        if cn_chars >= 6 and cn_chars / max(len(line), 1) > 0.5 and 6 <= len(line) <= 80:
            if not re.search(r'[（(]\s*\d{2,}\s*[）)]', line):  # skip field-code lines
                return line

    return None


def _extract_patent_inventors(text: str) -> list[str]:
    """
    Extract inventor names from a patent PDF.
    Handles mixed Chinese/English lists that appear in PCT and bilingual CN patents
    by deduplicating Chinese names and their pinyin transliterations.
    """
    raw_names: list[str] = []

    # Try Chinese format first: 发明人：张三；李四；王五
    m = PATENT_INVENTOR_CN_RE.search(text)
    if m:
        raw = m.group(1).strip()
        # Split only on Chinese/ASCII punctuation separators, NOT whitespace
        # (splitting on \s caused English words from nearby fields to bleed in)
        parts = re.split(r'[；;，,、]+', raw)
        # Keep only tokens that look like Chinese personal names (2-5 Chinese chars)
        # This filters out addresses, org names, and stray English text
        cn_only = [
            n.strip() for n in parts
            if 2 <= sum(1 for c in n if '\u4e00' <= c <= '\u9fff') <= 5
            and len(n.strip()) <= 8
        ]
        if cn_only:
            raw_names = cn_only
        else:
            # Fallback: accept any token of reasonable length (mixed-language patent)
            raw_names = [n.strip() for n in parts if 2 <= len(n.strip()) <= 15]

    # Fallback: English format
    if not raw_names:
        m = PATENT_INVENTOR_EN_RE.search(text)
        if m:
            raw = m.group(1).strip()
            parts = re.split(r'[;,]+', raw)
            raw_names = [n.strip() for n in parts if n.strip() and len(n.strip()) >= 2]

    if not raw_names:
        return []

    return _dedup_cn_en_names(raw_names)


def _dedup_cn_en_names(names: list[str]) -> list[str]:
    """
    Remove English transliterations that are the same person as a Chinese name
    already in the list.

    Example input:  ['张三', 'Zhang San', '李四', 'Li Si']
    Example output: ['张三', '李四']

    Strategy:
    1. Separate into Chinese names and non-Chinese (English/pinyin) names.
    2. For each English name, check via pinyin whether it matches any Chinese name.
    3. If all English names can be matched to Chinese names → return only Chinese names.
    4. If counts are equal and no pinyin lib available → return Chinese names only.
    5. Otherwise keep everything (can't safely deduplicate).
    """
    def is_chinese_name(s: str) -> bool:
        return any('\u4e00' <= c <= '\u9fff' for c in s)

    cn_names = [n for n in names if is_chinese_name(n)]
    en_names = [n for n in names if not is_chinese_name(n)]

    # No mixing → nothing to deduplicate
    if not cn_names or not en_names:
        return names

    # Try pinyin-based matching
    try:
        from pypinyin import lazy_pinyin

        def _pinyin_match(cn: str, en: str) -> bool:
            cn_chars = [c for c in cn if '\u4e00' <= c <= '\u9fff']
            if not (2 <= len(cn_chars) <= 5):
                return False
            pinyin = [p.lower() for p in lazy_pinyin(cn)]
            en_parts = [t.strip('.,') for t in re.split(r'[\s\-]+', en.lower()) if t.strip('.,')]
            if not pinyin or not en_parts:
                return False
            def parts_match(py, ep):
                if len(py) != len(ep):
                    return False
                for p, e in zip(py, ep):
                    if e == p or (len(e) == 1 and p.startswith(e)):
                        continue
                    return False
                return True
            return parts_match(pinyin, en_parts) or parts_match(list(reversed(pinyin)), en_parts)

        matched_en = set()
        for en in en_names:
            for cn in cn_names:
                if _pinyin_match(cn, en):
                    matched_en.add(en)
                    break

        # All English names are transliterations of Chinese names → drop English
        if matched_en == set(en_names):
            return cn_names

        # Partial match: keep unmatched English names, drop matched ones
        kept_en = [n for n in en_names if n not in matched_en]
        return cn_names + kept_en

    except ImportError:
        pass

    # No pypinyin: if counts are equal, they're almost certainly the same people
    # Keep Chinese names (more canonical for CN patents)
    if len(cn_names) == len(en_names):
        return cn_names

    # Unequal counts and no pinyin lib → return all to avoid losing data
    return names


def _extract_journal(text: str) -> Optional[str]:
    search_area = text[:2000]
    lines = [l.strip() for l in search_area.split("\n") if l.strip()]

    # Step 1: scan first ~10 lines for a Chinese journal name
    for line in lines[:10]:
        if not line or len(line) < 4:
            continue
        if re.fullmatch(r'[\d\s年月日\-/]+', line):
            continue

        # Lines with Vol/Issue markers: try to extract embedded Chinese journal name
        if _CN_JOURNAL_VOL_RE.search(line):
            cn_name = _extract_cn_journal_from_header(line)
            if cn_name:
                return cn_name
            continue

        cn_chars = sum(1 for c in line if '\u4e00' <= c <= '\u9fff')
        # Short mostly-Chinese line → standalone Chinese journal name
        if cn_chars >= 4 and cn_chars / len(line) > 0.6 and len(line) <= 40:
            return line

        # Lines with English journal keywords: extract just the journal name
        m = re.search(
            r'((?:Journal|Transactions|Letters|Review|Bulletin|Proceedings)\s+of\s+\S[^\n,;]{3,60})',
            line, re.IGNORECASE
        )
        if m:
            return m.group(1).strip()

    # Step 2: broader English patterns in first 2000 chars
    patterns = [
        r'((?:Journal of|Proceedings of|Conference on|IEEE [A-Z][A-Z\s]+?|ACM [A-Z][A-Z\s]+?|Transactions on [A-Z][^,.\n]{3,60}))(?:,|\s+VOL|\s+Vol|\s*\d)',
        r'(?:Journal of|Proceedings of|Conference on|Transactions on)\s+[A-Z][^,.\n]{5,80}',
        r'(?:Published in|In:)\s+([^\n]{5,100})',
    ]
    for pat in patterns:
        m = re.search(pat, search_area, re.IGNORECASE)
        if m:
            result = (m.group(1) if m.lastindex else m.group()).strip()
            return result[:200]
    return None
