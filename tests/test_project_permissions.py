from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import identity, main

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
        with main.db() as conn:
            conn.execute("INSERT INTO projects(id, name, created_at) VALUES ('old', 'Old', ?)", (main.now_iso(),))
        main.init_db()
        with main.db() as conn:
            self.assertEqual(conn.execute("SELECT owner_user_id FROM projects WHERE id = 'old'").fetchone()[0], OWNER)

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
