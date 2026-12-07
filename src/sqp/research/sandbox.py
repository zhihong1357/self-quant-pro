"""Parent-side subprocess sandbox orchestrator for study execution (decision 0033).

Two execution modes share the exact same AF_UNIX narrow channel and worker binary:
- `strict` (mandatory default for production `trial.yml`, `GcsStore`, and whenever cloud
  or OIDC credentials are present): launches the study via
  `sudo -n unshare --net --pid --fork --mount-proc --kill-child=SIGKILL -- setpriv
  --reuid=<study_uid> --regid=<study_gid> --clear-groups --no-new-privs -- env -i ...
  python -I -B -m sqp.research.worker`.
- `subprocess` (local/CI unit tests on `LocalStore` without cloud credentials): runs the
  exact same isolated worker (`env -i ... python -I -B -m sqp.research.worker`) under
  the current UID with AF_UNIX IPC, `SO_PEERCRED` verification, wall-clock timeout,
  and RSS monitoring.

Preflight verification (`preflight_check_sandbox`) always runs before `started.json`
and before `consume_vault_approval`, failing closed without burning one-time approvals.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import pwd
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sqp.data.pit import AccessRefused, IntegrityError, PointInTime
from sqp.research import ipc
from sqp.research.studies import BlindMetrics, Outcome
from sqp.storage import LocalStore, Store

BUILTIN_STUDY_PACKAGE = "sqp.research.studies"

SENSITIVE_CREDENTIAL_ENV_VARS = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    "GOOGLE_GHA_CREDS_PATH",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
)

ALLOWED_CHILD_VISIBLE_ENV_KEYS = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "HOME",
        "TMPDIR",
        "POLARS_MAX_THREADS",
        "RAYON_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MALLOC_ARENA_MAX",
        "MALLOC_MMAP_THRESHOLD_",
        "_RJEM_MALLOC_CONF",
    }
)


class IsolationPolicyError(Exception):
    """Raised when a caller attempts to weaken isolation where `strict` is mandatory."""


class IsolationPreflightError(Exception):
    """Raised when the sandbox self-check probe fails before starting a trial."""


class SandboxStudyError(Exception):
    """Internal wrapper carrying a sanitized study exception plus non-blind console text."""

    def __init__(self, cause: Exception, *, console: str = "") -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.console = console


@dataclass(frozen=True)
class SandboxResult:
    value: Outcome | BlindMetrics
    console: str = ""


@dataclass(frozen=True)
class SandboxConfig:
    mode: Literal["strict", "subprocess"] = "strict"
    study_user: str = "sqp-study"
    timeout_seconds: float = 300.0
    probe_timeout_seconds: float = 15.0
    max_table_requests: int = 64
    max_table_bytes: int = ipc.MAX_TABLE_RESP_BYTES
    max_result_bytes: int = ipc.MAX_RESULT_BYTES
    max_console_bytes: int = 256 * 1024
    max_rss_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB
    rlimit_as_bytes: int = 6 * 1024 * 1024 * 1024  # 6 GiB
    rlimit_nproc: int = 64
    rlimit_fsize_bytes: int = 16 * 1024 * 1024  # 16 MiB
    rlimit_nofile: int = 128
    polars_max_threads: int = 2
    blind_mode: bool = False


def _python_executable() -> str:
    return sys.executable


def resolve_isolation_mode(
    requested: str,
    *,
    store: Store,
    env: Mapping[str, str] | None = None,
) -> Literal["strict", "subprocess"]:
    """Fail-closed isolation policy check: production runs may never downgrade from `strict`."""
    if requested not in ("strict", "subprocess"):
        raise IsolationPolicyError(f"不支持的隔离模式：{requested!r}")
    if requested == "strict":
        return "strict"
    active_env = os.environ if env is None else env
    if not isinstance(store, LocalStore):
        raise IsolationPolicyError("真实云存储运行禁止降级隔离模式，必须使用 strict")
    if active_env.get("GITHUB_WORKFLOW") == "trial":
        raise IsolationPolicyError("trial 工作流禁止降级隔离模式，必须使用 strict")
    for var in SENSITIVE_CREDENTIAL_ENV_VARS:
        if active_env.get(var):
            raise IsolationPolicyError("检测到云或 OIDC 凭证环境变量，禁止降级隔离模式")
    return "subprocess"


def resolve_package_root(package: str) -> str:
    """Resolve the import root directory of a non-builtin study package (subprocess tests only)."""
    spec = importlib.util.find_spec(package)
    if spec is None or not spec.submodule_search_locations:
        raise IsolationPreflightError(f"找不到研究包：{package}")
    pkg_dir = Path(next(iter(spec.submodule_search_locations))).resolve()
    root = pkg_dir
    for _ in package.split("."):
        root = root.parent
    return str(root)


def _lookup_study_account(study_user: str) -> tuple[int, int]:
    try:
        entry = pwd.getpwnam(study_user)
    except KeyError as exc:
        raise IsolationPreflightError(
            f"隔离用户 {study_user!r} 不存在，无法启动 strict 沙箱"
        ) from exc
    if entry.pw_uid == 0:
        raise IsolationPreflightError("隔离用户不能是 root（UID 0）")
    if entry.pw_uid == os.getuid():
        raise IsolationPreflightError("隔离用户不能与父进程相同")
    return entry.pw_uid, entry.pw_gid


def _child_env(sock_path: Path, work_dir: Path, config: SandboxConfig) -> dict[str, str]:
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(work_dir),
        "TMPDIR": str(work_dir),
        "POLARS_MAX_THREADS": str(config.polars_max_threads),
        "RAYON_NUM_THREADS": str(config.polars_max_threads),
        "OPENBLAS_NUM_THREADS": "1",
        "MALLOC_ARENA_MAX": "2",
        "MALLOC_MMAP_THRESHOLD_": "131072",
        "SQP_IPC_SOCK": str(sock_path),
        "SQP_SANDBOX_MODE": config.mode,
        "SQP_RLIMIT_AS": str(config.rlimit_as_bytes),
        "SQP_RLIMIT_NPROC": str(config.rlimit_nproc),
        "SQP_RLIMIT_FSIZE": str(config.rlimit_fsize_bytes),
        "SQP_RLIMIT_NOFILE": str(config.rlimit_nofile),
    }


def _build_command(
    config: SandboxConfig,
    child_env: Mapping[str, str],
    *,
    study_uid: int | None,
    study_gid: int | None,
) -> list[str]:
    env_args = ["env", "-i", *(f"{k}={v}" for k, v in child_env.items())]
    py_args = [_python_executable(), "-I", "-B", "-m", "sqp.research.worker"]
    if config.mode == "strict":
        assert study_uid is not None and study_gid is not None
        return [
            "sudo",
            "-n",
            "unshare",
            "--net",
            "--pid",
            "--fork",
            "--mount-proc",
            "--kill-child=SIGKILL",
            "--",
            "setpriv",
            f"--reuid={study_uid}",
            f"--regid={study_gid}",
            "--clear-groups",
            "--no-new-privs",
            "--",
            *env_args,
            *py_args,
        ]
    return [*env_args, *py_args]


def _prepare_dirs(
    config: SandboxConfig,
    *,
    study_uid: int | None,
    study_gid: int | None,
) -> tuple[Path, Path]:
    ipc_dir = Path(tempfile.mkdtemp(prefix="sqp-ipc-"))
    work_dir = Path(tempfile.mkdtemp(prefix="sqp-work-"))
    if config.mode == "strict":
        assert study_uid is not None and study_gid is not None
        try:
            # 2750 (setgid): parent owns ipc_dir and can bind rpc.sock; kernel assigns
            # group `study_gid` to rpc.sock automatically, while study_user has r-x only
            # (cannot rename, delete, or plant symlinks inside ipc_dir).
            subprocess.run(
                [
                    "sudo",
                    "-n",
                    "install",
                    "-d",
                    "-m",
                    "2750",
                    "-o",
                    str(os.getuid()),
                    "-g",
                    str(study_gid),
                    str(ipc_dir),
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    "sudo",
                    "-n",
                    "install",
                    "-d",
                    "-m",
                    "0700",
                    "-o",
                    str(study_uid),
                    "-g",
                    str(study_gid),
                    str(work_dir),
                ],
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            _cleanup_dirs(ipc_dir, work_dir, mode="strict")
            raise IsolationPreflightError(
                "无法初始化 strict 沙箱临时目录（sudo install 失败）"
            ) from exc
    else:
        os.chmod(ipc_dir, 0o700)
        os.chmod(work_dir, 0o700)
    return ipc_dir, work_dir


def _cleanup_dirs(ipc_dir: Path, work_dir: Path, *, mode: str) -> None:
    if mode == "strict":
        subprocess.run(
            ["sudo", "-n", "rm", "-rf", "--", str(ipc_dir), str(work_dir)],
            capture_output=True,
            check=False,
        )
        # Fallback in case directories were still owned by current user after early failure.
        shutil.rmtree(ipc_dir, ignore_errors=True)
        shutil.rmtree(work_dir, ignore_errors=True)
    else:
        shutil.rmtree(ipc_dir, ignore_errors=True)
        shutil.rmtree(work_dir, ignore_errors=True)


def _proc_descendants(root_pid: int) -> list[int]:
    """Return all descendant PIDs of `root_pid` (deepest first), including `root_pid`."""
    children_map: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return [root_pid]
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            stat_text = Path(f"/proc/{entry}/stat").read_text("utf-8", "replace")
        except OSError:
            continue
        rparen = stat_text.rfind(")")
        if rparen < 0:
            continue
        fields = stat_text[rparen + 2 :].split()
        if len(fields) < 2:
            continue
        try:
            ppid = int(fields[1])
            pid = int(entry)
        except ValueError:
            continue
        children_map.setdefault(ppid, []).append(pid)
    order: list[int] = []
    seen: set[int] = set()

    def walk(pid: int) -> None:
        if pid in seen:
            return
        seen.add(pid)
        for child in children_map.get(pid, ()):
            walk(child)
        order.append(pid)

    walk(root_pid)
    return order


def _read_tree_rss_bytes(root_pid: int) -> int | None:
    """Sum host VmRSS across `root_pid` and all its descendants (defeats RSS splitting)."""
    total = 0
    found_any = False
    for pid in _proc_descendants(root_pid):
        try:
            text = Path(f"/proc/{pid}/status").read_text("utf-8", "replace")
        except OSError:
            continue
        for line in text.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total += int(parts[1]) * 1024
                    found_any = True
                break
    return total if found_any else None


def _kill_sandbox(
    proc: subprocess.Popen[bytes],
    peer_pid: int | None,
    *,
    mode: str,
) -> None:
    if mode == "strict":
        # Killing peer_pid (PID 1 of child PID namespace) causes the kernel to atomically
        # SIGKILL every process in that namespace. Also walk proc.pid tree for pre-connect hangs.
        pids: list[int] = []
        if peer_pid is not None:
            pids.append(peer_pid)
        for pid in _proc_descendants(proc.pid):
            if pid not in pids:
                pids.append(pid)
        if pids:
            subprocess.run(
                ["sudo", "-n", "kill", "-9", *[str(p) for p in pids]],
                capture_output=True,
                check=False,
            )
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        for pid in _proc_descendants(proc.pid):
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=5)


def _drain_console(pipe: Any, sink: bytearray, max_bytes: int) -> None:
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            room = max_bytes - len(sink)
            if room > 0:
                sink.extend(chunk[:room])
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _accept_authenticated_connection(
    server: socket.socket,
    sock_path: Path,
    proc: subprocess.Popen[bytes],
    *,
    expected_uid: int,
    expected_gid: int | None,
    mode: str,
    deadline: float,
) -> tuple[socket.socket, int]:
    server.setblocking(False)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待隔离子进程连接超时")
            ready, _, _ = select.select([server], [], [], min(0.05, remaining))
            if ready:
                conn, _ = server.accept()
                break
            if proc.poll() is not None:
                raise RuntimeError("隔离子进程在建立 IPC 连接前退出")
    finally:
        with contextlib.suppress(OSError):
            server.close()
        with contextlib.suppress(OSError):
            sock_path.unlink(missing_ok=True)

    try:
        raw_creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        peer_pid, peer_uid, peer_gid = struct.unpack("3i", raw_creds)
    except OSError as exc:
        conn.close()
        raise RuntimeError("无法校验 IPC 对端凭证（SO_PEERCRED）") from exc

    if peer_uid != expected_uid:
        conn.close()
        raise RuntimeError("IPC 对端 UID 校验失败")
    if expected_gid is not None and peer_gid != expected_gid:
        conn.close()
        raise RuntimeError("IPC 对端 GID 校验失败")
    if mode == "subprocess" and peer_pid != proc.pid:
        conn.close()
        raise RuntimeError("IPC 对端 PID 校验失败")
    return conn, peer_pid


def _preflight_probe_paths(repo_root: Path, env: Mapping[str, str]) -> list[str]:
    root = repo_root.resolve()
    candidates: list[Path] = []
    for var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
        "GOOGLE_GHA_CREDS_PATH",
        "RUNNER_TEMP",
    ):
        val = env.get(var)
        if val:
            candidates.append(Path(val).resolve())
    candidates.extend(
        [
            (Path.home() / ".config" / "gcloud").resolve(),
            root / ".git",
            root / "registry" / "inherited",
            root / "registry" / "ledger",
        ]
    )
    out: list[str] = []
    seen: set[str] = set()
    for p in candidates:
        s = str(p)
        if s not in seen and p.exists():
            seen.add(s)
            out.append(s)
    return out


def _launch_worker(
    config: SandboxConfig,
    *,
    capture_console: bool,
) -> tuple[
    subprocess.Popen[bytes],
    socket.socket,
    Path,
    Path,
    Path,
    int,
    int | None,
    bytearray,
    threading.Thread | None,
]:
    if config.mode == "strict":
        study_uid, study_gid = _lookup_study_account(config.study_user)
        expected_uid: int = study_uid
        expected_gid: int | None = study_gid
    else:
        study_uid, study_gid = None, None
        expected_uid = os.getuid()
        expected_gid = None

    ipc_dir, work_dir = _prepare_dirs(config, study_uid=study_uid, study_gid=study_gid)
    sock_path = ipc_dir / "rpc.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(sock_path))
        if config.mode == "strict":
            os.chmod(sock_path, 0o660)
            st = sock_path.stat()
            if st.st_gid != study_gid:
                raise IsolationPreflightError("AF_UNIX 套接字未继承隔离用户组（setgid 未生效）")
        else:
            os.chmod(sock_path, 0o600)
        server.listen(1)

        child_env = _child_env(sock_path, work_dir, config)
        cmd = _build_command(config, child_env, study_uid=study_uid, study_gid=study_gid)
        stdout_target = subprocess.PIPE if capture_console else subprocess.DEVNULL
        stderr_target = subprocess.STDOUT if capture_console else subprocess.DEVNULL
        proc = subprocess.Popen(
            cmd,
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=stdout_target,
            stderr=stderr_target,
            start_new_session=(config.mode != "strict"),
            close_fds=True,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            server.close()
        _cleanup_dirs(ipc_dir, work_dir, mode=config.mode)
        raise

    console_buf = bytearray()
    reader_thread: threading.Thread | None = None
    if capture_console and proc.stdout is not None:
        reader_thread = threading.Thread(
            target=_drain_console,
            args=(proc.stdout, console_buf, config.max_console_bytes),
            daemon=True,
        )
        reader_thread.start()
    return (
        proc,
        server,
        sock_path,
        ipc_dir,
        work_dir,
        expected_uid,
        expected_gid,
        console_buf,
        reader_thread,
    )


def preflight_check_sandbox(
    config: SandboxConfig,
    repo_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run an active sandbox self-check probe before writing `started.json` or burning approvals."""
    active_env = os.environ if env is None else env
    probe_paths = _preflight_probe_paths(repo_root, active_env) if config.mode == "strict" else []
    try:
        (
            proc,
            server,
            sock_path,
            ipc_dir,
            work_dir,
            expected_uid,
            expected_gid,
            _console_buf,
            _reader_thread,
        ) = _launch_worker(config, capture_console=False)
    except IsolationPreflightError:
        raise
    except Exception as exc:
        raise IsolationPreflightError(f"隔离环境启动探针失败：{type(exc).__name__}") from exc

    peer_pid: int | None = None
    conn: socket.socket | None = None
    deadline = time.monotonic() + config.probe_timeout_seconds
    try:
        conn, peer_pid = _accept_authenticated_connection(
            server,
            sock_path,
            proc,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
            mode=config.mode,
            deadline=deadline,
        )
        init_payload = ipc.dumps_strict(
            {"probe": True, "probe_paths": probe_paths},
            max_bytes=ipc.MAX_INIT_BYTES,
        )
        conn.settimeout(max(0.5, deadline - time.monotonic()))
        ipc.send_frame(conn, ipc.MSG_INIT, init_payload, max_bytes=ipc.MAX_INIT_BYTES)
        msg_type, raw_report = ipc.recv_frame(
            conn, max_bytes_by_type={ipc.MSG_RESP_PROBE: ipc.MAX_PROBE_BYTES}
        )
        if msg_type != ipc.MSG_RESP_PROBE:
            raise IsolationPreflightError("隔离探针返回了意外的消息类型")
        report = ipc.loads_strict(raw_report, max_bytes=ipc.MAX_PROBE_BYTES)
        if type(report) is not dict:
            raise IsolationPreflightError("隔离探针返回格式异常")
    except IsolationPreflightError:
        _kill_sandbox(proc, peer_pid, mode=config.mode)
        raise
    except Exception as exc:
        _kill_sandbox(proc, peer_pid, mode=config.mode)
        raise IsolationPreflightError(f"隔离环境自检探针失败：{exc}") from exc
    finally:
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _kill_sandbox(proc, peer_pid, mode=config.mode)
        _cleanup_dirs(ipc_dir, work_dir, mode=config.mode)

    env_keys = set(report.get("env_keys", []))
    unexpected_env = sorted(env_keys - ALLOWED_CHILD_VISIBLE_ENV_KEYS)
    if unexpected_env:
        raise IsolationPreflightError(
            f"隔离探针检测到白名单外的环境变量：{', '.join(unexpected_env)}"
        )

    if config.mode == "strict":
        if (
            report.get("uid") != expected_uid
            or report.get("euid") != expected_uid
            or report.get("gid") != expected_gid
            or report.get("egid") != expected_gid
        ):
            raise IsolationPreflightError("隔离探针未正确降权至低权用户")
        if report.get("no_new_privs") != 1:
            raise IsolationPreflightError("隔离探针未开启 PR_SET_NO_NEW_PRIVS")
        # Steady-state inside the private PID/proc namespace is 1 (only the worker itself);
        # <= 4 leaves small headroom for transient helper processes while catching host /proc leaks.
        if report.get("pid") != 1 or int(report.get("proc_count", 99)) > 4:
            raise IsolationPreflightError("隔离探针未运行在独立的 PID/proc 命名空间中")
        if report.get("net_blocked") is not True or report.get("metadata_blocked") is not True:
            raise IsolationPreflightError("隔离探针检测到外网或云元数据地址仍可连通")
        readable = [
            path
            for path, status in (report.get("blocked_paths") or {}).items()
            if status == "READABLE"
        ]
        if readable:
            raise IsolationPreflightError(
                f"隔离探针检测到敏感路径仍可被低权用户读取：{len(readable)} 处"
            )
    else:
        if report.get("uid") != expected_uid:
            raise IsolationPreflightError("子进程探针 UID 校验失败")
    return report


