"""
AI-powered PDF metadata extraction using DeepSeek API (OpenAI-compatible).
Used as the primary parser when DEEPSEEK_API_KEY is set; regex parser is the fallback.

Paper flow:
  1. Extract first-page text → call DeepSeek for all fields
  2. If funding empty → retry with last 1-2 pages (acknowledgement section)

Patent flow:
  1. Extract first ~3 pages of certificate → call DeepSeek for all patent fields

OCR:
  If use_ocr=True, run RapidOCR (ONNX-based, lightweight) on each page image.
  This is opt-in and must be explicitly requested (scanned documents only).
"""
import os
import re
import json
import logging
from pathlib import Path
from typing import Optional

import httpx
import fitz  # PyMuPDF

logger = logging.getLogger(__name__)

TIMEOUT = 90.0


def _api_key() -> Optional[str]:
    return os.environ.get("DEEPSEEK_API_KEY") or None

def _base_url() -> str:
    return os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")

def _model() -> str:
    return os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")


# ---------------------------------------------------------------------------
# Page text extraction (with optional OCR)
# ---------------------------------------------------------------------------

# Module-level RapidOCR instance (lazy-initialized, shared across requests)
_ocr_engine = None


def _get_ocr_engine():
    """Return the shared RapidOCR instance, initializing it on first call."""
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine = RapidOCR()
    return _ocr_engine


def _ocr_page(page, engine=None) -> str:
    """Render a PDF page as a 150-DPI image and run RapidOCR on it."""
    try:
        import numpy as np
        if engine is None:
            engine = _get_ocr_engine()
        mat = page.get_pixmap(dpi=150)
        img = np.frombuffer(mat.samples, dtype=np.uint8).reshape(mat.height, mat.width, mat.n)
        if mat.n == 4:
            img = img[:, :, :3]  # RGBA → RGB
        result, _ = engine(img)
        if not result:
            return ""
        # result: [[box, text, score], ...]
        return "\n".join(text for _, text, score in result if score >= 0.5)
    except ImportError:
        logger.warning("rapidocr-onnxruntime not installed; skipping OCR for this page")
        return ""
    except Exception as e:
        logger.warning("OCR error on page: %s", e)
        return ""


def get_page_texts(file_path: str | Path, use_ocr: bool = False) -> list[str]:
    """Return a list of text strings, one per page.

    When use_ocr=True, ALL pages are rendered as images and processed through
    RapidOCR regardless of whether the PDF has an embedded text layer.  This
    is the correct mode for scanned documents (e.g., patent certificates)
    where get_text() may return partial or empty content.

    When use_ocr=False (default), text is extracted via PyMuPDF's get_text().
    """
    doc = fitz.open(str(file_path))
    texts = []

    engine = None
    if use_ocr:
        try:
            engine = _get_ocr_engine()
        except ImportError:
            logger.warning("rapidocr-onnxruntime not installed; falling back to text extraction")
            use_ocr = False

    n = len(doc)
    for i in range(n):
        if use_ocr and engine is not None:
            logger.debug("OCR page %d/%d", i + 1, n)
            text = _ocr_page(doc[i], engine)
        else:
            text = doc[i].get_text().strip()
        texts.append(text)

    doc.close()
    return texts


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

_LANG_RULE = (
    "语言规则：若文献含中文内容，所有文本字段优先使用中文原文；仅当文献为纯英文时才使用英文。"
)

_PAPER_SYSTEM = (
    "你是学术文献元数据提取专家。从给定PDF文本中精确提取元数据，严格按JSON返回，不输出任何说明。\n"
    + _LANG_RULE + "\n"
    "JSON字段：\n"
    '  "title"              : 论文完整标题（字符串）\n'
    '  "authors"            : 作者姓名列表（数组，按原文顺序）\n'
    '  "corresponding_author": 通讯作者姓名（字符串或null）\n'
    '  "abstract"           : 摘要正文（字符串或null）\n'
    '  "year"               : 发表年份（整数或null）\n'
    '  "pub_date"           : 发表日期，优先从"Date of Publication""Published""出版时间""本期出版"等字样提取，尽量精确到日，格式 YYYY-MM-DD 或 YYYY-MM 或 YYYY（字符串或null）\n'
    '  "journal"            : 期刊/会议名称（字符串或null）\n'
    '  "volume"             : 卷号（字符串或null，如 "12"）\n'
    '  "issue"              : 期号（字符串或null，如 "3"）\n'
    '  "pages"              : 页码范围（字符串或null，如 "123-135"）\n'
    '  "article_number"     : 文章编码/文章号（字符串或null，如 "e2301234"；无期卷页码时填此项）\n'
    '  "doi"                : DOI（字符串，如 10.xxxx/xxxx，或null）\n'
    '  "keywords"           : 关键词（逗号分隔字符串或null）\n'
    '  "funding"            : 基金资助列表，每项含 funder（字符串）和 award_numbers（字符串数组）'
)

