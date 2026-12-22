import time

from celery import shared_task
from django.core.cache import cache

from core.arp import arp_key, refresh_arp


@shared_task(ignore_result=True)
def refresh_arp_table():
    if (cache.get(arp_key() + ":next") or 0) <= time.time():
        refresh_arp(scheduled=True)
