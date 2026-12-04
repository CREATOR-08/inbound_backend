import logging
import os
import uuid
from time import perf_counter
import sentry_sdk
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sentry_sdk.integrations.logging import LoggingIntegration
from app.api.router import api_router
from app.api.routes.google_auth import demo_router
from app.core.redis import redis_connection
from app.db.database import engine
from app.db.database import (
    reset_database_request_context,
    set_database_request_context,
)



sentry_sdk.init(
    dsn="https://52ebbe3efdbf859c87cd38c96d8957c9@o4512522261364736.ingest.de.sentry.io/4512522307567696",
    # To customize collected data (user info, request bodies, AI inputs/outputs),
    # see https://docs.sentry.io/platforms/python/data-management/data-collected/
    # data_collection={"user_info": False},
    # Set traces_sample_rate to 1.0 to capture 100%
    # of transactions for tracing.
    traces_sample_rate=1.0,
    # Set profile_session_sample_rate to 1.0 to profile 100%
    # of profile sessions.
    profile_session_sample_rate=1.0,
    # Set profile_lifecycle to "trace" to automatically
    # run the profiler on when there is an active transaction
    profile_lifecycle="trace",
)
logger = logging.getLogger(__name__)
logger.info("Sentry initialized for inbound-backend")
application_logger = logging.getLogger("app")
application_logger.setLevel(logging.INFO)
if not application_logger.handlers:
    application_handler = logging.StreamHandler()
    application_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    application_logger.addHandler(application_handler)
application_logger.propagate = False

app = FastAPI(title="MailFlow Backend")
logger = logging.getLogger(__name__)

_TIMED_EMAIL_ENDPOINTS = {
    "/api/v1/emails/sync-initial/status": "get_initial_sync_status",
    "/api/v1/emails/sync-initial": "sync_initial_emails",
    "/api/v1/emails": "get_emails",
}


@app.middleware("http")
async def log_email_endpoint_timing(request, call_next):
    endpoint = _TIMED_EMAIL_ENDPOINTS.get(request.url.path)
    if (
        endpoint is None
        and request.url.path.startswith("/api/v1/emails/")
        and request.url.path.endswith("/body")
    ):
        endpoint = "email_body"
    if endpoint is None:
        return await call_next(request)

    request_id = uuid.uuid4().hex
    context_token = set_database_request_context(endpoint, request_id)
    started = perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        reset_database_request_context(context_token)
        logger.info(
            "email_endpoint_timing endpoint=%s total_endpoint_duration_ms=%.1f "
            "status_code=%s request_id=%s",
            endpoint,
            (perf_counter() - started) * 1000,
            status_code,
            request_id,
        )

DEFAULT_FRONTEND_ORIGINS = (
    "http://localhost:3000,"
    "https://inboundai.me"
)

frontend_origins = [
    origin.strip().rstrip("/")
    for origin in os.getenv("FRONTEND_ORIGINS", DEFAULT_FRONTEND_ORIGINS).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# Register routes
app.include_router(api_router)
app.include_router(demo_router, prefix="/api")

@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/warmup")
def warm_services():
    services = {}

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        services["database"] = "ready"
    except SQLAlchemyError:
        logger.exception("Service warm-up failed for database")
        services["database"] = "unavailable"

    try:
        redis_connection.ping()
        services["redis"] = "ready"
    except RedisError:
        logger.exception("Service warm-up failed for Redis")
        services["redis"] = "unavailable"

    if "unavailable" in services.values():
        raise HTTPException(
            status_code=503,
            detail={"status": "unavailable", "services": services},
        )

    return {"status": "ok", "services": services}


@app.get("/sentry-debug")
async def trigger_error():
    division_by_zero = 1 / 0