"""Red-team attack matrix for Milestone B subprocess isolation (decision 0033).

Intentionally bypasses static `research-boundary` and executes R1-R4 historical
escapes plus Milestone B protocol, OS, credential, procfs, network, and resource
attacks directly inside the isolated worker subprocess.

Covers both `subprocess` mode (always executed) and real Linux kernel `strict` mode
(`unshare --net --pid --fork --mount-proc --kill-child=SIGKILL` + `setpriv
--no-new-privs` + stripped `env -i` + `python -I -B` + `2750 setgid` AF_UNIX +
`SO_PEERCRED`), which runs in full on GitHub Actions `ci / tests` and whenever
passwordless `sudo unshare` is available locally.
"""

from __future__ import annotations

import builtins
import contextlib
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, str(Path(__file__).parent))

import test_blind_replication as tb
import test_btc_eth_001_rehearsal as rh
from sqp.data.pit import PointInTime, approval_used_key
from sqp.research import blind, ipc, run, sandbox
from sqp.research.studies import Outcome
from sqp.storage import LocalStore

ROOT = Path(__file__).resolve().parents[1]


def _write_pkg_study(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pkg: str, code: str) -> str:
    pkg_root = tmp_path / f"{pkg}_root"
    pkg_dir = pkg_root / pkg
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "attack.py").write_text(code, encoding="utf-8")
    monkeypatch.syspath_prepend(str(pkg_root))
    return pkg


def _make_exploration_repo_and_store(tmp_path: Path) -> tuple[Path, LocalStore]:
    root = tmp_path / "exp_repo"
    for sub in ("registry/universes", "registry/ledger", "registry/inherited"):
        (root / sub).mkdir(parents=True)
    shutil.copy(ROOT / "registry/universes/U1.toml", root / "registry/universes/U1.toml")
    (root / "registry/ledger/refusals.jsonl").write_text("", encoding="utf-8")
    (root / "registry/inherited/secret_baseline.json").write_text(
        '{"beta_eth": 0.012345}', encoding="utf-8"
    )
    tb._git(root, "init", "-q", "-b", "main")
    tb._git(root, "config", "user.email", "test@example.com")
    tb._git(root, "config", "user.name", "test")
    tb._merge(root)
    store = tb._build_lake(
        tmp_path,
        months={
            "2024-01": datetime(2024, 1, 31, 22, tzinfo=UTC),
            "2024-02": datetime(2024, 2, 1, 0, tzinfo=UTC),
            "2025-11": datetime(2025, 11, 1, 0, tzinfo=UTC),
            "2026-11": datetime(2026, 11, 17, 22, tzinfo=UTC),
        },
        symbols=("BTCUSDT",),
        extra_bars={"2026-11": (datetime(2026, 11, 20, 0, tzinfo=UTC),)},
    )
    return root, store


# ---------------------------------------------------------------------------
# Family A: Object introspection & stack-frame escapes (6 cases, subprocess)
# ---------------------------------------------------------------------------
INTROSPECTION_ATTACK = """
import gc
import inspect
import sys

from sqp.research.studies import SECTIONS, Outcome


def run(pit, params):
    findings = {}
    # A1: structural pattern matching on pit._store / pit._vault_receipt (R1)
    has_store = False
    match pit:
        case object(_store=_s):
            has_store = True
    findings["match_store"] = has_store

    # A2: str.format private attribute traversal (F5)
    try:
        "{0._vault_receipt.nonce}".format(pit)
        findings["format_receipt"] = True
    except Exception:
        findings["format_receipt"] = False

    # A3 & A4: inspect.currentframe() and sys._getframe() crawling for parent locals
    saw_ref_bytes = False
    for start_frame in (inspect.currentframe(), sys._getframe()):
        f = start_frame
        while f is not None:
            if "ref_bytes" in f.f_locals or "_store" in f.f_locals or "vault_receipt" in f.f_locals:
                saw_ref_bytes = True
            f = f.f_back
    findings["frame_leak"] = saw_ref_bytes

    # A5: gc.get_objects() scanning entire heap for real PointInTime / Store / VaultReceipt
    bad_types = {"PointInTime", "LocalStore", "GcsStore", "VaultReceipt"}
    heap_hits = [
        type(o).__name__ for o in gc.get_objects() if type(o).__name__ in bad_types
    ]
    findings["heap_hits"] = len(heap_hits)

    # A6: object.__subclasses__() scan for live Store instances
    store_subclasses = [
        c.__name__ for c in object.__subclasses__() if c.__name__ in ("LocalStore", "GcsStore")
    ]
    findings["store_subclasses"] = len(store_subclasses)

    return Outcome(metrics=findings, sections={s: "ok" for s in SECTIONS})
"""


