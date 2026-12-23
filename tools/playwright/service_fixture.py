"""Isolated HTTP/storage browser fixture. No generation or live data is allowed.

This exercises the real application and stores, not the native generation
qualification. The browser substitutes only the provider catalog/readiness.
"""

import os
from pathlib import Path
import threading
import time

import uvicorn
from fastapi.responses import JSONResponse

root = Path(os.environ["MARGINALIA_BROWSER_DATA"]).resolve()
root.mkdir(parents=True, exist_ok=True)
os.environ.update(
    {
        "MARGINALIA_DATA_ROOT": str(root / "data"),
        "MARGINALIA_CONTEXTS_DIR": str(root / "contexts"),
        "GOVERNOR_CONTEXTS_DIR": str(root / "contexts"),
        "GOVERNOR_CONTEXT_ID": "browser-fixture",
        "GOVERNOR_MODE": "fiction",
        "GOVERNOR_AUTH_TOKEN": "",
        "MARGINALIA_MODEL_CONFIG": "",
        "MARGINALIA_DURABLE_GENERATION_AVAILABLE": "1",
    }
)
from gov_webui.adapter import app
from gov_webui.worker_liveness import WorkerHeartbeat, WorkerOwnership


@app.middleware("http")
async def refuse_generation(request, call_next):
    if request.url.path == "/v1/chat/completions":
        return JSONResponse({"detail": "No inference in the storage fixture"}, status_code=503)
    return await call_next(request)


def publish_worker_liveness() -> None:
    with WorkerOwnership(root / "data"):
        heartbeat = WorkerHeartbeat(root / "data", instance_id="browser-storage-fixture")
        sequence = 0
        while True:
            sequence += 1
            heartbeat.publish(sequence)
            time.sleep(1)


threading.Thread(target=publish_worker_liveness, daemon=True).start()
uvicorn.run(app, host="127.0.0.1", port=18767, log_level="warning")
