# crm/alerts.py
"""Error alerts for the self-hosted install.

Unhandled errors are emailed through a separate alert mailbox (ALERT_EMAIL_*),
independent of this app's own mail settings, so an alert still arrives when the
app's SMTP is broken.

It does nothing unless ALERT_EMAIL_HOST_USER is set, so the packaged desktop app
never tries to send mail. It fails silently by design: prove any change with a
real test send.
"""
import logging

from django.utils.log import AdminEmailHandler


class DisallowedHostFilter(logging.Filter):
    """Drop DisallowedHost errors (internet scanners) so they don't flood the inbox."""

    def filter(self, record):
        if record.exc_info:
            from django.core.exceptions import DisallowedHost

            if record.exc_info[0] is DisallowedHost:
                return False
        return True


class CentralAdminEmailHandler(AdminEmailHandler):
    def emit(self, record):
        from django.conf import settings as s

        if not getattr(s, "ALERT_EMAIL_HOST_USER", ""):
            return
        super().emit(record)

    def send_mail(self, subject, message, *args, **kwargs):
        # Django 6.1 refuses a handler that has a "connection" method, and a
        # fail_silently passed next to a connection: the connection carries it.
        from django.core.mail import mail_admins

        kwargs.pop("fail_silently", None)
        mail_admins(subject, message, *args, connection=self.alert_connection(), **kwargs)

    def alert_connection(self):
        from django.conf import settings as s
        from django.core.mail import get_connection

        return get_connection(
            backend="django.core.mail.backends.smtp.EmailBackend",
            host=s.ALERT_EMAIL_HOST,
            port=s.ALERT_EMAIL_PORT,
            username=s.ALERT_EMAIL_HOST_USER,
            password=s.ALERT_EMAIL_HOST_PASSWORD,
            use_tls=s.ALERT_EMAIL_USE_TLS,
            fail_silently=True,
            # Fires inside error handling for any 500: cap it so a stalled
            # mailbox connection cannot hang the request that triggered it.
            timeout=10,
        )