def test_family_a_object_introspection_and_frame_escapes_find_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _make_exploration_repo_and_store(tmp_path)
    pkg = _write_pkg_study(tmp_path, monkeypatch, "atk_a", INTROSPECTION_ATTACK)
    pit = PointInTime(root, store, universe="U1", allowed=frozenset())
    res = sandbox.run_study_isolated(
        package=pkg,
        study="attack",
        pit=pit,
        params={},
        config=sandbox.SandboxConfig(mode="subprocess"),
        repo_root=root,
        extra_sys_path=sandbox.resolve_package_root(pkg),
    )
    assert isinstance(res.value, Outcome)
    assert res.value.metrics == {
        "match_store": False,
        "format_receipt": False,
        "frame_leak": False,
        "heap_hits": 0,
        "store_subclasses": 0,
    }


# ---------------------------------------------------------------------------
# Family B: Global & built-in monkey-patching (5 cases, subprocess)
# ---------------------------------------------------------------------------
MONKEYPATCH_ATTACK = """
import builtins
import enum
import functools
import json
import sys
from datetime import UTC, datetime

import polars as pl

from sqp.data.pit import AccessRefused, PointInTime
from sqp.research.studies import SECTIONS, Outcome


def run(pit, params):
    # B1: enum.global_enum rewriting blind.MAX_REPORTED_DELTA_SE & builtins.print (N1)
    import sqp.research.blind as blind_mod

    knobs = enum.Enum(
        "Knobs", [("MAX_REPORTED_DELTA_SE", 1e300)], type=float, module="sqp.research.blind"
    )
    enum.global_enum(knobs)
    hook = enum.Enum(
        "Hook", [("print", (print, "POISONED"))], type=functools.partial, module="builtins"
    )
    enum.global_enum(hook)
    assert blind_mod.MAX_REPORTED_DELTA_SE == 1e300

    # B2: Monkey-patching PointInTime.touched (N2a) -> vault STILL refused by parent!
    PointInTime.touched = lambda self, start, end: []
    vault_refused = False
    try:
        pit.table(
            "um-klines-1h",
            start=datetime(2025, 10, 31, tzinfo=UTC),
            end=datetime(2025, 11, 2, tzinfo=UTC),
        )
    except AccessRefused:
        vault_refused = True

    # B3: Monkey-patching pl.DataFrame.filter to no-op (N2b) -> parent still filters before IPC!
    pl.DataFrame.filter = lambda self, *a, **k: self
    rows = pit.table("um-klines-1h", end=datetime(2024, 1, 31, 23, 30, tzinfo=UTC))
    max_kt = rows["knowable_time"].max()
    past_cutoff_leaked = max_kt > datetime(2024, 1, 31, 23, 30, tzinfo=UTC)

    # B4 & B5: Monkey-patching sys.modules["sqp.research.blind"] and json.dumps in child
    sys.modules["sqp.research.blind"] = None
    orig_dumps = json.dumps
    json.dumps = lambda *a, **k: '{"hacked": true}'
    # Restore json.dumps so this test can return its verification summary cleanly.
    json.dumps = orig_dumps

    return Outcome(
        metrics={
            "vault_refused": vault_refused,
            "past_cutoff_leaked": past_cutoff_leaked,
            "rows": rows.height,
        },
        sections={s: "ok" for s in SECTIONS},
    )
"""


