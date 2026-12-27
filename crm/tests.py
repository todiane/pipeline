# crm/tests.py
"""Run with: python manage.py test

Uses a temporary database and media folder. Your own data is never touched."""
import csv
import io
import json
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from mcp_server import desktop_connect
from mcp_server import server as claude

from .models import Contact, Interaction, Preferences, Purchase


class LoggedInTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "owner@example.com", "owner@example.com", "tractor-lemon-river"
        )
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def import_csv(self, text, **extra):
        upload = io.BytesIO(text if isinstance(text, bytes) else text.encode("utf-8"))
        upload.name = "contacts.csv"
        return self.client.post(
            reverse("crm:contact_import"), {"csv_file": upload, **extra}, follow=True
        )

    def add_purchase(self, contact, amount):
        return self.client.post(
            reverse("crm:purchase_create", args=[contact.pk]),
            {"product": "Course", "amount": amount, "date": self.today},
        )


class ImportExportTests(LoggedInTestCase):
    def test_export_opens_in_excel_with_accents(self):
        Contact.objects.create(name="José")
        content = self.client.get(reverse("crm:contact_export")).content
        self.assertTrue(content.startswith(b"\xef\xbb\xbf"))
        self.assertIn("José", content.decode("utf-8-sig"))

    def test_export_then_import_brings_back_the_same_values(self):
        Contact.objects.create(
            name="José", social_handle="@jose", notes="- met online", email="jose@example.com"
        )
        exported = self.client.get(reverse("crm:contact_export")).content
        row = next(csv.DictReader(io.StringIO(exported.decode("utf-8-sig"))))
        self.assertEqual(row["social_handle"], "'@jose")  # safe to open in a spreadsheet

        Contact.objects.all().delete()
        self.import_csv(exported)
        contact = Contact.objects.get()
        self.assertEqual(
            (contact.name, contact.social_handle, contact.notes), ("José", "@jose", "- met online")
        )

    def test_a_real_leading_apostrophe_is_kept(self):
        self.import_csv("name\n'Tis Me\n")
        self.assertEqual(Contact.objects.get().name, "'Tis Me")

    def test_reimporting_an_export_adds_nobody_twice(self):
        Contact.objects.create(name="José", social_handle="@jose")
        Contact.objects.create(name="Name Only")
        exported = self.client.get(reverse("crm:contact_export")).content
        response = self.import_csv(exported)
        self.assertEqual(Contact.objects.count(), 2)
        self.assertContains(response, "2 already in Pipeline")

    def test_repeats_inside_one_file_are_skipped(self):
        self.import_csv("name,email\nJane,jane@example.com\nJane S,JANE@example.com\n")
        self.assertEqual(Contact.objects.count(), 1)

    def test_same_name_with_different_details_is_a_different_person(self):
        self.import_csv("name,email\nJane Smith,one@example.com\nJane Smith,two@example.com\n")
        self.assertEqual(Contact.objects.count(), 2)

    def test_duplicates_can_be_imported_on_purpose(self):
        Contact.objects.create(name="Jane", email="jane@example.com")
        self.import_csv("name,email\nJane,jane@example.com\n", allow_duplicates="on")
        self.assertEqual(Contact.objects.count(), 2)

    def test_bad_rows_are_skipped_and_reported(self):
        response = self.import_csv("name,email\nGood,good@example.com\nBad,not-an-email\n,x@example.com\n")
        self.assertEqual(list(Contact.objects.values_list("name", flat=True)), ["Good"])
        self.assertContains(response, "row 3 (Bad)")


