# crm/duplicates.py
"""One set of rules for "is this person already in Pipeline?", shared by the Add
Contact page, CSV import and the Claude connector."""
import re

from django.db.models import Q

from .models import Contact


def normalize_url(url):
    """Scheme-less, www-less, lowercase host + path without trailing slash, so
    'https://www.Jane.com/' and 'jane.com' compare equal."""
    u = (url or "").strip().lower()
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.split("#", 1)[0].split("?", 1)[0]
    return u.rstrip("/")


def normalize_handle(handle):
    return (handle or "").strip().lstrip("@").lower()


def find_matches(name="", website="", email="", social_handle="", profile_url=""):
    """Returns (exact, possible), each a list of (contact, [reasons]).

    'exact' = a strong identifier matches (email, handle, same URL, or the
    exact same name). 'possible' = a weaker signal (partial name, or the URL
    only appearing in someone's notes) worth a human glance."""
    exact = {}
    possible = {}

    def add(bucket, contact, reason):
        reasons = bucket.setdefault(contact.id, (contact, []))[1]
        if reason not in reasons:
            reasons.append(reason)

    email = (email or "").strip()
    if email:
        for c in Contact.objects.filter(email__iexact=email):
            add(exact, c, "same email")

    handle = normalize_handle(social_handle)
    if handle:
        for c in Contact.objects.filter(
            Q(social_handle__iexact=handle) | Q(social_handle__iexact="@" + handle)
        ):
            add(exact, c, "same social handle")

    for raw in (website, profile_url):
        url = normalize_url(raw)
        if not url:
            continue
        # Filter coarsely in SQL, then compare normalised forms in Python so
        # scheme/www/trailing-slash differences don't hide a duplicate.
        for c in Contact.objects.filter(profile_url__icontains=url.split("/", 1)[0]):
            if normalize_url(c.profile_url) == url:
                add(exact, c, f"same URL ({url})")
        for c in Contact.objects.filter(notes__icontains=url):
            add(possible, c, f"URL {url} mentioned in notes")

    name = (name or "").strip()
    if name:
        for c in Contact.objects.filter(name__iexact=name):
            add(exact, c, "same name")

        # Word overlap, in either direction, catches "Jane Smith" vs
        # "Jane Smith Coaching" or "J. Smith". Pull candidates sharing any
        # longer word in SQL, then compare word sets in Python.
        def tokens(s):
            return {w for w in re.findall(r"[a-z0-9']+", s.lower()) if len(w) >= 3}

        wanted = tokens(name)
        q = Q(name__icontains=name)
        for w in wanted:
            q |= Q(name__icontains=w)
        for c in Contact.objects.filter(q):
            have = tokens(c.name)
            shared = wanted & have
            if (name.lower() in c.name.lower() or c.name.lower() in name.lower()
                    or (shared and (shared == wanted or shared == have or len(shared) >= 2))):
                add(possible, c, "similar name")

    for cid in exact:
        possible.pop(cid, None)
    return list(exact.values()), list(possible.values())


class ImportIndex:
    """Spots duplicates while importing a CSV, including repeats inside the file,
    without a set of database queries for every row.

    An email, handle or profile URL already in use is a duplicate. A name on its
    own only counts when the row has none of those, because two different people
    can share a name."""

    def __init__(self):
        self._seen = set()
        for row in Contact.objects.order_by().values_list(
            "name", "email", "social_handle", "profile_url"
        ):
            self.add(*row)

    @staticmethod
    def _identifiers(email, social_handle, profile_url):
        pairs = (
            ("email", (email or "").strip().lower()),
            ("handle", normalize_handle(social_handle)),
            ("url", normalize_url(profile_url)),
        )
        return {pair for pair in pairs if pair[1]}

    @staticmethod
    def _name(name):
        return ("name", (name or "").strip().casefold())

    def add(self, name, email, social_handle, profile_url):
        self._seen |= self._identifiers(email, social_handle, profile_url)
        self._seen.add(self._name(name))

    def is_duplicate(self, name, email, social_handle, profile_url):
        identifiers = self._identifiers(email, social_handle, profile_url)
        return bool((identifiers or {self._name(name)}) & self._seen)
