"""
Proxy Scheduler - 代理配置同步器（编排层）

职责：
  1. 编排 sing-box 配置下载与处理
  2. 管理调度循环

核心功能实现已抽取到 server/utils/：
  - http_downloader: HTTP/JSON 下载
  - dns_resolver: DNS 解析
  - node_probe: 节点协议感知探测（TCP/UDP）
  - geo_locator: IP 地理位置 + 国家代码推断
  - singbox_builder: sing-box 配置构建
  - constants: 常量与配置加载
"""
import os
import sys
import time
import json
import schedule

# 确保项目根目录在 sys.path（让 logger 模块可被 import）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from logger import get_logger

from server.utils.constants import (
    load_config, get_project_root,
)
from server.utils.http_downloader import fetch_json, fetch_ok
from server.utils.node_probe import probe_nodes
from server.utils.singbox_builder import (
    add_country_tags as singbox_add_country_tags,
    process as singbox_process,
)

logger = get_logger('NAS_PROXY')


# ============================================================
# Singbox 下载与处理
# ============================================================

# 订阅 User-Agent（"sing-box" 关键字用于让订阅后端返回 sing-box 格式配置）
SINGBOX_USER_AGENT = 'sing-box'


def _resolve_proxied_url(url: str, proxies: list) -> str:
    """
    为规则集 URL 拼接可用的代理前缀

    规则集 URL 会被写入客户端配置，由 sing-box 运行时下载，
    因此逐个探测代理前缀（proxy_domains），选用第一个可用的，
    全部失败则保留原始 URL。
    """
    if not proxies or not url:
        return url
    for idx, proxy in enumerate(proxies):
        if fetch_ok(f"{proxy}/{url}"):
            logger.info(f"规则集使用代理前缀 {proxy} ({idx + 1}/{len(proxies)})")
            return f"{proxy}/{url}"
        logger.warning(f"代理前缀不可用: {proxy} ({idx + 1}/{len(proxies)})")
    logger.warning("所有代理前缀均不可用，规则集保留原始 URL")
    return url


def download_singbox(
    output_dir: str,
    cfg_proxy: dict,
    proxies: list,
) -> bool:
    """
    下载 Singbox 配置

    Returns:
        成功返回 True，失败返回 False
    """
    logger.info("正在下载 Singbox 配置...")

    config = fetch_json(cfg_proxy['proxy_url'], SINGBOX_USER_AGENT)
    if config is None:
        logger.error("Singbox 下载失败")
        return False

    # 模块 A: URL 可用性检测（协议感知 + 短路返回）
    outbounds = config.get('outbounds', [])
    available, avail_cnt, total_cnt = probe_nodes(outbounds)
    if not available:
        logger.error("全部节点协议不可达，同步失败")
        return False
    logger.info(f"URL 可用性检测: {avail_cnt}/{total_cnt} 节点协议可达（短路）")

    # 模块 B: 添加国家标签（独立、失败不影响主流程）
    singbox_add_country_tags(config)

    # 模块 C: 处理配置（标准化 + 规则）
    ruleset_url = _resolve_proxied_url(cfg_proxy['proxy_ruleset'], proxies)
    fixed_port = cfg_proxy.get('fixed_listen_port', 7890)
    config = singbox_process(config, ruleset_url, fixed_port=fixed_port)

    # 保存主配置（先写临时文件再原子替换，避免写一半留下损坏配置）
    os.makedirs(output_dir, exist_ok=True)
    file_path = os.path.join(output_dir, cfg_proxy['output_file'])
    tmp_path = file_path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=4)
    os.replace(tmp_path, file_path)
    logger.info(f"Singbox 已同步到 {file_path}")
    return True


# ============================================================
# 同步入口
# ============================================================

def sync() -> bool:
    """
    同步代理配置

    流程：
      1. 加载配置
      2. 下载并处理 Singbox 配置
    """
    raw = load_config()
    cfg_proxy = raw['proxy']
    output_dir = os.path.join(get_project_root(), 'server', 'output', cfg_proxy['output_dir'])
    proxies = raw.get('proxy_domains', [])

    if download_singbox(output_dir, cfg_proxy, proxies):
        return True

    logger.error("Proxy 同步失败")
    return False


# ============================================================
# 调度入口
# ============================================================

def run():
    """运行调度器：立即执行一次 + 每天定时执行"""
    raw = load_config()
    cfg_proxy = raw['proxy']
    schedule_time = cfg_proxy['schedule_time']

    logger.info(f"Proxy 调度器启动，每日 {schedule_time} 自动同步")
    sync()
    schedule.every().day.at(schedule_time).do(sync)

    while True:
        schedule.run_pending()
        time.sleep(30)


if __name__ == "__main__":
    run()