class RevenueTests(LoggedInTestCase):
    def test_purchase_adds_to_imported_revenue(self):
        self.import_csv("name,made_purchase,revenue\nBuyer,yes,500\n")
        buyer = Contact.objects.get()
        self.add_purchase(buyer, "20")
        buyer.refresh_from_db()
        self.assertEqual(buyer.revenue, 520)
        self.assertEqual(buyer.status, "converted")

    def test_changing_a_purchase_changes_revenue_by_the_difference(self):
        buyer = Contact.objects.create(name="Buyer", revenue=100)
        purchase = Purchase.objects.create(contact=buyer, product="Course", amount="20")
        purchase.amount = "35"
        purchase.save()
        purchase.notes = "no change to the amount"
        purchase.save()
        buyer.refresh_from_db()
        self.assertEqual(buyer.revenue, 135)

    def test_moving_a_purchase_moves_its_revenue(self):
        wrong, right = (Contact.objects.create(name=n) for n in ("Wrong", "Right"))
        purchase = Purchase.objects.create(contact=wrong, product="Course", amount=20)
        purchase.contact = right
        purchase.save()
        wrong.refresh_from_db()
        right.refresh_from_db()
        self.assertEqual((wrong.revenue, wrong.made_purchase), (0, False))
        self.assertEqual((right.revenue, right.made_purchase), (20, True))

    def test_bulk_delete_in_admin_updates_revenue(self):
        buyer = Contact.objects.create(name="Buyer")
        for amount in (20, 30):
            Purchase.objects.create(contact=buyer, product="Course", amount=amount)
        self.client.post(
            reverse("admin:crm_purchase_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": list(Purchase.objects.values_list("pk", flat=True)),
                "post": "yes",
            },
        )
        buyer.refresh_from_db()
        self.assertEqual(Purchase.objects.count(), 0)
        self.assertEqual((buyer.revenue, buyer.made_purchase), (0, False))

    def test_a_contact_with_purchases_can_be_deleted(self):
        buyer = Contact.objects.create(name="Buyer")
        Purchase.objects.create(contact=buyer, product="Course", amount=20)
        buyer.delete()
        self.assertEqual(Purchase.objects.count(), 0)


class FollowUpTests(LoggedInTestCase):
    def setUp(self):
        super().setUp()
        due = {"follow_up_date": self.today, "next_touch_date": self.today}
        Contact.objects.create(name="Alive One", **due)
        Contact.objects.create(name="Dead One", status="dead", dead_reason="No budget", **due)

    def test_page_leaves_out_dead_contacts(self):
        response = self.client.get(reverse("crm:followups"))
        self.assertContains(response, "Alive One")
        self.assertNotContains(response, "Dead One")

    def test_claude_leaves_out_dead_contacts(self):
        for result, key in (
            (claude.list_followups_due(), "followups"),
            (claude.list_checkins_due(), "checkins"),
        ):
            self.assertEqual([row["name"] for row in result[key]], ["Alive One"])

    @override_settings(FOLLOWUP_REMINDER_TO="owner@example.com")
    def test_reminder_email_leaves_out_dead_contacts(self):
        call_command("followup_reminders", stdout=io.StringIO())
        self.assertIn("Alive One", mail.outbox[0].body)
        self.assertNotIn("Dead One", mail.outbox[0].body)

    def test_ticking_a_stage_schedules_the_next(self):
        contact = Contact.objects.get(name="Alive One")
        for stage, expected in (
            (1, self.today + timedelta(days=2)),
            (2, self.today + timedelta(days=2)),
            (3, None),
        ):
            self.client.post(reverse("crm:stage_toggle", args=[contact.pk, stage]))
            contact.refresh_from_db()
            self.assertEqual(contact.follow_up_date, expected)


class ReportTests(LoggedInTestCase):
    def test_reply_rate_counts_people_not_messages(self):
        chatty, silent, stranger = (
            Contact.objects.create(name=n) for n in ("Chatty", "Silent", "Stranger")
        )
        for contact in (chatty, silent):
            Interaction.objects.create(contact=contact, direction="outbound", message="Hi")
        for _ in range(5):
            Interaction.objects.create(contact=chatty, direction="inbound", message="Hello")
        # Wrote first and was never messaged, so not a reply.
        Interaction.objects.create(contact=stranger, direction="inbound", message="Hello")

        stats = self.client.get(reverse("crm:contact_list")).context["stats"]
        kpis = self.client.get(reverse("crm:reports")).context["kpis"]
        for numbers in (stats, kpis):
            self.assertEqual(numbers["messages_sent"], 2)
            self.assertEqual(numbers["responses"], 6)
            self.assertEqual(numbers["response_rate"], 50)

    def test_odd_dates_do_not_crash_the_page(self):
        for query in (
            {"start": "2026-02-31"},
            {"start": "2026-01-01", "end": "9999-12-31"},
            {"start": "0001-01-01"},
            {"start": "nonsense", "end": ""},
            {"start": "2026-06-01", "end": "2026-01-01"},
        ):
            with self.subTest(query):
                self.assertEqual(self.client.get(reverse("crm:reports"), query).status_code, 200)

    def test_revenue_by_month(self):
        buyer = Contact.objects.create(name="Buyer")
        for date, amount in (("2026-01-05", 10), ("2026-01-31", 5), ("2026-03-01", 7)):
            Purchase.objects.create(contact=buyer, product="Course", amount=amount, date=date)
        rows = self.client.get(
            reverse("crm:reports"), {"start": "2026-01-01", "end": "2026-03-31"}
        ).context["revenue_by_month"]
        self.assertEqual([row["value"] for row in rows], [15, 0, 7])


