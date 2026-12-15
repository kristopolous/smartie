#!/usr/bin/env python3
import sys, json, os, time
asyncio = None  # imported in main(): the thin client never needs it (~45ms)
action = None
BASE = os.path.dirname(__file__) or "."
KASA_CACHE = os.path.join(BASE, "kasa_cache.json")
TOKENS_FILE = os.path.join(BASE, "vue_tokens.json")
CONFIG_FILE = os.path.join(BASE, "config.json")
SOCK = os.path.join(BASE, ".plug.sock")

v = None
creds = None
pyem = None
_kasa_cred = None

def _get_vue_client():
    global v, creds, pyem
    if v is None:
        import pyemvue as pyem  # lazy: pyemvue drags in botocore (~1.9s)
        v = pyem.PyEmVue()
        with open(os.path.join(BASE, "keys.json")) as f:
            creds = json.load(f)["emporia_vue"]
    return v

def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None

def fast_vue_auth(cached):
    import jwt, types
    from pyemvue.auth import Auth, USER_POOL_URL
    from pyemvue.pyemvue import API_ROOT
    exp = jwt.decode(cached["access_token"], options={"verify_signature": False}).get("exp") or 0
    if exp < time.time() + 300:
        return False
    a = Auth.__new__(Auth)
    a.host = API_ROOT
    a.connect_timeout = v.connect_timeout
    a.read_timeout = v.read_timeout
    a.token_updater = None
    a.as_bearer = False
    a.max_retry_attempts = 5
    a.initial_retry_delay = 0.5
    a.max_retry_delay = 30.0
    a.pool_wellknown_jwks = None
    a._password = None
    a.cognito = types.SimpleNamespace(user_pool_url=USER_POOL_URL)
    a.tokens = {k: cached[k] for k in ("access_token", "id_token", "refresh_token")}
    v.auth = a
    return True

def vue_devices():
    """Return Emporia outlet devices, fast if cached tokens are still valid."""
    _get_vue_client()
    try:
        cached = load_json(TOKENS_FILE) or {}
        if all(k in cached for k in ("id_token", "access_token", "refresh_token")) and fast_vue_auth(cached):
            return [d for d in v.get_devices() if d.outlet is not None]
    except Exception:
        pass
    if not v.login(username=creds["username"], password=creds["password"], token_storage_file=TOKENS_FILE):
        raise RuntimeError("Emporia Vue login failed")
    return [d for d in v.get_devices() if d.outlet is not None]

def _broadcasts():
    """Per-interface broadcast addresses. On hosts whose default route is not
    the LAN (e.g. cellular), the default 255.255.255.255 leaves the wrong
    interface, so we target each real interface broadcast explicitly."""
    import socket, struct, fcntl
    out = set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _idx, name in socket.if_nameindex():
            try:
                b = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8919, struct.pack("256s", name.encode()))[20:24])
            except Exception:
                continue
            if b not in ("0.0.0.0", "127.0.0.1"):
                out.add(b)
    finally:
        s.close()
    return sorted(out) or ["255.255.255.255"]

def kasa_gateways():
    """Hosts (saved with `via HOST`) that have Kasa devices on a network of
    their own which we can't reach directly, e.g. a Pi running an access point."""
    return (load_json(CONFIG_FILE) or {}).get("kasa_via") or []

def add_gateway(host):
    cfg = load_json(CONFIG_FILE) or {}
    if host not in cfg.setdefault("kasa_via", []):
        cfg["kasa_via"].append(host)
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)

_SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]

# Runs on the gateway: broadcast the Kasa query on every interface except the
# one holding its default route, and print the addresses that answer.
_REMOTE_SCAN = r"""
import socket, struct, fcntl, json, time
skip = {"lo"}
for line in open("/proc/net/route").read().splitlines()[1:]:
    f = line.split()
    if f[1] == "00000000":
        skip.add(f[0])
key, pkt = 171, bytearray()
for b in b'{"system":{"get_sysinfo":{}}}':
    key ^= b
    pkt.append(key)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
s.settimeout(0.2)
targets = []
for _i, name in socket.if_nameindex():
    if name in skip:
        continue
    try:
        targets.append(socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8919, struct.pack("256s", name.encode()))[20:24]))
    except Exception:
        pass
seen = set()
for _ in range(3):
    for t in targets:
        try:
            s.sendto(bytes(pkt), (t, 9999))
        except Exception:
            pass
    end = time.time() + 0.6
    while time.time() < end:
        try:
            seen.add(s.recvfrom(4096)[1][0])
        except socket.timeout:
            pass
print(json.dumps(sorted(seen)))
"""

