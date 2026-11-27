import json
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.email_unsubscribe import process_unsubscribe_token


router = APIRouter(prefix="/api/email-unsubscribe", tags=["Email unsubscribe"])
MAX_UNSUBSCRIBE_REQUEST_BYTES = 2048


@router.post("")
async def unsubscribe_from_email(request: Request, db: Session = Depends(get_db)):
    token = await _request_token(request)
    if token is None:
        return _response("expired_or_invalid")

    try:
        result = process_unsubscribe_token(db, token)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="Email unsubscribe is temporarily unavailable.",
        ) from exc
    return _response(result)


async def _request_token(request: Request) -> str | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_UNSUBSCRIBE_REQUEST_BYTES:
            return None

    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        if request.query_params:
            return None
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(payload, dict) or set(payload) != {"token"}:
            return None
        token = payload.get("token")
        return token if isinstance(token, str) else None

    if content_type != "application/x-www-form-urlencoded":
        return None
    token_values = request.query_params.getlist("token")
    if len(token_values) != 1 or set(request.query_params.keys()) != {"token"}:
        return None
    try:
        form = parse_qs(body.decode("ascii"), strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        return None
    if form != {"List-Unsubscribe": ["One-Click"]}:
        return None
    return token_values[0]


def _response(status: str) -> JSONResponse:
    return JSONResponse(
        {"status": status},
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
