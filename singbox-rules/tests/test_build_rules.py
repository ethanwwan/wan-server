"""singbox-rules 构建脚本单元测试（不依赖网络）。"""

import os
import sys
import json
import tempfile
import unittest
import io
import tarfile
from collections import defaultdict

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(BASE_DIR, "scripts")
sys.path.insert(0, SCRIPTS_DIR)

from build_rules import (
    parse_clash_payload,
    parse_surge,
    parse_domainset,
    parse_dlc_file,
    _attr_match,
    expand_dlc_category,
    load_dlc_data_files,
    build_blacklist,
    filter_blacklist,
    build_output,
    atomic_write,
    fetch_bytes,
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
            "- regexp:^odd[1-7]\\.example\\.org$",
            "- 1.2.3.0/24",
            "- 'quoted.net'",
        ])
        r = parse_clash_payload(text)
        self.assertEqual(r["domain_suffix"], {"github.com", "gitlab.com", "google.com"})
        self.assertEqual(r["domain"], {"example.org", "foo.bar", "plain.com", "quoted.net"})
        self.assertIn("^odd[1-7]\\.example\\.org$", r["domain_regex"])

    def test_ignores_non_domain_and_ip(self):
        r = parse_clash_payload("- IP-CIDR,8.8.8.8/32\n- 2001:db8::/32\n- ::1")
        self.assertEqual(r, {})


class TestParseSurge(unittest.TestCase):
    def test_rules(self):
        text = "\n".join([
            "DOMAIN-SUFFIX,github.com",
            "DOMAIN,example.org",
            "DOMAIN-KEYWORD,gitlab",
            "DOMAIN-REGEX,^foo\\.com$",
            "IP-CIDR,1.2.3.0/24",
            "USER-AGENT,WeChat",
            "# comment",
        ])
        r = parse_surge(text)
        self.assertEqual(r["domain_suffix"], {"github.com"})
        self.assertEqual(r["domain"], {"example.org"})
        self.assertEqual(r["domain_keyword"], {"gitlab"})
        self.assertIn("^foo\\.com$", r["domain_regex"])


class TestParseDomainSet(unittest.TestCase):
    def test_v2ray_rules_dat_format(self):
        text = "\n".join([
            "# comment",
            "000webhost.com",       # 裸域名 -> suffix
            "+adobe.com",           # +前缀 -> suffix
            ".example.org",         # .前缀 -> suffix
            "full:exact.com",       # 精确
            "domain:also-exact.com",
            "keyword:gitlab",
            "regexp:^odd[1-7]\\.buzz$",
            "1.2.3.0/24",           # IP 忽略
            "full:quoted.com # 行内注释",
        ])
        r = parse_domainset(text)
        self.assertIn("000webhost.com", r["domain_suffix"])
        self.assertIn("adobe.com", r["domain_suffix"])
        self.assertIn("example.org", r["domain_suffix"])
        self.assertIn("exact.com", r["domain"])
        self.assertIn("also-exact.com", r["domain"])
        self.assertIn("gitlab", r["domain_keyword"])
        self.assertIn("^odd[1-7]\\.buzz$", r["domain_regex"])
        self.assertIn("quoted.com", r["domain"])
        self.assertFalse(any("1.2.3.0" in v for v in r.values()))