def gateway_scan(gw):
    """Addresses of Kasa devices on the gateway's own networks."""
    import subprocess
    try:
        r = subprocess.run(_SSH + [gw, "python3", "-"], input=_REMOTE_SCAN, capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout)
    except Exception:
        print(f"  warning: could not scan for kasa devices via {gw} (needs key-based ssh and python3 there)", file=sys.stderr)
        return []

def gateway_tunnel(gw, forwards):
    """(Re)start a background ssh to the gateway that forwards a local port to
    each device behind it. It lingers for 10 minutes so repeat runs are fast."""
    import subprocess
    sock = os.path.join(BASE, f".via-{gw}.sock")
    null = subprocess.DEVNULL
    subprocess.run(_SSH + ["-S", sock, "-O", "exit", gw], stdin=null, stdout=null, stderr=null)
    args = _SSH + ["-f", "-N", "-M", "-S", sock, "-o", "ControlPersist=600", "-o", "ExitOnForwardFailure=yes"]
    for port, ip in forwards.items():
        args += ["-L", f"127.0.0.1:{port}:{ip}:9999"]
    try:
        return subprocess.run(args + [gw], stdin=null, stdout=null, stderr=null, timeout=20).returncode == 0
    except Exception:
        return False

def _free_port(taken):
    import socket
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in taken:
            taken.add(port)
            return port

def _real_host(d):
    return (getattr(d, "_via", None) or {}).get("host") or d.host

def discover_kasa(force_rescan=False):
    async def run():
        from kasa import Discover, Device, DeviceConfig, Credentials  # lazy: kasa import is slow
        global _kasa_cred
        kasa_creds = (load_json(os.path.join(BASE, "keys.json")) or {}).get("tplink_kasa") or {}
        if kasa_creds:
            _kasa_cred = Credentials(username=kasa_creds["username"], password=kasa_creds["password"])
        by_type = lambda d: (0 if "Plug" in str(d.device_type) else 1, [int(p) for p in _real_host(d).split(".")])
        # Fast path: ask the hosts we already know about directly. Each answers
        # in ~100ms, whereas a broadcast always burns its whole window. If any
        # of them is missing, fall through to the broadcast to re-learn the LAN.
        # New devices are picked up by a rescan (r).
        entries = [e for e in load_json(KASA_CACHE) or [] if e.get("host")]
        cached = [e["host"] for e in entries if not e.get("via")]
        async def probe(host):
            try:
                dev = await Discover.discover_single(host, credentials=_kasa_cred, discovery_timeout=1)
                if _kasa_cred:
                    await dev.update()
                return dev
            except Exception:
                return None
        async def via_connect(e):
            # Device behind a gateway: talk to it through the ssh-forwarded port.
            try:
                dev = await Device.connect(config=DeviceConfig(host="127.0.0.1", port_override=e["port"], timeout=5))
                await dev.disconnect()  # the socket is tied to this event loop
                dev._via = {k: e[k] for k in ("host", "via", "port")}
                return dev
            except Exception:
                return None
        def tunnel(gw, ents):
            return asyncio.to_thread(gateway_tunnel, gw, {e["port"]: e["host"] for e in ents if e.get("via") == gw})
        if entries and not force_rescan:
            ask = lambda e: via_connect(e) if e.get("via") else probe(e["host"])
            devs = await asyncio.gather(*(ask(e) for e in entries))
            # A via device that didn't answer usually just means the tunnel
            # has expired: bring it back up and ask those again.
            down = {e["via"] for e, d in zip(entries, devs) if d is None and e.get("via")}
            if down:
                await asyncio.gather(*(tunnel(gw, entries) for gw in down))
                redo = [i for i, e in enumerate(entries) if e.get("via") in down]
                for i, d in zip(redo, await asyncio.gather(*(via_connect(entries[i]) for i in redo))):
                    devs[i] = d
            if all(devs):
                return sorted(devs, key=by_type)
        # Broadcast enumerate the plug IPs. A forced rescan (r) uses a longer
        # window to sweep the subnet more thoroughly.
        timeout = 5 if force_rescan else 2
        gws = kasa_gateways()
        async def scan_gateways():
            return await asyncio.gather(*(asyncio.to_thread(gateway_scan, gw) for gw in gws))
        behind, *results = await asyncio.gather(scan_gateways(), *(
            Discover.discover(target=t, discovery_timeout=timeout, discovery_packets=4)
            for t in _broadcasts()
        ), return_exceptions=True)
        found = {}
        for raw in results:
            if isinstance(raw, Exception):
                continue
            for d in raw.values():
                dt = str(getattr(d, "device_type", ""))
                # this is a plug script; skip cameras/hubs/etc
                if "Plug" not in dt and "Bulb" not in dt:
                    continue
                found.setdefault(d.host, d)
        # Ask directly: hosts we knew about that the broadcast happened to
        # miss, and hosts whose broadcast reply carried no name. A direct
        # query returns full info.
        extra = set(cached) | {h for h, d in found.items() if not getattr(d, "alias", None)}
        extra = sorted(extra)
        for h, d in zip(extra, await asyncio.gather(*(probe(h) for h in extra))):
            dt = str(getattr(d, "device_type", ""))
            if d is not None and ("Plug" in dt or "Bulb" in dt):
                found[h] = d
        # The broadcast is unreliable for name/on-state on KLAP (EP10) plugs, so
        # auth-connect each one in parallel for a guaranteed alias, live state,
        # and a controllable object. Creds are only needed here, not at runtime.
        if _kasa_cred:
            cred = _kasa_cred
            async def conn(host):
                try:
                    dev = await Device.connect(config=DeviceConfig(host=host, credentials=cred, timeout=8))
                    await dev.update()
                    return dev
                except Exception:
                    return found[host]
            found = dict(zip(found, await asyncio.gather(*(conn(h) for h in found))))
        # Devices behind a saved gateway: give each a local port (kept stable
        # across rescans), tunnel to them, and connect through the tunnel.
        ports = {(e["via"], e["host"]): e["port"] for e in entries if e.get("via")}
        taken = set(ports.values())
        via_entries = [
            {"host": ip, "via": gw, "port": ports.get((gw, ip)) or _free_port(taken)}
            for gw, ips in zip(gws, [] if isinstance(behind, Exception) else behind) for ip in ips
        ]
        await asyncio.gather(*(tunnel(gw, via_entries) for gw in {e["via"] for e in via_entries}))
        via_devs = [d for d in await asyncio.gather(*(via_connect(e) for e in via_entries))
                    if d is not None and ("Plug" in str(d.device_type) or "Bulb" in str(d.device_type))]
        devices = sorted(list(found.values()) + via_devs, key=by_type)
        with open(KASA_CACHE, "w") as f:
            json.dump([{**(getattr(d, "_via", None) or {"host": d.host}), "alias": d.alias} for d in devices], f, indent=2)
        return devices
    return asyncio.run(run())

