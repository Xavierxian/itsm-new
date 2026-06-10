from django import template
from django.utils.html import conditional_escape
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def domain_breaks(value, chunk_size=24):
    text = str(value or "")
    try:
        chunk_size = max(8, int(chunk_size))
    except (TypeError, ValueError):
        chunk_size = 24

    parts = []
    run_length = 0
    for char in text:
        parts.append(conditional_escape(char))
        run_length += 1
        if char in ".-_" or run_length >= chunk_size:
            parts.append("<wbr>")
            run_length = 0
    return mark_safe("".join(parts))