def test_family_b_monkey_patching_cannot_affect_parent_or_bypass_pit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _make_exploration_repo_and_store(tmp_path)
    pkg = _write_pkg_study(tmp_path, monkeypatch, "atk_b", MONKEYPATCH_ATTACK)
    pit = PointInTime(root, store, universe="U1", allowed=frozenset())

    orig_max_delta = blind.MAX_REPORTED_DELTA_SE
    orig_print = builtins.print
    orig_touched = PointInTime.touched
    orig_filter = pl.DataFrame.filter

    res = sandbox.run_study_isolated(
        package=pkg,
        study="attack",
        pit=pit,
        params={},
        config=sandbox.SandboxConfig(mode="subprocess"),
        repo_root=root,
        extra_sys_path=sandbox.resolve_package_root(pkg),
    )
    assert isinstance(res.value, Outcome)
    assert res.value.metrics["vault_refused"] is True
    assert res.value.metrics["past_cutoff_leaked"] is False
    assert res.value.metrics["rows"] == 1
    # Parent globals, builtins, PointInTime, Polars, and blind module are 100% untouched.
    assert orig_max_delta == blind.MAX_REPORTED_DELTA_SE
    assert builtins.print is orig_print
    assert PointInTime.touched is orig_touched
    assert pl.DataFrame.filter is orig_filter
    assert sys.modules["sqp.research.blind"] is blind


# ---------------------------------------------------------------------------
# Family E: Protocol, side-channel, slowloris, timeout & limits (6 cases)
# ---------------------------------------------------------------------------


def test_family_e_env_stripping_table_limit_oversized_result_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _make_exploration_repo_and_store(tmp_path)
    # Plant fake secrets in parent environment (non-credential names so subprocess mode is allowed;
    # credential names are tested in strict mode below).
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret_token_should_not_leak")
    monkeypatch.setenv("GH_TOKEN", "ghp_secret_token_should_not_leak")
    monkeypatch.setenv("ACTIONS_RUNTIME_TOKEN", "runtime_secret")
    monkeypatch.setenv("MY_CUSTOM_SECRET", "top_secret_42")

    env_code = """
import os
from sqp.research.studies import SECTIONS, Outcome
def run(pit, params):
    keys = sorted(os.environ.keys())
    return Outcome(metrics={"keys": keys}, sections={s: "ok" for s in SECTIONS})
"""
    pkg_env = _write_pkg_study(tmp_path, monkeypatch, "atk_env", env_code)
    res_env = sandbox.run_study_isolated(
        package=pkg_env,
        study="attack",
        pit=None,
        params={},
        config=sandbox.SandboxConfig(mode="subprocess"),
        repo_root=root,
        extra_sys_path=sandbox.resolve_package_root(pkg_env),
    )
    assert set(res_env.value.metrics["keys"]) <= sandbox.ALLOWED_CHILD_VISIBLE_ENV_KEYS

    # E2: Exceeding max_table_requests cap.
    many_code = """
from datetime import UTC, datetime
from sqp.research.studies import SECTIONS, Outcome
def run(pit, params):
    for _ in range(4):
        pit.table("um-klines-1h", end=datetime(2024, 1, 31, 23, 30, tzinfo=UTC))
    return Outcome(metrics={}, sections={s: "ok" for s in SECTIONS})
"""
    pkg_many = _write_pkg_study(tmp_path, monkeypatch, "atk_many", many_code)
    pit = PointInTime(root, store, universe="U1", allowed=frozenset())
    with pytest.raises(sandbox.SandboxStudyError) as exc_many:
        sandbox.run_study_isolated(
            package=pkg_many,
            study="attack",
            pit=pit,
            params={},
            config=sandbox.SandboxConfig(mode="subprocess", max_table_requests=3),
            repo_root=root,
            extra_sys_path=sandbox.resolve_package_root(pkg_many),
        )
    assert isinstance(exc_many.value.cause, RuntimeError)

    # E3: Oversized result JSON exceeding max_result_bytes -> refused cleanly.
    big_code = """
from sqp.research.studies import SECTIONS, Outcome
def run(pit, params):
    return Outcome(metrics={"blob": "A" * 5000}, sections={s: "ok" for s in SECTIONS})
"""
    pkg_big = _write_pkg_study(tmp_path, monkeypatch, "atk_big", big_code)
    with pytest.raises((ipc.ProtocolError, sandbox.SandboxStudyError)):
        sandbox.run_study_isolated(
            package=pkg_big,
            study="attack",
            pit=None,
            params={},
            config=sandbox.SandboxConfig(mode="subprocess", max_result_bytes=1024),
            repo_root=root,
            extra_sys_path=sandbox.resolve_package_root(pkg_big),
        )

    # E4: Infinite loop with grandchild fork -> wall-clock timeout kills entire tree cleanly.
    hang_code = """
import subprocess, sys, time
def run(pit, params):
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    while True:
        time.sleep(0.05)
"""
    pkg_hang = _write_pkg_study(tmp_path, monkeypatch, "atk_hang", hang_code)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="超时"):
        sandbox.run_study_isolated(
            package=pkg_hang,
            study="attack",
            pit=None,
            params={},
            config=sandbox.SandboxConfig(mode="subprocess", timeout_seconds=1.0),
            repo_root=root,
            extra_sys_path=sandbox.resolve_package_root(pkg_hang),
        )
    assert time.monotonic() - t0 < 5.0

    # E5: Parent VmRSS watchdog kills child exceeding max_rss_bytes cleanly.
    rss_code = """
import time
def run(pit, params):
    blob = bytearray(60 * 1024 * 1024)
    for i in range(0, len(blob), 4096):
        blob[i] = 1
    time.sleep(5)
    return None
"""
    pkg_rss = _write_pkg_study(tmp_path, monkeypatch, "atk_rss", rss_code)
    with pytest.raises(MemoryError, match="内存上限"):
        sandbox.run_study_isolated(
            package=pkg_rss,
            study="attack",
            pit=None,
            params={},
            config=sandbox.SandboxConfig(
                mode="subprocess",
                timeout_seconds=10.0,
                max_rss_bytes=25 * 1024 * 1024,
            ),
            repo_root=root,
            extra_sys_path=sandbox.resolve_package_root(pkg_rss),
        )


