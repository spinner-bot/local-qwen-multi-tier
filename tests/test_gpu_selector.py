import os
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
SELECTOR = REPO / "scripts" / "llm-select-gpus"


class GpuSelectorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.bin_dir = Path(self.temp_dir.name)
        fake = self.bin_dir / "nvidia-smi"
        fake.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \"$*\" == *'--query-gpu=index'* ]]; then printf '0\\n1\\n2\\n3\\n'; exit 0; fi\n"
            "gpu=\"${*#*--id=}\"; gpu=\"${gpu%% *}\"\n"
            "if [[ \"$*\" == *'--query-gpu=memory.used'* ]]; then\n"
            "  case \"$gpu\" in 0) echo 4000;; 1) echo 1000;; 2) echo 800;; 3) echo 1200;; esac; exit 0\n"
            "fi\n"
            "case \"$gpu\" in 1) echo '123, other.py, 900 MiB';; *) :;; esac\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{self.bin_dir}:{os.environ['PATH']}"}
        self.env.pop("LLM_GPU_POOL", None)
        self.env["QWEN_GPU_LEASE_DIR"] = str(self.bin_dir / "leases")

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_selector(self, count, pool=None):
        env = dict(self.env)
        if pool is not None:
            env["LLM_GPU_POOL"] = pool
        return subprocess.run(
            [str(SELECTOR), str(count)], env=env, text=True, capture_output=True
        )

    def test_selects_any_free_cards_and_skips_busy_devices(self):
        result = self.run_selector(2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "2,3")

    def test_restricts_selection_to_requested_pool(self):
        result = self.run_selector(1, "3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "3")

    def test_duplicate_or_unknown_state_never_allocates(self):
        self.assertNotEqual(self.run_selector(2, "2,2").returncode, 0)
        fake = self.bin_dir / "nvidia-smi"
        fake.write_text("#!/bin/sh\ncase \"$*\" in *memory.used*) echo 123;; *) exit 1;; esac\n")
        self.assertNotEqual(self.run_selector(1, "2").returncode, 0)

    def test_reservation_survives_exec_and_releases_on_exit(self):
        env = {**self.env, "SCRIPT_DIR":str(SELECTOR.parent), "LLM_GPU_POOL":"2,3"}
        script = 'source "$SCRIPT_DIR/gpu-lease.sh"; reserve_gpus 1 || exit 1; echo "$GPUS"; exec sleep 60'
        holder = subprocess.Popen(["bash","-c",script], env=env, stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "2")
            self.assertEqual(self.run_selector(1,"2,3").stdout.strip(), "3")
            self.assertEqual(self.run_selector("--inspect", "2,3").stdout.splitlines(), ["2 busy", "3 idle"])
            self.assertNotEqual(self.run_selector(2,"2,3").returncode, 0)
        finally:
            holder.terminate()
            holder.wait(timeout=3)
            holder.stdout.close()
        self.assertEqual(self.run_selector(2,"2,3").stdout.strip(), "2,3")

    def test_inspection_uses_selector_rules_without_reserving(self):
        result = self.run_selector("--inspect", "1,0,3,2,3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["1 busy", "0 busy", "3 idle", "2 idle"])
        self.assertFalse((self.bin_dir / "leases").exists())
        fake = self.bin_dir / "nvidia-smi"
        fake.write_text("#!/bin/sh\ncase \"$*\" in *memory.used*) echo 100;; *) exit 1;; esac\n")
        self.assertEqual(self.run_selector("--inspect", "2").stdout, "2 unknown\n")
        fake.write_text("#!/bin/sh\nexit 1\n")
        self.assertEqual(self.run_selector("--inspect", "3").stdout, "3 unknown\n")

    def test_groups_never_combine_and_fallback_to_another_group(self):
        (self.bin_dir / "nvidia-smi").write_text(
            "#!/bin/sh\ncase \"$*\" in *memory.used*) echo 100;; esac\n")
        split = self.run_selector(4, "0,1,4,5")
        self.assertEqual(split.returncode, 1)
        self.assertIn("仅找到 2 张", split.stderr)
        self.assertEqual(self.run_selector(4, "0,4,1,5,6,7").stdout.strip(), "4,5,6,7")
        self.assertEqual(self.run_selector(2, "0,4,2,6").stdout.strip(), "0,2")
        self.assertEqual(self.run_selector(5, "0,1,2,3,4,5,6,7").returncode, 2)
        self.assertEqual(self.run_selector(1, "").returncode, 1)

    def test_fails_when_pool_has_too_few_free_cards(self):
        result = self.run_selector(1, "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("仅找到 0 张", result.stderr)


if __name__ == "__main__":
    unittest.main()
