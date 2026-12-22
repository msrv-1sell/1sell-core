"""Refresh the configured self-hosted Studio release."""

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from ..celery_app import celery_app
from ..services import studio_design, studio_release, studio_release_onprem


@celery_app.task(ignore_result=True)
def refresh_onprem_release() -> str:
    if not studio_design.enabled() or not studio_release_onprem.enabled():
        return "disabled"
    try:
        return studio_release_onprem.refresh().status
    except (*studio_release._BAD_INPUT, HTTPException, SQLAlchemyError):
        return "unavailable"
