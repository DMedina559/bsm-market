"""Friends list and friend request management plugin with Native JSON UI."""

import asyncio
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import HTTPException, Query, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from bedrock_server_manager import (
    PluginBase,
    UserResponse,
    app_event,
    require_permissions,
)
from bedrock_server_manager.models import SuccessResponse

STORE_FILE = "friends.json"
STORE_VERSION = 1

PresenceStatus = Literal["online", "away", "busy", "offline"]
STATUS_BADGE_VARIANTS: dict[str, str] = {
    "online": "success",
    "away": "warning",
    "busy": "danger",
    "offline": "secondary",
}
STATUS_LABELS: dict[str, str] = {
    "online": "Online",
    "away": "Away",
    "busy": "Busy",
    "offline": "Offline",
}

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.\- ]+$")
MAX_USERNAME_LENGTH = 64
MAX_MESSAGE_LENGTH = 200
MAX_NOTE_LENGTH = 160
MAX_OUTGOING_REQUESTS = 100
MAX_BLOCKS = 200


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_username(value: str) -> str:
    """Validate and trim a username string."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Username cannot be empty.")
    if len(cleaned) > MAX_USERNAME_LENGTH:
        raise ValueError(f"Username must be at most {MAX_USERNAME_LENGTH} characters.")
    if not USERNAME_PATTERN.match(cleaned):
        raise ValueError(
            "Username may only contain letters, numbers, spaces, '.', '_', and '-'."
        )
    return cleaned


def user_key(username: str) -> str:
    """Return canonical case-insensitive comparison key for a username."""
    return username.strip().casefold()


def node(
    kind: str,
    props: dict[str, Any] | None = None,
    children: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a BSM Native JSON UI component node."""
    result: dict[str, Any] = {"type": kind}
    if props is not None:
        result["props"] = props
    if children is not None:
        result["children"] = children
    return result


def empty_store() -> dict[str, Any]:
    """Return a clean initial friends store structure."""
    return {
        "version": STORE_VERSION,
        "friendships": [],
        "requests": [],
        "blocks": [],
        "profiles": {},
    }


def _normalize_store(raw: Any) -> dict[str, Any]:
    """Coerce loaded JSON into a valid store structure."""
    if not isinstance(raw, dict):
        return empty_store()
    return {
        "version": STORE_VERSION,
        "friendships": list(raw.get("friendships", []))
        if isinstance(raw.get("friendships"), list)
        else [],
        "requests": list(raw.get("requests", []))
        if isinstance(raw.get("requests"), list)
        else [],
        "blocks": list(raw.get("blocks", []))
        if isinstance(raw.get("blocks"), list)
        else [],
        "profiles": dict(raw.get("profiles", {}))
        if isinstance(raw.get("profiles"), dict)
        else {},
    }


# --- Pydantic Request / Response Models ---
# Form-backed endpoints use extra="ignore" so shared Native JSON UI form state
# across tabs does not fail validation when unrelated inputs have values.


class SendFriendRequestPayload(BaseModel):
    """Send a friend request to another user."""

    model_config = ConfigDict(extra="ignore")

    target_username: str = Field(min_length=1, max_length=MAX_USERNAME_LENGTH)
    request_message: str = Field(default="", max_length=MAX_MESSAGE_LENGTH)

    @field_validator("target_username")
    @classmethod
    def _validate_target(cls, value: str) -> str:
        return normalize_username(value)

    @field_validator("request_message")
    @classmethod
    def _clean_message(cls, value: str) -> str:
        return value.strip()


class RequestActionPayload(BaseModel):
    """Identify a pending friend request by ID."""

    model_config = ConfigDict(extra="ignore")

    request_id: str = Field(min_length=1, max_length=64)


class FriendTargetPayload(BaseModel):
    """Identify a target user for remove/unblock actions."""

    model_config = ConfigDict(extra="ignore")

    username: str = Field(min_length=1, max_length=MAX_USERNAME_LENGTH)

    @field_validator("username")
    @classmethod
    def _validate_username(cls, value: str) -> str:
        return normalize_username(value)


