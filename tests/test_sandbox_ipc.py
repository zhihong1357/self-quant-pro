"""Unit & compatibility tests for Milestone B sandbox IPC, policy, L4 CLI, and studies (0033)."""

from __future__ import annotations

import json
import socket
import struct
import sys
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pytest

from sqp import cli
from sqp.checks import research as boundary
from sqp.data.pit import (
    BLIND_LOCKED_FRAMEWORK_FILES,
    AccessRefused,
    IntegrityError,
    PointInTime,
    blind_code_hashes,
)
from sqp.research import ipc, run, sandbox
from sqp.research.studies import SECTIONS, Outcome, first_candidates, planted_signal
from sqp.research.studies import thin_slice as thin_slice_mod
from sqp.storage import LocalStore, Store

ROOT = Path(__file__).resolve().parents[1]
STUDY_PATH = "src/sqp/research/studies/btc_eth_001.py"


class _FakeCloudStore(Store):
    """Non-LocalStore stand-in to verify production isolation policy refuses downgrades."""

    def exists(self, key: str) -> bool:
        return False

    def get(self, key: str) -> bytes:
        raise KeyError(key)

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        pass

    def keys(self, prefix: str = "") -> list[str]:
        return []

    def sizes(self, prefix: str = "") -> dict[str, int]:
        return {}


# --- 1. Wire framing & strict JSON guards -------------------------------------


def test_ipc_framing_roundtrip_and_limits() -> None:
    a, b = socket.socketpair()
    try:
        payload = ipc.dumps_strict({"ok": True, "n": 42}, max_bytes=1024)
        ipc.send_frame(a, ipc.MSG_INIT, payload, max_bytes=1024)
        msg_type, got = ipc.recv_frame(b, max_bytes_by_type={ipc.MSG_INIT: 1024})
        assert msg_type == ipc.MSG_INIT
        assert ipc.loads_strict(got, max_bytes=1024) == {"ok": True, "n": 42}

        # Disallowed message type (e.g., child trying to push Arrow IPC MSG_RESP_TABLE to parent).
        ipc.send_frame(a, ipc.MSG_RESP_TABLE, b"ARROW", max_bytes=1024)
        with pytest.raises(ipc.ProtocolError, match="不允许"):
            ipc.recv_frame(b, max_bytes_by_type={ipc.MSG_REQ_RESULT: 1024})
    finally:
        a.close()
        b.close()

    # Oversized frame header is rejected before reading payload bytes.
    a2, b2 = socket.socketpair()
    try:
        a2.sendall(struct.pack(ipc.HEADER_FMT, 999_999, ipc.MSG_REQ_RESULT))
        with pytest.raises(ipc.ProtocolError, match="超过上限"):
            ipc.recv_frame(b2, max_bytes_by_type={ipc.MSG_REQ_RESULT: 1024})
    finally:
        a2.close()
        b2.close()


def test_ipc_rejects_premature_eof() -> None:
    a, b = socket.socketpair()
    try:
        a.sendall(struct.pack(ipc.HEADER_FMT, 100, ipc.MSG_REQ_RESULT) + b"short")
        a.close()
        with pytest.raises(ipc.ProtocolError, match="提前关闭"):
            ipc.recv_frame(b, max_bytes_by_type={ipc.MSG_REQ_RESULT: 1024})
    finally:
        b.close()


