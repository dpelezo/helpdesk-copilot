import asyncio
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

from app import tracing  # noqa: E402  (needs the env loaded above)
from app.api.assist import close as close_assist  # noqa: E402
from app.api.assist import copilot  # noqa: E402
from app.api.assist import router as assist_router  # noqa: E402
from app.api.reviews import router as review_router  # noqa: E402
from app.api.voice import router as voice_router  # noqa: E402

log = logging.getLogger("helpdesk")


async def _warm() -> None:
    try:
        await copilot()
    except Exception:  # logged by copilot(); requests retry it after a minute
        pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    """With ASSIST_WARM=1, build the copilot at startup (publishing and embedding the catalog takes a
    while), so the first visitor does not wait. /health answers meanwhile."""
    provider = tracing.setup()  # Langfuse when its keys are set; off otherwise
    log.info("tracing %s", f"to {os.environ.get('LANGFUSE_HOST', 'https://cloud.langfuse.com')}" if provider else "off")
    task = asyncio.create_task(_warm()) if os.environ.get("ASSIST_WARM") == "1" else None
    yield
    if task:
        task.cancel()
    await close_assist()
    if provider:
        provider.shutdown()  # sends any spans still queued


app = FastAPI(
    lifespan=lifespan,
    title="Helpdesk copilot API",
    description="Assist (route, diagnose or answer, with approvals) and the knowledge review.",
    version="0.2.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(review_router, prefix="/api/v1")
app.include_router(assist_router, prefix="/api/v1")
app.include_router(voice_router, prefix="/api/v1")


@app.get("/health", tags=["Health"])
async def health():
    return {"status": "ok"}
