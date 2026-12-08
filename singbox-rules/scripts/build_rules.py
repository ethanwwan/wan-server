"""采集上游规则源，生成自维护的 sing-box 规则集。

目录结构：
  - input/sources.json  采集源配置（一源多 URL 互为备用）
  - scripts/本文件      采集 + 解析 + 归一化 + 黑名单过滤 + 输出
  - output/Global_All.json   生成物（sing-box source format，代理域名白名单）
  - output/geosite-cn.json   生成物（sing-box source format，国内域名）

设计要点：
  - Global：从 v2ray-rules-dat 一手清单采集（proxy-list/gfw），SukkaW 补充；
    用 direct-list 作黑名单，国内域名绝不能进入 Global（final:direct 下会被误代理）。
  - geosite-cn：从 v2fly/domain-list-community 的 data/geolocation-cn 递归展开
    include（含 @属性筛选）生成，源头与 v2ray-rules-dat 的 geosite.dat 一致。
  - 任一必需源采集失败则不覆盖旧文件（原子写入）。
"""

import io
import os
import sys
import json
import tarfile
from collections import defaultdict

import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, PROJECT_ROOT)

from logger import get_logger

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INPUT_FILE = os.path.join(BASE_DIR, "input", "sources.json")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
OUTPUT_FILE = os.path.join(OUTPUT_DIR, "Global_All.json")
GEOSITE_CN_FILE = os.path.join(OUTPUT_DIR, "geosite-cn.json")

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; wan-server-singbox-rules)"}
TIMEOUT = 30
RETRIES = 2

logger = get_logger("SB-RULES")
os.makedirs(OUTPUT_DIR, exist_ok=True)


# ------------------------------------------------------------------
# 采集
# ------------------------------------------------------------------
def fetch_text(urls: list) -> str:
    """按顺序尝试 URL，返回第一个成功且非空的文本；全失败抛异常。"""
    last_err = None
    for url in urls:
        for attempt in range(RETRIES + 1):
            try:
                resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
                resp.raise_for_status()
                text = resp.text
                if not text.strip():
                    raise ValueError("空内容")
                logger.info(f"采集成功: {url} ({len(text)} bytes)")
                return text
            except Exception as e:
                last_err = e
                if attempt < RETRIES:
                    continue
                logger.warning(f"采集失败: {url} -> {type(e).__name__}: {e}")
                break
    raise RuntimeError(f"所有 URL 均失败: {urls} | 最后错误: {last_err}")


def fetch_bytes(urls: list, min_size: int = 1024) -> bytes:
    """按顺序尝试 URL，返回第一个成功且长度合理的二进制内容；全失败抛异常。"""
    last_err = None
    for url in urls:
        for attempt in range(RETRIES + 1):
            try:
                resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
                resp.raise_for_status()
                data = resp.content
                if len(data) < min_size:
                    raise ValueError(f"内容过短: {len(data)} bytes")
                logger.info(f"采集成功: {url} ({len(data)} bytes)")
                return data
            except Exception as e:
                last_err = e
                if attempt < RETRIES:
                    continue
                logger.warning(f"采集失败: {url} -> {type(e).__name__}: {e}")
                break
    raise RuntimeError(f"所有 URL 均失败: {urls} | 最后错误: {last_err}")


# ------------------------------------------------------------------
# 解析
# ------------------------------------------------------------------
def _clean(entry: str) -> str:
    """去掉 payload 条目的引号与空白。"""
    return entry.strip().strip("'\"").strip()


def parse_clash_payload(text: str) -> dict:
    """解析 Clash YAML payload 列表（'+.domain' / 'full:' / 'domain:' 等）。"""
    result = defaultdict(set)
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or not line.startswith("- "):
            continue
        entry = _clean(line[2:])
        if not entry:
            continue
        low = entry.lower()
        if low.startswith("+.") or low.startswith(".") or low.startswith("||"):
            result["domain_suffix"].add(entry.lstrip(".+|").lower())
        elif low.startswith("full:") or low.startswith("domain:"):
            result["domain"].add(entry.split(":", 1)[1].lower())
        elif low.startswith("domain_suffix:"):
            result["domain_suffix"].add(entry[14:].lower())
        elif low.startswith("domain_keyword:"):
            result["domain_keyword"].add(entry[15:].lower())
        elif low.startswith("regexp:"):
            result["domain_regex"].add(entry[7:].lower())
        elif "/" in entry or ":" in entry:
            continue  # IP-CIDR 等
        else:
            result["domain"].add(low)
    return dict(result)


