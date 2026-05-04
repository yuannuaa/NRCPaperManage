"""
Author management routes, including ORCID integration and gap detection.
"""
from fastapi import APIRouter, Depends, HTTPException, Form, Body
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete, update
from sqlalchemy.orm import selectinload
from typing import Optional
import json
import re

from database import get_db, Author, Achievement, achievement_author
from parsers.api_clients import orcid_get_profile, orcid_get_works, orcid_search_author
from parsers.name_utils import pinyin_name_match

router = APIRouter()


# ---------------------------------------------------------------------------
# List / Search authors
# ---------------------------------------------------------------------------

@router.get("/api/authors")
async def list_authors(
    q: Optional[str] = None,
    orcid: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Author)
    if q:
        stmt = stmt.where(
            Author.name.ilike(f"%{q}%") | Author.aliases.ilike(f"%{q}%")
        )
    if orcid:
        stmt = stmt.where(Author.orcid == orcid)

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar()

    stmt = stmt.order_by(Author.name).limit(limit).offset(offset)
    result = await db.execute(stmt)
    authors = list(result.scalars().all())

    # 拼音跨语言补充：把 LIKE 没命中的作者再做中英文互转检查
    if q:
        already_ids = {a.id for a in authors}
        extra_rows = (await db.execute(
            select(Author).where(Author.id.notin_(already_ids))
        )).scalars().all()
        for a in extra_rows:
            if pinyin_name_match(a.name, q):
                authors.append(a)
        total = len(authors)  # 更新计数

    # Count achievements per author
    out = []
    for a in authors:
        count_stmt = select(func.count()).select_from(achievement_author).where(
            achievement_author.c.author_id == a.id
        )
        ach_count = (await db.execute(count_stmt)).scalar()
        aliases = []
        if a.aliases:
            try:
                aliases = json.loads(a.aliases)
            except Exception:
                pass
        out.append({
            "id": a.id, "name": a.name, "orcid": a.orcid,
            "email": a.email, "affiliation": a.affiliation,
            "aliases": aliases,
            "achievement_count": ach_count,
        })

    return {"total": total, "items": out}


# NOTE: literal routes MUST be defined before /{author_id} to avoid
# FastAPI treating them as integer path parameters.

@router.get("/api/authors/preview-merge-en-to-cn")
async def preview_merge_en_to_cn(db: AsyncSession = Depends(get_db)):
    """
    Preview which English authors would be merged into their Chinese counterparts
    via pinyin matching. Does NOT modify any data.
    """
    all_authors = (await db.execute(select(Author))).scalars().all()

    pairs = []
    seen_en = set()
    for i, a in enumerate(all_authors):
        a_cn = any('\u4e00' <= c <= '\u9fff' for c in a.name)
        for b in all_authors[i + 1:]:
            b_cn = any('\u4e00' <= c <= '\u9fff' for c in b.name)
            if a_cn == b_cn:
                continue
            if not pinyin_name_match(a.name, b.name):
                continue
            cn_author = a if a_cn else b
            en_author = b if a_cn else a
            if en_author.id in seen_en:
                continue
            seen_en.add(en_author.id)
            pairs.append({
                "cn_id": cn_author.id, "cn_name": cn_author.name,
                "en_id": en_author.id, "en_name": en_author.name,
            })

    return {"pairs": pairs}


