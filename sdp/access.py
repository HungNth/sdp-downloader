"""Access decisions independent of Telegram handlers and storage."""
from dataclasses import dataclass


@dataclass(frozen=True)
class AccessPolicy:
    lite: bool
    admin_id: int
    database_healthy: bool
    whitelist: bool
    static_groups: frozenset[str] = frozenset()
    listed_groups: frozenset[str] = frozenset()
    static_users: frozenset[str] = frozenset()
    listed_users: frozenset[str] = frozenset()

    def resolve(self, user_id, chat_id, is_group=False):
        if self.lite:
            if not is_group:
                return "none"
            if self.static_groups and str(chat_id) not in self.static_groups:
                return "none"
            return "lite"
        if self.admin_id and user_id == self.admin_id:
            return "admin"
        # Fail closed: unreadable settings must never disable access restrictions.
        if not self.database_healthy:
            return "none"
        if not self.whitelist:
            return "extended"
        if is_group:
            if str(chat_id) in (self.static_groups | self.listed_groups):
                return "extended"
            return "none"
        if str(user_id) in (self.static_users | self.listed_users):
            return "extended"
        return "none"


def parse_access_ident(raw):
    """Classify a strict non-zero ASCII integer ID as ('user'|'group', normalized)."""
    s = str(raw or "").strip().replace(" ", "")
    if not s:
        return None
    if s.startswith("-"):
        digits = s[1:]
        if not digits.isascii() or not digits.isdigit():
            return None
        val = int(s)
        return ("group", str(val)) if val < 0 else None
    if not s.isascii() or not s.isdigit():
        return None
    val = int(s)
    return ("user", str(val)) if val > 0 else None


def norm_ident(kind, raw):
    """Normalize a strict numeric user or group identifier; return '' when invalid."""
    parsed = parse_access_ident(raw)
    if parsed is None:
        return ""
    if kind in ("user", "group") and parsed[0] != kind:
        return ""
    return parsed[1]


def parse_env_ids(raw, expected_kind):
    """Parse comma/semicolon-separated IDs for expected_kind, collecting malformed tokens."""
    valid = []
    invalid = []
    for token in str(raw or "").replace(";", ",").split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        ident = norm_ident(expected_kind, cleaned)
        if ident:
            valid.append(ident)
        else:
            invalid.append(cleaned)
    return frozenset(valid), invalid


def boolean_setting(raw):
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def bounded_setting(raw, definition):
    default, cast, low, high = definition
    if raw is None:
        return default()
    try:
        return max(low, min(high, cast(raw)))
    except (TypeError, ValueError):
        return default()
