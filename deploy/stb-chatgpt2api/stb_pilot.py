import os

from main import app
from pacing import RequestPacer, install_upstream_429_shim

install_upstream_429_shim()

app.add_middleware(
    RequestPacer,
    interval_seconds=float(os.environ["PILOT_MIN_REQUEST_GAP_SECONDS"]),
    max_wait_seconds=float(os.environ["PILOT_MAX_QUEUE_WAIT_SECONDS"]),
    max_concurrency=int(os.environ.get("PILOT_MAX_CONCURRENT_REQUESTS") or "1"),
    max_pending=int(os.environ.get("PILOT_MAX_QUEUED_REQUESTS") or "16"),
)