@router.post("/api/authors/merge-en-to-cn")
async def merge_en_to_cn(db: AsyncSession = Depends(get_db)):
    """
    For every pinyin-matched Chinese↔English pair: merge the English author INTO
    the Chinese author (transfer achievements, add English name as alias, delete
    the English author record).
    """
    all_authors = (await db.execute(select(Author))).scalars().all()

    def _get_aliases(a: Author) -> list:
        if not a.aliases:
            return []
        try:
            return json.loads(a.aliases)
        except Exception:
            return []

    merged = []
    seen_en = set()

    for i, a in enumerate(all_authors):
        a_cn = any('\u4e00' <= c <= '\u9fff' for c in a.name)
        for b in all_authors[i + 1:]:
            b_cn = any('\u4e00' <= c <= '\u9fff' for c in b.name)
            if a_cn == b_cn:
                continue
            if not pinyin_name_match(a.name, b.name):
                continue
            cn_author = a if a_cn else b
            en_author = b if a_cn else a
            if en_author.id in seen_en:
                continue
            seen_en.add(en_author.id)

            # Transfer achievement associations
            src_rows = (await db.execute(
                select(achievement_author.c.achievement_id,
                       achievement_author.c.position,
                       achievement_author.c.is_corresponding)
                .where(achievement_author.c.author_id == en_author.id)
            )).all()

            for row in src_rows:
                existing = (await db.execute(
                    select(achievement_author.c.author_id)
                    .where(achievement_author.c.achievement_id == row.achievement_id)
                    .where(achievement_author.c.author_id == cn_author.id)
                )).scalar_one_or_none()
                if existing is None:
                    await db.execute(achievement_author.insert().values(
                        achievement_id=row.achievement_id,
                        author_id=cn_author.id,
                        position=row.position,
                        is_corresponding=row.is_corresponding,
                    ))
                await db.execute(delete(achievement_author).where(
                    achievement_author.c.achievement_id == row.achievement_id,
                    achievement_author.c.author_id == en_author.id,
                ))

            # Add English name as alias on Chinese author
            aliases = _get_aliases(cn_author)
            if en_author.name not in aliases and en_author.name != cn_author.name:
                aliases.append(en_author.name)
            # Carry over any aliases the English author had
            for al in _get_aliases(en_author):
                if al not in aliases and al != cn_author.name:
                    aliases.append(al)
            cn_author.aliases = json.dumps(aliases, ensure_ascii=False) if aliases else None

            # Carry over ORCID/email/affiliation if Chinese author lacks them
            if not cn_author.orcid and en_author.orcid:
                cn_author.orcid = en_author.orcid
            if not cn_author.email and en_author.email:
                cn_author.email = en_author.email
            if not cn_author.affiliation and en_author.affiliation:
                cn_author.affiliation = en_author.affiliation

            await db.delete(en_author)
            merged.append({"cn_name": cn_author.name, "en_name": en_author.name})

    await db.commit()
    return {"ok": True, "merged_count": len(merged), "merged": merged}


@router.get("/api/authors/find-similar")
async def find_similar_authors_route(db: AsyncSession = Depends(get_db)):
    """
    Find pairs of authors that are likely duplicates based on name similarity.
    Checks: alias match, name containment, token overlap, and Chinese-English pinyin match.
    """
    all_authors = (await db.execute(select(Author))).scalars().all()

    def _tokens(name: str) -> set[str]:
        return set(re.split(r'[\s\-\.]+', name.lower())) - {''}

    def _has_chinese(s: str) -> bool:
        return any('\u4e00' <= c <= '\u9fff' for c in s)

    def _pinyin_match(cn_name: str, en_name: str) -> bool:
        try:
            from pypinyin import lazy_pinyin
        except ImportError:
            return False
        cn_chars = [c for c in cn_name if '\u4e00' <= c <= '\u9fff']
        if not (2 <= len(cn_chars) <= 5):
            return False
        pinyin = [p.lower() for p in lazy_pinyin(cn_name)]
        en_parts = [t.strip('.,') for t in re.split(r'[\s\-]+', en_name.lower())]
        en_parts = [t for t in en_parts if t]
        if not pinyin or not en_parts:
            return False
        def parts_match(py, ep):
            if len(py) != len(ep):
                return False
            for p, e in zip(py, ep):
                if e == p:
                    continue
                if len(e) == 1 and p.startswith(e):
                    continue
                return False
            return True
        return parts_match(pinyin, en_parts) or parts_match(list(reversed(pinyin)), en_parts)

    pairs = []
    seen = set()
    for i, a in enumerate(all_authors):
        a_tokens = _tokens(a.name)
        a_aliases = []
        if a.aliases:
            try:
                a_aliases = json.loads(a.aliases)
            except Exception:
                pass

        for b in all_authors[i+1:]:
            key = (min(a.id, b.id), max(a.id, b.id))
            if key in seen:
                continue
            b_tokens = _tokens(b.name)
            b_aliases = []
            if b.aliases:
                try:
                    b_aliases = json.loads(b.aliases)
                except Exception:
                    pass

            all_a_names = [a.name] + a_aliases
            all_b_names = [b.name] + b_aliases
            alias_match = any(
                na.lower() == nb.lower()
                for na in all_a_names for nb in all_b_names
            )
            overlap = {t for t in a_tokens & b_tokens if len(t) >= 2}
            a_lower, b_lower = a.name.lower(), b.name.lower()
            substr_match = a_lower in b_lower or b_lower in a_lower

            # 中英文 Pinyin 匹配
            pinyin_match = False
            a_cn, b_cn = _has_chinese(a.name), _has_chinese(b.name)
            if a_cn != b_cn:
                cn_name = a.name if a_cn else b.name
                en_name = b.name if a_cn else a.name
                pinyin_match = _pinyin_match(cn_name, en_name)

            score = 0
            reason = []
            if alias_match:
                score += 3
                reason.append("别名匹配")
            if pinyin_match:
                score += 3
                reason.append("中英文同名（拼音匹配）")
            if substr_match:
                score += 2
                reason.append("名字包含关系")
            if overlap:
                score += len(overlap)
                reason.append(f"共同词: {', '.join(overlap)}")

            if score >= 2:
                seen.add(key)
                pairs.append({
                    "a": {"id": a.id, "name": a.name, "aliases": a_aliases},
                    "b": {"id": b.id, "name": b.name, "aliases": b_aliases},
                    "score": score,
                    "reason": "; ".join(reason),
                })

    pairs.sort(key=lambda x: -x["score"])
    return {"pairs": pairs[:50]}


