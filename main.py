"""
Team Achievement Management System
-----------------------------------
Manages papers, patents, and awards with PDF parsing,
CrossRef/ORCID API enrichment, and gap detection.
"""
from dotenv import load_dotenv
load_dotenv()  # 读取同目录下的 .env 文件

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pathlib import Path

from database import init_db
from routers.achievements import router as achievements_router
from routers.authors import router as authors_router
from routers.journals import router as journals_router
from routers.fundings import router as fundings_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize DB on startup
    await init_db()
    # Ensure upload directory exists
    Path("uploads").mkdir(exist_ok=True)
    yield


app = FastAPI(
    title="成果管理系统",
    description="Team achievement management: papers, patents, awards",
    version="1.0.0",
    lifespan=lifespan,
)

# Static files
static_path = Path("static")
static_path.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

templates = Jinja2Templates(directory="templates")

# API Routers
app.include_router(achievements_router)
app.include_router(authors_router)
app.include_router(journals_router)
app.include_router(fundings_router)


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    return templates.TemplateResponse("dashboard.html", {
        "request": request, "active": "dashboard"
    })


@app.get("/achievements", response_class=HTMLResponse)
async def achievements_page(request: Request):
    return templates.TemplateResponse("achievements.html", {
        "request": request, "active": "achievements"
    })


@app.get("/achievements/{achievement_id}", response_class=HTMLResponse)
async def achievement_detail_page(request: Request, achievement_id: int):
    return templates.TemplateResponse("achievement_detail.html", {
        "request": request,
        "active": "achievements",
        "achievement_id": achievement_id,
    })


@app.get("/upload", response_class=HTMLResponse)
async def upload_page(request: Request):
    return templates.TemplateResponse("upload.html", {
        "request": request, "active": "upload"
    })


@app.get("/add", response_class=HTMLResponse)
async def add_page(request: Request):
    return templates.TemplateResponse("add.html", {
        "request": request, "active": "add"
    })


@app.get("/authors", response_class=HTMLResponse)
async def authors_page(request: Request):
    return templates.TemplateResponse("authors.html", {
        "request": request, "active": "authors"
    })


@app.get("/gap-check", response_class=HTMLResponse)
async def gap_check_page(request: Request):
    return templates.TemplateResponse("gap_check.html", {
        "request": request, "active": "gap"
    })


@app.get("/journals", response_class=HTMLResponse)
async def journals_page(request: Request):
    return templates.TemplateResponse("journals.html", {
        "request": request, "active": "journals"
    })


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
