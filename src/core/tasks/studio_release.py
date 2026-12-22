"""Refresh the configured self-hosted Studio release."""

from collections import Counter

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from ..celery_app import celery_app
from ..services import studio_design, studio_release, studio_release_onprem


def _refresh(tenant_id=None) -> str:
    try:
        return studio_release_onprem.refresh(tenant_id).status
    except (*studio_release._BAD_INPUT, HTTPException, SQLAlchemyError):
        return "unavailable"


@celery_app.task(ignore_result=True)
def refresh_onprem_release() -> str | dict[str, int]:
    if not studio_design.enabled() or not studio_release_onprem.enabled():
        return "disabled"
    if not studio_release_onprem.registered_mode():
        return _refresh()
    try:
        stores = studio_release_onprem.registered_stores()
    except ValueError:
        return "unavailable"
    return dict(Counter(_refresh(tenant_id) for tenant_id in stores))
