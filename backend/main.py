"""AutoShield backend (roadmap steps 2.6 to 2.8).

Run from the repository root:
    python -m uvicorn backend.main:app --port 8000

Settings (environment variables, all optional):
    AUTOSHIELD_SPEED   simulation speed, 1 = real time (default 1)
    AUTOSHIELD_SEED    random seed of the simulated vehicle (default 1)
    AUTOSHIELD_DB      path of the SQLite file (default autoshield.db in the repo root)
    AUTOSHIELD_BAUD    serial speed of both boards in hardware mode (default 115200)

Two data sources (roadmap 1.2), switched with POST /api/mode:
    sim  the virtual gateway (simulator + Python reference) runs in the backend
    hw   the real gateway streams JSON lines over USB serial (backend/bridge_serial.py);
         the simulator is paused, fault injection goes to the target's harness link
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.bridge_serial import HardwareSource, SerialLinkError, list_ports
from backend.gateway import BenchError, VirtualGateway
from backend.hub import Hub
from backend.store import Store
from core.model import MODEL_PATH, SvmModel
from core.policy import make_event

log = logging.getLogger("autoshield")

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"


class InjectBody(BaseModel):
    fault: Literal["flood", "hang", "drift", "faulty_fw"]
    duration_ms: Optional[int] = Field(None, ge=1, le=60000)
    slope: Optional[float] = Field(None, ge=-1000, le=1000)


class ControlBody(BaseModel):
    cmd: Literal["auto_recovery", "reset_bench", "test_burst"]
    on: Optional[bool] = None
    ms: Optional[int] = Field(None, ge=1, le=60000)


class DeployBody(BaseModel):
    image: Literal["good", "faulty", "crashing"] = "faulty"


class RunStartBody(BaseModel):
    label: str = Field("run", max_length=80)


class ModeBody(BaseModel):
    source: Literal["sim", "hw"]
    gateway_port: Optional[str] = Field(None, min_length=1, max_length=200)
    target_port: Optional[str] = Field(None, min_length=1, max_length=200)


async def publish(app, msg):
    """Store and broadcast one telemetry or event message (both data sources use this)."""
    hub, store = app.state.hub, app.state.store
    if msg["type"] == "telemetry":
        store.add_telemetry(msg)
        hub.latest = msg
    else:
        store.add_event(msg)
        hub.events.append(msg)
    await hub.broadcast(msg)


async def gateway_loop(app, speed):
    """Steps the virtual gateway in real time and publishes every message.
    Paused while the hardware source is active."""
    gw, store = app.state.gw, app.state.store
    period = gw.step_s / speed
    loop = asyncio.get_running_loop()
    next_t = loop.time()
    n = 0
    while True:
        if app.state.mode != "sim":
            await asyncio.sleep(0.1)
            next_t = loop.time()
            continue
        try:
            tel, events = await asyncio.to_thread(gw.step)   # never block the event loop
            await publish(app, tel)
            for ev in events:
                await publish(app, ev)
            n += 1
            if n % 10 == 0:                                   # about once per second
                await asyncio.to_thread(store.flush)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("gateway step failed; retrying in 1 s")
            await asyncio.sleep(1.0)
            next_t = loop.time()
            continue
        next_t += period
        delay = next_t - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        else:                                                 # we are behind: do not burst
            next_t = loop.time()
            await asyncio.sleep(0)


async def hardware_loop(app):
    """Publishes the messages the serial bridge delivered. The backend owns run ids, so the
    gateway's run_id field is replaced by the run being recorded here."""
    queue, store = app.state.hw_queue, app.state.store
    loop = asyncio.get_running_loop()
    last_flush = loop.time()
    while True:
        msg = await queue.get()
        try:
            if app.state.mode == "hw":           # drop messages that arrive after a switch to sim
                msg["run_id"] = store.current_run_id
                await publish(app, msg)
            if loop.time() - last_flush >= 1.0:
                last_flush = loop.time()
                await asyncio.to_thread(store.flush)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("publishing a hardware message failed")