def run_study_isolated(
    *,
    package: str,
    study: str,
    pit: PointInTime | None,
    params: dict[str, Any],
    config: SandboxConfig,
    repo_root: Path,
    extra_sys_path: str | None = None,
) -> SandboxResult:
    """Execute one study inside the isolated subprocess and serve `PointInTime` over IPC."""
    if config.mode == "strict" and (package != BUILTIN_STUDY_PACKAGE or extra_sys_path is not None):
        raise IsolationPolicyError(
            "strict 隔离模式只允许运行内置研究包 sqp.research.studies，禁止自定义导入路径"
        )

    capture_console = not config.blind_mode
    (
        proc,
        server,
        sock_path,
        ipc_dir,
        work_dir,
        expected_uid,
        expected_gid,
        console_buf,
        reader_thread,
    ) = _launch_worker(config, capture_console=capture_console)

    peer_pid: int | None = None
    conn: socket.socket | None = None
    deadline = time.monotonic() + config.timeout_seconds
    table_requests = 0
    last_pit_error: Exception | None = None

    def _finish_console() -> str:
        if reader_thread is not None:
            reader_thread.join(timeout=2.0)
        if not capture_console:
            return ""
        return console_buf.decode("utf-8", "replace")

    try:
        conn, peer_pid = _accept_authenticated_connection(
            server,
            sock_path,
            proc,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
            mode=config.mode,
            deadline=deadline,
        )
        init_doc = {
            "probe": False,
            "package": package,
            "study": study,
            "params": params,
            "has_pit": pit is not None,
            "blind_mode": config.blind_mode,
            "extra_sys_path": extra_sys_path if config.mode == "subprocess" else None,
        }
        init_payload = ipc.dumps_strict(init_doc, max_bytes=ipc.MAX_INIT_BYTES)
        conn.settimeout(max(0.5, deadline - time.monotonic()))
        ipc.send_frame(conn, ipc.MSG_INIT, init_payload, max_bytes=ipc.MAX_INIT_BYTES)

        recv_limits = {
            ipc.MSG_REQ_TABLE: ipc.MAX_TABLE_REQ_BYTES,
            ipc.MSG_REQ_RF: ipc.MAX_RF_REQ_BYTES,
            ipc.MSG_REQ_RESULT: config.max_result_bytes,
            ipc.MSG_REQ_STUDY_ERROR: ipc.MAX_ERROR_BYTES,
        }
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("研究代码执行超时")
            rss = _read_tree_rss_bytes(peer_pid)
            if rss is not None and rss > config.max_rss_bytes:
                raise MemoryError("研究代码超出内存上限")

            ready, _, _ = select.select([conn], [], [], min(0.2, remaining))
            if not ready:
                if proc.poll() is not None:
                    # One final non-blocking check in case a frame arrived just before exit.
                    final_ready, _, _ = select.select([conn], [], [], 0.0)
                    if not final_ready:
                        raise RuntimeError("隔离子进程在返回结果前异常退出")
                else:
                    continue

            conn.settimeout(max(0.1, deadline - time.monotonic()))
            try:
                msg_type, payload = ipc.recv_frame(conn, max_bytes_by_type=recv_limits)
            except TimeoutError as exc:
                raise TimeoutError("研究代码执行超时") from exc

            if msg_type == ipc.MSG_REQ_TABLE:
                table_requests += 1
                if table_requests > config.max_table_requests:
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("LIMIT_EXCEEDED"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                if pit is None:
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("NOT_AVAILABLE"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                try:
                    dataset, start_dt, end_dt, columns = ipc.decode_table_request(payload)
                except (ValueError, ipc.ProtocolError):
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("INVALID_ARGUMENT"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                try:
                    df = pit.table(dataset, start=start_dt, end=end_dt, columns=columns)
                except AccessRefused as exc:
                    last_pit_error = exc
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("ACCESS_REFUSED"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                except IntegrityError as exc:
                    last_pit_error = exc
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("INTEGRITY_ERROR"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                except (ValueError, TypeError) as exc:
                    last_pit_error = exc
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("INVALID_ARGUMENT"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                try:
                    table_bytes = ipc.encode_table_ipc(df, max_bytes=config.max_table_bytes)
                except ipc.ProtocolError:
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("LIMIT_EXCEEDED"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                ipc.send_frame(
                    conn,
                    ipc.MSG_RESP_TABLE,
                    table_bytes,
                    max_bytes=config.max_table_bytes,
                )
                continue

            if msg_type == ipc.MSG_REQ_RF:
                table_requests += 1
                if table_requests > config.max_table_requests:
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("LIMIT_EXCEEDED"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                if pit is None:
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("NOT_AVAILABLE"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                try:
                    rf_dates, rf_freq, rf_seg_start = ipc.decode_rf_request(payload)
                except (ValueError, ipc.ProtocolError):
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("INVALID_ARGUMENT"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                try:
                    rf_doc = pit.risk_free_returns(
                        rf_dates, frequency=rf_freq, segment_start=rf_seg_start
                    )
                except AccessRefused as exc:
                    last_pit_error = exc
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("ACCESS_REFUSED"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                except IntegrityError as exc:
                    last_pit_error = exc
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("INTEGRITY_ERROR"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                except (ValueError, TypeError) as exc:
                    last_pit_error = exc
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("INVALID_ARGUMENT"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                try:
                    rf_bytes = ipc.encode_rf_response(rf_doc)
                except (ValueError, ipc.ProtocolError):
                    ipc.send_frame(
                        conn,
                        ipc.MSG_RESP_ERROR,
                        ipc.encode_resp_error("LIMIT_EXCEEDED"),
                        max_bytes=ipc.MAX_ERROR_BYTES,
                    )
                    continue
                ipc.send_frame(
                    conn,
                    ipc.MSG_RESP_RF,
                    rf_bytes,
                    max_bytes=ipc.MAX_RF_RESP_BYTES,
                )
                continue

            if msg_type == ipc.MSG_REQ_RESULT:
                value = ipc.decode_result(payload, max_bytes=config.max_result_bytes)
                conn.close()
                conn = None
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _kill_sandbox(proc, peer_pid, mode=config.mode)
                return SandboxResult(value=value, console=_finish_console())

            if msg_type == ipc.MSG_REQ_STUDY_ERROR:
                exc_module, exc_type = ipc.decode_study_error(payload)
                conn.close()
                conn = None
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _kill_sandbox(proc, peer_pid, mode=config.mode)
                cause = ipc.reconstruct_exception(
                    exc_module, exc_type, last_pit_error=last_pit_error
                )
                raise SandboxStudyError(cause, console=_finish_console())

            raise ipc.ProtocolError(f"不允许的 IPC 消息类型：0x{msg_type:02x}")
    except SandboxStudyError:
        raise
    except BaseException:
        _kill_sandbox(proc, peer_pid, mode=config.mode)
        _finish_console()
        raise
    finally:
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.close()
        if proc.poll() is None:
            _kill_sandbox(proc, peer_pid, mode=config.mode)
        elif config.mode == "subprocess":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        _cleanup_dirs(ipc_dir, work_dir, mode=config.mode)
