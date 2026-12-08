"""SQLite WAL storage, optimistic locking, and atomic snapshot export for lens edging."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class OpticalStorageError(RuntimeError):
    """Raised when persistent optical state cannot be initialized or written."""


class StaleEditionError(RuntimeError):
    """Raised when an optimistic-lock revision check fails against newer state."""


class OpticalWalStore:
    """SQLite WAL store with monotonic revision CAS and degraded fallback tracking."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.degraded = False
        self.degraded_reason = ""
        self._memory_editions: dict[str, dict[str, Any]] = {}
        self._memory_breakers: dict[str, dict[str, Any]] = {}
        self._memory_receipts: list[dict[str, Any]] = []
        self._memory_cache: dict[str, dict[str, Any]] = {}
        self._init_schema()

    def _init_schema(self) -> None:
        try:
            parent = self.db_path.parent
            if str(parent) not in ("", "."):
                if parent.exists() and not parent.is_dir():
                    raise NotADirectoryError(f"Parent path is a regular file: {parent}")
                parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS edger_editions (
                        edition_id TEXT PRIMARY KEY,
                        revision INTEGER NOT NULL,
                        effective_from INTEGER NOT NULL,
                        effective_until INTEGER NOT NULL,
                        config_hash TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        active INTEGER NOT NULL DEFAULT 1,
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS prism_breakers (
                        layer_id TEXT PRIMARY KEY,
                        revision INTEGER NOT NULL,
                        tripped INTEGER NOT NULL,
                        config_hash TEXT NOT NULL,
                        fallback_recipe TEXT NOT NULL,
                        reason_code TEXT NOT NULL,
                        breach_rate REAL NOT NULL,
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS edger_verdicts (
                        receipt_id TEXT PRIMARY KEY,
                        order_id TEXT NOT NULL,
                        edition_id TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        assigned_arm TEXT NOT NULL,
                        reason_code TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS stage_cache (
                        cache_key TEXT PRIMARY KEY,
                        stage_name TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        upstream_digest TEXT NOT NULL,
                        result_json TEXT NOT NULL,
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                conn.commit()
        except (OSError, sqlite3.Error) as exc:
            self.degraded = True
            self.degraded_reason = f"STORAGE_DEGRADED:{type(exc).__name__}:{exc}"

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def upsert_edition(
        self,
        edition_id: str,
        revision: int,
        effective_from: int,
        effective_until: int,
        config_hash: str,
        payload: dict[str, Any],
        updated_at: int,
        expected_revision: int | None = None,
        active: bool = True,
    ) -> dict[str, Any]:
        """Persist an experiment edition using optimistic revision CAS."""
        record = {
            "edition_id": edition_id,
            "revision": revision,
            "effective_from": effective_from,
            "effective_until": effective_until,
            "config_hash": config_hash,
            "payload": payload,
            "active": bool(active),
            "updated_at": updated_at,
        }
        if self.degraded:
            current = self._memory_editions.get(edition_id)
            if current is not None:
                if expected_revision is not None and current["revision"] != expected_revision:
                    raise StaleEditionError(
                        f"Expected revision {expected_revision}, found {current['revision']}"
                    )
                if revision <= current["revision"]:
                    raise StaleEditionError(
                        f"Incoming revision {revision} <= current {current['revision']}"
                    )
            self._memory_editions[edition_id] = record
            return record

        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT revision FROM edger_editions WHERE edition_id = ?",
                    (edition_id,),
                ).fetchone()
                if row is None:
                    if expected_revision is not None and expected_revision != 0:
                        raise StaleEditionError(
                            f"Edition {edition_id} missing for expected revision {expected_revision}"
                        )
                    conn.execute(
                        """
                        INSERT INTO edger_editions (
                            edition_id, revision, effective_from, effective_until,
                            config_hash, payload_json, active, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            edition_id,
                            revision,
                            effective_from,
                            effective_until,
                            config_hash,
                            payload_json,
                            1 if active else 0,
                            updated_at,
                        ),
                    )
                else:
                    cur_rev = int(row["revision"])
                    if expected_revision is not None and cur_rev != expected_revision:
                        raise StaleEditionError(
                            f"Expected revision {expected_revision}, actual {cur_rev}"
                        )
                    if revision <= cur_rev:
                        raise StaleEditionError(
                            f"Stale revision {revision} cannot overwrite {cur_rev}"
                        )
                    cur = conn.execute(
                        """
                        UPDATE edger_editions
                        SET revision = ?, effective_from = ?, effective_until = ?,
                            config_hash = ?, payload_json = ?, active = ?, updated_at = ?
                        WHERE edition_id = ? AND revision = ?
                        """,
                        (
                            revision,
                            effective_from,
                            effective_until,
                            config_hash,
                            payload_json,
                            1 if active else 0,
                            updated_at,
                            edition_id,
                            cur_rev,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise StaleEditionError("Concurrent edition update detected")
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return record

    def list_editions(self, active_only: bool = False) -> list[dict[str, Any]]:
        if self.degraded:
            items = list(self._memory_editions.values())
            return [r for r in items if not active_only or r["active"]]
        sql = "SELECT * FROM edger_editions"
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY effective_from ASC, edition_id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [
            {
                "edition_id": r["edition_id"],
                "revision": int(r["revision"]),
                "effective_from": int(r["effective_from"]),
                "effective_until": int(r["effective_until"]),
                "config_hash": r["config_hash"],
                "payload": json.loads(r["payload_json"]),
                "active": bool(r["active"]),
                "updated_at": int(r["updated_at"]),
            }
            for r in rows
        ]

    def upsert_breaker(
        self,
        layer_id: str,
        revision: int,
        tripped: bool,
        config_hash: str,
        fallback_recipe: str,
        reason_code: str,
        breach_rate: float,
        updated_at: int,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Update circuit breaker state with monotonic revision check."""
        entry = {
            "layer_id": layer_id,
            "revision": revision,
            "tripped": bool(tripped),
            "config_hash": config_hash,
            "fallback_recipe": fallback_recipe,
            "reason_code": reason_code,
            "breach_rate": float(breach_rate),
            "updated_at": updated_at,
        }
        if self.degraded:
            cur = self._memory_breakers.get(layer_id)
            if cur is not None:
                if expected_revision is not None and cur["revision"] != expected_revision:
                    raise StaleEditionError(
                        f"Breaker expected revision {expected_revision}, got {cur['revision']}"
                    )
                if revision <= cur["revision"]:
                    raise StaleEditionError(
                        f"Breaker stale revision {revision} <= {cur['revision']}"
                    )
            self._memory_breakers[layer_id] = entry
            return entry

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT revision FROM prism_breakers WHERE layer_id = ?",
                    (layer_id,),
                ).fetchone()
                if row is None:
                    if expected_revision is not None and expected_revision != 0:
                        raise StaleEditionError(
                            f"Breaker {layer_id} missing for expected revision {expected_revision}"
                        )
                    conn.execute(
                        """
                        INSERT INTO prism_breakers (
                            layer_id, revision, tripped, config_hash, fallback_recipe,
                            reason_code, breach_rate, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            layer_id,
                            revision,
                            1 if tripped else 0,
                            config_hash,
                            fallback_recipe,
                            reason_code,
                            float(breach_rate),
                            updated_at,
                        ),
                    )
                else:
                    cur_rev = int(row["revision"])
                    if expected_revision is not None and cur_rev != expected_revision:
                        raise StaleEditionError(
                            f"Breaker expected revision {expected_revision}, got {cur_rev}"
                        )
                    if revision <= cur_rev:
                        raise StaleEditionError(
                            f"Breaker stale revision {revision} <= {cur_rev}"
                        )
                    cur = conn.execute(
                        """
                        UPDATE prism_breakers
                        SET revision = ?, tripped = ?, config_hash = ?, fallback_recipe = ?,
                            reason_code = ?, breach_rate = ?, updated_at = ?
                        WHERE layer_id = ? AND revision = ?
                        """,
                        (
                            revision,
                            1 if tripped else 0,
                            config_hash,
                            fallback_recipe,
                            reason_code,
                            float(breach_rate),
                            updated_at,
                            layer_id,
                            cur_rev,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise StaleEditionError("Concurrent breaker modification detected")
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return entry

    def get_breaker(self, layer_id: str) -> dict[str, Any] | None:
        if self.degraded:
            return self._memory_breakers.get(layer_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM prism_breakers WHERE layer_id = ?", (layer_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "layer_id": row["layer_id"],
            "revision": int(row["revision"]),
            "tripped": bool(row["tripped"]),
            "config_hash": row["config_hash"],
            "fallback_recipe": row["fallback_recipe"],
            "reason_code": row["reason_code"],
            "breach_rate": float(row["breach_rate"]),
            "updated_at": int(row["updated_at"]),
        }

    def save_receipt(self, receipt: dict[str, Any]) -> None:
        if self.degraded:
            self._memory_receipts.append(receipt)
            return
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO edger_verdicts (
                        receipt_id, order_id, edition_id, config_hash,
                        assigned_arm, reason_code, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt["receipt_id"],
                        receipt["order_id"],
                        receipt["edition_id"],
                        receipt["config_hash"],
                        receipt["assigned_arm"],
                        receipt["reason_code"],
                        json.dumps(receipt, sort_keys=True, ensure_ascii=False),
                        int(receipt["created_at"]),
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def list_receipts(self) -> list[dict[str, Any]]:
        if self.degraded:
            return list(self._memory_receipts)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM edger_verdicts ORDER BY created_at ASC, receipt_id ASC"
            ).fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

    def put_cache(
        self,
        cache_key: str,
        stage_name: str,
        config_hash: str,
        upstream_digest: str,
        result: dict[str, Any],
        created_at: int,
    ) -> None:
        entry = {
            "cache_key": cache_key,
            "stage_name": stage_name,
            "config_hash": config_hash,
            "upstream_digest": upstream_digest,
            "result": result,
            "created_at": created_at,
        }
        if self.degraded:
            self._memory_cache[cache_key] = entry
            return
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO stage_cache (
                        cache_key, stage_name, config_hash, upstream_digest, result_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cache_key,
                        stage_name,
                        config_hash,
                        upstream_digest,
                        json.dumps(result, sort_keys=True, ensure_ascii=False),
                        created_at,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_cache(self, cache_key: str) -> dict[str, Any] | None:
        if self.degraded:
            return self._memory_cache.get(cache_key)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM stage_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
        if row is None:
            return None
        return {
            "cache_key": row["cache_key"],
            "stage_name": row["stage_name"],
            "config_hash": row["config_hash"],
            "upstream_digest": row["upstream_digest"],
            "result": json.loads(row["result_json"]),
            "created_at": int(row["created_at"]),
        }

    def export_atomic_json(self, output_path: str | Path, bundle: dict[str, Any]) -> Path:
        target = Path(output_path)
        if target.parent.exists() and not target.parent.is_dir():
            raise OpticalStorageError(f"Cannot export to {target}: parent is a regular file")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(target.suffix + ".tmp")
        tmp_path.write_text(json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, target)
        return target
