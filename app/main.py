import sys
import asyncio
from contextlib import asynccontextmanager

if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from pathlib import Path
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from app.core.config import settings
from app.api.routes_health import router as health_router
from app.api.routes_analysis import router as analysis_router
from app.api.routes_topics import router as topics_router
from app.api.routes_content import router as content_router
from app.api.routes_agent import router as agent_router
from app.api.routes_local_site_crawler import router as local_crawl_router
from app.api.routes_publish import router as publish_router
from app.api.routes_feishu import router as feishu_router
from app.api.routes_xhs_service import router as xhs_service_router
from app.api.routes_research_session import router as research_session_router
from app.api.routes_creator_reference import router as creator_reference_router
from app.api.routes_own_account import router as own_account_router
from app.api.routes_own_account_audience import router as own_account_audience_router
from app.api.routes_module_b_analysis import router as module_b_analysis_router
from app.api.routes_module_b_experiment import router as module_b_experiment_router
from app.api.routes_creator_memory import router as creator_memory_router
from app.api.routes_direct import router as direct_router

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"
IMAGES_DIR = ROOT / "data" / "output" / "images"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 服务启动：残留 queued/running 任务无执行者，标为 interrupted
    try:
        from app.services.research.run_store import mark_stale_runs_interrupted

        touched = mark_stale_runs_interrupted()
        if touched:
            print(f"[ResearchRuns] marked interrupted: {len(touched)} run(s)", flush=True)
    except Exception as e:
        print(f"[ResearchRuns] startup interrupt scan failed: {e}", flush=True)
    try:
        from app.services.creator_reference_service import startup_interrupt

        cref_touched = startup_interrupt()
        if cref_touched:
            print(
                f"[CreatorReference] marked interrupted: {len(cref_touched)} job(s)",
                flush=True,
            )
    except Exception as e:
        print(f"[CreatorReference] startup interrupt scan failed: {e}", flush=True)
    yield


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    debug=settings.debug,
    description="AI-powered content mining and generation system for social media.",
    lifespan=lifespan,
)

app.include_router(health_router)
app.include_router(analysis_router)
app.include_router(topics_router)
app.include_router(content_router)
app.include_router(agent_router)
app.include_router(local_crawl_router)
app.include_router(publish_router)
app.include_router(feishu_router)
app.include_router(xhs_service_router)
app.include_router(research_session_router)
app.include_router(creator_reference_router)
app.include_router(own_account_router)
app.include_router(own_account_audience_router)
app.include_router(module_b_analysis_router)
app.include_router(module_b_experiment_router)
app.include_router(creator_memory_router)
app.include_router(direct_router)

IMAGES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

from fastapi.responses import RedirectResponse

@app.get("/", tags=["Root"])
def root():
    return RedirectResponse(url="/static/index.html")