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

    def test_project_and_member_permissions(self):
        self.set_actor(MEMBER)
        self.assertEqual(main.api_projects(), [])
        with self.assertRaises(HTTPException) as error:
            main.api_project(self.project)
        self.assertEqual(error.exception.status_code, 404)
        self.set_actor(OWNER, "PUT")
        main.api_set_member(self.project, MEMBER, main.MemberUpdate(permission="read"))
        self.set_actor(MEMBER)
        self.assertEqual(main.api_project(self.project)["permission"], "read")
        self.assertEqual(main.api_projects()[0]["permission"], "read")
        self.set_actor(MEMBER, "DELETE")
        with self.assertRaises(HTTPException) as error:
            main.api_delete_project(self.project)
        self.assertEqual(error.exception.status_code, 403)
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
        main.api_set_member(self.project, MEMBER, main.MemberUpdate(permission="read"))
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

    def http(self, path, *, cookies=None, method="GET", extra_headers=()):
        # Exercise actual ASGI routing/middleware without another dependency.
        async def run():
            url = urlsplit(path)
            sent = []
            first = True
            wait = asyncio.Event()
            headers = [(b"host", b"uipm.example"), *extra_headers]
            if cookies:
                headers.append((b"cookie", cookies.encode("ascii")))

            async def receive():
                nonlocal first
                if first:
                    first = False
                    return {"type": "http.request", "body": b"", "more_body": False}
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
            body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
            return start["status"], result_headers, body

        return asyncio.run(run())

    def test_legacy_http_access_does_not_depend_on_pero(self):
        self.set_actor(OTHER, "POST")
        other_project = main.api_create_project(main.ProjectCreate(name="Other"))["id"]
        token = main.create_token()
        cookie = f"{main.TOKEN_COOKIE}={token}"
        with patch.object(identity, "verify", side_effect=HTTPException(503, "Pero unavailable")) as verify:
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
        main.api_set_member(self.project, MEMBER, main.MemberUpdate(permission="read"))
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
                state = parse_qs(urlsplit(headers["location"][0]).query)["state"][0]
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

    def test_introspection_rejects_wrong_client_and_refresh_token(self):
        valid = {"active": True, "client_id": "uipm", "aud": "uipm", "iss": "https://pero.example",
                 "exp": 9999999999, "token_type": "Bearer", "sub": OWNER}
        with patch.dict(os.environ, {"UIPM_PERO_CLIENT_ID": "uipm"}):
            with patch.object(identity, "post", return_value=valid):
                self.assertEqual(identity.verify("access").user_id, OWNER)
            with patch.object(identity, "post", return_value={**valid, "client_id": "other"}):
                self.assertIsNone(identity.verify("access"))
            with patch.object(identity, "post", return_value={**valid, "token_type": "refresh_token"}):
                self.assertIsNone(identity.verify("refresh"))
