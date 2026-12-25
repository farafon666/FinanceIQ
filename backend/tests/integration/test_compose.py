"""Real Compose lifecycle in an isolated project; existing volumes are never used."""

import json
import os
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

import httpx
import pytest

from tests.support.money_manager_xlsx import build_workbook

ROOT = Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.compose

SECRET_NAMES = (
    "postgres_password",
    "migrator_password",
    "runtime_password",
    "auth_rate_limit_secret",
)


class ComposeIntegrationTests(unittest.TestCase):
    project: ClassVar[str]
    temporary: ClassVar[tempfile.TemporaryDirectory[str]]
    directory: ClassVar[Path]
    passwords: ClassVar[dict[str, str]]
    sensitive_values: ClassVar[list[str]]
    environment: ClassVar[dict[str, str]]
    ca_certificate: ClassVar[Path]

    @classmethod
    def setUpClass(cls) -> None:
        cls.project = f"financeiq-compose-test-{uuid4().hex}"
        secret_root = ROOT / ".secrets"
        secret_root.mkdir(exist_ok=True)
        cls.temporary = tempfile.TemporaryDirectory(
            prefix="compose-test-", dir=secret_root
        )
        cls.directory = Path(cls.temporary.name).resolve()
        if not cls.directory.is_relative_to(secret_root.resolve()):
            raise RuntimeError("Test secrets must stay in the dedicated directory.")
        cls.addClassCleanup(cls.temporary.cleanup)
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "infra/compose/setup.py"),
                "--directory",
                str(cls.directory),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode:
            raise RuntimeError("Test secret preparation failed.")
        cls.passwords = {
            name: (cls.directory / name).read_text(encoding="utf-8")
            for name in SECRET_NAMES
        }
        cls.sensitive_values = [*cls.passwords.values(), "wrong-password-sentinel"]
        cls.environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("FINANCEIQ_", "COMPOSE_"))
        }
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            https_port: int = listener.getsockname()[1]
        cls.ca_certificate = cls.directory / "caddy-root.crt"
        cls.environment.update(
            FINANCEIQ_SECRETS_DIR=cls.directory.as_posix(),
            FINANCEIQ_BACKEND_PORT=str(https_port),
            FINANCEIQ_POSTGRES_PORT="0",
        )
        cls.addClassCleanup(cls.cleanup_project)
        cls.compose("build", timeout=600)

    @classmethod
    def docker(
        cls, *arguments: str, check: bool = True, timeout: int = 120
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["docker", *arguments],
            cwd=ROOT,
            env=cls.environment,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if any(
            value in result.stdout + result.stderr for value in cls.sensitive_values
        ):
            raise AssertionError("Docker diagnostics exposed a test credential.")
        if check and result.returncode:
            raise AssertionError(
                "Docker command failed:\n" + result.stdout + result.stderr
            )
        return result

    @classmethod
    def compose(
        cls, *arguments: str, check: bool = True, timeout: int = 120
    ) -> subprocess.CompletedProcess[str]:
        return cls.docker(
            "compose",
            "--project-name",
            cls.project,
            "--env-file",
            str(ROOT / ".env.compose.example"),
            "--file",
            str(ROOT / "compose.yaml"),
            *arguments,
            check=check,
            timeout=timeout,
        )

    @classmethod
    def cleanup_project(cls) -> None:
        if not cls.project.startswith("financeiq-compose-test-"):
            raise RuntimeError("Refusing cleanup of an unrelated Compose project.")
        cls.compose("down", "--volumes", "--remove-orphans")
        cls.docker("image", "rm", f"{cls.project}-backend:local", check=False)

    def state(self, service: str) -> dict[str, Any] | None:
        identifier = self.compose("ps", "--all", "--quiet", service).stdout.strip()
        if not identifier:
            return None
        state: dict[str, Any] = json.loads(self.docker("inspect", identifier).stdout)[0]
        return state

    def required_state(self, service: str) -> dict[str, Any]:
        state = self.state(service)
        assert state is not None, f"Missing service: {service}"
        return state

    def wait_health(self, service: str, expected: str, timeout: int = 90) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.state(service)
            if state and state["State"].get("Health", {}).get("Status") == expected:
                return
            time.sleep(1)
        self.fail(f"{service} did not become {expected}.")

    def up(self) -> None:
        self.compose("up", "--wait", "--wait-timeout", "180", timeout=240)

    def tls_client(self) -> httpx.Client:
        port = self.environment["FINANCEIQ_BACKEND_PORT"]
        self.assertEqual(
            self.compose("port", "caddy", "443").stdout.strip(), f"127.0.0.1:{port}"
        )
        if not self.ca_certificate.exists():
            deadline = time.monotonic() + 15
            while True:
                copied = self.compose(
                    "cp",
                    "caddy:/data/caddy/pki/authorities/local/root.crt",
                    str(self.ca_certificate),
                    check=False,
                )
                if copied.returncode == 0:
                    break
                if time.monotonic() >= deadline:
                    self.fail("Caddy did not make its CA certificate available.")
                time.sleep(0.5)
        return httpx.Client(
            base_url=f"https://localhost:{port}",
            trust_env=False,
            verify=ssl.create_default_context(cafile=str(self.ca_certificate)),
        )

    def sql(self, statement: str, *, user: str = "postgres") -> str:
        return self.compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-X",
            "-U",
            user,
            "-d",
            "financeiq",
            "-v",
            "ON_ERROR_STOP=1",
            "-Atc",
            statement,
        ).stdout.strip()

    def replace_secret(self, name: str, value: str) -> None:
        path = self.directory / name
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        path.write_text(value, encoding="utf-8")
        path.chmod(0o444)

    def check_large_import_confirm(
        self, client: httpx.Client, headers: dict[str, str]
    ) -> None:
        accounts = []
        for name in ("Preview Wallet", "Preview Savings"):
            account = client.post(
                "/api/v1/accounts", headers=headers, json={"name": name}
            )
            self.assertEqual(account.status_code, 201, account.text)
            accounts.append(account.json()["id"])
        response = client.post(
            "/api/v1/imports",
            headers=headers,
            timeout=40,
            files={"file": ("sample.xlsx", build_workbook("movement_count_limit"))},
        )
        self.assertEqual(response.status_code, 201, response.text)
        path = response.headers["location"]
        draft = response.json()
        self.assertEqual(draft["summary"]["source_row_count"], 10_000)
        self.assertEqual(draft["summary"]["movement_count"], 20_000)
        mappings = client.get(path + "/mappings").json()["items"]
        mapped = client.put(
            path + "/mappings",
            headers=headers,
            timeout=40,
            json={
                "expected_preview_version": draft["preview_version"],
                "mappings": [
                    {"mapping_id": mapping["mapping_id"], "account_id": account_id}
                    for mapping, account_id in zip(mappings, accounts, strict=True)
                ],
            },
        )
        self.assertEqual(mapped.status_code, 200, mapped.text)
        self.assertEqual(mapped.json()["summary"]["pending_count"], 20_000)
        page = client.get(path + "/rows", params={"limit": 1})
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(len(page.json()["items"][0]["movements"]), 2)
        self.assertEqual(self.sql("SELECT count(*) FROM transactions"), "0")
        # Generate the maximum-size decision payload from the isolated fixture.
        # Preview pagination already has focused HTTP coverage.
        decisions = [
            {"movement_id": identity, "decision": "insert"}
            for identity in self.sql(
                "SELECT id FROM import_movements ORDER BY id"
            ).splitlines()
        ]
        self.assertEqual(len(decisions), 20_000)
        saved = client.patch(
            path + "/decisions",
            headers=headers,
            timeout=40,
            json={
                "expected_preview_version": mapped.json()["preview_version"],
                "decisions": decisions,
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        reviewed = saved.json()
        accepted = client.post(
            path.removesuffix("/preview") + "/confirm",
            headers=headers,
            timeout=120,
            json={
                "expected_preview_version": reviewed["preview_version"],
                "preview_digest": reviewed["preview_digest"],
                "confirm_source": True,
            },
        )
        self.assertEqual(accepted.status_code, 200, accepted.text[:1000])
        self.assertEqual(accepted.json()["accepted_result"]["inserted_count"], 20_000)
        history = client.get(path.removesuffix("/preview"), timeout=30)
        self.assertEqual(history.status_code, 200, history.text[:1000])
        self.assertTrue(
            history.json()["accepted_result"] == accepted.json()["accepted_result"]
        )
        self.assertEqual(len(history.json()["accepted_result"]["movements"]), 20_000)
        self.assertEqual(self.sql("SELECT count(*) FROM transactions"), "20000")
        cancellation_url = path.removesuffix("/preview") + "/cancellation"
        preview = client.get(cancellation_url + "/preview", timeout=30)
        self.assertEqual(preview.status_code, 200, preview.text[:1000])
        cancellation = preview.json()
        self.assertTrue(cancellation["can_cancel"])
        self.assertEqual(len(cancellation["excluded"]), 20_000)
        cancelled = client.post(
            cancellation_url,
            headers=headers,
            timeout=120,
            json={
                "plan_version": cancellation["plan_version"],
                "preview_digest": cancellation["preview_digest"],
                "confirm_cancellation": True,
                "reason": "Synthetic correction",
            },
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.text[:1000])
        self.assertEqual(len(cancelled.json()["result"]["excluded_ids"]), 20_000)
        replay = client.get(cancellation_url, timeout=30)
        self.assertEqual(replay.status_code, 200, replay.text[:1000])
        self.assertTrue(replay.json() == cancelled.json())
        self.assertEqual(
            self.sql("SELECT count(*) FROM transactions WHERE cancelled_by_id IS NULL"),
            "0",
        )

    def check_import_recovery_after_backend_kill(self) -> None:
        orphan_name = self.compose(
            "exec",
            "-T",
            "backend",
            "python",
            "-c",
            "import os\n"
            "from financeiq.modules.imports.upload import WorkbookStorage\n"
            "with WorkbookStorage().temporary_workbook() as path:\n"
            "    path.write_bytes(b'synthetic workbook residue')\n"
            "    print(path, flush=True)\n"
            "    os._exit(0)\n",
        ).stdout.strip()
        self.compose("exec", "-T", "backend", "test", "-f", orphan_name)
        self.compose("kill", "-s", "SIGKILL", "backend")

        # Seed the recovery state while periodic cleanup is stopped.
        interrupted, expired = uuid4(), uuid4()
        self.sql(f"""
            WITH anchor AS (SELECT statement_timestamp() AS ts),
            batches AS (
                INSERT INTO import_batches(id,user_id,source_code,format_code,file_sha256,byte_size)
                SELECT gen_random_uuid(),id,'money_manager','money_manager_xlsx_v1',digest,10
                FROM users CROSS JOIN (VALUES
                    (decode(repeat('a1',32),'hex')), (decode(repeat('a2',32),'hex'))
                ) AS specimens(digest)
                RETURNING id,user_id,file_sha256
            )
            INSERT INTO import_attempts(id,user_id,batch_id,attempt_number,received_at,
                expires_at,parser_version)
            SELECT specimen.attempt,b.user_id,b.id,1,anchor.ts - specimen.age,
                anchor.ts - specimen.age + interval '86400 seconds','money_manager_xlsx_v1'
            FROM batches b CROSS JOIN anchor
            JOIN (VALUES
                ('{interrupted}'::uuid,decode(repeat('a1',32),'hex'),interval '1 minute'),
                ('{expired}'::uuid,decode(repeat('a2',32),'hex'),interval '2 days')
            ) AS specimen(attempt,digest,age) ON b.file_sha256=specimen.digest
        """)
        self.sql(f"""
            INSERT INTO import_rows(id,user_id,attempt_id,sheet_name,row_number,raw_payload)
            SELECT gen_random_uuid(),user_id,id,'Расходы',3,'{{}}'::jsonb
            FROM import_attempts WHERE id IN ('{interrupted}','{expired}')
        """)
        self.compose("start", "backend")
        self.wait_health("backend", "healthy")

        self.assertEqual(
            self.sql(
                f"SELECT status,content_present,error_code FROM import_attempts "
                f"WHERE id='{interrupted}'"
            ),
            "rejected|t|parse_interrupted",
        )
        self.assertEqual(
            self.sql(
                f"SELECT status,content_present,content_purged_at IS NOT NULL "
                f"FROM import_attempts WHERE id='{expired}'"
            ),
            "expired|f|t",
        )
        self.assertEqual(
            self.sql(f"SELECT count(*) FROM import_rows WHERE attempt_id='{expired}'"),
            "0",
        )
        removed = self.compose(
            "exec", "-T", "backend", "test", "-e", orphan_name, check=False
        )
        self.assertEqual(removed.returncode, 1)
        self.assertEqual(self.sql("SELECT count(*) FROM transactions"), "20000")
        self.assertEqual(
            self.sql(
                "SELECT movement_count FROM import_attempts WHERE status='accepted'"
            ),
            "20000",
        )

    def test_lifecycle_readiness_persistence_and_migration_failure(self) -> None:
        self.up()
        self.assertEqual(self.sql("SHOW log_error_verbosity"), "terse")
        self.assertEqual(self.required_state("migrate")["State"]["ExitCode"], 0)
        self.assertEqual(
            self.required_state("backend")["State"]["Health"]["Status"], "healthy"
        )
        self.assertFalse(self.required_state("backend")["HostConfig"]["PortBindings"])
        with self.tls_client() as client:
            response = client.get("/api/v1/health")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"status": "ok"})
            self.assertEqual(client.get("/api/v1/health/").status_code, 404)
            auth_url = "/api/v1/auth"
            origin = {"Origin": str(client.base_url).removesuffix("/")}
            credentials = {
                "email": "compose@example.org",
                "password": "synthetic compose password",
            }
            registration = client.post(
                auth_url + "/register",
                json=credentials | {"timezone": "UTC"},
                headers=origin,
            )
            self.assertEqual(registration.status_code, 201)
            login = client.post(auth_url + "/login", json=credentials, headers=origin)
            self.assertEqual(login.status_code, 204)
            self.assertEqual(len(login.headers.get_list("set-cookie")), 2)
            self.assertEqual(client.get(auth_url + "/me").json(), registration.json())
            self.assertEqual(
                client.post(auth_url + "/logout", headers=origin).status_code, 403
            )
            csrf = client.cookies["__Host-financeiq-csrf"]
            self.sensitive_values.extend(
                (csrf, client.cookies["__Host-financeiq-session"])
            )
            updated = client.patch(
                auth_url + "/me",
                json={"timezone": "Europe/Saratov"},
                headers=origin | {"X-CSRF-Token": csrf},
            )
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(
                updated.json(), registration.json() | {"timezone": "Europe/Saratov"}
            )
            self.assertEqual(client.get(auth_url + "/me").json(), updated.json())
            self.check_large_import_confirm(client, origin | {"X-CSRF-Token": csrf})
            logout = client.post(
                auth_url + "/logout", headers=origin | {"X-CSRF-Token": csrf}
            )
            self.assertEqual(logout.status_code, 204)
            self.assertFalse(client.cookies)
            self.assertEqual(client.get(auth_url + "/me").status_code, 401)
            # Leave an active session for the existing persistence checks.
            login = client.post(auth_url + "/login", json=credentials, headers=origin)
            self.assertEqual(login.status_code, 204)
            auth_cookies = httpx.Cookies(client.cookies)
            self.sensitive_values.extend(auth_cookies.values())
        self.check_import_recovery_after_backend_kill()
        current = self.compose(
            "run", "--rm", "--no-deps", "migrate", "migrate", "current"
        )
        self.assertIn("0024 (head)", current.stdout)
        self.compose("run", "--rm", "--no-deps", "migrate", "migrate", "check")

        for service, targets in (
            ("backend", ("runtime_password", "auth_rate_limit_secret")),
            ("migrate", ("migrator_password",)),
        ):
            state = self.required_state(service)
            self.assertEqual(state["Config"]["User"], "10001:10001")
            self.assertEqual(
                {mount["Destination"] for mount in state["Mounts"]},
                {f"/run/secrets/{target}" for target in targets},
            )
            self.assertFalse(
                any(
                    "DATABASE_URL=" in entry or "AUTH_RATE_LIMIT_SECRET=" in entry
                    for entry in state["Config"]["Env"]
                )
            )
        self.compose(
            "exec",
            "-T",
            "backend",
            "python",
            "-c",
            "from pathlib import Path; import os; assert os.getuid() == 10001; "
            "assert Path('/run/secrets/runtime_password').read_text(); "
            "assert len(Path('/run/secrets/auth_rate_limit_secret').read_text()) == 64; "
            "assert not Path('/run/secrets/migrator_password').exists(); "
            "assert not Path('/run/secrets/postgres_password').exists()",
        )
        # Keep the counter outside the cleanup window during container recreation.
        self.sql("""
            CREATE TABLE public.compose_probe (value integer);
            INSERT INTO public.compose_probe VALUES (17);
            INSERT INTO public.auth_rate_limits (scope, key_digest, window_start, attempt_count)
            VALUES ('login_ip', decode(repeat('00', 32), 'hex'),
                    clock_timestamp() + interval '1 day', 2);
        """)
        self.up()
        self.compose(
            "up", "--force-recreate", "--wait", "--wait-timeout", "180", timeout=240
        )
        self.assertEqual(self.sql("SELECT value FROM public.compose_probe"), "17")
        self.assertEqual(
            self.sql("SELECT count(*) FROM auth_sessions WHERE revoked_at IS NULL"), "1"
        )
        self.assertEqual(
            self.sql(
                "SELECT attempt_count FROM auth_rate_limits "
                "WHERE scope='login_ip' AND key_digest=decode(repeat('00', 32), 'hex')"
            ),
            "2",
        )
        self.compose("down")
        self.up()
        self.assertEqual(self.sql("SELECT value FROM public.compose_probe"), "17")

        # Exercise the documented update on a populated volume, with a missing setting.
        self.compose("stop", "backend")
        self.sql("ALTER DATABASE financeiq RESET log_error_verbosity")
        self.compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-X",
            "-U",
            "postgres",
            "-d",
            "financeiq",
            "-v",
            "ON_ERROR_STOP=1",
            "-f",
            "/opt/financeiq/bootstrap.sql",
        )
        self.up()
        settings = self.sql(
            """
            SELECT name, setting FROM pg_settings WHERE name IN (
                'log_error_verbosity', 'log_min_error_statement', 'log_statement',
                'log_parameter_max_length', 'log_parameter_max_length_on_error',
                'log_min_duration_statement', 'log_min_duration_sample',
                'log_transaction_sample_rate'
            ) ORDER BY name
            """,
            user="financeiq_runtime",
        )
        self.assertEqual(
            settings.splitlines(),
            [
                "log_error_verbosity|terse",
                "log_min_duration_sample|-1",
                "log_min_duration_statement|-1",
                "log_min_error_statement|panic",
                "log_parameter_max_length|0",
                "log_parameter_max_length_on_error|0",
                "log_statement|none",
                "log_transaction_sample_rate|0",
            ],
        )
        with self.tls_client() as client:
            client.cookies.update(auth_cookies)
            saved_profile = client.get(auth_url + "/me")
            self.assertEqual(saved_profile.status_code, 200)
            self.assertEqual(saved_profile.json(), updated.json())

        self.compose("stop", "postgres")
        self.wait_health("backend", "unhealthy")
        with self.tls_client() as client:
            self.assertEqual(client.get("/api/v1/health").json(), {"status": "ok"})
        probe = self.compose(
            "exec",
            "-T",
            "backend",
            "python",
            "-m",
            "financeiq.core.container",
            "ready",
            check=False,
        )
        self.assertEqual(probe.returncode, 1)
        self.assertEqual(probe.stderr.strip(), "Container command failed.")
        self.compose("start", "postgres")
        self.wait_health("postgres", "healthy")
        self.wait_health("backend", "healthy")

        self.compose("down")
        self.replace_secret("migrator_password", "wrong-password-sentinel")
        failed = self.compose("up", "--wait", "--wait-timeout", "60", check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertNotEqual(self.required_state("migrate")["State"]["ExitCode"], 0)
        backend = self.state("backend")
        self.assertTrue(backend is None or not backend["State"]["Running"])
        self.compose("logs", "--no-color")
        # Repair the existing database from the current secret files, exactly
        # as documented; changing files or restarting alone does not rotate it.
        self.compose(
            "exec",
            "-T",
            "postgres",
            "bash",
            "/docker-entrypoint-initdb.d/10-financeiq.sh",
        )
        self.up()
        self.assertEqual(self.sql("SELECT value FROM public.compose_probe"), "17")
        self.compose("config")
        self.compose("logs", "--no-color")
        self.docker("history", "--no-trunc", f"{self.project}-backend:local")
        self.docker(
            "run",
            "--rm",
            "--entrypoint",
            "python",
            f"{self.project}-backend:local",
            "-c",
            "from pathlib import Path; "
            "assert not Path('/run/secrets/runtime_password').exists(); "
            "assert not Path('/run/secrets/auth_rate_limit_secret').exists(); "
            "assert not Path('/app/.env').exists(); assert not Path('/app/.secrets').exists()",
        )


if __name__ == "__main__":
    unittest.main()