class ContactPageTests(LoggedInTestCase):
    def new_contact(self, **extra):
        return self.client.post(
            reverse("crm:contact_create"),
            {"name": "Jane Smith", "platform": "linkedin", "status": "new", **extra},
        )

    def test_duplicate_is_held_back_until_confirmed(self):
        Contact.objects.create(name="J. Smith", email="jane@example.com")
        form = {"email": "Jane@Example.com", "follow_up_date": "2026-03-04"}
        response = self.new_contact(**form)
        self.assertContains(response, "may already be in Pipeline")
        self.assertContains(response, "J. Smith")
        self.assertContains(response, 'value="2026-03-04"')  # what was typed is kept
        self.assertEqual(Contact.objects.count(), 1)

        self.new_contact(confirm_duplicate="1", **form)
        self.assertEqual(Contact.objects.count(), 2)

    def test_new_person_is_saved_without_a_warning(self):
        Contact.objects.create(name="Someone Else")
        self.new_contact()
        self.assertTrue(Contact.objects.filter(name="Jane Smith").exists())

    def test_business_filter(self):
        Contact.objects.create(name="Person A", business="Bakery")
        Contact.objects.create(name="Person B", business="Studio")
        response = self.client.get(reverse("crm:contact_list"), {"business": "Bakery"})
        self.assertEqual([c.name for c in response.context["contacts"]], ["Person A"])
        self.assertEqual(response.context["businesses"], ["Bakery", "Studio"])

    def test_dead_needs_a_reason(self):
        self.new_contact(status="dead")
        self.assertEqual(Contact.objects.count(), 0)


class SettingsTests(LoggedInTestCase):
    def test_currency_and_time_zone(self):
        buyer = Contact.objects.create(name="Buyer")
        Purchase.objects.create(contact=buyer, product="Course", amount=20)
        page = reverse("crm:contact_detail", args=[buyer.pk])
        self.assertContains(self.client.get(page), "£20.00")

        self.client.post(
            reverse("crm:preferences"),
            {"currency_symbol": "$", "time_zone": "Pacific/Auckland"},
        )
        self.assertEqual(Preferences.objects.count(), 1)
        response = self.client.get(page)
        self.assertContains(response, "$20.00")
        self.assertNotContains(response, "£")

    def test_today_follows_the_chosen_time_zone(self):
        Preferences(time_zone="Pacific/Auckland").save()
        noon_utc = timezone.datetime(2026, 1, 1, 12, tzinfo=timezone.get_fixed_timezone(0))
        with mock.patch("django.utils.timezone.now", return_value=noon_utc):
            response = self.client.get(reverse("crm:followups"))
            self.assertEqual(response.context["today"].isoformat(), "2026-01-02")
            self.assertEqual(claude.list_followups_due()["today"], "2026-01-02")
        timezone.deactivate()

    def test_unknown_time_zone_is_refused(self):
        self.client.post(
            reverse("crm:preferences"), {"currency_symbol": "$", "time_zone": "Mars/Base"}
        )
        self.assertFalse(Preferences.objects.exists())


class LoginRequiredTests(TestCase):
    def test_nothing_private_without_a_login(self):
        get_user_model().objects.create_superuser("owner@example.com", password="x")
        for path in ("/", "/export/", "/import/", "/reports/", "/settings/", "/settings/backup/",
                     "/research/", "/media/x.png"):
            with self.subTest(path):
                self.assertRedirects(
                    self.client.get(path), f"/accounts/login/?next={path}",
                    fetch_redirect_response=False,
                )
        self.assertEqual(self.client.get("/api/contacts/").status_code, 403)

    def test_backup_is_for_the_owner_only(self):
        self.client.force_login(get_user_model().objects.create_user("helper", password="x"))
        self.assertEqual(self.client.get("/settings/backup/").status_code, 403)


