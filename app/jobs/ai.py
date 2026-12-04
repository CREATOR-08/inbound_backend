import logging

from app.jobs.reliability import log_job_failure

logger = logging.getLogger(__name__)


def tag_recent_untagged_emails_job(
    user_id: str,
    limit: int = 500,
    *,
    log_context: str | None = None,
) -> None:
    if log_context:
        logger.info(
            "%s event=ai_tag_job_started user_id=%s limit=%s",
            log_context,
            user_id,
            limit,
        )
    try:
        from app.api.routes.emails import tag_recent_untagged_emails

        tag_recent_untagged_emails(user_id, limit)
    except Exception as error:
        if log_context:
            logger.warning(
                "%s event=ai_tag_job_failed user_id=%s exception_type=%s",
                log_context,
                user_id,
                type(error).__name__,
            )
        log_job_failure(
            logger,
            "tag_recent_untagged_emails",
            error,
            user_id=user_id,
        )
        raise
    if log_context:
        logger.info(
            "%s event=ai_tag_job_completed user_id=%s",
            log_context,
            user_id,
        )
