"""SQLite WAL state store, policy loader, and CAS version control for pet_stay_features."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class PetStayError(Exception):
    """Domain error carrying a machine-readable reason code and diagnostic payload."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


@dataclass(frozen=True)
class PetStayPolicy:
    """Runtime thresholds and numerical stability parameters for feature generation."""

    code_version: str = "2026.12.1"
    default_view_namespace: str = "kennel_ranker"
    welford_variance_eps: float = 1e-6
    oof_num_folds: int = 5
    oof_smoothing_m: float = 12.0
    cold_start_min_stays: int = 8
    cold_start_credibility_m: float = 10.0
    late_watermark_max_sec: int = 900
    ood_mahalanobis_threshold: float = 3.8
    calibration_temperature: float = 1.25
    ood_energy_threshold: float = -0.45
    batch_invariance_atol: float = 1e-6
    vacancy_rate_min: float = 0.0
    vacancy_rate_max: float = 1.0

    def policy_digest(self) -> str:
        """Return a deterministic SHA-256 hex digest of policy parameters."""
        return stable_json_digest(asdict(self))


def load_pet_stay_policy(path: str | Path | None = None) -> PetStayPolicy:
    """Load PetStayPolicy from JSON file or return calibrated defaults."""
    if path is None or str(path).strip() == "":
        return PetStayPolicy()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return PetStayPolicy(
        code_version=str(raw.get("code_version", "2026.12.1")),
        default_view_namespace=str(raw.get("default_view_namespace", "kennel_ranker")),
        welford_variance_eps=float(raw.get("welford_variance_eps", 1e-6)),
        oof_num_folds=int(raw.get("oof_num_folds", 5)),
        oof_smoothing_m=float(raw.get("oof_smoothing_m", 12.0)),
        cold_start_min_stays=int(raw.get("cold_start_min_stays", 8)),
        cold_start_credibility_m=float(raw.get("cold_start_credibility_m", 10.0)),
        late_watermark_max_sec=int(raw.get("late_watermark_max_sec", 900)),
        ood_mahalanobis_threshold=float(raw.get("ood_mahalanobis_threshold", 3.8)),
        calibration_temperature=float(raw.get("calibration_temperature", 1.25)),
        ood_energy_threshold=float(raw.get("ood_energy_threshold", -0.45)),
        batch_invariance_atol=float(raw.get("batch_invariance_atol", 1e-6)),
        vacancy_rate_min=float(raw.get("vacancy_rate_min", 0.0)),
        vacancy_rate_max=float(raw.get("vacancy_rate_max", 1.0)),
    )


