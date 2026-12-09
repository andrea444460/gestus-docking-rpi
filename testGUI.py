#!/usr/bin/env python3
"""
Raspberry Pi Touch Launcher con PyWebView.

Include il fix automatico per la schermata bianca di WebKitGTK su Raspberry Pi
(WEBKIT_DISABLE_DMABUF_RENDERER=1) impostato prima dell'import di webview.
"""

import os
import platform

# FIX SCHERMATA BIANCA SU RASPBERRY PI (WebKitGTK + GPU/Wayland)
# Deve essere impostato PRIMA di importare webview / GTK / WebKit
if platform.system() == "Linux":
    os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
    os.environ.setdefault("WEBKIT_DISABLE_COMPOSITING_MODE", "1")

import functools
import http.server
import shlex
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import webview
except ImportError:
    print(
        "Errore: pywebview non e installato.\n"
        "Installa le dipendenze su Raspberry Pi OS con:\n"
        "  sudo apt update && sudo apt install -y python3-webview python3-gi gir1.2-webkit2-4.1\n"
        "oppure in un virtualenv:\n"
        "  pip install pywebview"
    )
    sys.exit(1)


# Cartella base in cui risiedono rpi_launcher.py, rpi_launcher.html e gestus_rpi.html
BASE_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = BASE_DIR / "scripts"
SCRIPTS_DIR.mkdir(exist_ok=True)