def parse_surge(text: str) -> dict:
    """解析 Surge 规则（DOMAIN-SUFFIX / DOMAIN-KEYWORD / DOMAIN / DOMAIN-REGEX）。"""
    result = defaultdict(set)
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "," not in line:
            continue
        parts = [p.strip() for p in line.split(",")]
        typ = parts[0].upper()
        val = parts[1] if len(parts) > 1 else ""
        if not val:
            continue
        if typ == "DOMAIN-SUFFIX":
            result["domain_suffix"].add(val.lower().lstrip("."))
        elif typ == "DOMAIN-KEYWORD":
            result["domain_keyword"].add(val.lower())
        elif typ == "DOMAIN":
            result["domain"].add(val.lower())
        elif typ == "DOMAIN-REGEX":
            result["domain_regex"].add(val.lower())
    return dict(result)


def parse_domainset(text: str) -> dict:
    """解析 v2ray-rules-dat 的 DOMAIN-SET 文本清单（proxy-list.txt / direct-list.txt）。

    每行一个条目（可带行内注释 ' #...'）：
      裸域名 / '.domain' / '+domain'  -> domain_suffix
      'full:domain' / 'domain:domain' -> domain
      'keyword:kw'                    -> domain_keyword
      'regexp:...'                    -> domain_regex
      IP-CIDR / USER-AGENT 等忽略。
    """
    result = defaultdict(set)
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("full:"):
            result["domain"].add(line[5:].lower())
        elif low.startswith("domain:"):
            result["domain"].add(line[7:].lower())
        elif low.startswith("regexp:"):
            result["domain_regex"].add(line[7:])
        elif low.startswith("keyword:"):
            result["domain_keyword"].add(line[8:].lower())
        elif low.startswith("+.") or low.startswith(".") or low.startswith("+"):
            result["domain_suffix"].add(line.lstrip(".+").lower())
        elif "/" in line or ":" in line:
            continue  # IP-CIDR 等
        else:
            result["domain_suffix"].add(low)
    return dict(result)


PARSERS = {
    "clash": parse_clash_payload,
    "surge": parse_surge,
    "domainset": parse_domainset,
}


# ------------------------------------------------------------------
# domain-list-community include 展开
# ------------------------------------------------------------------
def parse_dlc_file(text: str):
    """解析单个 dlc data 文件，返回 (条目列表, include 列表)。

    条目: (type, value, attrs frozenset)
    include: (name, filter_attrs frozenset)
    """
    entries = []
    includes = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        head = parts[0]
        attrs = frozenset(p for p in parts[1:] if p.startswith("@"))
        if head.startswith("include:"):
            includes.append((head[8:], attrs))
        elif head.startswith("domain:"):
            entries.append(("domain_suffix", head[7:], attrs))
        elif head.startswith("full:"):
            entries.append(("domain", head[5:], attrs))
        elif head.startswith("keyword:"):
            entries.append(("domain_keyword", head[8:], attrs))
        elif head.startswith("regexp:"):
            entries.append(("domain_regex", head[7:], attrs))
        else:
            entries.append(("domain_suffix", head, attrs))
    return entries, includes


def _attr_match(attrs: frozenset, filters: frozenset) -> bool:
    """判断条目属性是否满足 include 的选择性筛选。

    attrs 与 filters 元素均带 @ 前缀（如 '@cn'、'@-ads'）。
    '@attr'  要求条目带该属性；'@-attr' 要求条目不带该属性。
    """
    for f in filters:
        if f.startswith("@-"):
            if "@" + f[2:] in attrs:
                return False
        elif f not in attrs:
            return False
    return True


def expand_dlc_category(data_files: dict, category: str) -> dict:
    """递归展开 dlc 分类，返回 {type: set(value)}。

    data_files: {文件名: 文本}（来自 tarball 的 data/ 目录）
    category: 分类名（如 geolocation-cn）
    """
    out = defaultdict(set)
    cache = {}

    def load(name):
        if name not in cache:
            text = data_files.get(name)
            cache[name] = parse_dlc_file(text) if text is not None else ([], [])
        return cache[name]

    def walk(name, filters, stack):
        if name in stack:  # 防循环 include
            return
        entries, includes = load(name)
        for typ, val, attrs in entries:
            if _attr_match(attrs, filters):
                out[typ].add(val)
        for inc_name, inc_attrs in includes:
            walk(inc_name, filters | inc_attrs, stack | {name})

    walk(category, frozenset(), frozenset())
    return dict(out)


