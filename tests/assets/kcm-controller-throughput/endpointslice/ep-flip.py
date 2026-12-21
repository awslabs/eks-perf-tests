#!/usr/bin/env python3
"""EndpointSlice controller test, Scale step (an Exec step of config.yaml).

Sets the label active=<true|false> on the "pc" pod of every test Service in the <prefix>-<n> namespaces. Lists those
pods once, writes the half-wave's start time to <start file> (ep-wait.py times the half-wave from it), then sends one
merge patch of the label per pod from <threads> threads at once, with no rate limit, so a half-wave is a burst. Each
patch is one API request (no GET first), and only the label is sent. kubectl is used only to read the kubeconfig and
for the list; it limits each process to 5 requests per second, which would make the patches slower than the
controller. Each thread keeps one connection open. Exits 1 if any patch fails.
Usage: ep-flip.py <true|false> <namespace prefix> <start file> [threads]   env: KUBECONFIG
"""
import base64
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import http.client
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

value, prefix, start_file = sys.argv[1], sys.argv[2], sys.argv[3]
threads = int(sys.argv[4]) if len(sys.argv) > 4 else 100
if value not in ("true", "false"):
    sys.exit("usage: ep-flip.py <true|false> <namespace prefix> <start file> [threads]")


def kubectl(*args):
    return subprocess.run(["kubectl", "--request-timeout=60s", *args], capture_output=True, text=True, check=True).stdout


cfg = json.loads(kubectl("config", "view", "--raw", "--minify", "-o", "json"))
cluster, user = cfg["clusters"][0]["cluster"], cfg["users"][0]["user"]
server = cluster["server"].rstrip("/")
ctx = ssl.create_default_context()
if cluster.get("certificate-authority-data"):
    ctx.load_verify_locations(cadata=base64.b64decode(cluster["certificate-authority-data"]).decode())
elif cluster.get("certificate-authority"):
    ctx.load_verify_locations(cafile=cluster["certificate-authority"])
if user.get("token"):
    token = user["token"]
elif user.get("exec"):
    ex = user["exec"]
    env = dict(os.environ, **{e["name"]: e["value"] for e in ex.get("env") or []})
    token = json.loads(subprocess.run([ex["command"], *(ex.get("args") or [])], capture_output=True, text=True,
                                      check=True, env=env).stdout)["status"]["token"]
else:
    sys.exit("ep-flip.py: the kubeconfig has no token or exec credential")

pods = json.loads(kubectl("get", "pods", "--all-namespaces", "-l", "group=ep-test,role=pc", "-o", "json"))["items"]
targets = [(p["metadata"]["namespace"], p["metadata"]["name"]) for p in pods
           if re.fullmatch(rf"{re.escape(prefix)}-[0-9]+", p["metadata"]["namespace"])]
if not targets:
    sys.exit(f"ep-flip.py: no pc pods in {prefix}-<n> namespaces")
body = json.dumps({"metadata": {"labels": {"active": value}}}).encode()
failed, lock = [], threading.Lock()


host = urllib.parse.urlsplit(server)
local = threading.local()


def patch(target):
    """One PATCH on this thread's own keep-alive connection (opened once), so there is no TLS handshake per pod."""
    ns, name = target
    path = f"{host.path}/api/v1/namespaces/{ns}/pods/{urllib.parse.quote(name)}?timeout=30s"
    headers = {"Content-Type": "application/merge-patch+json", "Authorization": f"Bearer {token}",
               "Accept": "application/json"}
    for attempt in (1, 2):  # a second try only on a dropped keep-alive connection, which is not a failed patch
        if getattr(local, "conn", None) is None:
            local.conn = http.client.HTTPSConnection(host.hostname, host.port or 443, context=ctx, timeout=30)
        try:
            local.conn.request("PATCH", path, body=body, headers=headers)
            resp = local.conn.getresponse()
            data = resp.read()
            if resp.status >= 300:
                with lock:
                    failed.append(f"{ns}/{name}: HTTP {resp.status} {data[:120]!r}")
            return
        except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as err:
            local.conn.close()
            local.conn = None
            if attempt == 2:
                with lock:
                    failed.append(f"{ns}/{name}: {err}")
        except Exception as err:  # noqa: BLE001 - every failure counts, reported once below
            local.conn.close()
            local.conn = None
            with lock:
                failed.append(f"{ns}/{name}: {str(err)[:120]}")
            return


with open(start_file, "w") as f:
    f.write(str(time.time()))
t0 = time.time()
with ThreadPoolExecutor(max_workers=threads) as pool:
    list(pool.map(patch, targets))
print(f"pods labeled active={value}: {len(targets) - len(failed)} of {len(targets)} in {time.time() - t0:.1f}s",
      flush=True)
if failed:
    print("failed: " + "; ".join(failed[:5]), flush=True)
    sys.exit(1)