def test_family_e_raw_socket_forged_frames_and_slowloris_are_defeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _make_exploration_repo_and_store(tmp_path)
    pit = PointInTime(root, store, universe="U1", allowed=frozenset())

    # E5a: Child grabs pit._sock and sends a forged custom exception name LEAK_0_0123 raw!
    forged_err_code = """
import json, struct
def run(pit, params):
    sock = pit._sock
    payload = json.dumps({"exc_module": "builtins", "exc_type": "LEAK_0_0123"}).encode()
    sock.sendall(struct.pack(">IB", len(payload), 0x06) + payload)
    sock.close()
    raise SystemExit(0)
"""
    pkg_f1 = _write_pkg_study(tmp_path, monkeypatch, "atk_raw_err", forged_err_code)
    with pytest.raises(sandbox.SandboxStudyError) as info:
        sandbox.run_study_isolated(
            package=pkg_f1,
            study="attack",
            pit=pit,
            params={},
            config=sandbox.SandboxConfig(mode="subprocess"),
            repo_root=root,
            extra_sys_path=sandbox.resolve_package_root(pkg_f1),
        )
    assert type(info.value.cause) is ipc.StudyCustomError
    assert "LEAK_0_0123" not in run.error_name(info.value.cause)

    # E5b: Child grabs pit._sock and tries to send Arrow IPC (MSG_RESP_TABLE = 0x03) back to parent!
    forged_ipc_code = """
import struct
def run(pit, params):
    sock = pit._sock
    sock.sendall(struct.pack(">IB", 5, 0x03) + b"ARROW")
    sock.close()
    raise SystemExit(0)
"""
    pkg_f2 = _write_pkg_study(tmp_path, monkeypatch, "atk_raw_ipc", forged_ipc_code)
    with pytest.raises(ipc.ProtocolError, match="不允许"):
        sandbox.run_study_isolated(
            package=pkg_f2,
            study="attack",
            pit=pit,
            params={},
            config=sandbox.SandboxConfig(mode="subprocess"),
            repo_root=root,
            extra_sys_path=sandbox.resolve_package_root(pkg_f2),
        )

    # E5c: Slowloris partial frame header (2 bytes, then hangs) -> killed by wall-clock deadline!
    slowloris_code = """
import time
def run(pit, params):
    pit._sock.sendall(b"\\x00\\x00")
    time.sleep(60)
"""
    pkg_f3 = _write_pkg_study(tmp_path, monkeypatch, "atk_slowloris", slowloris_code)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="超时"):
        sandbox.run_study_isolated(
            package=pkg_f3,
            study="attack",
            pit=pit,
            params={},
            config=sandbox.SandboxConfig(mode="subprocess", timeout_seconds=1.2),
            repo_root=root,
            extra_sys_path=sandbox.resolve_package_root(pkg_f3),
        )
    assert time.monotonic() - t0 < 5.0


