"""singbox-rules 构建脚本单元测试（不依赖网络）。"""

import os
import sys
import json
import tempfile
import unittest
from collections import defaultdict

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(BASE_DIR, "scripts")
sys.path.insert(0, SCRIPTS_DIR)

from build_rules import (
    parse_clash_payload,
    parse_surge,
    build_blacklist,
    filter_blacklist,
    build_output,
    atomic_write,
    fetch_binary,
    atomic_write_bytes,
    collect_geosite_cn,
)


class TestParseClashPayload(unittest.TestCase):
    def test_all_syntaxes(self):
        text = "\n".join([
            "# comment",
            "",
            "- +.github.com",
            "- .gitlab.com",
            "- ||google.com",
            "- full:example.org",
            "- domain:foo.bar",
            "- plain.com",
            "- 1.2.3.0/24",
            "- 'quoted.net'",
        ])
        r = parse_clash_payload(text)
        self.assertEqual(r["domain_suffix"], {"github.com", "gitlab.com", "google.com"})
        self.assertEqual(r["domain"], {"example.org", "foo.bar", "plain.com", "quoted.net"})

    def test_ignores_non_domain_and_ip(self):
        r = parse_clash_payload("- IP-CIDR,8.8.8.8/32\n- 2001:db8::/32\n- ::1")
        self.assertEqual(r, {})


class TestParseSurge(unittest.TestCase):
    def test_rules(self):
        text = "\n".join([
            "DOMAIN-SUFFIX,github.com",
            "DOMAIN,example.org",
            "DOMAIN-KEYWORD,gitlab",
            "IP-CIDR,1.2.3.0/24",
            "USER-AGENT,WeChat",
            "# comment",
        ])
        r = parse_surge(text)
        self.assertEqual(r["domain_suffix"], {"github.com"})
        self.assertEqual(r["domain"], {"example.org"})
        self.assertEqual(r["domain_keyword"], {"gitlab"})


class TestBlacklist(unittest.TestCase):
    def test_exact_and_suffix(self):
        exclude = {
            "domain": {"baidu.com"},
            "domain_suffix": {"qq.com", "taobao.com"},
        }
        exact, suffix = build_blacklist(exclude)
        self.assertTrue(filter_blacklist(
            {"domain": {"baidu.com", "github.com", "a.qq.com", "mail.taobao.com"},
             "domain_suffix": {"qq.com", "github.com", "jd.com"}},
            exact, suffix,
        )[0] == {"domain": {"github.com"}, "domain_suffix": {"github.com", "jd.com"}})

    def test_no_overblock(self):
        exact, suffix = build_blacklist({"domain_suffix": {"github.com"}})
        filtered, removed = filter_blacklist(
            {"domain": {"notgithub.com", "github.com.cn", "api.github.com"}}, exact, suffix)
        self.assertIn("notgithub.com", filtered["domain"])
        self.assertIn("github.com.cn", filtered["domain"])
        self.assertNotIn("api.github.com", filtered["domain"])
        self.assertEqual(removed, 1)


class TestOutput(unittest.TestCase):
    def test_structure_and_sorting(self):
        merged = {"domain": {"b.com", "a.com"}, "domain_suffix": {"z.com"}}
        out = build_output(merged)
        self.assertEqual(out["version"], 1)
        self.assertEqual([list(r.keys())[0] for r in out["rules"]],
                         ["domain", "domain_suffix"])
        self.assertEqual(out["rules"][0]["domain"], ["a.com", "b.com"])

    def test_github_coverage(self):
        include = defaultdict(set)
        for cfg in [
            parse_clash_payload("- +.github.com\n- +.githubusercontent.com"),
            parse_surge("DOMAIN-SUFFIX,gist.github.com\nDOMAIN,github.com"),
        ]:
            for k, v in cfg.items():
                include[k].update(v)
        exact, suffix = build_blacklist({"domain": set(), "domain_suffix": {"baidu.com"}})
        merged, _ = filter_blacklist(include, exact, suffix)
        out = build_output(merged)
        blob = json.dumps(out)
        for d in ["github.com", "githubusercontent.com", "gist.github.com"]:
            self.assertIn(d, blob)

    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "Global_All.json")
            atomic_write({"version": 1, "rules": [{"domain": ["x.com"]}]}, p)
            with open(p, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["rules"][0]["domain"], ["x.com"])
            self.assertFalse(os.path.exists(p + ".tmp"))


