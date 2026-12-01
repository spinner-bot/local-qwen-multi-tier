"""Download a tiny synthetic checkpoint through the installed hf CLI on loopback."""
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from local_qwen.config import REPO_ROOT


REPO = "fixture/qwen"
REV = "c"*40
INDEX = "model.safetensors.index.json"
SHARDS = ["part-1.safetensors", "part-2.safetensors"]
FILES = {INDEX:json.dumps({"weight_map":dict(zip(("a","b"), SHARDS))}).encode(), "config.json":b"{}",
         "tokenizer_config.json":b"{}", "tokenizer.json":b"{}", SHARDS[0]:b"A"*8192, SHARDS[1]:b"B"*8192,
         ".download_complete":b"untrusted upstream marker"}


def etag(name):
    payload = FILES[name]
    if name in SHARDS:
        return hashlib.sha256(payload).hexdigest()
    return hashlib.sha1(b"blob %d\0" % len(payload)+payload).hexdigest()


class Mirror(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.respond(False)

    def do_GET(self):
        self.respond(True)

    def respond(self, send_body):
        path = urlsplit(self.path).path
        if path.startswith("/api/models/"+REPO+"/tree/"):
            rows = []
            for name, data in FILES.items():
                row = {"path":name, "type":"file", "size":len(data), "oid":etag(name)[:40]}
                if name in SHARDS:
                    row["lfs"] = {"size":len(data),"oid":etag(name),"pointerSize":128}
                rows.append(row)
            data = json.dumps(rows).encode()
        elif path.startswith("/api/models/"+REPO):
            data = json.dumps({"id":REPO,"sha":REV}).encode()
        elif path.startswith("/"+REPO+"/resolve/") and path.rsplit("/",1)[-1] in FILES:
            name = path.rsplit("/",1)[-1]
            data = FILES[name]
            self.send_response(200)
            self.send_header("X-Repo-Commit", REV)
            self.send_header("ETag", '"'+etag(name)+'"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if send_body:
                self.server.payloads.append(name)
                self.wfile.write(data)
            return
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


def main():
    interfaces = json.loads(subprocess.check_output(["ip","-j","link"]))
    assert [link["ifname"] for link in interfaces] == ["lo"]
    hf = os.environ.get("HF_BIN", "/data/Users/zrh/.envs/envs/hf-dl/bin/hf")
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1",0),Mirror) as mirror:
        root = Path(tmp)
        (root/"scripts").mkdir()
        (root/"config").mkdir()
        (root/"src").symlink_to(REPO_ROOT/"src")
        launcher = root/"scripts/download-models"
        shutil.copy2(REPO_ROOT/"scripts/download-models",launcher)
        dest = root/"weights"
        (root/"config/tiers.env").write_text("\n".join([
            "TIERS=l1","DOWNLOAD_ORDER=l1","TIER_l1_SIZE_GB=0","TIER_l1_REPO="+REPO,
            "HF_BIN="+shlex.quote(hf), "LLM_RUN="+shlex.quote(tmp), "TIER_l1_PATH="+shlex.quote(str(dest))]))
        env = {k:v for k,v in os.environ.items() if not k.lower().endswith("_proxy") and not k.startswith("HF_")}
        env.update(HF_HOME=str(root/"hub"), HF_ENDPOINT="http://127.0.0.1:"+str(mirror.server_port),
                   HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_DISABLE_UPDATE_CHECK="1",
                   HF_HUB_DISABLE_IMPLICIT_TOKEN="1", HF_HUB_DISABLE_XET="1", HF_HUB_DISABLE_PROGRESS_BARS="1",
                   PYTHONDONTWRITEBYTECODE="1", LLM_RUN_DIR=str(root/"run"))
        mirror.payloads = []
        worker = threading.Thread(target=mirror.serve_forever,daemon=True)
        worker.start()
        try:
            subprocess.run([launcher,"l1"], env=env, check=True,timeout=60)
            marker = dest/".download_complete"
            assert marker.read_bytes() == b""
            assert Counter(mirror.payloads) == Counter(name for name in FILES if name != marker.name)
            print("真实 hf 从仅回环镜像取得 6 个文件，仓库中的同名标记已排除。",flush=True)
            shard = dest/SHARDS[0]
            stamp = shard.stat()
            shard.write_bytes(b"C"*len(FILES[SHARDS[0]]))
            os.utime(shard,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
            mirror.payloads.clear()
            subprocess.run([launcher,"--deep","l1"],env=env,check=True,timeout=60)
            assert mirror.payloads == [SHARDS[0]]
            assert marker.is_file() and shard.read_bytes() == FILES[SHARDS[0]]
            print("等长损坏并保留原 mtime 后，真实 hf 仅重传一个 8192 字节的受损分片。仍在同一下载版本。",flush=True)
        finally:
            mirror.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