def find_free_port(preferred_port: int = 8765) -> int:
    """Restituisce la porta preferita se libera, altrimenti una porta effimera libera."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred_port))
            return preferred_port
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


def _set_osk_visible(visible: bool) -> bool:
    """Mostra/nasconde Squeekboard (tastiera su schermo Wayland)."""
    try:
        subprocess.run(
            [
                "busctl",
                "--user",
                "call",
                "sm.puri.OSK0",
                "/sm/puri/OSK0",
                "sm.puri.OSK0",
                "SetVisible",
                "b",
                "true" if visible else "false",
            ],
            check=False,
            capture_output=True,
            timeout=2,
        )
        return True
    except Exception:
        return False


class QuietHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    """Handler HTTP silenzioso che serve i file della cartella BASE_DIR senza cache."""

    def log_message(self, format, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        super().end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/osk/show", "/osk/hide"):
            _set_osk_visible(path.endswith("show"))
            self.send_response(204)
            self.end_headers()
            return
        super().do_GET()


def start_local_http_server(directory: Path, port: int) -> http.server.ThreadingHTTPServer:
    """Avvia un server HTTP locale in un thread daemon."""
    handler = functools.partial(QuietHTTPRequestHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def get_local_ip() -> str:
    """Rileva l'indirizzo IP locale del Raspberry Pi (senza inviare traffico)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def get_network_info() -> dict:
    """IP su eth/wlan. Usa ``ip -j -4 addr`` se disponibile."""
    eth = ""
    wifi = ""
    try:
        res = subprocess.run(
            ["ip", "-j", "-4", "addr"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode == 0 and res.stdout.strip():
            import json

            for iface in json.loads(res.stdout):
                name = str(iface.get("ifname") or "")
                addrs = [
                    a.get("local")
                    for a in iface.get("addr_info") or []
                    if a.get("local") and a.get("family") in (None, "inet")
                ]
                if not addrs:
                    continue
                ip = addrs[0]
                if name.startswith(("eth", "en")) and not eth:
                    eth = ip
                elif name.startswith(("wlan", "wl")) and not wifi:
                    wifi = ip
    except Exception:
        pass
    primary = eth or wifi or get_local_ip()
    return {"eth": eth, "wifi": wifi, "primary": primary}


def get_usb_disk_count() -> int:
    """Numero di dischi USB (chiavette/dischi) rilevati da lsblk."""
    try:
        res = subprocess.run(
            ["lsblk", "-J", "-o", "NAME,TRAN,TYPE"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return 0
        import json

        count = 0
        for block in json.loads(res.stdout).get("blockdevices") or []:
            if block.get("type") == "disk" and block.get("tran") == "usb":
                count += 1
        return count
    except Exception:
        return 0


def get_cpu_temp_celsius() -> str:
    """Legge la temperatura CPU su Raspberry Pi / Linux."""
    thermal_path = Path("/sys/class/thermal/thermal_zone0/temp")
    try:
        if thermal_path.exists():
            raw = int(thermal_path.read_text(encoding="utf-8").strip())
            return f"{raw / 1000.0:.1f} °C"
    except Exception:
        pass
    return "N/D"


def get_bluetooth_status() -> str:
    """Controlla rapidamente se il servizio systemd bluetooth e attivo."""
    if platform.system() != "Linux":
        return "N/D"
    try:
        res = subprocess.run(
            ["systemctl", "is-active", "bluetooth"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def find_chromium_binary() -> str:
    """Trova il binario Chromium disponibile su Raspberry Pi OS."""
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        res = subprocess.run(["which", candidate], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return ""


class LauncherApi:
    """API esposta a JavaScript tramite `window.pywebview.api`."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._window = None
        self._is_fullscreen = True
        self._job_lock = threading.Lock()
        self._job = None

    def attach_window(self, window):
        self._window = window

    def get_system_info(self) -> dict:
        net = get_network_info()
        return {
            "ok": True,
            "hostname": socket.gethostname(),
            "ip": net["primary"],
            "eth_ip": net["eth"],
            "wifi_ip": net["wifi"],
            "usb_count": get_usb_disk_count(),
            "cpu_temp": get_cpu_temp_celsius(),
            "bluetooth": get_bluetooth_status(),
            "platform": f"{platform.system()} {platform.machine()}",
            "base_url": self.base_url,
            "scripts_dir": str(SCRIPTS_DIR),
        }

    def list_scripts(self) -> dict:
        items = []
        try:
            for p in sorted(SCRIPTS_DIR.iterdir()):
                if p.is_file() and p.suffix in (".sh", ".py"):
                    items.append(
                        {
                            "name": p.name,
                            "path": str(p),
                            "type": "python" if p.suffix == ".py" else "bash",
                        }
                    )
            return {"ok": True, "scripts": items}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "scripts": []}

    def _build_cmd(self, script_ref: str):
        if not script_ref or not script_ref.strip():
            return None
        ref = script_ref.strip()
        candidate = SCRIPTS_DIR / ref
        if candidate.is_file():
            if candidate.suffix == ".py":
                return [sys.executable, str(candidate)]
            return ["bash", str(candidate)]
        direct_path = Path(ref).expanduser()
        if not direct_path.is_absolute():
            direct_path = (BASE_DIR / direct_path).resolve()
        if direct_path.is_file():
            if direct_path.suffix == ".py":
                return [sys.executable, str(direct_path)]
            if direct_path.suffix == ".sh":
                return ["bash", str(direct_path)]
            return [str(direct_path)]
        if any(tok in ref for tok in ("&&", "||", "|", ";")):
            return ["bash", "-c", ref]
        return shlex.split(ref)

    def start_script(self, script_ref: str, timeout_sec: int = 30) -> dict:
        """Avvia lo script e ritorna subito. L'output si legge con poll_script."""
        cmd = self._build_cmd(script_ref)
        if not cmd:
            return {"ok": False, "stderr": "Nessuno script specificato."}
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception as exc:
            return {"ok": False, "stderr": str(exc)}
        job = {
            "lines": [],
            "done": False,
            "code": None,
            "started": time.time(),
            "timeout": timeout_sec,
            "proc": proc,
        }

        def reader():
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    with self._job_lock:
                        job["lines"].append(line.rstrip("\n"))
            finally:
                code = proc.wait()
                with self._job_lock:
                    job["code"] = code
                    job["done"] = True

        threading.Thread(target=reader, daemon=True).start()
        with self._job_lock:
            self._job = job
        return {"ok": True}

    def poll_script(self, since: int = 0) -> dict:
        with self._job_lock:
            job = self._job
            if job is None:
                return {"ok": False, "lines": [], "next": 0, "done": True, "returncode": -1, "elapsed": 0}
            if (
                not job["done"]
                and job["timeout"]
                and time.time() - job["started"] > job["timeout"]
            ):
                job["proc"].kill()
                job["lines"].append(f"Timeout superato ({job['timeout']}s).")
            lines = job["lines"][since:]
            return {
                "ok": job["code"] in (None, 0),
                "lines": lines,
                "next": since + len(lines),
                "done": job["done"],
                "returncode": job["code"],
                "elapsed": round(time.time() - job["started"], 1),
            }

    def run_script(self, script_ref: str, timeout_sec: int = 30) -> dict:
        cmd = self._build_cmd(script_ref)
        if not cmd:
            return {"ok": False, "returncode": -1, "stdout": "", "stderr": "Nessuno script specificato."}

        start_ts = time.time()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            elapsed = round(time.time() - start_ts, 2)
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
                "elapsed": elapsed,
            }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "returncode": -1,
                "stdout": "",
                "stderr": f"Timeout superato ({timeout_sec}s).",
                "elapsed": timeout_sec,
            }
        except Exception as exc:
            return {
                "ok": False,
                "returncode": -1,
                "stdout": "",
                "stderr": str(exc),
                "elapsed": 0,
            }

    def launch_ble_app(self, relative_or_full_url: str) -> dict:
        chromium_bin = find_chromium_binary()
        if not chromium_bin:
            return {
                "ok": False,
                "error": "Chromium non trovato sul sistema. Installa con: sudo apt install -y chromium",
            }

        target = relative_or_full_url.strip()
        if target.startswith(("http://", "https://", "file://")):
            full_url = target
        else:
            clean_rel = target.lstrip("./")
            full_url = f"{self.base_url}/{clean_rel}"

        # Non usare --kiosk: a schermo intero esclusivo Squeekboard resta dietro e
        # i campi Nome/… non mostrano la tastiera. --app + maximized lascia l'OSK sopra.
        cmd = [
            chromium_bin,
            f"--app={full_url}",
            "--ozone-platform=wayland",
            "--start-maximized",
            "--noerrdialogs",
            "--disable-infobars",
            # Evita il popup "inserisci la password del keyring" su Raspberry Pi.
            "--password-store=basic",
            "--enable-experimental-web-platform-features",
            "--enable-features=WebBluetoothNewPermissionsBackend",
        ]

        try:
            subprocess.Popen(cmd, cwd=str(BASE_DIR))
            return {"ok": True, "url": full_url}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def system_action(self, action: str) -> dict:
        if action == "restart_bluetooth":
            return self.run_script("sudo systemctl restart bluetooth", timeout_sec=15)
        if action == "reboot":
            try:
                subprocess.Popen(["sudo", "reboot"])
                return {"ok": True, "stdout": "Riavvio del Raspberry Pi in corso..."}
            except Exception as exc:
                return {"ok": False, "stderr": str(exc)}
        if action == "shutdown":
            try:
                subprocess.Popen(["sudo", "shutdown", "-h", "now"])
                return {"ok": True, "stdout": "Spegnimento del Raspberry Pi in corso..."}
            except Exception as exc:
                return {"ok": False, "stderr": str(exc)}
        if action == "exit_launcher":
            if self._window is not None:
                threading.Timer(0.15, self._window.destroy).start()
            return {"ok": True, "stdout": "Chiusura launcher..."}
        return {"ok": False, "stderr": f"Azione sconosciuta: {action}"}

    def toggle_fullscreen(self) -> dict:
        if self._window is not None:
            self._window.toggle_fullscreen()
            self._is_fullscreen = not self._is_fullscreen
            return {"ok": True, "fullscreen": self._is_fullscreen}
        return {"ok": False}


def create_example_script():
    """Crea uno script di esempio in ./scripts/ se la cartella e vuota."""
    sample = SCRIPTS_DIR / "info_rpi.sh"
    if not any(SCRIPTS_DIR.iterdir()):
        sample.write_text(
            Path(__file__).with_name("scripts").joinpath("info_rpi.sh").read_text(encoding="utf-8")
            if Path(__file__).with_name("scripts").joinpath("info_rpi.sh").is_file()
            else (
                "#!/usr/bin/env bash\n"
                "echo '=== STATO RASPBERRY PI ==='\n"
                "echo \"Host: $(hostname)\"\n"
            ),
            encoding="utf-8",
        )
        try:
            sample.chmod(0o755)
        except Exception:
            pass


def main():
    html_file = BASE_DIR / "rpi_launcher.html"
    if not html_file.is_file():
        print(f"ERRORE: File non trovato -> {html_file}")
        print("Assicurati che 'rpi_launcher.html' sia nella stessa cartella di 'rpi_launcher.py'.")
        sys.exit(1)

    create_example_script()

    port = find_free_port(8765)
    base_url = f"http://127.0.0.1:{port}"
    server = start_local_http_server(BASE_DIR, port)
    print(f"[RPi Launcher] Server locale attivo su {base_url}/rpi_launcher.html")

    api = LauncherApi(base_url=base_url)
    is_fullscreen = "--windowed" not in sys.argv

    launcher_url = f"{base_url}/rpi_launcher.html?v={int(time.time())}"
    window = webview.create_window(
        title="RPi Touch Launcher",
        url=launcher_url,
        js_api=api,
        fullscreen=is_fullscreen,
        width=480,
        height=800,
        background_color="#020617",
    )
    api.attach_window(window)

    try:
        webview.start(debug=("--debug" in sys.argv))
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