def parse_namespace(argv):
    if "-n" in argv or "--namespace" in argv:
        fl = "--namespace" if "--namespace" in argv else "-n"
        i = argv.index(fl) + 1
        val = argv[i]
        del argv[i:i + 2]
        return [val.lower()]
    return ["all"]

argv = list(sys.argv[1:])
namespace = parse_namespace(argv)
active = []
LOCK = None  # threading.Lock, set in main(): one thing at a time touches the devices

def collect_devices(rescan=False):
    async def run():
        want_kasa = "kasa" in namespace or namespace == ["all"]
        want_vue = "vue" in namespace or namespace == ["all"]
        # create_task so both start now; a bare to_thread() coroutine doesn't
        # run until awaited, which made these two sequential.
        kasa_task = asyncio.create_task(asyncio.to_thread(discover_kasa, rescan)) if want_kasa else None
        vue_task = asyncio.create_task(asyncio.to_thread(vue_devices)) if want_vue else None
        try:
            vue_devs = [("vue", d) for d in await vue_task] if vue_task else []
        except Exception as e:
            print(f"  warning: emporia vue unavailable ({e})", file=sys.stderr)
            vue_devs = []
        kasa_devs = [("kasa", d) for d in await kasa_task] if kasa_task else []
        return kasa_devs + vue_devs
    return asyncio.run(run())

def _tunnels_up(gws):
    for gw in gws:
        gateway_tunnel(gw, {o._via["port"]: o._via["host"] for k, o in active
                            if k == 'kasa' and (getattr(o, "_via", None) or {}).get("via") == gw})

