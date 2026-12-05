# Simulated Samsung TV

A stand-in for a Samsung (Tizen) TV in developer mode, plus a stand-in for
Samsung's account sign-in and certificate service, for testing Helm's Samsung
support without a real TV. It is a test tool only; it isn't part of Helm's
builds.

## What it does like a real TV

- **Port 8001**: the TV's REST API (`/api/v2/`): name, model, MAC, developer mode and Host PC IP.
- **Port 8002**: the secure remote. The TV asks "Allow Helm to connect?" on first connect, then hands out a token. It handles keys, typing, the app list and opening apps.
- **Port 26101**: sdbd. It only listens after a restart with developer mode on, only accepts the Host PC IP, and serves one computer at a time. It supports `capability`, `getduid`, file push, `vd_appinstall` / `vd_applist` / `vd_appuninstall` / `was_execute`, with the TV's real output and error codes.
- **Install checks**: it verifies every file digest, both signatures, the certificate chain, the TV's DUID in the distributor certificate, and partner level for partner apps. It refuses apps for newer Tizen versions and a different author over an installed app.
- **Wake-on-LAN**: on UDP port 9 (`--wol-port`).
- **Port 8090**: the TV's "screen": open it in a browser to watch apps open, answer Allow/Deny, flip developer mode and restart the TV.
- **Port 8095**: simulated Samsung sign-in and certificate service, with its own CA that the simulated TV trusts.

## Running it

Needs `cryptography` and `lxml` (`pip install cryptography lxml`).

```bash
python3 samsung_sim.py --tizen 7.0
```

It prints the three settings that point Helm at the simulated Samsung service:

```bash
HELM_SAMSUNG_SIGNIN_URL=http://<ip>:8095/accounts/signInGate \
HELM_SAMSUNG_CERT_URL=http://<ip>:8095 \
HELM_SAMSUNG_CA_DIR=/tmp/helm-samsung-sim-ca \
python3 menubar.py
```

Then connect Helm to the IP the simulator prints. Without those settings Helm
talks to the real Samsung services, which is what a real TV needs.

## Tests

- `test_e2e.py`: Helm's server code against the simulator, 48 checks (detection, developer mode problems, pairing, keys, typing, sign-in, certificates, installs, updates, partner apps, errors, uninstall, wake).
- `ui_test.py` with `dev_server.py`: clicks through the Mac app's page in a real browser (Playwright), 36 checks, with screenshots.

Ports 8001, 8002 and 26101 are fixed (Helm uses them for real TVs), so run
one simulator per computer.
