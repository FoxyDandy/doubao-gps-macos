"""
iOS GPS 模擬器 — 本機桌面程式後端。

做法與 GeoPort Desktop 相同路線：
  usbmuxd 找到 iPhone → Developer Mode / 掛載 DDI → 建 iOS17+ (userspace, 免管理員) tunnel
  → DVT `com.apple.instruments.server.services.LocationSimulation` 注入座標。

前端是 Leaflet 地圖；選點後按「模擬」即把座標打進手機。
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

BASE = Path(__file__).resolve().parent
# 打包成 .app/.exe 後，資料檔（web/、worker）在 PyInstaller 的解壓目錄裡
RES = Path(getattr(sys, "_MEIPASS", BASE))
WEB = RES / "web"
FROZEN = bool(getattr(sys, "frozen", False))
IS_WIN = sys.platform.startswith("win")


def _venv_bin(name: str) -> Path:
    """venv 內的可執行檔路徑（Windows: Scripts\\x.exe，macOS/Linux: bin/x）。"""
    if IS_WIN:
        return BASE / ".venv" / "Scripts" / f"{name}.exe"
    return BASE / ".venv" / "bin" / name


VENV_PY = _venv_bin("python")
PMD_CLI = _venv_bin("pymobiledevice3")

app = Flask(__name__, static_folder=None)


# --------------------------------------------------------------------------------------
# 狀態
# --------------------------------------------------------------------------------------
class Session:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state = "idle"           # idle | detecting | mounting | connecting | ready | simulating | error
        self.message = "尚未連線"
        self.device: dict | None = None
        self.current: dict | None = None      # {"lat":..,"lon":..}
        self.last_error = ""
        self.logs: deque = deque(maxlen=400)
        self.worker: subprocess.Popen | None = None
        self._pending: dict | None = None
        self._worker_thread: threading.Thread | None = None

    # -- log ---------------------------------------------------------------------
    def log(self, text: str, level: str = "info") -> None:
        stamp = time.strftime("%H:%M:%S")
        self.logs.append({"t": stamp, "level": level, "text": text})
        print(f"[{stamp}] {text}", flush=True)

    # -- helper ------------------------------------------------------------------
    def _set(self, state: str, message: str) -> None:
        with self.lock:
            self.state = state
            self.message = message
        self.log(message, "info" if state not in ("error",) else "error")

    # -- device discovery --------------------------------------------------------
    @staticmethod
    def _run(coro):
        import asyncio

        return asyncio.run(coro)

    def list_devices(self) -> list[dict]:
        from pymobiledevice3 import usbmux

        found: list[dict] = []
        try:
            for dev in self._run(usbmux.list_devices()):
                udid = getattr(dev, "serial", None) or getattr(dev, "udid", None)
                conn = "USB" if getattr(dev, "is_usb", False) else ("Wi-Fi" if getattr(dev, "is_network", False) else "?")
                found.append({"udid": udid, "connection": conn})
        except Exception as exc:  # noqa: BLE001
            self.log(f"usbmux 查詢失敗：{exc}", "error")
        return found

    def device_info(self, udid: str) -> dict:
        """用 lockdown 拿機型/版本 (不需要 Developer Mode)。"""
        from pymobiledevice3.lockdown import create_using_usbmux

        info = {"udid": udid}

        async def fetch() -> None:
            lockdown = await create_using_usbmux(serial=udid, autopair=False)
            try:
                values = lockdown.all_values
                info.update(
                    {
                        "name": values.get("DeviceName", "iPhone"),
                        "model": values.get("ProductType", ""),
                        "ios": values.get("ProductVersion", ""),
                    }
                )
            finally:
                try:
                    await lockdown.close()
                except Exception:
                    pass

        try:
            self._run(fetch())
        except Exception as exc:  # noqa: BLE001
            self.log(f"讀取裝置資訊失敗（可能尚未信任此電腦）：{exc}", "error")
        return info

    # -- CLI helpers -------------------------------------------------------------
    def _run_cli(self, args: list[str], timeout: int = 180) -> tuple[int, str]:
        cmd = [str(PMD_CLI), *args]
        env = dict(os.environ, NO_COLOR="1", PYTHONIOENCODING="utf-8")
        self.log("執行：" + " ".join(args))
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return 124, f"timeout after {timeout}s"
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out

    def developer_mode_enabled(self, udid: str) -> bool:
        if FROZEN:
            # 打包版沒有 pymobiledevice3 CLI 可叫，改用 Python API 直接問 image mounter
            from pymobiledevice3.lockdown import create_using_usbmux
            from pymobiledevice3.services.mobile_image_mounter import MobileImageMounterService

            async def ask() -> bool:
                lockdown = await create_using_usbmux(serial=udid, autopair=False)
                try:
                    async with MobileImageMounterService(lockdown=lockdown) as mounter:
                        return bool(await mounter.query_developer_mode_status())
                finally:
                    try:
                        await lockdown.close()
                    except Exception:
                        pass

            try:
                self.log("查詢開發者模式狀態（內建 API）")
                return self._run(ask())
            except Exception as exc:  # noqa: BLE001
                self.log(f"查詢開發者模式失敗：{exc}", "error")
                return False
        code, out = self._run_cli(["mounter", "query-developer-mode-status", "--udid", udid], timeout=60)
        low = out.lower()
        # CLI 會直接印 True / False
        return code == 0 and "true" in low and "false" not in low

    # -- prepare (background) ----------------------------------------------------
    def prepare(self, udid: str | None = None, pending: dict | None = None) -> None:
        with self.lock:
            if self.state in ("detecting", "mounting", "connecting"):
                self._pending = pending or self._pending
                return
            self._pending = pending
        t = threading.Thread(target=self._prepare_worker, args=(udid,), daemon=True)
        t.start()

    def _prepare_worker(self, udid: str | None) -> None:
        try:
            self._set("detecting", "偵測裝置中…")
            devices = self.list_devices()
            if not devices:
                self._set("error", "找不到 iPhone。請用 USB 線連接、解鎖並點「信任」，或確認已安裝 Apple Devices（Apple 手機驅動）。")
                return
            chosen = None
            if udid:
                chosen = next((d for d in devices if d["udid"] == udid), None)
            if chosen is None:
                chosen = next((d for d in devices if d["connection"] == "USB"), devices[0])
            udid = chosen["udid"]

            with self.lock:
                self.device = self.device_info(udid)
                self.device["connection"] = chosen["connection"]
            self.log(f"找到裝置：{self.device.get('name')} {self.device.get('model')} iOS {self.device.get('ios')}")

            self._set("mounting", "檢查 Developer Mode 與 Developer Disk Image…")
            if not self.developer_mode_enabled(udid):
                self._set(
                    "error",
                    "iPhone 尚未開啟開發者模式：設定 › 隱私權與安全性 › 開發者模式 › 開啟（會要求重新開機）。",
                )
                return
            ios_ver = (self.device or {}).get("ios", "")
            major = 0
            try:
                major = int(str(ios_ver).split(".")[0])
            except Exception:
                major = 0
            if FROZEN and major >= 17:
                self.log("開發者模式已開啟；iOS 17+ 走 RSD 通道，不需要掛載 DDI")
            else:
                code, out = self._run_cli(["mounter", "auto-mount", "--udid", udid], timeout=300)
                if code != 0:
                    self.log("auto-mount 回報：" + out.strip()[-500:], "error")
                    self._set("error", "掛載 Developer Disk Image 失敗，請確認手機已解鎖並保持連線。")
                    return
                self.log("DDI 已就緒")

            self._set("connecting", "建立 DVT 連線…")
            if not self._start_worker(udid):
                return

            self._set("ready", "已連線，等待選擇位置")
            with self.lock:
                pending = self._pending
                self._pending = None
            if pending:
                self.send_location(pending["lat"], pending["lon"])
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._set("error", f"連線失敗：{type(exc).__name__}: {exc}")

    # -- worker ------------------------------------------------------------------
    def _start_worker(self, udid: str) -> bool:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", NO_COLOR="1")
        if FROZEN:
            # 打包版：worker 是另一個獨立執行檔，跟 main 一起放進 bundle
            worker_exe = RES / ("gps_worker.exe" if IS_WIN else "gps_worker")
            cmd = [str(worker_exe), udid]
        else:
            cmd = [str(VENV_PY), str(RES / "location_worker.py"), udid]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with self.lock:
            self.worker = proc

        ready = threading.Event()
        result: dict = {"ok": False, "error": ""}

        def pump_stdout() -> None:
            for line in proc.stdout:  # type: ignore[union-attr]
                line = line.strip()
                if not line.startswith("JSON:"):
                    continue
                try:
                    ev = json.loads(line[5:])
                except json.JSONDecodeError:
                    continue
                name = ev.get("event")
                if name == "connected":
                    with self.lock:
                        self.device = {**(self.device or {}), **{k: v for k, v in ev.items() if k != "event"}}
                    self.log(f"worker 已連上 {ev.get('name')} (iOS {ev.get('ios')})")
                elif name == "tunnel":
                    self._set("connecting", "建立 iOS 17+ userspace tunnel…")
                elif name == "tunnel_ready":
                    self.log("tunnel 已建立")
                elif name == "ready":
                    result["ok"] = True
                    ready.set()
                elif name == "set_ok":
                    with self.lock:
                        self.current = {"lat": ev["lat"], "lon": ev["lon"]}
                        self.state = "simulating"
                        self.message = f"模擬中：{ev['lat']:.6f}, {ev['lon']:.6f}"
                    self.log(self.message)
                elif name == "clear_ok":
                    with self.lock:
                        self.current = None
                        self.state = "ready"
                        self.message = "已恢復真實 GPS"
                    self.log(self.message)
                elif name in ("error", "fatal"):
                    msg = ev.get("message", "")
                    result["error"] = msg
                    self.log(f"worker: {msg}", "error")
                    if name == "fatal":
                        ready.set()
            result.setdefault("exited", True)
            ready.set()

        def pump_stderr() -> None:
            for line in proc.stderr:  # type: ignore[union-attr]
                line = line.rstrip()
                if line:
                    self.log(f"[pmd] {line}" if len(line) < 400 else f"[pmd] {line[:400]}…", "debug")

        threading.Thread(target=pump_stdout, daemon=True).start()
        threading.Thread(target=pump_stderr, daemon=True).start()

        if not ready.wait(timeout=120):
            proc.kill()
            self._set("error", "建立連線逾時（120 秒）。請重新插拔 USB、確認手機解鎖後再試。")
            return False
        if not result.get("ok"):
            proc.kill()
            with self.lock:
                self.worker = None
            self._set("error", result.get("error") or "worker 無法啟動（可能是 Developer Disk Image 未掛載或 iPhone 已鎖定）。")
            return False
        return True

    def _send(self, payload: dict) -> bool:
        with self.lock:
            proc = self.worker
        if not proc or proc.poll() is not None or not proc.stdin:
            return False
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(f"送出指令失敗：{exc}", "error")
            return False

    # -- public actions ----------------------------------------------------------
    def send_location(self, lat: float, lon: float) -> tuple[bool, str]:
        with self.lock:
            state = self.state
        if state in ("ready", "simulating"):
            if self._send({"cmd": "set", "lat": lat, "lon": lon}):
                with self.lock:
                    self.message = f"送出中：{lat:.6f}, {lon:.6f}"
                return True, "ok"
            # worker 死了就重連
            self._set("error", "連線已中斷，正在重新建立…")
        self.prepare(None, {"lat": lat, "lon": lon})
        return True, "preparing"

    def clear(self) -> bool:
        with self.lock:
            state = self.state
        if state == "simulating":
            return self._send({"cmd": "clear"})
        with self.lock:
            self.current = None
            self.state = "ready" if self.worker else "idle"
            self.message = "已恢復真實 GPS"
        return True

    def shutdown(self) -> None:
        with self.lock:
            proc = self.worker
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                    proc.stdin.flush()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


SESSION = Session()


# --------------------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory(WEB, "index.html")


@app.get("/web/<path:name>")
def web_files(name: str):
    return send_from_directory(WEB, name)


@app.get("/api/status")
def api_status():
    with SESSION.lock:
        return jsonify(
            {
                "state": SESSION.state,
                "message": SESSION.message,
                "device": SESSION.device,
                "current": SESSION.current,
                "logs": list(SESSION.logs)[-120:],
            }
        )


@app.post("/api/refresh")
def api_refresh():
    devices = SESSION.list_devices()
    out = []
    for d in devices:
        info = SESSION.device_info(d["udid"]) if len(devices) <= 3 else {"udid": d["udid"]}
        out.append({**info, "connection": d["connection"]})
    return jsonify({"devices": out})


@app.post("/api/connect")
def api_connect():
    payload = request.get_json(silent=True) or {}
    SESSION.prepare(payload.get("udid"))
    return jsonify({"ok": True})


@app.post("/api/simulate")
def api_simulate():
    payload = request.get_json(silent=True) or {}
    try:
        lat = float(payload["lat"])
        lon = float(payload["lon"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "需要有效的 lat / lon"}), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify({"ok": False, "error": "座標超出範圍"}), 400
    ok, note = SESSION.send_location(lat, lon)
    return jsonify({"ok": ok, "note": note})


@app.post("/api/clear")
def api_clear():
    return jsonify({"ok": SESSION.clear()})


@app.get("/api/search")
def api_search():
    """轉發 OpenStreetMap Nominatim 查詢（前端直接呼叫會被 CORS 擋）。"""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": []})
    import urllib.parse
    import urllib.request

    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": q, "format": "jsonv2", "limit": 6, "accept-language": "zh-TW,zh,en"}
    )
    req = urllib.request.Request(url, headers={"User-Agent": "iOSGPSDesktop/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return jsonify({"results": [], "error": str(exc)})
    return jsonify(
        {
            "results": [
                {"name": r.get("display_name", ""), "lat": float(r["lat"]), "lon": float(r["lon"])}
                for r in data
            ]
        }
    )


@app.post("/api/shutdown")
def api_shutdown():
    SESSION.shutdown()
    threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
    return jsonify({"ok": True})


def _pick_port() -> int:
    import socket

    for candidate in range(53921, 53931):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise RuntimeError("找不到可用的本機埠號")


def run_server(port: int) -> None:
    app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=False)


def main() -> None:
    if not FROZEN and (not VENV_PY.exists() or not PMD_CLI.exists()):
        print("找不到 .venv，請先執行 install.cmd（Windows）或 install.command（macOS）")
        sys.exit(1)

    port = _pick_port()
    server = threading.Thread(target=run_server, args=(port,), daemon=True)
    server.start()
    time.sleep(1.2)
    url = f"http://127.0.0.1:{port}/"

    try:
        import webview

        window = webview.create_window("iOS GPS 模擬器", url, width=1320, height=880, min_size=(980, 640))
        webview.start()
    except Exception as exc:  # noqa: BLE001
        print(f"無法開啟內建視窗（{exc}），改用瀏覽器。")
        import webbrowser

        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    finally:
        SESSION.shutdown()


if __name__ == "__main__":
    # 打包版可被當成 worker 啟動（app 以外的第二條路徑），方便單一執行檔部署
    if "--worker" in sys.argv[1:]:
        import asyncio

        import location_worker

        sys.exit(asyncio.run(location_worker.main()))
    main()
