"""Authorization and navigation rules for explicitly approved sources."""

import hashlib
import json
import re
import secrets
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import select
from whatwg_url import parse_url

from monitoring.capabilities import AgentCapability
from monitoring.models import MonitoringAgent

HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
LOCAL_SUFFIXES = {"localhost", "local", "internal", "lan", "home", "test", "invalid", "onion"}
SECRET_KEY = re.compile(
    r"token|password|passwd|secret|session|credential|auth|signature|code$", re.I
)


class MonitoringError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def fingerprint(payload) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def origin(url: str, *, allow_http: bool = False) -> str:
    """Named public origins on the scheme’s ordinary port."""
    try:
        if any(ord(char) <= 32 or ord(char) == 127 or char == chr(92) for char in url):
            raise ValueError
        parsed = urlsplit(url)
        host = (parsed.hostname or "").encode("idna").decode("ascii")
        labels = host.split(".")
        scheme = parsed.scheme
        default_port = 443 if scheme == "https" else 80
        if (
            (scheme != "https" and not (allow_http and scheme == "http"))
            or parsed.port not in (None, default_port)
            or parsed.username is not None
            or len(host) > 253
            or len(labels) < 2
            or not all(HOST.fullmatch(label) for label in labels)
            or labels[-1] in LOCAL_SUFFIXES
            or not re.fullmatch(r"[a-z][a-z0-9-]*", labels[-1])
            or host.endswith(".home.arpa")
            or any(
                SECRET_KEY.search(key) for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
            )
            or any(
                SECRET_KEY.search(key)
                for key, _ in parse_qsl(parsed.fragment, keep_blank_values=True)
            )
        ):
            raise ValueError
    except (ValueError, UnicodeError) as error:
        raise MonitoringError(422, "URL_NOT_ALLOWED") from error
    return f"{scheme}://{host}"


def approve_origins(url, additional):
    approved = {origin(url)}
    for item in additional:
        site = origin(item)
        parts = urlsplit(item)
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise MonitoringError(422, "EXPECTED_HTTPS_ORIGIN")
        approved.add(site)
    return sorted(approved)


def check_origin(url, origins):
    if origin(url) not in origins:
        raise MonitoringError(422, "URL_NOT_APPROVED")


def trusted_origin(url: str | None, *, allow_http: bool) -> str:
    # Match Firefox's URL parser for IDNs and unusual host spellings. Reject
    # credentials and ambiguous or sensitive input before canonicalization.
    try:
        if not url or len(url.encode()) > 2048:
            raise ValueError
        authority = re.match(r"https?://([^/?#]+)", url, re.I)
        if not authority or "@" in authority[1] or re.search(r"[\x00-\x20\\\x7f]", url):
            raise ValueError
        parsed = parse_url(url)
        if parsed is None or parsed.username is not None or parsed.password is not None:
            raise ValueError
        return origin(parsed.href, allow_http=allow_http)
    except (ValueError, UnicodeError) as error:
        raise MonitoringError(422, "URL_NOT_ALLOWED") from error


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def authorize_admin(offered, configured):
    if not configured:
        raise MonitoringError(503, "ENROLLMENT_DISABLED")
    if not secrets.compare_digest(offered.encode(), configured.encode()):
        raise MonitoringError(401, "INVALID_OPERATOR_TOKEN")


async def authenticate_agent(
    session, token, capability: AgentCapability, *, lock=True
) -> MonitoringAgent:
    query = select(MonitoringAgent).where(MonitoringAgent.token_digest == token_digest(token))
    agent = await session.scalar(query.with_for_update() if lock else query)
    if agent is None or not agent.enabled:
        raise MonitoringError(401, "INVALID_AGENT_TOKEN")
    if capability not in agent.capabilities:
        raise MonitoringError(403, "AGENT_CAPABILITY_REQUIRED")
    return agent
