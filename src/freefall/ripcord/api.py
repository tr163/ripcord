"""Local HTTP + SSE control API for the Ripcord desktop GUI (and scripts).

Endpoints (all on 127.0.0.1 by default):
  GET  /                    tiny landing page (the future GUI will live here)
  GET  /api/status          runtime/mode/provider/busy/observer/reflector/history/log tail
  GET  /api/board           shared blackboard snapshot (frame/observation/actions/reflection)
  GET  /api/history         ?kind=action,observation&last=20&text=... (needs --history)
  POST /api/task            {"text": "..."} -> 202 {"id", "text", "state"}; 409 when busy
  POST /api/stop            cancel the running task and release input
  GET  /api/events          text/event-stream of bus events (log/task/result/observer/status)
"""

from __future__ import annotations

import asyncio
import json

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

LANDING = """<!doctype html><meta charset="utf-8"><title>Ripcord API</title>
<body style="font-family:system-ui;background:#0f172a;color:#e2e8f0;padding:2rem">
<h1>Ripcord control API</h1>
<p>Backend is running. Endpoints: <code>/api/status</code>, <code>/api/board</code>,
<code>/api/history</code>, <code>/api/task</code> (POST), <code>/api/stop</code> (POST),
<code>/api/events</code> (SSE).</p>
</body>"""


async def event_stream(runtime, *, heartbeat_s: float = 15.0):
    """Yield SSE frames for every bus event; sends a status frame first."""
    queue = runtime.bus.subscribe()
    try:
        first = {"type": "status", **runtime.status()}
        yield f"data: {json.dumps(first, ensure_ascii=False)}\n\n"
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=heartbeat_s)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    finally:
        runtime.bus.unsubscribe(queue)


def create_app(runtime) -> Starlette:
    async def index(request: Request):
        return HTMLResponse(LANDING)

    async def status(request: Request):
        return JSONResponse(runtime.status())

    async def board(request: Request):
        return JSONResponse(runtime.board_dict())

    async def history(request: Request):
        params = request.query_params
        kinds = [k.strip() for k in params.get("kind", "").split(",") if k.strip()] or None
        try:
            last = int(params["last"]) if "last" in params else None
            limit = int(params["limit"]) if "limit" in params else None
        except ValueError:
            return JSONResponse({"error": "last/limit must be integers"}, status_code=400)
        events = runtime.history_events(kinds=kinds, last=last, text=params.get("text") or None, limit=limit)
        return JSONResponse({"events": events})

    async def task(request: Request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            return JSONResponse({"error": "field 'text' (string) is required"}, status_code=400)
        try:
            started = runtime.submit_task(body["text"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse(started, status_code=202)

    async def stop(request: Request):
        status_after = await runtime.stop()
        return JSONResponse(status_after)

    async def events(request: Request):
        return StreamingResponse(
            event_stream(runtime),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def not_found(request: Request, exc):
        return JSONResponse({"error": "not found"}, status_code=404)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/status", status),
            Route("/api/board", board),
            Route("/api/history", history),
            Route("/api/task", task, methods=["POST"]),
            Route("/api/stop", stop, methods=["POST"]),
            Route("/api/events", events),
        ],
        exception_handlers={404: not_found},
    )


async def serve(runtime, host: str = "127.0.0.1", port: int = 8791) -> None:
    import uvicorn

    app = create_app(runtime)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    await server.serve()