def stable_json_digest(payload: Any) -> str:
    """Compute canonical SHA-256 hex digest for JSON-serializable payloads."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_utc_timestamp(ts_text: str) -> datetime:
    """Parse ISO-8601 UTC/offset string into a timezone-aware UTC datetime."""
    normalized = ts_text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class KennelWalStore:
    """SQLite WAL backing store for feature views, snapshot cache, and ranking feature ledger."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute statements inside an atomic IMMEDIATE SQLite transaction."""
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._open()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS feature_views (
                    view_id TEXT PRIMARY KEY,
                    namespace TEXT NOT NULL,
                    version_num INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    lock_version INTEGER NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_until TEXT NOT NULL,
                    schema_json TEXT NOT NULL,
                    bridges_json TEXT NOT NULL,
                    schema_digest TEXT NOT NULL,
                    parent_view_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS view_transitions (
                    transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    view_id TEXT NOT NULL,
                    from_status TEXT NOT NULL,
                    to_status TEXT NOT NULL,
                    lock_version_before INTEGER NOT NULL,
                    lock_version_after INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    changed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS snapshot_cache (
                    cache_key TEXT PRIMARY KEY,
                    view_id TEXT NOT NULL,
                    host_id TEXT NOT NULL,
                    config_digest TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS feature_ledger (
                    ledger_id TEXT PRIMARY KEY,
                    host_id TEXT NOT NULL,
                    view_id TEXT NOT NULL,
                    view_version INTEGER NOT NULL,
                    config_digest TEXT NOT NULL,
                    snapshot_key TEXT NOT NULL,
                    quarantine_status TEXT NOT NULL,
                    packet_json TEXT NOT NULL,
                    packet_digest TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS assembly_audit (
                    audit_id TEXT PRIMARY KEY,
                    business_time_utc TEXT NOT NULL,
                    namespace TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    view_id TEXT,
                    host_id TEXT,
                    reason_code TEXT,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def get_view(self, view_id: str) -> dict[str, Any] | None:
        """Fetch a single feature view record by view_id."""
        with self._open() as conn:
            row = conn.execute("SELECT * FROM feature_views WHERE view_id = ?", (view_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_views(self, namespace: str | None = None) -> list[dict[str, Any]]:
        """List registered feature views ordered by version_num ascending."""
        with self._open() as conn:
            if namespace is None:
                rows = conn.execute("SELECT * FROM feature_views ORDER BY version_num ASC, view_id ASC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM feature_views WHERE namespace = ? ORDER BY version_num ASC, view_id ASC",
                    (namespace,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_active_view(self, namespace: str = "kennel_ranker") -> dict[str, Any] | None:
        """Return the currently ACTIVE feature view in a namespace, if any."""
        with self._open() as conn:
            row = conn.execute(
                "SELECT * FROM feature_views WHERE namespace = ? AND status = 'ACTIVE' ORDER BY version_num DESC LIMIT 1",
                (namespace,),
            ).fetchone()
            return dict(row) if row is not None else None

    def insert_view(self, record: dict[str, Any]) -> None:
        """Insert a new feature view row inside a transaction."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO feature_views (
                    view_id, namespace, version_num, status, lock_version,
                    effective_from, effective_until, schema_json, bridges_json,
                    schema_digest, parent_view_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["view_id"],
                    record["namespace"],
                    record["version_num"],
                    record["status"],
                    record["lock_version"],
                    record["effective_from"],
                    record["effective_until"],
                    record["schema_json"],
                    record["bridges_json"],
                    record["schema_digest"],
                    record.get("parent_view_id"),
                    record["created_at"],
                ),
            )

    def promote_view_cas(
        self,
        view_id: str,
        expected_lock_version: int,
        reason: str,
        changed_at: str,
    ) -> dict[str, Any]:
        """Atomically retire prior ACTIVE views in namespace and promote view_id via CAS lock."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM feature_views WHERE view_id = ?", (view_id,)).fetchone()
            if row is None:
                raise PetStayError("VIEW_NOT_FOUND", f"Unknown feature view: {view_id}", {"view_id": view_id})
            current = dict(row)
            if int(current["lock_version"]) != expected_lock_version:
                raise PetStayError(
                    "STALE_LOCK_CONFLICT",
                    f"Lock version mismatch for {view_id}: expected {expected_lock_version}, found {current['lock_version']}",
                    {
                        "view_id": view_id,
                        "expected_lock_version": expected_lock_version,
                        "actual_lock_version": int(current["lock_version"]),
                    },
                )
            prev_active = conn.execute(
                "SELECT view_id, lock_version FROM feature_views WHERE namespace = ? AND status = 'ACTIVE' AND view_id != ?",
                (current["namespace"], view_id),
            ).fetchall()
            for prior in prev_active:
                prior_lock = int(prior["lock_version"])
                conn.execute(
                    "UPDATE feature_views SET status = 'RETIRED', lock_version = ? WHERE view_id = ?",
                    (prior_lock + 1, prior["view_id"]),
                )
                conn.execute(
                    """
                    INSERT INTO view_transitions (
                        view_id, from_status, to_status, lock_version_before, lock_version_after, reason, changed_at
                    ) VALUES (?, 'ACTIVE', 'RETIRED', ?, ?, ?, ?)
                    """,
                    (prior["view_id"], prior_lock, prior_lock + 1, f"Superseded by {view_id}: {reason}", changed_at),
                )
            new_lock = expected_lock_version + 1
            conn.execute(
                "UPDATE feature_views SET status = 'ACTIVE', lock_version = ? WHERE view_id = ?",
                (new_lock, view_id),
            )
            conn.execute(
                """
                INSERT INTO view_transitions (
                    view_id, from_status, to_status, lock_version_before, lock_version_after, reason, changed_at
                ) VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?)
                """,
                (view_id, current["status"], expected_lock_version, new_lock, reason, changed_at),
            )
            updated = conn.execute("SELECT * FROM feature_views WHERE view_id = ?", (view_id,)).fetchone()
            return dict(updated)

    def put_snapshot(
        self,
        cache_key: str,
        view_id: str,
        host_id: str,
        config_digest: str,
        payload_json: str,
        created_at: str,
    ) -> None:
        """Persist a computed feature snapshot keyed by config-bound cache key."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO snapshot_cache (
                    cache_key, view_id, host_id, config_digest, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cache_key, view_id, host_id, config_digest, payload_json, created_at),
            )

    def get_snapshot(self, cache_key: str) -> dict[str, Any] | None:
        """Fetch a cached snapshot if its config-bound key exists."""
        with self._open() as conn:
            row = conn.execute("SELECT * FROM snapshot_cache WHERE cache_key = ?", (cache_key,)).fetchone()
            return dict(row) if row is not None else None

    def invalidate_snapshots_for_other_digests(self, active_config_digest: str) -> int:
        """Delete stale snapshot cache rows whose config_digest differs from active_config_digest."""
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM snapshot_cache WHERE config_digest != ?", (active_config_digest,))
            return cur.rowcount

    def count_snapshots(self) -> int:
        """Return total cached snapshot count."""
        with self._open() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM snapshot_cache").fetchone()
            return int(row["cnt"]) if row is not None else 0

    def append_ledger_entry(self, entry: dict[str, Any]) -> None:
        """Append an immutable ranking feature packet record to the WAL ledger."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO feature_ledger (
                    ledger_id, host_id, view_id, view_version, config_digest,
                    snapshot_key, quarantine_status, packet_json, packet_digest, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["ledger_id"],
                    entry["host_id"],
                    entry["view_id"],
                    entry["view_version"],
                    entry["config_digest"],
                    entry["snapshot_key"],
                    entry["quarantine_status"],
                    entry["packet_json"],
                    entry["packet_digest"],
                    entry["recorded_at"],
                ),
            )

    def get_ledger_entry(self, ledger_id: str) -> dict[str, Any] | None:
        """Retrieve a single ledger record by ledger_id."""
        with self._open() as conn:
            row = conn.execute("SELECT * FROM feature_ledger WHERE ledger_id = ?", (ledger_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_ledger_entries(self, limit: int = 30) -> list[dict[str, Any]]:
        """List recent ledger entries ordered newest first."""
        with self._open() as conn:
            rows = conn.execute(
                "SELECT * FROM feature_ledger ORDER BY rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def append_assembly_audit(self, record: dict[str, Any]) -> None:
        """Append an immutable business-time assembly decision (batch/host rejection/unservable)."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO assembly_audit (
                    audit_id, business_time_utc, namespace, scope, outcome,
                    view_id, host_id, reason_code, detail_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["audit_id"],
                    record["business_time_utc"],
                    record["namespace"],
                    record["scope"],
                    record["outcome"],
                    record.get("view_id"),
                    record.get("host_id"),
                    record.get("reason_code"),
                    record["detail_json"],
                    record["created_at"],
                ),
            )

    def list_assembly_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        """List recent assembly audit decisions ordered newest first."""
        with self._open() as conn:
            rows = conn.execute(
                "SELECT * FROM assembly_audit ORDER BY rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
