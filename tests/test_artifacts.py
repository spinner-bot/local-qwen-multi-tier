import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from local_qwen.artifacts import verify_model_dir


class ModelArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.model_dir = Path(self.temp_dir.name)
        (self.model_dir / ".download_complete").touch()
        (self.model_dir / "config.json").write_text("{}", encoding="utf-8")
        (self.model_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")
        (self.model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
        index = {"weight_map": {"layer.weight": "model-00001.safetensors"}}
        (self.model_dir / "model.safetensors.index.json").write_text(json.dumps(index), encoding="utf-8")
        (self.model_dir / "model-00001.safetensors").write_bytes(b"weights")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_complete_model_directory_passes(self):
        self.assertEqual(verify_model_dir(self.model_dir), [])

    def test_missing_tokenizer_and_empty_configuration_are_not_ready(self):
        (self.model_dir / "tokenizer.json").unlink()
        (self.model_dir / "config.json").write_bytes(b"")
        self.assertEqual(verify_model_dir(self.model_dir), ["配置文件为空：config.json", "缺少文件：tokenizer.json"])

    def test_missing_marker_fails(self):
        (self.model_dir / ".download_complete").unlink()
        self.assertIn("缺少 .download_complete 标记", verify_model_dir(self.model_dir))

    def test_missing_indexed_shard_fails(self):
        (self.model_dir / "model-00001.safetensors").unlink()
        errors = verify_model_dir(self.model_dir)
        self.assertTrue(any("权重分片缺失" in item for item in errors))

    def test_malformed_shard_map_returns_a_diagnostic(self):
        index = self.model_dir / "model.safetensors.index.json"
        for mapping in (None, [], {"x": 2}, {"x": ""}, {"x": "../other/file"}, {"x": "/tmp/x"}):
            with self.subTest(mapping=mapping):
                index.write_text(json.dumps({"weight_map": mapping}))
                self.assertIn("索引文件无效", verify_model_dir(self.model_dir)[0])
        (self.model_dir / "subdir").mkdir()
        (self.model_dir / "subdir" / "w.safetensors").write_bytes(b"test")
        index.write_text(json.dumps({"weight_map": {"x": "subdir/w.safetensors"}}))
        self.assertEqual(verify_model_dir(self.model_dir), [])

    def test_missing_tokenizer_config_fails(self):
        (self.model_dir / "tokenizer_config.json").unlink()
        errors = verify_model_dir(self.model_dir)
        self.assertIn("缺少文件：tokenizer_config.json", errors)


if __name__ == "__main__":
    unittest.main()
