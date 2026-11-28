"""Entrypoint Luna Futures Fase 1 (paper simulator).

Tidak menerima argumen/env untuk menyalakan mode live — mode itu tidak
ada di Fase 1. Lihat config.LIVE_TRADING (kunci keras).
"""
import asyncio
import logging
import signal

from . import config
from .dashboard import serve_in_thread
from .engine import Engine


async def amain():
    config.assert_phase1_locks()
    engine = Engine()
    serve_in_thread(config.DASHBOARD_HOST, config.DASHBOARD_PORT,
                    lambda: engine.state, engine.submit_control)
    logging.info("dashboard di port %s", config.DASHBOARD_PORT)
    loop = asyncio.get_running_loop()
    stop_evt = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_evt.set)
        except NotImplementedError:
            pass
    task = asyncio.ensure_future(engine.run())
    await stop_evt.wait()
    await engine.stop()
    task.cancel()


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
