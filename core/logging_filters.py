import logging

from core.security import redact_text


class SensitiveDataFilter(logging.Filter):
    def filter(self, record):
        from core.middleware import get_request_trace_id
        record.audit_trace = get_request_trace_id() or getattr(getattr(record, "request", None), "trace_id", "-")
        try:
            rendered = record.getMessage()
            record.msg = redact_text(rendered)
            record.args = ()
        except Exception:
            record.msg, record.args = "[unformattable log]", ()
        record.exc_text = None
        return True


class RedactingFormatter(logging.Formatter):
    def formatException(self, exc_info):
        # Preserve frames and exception type, omit potentially secret exception values.
        import traceback
        return "".join(traceback.format_tb(exc_info[2])) + exc_info[0].__name__
