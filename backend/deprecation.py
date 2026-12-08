"""The deprecation marker for the endpoints the lifecycle facade replaces.

Why this module exists
----------------------
``POST /api/plan/{plan_id}/lifecycle/start`` and ``.../lifecycle/stop`` are
the plan-level facade: one URL says "start this plan" or "stop this plan",
and the backend decides whether that means the execution side or the
verification side. The four endpoints that came before them —
``/api/execution/{id}/start``, ``/api/execution/{id}/stop``,
``/api/verification/{id}/start``, ``/api/verification/{id}/stop`` — say the
same thing with the branch **written into the URL**, so every caller has to
know which side it wants before it can pick an endpoint.

They are **not removed**. Something outside this repository may still call
them, and a deprecation that deletes the route turns "you should stop using
this" into "you are broken now". What they gain is a marker that says so
where a caller can actually see it.

The marker, in three places
---------------------------
1. **The response header** (``Deprecation: true``) — the one a caller can
   read without changing anything. Set on the response the route returns.
2. **The OpenAPI document** (``deprecated: true`` on the operation) — the
   one a client generator reads. Set by the route decorator.
3. **A warning in the log** — the one an operator sees when the fleet
   still calls the old URL. Same shape as the phase-vocabulary deprecation
   (``phase_vocabulary.log_deprecated_ready``): the message names what is
   deprecated, what to use instead, and the plan it happened on, and the
   same three values ride along as structured fields.

Nothing here changes a response **body**: the four endpoints keep answering
exactly what they answered before, so a caller that ignores the marker
keeps working.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi.routing import APIRoute

__all__ = [
    "DEPRECATION_HEADER",
    "DEPRECATION_VALUE",
    "DeprecatedAPIRoute",
    "LIFECYCLE_START_PATH",
    "LIFECYCLE_STOP_PATH",
    "log_deprecated_endpoint",
]

#: The response header that carries the marker. Named after the HTTP
#: "Deprecation" header (RFC 8594) so a caller that already looks for it
#: finds it.
DEPRECATION_HEADER = "Deprecation"

#: The header's value. ``true`` — the marker is a fact, not a date.
DEPRECATION_VALUE = "true"

#: The successor of the two start endpoints.
LIFECYCLE_START_PATH = "/api/plan/{plan_id}/lifecycle/start"

#: The successor of the two stop endpoints.
LIFECYCLE_STOP_PATH = "/api/plan/{plan_id}/lifecycle/stop"


def log_deprecated_endpoint(
    logger: logging.Logger,
    endpoint: str,
    successor: str,
    plan_id: Optional[str],
) -> None:
    """Leave the warning that says which endpoint is on its way out.

    The message names the endpoint, the successor, and the plan, and the
    same three values ride along as structured fields so a log search can
    find the callers without parsing prose.
    """
    logger.warning(
        "[deprecation] endpoint %s is deprecated; use %s instead. "
        "plan_id=%s",
        endpoint,
        successor,
        plan_id,
        extra={"plan_id": plan_id, "endpoint": endpoint, "successor": successor},
    )


class DeprecatedAPIRoute(APIRoute):
    """The route class that carries the deprecation marker on the wire.

    A router built with ``APIRouter(route_class=DeprecatedAPIRoute)``
    gives every one of its routes this class, and this class adds the
    marker to the routes that **ask** for it — the ones declared with
    ``deprecated=True``. The other routes of the same router are
    untouched: they behave exactly as they did before, because
    ``APIRoute`` is their whole behaviour apart from the header.

    Why a route class and not a handler that sets the header: a handler
    can only set a header on the response object FastAPI handed it, and a
    handler that answers with its own ``JSONResponse`` (every refusal
    does) throws that object away. The route class sees the response that
    is actually sent, so the marker is on the refusal too — and a caller
    that is told "this endpoint is deprecated" has to be told it even when
    the call it made was refused.
    """

    def get_route_handler(self):  # noqa: D102 — the base class documents it
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request):
            response = await original_route_handler(request)
            if getattr(self, "deprecated", False):
                try:
                    response.headers[DEPRECATION_HEADER] = DEPRECATION_VALUE
                except Exception:  # noqa: BLE001 — a marker is never worth a failed call
                    pass
            return response

        return custom_route_handler