def test_ipc_json_rejects_nan_inf_duplicates_depth_nodes_and_subclasses() -> None:
    for bad in (b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}'):
        with pytest.raises(ipc.ProtocolError):
            ipc.loads_strict(bad, max_bytes=1024)

    with pytest.raises(ipc.ProtocolError):
        ipc.loads_strict(b'{"a": 1, "a": 2}', max_bytes=1024)

    # Nesting depth bomb: rejected cleanly without RecursionError.
    deep = (b"[" * 500) + b"0" + (b"]" * 500)
    with pytest.raises(ipc.ProtocolError):
        ipc.loads_strict(deep, max_bytes=4096)

    # Depth 11 exceeds MAX_JSON_DEPTH = 10.
    nested: object = 1
    for _ in range(11):
        nested = [nested]
    with pytest.raises(ValueError, match="深度"):
        ipc.dumps_strict(nested, max_bytes=4096)

    # Node-count bomb.
    with pytest.raises(ipc.ProtocolError, match="节点数"):
        ipc.loads_strict(json.dumps([0] * 100).encode(), max_bytes=4096, max_nodes=50)

    # Exact built-in type enforcement refuses str/int/float/dict/list subclasses.
    class SneakyStr(str):
        pass

    class SneakyInt(int):
        pass

    class SneakyFloat(float):
        pass

    class SneakyDict(dict):
        pass

    class SneakyList(list):
        pass

    full = {s: "ok" for s in SECTIONS}
    for bad_outcome in (
        Outcome(metrics={"a": SneakyStr("x")}, sections=full),
        Outcome(metrics={"a": SneakyInt(1)}, sections=full),
        Outcome(metrics={"a": SneakyFloat(1.0)}, sections=full),
        Outcome(metrics=SneakyDict({"a": 1}), sections=full),
        Outcome(metrics={"a": SneakyList([1])}, sections=full),
        Outcome(metrics={"a": float("nan")}, sections=full),
        Outcome(metrics={}, sections=full, verdict=SneakyStr("通过")),
    ):
        with pytest.raises((ValueError, TypeError)):
            ipc.encode_result(bad_outcome)


def test_ipc_exception_allowlist_covers_all_builtins_and_blocks_forged_names() -> None:
    # Every entry in _allowed_exceptions() must reconstruct cleanly without leaking messages.
    for (mod, name), cls in ipc._allowed_exceptions().items():
        rebuilt = ipc.reconstruct_exception(mod, name)
        assert isinstance(rebuilt, Exception)
        if cls is not ExceptionGroup:
            assert isinstance(rebuilt, cls)

    # Forged custom names (F4/F9 regression check) must NEVER pass through.
    for forged in (
        ("builtins", "LEAK_0_0123"),
        ("google.api_core.exceptions", "LEAK_0_0123"),
        ("sqp.research.blind", "SecretError"),
        ("study_custom", "StudyCustomError"),
    ):
        rebuilt = ipc.reconstruct_exception(*forged)
        assert type(rebuilt) is ipc.StudyCustomError
        assert "LEAK" not in run.error_name(rebuilt)
        assert "名字不打印" in run.error_name(rebuilt)

    # Trusted parent AccessRefused / IntegrityError is preserved without trusting child text.
    pit_err = AccessRefused("这次读取只登记了 exploration 段")
    assert (
        ipc.reconstruct_exception("sqp.data.pit", "AccessRefused", last_pit_error=pit_err)
        is pit_err
    )
    int_err = IntegrityError("校验失败")
    assert (
        ipc.reconstruct_exception("sqp.data.pit", "IntegrityError", last_pit_error=int_err)
        is int_err
    )


def test_ipc_table_arrow_roundtrip_empty_and_typed() -> None:
    empty = pl.DataFrame()
    assert ipc.decode_table_ipc(ipc.encode_table_ipc(empty)).shape == (0, 0)

    df = pl.DataFrame(
        {
            "symbol": ["BTCUSDT", "ETHUSDT"],
            "knowable_time": [
                datetime(2024, 1, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 1, 2, tzinfo=UTC),
            ],
            "close": [42000.5, 2300.25],
        }
    ).with_columns(pl.col("knowable_time").cast(pl.Datetime("ms", "UTC")))
    back = ipc.decode_table_ipc(ipc.encode_table_ipc(df))
    assert df.equals(back)


# --- 2. Fail-closed isolation policy & zero CLI downgrade ---------------------


