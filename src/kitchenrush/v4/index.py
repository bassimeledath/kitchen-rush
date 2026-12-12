"""Disposable, rebuildable SQLite analytical index derived strictly from verified source files."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .schema import semantic_sha256
from .verify import verify_episode

SCHEMA_SQL = """
DROP TABLE IF EXISTS changes;
DROP TABLE IF EXISTS actions;
DROP TABLE IF EXISTS calls;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS episodes;
DROP TABLE IF EXISTS planned_episodes;
DROP TABLE IF EXISTS instance_features;

CREATE TABLE planned_episodes (
    campaign_id TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    model_setup TEXT NOT NULL,
    primary_flag INTEGER NOT NULL,
    PRIMARY KEY (campaign_id, episode_id)
);

CREATE TABLE instance_features (
    instance_id TEXT PRIMARY KEY,
    K INTEGER NOT NULL,
    P REAL NOT NULL,
    R_requested REAL NOT NULL,
    R_actual REAL,
    A REAL,
    T_serial INTEGER,
    T_parallel INTEGER,
    h_serial INTEGER,
    h_parallel INTEGER,
    h_P INTEGER,
    chef_busy_share REAL,
    chef_busy_ticks INTEGER,
    capacities_json TEXT,
    peaks_json TEXT,
    rejection_counts_json TEXT,
    certification TEXT
);

CREATE TABLE episodes (
    episode_id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    model_setup TEXT NOT NULL,
    model_meta_sha256 TEXT NOT NULL,
    adapter_type TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    K INTEGER NOT NULL,
    P REAL NOT NULL,
    R REAL NOT NULL,
    allow_speculative_preparation INTEGER NOT NULL,
    n_orders INTEGER NOT NULL,
    served_orders INTEGER NOT NULL,
    protocol TEXT NOT NULL,
    log_version TEXT NOT NULL,
    config_version TEXT NOT NULL,
    terminal TEXT,
    complete INTEGER NOT NULL,
    verified INTEGER NOT NULL,
    scorable INTEGER NOT NULL,
    precommitted_primary INTEGER NOT NULL,
    usage_complete INTEGER NOT NULL,
    cost_complete INTEGER NOT NULL,
    output_tokens INTEGER,
    input_tokens INTEGER,
    reasoning_tokens INTEGER,
    cache_read_tokens INTEGER,
    reported_usd REAL,
    list_usd REAL,
    invalids INTEGER NOT NULL,
    burns INTEGER NOT NULL,
    empty_turns INTEGER NOT NULL,
    truncated_turns INTEGER NOT NULL,
    turns INTEGER NOT NULL,
    tool_calls INTEGER NOT NULL,
    file_sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    source_hash TEXT,
    horizon_tick INTEGER NOT NULL,
    game_time_ticks INTEGER NOT NULL,
    wall_s REAL,
    unresolved_reservations_usd REAL,
    design TEXT,
    matched_level TEXT,
    parent_sha256 TEXT,
    burn_window INTEGER,
    deadline_pad INTEGER
);

CREATE TABLE orders (
    episode_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    recipe_id TEXT NOT NULL,
    n_prep INTEGER NOT NULL,
    arrival_tick INTEGER NOT NULL,
    deadline_tick INTEGER NOT NULL,
    final_status TEXT NOT NULL,
    served_tick INTEGER,
    PRIMARY KEY (episode_id, order_id)
);

CREATE TABLE calls (
    episode_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    tick INTEGER,
    full_request_sha256 TEXT,
    batch_json TEXT,
    http_status INTEGER,
    turn_issue TEXT,
    finish_reason TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    reported_usd REAL,
    list_usd REAL,
    latency_s REAL,
    provider TEXT,
    PRIMARY KEY (episode_id, turn, request_id)
);

CREATE TABLE actions (
    episode_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    args_json TEXT NOT NULL,
    status TEXT NOT NULL,
    start_tick INTEGER NOT NULL,
    end_tick INTEGER NOT NULL,
    note TEXT,
    reason_code TEXT,
    PRIMARY KEY (episode_id, call_id)
);

