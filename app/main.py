from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

load_dotenv()

from app.api.assist import router as assist_router  # noqa: E402  (needs the env loaded above)
from app.api.reviews import router as review_router  # noqa: E402

app = FastAPI(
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


@app.get("/health", tags=["Health"])
async def health():
    return {"status": "ok"}
