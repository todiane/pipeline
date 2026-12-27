# crm/signals.py
"""Clean-up when purchases and interactions are deleted.

Signals rather than delete() methods, because deleting a contact and "delete
selected" in the admin both remove these rows without calling delete() on each.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import Interaction, Purchase, adjust_contact_revenue


@receiver(post_delete, sender=Purchase)
def take_off_revenue(sender, instance, **kwargs):
    adjust_contact_revenue(instance.contact_id, -Decimal(str(instance.amount)))


@receiver(post_delete, sender=Interaction)
def delete_screenshot(sender, instance, **kwargs):
    """Screenshots can hold private conversations, so the file goes too."""
    if not instance.image:
        return
    storage, name = instance.image.storage, instance.image.name

    def remove():
        try:
            storage.delete(name)
        except OSError:
            pass  # e.g. open in another program; the record itself is gone

    transaction.on_commit(remove)
