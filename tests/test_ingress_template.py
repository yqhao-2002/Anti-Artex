import tempfile
import unittest
from pathlib import Path

from anti_artex.ingress_template import render
from anti_artex.site_bundle import build_bundle


class IngressTemplateTests(unittest.TestCase):
    def test_template_is_bundle_driven_and_has_decoy_only_rate_key(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "bundle"
            root = Path(__file__).resolve().parents[1]
            build_bundle(root / "examples/lanport/site.json", bundle)
            conf = render(
                bundle, "http://127.0.0.1:18765",
                "http://127.0.0.1:18768", decoy_rate=2, decoy_burst=3,
            )
            self.assertIn("/api/v1/internal/exports 1;", conf)
            self.assertIn("0 http://aa_origin;", conf)
            self.assertIn("1 http://aa_gateway;", conf)
            self.assertIn("0 \"\";", conf)
            self.assertIn("1 $binary_remote_addr;", conf)
            self.assertIn("limit_req_status 429;", conf)
            self.assertIn("rate=2r/s", conf)
            self.assertIn("proxy_pass $aa_backend;", conf)
            self.assertIn("proxy_next_upstream off;", conf)

    def test_unsafe_upstreams_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "bundle"
            root = Path(__file__).resolve().parents[1]
            build_bundle(root / "examples/lanport/site.json", bundle)
            for origin in (
                "http://user:pass@example.test",
                "http://example.test/path",
                "http://example.test\nserver {",
            ):
                with self.subTest(origin=origin), self.assertRaises(ValueError):
                    render(bundle, origin, "http://127.0.0.1:18768")
            with self.assertRaises(ValueError):
                render(bundle, "http://127.0.0.1:18765",
                       "https://example.test")


if __name__ == "__main__":
    unittest.main()
