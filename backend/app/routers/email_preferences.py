from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, model_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import get_current_user_id
from app.database import get_db
from app.email_delivery import get_or_create_email_preferences
from app.models.conference import UserEmailPreference


router = APIRouter(prefix="/api/email-preferences", tags=["Email preferences"])


class EmailPreferencesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_deadline_digest_enabled: StrictBool | None = None
    weekly_new_conference_digest_enabled: StrictBool | None = None

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError("Provide at least one preference as a boolean.")
        return self


def _preferences_response(preferences: UserEmailPreference) -> dict[str, bool]:
    return {
        "daily_deadline_digest_enabled": preferences.daily_deadline_digest_enabled,
        "weekly_new_conference_digest_enabled": (
            preferences.weekly_new_conference_digest_enabled
        ),
    }


@router.get("")
def get_email_preferences(
    user_id: UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    try:
        preferences = get_or_create_email_preferences(db, user_id)
        return _preferences_response(preferences)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="Email preferences are temporarily unavailable.",
        ) from exc


@router.patch("")
def patch_email_preferences(
    request: EmailPreferencesUpdate,
    user_id: UUID = Depends(get_current_user_id),
    db: Session = Depends(get_db),
):
    try:
        preferences = get_or_create_email_preferences(db, user_id)
        for field, value in request.model_dump(exclude_unset=True).items():
            setattr(preferences, field, value)
        db.commit()
        db.refresh(preferences)
        return _preferences_response(preferences)
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Email preferences could not be saved right now.",
        ) from exc
