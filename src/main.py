import asyncio
from contextlib import asynccontextmanager
from typing import AsyncGenerator
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from api import router
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger


from cache import snapshot_cache
from config import CONFIG
import log

logger = log.setup_custom_logger(__name__)

def refresh_cache():
    return snapshot_cache.refresh()

@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    # Initialization is mandatory; never serve a silently recreated in-memory counter.
    await asyncio.get_running_loop().run_in_executor(None, snapshot_cache.stats_store.initialize)
    # Database reads and encoding run off the event loop.
    await asyncio.get_event_loop().run_in_executor(None, refresh_cache)
    scheduler = BackgroundScheduler()
    scheduler.add_job(refresh_cache, trigger=IntervalTrigger(seconds=CONFIG["cache"]["mod_cache_time"]), id="refresh_cache", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)

app = FastAPI(lifespan=lifespan, title='Fossic 公共索引', version='2',
    description='v1 每帖至多一条，v2 每作品一条。同类列表及补全候选随同一快照刷新。')
app.include_router(router, tags=["api"])
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["GET"], allow_headers=["*"])
app.add_middleware(TrustedHostMiddleware, allowed_hosts=CONFIG["allowed_hosts"])

@app.get("/", include_in_schema=False)
def read_root() -> RedirectResponse:
    return RedirectResponse(url="/status")

@app.get("/status")
def get_status():
    """各类含 Modding。count 为 v1 条数，thread_count 为两代可见 tid 并集，entry_count 为 v2 作品数，
    v1_only_count 为仅 v1 可见帖数，isolated_count 为含隔离异常的帖数（可能部分可见）。
    last_updated 为最近成功刷新 Unix 秒；cache.status 表示快照新鲜度。
    """
    return {
        "status": "ok",
        "docs_url": f"{CONFIG['fossic']['api_url']}/docs",
        "cache": snapshot_cache.get_status(),
    }
