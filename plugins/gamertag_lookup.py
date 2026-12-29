"""Look up Xbox gamertags and register verified XUIDs in BSM's player database."""

import asyncio
import ipaddress
import math
import re
import secrets
import socket
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

import aiohttp
from fastapi import HTTPException, Response, Security
from fastapi.responses import JSONResponse
from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, SecretStr, ValidationError,
    model_validator,
)

from bedrock_server_manager import PluginBase, UserResponse, require_permissions
from bedrock_server_manager.models import (
    AddPlayersManuallyRequest,
    AddPlayersManuallyResponse,
    PlayerPayload,
)

VERSION = "0.3.0"
CREDENTIALS_PAGE = "Administration → Credentials"
MAX_TAGS = 50
MAX_INPUT = 4096
CONCURRENCY = 2
BATCH_TTL = 300
MAX_BATCHES = 64
LOOKUP_BUDGET = 25
Status = Literal["found", "not_found", "unverified", "error", "rate_limited"]


def validate_url(template: str, variable: str) -> None:
    placeholder = "{" + variable + "}"
    if (
        template.count(placeholder) != 1
        or any(c in template.replace(placeholder, "") for c in "{}")
        or any(c.isspace() or not c.isprintable() or c == chr(92) for c in template)
    ):
        raise ValueError(f"URL must contain exactly one {placeholder} placeholder")
    parsed = urlsplit(template.replace(placeholder, "BSMplaceholder"))
    # A DNS hostname only: literal IPs bypass aiohttp's resolver.
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.port not in (None, 443)
        or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host)
        or host.endswith((".local", ".localhost", ".internal", ".test", ".onion", ".invalid"))
        or "bsmplaceholder" in host
        or placeholder not in (urlsplit(template).path + "?" + urlsplit(template).query)
    ):
        raise ValueError("Endpoint must be a public HTTPS DNS URL with the placeholder in its path or query")


