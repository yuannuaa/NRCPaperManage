from sqlalchemy import (
    Column, Integer, String, Float, Text, DateTime, Enum, ForeignKey, Table, text
)
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import DeclarativeBase, relationship
from sqlalchemy.ext.asyncio import async_sessionmaker
from datetime import datetime
import enum

DATABASE_URL = "sqlite+aiosqlite:///./paperlist.db"

engine = create_async_engine(DATABASE_URL, echo=False)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class AchievementType(str, enum.Enum):
    paper = "paper"
    patent = "patent"
    award = "award"
    other = "other"


# Many-to-many: Achievement <-> Author
achievement_author = Table(
    "achievement_author",
    Base.metadata,
    Column("achievement_id", Integer, ForeignKey("achievements.id"), primary_key=True),
    Column("author_id", Integer, ForeignKey("authors.id"), primary_key=True),
    Column("position", Integer, default=0),       # 0-based author order
    Column("is_corresponding", Integer, default=0),  # 1 = corresponding author
)


class Author(Base):
    __tablename__ = "authors"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    aliases = Column(Text, nullable=True)  # JSON list of alternative names (Chinese ↔ English)
    orcid = Column(String(50), unique=True, nullable=True, index=True)
    email = Column(String(200), nullable=True)
    affiliation = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    achievements = relationship(
        "Achievement", secondary=achievement_author, back_populates="authors"
    )


class Achievement(Base):
    __tablename__ = "achievements"

    id = Column(Integer, primary_key=True, index=True)
    type = Column(Enum(AchievementType), nullable=False, default=AchievementType.paper)

    # Common fields
    title = Column(String(1000), nullable=False)
    year = Column(Integer, nullable=True)
    abstract = Column(Text, nullable=True)
    keywords = Column(String(500), nullable=True)
    notes = Column(Text, nullable=True)

    # Funding info: JSON list of {funder, award_numbers, doi} stored as text
    funding = Column(Text, nullable=True)

    # Paper-specific
    doi = Column(String(200), unique=True, nullable=True, index=True)
    journal = Column(String(500), nullable=True)
    volume = Column(String(50), nullable=True)
    issue = Column(String(50), nullable=True)
    pages = Column(String(100), nullable=True)
    article_number = Column(String(100), nullable=True)   # 文章编码（无期卷号时用）
    pub_date = Column(String(50), nullable=True)           # 发表日期，精确到日或月
    publisher = Column(String(300), nullable=True)
    url = Column(String(500), nullable=True)

    # Patent-specific
    patent_number = Column(String(200), nullable=True, index=True)   # 授权专利号 (ZL...)
    publication_number = Column(String(200), nullable=True)           # 公开号 (CN...)
    patent_office = Column(String(100), nullable=True)  # CN, US, EP, etc.
    filing_date = Column(String(50), nullable=True)
    grant_date = Column(String(50), nullable=True)
    publication_date = Column(String(50), nullable=True)   # 公开日期
    certificate_number = Column(String(100), nullable=True)  # 证书号
    assignee = Column(String(500), nullable=True)
    # Patent attachment files (公开公告 / 授权公告)
    pub_announcement_filename = Column(String(500), nullable=True)
    pub_announcement_path = Column(String(500), nullable=True)
    grant_announcement_filename = Column(String(500), nullable=True)
    grant_announcement_path = Column(String(500), nullable=True)

    # Award-specific
    award_org = Column(String(300), nullable=True)
    award_level = Column(String(100), nullable=True)  # 国家级/省级/校级

    # Source tracking
    pdf_filename = Column(String(500), nullable=True)  # original filename (display)
    pdf_path = Column(String(500), nullable=True)       # sanitized filename on disk
    pdf_hash = Column(String(64), nullable=True, index=True)  # SHA-256 for dup detection
    source = Column(String(100), nullable=True)  # manual/pdf/crossref/orcid
    verified = Column(Integer, default=0)  # 0=unverified, 1=verified

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    authors = relationship(
        "Author", secondary=achievement_author, back_populates="achievements"
    )


class Fund(Base):
    """基金机构，如 国家自然科学基金、国家重点研发计划。"""
    __tablename__ = "funds"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(300), nullable=False, unique=True)
    aliases = Column(Text, nullable=True)   # JSON list，如 ["NSFC","国自然"]
    category = Column(String(50), nullable=True)  # 国家级/省级/国际/其他
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    grants = relationship("FundGrant", back_populates="fund", cascade="all, delete-orphan")


