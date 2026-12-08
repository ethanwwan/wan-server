"""singbox-rulesets-aggregator 单元测试（不依赖网络）。"""

import os
import sys
import json
import tempfile
import unittest
from collections import defaultdict

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(BASE_DIR, "scripts")
sys.path.insert(0, SCRIPTS_DIR)

from singbox_rulesets_aggregator import (
    parse_clash_payload,
    parse_surge,
    build_blacklist,
    filter_blacklist,
    build_output,
    atomic_write,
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


if __name__ == "__main__":
    unittest.main()
