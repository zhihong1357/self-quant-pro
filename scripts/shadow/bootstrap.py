"""Cloud Run entry point of the G5 U1 shadow job (Decision 0046, 0047, 0048).

Unlike the G2 data recorder (`scripts/recorder/bootstrap.py`, Decision 0027 item 3),
G5 production compute MUST obey Rule 10: deployments only happen through GitHub
Actions `production` environment approval (`.github/workflows/deploy-g5-shadow.yml`),
which pins an exact 40-character git commit SHA into `SQP_DEPLOY_COMMIT`.

This bootstrap fails closed if `SQP_DEPLOY_COMMIT` is missing, malformed, or does not
match the downloaded archive's commit comment. It never pulls floating `main`.

Standard library only: the image (`python:3.12-slim`) has nothing else.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

REPO = "zhihong1357/self-quant-pro"
UV = "0.11.32"
SHA = re.compile(r"^[0-9a-f]{40}$")


def _get(url: str, timeout: float = 120, attempts: int = 3) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "self-quant-pro-g5-shadow"})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                return resp.read()
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(15 * 2**attempt)
    raise AssertionError("unreachable")


def pinned_commit(env: dict[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    sha = source.get("SQP_DEPLOY_COMMIT", "").strip()
    if not SHA.match(sha):
        raise ValueError(
            "缺少或非法 SQP_DEPLOY_COMMIT（必须是 40 位小写十六进制提交哈希；"
            "G5 生产作业禁止自动拉取浮动 main，必须经由 production 环境审批部署）"
        )
    return sha


def verify_archive_commit(bundle: zipfile.ZipFile, expected_sha: str) -> str:
    comment = bundle.comment.decode("ascii", "replace").strip()
    if comment != expected_sha:
        raise ValueError(
            f"下载的代码包提交号与已审批提交不符：预期 {expected_sha}，实际 {comment or '空'}"
        )
    return comment


def main() -> int:
    sha = pinned_commit()
    work = tempfile.mkdtemp(prefix="sqp-shadow-")
    archive = _get(f"https://codeload.github.com/{REPO}/zip/{sha}")
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        verify_archive_commit(bundle, sha)
        tops = {name.split("/", 1)[0] for name in bundle.namelist()}
        if len(tops) != 1:
            raise ValueError("下载的代码包结构不对")
        bundle.extractall(work)
    print(f"G5 影子作业开始：已审批提交 {sha}", flush=True)
    root = os.path.join(work, tops.pop())
    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--no-cache-dir", f"uv=={UV}"]
    subprocess.run(pip, check=True)
    env = dict(os.environ, UV_CACHE_DIR=os.path.join(work, ".uv-cache"), SQP_CODE_COMMIT=sha)
    command = ["uv", "run", "--locked", "--no-dev", "--directory", root]
    command += ["sqp", "shadow", "run-u1", "--repo", root]
    if os.environ.get("SQP_PROBE") == "1":
        command.append("--probe")
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    sys.exit(main())
