"""
基金管理路由。
三层结构：基金机构 (Fund) → 项目号 (FundGrant) → 关联成果 (achievement_grant)
统计以项目号为最小单元。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete
from typing import Optional
import json
import logging
from pathlib import Path

from database import get_db, Fund, FundGrant, achievement_grant, Achievement

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))


# ---------------------------------------------------------------------------
# HTML page
# ---------------------------------------------------------------------------

@router.get("/fundings", response_class=HTMLResponse)
async def fundings_page(request: Request):
    return templates.TemplateResponse("fundings.html", {"request": request, "active": "fundings"})


# ---------------------------------------------------------------------------
# GET /api/fundings  —  基金机构列表（带汇总统计）
# ---------------------------------------------------------------------------

@router.get("/api/fundings")
async def list_fundings(q: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    stmt = select(Fund).order_by(Fund.name)
    if q:
        stmt = stmt.where(Fund.name.ilike(f"%{q}%"))
    funds = (await db.execute(stmt)).scalars().all()

    # Per-fund: grant count + unique achievement count
    grant_counts = dict(
        (await db.execute(
            select(FundGrant.fund_id, func.count(FundGrant.id))
            .group_by(FundGrant.fund_id)
        )).all()
    )
    # achievement count via achievement_grant join
    ach_counts = dict(
        (await db.execute(
            select(FundGrant.fund_id, func.count(achievement_grant.c.achievement_id.distinct()))
            .join(achievement_grant, FundGrant.id == achievement_grant.c.fund_grant_id)
            .group_by(FundGrant.fund_id)
        )).all()
    )

    result = []
    for f in funds:
        result.append({
            "id": f.id,
            "name": f.name,
            "aliases": json.loads(f.aliases) if f.aliases else [],
            "category": f.category,
            "notes": f.notes,
            "grant_count": grant_counts.get(f.id, 0),
            "achievement_count": ach_counts.get(f.id, 0),
        })
    return {"total": len(result), "items": result}


# ---------------------------------------------------------------------------
# GET /api/fundings/{id}/grants  —  某机构下的所有项目号及成果数
# ---------------------------------------------------------------------------

@router.get("/api/fundings/{fund_id}/grants")
async def list_fund_grants(fund_id: int, db: AsyncSession = Depends(get_db)):
    f = (await db.execute(select(Fund).where(Fund.id == fund_id))).scalar_one_or_none()
    if not f:
        raise HTTPException(status_code=404, detail="Not found")

    grants = (await db.execute(
        select(FundGrant).where(FundGrant.fund_id == fund_id).order_by(FundGrant.number)
    )).scalars().all()

    # achievement count per grant
    ach_map = dict(
        (await db.execute(
            select(achievement_grant.c.fund_grant_id,
                   func.count(achievement_grant.c.achievement_id))
            .where(achievement_grant.c.fund_grant_id.in_([g.id for g in grants]))
            .group_by(achievement_grant.c.fund_grant_id)
        )).all()
    ) if grants else {}

    return {
        "fund_id": f.id,
        "fund_name": f.name,
        "items": [
            {
                "id": g.id,
                "number": g.number,
                "title": g.title,
                "notes": g.notes,
                "achievement_count": ach_map.get(g.id, 0),
            }
            for g in grants
        ],
    }


# ---------------------------------------------------------------------------
# GET /api/fundings/grants  —  所有项目号统计（按成果数倒序）
# ---------------------------------------------------------------------------

@router.get("/api/fundings/grants")
async def list_all_grants(q: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    stmt = (
        select(FundGrant, Fund.name.label("fund_name"), Fund.category.label("fund_category"))
        .join(Fund, FundGrant.fund_id == Fund.id)
        .order_by(FundGrant.number)
    )
    if q:
        stmt = stmt.where(FundGrant.number.ilike(f"%{q}%"))
    rows = (await db.execute(stmt)).all()

    grant_ids = [r.FundGrant.id for r in rows]
    ach_map = {}
    if grant_ids:
        ach_map = dict(
            (await db.execute(
                select(achievement_grant.c.fund_grant_id,
                       func.count(achievement_grant.c.achievement_id))
                .where(achievement_grant.c.fund_grant_id.in_(grant_ids))
                .group_by(achievement_grant.c.fund_grant_id)
            )).all()
        )

    items = [
        {
            "id": r.FundGrant.id,
            "number": r.FundGrant.number,
            "title": r.FundGrant.title,
            "notes": r.FundGrant.notes,
            "fund_id": r.FundGrant.fund_id,
            "fund_name": r.fund_name,
            "fund_category": r.fund_category,
            "achievement_count": ach_map.get(r.FundGrant.id, 0),
        }
        for r in rows
    ]
    # Sort by achievement_count desc
    items.sort(key=lambda x: x["achievement_count"], reverse=True)
    return {"total": len(items), "items": items}


# ---------------------------------------------------------------------------
# GET /api/fundings/grants/{id}/achievements  —  项目号关联的成果列表
# ---------------------------------------------------------------------------

@router.get("/api/fundings/grants/{grant_id}/achievements")
async def grant_achievements(grant_id: int, db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(Achievement.id, Achievement.title, Achievement.year, Achievement.type)
        .join(achievement_grant, Achievement.id == achievement_grant.c.achievement_id)
        .where(achievement_grant.c.fund_grant_id == grant_id)
        .order_by(Achievement.year.desc())
    )).all()
    return {
        "items": [
            {"id": r.id, "title": r.title, "year": r.year, "type": r.type}
            for r in rows
        ]
    }


# ---------------------------------------------------------------------------
# POST /api/fundings  —  新建基金机构
# ---------------------------------------------------------------------------

@router.post("/api/fundings")
async def create_fund(data: dict, db: AsyncSession = Depends(get_db)):
    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="名称不能为空")
    if (await db.execute(select(Fund).where(func.lower(Fund.name) == name.lower()))).scalar_one_or_none():
        raise HTTPException(status_code=409, detail="同名基金机构已存在")
    aliases = data.get("aliases") or []
    f = Fund(
        name=name,
        aliases=json.dumps(aliases, ensure_ascii=False) if aliases else None,
        category=data.get("category") or None,
        notes=data.get("notes") or None,
    )
    db.add(f)
    await db.commit()
    return {"id": f.id, "name": f.name}


# ---------------------------------------------------------------------------
# PUT /api/fundings/{id}  —  更新基金机构
# ---------------------------------------------------------------------------

@router.put("/api/fundings/{fund_id}")
async def update_fund(fund_id: int, data: dict, db: AsyncSession = Depends(get_db)):
    f = (await db.execute(select(Fund).where(Fund.id == fund_id))).scalar_one_or_none()
    if not f:
        raise HTTPException(status_code=404, detail="Not found")
    old_name = f.name
    if data.get("name"):
        f.name = data["name"].strip()
    if "aliases" in data:
        aliases = data["aliases"] or []
        f.aliases = json.dumps(aliases, ensure_ascii=False) if aliases else None
    if "category" in data:
        f.category = data.get("category") or None
    if "notes" in data:
        f.notes = data.get("notes") or None
    if old_name != f.name:
        await _rename_funder_in_achievements(db, old_name, f.name)
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# DELETE /api/fundings/{id}
# ---------------------------------------------------------------------------

@router.delete("/api/fundings/{fund_id}")
async def delete_fund(fund_id: int, db: AsyncSession = Depends(get_db)):
    f = (await db.execute(select(Fund).where(Fund.id == fund_id))).scalar_one_or_none()
    if not f:
        raise HTTPException(status_code=404, detail="Not found")
    await db.delete(f)
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# POST /api/fundings/merge  —  合并两个基金机构
# ---------------------------------------------------------------------------

@router.post("/api/fundings/merge")
async def merge_funds(data: dict, db: AsyncSession = Depends(get_db)):
    source_id = data.get("source_id")
    target_id = data.get("target_id")
    if not source_id or not target_id or source_id == target_id:
        raise HTTPException(status_code=400, detail="需要不同的 source_id 和 target_id")

    source = (await db.execute(select(Fund).where(Fund.id == source_id))).scalar_one_or_none()
    target = (await db.execute(select(Fund).where(Fund.id == target_id))).scalar_one_or_none()
    if not source or not target:
        raise HTTPException(status_code=404, detail="Fund not found")

    source_names = {source.name}
    if source.aliases:
        try:
            source_names.update(json.loads(source.aliases))
        except Exception:
            pass

    # Merge aliases
    target_aliases: list[str] = []
    if target.aliases:
        try:
            target_aliases = json.loads(target.aliases)
        except Exception:
            pass
    for n in source_names:
        if n != target.name and n not in target_aliases:
            target_aliases.append(n)
    target.aliases = json.dumps(target_aliases, ensure_ascii=False) if target_aliases else None

    # Re-parent source's FundGrant records to target
    # If target already has a grant with the same number, merge links
    source_grants = (await db.execute(
        select(FundGrant).where(FundGrant.fund_id == source_id)
    )).scalars().all()

    for sg in source_grants:
        # Look for matching grant in target
        tg = (await db.execute(
            select(FundGrant).where(
                FundGrant.fund_id == target_id,
                func.lower(FundGrant.number) == sg.number.lower(),
            )
        )).scalar_one_or_none()

        if tg:
            # Redirect achievement_grant links to target grant
            ach_ids = (await db.execute(
                select(achievement_grant.c.achievement_id)
                .where(achievement_grant.c.fund_grant_id == sg.id)
            )).scalars().all()
            for aid in ach_ids:
                exists = (await db.execute(
                    select(achievement_grant).where(
                        achievement_grant.c.achievement_id == aid,
                        achievement_grant.c.fund_grant_id == tg.id,
                    )
                )).first()
                if not exists:
                    await db.execute(achievement_grant.insert().values(
                        achievement_id=aid, fund_grant_id=tg.id
                    ))
            await db.execute(
                delete(achievement_grant).where(achievement_grant.c.fund_grant_id == sg.id)
            )
            await db.delete(sg)
        else:
            # Simply re-parent
            sg.fund_id = target_id

    # Update Achievement.funding JSON
    updated = 0
    rows = (await db.execute(
        select(Achievement.id, Achievement.funding).where(Achievement.funding.isnot(None))
    )).all()
    for aid, funding_json in rows:
        try:
            items: list[dict] = json.loads(funding_json)
        except Exception:
            continue
        changed = False
        merged_items: list[dict] = []
        for item in items:
            if item.get("funder", "") in source_names:
                existing = next((x for x in merged_items if x.get("funder") == target.name), None)
                if existing:
                    nums = set(existing["award_numbers"]) | set(item.get("award_numbers", []))
                    existing["award_numbers"] = sorted(nums)
                else:
                    merged_items.append({"funder": target.name, "award_numbers": item.get("award_numbers", [])})
                changed = True
            else:
                merged_items.append(item)
        if changed:
            a = (await db.execute(select(Achievement).where(Achievement.id == aid))).scalar_one_or_none()
            if a:
                a.funding = json.dumps(merged_items, ensure_ascii=False)
                updated += 1

    await db.delete(source)
    await db.commit()
    return {"ok": True, "updated_achievements": updated, "target": target.name}


# ---------------------------------------------------------------------------
# PUT /api/fundings/grants/{id}  —  修改项目号信息
# ---------------------------------------------------------------------------

@router.put("/api/fundings/grants/{grant_id}")
async def update_grant(grant_id: int, data: dict, db: AsyncSession = Depends(get_db)):
    g = (await db.execute(select(FundGrant).where(FundGrant.id == grant_id))).scalar_one_or_none()
    if not g:
        raise HTTPException(status_code=404, detail="Not found")

    old_number = g.number
    old_fund_id = g.fund_id
    if data.get("number"):
        g.number = data["number"].strip()
    if "fund_id" in data and data["fund_id"]:
        g.fund_id = int(data["fund_id"])
    if "title" in data:
        g.title = data.get("title") or None
    if "notes" in data:
        g.notes = data.get("notes") or None

    # Update Achievement.funding JSON if number or fund changed
    if g.number != old_number or g.fund_id != old_fund_id:
        old_fund = (await db.execute(select(Fund).where(Fund.id == old_fund_id))).scalar_one_or_none()
        new_fund = (await db.execute(select(Fund).where(Fund.id == g.fund_id))).scalar_one_or_none()
        if old_fund and new_fund:
            await _rename_grant_in_achievements(db, old_fund.name, old_number, new_fund.name, g.number)

    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# DELETE /api/fundings/grants/{id}
# ---------------------------------------------------------------------------

@router.delete("/api/fundings/grants/{grant_id}")
async def delete_grant(grant_id: int, db: AsyncSession = Depends(get_db)):
    g = (await db.execute(select(FundGrant).where(FundGrant.id == grant_id))).scalar_one_or_none()
    if not g:
        raise HTTPException(status_code=404, detail="Not found")
    await db.execute(delete(achievement_grant).where(achievement_grant.c.fund_grant_id == grant_id))
    await db.delete(g)
    await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# POST /api/fundings/grants/merge  —  合并两个项目号
# Body: {source_id, target_id}
# ---------------------------------------------------------------------------

@router.post("/api/fundings/grants/merge")
async def merge_grants(data: dict, db: AsyncSession = Depends(get_db)):
    source_id = data.get("source_id")
    target_id = data.get("target_id")
    if not source_id or not target_id or source_id == target_id:
        raise HTTPException(status_code=400, detail="需要不同的 source_id 和 target_id")

    source = (await db.execute(select(FundGrant).where(FundGrant.id == source_id))).scalar_one_or_none()
    target = (await db.execute(select(FundGrant).where(FundGrant.id == target_id))).scalar_one_or_none()
    if not source or not target:
        raise HTTPException(status_code=404, detail="Grant not found")

    # Re-link all source's achievement links to target
    ach_ids = (await db.execute(
        select(achievement_grant.c.achievement_id)
        .where(achievement_grant.c.fund_grant_id == source_id)
    )).scalars().all()

    for aid in ach_ids:
        exists = (await db.execute(
            select(achievement_grant).where(
                achievement_grant.c.achievement_id == aid,
                achievement_grant.c.fund_grant_id == target_id,
            )
        )).first()
        if not exists:
            await db.execute(achievement_grant.insert().values(
                achievement_id=aid, fund_grant_id=target_id
            ))

    # Update Achievement.funding JSON: replace source number with target number under same funder
    source_fund = (await db.execute(select(Fund).where(Fund.id == source.fund_id))).scalar_one_or_none()
    target_fund = (await db.execute(select(Fund).where(Fund.id == target.fund_id))).scalar_one_or_none()
    if source_fund and target_fund:
        await _rename_grant_in_achievements(db, source_fund.name, source.number, target_fund.name, target.number)

    await db.execute(delete(achievement_grant).where(achievement_grant.c.fund_grant_id == source_id))
    await db.delete(source)
    await db.commit()
    return {"ok": True, "merged_count": len(ach_ids)}


# ---------------------------------------------------------------------------
# POST /api/fundings/sync  —  从 Achievement.funding JSON 重建规范化表
# ---------------------------------------------------------------------------

@router.post("/api/fundings/sync")
async def sync_fundings(db: AsyncSession = Depends(get_db)):
    """
    Rebuild Fund + FundGrant + achievement_grant from Achievement.funding JSON.
    Preserves existing Fund records; only adds missing ones.
    """
    rows = (await db.execute(
        select(Achievement.id, Achievement.funding).where(Achievement.funding.isnot(None))
    )).all()

    new_funds = 0
    new_grants = 0
    new_links = 0

    for ach_id, funding_json in rows:
        try:
            items: list[dict] = json.loads(funding_json)
        except Exception:
            continue

        for item in items:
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
                new_funds += 1

            for number in numbers:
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
                    new_grants += 1

                exists = (await db.execute(
                    select(achievement_grant).where(
                        achievement_grant.c.achievement_id == ach_id,
                        achievement_grant.c.fund_grant_id == grant.id,
                    )
                )).first()
                if not exists:
                    await db.execute(achievement_grant.insert().values(
                        achievement_id=ach_id, fund_grant_id=grant.id
                    ))
                    new_links += 1

    await db.commit()
    return {"ok": True, "new_funds": new_funds, "new_grants": new_grants, "new_links": new_links}


# ---------------------------------------------------------------------------
# POST /api/fundings/normalize  —  按别名规范化所有 Achievement.funding
# ---------------------------------------------------------------------------

@router.post("/api/fundings/normalize")
async def normalize_fundings(db: AsyncSession = Depends(get_db)):
    funds = (await db.execute(select(Fund))).scalars().all()
    if not funds:
        return {"ok": True, "updated": 0, "message": "基金表为空"}

    lookup: dict[str, str] = {}
    for f in funds:
        lookup[f.name.lower()] = f.name
        if f.aliases:
            try:
                for alias in json.loads(f.aliases):
                    lookup[alias.lower()] = f.name
            except Exception:
                pass

    rows = (await db.execute(
        select(Achievement.id, Achievement.funding).where(Achievement.funding.isnot(None))
    )).all()
    updated = 0
    for aid, funding_json in rows:
        try:
            items: list[dict] = json.loads(funding_json)
        except Exception:
            continue
        changed = False
        new_items: list[dict] = []
        for item in items:
            raw = item.get("funder", "")
            canonical = lookup.get(raw.lower())
            if canonical and canonical != raw:
                new_items.append({"funder": canonical, "award_numbers": item.get("award_numbers", [])})
                changed = True
            else:
                new_items.append(item)
        if changed:
            a = (await db.execute(select(Achievement).where(Achievement.id == aid))).scalar_one_or_none()
            if a:
                a.funding = json.dumps(new_items, ensure_ascii=False)
                updated += 1

    await db.commit()
    # Re-sync grant links after normalization
    if updated:
        await sync_fundings(db)
    return {"ok": True, "updated": updated}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

async def _rename_funder_in_achievements(db: AsyncSession, old_name: str, new_name: str):
    rows = (await db.execute(
        select(Achievement.id, Achievement.funding).where(Achievement.funding.isnot(None))
    )).all()
    for aid, funding_json in rows:
        try:
            items = json.loads(funding_json)
        except Exception:
            continue
        changed = False
        for item in items:
            if item.get("funder") == old_name:
                item["funder"] = new_name
                changed = True
        if changed:
            a = (await db.execute(select(Achievement).where(Achievement.id == aid))).scalar_one_or_none()
            if a:
                a.funding = json.dumps(items, ensure_ascii=False)


async def _rename_grant_in_achievements(
    db: AsyncSession,
    old_funder: str, old_number: str,
    new_funder: str, new_number: str,
):
    rows = (await db.execute(
        select(Achievement.id, Achievement.funding).where(Achievement.funding.isnot(None))
    )).all()
    for aid, funding_json in rows:
        try:
            items = json.loads(funding_json)
        except Exception:
            continue
        changed = False
        for item in items:
            if item.get("funder") == old_funder and old_number in item.get("award_numbers", []):
                nums = item["award_numbers"]
                nums = [new_number if n == old_number else n for n in nums]
                item["award_numbers"] = nums
                if new_funder != old_funder:
                    item["funder"] = new_funder
                changed = True
        if changed:
            a = (await db.execute(select(Achievement).where(Achievement.id == aid))).scalar_one_or_none()
            if a:
                a.funding = json.dumps(items, ensure_ascii=False)