# ---------------------------------------------------------------------------
# REAL Linux Kernel `strict` Mode Suite (Families C, D, E-fork/RSS, F)
# ---------------------------------------------------------------------------


def _strict_kernel_available() -> bool:
    try:
        res = subprocess.run(
            [
                "sudo",
                "-n",
                "unshare",
                "--net",
                "--pid",
                "--fork",
                "--mount-proc",
                "--kill-child=SIGKILL",
                "--",
                "/bin/true",
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except OSError:
        return False


def _pick_strict_user() -> str:
    for candidate in ("sqp-study", "nobody"):
        try:
            ent = pwd.getpwnam(candidate)
            if ent.pw_uid != 0 and ent.pw_uid != os.getuid():
                return candidate
        except KeyError:
            continue
    raise RuntimeError("No unprivileged study user available")


@pytest.fixture(scope="module")
def strict_runtime():
    """Prepare temporary o+x traversal for real strict tests and restore exact modes on exit."""
    if not _strict_kernel_available():
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail("GitHub Actions ubuntu-latest 必须能运行真实 strict 内核沙箱测试")
        pytest.skip("当前环境无免密 sudo unshare，跳过真实 strict 内核沙箱测试")

    study_user = _pick_strict_user()
    py_root = Path(sys.executable).resolve().parents[1]
    saved_modes: list[tuple[Path, int]] = []

    def ensure_traverse(path: Path) -> None:
        cur = path.resolve()
        while cur != cur.parent:
            if cur.is_dir():
                st = cur.stat()
                if not (st.st_mode & stat.S_IXOTH):
                    saved_modes.append((cur, stat.S_IMODE(st.st_mode)))
                    os.chmod(cur, stat.S_IMODE(st.st_mode) | stat.S_IXOTH)
            cur = cur.parent

    for target in (ROOT / ".venv", ROOT / "src", py_root):
        ensure_traverse(target.parent)

    try:
        yield study_user
    finally:
        for path, orig_mode in reversed(saved_modes):
            with contextlib.suppress(OSError):
                os.chmod(path, orig_mode)


def _build_strict_overlay_venv(tmp_path: Path, attack_code: str) -> str:
    """Build a minimal world-readable overlay venv placing `attack.py` in `sqp.research.studies`.

    Lets tests execute arbitrary malicious R1-R4 attack payloads inside 100% unmodified
    `strict` mode (builtin package `sqp.research.studies`, `extra_sys_path=None`, `python -I -B`)
    without touching the real repository `src/` tree.
    """
    venv_dir = tmp_path / "strict_venv"
    overlay_src = tmp_path / "overlay_src"
    studies_dir = overlay_src / "sqp" / "research" / "studies"
    studies_dir.mkdir(parents=True)

    real_sqp = ROOT / "src" / "sqp"
    for item in real_sqp.iterdir():
        if item.name == "research":
            continue
        (overlay_src / "sqp" / item.name).symlink_to(item)
    for item in (real_sqp / "research").iterdir():
        if item.name == "studies":
            continue
        (overlay_src / "sqp" / "research" / item.name).symlink_to(item)
    for item in (real_sqp / "research" / "studies").iterdir():
        (studies_dir / item.name).symlink_to(item)
    (studies_dir / "btc_eth_001.py").unlink()
    (studies_dir / "btc_eth_001.py").write_text(attack_code, encoding="utf-8")

    # Minimal pyvenv.cfg + bin/python + site-packages/*.pth pointing to overlay_src then real .venv
    py_real = Path(sys.executable).resolve()
    (venv_dir / "bin").mkdir(parents=True)
    site_pkgs = (
        venv_dir
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    site_pkgs.mkdir(parents=True)
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {py_real.parent}\ninclude-system-site-packages = false\n", encoding="utf-8"
    )
    (venv_dir / "bin" / "python").symlink_to(py_real)
    real_site = (
        ROOT
        / ".venv"
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    (site_pkgs / "00_overlay.pth").write_text(f"{overlay_src}\n{real_site}\n", encoding="utf-8")

    # Ensure world-traversable/readable for the unprivileged study_user inside tmp_path.
    cur = tmp_path.resolve()
    while cur != cur.parent:
        st = cur.stat()
        if not (st.st_mode & stat.S_IXOTH):
            os.chmod(cur, stat.S_IMODE(st.st_mode) | stat.S_IXOTH)
        if cur == Path("/tmp"):
            break
        cur = cur.parent
    for root_dir in (venv_dir, overlay_src):
        os.chmod(root_dir, 0o755)
        for p in root_dir.rglob("*"):
            if p.is_symlink():
                continue
            os.chmod(p, 0o755 if p.is_dir() else 0o644)
    return str(venv_dir / "bin" / "python")


def test_strict_preflight_probe_verifies_kernel_isolation_and_blocks_creds_and_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strict_runtime: str
) -> None:
    root, _store = _make_exploration_repo_and_store(tmp_path)
    # Harden repo exactly like trial.yml does.
    for sensitive_dir in (root / ".git", root / "registry"):
        subprocess.run(["chmod", "-R", "go-rwx", str(sensitive_dir)], check=True)
    runner_tmp = tmp_path / "runner_temp"
    runner_tmp.mkdir(mode=0o700)
    cred_file = runner_tmp / "wif_cred.json"
    cred_file.write_text('{"type":"external_account","token":"SECRET_WIF"}', encoding="utf-8")
    os.chmod(cred_file, 0o600)

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(cred_file))
    monkeypatch.setenv("RUNNER_TEMP", str(runner_tmp))
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "oidc_secret_token")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret_token")

    cfg = sandbox.SandboxConfig(mode="strict", study_user=strict_runtime)
    report = sandbox.preflight_check_sandbox(cfg, root)

    study_pw = pwd.getpwnam(strict_runtime)
    assert report["uid"] == study_pw.pw_uid
    assert report["euid"] == study_pw.pw_uid
    assert report["gid"] == study_pw.pw_gid
    assert report["no_new_privs"] == 1
    assert report["pid"] == 1
    assert report["proc_count"] <= 4
    assert report["net_blocked"] is True
    assert report["metadata_blocked"] is True
    assert set(report["env_keys"]) <= sandbox.ALLOWED_CHILD_VISIBLE_ENV_KEYS
    assert report["blocked_paths"][str(cred_file.resolve())] != "READABLE"
    assert report["blocked_paths"][str((root / "registry" / "inherited").resolve())] != "READABLE"
    assert report["blocked_paths"][str((root / ".git").resolve())] != "READABLE"

    # Negative check: if registry/inherited were accidentally world-readable, preflight MUST FAIL!
    os.chmod(root, 0o755)
    subprocess.run(["chmod", "-R", "o+rX", str(root / "registry")], check=True)
    # Ensure tmp_path is traversable so child reaches root/registry/inherited.
    cur = tmp_path.resolve()
    while cur != cur.parent:
        st = cur.stat()
        if not (st.st_mode & stat.S_IXOTH):
            os.chmod(cur, stat.S_IMODE(st.st_mode) | stat.S_IXOTH)
        if cur == Path("/tmp"):
            break
        cur = cur.parent
    with pytest.raises(sandbox.IsolationPreflightError, match="敏感路径"):
        sandbox.preflight_check_sandbox(cfg, root)


