"""One model turn through GitSell, with screening and SaaS budget settlement."""

import logging
import os
import re
from typing import TypeVar
from urllib.parse import urljoin
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from ..api.ai_budget import (
    MAX_GITSELL_AMOUNT, ReservationRequest, SettlementRequest,
    reserve_budget, settle_budget, settle_model_usage,
)
from .hosting import MAX_AI_TOKENS, RESERVATION_TOKENS
from .saas_legal import model_calls_allowed

logger = logging.getLogger(__name__)
MAX_OUTPUT_TOKENS = 380
Output = TypeVar("Output", bound=BaseModel)


def configured_model() -> str | None:
    return os.getenv("AI_ASSISTANT_MODEL") if model_calls_allowed() and os.getenv("AI_ASSISTANT_PROVIDER_KEY") else None


def provider_text_screening() -> bool:
    return os.getenv("AI_ASSISTANT_TEXT_SCREENING") == "provider"


def _gitsell_integer(value: str) -> int | None:
    if not re.fullmatch(r"[0-9]+", value):
        return None
    digits = value.lstrip("0") or "0"
    if len(digits) > 19:
        return None
    quantity = int(digits)
    return quantity if quantity <= MAX_GITSELL_AMOUNT else None


def configured_credit_price() -> int | None:
    return _gitsell_integer(os.getenv("AI_ASSISTANT_GITSELL_MICRORUBLES_PER_CREDIT", "")) or None


async def run_model(tenant_id: str, model_name: str, input_text: str, instructions: str,
                    output_type: type[Output]) -> Output:
    if not model_calls_allowed():
        raise HTTPException(403, detail={"code": "ai_budget_unavailable"})
    from agents import Agent, ModelSettings, OpenAIResponsesModel, RunConfig, Runner
    from agents.exceptions import AgentsException
    from openai import AsyncOpenAI, OpenAIError

    event_id = uuid4()
    price = configured_credit_price()
    await run_in_threadpool(
        reserve_budget, tenant_id, ReservationRequest(event_id=event_id, max_tokens=RESERVATION_TOKENS),
        gitsell_microrubles_per_credit=price,
    )
    base_url = os.getenv("AI_ASSISTANT_PROVIDER_URL", "https://gitsell.ru/api/v1")
    started_model = False
    tokens = None
    credits = None

    async def record_usage(upstream: httpx.Response):
        nonlocal tokens, credits
        request = upstream.request
        if (upstream.is_success and request.method == "POST" and request.url == responses_url
                and request.headers.get("X-Request-ID") == str(event_id)):
            await upstream.aread()
            try:
                total = (upstream.json().get("usage") or {}).get("total_tokens")
            except (ValueError, AttributeError):
                return
            if type(total) is int and 0 <= total <= MAX_AI_TOKENS:
                tokens = total
                billed = upstream.headers.get_list("X-Gitsell-Tokens-Spent")
                credits = _gitsell_integer(billed[0].strip(" \t")) if len(billed) == 1 else None

    try:
        responses_url = httpx.URL(base_url.rstrip("/") + "/responses")
        async with httpx.AsyncClient(timeout=20, event_hooks={"response": [record_usage]}) as transport:
            query = input_text
            if not provider_text_screening():
                privacy = await transport.post(urljoin(base_url, "/api/ai-proxy/privacy/check-text"),
                                               json={"text": input_text}, timeout=6)
                privacy.raise_for_status()
                screened = privacy.json()
                query = (screened.get("masked_text") if isinstance(screened, dict)
                         and screened.get("foreign_transfer") is False else None)
            if not isinstance(query, str) or not query.strip() or len(query) > 360:
                raise HTTPException(502, detail={"code": "assistant_screening_unavailable"})
            client = AsyncOpenAI(
                api_key=os.environ["AI_ASSISTANT_PROVIDER_KEY"],
                base_url=base_url,
                http_client=transport, max_retries=0, timeout=20,
            )
            agent = Agent(
                name="1sell assistant", instructions=instructions, output_type=output_type,
                model=OpenAIResponsesModel(model=model_name, openai_client=client),
                model_settings=ModelSettings(max_tokens=MAX_OUTPUT_TOKENS, store=False,
                                             extra_headers={"X-Request-ID": str(event_id)}),
            )
            started_model = True  # A failed transmission may still have reached the provider.
            result = await Runner.run(agent, input=query, max_turns=1,
                                      run_config=RunConfig(tracing_disabled=True))
    except (AgentsException, OpenAIError, httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        logger.warning("Assistant model failed", extra={"event_id": str(event_id), "error_type": type(error).__name__})
        raise HTTPException(502, detail={"code": "assistant_model_unavailable"}) from None
    finally:
        if not started_model:
            await run_in_threadpool(settle_budget, tenant_id, event_id, SettlementRequest(tokens=0, cost_microrubles=0))
        elif tokens is not None:
            await run_in_threadpool(settle_model_usage, tenant_id, event_id, tokens=tokens, gitsell_credits=credits)
            logger.info("Assistant model usage", extra={"event_id": str(event_id), "tokens": tokens, "gitsell_credits": credits})
    if tokens is None:
        raise HTTPException(502, detail={"code": "assistant_usage_unavailable"})

    return result.final_output_as(output_type)
