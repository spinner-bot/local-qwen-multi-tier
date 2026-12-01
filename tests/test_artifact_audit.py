import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from local_qwen import artifact_audit as audit
from local_qwen import artifacts


class OfflineAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / ".cache/huggingface/download"
        self.shard = "nested/weights.safetensors"
        (self.root / ".download_complete").touch()
        index = json.dumps({"weight_map": {"a": self.shard, "b": self.shard}}).encode()
        self.install(audit.INDEX, index, git=True)
        for name in audit.REQUIRED:
            self.install(name, b"{}", git=True)
        self.install(self.shard, b"locally stored model weight bytes")

    def install(self, name, content, *, git=False, rev="a" * 40):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
        meta = self.cache / (name + ".metadata")
        meta.parent.mkdir(exist_ok=True, parents=True)
        baseline = (hashlib.sha1(b"blob %d\0" % len(content) + content) if git
                    else hashlib.sha256(content))
        meta.write_text(rev + "\n" + baseline.hexdigest() + "\n1.0\n")

    def report(self):
        return audit.audit_model_dir(self.root)

    def item(self, report, name):
        return next(item for item in report["files"] if item["name"] == name)

    def test_mixed_algorithms_nested_deduplicated_shards_and_multi_chunk_reads(self):
        self.install("chat_template.jinja", "你好".encode(), git=True)
        progress = []
        with patch.object(audit, "CHUNK", 3):
            result = audit.audit_model_dir(self.root, on_shard=lambda *event: progress.append(event))
        self.assertEqual(progress, [(1, 1, self.shard)])
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["indexed_shards"], 1)
        self.assertEqual(len(result["files"]), 6)
        self.assertEqual(result["bytes_read"], sum((self.root / item["name"]).stat().st_size
                                                   for item in result["files"]))
        self.assertEqual(self.item(result, audit.INDEX)["algorithm"], "git-blob-sha1")
        self.assertEqual(self.item(result, self.shard)["algorithm"], "sha256")

    def test_fast_check_passes_but_deep_check_detects_bit_flip_and_nonempty_truncation(self):
        path = self.root / self.shard
        original = path.read_bytes()
        for changed in (original[:6] + bytes([original[6] ^ 1]) + original[7:], original[:-1]):
            with self.subTest(size=len(changed)):
                path.write_bytes(changed)
                self.assertEqual(artifacts.verify_model_dir(self.root), [])
                result = self.report()
                self.assertFalse(result["verified"])
                item = self.item(result, self.shard)
                self.assertEqual(item["status"], "mismatch")
                self.assertNotEqual(item["actual"], item["expected"])

    def test_zero_byte_required_config_with_matching_baseline_is_invalid(self):
        self.install("tokenizer.json", b"", git=True)
        result = self.report()
        self.assertFalse(result["verified"])
        self.assertEqual(self.item(result, "tokenizer.json")["status"], "invalid")

    def test_zero_byte_shard_with_matching_baseline_and_absent_shard(self):
        self.install(self.shard, b"")
        self.assertEqual(self.item(self.report(), self.shard)["status"], "invalid")
        (self.root / self.shard).unlink()
        self.assertEqual(self.item(self.report(), self.shard)["status"], "missing")

    def test_wrong_revision_unknown_digest_missing_baseline_and_fifo(self):
        meta = self.cache / (self.shard + ".metadata")
        self.install(self.shard, b"other revision", rev="b" * 40)
        for case in ("mixed", "unknown", "missing", "fifo"):
            with self.subTest(case=case):
                if case == "unknown":
                    meta.write_text("a" * 40 + "\nunspecified\n1.0\n")
                elif case == "missing":
                    meta.unlink()
                elif case == "fifo":
                    os.mkfifo(meta)
                result = self.report()
                self.assertFalse(result["verified"])
                item = self.item(result, self.shard)
                self.assertEqual(item["status"], "unverified")
                self.assertEqual(item["bytes_read"], 0)

    def test_persisted_optional_baseline_detects_missing_template(self):
        self.install("chat_template.jinja", b"template", git=True)
        (self.root / "chat_template.jinja").unlink()
        self.assertEqual(self.item(self.report(), "chat_template.jinja")["status"], "missing")
        (self.root / ".download_complete").unlink()
        self.assertTrue(any("标记" in error for error in self.report()["errors"]))

    def test_modified_index_cannot_hide_a_shard_and_signed_bad_paths_are_diagnosed(self):
        index = self.root / audit.INDEX
        index.write_bytes(b'{"weight_map":{}}')
        result = self.report()
        self.assertFalse(result["verified"])
        self.assertEqual(self.item(result, audit.INDEX)["status"], "mismatch")
        self.assertEqual(result["indexed_shards"], 0)
        for payload in (b"broken", b'{"weight_map":{}}', b'{"weight_map":{"x":"../outside"}}'):
            self.install(audit.INDEX, payload)
            result = self.report()
            self.assertFalse(result["verified"])
            self.assertTrue(result["errors"])
            self.assertEqual(self.item(result, audit.INDEX)["algorithm"], "sha256")

    def test_late_replacement_of_previously_read_file_or_baseline(self):
        original = audit._inspect
        for target in (self.root / audit.INDEX, self.cache / (audit.INDEX + ".metadata")):
            with self.subTest(path=target):
                def inspect(root, cache, name, revision, stamps):
                    item = original(root, cache, name, revision, stamps)
                    if name == self.shard:
                        replacement = target.with_suffix(".replacement")
                        replacement.write_bytes(target.read_bytes())
                        replacement.replace(target)
                    return item
                with patch.object(audit, "_inspect", inspect):
                    result = self.report()
                self.assertFalse(result["verified"])
                self.assertEqual(self.item(result, audit.INDEX)["status"], "changed")

    def test_cli_reports_all_tiers_continues_after_failure_and_returns_nonzero(self):
        rows = [{"tier": "L1", "local_path": str(self.root), "model": "good", "status": "planned"},
                {"tier": "L3Q", "local_path": str(self.root / "absent"), "model": "absent",
                 "status": "optional"}]
        for flags, exit_code, tiers in (([], 0, ["l1"]), (["L3Q"], 1, ["l3q"]),
                                      (["--all"], 1, ["l1", "l3q"])):
            output, diagnostics = io.StringIO(), io.StringIO()
            with patch.object(artifacts, "_registry", return_value=rows), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(diagnostics):
                self.assertEqual(artifacts.main(["--deep", "--json", "--progress", *flags]), exit_code)
            self.assertEqual("l1 [1/1] " + self.shard in diagnostics.getvalue(), "l1" in tiers)
            doc = json.loads(output.getvalue())
            self.assertEqual(doc["schema_version"], 1)
            self.assertEqual([m["tier"] for m in doc["models"]], tiers)


if __name__ == "__main__":
    unittest.main()
