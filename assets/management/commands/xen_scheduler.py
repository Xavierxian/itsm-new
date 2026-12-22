import time
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache
from django.db import DatabaseError, close_old_connections, connections
from django.core.management.base import BaseCommand

from assets.inventory.xen import XEN_INTERVAL, refresh_cached_guests, refresh_host_resources, xen_key
from assets.models import PhysicalHost


class Command(BaseCommand):
    help = "每 3 小时采集允许虚拟化的实体机虚拟机列表。"

    def process_host(self, host, now):
        resource = False
        snapshot = None
        try:
            snapshot = cache.get(xen_key(host.pk)) or {}
            if snapshot.get("interval") == XEN_INTERVAL and snapshot.get("next", 0) > now:
                return
            if host.collection_type != "xen" and not snapshot.get("resource_refresh"):
                return
            resource = snapshot.get("resource_refresh", False)
            if resource:
                cache.set(xen_key(host.pk) + ":resource", {"state": "running", "error": ""}, timeout=None)
                refresh_host_resources(host)
                cache.set(xen_key(host.pk) + ":resource", {"state": "success", "error": "", "updated": time.time()}, timeout=None)
            else:
                refresh_cached_guests(host, due_at=now)
        except Exception as exc:
            self.stderr.write(f"主机 {host.pk} 采集失败：{type(exc).__name__}")
            message = str(exc)[:240]
            retry_seconds = 180 if "正在查询" in message else 60
            retry_at = time.time() + retry_seconds
            try:
                key = xen_key(host.pk)
                if snapshot is None:
                    return
                if resource:
                    cache.set(key + ":resource", {"state": "failed", "error": message, "retry_at": retry_at}, timeout=None)
                latest = cache.get(key) or {}
                if latest.get("next") != snapshot.get("next"):
                    return
                latest.update(next=retry_at, interval=XEN_INTERVAL, retry=True)
                cache.set(key, latest, timeout=None)
            except Exception as error:
                self.stderr.write(f"主机 {host.pk} 无法记录重试时间：{type(error).__name__}")
        finally:
            close_old_connections()

    def handle(self, *args, **options):
        while True:
            now = time.time()
            close_old_connections()
            try:
                hosts = [host for host in PhysicalHost.objects.all() if not host.collection_disabled]
            except DatabaseError as exc:
                self.stderr.write(f"读取主机列表失败，10 秒后重试：{type(exc).__name__}")
                connections.close_all()
                time.sleep(10)
                continue
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="xen-collect") as pool:
                futures = [pool.submit(self.process_host, host, now) for host in hosts]
                for future in futures:
                    future.result()
            time.sleep(10)
