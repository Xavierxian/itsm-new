#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import sys


def suppress_runserver_idle_timeouts():
    """Hide harmless keep-alive socket timeouts from Django's dev server."""
    import socketserver

    original_handle_error = socketserver.BaseServer.handle_error

    def handle_error(self, request, client_address):
        _exc_type, exc, _traceback = sys.exc_info()
        if isinstance(exc, TimeoutError):
            return
        return original_handle_error(self, request, client_address)

    socketserver.BaseServer.handle_error = handle_error


def main():
    """Run administrative tasks."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc

    if len(sys.argv) > 1 and sys.argv[1] == "runserver":
        suppress_runserver_idle_timeouts()

        if os.environ.get("RUN_MAIN") != "true":
            from config.bootstrap import ensure_schema
            from config.dev_scheduler import maybe_start_runserver_scheduler

            ensure_schema()
            maybe_start_runserver_scheduler(sys.argv)

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