@router.get("/api/authors/{author_id}")
async def get_author(author_id: int, db: AsyncSession = Depends(get_db)):
    stmt = select(Author).where(Author.id == author_id).options(
        selectinload(Author.achievements)
    )
    result = await db.execute(stmt)
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Not found")
    aliases = []
    if a.aliases:
        try:
            aliases = json.loads(a.aliases)
        except Exception:
            pass
    return {
        "id": a.id, "name": a.name, "orcid": a.orcid,
        "email": a.email, "affiliation": a.affiliation,
        "aliases": aliases,
        "achievements": [
            {"id": ach.id, "type": ach.type, "title": ach.title, "year": ach.year, "doi": ach.doi}
            for ach in a.achievements
        ],
    }


# ---------------------------------------------------------------------------
# Create / Update author
# ---------------------------------------------------------------------------

@router.post("/api/authors")
async def create_author(
    name: str = Form(...),
    orcid: Optional[str] = Form(None),
    email: Optional[str] = Form(None),
    affiliation: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    # Check duplicate name
    existing = (await db.execute(
        select(Author).where(func.lower(Author.name) == name.lower())
    )).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=400, detail="Author with this name already exists")

    author = Author(
        name=name,
        orcid=orcid.strip() if orcid else None,
        email=email,
        affiliation=affiliation,
    )
    db.add(author)
    await db.commit()
    await db.refresh(author)
    return {"id": author.id, "name": author.name}


@router.put("/api/authors/{author_id}")
async def update_author(
    author_id: int,
    data: dict = Body(...),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Author).where(Author.id == author_id)
    result = await db.execute(stmt)
    author = result.scalar_one_or_none()
    if not author:
        raise HTTPException(status_code=404, detail="Not found")

    for k in ("name", "orcid", "email", "affiliation"):
        if k in data:
            setattr(author, k, data[k] or None)

    # Handle aliases update
    if "aliases" in data:
        aliases = data["aliases"]
        if isinstance(aliases, list):
            author.aliases = json.dumps(aliases, ensure_ascii=False) if aliases else None
        elif isinstance(aliases, str):
            author.aliases = aliases or None

    await db.commit()
    return {"ok": True}


@router.post("/api/authors/{author_id}/merge-into/{target_id}")
async def merge_authors(
    author_id: int,
    target_id: int,
    db: AsyncSession = Depends(get_db),
):
    """
    Merge author_id INTO target_id.
    All achievement associations from author_id are moved to target_id,
    and author_id is deleted. The source name is added to target's aliases.
    """
    if author_id == target_id:
        raise HTTPException(status_code=400, detail="Cannot merge an author into itself")

    source = (await db.execute(select(Author).where(Author.id == author_id))).scalar_one_or_none()
    target = (await db.execute(select(Author).where(Author.id == target_id))).scalar_one_or_none()
    if not source or not target:
        raise HTTPException(status_code=404, detail="Author not found")

    # Move achievement associations: for each association of source, if target doesn't
    # already have it, transfer it; otherwise just delete the duplicate.
    src_rows = (await db.execute(
        select(achievement_author.c.achievement_id, achievement_author.c.position, achievement_author.c.is_corresponding)
        .where(achievement_author.c.author_id == author_id)
    )).all()

    for row in src_rows:
        aid = row.achievement_id
        # Check if target already associated with this achievement
        existing = (await db.execute(
            select(achievement_author.c.author_id)
            .where(achievement_author.c.achievement_id == aid)
            .where(achievement_author.c.author_id == target_id)
        )).scalar_one_or_none()

        if existing is None:
            # Transfer: insert new row for target
            await db.execute(
                achievement_author.insert().values(
                    achievement_id=aid,
                    author_id=target_id,
                    position=row.position,
                    is_corresponding=row.is_corresponding,
                )
            )
        # Delete source association
        await db.execute(
            delete(achievement_author).where(
                achievement_author.c.achievement_id == aid,
                achievement_author.c.author_id == author_id,
            )
        )

    # Add source name as alias on target
    existing_aliases = []
    if target.aliases:
        try:
            existing_aliases = json.loads(target.aliases)
        except Exception:
            pass
    if source.name not in existing_aliases and source.name != target.name:
        existing_aliases.append(source.name)
    # Also carry over source's aliases
    if source.aliases:
        try:
            for alias in json.loads(source.aliases):
                if alias not in existing_aliases and alias != target.name:
                    existing_aliases.append(alias)
        except Exception:
            pass
    target.aliases = json.dumps(existing_aliases, ensure_ascii=False) if existing_aliases else None

    # Carry over ORCID/email/affiliation if target lacks them
    if not target.orcid and source.orcid:
        target.orcid = source.orcid
    if not target.email and source.email:
        target.email = source.email
    if not target.affiliation and source.affiliation:
        target.affiliation = source.affiliation

    await db.delete(source)
    await db.commit()
    return {"ok": True, "merged_into": target_id, "deleted": author_id}