def toggle(which, action):
    kind, obj = active[which]
    if kind == 'vue':
        state = not obj.outlet.outlet_on if action is None else (action == 'on')
        v.update_outlet(obj.outlet, state)
    else:
        from kasa import Device, DeviceConfig  # lazy
        via = getattr(obj, "_via", None)
        async def _toggle():
            if _kasa_cred is None or via:
                dev, own = obj, False
            else:
                # Discovery objects are bound to a closed event loop, so reconnect
                # fresh in this loop (by host) to issue the command reliably.
                dev = await Device.connect(config=DeviceConfig(host=obj.host, credentials=_kasa_cred, timeout=8))
                own = True
            try:
                if action is None:
                    await dev.update()
                    await (dev.turn_off() if dev.is_on else dev.turn_on())
                else:
                    await (dev.turn_on() if action == 'on' else dev.turn_off())
                try:
                    await obj.update()  # so the list shows the new state
                except Exception:
                    pass
            finally:
                # also for reused objects: their socket is tied to this loop
                await dev.disconnect()
                if own:
                    await obj.disconnect()
        try:
            asyncio.run(_toggle())
        except Exception:
            if not via:
                raise
            _tunnels_up({via["via"]})  # tunnel to the gateway expired: reopen, retry
            asyncio.run(_toggle())

def refresh_kasa():
    """Re-read live state from every Kasa device (in parallel)."""
    devs = [o for k, o in active if k == 'kasa']
    async def one(obj):
        try:
            await asyncio.wait_for(obj.update(), 3)
            return True
        except Exception:
            return False
        finally:
            try:
                await obj.disconnect()
            except Exception:
                pass
    async def run():
        return await asyncio.gather(*(one(o) for o in devs))
    if not devs:
        return
    ok = asyncio.run(run())
    _tunnels_up({o._via["via"] for o, good in zip(devs, ok) if not good and getattr(o, "_via", None)})

# ---- notifications: flash a bulb in a colour, then put it back as it was

COLORS = {"red": (0, 100), "orange": (30, 100), "yellow": (60, 100), "green": (120, 100),
          "cyan": (180, 100), "blue": (240, 100), "purple": (275, 100), "pink": (320, 100),
          "white": (0, 0)}
_LIGHT_KEYS = ("hue", "saturation", "color_temp", "brightness")

def parse_color(color):
    """A colour name, or a hue in degrees (0-360)."""
    color = str(color or "red").lower()
    if color in COLORS:
        return COLORS[color]
    try:
        return (int(color) % 360, 100)
    except ValueError:
        raise ValueError(f"unknown colour {color!r} (try {', '.join(COLORS)} or a hue 0-360)")

def resolve(target):
    """Device index from a number or a (case-insensitive) device name."""
    if str(target).isnumeric():
        i = int(target)
        if not 0 <= i < len(active):
            raise ValueError(f"no device {i}")
        return i
    hits = [d["index"] for d in describe() if d["name"].lower() == str(target).lower()]
    if not hits:
        raise ValueError(f"no device named {target!r}")
    return hits[0]

def bulb(i):
    kind, obj = active[i]
    if kind != 'kasa' or "Bulb" not in str(getattr(obj, "device_type", "")):
        raise ValueError(f"device {i} is not a bulb")
    return obj

def _light(obj, state=None):
    """Read (state=None) or set a bulb's raw light state. Call with LOCK held."""
    async def run():
        try:
            if state is None:
                return await obj.get_light_state()
            return await obj._set_light_state(state, transition=0)
        finally:
            await obj.disconnect()
    try:
        return asyncio.run(run())
    except Exception:
        via = getattr(obj, "_via", None)
        if not via:
            raise
        _tunnels_up({via["via"]})
        return asyncio.run(run())

def light_snapshot(obj):
    """What to send later to put the bulb back exactly as it is now. For a
    bulb that is off, that includes the state it would switch on with."""
    st = _light(obj)
    src = st if st.get("on_off") else st.get("dft_on_state", {})
    return {"on_off": 1 if st.get("on_off") else 0, **{k: src[k] for k in _LIGHT_KEYS if k in src}}

def light_restore(obj, saved):
    """Undo a notification. Call with LOCK held."""
    if saved["on_off"]:
        _light(obj, saved)
    else:
        # A bulb only remembers "what to switch on as" from a state it was
        # actually on in, so show the old state for an instant, then go dark.
        _light(obj, {**saved, "on_off": 1})
        _light(obj, {"on_off": 0})

def flash(obj, hs, count):
    """Blink the bulb `count` times. Takes LOCK per step, so other commands
    can run in between."""
    for _ in range(count):
        with LOCK:
            _light(obj, {"on_off": 1, "hue": hs[0], "saturation": hs[1], "color_temp": 0, "brightness": 100})
        time.sleep(0.35)
        with LOCK:
            _light(obj, {"on_off": 0})
        time.sleep(0.25)

