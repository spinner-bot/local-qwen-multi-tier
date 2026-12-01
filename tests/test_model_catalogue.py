import asyncio
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from local_qwen.accounts import Accounts
from local_qwen.backend import gpu_groups
from local_qwen.config import get_tier
from local_qwen.gateway import create_app
from local_qwen.model_catalogue import ModelCatalogue, capacity, inspect_groups
from local_qwen.scheduler import Scheduler
from test_scheduler import FakeBackend


class GPUCapacityTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_cards_in_same_permitted_group_count(self):
        with patch.dict(os.environ, {"LLM_GPU_POOL": "0,1,4,5,6,9"}):
            self.assertEqual(gpu_groups(), [("0", "1"), ("4", "5", "6")])
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "nvidia-smi"
            probe.write_text("""#!/bin/sh
case "$*" in
  *--id=5*) exit 1;;
  *--id=1*memory.used*) echo 4000;;
  *memory.used*) echo 100;;
esac
""")
            probe.chmod(0o700)
            env = {"PATH": tmp + ":" + os.environ["PATH"], "QWEN_GPU_LEASE_DIR": tmp}
            with patch.dict(os.environ, env):
                counts = await inspect_groups([("0", "1"), ("4", "5", "6")])
            self.assertEqual(counts, [(1, 1), (2, 3)])
            for tp, expected in [(1, "enough"), (2, "enough"), (3, "unknown"), (4, "insufficient")]:
                self.assertEqual(capacity(counts, tp), expected)
        self.assertEqual(capacity(await inspect_groups([(), ()]), 1), "insufficient")

    async def test_unresponsive_gpu_query_times_out_and_releases_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pidfile = root / "pid"
            fake = root / "nvidia-smi"
            fake.write_text("#!/bin/sh\necho $$ > \"$GPU_PROBE_PID\"\nexec sleep 60\n")
            fake.chmod(0o700)
            env = {"PATH": tmp + ":" + os.environ["PATH"], "GPU_PROBE_PID": str(pidfile),
                   "QWEN_GPU_LEASE_DIR": tmp}
            with patch.dict(os.environ, env):
                result = await asyncio.wait_for(inspect_groups([("0",)]), 9)
            self.assertEqual(result, [(0, 1)])
            pid = int(pidfile.read_text())
            stat = Path(f"/proc/{pid}/stat")
            for _ in range(100):
                try:
                    if stat.read_text().split()[2] == "Z":
                        break
                except FileNotFoundError:
                    break
                await asyncio.sleep(.01)
            else:
                self.fail("GPU 查询在超时后仍占用进程")

    async def test_unreadable_topology_keeps_the_catalogue_available(self):
        scheduler = Scheduler(FakeBackend())
        with patch("local_qwen.model_catalogue.gpu_groups", side_effect=FileNotFoundError()), patch(
                "local_qwen.model_catalogue.weight_states", return_value={"l1":"ready"}), patch(
                "local_qwen.model_catalogue.inspect_groups") as probe:
            data = await ModelCatalogue().read([get_tier("l1")], scheduler)
        probe.assert_not_called()
        row, = data["data"]
        self.assertEqual((row["gpu_capacity"], row["weights"]), ("unknown", "ready"))

    async def test_concurrent_readers_share_probe_and_expiry_rechecks(self):
        tier = get_tier("l1")
        catalogue = ModelCatalogue()
        scheduler = Scheduler(FakeBackend())
        async def observe(groups):
            await asyncio.sleep(.03)
            return [(0, 0)]
        with patch("local_qwen.model_catalogue.inspect_groups", side_effect=observe) as probe, patch(
                "local_qwen.model_catalogue.weight_states", return_value={"l1":"ready"}):
            rows = await asyncio.gather(*(catalogue.read([tier], scheduler) for _ in range(16)))
            self.assertTrue(all(row == rows[0] for row in rows))
            self.assertEqual(probe.await_count, 1)
            catalogue.expires = 0
            await catalogue.read([tier], scheduler)
            self.assertEqual(probe.await_count, 2)

    async def test_runtime_distinguishes_loading_warm_and_crashed(self):
        tier = get_tier("l2")
        entered, release = asyncio.Event(), asyncio.Event()
        engine = FakeBackend()
        async def start(_):
            entered.set()
            await release.wait()
            engine.alive = True
        engine.start = start
        scheduler = Scheduler(engine)
        async def use():
            async with scheduler.lease("alice", tier):
                pass
        catalogue = ModelCatalogue()
        async def row():
            return (await catalogue.read([tier], scheduler))["data"][0]
        with patch("local_qwen.model_catalogue.inspect_groups", return_value=[(0, 0)]), patch(
                "local_qwen.model_catalogue.weight_states", return_value={"l2":"ready"}):
            job = asyncio.create_task(use())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual((await row())["runtime"], "loading")
            finally:
                release.set()
                await job
            loaded = await row()
            self.assertEqual((loaded["runtime"], loaded["gpu_capacity"]), ("warm", "insufficient"))
            engine.alive = False
            self.assertEqual((await row())["runtime"], "standby")


class CatalogueAccessTests(unittest.TestCase):
    def test_only_authorized_weights_are_read_and_no_instance_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            accounts = Accounts(root / "accounts")
            auth = {"Authorization": "Bearer " + accounts.issue("alice")}
            accounts.configure("alice", models="none")
            engine = FakeBackend()
            tiers = {name: replace(get_tier(name), local_path=root / name) for name in ("l1", "l3q")}
            with patch("local_qwen.gateway.load_tiers", return_value=tiers), patch(
                    "local_qwen.model_catalogue.inspect_groups", new=AsyncMock(return_value=[(1, 1)])) as probe, patch(
                    "local_qwen.model_catalogue.verify_model_dir", side_effect=[["private filepath"], OSError()]) as verify:
                with TestClient(create_app(accounts, engine)) as client:
                    self.assertEqual(client.get("/api/models").status_code, 401)
                    self.assertEqual(client.get("/api/models", headers=auth).json(), {"sampled_at": None, "data": []})
                    probe.assert_not_awaited()
                    verify.assert_not_called()
                    accounts.configure("alice", models="l3q")
                    response = client.get("/api/models", headers=auth)
                    self.assertEqual(response.headers["cache-control"], "private, no-store")
                    self.assertNotIn("private filepath", response.text)
                    self.assertNotIn(str(root), response.text)
                    row, = response.json()["data"]
                    self.assertEqual(row, {"id":"l3q", "checkpoint":"Qwen3.5-27B", "format":"bf16",
                        "context_tokens":32768, "required_gpus":2, "weights":"incomplete",
                        "gpu_capacity":"insufficient", "runtime":"standby"})
                    verify.assert_called_once_with(root / "l3q")
                    accounts.configure("alice", models="l1")
                    row, = client.get("/api/models", headers=auth).json()["data"]
                    self.assertEqual((row["id"], row["weights"], row["gpu_capacity"]), ("l1", "unknown", "enough"))
                    self.assertEqual(client.get("/v1/models", headers=auth).json()["data"], [
                        {"id":"l1", "object":"model", "created":0, "owned_by":"local"}])
                    probe.assert_awaited_once()
                    self.assertFalse(engine.starts)