@router.delete("/api/authors/{author_id}")
async def delete_author(author_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(
        delete(achievement_author).where(achievement_author.c.author_id == author_id)
    )
    stmt = select(Author).where(Author.id == author_id)
    result = await db.execute(stmt)
    author = result.scalar_one_or_none()
    if not author:
        raise HTTPException(status_code=404, detail="Not found")
    await db.delete(author)
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# ORCID Integration
# ---------------------------------------------------------------------------

@router.post("/api/authors/{author_id}/sync-orcid")
async def sync_orcid(author_id: int, db: AsyncSession = Depends(get_db)):
    """Fetch ORCID profile and update author info."""
    stmt = select(Author).where(Author.id == author_id)
    result = await db.execute(stmt)
    author = result.scalar_one_or_none()
    if not author:
        raise HTTPException(status_code=404, detail="Not found")
    if not author.orcid:
        raise HTTPException(status_code=400, detail="Author has no ORCID ID")

    profile = await orcid_get_profile(author.orcid)
    if not profile:
        raise HTTPException(status_code=502, detail="Could not fetch ORCID profile")

    if profile.get("name") and not author.name:
        author.name = profile["name"]
    if profile.get("affiliation") and not author.affiliation:
        author.affiliation = profile["affiliation"]

    await db.commit()
    return {"ok": True, "profile": profile}


@router.get("/api/authors/{author_id}/gap-check")
async def gap_check(author_id: int, db: AsyncSession = Depends(get_db)):
    """
    Compare ORCID works with local DB to find missing achievements.
    Returns works present in ORCID but NOT in local DB.
    """
    stmt = select(Author).where(Author.id == author_id).options(
        selectinload(Author.achievements)
    )
    result = await db.execute(stmt)
    author = result.scalar_one_or_none()
    if not author:
        raise HTTPException(status_code=404, detail="Not found")
    if not author.orcid:
        return {"ok": False, "message": "Author has no ORCID ID"}

    orcid_works = await orcid_get_works(author.orcid)
    if not orcid_works:
        return {"ok": True, "missing": [], "message": "No works found in ORCID"}

    # Collect local DOIs for this author
    local_dois = {a.doi.lower() for a in author.achievements if a.doi}
    local_titles = {a.title.lower() for a in author.achievements if a.title}

    missing = []
    for work in orcid_works:
        work_doi = (work.get("doi") or "").lower()
        work_title = (work.get("title") or "").lower()
        in_local = (
            (work_doi and work_doi in local_dois)
            or (work_title and work_title in local_titles)
        )
        if not in_local and work.get("title"):
            missing.append(work)

    return {
        "ok": True,
        "orcid_total": len(orcid_works),
        "local_total": len(author.achievements),
        "missing_count": len(missing),
        "missing": missing,
    }


@router.get("/api/orcid/search")
async def search_orcid(name: str, db: AsyncSession = Depends(get_db)):
    """Search ORCID for authors by name."""
    results = await orcid_search_author(name, limit=10)
    # Enrich with profile data
    enriched = []
    for r in results[:5]:  # limit API calls
        profile = await orcid_get_profile(r["orcid"])
        if profile:
            enriched.append(profile)
        else:
            enriched.append(r)
    return {"results": enriched}
