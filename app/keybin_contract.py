"""Load the request templates supplied by an approved Keybin operator."""

import json
import re
from pathlib import Path


def load(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        header = data["token_header"]
        if (not re.fullmatch(r"[A-Za-z0-9-]{1,64}", header)
                or header.lower() in {"host", "accept", "content-length", "cookie"}):
            raise ValueError
        for operation, placeholder in (("product", "{id}"), ("catalog", "{page}")):
            route = data[operation]["path"]
            query = data[operation]["query"]
            if (route.count(placeholder) + query.count(placeholder) != 1
                    or not re.fullmatch(r"/[A-Za-z0-9_./-]+", route.replace(placeholder, "x"))
                    or route.startswith("//") or ".." in route
                    or not re.fullmatch(r"[A-Za-z0-9_.=&%+-]*", query.replace(placeholder, "1"))):
                raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        raise ValueError("The operator's Keybin request contract is missing or invalid") from None
    return data
