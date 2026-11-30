import logging
import os
import uuid
from time import perf_counter
import sentry_sdk
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api.router import api_router
from app.api.routes.google_auth import demo_router
from app.db.database import (
    reset_database_request_context,
    set_database_request_context,
)


# Send logs directly to Sentry
sentry_sdk.logger.info('This is an info log message')
sentry_sdk.logger.warning('This is a warning message')
sentry_sdk.logger.error('This is an error message')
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

# frontend_origins = [
#     origin.strip().rstrip("/")
#     for origin in os.getenv(
#         "FRONTEND_ORIGINS",
#         "https://inbound-opal.vercel.app,http://localhost:3000",
#     ).split(",")
#     if origin.strip()
# ]
frontend_origins = [
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "FRONTEND_ORIGINS",
        "http://localhost:3000",
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins,
    allow_credentials=False,
    allow_methods=[
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "OPTIONS",
    ],
    allow_headers=[
        "Authorization",
        "Content-Type",
    ],
)

# Register routes
app.include_router(api_router)
app.include_router(demo_router, prefix="/api")

@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/sentry-debug")
async def trigger_error():
    division_by_zero = 1 / 0