FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=on \
    PIP_NO_CACHE_DIR=off \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /app

# System deps that are reasonable for builds and lint/test
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    make \
    git \
    ffmpeg \
  && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt \
    && pip install PyYAML ruff pytest

# Project files mounted via volume in compose; copy for image completeness
COPY . .
RUN python scripts/sync_storefront_policies.py

# Default command is a no-op; compose will override
CMD ["sleep", "infinity"]


