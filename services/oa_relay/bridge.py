"""Bridge a local Unix socket to the pinned Shanghai forced command."""
import json
import os
import subprocess
import sys

ROOT = "/var/lib/lighthouse-oa-relay/"
args = ["ssh", "-F", "/dev/null", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=yes", "-o",
        "UserKnownHostsFile=" + ROOT + "known_hosts", "-i", ROOT + "id", "oa-part-relay@" + os.environ["OA_RELAY_HOST"]]
try:
    line = sys.stdin.buffer.readline(16385)
    if len(line) > 16384:
        raise ValueError("input")
    size = json.loads(line)["size"]
    if type(size) is not int or not 1 <= size <= 4194304:
        raise ValueError("size")
    result = subprocess.run(args, input=line, capture_output=True, timeout=85, check=True)
    if len(result.stdout) != size:
        raise ValueError("size")
    sys.stdout.buffer.write(result.stdout)
except Exception as exc:
    print(type(exc).__name__, file=sys.stderr)
    sys.exit(1)
