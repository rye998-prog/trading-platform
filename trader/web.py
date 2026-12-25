import os
import socket
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware


def reserve_port(port):
    """Claim the dashboard's port. Do this before trading starts, so a bot that
    can't open its dashboard never places an order."""
    sock = socket.socket()
    try:
        if os.name != "nt":  # on Windows this would allow sharing a busy port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen()
    except (OSError, OverflowError) as e:
        sock.close()
        raise RuntimeError(f"Can't use port {port} ({e}). Set a different PORT in .env") from e
    return sock


def create_app(engine, seconds, before_tick=lambda: None):
    @asynccontextmanager
    async def lifespan(_):
        stop = threading.Event()
        thread = threading.Thread(target=engine.loop, args=(stop, seconds, before_tick), daemon=True)
        thread.start()
        yield
        stop.set()
        thread.join(20)

    app = FastAPI(lifespan=lifespan)
    # With the header check below, stops other websites from pressing the buttons.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.get("/")
    def page():
        return FileResponse(Path(__file__).with_name("dashboard.html"))

    @app.get("/api/status")
    def status():
        return engine.status()

    @app.post("/api/{action}")
    def act(action: str, x_dashboard: str = Header("")):
        if x_dashboard != "1":
            raise HTTPException(403)
        actions = {"pause": engine.pause, "resume": engine.resume, "liquidate": engine.liquidate}
        if action not in actions:
            raise HTTPException(404)
        actions[action]()
        return engine.status()

    return app
