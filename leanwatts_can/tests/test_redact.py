"""Redaction of secrets from logs and bundles. Operator names, serials and work orders stay."""
import unittest

from leanwatts_can import redact

KEY = "lw_live_looking_test_key_9f8e7d6c5b4a"


class RedactTests(unittest.TestCase):
    def tearDown(self):
        redact.clear_secrets()

    def test_known_key_removed_everywhere(self):
        out = redact.redact(f"url=https://x/?k={KEY} and again {KEY}.", secrets=(KEY,))
        self.assertNotIn(KEY, out)
        redact.register_secret(KEY)
        self.assertNotIn(KEY, redact.redact("key " + KEY))

    def test_headers(self):
        for text in (f"X-API-Key: {KEY}", "x-api-key=abc123", "Authorization: Bearer abcdefgh12345678",
                     "authorization: Basic dXNlcjpwYXNz", "'X-Poll-Secret': 'zzzz'"):
            out = redact.redact(text)
            self.assertIn(redact.MASK, out, text)
        self.assertNotIn("abcdefgh12345678", redact.redact("Authorization: Bearer abcdefgh12345678"))
        self.assertTrue(redact.redact("Authorization: Bearer abcdefgh12345678").startswith("Authorization: Bearer "))
        self.assertNotIn("dXNlcjpwYXNz", redact.redact("Authorization: Basic dXNlcjpwYXNz"))

    def test_password_fields(self):
        self.assertEqual(redact.redact('{"employee_id": "LW-1", "password": "hunter two"}'),
                         '{"employee_id": "LW-1", "password": "***"}')
        self.assertNotIn("s3cret", redact.redact("password=s3cret&user=asha"))
        self.assertIn("user=asha", redact.redact("password=s3cret&user=asha"))
        self.assertNotIn("p@ss", redact.redact("Password: p@ss word"))
        self.assertNotIn("tok123", redact.redact("refresh_token: tok123"))

    def test_long_tokens(self):
        token = "A1b2C3d4" * 6
        self.assertNotIn(token, redact.redact("seen " + token + " here"))
        self.assertNotIn("ghp_abcdefghijklmnop", redact.redact("ghp_abcdefghijklmnop"))
        self.assertNotIn("PRIVATE", redact.redact("-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----"))

    def test_kept(self):
        text = ("Operator Asha Rao started WO-S00479 serial AKASA-2611-0042 oem 41 at 12:03:11 "
                "session 3f2b8c1e-9a4d-4e0b-8f7a-1c2d3e4f5a6b attempt 2026-12-17T10:11:12Z")
        self.assertEqual(redact.redact(text), text)

    def test_long_words_and_paths_kept(self):
        text = "C:/Users/bench/leanwatts_station_data/pdi/pdi.sqlite internationalizationinternationalization"
        self.assertEqual(redact.redact(text), text)

    def test_nested_object(self):
        out = redact.redact_obj({"password": "x", "list": [{"api_key": "k"}, f"A {KEY}"], "n": 3}, (KEY,))
        self.assertEqual(out["password"], redact.MASK)
        self.assertEqual(out["list"][0]["api_key"], redact.MASK)
        self.assertNotIn(KEY, out["list"][1])
        self.assertEqual(out["n"], 3)

    def test_never_raises_on_odd_input(self):
        self.assertEqual(redact.redact(None), "None")
        self.assertEqual(redact.redact(""), "")


if __name__ == "__main__":
    unittest.main()
