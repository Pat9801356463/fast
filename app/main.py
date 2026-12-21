from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session
from app.routers import agent, calls, campaigns, customers, dashboard, follow_ups, memory, policies

app = FastAPI(title="Vehicle Insurance AI Renewal Agent", version="0.1.0")
app.include_router(customers.router)
app.include_router(policies.router)
app.include_router(calls.router)
app.include_router(agent.router)
app.include_router(campaigns.router)
app.include_router(follow_ups.router)
app.include_router(memory.router)
app.include_router(dashboard.router)


@app.exception_handler(IntegrityError)
def integrity_error(_request: Request, exc: IntegrityError):
    # Name the violated constraint only: the driver message contains row values.
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return JSONResponse({"detail": "conflicts with existing data", "constraint": constraint}, status_code=409)


@app.get("/health")
def health(session: Session = Depends(get_session)):
    session.execute(text("SELECT 1"))
    return {"ok": True}


@app.get("/dashboard", include_in_schema=False)
def dashboard_page():
    """The page itself holds no data. It asks for the service token and calls the API with it."""
    return FileResponse(Path(__file__).parent / "static" / "dashboard.html", headers={"Cache-Control": "no-store"})