def load_dlc_data_files(tarball: bytes) -> dict:
    """从 domain-list-community tarball 中提取 data/ 文件为 {文件名: 文本}。"""
    files = {}
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            # 匹配 <root>/data/<name>
            parts = member.name.split("/")
            if len(parts) >= 3 and parts[1] == "data":
                name = parts[-1]
                if name.endswith(".txt") or "." not in name:
                    f = tf.extractfile(member)
                    if f:
                        files[name] = f.read().decode("utf-8", "ignore")
    return files


def collect_geosite_cn(sources: dict) -> dict:
    """采集 v2fly/domain-list-community，展开 geolocation-cn，输出 source 格式。"""
    cfg = sources.get("geosite_cn")
    if not cfg:
        raise RuntimeError("sources.json 缺少 geosite_cn 配置")
    tarball = fetch_bytes(cfg["urls"])
    data_files = load_dlc_data_files(tarball)
    logger.info(f"dlc data 文件数: {len(data_files)}")
    category = cfg.get("category", "geolocation-cn")
    rules = expand_dlc_category(data_files, category)
    out = build_output(rules)
    counts = {k: len(v) for r in out["rules"] for k, v in r.items()}
    logger.info("geosite-cn 展开统计: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    atomic_write(out, GEOSITE_CN_FILE)
    return out


# ------------------------------------------------------------------
# 黑名单过滤
# ------------------------------------------------------------------
def build_blacklist(exclude_rules: dict) -> tuple:
    """从 exclude 源构造 (精确域名集合, 后缀集合)。"""
    return (set(exclude_rules.get("domain", set())),
            set(exclude_rules.get("domain_suffix", set())))


def _blocked(domain: str, exact: set, suffix: set) -> bool:
    """判断域名是否命中黑名单（逐层父域检查，O(层数)）。"""
    labels = domain.lower().rstrip(".").split(".")
    for i in range(len(labels)):
        parent = ".".join(labels[i:])
        if parent in exact or parent in suffix:
            return True
    return False


def filter_blacklist(include_rules: dict, exact: set, suffix: set) -> tuple:
    """返回 (过滤后的规则 dict, 被剔除数量)。"""
    filtered = {}
    removed = 0
    for kind, values in include_rules.items():
        kept = set()
        for v in values:
            v = v.lower().rstrip(".")
            if not v:
                continue
            if kind == "domain_regex":
                kept.add(v)  # 正则不参与域名黑名单
                continue
            if _blocked(v, exact, suffix):
                removed += 1
                continue
            kept.add(v)
        filtered[kind] = kept
    return filtered, removed


# ------------------------------------------------------------------
# 输出
# ------------------------------------------------------------------
def build_output(merged: dict) -> dict:
    """构造 sing-box source format，固定字段顺序。"""
    rules = []
    for kind in ("domain", "domain_suffix", "domain_keyword", "domain_regex", "ip_cidr"):
        values = sorted(merged.get(kind, set()))
        if values:
            rules.append({kind: values})
    return {"version": 1, "rules": rules}


def atomic_write(obj: dict, path: str = OUTPUT_FILE) -> None:
    """先写临时文件并校验 JSON，再原子替换。"""
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    json.loads(text)  # 自检
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    logger.info(f"写入完成: {path}")


def load_sources(path: str = INPUT_FILE) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def build_global_rules(sources: dict) -> dict:
    """聚合文本源为 Global 域名白名单，返回输出对象。"""
    include = defaultdict(set)
    exclude = defaultdict(set)

    for name, cfg in sources.items():
        if name.startswith("_") or not isinstance(cfg, dict):
            continue
        if cfg.get("role") in ("binary", "dlc", "geosite"):
            # geosite-cn 等独立源由 main 单独处理
            continue
        text = fetch_text(cfg["urls"])
        parser = PARSERS[cfg.get("format", "clash")]
        parsed = parser(text)
        target = exclude if cfg.get("role") == "exclude" else include
        for kind, values in parsed.items():
            target[kind].update(values)
        logger.info(f"  {name}: " + ", ".join(f"{k}={len(v)}" for k, v in parsed.items()))

    exact, suffix = build_blacklist(exclude)
    logger.info(f"黑名单: 精确={len(exact)} 后缀={len(suffix)}")
    merged, removed = filter_blacklist(include, exact, suffix)
    logger.info(f"黑名单剔除 {removed} 条")
    return build_output(merged)


def main() -> None:
    sources = load_sources()

    # 1. 聚合 Global 域名白名单
    out = build_global_rules(sources)
    counts = {k: len(v) for r in out["rules"] for k, v in r.items()}
    logger.info("Global 输出统计: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    atomic_write(out, OUTPUT_FILE)

    # 2. 从 domain-list-community 生成 geosite-cn（source 格式）
    collect_geosite_cn(sources)


if __name__ == "__main__":
    main()
