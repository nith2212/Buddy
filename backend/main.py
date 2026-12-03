# Entry point for the Buddy FastAPI backend.
# Starts the app, creates all DB tables on startup, and mounts the routers.

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from auth import router as auth_router
from chat import router as chat_router
from cron import router as cron_router
from db import Base, add_missing_columns, engine
from echo_routes import router as echo_router
from me import router as me_router
from notifications.router import router as notifications_router
from tasks import router as tasks_router

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Create all tables defined in models.py if they don't exist yet.
    Base.metadata.create_all(bind=engine)
    # ...and add new columns to tables that already existed (db.ADDED_COLUMNS).
    for column in add_missing_columns():
        logging.getLogger(__name__).info("added column %s", column)
    yield


app = FastAPI(title="Buddy API", lifespan=lifespan)

# Server-issued token auth: POST /auth/anonymous.
app.include_router(auth_router)

# Notification routes: /devices/register, /checkin/action.
app.include_router(notifications_router)

# Tasks (POST/GET /tasks) and account deletion (DELETE /me).
app.include_router(tasks_router)
app.include_router(me_router)

# Cron-triggered endpoints (gated by X-Cron-Secret), called by cron-job.org.
app.include_router(cron_router)

# Chat with Buddy: POST /chat, POST /initiate, GET /chat/history.
app.include_router(chat_router)

# The user's Echo page: GET /echo/week (read-only).
app.include_router(echo_router)


# Liveness check: is the API up? No auth and no database, so it stays cheap. (It was a keep-warm ping
# while the API was on Render's free tier; Vercel doesn't sleep that way, so nothing needs to call it now.)
@app.get("/health")
def health():
    return {"ok": True}