class TestDlcExpansion(unittest.TestCase):
    def test_parse_dlc_file(self):
        text = "\n".join([
            "# comment",
            "include:child",
            "include:other @cn @-ads",
            "example.com",              # bare -> suffix
            "domain:sub.example.org",
            "full:exact.com @ads",
            "keyword:foo",
            "regexp:^bar\\.com$",
        ])
        entries, includes = parse_dlc_file(text)
        self.assertEqual(includes, [("child", frozenset()),
                                     ("other", frozenset({"@cn", "@-ads"}))])
        types = {e[0] for e in entries}
        self.assertEqual(types, {"domain_suffix", "domain", "domain_keyword", "domain_regex"})
        exact_entry = [e for e in entries if e[1] == "exact.com"][0]
        self.assertIn("@ads", exact_entry[2])

    def test_attr_match(self):
        self.assertTrue(_attr_match(frozenset({"@cn"}), frozenset({"@cn"})))
        self.assertFalse(_attr_match(frozenset({"@cn"}), frozenset({"@-cn"})))
        self.assertTrue(_attr_match(frozenset({"@cn", "@ads"}), frozenset({"@cn", "@-x"})))
        self.assertFalse(_attr_match(frozenset({"@cn"}), frozenset({"@ads"})))

    def test_expand_with_include_and_filter(self):
        data = {
            "root": "\n".join([
                "include:child",
                "include:filtered @cn @-ads",
                "root-cn.com",
            ]),
            "child": "\n".join([
                "child-cn.com",
                "full:child-exact.com",
            ]),
            "filtered": "\n".join([
                "keep.com @cn",
                "drop-ads.com @cn @ads",
                "drop-nocn.com",
            ]),
        }
        out = expand_dlc_category(data, "root")
        suffix = out["domain_suffix"]
        self.assertIn("root-cn.com", suffix)
        self.assertIn("child-cn.com", suffix)
        self.assertIn("child-exact.com", out["domain"])
        self.assertIn("keep.com", suffix)
        self.assertNotIn("drop-ads.com", suffix)   # @-ads 排除
        self.assertNotIn("drop-nocn.com", suffix)  # @cn 要求未满足

    def test_expand_cycle_guard(self):
        data = {
            "a": "include:b\na.com",
            "b": "include:a\nb.com",
        }
        out = expand_dlc_category(data, "a")
        self.assertIn("a.com", out["domain_suffix"])
        self.assertIn("b.com", out["domain_suffix"])  # 不无限循环

    def test_load_dlc_data_files_from_tarball(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, content in [("dlc-master/data/geolocation-cn", "baidu.com"),
                                  ("dlc-master/data/child", "qq.com"),
                                  ("dlc-master/README.md", "ignored")]:
                data = content.encode("utf-8")
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        files = load_dlc_data_files(buf.getvalue())
        self.assertIn("geolocation-cn", files)
        self.assertIn("child", files)
        self.assertNotIn("README.md", files)
        self.assertEqual(files["geolocation-cn"], "baidu.com")


class TestBlacklist(unittest.TestCase):
    def test_exact_and_suffix(self):
        exclude = {
            "domain": {"baidu.com"},
            "domain_suffix": {"qq.com", "taobao.com"},
        }
        exact, suffix = build_blacklist(exclude)
        self.assertEqual(
            filter_blacklist(
                {"domain": {"baidu.com", "github.com", "a.qq.com", "mail.taobao.com"},
                 "domain_suffix": {"qq.com", "github.com", "jd.com"}},
                exact, suffix)[0],
            {"domain": {"github.com"}, "domain_suffix": {"github.com", "jd.com"}},
        )

    def test_no_overblock(self):
        exact, suffix = build_blacklist({"domain_suffix": {"github.com"}})
        filtered, removed = filter_blacklist(
            {"domain": {"notgithub.com", "github.com.cn", "api.github.com"}}, exact, suffix)
        self.assertIn("notgithub.com", filtered["domain"])
        self.assertIn("github.com.cn", filtered["domain"])
        self.assertNotIn("api.github.com", filtered["domain"])
        self.assertEqual(removed, 1)

    def test_regex_bypasses_blacklist(self):
        exact, suffix = build_blacklist({"domain_suffix": {"qq.com"}})
        filtered, removed = filter_blacklist(
            {"domain_regex": {"^qq\\.com$"}}, exact, suffix)
        self.assertIn("^qq\\.com$", filtered["domain_regex"])
        self.assertEqual(removed, 0)


class TestOutput(unittest.TestCase):
    def test_structure_and_sorting(self):
        merged = {"domain": {"b.com", "a.com"}, "domain_suffix": {"z.com"}}
        out = build_output(merged)
        self.assertEqual(out["version"], 1)
        self.assertEqual([list(r.keys())[0] for r in out["rules"]],
                         ["domain", "domain_suffix"])
        self.assertEqual(out["rules"][0]["domain"], ["a.com", "b.com"])

    def test_field_order(self):
        merged = {"domain_regex": ["r"], "ip_cidr": ["1.2.3.0/24"],
                  "domain_keyword": ["k"], "domain_suffix": ["s"], "domain": ["d"]}
        out = build_output(merged)
        self.assertEqual([list(r.keys())[0] for r in out["rules"]],
                         ["domain", "domain_suffix", "domain_keyword", "domain_regex", "ip_cidr"])

    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "Global_All.json")
            atomic_write({"version": 1, "rules": [{"domain": ["x.com"]}]}, p)
            with open(p, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["rules"][0]["domain"], ["x.com"])
            self.assertFalse(os.path.exists(p + ".tmp"))


class TestFetchBytes(unittest.TestCase):
    def test_fetch_bytes_fallback(self):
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
            return R(b"GOODTARBALLDATA" * 100)
        import build_rules as mod
        orig = mod.requests.get
        mod.requests.get = fake_get
        try:
            data = mod.fetch_bytes(["http://bad/x", "http://good/x"], min_size=1024)
            self.assertEqual(data, b"GOODTARBALLDATA" * 100)
            self.assertEqual(calls[-1], "http://good/x")
            self.assertIn("http://bad/x", calls)
        finally:
            mod.requests.get = orig

    def test_fetch_bytes_all_fail(self):
        import build_rules as mod
        orig = mod.requests.get
        def fake_get(url, **kwargs):
            raise RuntimeError("network down")
        mod.requests.get = fake_get
        try:
            with self.assertRaises(RuntimeError):
                mod.fetch_bytes(["http://a/x"], min_size=1024)
        finally:
            mod.requests.get = orig


if __name__ == "__main__":
    unittest.main()