CREATE TABLE changes (
    episode_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    tick INTEGER NOT NULL,
    entity TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    field TEXT NOT NULL,
    op TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    cause TEXT NOT NULL,
    PRIMARY KEY (episode_id, seq)
);

CREATE INDEX idx_episodes_cell ON episodes(model_setup, K, P, R, scorable);
CREATE INDEX idx_actions_reason ON actions(episode_id, status, reason_code);
CREATE INDEX idx_changes_entity ON changes(episode_id, entity, field);
CREATE INDEX idx_orders_status ON orders(episode_id, final_status);
"""


def _parse_jsonl_defensive(path: Path) -> list[dict[str, Any]]:
    """Parse all valid JSON object lines, stopping cleanly before any truncated/corrupted crash line (H5 fix)."""
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            break
    return out


def build_index(
    campaign_dirs: list[Path],
    instances_root: Path | None,
    db_path: Path,
) -> Path:
    """Drop and recreate a disposable SQLite analytical index from authoritative source files."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA_SQL)

        # 1. Load instance_features defensively from validation.json sidecars (H5 fix)
        if instances_root is not None and instances_root.exists():
            for inst_dir in sorted(instances_root.iterdir()):
                if not inst_dir.is_dir():
                    continue
                v_path = inst_dir / "validation.json"
                if not v_path.exists():
                    continue
                try:
                    val = json.loads(v_path.read_text(encoding="utf-8"))
                    if not isinstance(val, dict):
                        continue
                    iid = val["instance_id"]
                    req = val.get("requested") or {}
                    diag = val.get("diagnostics") or {}
                    conn.execute(
                        "INSERT OR REPLACE INTO instance_features VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            iid,
                            int(req.get("K", 0)),
                            float(req.get("P", 0.0)),
                            float(req.get("R", 0.0)),
                            diag.get("R_actual"),
                            diag.get("A"),
                            diag.get("T_serial"),
                            diag.get("T_parallel"),
                            diag.get("h_serial"),
                            diag.get("h_parallel"),
                            diag.get("h_P"),
                            diag.get("chef_busy_share"),
                            diag.get("chef_busy_ticks"),
                            json.dumps(diag.get("capacities_m_k") or {}, sort_keys=True),
                            json.dumps(diag.get("peaks_M_k") or {}, sort_keys=True),
                            json.dumps(val.get("rejection_counts") or {}, sort_keys=True),
                            val.get("certification"),
                        ),
                    )
                except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError, sqlite3.Error):
                    continue

        # 2. Load episodes defensively from each unique campaign directory (H3, H4, M1, M4, L1 fixes)
        witness_cache: dict[tuple[str, str], tuple[bool, str | None]] = {}
        seen_cdirs: set[Path] = set()
        seen_episodes: dict[str, str] = {}
        for cdir in campaign_dirs:
            resolved_cdir = cdir.resolve()
            if resolved_cdir in seen_cdirs:
                continue
            seen_cdirs.add(resolved_cdir)
            manifest_path = cdir / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else None
            plan = {}
            if isinstance(manifest, dict):
                cid = str(manifest.get("campaign_id") or cdir.name)
                for pe in manifest.get("planned_episodes", []):
                    if isinstance(pe, dict) and isinstance(pe.get("episode_id"), str):
                        plan[pe["episode_id"]] = pe
                        conn.execute(
                            "INSERT OR REPLACE INTO planned_episodes VALUES (?,?,?,?,?)",
                            (
                                cid,
                                pe["episode_id"],
                                str(pe.get("instance_id") or ""),
                                str(pe.get("model_setup_id") or ""),
                                1 if pe.get("primary") is True else 0,
                            ),
                        )
            ep_dir = cdir / "episodes"
            if not ep_dir.exists():
                continue
            for ep_path in sorted(ep_dir.glob("*.jsonl")):
                ver = verify_episode(
                    ep_path,
                    instances_root=instances_root,
                    manifest=manifest,
                    verify_witness=True,
                    witness_cache=witness_cache,
                )
                records = _parse_jsonl_defensive(ep_path)
                if len(records) < 2 or records[0].get("type") != "meta" or records[1].get("type") != "kitchen_ref":
                    continue
                conn.execute("SAVEPOINT sp_ep")
                try:
                    meta = records[0]
                    kref = records[1]
                    kitchen = kref.get("kitchen")
                    if not isinstance(kitchen, dict):
                        conn.execute("ROLLBACK TO SAVEPOINT sp_ep")
                        conn.execute("RELEASE SAVEPOINT sp_ep")
                        continue
                    final = next((r for r in reversed(records) if r.get("type") == "final"), None)

                    ep_id = meta["episode_id"]
                    ep_sha = str(ver.get("episode_file_sha256") or "")
                    if ep_id in seen_episodes:
                        if seen_episodes[ep_id] == ep_sha:
                            conn.execute("ROLLBACK TO SAVEPOINT sp_ep")
                            conn.execute("RELEASE SAVEPOINT sp_ep")
                            continue
                        raise ValueError(f"Duplicate episode_id {ep_id!r} with conflicting file hashes")

                    adapter_type = str(meta.get("adapter_type", "llm"))
                    order_status: dict[str, str] = {o["order_id"]: "PENDING" for o in kitchen.get("orders", [])}
                    order_served: dict[str, int | None] = {o["order_id"]: None for o in kitchen.get("orders", [])}
                    intents: dict[str, dict[str, Any]] = {}

                    obs_turns = 0
                    obs_actions = 0
                    obs_invalids = 0
                    obs_burn_events: set[tuple[int, str]] = set()
                    obs_last_tick = 0

                    for rec in records:
                        rt = rec.get("type")
                        if rt == "change":
                            row = rec.get("row")
                            if not isinstance(row, list) or len(row) != 9:
                                continue
                            seq, tick, entity, eid, fld, op, bval, aval, cause = row
                            obs_last_tick = max(obs_last_tick, int(tick))
                            if isinstance(cause, str) and cause.startswith("event:burned:"):
                                obs_burn_events.add((int(tick), cause))
                            conn.execute(
                                "INSERT OR IGNORE INTO changes VALUES (?,?,?,?,?,?,?,?,?,?)",
                                (ep_id, seq, tick, entity, eid, fld, op, json.dumps(bval), json.dumps(aval), cause),
                            )
                            if entity == "order" and fld == "status":
                                order_status[eid] = str(aval)
                                if aval == "SERVED":
                                    order_served[eid] = int(tick)
                        elif rt == "request_intent":
                            if "request_id" in rec:
                                intents[rec["request_id"]] = rec
                        elif rt == "model_response":
                            req_id = rec.get("request_id")
                            if req_id is None or "turn" not in rec:
                                continue
                            req = intents.get(req_id, {})
                            u = rec.get("usage") or {}
                            c = rec.get("cost") or {}
                            tm = rec.get("timing") or {}
                            sb = rec.get("served_by") or {}
                            conn.execute(
                                "INSERT OR IGNORE INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (
                                    ep_id,
                                    int(rec["turn"]),
                                    req_id,
                                    req.get("tick"),
                                    (req.get("request") or {}).get("full_sha256"),
                                    json.dumps(rec.get("batch") or []),
                                    rec.get("http_status"),
                                    rec.get("turn_issue"),
                                    rec.get("finish_reason"),
                                    u.get("input_tokens"),
                                    u.get("output_tokens"),
                                    u.get("reasoning_tokens"),
                                    u.get("cache_read_tokens"),
                                    u.get("cache_write_tokens"),
                                    c.get("reported_usd"),
                                    c.get("list_usd"),
                                    tm.get("latency_s"),
                                    sb.get("provider"),
                                ),
                            )
                        elif rt == "turn_result":
                            obs_turns += 1
                            obs_last_tick = max(obs_last_tick, int(rec.get("tick_after", 0)))
                            for a in rec.get("actions") or []:
                                if not isinstance(a, dict):
                                    continue
                                if a.get("status") != "cancelled":
                                    obs_actions += 1
                                if a.get("status") == "invalid":
                                    obs_invalids += 1
                                if all(k in a for k in ("call_id", "name", "status", "start_tick", "end_tick")) and "turn" in rec:
                                    conn.execute(
                                        "INSERT OR IGNORE INTO actions VALUES (?,?,?,?,?,?,?,?,?,?)",
                                        (
                                            ep_id,
                                            a["call_id"],
                                            int(rec["turn"]),
                                            a["name"],
                                            json.dumps(a.get("arguments") or {}, sort_keys=True),
                                            a["status"],
                                            int(a["start_tick"]),
                                            int(a["end_tick"]),
                                            a.get("note"),
                                            a.get("reason_code"),
                                        ),
                                    )

                    obs_served = sum(1 for st in order_status.values() if st == "SERVED")
                    usage_tot = (final or {}).get("usage_total") or {}
                    cost_tot = (final or {}).get("cost_total") or {}

                    model_meta_sha = semantic_sha256(meta.get("model_meta") if isinstance(meta.get("model_meta"), dict) else {})
                    st_wall = meta.get("started_wall")
                    fn_wall = final.get("finished_wall") if final is not None else None
                    wall_s = (
                        round(float(fn_wall) - float(st_wall), 4)
                        if (isinstance(st_wall, (int, float)) and isinstance(fn_wall, (int, float)))
                        else None
                    )
                    unres_usd = final.get("unresolved_reservations_usd") if final is not None else None
                    conn.execute(
                        """
                        INSERT INTO episodes VALUES (
                            ?,?,?,?,?,
                            ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                        )
                        """,
                        (
                            ep_id,
                            meta["campaign_id"],
                            meta["instance_id"],
                            meta["model_setup_id"],
                            model_meta_sha,
                            adapter_type,
                            int(meta.get("attempt", 0)),
                            int(kitchen["K"]),
                            float(kitchen["P"]),
                            float(kitchen["R"]),
                            int(bool(kitchen.get("allow_speculative_preparation", False))),
                            len(kitchen["orders"]),
                            int(final["served"]) if final is not None else obs_served,
                            meta["protocol"],
                            meta["log_schema"],
                            meta["config_version"],
                            final.get("terminal") if final is not None else None,
                            int(ver.get("complete", False)),
                            int(ver.get("verified", False)),
                            int(ver.get("scorable", False)),
                            int(ver.get("precommitted_primary", False)),
                            int(ver.get("usage_complete", False)),
                            int(ver.get("cost_complete", False)),
                            usage_tot.get("output_tokens"),
                            usage_tot.get("input_tokens"),
                            usage_tot.get("reasoning_tokens"),
                            usage_tot.get("cache_read_tokens"),
                            cost_tot.get("reported_usd"),
                            cost_tot.get("list_usd"),
                            int(final["invalids"]) if final is not None else obs_invalids,
                            int(final["burns"]) if final is not None else len(obs_burn_events),
                            int((final or {}).get("empty_turns", 0)),
                            int((final or {}).get("truncated_turns", 0)),
                            int(final["turns"]) if final is not None else obs_turns,
                            int(final["tool_calls"]) if final is not None else obs_actions,
                            ep_sha,
                            str(ep_path),
                            meta.get("source_hash"),
                            int(kitchen["horizon_tick"]),
                            int(final["tick"]) if final is not None else obs_last_tick,
                            wall_s,
                            float(unres_usd) if isinstance(unres_usd, (int, float)) else None,
                            *(plan.get(ep_id, {}).get(field) for field in
                              ("design", "matched_level", "parent_sha256", "burn_window", "deadline_pad")),
                        ),
                    )

                    menu = kitchen["menu"]
                    for o in kitchen["orders"]:
                        oid = o["order_id"]
                        rid = o["recipe_id"]
                        n_prep = sum((1 if it["chop"] else 0) + (1 if it["cook"] else 0) for it in menu[rid]["ingredients"])
                        conn.execute(
                            "INSERT OR IGNORE INTO orders VALUES (?,?,?,?,?,?,?,?)",
                            (ep_id, oid, rid, n_prep, int(o["arrival_tick"]), int(o["deadline_tick"]), order_status[oid], order_served[oid]),
                        )
                    seen_episodes[ep_id] = ep_sha
                    conn.execute("RELEASE SAVEPOINT sp_ep")
                except (KeyError, TypeError, ValueError, AttributeError, IndexError, sqlite3.Error) as exc:
                    conn.execute("ROLLBACK TO SAVEPOINT sp_ep")
                    conn.execute("RELEASE SAVEPOINT sp_ep")
                    if "Duplicate episode_id" in str(exc):
                        raise
                    continue

        conn.commit()
    finally:
        conn.close()
    return db_path


