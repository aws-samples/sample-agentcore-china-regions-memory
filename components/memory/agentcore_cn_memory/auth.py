"""Caller authentication via a presigned STS GetCallerIdentity URL (sent by the agentcore-cn SDK).

The client signs ``sts:GetCallerIdentity`` with its own credentials and sends the presigned URL in the
``X-AgentCore-CN-Identity`` header. We call STS with it; STS answers with the caller's ARN only if the signature
is valid. The URL host is checked so the header cannot be abused to make the service call arbitrary URLs.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx
from defusedxml import ElementTree as ET  # STS response is parsed with entity expansion disabled

from .config import Settings
from .errors import AccessDeniedException

IDENTITY_HEADER = "x-agentcore-cn-identity"
_STS_HOST = re.compile(r"^sts(\.[a-z0-9-]+)?\.amazonaws\.com(\.cn)?$")
_CACHE_SECONDS = 300
_NS = {"sts": "https://sts.amazonaws.com/doc/2011-06-15/"}


class Authenticator:
    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.settings = settings
        self.http = http or httpx.Client(timeout=5)
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def authenticate(self, header: str | None) -> str:
        """Return the caller ARN, or raise AccessDeniedException."""
        if self.settings.auth_disabled:
            return "anonymous"
        if not header:
            raise AccessDeniedException("Missing caller identity; install and enable the agentcore-cn SDK")
        key = hashlib.sha256(header.encode()).hexdigest()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
        arn = self._call_sts(header)
        if not self._allowed(arn):
            raise AccessDeniedException(f"{arn} is not allowed to access this memory service")
        with self._lock:
            self._cache[key] = (time.time() + _CACHE_SECONDS, arn)
        return arn

    def _call_sts(self, header: str) -> str:
        try:
            doc = json.loads(base64.b64decode(header))
            url = doc["url"]
        except (ValueError, KeyError, TypeError) as exc:
            raise AccessDeniedException("Malformed caller identity header") from exc
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if parts.scheme != "https" or not _STS_HOST.match(parts.hostname or "") or query.get("Action") != ["GetCallerIdentity"]:
            raise AccessDeniedException("Caller identity must be a presigned sts:GetCallerIdentity URL")
        try:
            response = self.http.get(url, headers={k: v for k, v in (doc.get("headers") or {}).items()})
        except httpx.HTTPError as exc:
            raise AccessDeniedException(f"Could not verify caller identity: {exc}") from exc
        if response.status_code != 200:
            raise AccessDeniedException("Caller identity signature rejected by STS")
        node = ET.fromstring(response.text).find(".//sts:Arn", _NS)
        if node is None or not node.text:
            raise AccessDeniedException("Unexpected STS response")
        return node.text

    def _allowed(self, arn: str) -> bool:
        # Any valid AWS identity can sign GetCallerIdentity, so default to "same account only".
        patterns = self.settings.allowed_principals or [f"arn:*:*::{self.settings.account_id}:*"]
        return any(fnmatch.fnmatchcase(arn, p) for p in patterns)
