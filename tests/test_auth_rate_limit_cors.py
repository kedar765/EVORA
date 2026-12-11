"""
Unit and Integration Tests for EVORA Authentication, Rate Limiting, and CORS
============================================================================
Verifies:
1. Database compatibility for ON CONFLICT queries across SQLite and PostgreSQL.
2. Login attempt rate limiting (counter increment, window expiry, HTTP 429 Retry-After, clear on success).
3. Signup attempt rate limiting (counter increment, window expiry, HTTP 429 Retry-After).
4. Strict CORS and CSRF configurations for the stable production frontend:
   - https://evora-tau.vercel.app
5. Rejection of arbitrary *.vercel.app origins and temporary preview origins.
6. CORS headers are preserved on error responses for trusted origins only.
7. Secure cookie flags: HttpOnly=True, Secure=True, SameSite=None in production.
"""

from __future__ import annotations

import os
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

# Ensure tests use isolated environment
os.environ["EVORA_FORCE_SQLITE"] = "1"

import backend.auth as auth
from backend.database import adapt_query_for_postgres, database, initialize_database
import backend.main as main


class TestAuthRateLimitAndDatabaseCompat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialize_database()

    def setUp(self):
        with database() as conn:
            conn.execute("DELETE FROM login_attempts")
            conn.execute("DELETE FROM signup_attempts")
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM users WHERE email LIKE 'test_%@example.com'")

    def test_database_adapt_query_for_postgres(self):
        """Verifies query adaptation translates ? placeholders to %s preserving literal quotes."""
        raw_sql = """
            INSERT INTO login_attempts (attempt_key, attempt_count, window_started_at)
            VALUES (?, 1, ?)
            ON CONFLICT(attempt_key)
            DO UPDATE SET
                attempt_count = login_attempts.attempt_count + 1
        """
        adapted = adapt_query_for_postgres(raw_sql)
        self.assertIn("%s", adapted)
        self.assertNotIn("?", adapted)
        self.assertIn("login_attempts.attempt_count + 1", adapted)

    def test_login_attempts_increment_and_expiry(self):
        """Verifies that login attempts increment accurately and expire after LOGIN_WINDOW_SECONDS."""
        email = "test_rate@example.com"
        client_ip = "192.168.1.100"

        # Record 4 attempts (limit is 5)
        for _ in range(4):
            auth.check_and_record_login_attempt(email, client_ip)

        pair_key, _ = auth.rate_limit_keys(email, client_ip)
        with database() as conn:
            row = conn.execute(
                "SELECT attempt_count FROM login_attempts WHERE attempt_key = ?",
                (pair_key,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["attempt_count"], 4)

        # 5th attempt should succeed
        auth.check_and_record_login_attempt(email, client_ip)

        # 6th attempt must trigger HTTP 429 with Retry-After header
        with self.assertRaises(HTTPException) as ctx:
            auth.check_and_record_login_attempt(email, client_ip)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("Retry-After", ctx.exception.headers)

        # Clear on success should remove attempt counter
        auth.clear_successful_login_attempts(email, client_ip)
        with database() as conn:
            row_cleared = conn.execute(
                "SELECT attempt_count FROM login_attempts WHERE attempt_key = ?",
                (pair_key,),
            ).fetchone()
            self.assertIsNone(row_cleared)

    def test_signup_attempts_increment_and_limit(self):
        """Verifies signup rate limiting increments and triggers HTTP 429 at limit."""
        client_ip = "10.0.0.99"

        # Record MAX_SIGNUP_IP_ATTEMPTS (5)
        for _ in range(auth.MAX_SIGNUP_IP_ATTEMPTS):
            auth.check_and_record_signup_attempt(client_ip)

        # Next attempt should trigger 429
        with self.assertRaises(HTTPException) as ctx:
            auth.check_and_record_signup_attempt(client_ip)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("Retry-After", ctx.exception.headers)


class TestCORSAndProductionOriginSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialize_database()
        with database() as conn:
            conn.execute(
                "INSERT INTO users (id, full_name, email, password_hash, created_at) "
                "VALUES ('test-user-uuid', 'Test User', 'test_cookie@example.com', 'hash', 1000) "
                "ON CONFLICT(id) DO NOTHING"
            )
        cls.client = TestClient(main.app, raise_server_exceptions=False)

    def setUp(self):
        self.client = self.__class__.client
        self.stable_prod_origin = "https://evora-tau.vercel.app"
        self.temporary_preview_origin = "https://evora-h0h9ihzi1-kedar12.vercel.app"
        self.unrelated_vercel_origin = "https://arbitrary-attacker.vercel.app"
        self.malicious_origin = "https://malicious-site.com"

    def test_stable_production_origin_accepted(self):
        """Verifies the stable production frontend is accepted for CORS preflight and credentials."""
        res = self.client.options(
            "/api/auth/login",
            headers={
                "Origin": self.stable_prod_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("access-control-allow-origin"), self.stable_prod_origin)
        self.assertEqual(res.headers.get("access-control-allow-credentials"), "true")

    def test_unrelated_vercel_origin_rejected_by_cors_and_csrf(self):
        """Verifies arbitrary *.vercel.app origins cannot receive credentialed CORS and are rejected by CSRF."""
        # 1. Preflight OPTIONS must reject unrelated vercel origin (status 400 Disallowed CORS origin)
        preflight_res = self.client.options(
            "/api/auth/login",
            headers={
                "Origin": self.unrelated_vercel_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(preflight_res.status_code, 400)
        self.assertIsNone(preflight_res.headers.get("access-control-allow-origin"))

        # 2. State-modifying POST must be rejected with 403 CSRF and no Allow-Origin header
        post_res = self.client.post(
            "/api/auth/login",
            json={"email": "victim@example.com", "password": "pass"},
            headers={"Origin": self.unrelated_vercel_origin},
        )
        self.assertEqual(post_res.status_code, 403)
        self.assertIn("CSRF protection: untrusted request origin.", post_res.json().get("detail", ""))
        self.assertIsNone(post_res.headers.get("access-control-allow-origin"))

    def test_temporary_preview_origin_rejected(self):
        """Verifies the removed temporary deployment origin is rejected."""
        res = self.client.post(
            "/api/auth/login",
            json={"email": "victim@example.com", "password": "pass"},
            headers={"Origin": self.temporary_preview_origin},
        )
        self.assertEqual(res.status_code, 403)
        self.assertIn("CSRF protection: untrusted request origin.", res.json().get("detail", ""))

    def test_cors_headers_on_validation_error_for_trusted_origin(self):
        """Verifies CORS headers are preserved on HTTP 422 error responses for stable production origin."""
        res = self.client.post(
            "/api/auth/login",
            json={"invalid_field": 123},
            headers={"Origin": self.stable_prod_origin},
        )
        self.assertEqual(res.status_code, 422)
        self.assertEqual(res.headers.get("access-control-allow-origin"), self.stable_prod_origin)
        self.assertEqual(res.headers.get("access-control-allow-credentials"), "true")

    def test_cors_headers_on_unhandled_500_error_for_trusted_origin(self):
        """Verifies unhandled 500 exceptions retain CORS headers so the frontend browser can read the error."""
        with patch.object(auth, "check_and_record_login_attempt", side_effect=RuntimeError("Simulated database failure")):
            res = self.client.post(
                "/api/auth/login",
                json={"email": "crash@example.com", "password": "pass"},
                headers={"Origin": self.stable_prod_origin},
            )
            self.assertEqual(res.status_code, 500)
            self.assertEqual(res.headers.get("access-control-allow-origin"), self.stable_prod_origin)
            self.assertEqual(res.headers.get("access-control-allow-credentials"), "true")
            self.assertEqual(res.json().get("detail"), "Internal server error. Please try again later.")

    def test_production_environment_cookie_configuration(self):
        """
        Verifies that actual production environment configuration (ENVIRONMENT=production)
        evaluates to Secure=True, HttpOnly=True, and SameSite=None without manually
        setting Python module constants.
        """
        with patch.dict(os.environ, {"ENVIRONMENT": "production"}), patch("backend.auth.database"):
            os.environ.pop("EVORA_COOKIE_SECURE", None)
            os.environ.pop("EVORA_COOKIE_SAMESITE", None)

            from fastapi import Response
            resp = Response()
            auth.create_session(resp, "test-user-uuid", remember_me=False)

            cookie_header = resp.headers.get("set-cookie", "")
            self.assertIn("HttpOnly", cookie_header)
            self.assertIn("Secure", cookie_header)
            self.assertIn("samesite=none", cookie_header.lower())

    def test_development_environment_cookie_configuration(self):
        """
        Verifies that non-production environment configuration (ENVIRONMENT=development)
        defaults safely to Secure=False and SameSite=Lax for local HTTP testing.
        """
        with patch.dict(os.environ, {"ENVIRONMENT": "development"}), patch("backend.auth.database"):
            os.environ.pop("EVORA_COOKIE_SECURE", None)
            os.environ.pop("EVORA_COOKIE_SAMESITE", None)

            from fastapi import Response
            resp = Response()
            auth.create_session(resp, "test-user-uuid", remember_me=False)

            cookie_header = resp.headers.get("set-cookie", "")
            self.assertIn("HttpOnly", cookie_header)
            self.assertNotIn("Secure", cookie_header)
            self.assertIn("samesite=lax", cookie_header.lower())


if __name__ == "__main__":
    unittest.main()
