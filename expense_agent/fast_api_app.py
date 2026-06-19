import json
import logging
import os
import uvicorn
from google.adk.cli.fast_api import get_fast_api_app
from starlette.requests import Request

# Setup standard Python logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("expense_agent.fast_api_app")

# The ADK needs the project root as agents_dir so it discovers
# expense_agent/ as an agent package (contains agent.py + __init__.py).
AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

logger.info("Initializing ADK Fast API app...")
app = get_fast_api_app(
    agents_dir=AGENTS_DIR,
    web=False,
    trigger_sources=["pubsub"],
    otel_to_cloud=False,  # Telemetry: Disable exporting OpenTelemetry to cloud
)


@app.middleware("http")
async def normalize_pubsub_subscription(request: Request, call_next):  # type: ignore[no-untyped-def]
    """Normalize ``projects/.../subscriptions/NAME`` to just ``NAME``.

    Pub/Sub push deliveries include the fully-qualified subscription
    resource path. The ADK trigger handler uses this value as the
    session ``user_id``. Normalizing to the short name keeps session
    records clean and consistent with the subscription name used by
    the frontend when querying for pending approvals.
    """
    if request.url.path.endswith("/trigger/pubsub") and request.method == "POST":
        body = await request.body()
        try:
            data = json.loads(body)
            sub = data.get("subscription", "")
            if "/" in sub:
                short_name = sub.rsplit("/", 1)[-1]
                logger.info("Normalizing subscription path from '%s' to '%s'", sub, short_name)
                data["subscription"] = short_name
                request._body = json.dumps(data).encode()
        except (json.JSONDecodeError, KeyError) as e:
            logger.warning("Failed to parse Pub/Sub request payload: %s", e)
    return await call_next(request)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    logger.info("Starting local web service on port %d...", port)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
    )