def notify_now(i, color, count):
    """Snapshot, flash, restore: all in this thread."""
    obj, hs = bulb(i), parse_color(color)
    with LOCK:
        saved = light_snapshot(obj)
    try:
        flash(obj, hs, count)
    finally:
        with LOCK:
            light_restore(obj, saved)

def close_kasa():
    async def run():
        for kind, obj in active:
            if kind == 'kasa':
                try:
                    await obj.disconnect()
                except Exception:
                    pass
    kasa_present = any(k == 'kasa' for k, _ in active)
    if kasa_present:
        asyncio.run(run())

def rescan():
    global active
    fresh = discover_kasa(force_rescan=True)
    vue_devs = [(k, o) for k, o in active if k == 'vue']
    alldevs = [("kasa", p) for p in fresh] + vue_devs
    active = [d for d in alldevs if namespace == ["all"] or d[0] in namespace]

def describe():
    """The device list as plain data: what gets printed, and what --serve sends."""
    out = []
    for i, (kind, obj) in enumerate(active):
        if kind == 'kasa':
            section = "smart bulbs" if "Bulb" in str(getattr(obj, "device_type", "")) else "smart plugs"
        else:
            section = "emporia:"
        try:
            on = bool(obj.outlet.outlet_on) if kind == 'vue' else bool(obj.is_on)
        except Exception:
            on = None  # not yet refreshed (fresh discovery); show neutral marker
        name = obj.device_name if kind == 'vue' else (obj.alias or f"kasa@{obj.host}")
        out.append({"index": i, "section": section, "name": name, "on": on})
    return out

def render(items):
    last = None
    for d in items:
        if d["section"] != last:
            if last is not None:
                print()
            print(f"  {d['section']}")
            last = d["section"]
        mark = '▣' if d["on"] else ('□' if d["on"] is None else '▢')
        print("    {} {} {}".format(d["index"], mark, d["name"]))

# ---- server: keep the devices in memory and answer JSON-RPC on a unix socket

def rpc(method, **params):
    import socket
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(60)
    s.connect(SOCK)
    with s, s.makefile("rw") as f:
        f.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n")
        f.flush()
        resp = json.loads(f.readline())
    if "error" in resp:
        raise RuntimeError(resp["error"]["message"])
    return resp["result"]

KASA_POLL, VUE_POLL = 10, 60  # seconds between background state refreshes

def serve():
    global active
    import socket, threading
    try:
        rpc("list")
        sys.exit("plug.py --serve is already running")
    except (OSError, ValueError):
        pass
    active = collect_devices()
    lock = LOCK

    # Bulbs mid-notification, by address: {"saved": state to restore, "jobs": [...]}.
    # Overlapping notifications for one bulb queue up behind a single snapshot,
    # so the bulb always ends up as it was before the first of them.
    flashing = {}

    def notify(i, color, count):  # LOCK held
        obj, hs = bulb(i), parse_color(color)
        key = _real_host(obj)
        if key in flashing:
            flashing[key]["jobs"].append((hs, count))
            return
        f = flashing[key] = {"saved": light_snapshot(obj), "jobs": [(hs, count)]}
        def work():
            while True:
                with lock:
                    if not f["jobs"]:
                        try:
                            light_restore(obj, f["saved"])
                        except Exception as e:
                            print(f"  could not restore {key}: {e}", file=sys.stderr)
                        del flashing[key]
                        return
                    job = f["jobs"].pop(0)
                try:
                    flash(obj, *job)
                except Exception as e:
                    print(f"  notify {key} failed: {e}", file=sys.stderr)
        threading.Thread(target=work, daemon=True).start()

    def poll():
        last_vue = time.time()
        while True:
            time.sleep(KASA_POLL)
            try:
                with lock:
                    refresh_kasa()
                if time.time() - last_vue >= VUE_POLL and any(k == 'vue' for k, _ in active):
                    last_vue = time.time()
                    # also renews the Emporia login when its token is about to expire
                    fresh = {d.device_gid: d for d in vue_devices()}
                    with lock:
                        active[:] = [(k, fresh.get(o.device_gid, o)) if k == 'vue' else (k, o) for k, o in active]
            except Exception as e:
                print(f"  refresh failed: {e}", file=sys.stderr)
    threading.Thread(target=poll, daemon=True).start()

    def handle(method, params):
        if method == "toggle":
            i = params["index"]
            if not 0 <= i < len(active):
                raise ValueError(f"no device {i}")
            f = flashing.get(_real_host(active[i][1])) if active[i][0] == 'kasa' else None
            if f:
                # mid-notification: change what it gets restored to instead
                act = params.get("action")
                f["saved"]["on_off"] = (0 if f["saved"]["on_off"] else 1) if act is None else int(act == 'on')
            else:
                toggle(i, params.get("action"))
            return describe()[i]
        if method == "notify":
            notify(resolve(params["target"]), params.get("color"), int(params.get("count") or 3))
            return "ok"
        if method == "rescan":
            rescan()
        elif method == "via":
            add_gateway(params["host"])
            rescan()
        elif method != "list":
            raise ValueError(f"unknown method {method}")
        return describe()

    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = socket.socket(socket.AF_UNIX)
    old = os.umask(0o077)
    srv.bind(SOCK)
    os.umask(old)
    srv.listen(8)
    import signal
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so `kill` cleans up too
    print(f"serving {len(active)} devices on {SOCK}", flush=True)
    try:
        while True:
            conn, _ = srv.accept()
            conn.settimeout(5)
            try:
                with conn, conn.makefile("rw") as f:
                    req = {}
                    try:
                        req = json.loads(f.readline())
                        with lock:
                            resp = {"result": handle(req.get("method"), req.get("params") or {})}
                    except Exception as e:
                        resp = {"error": {"code": -32000, "message": str(e) or type(e).__name__}}
                    f.write(json.dumps({"jsonrpc": "2.0", "id": req.get("id"), **resp}) + "\n")
                    f.flush()
            except OSError:
                pass
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        os.unlink(SOCK)
        close_kasa()

