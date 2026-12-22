"""Optional, read only: the error reports BizDocs already sends to Sentry (personal data is removed by BizDocs
before sending). Needs a Sentry token with "Issue & Event: Read" only. Without it, nothing here runs."""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

from .redact import redact_text


class Sentry:
    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.sentry_token)

    def issues(self, query: str, period: str = "", limit: int = 10) -> list[dict] | None:
        """None when Sentry cannot be read."""
        q = {"project": self.cfg.sentry_project, "query": query, "limit": str(limit), "sort": "freq"}
        if period:
            q["statsPeriod"] = period
        req = urllib.request.Request(
            f"{self.cfg.sentry_api}/organizations/{self.cfg.sentry_org}/issues/?{urllib.parse.urlencode(q)}",
            headers={"Authorization": f"Bearer {self.cfg.sentry_token}", "User-Agent": "bizdocs-sentinel"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                rows = json.loads(r.read())
            return [{"title": redact_text(str(x.get("title") or ""))[:160], "where": str(x.get("culprit") or "")[:100],
                     "count": int(x.get("count") or 0), "last": str(x.get("lastSeen") or "")[:16]} for x in rows]
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def new_in(self, sha: str) -> list[dict] | None:
        """Errors first seen in this deployed version."""
        return self.issues(f"firstRelease:{sha}") if re.fullmatch(r"[0-9a-f]{40}", sha or "") else []

    def for_case(self) -> str:
        rows = self.issues("is:unresolved", "24h", 12) if self.enabled else None
        if not rows:
            return ""
        return "\n<recent_app_errors source=\"Sentry, last 24 hours, may be unrelated\">\n" + "\n".join(
            f"{r['count']}x {r['title']} | {r['where']} | last {r['last']}".replace("<", "‹") for r in rows) \
            + "\n</recent_app_errors>"