_PATENT_SYSTEM = (
    "你是专利文献元数据提取专家。从给定专利文本中精确提取字段，严格按JSON返回，不输出任何说明。\n"
    + _LANG_RULE + "\n"
    "JSON字段：\n"
    '  "title"             : 发明名称（字符串）\n'
    '  "inventors"         : 发明人列表（数组）\n'
    '  "applicant"         : 申请人/专利权人（字符串或null）\n'
    '  "patent_number"     : 授权专利号（如 ZL202110000001.X，或null）\n'
    '  "publication_number": 公开号（如 CN112345678A，或null）\n'
    '  "filing_date"       : 申请日期（字符串或null）\n'
    '  "grant_date"        : 授权日期（字符串或null）\n'
    '  "publication_date"  : 公开日期（字符串或null）\n'
    '  "certificate_number": 证书号（字符串或null）\n'
    '  "year"              : 授权年份（整数或null）'
)

_FUNDING_SYSTEM = (
    "你是学术文献基金资助信息提取专家。从给定文本中提取所有基金资助信息，严格按JSON返回，不输出说明。\n"
    '返回格式：{"funding": [{"funder": "基金名称", "award_numbers": ["编号1"]}]}\n'
    '如无基金信息，返回 {"funding": []}'
)


# ---------------------------------------------------------------------------
# Main public API
# ---------------------------------------------------------------------------

async def extract_metadata_with_ai(
    file_path: str | Path,
    doc_type: str = "paper",
    use_ocr: bool = False,
    progress_cb=None,   # async callable(msg: str) | None
) -> Optional[dict]:
    """
    Extract PDF metadata via DeepSeek.
    Returns None when no API key is configured or on unrecoverable error.
    progress_cb: async function called with status strings during processing.
    """
    if not _api_key():
        return None

    async def _emit(msg: str):
        if progress_cb:
            try:
                await progress_cb(msg)
            except Exception:
                pass

    try:
        if use_ocr:
            await _emit("OCR识别中（将PDF转为图像逐页识别，早期扫描件请耐心等待）...")
        else:
            await _emit("正在读取PDF文本...")
        # get_page_texts with OCR is CPU-intensive; run in thread to avoid blocking the event loop
        import asyncio
        loop = asyncio.get_event_loop()
        page_texts = await loop.run_in_executor(
            None, lambda: get_page_texts(file_path, use_ocr=use_ocr)
        )
    except Exception as e:
        logger.error("PDF read error: %s", e)
        return None

    if doc_type == "patent":
        await _emit("AI解析专利证书...")
        return await _extract_patent(page_texts, _emit)
    await _emit("AI解析论文信息（第一页）...")
    return await _extract_paper(page_texts, _emit)


# ---------------------------------------------------------------------------
# Paper extraction
# ---------------------------------------------------------------------------

async def _extract_paper(page_texts: list[str], emit=None) -> Optional[dict]:
    first = page_texts[0][:8000] if page_texts else ""
    if not first.strip():
        return None

    try:
        raw = await _call_deepseek(
            _PAPER_SYSTEM,
            f"以下是论文第一页文本，请提取元数据：\n\n{first}",
        )
    except Exception as e:
        logger.error("DeepSeek paper extraction failed: %s", e)
        return None

    # If funding empty, try last 1-2 pages
    if not raw.get("funding") and len(page_texts) > 1:
        if emit:
            await emit("第一页未含基金信息，正在查询末尾页...")
        last_text = "\n\n".join(t for t in page_texts[-2:] if t.strip())[:6000]
        if last_text:
            try:
                fund_raw = await _call_deepseek(
                    _FUNDING_SYSTEM,
                    f"以下是论文末尾页面文本，请提取基金资助信息：\n\n{last_text}",
                )
                if fund_raw.get("funding"):
                    raw["funding"] = fund_raw["funding"]
            except Exception as e:
                logger.warning("Funding supplement call failed: %s", e)

    return _normalize_paper(raw)


# ---------------------------------------------------------------------------
# Patent extraction
# ---------------------------------------------------------------------------

async def _extract_patent(page_texts: list[str], emit=None) -> Optional[dict]:
    # Use all pages (OCR scanned certificates may span more than 3 pages); 8000-char cap controls AI input
    text = "\n\n".join(t for t in page_texts if t.strip())[:8000]
    if not text:
        return None

    try:
        raw = await _call_deepseek(
            _PATENT_SYSTEM,
            f"以下是专利证书文本，请提取元数据：\n\n{text}",
        )
    except Exception as e:
        logger.error("DeepSeek patent extraction failed: %s", e)
        return None

    return _normalize_patent(raw)


# ---------------------------------------------------------------------------
# DeepSeek HTTP call
# ---------------------------------------------------------------------------

