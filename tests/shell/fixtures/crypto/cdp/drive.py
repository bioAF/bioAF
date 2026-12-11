"""Drive one transfer in a Chrome page over DevTools: ``python3 drive.py DEVTOOLS_HOST:PORT PAGE_URL STORE_BASE``.

Opens a new tab (or, with a fifth argument ``existing``, uses the first open tab; with ``held DIR``, opens and attaches to a
new tab, writes ``DIR/attached``, and waits for ``DIR/go`` before navigating, so the tab already has a DevTools client
when an observer starts) at PAGE_URL and runs ``transfer(STORE_BASE)`` there; prints its result. Uses the observer's own
loopback WebSocket client.
"""

import importlib.util
import json
import os
import sys
import time
import urllib.request

spec = importlib.util.spec_from_file_location("obs", sys.argv[4] if len(sys.argv) > 4 else "browser_tls_observer.py")
obs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(obs)

devtools, page, store = sys.argv[1:4]
# The page function to run: transfer (default) or cached.
function = os.environ.get("DRIVE_FUNCTION", "transfer")
if function not in ("transfer", "cached"):
    raise SystemExit("unknown DRIVE_FUNCTION")
version = json.loads(urllib.request.urlopen(f"http://{devtools}/json/version", timeout=10).read())
conn = obs._Socket(version["webSocketDebuggerUrl"], 30)
counter = [0]


def call(method, params=None, session=None):
    counter[0] += 1
    message = {"id": counter[0], "method": method, "params": params or {}}
    if session:
        message["sessionId"] = session
    conn.send(message)
    while True:
        reply = conn.receive()
        if reply and reply.get("id") == counter[0]:
            return reply.get("result", {})


existing = len(sys.argv) > 5 and sys.argv[5] == "existing"
held = sys.argv[6] if len(sys.argv) > 6 and sys.argv[5] == "held" else None
if existing:  # the tab Chrome started with, open before any observer attached
    pages = [t for t in call("Target.getTargets")["targetInfos"] if t["type"] == "page"]
    target = pages[0]["targetId"]
else:
    target = call("Target.createTarget", {"url": "about:blank"})["targetId"]
session = call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
if held:
    open(os.path.join(held, "attached"), "w").close()
    while not os.path.exists(os.path.join(held, "go")):
        time.sleep(0.1)
call("Page.enable", {}, session)
call("Page.navigate", {"url": page}, session)
time.sleep(1.5)
result = call(
    "Runtime.evaluate",
    {"expression": f"{function}({json.dumps(store)})", "awaitPromise": True, "returnByValue": True},
    session,
)
print(result.get("result", {}).get("value"))
if not existing:
    call("Target.closeTarget", {"targetId": target})
conn.close()