def create_app(speed=None, db_path=None, seed=None, model_path=None, autostart=True,
               serial_opener=None, baudrate=None):
    """serial_opener(port, baudrate, timeout) opens a serial port; tests pass a fake one."""
    speed = float(speed if speed is not None else os.environ.get("AUTOSHIELD_SPEED", "1"))
    seed = int(seed if seed is not None else os.environ.get("AUTOSHIELD_SEED", "1"))
    db_path = db_path or os.environ.get("AUTOSHIELD_DB") or str(ROOT / "autoshield.db")
    model_path = Path(model_path or MODEL_PATH)
    baudrate = int(baudrate if baudrate is not None else os.environ.get("AUTOSHIELD_BAUD", "115200"))

    @asynccontextmanager
    async def lifespan(app):
        model = None
        if model_path.exists():
            model = SvmModel.load(model_path)
        else:
            log.warning("no model file at %s: running WITHOUT the SVM (run python -m ml.train)",
                        model_path)
        store = Store(db_path)
        gw = VirtualGateway(seed=seed, model=model, mode="sim")
        app.state.store, app.state.gw, app.state.hub = store, gw, Hub()
        app.state.mode, app.state.hw = "sim", None
        app.state.hw_queue = asyncio.Queue(maxsize=5000)
        app.state.hw_dropped = 0
        app.state.loop = asyncio.get_running_loop()
        app.state.mode_lock = asyncio.Lock()
        gw.set_run_id(store.start_run("live", gw.mode, gw.model_version, gw.config_summary()))
        tasks = [asyncio.create_task(hardware_loop(app))]
        if autostart:
            tasks.append(asyncio.create_task(gateway_loop(app, speed)))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            if app.state.hw is not None:
                await asyncio.to_thread(app.state.hw.stop)
            store.stop_run()
            store.close()

    def deliver_from_thread(msg):
        """Called by a serial reader thread for every valid message."""
        def put():
            try:
                app.state.hw_queue.put_nowait(msg)
            except asyncio.QueueFull:
                app.state.hw_dropped += 1
        app.state.loop.call_soon_threadsafe(put)

    async def switch_mode(source, gateway_port=None, target_port=None):
        """Stop the old source, start the new one, start a new recorded run, announce it."""
        st = app.state
        old = st.mode
        if st.hw is not None:
            await asyncio.to_thread(st.hw.stop)
            st.hw = None
        while not st.hw_queue.empty():
            try:
                st.hw_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        if source == "hw":
            try:
                hw = HardwareSource(gateway_port, target_port, deliver_from_thread,
                                    baudrate=baudrate, opener=serial_opener)
            except ValueError as e:
                raise HTTPException(422, str(e))
            try:
                await asyncio.to_thread(hw.start)
            except SerialLinkError as e:
                st.mode = "sim"                     # stay usable: fall back to the simulation
                if old != "sim":
                    st.gw.set_run_id(st.store.start_run("live", "sim", st.gw.model_version,
                                                        st.gw.config_summary()))
                raise HTTPException(409, str(e))
            st.hw = hw
            run_id = st.store.start_run("live", "hw", "gateway",
                                        {"gateway_port": gateway_port, "target_port": target_port,
                                         "baudrate": baudrate})
            st.gw.set_run_id(0)
        else:
            run_id = st.store.start_run("live", "sim", st.gw.model_version, st.gw.config_summary())
            st.gw.set_run_id(run_id)
        st.mode = source
        st.hub.latest = None                        # do not show the old source as current
        t_s = st.gw.sim_time if source == "sim" else 0.0
        await publish(app, make_event(t_s, "mode_change", "NORMAL", f"{old}->{source}",
                                      run_id=run_id, node=0))

    def hw_or_503():
        hw = app.state.hw
        if hw is None:
            raise HTTPException(503, "hardware source is not running")
        return hw

    app = FastAPI(title="AutoShield backend", version="2.0", lifespan=lifespan)

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/state")
    def state():
        if app.state.hub.latest is None:
            raise HTTPException(404, "no telemetry yet")
        return app.state.hub.latest

    @app.get("/api/events")
    def events(limit: int = Query(100, ge=1, le=1000)):
        return list(app.state.hub.events)[-limit:]

    @app.get("/api/ports")
    def ports():
        return list_ports()

    @app.get("/api/mode")
    def mode_status():
        """Current source and, in hardware mode, the bridge statistics (parse errors etc.)."""
        hw = app.state.hw
        return {"mode": app.state.mode, "hw": hw.status() if hw else None,
                "dropped": app.state.hw_dropped}

    @app.post("/api/mode")
    async def set_mode(body: ModeBody):
        if body.source == "hw" and not body.gateway_port:
            raise HTTPException(422, "hardware mode needs gateway_port (see GET /api/ports)")
        async with app.state.mode_lock:
            await switch_mode(body.source, body.gateway_port, body.target_port)
        return mode_status()

    def deploy_on_hardware(image):
        """Hardware deploy (emulated dual-bank OTA on the target, contracts/harness_commands.md):
        the gateway is told first, so the target's reboot into bank B is covered by the deploy
        grace; then the target installs the image and reboots as a CANARY. An unhealthy canary
        is rolled back by the gateway's policy (FW_ROLLBACK on CAN 0x010) when auto recovery is on."""
        hw = hw_or_503()
        if image != "faulty":
            raise HTTPException(409, f"only the faulty image can be deployed on hardware for now "
                                     f"(emulated OTA); {image!r} needs real OTA images (Phase 7)")
        if hw.harness is None:
            raise HTTPException(409, "no target_port was given in POST /api/mode, so firmware "
                                     "cannot be deployed on hardware")
        if hw.harness.protocol != "contract":
            raise HTTPException(409, "the target runs the legacy sketch; flash "
                                     "firmware/target/target.ino to deploy firmware")
        try:
            gw_line = hw.bridge.send_command("fw_deploy", node=1)
            line = hw.harness.inject("faulty_fw")
        except SerialLinkError as e:
            raise HTTPException(503, str(e))
        return {"ok": True, "image": image, "sent": line, "gateway_sent": gw_line}

    @app.post("/api/firmware/deploy")
    def firmware_deploy(body: DeployBody):
        if app.state.mode == "hw":
            return deploy_on_hardware(body.image)
        if body.image != "faulty":
            raise HTTPException(409, f"the simulation deploys only the faulty image for now; "
                                     f"{body.image!r} arrives in Phase 7")
        try:
            app.state.gw.apply("faulty_fw")
        except BenchError as e:
            raise HTTPException(409, str(e))
        return {"ok": True, "image": body.image}

    @app.post("/api/inject")
    def inject(body: InjectBody):
        if app.state.mode == "hw":
            hw = hw_or_503()
            if body.fault == "faulty_fw":             # the dashboard's "Deploy faulty firmware"
                return deploy_on_hardware("faulty")
            if hw.harness is None:
                raise HTTPException(409, "no target_port was given in POST /api/mode, so faults "
                                         "cannot be injected on hardware")
            try:
                line = hw.harness.inject(body.fault, body.duration_ms, body.slope)
            except SerialLinkError as e:
                raise HTTPException(503, str(e))
            return {"ok": True, "fault": body.fault, "sent": line}
        params = {}
        if body.fault == "flood":
            params["duration_s"] = (body.duration_ms or 5000) / 1000.0     # ms in the API, s in the simulator
        elif body.fault == "drift":
            params["slope"] = body.slope if body.slope is not None else 50.0
        try:
            app.state.gw.apply(body.fault, **params)
        except BenchError as e:
            raise HTTPException(409, str(e))
        return {"ok": True, "fault": body.fault, "params": params}

    @app.post("/api/control")
    def control(body: ControlBody):
        gw = app.state.gw
        if body.cmd == "auto_recovery" and body.on is None:
            raise HTTPException(422, "auto_recovery needs \"on\": true or false")
        if app.state.mode == "hw":                  # the real gateway decides; forward the command
            hw = hw_or_503()
            cleared = None
            if body.cmd == "reset_bench" and hw.harness is not None:
                # Clear injected faults on the target first (works even on a hung target); the
                # gateway then restarts it and clears its own latches.
                try:
                    cleared = hw.harness.inject("clear")
                except (SerialLinkError, ValueError):
                    cleared = None              # the gateway's reset still restarts the target
            try:
                line = hw.bridge.send_command(body.cmd, on=body.on, ms=body.ms, node=1)
            except SerialLinkError as e:
                raise HTTPException(503, str(e))
            out = {"ok": True, "cmd": body.cmd, "sent": line}
            if cleared is not None:
                out["target_sent"] = cleared
            return out
        if body.cmd == "auto_recovery":
            gw.set_auto_recovery(body.on)
        elif body.cmd == "reset_bench":
            gw.reset_bench()
        else:
            gw.apply("test_burst", duration_s=(body.ms or 2000) / 1000.0)
        return {"ok": True, "cmd": body.cmd}

    @app.get("/api/runs")
    def runs():
        return app.state.store.list_runs()

    @app.post("/api/runs/start")
    def runs_start(body: RunStartBody):
        gw, store = app.state.gw, app.state.store
        if app.state.mode == "hw":
            hw = app.state.hw
            cfg = {"gateway_port": hw.gateway_port, "target_port": hw.target_port,
                   "baudrate": hw.baudrate} if hw else {}
            run_id = store.start_run(body.label, "hw", "gateway", cfg)
            gw.set_run_id(0)
        else:
            run_id = store.start_run(body.label, gw.mode, gw.model_version, gw.config_summary())
            gw.set_run_id(run_id)
        return {"run_id": run_id}

    @app.post("/api/runs/stop")
    def runs_stop():
        stopped = app.state.store.stop_run()
        app.state.gw.set_run_id(0)
        return {"stopped_run_id": stopped}

    @app.get("/api/export.csv")
    def export_csv(run_id: int = Query(..., ge=1), what: Literal["telemetry", "events"] = "telemetry"):
        store = app.state.store
        if not store.run_exists(run_id):
            raise HTTPException(404, f"no run with id {run_id}")
        return Response(store.export_csv(run_id, what), media_type="text/csv",
                        headers={"Content-Disposition":
                                 f'attachment; filename="run{run_id}_{what}.csv"'})

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        hub = app.state.hub
        await hub.connect(ws)
        try:
            while True:
                await ws.receive_text()        # the browser sends nothing; this notices a disconnect
        except WebSocketDisconnect:
            pass
        finally:
            hub.disconnect(ws)

    if WEB_DIR.is_dir():                        # LAST: static files must not shadow the API routes
        app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
    return app


app = create_app()