class ClaudeConnectorTests(LoggedInTestCase):
    def test_dead_needs_a_reason_and_is_on_the_timeline(self):
        contact = Contact.objects.create(name="Jane")
        self.assertIn("dead_reason", claude.update_contact(contact.pk, status="dead")["error"])
        contact.refresh_from_db()
        self.assertEqual(contact.status, "new")

        claude.update_contact(contact.pk, status="dead", dead_reason="No budget")
        self.assertEqual(
            contact.activities.get().content, "New → Dead / No interest (No budget)"
        )

    def test_create_contact(self):
        self.assertIn("error", claude.create_contact("Jane", "Bakery", "", status="dead"))
        result = claude.create_contact("Jane", "Bakery", "Asked for a quote", email="j@example.com")
        contact = Contact.objects.get(pk=result["created"]["id"])
        self.assertEqual(contact.activities.get().content, "Added by Claude")
        again = claude.create_contact("Other", "Bakery", "", email="J@example.com")
        self.assertEqual(again["exact_matches"][0]["match_reasons"], ["same email"])

    def test_values_that_do_not_fit_are_refused(self):
        contact = Contact.objects.create(name="Jane", profile_url="not a url")
        self.assertIn("error", claude.update_contact(contact.pk, add_tags="x" * 400))
        # An old bad value in another field does not get in the way.
        self.assertNotIn("error", claude.update_contact(contact.pk, status="replied"))

    def test_purchase_is_logged_once(self):
        contact = Contact.objects.create(name="Jane", revenue=500)
        for amount in ("20", "25"):  # the same order sent twice, with a correction
            result = claude.create_purchase(contact.pk, "Course", amount, external_order_id="A1")
        self.assertEqual(result["contact"]["revenue"], "525.00")
        self.assertEqual(
            sorted(contact.activities.values_list("activity_type", flat=True)),
            ["purchase_logged", "status_changed"],
        )


class TemporaryMediaMixin:
    def setUp(self):
        self.media = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        super().setUp()

    def add_screenshot(self, contact):
        interaction = Interaction(contact=contact, message="Hi")
        interaction.image.save("chat.png", ContentFile(b"picture"))
        return Path(interaction.image.path)


class ScreenshotTests(TemporaryMediaMixin, TransactionTestCase):
    def test_deleting_a_contact_deletes_their_screenshots(self):
        going, staying = (Contact.objects.create(name=n) for n in ("Going", "Staying"))
        gone, kept = self.add_screenshot(going), self.add_screenshot(staying)
        going.delete()
        self.assertFalse(gone.exists())
        self.assertTrue(kept.exists())


class BackupTests(TemporaryMediaMixin, TransactionTestCase):
    def test_backup_holds_the_database_and_screenshots(self):
        owner = get_user_model().objects.create_superuser("owner@example.com", password="x")
        self.client.force_login(owner)
        screenshot = self.add_screenshot(Contact.objects.create(name="Jane"))

        response = self.client.get(reverse("crm:backup"))
        self.assertIn("pipeline-backup-", response["Content-Disposition"])
        archive = zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content)))
        self.assertEqual(
            sorted(archive.namelist()),
            ["db/db.sqlite3", "media/" + screenshot.relative_to(self.media).as_posix()],
        )
        copy = sqlite3.connect(archive.extract("db/db.sqlite3", self.media / "restored"))
        self.addCleanup(copy.close)
        self.assertEqual(copy.execute("select name from crm_contact").fetchall(), [("Jane",)])


class ClaudeDesktopConfigTests(TestCase):
    """Uses a temporary file, never the real Claude Desktop settings."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.config = self.folder / "claude_desktop_config.json"
        self.original = json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "x"}}})
        self.config.write_text(self.original, encoding="utf-8")

    def connect(self):
        return desktop_connect.connect(self.folder, False, config_path=self.config)

    def test_other_settings_are_kept(self):
        self.assertEqual(self.connect(), "connected")
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(sorted(saved["mcpServers"]), ["other", "pipeline"])
        self.assertEqual(self.connect(), "unchanged")

    def test_a_failed_save_leaves_the_file_as_it_was(self):
        with mock.patch.object(desktop_connect.os, "replace", side_effect=PermissionError), \
                mock.patch("time.sleep"):
            self.assertTrue(self.connect().startswith("no-claude"))
        self.assertEqual(self.config.read_text(encoding="utf-8"), self.original)
        self.assertEqual([p.name for p in self.folder.iterdir()], [self.config.name])
