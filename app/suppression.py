from __future__ import annotations

import re
from typing import Iterable

from .db import Database, utc_now


def normalize_email(value: str) -> str:
    return value.strip().lower()


def normalize_domain(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"^https?://", "", value).split("/", 1)[0]
    return value.removeprefix("www.")


class SuppressionService:
    def __init__(self, db: Database):
        self.db = db

    def add(self, scope: str, entry_type: str, value: str, reason: str, source: str = "manual") -> None:
        value = normalize_email(value) if entry_type == "EMAIL" else normalize_domain(value) if entry_type == "DOMAIN" else value.strip().lower()
        self.db.execute(
            "INSERT OR IGNORE INTO suppression_list(scope,entry_type,value,reason,source,created_at) VALUES(?,?,?,?,?,?)",
            (scope, entry_type.upper(), value, reason, source, utc_now()),
        )

    def blocked(self, campaign_id: str, email: str, company_name: str = "", no_go_list_ids: list[str] | None = None) -> tuple[bool, str | None]:
        email = normalize_email(email)
        domain = email.split("@", 1)[1] if "@" in email else ""
        checks = [
            ("EMAIL", email),
            ("DOMAIN", normalize_domain(domain)),
            ("COMPANY", company_name.strip().lower()),
        ]
        for entry_type, value in checks:
            if not value:
                continue
            row = self.db.fetchone(
                "SELECT scope, reason FROM suppression_list WHERE active=1 AND entry_type=? AND value=? AND (scope='global' OR scope=?) LIMIT 1",
                (entry_type, value, campaign_id),
            )
            if row:
                return True, f"{row['scope']}:{entry_type}:{row['reason'] or 'suppressed'}"
        # Only lists explicitly selected in this campaign configuration apply.
        selected = tuple(no_go_list_ids or [])
        if selected:
            placeholders = ",".join("?" for _ in selected)
            row = self.db.fetchone(
                f"""SELECT ng.scope, e.entry_type, e.reason FROM no_go_entries e
                    JOIN no_go_lists ng ON ng.id=e.list_id
                    WHERE e.active=1 AND ng.active=1 AND e.list_id IN ({placeholders})
                    AND ((e.entry_type='EMAIL' AND e.value=?) OR (e.entry_type='DOMAIN' AND e.value=?) OR (e.entry_type='COMPANY' AND e.value=?))
                    LIMIT 1""",
                (*selected, email, normalize_domain(domain), company_name.strip().lower()),
            )
        else:
            row = None
        if row:
            return True, f"campaign:{row['entry_type']}:{row['reason'] or 'no-go'}"
        return False, None

    def import_entries(self, scope: str, entries: Iterable[tuple[str, str, str]]) -> int:
        count = 0
        for entry_type, value, reason in entries:
            self.add(scope, entry_type, value, reason)
            count += 1
        return count