# Many-to-many: Achievement <-> FundGrant
achievement_grant = Table(
    "achievement_grant",
    Base.metadata,
    Column("achievement_id", Integer, ForeignKey("achievements.id", ondelete="CASCADE"), primary_key=True),
    Column("fund_grant_id", Integer, ForeignKey("fund_grants.id", ondelete="CASCADE"), primary_key=True),
)


class FundGrant(Base):
    """具体基金项目号，隶属于某个基金机构。统计以项目号为最小单元。"""
    __tablename__ = "fund_grants"

    id = Column(Integer, primary_key=True, index=True)
    fund_id = Column(Integer, ForeignKey("funds.id", ondelete="CASCADE"), nullable=False, index=True)
    number = Column(String(200), nullable=False)   # 项目号，如 62123456
    title = Column(String(500), nullable=True)     # 可选：项目名称
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    fund = relationship("Fund", back_populates="grants")


class Journal(Base):
    __tablename__ = "journals"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(300), nullable=False, unique=True)   # 期刊全称
    abbr = Column(String(100), nullable=True)                  # 缩写
    issn = Column(String(20), nullable=True)
    publisher = Column(String(300), nullable=True)

    # 影响因子
    impact_factor = Column(Float, nullable=True)
    if_year = Column(Integer, nullable=True)                   # IF 对应的年份

    # 收录数据库: JSON list, e.g. ["SCI","EI","Scopus"]
    databases = Column(Text, nullable=True)

    # 分区 (JCR/中科院): e.g. "Q1" / "中科院1区"
    quartile = Column(String(50), nullable=True)

    # 期刊类别: journal=期刊, conference=会议
    category = Column(String(20), nullable=True, default="journal")

    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Add columns introduced after initial schema (safe no-op if they exist)
        for stmt in [
            "ALTER TABLE achievements ADD COLUMN pdf_path VARCHAR(500)",
            "ALTER TABLE authors ADD COLUMN aliases TEXT",
            "ALTER TABLE journals ADD COLUMN category VARCHAR(20) DEFAULT 'journal'",
            "ALTER TABLE achievements ADD COLUMN publication_number VARCHAR(200)",
            "ALTER TABLE achievements ADD COLUMN publication_date VARCHAR(50)",
            "ALTER TABLE achievements ADD COLUMN certificate_number VARCHAR(100)",
            "ALTER TABLE achievements ADD COLUMN pub_announcement_filename VARCHAR(500)",
            "ALTER TABLE achievements ADD COLUMN pub_announcement_path VARCHAR(500)",
            "ALTER TABLE achievements ADD COLUMN grant_announcement_filename VARCHAR(500)",
            "ALTER TABLE achievements ADD COLUMN grant_announcement_path VARCHAR(500)",
            "CREATE TABLE IF NOT EXISTS funds (id INTEGER PRIMARY KEY, name VARCHAR(300) NOT NULL UNIQUE, aliases TEXT, category VARCHAR(50), notes TEXT, created_at DATETIME, updated_at DATETIME)",
            "CREATE TABLE IF NOT EXISTS fund_grants (id INTEGER PRIMARY KEY, fund_id INTEGER NOT NULL REFERENCES funds(id) ON DELETE CASCADE, number VARCHAR(200) NOT NULL, title VARCHAR(500), notes TEXT, created_at DATETIME)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_fund_grants_fund_number ON fund_grants(fund_id, number)",
            "CREATE TABLE IF NOT EXISTS achievement_grant (achievement_id INTEGER NOT NULL REFERENCES achievements(id) ON DELETE CASCADE, fund_grant_id INTEGER NOT NULL REFERENCES fund_grants(id) ON DELETE CASCADE, PRIMARY KEY(achievement_id, fund_grant_id))",
            "ALTER TABLE achievements ADD COLUMN article_number VARCHAR(100)",
            "ALTER TABLE achievements ADD COLUMN pub_date VARCHAR(50)",
            "ALTER TABLE achievements ADD COLUMN pdf_hash VARCHAR(64)",
        ]:
            try:
                await conn.execute(text(stmt))
            except Exception:
                pass  # column already exists


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
