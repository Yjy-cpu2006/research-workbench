"""R3：联系邮箱统一环境变量入口的单测（不落盘、不进日志）。"""
import os
import unittest
from unittest import mock

import harvest_http
import harvest_sources


class TestContactEmail(unittest.TestCase):
    def setUp(self):
        self._keys = ("WORKBENCH_CONTACT_EMAIL", "OPENALEX_MAILTO", "UNPAYWALL_EMAIL")
        self._old = {k: os.environ.pop(k, None) for k in self._keys}
        # 隔离本机用户级环境变量，单测不受宿主注册表状态影响
        self._reg = mock.patch.object(harvest_http, "_registry_contact_email", return_value="")
        self._reg.start()

    def tearDown(self):
        self._reg.stop()
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_placeholder_when_unset(self):
        self.assertFalse(harvest_http.has_real_contact_email())
        self.assertTrue(harvest_http._contact_email().endswith("@example.com"))

    def test_env_var_is_used_and_not_placeholder(self):
        os.environ["WORKBENCH_CONTACT_EMAIL"] = "researcher@university.edu"
        self.assertEqual(harvest_http._contact_email(), "researcher@university.edu")
        self.assertTrue(harvest_http.has_real_contact_email())
        self.assertIn("researcher@university.edu", harvest_http._ua())

    def test_placeholder_values_are_rejected(self):
        os.environ["WORKBENCH_CONTACT_EMAIL"] = "someone@example.com"
        os.environ["OPENALEX_MAILTO"] = "me@lab.org"
        self.assertEqual(harvest_http._contact_email(), "me@lab.org")

    def test_unpaywall_skips_without_real_email(self):
        with mock.patch.object(harvest_sources, "_get") as get:
            self.assertEqual(harvest_sources.unpaywall_pdf_urls("10.1000/x"), [])
            get.assert_not_called()

    def test_unpaywall_uses_env_email(self):
        os.environ["WORKBENCH_CONTACT_EMAIL"] = "me@lab.edu"
        with mock.patch.object(harvest_sources, "_get", return_value=b'{"oa_locations": [{"url_for_pdf": "https://x/a.pdf"}]}') as get:
            out = harvest_sources.unpaywall_pdf_urls("10.1000/envtest")
        self.assertEqual(out, ["https://x/a.pdf"])
        self.assertIn("me%40lab.edu", get.call_args[0][0])

    def test_user_registry_fallback_when_process_env_unset(self):
        self._reg.stop()
        with mock.patch.object(harvest_http, "_registry_contact_email",
                               return_value="reg@lab.edu"):
            self.assertEqual(harvest_http._contact_email(), "reg@lab.edu")
            self.assertTrue(harvest_http.has_real_contact_email())
        self._reg = mock.patch.object(harvest_http, "_registry_contact_email", return_value="")
        self._reg.start()


if __name__ == "__main__":
    unittest.main()
