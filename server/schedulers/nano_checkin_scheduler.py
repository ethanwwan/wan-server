"""
Nano Checkin Scheduler - nano 每日签到领流量

每天定时调用 nano API 签到，领取流量。

接口后端：https://47.83.147.68
鉴权头：Authorization: <JWT 原文>（注意：不能加 "Bearer " 前缀，加了会 403）

流程：
  1. GET  /api/v1/user/checkinStatus  查询今日是否已签到
  2. 若 token 失效（403 / 未登录），用 email+password 调
     POST /api/v1/passport/auth/login 重新登录，取 data.auth_data 换新 token，
     并原子回写 config.json（下次启动直接用新 token）
  3. 若 can_checkin=true，POST /api/v1/user/checkin  执行签到（body 为 {}）

账号密码与 token 均存放在 config.json 的 nano 段（该文件被 gitignore，不入库）。
"""
import json
import os
import tempfile

import requests

from server.utils.scheduler_base import SchedulerBase


class NanoCheckinScheduler(SchedulerBase):
    name = 'NAS_NANO'

    def __init__(self):
        super().__init__()
        self.cfg = self.config['nano']
        self.token: str = self.cfg['token']
        self.email: str = self.cfg['email']
        self.password: str = self.cfg['password']
        self.api_base: str = self.cfg.get('api_base', 'https://47.83.147.68').rstrip('/')
        # config.json 路径：项目根/server/input/config.json（与 load_config 一致）
        self._config_path: str = os.path.join(
            self.get_project_root(), 'server', 'input', 'config.json'
        )

    def _headers(self) -> dict:
        # 裸 token，不能加 Bearer
        return {
            'Authorization': self.token,
            'Content-Type': 'application/json',
        }

    def _login(self) -> str | None:
        """用账号密码登录，返回新的 auth_data token；失败返回 None。密码不写日志。"""
        url = f'{self.api_base}/api/v1/passport/auth/login'
        try:
            resp = requests.post(
                url,
                json={'email': self.email, 'password': self.password},
                timeout=self.timeout,
            )
            data = resp.json()
        except Exception as e:
            self.logger.error(f"自动登录请求失败: {e}")
            return None

        if data.get('status') != 'success':
            self.logger.error(f"自动登录失败: {data.get('message', data)}")
            return None

        new_token = data.get('data', {}).get('auth_data')
        if not new_token:
            self.logger.error("自动登录成功但返回中无 auth_data")
            return None
        return new_token

    def _persist_token(self, new_token: str) -> None:
        """把新 token 原子回写 config.json，避免写一半损坏文件。"""
        try:
            with open(self._config_path, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            cfg['nano']['token'] = new_token
            fd, tmp = tempfile.mkstemp(
                dir=os.path.dirname(self._config_path), prefix='.nano_cfg_', suffix='.tmp'
            )
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=4)
                os.replace(tmp, self._config_path)
            except Exception:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
            self.logger.info("新 token 已回写 config.json")
        except Exception as e:
            # 回写失败不致命：内存里已换新 token，本次签到仍可进行
            self.logger.error(f"回写 token 到 config 失败: {e}")

    def _get_status(self) -> tuple:
        """查询签到状态。返回 (info, token_invalid) 元组。"""
        url = f'{self.api_base}/api/v1/user/checkinStatus'
        try:
            resp = requests.get(url, headers=self._headers(), timeout=self.timeout)
            data = resp.json()
        except Exception as e:
            self.logger.error(f"查询签到状态失败: {e}")
            return None, False

        if data.get('status') == 'success':
            return data.get('data', {}), False

        # token 失效标志：403 或返回"未登录/过期"
        msg = str(data.get('message', ''))
        invalid = resp.status_code == 403 or ('登录' in msg and ('过期' in msg or '未' in msg))
        if invalid:
            return None, True

        self.logger.error(f"查询签到状态异常: {data.get('message', data)}")
        return None, False

    def sync(self) -> bool:
        checkin_url = f'{self.api_base}/api/v1/user/checkin'

        # 1. 查询签到状态，必要时自动登录换 token（只重试一次）
        info, token_invalid = self._get_status()
        if token_invalid:
            self.logger.warning("token 已失效，尝试自动登录刷新...")
            new_token = self._login()
            if not new_token:
                return False
            self.token = new_token
            self._persist_token(new_token)
            info, token_invalid = self._get_status()
            if info is None:
                self.logger.error("换新 token 后仍无法查询签到状态")
                return False

        if info is None:
            return False

        # 2. 判断是否需要签到
        if not info.get('can_checkin', False):
            self.logger.info(
                f"今日已签到，跳过 "
                f"(checkin_days={info.get('checkin_days')}, "
                f"traffic={info.get('checkin_traffic')}, "
                f"下次奖励={info.get('next_reward_traffic')})"
            )
            # 打印状态接口原始返回，便于核对服务端实际字段（脱敏无关，仅状态信息）
            self.logger.info(
                f"签到状态原始返回: {json.dumps(info, ensure_ascii=False)}"
            )
            return True

        # 3. 执行签到
        try:
            resp = requests.post(
                checkin_url, headers=self._headers(), json={}, timeout=self.timeout
            )
            result = resp.json()
        except Exception as e:
            self.logger.error(f"签到请求失败: {e}")
            return False

        if result.get('status') == 'success':
            # 服务端实际返回字段可能与下面取键不一致，先原样打印完整内容用于核对
            self.logger.info(
                f"签到成功原始返回: {json.dumps(result, ensure_ascii=False)}"
            )
            self.logger.info(
                f"签到成功: 连续 {result.get('checkin_days')} 天, "
                f"获得 {result.get('reward_traffic')}, "
                f"总计 {result.get('total_traffic')}"
            )
            return True

        self.logger.error(f"签到失败: {result}")
        return False


def run():
    scheduler = NanoCheckinScheduler()
    scheduler.run(scheduler.cfg['schedule_time'])


if __name__ == "__main__":
    run()
