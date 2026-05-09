"""
CRUD routes for achievements (papers, patents, awards).
"""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, FileResponse, StreamingResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, func, delete, cast
from sqlalchemy.types import String as SAString
from sqlalchemy.orm import selectinload
from sqlalchemy.exc import IntegrityError
from typing import Optional, Callable, Any
import asyncio
import hashlib
import io
import time
import difflib
import shutil
import os
import re
import uuid
import json
import logging
import zipfile
from pathlib import Path

from database import get_db, Achievement, Author, achievement_author, AchievementType, Journal, Fund, FundGrant, achievement_grant
from parsers.pdf_parser import extract_pdf_metadata
from parsers.ai_parser import extract_metadata_with_ai, extract_metadata_from_text
from parsers.name_utils import pinyin_name_match as _pinyin_name_match
from parsers.api_clients import (
    crossref_lookup_doi, crossref_search_title,
    datacite_lookup_doi, openalex_lookup_doi,
    doiorg_lookup_doi,
    s2_search_paper, s2_lookup_doi
)

logger = logging.getLogger(__name__)
router = APIRouter()
# Use absolute path relative to this file so it works regardless of cwd
UPLOAD_DIR = Path(__file__).parent.parent / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Upload progress (SSE) + task registry + AI parse semaphore
# ---------------------------------------------------------------------------
# upload_id -> asyncio.Queue of status strings; sentinel "__done__" closes stream
_upload_progress: dict[str, asyncio.Queue] = {}

# upload_id -> task metadata dict (status, msg, filename, achievement_id, ts)
_upload_tasks: dict[str, dict] = {}

# Limit concurrent AI PDF parsings to avoid memory/API overload
_AI_SEMAPHORE = asyncio.Semaphore(2)

# upload_id -> asyncio.Event (set when user resolves duplicate modal)
_dup_events: dict[str, asyncio.Event] = {}
# upload_id -> user choice: "skip" | "force_new"
_dup_choices: dict[str, str] = {}


def _task_put(task_id: str, filename: str) -> None:
    _upload_tasks[task_id] = {
        "id": task_id, "filename": filename,
        "status": "queued", "msg": "排队等待中...",
        "achievement_id": None, "ts": time.time(),
    }


def _task_update(task_id: str, **kw) -> None:
    if task_id in _upload_tasks:
        _upload_tasks[task_id].update(kw, ts=time.time())


def _prune_old_tasks() -> None:
    cutoff = time.time() - 600  # keep 10 min
    stale = [k for k, v in _upload_tasks.items()
             if v["status"] not in ("queued", "processing") and v["ts"] < cutoff]
    for k in stale:
        _upload_tasks.pop(k, None)


def _compute_file_hash(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def _title_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


async def _progress_emit(upload_id: Optional[str], msg: Any) -> None:
    if not upload_id:
        return
    q = _upload_progress.get(upload_id)
    if q:
        await q.put(msg)


async def _ask_user_dup(upload_id: str, dup_data: dict) -> str:
    """Send __dup__ via SSE and block until the frontend resolves it (max 10 min).
    Sends __ping__ every 60 s to keep the SSE connection alive during modal wait."""
    event = asyncio.Event()
    _dup_events[upload_id] = event
    _dup_choices[upload_id] = "skip"  # default on timeout
    await _progress_emit(upload_id, {"__dup__": dup_data})
    deadline = asyncio.get_event_loop().time() + 600
    while asyncio.get_event_loop().time() < deadline:
        remaining = deadline - asyncio.get_event_loop().time()
        try:
            await asyncio.wait_for(asyncio.shield(event.wait()), timeout=min(60, remaining))
            break
        except asyncio.TimeoutError:
            if event.is_set():
                break
            await _progress_emit(upload_id, "__ping__")
    choice = _dup_choices.pop(upload_id, "skip")
    _dup_events.pop(upload_id, None)
    return choice


@router.get("/api/upload-progress/{upload_id}")
async def upload_progress_sse(upload_id: str):
    """SSE endpoint for upload/parsing progress. Client subscribes before posting the file."""
    q: asyncio.Queue = asyncio.Queue()
    _upload_progress[upload_id] = q

    async def event_stream():
        # Signal the client that the queue is ready — it may now start the upload POST
        yield 'data: "__ready__"\n\n'
        try:
            while True:
                msg = await asyncio.wait_for(q.get(), timeout=180)
                yield f"data: {json.dumps(msg)}\n\n"
                if msg == "__done__":
                    break
        except asyncio.TimeoutError:
            yield "data: \"__timeout__\"\n\n"
        finally:
            _upload_progress.pop(upload_id, None)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/api/upload-tasks")
async def list_upload_tasks():
    """Return all tracked upload tasks and the count of active ones."""
    _prune_old_tasks()
    tasks = list(_upload_tasks.values())
    active = sum(1 for t in tasks if t["status"] in ("queued", "processing"))
    return {"tasks": tasks, "active": active}


@router.post("/api/achievements/resolve-dup/{upload_id}")
async def resolve_dup(upload_id: str, choice: str = Form(...)):
    """Frontend calls this after the user resolves a duplicate modal mid-upload."""
    event = _dup_events.get(upload_id)
    if not event:
        raise HTTPException(status_code=404, detail="任务不存在或已完成")
    _dup_choices[upload_id] = choice
    event.set()
    return {"ok": True}


def _safe_filename(filename: str) -> str:
    """Sanitize filename: strip path components, replace unsafe chars, limit length."""
    # Remove any directory components
    name = Path(filename).name
    # Replace non-ASCII and special chars with underscores
    name = re.sub(r'[^\w\-.]', '_', name, flags=re.UNICODE)
    # Limit length, preserve extension
    stem = Path(name).stem[:80]
    suffix = Path(name).suffix
    # Prepend UUID fragment to avoid collisions
    return f"{uuid.uuid4().hex[:8]}_{stem}{suffix}"


# ---------------------------------------------------------------------------
# List / Search
# ---------------------------------------------------------------------------

@router.get("/api/achievements")
async def list_achievements(
    q: Optional[str] = None,
    type: Optional[str] = None,
    year: Optional[int] = None,
    year_from: Optional[int] = None,   # 年份范围起始（含）
    year_to: Optional[int] = None,     # 年份范围结束（含）
    author_id: Optional[int] = None,
    author_q: Optional[str] = None,    # 按作者姓名/别名搜索（中英文均可）
    funding_q: Optional[str] = None,   # 专门按基金名/编号搜索
    verified: Optional[int] = None,
    limit: int = 50,                   # 0 = 不限（返回全部）
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Achievement).options(selectinload(Achievement.authors))

    if q:
        stmt = stmt.where(
            or_(
                Achievement.title.ilike(f"%{q}%"),
                Achievement.doi.ilike(f"%{q}%"),
                Achievement.patent_number.ilike(f"%{q}%"),
                Achievement.journal.ilike(f"%{q}%"),
                Achievement.keywords.ilike(f"%{q}%"),
                Achievement.funding.ilike(f"%{q}%"),   # 基金字段也参与全局搜索
            )
        )
    if funding_q:
        stmt = stmt.where(Achievement.funding.ilike(f"%{funding_q}%"))
    if type:
        stmt = stmt.where(Achievement.type == type)
    if year:
        stmt = stmt.where(Achievement.year == year)
    if year_from:
        stmt = stmt.where(Achievement.year >= year_from)
    if year_to:
        stmt = stmt.where(Achievement.year <= year_to)
    if verified is not None:
        stmt = stmt.where(Achievement.verified == verified)
    if author_id:
        stmt = stmt.join(Achievement.authors).where(Author.id == author_id)
    if author_q:
        matched_ids = set(
            (await db.execute(
                select(Author.id).where(
                    or_(
                        Author.name.ilike(f"%{author_q}%"),
                        Author.aliases.ilike(f"%{author_q}%"),
                    )
                )
            )).scalars().all()
        )
        # 拼音跨语言补充匹配：把所有未命中的作者再做一次中英文互转检查
        unmatched = (await db.execute(
            select(Author.id, Author.name).where(Author.id.notin_(matched_ids))
        )).all()
        for row in unmatched:
            if _pinyin_name_match(row.name, author_q):
                matched_ids.add(row.id)

        if not matched_ids:
            return {"total": 0, "items": [], "limit": limit, "offset": offset}
        stmt = stmt.where(
            Achievement.id.in_(
                select(achievement_author.c.achievement_id).where(
                    achievement_author.c.author_id.in_(matched_ids)
                )
            )
        )

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar()

    # COALESCE: prefer grant_date (patents) → pub_date → year-as-string for correct chronological DESC sort
    _sort_key = func.coalesce(
        Achievement.grant_date,
        Achievement.pub_date,
        cast(Achievement.year, SAString),
    )
    stmt = stmt.order_by(_sort_key.desc(), Achievement.id.desc())
    if limit > 0:
        stmt = stmt.limit(limit).offset(offset)
    else:
        stmt = stmt.offset(offset)  # limit=0 → return all
    result = await db.execute(stmt)
    items = result.scalars().all()

    # Batch-load ordered authors for all items in one query
    ordered_map = await _batch_ordered_authors(db, [a.id for a in items])

    return {
        "total": total,
        "items": [_serialize_achievement(a, ordered_map.get(a.id, [])) for a in items],
        "limit": limit,
        "offset": offset,
    }


@router.get("/api/achievements/{achievement_id}")
async def get_achievement(achievement_id: int, db: AsyncSession = Depends(get_db)):
    stmt = select(Achievement).where(Achievement.id == achievement_id)
    result = await db.execute(stmt)
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")
    ordered_authors = await _get_ordered_authors(db, achievement_id)
    return _serialize_achievement(a, ordered_authors)


# ---------------------------------------------------------------------------
# Create (manual form)
# ---------------------------------------------------------------------------

@router.post("/api/achievements")
async def create_achievement(
    type: str = Form("paper"),
    title: str = Form(...),
    year: Optional[int] = Form(None),
    doi: Optional[str] = Form(None),
    journal: Optional[str] = Form(None),
    volume: Optional[str] = Form(None),
    issue: Optional[str] = Form(None),
    pages: Optional[str] = Form(None),
    article_number: Optional[str] = Form(None),
    pub_date: Optional[str] = Form(None),
    publisher: Optional[str] = Form(None),
    abstract: Optional[str] = Form(None),
    keywords: Optional[str] = Form(None),
    patent_number: Optional[str] = Form(None),
    patent_office: Optional[str] = Form(None),
    filing_date: Optional[str] = Form(None),
    grant_date: Optional[str] = Form(None),
    assignee: Optional[str] = Form(None),
    award_org: Optional[str] = Form(None),
    award_level: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),
    author_names: Optional[str] = Form(None),  # semicolon-separated
    db: AsyncSession = Depends(get_db),
):
    a = Achievement(
        type=type, title=title, year=year, doi=doi or None,
        journal=journal, volume=volume, issue=issue, pages=pages,
        article_number=article_number, pub_date=pub_date,
        publisher=publisher, abstract=abstract, keywords=keywords,
        patent_number=patent_number, patent_office=patent_office,
        filing_date=filing_date, grant_date=grant_date, assignee=assignee,
        award_org=award_org, award_level=award_level, notes=notes,
        source="manual",
    )
    db.add(a)
    await db.flush()

    if author_names:
        names = [n.strip() for n in author_names.split(";") if n.strip()]
        await _add_authors_ordered(db, a, names)

    await db.commit()
    return {"id": a.id, "title": a.title}


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------

