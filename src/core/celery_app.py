"""Celery configuration and app instance"""
from __future__ import annotations

import os
from celery import Celery
from celery.schedules import crontab


# Redis URL from environment
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

# Create Celery app
celery_app = Celery(
    "core",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=[
        "src.core.tasks.cleanup",
        "src.core.tasks.exports",
        "src.core.tasks.media",
        "src.core.tasks.email",
        "src.core.tasks.hosting",
        "src.core.tasks.studio_release",
    ]
)

# Celery configuration
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_time_limit=3600,  # 1 hour max
    task_soft_time_limit=3300,  # 55 minutes soft limit
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=1000,
    result_expires=86400,  # Results expire after 24 hours
)

# Beat schedule for periodic tasks
celery_app.conf.beat_schedule = {
    "hosting-notifications": {
        "task": "src.core.tasks.hosting.collect_hosting_notifications",
        "schedule": crontab(minute="*/15"),
    },
    "cleanup-old-carts": {
        "task": "src.core.tasks.cleanup.cleanup_old_carts",
        "schedule": crontab(hour="2", minute="0"),  # Daily at 2:00 AM
    },
    "cleanup-expired-coupons": {
        "task": "src.core.tasks.cleanup.cleanup_expired_coupons",
        "schedule": crontab(hour="3", minute="0"),  # Daily at 3:00 AM
    },
    "cleanup-idempotency-keys": {
        "task": "src.core.tasks.cleanup.cleanup_idempotency_keys",
        "schedule": crontab(hour="4", minute="0"),  # Daily at 4:00 AM
    },
    "cleanup-orphaned-media": {
        "task": "src.core.tasks.cleanup.cleanup_orphaned_media",
        "schedule": crontab(hour="5", minute="0"),  # Daily at 5:00 AM
    },
    "batch-resize-images": {
        "task": "src.core.tasks.media.batch_resize_images",
        "schedule": crontab(hour="6", minute="0"),  # Daily at 6:00 AM
        "kwargs": {"entity_type": "product", "limit": 50},
    },
    "send-pending-emails": {
        "task": "src.core.tasks.email.send_pending_emails",
        "schedule": crontab(minute="*/5"),  # Каждые 5 минут
    },
    "send-high-priority-emails": {
        "task": "src.core.tasks.email.send_high_priority_emails",
        "schedule": crontab(minute="*"),  # Каждую минуту для быстрой доставки OTP
    },
}

if os.getenv("STUDIO_RELEASE_MTLS_ENABLED") == "1":
    celery_app.conf.beat_schedule["studio-onprem-release"] = {
        "task": "src.core.tasks.studio_release.refresh_onprem_release",
        "schedule": 30.0,
        "options": {"expires": 25},
    }

