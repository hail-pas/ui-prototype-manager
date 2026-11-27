"""Pero authentication and project-local authorization."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fastapi import HTTPException, Request as WebRequest
from fastapi.responses import RedirectResponse

PERO_COOKIE = "uipm_pero"
FLOW_COOKIE = "uipm_oauth_flow"
SIGNED_OUT_COOKIE = "uipm_signed_out"
LEGACY_OWNER = "__legacy__"
ROLES = {"read": 1, "write": 2, "owner": 3}


@dataclass(frozen=True)
class Profile:
    username: str
    nickname: str = ""
    avatar_url: str = ""

    @classmethod
    def from_claims(cls, claims: dict) -> Profile | None:
        username = claims.get("preferred_username")
        if not isinstance(username, str) or not username:
            return None
        nickname = claims.get("name")
        picture = claims.get("picture")
        avatar_url = ""
        if isinstance(picture, str):
            try:
                url = urlsplit(picture)
                if url.scheme in {"https", "http"} and url.hostname and not (url.username or url.password):
                    avatar_url = picture
            except ValueError:
                pass
        return cls(username, nickname if isinstance(nickname, str) else "", avatar_url)


@dataclass(frozen=True)
class Actor:
    user_id: str
    legacy: bool = False
    profile: Profile | None = None


actor: ContextVar[Actor | None] = ContextVar("actor", default=None)
method: ContextVar[str] = ContextVar("method", default="GET")


def setting(name: str) -> str:
    return os.getenv("UIPM_PERO_" + name, "").strip()


def configured() -> bool:
    return bool(setting("ISSUER"))


def user_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "Invalid Pero user ID") from None


def legacy_owner() -> str:
    value = os.getenv("UIPM_LEGACY_OWNER_ID", "").strip()
    return user_id(value) if value else LEGACY_OWNER


def validate_config() -> None:
    legacy_owner()
    if not configured():
        if any(setting(n) for n in ("CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI")):
            raise RuntimeError("UIPM_PERO_ISSUER is required")
        return
    if not all(setting(n) for n in ("CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI")):
        raise RuntimeError("Pero client ID, secret and redirect URI are required")
    if legacy_owner() == LEGACY_OWNER:
        raise RuntimeError("UIPM_LEGACY_OWNER_ID must specify a Pero user UUID")
    for name in ("ISSUER", "REDIRECT_URI"):
        url = urlsplit(setting(name))
        if (url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})) or not url.hostname or url.username or url.password or url.fragment or url.query:
            raise RuntimeError(f"Invalid UIPM_PERO_{name}; use HTTPS (HTTP loopback only)")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post(endpoint: str, data: dict, *, allow_missing: bool = False) -> dict:
    request = Request(
        setting("ISSUER").rstrip("/") + endpoint,
        data=urlencode({**data, "client_id": setting("CLIENT_ID"), "client_secret": setting("CLIENT_SECRET")}).encode(),
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            result = json.loads(response.read(65536))
        if not isinstance(result, dict):
            raise ValueError("Invalid response")
        return result
    except HTTPError as exc:
        if allow_missing and exc.code == 404:
            return {}
        if endpoint.endswith("/token") and exc.code in (400, 401):
            raise HTTPException(401, "Pero login failed") from None
        raise HTTPException(503, "Pero authentication unavailable") from None
    except (URLError, OSError, ValueError):
        raise HTTPException(503, "Pero authentication unavailable") from None


def verify(token: str) -> Actor | None:
    if not configured():
        return None
    result = post("/api/oauth2/introspect", {"token": token, "token_type_hint": "access_token"})
    if (result.get("active") is not True or result.get("token_type") != "Bearer"
            or result.get("client_id") != setting("CLIENT_ID")
            or result.get("aud") != setting("CLIENT_ID")
            or result.get("iss") != setting("ISSUER")
            or not isinstance(result.get("exp"), (int, float)) or result["exp"] <= time.time()):
        return None
    try:
        return Actor(user_id(result.get("sub")), profile=Profile.from_claims(result))
    except HTTPException:
        return None


def directory_account(data: dict) -> dict:
    if configured() and all(setting(name) for name in ("CLIENT_ID", "CLIENT_SECRET")):
        try:
            return post("/api/accounts/sync", data, allow_missing=True)
        except HTTPException:
            pass
    raise HTTPException(503, "Pero 用户查询暂不可用，请检查账户同步配置")


def account_profile(account: object) -> Profile | None:
    if not isinstance(account, dict) or account.get("active") is not True:
        return None
    claims = account.get("profile")
    return Profile.from_claims(claims) if isinstance(claims, dict) else None


def app_user_profile(uid: str) -> Profile | None:
    if uid == LEGACY_OWNER:
        return None
    account = directory_account({"sub": uid})
    return account_profile(account) if account.get("sub") == uid else None


def exact_username(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", value):
        raise HTTPException(400, "请输入完整的 Pero 用户名")
    return value.lower()


def find_app_user(username: str) -> tuple[str, Profile] | None:
    target = exact_username(username)
    account = directory_account({"username": target})
    profile = account_profile(account)
    if profile and profile.username.lower() == target:
        return user_id(account.get("sub")), profile
    return None


def require_app_user(uid: str, username: str) -> None:
    target = exact_username(username)
    profile = app_user_profile(uid)
    if not profile or profile.username.lower() != target:
        raise HTTPException(400, "该用户当前无法加入项目，请重新查找")


def cookie_secure() -> bool:
    return urlsplit(setting("REDIRECT_URI")).scheme == "https" or os.getenv("UIPM_COOKIE_SECURE", "").lower() in {"1", "true", "yes", "on"}


def safe_next(value: str) -> str:
    if not value.startswith("/") or value.startswith("//") or "\\" in value or any(ord(c) < 32 for c in value):
        return "/"
    return value


def login(request: WebRequest):
    if not configured():
        raise HTTPException(503, "Pero login is not configured; legacy API authentication remains available")
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    next_url = safe_next(request.query_params.get("next", "/"))
    signed_out = request.cookies.get(SIGNED_OUT_COOKIE)
    params = {
        "client_id": setting("CLIENT_ID"), "redirect_uri": setting("REDIRECT_URI"),
        "response_type": "code", "scope": "openid profile", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    flow = [state, verifier, next_url]
    if signed_out:
        params["prompt"] = "login"
        flow.append(signed_out)
    response = RedirectResponse(setting("ISSUER").rstrip("/") + "/oauth2/authorize?" + urlencode(params),
                                status_code=303)
    # Each authorization attempt retains its own return path, even across tabs.
    response.set_cookie(f"{FLOW_COOKIE}_{state}", json.dumps(flow), max_age=600,
                        httponly=True, secure=cookie_secure(), samesite="lax", path="/auth/callback")
    return response


def callback(request: WebRequest):
    if not configured():
        raise HTTPException(503, "Pero login is not configured")
    requested_state = request.query_params.get("state", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", requested_state):
        raise HTTPException(400, "Invalid or expired login request")
    cookie_name = f"{FLOW_COOKIE}_{requested_state}"
    signed_out = request.cookies.get(SIGNED_OUT_COOKIE)
    try:
        state, verifier, next_url, *logout_marker = json.loads(request.cookies.get(cookie_name, ""))
        if not secrets.compare_digest(state, requested_state) or logout_marker != ([signed_out] if signed_out else []):
            raise ValueError()
        code = request.query_params["code"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Invalid or expired login request") from None
    result = post("/api/oauth2/token", {
        "grant_type": "authorization_code", "code": code, "redirect_uri": setting("REDIRECT_URI"),
        "code_verifier": verifier,
    })
    token = result.get("access_token")
    if not isinstance(token, str) or not verify(token):
        raise HTTPException(401, "Invalid Pero access token")
    expires = result.get("expires_in")
    if not isinstance(expires, int) or expires <= 0:
        raise HTTPException(503, "Invalid Pero token expiry")
    response = RedirectResponse(safe_next(next_url), status_code=303)
    response.set_cookie(PERO_COOKIE, token, max_age=expires, httponly=True,
                        secure=cookie_secure(), samesite="lax", path="/")
    response.delete_cookie(cookie_name, path="/auth/callback")
    response.delete_cookie("uipm_token", path="/")
    if signed_out:
        response.delete_cookie(SIGNED_OUT_COOKIE, path="/", httponly=True, secure=cookie_secure())
    return response


def owner_for_new_project() -> str:
    current = actor.get()
    return current.user_id if current else legacy_owner()


def role(conn, project_id: str, current: Actor | None = None) -> str | None:
    current = current or actor.get()
    if current is None:
        # Internal calls and existing direct unit tests are not HTTP entry points.
        return "owner"
    # The old global credential does not need a project membership join.
    if current.legacy:
        exists = conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone()
        return "owner" if exists else None
    row = conn.execute(
        """SELECT p.owner_user_id, m.permission FROM projects p
           LEFT JOIN project_members m ON m.project_id = p.id AND m.user_id = ?
           WHERE p.id = ?""", (current.user_id, project_id)
    ).fetchone()
    if row is None:
        return None
    return "owner" if row["owner_user_id"] == current.user_id else row["permission"]


def require(conn, project_id: str, permission: str | None = None) -> str:
    minimum = permission or ("read" if method.get() in {"GET", "HEAD", "OPTIONS"} else "write")
    actual = role(conn, project_id)
    if actual is None:
        raise HTTPException(404, "Project not found")
    if ROLES[actual] < ROLES[minimum]:
        raise HTTPException(403, "你没有权限执行此项目操作")
    return actual


def migrate(conn) -> None:
    if "owner_user_id" not in {row["name"] for row in conn.execute("PRAGMA table_info(projects)")}:
        conn.execute("ALTER TABLE projects ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT '__legacy__'")
    owner = legacy_owner()
    if owner != LEGACY_OWNER:
        conn.execute("UPDATE projects SET owner_user_id = ? WHERE owner_user_id = ?", (owner, LEGACY_OWNER))
    conn.execute("""CREATE TABLE IF NOT EXISTS project_members (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL,
        permission TEXT NOT NULL CHECK(permission IN ('read', 'write')),
        PRIMARY KEY(project_id, user_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_project_members_user ON project_members(user_id, project_id)")