class BlockUserPayload(BaseModel):
    """Block a user (accepts either form input `block_username` or `username`)."""

    model_config = ConfigDict(extra="ignore")

    block_username: str | None = Field(default=None, max_length=MAX_USERNAME_LENGTH)
    username: str | None = Field(default=None, max_length=MAX_USERNAME_LENGTH)

    def resolved_username(self) -> str:
        raw = self.username if self.username is not None else (self.block_username or "")
        return normalize_username(raw)


class UpdateProfilePayload(BaseModel):
    """Update the current user's presence status and optional status note."""

    model_config = ConfigDict(extra="ignore")

    profile_status: PresenceStatus = "online"
    profile_note: str = Field(default="", max_length=MAX_NOTE_LENGTH)

    @field_validator("profile_note")
    @classmethod
    def _clean_note(cls, value: str) -> str:
        return value.strip()


class FriendEntry(BaseModel):
    username: str
    since: str
    status: PresenceStatus = "offline"
    note: str = ""


class FriendRequestEntry(BaseModel):
    id: str
    from_user: str
    to_user: str
    message: str = ""
    created_at: str


class BlockEntry(BaseModel):
    username: str
    created_at: str


class ProfileEntry(BaseModel):
    status: PresenceStatus = "online"
    note: str = ""
    updated_at: str | None = None


class FriendsSummaryResponse(SuccessResponse):
    username: str
    profile: ProfileEntry
    friends: list[FriendEntry]
    incoming_requests: list[FriendRequestEntry]
    outgoing_requests: list[FriendRequestEntry]
    blocked: list[BlockEntry]


class FriendsActionResponse(SuccessResponse):
    request_id: str | None = None
    auto_accepted: bool = False


