"""Read-only local model and GPU availability for the user-facing catalogue."""
import asyncio
import os
import signal
import time
from datetime import datetime, timezone

from .artifacts import verify_model_dir
from .backend import gpu_groups
from .config import REPO_ROOT


async def inspect_groups(groups):
    cards = [card for group in groups for card in group]
    states = {}
    if cards:
        try:
            proc = await asyncio.create_subprocess_exec(
                REPO_ROOT / "scripts/llm-select-gpus", "--inspect",
                env={**os.environ, "LLM_GPU_POOL": ",".join(cards)},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True)
        except OSError:
            proc = None
        if proc:
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), timeout=6)
                if proc.returncode == 0:
                    for line in output.decode("ascii", errors="replace").splitlines():
                        pair = line.split()
                        if len(pair) == 2 and pair[1] in {"idle", "busy", "unknown"}:
                            states[pair[0]] = pair[1]
            except asyncio.TimeoutError:
                pass
            finally:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.communicate()
    # The second count includes unobserved devices. It bounds what could be available.
    return [(sum(states.get(card) == "idle" for card in group),
             sum(states.get(card) != "busy" for card in group)) for group in groups]


def weight_states(tiers):
    result = {}
    for tier in tiers:
        try:
            result[tier.name] = "incomplete" if verify_model_dir(tier.local_path) else "ready"
        except OSError:
            result[tier.name] = "unknown"
    return result


def capacity(groups, required):
    if groups is None:
        return "unknown"
    if any(idle >= required for idle, possible in groups):
        return "enough"
    if any(possible >= required for idle, possible in groups):
        return "unknown"
    return "insufficient"


class ModelCatalogue:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.expires = 0
        self.groups = []
        self.sampled_at = None

    async def read(self, tiers, scheduler):
        if not tiers:
            return {"sampled_at": None, "data": []}
        async with self.lock:
            if time.monotonic() >= self.expires:
                try:
                    configured = gpu_groups()
                except (OSError, UnicodeError):
                    self.groups = None
                else:
                    self.groups = await inspect_groups(configured)
                self.sampled_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                self.expires = time.monotonic() + 5
            groups, sampled_at = self.groups, self.sampled_at
        weights = await asyncio.to_thread(weight_states, tiers)
        status = scheduler.status()
        rows = []
        for tier in tiers:
            runtime = "standby"
            if status["loading"] == tier.name:
                runtime = "loading"
            elif scheduler.backend.alive and status["model"] == tier.name:
                runtime = "warm"
            rows.append({"id": tier.name, "checkpoint": tier.checkpoint or tier.name,
                         "format": tier.format, "context_tokens": tier.context_tokens,
                         "required_gpus": tier.tp, "weights": weights[tier.name],
                         "gpu_capacity": capacity(groups, tier.tp), "runtime": runtime})
        return {"sampled_at": sampled_at, "data": rows}