def query_cell_summary(db_path: Path) -> list[dict[str, Any]]:
    """Episode-level full-clear SQL (never post-join over orders!), no zero-imputation (H5 fix)."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                model_setup,
                model_meta_sha256,
                adapter_type,
                design, matched_level, burn_window,
                K,
                P,
                R,
                allow_speculative_preparation,
                COUNT(*) AS scorable_episodes,
                SUM(CASE WHEN terminal = 'full_clear' THEN 1 ELSE 0 END) AS clears,
                AVG(CASE WHEN terminal = 'full_clear' THEN 1.0 ELSE 0.0 END) AS clear_rate,
                CAST(SUM(served_orders) AS REAL) / NULLIF(SUM(n_orders), 0) AS order_completion,
                SUM(CASE WHEN terminal = 'full_clear' THEN n_orders ELSE 0 END) AS cleared_orders,
                SUM(CASE WHEN usage_complete = 1 AND output_tokens IS NOT NULL THEN 1 ELSE 0 END) AS usage_complete_episodes,
                CASE
                    WHEN SUM(CASE WHEN usage_complete = 1 AND output_tokens IS NOT NULL AND terminal = 'full_clear' THEN n_orders ELSE 0 END) > 0
                    THEN CAST(SUM(CASE WHEN usage_complete = 1 AND output_tokens IS NOT NULL THEN output_tokens ELSE NULL END) AS REAL)
                         / SUM(CASE WHEN usage_complete = 1 AND output_tokens IS NOT NULL AND terminal = 'full_clear' THEN n_orders ELSE 0 END)
                    ELSE NULL
                END AS out_tok_per_cleared_order,
                SUM(CASE WHEN cost_complete = 1 AND reported_usd IS NOT NULL THEN 1 ELSE 0 END) AS cost_complete_episodes,
                CASE
                    WHEN SUM(CASE WHEN cost_complete = 1 AND reported_usd IS NOT NULL AND terminal = 'full_clear' THEN n_orders ELSE 0 END) > 0
                    THEN SUM(CASE WHEN cost_complete = 1 AND reported_usd IS NOT NULL THEN reported_usd ELSE NULL END)
                         / SUM(CASE WHEN cost_complete = 1 AND reported_usd IS NOT NULL AND terminal = 'full_clear' THEN n_orders ELSE 0 END)
                    ELSE NULL
                END AS usd_per_cleared_order
            FROM episodes
            WHERE verified = 1 AND scorable = 1
            GROUP BY model_setup, model_meta_sha256, adapter_type, K, P, R, allow_speculative_preparation, design, matched_level, burn_window
            ORDER BY allow_speculative_preparation, design, matched_level, K, P, R, model_setup, model_meta_sha256
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def query_single_counted_burns(db_path: Path, episode_id: str) -> int:
    """Count distinct burn events once per (tick, cause), never per changed slot field."""
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            """
            SELECT COUNT(DISTINCT tick || '|' || cause)
            FROM changes
            WHERE episode_id = ? AND cause LIKE 'event:burned:%'
            """,
            (episode_id,),
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()
