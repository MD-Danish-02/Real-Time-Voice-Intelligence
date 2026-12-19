"""Redact only Vobiz URL authorization; leave existing provider logging alone."""
import logging


def redact_url(value):
    if isinstance(value, str) and "/api/v1/vobiz/" in value and "?" in value:
        return value.partition("?")[0] + "?[redacted]"
    return value


class VobizURLFilter(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(redact_url(value) for value in record.args)
        elif isinstance(record.args, dict):
            record.args = {key:redact_url(value) for key,value in record.args.items()}
        if isinstance(record.msg, str) and not record.args:
            record.msg = redact_url(record.msg)
        return True


def install_vobiz_url_filter():
    for name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(f,VobizURLFilter) for f in logger.filters):
            logger.addFilter(VobizURLFilter())
