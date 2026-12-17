import unittest

from nightshift.relay import RelayError, RelayRules


class RelayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = RelayRules(upstream="http://127.0.0.1:18078/v1", allowed_models=("bifrost",))

    def test_allowed(self) -> None:
        self.assertEqual(self.rules.validate("GET", "/v1/models", b""), {})
        payload = self.rules.validate("POST", "/v1/chat/completions",
                                      b'{"model": "bifrost", "max_tokens": 8, "messages":[{"role":"user","content":"hi"}]}')
        self.assertEqual(payload["model"], "bifrost")

    def test_denied(self) -> None:
        cases = [
            ('POST','/v1/models',b'{}'), ('GET','/v1/chat/completions',b''),
            ('POST','/v1/chat/completions',b'{"model":"bifrost"}'),
            ('POST','/v1/chat/completions',b'{"model":"bifrost","max_tokens":-1}'),
            ('POST','/v1/chat/completions',b'{"model":"bifrost","max_tokens":true}'),
            ("DELETE", "/v1/models", b""),
            ("GET", "/v1/admin/config", b""),
            ("POST", "/v1/chat/completions", b'{"model": "gpt-4"}'),
            ("POST", "/v1/chat/completions", b'{"model": "bifrost", "max_tokens": 99999}'),
            ("POST", "/v1/chat/completions", b'{"model": "bifrost", "max_tokens": 8, "model": "bifrost"}'),
            ("POST", "/v1/chat/completions", b'{"model": "bifrost", "max_tokens": 8, "messages": "hi"}'),
            ("POST", "/v1/chat/completions", b'{"model": "bifrost", "max_tokens": 8, "messages": [], "store": true}'),
            ("POST", "/v1/chat/completions", b'{"model": "bifrost", "max_tokens": 8, "n": 2}'),
            ("POST", "/v1/chat/completions", b'{"model": "bifrost", "max_tokens": 8, "stream": "yes"}'),
            ("GET", "/v1/models", b'{}'),
            ("POST", "/v1/chat/completions", b''),
        ]
        for method, path, body in cases:
            with self.assertRaises(RelayError):
                self.rules.validate(method, path, body)


if __name__ == "__main__":
    unittest.main()
