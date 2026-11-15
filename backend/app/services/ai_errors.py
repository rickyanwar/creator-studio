"""Classify 9Router / provider errors that come from the account itself (ban, quota, auth)."""

ACCOUNT_ERROR_STATUS = {401, 403, 429}
ACCOUNT_ERROR_MARKERS = (
    "disabled in this account",
    "permission_denied",
    "resource has been exhausted",
    "token expired and refresh failed",
    "[401]",
    "[403]",
    "[429]",
)


class VisionAccountError(RuntimeError):
    """A vision call failed because of the provider account (ban, quota, auth); other models of the same engine will fail too."""


def is_account_error(exc_or_text, status_code: int | None = None) -> bool:
    if status_code in ACCOUNT_ERROR_STATUS:
        return True
    if exc_or_text is None:
        return False

    code = getattr(exc_or_text, "status_code", None)
    if code is None:
        response = getattr(exc_or_text, "response", None)
        if response is not None:
            code = getattr(response, "status_code", None)
    if code in ACCOUNT_ERROR_STATUS:
        return True

    text = str(exc_or_text).strip()
    if not text:
        return False

    text_lower = text.lower()
    return any(marker in text_lower for marker in ACCOUNT_ERROR_MARKERS)
