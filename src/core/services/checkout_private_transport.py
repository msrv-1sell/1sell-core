"""Keep private adapter transport logs scoped to each provider call."""

import logging
from contextvars import ContextVar

_private_transport = ContextVar("checkout_private_transport", default=False)


def _transport_log_allowed(_record):
    return not _private_transport.get()


for _name in (
    "httpx", "httpx2", "httpcore", "httpcore.connection", "httpcore.connection_pool",
    "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks_proxy",
):
    logging.getLogger(_name).addFilter(_transport_log_allowed)


def call_adapter(method, context, request):
    # HTTP client diagnostics can include private provider references and headers.
    token = _private_transport.set(True)
    try:
        return method(context, request)
    finally:
        _private_transport.reset(token)
