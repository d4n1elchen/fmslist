import re

FMS_BASE_URL = "https://findmestore.thinkr.jp"
BREAK_TIME = 2.0
RETRY_PERIOD = 15.0
MAX_RETRY_WAIT = 180.0
MAX_RETRIES = 5
REQUEST_TIMEOUT = 30.0


def fix_json(json_str: str) -> str:
    """Fixes the JSON string by replacing empty 'id' fields with null."""
    return re.sub(r":\s*(,|\})", f": null\\1", json_str)
