<h1 align="center">Welcome to logpose 👋</h1>

<p align="center">
  <img src="assets/logo.png" alt="logpose" width="220">
</p>

<p align="center">
  <img alt="Docker Compose" src="https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white">
  <img alt="privoxy" src="https://img.shields.io/badge/router-privoxy-6E4C13">
  <img alt="gluetun" src="https://img.shields.io/badge/vpn-gluetun-0A7E8C">
  <img alt="Shell" src="https://img.shields.io/badge/shell-POSIX%20sh-4EAA25?logo=gnubash&logoColor=white">
  <img alt="Tests" src="https://img.shields.io/badge/tests-sh%20tests%2Frun.sh-brightgreen">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-yellow.svg"></a>
</p>

> A local egress router. Each browser or tool points at a **profile** port, and the profile decides, per domain, whether the request goes **direct** or through one of your **upstreams**: the bundled VPN container (gluetun, any provider) or any HTTP/SOCKS5 proxy you add.

Like the three-needle Log Pose, each route points to its own island. 🧭

```
Browser A ─► 127.0.0.1:3128 (profile browser-a) ─┐            ┌─► vpn ──────► VPN provider (gluetun)
Browser B ─► 127.0.0.1:3129 (profile browser-b) ─┼─► router ──┼─► my-proxy ─► any HTTP/SOCKS5 proxy
terminal  ─► HTTPS_PROXY=...:3128               ─┘            └─► direct
```

## ✨ Features

- 🗺️ **Per-profile routing**: the same domain can go through different upstreams in different browsers.
- 🚪 **Direct by default**: only the domains you list are routed.
- 🛑 **Fail-closed**: a listed domain whose upstream is down fails; it never falls back to direct.
- 🔌 **Bring your own upstreams**: declare any HTTP or SOCKS5 proxy by name, no code changes.
- 🔒 **Loopback only**: only the router is published; upstream containers are reachable only from it.
- 🌐 **No DNS leaks**: routed domains are resolved by their upstream, not by your Mac.
- 🔁 **Any VPN provider**: switching provider only changes `vpn.env`.

## 📦 Install

```sh
cp .env.example .env               # optional settings
cp vpn.env.example vpn.env         # VPN provider and credentials
cp -R config.example config        # upstreams and profiles
docker compose up -d --build
```

`.env`, `vpn.env`, `config/` and `compose.local.yml` are gitignored: your routes, domains and credentials never enter the repository.

## 🚀 Usage

Check health and the exit IP of each route:

```sh
sh scripts/check.sh
```

### Upstreams

`config/upstreams.conf` declares where traffic can go, one per line:

```
# name      type     address
vpn         http     vpn:8888
my-proxy    socks5   my-proxy:1080
```

- `type`: `http` or `socks5` (SOCKS5 resolves DNS remotely).
- `address`: a compose service name or any address the router can reach.

### Profiles

One directory per profile under `config/profiles/`:

```
config/profiles/browser-a/port          3128
config/profiles/browser-a/vpn.txt       domains sent through "vpn"
config/profiles/browser-a/my-proxy.txt  domains sent through "my-proxy"
```

- `port`: a free port in 3128-3135 (the published range).
- `<upstream>.txt`: one entry per line; `example.com` also covers its subdomains (`*.example.com` means the same), an IPv4 address such as `10.0.0.5` matches only itself, and an optional `:port` (`10.0.0.5:8080`, `api.example.com:8443`) limits the rule to that port. `#` starts a comment. The file name must match an upstream.
- A domain may appear only once per profile.

### Adding proxy containers

Put extra containers in `compose.local.yml` (start from `compose.local.example.yml`), enable it with `COMPOSE_FILE=compose.yml:compose.local.yml` in `.env`, and declare each one in `config/upstreams.conf`. A container defined in another repository can be pulled in as is with `include:`, plus an override that stops publishing its ports.

Apply config changes with `docker compose restart router`. An invalid profile stops the router with the reason in `docker logs logpose-router`, instead of running with partial rules.

### Pointing clients at a profile

| Client | How |
| --- | --- |
| 🦊 Firefox | Each profile has its own proxy settings: Settings → Network Settings → Manual proxy, HTTP proxy `127.0.0.1` port `3129`, "Also use this proxy for HTTPS". |
| 🌐 Chrome / Brave / Edge | Profiles in one instance share the system proxy, so start a separate instance: `open -na "Google Chrome" --args --user-data-dir="$HOME/.chrome-nb" --proxy-server=http://127.0.0.1:3128` |
| 💻 Terminal | `HTTPS_PROXY=http://127.0.0.1:3128` (and `HTTP_PROXY`). |

### Switching VPN provider

Edit `vpn.env` only (see the examples there and the [gluetun wiki](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers)), then `docker compose up -d vpn`. gluetun keeps its own firewall kill switch.

## 🧪 Run tests

```sh
sh tests/run.sh                        # generator tests + Docker smoke test
LOGPOSE_SKIP_DOCKER=1 sh tests/run.sh  # generator tests only
```

## 👤 Author

**Jose Guerrero**

## 🙏 Credits

Log Pose artwork by **Starlight** (© 2023), from DeviantArt.

## 📝 License

Copyright © 2026 Jose Guerrero. This project is [MIT](LICENSE) licensed. The Log Pose artwork belongs to its author and is not covered by this license.

## Show your support

Give a ⭐️ if this project helped you!

***
_This README was inspired by [readme-md-generator](https://github.com/kefranabg/readme-md-generator)_