def test_isolation_policy_refuses_production_downgrades(tmp_path: Path) -> None:
    local = LocalStore(tmp_path / "local")
    cloud = _FakeCloudStore()

    assert sandbox.resolve_isolation_mode("strict", store=cloud, env={}) == "strict"
    assert sandbox.resolve_isolation_mode("subprocess", store=local, env={}) == "subprocess"

    with pytest.raises(sandbox.IsolationPolicyError, match="云存储"):
        sandbox.resolve_isolation_mode("subprocess", store=cloud, env={})

    with pytest.raises(sandbox.IsolationPolicyError, match="trial"):
        sandbox.resolve_isolation_mode("subprocess", store=local, env={"GITHUB_WORKFLOW": "trial"})

    for var in sandbox.SENSITIVE_CREDENTIAL_ENV_VARS:
        with pytest.raises(sandbox.IsolationPolicyError, match="凭证"):
            sandbox.resolve_isolation_mode("subprocess", store=local, env={var: "/tmp/cred.json"})

    with pytest.raises(sandbox.IsolationPolicyError, match="不支持"):
        sandbox.resolve_isolation_mode("in_process", store=local, env={})


def test_cli_exposes_no_isolation_downgrade_flag_and_supports_code_hashes(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["trial", "run", "--isolation", "subprocess"])
    assert exc.value.code == 2

    rc = cli.main(["trial", "code-hashes", "btc_eth_001", "--repo", str(ROOT)])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    expected = blind_code_hashes(ROOT, "btc_eth_001")
    assert printed == expected
    assert len(printed) == 9
    assert set(printed) == {
        "src/sqp/research/studies/btc_eth_001.py",
        *BLIND_LOCKED_FRAMEWORK_FILES,
    }

    assert cli.main(["trial", "code-hashes", "Bad-Name", "--repo", str(ROOT)]) == 2


def test_preflight_failure_leaves_started_and_approval_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys.path.insert(0, str(Path(__file__).parent))
    import test_blind_replication as tb

    ref_bytes = tb._synthetic_ref_bytes()
    root = tmp_path / "repo"
    for sub in (
        "config",
        "docs/decisions",
        "registry/universes",
        "registry/ledger",
        "registry/hypotheses",
        "registry/inherited",
        "src/sqp/research/studies",
    ):
        (root / sub).mkdir(parents=True)
    for rel in (
        "registry/universes/U1.toml",
        "config/inheritance.toml",
        "registry/inherited/trials.json",
        tb.DECISION_0031,
        "src/sqp/research/studies/btc_eth_001.py",
    ):
        (root / rel).write_bytes((ROOT / rel).read_bytes())
    tb._copy_locked_framework_files(root)
    (root / "registry/inherited/manifest.json").write_text(tb._make_manifest(ref_bytes))
    (root / "registry/hypotheses/H-0010.toml").write_text(
        tb.HYPOTHESIS_TEMPLATE.format(
            hid="H-0010",
            family="crypto.cross-asset-transmission",
            segments='["confirmation", "vault", "forward"]',
        )
    )
    for name in ("approvals.jsonl", "refusals.jsonl", "trials.jsonl"):
        (root / "registry/ledger" / name).write_text("")
    tb._git(root, "init", "-q", "-b", "main")
    tb._git(root, "config", "user.email", "test@example.com")
    tb._git(root, "config", "user.name", "test")
    tb._merge(root)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")

    store = tb._build_lake(
        tmp_path,
        months=tb._full_window_months(),
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    )
    from sqp.data.pit import approval_used_key
    from sqp.research import blind

    ref = blind.manifest_entry(
        lambda p: (root / p).read_text(), "myquant", tb.INHERITED_SPEC["path"]
    )
    assert ref is not None
    store.put(blind.raw_cache_key(ref), ref_bytes)
    seq = tb._append_blind_pair(root)

    # Trigger a real strict preflight failure with a non-existent user -> must not burn approval.
    bad_cfg = sandbox.SandboxConfig(mode="strict", study_user="sqp_nonexistent_user_xyz_999")
    with pytest.raises(run.TrialRefused, match="前置检查失败，本次未开始、未消耗批准"):
        run.run_trial(root, store, "T-0001", isolation="strict", sandbox_config=bad_cfg)
    assert not store.exists(run.started_key("T-0001"))
    assert not store.exists(approval_used_key(seq))


# --- 3. Static boundary blocks sandbox/worker/ipc imports ---------------------


