import time
from contextlib import ExitStack

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from redis.exceptions import RedisError

from core.sangfor import ACError
from core.sangfor_console import SYNC_INTERVAL, LoginError, assemble_pages, configured, console_page, login, read_pages, snapshot_key


class Command(BaseCommand):
    help = "定时读取深信服 AC 控制台在线用户，复用只读会话并将完整列表短期缓存到 Redis。"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="只读取一次并退出")

    def collect(self, page, refresh):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        started = time.monotonic()
        try:
            return assemble_pages(read_pages(page, refresh=refresh))
        except (ACError, BrowserTimeout):
            # Ext JS may refresh the grid while we turn a page. Discard that pass and
            # retry from the first page only if the same authenticated grid is still visible.
            if time.monotonic() - started > 25 or not page.locator("input.x-tbar-page-number:visible").count():
                raise
            self.stderr.write("列表读取中断，正在同一会话内从第一页重读。")
            page.wait_for_timeout(1200)
            return assemble_pages(read_pages(page, refresh=True))

    def handle(self, *args, **options):
        from playwright.sync_api import Error as BrowserError

        if not configured() or not settings.REDIS_URL:
            raise CommandError("请先配置 AC 控制台只读账号与 Redis。")
        key = snapshot_key()
        once = options["once"]
        with ExitStack() as stack:
            page = None
            while True:
                try:
                    wait = (cache.get(key + ":next") or 0) - time.time()
                    if not once and wait > 0 and not cache.get(key + ":request"):
                        if page is None:
                            time.sleep(min(wait, 2))
                        else:
                            # Keep the Playwright event loop serving the console's own refresh requests.
                            try:
                                page.wait_for_timeout(min(wait, 2) * 1000)
                            except BrowserError:
                                stack.close()
                                page = None
                        continue
                    if not cache.add(key + ":busy", True, timeout=210):
                        if once:
                            raise CommandError("已有在线用户采集任务。")
                        time.sleep(3)
                        continue
                    try:
                        cache.delete(key + ":request")
                        refresh = page is not None
                        if page is None:
                            page = stack.enter_context(console_page())
                            login(page)
                        rows = self.collect(page, refresh)
                        cache.set(key, {"rows": rows, "updated": timezone.now()}, timeout=600)
                        cache.delete(key + ":error")
                        self.stdout.write(f"在线用户同步完成，共 {len(rows)} 条。")
                    except RedisError:
                        raise
                    except Exception as exc:
                        # Playwright exceptions can contain form data; never log or cache their payloads.
                        message = str(exc) if isinstance(exc, ACError) else "控制台读取失败，请检查浏览器组件、连接及页面权限。"
                        cache.set(key + ":error", message, timeout=600)
                        self.stderr.write(f"{type(exc).__name__} · {message}")
                        if isinstance(exc, LoginError):
                            # Stop before an unattended retry can lock the read-only account.
                            raise CommandError(message, returncode=4) from None
                        if once:
                            raise CommandError(message) from None
                        if not isinstance(exc, ACError):
                            stack.close()
                            page = None
                    finally:
                        cache.set(key + ":next", time.time() + SYNC_INTERVAL, timeout=SYNC_INTERVAL + 60)
                        cache.delete(key + ":busy")
                    if once:
                        return
                except RedisError:
                    if once:
                        raise CommandError("Redis 不可用。") from None
                    time.sleep(10)
