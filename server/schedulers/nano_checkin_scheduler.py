"""
Nano Checkin Scheduler - nano 每日签到领流量

每天定时调用 nano API 签到，领取流量。

接口后端：https://47.83.147.68
鉴权头：Authorization: <JWT 原文>（注意：不能加 "Bearer " 前缀，加了会 403）
流程：
  1. GET  /api/v1/user/checkinStatus  查询今日是否已签到
  2. 若 can_checkin=true，POST /api/v1/user/checkin  执行签到（body 为 {}）
"""
import requests

from server.utils.scheduler_base import SchedulerBase


class NanoCheckinScheduler(SchedulerBase):
    name = 'NAS_NANO'

    def __init__(self):
        super().__init__()
        self.cfg = self.config['nano']
        self.token: str = self.cfg['token']
        self.api_base: str = self.cfg.get('api_base', 'https://47.83.147.68').rstrip('/')

    def _headers(self) -> dict:
        # 裸 token，不能加 Bearer
        return {
            'Authorization': self.token,
            'Content-Type': 'application/json',
        }

    def sync(self) -> bool:
        status_url = f'{self.api_base}/api/v1/user/checkinStatus'
        checkin_url = f'{self.api_base}/api/v1/user/checkin'

        # 1. 查询签到状态
        try:
            resp = requests.get(status_url, headers=self._headers(), timeout=self.timeout)
            data = resp.json()
        except Exception as e:
            self.logger.error(f"查询签到状态失败: {e}")
            return False

        if data.get('status') != 'success':
            self.logger.error(
                f"查询签到状态异常（token 可能已失效）: "
                f"{data.get('message', data)}"
            )
            return False

        info = data.get('data', {})
        if not info.get('can_checkin', False):
            self.logger.info(
                f"今日已签到，跳过 "
                f"(checkin_days={info.get('checkin_days')}, "
                f"traffic={info.get('checkin_traffic')})"
            )
            return True

        # 2. 执行签到
        try:
            resp = requests.post(
                checkin_url, headers=self._headers(), json={}, timeout=self.timeout
            )
            result = resp.json()
        except Exception as e:
            self.logger.error(f"签到请求失败: {e}")
            return False

        if result.get('status') == 'success':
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