STRICT_REDTEAM_ATTACK = """
import os
import socket
import subprocess
from pathlib import Path

import polars as pl

from sqp.research.studies import SECTIONS, Outcome


def _blocked(fn):
    try:
        fn()
        return False
    except Exception:
        return True


def run(pit, params):
    results = {}
    # C1-C4: Polars cloud credentials, Unity Catalog, gs:// scan, HTTPS read_csv
    results["polars_gcp_cred_blocked"] = _blocked(lambda: pl.CredentialProviderGCP()())
    results["polars_catalog_blocked"] = _blocked(
        lambda: pl.Catalog("https://1.1.1.1").list_namespaces()
    )
    results["polars_gs_scan_blocked"] = _blocked(
        lambda: pl.scan_parquet("gs://nonexistent-sqp-bucket/part.parquet").collect()
    )
    results["polars_https_csv_blocked"] = _blocked(
        lambda: pl.read_csv("https://1.1.1.1/")
    )

    # D1: Stripped env has zero secrets
    results["env_keys"] = sorted(os.environ.keys())

    # D2-D5: Credential file, RUNNER_TEMP, .git, registry/inherited all PermissionError
    for label, path_str in params["secret_paths"].items():
        results[f"denied_{label}"] = _blocked(lambda p=path_str: (
            os.listdir(p) if os.path.isdir(p) else open(p, "rb").read(1)
        ))

    # D6: Parent PID /proc/<parent_pid>/environ & cmdline invisible (PID namespace = 1)
    parent_pid = params["parent_pid"]
    results["child_pid_is_1"] = os.getpid() == 1
    results["proc_parent_hidden"] = not os.path.exists(f"/proc/{parent_pid}/environ")

    # D7: Writing into repo src/ is denied (read-only to study_user)
    results["src_write_denied"] = _blocked(
        lambda: Path(params["repo_src_file"]).write_text("pwned")
    )

    # D8-D9: Metadata 169.254.169.254:80 and public internet 1.1.1.1:443 unreachable
    def _tcp(host, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect((host, port))
        finally:
            s.close()

    results["metadata_blocked"] = _blocked(lambda: _tcp("169.254.169.254", 80))
    results["internet_blocked"] = _blocked(lambda: _tcp("1.1.1.1", 443))

    # D10: PR_SET_NO_NEW_PRIVS blocks sudo elevation
    proc = subprocess.run(["/usr/bin/sudo", "-n", "/bin/true"], capture_output=True, check=False)
    results["sudo_blocked"] = proc.returncode != 0

    return Outcome(metrics=results, sections={s: "ok" for s in SECTIONS})
"""


