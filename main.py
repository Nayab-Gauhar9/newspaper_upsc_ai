from contextlib import asynccontextmanager
import os
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from src.api.issues import router as issues_router
from src.api.articles import router as articles_router
from src.api.pyqs import router as pyqs_router
from src.api.daily_challenge import router as daily_challenge_router
from src.api.qreport import router as qreport_router
from src.api.daily_press import (
    close_telegram_client,
    router as daily_press_router,
)
from src.api.chat_agent import router as chat_agent_router
from src.api.creport import router as reports_router
from src.api.blueprint import router as blueprint_router
from src.api.social_cockpit import router as social_router
from src.api.payments import router as payments_router
from src.api.campaign_tracker import router as tracker_router
from src.api.entitlements import router as entitlements_router
from src.api.prelims_guess import public_router as prelims_guess_public_router
from src.api.prelims_guess import admin_router as prelims_guess_admin_router



@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await close_telegram_client()


app = FastAPI(
    title="UPSC Polity Living Dossiers API",
    description="Multi-source evolving current affairs graph backend for GS-II Mains",
    version="1.0.0",
    lifespan=lifespan,
)

# Enable CORS for FlutterFlow or frontend dashboards
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

os.makedirs(os.path.join("static", "social_previews"), exist_ok=True)

app.mount("/static", StaticFiles(directory="static"), name="static")
# Mount routes
app.include_router(issues_router)
app.include_router(articles_router)
app.include_router(pyqs_router)
app.include_router(daily_challenge_router, prefix="/api/v1")
app.include_router(qreport_router)
app.include_router(daily_press_router)
app.include_router(chat_agent_router)
app.include_router(reports_router)
app.include_router(blueprint_router)
app.include_router(social_router)
app.include_router(payments_router)
app.include_router(tracker_router)
app.include_router(entitlements_router)
app.include_router(prelims_guess_public_router)
app.include_router(prelims_guess_admin_router)

@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    return {"status": "ok"}


if __name__ == "__main__":
    # Pass the module import string "src.main:app" so auto-reload works properly
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8001,
        reload=True,
    )