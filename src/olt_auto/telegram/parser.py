"""Flexible Telegram command and natural-text query parser for ONU optical lookups."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from olt_auto.config import settings
from olt_auto.drivers.registry import list_supported_brands, normalize_brand_key

# Trigger commands supported for optical power lookups
LOOKUP_COMMANDS: frozenset[str] = frozenset({"power", "laser", "onu"})

# Trigger keywords for natural-language queries in authorized chats
NATURAL_TRIGGER_RE = re.compile(r"\b(laser|power|optical)\b", re.IGNORECASE)

# Split tokens on commas, semicolons, whitespace, or pipes
_TOKEN_SPLIT_RE = re.compile(r"[\s,;|]+")

# Leading/trailing punctuation to strip from candidate username tokens
_EDGE_PUNCT_RE = re.compile(r"^[\s:;.,?!()\[\]{}\"'`•*\-]+|[\s:;.,?!()\[\]{}\"'`]+$")

# Numbered list prefixes like "1." or "2)"
_LIST_PREFIX_RE = re.compile(r"^\d+[.)]$")

# Filler words ignored ONLY in natural-text queries (never in explicit /power commands)
_NATURAL_STOPWORDS: frozenset[str] = frozenset(
    {
        "laser",
        "power",
        "optical",
        "onu",
        "check",
        "show",
        "get",
        "give",
        "please",
        "pls",
        "plz",
        "for",
        "of",
        "the",
        "a",
        "an",
        "and",
        "or",
        "is",
        "are",
        "me",
        "my",
        "user",
        "users",
        "client",
        "clients",
        "id",
        "ids",
        "status",
        "signal",
        "rx",
        "tx",
        "dbm",
        "info",
        "report",
        "sir",
        "bro",
        "bhai",
        "vai",
    }
)


@dataclass(slots=True)
class ParsedQuery:
    """Result of parsing a Telegram command or natural-text lookup message."""

    is_query: bool
    usernames: list[str] = field(default_factory=list)
    truncated: bool = False
    total_requested: int = 0
    source: str = "none"  # "command" | "natural" | "none"


@dataclass(slots=True)
class AllowGroupArgs:
    """Validated arguments for `/allow_group <chat_id> <vlan1,vlan2,...> [title]`."""

    chat_id: int
    vlan_ids: list[int]
    title: str | None = None


@dataclass(slots=True)
class AddOltArgs:
    """Validated arguments for `/add_olt <name> <brand> <host> [snmp_port] [community]`."""

    name: str
    brand: str
    host: str
    snmp_port: int = 161
    snmp_community: str = "public"


@dataclass(slots=True)
class AddMikrotikArgs:
    """Validated arguments for `/add_mikrotik <name> <host> <port> <username> <password> [ssl]`."""

    name: str
    host: str
    port: int
    username: str
    password: str
    use_ssl: bool = False


def _default_max_users() -> int:
    value = getattr(settings, "telegram_bulk_max_users", 20)
    return max(1, int(value))


def _extract_tokens(raw_text: str, *, strip_stopwords: bool) -> list[str]:
    """Split text into cleaned, deduplicated candidate PPPoE usernames."""
    if not raw_text:
        return []

    seen_lower: set[str] = set()
    usernames: list[str] = []

    for raw_token in _TOKEN_SPLIT_RE.split(raw_text.strip()):
        if not raw_token:
            continue
        # Skip @mentions (e.g. @MyOltBot) and numbered list markers (e.g. 1., 2))
        if raw_token.startswith("@") or _LIST_PREFIX_RE.match(raw_token):
            continue

        cleaned = _EDGE_PUNCT_RE.sub("", raw_token)
        if not cleaned:
            continue
        # Skip pure punctuation or slash commands embedded in text
        if cleaned.startswith("/"):
            continue

        lowered = cleaned.lower()
        if strip_stopwords and lowered in _NATURAL_STOPWORDS:
            continue

        if lowered not in seen_lower:
            seen_lower.add(lowered)
            usernames.append(cleaned)

    return usernames


def _cap_usernames(
    usernames: list[str],
    max_users: int | None,
) -> tuple[list[str], bool, int]:
    limit = _default_max_users() if max_users is None else max(1, max_users)
    total = len(usernames)
    if total > limit:
        return usernames[:limit], True, total
    return usernames, False, total


def parse_command_query(text: str, *, max_users: int | None = None) -> ParsedQuery:
    """Parse `/power`, `/laser`, or `/onu` commands with 1 or multiple usernames.

    Supports space-, comma-, semicolon-, or newline-separated usernames as well as
    bot-targeted commands like `/laser@MyOltBot USER1, USER2`.
    """
    if not text:
        return ParsedQuery(is_query=False)

    stripped = text.strip()
    if not stripped.startswith("/"):
        return ParsedQuery(is_query=False)

    # Separate command token from the rest (preserving newlines in the body)
    match = re.match(r"^/([a-zA-Z0-9_]+)(?:@[a-zA-Z0-9_]+)?(?:\s+([\s\S]*))?$", stripped)
    if not match:
        return ParsedQuery(is_query=False)

    cmd = match.group(1).lower()
    if cmd not in LOOKUP_COMMANDS:
        return ParsedQuery(is_query=False)

    body = match.group(2) or ""
    tokens = _extract_tokens(body, strip_stopwords=False)
    capped, truncated, total = _cap_usernames(tokens, max_users)
    return ParsedQuery(
        is_query=True,
        usernames=capped,
        truncated=truncated,
        total_requested=total,
        source="command",
    )


def parse_natural_query(text: str, *, max_users: int | None = None) -> ParsedQuery:
    """Parse natural-text messages containing `laser`, `power`, or `optical`.

    Examples:
        - `SHAFIQUL-KD laser`
        - `laser SHAFIQUL-KD, AZIZUL-KS`
        - `optical power:\nSHAFIQUL-KD\nAZIZUL-KS`
    """
    if not text:
        return ParsedQuery(is_query=False)

    stripped = text.strip()
    if not stripped or stripped.startswith("/"):
        return ParsedQuery(is_query=False)

    if not NATURAL_TRIGGER_RE.search(stripped):
        return ParsedQuery(is_query=False)

    tokens = _extract_tokens(stripped, strip_stopwords=True)
    if not tokens:
        return ParsedQuery(is_query=False)

    capped, truncated, total = _cap_usernames(tokens, max_users)
    return ParsedQuery(
        is_query=True,
        usernames=capped,
        truncated=truncated,
        total_requested=total,
        source="natural",
    )


def parse_lookup_message(text: str, *, max_users: int | None = None) -> ParsedQuery:
    """Parse either a lookup slash command or a natural-text optical query."""
    if not text:
        return ParsedQuery(is_query=False)
    if text.lstrip().startswith("/"):
        return parse_command_query(text, max_users=max_users)
    return parse_natural_query(text, max_users=max_users)


def parse_allow_group_args(args: Sequence[str]) -> AllowGroupArgs:
    """Parse `/allow_group <chat_id> <vlan1,vlan2,...> [title]`.

    Raises ValueError with a user-friendly usage message on invalid input.
    """
    if len(args) < 2:
        raise ValueError("Usage: /allow_group <chat_id> <vlan1,vlan2,...> [title]")

    try:
        chat_id = int(args[0].strip())
    except ValueError as exc:
        raise ValueError(f"Invalid chat_id: {args[0]!r}. Must be an integer.") from exc

    raw_vlans = [v.strip() for v in args[1].split(",") if v.strip()]
    if not raw_vlans:
        raise ValueError("At least one VLAN ID is required (e.g. 101,102).")

    vlan_ids: list[int] = []
    seen: set[int] = set()
    for raw_vlan in raw_vlans:
        try:
            vid = int(raw_vlan)
        except ValueError as exc:
            raise ValueError(f"Invalid VLAN ID: {raw_vlan!r}. Must be an integer 1-4094.") from exc
        if not (1 <= vid <= 4094):
            raise ValueError(f"VLAN ID {vid} out of valid range (1-4094).")
        if vid not in seen:
            seen.add(vid)
            vlan_ids.append(vid)

    title = " ".join(args[2:]).strip() if len(args) > 2 else None
    return AllowGroupArgs(chat_id=chat_id, vlan_ids=vlan_ids, title=title or None)


def parse_remove_group_args(args: Sequence[str]) -> int:
    """Parse `/remove_group <chat_id>` and return the integer chat_id."""
    if len(args) != 1:
        raise ValueError("Usage: /remove_group <chat_id>")
    try:
        return int(args[0].strip())
    except ValueError as exc:
        raise ValueError(f"Invalid chat_id: {args[0]!r}. Must be an integer.") from exc


# Friendly brand aliases accepted in `/add_olt`
_BRAND_ALIASES: dict[str, str] = {
    "cdata": "cdata_epon",
    "vsol": "vsol_epon",
    "v_sol": "vsol_epon",
    "hsgq": "hsgq_epon",
    "hsgq_xe04r": "hsgq_epon",
}


def parse_add_olt_args(
    args: Sequence[str],
    *,
    supported_brands: Sequence[str] | None = None,
) -> AddOltArgs:
    """Parse `/add_olt <name> <brand> <host> [snmp_port] [community]`."""
    if len(args) < 3:
        raise ValueError("Usage: /add_olt <name> <brand> <host> [snmp_port] [community]")

    name = args[0].strip()
    raw_brand = args[1].strip()
    host = args[2].strip()
    if not name or not host:
        raise ValueError("OLT name and host must not be empty.")

    normalized_brand = normalize_brand_key(raw_brand)
    brand_key = _BRAND_ALIASES.get(normalized_brand, normalized_brand)
    valid_brands = (
        list(supported_brands) if supported_brands is not None else list_supported_brands()
    )
    if brand_key not in valid_brands:
        allowed_str = ", ".join(valid_brands)
        raise ValueError(f"Unsupported OLT brand: {raw_brand!r}. Supported: {allowed_str}")

    snmp_port = 161
    if len(args) >= 4:
        try:
            snmp_port = int(args[3].strip())
        except ValueError as exc:
            raise ValueError(
                f"Invalid snmp_port: {args[3]!r}. Must be an integer 1-65535."
            ) from exc
        if not (1 <= snmp_port <= 65535):
            raise ValueError(f"SNMP port {snmp_port} out of valid range (1-65535).")

    snmp_community = " ".join(args[4:]).strip() if len(args) >= 5 else "public"
    if not snmp_community:
        snmp_community = "public"

    return AddOltArgs(
        name=name,
        brand=brand_key,
        host=host,
        snmp_port=snmp_port,
        snmp_community=snmp_community,
    )


def parse_add_mikrotik_args(args: Sequence[str]) -> AddMikrotikArgs:
    """Parse `/add_mikrotik <name> <host> <port> <username> <password> [ssl]`."""
    if len(args) < 5 or len(args) > 6:
        raise ValueError(
            "Usage: /add_mikrotik <name> <host> <port> <username> <password> [ssl]"
        )

    name = args[0].strip()
    host = args[1].strip()
    username = args[3].strip()
    password = args[4]
    if not name or not host or not username or not password:
        raise ValueError("Name, host, username, and password must not be empty.")

    try:
        port = int(args[2].strip())
    except ValueError as exc:
        raise ValueError(f"Invalid port: {args[2]!r}. Must be an integer 1-65535.") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"Port {port} out of valid range (1-65535).")

    use_ssl = False
    if len(args) == 6:
        flag = args[5].strip().lower()
        if flag in {"ssl", "true", "1", "yes", "on"}:
            use_ssl = True
        elif flag in {"nossl", "false", "0", "no", "off"}:
            use_ssl = False
        else:
            raise ValueError(
                f"Invalid ssl flag: {args[5]!r}. Use true/false or ssl/nossl."
            )

    return AddMikrotikArgs(
        name=name,
        host=host,
        port=port,
        username=username,
        password=password,
        use_ssl=use_ssl,
    )


def parse_name_or_id_args(args: Sequence[str], *, command: str) -> str | int:
    """Parse `/remove_olt <name_or_id>` or `/remove_mikrotik <name_or_id>`."""
    if len(args) != 1 or not args[0].strip():
        raise ValueError(f"Usage: /{command} <name_or_id>")
    raw = args[0].strip()
    if raw.isdigit():
        return int(raw)
    return raw
