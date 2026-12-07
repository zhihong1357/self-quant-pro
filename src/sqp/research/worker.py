"""Isolated child process entrypoint for study execution (decision 0033).

Launched by `sqp.research.sandbox` via `python -I -B -m sqp.research.worker` inside a
stripped environment (and in `strict` mode: empty network namespace, isolated PID
namespace with private `/proc`, unprivileged UID/GID, and `PR_SET_NO_NEW_PRIVS`).

This process never holds cloud credentials, never touches the real `Store`, never loads
inherited baselines, and exposes only `ProxyPointInTime.table(...)` over the AF_UNIX
narrow channel. All security invariants are re-enforced on the parent side.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import re
import resource
import socket
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqp.research import ipc

if TYPE_CHECKING:
    import polars as pl

_PACKAGE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_STUDY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_BUILTIN_PACKAGE = "sqp.research.studies"

_WORKER_RECV_LIMITS = {
    ipc.MSG_RESP_TABLE: ipc.MAX_TABLE_RESP_BYTES,
    ipc.MSG_RESP_RF: ipc.MAX_RF_RESP_BYTES,
    ipc.MSG_RESP_ERROR: ipc.MAX_ERROR_BYTES,
}


class ProxyPointInTime:
    """Minimal point-in-time proxy exposed to isolated study code."""

    __slots__ = ("_sock",)

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def _raise_error(self, resp: bytes) -> None:
        code = ipc.decode_resp_error(resp)
        if code == "ACCESS_REFUSED":
            from sqp.data.pit import AccessRefused

            raise AccessRefused("数据访问被拒绝")
        if code == "INTEGRITY_ERROR":
            from sqp.data.pit import IntegrityError

            raise IntegrityError("数据完整性校验失败")
        if code == "INVALID_ARGUMENT":
            raise ValueError("数据请求参数不合法")
        if code == "LIMIT_EXCEEDED":
            raise RuntimeError("数据请求超出允许上限")
        raise RuntimeError("当前试验不可读数据")

    def table(
        self,
        dataset: str,
        *,
        end: datetime,
        start: datetime | None = None,
        columns: list[str] | None = None,
    ) -> pl.DataFrame:
        payload = ipc.encode_table_request(dataset, end=end, start=start, columns=columns)
        ipc.send_frame(
            self._sock,
            ipc.MSG_REQ_TABLE,
            payload,
            max_bytes=ipc.MAX_TABLE_REQ_BYTES,
        )
        msg_type, resp = ipc.recv_frame(self._sock, max_bytes_by_type=_WORKER_RECV_LIMITS)
        if msg_type == ipc.MSG_RESP_TABLE:
            return ipc.decode_table_ipc(resp)
        if msg_type == ipc.MSG_RESP_ERROR:
            self._raise_error(resp)
        raise ipc.ProtocolError(f"意外的数据响应帧类型：0x{msg_type:02x}")

    def risk_free_returns(
        self,
        return_dates: Sequence[date],
        *,
        frequency: str = "daily",
        segment_start: date | None = None,
    ) -> dict[str, Any]:
        payload = ipc.encode_rf_request(
            return_dates, frequency=frequency, segment_start=segment_start
        )
        ipc.send_frame(
            self._sock,
            ipc.MSG_REQ_RF,
            payload,
            max_bytes=ipc.MAX_RF_REQ_BYTES,
        )
        msg_type, resp = ipc.recv_frame(self._sock, max_bytes_by_type=_WORKER_RECV_LIMITS)
        if msg_type == ipc.MSG_RESP_RF:
            return ipc.decode_rf_response(resp, return_dates)
        if msg_type == ipc.MSG_RESP_ERROR:
            self._raise_error(resp)
        raise ipc.ProtocolError(f"意外的无风险利率响应帧类型：0x{msg_type:02x}")


def _clamp_rlimit(kind: int, desired: int) -> None:
    if desired < 0:
        return
    try:
        _soft, hard = resource.getrlimit(kind)
    except (OSError, ValueError):
        return
    target = min(desired, hard) if hard != resource.RLIM_INFINITY else desired
    with contextlib.suppress(OSError, ValueError):
        resource.setrlimit(kind, (target, target))


def _apply_rlimits(mode: str, cfg: dict[str, int]) -> None:
    _clamp_rlimit(resource.RLIMIT_CORE, 0)
    _clamp_rlimit(resource.RLIMIT_FSIZE, cfg["fsize"])
    _clamp_rlimit(resource.RLIMIT_NOFILE, cfg["nofile"])
    _clamp_rlimit(resource.RLIMIT_AS, cfg["as_bytes"])
    if mode == "strict":
        # Per-UID thread+process limit: only safe on the dedicated unprivileged UID.
        _clamp_rlimit(resource.RLIMIT_NPROC, cfg["nproc"])


def _read_no_new_privs() -> int | None:
    try:
        text = Path("/proc/self/status").read_text("utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("NoNewPrivs:"):
            parts = line.split(":", 1)
            try:
                return int(parts[1].strip())
            except ValueError:
                return None
    return None


def _socket_connect_blocked(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect((host, port))
        return False
    except OSError:
        return True
    finally:
        sock.close()


def _probe_path_access(raw_path: str) -> str:
    p = Path(raw_path)
    try:
        if p.is_dir():
            os.listdir(p)
            return "READABLE"
        with p.open("rb") as f:
            f.read(1)
        return "READABLE"
    except PermissionError:
        return "permission_denied"
    except FileNotFoundError:
        return "not_found"
    except OSError:
        return "blocked"


def _run_probe(probe_paths: list[str], *, check_net: bool) -> dict[str, Any]:
    proc_pids: list[int] = []
    try:
        proc_pids = sorted(int(e) for e in os.listdir("/proc") if e.isdigit())
    except OSError:
        proc_pids = []
    blocked_paths = {p: _probe_path_access(p) for p in probe_paths}
    return {
        "uid": os.getuid(),
        "euid": os.geteuid(),
        "gid": os.getgid(),
        "egid": os.getegid(),
        "pid": os.getpid(),
        "no_new_privs": _read_no_new_privs(),
        "env_keys": sorted(os.environ.keys()),
        "net_blocked": _socket_connect_blocked("1.1.1.1", 443) if check_net else None,
        "metadata_blocked": _socket_connect_blocked("169.254.169.254", 80) if check_net else None,
        "blocked_paths": blocked_paths,
        "proc_pids": proc_pids[:16],
        "proc_count": len(proc_pids),
    }


def _pop_int_env(name: str, default: int) -> int:
    raw = os.environ.pop(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def main() -> int:
    sock_path = os.environ.pop("SQP_IPC_SOCK", "")
    mode = os.environ.pop("SQP_SANDBOX_MODE", "")
    rlimits = {
        "as_bytes": _pop_int_env("SQP_RLIMIT_AS", 6 * 1024 * 1024 * 1024),
        "nproc": _pop_int_env("SQP_RLIMIT_NPROC", 64),
        "fsize": _pop_int_env("SQP_RLIMIT_FSIZE", 16 * 1024 * 1024),
        "nofile": _pop_int_env("SQP_RLIMIT_NOFILE", 128),
    }
    if not sock_path or mode not in ("strict", "subprocess"):
        return 2

    work_dir = os.environ.get("HOME", "")
    if work_dir and os.path.isdir(work_dir):
        os.chdir(work_dir)

    _apply_rlimits(mode, rlimits)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(sock_path)
        msg_type, raw_init = ipc.recv_frame(
            sock, max_bytes_by_type={ipc.MSG_INIT: ipc.MAX_INIT_BYTES}
        )
        if msg_type != ipc.MSG_INIT:
            return 2
        init = ipc.loads_strict(raw_init, max_bytes=ipc.MAX_INIT_BYTES)
        if type(init) is not dict:
            return 2

        if init.get("probe") is True:
            probe_paths = init.get("probe_paths")
            if type(probe_paths) is not list or not all(type(p) is str for p in probe_paths):
                return 2
            report = _run_probe(probe_paths, check_net=(mode == "strict"))
            payload = ipc.dumps_strict(report, max_bytes=ipc.MAX_PROBE_BYTES)
            ipc.send_frame(sock, ipc.MSG_RESP_PROBE, payload, max_bytes=ipc.MAX_PROBE_BYTES)
            return 0

        package = init.get("package")
        study = init.get("study")
        params = init.get("params")
        has_pit = init.get("has_pit")
        extra_sys_path = init.get("extra_sys_path")
        if (
            type(package) is not str
            or not _PACKAGE_RE.match(package)
            or type(study) is not str
            or not _STUDY_RE.match(study)
            or type(params) is not dict
            or type(has_pit) is not bool
        ):
            return 2

        if mode == "strict":
            if package != _BUILTIN_PACKAGE or extra_sys_path is not None:
                return 2
        elif extra_sys_path is not None:
            if type(extra_sys_path) is not str or not extra_sys_path:
                return 2
            sys.path.insert(0, extra_sys_path)

        proxy_pit: ProxyPointInTime | None = ProxyPointInTime(sock) if has_pit else None
        try:
            mod = importlib.import_module(f"{package}.{study}")
            raw_result = mod.run(proxy_pit, params)
            encoded = ipc.encode_result(raw_result)
        except Exception as exc:
            err_payload = ipc.encode_study_error(exc)
            ipc.send_frame(
                sock,
                ipc.MSG_REQ_STUDY_ERROR,
                err_payload,
                max_bytes=ipc.MAX_ERROR_BYTES,
            )
            return 0

        ipc.send_frame(sock, ipc.MSG_REQ_RESULT, encoded, max_bytes=ipc.MAX_RESULT_BYTES)
        return 0
    finally:
        sock.close()


if __name__ == "__main__":
    sys.exit(main())