@router.put("/api/achievements/{achievement_id}")
async def update_achievement(
    achievement_id: int,
    data: dict,
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Achievement).where(Achievement.id == achievement_id)
    result = await db.execute(stmt)
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    allowed = {
        "type",
        "title", "year", "doi", "journal", "volume", "issue", "pages",
        "article_number", "pub_date",
        "publisher", "abstract", "keywords", "patent_number", "publication_number",
        "patent_office", "filing_date", "grant_date", "publication_date",
        "certificate_number", "assignee", "award_org",
        "award_level", "notes", "verified", "url",
    }
    # Validate type value
    if "type" in data and data["type"] not in ("paper", "patent", "award", "other"):
        data.pop("type")
    for k, v in data.items():
        if k in allowed:
            setattr(a, k, v)
    # Auto-derive year from pub_date when year ends up unset
    if a.year is None and a.pub_date:
        try:
            derived = int(str(a.pub_date)[:4])
            if 1900 <= derived <= 2100:
                a.year = derived
        except Exception:
            pass
    # funding is a list; serialize to JSON
    funding_list_for_sync = None
    if "funding" in data:
        funding_val = data["funding"]
        if isinstance(funding_val, list):
            a.funding = json.dumps(funding_val, ensure_ascii=False) if funding_val else None
            funding_list_for_sync = funding_val if funding_val else []
        elif isinstance(funding_val, str):
            a.funding = funding_val or None
    await db.commit()

    # Keep achievement_grant links in sync with the JSON
    if funding_list_for_sync is not None:
        try:
            await _sync_achievement_grants(db, achievement_id, funding_list_for_sync)
            await db.commit()
        except Exception as e:
            logger.warning("Grant sync failed: %s", e)

    return {"ok": True}


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

@router.delete("/api/achievements/{achievement_id}")
async def delete_achievement(achievement_id: int, db: AsyncSession = Depends(get_db)):
    stmt = select(Achievement).where(Achievement.id == achievement_id)
    result = await db.execute(stmt)
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    # Collect author IDs before unlinking (to check for orphans after)
    author_id_rows = (await db.execute(
        select(achievement_author.c.author_id)
        .where(achievement_author.c.achievement_id == achievement_id)
    )).scalars().all()

    # Remove association rows
    await db.execute(
        delete(achievement_author).where(achievement_author.c.achievement_id == achievement_id)
    )
    await db.delete(a)
    await db.commit()

    # Delete PDF file from disk
    _delete_pdf_file(a)

    # Clean up authors that no longer have any achievements
    await _cleanup_orphan_authors(db, list(author_id_rows))

    return {"ok": True}


# ---------------------------------------------------------------------------
# PDF Upload
# ---------------------------------------------------------------------------

@router.post("/api/achievements/upload-pdf")
async def upload_pdf(
    file: UploadFile = File(...),
    type: str = Form("paper"),
    use_ocr: int = Form(0),
    upload_id: Optional[str] = Form(None),
    force_new: int = Form(0),
):
    """Save file immediately and spawn background processing task. Returns right away."""
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="只支持PDF文件")

    safe_name = _safe_filename(file.filename)
    save_path = UPLOAD_DIR / safe_name
    try:
        with open(save_path, "wb") as f:
            shutil.copyfileobj(file.file, f)
    except Exception as e:
        logger.error("File save failed: %s", e)
        raise HTTPException(status_code=500, detail=f"文件保存失败: {e}")

    if upload_id:
        _task_put(upload_id, file.filename or "unknown.pdf")

    asyncio.create_task(_bg_process_upload(
        upload_id=upload_id,
        save_path=save_path,
        original_filename=file.filename or "unknown.pdf",
        doc_type=type,
        use_ocr=bool(use_ocr),
        force_new=bool(force_new),
    ))
    return {"status": "processing"}


