import argparse
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.email_service import EmailDeliveryService
from app.email_templates import (
    EmailConference,
    EmailTemplateContext,
    RenderedEmail,
    render_weekly_new_conference_digest,
)
from app.models.conference import (
    EmailDigestDelivery,
    EmailGmailQuotaLock,
    EmailGmailQuotaReservation,
    EmailUnsubscribeToken,
    User,
    UserEmailPreference,
)


TEST_RECIPIENT = "dexteralexx27@gmail.com"
PRODUCTION_FRONTEND_URL = "https://confcal-five.vercel.app"


def _render_test_digest() -> RenderedEmail:
    context = EmailTemplateContext(
        app_url=PRODUCTION_FRONTEND_URL,
        preferences_url=f"{PRODUCTION_FRONTEND_URL}/settings/email",
        unsubscribe_url=f"{PRODUCTION_FRONTEND_URL}/settings/email",
        recipient_name="ConfCal test recipient",
    )
    message = render_weekly_new_conference_digest(
        context,
        [
            EmailConference(
                conference_id=900001,
                title="TEST: International Conference on Applied Machine Learning",
                start_date="2027-05-10",
                end_date="2027-05-12",
                paper_deadline="2027-01-15",
                categories=("Machine Learning", "Data Mining"),
                website_url="https://example.com/applied-machine-learning",
            ),
            EmailConference(
                conference_id=900002,
                title="TEST: Symposium on Sustainable Computing",
                start_date="2027-06-21",
                end_date="2027-06-23",
                paper_deadline="2027-02-01",
                categories=("Computer Systems", "Sustainability"),
                website_url="https://example.com/sustainable-computing",
            ),
        ],
    )
    return RenderedEmail(
        subject=f"[TEST] {message.subject}",
        html=message.html,
        text=message.text,
    )


def _create_test_database_schema(engine: Engine) -> None:
    for model in (
        User,
        UserEmailPreference,
        EmailDigestDelivery,
        EmailGmailQuotaLock,
        EmailGmailQuotaReservation,
        EmailUnsubscribeToken,
    ):
        model.__table__.create(engine)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send a branded ConfCal weekly-digest test email.",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="Confirm sending one test email to the fixed test recipient.",
    )
    args = parser.parse_args(argv)
    if not args.send:
        parser.print_help()
        return 2

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        _create_test_database_schema(engine)
        with Session(engine) as db:
            test_user = User(
                id=uuid4(),
                email=TEST_RECIPIENT,
                name="ConfCal test recipient",
            )
            db.add(test_user)
            db.commit()

            service = EmailDeliveryService(db, provider="smtp")
            result = service.send_rendered_email(
                user_id=test_user.id,
                recipient_email=TEST_RECIPIENT,
                stream_type="weekly_new_conference",
                logical_key=f"test-email:{uuid4()}",
                message=_render_test_digest(),
            )
            print(
                "ConfCal test email result: "
                f"status={result.status} "
                f"error_code={result.error_code or 'none'}"
            )
            return 0 if result.status == "sent" else 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
