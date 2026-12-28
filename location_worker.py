"""
location_worker.py — 常駐 worker：維持一條 DVT 連線，隨時接受新的座標。

父行程 (app.py) 透過 stdin 送 JSON 指令，worker 用 stdout 的 "JSON:" 行回報事件。
這樣換位置時不需要重新建 tunnel，iPhone 上的定位不會閃回真實 GPS。

指令:
    {"cmd": "set", "lat": 25.0339, "lon": 121.5645}
    {"cmd": "clear"}
    {"cmd": "ping"}
    {"cmd": "quit"}
"""
import asyncio
import json
import sys
import traceback


def emit(payload: dict) -> None:
    sys.stdout.write("JSON:" + json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def log(text: str) -> None:
    sys.stderr.write(str(text) + "\n")
    sys.stderr.flush()


async def read_line() -> str:
    loop = asyncio.get_running_loop()
    line = await loop.run_in_executor(None, sys.stdin.readline)
    return line or ""


async def main() -> int:
    udid = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None

    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation

    emit({"event": "connecting"})
    log(f"[worker] connecting to udid={udid}")

    lockdown = await create_using_usbmux(serial=udid, autopair=True)
    try:
        info = {
            "udid": getattr(lockdown, "udid", udid),
            "name": lockdown.all_values.get("DeviceName", "iPhone"),
            "model": lockdown.all_values.get("ProductType", ""),
            "ios": lockdown.all_values.get("ProductVersion", ""),
        }
        emit({"event": "connected", **info})

        # iOS 17+ 的 DVT 服務只在 RSD tunnel 上（lockdown 上沒有 com.apple.instruments.dtservicehub），
        # 所以要先在行程內建立 userspace tunnel；iOS 16 以下維持走 lockdown。
        try:
            major = int(str(info.get("ios") or "17").split(".")[0])
        except ValueError:
            major = 17

        provider = lockdown
        rsd = None
        if major >= 17:
            emit({"event": "tunnel"})
            log("[worker] establishing userspace RSD tunnel")
            from pymobiledevice3.remote import userspace_tunnel

            rsd = await userspace_tunnel.establish_userspace_rsd(serial=info["udid"])
            provider = rsd
            emit({"event": "tunnel_ready"})

        dvt = DvtProvider(provider)
        await dvt.__aenter__()
        try:
            sim = LocationSimulation(dvt)
            await sim.__aenter__()
            try:
                emit({"event": "ready"})
                while True:
                    raw = (await read_line()).strip()
                    if not raw:
                        log("[worker] stdin closed")
                        break
                    try:
                        cmd = json.loads(raw)
                    except json.JSONDecodeError:
                        emit({"event": "error", "message": f"bad command: {raw[:200]}"})
                        continue

                    action = cmd.get("cmd")
                    if action == "set":
                        lat = float(cmd["lat"])
                        lon = float(cmd["lon"])
                        await sim.set(lat, lon)
                        emit({"event": "set_ok", "lat": lat, "lon": lon})
                    elif action == "clear":
                        await sim.clear()
                        emit({"event": "clear_ok"})
                    elif action == "ping":
                        emit({"event": "pong"})
                    elif action == "quit":
                        log("[worker] quit")
                        break
                    else:
                        emit({"event": "error", "message": f"unknown cmd {action}"})
            finally:
                try:
                    await sim.clear()
                except Exception:
                    pass
                try:
                    await sim.__aexit__(None, None, None)
                except Exception:
                    pass
        finally:
            try:
                await dvt.__aexit__(None, None, None)
            except Exception:
                pass
            if rsd is not None:
                try:
                    await rsd.close()
                except Exception:
                    pass
    finally:
        try:
            await lockdown.close()
        except Exception:
            pass

    emit({"event": "exit"})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        emit({"event": "fatal", "message": f"{type(exc).__name__}: {exc}"})
        sys.exit(1)