async def _bg_process_upload(
    upload_id: Optional[str],
    save_path: Path,
    original_filename: str,
    doc_type: str,
    use_ocr: bool,
    force_new: bool,
):
    """All heavy work: hash check, OCR/AI parse, dup checks, DB write. Runs as asyncio task."""
    from database import AsyncSessionLocal

    async def _emit(msg: Any):
        if upload_id and isinstance(msg, str) and not msg.startswith("__"):
            _task_update(upload_id, status="processing", msg=msg)
        await _progress_emit(upload_id, msg)

    async def _finish(result: dict):
        if upload_id:
            status = ("done" if result.get("id") else
                      "duplicate" if result.get("duplicate") else "error")
            _task_update(upload_id, status=status, msg="完成",
                         achievement_id=result.get("id"))
        await _progress_emit(upload_id, {"__result__": result})
        await _progress_emit(upload_id, "__done__")

    try:
        async with AsyncSessionLocal() as db:
            # 1. Compute hash and check for exact-duplicate file
            pdf_hash = _compute_file_hash(save_path)
            if pdf_hash and not force_new:
                hash_dup = (await db.execute(
                    select(Achievement).where(Achievement.pdf_hash == pdf_hash)
                    .options(selectinload(Achievement.authors))
                )).scalar_one_or_none()
                if hash_dup:
                    dup_data = {
                        "duplicate": True, "duplicate_type": "hash",
                        "existing_id": hash_dup.id, "existing_title": hash_dup.title,
                        "similarity": 1.0,
                    }
                    choice = await _ask_user_dup(upload_id, dup_data) if upload_id else "skip"
                    if choice == "skip":
                        save_path.unlink(missing_ok=True)
                        if upload_id:
                            _task_update(upload_id, status="duplicate",
                                         msg="完全相同的文件已存在")
                        await _finish({**dup_data, "skipped": True})
                        return
                    else:
                        force_new = True

            # 2. Parse PDF: AI first, regex fallback
            meta = None
            await _emit("等待解析资源（队列中）...")
            async with _AI_SEMAPHORE:
                try:
                    await _emit("AI解析中...")
                    meta = await extract_metadata_with_ai(
                        save_path, doc_type=doc_type, use_ocr=use_ocr,
                        progress_cb=_emit,
                    )
                except Exception as e:
                    logger.warning("AI parser error, falling back to regex: %s", e)
                    await _emit("AI解析失败，切换正则解析...")

                if not meta:
                    await _emit("正则解析中...")
                    try:
                        meta = extract_pdf_metadata(save_path)
                    except Exception as e:
                        logger.error("PDF parse failed: %s", e)
                        meta = {}

            if not meta:
                meta = {}
            for k in ("title", "doi", "year", "pub_date", "abstract", "journal",
                      "volume", "issue", "pages", "article_number",
                      "patent_number", "patent_office"):
                meta.setdefault(k, None)
            meta.setdefault("authors", [])

            # 3. DOI duplicate check
            extracted_doi = meta.get("doi")
            if extracted_doi and not force_new:
                existing = (await db.execute(
                    select(Achievement).where(Achievement.doi == extracted_doi)
                    .options(selectinload(Achievement.authors))
                )).scalar_one_or_none()
                if existing:
                    dup_data = {
                        "duplicate": True, "duplicate_type": "doi",
                        "existing_id": existing.id, "existing_title": existing.title,
                        "similarity": 1.0,
                    }
                    choice = await _ask_user_dup(upload_id, dup_data) if upload_id else "skip"
                    if choice == "skip":
                        save_path.unlink(missing_ok=True)
                        if upload_id:
                            _task_update(upload_id, status="duplicate",
                                         msg="相同DOI的记录已存在")
                        await _finish({**dup_data, "skipped": True})
                        return
                    else:
                        force_new = True

            # 4. Title similarity duplicate check (only when no DOI)
            extracted_title = meta.get("title")
            if extracted_title and not extracted_doi and not force_new:
                prefix = extracted_title[:25]
                cands = (await db.execute(
                    select(Achievement).where(Achievement.title.ilike(f"%{prefix}%")).limit(50)
                )).scalars().all()
                best_score = 0.0
                best_match = None
                for cand in cands:
                    score = _title_similarity(extracted_title, cand.title or "")
                    if score > best_score:
                        best_score = score
                        best_match = cand
                if best_match and best_score >= 0.88:
                    dup_data = {
                        "duplicate": True, "duplicate_type": "title",
                        "existing_id": best_match.id, "existing_title": best_match.title,
                        "similarity": round(best_score, 3),
                    }
                    choice = await _ask_user_dup(upload_id, dup_data) if upload_id else "skip"
                    if choice == "skip":
                        save_path.unlink(missing_ok=True)
                        if upload_id:
                            _task_update(upload_id, status="duplicate",
                                         msg=f"相似标题已存在（{best_score:.0%}）")
                        await _finish({**dup_data, "skipped": True})
                        return
                    else:
                        force_new = True

            # 5. Build and save the achievement record
            if doc_type == "patent":
                authors = meta.get("inventors") or meta.get("authors") or []
            else:
                authors = meta.get("authors") or []
            raw_journal = meta.get("journal")
            journal = await _normalize_journal_name(db, raw_journal) if raw_journal else None
            pdf_funding = meta.get("funding") or []

            insert_doi = extracted_doi
            if force_new and extracted_doi:
                doi_conflict = (await db.execute(
                    select(Achievement.id).where(Achievement.doi == extracted_doi)
                )).scalar_one_or_none()
                if doi_conflict:
                    insert_doi = None

            a = Achievement(
                type=doc_type,
                title=meta.get("title") or original_filename,
                year=meta.get("year"),
                pub_date=meta.get("pub_date"),
                doi=insert_doi,
                journal=journal,
                volume=meta.get("volume"),
                issue=meta.get("issue"),
                pages=meta.get("pages"),
                article_number=meta.get("article_number"),
                abstract=meta.get("abstract"),
                patent_number=meta.get("patent_number"),
                publication_number=meta.get("publication_number"),
                patent_office=meta.get("patent_office"),
                filing_date=meta.get("filing_date"),
                grant_date=meta.get("grant_date"),
                publication_date=meta.get("publication_date"),
                certificate_number=meta.get("certificate_number"),
                assignee=meta.get("assignee"),
                pdf_filename=original_filename,
                pdf_path=save_path.name,
                pdf_hash=pdf_hash,
                source="pdf",
                verified=0,
                funding=json.dumps(pdf_funding, ensure_ascii=False) if pdf_funding else None,
            )
            db.add(a)
            try:
                await db.flush()
            except IntegrityError:
                await db.rollback()
                existing = (await db.execute(
                    select(Achievement).where(Achievement.doi == extracted_doi)
                )).scalar_one_or_none()
                if existing:
                    if upload_id:
                        _task_update(upload_id, status="duplicate", msg="DOI唯一约束冲突")
                    await _finish({
                        "duplicate": True, "duplicate_type": "doi",
                        "existing_id": existing.id, "existing_title": existing.title,
                        "similarity": 1.0, "skipped": True,
                    })
                    return
                await _finish({"error": "记录已存在（唯一约束冲突）"})
                return

            corresponding = meta.get("corresponding_author")
            try:
                await _add_authors_ordered(db, a, authors, corresponding_name=corresponding)
            except Exception as e:
                logger.warning("Author insert failed: %s", e)

            await _emit("正在保存数据库...")
            await db.commit()
            achievement_id = a.id

            if upload_id:
                _task_update(upload_id, status="done", msg="上传完成",
                             achievement_id=achievement_id)

            if pdf_funding:
                try:
                    await _sync_achievement_grants(db, achievement_id, pdf_funding)
                    await db.commit()
                except Exception as e:
                    logger.warning("Grant sync failed: %s", e)

            enriching = bool(insert_doi or (doc_type != "patent" and meta.get("title")))
            if enriching:
                asyncio.create_task(
                    _enrich_after_upload(achievement_id, insert_doi, meta.get("title"), doc_type)
                )
                await _emit("数据已保存，后台补全元数据中...")
            else:
                await _emit("保存完成")

            await _finish({
                "id": achievement_id,
                "title": a.title,
                "doi": a.doi,
                "authors": authors,
                "year": a.year,
                "enriched": False,
                "enriching": enriching,
                "duplicate": False,
            })

    except Exception as e:
        logger.error("Background upload processing failed: %s", e, exc_info=True)
        if upload_id:
            _task_update(upload_id, status="error", msg=str(e)[:100])
        await _progress_emit(upload_id, {"__result__": {"error": str(e)[:200]}})
        await _progress_emit(upload_id, "__done__")


