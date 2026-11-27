import unittest
from datetime import date

from app.email_templates import (
    EmailConference,
    EmailTemplateContext,
    render_daily_deadline_digest,
    render_weekly_new_conference_digest,
)


class EmailTemplateTests(unittest.TestCase):
    def setUp(self):
        self.context = EmailTemplateContext(
            app_url="https://confcal.example",
            preferences_url="https://confcal.example/settings/email",
            unsubscribe_url="https://confcal.example/email/unsubscribe?token=sample-token",
            recipient_name="Ari",
        )

    def test_daily_digest_renders_milestones_deadlines_and_relevant_links(self):
        email = render_daily_deadline_digest(
            self.context,
            [
                EmailConference(
                    conference_id=123,
                    title="Research Systems Summit",
                    paper_deadline=date(2026, 12, 1),
                    days_until_deadline=7,
                    website_url="https://summit.example/cfp",
                ),
                EmailConference(
                    conference_id=456,
                    title="Data Methods Forum",
                    paper_deadline="2026-11-24",
                    days_until_deadline=1,
                ),
            ],
        )

        self.assertIn("Hi Ari,", email.html)
        self.assertIn("7 days to deadline", email.html)
        self.assertIn("1 day to deadline", email.html)
        self.assertIn("December 1, 2026", email.html)
        self.assertIn("https://confcal.example/conferences/123", email.html)
        self.assertIn("https://summit.example/cfp", email.html)
        self.assertIn("View saved conferences", email.html)

    def test_weekly_digest_renders_dates_categories_deadline_and_link(self):
        email = render_weekly_new_conference_digest(
            self.context,
            [
                EmailConference(
                    conference_id=789,
                    title="Applied Computing Congress",
                    start_date=date(2027, 4, 3),
                    end_date="2027-04-05",
                    paper_deadline=date(2027, 1, 15),
                    categories=("Artificial Intelligence", "Robotics"),
                ),
            ],
        )

        self.assertIn("Hi Ari,", email.html)
        self.assertIn("April 3, 2027 – April 5, 2027", email.html)
        self.assertIn("Artificial Intelligence, Robotics", email.html)
        self.assertIn("January 15, 2027", email.html)
        self.assertIn("https://confcal.example/conferences/789", email.html)
        self.assertIn("Explore conferences", email.html)
        self.assertIn("newly added to ConfCal this week", email.text)

    def test_dynamic_content_is_escaped_in_html(self):
        malicious_title = '<img src=x onerror="alert(1)">'
        email = render_weekly_new_conference_digest(
            self.context,
            [
                EmailConference(
                    conference_id=5,
                    title=malicious_title,
                    categories=('<script>alert("category")</script>',),
                    website_url='https://events.example/?a=1&b="x"',
                ),
            ],
        )

        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", email.html)
        self.assertIn("&lt;script&gt;alert(&quot;category&quot;)&lt;/script&gt;", email.html)
        self.assertIn("a=1&amp;b=&quot;x&quot;", email.html)
        self.assertNotIn(malicious_title, email.html)
        self.assertNotIn("<script>", email.html)

    def test_missing_optional_fields_render_clear_fallbacks(self):
        daily = render_daily_deadline_digest(
            EmailTemplateContext(
                app_url=self.context.app_url,
                preferences_url=self.context.preferences_url,
                unsubscribe_url=self.context.unsubscribe_url,
            ),
            [EmailConference(conference_id=10)],
        )
        weekly = render_weekly_new_conference_digest(
            self.context,
            [EmailConference(conference_id=11, categories=None)],
        )

        self.assertIn("Hi there,", daily.html)
        self.assertIn("Conference details unavailable", daily.html)
        self.assertIn("Deadline timing unavailable", daily.html)
        self.assertIn("Deadline not listed", daily.html)
        self.assertIn("Dates to be announced", weekly.html)
        self.assertIn("Category not listed", weekly.html)
        self.assertIn("No paper deadline listed", weekly.html)

    def test_image_fallback_keeps_brand_text_and_image_alt_text(self):
        with_images = render_daily_deadline_digest(self.context, [])
        without_images = render_daily_deadline_digest(
            EmailTemplateContext(
                app_url=self.context.app_url,
                preferences_url=self.context.preferences_url,
                unsubscribe_url=self.context.unsubscribe_url,
                include_images=False,
            ),
            [],
        )

        self.assertIn("confcal-email-header.png", with_images.html)
        self.assertIn('alt="ConfCal — Academic Conference Companion.', with_images.html)
        self.assertIn("confcal-logo.svg", with_images.html)
        self.assertNotIn("confcal-email-header.png", without_images.html)
        self.assertNotIn("confcal-logo.svg", without_images.html)
        self.assertIn(">ConfCal</td>", without_images.html)
        self.assertIn("Discover. Track. Never miss a deadline.", without_images.html)

    def test_plain_text_alternatives_include_links_and_visible_unsubscribe(self):
        daily = render_daily_deadline_digest(
            self.context,
            [EmailConference(conference_id=12, title="Deadline Event", days_until_deadline=3)],
        )
        weekly = render_weekly_new_conference_digest(self.context, [])

        self.assertNotIn("<html", daily.text.lower())
        self.assertIn("3 days to deadline", daily.text)
        self.assertIn("https://confcal.example/conferences/12", daily.text)
        self.assertIn("Manage email preferences:", daily.text)
        self.assertIn("Unsubscribe from daily deadline digest:", daily.text)
        self.assertIn("Unsubscribe from daily deadline digest", daily.html)
        self.assertIn(
            'href="https://confcal.example/email/unsubscribe?token=sample-token"',
            daily.html,
        )
        self.assertIn("No new conferences were added", weekly.text)
        self.assertIn(
            "Unsubscribe from weekly new conference digest:",
            weekly.text,
        )
        self.assertIn("Unsubscribe from weekly new conference digest", weekly.html)

    def test_preference_and_unsubscribe_links_must_be_https_and_same_origin(self):
        with self.assertRaises(ValueError):
            render_daily_deadline_digest(
                EmailTemplateContext(
                    app_url=self.context.app_url,
                    preferences_url="https://attacker.example/preferences",
                    unsubscribe_url=self.context.unsubscribe_url,
                ),
                [],
            )
        with self.assertRaises(ValueError):
            render_weekly_new_conference_digest(
                EmailTemplateContext(
                    app_url=self.context.app_url,
                    preferences_url="https://confcal.example/preferences",
                    unsubscribe_url="http://confcal.example/unsubscribe",
                ),
                [],
            )

    def test_invalid_optional_website_is_omitted(self):
        email = render_daily_deadline_digest(
            self.context,
            [
                EmailConference(
                    conference_id=15,
                    title="Secure Link Event",
                    website_url="javascript:alert(1)",
                ),
            ],
        )

        self.assertNotIn("javascript:", email.html)
        self.assertNotIn("Conference website", email.html)


if __name__ == "__main__":
    unittest.main()