# ---- front end: the same commands either way, run here or sent to the server

class Local:
    def list(self):
        return describe()
    def toggle(self, i, action):
        toggle(i, action)
    def rescan(self):
        rescan()
        return describe()
    def via(self, host):
        add_gateway(host)
        return self.rescan()

class Remote:
    def list(self):
        return rpc("list")
    def toggle(self, i, action):
        rpc("toggle", index=i, action=action)
    def rescan(self):
        return rpc("rescan")
    def via(self, host):
        return rpc("via", host=host)

def process(be, i):
    global action
    if i.isnumeric():
        try:
            be.toggle(int(i), action)
        except Exception as e:
            print(f"  failed: {e}")
    elif i in ('p', '?'):
        render(be.list())
    elif i == 'r':
        print("Rescanning network for Kasa devices...")
        render(be.rescan())
    elif i.startswith('via '):
        print("Rescanning network for Kasa devices...")
        render(be.via(i.split(None, 1)[1].strip()))
    else:
        action = i
        print(f"action set to {i}")

def main():
    global asyncio, active, LOCK
    new_gateway = None
    if "--via" in argv:
        i = argv.index("--via")
        new_gateway = argv[i + 1]
        del argv[i:i + 2]
    serving = "--serve" in argv
    if serving:
        argv.remove("--serve")

    if argv and argv[0] == "notify":
        # plug.py notify <index or name> [colour] [times]
        if len(argv) < 2:
            sys.exit("usage: plug.py notify <index or name> [colour] [times]")
        target, color, count = argv[1], (argv[2:3] or ["red"])[0], int((argv[3:4] or [3])[0])
        try:
            try:
                rpc("notify", target=target, color=color, count=count)
            except OSError:  # no server: do it here, the slow way
                import asyncio, threading
                LOCK = threading.Lock()
                active = collect_devices()
                notify_now(resolve(target), color, count)
                close_kasa()
        except (RuntimeError, ValueError) as e:
            sys.exit(f"notify failed: {e}")
        return

    be = None
    if not serving and namespace == ["all"]:
        # A running `plug.py --serve` already holds every device: just ask it.
        try:
            items = rpc("via", host=new_gateway) if new_gateway else rpc("list")
            be = Remote()
        except (OSError, ValueError):
            pass
    if be is None:
        import asyncio, threading
        LOCK = threading.Lock()
        if new_gateway:
            add_gateway(new_gateway)
        if serving:
            return serve()
        active = collect_devices(rescan=bool(new_gateway))
        be, items = Local(), describe()

    render(items)
    if argv:
        for i in argv:
            process(be, i)
    else:
        while True:
            try:
                process(be, input("> "))
            except (EOFError, KeyboardInterrupt):
                print("\nAlright! Bye bye")
                break
    if isinstance(be, Local):
        close_kasa()

main()