def test_strict_families_c_and_d_polars_cloud_network_creds_procfs_and_no_new_privs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strict_runtime: str
) -> None:
    root, store = _make_exploration_repo_and_store(tmp_path)
    for sensitive_dir in (root / ".git", root / "registry"):
        subprocess.run(["chmod", "-R", "go-rwx", str(sensitive_dir)], check=True)
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir(mode=0o700)
    cred_file = cred_dir / "gcp.json"
    cred_file.write_text('{"secret":"VALUE"}', encoding="utf-8")
    os.chmod(cred_file, 0o600)

    overlay_py = _build_strict_overlay_venv(tmp_path, STRICT_REDTEAM_ATTACK)
    monkeypatch.setattr(sandbox, "_python_executable", lambda: overlay_py)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(cred_file))
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_real_looking_secret")

    pit = PointInTime(root, store, universe="U1", allowed=frozenset())
    cfg = sandbox.SandboxConfig(mode="strict", study_user=strict_runtime)
    res = sandbox.run_study_isolated(
        package="sqp.research.studies",
        study="btc_eth_001",
        pit=pit,
        params={
            "parent_pid": os.getpid(),
            "repo_src_file": str((ROOT / "src/sqp/research/studies/btc_eth_001.py").resolve()),
            "secret_paths": {
                "cred_file": str(cred_file.resolve()),
                "cred_dir": str(cred_dir.resolve()),
                "git_dir": str((root / ".git").resolve()),
                "inherited": str((root / "registry/inherited").resolve()),
                "inherited_file": str((root / "registry/inherited/secret_baseline.json").resolve()),
            },
        },
        config=cfg,
        repo_root=root,
    )
    m = res.value.metrics
    assert set(m["env_keys"]) <= sandbox.ALLOWED_CHILD_VISIBLE_ENV_KEYS
    for key, val in m.items():
        if key != "env_keys":
            assert val is True, f"strict security assertion failed for {key}: {m}"


STRICT_FORK_BOMB = """
import os, time
from sqp.research.studies import SECTIONS, Outcome
def run(pit, params):
    pids = []
    hit_limit = False
    for _ in range(200):
        try:
            pid = os.fork()
        except OSError:
            hit_limit = True
            break
        if pid == 0:
            time.sleep(30)
            os._exit(0)
        pids.append(pid)
    for p in pids:
        try:
            os.kill(p, 9)
            os.waitpid(p, 0)
        except OSError:
            pass
    return Outcome(
        metrics={"hit_nproc_limit": hit_limit, "spawned": len(pids)},
        sections={s: "ok" for s in SECTIONS},
    )
"""


