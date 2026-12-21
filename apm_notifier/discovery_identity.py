"""Additional identities for web discoveries shared with ordinary board alerts."""
import re
from urllib.parse import parse_qs, urlsplit

from .discovery_boards import parse_url
from .models import posting_key


def _label(text):
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def aliases(company, url, requisition_id):
    """Resolve equivalent board links even when a tracker uses another employer name."""
    company = _label(re.sub(r"(?:,?\s+(?:inc|llc|ltd|limited|corp|corporation)\.?)+$", "", company, flags=re.I))
    keys = set()
    posting = parse_url(url)
    if posting:
        keys.add(("board", *posting.key))
    for req in ("", requisition_id):
        identifier = posting_key(company, url, req)[1]
        keys.add(("posting", company, identifier))
    gh_id = parse_qs(urlsplit(url).query).get("gh_jid", [""])[0]
    if gh_id.isdigit():
        keys.add(("posting", company, "req:" + gh_id))
    return keys


def repost(company, title, location):
    """For ambiguous ads require exact normalized employer, function and location."""
    company = re.sub(r"(?:,?\s+(?:inc|llc|ltd|limited|corp|corporation)\.?)+$", "", company, flags=re.I)
    title = re.sub(r"\b(?:reposted?|reposting)\b", "", title, flags=re.I)
    return _label(company), _label(title), _label(location)


class History:
    def __init__(self, connection, *, hourly_only=False):
        self.keys = set()
        self.reposts = set()
        sql = """SELECT company, url, requisition_id, title, location FROM jobs
                 WHERE notified_at IS NOT NULL"""
        if hourly_only:
            sql += " AND source_id = 'hourly-discovery'"
        for company, url, req, title, place in connection.execute(sql):
            self.keys.update(aliases(company, url, req))
            if place:
                self.reposts.add(repost(company, title, place))

    def contains(self, job):
        if self.keys.intersection(aliases(job.company, job.url, job.requisition_id)):
            return True
        return bool(job.location and repost(job.company, job.title, job.location) in self.reposts)