async def _call_deepseek(system: str, user: str) -> dict:
    headers = {
        "Authorization": f"Bearer {_api_key()}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": _model(),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.1,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(f"{_base_url()}/chat/completions", headers=headers, json=payload)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        return json.loads(content)


# ---------------------------------------------------------------------------
# Normalizers
# ---------------------------------------------------------------------------

def _normalize_paper(d: dict) -> dict:
    return {
        "title": _s(d.get("title")),
        "authors": _ls(d.get("authors")),
        "corresponding_author": _s(d.get("corresponding_author")),
        "abstract": _s(d.get("abstract")),
        "year": _i(d.get("year")),
        "pub_date": _s(d.get("pub_date")),
        "journal": _s(d.get("journal")),
        "volume": _s(d.get("volume")),
        "issue": _s(d.get("issue")),
        "pages": _s(d.get("pages")),
        "article_number": _s(d.get("article_number")),
        "doi": _doi(d.get("doi")),
        "keywords": _s(d.get("keywords")),
        "funding": _funding(d.get("funding")),
        # Patent fields — empty for papers
        "inventors": [],
        "patent_number": None,
        "publication_number": None,
        "patent_office": None,
        "grant_date": None,
        "filing_date": None,
        "assignee": None,
        "publication_date": None,
        "certificate_number": None,
    }


def _normalize_patent(d: dict) -> dict:
    pn = _s(d.get("patent_number"))
    pub = _s(d.get("publication_number"))
    return {
        "title": _s(d.get("title")),
        "inventors": _ls(d.get("inventors")),
        "authors": _ls(d.get("inventors")),   # inventors stored as authors
        "assignee": _s(d.get("applicant")),
        "patent_number": pn,
        "publication_number": pub,
        "filing_date": _s(d.get("filing_date")),
        "grant_date": _s(d.get("grant_date")),
        "publication_date": _s(d.get("publication_date")),
        "certificate_number": _s(d.get("certificate_number")),
        "year": _i(d.get("year")),
        "patent_office": _detect_office(pn, pub),
        # Paper fields — empty for patents
        "abstract": None,
        "journal": None,
        "doi": None,
        "funding": [],
        "corresponding_author": None,
        "keywords": None,
    }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _s(v) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _i(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _ls(v) -> list[str]:
    if not v:
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v if x and str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [v.strip()]
    return []


def _doi(v) -> Optional[str]:
    if not v:
        return None
    m = re.search(r'10\.\d{4,9}/[-._;()/:a-zA-Z0-9]+', str(v))
    if m:
        doi = m.group()
        return re.sub(r'[.,;)\]]+$', '', doi)
    return None


def _funding(v) -> list[dict]:
    if not v or not isinstance(v, list):
        return []
    result = []
    for item in v:
        if not isinstance(item, dict):
            continue
        funder = str(item.get("funder") or "").strip()
        nums = item.get("award_numbers") or []
        if isinstance(nums, str):
            nums = [n.strip() for n in re.split(r'[,，;；]+', nums) if n.strip()]
        elif isinstance(nums, list):
            nums = [str(n).strip() for n in nums if n and str(n).strip()]
        if funder:
            if nums:
                # Each award number is a separate entry — no single fund bundles multiple numbers
                for num in nums:
                    result.append({"funder": funder, "award_numbers": [num]})
            else:
                result.append({"funder": funder, "award_numbers": []})
    return result


def _detect_office(patent_number: Optional[str], publication_number: Optional[str]) -> Optional[str]:
    num = (patent_number or publication_number or "").upper()
    if not num:
        return None
    if num.startswith("ZL") or num.startswith("CN"):
        return "CN"
    if num.startswith("US"):
        return "US"
    if num.startswith("EP"):
        return "EP"
    return "CN"


async def extract_metadata_from_text(
    text: str,
    doc_type: str = "paper",
) -> Optional[dict]:
    """
    Extract metadata from user-provided raw text via DeepSeek.
    Used by the "AI素材录入" feature where the user manually transcribes
    content from a scanned document and pastes it for AI parsing.
    """
    if not _api_key() or not text.strip():
        return None
    if doc_type == "patent":
        return await _extract_patent([text])
    return await _extract_paper([text])


async def extract_funding_from_pdf(file_path: str | Path) -> list[dict]:
    """
    Targeted funding extraction from a PDF, used as a fallback when the primary
    parse or API enrichment didn't find funding info.

    Reads the last 3 pages (where acknowledgements typically appear) and runs a
    focused DeepSeek call. Returns [] when no API key is set or nothing is found.
    """
    if not _api_key():
        return []
    try:
        page_texts = get_page_texts(file_path)
    except Exception as e:
        logger.warning("extract_funding_from_pdf: PDF read error: %s", e)
        return []

    if not page_texts:
        return []

    last_pages = page_texts[-3:] if len(page_texts) >= 3 else page_texts
    text = "\n\n---\n\n".join(t for t in last_pages if t.strip())[:7000]
    if not text:
        return []

    try:
        result = await _call_deepseek(
            _FUNDING_SYSTEM,
            f"以下是论文末尾页面文本，请提取所有基金资助信息：\n\n{text}",
        )
        return _funding(result.get("funding", []))
    except Exception as e:
        logger.warning("extract_funding_from_pdf: AI call failed: %s", e)
        return []