class FriendsListPlugin(PluginBase):
    """Manage friends, send and respond to friend requests, block users, and share status notes through a Native JSON UI."""

    name = "Friends List"
    version = "2.0.0"
    plugin_api_version = ">=1.0,<2.0"
    author = "dmedina559"
    description = (
        "Manage friends, send and respond to friend requests, block users, "
        "and share status notes through a Native JSON UI."
    )

    http_permissions = [
        (
            "use",
            "Manage your friends list, friend requests, and status",
            ["user", "moderator", "admin"],
        ),
    ]
    permissions: list[str] = []

    @app_event("on_load")
    async def on_load(self, **kwargs):
        """Initialize storage lock and register Friends List routes."""
        self._store_lock = asyncio.Lock()
        self._http_scopes = [f"plugin:{self._plugin_id}:use"]
        self.router = self.create_router(
            tags=["Friends List Plugin"],
        )
        self._define_routes()
        self.logger.debug("Plugin '%s' v%s loaded.", self.name, self.version)

    # --- Storage helpers ---

    async def _read_store(self) -> dict[str, Any]:
        """Read friends store from private plugin storage, defaulting to empty."""
        try:
            raw = await self.api.runtime.read_plugin_file(
                STORE_FILE, scope="private", format="json"
            )
        except FileNotFoundError:
            return empty_store()
        except (ValueError, OSError) as err:
            self.logger.error(
                "Failed to read friends store (%s).", type(err).__name__
            )
            raise HTTPException(
                500, "Unable to read the friends store. Check plugin data storage."
            ) from None
        return _normalize_store(raw)

    async def _write_store(self, store: dict[str, Any]) -> None:
        """Atomically persist friends store to private plugin storage."""
        await self.api.runtime.write_plugin_file(
            STORE_FILE, store, scope="private", format="json"
        )

    # --- Domain helpers ---

    @staticmethod
    def _are_friends(store: dict[str, Any], user_a: str, user_b: str) -> bool:
        ka, kb = user_key(user_a), user_key(user_b)
        for item in store["friendships"]:
            users = item.get("users", [])
            if len(users) == 2 and {user_key(users[0]), user_key(users[1])} == {ka, kb}:
                return True
        return False

    @staticmethod
    def _is_blocked(store: dict[str, Any], blocker: str, blocked: str) -> bool:
        k_blocker, k_blocked = user_key(blocker), user_key(blocked)
        return any(
            user_key(b.get("blocker", "")) == k_blocker
            and user_key(b.get("blocked", "")) == k_blocked
            for b in store["blocks"]
        )

    @staticmethod
    def _find_pending_request(
        store: dict[str, Any], from_user: str, to_user: str
    ) -> dict[str, Any] | None:
        k_from, k_to = user_key(from_user), user_key(to_user)
        for req in store["requests"]:
            if (
                user_key(req.get("from_user", "")) == k_from
                and user_key(req.get("to_user", "")) == k_to
            ):
                return req
        return None

    @staticmethod
    def _profile_for(store: dict[str, Any], username: str) -> ProfileEntry:
        raw = store["profiles"].get(user_key(username))
        if not isinstance(raw, dict):
            return ProfileEntry(status="offline", note="", updated_at=None)
        status = raw.get("status", "offline")
        if status not in STATUS_LABELS:
            status = "offline"
        return ProfileEntry(
            status=status,
            note=str(raw.get("note", "")),
            updated_at=raw.get("updated_at"),
        )

    def _build_summary(
        self, store: dict[str, Any], username: str
    ) -> FriendsSummaryResponse:
        me = user_key(username)

        friends: list[FriendEntry] = []
        for item in store["friendships"]:
            users = item.get("users", [])
            if len(users) != 2:
                continue
            if user_key(users[0]) == me:
                other = users[1]
            elif user_key(users[1]) == me:
                other = users[0]
            else:
                continue
            prof = self._profile_for(store, other)
            friends.append(
                FriendEntry(
                    username=other,
                    since=str(item.get("created_at", "")),
                    status=prof.status,
                    note=prof.note,
                )
            )
        friends.sort(key=lambda f: f.username.casefold())

        incoming: list[FriendRequestEntry] = []
        outgoing: list[FriendRequestEntry] = []
        for req in store["requests"]:
            entry = FriendRequestEntry(
                id=str(req.get("id", "")),
                from_user=str(req.get("from_user", "")),
                to_user=str(req.get("to_user", "")),
                message=str(req.get("message", "")),
                created_at=str(req.get("created_at", "")),
            )
            if user_key(entry.to_user) == me:
                incoming.append(entry)
            elif user_key(entry.from_user) == me:
                outgoing.append(entry)

        blocked: list[BlockEntry] = [
            BlockEntry(
                username=str(b.get("blocked", "")),
                created_at=str(b.get("created_at", "")),
            )
            for b in store["blocks"]
            if user_key(b.get("blocker", "")) == me
        ]
        blocked.sort(key=lambda b: b.username.casefold())

        my_profile = self._profile_for(store, username)
        if user_key(username) not in store["profiles"]:
            my_profile = ProfileEntry(status="online", note="", updated_at=None)

        return FriendsSummaryResponse(
            message="Friends summary loaded.",
            username=username,
            profile=my_profile,
            friends=friends,
            incoming_requests=incoming,
            outgoing_requests=outgoing,
            blocked=blocked,
        )

    # --- UI builder ---

    def _build_ui(
        self, summary: FriendsSummaryResponse, active_tab: int = 0
    ) -> dict[str, Any]:
        # Tab 0: Friends
        friend_cards: list[dict[str, Any]] = []
        if not summary.friends:
            friend_cards.append(
                node(
                    "EmptyState",
                    {
                        "icon": "Users",
                        "title": "No friends yet",
                        "description": (
                            "Send a friend request above to start building your friends list."
                        ),
                    },
                )
            )
        else:
            for friend in summary.friends:
                details: list[dict[str, Any]] = [
                    node(
                        "Row",
                        children=[
                            node(
                                "Text",
                                {"content": friend.username, "variant": "h3"},
                            ),
                            node(
                                "Badge",
                                {
                                    "content": STATUS_LABELS.get(
                                        friend.status, "Offline"
                                    ),
                                    "variant": STATUS_BADGE_VARIANTS.get(
                                        friend.status, "secondary"
                                    ),
                                },
                            ),
                        ],
                    )
                ]
                if friend.note:
                    details.append(
                        node("Text", {"content": f"Status: {friend.note}"})
                    )
                if friend.since:
                    details.append(
                        node("Text", {"content": f"Friends since {friend.since}"})
                    )
                details.append(
                    node(
                        "Row",
                        children=[
                            node(
                                "Button",
                                {
                                    "label": "Remove Friend",
                                    "icon": "Trash2",
                                    "variant": "secondary",
                                    "onClickAction": {
                                        "type": "api_call",
                                        "endpoint": f"{self.api_prefix}/friends/remove",
                                        "payload": {"username": friend.username},
                                        "refresh": True,
                                        "confirm": {
                                            "title": "Remove friend?",
                                            "message": f"Remove '{friend.username}' from your friends list?",
                                            "confirmLabel": "Remove",
                                            "variant": "danger",
                                        },
                                    },
                                },
                            ),
                            node(
                                "Button",
                                {
                                    "label": "Block",
                                    "icon": "Shield",
                                    "variant": "danger",
                                    "onClickAction": {
                                        "type": "api_call",
                                        "endpoint": f"{self.api_prefix}/blocks/add",
                                        "payload": {"username": friend.username},
                                        "refresh": True,
                                        "confirm": {
                                            "title": "Block user?",
                                            "message": (
                                                f"Block '{friend.username}'? This will also remove them "
                                                "from your friends list and cancel pending requests."
                                            ),
                                            "confirmLabel": "Block",
                                            "variant": "danger",
                                        },
                                    },
                                },
                            ),
                        ],
                    )
                )
                friend_cards.append(node("Card", children=details))

        add_friend_card = node(
            "Card",
            {"title": "Add a Friend", "icon": "Plus"},
            children=[
                node(
                    "Input",
                    {
                        "id": "target_username",
                        "label": "Username",
                        "placeholder": "Enter a username to send a request...",
                    },
                ),
                node(
                    "Input",
                    {
                        "id": "request_message",
                        "label": "Message (optional)",
                        "placeholder": "Hey! Want to team up?",
                    },
                ),
                node(
                    "Button",
                    {
                        "label": "Send Friend Request",
                        "icon": "Plus",
                        "variant": "primary",
                        "onClickAction": {
                            "type": "api_call",
                            "endpoint": f"{self.api_prefix}/requests/send",
                            "includeFormState": True,
                            "refresh": True,
                        },
                    },
                ),
            ],
        )

        friends_list_card = node(
            "Card",
            {"title": f"Your Friends ({len(summary.friends)})", "icon": "Users"},
            children=friend_cards,
        )

        # Tab 1: Requests
        incoming_children: list[dict[str, Any]] = []
        if not summary.incoming_requests:
            incoming_children.append(
                node(
                    "EmptyState",
                    {
                        "icon": "Users",
                        "title": "No incoming requests",
                        "description": "Friend requests from other users will appear here.",
                    },
                )
            )
        else:
            for req in summary.incoming_requests:
                req_nodes: list[dict[str, Any]] = [
                    node(
                        "Row",
                        children=[
                            node(
                                "Text",
                                {"content": req.from_user, "variant": "h3"},
                            ),
                            node(
                                "Badge",
                                {"content": "Pending", "variant": "primary"},
                            ),
                        ],
                    )
                ]
                if req.message:
                    req_nodes.append(
                        node("Text", {"content": f'"{req.message}"'})
                    )
                if req.created_at:
                    req_nodes.append(
                        node("Text", {"content": f"Sent {req.created_at}"})
                    )
                req_nodes.append(
                    node(
                        "Row",
                        children=[
                            node(
                                "Button",
                                {
                                    "label": "Accept",
                                    "icon": "Check",
                                    "variant": "primary",
                                    "onClickAction": {
                                        "type": "api_call",
                                        "endpoint": f"{self.api_prefix}/requests/accept",
                                        "payload": {"request_id": req.id},
                                        "refresh": True,
                                    },
                                },
                            ),
                            node(
                                "Button",
                                {
                                    "label": "Decline",
                                    "icon": "X",
                                    "variant": "secondary",
                                    "onClickAction": {
                                        "type": "api_call",
                                        "endpoint": f"{self.api_prefix}/requests/decline",
                                        "payload": {"request_id": req.id},
                                        "refresh": True,
                                    },
                                },
                            ),
                        ],
                    )
                )
                incoming_children.append(node("Card", children=req_nodes))

        outgoing_children: list[dict[str, Any]] = []
        if not summary.outgoing_requests:
            outgoing_children.append(
                node(
                    "EmptyState",
                    {
                        "icon": "ArrowUp",
                        "title": "No outgoing requests",
                        "description": "Pending friend requests you have sent will appear here.",
                    },
                )
            )
        else:
            for req in summary.outgoing_requests:
                out_nodes: list[dict[str, Any]] = [
                    node(
                        "Row",
                        children=[
                            node(
                                "Text",
                                {"content": req.to_user, "variant": "h3"},
                            ),
                            node(
                                "Badge",
                                {"content": "Sent", "variant": "warning"},
                            ),
                        ],
                    )
                ]
                if req.message:
                    out_nodes.append(
                        node("Text", {"content": f'"{req.message}"'})
                    )
                if req.created_at:
                    out_nodes.append(
                        node("Text", {"content": f"Sent {req.created_at}"})
                    )
                out_nodes.append(
                    node(
                        "Button",
                        {
                            "label": "Cancel Request",
                            "icon": "X",
                            "variant": "secondary",
                            "onClickAction": {
                                "type": "api_call",
                                "endpoint": f"{self.api_prefix}/requests/cancel",
                                "payload": {"request_id": req.id},
                                "refresh": True,
                            },
                        },
                    )
                )
                outgoing_children.append(node("Card", children=out_nodes))

        # Tab 2: Blocked Users
        blocked_children: list[dict[str, Any]] = []
        if not summary.blocked:
            blocked_children.append(
                node(
                    "EmptyState",
                    {
                        "icon": "Shield",
                        "title": "No blocked users",
                        "description": "Users you block cannot send you friend requests.",
                    },
                )
            )
        else:
            for entry in summary.blocked:
                blocked_children.append(
                    node(
                        "Card",
                        children=[
                            node(
                                "Row",
                                children=[
                                    node(
                                        "Text",
                                        {"content": entry.username, "variant": "h3"},
                                    ),
                                    node(
                                        "Badge",
                                        {"content": "Blocked", "variant": "danger"},
                                    ),
                                ],
                            ),
                            node(
                                "Text",
                                {"content": f"Blocked on {entry.created_at}"},
                            ),
                            node(
                                "Button",
                                {
                                    "label": "Unblock",
                                    "icon": "Unlock",
                                    "variant": "secondary",
                                    "onClickAction": {
                                        "type": "api_call",
                                        "endpoint": f"{self.api_prefix}/blocks/remove",
                                        "payload": {"username": entry.username},
                                        "refresh": True,
                                    },
                                },
                            ),
                        ],
                    )
                )

        block_form_card = node(
            "Card",
            {"title": "Block a User", "icon": "Shield"},
            children=[
                node(
                    "Input",
                    {
                        "id": "block_username",
                        "label": "Username to block",
                        "placeholder": "Enter username...",
                    },
                ),
                node(
                    "Button",
                    {
                        "label": "Block User",
                        "icon": "Shield",
                        "variant": "danger",
                        "onClickAction": {
                            "type": "api_call",
                            "endpoint": f"{self.api_prefix}/blocks/add",
                            "includeFormState": True,
                            "refresh": True,
                        },
                    },
                ),
            ],
        )

        # Tab 3: My Status
        profile_card = node(
            "Card",
            {"title": "Your Presence & Status Note", "icon": "Settings"},
            children=[
                node(
                    "Select",
                    {
                        "id": "profile_status",
                        "label": "Status",
                        "defaultValue": summary.profile.status,
                        "options": [
                            {"label": label, "value": key}
                            for key, label in STATUS_LABELS.items()
                        ],
                    },
                ),
                node(
                    "Input",
                    {
                        "id": "profile_note",
                        "label": "Status Note",
                        "defaultValue": summary.profile.note,
                        "placeholder": "What are you playing or building?",
                    },
                ),
                node(
                    "Button",
                    {
                        "label": "Update Status",
                        "icon": "Save",
                        "variant": "primary",
                        "onClickAction": {
                            "type": "api_call",
                            "endpoint": f"{self.api_prefix}/profile",
                            "includeFormState": True,
                            "refresh": True,
                        },
                    },
                ),
            ],
        )

        body = node(
            "Container",
            children=[
                node(
                    "Row",
                    children=[
                        node(
                            "Badge",
                            {
                                "content": (
                                    f"Status: {STATUS_LABELS.get(summary.profile.status, 'Online')}"
                                ),
                                "variant": STATUS_BADGE_VARIANTS.get(
                                    summary.profile.status, "success"
                                ),
                            },
                        ),
                    ],
                ),
                node(
                    "Grid",
                    {"columns": 4, "minColumnWidth": "160px", "gap": "12px"},
                    children=[
                        node(
                            "StatCard",
                            {
                                "label": "Friends",
                                "value": str(len(summary.friends)),
                                "icon": "Users",
                                "trend": "neutral",
                            },
                        ),
                        node(
                            "StatCard",
                            {
                                "label": "Incoming Requests",
                                "value": str(len(summary.incoming_requests)),
                                "icon": "Plus",
                                "trend": "up" if summary.incoming_requests else "neutral",
                            },
                        ),
                        node(
                            "StatCard",
                            {
                                "label": "Outgoing Requests",
                                "value": str(len(summary.outgoing_requests)),
                                "icon": "ArrowUp",
                                "trend": "neutral",
                            },
                        ),
                        node(
                            "StatCard",
                            {
                                "label": "Blocked",
                                "value": str(len(summary.blocked)),
                                "icon": "Shield",
                                "trend": "neutral",
                            },
                        ),
                    ],
                ),
                node(
                    "Tabs",
                    {
                        "activeTab": active_tab,
                        "onTabChangeAction": {
                            "type": "navigate",
                            "dynamicParam": "tab",
                        },
                    },
                    children=[
                        node(
                            "Tab",
                            {"label": f"Friends ({len(summary.friends)})", "id": 0},
                            children=[add_friend_card, friends_list_card],
                        ),
                        node(
                            "Tab",
                            {
                                "label": (
                                    f"Requests ({len(summary.incoming_requests) + len(summary.outgoing_requests)})"
                                ),
                                "id": 1,
                            },
                            children=[
                                node(
                                    "Card",
                                    {
                                        "title": (
                                            f"Incoming Requests ({len(summary.incoming_requests)})"
                                        )
                                    },
                                    children=incoming_children,
                                ),
                                node(
                                    "Card",
                                    {
                                        "title": (
                                            f"Outgoing Requests ({len(summary.outgoing_requests)})"
                                        )
                                    },
                                    children=outgoing_children,
                                ),
                            ],
                        ),
                        node(
                            "Tab",
                            {"label": f"Blocked ({len(summary.blocked)})", "id": 2},
                            children=[
                                block_form_card,
                                node(
                                    "Card",
                                    {"title": f"Blocked Users ({len(summary.blocked)})"},
                                    children=blocked_children,
                                ),
                            ],
                        ),
                        node(
                            "Tab",
                            {"label": "My Status", "id": 3},
                            children=[profile_card],
                        ),
                    ],
                ),
            ],
        )

        return {
            "title": f"Friends List — {summary.username}",
            "description": (
                "Manage friends, respond to friend requests, block users, "
                "and share your presence status."
            ),
            "initialValues": {
                "profile_status": summary.profile.status,
                "profile_note": summary.profile.note,
            },
            "body": body,
        }

    # --- Route Definitions ---

    def _define_routes(self) -> None:
        @self.router.get(
            "/ui",
            name="Friends List",
            operation_id="friends_list_ui",
            response_class=JSONResponse,
            tags=["plugin-json-ui"],
        )
        async def get_ui(
            tab: int = Query(0, ge=0, le=3),
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            async with self._store_lock:
                store = await self._read_store()
            summary = self._build_summary(store, current_user.username)
            return JSONResponse(
                content=self._build_ui(summary, active_tab=tab),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.get(
            "/summary",
            operation_id="friends_list_summary",
            response_model=FriendsSummaryResponse,
        )
        async def get_summary(
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            async with self._store_lock:
                store = await self._read_store()
            summary = self._build_summary(store, current_user.username)
            return JSONResponse(
                content=summary.model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/requests/send",
            operation_id="friends_list_send_request",
            response_model=FriendsActionResponse,
        )
        async def send_request(
            payload: SendFriendRequestPayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            target = payload.target_username

            if user_key(me) == user_key(target):
                raise HTTPException(
                    400, "You cannot send a friend request to yourself."
                )

            async with self._store_lock:
                store = await self._read_store()

                if self._is_blocked(store, me, target):
                    raise HTTPException(
                        403,
                        f"You have blocked '{target}'. Unblock them before sending a request.",
                    )
                if self._is_blocked(store, target, me):
                    raise HTTPException(
                        403, f"Unable to send a friend request to '{target}'."
                    )
                if self._are_friends(store, me, target):
                    raise HTTPException(
                        409, f"You are already friends with '{target}'."
                    )
                if self._find_pending_request(store, me, target) is not None:
                    raise HTTPException(
                        409, f"You already have a pending request to '{target}'."
                    )

                # If target already sent us a request, auto-accept it!
                reverse = self._find_pending_request(store, target, me)
                if reverse is not None:
                    store["requests"] = [
                        r for r in store["requests"] if r.get("id") != reverse.get("id")
                    ]
                    store["friendships"].append(
                        {
                            "users": [reverse["from_user"], me],
                            "created_at": utc_now_iso(),
                        }
                    )
                    await self._write_store(store)
                    return JSONResponse(
                        content=FriendsActionResponse(
                            message=f"'{target}' had already sent you a request — you are now friends!",
                            auto_accepted=True,
                        ).model_dump(),
                        headers={"Cache-Control": "no-store"},
                    )

                outgoing_count = sum(
                    1
                    for r in store["requests"]
                    if user_key(r.get("from_user", "")) == user_key(me)
                )
                if outgoing_count >= MAX_OUTGOING_REQUESTS:
                    raise HTTPException(
                        422,
                        f"You can have at most {MAX_OUTGOING_REQUESTS} pending outgoing friend requests.",
                    )

                request_id = uuid.uuid4().hex
                store["requests"].append(
                    {
                        "id": request_id,
                        "from_user": me,
                        "to_user": target,
                        "message": payload.request_message,
                        "created_at": utc_now_iso(),
                    }
                )
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"Friend request sent to '{target}'.",
                    request_id=request_id,
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/requests/accept",
            operation_id="friends_list_accept_request",
            response_model=FriendsActionResponse,
        )
        async def accept_request(
            payload: RequestActionPayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            async with self._store_lock:
                store = await self._read_store()
                match = next(
                    (
                        r
                        for r in store["requests"]
                        if r.get("id") == payload.request_id
                        and user_key(r.get("to_user", "")) == user_key(me)
                    ),
                    None,
                )
                if match is None:
                    raise HTTPException(404, "Incoming friend request not found.")

                sender = str(match["from_user"])
                store["requests"] = [
                    r for r in store["requests"] if r.get("id") != payload.request_id
                ]
                if not self._are_friends(store, sender, me):
                    store["friendships"].append(
                        {
                            "users": [sender, me],
                            "created_at": utc_now_iso(),
                        }
                    )
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"You are now friends with '{sender}'.",
                    request_id=payload.request_id,
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/requests/decline",
            operation_id="friends_list_decline_request",
            response_model=FriendsActionResponse,
        )
        async def decline_request(
            payload: RequestActionPayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            async with self._store_lock:
                store = await self._read_store()
                match = next(
                    (
                        r
                        for r in store["requests"]
                        if r.get("id") == payload.request_id
                        and user_key(r.get("to_user", "")) == user_key(me)
                    ),
                    None,
                )
                if match is None:
                    raise HTTPException(404, "Incoming friend request not found.")

                sender = str(match["from_user"])
                store["requests"] = [
                    r for r in store["requests"] if r.get("id") != payload.request_id
                ]
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"Declined friend request from '{sender}'.",
                    request_id=payload.request_id,
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/requests/cancel",
            operation_id="friends_list_cancel_request",
            response_model=FriendsActionResponse,
        )
        async def cancel_request(
            payload: RequestActionPayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            async with self._store_lock:
                store = await self._read_store()
                match = next(
                    (
                        r
                        for r in store["requests"]
                        if r.get("id") == payload.request_id
                        and user_key(r.get("from_user", "")) == user_key(me)
                    ),
                    None,
                )
                if match is None:
                    raise HTTPException(404, "Outgoing friend request not found.")

                recipient = str(match["to_user"])
                store["requests"] = [
                    r for r in store["requests"] if r.get("id") != payload.request_id
                ]
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"Canceled friend request to '{recipient}'.",
                    request_id=payload.request_id,
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/friends/remove",
            operation_id="friends_list_remove_friend",
            response_model=FriendsActionResponse,
        )
        async def remove_friend(
            payload: FriendTargetPayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            target = payload.username
            async with self._store_lock:
                store = await self._read_store()
                if not self._are_friends(store, me, target):
                    raise HTTPException(
                        404, f"'{target}' is not in your friends list."
                    )
                pair = {user_key(me), user_key(target)}
                store["friendships"] = [
                    f
                    for f in store["friendships"]
                    if not (
                        len(f.get("users", [])) == 2
                        and {user_key(f["users"][0]), user_key(f["users"][1])} == pair
                    )
                ]
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"Removed '{target}' from your friends list."
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/blocks/add",
            operation_id="friends_list_block_user",
            response_model=FriendsActionResponse,
        )
        async def block_user(
            payload: BlockUserPayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            try:
                target = payload.resolved_username()
            except ValueError as err:
                raise HTTPException(422, str(err)) from None

            if user_key(me) == user_key(target):
                raise HTTPException(400, "You cannot block yourself.")

            async with self._store_lock:
                store = await self._read_store()
                if self._is_blocked(store, me, target):
                    raise HTTPException(409, f"'{target}' is already blocked.")

                blocked_count = sum(
                    1
                    for b in store["blocks"]
                    if user_key(b.get("blocker", "")) == user_key(me)
                )
                if blocked_count >= MAX_BLOCKS:
                    raise HTTPException(
                        422, f"You can block at most {MAX_BLOCKS} users."
                    )

                pair = {user_key(me), user_key(target)}
                # Remove any existing friendship and pending requests between the pair
                store["friendships"] = [
                    f
                    for f in store["friendships"]
                    if not (
                        len(f.get("users", [])) == 2
                        and {user_key(f["users"][0]), user_key(f["users"][1])} == pair
                    )
                ]
                store["requests"] = [
                    r
                    for r in store["requests"]
                    if {user_key(r.get("from_user", "")), user_key(r.get("to_user", ""))}
                    != pair
                ]
                store["blocks"].append(
                    {
                        "blocker": me,
                        "blocked": target,
                        "created_at": utc_now_iso(),
                    }
                )
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"Blocked '{target}'."
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/blocks/remove",
            operation_id="friends_list_unblock_user",
            response_model=FriendsActionResponse,
        )
        async def unblock_user(
            payload: FriendTargetPayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            target = payload.username
            async with self._store_lock:
                store = await self._read_store()
                if not self._is_blocked(store, me, target):
                    raise HTTPException(404, f"'{target}' is not blocked.")
                k_me, k_target = user_key(me), user_key(target)
                store["blocks"] = [
                    b
                    for b in store["blocks"]
                    if not (
                        user_key(b.get("blocker", "")) == k_me
                        and user_key(b.get("blocked", "")) == k_target
                    )
                ]
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"Unblocked '{target}'."
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )

        @self.router.post(
            "/profile",
            operation_id="friends_list_update_profile",
            response_model=FriendsActionResponse,
        )
        async def update_profile(
            payload: UpdateProfilePayload,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            me = current_user.username
            async with self._store_lock:
                store = await self._read_store()
                store["profiles"][user_key(me)] = {
                    "status": payload.profile_status,
                    "note": payload.profile_note,
                    "updated_at": utc_now_iso(),
                }
                await self._write_store(store)

            return JSONResponse(
                content=FriendsActionResponse(
                    message=f"Status updated to {STATUS_LABELS[payload.profile_status]}."
                ).model_dump(),
                headers={"Cache-Control": "no-store"},
            )
