"""The shipped roots load, are the expected authorities, and alone are enough to verify GitHub and Ops."""
import hashlib, os, re, socket, ssl, unittest

from leanwatts_can import tls

EXPECTED = {  # SHA-256 of the public root certificates
    "USERTrust ECC": "4FF460D54B9C86DABFBCFC5712E0400D2BED3FBC4D4FBDAA86E06ADCD2A9AD7A",
    "USERTrust RSA": "E793C9B02FD8AA13E21C31228ACCB08119643B749C898964B1746D46C3D4CBD2",
    "ISRG X1": "96BCEC06264976F37460779ACF28C5A7CFE8A3C0AAE11A8FFCEE05C0BDDF08C6",
    "ISRG X2": "69729B8E15A86EFC177A57AFB7171DFC64ADD28C2FCA8CF1507E34453CCB1470",
}


class TlsRoots(unittest.TestCase):
    def test_bundle_has_exactly_the_expected_public_roots(self):
        pem = tls.ROOTS.read_text()
        got = {hashlib.sha256(ssl.PEM_cert_to_DER_cert(b)).hexdigest().upper()
               for b in re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", pem, re.S)}
        self.assertEqual(got, set(EXPECTED.values()))
        self.assertNotIn("PRIVATE KEY", pem)

    def test_context_verifies_certificates_and_hostnames(self):
        ctx = tls.context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    @unittest.skipUnless(os.environ.get("LW_ONLINE_TESTS"), "set LW_ONLINE_TESTS=1 to reach GitHub and Ops")
    def test_bundled_roots_alone_verify_github_and_ops(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # NO system store: only our four roots
        ctx.verify_mode, ctx.check_hostname = ssl.CERT_REQUIRED, True
        ctx.load_verify_locations(cafile=str(tls.ROOTS))
        for host in ("api.github.com", "github.com", "release-assets.githubusercontent.com", "ops.leanwatts.com"):
            with socket.create_connection((host, 443), timeout=10) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
                self.assertTrue(s.getpeercert(), host)


if __name__ == "__main__":
    unittest.main()
