import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
INDEX = "model.safetensors.index.json"
SHARD = "nested/model.safetensors"
REVISION = "8"*40

# A hub local-dir cache can reuse a damaged nonempty file on a normal download.
PROVIDER = """#!/usr/bin/env python3
import json, os, shutil, sys, time
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["FIXTURE_ROOT"])
dest = Path(args[args.index("--local-dir")+1])
repo, *names = args[args.index("--")+1:]
with (root/"calls").open("a") as out:
    print(json.dumps(args), file=out)
assert args[0] == "download" and args[args.index("--max-workers")+1] == "4"
marker = dest/".download_complete"
assert not marker.exists()
mode = os.environ.get("PROVIDER_"+repo.split("/")[-1].upper(), "")
if mode == "pause":
    for _ in range(1000):
        if (root/"release").exists(): break
        time.sleep(.01)
    else: sys.exit(23)
if mode == "empty": sys.exit(0)
source = root/"source"
if names:
    assert "--force-download" in args and args[args.index("--revision")+1] == "8"*40
    if mode == "no-repair": sys.exit(0)
    for name in names:
        shutil.copy2(source/name, dest/name)
else:
    assert args[args.index("--exclude")+1] == ".download_complete"
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if not path.is_file(): continue
        if mode == "partial" and rel.as_posix() != "nested/model.safetensors": continue
        target = dest/rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists(): shutil.copy2(path, target)
    if mode == "partial": sys.exit(7)
"""


class PrepareModelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        source = self.root/"source"
        for name, blob in {INDEX:json.dumps({"weight_map":{"a":SHARD}}).encode(),
                           SHARD:b"cached weights", "config.json":b"{}", "tokenizer.json":b"{}",
                           "tokenizer_config.json":b"{}"}.items():
            file = source/name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(blob)
            record = source/".cache/huggingface/download"/(name+".metadata")
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(REVISION+"\n"+hashlib.sha256(blob).hexdigest()+"\n1\n")
        self.launcher = self.root/"scripts/download-models"
        self.launcher.parent.mkdir()
        shutil.copy2(REPO/"scripts/download-models", self.launcher)
        (self.root/"src").symlink_to(REPO/"src", target_is_directory=True)
        provider = self.root/"provider"
        provider.write_text(PROVIDER)
        provider.chmod(0o700)
        self.config = self.root/"config/tiers.env"
        self.config.parent.mkdir()
        config = [f"LLM_RUN={shlex.quote(str(self.root/'run'))}", f"HF_BIN={shlex.quote(str(provider))}",
                  "DOWNLOAD_ORDER='l1 l2'", "TIERS='l1 l2 l3q'"]
        for tier in ("l1","l2","l3q"):
            config.extend([f"TIER_{tier}_REPO=fixture/{tier}", f"TIER_{tier}_SIZE_GB=0",
                           f"TIER_{tier}_PATH={shlex.quote(str(self.root/tier))}"])
        self.config.write_text("\n".join(config)+"\n")
        self.env = {**os.environ,"FIXTURE_ROOT":str(self.root),"LLM_RUN_DIR":str(self.root/"log folder"),
                    "PYTHONDONTWRITEBYTECODE":"1"}

    def command(self, *args, code=0, **env):
        result = subprocess.run([self.launcher,*args], env={**self.env,**env}, capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stdout+result.stderr)
        return result.stdout

    def calls(self):
        return [json.loads(line) for line in (self.root/"calls").read_text().splitlines()]

    def test_all_explicit_duplicates_and_errors_before_any_provider_work(self):
        for args in (("l1","unknown"), ("--all","l2"), ("--unknown",)):
            self.command(*args, code=2)
        self.command("--help")
        self.assertFalse((self.root/"calls").exists())
        self.command("L3Q","l3q")
        self.command("--all")
        self.assertEqual([call[-1] for call in self.calls()], ["fixture/l3q","fixture/l1","fixture/l2"])
        for tier in ("l1","l2","l3q"):
            self.assertTrue((self.root/tier/".download_complete").is_file())

    def test_partial_failure_preserves_shard_continues_batch_and_resumes(self):
        output = self.command(code=1, PROVIDER_L1="partial")
        first = self.root/"l1"
        marker = first/".download_complete"
        stamp = (first/SHARD).stat().st_mtime_ns
        self.assertIn("未就绪层级：l1",output)
        self.assertFalse(marker.exists())
        self.assertTrue((self.root/"l2/.download_complete").is_file())
        self.command()
        self.assertTrue(marker.is_file())
        self.assertEqual((first/SHARD).stat().st_mtime_ns,stamp)
        self.assertEqual([call[-1] for call in self.calls()], ["fixture/l1","fixture/l2","fixture/l1"])

    def test_structurally_broken_marker_and_provider_false_success(self):
        directory = self.root/"l1"
        directory.mkdir()
        marker = directory/".download_complete"
        marker.touch()
        self.command("l1",code=1,PROVIDER_L1="empty")
        self.assertFalse(marker.exists())
        self.command("l1")
        (directory/"tokenizer.json").unlink()
        self.command("l1")
        self.assertTrue((directory/"tokenizer.json").is_file())
        self.assertTrue(marker.is_file())

    def test_gateway_readiness_tracks_preparation_without_restarting_or_loading(self):
        from dataclasses import replace
        from unittest.mock import AsyncMock, patch
        from fastapi.testclient import TestClient
        from local_qwen.accounts import Accounts
        from local_qwen.config import get_tier
        from local_qwen.gateway import create_app
        from test_scheduler import FakeBackend

        tier = replace(get_tier("l1"), local_path=self.root/"l1")
        accounts = Accounts(self.root/"users")
        auth = {"Authorization":"Bearer "+accounts.issue("查询")}
        engine = FakeBackend()
        with patch("local_qwen.gateway.load_tiers",return_value={"l1":tier}):
            app = create_app(accounts,engine)
        with patch("local_qwen.model_catalogue.inspect_groups",new=AsyncMock(return_value=[])), TestClient(app) as client:
            def readiness():
                response = client.get("/api/models",headers=auth)
                self.assertEqual(response.status_code,200)
                row, = response.json()["data"]
                self.assertEqual(row["runtime"],"standby")
                return row["weights"]
            self.assertEqual(readiness(),"incomplete")
            self.command("l1")
            self.assertEqual(readiness(),"ready")
            (tier.local_path/"tokenizer.json").unlink()
            self.assertEqual(readiness(),"incomplete")
            self.command("l1")
            self.assertEqual(readiness(),"ready")
        self.assertEqual(engine.starts,[])

    def test_deep_repairs_corrupt_index_then_shard_once_at_recorded_revision(self):
        self.command("l1")
        directory = self.root/"l1"
        (directory/INDEX).write_text("{")
        (directory/SHARD).write_bytes(b"xached weights")
        self.command("--deep","l1")
        calls = self.calls()
        self.assertEqual(len(calls),4)
        self.assertNotIn("--revision", calls[0])
        self.assertEqual([call[call.index("--revision")+1] for call in calls[1:]], [REVISION]*3)
        self.assertEqual([call[-1] for call in calls[-2:]], [INDEX,SHARD])
        self.assertEqual((directory/SHARD).read_bytes(),(self.root/"source"/SHARD).read_bytes())
        self.assertTrue((directory/".download_complete").is_file())

    def test_repeated_corruption_and_low_disk_never_publish_ready(self):
        self.command("l1")
        directory = self.root/"l1"
        (directory/SHARD).write_bytes(b"xached weights")
        self.command("l1","--deep",code=1,PROVIDER_L1="no-repair")
        self.assertEqual(len(self.calls()),3)
        self.assertFalse((directory/".download_complete").exists())
        with self.config.open("a") as config:
            print("TIER_l2_SIZE_GB=1000000000",file=config)
        self.command("l2",code=1)
        self.assertEqual(len(self.calls()),3)
        self.assertFalse((self.root/"l2/.download_complete").exists())

    def test_simultaneous_preparation_publishes_once_after_verification(self):
        env = {**self.env,"PROVIDER_L1":"pause"}
        with subprocess.Popen([self.launcher,"l1"],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT) as first:
            try:
                for _ in range(300):
                    if (self.root/"calls").exists(): break
                    time.sleep(.01)
                self.assertTrue((self.root/"calls").exists())
                with subprocess.Popen([self.launcher,"l1"],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT) as second:
                    try:
                        time.sleep(.1)
                        self.assertIsNone(second.poll())
                        self.assertFalse((self.root/"l1/.download_complete").exists())
                    finally:
                        (self.root/"release").touch()
                    log = second.communicate(timeout=8)[0]
                    self.assertEqual(second.returncode,0,log)
            finally:
                (self.root/"release").touch()
            log = first.communicate(timeout=8)[0]
            self.assertEqual(first.returncode,0,log)
        self.assertEqual(len(self.calls()),1)
        self.assertTrue((self.root/"l1/.download_complete").is_file())
