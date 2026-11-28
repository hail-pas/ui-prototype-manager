from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import HTTPException

from app import identity, main, preview_bridge

OWNER = "0e4d2762-034e-4ad1-99e0-6de50c997d1a"
MEMBER = "3e58de7e-e79c-4a2a-8216-3dc614664006"
OTHER = "6ceab82b-732b-4b38-87b3-0f7ec4eff0a9"


class ProjectPermissionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        directory = Path(self.temp.name)
        for name, value in (("DATA_DIR", directory), ("DB_PATH", directory / "app.db"), ("ASSET_DIR", directory / "assets")):
            p = patch.object(main, name, value)
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict(os.environ, {"UIPM_ACCESS_KEY": "test-key", "UIPM_LEGACY_OWNER_ID": OWNER, "UIPM_PERO_ISSUER": "https://pero.example"})
        env.start()
        self.addCleanup(env.stop)
        main.init_db()
        self.set_actor(OWNER, "POST")
        self.project = main.api_create_project(main.ProjectCreate(name="project"))["id"]

    def set_actor(self, uid, verb="GET", *, legacy=False):
        a = identity.actor.set(identity.Actor(uid, legacy=legacy))
        m = identity.method.set(verb)
        self.addCleanup(identity.actor.reset, a)
        self.addCleanup(identity.method.reset, m)

    def grant_member(self, permission="read"):
        with patch.object(identity, "app_user_profile", return_value=identity.Profile("member")):
            main.api_set_member(self.project, MEMBER, main.MemberUpdate(permission=permission, username="member"))

    def test_project_and_member_permissions(self):
        self.set_actor(MEMBER)
        self.assertEqual(main.api_projects(), [])
        with self.assertRaises(HTTPException) as error:
            main.api_project(self.project)
        self.assertEqual(error.exception.status_code, 404)
        self.set_actor(OWNER, "PUT")
        self.grant_member()
        self.set_actor(MEMBER)
        self.assertEqual(main.api_project(self.project)["permission"], "read")
        self.assertEqual(main.api_projects()[0]["permission"], "read")
        self.set_actor(MEMBER, "DELETE")
        with self.assertRaises(HTTPException) as error:
            main.api_delete_project(self.project)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(error.exception.detail, "你没有权限执行此项目操作")
        self.set_actor(OWNER, "PUT")
        main.api_set_member(self.project, MEMBER, main.MemberUpdate(permission="write"))
        self.set_actor(MEMBER, "PATCH")
        self.assertEqual(main.get_project(self.project)["id"], self.project)
        with self.assertRaises(HTTPException):
            main.api_set_member(self.project, OTHER, main.MemberUpdate(permission="read"))
        self.set_actor(OWNER, "DELETE")
        main.api_remove_member(self.project, MEMBER)
        self.set_actor(MEMBER)
        self.assertEqual(main.api_projects(), [])

    def test_legacy_token_retains_global_access(self):
        self.set_actor(OTHER, "POST")
        other_project = main.api_create_project(main.ProjectCreate(name="Other project"))["id"]
        self.set_actor(OWNER, "GET")
        self.assertEqual({p["id"] for p in main.api_projects()}, {self.project})

        self.set_actor(OWNER, "GET", legacy=True)
        self.assertEqual({p["id"] for p in main.api_projects()}, {self.project, other_project})
        self.assertEqual(main.api_project(other_project)["permission"], "owner")
        self.assertEqual(main.api_members(other_project)[0]["user_id"], OTHER)
        self.set_actor(OWNER, "PUT", legacy=True)
        main.api_set_member(other_project, MEMBER, main.MemberUpdate(permission="read"))
        with main.db() as conn:
            conn.execute(
                """INSERT INTO pages(id, project_id, name, type, storage_backend,
                   storage_prefix, entry_path, created_at)
                   VALUES ('legacy-page', ?, 'Page', 'image', 'local', 'assets/b', 'b.png', ?)""",
                (other_project, main.now_iso()),
            )
        token, _ = main.create_content_token("legacy-page")
        self.assertFalse(token.startswith("v2."))
        self.assertTrue(main.valid_content_token("legacy-page", token))
        self.set_actor(OWNER, "POST", legacy=True)
        self.assertEqual(main.api_create_project(main.ProjectCreate(name="Legacy project"))["owner_user_id"], OWNER)
        self.set_actor(OWNER, "DELETE", legacy=True)
        main.api_delete_project(other_project)
        self.assertNotIn(other_project, {p["id"] for p in main.api_projects()})

    def test_scoped_content_url_revoked_with_membership(self):
        with main.db() as conn:
            conn.execute(
                """INSERT INTO pages(id, project_id, name, type, storage_backend,
                   storage_prefix, entry_path, created_at)
                   VALUES ('page-a', ?, 'Page', 'image', 'local', 'assets/a', 'a.png', ?)""",
                (self.project, main.now_iso()),
            )
        self.set_actor(OWNER, "PUT")
        self.grant_member()
        self.set_actor(MEMBER)
        token, _ = main.create_content_token("page-a")
        self.assertTrue(main.valid_content_token("page-a", token))
        self.assertFalse(main.valid_content_token("page-b", token))
        self.set_actor(OWNER, "DELETE")
        main.api_remove_member(self.project, MEMBER)
        self.assertFalse(main.valid_content_token("page-a", token))

    def test_migration_preserves_existing_projects(self):
        # Exercise ALTER TABLE on a real pre-permissions projects schema, not
        # just rows inserted into the already-upgraded table.
        with main.db() as conn:
            conn.execute("DROP TABLE project_members")
            conn.execute("DROP INDEX idx_projects_owner")
            conn.execute("ALTER TABLE projects DROP COLUMN owner_user_id")
            conn.execute("INSERT INTO projects(id, name, created_at) VALUES ('old', 'Old', ?)", (main.now_iso(),))
            conn.execute(
                """INSERT INTO pages(id, project_id, name, type, storage_backend,
                   storage_prefix, entry_path, created_at)
                   VALUES ('old-page', 'old', 'Page', 'image', 'local', 'assets/old', 'old.png', ?)""",
                (main.now_iso(),),
            )
        old_bridge = preview_bridge.create_bridge_token("old", "old-page")
        old_token = main.create_token()
        # An API-only deployment can upgrade first and enable Pero later.
        with patch.dict(os.environ, {"UIPM_LEGACY_OWNER_ID": "", "UIPM_PERO_ISSUER": ""}):
            main.init_db()
            with main.db() as conn:
                self.assertEqual(conn.execute("SELECT owner_user_id FROM projects WHERE id = 'old'").fetchone()[0], identity.LEGACY_OWNER)
        main.init_db()
        main.init_db()
        with main.db() as conn:
            self.assertEqual(conn.execute("SELECT owner_user_id FROM projects WHERE id = 'old'").fetchone()[0], OWNER)
            self.assertEqual(conn.execute("SELECT project_id FROM pages WHERE id = 'old-page'").fetchone()[0], "old")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        with patch.dict(os.environ, {"UIPM_LEGACY_OWNER_ID": OTHER}):
            main.init_db()
            with main.db() as conn:
                self.assertEqual(conn.execute("SELECT owner_user_id FROM projects WHERE id = 'old'").fetchone()[0], OWNER)
        self.assertTrue(main.valid_token(old_token))
        self.assertEqual(preview_bridge.create_bridge_token("old", "old-page"), old_bridge)

    def http(self, path, *, cookies=None, method="GET", extra_headers=(), body=None):
        # Exercise actual ASGI routing/middleware without another dependency.
        async def run():
            url = urlsplit(path)
            sent = []
            first = True
            wait = asyncio.Event()
            headers = [(b"host", b"uipm.example"), *extra_headers]
            if cookies:
                headers.append((b"cookie", cookies.encode("ascii")))
            if body is not None:
                headers.append((b"content-type", b"application/json"))

            async def receive():
                nonlocal first
                if first:
                    first = False
                    return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b"",
                            "more_body": False}
                await wait.wait()

            async def send(message):
                sent.append(message)

            a = identity.actor.set(None)
            m = identity.method.set("GET")
            try:
                await main.app({
                    "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                    "http_version": "1.1", "method": method, "scheme": "https",
                    "server": ("uipm.example", 443), "client": ("127.0.0.1", 12345),
                    "root_path": "", "path": url.path, "raw_path": url.path.encode(),
                    "query_string": url.query.encode(), "headers": headers,
                }, receive, send)
            finally:
                identity.actor.reset(a)
                identity.method.reset(m)
            start = next(message for message in sent if message["type"] == "http.response.start")
            result_headers = {}
            for key, value in start["headers"]:
                result_headers.setdefault(key.decode(), []).append(value.decode())
            response_body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
            return start["status"], result_headers, response_body

        return asyncio.run(run())

    def test_exact_lookup_batch_permissions_and_ownership_transfer(self):
        profile = {"preferred_username": "Alice", "name": "爱丽丝", "picture": "https://img.example/avatar.png",
                   "email": "private@example.com"}
        alice = {"sub": MEMBER, "active": True, "profile": profile}
        bob = {"sub": OTHER, "active": True, "profile": {"preferred_username": "bob"}}
        inactive = {"active": False, "profile": {"preferred_username": "inactive"}}

        def pero(endpoint, data, **options):
            self.assertEqual(endpoint, "/api/accounts/sync")
            self.assertEqual(options, {"allow_missing": True})
            if "username" in data:
                self.assertEqual(len(data), 1)
                return {"alice": alice, "ali": alice, "bob": bob, "inactive": inactive}.get(data["username"], {})
            return {MEMBER: alice, OTHER: bob}.get(data["sub"], {})

        owner = identity.Actor(OWNER, profile=identity.Profile("owner", "项目拥有者", "https://img.example/owner.png"))
        cookie = f"{identity.PERO_COOKIE}=access"
        project_url = f"/api/projects/{self.project}"
        members_url = project_url + "/members"

        def lookup(username):
            return self.http(members_url + "/lookup", cookies=cookie, method="POST", body={"username": username})

        def batch(*users, **defaults):
            return self.http(members_url, cookies=cookie, method="PUT", body={"users": users, **defaults})

        with patch.dict(os.environ, {"UIPM_PERO_CLIENT_ID": "uipm", "UIPM_PERO_CLIENT_SECRET": "secret"}), \
                patch.object(identity, "post", side_effect=pero), patch.object(identity, "verify", return_value=owner) as verify:
            home = self.http("/", cookies=cookie)[2].decode()
            self.assertIn('<a id="currentUser" class="member-identity" href="https://pero.example/account/profile"', home)
            for label in ("项目拥有者", "@owner", "https://img.example/owner.png"):
                self.assertIn(label, home)
            self.assertNotIn(OWNER, home)
            for username in ("Ali", "inactive", "outside-app"):
                self.assertIsNone(json.loads(lookup(username)[2]))
            status, _, result = lookup(" aLICE ")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(result), {"user_id": MEMBER, "profile": {
                "username": "Alice", "nickname": "爱丽丝", "avatar_url": profile["picture"],
            }})
            self.assertEqual(self.http(members_url + f"/{MEMBER}", cookies=cookie, method="PUT",
                                       body={"permission": "read"})[0], 400)
            self.assertEqual(self.http(members_url + f"/{MEMBER}", cookies=cookie, method="PUT",
                                       body={"permission": "read", "username": "Alice"})[0], 200)
            self.assertEqual(json.loads(self.http(members_url, cookies=cookie)[2])[1]["profile"], json.loads(result)["profile"])

            existing = {"user_id": MEMBER, "permission": "write"}
            self.assertEqual(batch({"user_id": MEMBER, "permission": "owner"})[0], 400)
            self.assertEqual(batch(existing, {"user_id": OTHER, "permission": "read"})[0], 400)
            self.assertEqual(json.loads(self.http(members_url, cookies=cookie)[2])[1]["permission"], "read")
            status, _, updated = batch(existing, {"user_id": OTHER, "username": "bob", "permission": "read"})
            self.assertEqual((status, json.loads(updated)), (200, {"updated": 2}))
            self.assertEqual([row["permission"] for row in json.loads(self.http(members_url, cookies=cookie)[2])],
                             ["owner", "write", "read"])
            self.assertEqual(batch({"user_id": OTHER}, permission="read")[0], 200)

            self.assertEqual(self.http(project_url + "/owner", cookies=cookie, method="PUT",
                                       body={"user_id": MEMBER, "username": "Ali"})[0], 400)
            self.assertEqual(self.http(project_url + "/owner", cookies=cookie, method="PUT",
                                       body={"user_id": MEMBER, "username": "Alice"})[0], 200)
            self.assertEqual(json.loads(self.http(project_url, cookies=cookie)[2])["permission"], "write")
            self.assertEqual(lookup("Alice")[0], 403)
            self.assertEqual(self.http(project_url, cookies=cookie, method="DELETE")[0], 403)

            verify.return_value = identity.Actor(MEMBER, profile=identity.Profile("Alice"))
            members = json.loads(self.http(members_url, cookies=cookie)[2])
            self.assertEqual([(row["user_id"], row["permission"]) for row in members],
                             [(MEMBER, "owner"), (OWNER, "write"), (OTHER, "read")])

    def test_legacy_http_access_does_not_depend_on_pero(self):
        self.set_actor(OTHER, "POST")
        other_project = main.api_create_project(main.ProjectCreate(name="Other"))["id"]
        token = main.create_token()
        cookie = f"{main.TOKEN_COOKIE}={token}"
        with patch.object(identity, "verify", side_effect=HTTPException(503, "Pero unavailable")) as verify:
            status, _, home = self.http("/", cookies=cookie)
            self.assertEqual(status, 200)
            self.assertNotIn(b'id="currentUser"', home)
            self.assertEqual(self.http(f"/api/projects/{other_project}", cookies=cookie)[0], 200)
            self.assertEqual(self.http(f"/api/projects/{other_project}", extra_headers=[(b"authorization", f"Bearer {token}".encode())])[0], 200)
            # Legacy requests did not enforce Origin; this is intentionally preserved.
            self.assertEqual(self.http(f"/api/projects/{other_project}", cookies=cookie, method="DELETE",
                                       extra_headers=[(b"origin", b"https://external.example")])[0], 200)
            verify.assert_not_called()

    def test_external_preview_and_bridge_compatibility(self):
        with main.db() as conn:
            conn.execute(
                """INSERT INTO pages(id, project_id, name, type, storage_backend,
                   storage_prefix, entry_path, created_at)
                   VALUES ('preview-page', ?, 'Page', 'image', 'local', 'assets/c', 'c.png', ?)""",
                (self.project, main.now_iso()),
            )
        self.set_actor(OWNER, "PUT")
        self.grant_member()
        target = f"/project/{self.project}/play?page=preview-page&source=external%2Fsystem"
        legacy = f"{main.TOKEN_COOKIE}={main.create_token()}"
        status, _, body = self.http(target, cookies=legacy)
        self.assertEqual(status, 200)
        self.assertIn(b"preview-bridge-player.js", body)
        status, _, body = self.http("/api/pages/preview-page/bridge-url", cookies=legacy)
        self.assertEqual(status, 200)
        bridge_url = json.loads(body)["bridge_url"]
        self.assertTrue(bridge_url.endswith(preview_bridge.create_bridge_token(self.project, "preview-page")))
        # Existing external links deliberately work without auth cookies.
        status, headers, body = self.http(bridge_url)
        self.assertEqual((status, body), (204, b""))
        self.assertTrue(any("uipm_preview_bridge=" in cookie for cookie in headers["set-cookie"]))
        self.assertEqual(self.http(bridge_url + "invalid")[0], 404)
        self.assertEqual(self.http("/api/pages/preview-page/bridge-url")[0], 401)
        pero = f"{identity.PERO_COOKIE}=pero-access"
        with patch.object(identity, "verify", return_value=identity.Actor(MEMBER)):
            self.assertEqual(self.http(target, cookies=pero)[0], 200)
            status, _, body = self.http("/api/pages/preview-page/bridge-url", cookies=pero)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["bridge_url"], bridge_url)
            status, headers, _ = self.http(f"/project/{self.project}?page=preview-page", cookies=pero)
            self.assertEqual(status, 303)
            self.assertEqual(headers["location"][0], f"/project/{self.project}/play?page=preview-page")
        with patch.object(identity, "verify", return_value=identity.Actor(OTHER)):
            self.assertEqual(self.http(target, cookies=pero)[0], 404)
            self.assertEqual(self.http("/api/pages/preview-page/bridge-url", cookies=pero)[0], 404)

    def test_pero_login_preserves_external_preview_target_in_parallel_tabs(self):
        target = f"/project/{self.project}/play?page=page-a&source=external%2Fsystem"
        second = f"/project/{self.project}/play?page=page-b"
        env = {"UIPM_PERO_CLIENT_ID": "uipm", "UIPM_PERO_CLIENT_SECRET": "secret",
               "UIPM_PERO_REDIRECT_URI": "https://uipm.example/auth/callback"}
        with patch.dict(os.environ, env):
            flows = []
            jar = SimpleCookie()
            for url in (target, second):
                status, headers, _ = self.http(url)
                self.assertEqual(status, 303)
                login_url = headers["location"][0]
                self.assertEqual(parse_qs(urlsplit(login_url).query)["next"][0], url)
                status, headers, _ = self.http(login_url)
                self.assertEqual(status, 303)
                authorization = parse_qs(urlsplit(headers["location"][0]).query)
                self.assertEqual(authorization["scope"], ["openid profile"])
                state = authorization["state"][0]
                jar.load(headers["set-cookie"][0])
                flows.append((state, url))
            self.assertEqual(len(jar), 2)
            cookie_header = "; ".join(f"{key}={morsel.coded_value}" for key, morsel in jar.items())
            with patch.object(identity, "post", return_value={"access_token": "access", "expires_in": 3600}), patch.object(identity, "verify", return_value=identity.Actor(OWNER)):
                for state, url in flows:
                    callback = "/auth/callback?" + urlencode({"state": state, "code": "code"})
                    status, headers, _ = self.http(callback, cookies=cookie_header)
                    self.assertEqual(status, 303)
                    self.assertEqual(headers["location"][0], url)
                    self.assertTrue(any("uipm_pero=access" in cookie for cookie in headers["set-cookie"]))
                self.assertEqual(self.http("/auth/callback?state=invalid&code=code", cookies=cookie_header)[0], 400)

    def test_logout_blocks_silent_pero_login_until_reauthentication(self):
        env = {"UIPM_PERO_CLIENT_ID": "uipm", "UIPM_PERO_CLIENT_SECRET": "secret",
               "UIPM_PERO_REDIRECT_URI": "https://uipm.example/auth/callback"}
        target = f"/project/{self.project}/play?page=page-a"
        pero_cookie = f"{identity.PERO_COOKIE}=access"
        cookies = f"{pero_cookie}; {main.TOKEN_COOKIE}={main.create_token()}"

        with patch.dict(os.environ, env), \
                patch.object(identity, "post", return_value={"access_token": "access", "expires_in": 3600}) as post, \
                patch.object(identity, "verify", return_value=identity.Actor(OWNER)) as verify:
            self.assertEqual(self.http("/api/auth/me", cookies=pero_cookie)[0], 200)
            _, headers, _ = self.http("/login")
            pending_flow = next(iter(SimpleCookie(headers["set-cookie"][0]).values()))
            pending_state = parse_qs(urlsplit(headers["location"][0]).query)["state"][0]

            status, headers, _ = self.http("/logout", cookies=cookies)
            self.assertEqual((status, headers["location"], headers["cache-control"]), (303, ["/signed-out"], ["no-store"]))
            jar = SimpleCookie()
            for cookie in headers["set-cookie"]:
                jar.load(cookie)
            for name in (main.TOKEN_COOKIE, identity.PERO_COOKIE):
                self.assertEqual((jar[name]["max-age"], jar[name]["path"]), ("0", "/"))
            marker = jar[identity.SIGNED_OUT_COOKIE]
            self.assertTrue(marker["secure"] and marker["httponly"])
            signed_out_cookie = f"{marker.key}={marker.coded_value}"
            verify.reset_mock()
            self.assertEqual(self.http("/api/auth/me", cookies=signed_out_cookie)[0], 401)
            self.assertEqual(self.http("/api/auth/me", cookies=f"{signed_out_cookie}; {pero_cookie}")[0], 401)
            verify.assert_not_called()

            _, headers, _ = self.http(target, cookies=signed_out_cookie)
            status, headers, _ = self.http(headers["location"][0], cookies=signed_out_cookie)
            signed_out_url = headers["location"][0]
            self.assertEqual((status, urlsplit(signed_out_url).path), (303, "/signed-out"))
            self.assertEqual(parse_qs(urlsplit(signed_out_url).query)["next"], [target])
            status, _, body = self.http(signed_out_url, cookies=signed_out_cookie)
            self.assertEqual(status, 200)
            login_url = "/login?" + urlencode({"reauth": "1", "next": target})
            self.assertIn(login_url.replace("&", "&amp;").encode(), body)

            stale_cookies = f"{signed_out_cookie}; {pending_flow.key}={pending_flow.coded_value}"
            callback_url = "/auth/callback?" + urlencode({"state": pending_state, "code": "code"})
            self.assertEqual(self.http(callback_url, cookies=stale_cookies)[0], 400)
            post.assert_not_called()

            status, headers, _ = self.http(login_url, cookies=signed_out_cookie)
            self.assertEqual(status, 303)
            authorization = parse_qs(urlsplit(headers["location"][0]).query)
            self.assertEqual(authorization["prompt"], ["login"])
            flow = next(iter(SimpleCookie(headers["set-cookie"][0]).values()))
            callback_url = "/auth/callback?" + urlencode({"state": authorization["state"][0], "code": "code"})
            status, headers, _ = self.http(callback_url, cookies=f"{signed_out_cookie}; {flow.key}={flow.coded_value}")
            self.assertEqual((status, headers["location"]), (303, [target]))
            jar = SimpleCookie()
            for cookie in headers["set-cookie"]:
                jar.load(cookie)
            self.assertEqual(jar[identity.PERO_COOKIE].value, "access")
            self.assertEqual(jar[identity.SIGNED_OUT_COOKIE]["max-age"], "0")

    def test_introspection_rejects_wrong_client_and_refresh_token(self):
        valid = {"active": True, "client_id": "uipm", "aud": "uipm", "iss": "https://pero.example",
                 "exp": 9999999999, "token_type": "Bearer", "sub": OWNER,
                 "preferred_username": "owner", "name": "Owner"}
        with patch.dict(os.environ, {"UIPM_PERO_CLIENT_ID": "uipm"}):
            with patch.object(identity, "post", return_value=valid):
                self.assertEqual(identity.verify("access"), identity.Actor(OWNER, profile=identity.Profile("owner", "Owner")))
            with patch.object(identity, "post", return_value={**valid, "client_id": "other"}):
                self.assertIsNone(identity.verify("access"))
            with patch.object(identity, "post", return_value={**valid, "token_type": "refresh_token"}):
                self.assertIsNone(identity.verify("refresh"))
