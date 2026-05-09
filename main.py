"""
Team Achievement Management System
-----------------------------------
Manages papers, patents, and awards with PDF parsing,
CrossRef/ORCID API enrichment, and gap detection.
"""
from dotenv import load_dotenv
load_dotenv()  # 读取同目录下的 .env 文件

import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pathlib import Path
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from database import init_db
from routers.achievements import router as achievements_router
from routers.authors import router as authors_router
from routers.journals import router as journals_router
from routers.fundings import router as fundings_router
from auth import verify_password, update_password


# ---------------------------------------------------------------------------
# Auth middleware – redirect unauthenticated requests to /login
# ---------------------------------------------------------------------------

_PUBLIC_PATHS = {"/login"}
_PUBLIC_PREFIXES = ("/static",)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in _PUBLIC_PATHS or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            return await call_next(request)
        if not request.session.get("authenticated"):
            return RedirectResponse("/login", status_code=302)
        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    Path("uploads").mkdir(exist_ok=True)
    yield


app = FastAPI(
    title="成果管理系统",
    description="Team achievement management: papers, patents, awards",
    version="1.0.0",
    lifespan=lifespan,
)

# Session middleware must be added before auth middleware
_session_secret = os.environ.get("SESSION_SECRET", "change-me-in-env-file")
app.add_middleware(AuthMiddleware)
app.add_middleware(SessionMiddleware, secret_key=_session_secret, session_cookie="lab_session")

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
# Auth routes
# ---------------------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if request.session.get("authenticated"):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, password: str = Form(...)):
    if verify_password(password):
        request.session["authenticated"] = True
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse("login.html", {"request": request, "error": "密码错误，请重试"})


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=302)


@app.get("/change-password", response_class=HTMLResponse)
async def change_password_page(request: Request):
    return templates.TemplateResponse("change_password.html", {
        "request": request, "active": "change_password", "error": None, "success": False
    })


@app.post("/change-password", response_class=HTMLResponse)
async def change_password_submit(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    ctx = {"request": request, "active": "change_password", "error": None, "success": False}
    if not verify_password(current_password):
        ctx["error"] = "当前密码不正确"
        return templates.TemplateResponse("change_password.html", ctx)
    if new_password != confirm_password:
        ctx["error"] = "两次输入的新密码不一致"
        return templates.TemplateResponse("change_password.html", ctx)
    if len(new_password) < 6:
        ctx["error"] = "新密码至少需要 6 位"
        return templates.TemplateResponse("change_password.html", ctx)
    update_password(new_password)
    ctx["success"] = True
    return templates.TemplateResponse("change_password.html", ctx)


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
