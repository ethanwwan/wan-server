"""
HTTP 下载器

封装订阅 URL 下载逻辑：
  - 统一 User-Agent
  - 关闭 SSL 校验（内网工具，订阅源证书偶尔异常）+ 抑制警告
  - 支持 JSON 解析
"""
import urllib3
import requests
from typing import Optional

from .constants import REQUEST_TIMEOUT

# 抑制 verify=False 导致的 InsecureRequestWarning
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _create_session() -> requests.Session:
    """创建禁用了 TLS 校验的 Session（内网订阅工具）"""
    session = requests.Session()
    session.verify = False
    return session


def fetch_json(url: str, user_agent: str, timeout: int = REQUEST_TIMEOUT) -> Optional[dict]:
    """
    下载 JSON 配置（如 sing-box）

    Returns:
        dict: 成功时返回解析后的 JSON
        None: 失败时
    """
    try:
        session = _create_session()
        resp = session.get(url, headers={"User-Agent": user_agent}, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        from logger import get_logger
        logger = get_logger('NAS_PROXY')
        logger.error(f"下载失败 {url}: {e}")
        return None


def fetch_ok(url: str, timeout: int = REQUEST_TIMEOUT) -> bool:
    """
    检测 URL 是否可下载（HTTP 200 且响应非空）

    流式读取 1 字节即判定，避免下载全量内容
    """
    try:
        session = _create_session()
        with session.get(url, timeout=timeout, stream=True) as resp:
            if resp.status_code != 200:
                return False
            return next(resp.iter_content(1), None) is not None
    except Exception:
        return False