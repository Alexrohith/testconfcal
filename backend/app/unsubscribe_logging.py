import logging
import re


_TOKEN_PARAMETER_NAME = (
    r"(?:t|%74)(?:o|%6f)(?:k|%6b)(?:e|%65)(?:n|%6e)"
)
_SENSITIVE_QUERY_PARAMETER = re.compile(
    r"([?&](?:"
    + _TOKEN_PARAMETER_NAME
    + r"|access_token|authorization|api[_-]?key|email|recipient"
    + r")=)[^&#\s]+",
    re.IGNORECASE,
)
_UNSUBSCRIBE_PATH_QUERY = re.compile(
    r"((?:/api/email-unsubscribe|/email/unsubscribe)\?)[^\s]+",
    re.IGNORECASE,
)
_EMAIL_ADDRESS = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z0-9-]{2,}\b",
    re.IGNORECASE,
)
_SENSITIVE_FIELD = re.compile(
    r"(?:token|authorization|email|recipient|payload|secret|api[_-]?key)",
    re.IGNORECASE,
)


class UnsubscribeTokenAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact_value(record.msg)
        record.args = _redact_value(record.args)
        if isinstance(record.exc_text, str):
            record.exc_text = _redact_sensitive_text(record.exc_text)
        return True


def _redact_value(value):
    if isinstance(value, str):
        return _redact_sensitive_text(value)
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {
            key: (
                "[REDACTED]"
                if isinstance(key, str) and _SENSITIVE_FIELD.search(key)
                else _redact_value(item)
            )
            for key, item in value.items()
        }
    return value


def _redact_sensitive_text(value: str) -> str:
    value = _UNSUBSCRIBE_PATH_QUERY.sub(r"\1[REDACTED]", value)
    value = _SENSITIVE_QUERY_PARAMETER.sub(r"\1[REDACTED]", value)
    return _EMAIL_ADDRESS.sub("[REDACTED_EMAIL]", value)