class PublicResolver(aiohttp.ThreadedResolver):
    """Validate the actual DNS answers used by aiohttp, not a separate preflight."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        addresses = await super().resolve(host, port, family)
        for address in addresses:
            ip = ipaddress.ip_address(address["host"].split("%", 1)[0])
            if not ip.is_global or ip.is_multicast:
                raise OSError("Provider resolved to a non-public address")
        return addresses


def https_origin(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    return parsed.hostname or "", parsed.port or 443


# Only actual named provider credentials are declared in the central editor.
# Custom providers use BSM's scoped key-file API instead.
TOKEN_MAX_LENGTH = 4096
BUILTIN_TOKEN_ORIGINS = {
    "geysermc": ("api.geysermc.org", 443),
    "playerdb": ("playerdb.co", 443),
}


def validate_token(token: SecretStr) -> SecretStr:
    value = token.get_secret_value()
    if not (0 < len(value) <= TOKEN_MAX_LENGTH and
            re.fullmatch(r"[!-~](?:[ -~]*[!-~])?", value)):
        raise ValueError("Token must be nonempty printable ASCII without surrounding spaces")
    return token


Token = Annotated[
    SecretStr,
    Field(min_length=1, max_length=TOKEN_MAX_LENGTH),
    AfterValidator(validate_token),
]


class GamertagLookupCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    geysermc_token: Token | None = Field(
        default=None, title="GeyserMC token",
        description="Optional token for api.geysermc.org. Enable authentication in provider settings if needed.",
    )
    playerdb_token: Token | None = Field(
        default=None, title="PlayerDB token",
        description="Optional token for playerdb.co. Enable authentication in provider settings if needed.",
    )


class AuthenticationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    header: str = Field(
        default="Authorization", min_length=1, max_length=80,
        description="Authentication header, e.g. Authorization, X-API-Key or X-Authorization."
    )
    prefix: str = Field(
        default="Bearer", max_length=64,
        description="Header value prefix followed by one space; use an empty string for a raw API key."
    )
    send_to_reverse: bool = Field(
        default=True, description="Also authenticate the reverse lookup. Requires the same HTTPS origin."
    )

    @model_validator(mode="after")
    def validate_auth(self):
        # Restrict headers to common authentication names. Never allow
        # routing, cookie, proxy or request-framing headers to be overwritten.
        name = self.header.casefold()
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", self.header)
            or not (
                name in {"authorization", "api-key", "apikey", "token", "access-token",
                         "authentication", "ocp-apim-subscription-key"}
                or (name.startswith("x-") and not name.startswith(("x-forwarded-", "x-original-", "x-rewrite-"))
                    and name not in {"x-real-ip", "x-http-method-override", "x-method-override"})
            )
        ):
            raise ValueError("Use an authentication header such as Authorization or X-API-Key")
        if self.prefix and (
            not re.fullmatch(r"[!-~](?:[ -~]*[!-~])?", self.prefix)
        ):
            raise ValueError("Authentication prefix must be printable ASCII without surrounding spaces")
        return self


class CredentialUnavailable(Exception):
    """Safe, user-facing credential configuration error."""


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$", description="Unique stable provider ID.")
    label: str = Field(min_length=1, max_length=80, description="Name shown in the provider selector.")
    enabled: bool = True
    lookup_url: str = Field(min_length=1, max_length=2048, description="HTTPS GET URL containing {gamertag}.")
    xuid_path: str = Field(default="xuid", min_length=1, max_length=256, description="Dot-separated JSON path to the XUID; numeric segments index arrays.")
    gamertag_path: str | None = Field(default="gamertag", max_length=256, description="JSON path to the canonical gamertag; null when using reverse lookup only.")
    reverse_url: str | None = Field(default=None, max_length=2048, description="Optional HTTPS GET verification URL containing {xuid}.")
    reverse_gamertag_path: str = Field(default="gamertag", min_length=1, max_length=256, description="JSON path to the name in the reverse response.")
    max_tag_length: int = Field(default=32, ge=1, le=32)
    auth: AuthenticationConfig | None = Field(default=None, description="Optional authentication; null for public endpoints.")

    @model_validator(mode="after")
    def validate_provider(self):
        validate_url(self.lookup_url, "gamertag")
        if self.auth:
            if self.id in BUILTIN_TOKEN_ORIGINS:
                if https_origin(self.lookup_url) != BUILTIN_TOKEN_ORIGINS[self.id]:
                    raise ValueError("Built-in provider authentication requires its designated HTTPS origin; use a custom provider ID for another host")
            elif len(https_origin(self.lookup_url)[0]) > 240:
                raise ValueError("Authenticated custom provider hostname must be at most 240 characters")
        if self.reverse_url is not None:
            validate_url(self.reverse_url, "xuid")
            if (self.auth and self.auth.send_to_reverse
                    and https_origin(self.lookup_url) != https_origin(self.reverse_url)):
                raise ValueError("Authenticated reverse lookup must use the same HTTPS origin; disable send_to_reverse for a public reverse endpoint")
        if self.gamertag_path is None and self.reverse_url is None:
            raise ValueError("A canonical gamertag path or reverse lookup URL is required")
        for path in (self.xuid_path, self.gamertag_path, self.reverse_gamertag_path):
            if path is not None and any(not part for part in path.split(".")):
                raise ValueError("JSON field paths cannot have empty segments")
        return self



def custom_key_filename(provider: ProviderConfig) -> str:
    host, _ = https_origin(provider.lookup_url)
    return f"providers/provider-{provider.id}/host-{host}.key"


def default_providers() -> list[ProviderConfig]:
    return [
        ProviderConfig(
            id="geysermc", label="GeyserMC",
            lookup_url="https://api.geysermc.org/v2/xbox/xuid/{gamertag}",
            gamertag_path=None,
            reverse_url="https://api.geysermc.org/v2/xbox/gamertag/{xuid}",
            max_tag_length=16,
        ),
        ProviderConfig(
            id="playerdb", label="PlayerDB",
            lookup_url="https://playerdb.co/api/player/xbox/{gamertag}",
            xuid_path="data.player.id", gamertag_path="data.player.username",
        ),
    ]


class GamertagLookupSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    default_provider: str = Field(default="geysermc", description="ID of the enabled provider selected by default.")
    providers: list[ProviderConfig] = Field(
        default_factory=default_providers, min_length=1, max_length=20,
        description="Built-in and custom HTTPS JSON lookup providers. Enable, disable, or add entries.",
    )
    concurrency: int = Field(default=2, ge=1, le=4, description="Maximum simultaneous gamertag lookups per batch.")

    @model_validator(mode="after")
    def validate_settings(self):
        ids = [provider.id for provider in self.providers]
        if len(ids) != len(set(ids)):
            raise ValueError("Provider IDs must be unique")
        if not any(p.enabled and p.id == self.default_provider for p in self.providers):
            raise ValueError("Default provider must exist and be enabled")
        return self

    def enabled_providers(self) -> dict[str, ProviderConfig]:
        return {p.id: p for p in self.providers if p.enabled}


def json_path(payload: object, path: str) -> object:
    for part in path.split("."):
        if isinstance(payload, dict):
            payload = payload.get(part)
        elif isinstance(payload, list) and part.isascii() and part.isdecimal() and len(part) <= 6:
            index = int(part)
            payload = payload[index] if index < len(payload) else None
        else:
            return None
    return payload


class LookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    gamertags: str = Field(min_length=1, max_length=MAX_INPUT)
    provider: str | None = Field(default=None, max_length=32)


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    batch_id: str = Field(min_length=1, max_length=64)


class LookupRow(BaseModel):
    gamertag: str
    status: Status
    name: str | None = None
    xuid: str | None = None
    message: str = ""
    http_status: int | None = None
    retry_after_seconds: int | None = None


class LookupResponse(BaseModel):
    status: Literal["success"] = "success"
    message: str
    batch_id: str
    provider: str
    rows: list[LookupRow]


class ImportResponse(BaseModel):
    """Transport success means the batch was evaluated; result is the BSM outcome."""

    status: Literal["success"] = "success"
    message: str
    submitted_count: int
    result: AddPlayersManuallyResponse


@dataclass
class Batch:
    batch_id: str
    expires: float
    rows: list[LookupRow]
    provider: str
    provider_label: str
    imported: ImportResponse | None = None


@dataclass
class Cooldown:
    until: float
    http_status: int


def valid_tag(tag: str) -> bool:
    """Reject unsafe pair delimiters, controls and numeric-only IDs."""
    return (
        0 < len(tag) <= 32
        and not tag.isdecimal()
        and tag not in {".", ".."}
        and not any(c in ",:/\\" or not c.isprintable() for c in tag)
    )


def parse_tags(raw: str) -> list[str]:
    """Trim and deduplicate tags without splitting internal spaces."""
    tags: dict[str, str] = {}
    for value in re.split(r"[,\r\n]+", raw):
        tag = value.strip()
        if tag:
            if not valid_tag(tag):
                raise HTTPException(422, f"Invalid gamertag: {tag!r}")
            tags.setdefault(tag.casefold(), tag)
    if not tags:
        raise HTTPException(422, "Enter at least one gamertag.")
    if len(tags) > MAX_TAGS:
        raise HTTPException(422, f"Enter at most {MAX_TAGS} unique gamertags.")
    return list(tags.values())


def retry_delay(header: str | None) -> float:
    """Read Retry-After delta seconds or HTTP date, defaulting to 60 seconds."""
    if header:
        try:
            delay = float(int(header))
            if math.isfinite(delay):
                return max(1.0, delay)
        except (ValueError, OverflowError):
            try:
                delay = parsedate_to_datetime(header).timestamp() - time.time()
                if math.isfinite(delay):
                    return max(1.0, delay)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    return 60.0


def valid_xuid(value: object) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None
        and int(value) <= 2**64 - 1
    )


class GamertagLookupPlugin(PluginBase):
    """Look up Xbox gamertags and bulk import verified XUIDs."""

    version = VERSION
    plugin_api_version = ">=1.0,<2.0"
    settings_model = GamertagLookupSettings
    credentials_model = GamertagLookupCredentials
    name = "Gamertag Lookup"
    author = "dmedina559"
    description = "Look up Xbox gamertags and bulk import verified XUIDs."
    permissions = ["players:manage"]
    http_permissions = [
        ("manage", "Look up and import Xbox gamertags", ["admin"]),
    ]

    def __init__(self, plugin_name, api, logger):
        """Declare instance-owned routes before BSM collects plugin extensions."""
        super().__init__(plugin_name, api, logger)
        self._batches: dict[int, Batch] = {}
        self._lock = asyncio.Lock()
        self._cooldowns: dict[str, Cooldown] = {}
        self._http_scopes = [f"plugin:{plugin_name}:manage", "players:manage"]
        # BSM mounts plugin routers under /api/v1/ext/{plugin_id} (self.api_prefix).
        self.router = self.create_router(tags=["Gamertag Lookup"])
        self._register_routes()
        self.logger.debug("Prepared Gamertag Lookup router at %s", self.api_prefix)

    def _prune(self) -> None:
        now = time.monotonic()
        for owner in list(self._batches):
            if self._batches[owner].expires <= now:
                del self._batches[owner]

    def _get_batch(self, owner: int) -> Batch | None:
        self._prune()
        return self._batches.get(owner)

    def _save_batch(self, owner: int, batch: Batch) -> None:
        self._prune()
        self._batches.pop(owner, None)
        while len(self._batches) >= MAX_BATCHES:
            del self._batches[next(iter(self._batches))]
        self._batches[owner] = batch

    def _cooldown_row(self, provider: ProviderConfig, tag: str) -> LookupRow | None:
        cooldown = self._cooldowns.get(provider.id)
        if cooldown is None or cooldown.until <= time.monotonic():
            return None
        remaining = math.ceil(cooldown.until - time.monotonic())
        name = provider.label
        return LookupRow(
            gamertag=tag,
            status="rate_limited" if cooldown.http_status == 429 else "error",
            message=(
                f"{name} cooldown after HTTP {cooldown.http_status}; "
                f"request not sent. Retry in {remaining}s."
            ),
            retry_after_seconds=remaining,
        )

    async def _auth_headers(self, provider: ProviderConfig) -> dict[str, str]:
        if provider.auth is None:
            return {}
        if provider.id in BUILTIN_TOKEN_ORIGINS:
            # Check independently at runtime, even if settings have been validated.
            if https_origin(provider.lookup_url) != BUILTIN_TOKEN_ORIGINS[provider.id]:
                raise CredentialUnavailable("Built-in token cannot be sent to a different provider origin.")
            field = f"{provider.id}_token"
            try:
                credentials = await self.get_plugin_credentials()
                secret = getattr(credentials, field, None)
                if not isinstance(secret, SecretStr):
                    raise CredentialUnavailable(f"Set the {field} token in {CREDENTIALS_PAGE}.")
                token = validate_token(secret).get_secret_value()
            except CredentialUnavailable:
                raise
            except Exception as error:
                self.logger.warning("Could not load managed credentials (%s).", type(error).__name__)
                raise CredentialUnavailable(f"Could not read BSM plugin credentials. Check {CREDENTIALS_PAGE}.") from None
        else:
            # ID and HTTPS hostname are part of the protected filename; changing
            # either cannot forward an existing secret to a different provider.
            filename = custom_key_filename(provider)
            try:
                raw = await self.api.runtime.read_plugin_file(
                    filename, scope="credentials", format="key",
                )
                token = validate_token(SecretStr(raw)).get_secret_value()
            except Exception as error:
                self.logger.warning("Could not load custom provider key (%s).", type(error).__name__)
                raise CredentialUnavailable(
                    f"Missing or invalid custom provider key: credentials/plugins/{self._plugin_id}/{filename}. "
                    "Configure the key for this provider origin; request not sent."
                ) from None
        prefix = provider.auth.prefix
        return {provider.auth.header: f"{prefix} {token}" if prefix else token}

    async def _request_json(
        self, session: aiohttp.ClientSession, provider: ProviderConfig,
        tag: str, url: str, *, phase: str, auth_headers: dict[str, str] | None = None,
    ) -> tuple[object, LookupRow | None]:
        """Record actual upstream status and stop new calls during cooldown."""
        blocked = self._cooldown_row(provider, tag)
        if blocked:
            return None, blocked
        name = provider.label
        try:
            # Apply secrets only to the intended request, never to session defaults.
            options = {"allow_redirects": False}
            if auth_headers:
                options["headers"] = auth_headers
            async with session.get(url, **options) as response:
                self.logger.debug(
                    "%s %s response: HTTP %s", name, phase, response.status
                )
                if response.status in (429, 503):
                    delay = retry_delay(response.headers.get("Retry-After"))
                    deadline = time.monotonic() + delay
                    current = self._cooldowns.get(provider.id)
                    if current is None or current.until < deadline:
                        self._cooldowns[provider.id] = Cooldown(deadline, response.status)
                    self.logger.warning(
                        "%s %s returned HTTP %s; cooldown %ss (%s).",
                        name, phase, response.status, math.ceil(delay),
                        "Retry-After supplied" if response.headers.get("Retry-After") else "no Retry-After; default",
                    )
                    reason = (
                        "rate limited this request" if response.status == 429
                        else "upstream service unavailable"
                    )
                    return None, LookupRow(
                        gamertag=tag,
                        status="rate_limited" if response.status == 429 else "error",
                        http_status=response.status,
                        retry_after_seconds=math.ceil(delay),
                        message=f"{name} returned HTTP {response.status}: {reason}. Retry in {math.ceil(delay)}s.",
                    )
                if response.status == 404:
                    return None, LookupRow(
                        gamertag=tag, status="not_found", http_status=404,
                        message=f"{name}: no Xbox profile found.",
                    )
                if response.status in (401, 403):
                    return None, LookupRow(
                        gamertag=tag, status="error", http_status=response.status,
                        message=f"{name} returned HTTP {response.status}: authentication or access denied. Check provider credentials and permissions.",
                    )
                if response.status != 200:
                    return None, LookupRow(
                        gamertag=tag, status="error", http_status=response.status,
                        message=f"{name} returned HTTP {response.status}.",
                    )
                return await response.json(), None
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            self.logger.warning("%s %s failed (%s).", name, phase, type(error).__name__)
            return None, LookupRow(
                gamertag=tag, status="error",
                message=f"{name}: unavailable or invalid response ({type(error).__name__}).",
            )

    async def _lookup_one(
        self, session: aiohttp.ClientSession, tag: str,
        provider: ProviderConfig,
        auth_headers: dict[str, str] | None = None,
    ) -> LookupRow:
        if len(tag) > provider.max_tag_length:
            return LookupRow(gamertag=tag, status="error", message=(
                f"{provider.label} accepts gamertags of up to {provider.max_tag_length} characters."
            ))
        if provider.auth and not auth_headers:
            return LookupRow(gamertag=tag, status="error", message="Provider credentials are missing; request not sent.")
        payload, error = await self._request_json(
            session, provider, tag,
            provider.lookup_url.replace("{gamertag}", quote(tag, safe="")),
            phase="gamertag lookup", auth_headers=auth_headers,
        )
        if error is not None:
            return error
        if payload == {}:
            return LookupRow(gamertag=tag, status="not_found", message=f"{provider.label}: no Xbox profile found.")
        raw_xuid = json_path(payload, provider.xuid_path)
        xuid = str(raw_xuid) if type(raw_xuid) is int and 0 < raw_xuid <= 2**64 - 1 else raw_xuid
        if not valid_xuid(xuid) or (isinstance(payload, dict) and payload.get("success") is False):
            return LookupRow(gamertag=tag, status="unverified", message=f"{provider.label}: invalid XUID response.")
        name = json_path(payload, provider.gamertag_path) if provider.gamertag_path else None
        if provider.gamertag_path and not (
            isinstance(name, str) and valid_tag(name) and name.casefold() == tag.casefold()
        ):
            return LookupRow(gamertag=tag, status="unverified", message=f"{provider.label}: lookup did not confirm the exact gamertag.")
        if provider.reverse_url:
            reverse, error = await self._request_json(
                session, provider, tag,
                provider.reverse_url.replace("{xuid}", xuid),
                phase="gamertag verification",
                auth_headers=auth_headers if (
                    provider.auth and provider.auth.send_to_reverse
                    and https_origin(provider.lookup_url) == https_origin(provider.reverse_url)
                ) else None,
            )
            if error is not None:
                if error.status == "not_found":
                    return LookupRow(gamertag=tag, status="unverified", message=f"{provider.label}: reverse lookup did not find a gamertag.")
                return error
            name = json_path(reverse, provider.reverse_gamertag_path)
            if isinstance(reverse, dict) and reverse.get("success") is False:
                name = None
        if isinstance(name, str) and valid_tag(name) and name.casefold() == tag.casefold():
            return LookupRow(gamertag=tag, status="found", name=name, xuid=xuid)
        return LookupRow(gamertag=tag, status="unverified", message=f"{provider.label}: reverse lookup did not confirm the exact gamertag.")

    async def _resolve(self, tags: list[str], provider: ProviderConfig, concurrency: int = CONCURRENCY) -> list[LookupRow]:
        """Use bounded concurrency, provider-specific cooldowns and a batch deadline."""
        try:
            auth_headers = await self._auth_headers(provider)
        except CredentialUnavailable as error:
            return [LookupRow(gamertag=tag, status="error", message=str(error)) for tag in tags]
        rows: list[LookupRow] = []
        deadline = time.monotonic() + LOOKUP_BUDGET
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=8),
            connector=aiohttp.TCPConnector(resolver=PublicResolver(), limit=concurrency),
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            headers={"User-Agent": f"BSM-Gamertag-Lookup/{VERSION} (+https://github.com/DMedina559/bedrock-server-manager)", "Accept": "application/json"},
        ) as session:
            for start in range(0, len(tags), concurrency):
                chunk = tags[start:start + concurrency]
                blocked = self._cooldown_row(provider, tags[start])
                if blocked is not None:
                    rows.extend(
                        blocked.model_copy(update={"gamertag": tag})
                        for tag in tags[start:]
                    )
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    rows.extend(self._deadline_row(tag) for tag in tags[start:])
                    break
                tasks = [asyncio.create_task(self._lookup_one(session, tag, provider, auth_headers)) for tag in chunk]
                try:
                    await asyncio.wait(tasks, timeout=remaining)
                    for tag, task in zip(chunk, tasks):
                        rows.append(task.result() if task.done() else self._deadline_row(tag))
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        return rows

    @staticmethod
    def _deadline_row(tag: str) -> LookupRow:
        return LookupRow(gamertag=tag, status="error", message="Batch timed out; retry this gamertag.")

    @staticmethod
    def _mark_ambiguous_xuids(rows: list[LookupRow]) -> list[LookupRow]:
        """Never choose between different provider names for the same XUID."""
        names: dict[str, set[str]] = {}
        for row in rows:
            if row.status == "found" and row.xuid and row.name:
                names.setdefault(row.xuid, set()).add(row.name.casefold())
        ambiguous = {xuid for xuid, values in names.items() if len(values) > 1}
        return [
            row.model_copy(update={
                "status": "unverified",
                "message": "Provider returned conflicting gamertags for this XUID.",
            })
            if row.status == "found" and row.xuid in ambiguous else row
            for row in rows
        ]

    @staticmethod
    def _players(rows: list[LookupRow]) -> list[PlayerPayload]:
        """Build BSM's typed, XUID-deduplicated player import request."""
        players: dict[str, PlayerPayload] = {}
        for row in rows:
            if row.status == "found" and row.xuid and row.name:
                players.setdefault(
                    row.xuid, PlayerPayload(name=row.name, xuid=row.xuid)
                )
        return list(players.values())

    @staticmethod
    def _database_result(row: LookupRow, imported: ImportResponse) -> dict:
        """Render the actual per-XUID outcome, distinct from lookup success."""
        result = imported.result
        if row.status != "found" or row.xuid is None:
            label, variant, message = "Not submitted", "secondary", ""
        elif row.xuid in result.applied:
            label, variant, message = "Saved / updated", "success", ""
        elif row.xuid in result.skipped:
            label, variant, message = "Unchanged", "secondary", ""
        elif row.xuid in result.failed:
            failure = result.failed[row.xuid]
            label = "Conflict" if failure.code == "conflict" else "Failed"
            variant, message = "danger", failure.message
        else:
            label, variant, message = "Unknown", "warning", "No outcome returned by BSM."
        children = [{"type": "Badge", "props": {"content": label, "variant": variant}}]
        if message:
            children.append({"type": "Text", "props": {"content": message, "variant": "caption"}})
        return {"type": "Column", "children": children}

    async def _settings(self) -> GamertagLookupSettings:
        try:
            return GamertagLookupSettings.model_validate(await self.get_plugin_settings())
        except ValidationError:
            self.logger.error("Invalid Gamertag Lookup settings; correct the configuration.")
            raise HTTPException(503, "Invalid Gamertag Lookup settings. Correct them in Plugin Settings.") from None

    def _register_routes(self) -> None:
        @self.router.get(
            "/ui", operation_id="gamertag_lookup_ui", name="Gamertag Lookup",
            response_class=JSONResponse, tags=["plugin-json-ui"],
        )
        async def ui(
            response: Response,
            user: UserResponse = Security(require_permissions, scopes=self._http_scopes),
        ):
            response.headers["Cache-Control"] = "no-store"
            return self._page(self._get_batch(user.id), await self._settings())

        @self.router.post(
            "/lookup", operation_id="gamertag_lookup_preview",
            response_model=LookupResponse,
        )
        async def lookup(
            payload: LookupRequest, response: Response,
            user: UserResponse = Security(require_permissions, scopes=self._http_scopes),
        ) -> LookupResponse:
            response.headers["Cache-Control"] = "no-store"
            tags = parse_tags(payload.gamertags)
            settings = await self._settings()
            provider = settings.enabled_providers().get(
                payload.provider if payload.provider is not None else settings.default_provider
            )
            if provider is None:
                raise HTTPException(422, "Unknown or disabled lookup provider.")
            if self._lock.locked():
                raise HTTPException(409, "Another lookup or import is running. Try again shortly.")
            async with self._lock:
                self._batches.pop(user.id, None)
                self.logger.info(
                    "Gamertag lookup started: provider=%s, unique tags=%s",
                    provider.label, len(tags),
                )
                rows = self._mark_ambiguous_xuids(await self._resolve(tags, provider, settings.concurrency))
                batch = Batch(secrets.token_urlsafe(24), time.monotonic() + BATCH_TTL, rows, provider=provider.id, provider_label=provider.label)
                self._save_batch(user.id, batch)
            found = len(self._players(rows))
            self.logger.info(
                "Gamertag lookup finished: provider=%s, verified=%s, rate_limited=%s, errors=%s",
                provider.label, found,
                sum(row.status == "rate_limited" for row in rows),
                sum(row.status == "error" for row in rows),
            )
            return LookupResponse(
                message=f"{provider.label}: {found} unique players verified from {len(tags)} gamertags.",
                batch_id=batch.batch_id, provider=provider.id, rows=rows,
            )

        @self.router.post(
            "/import", operation_id="gamertag_lookup_import",
            response_model=ImportResponse,
        )
        async def import_players(
            payload: ImportRequest, response: Response,
            user: UserResponse = Security(require_permissions, scopes=self._http_scopes),
        ) -> ImportResponse:
            response.headers["Cache-Control"] = "no-store"
            if self._lock.locked():
                raise HTTPException(409, "Another lookup or import is running. Try again shortly.")
            async with self._lock:
                batch = self._get_batch(user.id)
                if batch is None or batch.batch_id != payload.batch_id:
                    raise HTTPException(409, "Lookup results expired or changed. Run the lookup again.")
                if batch.imported is not None:
                    return batch.imported
                players = self._players(batch.rows)
                if not players:
                    raise HTTPException(422, "No verified players to import.")
                result = await self.api.player.add_players_manually(
                    AddPlayersManuallyRequest(players=players)
                )
                batch.imported = ImportResponse(
                    message=result.message,
                    submitted_count=len(players),
                    result=result,
                )
                return batch.imported

        @self.router.post(
            "/clear", operation_id="gamertag_lookup_clear",
        )
        async def clear_results(
            response: Response,
            user: UserResponse = Security(require_permissions, scopes=self._http_scopes),
        ) -> dict[str, str]:
            response.headers["Cache-Control"] = "no-store"
            async with self._lock:
                self._batches.pop(user.id, None)
            return {"status": "success", "message": "Cleared lookup results."}

    def _page(self, batch: Batch | None, settings: GamertagLookupSettings) -> dict:
        providers = settings.enabled_providers()
        selected = batch.provider if batch and batch.provider in providers else settings.default_provider
        children = [
            {
                "type": "Card",
                "props": {"title": "Xbox gamertags", "icon": "Search"},
                "children": [
                    {"type": "Textarea", "props": {
                        "id": "gamertags", "label": "Gamertags", "rows": 7,
                        "required": True, "maxLength": MAX_INPUT,
                        "placeholder": "ExamplePlayer\nAnother Player\nExample#1234",
                        "helpText": f"One per line or separated by commas; up to {MAX_TAGS} unique tags.",
                    }},
                    {"type": "Select", "props": {
                        "id": "provider", "label": "Lookup provider",
                        "options": [{"label": p.label + (" (token required)" if p.auth else ""), "value": p.id} for p in providers.values()],
                        "defaultValue": selected,
                        "helpText": "Gamertags are sent only to the selected external service. Manage endpoints in Plugin Settings. Built-in tokens are in Administration → Credentials; custom providers use protected key files (see README).",
                    }},
                    {"type": "Button", "props": {
                        "label": "Look Up", "icon": "Search",
                        "onClickAction": {"type": "api_call", "endpoint": f"{self.api_prefix}/lookup",
                                          "includeFormState": True, "refresh": True},
                    }},
                ],
            },
        ]
        for provider in providers.values():
            blocked = self._cooldown_row(provider, "")
            if blocked:
                children.append({"type": "Alert", "props": {
                    "variant": "warning", "title": f"{provider.label} temporarily unavailable",
                    "message": blocked.message,
                }})
        if batch is not None:
            players = self._players(batch.rows)
            table_rows = [
                [row.gamertag, row.name or "—", row.xuid or "—", {
                    "type": "Badge", "props": {
                        "content": row.status.replace("_", " ").title(),
                        "variant": "success" if row.status == "found" else "warning",
                    },
                }, row.message] for row in batch.rows
            ]
            headers = ["Requested Gamertag", "Xbox Gamertag", "XUID", "Lookup Status", "Details"]
            if batch.imported:
                headers.append("Database Result")
                for cells, row in zip(table_rows, batch.rows):
                    cells.append(self._database_result(row, batch.imported))
            result_children = [
                {"type": "Text", "props": {"content": f"{batch.provider_label}: {len(players)} unique verified players from {len(batch.rows)} gamertags."}},
                {"type": "Table", "props": {
                    "headers": headers,
                    "rows": table_rows,
                }},
            ]
            clear_button = {"type": "Button", "props": {
                "label": "Clear Results", "icon": "X", "variant": "secondary",
                "onClickAction": {
                    "type": "api_call", "endpoint": f"{self.api_prefix}/clear",
                    "refresh": True,
                },
            }}
            if batch.imported:
                result = batch.imported.result
                variant = (
                    "danger" if result.status == "failed"
                    else "warning" if result.failed
                    else "info" if result.status == "skipped"
                    else "success"
                )
                result_children.append({"type": "Alert", "props": {
                    "variant": variant,
                    "message": result.message,
                }})
                result_children.append(clear_button)
            elif players:
                result_children.append({"type": "Row", "props": {"gap": "10px"}, "children": [
                    {"type": "Button", "props": {
                        "label": f"Add {len(players)} Player(s) to Database", "icon": "Save", "variant": "success",
                        "onClickAction": {
                            "type": "api_call", "endpoint": f"{self.api_prefix}/import",
                            "payload": {"batch_id": batch.batch_id}, "refresh": True,
                            "confirm": "Add or update the verified players in BSM's central player database?",
                        },
                    }},
                    clear_button,
                ]})
            else:
                result_children.append(clear_button)
            children.append({"type": "Card", "props": {"title": "Lookup Results", "icon": "Users"}, "children": result_children})
        return {"title": "Gamertag Lookup", "initialValues": {"provider": selected}, "description": "Resolve Xbox XUIDs and register players in BSM without requiring them to join a server.", "body": {"type": "Container", "children": children}}
