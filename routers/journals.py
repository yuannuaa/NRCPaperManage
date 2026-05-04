"""
Journal management routes.
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_
from typing import Optional
import json
import re

from database import get_db, Journal, Achievement
from parsers.api_clients import crossref_search_journal

router = APIRouter()

KNOWN_DATABASES = ["SCI", "SCIE", "EI", "CSSCI", "CSCD", "北大核心", "Scopus", "ESCI", "A&HCI", "SSCI"]

# Keywords that suggest a venue is a conference rather than a journal
_CONF_KEYWORDS = re.compile(
    r'(?:conference|congress|symposium|workshop|proceedings|proc\.|会议|研讨|年会)',
    re.IGNORECASE,
)


def _guess_category(name: str) -> str:
    return "conference" if _CONF_KEYWORDS.search(name) else "journal"


def _serialize_journal(j: Journal, paper_count: int = 0) -> dict:
    dbs = []
    if j.databases:
        try:
            dbs = json.loads(j.databases)
        except Exception:
            dbs = []
    return {
        "id": j.id,
        "name": j.name,
        "abbr": j.abbr,
        "issn": j.issn,
        "publisher": j.publisher,
        "impact_factor": j.impact_factor,
        "if_year": j.if_year,
        "databases": dbs,
        "quartile": j.quartile,
        "category": j.category or "journal",
        "notes": j.notes,
        "paper_count": paper_count,
        "created_at": j.created_at.isoformat() if j.created_at else None,
        "updated_at": j.updated_at.isoformat() if j.updated_at else None,
    }


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------

@router.get("/api/journals")
async def list_journals(
    q: Optional[str] = None,
    db_filter: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 200,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Journal)
    if q:
        stmt = stmt.where(
            or_(Journal.name.ilike(f"%{q}%"), Journal.abbr.ilike(f"%{q}%"))
        )
    if db_filter:
        stmt = stmt.where(Journal.databases.ilike(f"%{db_filter}%"))
    if category:
        stmt = stmt.where(Journal.category == category)

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar()
    stmt = stmt.order_by(Journal.category, Journal.impact_factor.desc().nullslast(), Journal.name)
    stmt = stmt.limit(limit).offset(offset)
    journals = (await db.execute(stmt)).scalars().all()

    # Paper count per journal (match by name)
    names = [j.name for j in journals]
    counts: dict[str, int] = {}
    if names:
        rows = (await db.execute(
            select(Achievement.journal, func.count(Achievement.id))
            .where(Achievement.journal.in_(names))
            .group_by(Achievement.journal)
        )).all()
        counts = {r[0]: r[1] for r in rows}

    return {
        "total": total,
        "items": [_serialize_journal(j, counts.get(j.name, 0)) for j in journals],
        "known_databases": KNOWN_DATABASES,
    }


# ---------------------------------------------------------------------------
# Map endpoint: name → {databases, category, quartile} for all journals
# Used by achievements list to show badges without per-row requests
# ---------------------------------------------------------------------------

@router.get("/api/journals/map")
async def journals_map(db: AsyncSession = Depends(get_db)):
    """Return {journal_name: {databases, category, quartile, impact_factor}} for all journals."""
    rows = (await db.execute(
        select(Journal.name, Journal.databases, Journal.category, Journal.quartile, Journal.impact_factor)
    )).all()
    result = {}
    for r in rows:
        dbs = []
        if r.databases:
            try:
                dbs = json.loads(r.databases)
            except Exception:
                pass
        result[r.name] = {
            "databases": dbs,
            "category": r.category or "journal",
            "quartile": r.quartile,
            "impact_factor": r.impact_factor,
        }
    return result


# ---------------------------------------------------------------------------
# Suggest (autocomplete)
# ---------------------------------------------------------------------------

@router.get("/api/journals/suggest")
async def suggest_journals(q: str = "", db: AsyncSession = Depends(get_db)):
    if not q:
        return []
    rows = (await db.execute(
        select(Journal.id, Journal.name, Journal.impact_factor, Journal.category)
        .where(or_(Journal.name.ilike(f"%{q}%"), Journal.abbr.ilike(f"%{q}%")))
        .limit(10)
    )).all()
    return [{"id": r.id, "name": r.name, "impact_factor": r.impact_factor, "category": r.category} for r in rows]


# ---------------------------------------------------------------------------
# Sync from achievements
# ---------------------------------------------------------------------------

@router.post("/api/journals/sync")
async def sync_journals_from_achievements(db: AsyncSession = Depends(get_db)):
    """
    Scan all achievements for journal names and create Journal entries
    for any names not already in the journals table.
    Returns counts of created and skipped entries.
    """
    # All distinct non-null journal names in achievements
    rows = (await db.execute(
        select(Achievement.journal)
        .where(Achievement.journal.isnot(None), Achievement.journal != "")
        .distinct()
    )).scalars().all()

    # Existing journal names
    existing = set((await db.execute(select(Journal.name))).scalars().all())

    created = 0
    skipped = 0
    new_names = []
    for name in rows:
        name = name.strip()
        if not name or name in existing:
            skipped += 1
            continue
        new_names.append(name)
        existing.add(name)

    for name in new_names:
        j = Journal(
            name=name,
            category=_guess_category(name),
        )
        db.add(j)
        created += 1

    if created:
        await db.commit()

    return {"ok": True, "created": created, "skipped": skipped}


# ---------------------------------------------------------------------------
# Get / Create / Update / Delete
# ---------------------------------------------------------------------------

@router.post("/api/journals/{journal_id}/enrich")
async def enrich_journal(journal_id: int, db: AsyncSession = Depends(get_db)):
    """
    Query CrossRef to auto-fill ISSN and publisher for a journal.
    Does NOT overwrite existing non-null values.
    """
    j = (await db.execute(select(Journal).where(Journal.id == journal_id))).scalar_one_or_none()
    if not j:
        raise HTTPException(status_code=404, detail="Not found")

    info = await crossref_search_journal(j.name)
    if not info:
        return {"ok": False, "message": "CrossRef中未找到该期刊"}

    changed = {}
    if info.get("issn") and not j.issn:
        j.issn = info["issn"]
        changed["issn"] = info["issn"]
    if info.get("publisher") and not j.publisher:
        j.publisher = info["publisher"]
        changed["publisher"] = info["publisher"]

    if changed:
        await db.commit()

    count = (await db.execute(
        select(func.count(Achievement.id)).where(Achievement.journal == j.name)
    )).scalar()
    return {"ok": True, "changed": changed, "journal": _serialize_journal(j, count)}


@router.post("/api/journals/batch-enrich")
async def batch_enrich_journals(db: AsyncSession = Depends(get_db)):
    """
    Query CrossRef for all journals that are missing ISSN or publisher.
    Returns a summary of what was updated.
    """
    missing_info = (await db.execute(
        select(Journal).where(
            (Journal.issn.is_(None)) | (Journal.publisher.is_(None))
        )
    )).scalars().all()

    updated = 0
    skipped = 0
    for j in missing_info:
        info = await crossref_search_journal(j.name)
        if not info:
            skipped += 1
            continue
        changed = False
        if info.get("issn") and not j.issn:
            j.issn = info["issn"]
            changed = True
        if info.get("publisher") and not j.publisher:
            j.publisher = info["publisher"]
            changed = True
        if changed:
            updated += 1

    if updated:
        await db.commit()
    return {"ok": True, "updated": updated, "skipped": skipped, "total": len(missing_info)}


@router.get("/api/journals/{journal_id}")
async def get_journal(journal_id: int, db: AsyncSession = Depends(get_db)):
    j = (await db.execute(select(Journal).where(Journal.id == journal_id))).scalar_one_or_none()
    if not j:
        raise HTTPException(status_code=404, detail="Not found")
    count = (await db.execute(
        select(func.count(Achievement.id)).where(Achievement.journal == j.name)
    )).scalar()
    return _serialize_journal(j, count)


@router.post("/api/journals")
async def create_journal(data: dict, db: AsyncSession = Depends(get_db)):
    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="期刊名称不能为空")
    existing = (await db.execute(select(Journal).where(Journal.name == name))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="期刊名称已存在")

    dbs = data.get("databases") or []
    category = (data.get("category") or "").strip() or _guess_category(name)
    j = Journal(
        name=name,
        abbr=(data.get("abbr") or "").strip() or None,
        issn=(data.get("issn") or "").strip() or None,
        publisher=(data.get("publisher") or "").strip() or None,
        impact_factor=data.get("impact_factor") or None,
        if_year=data.get("if_year") or None,
        databases=json.dumps(dbs, ensure_ascii=False) if dbs else None,
        quartile=(data.get("quartile") or "").strip() or None,
        category=category,
        notes=(data.get("notes") or "").strip() or None,
    )
    db.add(j)
    await db.commit()
    await db.refresh(j)
    return _serialize_journal(j)


@router.put("/api/journals/{journal_id}")
async def update_journal(journal_id: int, data: dict, db: AsyncSession = Depends(get_db)):
    j = (await db.execute(select(Journal).where(Journal.id == journal_id))).scalar_one_or_none()
    if not j:
        raise HTTPException(status_code=404, detail="Not found")

    if "name" in data:
        name = (data["name"] or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="期刊名称不能为空")
        dup = (await db.execute(
            select(Journal).where(Journal.name == name, Journal.id != journal_id)
        )).scalar_one_or_none()
        if dup:
            raise HTTPException(status_code=409, detail="期刊名称已存在")
        j.name = name

    for field in ("abbr", "issn", "publisher", "quartile", "category", "notes"):
        if field in data:
            setattr(j, field, (data[field] or "").strip() or None)
    if "impact_factor" in data:
        j.impact_factor = data["impact_factor"] or None
    if "if_year" in data:
        j.if_year = data["if_year"] or None
    if "databases" in data:
        dbs = data["databases"] or []
        j.databases = json.dumps(dbs, ensure_ascii=False) if dbs else None

    await db.commit()
    count = (await db.execute(
        select(func.count(Achievement.id)).where(Achievement.journal == j.name)
    )).scalar()
    return _serialize_journal(j, count)


@router.delete("/api/journals/{journal_id}")
async def delete_journal(journal_id: int, db: AsyncSession = Depends(get_db)):
    j = (await db.execute(select(Journal).where(Journal.id == journal_id))).scalar_one_or_none()
    if not j:
        raise HTTPException(status_code=404, detail="Not found")
    await db.delete(j)
    await db.commit()
    return {"ok": True}
