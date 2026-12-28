import io
import pathlib
import runpy
import unittest
from unittest.mock import patch


class RollyPayRequestTests(unittest.TestCase):
    def setUp(self):
        path = pathlib.Path(__file__).resolve().parents[1] / "server" / "topvpn-account-api"
        namespace = runpy.run_path(str(path))
        self.request = namespace["rollypay_request"]
        self.request.__globals__["ROLLYPAY_API_KEY"] = "test-key"
        self.request.__globals__["ROLLYPAY_TERMINAL_ID"] = "test-terminal"

    def test_idempotency_key_and_unique_nonce_are_sent(self):
        requests = []

        def fake_open(request, timeout):
            requests.append(request)
            return io.BytesIO(b'{"status":"created"}')

        with patch("urllib.request.urlopen", side_effect=fake_open):
            self.request("POST", "subscriptions", {}, idempotency_key="same-key")
            self.request("POST", "subscriptions", {}, idempotency_key="same-key")
        self.assertEqual(requests[0].get_header("Idempotency-key"), "same-key")
        self.assertEqual(requests[1].get_header("Idempotency-key"), "same-key")
        self.assertNotEqual(requests[0].get_header("X-nonce"), requests[1].get_header("X-nonce"))

    def test_invalid_key_fails_before_network_call(self):
        for key in ("", "x" * 129, 42):
            with self.subTest(key=key), patch("urllib.request.urlopen") as urlopen:
                with self.assertRaises(ValueError):
                    self.request("POST", "subscriptions", {}, idempotency_key=key)
                urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
