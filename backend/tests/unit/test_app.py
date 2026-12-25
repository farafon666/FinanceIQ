"""HTTP application behavior, runnable with unittest and later with pytest."""

import logging
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from financeiq.core.config import ConfigurationError
from financeiq.main import create_app


class ApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        clean_environment = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("FINANCEIQ_")
        }
        clean_environment["FINANCEIQ_DATABASE_URL"] = (
            "postgresql+asyncpg://test:unused@127.0.0.1:5432/financeiq_test"
        )
        clean_environment["FINANCEIQ_PUBLIC_ORIGIN"] = "https://financeiq.test"
        clean_environment["FINANCEIQ_AUTH_RATE_LIMIT_SECRET"] = "ab" * 32
        self.enterContext(patch.dict(os.environ, clean_environment, clear=True))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env_file = self.directory / ".env"

    def test_health_is_public_and_exact_in_every_environment(self) -> None:
        for app_env in ("development", "test", "production"):
            with self.subTest(app_env=app_env):
                os.environ["FINANCEIQ_APP_ENV"] = app_env
                app = create_app()
                self.assertFalse(app.debug)
                with TestClient(app) as client:
                    response = client.get("/api/v1/health")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "application/json")
                self.assertEqual(response.content, b'{"status":"ok"}')

    def test_health_requires_versioned_path_and_get_method(self) -> None:
        with TestClient(create_app()) as client:
            self.assertEqual(client.get("/health").status_code, 404)
            response = client.post("/api/v1/health")
            self.assertEqual(response.status_code, 405)
            self.assertEqual(response.headers["allow"], "GET")

    def test_development_and_test_expose_documented_health(self) -> None:
        for app_env in ("development", "test"):
            with self.subTest(app_env=app_env):
                os.environ["FINANCEIQ_APP_ENV"] = app_env
                with TestClient(create_app()) as client:
                    docs = client.get("/api/v1/docs")
                    response = client.get("/api/v1/openapi.json")
                self.assertEqual(docs.status_code, 200)
                self.assertIn("/api/v1/openapi.json", docs.text)
                self.assertEqual(response.status_code, 200)
                schema = response.json()
                self.assertEqual(
                    set(schema["paths"]),
                    {
                        "/api/v1/health",
                        "/api/v1/auth/register",
                        "/api/v1/auth/login",
                        "/api/v1/auth/me",
                        "/api/v1/auth/logout",
                        "/api/v1/accounts",
                        "/api/v1/accounts/{account_id}",
                        "/api/v1/accounts/{account_id}/archive",
                        "/api/v1/accounts/{account_id}/restore",
                        "/api/v1/accounts/{account_id}/balance/{balance_date}",
                        "/api/v1/accounts/{account_id}/balance-confirmations/{balance_date}",
                        "/api/v1/accounts/{account_id}/history-confirmations",
                        "/api/v1/accounts/{account_id}/history-confirmations/preview",
                        "/api/v1/accounts/{account_id}/history-confirmations/{confirmation_id}",
                        "/api/v1/accounts/{account_id}/history-confirmations/{confirmation_id}/revoke",
                        "/api/v1/categories",
                        "/api/v1/categories/{category_id}",
                        "/api/v1/categories/{category_id}/archive",
                        "/api/v1/categories/{category_id}/restore",
                        "/api/v1/categorization-rules",
                        "/api/v1/categorization-rules/priorities",
                        "/api/v1/categorization-rules/{rule_id}",
                        "/api/v1/transactions",
                        "/api/v1/transactions/{transaction_id}",
                        "/api/v1/transactions/{transaction_id}/category",
                        "/api/v1/transactions/{transaction_id}/kind",
                        "/api/v1/transactions/{transaction_id}/confirm-transfer",
                        "/api/v1/transactions/{transaction_id}/transfer-change/preview",
                        "/api/v1/transactions/{transaction_id}/transfer-change",
                        "/api/v1/transactions/{transaction_id}/refund-change/preview",
                        "/api/v1/transactions/{transaction_id}/refund-change",
                        "/api/v1/imports",
                        "/api/v1/imports/batches/{batch_id}/attempts",
                        "/api/v1/imports/attempts/{attempt_id}",
                        "/api/v1/imports/attempts/{attempt_id}/cancellation",
                        "/api/v1/imports/attempts/{attempt_id}/cancellation/preview",
                        "/api/v1/imports/attempts/{attempt_id}/confirm",
                        "/api/v1/imports/attempts/{attempt_id}/retry",
                        "/api/v1/imports/attempts/{attempt_id}/abandon",
                        "/api/v1/imports/attempts/{attempt_id}/preview",
                        "/api/v1/imports/attempts/{attempt_id}/preview/mappings",
                        "/api/v1/imports/attempts/{attempt_id}/preview/decisions",
                        "/api/v1/imports/attempts/{attempt_id}/preview/rows",
                        "/api/v1/imports/attempts/{attempt_id}/preview/matches/{group_id}",
                        "/api/v1/imports/attempts/{attempt_id}/preview/matches/{group_id}/{fact_id}/observations",
                    },
                )
                operation = schema["paths"]["/api/v1/health"]["get"]
                self.assertNotIn("security", operation)
                result = operation["responses"]["200"]["content"]["application/json"]
                model_name = result["schema"]["$ref"].rsplit("/", 1)[1]
                model = schema["components"]["schemas"][model_name]
                self.assertEqual(set(model["properties"]), {"status"})
                self.assertEqual(model["properties"]["status"]["const"], "ok")
                self.assertIn("status", model["required"])

    def test_transfer_change_openapi_describes_protected_operations(self) -> None:
        schema = create_app().openapi()
        for suffix, replace_fields, unlink_fields in (
            ("/preview", {"counterpart_transaction_id"}, set()),
            (
                "",
                {
                    "counterpart_transaction_id",
                    "request_id",
                    "preview_digest",
                    "own_accounts",
                },
                {"request_id", "preview_digest"},
            ),
        ):
            with self.subTest(suffix=suffix):
                path = "/api/v1/transactions/{transaction_id}/transfer-change" + suffix
                operation = schema["paths"][path]["post"]
                headers = {
                    parameter["name"]
                    for parameter in operation["parameters"]
                    if parameter["in"] == "header" and parameter["required"]
                }
                self.assertEqual(headers, {"Origin", "X-CSRF-Token"})
                self.assertIn("404", operation["responses"])
                self.assertIn("409", operation["responses"])
                request = operation["requestBody"]["content"]["application/json"]
                models = schema["components"]["schemas"]
                model = models[request["schema"]["$ref"].rsplit("/", 1)[1]]
                self.assertEqual(model["discriminator"]["propertyName"], "operation")
                cases = {
                    name: models[ref.rsplit("/", 1)[1]]
                    for name, ref in model["discriminator"]["mapping"].items()
                }
                self.assertEqual(set(cases), {"replace", "unlink"})
                self.assertEqual(
                    set(cases["replace"]["required"]), {"operation"} | replace_fields
                )
                self.assertEqual(
                    set(cases["unlink"]["required"]), {"operation"} | unlink_fields
                )

    def test_refund_change_openapi_describes_protected_operations(self) -> None:
        schema = create_app().openapi()
        models = schema["components"]["schemas"]
        for suffix in ("/preview", ""):
            with self.subTest(suffix=suffix):
                path = "/api/v1/transactions/{transaction_id}/refund-change" + suffix
                operation = schema["paths"][path]["post"]
                headers = {
                    parameter["name"]
                    for parameter in operation["parameters"]
                    if parameter["in"] == "header" and parameter["required"]
                }
                self.assertEqual(headers, {"Origin", "X-CSRF-Token"})
                request = operation["requestBody"]["content"]["application/json"]
                model = models[request["schema"]["$ref"].rsplit("/", 1)[1]]
                self.assertEqual(model["discriminator"]["propertyName"], "operation")
                cases = {
                    name: models[ref.rsplit("/", 1)[1]]
                    for name, ref in model["discriminator"]["mapping"].items()
                }
                shared = (
                    {"operation"}
                    if suffix
                    else {"operation", "request_id", "preview_digest"}
                )
                self.assertEqual(set(cases), {"link", "unlink", "confirm_unlinked"})
                self.assertEqual(
                    set(cases["link"]["required"]), shared | {"original_transaction_id"}
                )
                self.assertEqual(set(cases["unlink"]["required"]), shared)
                required = shared | {"category_id"}
                if not suffix:
                    required |= {"unlinked_refund", "unverified_limit"}
                self.assertEqual(set(cases["confirm_unlinked"]["required"]), required)

    def test_categories_openapi_describes_protected_writes(self) -> None:
        schema = create_app().openapi()
        collection = schema["paths"]["/api/v1/categories"]
        detail = schema["paths"]["/api/v1/categories/{category_id}"]
        self.assertEqual(set(collection), {"get", "post"})
        self.assertEqual(set(detail), {"get", "patch"})
        for operation, status, fields in (
            (collection["post"], "201", {"kind", "name"}),
            (detail["patch"], "200", {"name"}),
        ):
            self.assertIn("APIKeyCookie", operation["security"][0])
            headers = {
                parameter["name"]
                for parameter in operation["parameters"]
                if parameter["in"] == "header" and parameter["required"]
            }
            self.assertEqual(headers, {"Origin", "X-CSRF-Token"})
            body = operation["requestBody"]["content"]["application/json"]["schema"]
            model = schema["components"]["schemas"][body["$ref"].rsplit("/", 1)[1]]
            self.assertEqual(set(model["required"]), fields)
            self.assertFalse(model["additionalProperties"])
            self.assertIn(status, operation["responses"])
            self.assertIn("409", operation["responses"])
        self.assertIn("Location", collection["post"]["responses"]["201"]["headers"])
        kind = schema["components"]["schemas"]["CategoryCreateRequest"]["properties"][
            "kind"
        ]
        self.assertEqual(kind["enum"], ["income", "expense"])

    def test_category_lifecycle_openapi_describes_protected_bodyless_writes(
        self,
    ) -> None:
        paths = create_app().openapi()["paths"]
        for action in ("archive", "restore"):
            path = paths[f"/api/v1/categories/{{category_id}}/{action}"]
            self.assertEqual(set(path), {"post"})
            operation = path["post"]
            self.assertIn("APIKeyCookie", operation["security"][0])
            self.assertNotIn("requestBody", operation)
            required = {
                (parameter["in"], parameter["name"])
                for parameter in operation["parameters"]
                if parameter["required"]
            }
            self.assertEqual(
                required,
                {
                    ("path", "category_id"),
                    ("header", "Origin"),
                    ("header", "X-CSRF-Token"),
                },
            )
            responses = operation["responses"]
            expected_errors = {"401", "403", "404", "422", "500"}
            if action == "restore":
                expected_errors.add("409")
            self.assertEqual(set(responses) - {"200"}, expected_errors)
            self.assertEqual(
                responses["200"]["content"]["application/json"]["schema"]["$ref"],
                "#/components/schemas/CategoryResponse",
            )

    def test_categorization_rules_openapi_describes_protected_writes(self) -> None:
        schema = create_app().openapi()
        collection = schema["paths"]["/api/v1/categorization-rules"]
        priorities = schema["paths"]["/api/v1/categorization-rules/priorities"]
        detail = schema["paths"]["/api/v1/categorization-rules/{rule_id}"]
        self.assertEqual(set(collection), {"get", "post"})
        self.assertEqual(set(priorities), {"patch"})
        self.assertEqual(set(detail), {"get", "patch"})
        self.assertIn("APIKeyCookie", collection["get"]["security"][0])
        self.assertIn("APIKeyCookie", detail["get"]["security"][0])
        for operation, status, fields in (
            (collection["post"], "201", {"category_id", "pattern", "priority"}),
            (priorities["patch"], "200", {"items"}),
            (detail["patch"], "200", set()),
        ):
            self.assertIn("APIKeyCookie", operation["security"][0])
            headers = {
                parameter["name"]
                for parameter in operation["parameters"]
                if parameter["in"] == "header" and parameter["required"]
            }
            self.assertEqual(headers, {"Origin", "X-CSRF-Token"})
            body = operation["requestBody"]["content"]["application/json"]["schema"]
            model = schema["components"]["schemas"][body["$ref"].rsplit("/", 1)[1]]
            self.assertEqual(set(model.get("required", [])), fields)
            self.assertFalse(model["additionalProperties"])
            self.assertIn(status, operation["responses"])
            self.assertIn("409", operation["responses"])
        self.assertIn("Location", collection["post"]["responses"]["201"]["headers"])
        patch_model = schema["components"]["schemas"]["RulePatchRequest"]
        self.assertEqual(patch_model["minProperties"], 1)
        self.assertEqual(
            {name: field["type"] for name, field in patch_model["properties"].items()},
            {"category_id": "string", "pattern": "string", "is_active": "boolean"},
        )
        models = schema["components"]["schemas"]
        payload = models["RulePrioritiesRequest"]["properties"]["items"]
        self.assertEqual(payload["minItems"], 1)
        item_ref = payload["items"]["$ref"]
        self.assertTrue(item_ref.startswith("#/components/schemas/"))
        item = models[item_ref.rsplit("/", 1)[1]]
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(set(item["required"]), {"rule_id", "priority"})
        self.assertEqual(item["properties"]["rule_id"]["format"], "uuid")
        priority = item["properties"]["priority"]
        self.assertEqual(priority["type"], "integer")
        self.assertEqual((priority["minimum"], priority["maximum"]), (1, 2147483647))
        for operation in (collection["get"], priorities["patch"]):
            body = operation["responses"]["200"]["content"]["application/json"]
            self.assertEqual(
                body["schema"]["$ref"], "#/components/schemas/RuleListResponse"
            )

    def test_registration_openapi_uses_the_public_error_models(self) -> None:
        with TestClient(create_app()) as client:
            schema = client.get("/api/v1/openapi.json").json()
        operation = schema["paths"]["/api/v1/auth/register"]["post"]
        models = schema["components"]["schemas"]
        request = operation["requestBody"]["content"]["application/json"]["schema"]
        payload = models[request["$ref"].rsplit("/", 1)[1]]
        self.assertEqual(set(payload["required"]), {"email", "password", "timezone"})
        self.assertFalse(payload["additionalProperties"])
        self.assertTrue(payload["properties"]["password"]["writeOnly"])

        responses = operation["responses"]
        self.assertEqual(
            set(responses), {"201", "400", "403", "409", "415", "422", "429", "500"}
        )
        for status, model_name in (
            ("201", "UserProfile"),
            ("400", "ErrorResponse"),
            ("403", "ErrorResponse"),
            ("409", "ErrorResponse"),
            ("415", "ErrorResponse"),
            ("422", "ValidationErrorResponse"),
            ("429", "ErrorResponse"),
            ("500", "ErrorResponse"),
        ):
            actual = responses[status]["content"]["application/json"]["schema"]["$ref"]
            self.assertEqual(actual, f"#/components/schemas/{model_name}")

    def test_login_openapi_describes_empty_success_and_headers(self) -> None:
        with TestClient(create_app()) as client:
            schema = client.get("/api/v1/openapi.json").json()
        operation = schema["paths"]["/api/v1/auth/login"]["post"]
        models = schema["components"]["schemas"]
        request = operation["requestBody"]["content"]["application/json"]["schema"]
        payload = models[request["$ref"].rsplit("/", 1)[1]]
        self.assertEqual(set(payload["required"]), {"email", "password"})
        self.assertFalse(payload["additionalProperties"])
        self.assertTrue(payload["properties"]["password"]["writeOnly"])

        responses = operation["responses"]
        self.assertEqual(
            set(responses), {"204", "400", "401", "403", "415", "422", "429", "500"}
        )
        self.assertNotIn("content", responses["204"])
        self.assertIn("Set-Cookie", responses["204"]["headers"])
        for status in ("400", "401", "403", "415", "422", "429", "500"):
            with self.subTest(status=status):
                model_name = (
                    "ValidationErrorResponse" if status == "422" else "ErrorResponse"
                )
                actual = responses[status]["content"]["application/json"]["schema"][
                    "$ref"
                ]
                self.assertEqual(actual, f"#/components/schemas/{model_name}")
        self.assertEqual(
            responses["429"]["headers"]["Retry-After"]["schema"]["type"], "integer"
        )

    def test_production_does_not_expose_documentation(self) -> None:
        os.environ["FINANCEIQ_APP_ENV"] = "production"
        with TestClient(create_app()) as client:
            for path in ("/api/v1/docs", "/api/v1/openapi.json"):
                with self.subTest(path=path):
                    self.assertEqual(client.get(path).status_code, 404)

    def test_production_requires_explicit_auth_configuration(self) -> None:
        os.environ["FINANCEIQ_APP_ENV"] = "production"
        for field in ("FINANCEIQ_PUBLIC_ORIGIN", "FINANCEIQ_AUTH_RATE_LIMIT_SECRET"):
            with self.subTest(field=field), patch.dict(os.environ):
                del os.environ[field]
                with self.assertRaisesRegex(ConfigurationError, field):
                    create_app()

    def test_unused_documentation_routes_are_absent_in_every_environment(self) -> None:
        for app_env in ("development", "test", "production"):
            os.environ["FINANCEIQ_APP_ENV"] = app_env
            with TestClient(create_app()) as client:
                for path in (
                    "/docs",
                    "/redoc",
                    "/openapi.json",
                    "/docs/oauth2-redirect",
                    "/api/v1/redoc",
                    "/api/v1/docs/oauth2-redirect",
                ):
                    with self.subTest(app_env=app_env, path=path):
                        self.assertEqual(client.get(path).status_code, 404)

    def test_explicit_file_and_process_environment_configure_application(self) -> None:
        self.env_file.write_text(
            "FINANCEIQ_APP_ENV=production\nFINANCEIQ_LOG_LEVEL=WARNING\n",
            encoding="utf-8",
        )
        from_file = create_app(env_file=self.env_file)
        self.assertEqual(from_file.state.settings.log_level, "WARNING")
        with TestClient(from_file) as client:
            self.assertEqual(client.get("/api/v1/docs").status_code, 404)

        os.environ["FINANCEIQ_APP_ENV"] = "test"
        overridden = create_app(env_file=self.env_file)
        self.assertEqual(overridden.state.settings.app_env, "test")
        with TestClient(overridden) as client:
            self.assertEqual(client.get("/api/v1/docs").status_code, 200)

    def test_factory_does_not_discover_environment_files(self) -> None:
        self.env_file.write_text("FINANCEIQ_APP_ENV=production\n", encoding="utf-8")
        with chdir(self.directory), TestClient(create_app()) as client:
            self.assertEqual(client.get("/api/v1/docs").status_code, 200)

    def test_invalid_configuration_fails_without_exposing_values(self) -> None:
        os.environ["FINANCEIQ_APP_ENV"] = "secret-sentinel"
        with self.assertRaises(ConfigurationError) as caught:
            create_app()
        self.assertNotIn(
            "secret-sentinel", "".join(traceback.format_exception(caught.exception))
        )
        self.assertIn("FINANCEIQ_APP_ENV", str(caught.exception))

    def test_missing_explicit_file_prevents_application_creation(self) -> None:
        with self.assertRaises(ConfigurationError):
            create_app(env_file=self.env_file)

    def test_applications_keep_independent_configuration_snapshots(self) -> None:
        first = create_app()
        os.environ["FINANCEIQ_APP_ENV"] = "production"
        second = create_app()
        self.assertIsNot(first, second)
        self.assertIsNot(first.state.settings, second.state.settings)
        self.assertEqual(first.state.settings.app_env, "development")
        self.assertEqual(second.state.settings.app_env, "production")
        with TestClient(first) as client:
            self.assertEqual(client.get("/api/v1/docs").status_code, 200)
        with TestClient(second) as client:
            self.assertEqual(client.get("/api/v1/docs").status_code, 404)

    def test_factory_preserves_environment_and_logging(self) -> None:
        self.env_file.write_text("FINANCEIQ_LOG_LEVEL=DEBUG\n", encoding="utf-8")
        logger = logging.getLogger()
        logging_before = (logger.level, list(logger.handlers))
        environment_before = dict(os.environ)
        create_app(env_file=self.env_file)
        self.assertEqual(dict(os.environ), environment_before)
        self.assertEqual((logger.level, list(logger.handlers)), logging_before)

    def test_import_does_not_load_settings_create_app_or_start_server(self) -> None:
        os.environ["FINANCEIQ_APP_ENV"] = "secret-sentinel"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from unittest.mock import patch\n"
                "with (\n"
                "    patch('financeiq.core.config.load_settings', "
                "side_effect=AssertionError('Settings loaded during import')),\n"
                "    patch('fastapi.FastAPI', "
                "side_effect=AssertionError('Application created during import')),\n"
                "    patch('uvicorn.run', "
                "side_effect=AssertionError('Server started during import')),\n"
                "    patch('sqlalchemy.ext.asyncio.create_async_engine', "
                "side_effect=AssertionError('Engine created during import')),\n"
                "):\n"
                "    import financeiq.main\n",
            ],
            cwd=self.directory,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