async def _enrich_after_upload(achievement_id: int, doi: Optional[str], title: Optional[str], type: str):
    """後台任務：上傳完成後從外部 API 補全元數據；API 無基金時用 AI 兜底提取。"""
    from database import AsyncSessionLocal
    from parsers.ai_parser import extract_funding_from_pdf
    async with AsyncSessionLocal() as db:
        try:
            stmt = select(Achievement).where(Achievement.id == achievement_id).options(
                selectinload(Achievement.authors)
            )
            a = (await db.execute(stmt)).scalar_one_or_none()
            if not a:
                return

            enriched = None
            doi_hit = False
            if doi:
                # 1) CrossRef — 英文/西方期刊首选
                enriched = await crossref_lookup_doi(doi)
                # 2) DataCite — 中文期刊/高校 DOI 通常注册在这里
                if not enriched:
                    enriched = await datacite_lookup_doi(doi)
                # 3) OpenAlex — 开放学术图谱，中英文覆盖都较好
                if not enriched:
                    enriched = await openalex_lookup_doi(doi)
                # 4) doi.org 内容协商 — 万能尼底，覆盖所有注册机构（CNKI等）
                if not enriched:
                    enriched = await doiorg_lookup_doi(doi)
                if enriched:
                    doi_hit = True

            changed = False

            if enriched:
                changed = True
                # DOI命中时覆盖书目字段（含 pub_date）；无DOI时仅补全空字段
                overwrite_fields = (
                    {"title", "volume", "issue", "pages", "year", "journal", "pub_date"}
                    if doi_hit else set()
                )
                field_map = {
                    "title": "title", "year": "year", "journal": "journal",
                    "volume": "volume", "issue": "issue", "pages": "pages",
                    "publisher": "publisher", "abstract": "abstract", "url": "url",
                    "pub_date": "pub_date",
                }
                for api_key, db_key in field_map.items():
                    val = enriched.get(api_key)
                    if not val:
                        continue
                    if db_key in overwrite_fields or not getattr(a, db_key):
                        setattr(a, db_key, val)

                # 规范化期刊名
                if enriched.get("journal"):
                    if doi_hit or not a.journal:
                        a.journal = await _normalize_journal_name(db, enriched["journal"])

                # 作者策略：已有中文作者保留；无中文作者或无作者时覆盖/补全
                if enriched.get("authors"):
                    current_has_cn = any(
                        any('\u4e00' <= c <= '\u9fff' for c in auth.name)
                        for auth in a.authors
                    )
                    if doi_hit and not current_has_cn:
                        from sqlalchemy import delete as sa_delete
                        from database import achievement_author as _aa
                        await db.execute(sa_delete(_aa).where(_aa.c.achievement_id == a.id))
                        await db.flush()
                        await _add_authors_ordered(db, a, enriched["authors"])
                    elif not a.authors:
                        await _add_authors_ordered(db, a, enriched["authors"])

                # 合并基金
                if enriched.get("funding"):
                    existing_funding = []
                    if a.funding:
                        try:
                            existing_funding = json.loads(a.funding)
                        except Exception:
                            pass
                    merged = _merge_funding(enriched["funding"], existing_funding)
                    if merged:
                        a.funding = json.dumps(merged, ensure_ascii=False)

                a.source = f"pdf+{enriched.get('source', 'api')}"
                a.verified = 1

            # AI尼底：API 未能获取基金信息，且有 PDF 时，专项提取基金
            if not a.funding and a.pdf_path and type != "patent":
                pdf_file = UPLOAD_DIR / a.pdf_path
                if pdf_file.exists():
                    ai_funding = await extract_funding_from_pdf(pdf_file)
                    if ai_funding:
                        a.funding = json.dumps(ai_funding, ensure_ascii=False)
                        changed = True
                        if not enriched:
                            a.source = (a.source + "+ai") if a.source else "pdf+ai"

            if changed:
                await db.commit()
                logger.info("Background enrich done for achievement %d", achievement_id)
        except Exception as e:
            logger.warning("Background enrich failed for %d: %s", achievement_id, e)

# ---------------------------------------------------------------------------
# API Enrichment / Verification
# ---------------------------------------------------------------------------

@router.get("/api/achievements/{achievement_id}/enrich-preview")
async def enrich_preview(achievement_id: int, db: AsyncSession = Depends(get_db)):
    """Query external APIs and return data for user review without applying changes."""
    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    if not a.doi:
        return {"ok": False, "message": "该成果没有 DOI，无法查询外部 API"}

    enriched = None
    for lookup in (crossref_lookup_doi, datacite_lookup_doi, openalex_lookup_doi, doiorg_lookup_doi):
        enriched = await lookup(a.doi)
        if enriched:
            break

    if not enriched:
        return {"ok": False, "message": "四个数据源（CrossRef / DataCite / OpenAlex / doi.org）均未找到该 DOI"}

    return {"ok": True, "data": enriched, "source": enriched.get("source")}


@router.post("/api/achievements/{achievement_id}/enrich")
async def enrich_achievement(achievement_id: int, db: AsyncSession = Depends(get_db)):
    """Enrich an achievement's metadata via external APIs."""
    stmt = select(Achievement).where(Achievement.id == achievement_id).options(
        selectinload(Achievement.authors)
    )
    result = await db.execute(stmt)
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    enriched = None

    if a.doi:
        # 1) CrossRef — 英文/西方期刊
        enriched = await crossref_lookup_doi(a.doi)
        # 2) DataCite — 中文期刊/高校 DOI
        if not enriched:
            enriched = await datacite_lookup_doi(a.doi)
        # 3) OpenAlex — 中英文广覆盖
        if not enriched:
            enriched = await openalex_lookup_doi(a.doi)
        # 4) doi.org 内容协商 — 万能兜底，覆盖所有注册机构（CNKI等）
        if not enriched:
            enriched = await doiorg_lookup_doi(a.doi)

    if not enriched:
        return {"ok": False, "message": "四个数据源（CrossRef / DataCite / OpenAlex / doi.org）均未找到该 DOI"}

    # DOI 是权威来源，title 直接覆盖（PDF 提取的标题可能含作者名等杂质）
    # 其余字段仅补全空值
    changed = {}
    doi_overwrite = {"title"}
    field_map = {
        "title": "title", "year": "year", "journal": "journal",
        "volume": "volume", "issue": "issue", "pages": "pages",
        "publisher": "publisher", "abstract": "abstract", "url": "url",
        "doi": "doi", "pub_date": "pub_date",
    }
    for api_key, db_key in field_map.items():
        new_val = enriched.get(api_key)
        if new_val and (db_key in doi_overwrite or not getattr(a, db_key)):
            setattr(a, db_key, new_val)
            changed[db_key] = new_val

    # 作者：有 DOI 时权威覆盖（包括已有中文作者的情况）；无 DOI 时仅补全
    if enriched.get("authors"):
        current_has_cn = any(
            any('\u4e00' <= c <= '\u9fff' for c in auth.name)
            for auth in a.authors
        )
        # 若来源是 CNKI/doi.org 等有中文作者的，直接覆盖；若来源是 CrossRef（英文名），
        # 且已有中文作者则保留
        enriched_has_cn = any(
            any('\u4e00' <= c <= '\u9fff' for c in n)
            for n in enriched["authors"]
        )
        should_overwrite = enriched_has_cn or not current_has_cn
        if should_overwrite:
            from sqlalchemy import delete as sa_delete
            from database import achievement_author as _aa
            await db.execute(sa_delete(_aa).where(_aa.c.achievement_id == a.id))
            await db.flush()
            await _add_authors_ordered(db, a, enriched["authors"])
            changed["authors"] = enriched["authors"]

    # Merge funding from CrossRef with existing funding
    if enriched.get("funding"):
        existing_funding = []
        if a.funding:
            try:
                existing_funding = json.loads(a.funding)
            except Exception:
                pass
        merged = _merge_funding(enriched["funding"], existing_funding)
        if merged:
            a.funding = json.dumps(merged, ensure_ascii=False)
            changed["funding"] = merged

    # AI兜底：API 未能获取基金信息，且有 PDF 时，专项提取基金
    if not a.funding and a.pdf_path and a.type != "patent":
        from parsers.ai_parser import extract_funding_from_pdf
        pdf_file = UPLOAD_DIR / a.pdf_path
        if pdf_file.exists():
            ai_funding = await extract_funding_from_pdf(pdf_file)
            if ai_funding:
                a.funding = json.dumps(ai_funding, ensure_ascii=False)
                changed["funding"] = ai_funding

    a.verified = 1
    await db.commit()
    return {"ok": True, "changed": changed, "source": enriched.get("source")}


@router.post("/api/achievements/{achievement_id}/export-citation")
async def export_citation(
    achievement_id: int,
    data: dict,
    db: AsyncSession = Depends(get_db),
):
    """Generate a formatted citation string. Body: {format, sample}"""
    fmt = (data.get("format") or "gbt7714").lower()
    sample = data.get("sample") or ""

    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    ordered_authors = await _get_ordered_authors(db, achievement_id)

    if fmt == "gbt7714":
        return {"citation": _cite_gbt7714(a, ordered_authors), "format": "GB/T 7714-2015"}
    elif fmt == "apa":
        return {"citation": _cite_apa(a, ordered_authors), "format": "APA 7th Edition"}
    elif fmt == "ieee":
        return {"citation": _cite_ieee(a, ordered_authors), "format": "IEEE"}
    elif fmt == "ai":
        citation, err = await _cite_ai(a, ordered_authors, sample)
        if err:
            raise HTTPException(status_code=503, detail=err)
        return {"citation": citation, "format": "AI自定义"}
    else:
        raise HTTPException(status_code=400, detail=f"未知格式: {fmt}")


@router.post("/api/achievements/{achievement_id}/ai-parse")
async def ai_parse_achievement(achievement_id: int, db: AsyncSession = Depends(get_db)):
    """Re-parse the achievement's PDF with AI and return extracted metadata for user review."""
    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    if not a.pdf_path:
        return {"ok": False, "message": "该成果没有关联PDF文件"}

    pdf_file = UPLOAD_DIR / a.pdf_path
    if not pdf_file.exists():
        return {"ok": False, "message": "PDF文件不存在"}

    import os
    if not os.environ.get("DEEPSEEK_API_KEY"):
        return {"ok": False, "message": "未配置 DEEPSEEK_API_KEY，请在 .env 文件中填写"}

    try:
        meta = await extract_metadata_with_ai(pdf_file, doc_type=a.type or "paper")
    except Exception as e:
        return {"ok": False, "message": f"AI解析出错: {e}"}

    if not meta:
        return {"ok": False, "message": "AI解析未返回结果"}

    return {"ok": True, "meta": meta}


