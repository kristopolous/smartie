# smartie

Personal project to control Emporia Vue outlets and Kasa smart plugs from a single CLI.

## Usage

```bash
python3 plug.py          # interactive mode
python3 plug.py 0 on     # turn device 0 on
python3 plug.py 1 off    # turn device 1 off
python3 plug.py 0 1 off  # turn device 0 on, device 1 off
```

In interactive mode, type a number to toggle, `on`/`off` to set action for subsequent numbers, `p` or `?` to list devices.

### Server mode

Every run normally has to load the libraries, find the devices and ask Emporia's cloud for state, which takes about a second. To skip all that, leave a server running:

```bash
python3 plug.py --serve
```

While it is up, the same `plug.py` commands talk to it over a unix socket (`.plug.sock`) and return in a few hundredths of a second. It refreshes Kasa state every 10 seconds and Emporia every 60. Without it, `plug.py` works as before.

The socket speaks JSON-RPC 2.0, one request per line, so anything can drive it:

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"toggle","params":{"index":9,"action":"on"}}' | nc -U .plug.sock
```

Methods: `list`, `toggle` (`index`, optional `action` of `on`/`off`), `rescan`, `via` (`host`).

### Notifications

Flash a bulb in a colour, then put it back exactly as it was (brightness, colour, on or off):

```bash
python3 plug.py notify closet green     # by name or index; 3 flashes by default
python3 plug.py notify 7 blue 5         # colour, then number of flashes
make; python3 plug.py notify closet red # e.g. when a long job finishes
```

Colours: red, orange, yellow, green, cyan, blue, purple, pink, white, or a hue in degrees (0-360). Bulbs only, so a plug is never switched by accident. With the server running the command returns immediately; several notifications for one bulb queue up and it is restored once at the end. Over JSON-RPC: method `notify` with `target`, `color`, `count`.

### Devices behind another machine

If some Kasa devices sit on a network only another machine can reach (say a Pi running its own access point), save that machine once with `python3 plug.py --via pi.local`, or `via pi.local` at the prompt. It needs key-based ssh and `python3` there.

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Create `keys.json` with your Emporia Vue credentials (it's in `.gitignore`):
```json
{
  "emporia_vue": {
    "username": "you@email.com",
    "password": "your-password"
  }
}
```

## Disclaimer

Very DIY. Works for my setup. YMMV. Fork and hack as needed.
