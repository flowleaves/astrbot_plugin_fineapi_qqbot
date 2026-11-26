import asyncio
import hmac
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

    async def test_bot_checkin_uses_dedicated_key_and_no_admin_credentials(self):
        secret = "ab" * 32
        binding_id = "12" * 16
        client = NewAPIClient(
            "https://xingya.site", "management-pat", admin_user_id=7, checkin_secret=secret
        )
        session = FakeSession([
            FakeResponse(200, '{"success":true,"data":{"already_claimed":false,"quota_awarded":10000}}')
        ])
        client._session = session
        self.assertEqual(await client.claim_checkin(binding_id), (False, 10000))
        method, url, kwargs = session.requests[0]
        self.assertEqual((method, url), ("POST", "https://xingya.site/api/xingya/checkin/bot-claim"))
        self.assertEqual(kwargs["json"], {"binding_id": binding_id})
        expected_key = hmac.digest(bytes.fromhex(secret), b"xingya-checkin-bot:claim:v1", "sha256").hex()
        self.assertEqual(kwargs["headers"]["X-Xingya-Checkin-Key"], expected_key)
        self.assertNotIn("Authorization", kwargs["headers"])
        self.assertNotIn("New-Api-User", kwargs["headers"])
        self.assertFalse(kwargs["allow_redirects"])
        with patch("fineapi_core.client.time.time", return_value=1795759400):
            self.assertEqual(
                client.checkin_authorization_url(123, binding_id),
                "https://xingya.site/checkin#qq-checkin="
                + binding_id + ".1795760000.2d32acf7af860cf11781053b90fd2d4db385af5fff6c2a66ac653ddbf878f909",
            )


if __name__ == "__main__":
    unittest.main()