@router.post("/api/achievements/{achievement_id}/ai-parse-text")
async def ai_parse_text(achievement_id: int, data: dict, db: AsyncSession = Depends(get_db)):
    """Parse user-supplied raw text with AI and return extracted metadata for review."""
    text = (data.get("text") or "").strip()
    if not text:
        return {"ok": False, "message": "请提供文本内容"}

    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    if not os.environ.get("DEEPSEEK_API_KEY"):
        return {"ok": False, "message": "未配置 DEEPSEEK_API_KEY，请在 .env 文件中填写"}

    try:
        meta = await extract_metadata_from_text(text, doc_type=a.type or "paper")
    except Exception as e:
        return {"ok": False, "message": f"AI解析出错: {e}"}

    if not meta:
        return {"ok": False, "message": "AI解析未返回结果"}

    return {"ok": True, "meta": meta}


@router.get("/api/achievements/{achievement_id}/search-external")
async def search_external(achievement_id: int, db: AsyncSession = Depends(get_db)):
    """Search external APIs for matching records."""
    stmt = select(Achievement).where(Achievement.id == achievement_id)
    result = await db.execute(stmt)
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    candidates = []
    if a.doi:
        r = await crossref_lookup_doi(a.doi)
        if r:
            candidates.append(r)
    if a.title:
        cr_results = await crossref_search_title(a.title, limit=3)
        candidates.extend(cr_results)
        s2_results = await s2_search_paper(a.title, limit=2)
        candidates.extend(s2_results)

    return {"candidates": candidates[:5]}


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

@router.get("/api/achievements/{achievement_id}/pdf")
async def download_pdf_file(achievement_id: int, inline: bool = False, db: AsyncSession = Depends(get_db)):
    """Serve the locally saved PDF. Use ?inline=1 for browser preview instead of download."""
    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    # Try pdf_path first (new uploads); fall back to searching by pdf_filename prefix
    pdf_file = None
    if a.pdf_path:
        candidate = UPLOAD_DIR / a.pdf_path
        if candidate.exists():
            pdf_file = candidate
    if not pdf_file and a.pdf_filename:
        # Legacy: try exact name then do a fuzzy search
        exact = UPLOAD_DIR / a.pdf_filename
        if exact.exists():
            pdf_file = exact
        else:
            # Files are stored as: {uuid8}_{stem_max80}{ext}
            # Match by stripping UUID prefix and doing prefix comparison on stem
            stored_stem = Path(a.pdf_filename).stem.lower()[:60]  # first 60 chars of original
            for f in UPLOAD_DIR.iterdir():
                fname = f.name
                # Strip leading uuid8_ prefix if present (8 hex + underscore = 9 chars)
                if len(fname) > 9 and fname[8] == '_':
                    fname_body = fname[9:].lower()
                else:
                    fname_body = fname.lower()
                if fname_body.startswith(stored_stem[:60]):
                    pdf_file = f
                    break
    if not pdf_file:
        raise HTTPException(status_code=404, detail="PDF文件未找到，可能尚未上传")

    return FileResponse(
        path=str(pdf_file),
        filename=a.pdf_filename or pdf_file.name,
        media_type="application/pdf",
        content_disposition_type="inline" if inline else "attachment",
    )


# ---------------------------------------------------------------------------
# Patent Attachment Upload / Download  (公开公告 / 授权公告)
# ---------------------------------------------------------------------------

@router.post("/api/achievements/{achievement_id}/attachment/{kind}")
async def upload_patent_attachment(
    achievement_id: int,
    kind: str,                    # "pub_announcement" | "grant_announcement"
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """Upload 公开公告 or 授权公告 PDF for a patent."""
    if kind not in ("pub_announcement", "grant_announcement"):
        raise HTTPException(status_code=400, detail="附件类型须为 pub_announcement 或 grant_announcement")
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="只支持PDF文件")

    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    safe_name = _safe_filename(file.filename)
    save_path = UPLOAD_DIR / safe_name
    try:
        with open(save_path, "wb") as f:
            shutil.copyfileobj(file.file, f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"文件保存失败: {e}")

    if kind == "pub_announcement":
        a.pub_announcement_filename = file.filename
        a.pub_announcement_path = safe_name
    else:
        a.grant_announcement_filename = file.filename
        a.grant_announcement_path = safe_name

    await db.commit()
    return {"ok": True, "filename": file.filename, "path": safe_name}


