from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import AccountPayload, PlatformAccountEntry, app, resolve_contained_file, resolve_job_directory


class LocalBoundaryTests(unittest.TestCase):
    def test_account_payload_rejects_path_aliases(self) -> None:
        with self.assertRaises(ValidationError):
            AccountPayload(account="../other-account")
        with self.assertRaises(ValidationError):
            PlatformAccountEntry(account="evil;rm")
        self.assertEqual(AccountPayload().account, "local-account")

    def test_job_directory_rejects_parent_and_separator_ids(self) -> None:
        with TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp)
            (jobs_dir / "ok-job").mkdir()
            with patch("app.main.JOBS_DIR", jobs_dir):
                self.assertEqual(resolve_job_directory("ok-job"), jobs_dir / "ok-job")
                for job_id in ("..", "../ok-job", "ok/job", "ok job", ""):
                    with self.assertRaises(HTTPException) as raised:
                        resolve_job_directory(job_id)
                    self.assertEqual(raised.exception.status_code, 400)

    def test_contained_file_stays_inside_root(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            inside = root / "cover.jpg"
            inside.write_bytes(b"ok")
            outside = root.parent / "secret.jpg"
            outside.write_bytes(b"no")
            self.assertEqual(resolve_contained_file(root, inside), inside.resolve())
            with self.assertRaises(HTTPException) as raised:
                resolve_contained_file(root, outside)
            self.assertEqual(raised.exception.status_code, 404)

    def test_job_file_route_rejects_invalid_job_id(self) -> None:
        response = TestClient(app).get("/api/jobs/bad.job/files/final.mp4")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "任务 ID 无效")

    def test_cross_origin_writes_are_blocked(self) -> None:
        client = TestClient(app)
        blocked = client.post(
            "/api/publish/login",
            json={"account": "local-account"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["detail"]["code"], "cross_origin_blocked")

        allowed = client.post(
            "/api/publish/login",
            json={"account": "local-account"},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        self.assertEqual(allowed.status_code, 403)
        self.assertEqual(allowed.json()["detail"]["code"], "publishing_disabled")