class TestBinaryCollection(unittest.TestCase):
    def test_fetch_binary_fallback(self):
        """首个 URL 返回过短内容时应回退到第二个。"""
        class R:
            def __init__(self, data, ok=True):
                self.content = data
                self._ok = ok
            def raise_for_status(self):
                if not self._ok:
                    raise RuntimeError("HTTP error")
        calls = []
        def fake_get(url, **kwargs):
            calls.append(url)
            if "bad" in url:
                return R(b"404")
            return R(b"SRSBINARYDATA" * 100)
        import build_rules as mod
        orig = mod.requests.get
        mod.requests.get = fake_get
        try:
            data = mod.fetch_binary(
                ["http://bad/x.srs", "http://good/x.srs"], min_size=1024)
            self.assertEqual(data, b"SRSBINARYDATA" * 100)
            # 首个 URL 因内容过短被重试后回退，最终成功落在 good URL
            self.assertEqual(calls[-1], "http://good/x.srs")
            self.assertIn("http://bad/x.srs", calls)
        finally:
            mod.requests.get = orig

    def test_fetch_binary_all_fail(self):
        import build_rules as mod
        orig = mod.requests.get
        def fake_get(url, **kwargs):
            raise RuntimeError("network down")
        mod.requests.get = fake_get
        try:
            with self.assertRaises(RuntimeError):
                mod.fetch_binary(["http://a/x.srs"], min_size=1024)
        finally:
            mod.requests.get = orig

    def test_atomic_write_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "geosite-cn.srs")
            atomic_write_bytes(b"\x00\x01SRS", p)
            self.assertEqual(open(p, "rb").read(), b"\x00\x01SRS")
            self.assertFalse(os.path.exists(p + ".tmp"))

    def test_collect_geosite_cn_writes_output(self):
        """collect_geosite_cn 应把下载内容写到 GEOSITE_CN_FILE。"""
        payload = b"SRS" * 500
        import build_rules as mod
        orig_fetch = mod.fetch_binary
        orig_path = mod.GEOSITE_CN_FILE
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "geosite-cn.srs")
            mod.fetch_binary = lambda urls: payload
            mod.GEOSITE_CN_FILE = target
            try:
                got = collect_geosite_cn({
                    "geosite_cn": {"role": "binary", "urls": ["http://x"]}})
                self.assertEqual(got, payload)
                self.assertEqual(open(target, "rb").read(), payload)
            finally:
                mod.fetch_binary = orig_fetch
                mod.GEOSITE_CN_FILE = orig_path

    def test_build_global_rules_skips_binary_source(self):
        """build_global_rules 不应把 role=binary 的源当文本解析。"""
        import build_rules as mod
        orig = mod.fetch_text
        seen = []
        def fake_fetch(urls):
            seen.extend(urls)
            return "- +.example.com"
        mod.fetch_text = fake_fetch
        try:
            mod.build_global_rules({
                "a": {"role": "include", "format": "clash", "urls": ["http://a"]},
                "geosite_cn": {"role": "binary", "format": "binary",
                               "urls": ["http://srs"]},
                "direct": {"role": "exclude", "format": "clash", "urls": ["http://d"]},
            })
            self.assertNotIn("http://srs", seen)
            self.assertIn("http://a", seen)
            self.assertIn("http://d", seen)
        finally:
            mod.fetch_text = orig


if __name__ == "__main__":
    unittest.main()
