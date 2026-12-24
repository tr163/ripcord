"""Local HTTP + SSE control API for the Ripcord desktop GUI (and scripts).

Endpoints (all on 127.0.0.1 by default):
  GET  /                    Flight Deck GUI (single-page app, no external CDN)
  GET  /assets/app.css      GUI stylesheet
  GET  /assets/app.js       GUI script (SSE + control API client)
  GET  /api/status          runtime/mode/provider/busy/observer/reflector/history/log tail
  GET  /api/board           shared blackboard snapshot (frame/observation/actions/reflection)
  GET  /api/history         ?kind=action,observation&last=20&text=... (needs --history)
  POST /api/task            {"text": "..."} -> 202 {"id", "text", "state": "working"|"queued"};
                            while busy the task is queued FIFO (duplicates deduplicated)
  POST /api/stop            cancel the running task; {"clear_queue": false} keeps queued tasks running next
  GET  /api/events          text/event-stream of bus events (log/task/result/observer/status)
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import webbrowser
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

WEB_DIR = Path(__file__).resolve().parent / "web"


def _asset(name: str, media_type: str) -> FileResponse:
    return FileResponse(WEB_DIR / name, media_type=media_type, headers={"Cache-Control": "no-cache"})


def _edge_binary() -> str | None:
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def open_app_window(url: str, width: int = 1440, height: int = 920) -> str:
    """Open the GUI as a standalone browser app window when possible; returns how."""
    edge = _edge_binary()
    if edge and sys.platform == "win32":
        try:
            subprocess.Popen(
                [edge, f"--app={url}", f"--window-size={width},{height}", "--no-first-run"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return "edge-app"
        except OSError:
            pass
    if sys.platform == "darwin":
        try:
            subprocess.Popen(["open", "-na", "Microsoft Edge", "--args", f"--app={url}"], stdout=subprocess.DEVNULL)
            return "edge-app"
        except OSError:
            pass
    webbrowser.open(url)
    return "browser"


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
        return _asset("index.html", "text/html; charset=utf-8")

    async def app_css(request: Request):
        return _asset("app.css", "text/css; charset=utf-8")

    async def app_js(request: Request):
        return _asset("app.js", "application/javascript; charset=utf-8")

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
        clear_queue = True
        raw = await request.body()
        if raw.strip():
            try:
                body = json.loads(raw)
            except Exception:  # noqa: BLE001
                return JSONResponse({"error": "body must be JSON"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
            clear_queue = body.get("clear_queue", True)
            if not isinstance(clear_queue, bool):
                return JSONResponse({"error": "clear_queue must be boolean"}, status_code=400)
        status_after = await runtime.stop(clear_queue=clear_queue)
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
            Route("/assets/app.css", app_css),
            Route("/assets/app.js", app_js),
            Route("/api/status", status),
            Route("/api/board", board),
            Route("/api/history", history),
            Route("/api/task", task, methods=["POST"]),
            Route("/api/stop", stop, methods=["POST"]),
            Route("/api/events", events),
        ],
        exception_handlers={404: not_found},
    )


def spawn_overlay(url: str) -> bool:
    """Start the always-on-top glow/progress overlay as a separate process."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "freefall.ripcord.overlay", "--url", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return True
    except OSError:
        return False


async def serve(
    runtime,
    host: str = "127.0.0.1",
    port: int = 8791,
    *,
    open_ui: bool = False,
    open_overlay: bool = False,
) -> None:
    import uvicorn

    app = create_app(runtime)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    if not (open_ui or open_overlay):
        await server.serve()
        return
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started or task.done():
            break
        await asyncio.sleep(0.05)
    shown_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{shown_host}:{port}/"
    if open_ui:
        print(f"Flight Deck frontend: {open_app_window(url)} -> {url}", flush=True)
    if open_overlay:
        print(f"Overlay: {'started' if spawn_overlay(url) else 'failed (run python -m freefall.ripcord.overlay)'}", flush=True)
    await task
