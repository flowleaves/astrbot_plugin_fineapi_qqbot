import asyncio
import base64
import hmac
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

try:
    from fineapi_core.client import NewAPIClient, NewAPIError
except ModuleNotFoundError:  # aiohttp 未安装时跳过
    NewAPIClient = None
    NewAPIError = None


class FakeResponse:
    def __init__(self, status, body, content_type="application/json"):
        self.status = status
        self._body = body
        self.headers = {"Content-Type": content_type}

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSession:
    closed = False

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        return self.responses.pop(0)

    async def close(self):
        self.closed = True


@unittest.skipUnless(NewAPIClient, "aiohttp is not installed")
class ClientTest(unittest.IsolatedAsyncioTestCase):
    def make_client(self, responses):
        client = NewAPIClient("https://xingya.site", "pat", timeout_seconds=3)
        client._session = FakeSession(responses)
        return client

    async def test_get_user(self):
        client = self.make_client(
            [FakeResponse(200, '{"success":true,"data":{"id":123,"username":"alice"}}')]
        )
        user = await client.get_user(123)
        self.assertEqual(user["username"], "alice")

    async def test_success_false(self):
        client = self.make_client(
            [FakeResponse(200, '{"success":false,"message":"User does not exist"}')]
        )
        with self.assertRaises(NewAPIError) as ctx:
            await client.get_user(123)
        self.assertIn("User does not exist", ctx.exception.message)

    async def test_unauthorized(self):
        client = self.make_client(
            [FakeResponse(401, '{"success":false,"message":"unauthorized"}')]
        )
        with self.assertRaises(NewAPIError) as ctx:
            await client.get_user(123)
        self.assertIn("访问令牌", ctx.exception.message)

    async def test_non_json(self):
        client = self.make_client(
            [FakeResponse(403, "<html>blocked</html>", "text/html")]
        )
        with self.assertRaises(NewAPIError) as ctx:
            await client.get_user(123)
        self.assertIn("非 JSON", ctx.exception.message)

    async def test_add_quota_payload(self):
        session = FakeSession([FakeResponse(200, '{"success":true,"message":""}')])
        client = NewAPIClient("https://xingya.site", "pat")
        client._session = session
        await client.add_quota(123, 500000)

        method, url, kwargs = session.requests[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/api/user/manage"))
        self.assertEqual(
            kwargs["json"],
            {"id": 123, "action": "add_quota", "mode": "add", "value": 500000},
        )
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer pat")

    async def test_server_error_no_retry(self):
        client = self.make_client(
            [FakeResponse(500, '{"success":false,"message":"boom"}')]
        )
        with self.assertRaises(NewAPIError):
            await client.add_quota(123, 500000)

    async def test_checkin_encrypts_binding_with_separate_credentials(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        secret = "ab" * 32
        client = NewAPIClient(
            "https://xingya.site", "admin-token", admin_user_id=7,
            direct_checkin_secret=secret,
        )
        session = FakeSession([
            FakeResponse(200, '{"success":true,"data":{"already_claimed":false,"quota_awarded":10000}}'),
            FakeResponse(200, '{"success":true,"data":{"already_claimed":true,"quota_awarded":10000}}'),
        ])
        client._session = session
        with patch("fineapi_core.client.time.time", return_value=1795760000):
            self.assertEqual(await client.claim_checkin(123, "Alice 测试"), (False, 10000))
            self.assertEqual(await client.claim_checkin(123, "Alice 测试"), (True, 10000))

        checkin_path = "/api/xingya/checkin/qq-bot-claim"
        key = hmac.digest(bytes.fromhex(secret), b"xingya:qq-checkin:aes-gcm:v1", "sha256")
        nonces = []
        for method, url, options in session.requests:
            self.assertEqual((method, url), ("POST", "https://xingya.site" + checkin_path))
            self.assertNotIn("Authorization", options["headers"])
            self.assertNotIn("New-Api-User", options["headers"])
            self.assertFalse(options["allow_redirects"])
            self.assertEqual(set(options["json"]), {"envelope"})
            packet = base64.urlsafe_b64decode(options["json"]["envelope"] + "===")
            nonce, ciphertext = packet[:12], packet[12:]
            nonces.append(nonce)
            actual = AESGCM(key).decrypt(nonce, ciphertext, ("POST " + checkin_path).encode())
            self.assertEqual(json.loads(actual), {"user_id": 123, "username": "Alice 测试", "issued_at": 1795760000})
        self.assertNotEqual(*nonces)

    async def test_checkin_refuses_http_and_does_not_retry_unknown_result(self):
        secret = "ab" * 32
        client = NewAPIClient("http://xingya.site", "", direct_checkin_secret=secret)
        with self.assertRaises(NewAPIError):
            await client.claim_checkin(123, "Alice")
        client = NewAPIClient("https://xingya.site", "", direct_checkin_secret=secret)
        session = FakeSession([FakeResponse(503, '{"success":false}')])
        client._session = session
        with self.assertRaises(NewAPIError):
            await client.claim_checkin(123, "Alice")
        self.assertEqual(len(session.requests), 1)


if __name__ == "__main__":
    unittest.main()
