"""Forced SSH command on Shanghai. Return exactly one authorized OA storage part."""
import json
import os
import re
import sys
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

HOST = os.environ["OA_GATEWAY_HOST"]
UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def main():
    spec = json.loads(sys.stdin.buffer.readline(16385))
    url = urlsplit(spec["url"])
    size = spec["size"]
    if (url.scheme != "https" or url.netloc != HOST or url.fragment or not url.query
        or not re.fullmatch(r"/v1/storages/object/sign/subtitle-deliveries/" + UUID + "/" + UUID + "/" + UUID + r"\.mp4/part-[0-9]{4}", url.path)
        or type(size) is not int or not 1 <= size <= 4194304):
        return 2
    with build_opener(NoRedirect()).open(Request(url.geturl(), headers={"Accept-Encoding": "identity"}), timeout=60) as response:
        data = response.read(size + 1)
    if len(data) != size:
        return 3
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        sys.exit(1)
