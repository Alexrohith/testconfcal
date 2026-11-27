import os
from collections.abc import Collection, Mapping
from uuid import UUID


def is_staging_environment(
    environ: Mapping[str, str] | None = None,
) -> bool:
    source = os.environ if environ is None else environ
    return source.get("CONFCAL_ENV", "").strip().lower() == "staging"


def require_staging_worker_scope(
    *,
    worker: str,
    recipient_user_ids: Collection[UUID] | None,
    email_service: object | None,
    delivery_ids: Collection[int] | None = None,
    environ: Mapping[str, str] | None = None,
) -> None:
    if not is_staging_environment(environ):
        return

    if (
        not recipient_user_ids
        or any(not isinstance(user_id, UUID) for user_id in recipient_user_ids)
    ):
        raise RuntimeError(
            "Staging worker execution requires disposable recipient IDs."
        )

    if getattr(email_service, "is_staging_test_transport", False) is not True:
        raise RuntimeError(
            "Staging worker execution requires the injected fake email transport."
        )

    if worker == "retry":
        if not delivery_ids or any(
            isinstance(delivery_id, bool)
            or not isinstance(delivery_id, int)
            or delivery_id < 1
            for delivery_id in delivery_ids
        ):
            raise RuntimeError(
                "Staging retry execution requires disposable delivery IDs."
            )
