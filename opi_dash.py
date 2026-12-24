#!/usr/bin/env python3
"""Orange Pi home dashboard backend v2 (/usr/local/bin/opi-dash.py, opi-dash.service).

Serves /usr/local/share/opi-dash/index.html and /api/stats on 127.0.0.1:8088.
Reached over Tailscale serve: https://<board>.<tailnet>.ts.net:7443 (tailnet only).
v2: Scrutiny service, NPU photo tagger stats, NVMe health, last backup, public link (Funnel).
"""
import glob, json, os, re, socket, sqlite3, subprocess, threading, time, urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import psutil

HOST, PORT = "127.0.0.1", 8088
WEB = "/usr/local/share/opi-dash/index.html"
NET_IF = ("wlan", "end", "eth")
NV = "/srv/dev-disk-by-uuid-<nvme-uuid>"
EXPORT_MARK = NV + "/backup/export/LAST-EXPORT.txt"
SYSTEM_TAR = NV + "/backup/export/system.tar.zst"  # weekly
NPU_DB = "/var/lib/npu-tagger/tags.db"
SCRUTINY = "http://127.0.0.1:8089/api/summary"
# key, name, local port to check (or container name), url template ({ts} tailscale name, {ip} tailscale ip), icon, subtitle, group
LAB = "DevOps & Security Lab"
TOOLS = "Security, Design & Study Tools"
SERVICES = [
    ("nextcloud", "Nextcloud", 8085, "https://{ts}", "☁️", "Files · Calendar · Contacts", "Cloud"),
    ("immich", "Immich", 2283, "http://{ip}:2283", "🖼️", "Photos · faces · smart search", "Cloud"),
    ("omv", "OpenMediaVault", 80, "http://{ip}", "🗄️", "NAS admin", "Cloud"),
    ("vault", "Vaultwarden", 8086, "https://{ts}:8443", "🔐", "Passwords", "Privacy"),
    ("search", "Mahima Search", 8087, "https://{ts}:8888", "🔎", "SearXNG", "Privacy"),
    ("adguard", "AdGuard Home", 8080, "http://{ip}:8080", "🛡️", "Ad blocking", "Privacy"),
    ("jellyfin", "Jellyfin", 8096, "http://{ip}:8096", "🎬", "Movies & TV", "Media & AI"),
    ("joplin", "Joplin Notes", 8085, "https://{ts}/apps/files/?dir=/Joplin", "📝", "Notes · Journal sync", "Cloud"),
    ("kuma", "Uptime Kuma", 3001, "http://{ip}:3001", "💓", "Monitoring", "System"),
    ("scrutiny", "Scrutiny", 8089, "https://{ts}:9443", "🩺", "NVMe health", "System"),
    ("gitea", "Gitea", 3000, "http://{ip}:3000/user/login", "🍵", "My own GitHub · user: mahima", LAB),
    ("grafana", "Grafana", 3002, "http://{ip}:3002/d/opi-soc-ops", "📊", "Graphs & alerts · user: admin", LAB),
    # background apps without a login: their data is shown in Grafana. Cowrie must not be port-probed.
    ("prometheus", "Prometheus", "prometheus", "http://{ip}:3002/d/opi-soc-ops", "🔥", "Collects metrics · opens Grafana", LAB),
    ("suricata", "Suricata", "suricata", "http://{ip}:3002/d/opi-soc-ops", "🚨", "Network IDS · opens Grafana", LAB),
    ("cowrie", "Cowrie", "cowrie", "http://{ip}:3002/d/opi-soc-ops", "🍯", "SSH honeypot · opens Grafana", LAB),
    ("cyberchef", "CyberChef", 8090, "https://{ts}:7444", "👨‍🍳", "Decode · encrypt · forensics", TOOLS),
    ("netalertx", "NetAlertX", 20211, "https://{ts}:7449", "📡", "Who is on my network", TOOLS),
    ("bentopdf", "BentoPDF", 8091, "https://{ts}:7445", "📄", "PDF tools", TOOLS),
    ("convertx", "ConvertX", 8092, "https://{ts}:7446", "🔄", "File converter", TOOLS),
    ("excalidraw", "Excalidraw", 8093, "https://{ts}:7447", "✏️", "Whiteboard · diagrams", TOOLS),
    ("linkding", "linkding", 8094, "https://{ts}:7448", "🔖", "Bookmarks · user: mahima", TOOLS),
    ("smb", "SMB share", 445, "", "📁", "Laptop network drive", "System"),
    ("ssh", "SSH", 22, "", "⌨️", "Key-only login", "System"),
]
LOCK = threading.Lock()
STATE = {"net": (0.0, 0.0), "hist": [], "svc": {}, "docker": [], "ts": "", "ip": "", "peers": 0,
         "npu": None, "health": None, "backup_age": None, "system_age": None, "funnel": None}


