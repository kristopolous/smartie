#!/usr/bin/env python3
import sys, asyncio, json, os, time
action = None
BASE = os.path.dirname(__file__) or "."
KASA_CACHE = os.path.join(BASE, "kasa_cache.json")
TOKENS_FILE = os.path.join(BASE, "vue_tokens.json")
CONFIG_FILE = os.path.join(BASE, "config.json")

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
new_gateway = False
if "--via" in argv:
    i = argv.index("--via")
    add_gateway(argv[i + 1])
    del argv[i:i + 2]
    new_gateway = True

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

active = collect_devices(rescan=new_gateway)

def toggle(which, action):
    kind, obj = active[which]
    if kind == 'vue':
        state = not obj.outlet.outlet_on if action is None else (action == 'on')
        v.update_outlet(obj.outlet, state)
    else:
        from kasa import Device, DeviceConfig  # lazy
        async def _toggle():
            if _kasa_cred is None or getattr(obj, "_via", None):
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
            finally:
                # also for reused objects: their socket is tied to this loop
                await dev.disconnect()
        asyncio.run(_toggle())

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

def rescanner():
    global active
    print("Rescanning network for Kasa devices...")
    fresh = discover_kasa(force_rescan=True)
    vue_devs = [(k, o) for k, o in active if k == 'vue']
    alldevs = vue_devs + [("kasa", p) for p in fresh]
    active = [d for d in alldevs if namespace == ["all"] or d[0] in namespace]
    show_dev()

def process(i):
    global action
    if i.isnumeric():
        try:
            toggle(int(i), action)
        except Exception as e:
            print(f"  failed: {e}")
    elif i in ('p', '?'):
        show_dev()
    elif i == 'r':
        rescanner()
    elif i.startswith('via '):
        add_gateway(i.split(None, 1)[1].strip())
        rescanner()
    else:
        action = i
        print(f"action set to {i}")

def show_dev():
    labels = {'vue': 'emporia', 'kasa': 'kasa'}
    last = None
    for i, (kind, obj) in enumerate(active):
        if kind == 'kasa':
            section = "smart bulbs" if "Bulb" in str(getattr(obj, "device_type", "")) else "smart plugs"
        else:
            section = labels[kind]
        if section != last:
            if last is not None:
                print()
            if kind == 'kasa':
                print(f"  {section}")
            else:
                print(f"  {section}:")
            last = section
        try:
            on = bool(obj.outlet.outlet_on) if kind == 'vue' else bool(obj.is_on)
        except Exception:
            on = None  # not yet refreshed (fresh discovery); show neutral marker
        name = obj.device_name if kind == 'vue' else (obj.alias or f"kasa@{obj.host}")
        mark = '\u25A3' if on else ('\u25A1' if on is None else '\u25A2')
        print("    {} {} {}".format(i, mark, name))

show_dev()

if len(argv) > 1:
    for i in argv:
        process(i)
else:
    while True:
        try:
            process(input("> "))
        except (EOFError, KeyboardInterrupt):
            print("\nAlright! Bye bye")
            break
close_kasa()
