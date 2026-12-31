"""Internal, opt-in adapter verification endpoint."""

from anyio import fail_after
from fastapi import APIRouter, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from ..services import checkout_payment_notifications as notifications

router = APIRouter(prefix=notifications.PATH, include_in_schema=False)
_RESPONSE_HEADERS = {"Cache-Control": "no-store"}


@router.post("/{route_id}", status_code=204)
async def receive(route_id: str, request: Request):
    route = notifications.route_for(route_id)
    if route is None:
        return Response(status_code=404, headers=_RESPONSE_HEADERS)
    forwarded = {}
    allowed_headers = {name.encode("ascii"): name for name in route.headers}
    for raw_name, value in request.scope["headers"]:
        name = allowed_headers.get(raw_name.lower())
        if name is not None:
            if name in forwarded or len(value) > 1024:
                return Response(status_code=400, headers=_RESPONSE_HEADERS)
            forwarded[name] = value.decode("latin-1")

    body = bytearray()
    try:
        with fail_after(3):
            async for part in request.stream():
                if len(body) + len(part) > notifications.MAX_BODY_BYTES:
                    return Response(status_code=413, headers=_RESPONSE_HEADERS)
                body.extend(part)
    except TimeoutError:
        return Response(status_code=408, headers=_RESPONSE_HEADERS)
    except ClientDisconnect:
        return Response(status_code=400, headers=_RESPONSE_HEADERS)
    accepted = bool(body) and await run_in_threadpool(notifications.verify_and_queue, route, bytes(body), forwarded)
    return Response(status_code=204 if accepted else 404, headers=_RESPONSE_HEADERS)