@pytest.mark.parametrize(
    "snippet",
    [
        "import sqp.research.sandbox\n",
        "import sqp.research.worker\n",
        "import sqp.research.ipc\n",
        "from sqp.research import sandbox\n",
        "from sqp.research.worker import ProxyPointInTime\n",
        "from sqp.research.ipc import send_frame\n",
    ],
)
def test_research_boundary_refuses_sandbox_worker_ipc_imports(snippet: str) -> None:
    assert boundary._scan(STUDY_PATH, snippet)


# --- 4. Byte-for-byte backward compatibility of existing studies --------------


def test_thin_slice_subprocess_matches_direct_byte_for_byte() -> None:
    sys.path.insert(0, str(Path(__file__).parent))
    import test_thin_slice as tts

    params = tts.params()
    direct = thin_slice_mod.run(None, dict(params))
    cfg = sandbox.SandboxConfig(mode="subprocess", blind_mode=False)
    iso = sandbox.run_study_isolated(
        package="sqp.research.studies",
        study="thin_slice",
        pit=None,
        params=dict(params),
        config=cfg,
        repo_root=ROOT,
    )
    assert iso.value == direct
    assert json.dumps(iso.value.metrics, sort_keys=True) == json.dumps(
        direct.metrics, sort_keys=True
    )


def test_planted_signal_and_first_candidates_subprocess_match_direct(tmp_path: Path) -> None:
    sys.path.insert(0, str(Path(__file__).parent))
    import test_blind_replication as tb
    import test_btc_eth_001_rehearsal as rh
    import test_first_candidates as tfc
    import test_planted_signal as tps

    root = tmp_path / "repo"
    for sub in ("registry/universes", "registry/ledger"):
        (root / sub).mkdir(parents=True)
    (root / "registry/universes/U1.toml").write_bytes(
        (ROOT / "registry/universes/U1.toml").read_bytes()
    )
    (root / "registry/ledger/refusals.jsonl").write_text("")
    tb._git(root, "init", "-q", "-b", "main")
    tb._git(root, "config", "user.email", "test@example.com")
    tb._git(root, "config", "user.name", "test")
    tb._merge(root)

    # Synthesize 400 days of 24-symbol 1h klines (2020-01-01 .. 2021-02-04) in a real monthly lake.
    klines = tps.synthetic_klines(datetime(2020, 1, 1, tzinfo=UTC), days=400, symbols=24, seed=1)
    klines = klines.with_columns(
        pl.col("close").alias("open"),
        (pl.col("close") * 1.005).alias("high"),
        (pl.col("close") * 0.995).alias("low"),
        (pl.col("quote_volume") / pl.col("close")).alias("volume"),
    )
    store = rh._write_monthly_lake(tmp_path / "lake", klines)

    pit_direct = PointInTime(root, store, universe="U1", allowed=frozenset())
    pit_iso = PointInTime(root, store, universe="U1", allowed=frozenset())

    ps_params = tps.small()
    direct_ps = planted_signal.run(pit_direct, dict(ps_params))
    iso_ps = sandbox.run_study_isolated(
        package="sqp.research.studies",
        study="planted_signal",
        pit=pit_iso,
        params=dict(ps_params),
        config=sandbox.SandboxConfig(mode="subprocess"),
        repo_root=root,
    )
    assert iso_ps.value == direct_ps
    assert dict(pit_iso.inputs) == dict(pit_direct.inputs)

    fc_params = {
        **tfc.PLANNED_B,
        "read_from": "2020-01-01",
        "read_until": "2021-01-31T23:59:59",
        "start": "2020-03-01",
        "end": "2021-01-31",
        "bear_year": 2020,
        "min_names": 6,
    }
    pit_fc_direct = PointInTime(root, store, universe="U1", allowed=frozenset())
    pit_fc_iso = PointInTime(root, store, universe="U1", allowed=frozenset())
    direct_fc = first_candidates.run(pit_fc_direct, dict(fc_params))
    iso_fc = sandbox.run_study_isolated(
        package="sqp.research.studies",
        study="first_candidates",
        pit=pit_fc_iso,
        params=dict(fc_params),
        config=sandbox.SandboxConfig(mode="subprocess"),
        repo_root=root,
    )
    assert iso_fc.value == direct_fc
    assert dict(pit_fc_iso.inputs) == dict(pit_fc_direct.inputs)
