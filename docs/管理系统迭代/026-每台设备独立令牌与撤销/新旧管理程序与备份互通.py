"""Exercise the unmodified v1.7 administrator against pre- and post-upgrade workspaces."""
import hashlib
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path

from local_qwen.accounts import Accounts
from local_qwen.backup import ACCOUNTS
from local_qwen.config import REPO_ROOT


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        previous = root/"v1.7"
        subprocess.run(["git","-c","advice.detachedHead=false","clone","--no-hardlinks","--quiet","--branch",
                        "manager-v1.7.0",REPO_ROOT,previous],check=True)
        source = root/"workspace"
        def command(repo,*args,workspace=source):
            result = subprocess.run([repo/"scripts/qwen-manager",*args],cwd=repo,text=True,capture_output=True,
                                    env={**os.environ,"PYTHONPATH":str(repo/"src"),"QWEN_MANAGER_HOME":str(workspace)})
            assert result.returncode==0,result.stderr
            return result.stdout.strip()
        first = command(previous,"issue","旧账号")
        command(previous,"access","旧账号","--models","l1","--limit","2")
        old_zip = root/"before.zip"
        command(previous,"backup",old_zip)
        old_restore = Path(command(REPO_ROOT,"restore",old_zip,"--into",root))
        recovered = Accounts(old_restore)
        assert recovered.lookup(first) is None and recovered.list_devices("旧账号")==[]
        assert recovered.list_users()[0]["concurrency"]==2
        tablet = command(REPO_ROOT,"device","issue","旧账号","平板")
        phone = command(REPO_ROOT,"device","issue","旧账号","手机")
        live = Accounts(source)
        owner = live.lookup(first)
        assert live.lookup(tablet).id==live.lookup(phone).id==owner.id
        live.workspace(owner).remember("站点","北站")
        mixed_zip = root/"mixed.zip"
        command(previous,"backup",mixed_zip)
        with zipfile.ZipFile(mixed_zip) as archive:
            payload = archive.read(ACCOUNTS)
            for secret in (first,tablet,phone):
                assert secret.encode() not in payload
                assert hashlib.sha256(secret.encode()).hexdigest().encode() not in payload
        mixed_restore = Path(command(REPO_ROOT,"restore",mixed_zip,"--into",root))
        mixed = Accounts(mixed_restore)
        assert not any(d["enabled"] for d in mixed.list_devices("旧账号"))
        fresh = command(previous,"rotate","旧账号",workspace=mixed_restore)
        assert mixed.lookup(tablet) is None and mixed.lookup(phone) is None
        assert mixed.workspace(mixed.lookup(fresh)).memories()[0]["value"]=="北站"
        assert live.lookup(tablet) is not None and live.lookup(phone) is not None
        rotated = command(previous,"rotate","旧账号")
        assert live.lookup(rotated) and all(live.lookup(key) is None for key in (first,tablet,phone))
        new_phone = command(REPO_ROOT,"device","rotate","旧账号","手机")
        command(previous,"revoke","旧账号")
        assert live.lookup(rotated) is None and live.lookup(new_phone) is None
        print("真实 v1.7 管理程序创建旧库与备份，新版成功恢复权限与额度。原主令牌可继续使用升级后的源工作区。")
        print("在升级后的工作区运行旧版 backup，归档中主令牌、两台设备令牌及其摘要均已清除。"
              "旧版 rotate 和 revoke 均使已签发的设备凭据随账号一起失效。")
        print("恢复出的工作区可换发凭据并读取原记忆，在线源工作区保留自己的授权。")


if __name__=="__main__":
    main()
