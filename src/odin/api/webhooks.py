import json
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings, get_settings
from odin.db.models import WebhookDelivery
from odin.db.session import get_session
from odin.github.signature import verify_signature
from odin.services import intake

_HANDLED_EVENTS = frozenset({("issues", "labeled"), ("issues", "edited"), ("issue_comment", "created")})

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
log = structlog.get_logger()


@router.post("/github", status_code=202)
async def github_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    x_github_event: Annotated[str, Header()],
    x_github_delivery: Annotated[str, Header()],
    x_hub_signature_256: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    body = await request.body()
    if not verify_signature(settings.github_webhook_secret.get_secret_value(), body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="invalid signature")

    payload: dict[str, Any] = json.loads(body)
    action = payload.get("action")

    # Insert-first dedup: a redelivered event collides on the primary key and is dropped.
    session.add(WebhookDelivery(delivery_id=x_github_delivery, event=x_github_event, action=action))
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        return {"status": "duplicate"}

    handled = (x_github_event, action) in _HANDLED_EVENTS
    # One repo lookup per delivery: record the installation, then hand the repo to the handler.
    repo = await intake.record_installation(session, payload, handled=handled)

    task = None
    match (x_github_event, action):
        case ("issues", "labeled"):
            task = await intake.handle_issue_labeled(session, payload, repo=repo, settings=settings)
        case ("issues", "edited"):
            task = await intake.handle_issue_edited(session, payload, settings, repo=repo)
        case ("issue_comment", "created"):
            task = await intake.handle_issue_comment_created(session, payload, settings, repo=repo)
        case _:
            pass

    try:
        await session.commit()
    except IntegrityError:
        # Lost a race with a concurrent delivery creating the same active task.
        await session.rollback()
        return {"status": "duplicate"}

    log.info("webhook.processed", gh_event=x_github_event, action=action, task_id=getattr(task, "id", None))
    return {"status": "accepted", "task_id": getattr(task, "id", None)}
