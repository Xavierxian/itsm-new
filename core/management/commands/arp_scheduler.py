import time

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from redis.exceptions import RedisError

from core.arp import INTERVAL, ArpError, arp_key, refresh_arp


class Command(BaseCommand):
    help = "仅运行 ARP 定时采集，适用于未启动 Celery 的本地环境。"

    def handle(self, *args, **options):
        if not settings.REDIS_URL:
            raise CommandError("请配置 Redis。")
        while True:
            try:
                remaining = (cache.get(arp_key() + ":next") or 0) - time.time()
                if remaining > 0:
                    time.sleep(min(remaining, INTERVAL))
                    continue
                refresh_arp(scheduled=True)
            except ArpError as exc:
                self.stderr.write(str(exc))
            except RedisError:
                self.stderr.write("Redis 暂时不可用。")
            time.sleep(5)
