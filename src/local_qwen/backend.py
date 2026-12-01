"""Single local vLLM process owned by the gateway."""
import asyncio
import os
import secrets
import sys
from pathlib import Path

import httpx

from .config import REPO_ROOT, Tier


class Unavailable(RuntimeError):
    code = "backend_unavailable"


class NoAvailableGPUs(Unavailable):
    code = "insufficient_gpus"


def gpu_groups():
    """Return the permitted devices in each physical four-card group."""
    pool = os.environ.get("LLM_GPU_POOL")
    allowed = set(pool.split(",")) if pool is not None else None
    groups = (REPO_ROOT / "config/gpu-groups").read_text().splitlines()
    return [tuple(card for card in line.split() if allowed is None or card in allowed)
            for line in groups if line.strip()]


class Backend:
    def __init__(self, root: Path, port: int = 8129):
        self.root = root
        self.url = f"http://127.0.0.1:{port}/v1"
        self.port = port
        self.process = None
        self.headers = {}

    @property
    def alive(self):
        return self.process is not None and self.process.returncode is None

    async def start(self, tier: Tier):
        key = secrets.token_urlsafe(32)
        self.headers = {"Authorization": f"Bearer {key}"}
        env = {**os.environ, "VLLM_API_KEY": key,
               "QWEN_BACKEND_PORT": str(self.port)}
        with (self.root / f"{tier.name}.log").open("ab") as log:
            self.process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "local_qwen.supervisor",
                REPO_ROOT / "scripts/llm-up", tier.name, "--foreground",
                env=env, stdin=asyncio.subprocess.PIPE, stdout=log, stderr=log)
        async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
            for _ in range(900):
                if not self.alive:
                    break
                try:
                    response = await client.get(self.url + "/models", headers=self.headers)
                    if response.is_success and any(m["id"] == tier.name for m in response.json()["data"]):
                        return
                except (httpx.TransportError, KeyError, ValueError, TypeError):
                    pass
                await asyncio.sleep(1)
        if self.process.returncode == 75:
            raise NoAvailableGPUs(f"{tier.name} 需要同组 {tier.tp} 张空闲 GPU，稍后重试")
        raise Unavailable(f"{tier.name} 启动失败，请检查管理目录下的 {tier.name}.log")

    async def stop(self):
        if self.process:
            self.process.stdin.close()
            await self.process.wait()
            self.process = None
        self.headers = {}