def sh(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def to_bytes(s):
    m = re.match(r"([\d.]+)\s*([A-Za-z]*)", s.strip())
    if not m:
        return 0
    unit = {"b": 1, "kb": 1e3, "kib": 1024, "mb": 1e6, "mib": 2 ** 20,
            "gb": 1e9, "gib": 2 ** 30}.get(m.group(2).lower(), 1)
    return float(m.group(1)) * unit


def net_bytes():
    rx = tx = 0
    for n, c in psutil.net_io_counters(pernic=True).items():
        if n.startswith(NET_IF):
            rx, tx = rx + c.bytes_recv, tx + c.bytes_sent
    return rx, tx


def port_up(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def svc_up(key, target):
    if key == "ssh":
        return sh(["systemctl", "is-active", "ssh"]).strip() == "active"
    if isinstance(target, str):
        with LOCK:
            names = {r["name"] for r in STATE["docker"]}
        return target in names if names else None
    return port_up(target)


def cpu_temp():
    vals = []
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(p) as f:
                vals.append(int(f.read()) / 1000)
        except Exception:
            pass
    vals = [v for v in vals if 0 < v < 120]
    return max(vals) if vals else 0.0


def cpu_mhz():
    best = 0
    for p in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq"):
        try:
            with open(p) as f:
                best = max(best, int(f.read()) // 1000)
        except Exception:
            pass
    return best or None


def nvme_disk():
    for p in psutil.disk_partitions():
        if "nvme" in p.device:
            u = psutil.disk_usage(p.mountpoint)
            return {"pct": u.percent, "free": u.free}
    return None


def npu_stats():
    res = {"loaded": os.path.isdir("/sys/module/vipcore"), "indexed": 0, "tags": 0,
           "top": [], "last_age": None}
    if not os.path.exists(NPU_DB):
        return res
    c = sqlite3.connect(f"file:{NPU_DB}?mode=ro", uri=True, timeout=2)
    try:
        n, last = c.execute("SELECT COUNT(*), MAX(scanned) FROM files").fetchone()
        res["tags"] = c.execute("SELECT COUNT(*) FROM tags").fetchone()[0] or 0
        res["top"] = c.execute("SELECT label, COUNT(*) FROM tags GROUP BY label "
                               "ORDER BY 2 DESC LIMIT 8").fetchall()
    finally:
        c.close()
    res["indexed"] = n or 0
    res["last_age"] = (time.time() - last) if last else None
    return res


def nvme_health():
    with urllib.request.urlopen(SCRUTINY, timeout=3) as r:
        j = json.load(r)
    devs = list(((j.get("data") or {}).get("summary") or {}).values())
    if not devs:
        return None
    d = devs[0]
    return {"ok": (d.get("device") or {}).get("device_status", 0) == 0,
            "temp": (d.get("smart") or {}).get("temp")}


def fast_loop():
    last, lt, n = net_bytes(), time.time(), 0
    while True:
        time.sleep(2)
        cur, now = net_bytes(), time.time()
        dt = max(now - lt, 0.1)
        rate = (max(0.0, (cur[0] - last[0]) / dt), max(0.0, (cur[1] - last[1]) / dt))
        last, lt = cur, now
        with LOCK:
            STATE["net"] = rate
            STATE["hist"] = (STATE["hist"] + [list(rate)])[-60:]
        if n % 5 == 0:
            svc = {s[0]: svc_up(s[0], s[2]) for s in SERVICES}
            try:
                st = json.loads(sh(["tailscale", "status", "--json"], 5) or "{}")
                me = st.get("Self", {})
                ts = (me.get("DNSName") or "").rstrip(".")
                ip = next((i for i in me.get("TailscaleIPs") or [] if "." in i), "")
                peers = sum(1 for p in (st.get("Peer") or {}).values() if p.get("Online"))
            except Exception:
                ts, ip, peers = "", "", 0
            with LOCK:
                STATE.update(svc=svc, ts=ts, ip=ip, peers=peers)
        n += 1


def docker_mem(cid, total):
    """(used, limit) in bytes from the kernel's cgroup files. Same numbers as `docker stats`, almost no CPU."""
    d = f"/sys/fs/cgroup/system.slice/docker-{cid}.scope/"
    with open(d + "memory.current") as f:
        used = int(f.read())
    with open(d + "memory.stat") as f:
        cache = next((int(l.split()[1]) for l in f if l.startswith("inactive_file ")), 0)
    with open(d + "memory.max") as f:
        lim = f.read().strip()
    return max(0, used - cache), total if lim == "max" else int(lim)


def slow_loop():
    while True:
        rows = []
        for line in sh(["docker", "ps", "--no-trunc", "--format", "{{.ID}}|{{.Names}}"], 30).splitlines():
            cid, _, name = line.partition("|")
            try:
                rows.append({"name": name, "mem": docker_mem(cid, 0)[0]})
            except (OSError, ValueError):
                pass
        upd = {"docker": rows}
        for key, fn in (("npu", npu_stats), ("health", nvme_health)):
            try:
                upd[key] = fn()
            except Exception:
                upd[key] = None
        try:
            upd["backup_age"] = time.time() - os.path.getmtime(EXPORT_MARK)
        except OSError:
            upd["backup_age"] = None
        try:
            upd["system_age"] = time.time() - os.path.getmtime(SYSTEM_TAR)
        except OSError:
            upd["system_age"] = None
        out = sh(["tailscale", "funnel", "status"], 6)
        upd["funnel"] = None if not out.strip() else "Funnel on" in out
        with LOCK:
            STATE.update(upd)
        time.sleep(30)


def stats():
    vm = psutil.virtual_memory()
    with LOCK:
        s = dict(STATE)
        s["hist"] = list(STATE["hist"])
    ts, ip = s["ts"], s["ip"]
    services = [{"key": k, "name": n, "url": (u.format(ts=ts, ip=ip) if u and ts and ip else ""),
                 "icon": ic, "sub": sub, "group": g, "up": s["svc"].get(k)}
                for k, n, _, u, ic, sub, g in SERVICES]
    return {"cpu": psutil.cpu_percent(None), "cores": psutil.cpu_count(), "mhz": cpu_mhz(),
            "temp": cpu_temp(),
            "ram": {"pct": vm.percent, "used": vm.total - vm.available, "total": vm.total},
            "nvme": nvme_disk(),
            "net": {"down": s["net"][0], "up": s["net"][1], "hist": s["hist"]},
            "docker": s["docker"], "services": services, "ts": ts, "ip": ip,
            "peers": s["peers"], "uptime": int(time.time() - psutil.boot_time()),
            "npu": s["npu"], "health": s["health"], "backup_age": s["backup_age"], "system_age": s["system_age"],
            "funnel": s["funnel"]}


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/api/widget"):
            body, ctype = json.dumps((lambda d: {"cpu": d.get("cpu"), "temp": d.get("temp"), "ram": (d.get("ram") or {}).get("pct"), "disk": (d.get("nvme") or {}).get("pct"), "uptime": d.get("uptime"), "net": {"down": (d.get("net") or {}).get("down"), "up": (d.get("net") or {}).get("up")}, "services": [{"name": x.get("name"), "up": x.get("up")} for x in d.get("services", []) if x.get("group") not in (LAB, TOOLS)]})(stats())).encode(), "application/json"
        elif self.path.startswith("/api/stats"):
            body, ctype = json.dumps(stats()).encode(), "application/json"
        elif self.path in ("/", "/index.html"):
            with open(WEB, "rb") as f:
                body = f.read()
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    psutil.cpu_percent(None)
    threading.Thread(target=fast_loop, daemon=True).start()
    threading.Thread(target=slow_loop, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