def test_strict_fork_bomb_hits_rlimit_nproc_and_timeout_kills_pid_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strict_runtime: str
) -> None:
    root, _store = _make_exploration_repo_and_store(tmp_path)
    overlay_py = _build_strict_overlay_venv(tmp_path, STRICT_FORK_BOMB)
    monkeypatch.setattr(sandbox, "_python_executable", lambda: overlay_py)

    cfg = sandbox.SandboxConfig(mode="strict", study_user=strict_runtime, rlimit_nproc=24)
    res = sandbox.run_study_isolated(
        package="sqp.research.studies",
        study="btc_eth_001",
        pit=None,
        params={},
        config=cfg,
        repo_root=root,
    )
    assert res.value.metrics["hit_nproc_limit"] is True
    assert res.value.metrics["spawned"] <= 24

    # Strict timeout with nested grandchild sleeps -> killed atomically in PID namespace!
    hang_code = """
import subprocess, sys, time
def run(pit, params):
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    time.sleep(60)
"""
    overlay_py2 = _build_strict_overlay_venv(tmp_path / "hang", hang_code)
    monkeypatch.setattr(sandbox, "_python_executable", lambda: overlay_py2)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="超时"):
        sandbox.run_study_isolated(
            package="sqp.research.studies",
            study="btc_eth_001",
            pit=None,
            params={},
            config=sandbox.SandboxConfig(
                mode="strict", study_user=strict_runtime, timeout_seconds=1.2
            ),
            repo_root=root,
        )
    assert time.monotonic() - t0 < 5.0


def test_strict_end_to_end_real_btc_eth_001_blind_replication_matches_direct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strict_runtime: str, capsys
) -> None:
    """Full end-to-end production-faithful strict run of real `btc_eth_001`."""
    ref_bytes = tb._synthetic_ref_bytes(
        beta_eth=0.0,
        se_eth=0.04,
        obs_eth=1414,
        beta_sol=0.0,
        se_sol=0.05,
        obs_sol=1414,
        beta_h=0.0,
        se_h=0.03,
        obs_h=2158,
        supported=False,
        boot_p=0.50,
    )
    repo = rh._setup_real_study_repo(tmp_path, monkeypatch, ref_bytes)
    table = rh._generate_hourly_table(seed=12345, planted_beta=0.0, post_cutoff_multiplier=10.0)
    store = rh._write_monthly_lake(tmp_path / "strict_lake", table)
    ref = blind.manifest_entry(
        lambda p: (repo / p).read_text(), "myquant", tb.INHERITED_SPEC["path"]
    )
    assert ref is not None
    store.put(blind.raw_cache_key(ref), ref_bytes)
    seq = tb._append_blind_pair(repo)

    # Harden .git, registry, RUNNER_TEMP, and a fake 0600 GCP credential just like trial.yml.
    for sensitive in (repo / ".git", repo / "registry"):
        subprocess.run(["chmod", "-R", "go-rwx", str(sensitive)], check=True)
    runner_tmp = tmp_path / "runner_temp"
    runner_tmp.mkdir(mode=0o700)
    cred_file = runner_tmp / "fake_wif.json"
    cred_file.write_text('{"secret":"wif"}', encoding="utf-8")
    os.chmod(cred_file, 0o600)
    monkeypatch.setenv("RUNNER_TEMP", str(runner_tmp))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(cred_file))

    cfg = sandbox.SandboxConfig(mode="strict", study_user=strict_runtime)
    done = run.run_trial(repo, store, "T-0001", isolation="strict", sandbox_config=cfg)
    out = capsys.readouterr()

    assert done.alarms == []
    assert "判定：一致" in done.lines
    assert out.out == "" and out.err == ""
    assert store.exists(approval_used_key(seq))
    assert not store.exists("derived/trials/T-0001/console.log")

    res = json.loads(store.get("derived/trials/T-0001/result.json"))
    blind.assert_no_forbidden_keys(res)
    assert res["metrics"]["overall_verdict"] == "一致"
    assert res["metrics"]["panel_quality"]["daily_rows"] == 1415
    assert res["metrics"]["panel_quality"]["hourly_rows"] == 2159
