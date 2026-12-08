"""Fault injection ("chaos switches") for controlled chaos experiments (Milestone 4.6).

Every switch is OFF by default and can only be turned on through an environment variable
(CHAOS_*), never through an HTTP endpoint: changing a pod's environment already needs
access to the cluster, so the switches give an attacker nothing new. Guide: docs/chaos.md.

Request faults (a FastAPI dependency on the business routes only, never on /health, /ready,
/metrics):
- CHAOS_LATENCY_MS:   wait this long before handling each request.
- CHAOS_ERROR_RATE:   answer this share of requests (0.0-1.0) with 500 Internal Server Error.

Background faults (threads started with the app):
- CHAOS_MEMORY_LEAK_MB_PER_MIN: keep allocating memory until the container is OOMKilled.
- CHAOS_CPU_BURN:               a busy loop that uses all the CPU the container may use. It runs
                                in a separate process: a thread would also fight the request
                                handlers for Python's GIL, slow /health and get the pod
                                restarted, which is a different failure from CPU throttling.

The faults run inside the matched route (a dependency runs after routing; a middleware would
run before it), so injected delays and errors are measured, counted and logged by
RequestMiddleware exactly like real ones, with the right route label.
"""

import asyncio
import logging
import multiprocessing
import random
import threading
from dataclasses import dataclass

from collections.abc import Awaitable, Callable

from fastapi import HTTPException, status

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
# Safety cap for running the service on a PC (no container memory limit there):
# the leak stops growing here. In Kubernetes the 128Mi limit is reached long before.
MAX_LEAK_MB = 1024


@dataclass
class ChaosConfig:
    """The active switches. Built once from the settings; tests change it directly."""

    latency_ms: int = 0
    error_rate: float = 0.0
    memory_leak_mb_per_min: int = 0
    cpu_burn: bool = False

    def active(self) -> list[str]:
        """Human-readable list of the switches that are on (empty = no fault)."""
        faults = []
        if self.latency_ms:
            faults.append(f"latency {self.latency_ms} ms")
        if self.error_rate:
            faults.append(f"error rate {self.error_rate:.0%}")
        if self.memory_leak_mb_per_min:
            faults.append(f"memory leak {self.memory_leak_mb_per_min} MB/min")
        if self.cpu_burn:
            faults.append("CPU burn")
        return faults


def request_faults(config: ChaosConfig) -> Callable[[], Awaitable[None]]:
    """A FastAPI dependency that adds the configured delay and errors to each request.

    Used as `include_router(router, dependencies=[Depends(request_faults(config))])`.
    """

    async def inject() -> None:
        if config.latency_ms:
            # asyncio.sleep doesn't block the server: other requests keep being handled.
            await asyncio.sleep(config.latency_ms / 1000)
        if config.error_rate and random.random() < config.error_rate:
            # The same body as a real unhandled error: clients see nothing special.
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Internal Server Error")

    return inject


def leak_memory(mb_per_min: int, stop: threading.Event, held: list[bytes]) -> None:
    """Allocate 1 MiB every 60/mb_per_min seconds and keep it, until stopped or capped."""
    interval = 60 / mb_per_min
    while not stop.wait(interval) and len(held) < MAX_LEAK_MB:
        # b"\x01" * n writes every byte, so the memory really counts (unlike untouched pages).
        held.append(b"\x01" * MIB)
    if len(held) >= MAX_LEAK_MB:
        logger.warning("Chaos memory leak stopped at its safety cap of %d MB", MAX_LEAK_MB)


def burn_cpu() -> None:
    """Spin forever (until the process is terminated). Uses one whole CPU core if allowed:
    far above our 250m limit, so the container is throttled."""
    while True:
        pass


class BackgroundFaults:
    """Starts and stops the background faults (a leak thread, a CPU-burning process)."""

    def __init__(self, config: ChaosConfig) -> None:
        self.config = config
        self.stop_event = threading.Event()
        self.held: list[bytes] = []
        self.threads: list[threading.Thread] = []
        self.processes: list[multiprocessing.process.BaseProcess] = []

    def start(self) -> None:
        if self.config.memory_leak_mb_per_min:
            # In this process: the leaked memory must count against the app's own memory.
            # daemon=True: the thread never keeps the process alive at shutdown.
            thread = threading.Thread(
                target=leak_memory,
                args=(self.config.memory_leak_mb_per_min, self.stop_event, self.held),
                name="chaos-leak_memory",
                daemon=True,
            )
            thread.start()
            self.threads.append(thread)
        if self.config.cpu_burn:
            # "spawn" starts a clean Python process (no copy of the server's threads and sockets).
            process = multiprocessing.get_context("spawn").Process(
                target=burn_cpu, name="chaos-burn_cpu", daemon=True
            )
            process.start()
            self.processes.append(process)

    def stop(self) -> None:
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=5)
        for process in self.processes:
            process.terminate()
            process.join(timeout=5)
        self.held.clear()


def log_active_faults(config: ChaosConfig) -> None:
    """A loud warning at startup, so nobody mistakes an experiment for a real problem."""
    faults = config.active()
    if faults:
        logger.warning("CHAOS EXPERIMENT ACTIVE: %s (CHAOS_* settings, docs/chaos.md)", ", ".join(faults))
