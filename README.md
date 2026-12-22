# Orange Pi Web Dashboard (opi-dash)

A custom, animated home page for my Orange Pi 4 Pro home server, used as my browser start page. It replaced Homer, which I found too plain.

- **Backend:** `opi_dash.py`, Python standard library `http.server` + `psutil`, no framework. Serves `index.html` and a JSON API `/api/stats` on `127.0.0.1:8088`.
- **Frontend:** `index.html`, a single file with inline CSS/JS, no build step. Live CPU/RAM/temperature/network charts, service tiles grouped as Cloud / Privacy / Media & AI / DevOps & Security Lab / Security, Design & Study Tools / System, Docker list, NVMe health, last backup age, NPU tagger stats, and a private search box (SearXNG).
- **Access:** never exposed directly. Bound to localhost and published only inside the tailnet with `tailscale serve` on HTTPS port 7443.

Service links are built at runtime from the board's own Tailscale name and IP (`{ts}` / `{ip}` templates), so no hostnames are hard-coded.

## Install

```bash
sudo apt install python3-psutil
sudo cp opi_dash.py /usr/local/bin/opi-dash.py
sudo mkdir -p /usr/local/share/opi-dash && sudo cp index.html /usr/local/share/opi-dash/
sudo cp opi-dash.service /etc/systemd/system/ && sudo systemctl enable --now opi-dash
sudo tailscale serve --bg --https=7443 http://127.0.0.1:8088
```

Edit `NV` (NVMe mount path) and the `SERVICES` list at the top of `opi_dash.py` for your own setup.

## Problems I hit and how they were fixed

| Problem | Fix |
|---|---|
| Each page load ran `docker ps`, `tailscale status` etc. and was slow | Two background loops (fast: CPU/net every second, slow: Docker/Tailscale/Scrutiny) fill a cache; `/api/stats` just returns it |
| Docker publishes ports past `ufw` | Everything bound to `127.0.0.1`, reached only through `tailscale serve` |
| The board could not resolve its own `.ts.net` name | Links are built from `tailscale status --json` instead of DNS |
| Homer was too static | Replaced with this animated page; kept up to date whenever a service is added |

Note: the OpenClaw tile is from when that service still ran; it was later removed from the server.

Part of my [Orange Pi 4 Pro homelab](https://github.com/mahimaransara/orangepi-4-pro-homelab).