@router.get("/api/achievements/{achievement_id}/attachment/{kind}")
async def download_patent_attachment(
    achievement_id: int,
    kind: str,
    inline: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Serve 公开公告 or 授权公告 PDF."""
    if kind not in ("pub_announcement", "grant_announcement"):
        raise HTTPException(status_code=400, detail="附件类型无效")

    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    if kind == "pub_announcement":
        path_rel, orig_name = a.pub_announcement_path, a.pub_announcement_filename
    else:
        path_rel, orig_name = a.grant_announcement_path, a.grant_announcement_filename

    if not path_rel:
        raise HTTPException(status_code=404, detail="附件未上传")
    pdf_file = UPLOAD_DIR / path_rel
    if not pdf_file.exists():
        raise HTTPException(status_code=404, detail="附件文件未找到")

    return FileResponse(
        path=str(pdf_file),
        filename=orig_name or pdf_file.name,
        media_type="application/pdf",
        content_disposition_type="inline" if inline else "attachment",
    )


@router.delete("/api/achievements/{achievement_id}/attachment/{kind}")
async def delete_patent_attachment(
    achievement_id: int,
    kind: str,
    db: AsyncSession = Depends(get_db),
):
    """Delete a patent attachment file."""
    if kind not in ("pub_announcement", "grant_announcement"):
        raise HTTPException(status_code=400, detail="附件类型无效")

    stmt = select(Achievement).where(Achievement.id == achievement_id)
    a = (await db.execute(stmt)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    if kind == "pub_announcement":
        path_rel = a.pub_announcement_path
        a.pub_announcement_path = None
        a.pub_announcement_filename = None
    else:
        path_rel = a.grant_announcement_path
        a.grant_announcement_path = None
        a.grant_announcement_filename = None

    if path_rel:
        try:
            p = UPLOAD_DIR / path_rel
            if p.exists():
                p.unlink()
        except Exception as e:
            logger.warning("Failed to delete attachment %s: %s", path_rel, e)

    await db.commit()
    return {"ok": True}


@router.post("/api/achievements/batch")
async def batch_operation(
    data: dict,
    db: AsyncSession = Depends(get_db),
):
    """
    Batch operation on achievements.
    Body: {"action": "delete"|"enrich", "ids": [1,2,3]}
    """
    action = data.get("action")
    ids = data.get("ids", [])
    if not ids:
        return {"ok": True, "count": 0}

    if action == "delete":
        # Collect author IDs and pdf paths before deletion
        rows = (await db.execute(
            select(achievement_author.c.author_id)
            .where(achievement_author.c.achievement_id.in_(ids))
        )).scalars().all()
        author_ids = list(set(rows))

        achievements = (await db.execute(
            select(Achievement).where(Achievement.id.in_(ids))
        )).scalars().all()

        await db.execute(
            delete(achievement_author).where(achievement_author.c.achievement_id.in_(ids))
        )
        await db.execute(
            delete(Achievement).where(Achievement.id.in_(ids))
        )
        await db.commit()

        # Delete PDF files from disk
        for a in achievements:
            _delete_pdf_file(a)

        # Clean up orphaned authors
        await _cleanup_orphan_authors(db, author_ids)

        return {"ok": True, "count": len(ids), "action": "delete"}

    elif action == "enrich":
        results = []
        for aid in ids:
            stmt = select(Achievement).where(Achievement.id == aid).options(
                selectinload(Achievement.authors)
            )
            a = (await db.execute(stmt)).scalar_one_or_none()
            if not a:
                results.append({"id": aid, "ok": False, "message": "Not found"})
                continue
            enriched = None
            if a.doi:
                enriched = await crossref_lookup_doi(a.doi)
            if not enriched and a.title:
                cr = await crossref_search_title(a.title, limit=1)
                if cr:
                    enriched = cr[0]
            if not enriched:
                results.append({"id": aid, "ok": False, "message": "未找到数据"})
                continue
            field_map = {
                "title": "title", "year": "year", "journal": "journal",
                "volume": "volume", "issue": "issue", "pages": "pages",
                "publisher": "publisher", "abstract": "abstract", "doi": "doi",
                "pub_date": "pub_date",
            }
            for api_key, db_key in field_map.items():
                if enriched.get(api_key) and not getattr(a, db_key):
                    setattr(a, db_key, enriched[api_key])
            if not a.authors and enriched.get("authors"):
                await _add_authors_ordered(db, a, enriched["authors"])
            a.verified = 1
            results.append({"id": aid, "ok": True})
        await db.commit()
        success = sum(1 for r in results if r["ok"])
        return {"ok": True, "count": success, "action": "enrich", "results": results}

    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")


@router.post("/api/achievements/batch-download")
async def batch_download_attachments(data: dict, db: AsyncSession = Depends(get_db)):
    """Download PDFs for selected achievements as a ZIP, renamed to year-title.pdf."""
    ids = data.get("ids", [])
    if not ids:
        raise HTTPException(status_code=400, detail="请选择要下载的成果")

    items = (await db.execute(
        select(Achievement).where(Achievement.id.in_(ids))
    )).scalars().all()

    buf = io.BytesIO()
    seen_names: set[str] = set()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for a in items:
            pdf_file = None
            if a.pdf_path:
                candidate = UPLOAD_DIR / a.pdf_path
                if candidate.exists():
                    pdf_file = candidate
            if not pdf_file and a.pdf_filename:
                candidate = UPLOAD_DIR / a.pdf_filename
                if candidate.exists():
                    pdf_file = candidate
            if not pdf_file:
                continue

            year_str = str(a.year) if a.year else "未知年份"
            title_clean = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", (a.title or "未命名").strip())[:80]
            base_name = f"{year_str}-{title_clean}.pdf"
            archive_name = base_name
            idx = 1
            while archive_name in seen_names:
                archive_name = f"{year_str}-{title_clean}({idx}).pdf"
                idx += 1
            seen_names.add(archive_name)

            zf.write(str(pdf_file), arcname=archive_name)
            count += 1

    if count == 0:
        raise HTTPException(status_code=404, detail="选中的成果没有附件可下载")

    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="attachments.zip"'},
    )


@router.post("/api/achievements/{achievement_id}/ai-apply-authors")
async def ai_apply_authors(
    achievement_id: int,
    data: dict,
    db: AsyncSession = Depends(get_db),
):
    """Replace authors from AI-extracted list (names as strings)."""
    authors = data.get("authors") or []
    corresponding = data.get("corresponding") or None
    if not authors:
        return {"ok": True}

    a = (await db.execute(select(Achievement).where(Achievement.id == achievement_id))).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")

    # Collect old author IDs BEFORE delete so we can clean up orphans afterwards
    old_ids_rows = (await db.execute(
        select(achievement_author.c.author_id).where(achievement_author.c.achievement_id == achievement_id)
    )).scalars().all()

    await db.execute(delete(achievement_author).where(achievement_author.c.achievement_id == achievement_id))
    await db.flush()

    await _add_authors_ordered(db, a, authors, corresponding_name=corresponding)
    await db.commit()
    await _cleanup_orphan_authors(db, list(old_ids_rows))
    return {"ok": True}


@router.put("/api/achievements/{achievement_id}/authors")
async def update_author_order(
    achievement_id: int,
    data: list[dict],   # [{author_id, position, is_corresponding}]
    db: AsyncSession = Depends(get_db),
):
    """
    Replace the author list for an achievement with new ordering and corresponding flags.
    Body: [{"author_id": 1, "position": 0, "is_corresponding": true}, ...]
    """
    # Verify achievement exists
    exists = (await db.execute(
        select(Achievement.id).where(Achievement.id == achievement_id)
    )).scalar_one_or_none()
    if not exists:
        raise HTTPException(status_code=404, detail="Not found")

    # Delete existing associations
    await db.execute(
        delete(achievement_author).where(achievement_author.c.achievement_id == achievement_id)
    )

    # Re-insert in new order
    for item in data:
        author_id = item.get("author_id")
        position = item.get("position", 0)
        is_corr = 1 if item.get("is_corresponding") else 0
        if author_id:
            await db.execute(
                achievement_author.insert().values(
                    achievement_id=achievement_id,
                    author_id=author_id,
                    position=position,
                    is_corresponding=is_corr,
                )
            )

    await db.commit()
    # Return updated ordered authors
    ordered = await _get_ordered_authors(db, achievement_id)
    return {"ok": True, "authors": ordered}


@router.get("/api/stats")
async def get_stats(db: AsyncSession = Depends(get_db)):
    total = (await db.execute(select(func.count(Achievement.id)))).scalar()
    papers = (await db.execute(select(func.count(Achievement.id)).where(Achievement.type == "paper"))).scalar()
    patents = (await db.execute(select(func.count(Achievement.id)).where(Achievement.type == "patent"))).scalar()
    awards = (await db.execute(select(func.count(Achievement.id)).where(Achievement.type == "award"))).scalar()
    verified = (await db.execute(select(func.count(Achievement.id)).where(Achievement.verified == 1))).scalar()
    authors_count = (await db.execute(select(func.count(Author.id)))).scalar()

    # Year distribution
    year_rows = await db.execute(
        select(Achievement.year, func.count(Achievement.id))
        .where(Achievement.year.isnot(None))
        .group_by(Achievement.year)
        .order_by(Achievement.year)
    )
    by_year = {str(row[0]): row[1] for row in year_rows}

    return {
        "total": total, "papers": papers, "patents": patents,
        "awards": awards, "verified": verified, "authors": authors_count,
        "by_year": by_year,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _batch_ordered_authors(db: AsyncSession, achievement_ids: list[int]) -> dict[int, list[dict]]:
    """Return {achievement_id: [ordered_authors]} for a list of achievement IDs."""
    if not achievement_ids:
        return {}
    stmt = (
        select(
            Author.id, Author.name, Author.orcid, Author.email,
            achievement_author.c.achievement_id,
            achievement_author.c.position,
            achievement_author.c.is_corresponding,
        )
        .join(achievement_author, Author.id == achievement_author.c.author_id)
        .where(achievement_author.c.achievement_id.in_(achievement_ids))
        .order_by(achievement_author.c.achievement_id, achievement_author.c.position)
    )
    rows = (await db.execute(stmt)).all()
    result: dict[int, list[dict]] = {aid: [] for aid in achievement_ids}
    for r in rows:
        result[r.achievement_id].append({
            "id": r.id,
            "name": r.name,
            "orcid": r.orcid,
            "email": r.email,
            "position": r.position,
            "is_corresponding": bool(r.is_corresponding),
        })
    return result


def _has_chinese(s: str) -> bool:
    return any('\u4e00' <= c <= '\u9fff' for c in s)


async def _normalize_journal_name(db: AsyncSession, journal_name: str) -> str:
    """
    将期刊名规范化为数据库中已有的标准名称。
    匹配顺序：精确匹配 → 缩写匹配 → 包含匹配。
    找不到时自动新建一条空期刊记录，以便后续补充收录信息。
    """
    if not journal_name:
        return journal_name
    name_clean = journal_name.strip()

    # 1. 精确匹配（忽略大小写）
    j = (await db.execute(
        select(Journal).where(func.lower(Journal.name) == name_clean.lower())
    )).scalar_one_or_none()
    if j:
        return j.name

    # 2. 缩写匹配
    j = (await db.execute(
        select(Journal).where(func.lower(Journal.abbr) == name_clean.lower())
    )).scalar_one_or_none()
    if j:
        return j.name

    # 3. 包含匹配（取第一个）
    j = (await db.execute(
        select(Journal).where(
            or_(Journal.name.ilike(f"%{name_clean}%"), Journal.abbr.ilike(f"%{name_clean}%"))
        ).limit(1)
    )).scalar_one_or_none()
    if j:
        return j.name

    # 4. 未找到 — 自动新建空记录，方便后续补充 SCI/EI/分区等信息
    _conf_kw = re.compile(r'conference|congress|symposium|workshop|proceedings|proc\.|会议|研讨|年会', re.IGNORECASE)
    category = "conference" if _conf_kw.search(name_clean) else "journal"
    new_j = Journal(name=name_clean, category=category)
    db.add(new_j)
    await db.flush()
    return name_clean


async def _get_or_create_author(db: AsyncSession, name: str) -> Author:
    import json as _json
    name_lower = name.lower().strip()

    # 1. 精确匹配（忽略大小写）
    result = await db.execute(select(Author).where(func.lower(Author.name) == name_lower))
    author = result.scalar_one_or_none()
    if author:
        return author

    # 2. 别名匹配
    all_authors_with_alias = (await db.execute(select(Author).where(Author.aliases.isnot(None)))).scalars().all()
    for a in all_authors_with_alias:
        try:
            aliases = _json.loads(a.aliases)
            if any(al.lower().strip() == name_lower for al in aliases):
                return a
        except Exception:
            pass

    # 3. 中英文 Pinyin 匹配（一个是中文名，一个是英文名）
    if _has_chinese(name) or not _has_chinese(name):
        all_authors = (await db.execute(select(Author))).scalars().all()
        for a in all_authors:
            if _pinyin_name_match(a.name, name):
                # 找到了同一个人，中文名优先作为主名
                existing_aliases = []
                if a.aliases:
                    try:
                        existing_aliases = _json.loads(a.aliases)
                    except Exception:
                        pass

                new_is_cn = _has_chinese(name)
                existing_is_cn = _has_chinese(a.name)

                if new_is_cn and not existing_is_cn:
                    # 新来的是中文名，现有是英文名 → 中文升主名，英文降别名
                    old_primary = a.name
                    a.name = name.strip()
                    if old_primary not in existing_aliases:
                        existing_aliases.append(old_primary)
                    # 去掉别名里已有的中文名（避免重复）
                    existing_aliases = [al for al in existing_aliases if al != name]
                    a.aliases = _json.dumps(existing_aliases, ensure_ascii=False) if existing_aliases else None
                else:
                    # 新来的是英文名（或同语种），加入别名即可
                    if name not in existing_aliases and name != a.name:
                        existing_aliases.append(name)
                        a.aliases = _json.dumps(existing_aliases, ensure_ascii=False)

                await db.flush()
                return a

    # 4. 未找到 — 新建
    author = Author(name=name.strip())
    db.add(author)
    await db.flush()
    return author


async def _get_ordered_authors(db: AsyncSession, achievement_id: int) -> list[dict]:
    """Return authors in position order with is_corresponding flag."""
    stmt = (
        select(
            Author.id, Author.name, Author.orcid, Author.email,
            achievement_author.c.position,
            achievement_author.c.is_corresponding,
        )
        .join(achievement_author, Author.id == achievement_author.c.author_id)
        .where(achievement_author.c.achievement_id == achievement_id)
        .order_by(achievement_author.c.position)
    )
    rows = (await db.execute(stmt)).all()
    return [
        {
            "id": r.id,
            "name": r.name,
            "orcid": r.orcid,
            "email": r.email,
            "position": r.position,
            "is_corresponding": bool(r.is_corresponding),
        }
        for r in rows
    ]


def _strip_name_markers(name: str) -> str:
    """Remove superscript markers and parenthetical annotations from author names."""
    name = re.sub(r'[（(][^）)]{0,30}[）)]', '', name)  # (通讯作者) / (corresponding)
    name = re.sub(r'\s*[*†‡]\s*', '', name)              # *, †, ‡ markers
    return name.strip()


def _names_match(name_a: str, name_b: str) -> bool:
    """Check whether two author name strings refer to the same person."""
    a = _strip_name_markers(name_a).lower()
    b = _strip_name_markers(name_b).lower()
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    # Normalize punctuation: "Li, Si" → "li si" (handles comma-inverted name format)
    def _depunct(s: str) -> str:
        return re.sub(r'\s+', ' ', re.sub(r'[,，;；.。]+', ' ', s)).strip()
    ap, bp = _depunct(a), _depunct(b)
    if ap == bp or ap in bp or bp in ap:
        return True
    return _pinyin_name_match(a, b)


async def _add_authors_ordered(
    db: AsyncSession,
    achievement: Achievement,
    author_names: list[str],
    corresponding_name: Optional[str] = None,
) -> None:
    """Add authors with position index and optional corresponding flag."""
    for i, name in enumerate(author_names):
        if not name.strip():
            continue
        author = await _get_or_create_author(db, name.strip())
        is_corr = 0
        if corresponding_name:
            # Check primary name
            if _names_match(author.name, corresponding_name):
                is_corr = 1
            # Also check stored aliases (covers cross-language renames)
            elif author.aliases:
                try:
                    for alias in json.loads(author.aliases):
                        if _names_match(alias, corresponding_name):
                            is_corr = 1
                            break
                except Exception:
                    pass
        # Insert into association table with position
        await db.execute(
            achievement_author.insert().values(
                achievement_id=achievement.id,
                author_id=author.id,
                position=i,
                is_corresponding=is_corr,
            )
        )


def _delete_pdf_file(a: Achievement) -> None:
    """Delete the PDF file associated with an achievement from disk."""
    paths_to_try = []
    if a.pdf_path:
        paths_to_try.append(UPLOAD_DIR / a.pdf_path)
    if a.pdf_filename:
        paths_to_try.append(UPLOAD_DIR / a.pdf_filename)
    for p in paths_to_try:
        try:
            if p.exists():
                p.unlink()
                return
        except Exception as e:
            logger.warning("Failed to delete PDF %s: %s", p, e)


async def _cleanup_orphan_authors(db: AsyncSession, author_ids: list[int]) -> int:
    """Delete Author records that no longer have any achievement associations."""
    if not author_ids:
        return 0
    still_linked = (await db.execute(
        select(achievement_author.c.author_id).where(
            achievement_author.c.author_id.in_(author_ids)
        ).distinct()
    )).scalars().all()
    orphan_ids = [aid for aid in author_ids if aid not in set(still_linked)]
    if orphan_ids:
        await db.execute(delete(Author).where(Author.id.in_(orphan_ids)))
        await db.commit()
    return len(orphan_ids)


async def _sync_achievement_grants(db: AsyncSession, achievement_id: int, funding_list: list[dict]) -> None:
    """
    Rebuild the achievement_grant links for one achievement from its funding list.
    Creates Fund / FundGrant records on the fly if they don't exist yet.
    """
    # Remove all existing links for this achievement
    await db.execute(
        delete(achievement_grant).where(achievement_grant.c.achievement_id == achievement_id)
    )

    for item in funding_list:
        funder_name = (item.get("funder") or "").strip()
        numbers = [n.strip() for n in (item.get("award_numbers") or []) if n and n.strip()]
        if not funder_name:
            continue

        # Get or create Fund
        fund = (await db.execute(
            select(Fund).where(func.lower(Fund.name) == funder_name.lower())
        )).scalar_one_or_none()
        if not fund:
            # Try alias match
            all_funds = (await db.execute(select(Fund).where(Fund.aliases.isnot(None)))).scalars().all()
            for f in all_funds:
                try:
                    if funder_name.lower() in [a.lower() for a in json.loads(f.aliases)]:
                        fund = f
                        break
                except Exception:
                    pass
        if not fund:
            fund = Fund(name=funder_name)
            db.add(fund)
            await db.flush()

        for number in numbers:
            # Get or create FundGrant (unique per fund + number)
            grant = (await db.execute(
                select(FundGrant).where(
                    FundGrant.fund_id == fund.id,
                    func.lower(FundGrant.number) == number.lower(),
                )
            )).scalar_one_or_none()
            if not grant:
                grant = FundGrant(fund_id=fund.id, number=number)
                db.add(grant)
                await db.flush()

            # Insert link (ignore duplicate)
            try:
                await db.execute(
                    achievement_grant.insert().values(
                        achievement_id=achievement_id,
                        fund_grant_id=grant.id,
                    )
                )
            except Exception:
                pass  # already linked


def _merge_funding(primary: list, secondary: list) -> list:
    """Merge two funding lists, producing one entry per (funder, award_number) pair."""
    seen: set[tuple] = set()
    result = []
    for source in (primary, secondary):
        for item in source:
            funder = item.get("funder", "").strip()
            if not funder:
                continue
            nums = [n.strip() for n in (item.get("award_numbers") or []) if n and str(n).strip()]
            if nums:
                for num in nums:
                    if (funder, num) not in seen:
                        seen.add((funder, num))
                        result.append({"funder": funder, "award_numbers": [num]})
            else:
                if (funder, "") not in seen:
                    seen.add((funder, ""))
                    result.append({"funder": funder, "award_numbers": []})
    return result


def _serialize_achievement(a: Achievement, ordered_authors: list[dict] | None = None) -> dict:
    # Decode funding JSON safely
    funding = []
    if a.funding:
        try:
            funding = json.loads(a.funding)
        except Exception:
            funding = []

    # Use pre-fetched ordered authors if provided; fall back to relationship (no ordering)
    if ordered_authors is not None:
        authors_out = ordered_authors
    else:
        authors_out = [
            {"id": au.id, "name": au.name, "orcid": au.orcid, "email": au.email,
             "position": idx, "is_corresponding": False}
            for idx, au in enumerate(a.authors)
        ]

    return {
        "id": a.id,
        "type": a.type,
        "title": a.title,
        "year": a.year,
        "doi": a.doi,
        "journal": a.journal,
        "volume": a.volume,
        "issue": a.issue,
        "pages": a.pages,
        "article_number": a.article_number,
        "pub_date": a.pub_date,
        "publisher": a.publisher,
        "abstract": a.abstract,
        "keywords": a.keywords,
        "patent_number": a.patent_number,
        "publication_number": a.publication_number,
        "patent_office": a.patent_office,
        "filing_date": a.filing_date,
        "grant_date": a.grant_date,
        "publication_date": a.publication_date,
        "certificate_number": a.certificate_number,
        "assignee": a.assignee,
        "award_org": a.award_org,
        "award_level": a.award_level,
        "notes": a.notes,
        "funding": funding,
        "pdf_filename": a.pdf_filename,
        "pdf_path": a.pdf_path,
        "pub_announcement_filename": a.pub_announcement_filename,
        "pub_announcement_path": a.pub_announcement_path,
        "grant_announcement_filename": a.grant_announcement_filename,
        "grant_announcement_path": a.grant_announcement_path,
        "source": a.source,
        "verified": a.verified,
        "url": a.url,
        "authors": authors_out,
        "corresponding_author": next((au["name"] for au in authors_out if au.get("is_corresponding")), None),
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
    }


# ---------------------------------------------------------------------------
# Citation format helpers
# ---------------------------------------------------------------------------

def _cite_gbt7714(a: Achievement, authors: list[dict]) -> str:
    """GB/T 7714-2015 citation format."""
    names = [au["name"] for au in authors]
    if len(names) > 3:
        author_str = names[0] + ", 等"
    elif names:
        author_str = ", ".join(names)
    else:
        author_str = "佚名"

    if a.type in ("paper", "other"):
        doc_mark = "[J]" if a.type == "paper" else "[Z]"
        result = f"{author_str}. {a.title}{doc_mark}"
        if a.journal:
            result += f". {a.journal}"
        if a.year:
            result += f", {a.year}"
        if a.volume:
            result += f", {a.volume}"
            if a.issue:
                result += f"({a.issue})"
        elif a.issue:
            result += f"({a.issue})"
        if a.pages:
            result += f": {a.pages}"
        elif a.article_number:
            result += f": {a.article_number}"
        if a.doi:
            result += f". DOI: {a.doi}"
        return result + "."
    elif a.type == "patent":
        pat_num = a.patent_number or a.publication_number or ""
        result = f"{author_str}. {a.title}"
        if pat_num:
            result += f": {pat_num}[P]"
        else:
            result += "[P]"
        date = a.grant_date or a.publication_date or a.filing_date
        if date:
            result += f". {date}"
        return result + "."
    elif a.type == "award":
        result = f"{author_str}. {a.title}"
        if a.award_org:
            result += f". {a.award_org}"
        if a.year:
            result += f", {a.year}"
        return result + "."
    return f"{author_str}. {a.title}."


def _split_mixed_script_name(name: str) -> str:
    """If name merges CJK and Latin chars (e.g. 'Li Wei张三'), return only the Latin portion."""
    if not _has_chinese(name):
        return name
    latin_words = re.findall(r"[A-Za-z]+(?:[-'][A-Za-z]+)*", name)
    joined = " ".join(latin_words).strip()
    return joined if joined else name  # pure Chinese → return as-is for caller to handle


def _cite_apa(a: Achievement, authors: list[dict]) -> str:
    """APA 7th edition citation format."""
    def _invert(name: str) -> str:
        name = _split_mixed_script_name(name)
        parts = name.strip().split()
        if len(parts) < 2 or _has_chinese(name):
            return name
        last = parts[-1]
        initials = ". ".join(p[0].upper() for p in parts[:-1]) + "."
        return f"{last}, {initials}"

    names = [_invert(au["name"]) for au in authors]
    n = len(names)
    if n == 0:
        author_str = "佚名"
    elif n == 1:
        author_str = names[0]
    elif n <= 20:
        author_str = ", ".join(names[:-1]) + ", & " + names[-1]
    else:
        author_str = ", ".join(names[:19]) + ", ... & " + names[-1]

    year_str = f"({a.year})" if a.year else "(n.d.)"

    if a.type in ("paper", "other"):
        result = f"{author_str} {year_str}. {a.title}."
        if a.journal:
            vol_str = f"{a.volume}" if a.volume else ""
            iss_str = f"({a.issue})" if a.issue else ""
            vol_iss = vol_str + iss_str
            result += f" {a.journal}"
            if vol_iss:
                result += f", {vol_iss}"
            if a.pages:
                result += f", {a.pages}"
            elif a.article_number:
                result += f", {a.article_number}"
        if a.doi:
            result += f". https://doi.org/{a.doi}"
        return result + "."
    elif a.type == "patent":
        pat_num = a.patent_number or a.publication_number
        result = f"{author_str} {year_str}. {a.title}"
        if pat_num:
            result += f" (Patent No. {pat_num})"
        if a.patent_office:
            result += f". {a.patent_office} Patent Office"
        return result + "."
    elif a.type == "award":
        result = f"{author_str} {year_str}. {a.title}"
        if a.award_org:
            result += f". {a.award_org}"
        return result + "."
    return f"{author_str} {year_str}. {a.title}."


def _cite_ieee(a: Achievement, authors: list[dict]) -> str:
    """IEEE citation format."""
    def _ieee_name(name: str) -> str:
        name = _split_mixed_script_name(name)
        parts = name.strip().split()
        if len(parts) < 2 or _has_chinese(name):
            return name
        last = parts[-1]
        initials = ". ".join(p[0].upper() for p in parts[:-1]) + "."
        return f"{initials} {last}"

    names = [_ieee_name(au["name"]) for au in authors]
    n = len(names)
    if n == 0:
        author_str = "Anon."
    elif n == 1:
        author_str = names[0]
    elif n <= 6:
        author_str = ", ".join(names[:-1]) + " and " + names[-1]
    else:
        author_str = names[0] + " et al."

    if a.type in ("paper", "other"):
        result = f'{author_str}, "{a.title},"'
        if a.journal:
            result += f" {a.journal}"
        if a.volume:
            result += f", vol. {a.volume}"
        if a.issue:
            result += f", no. {a.issue}"
        if a.pages:
            result += f", pp. {a.pages}"
        if a.year:
            result += f", {a.year}"
        if a.doi:
            result += f", doi: {a.doi}"
        return result + "."
    elif a.type == "patent":
        pat_num = a.patent_number or a.publication_number or ""
        result = f'{author_str}, "{a.title}," {a.patent_office or ""} Patent {pat_num}'
        date = a.grant_date or a.publication_date
        if date:
            result += f", {date}"
        return result + "."
    elif a.type == "award":
        result = f'{author_str}, "{a.title},"'
        if a.award_org:
            result += f" {a.award_org}"
        if a.year:
            result += f", {a.year}"
        return result + "."
    return f'{author_str}, "{a.title}."'


async def _cite_ai(a: Achievement, authors: list[dict], sample: str) -> tuple[Optional[str], Optional[str]]:
    """Generate citation via DeepSeek AI. Returns (citation, error_msg)."""
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        return None, "未配置 DEEPSEEK_API_KEY，请在 .env 中填写后重启服务"

    import httpx as _httpx
    base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")

    names = [au["name"] for au in authors]
    meta_dict = {
        "type": a.type, "title": a.title, "authors": names,
        "year": a.year, "journal": a.journal, "volume": a.volume,
        "issue": a.issue, "pages": a.pages, "article_number": a.article_number,
        "doi": a.doi, "patent_number": a.patent_number or a.publication_number,
        "award_org": a.award_org,
    }
    style_hint = (
        f"请严格按照以下参考文献格式示例进行格式化：\n\n{sample}"
        if sample.strip()
        else "请按照 GB/T 7714-2015 格式生成参考文献"
    )
    prompt = (
        f"{style_hint}\n\n"
        f"成果元数据（JSON）：\n{json.dumps(meta_dict, ensure_ascii=False, indent=2)}\n\n"
        "要求：只返回一条格式完整的参考文献字符串，不需要任何解释。"
    )
    try:
        async with _httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "你是学术引文格式专家，只输出引文，不做任何解释。"},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.1,
                    "max_tokens": 500,
                },
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"].strip(), None
    except Exception as e:
        return None, f"AI调用失败: {e}"
