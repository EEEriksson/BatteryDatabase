"""Review and correct chronological run boundaries without changing uploads."""

from contextlib import closing, contextmanager
from hashlib import sha256

from fastapi import HTTPException
from psycopg2.extras import RealDictCursor

from app import database


_STALE = "The run changed while you were editing. Refresh the run list and try again."


def _summary(cur, run_id):
    # Keep previews bounded even for long sweeps. The revision covers membership,
    # timing and manual changes, including changes that leave the count intact.
    cur.execute("""
        SELECT e.run_id, count(*) AS measurement_count, min(e.measured_at) AS started_at,
               (array_agg(e.pair_id ORDER BY e.measured_at, e.pair_id))[1] AS first_id,
               (array_agg(e.pair_id ORDER BY e.measured_at DESC, e.pair_id DESC))[1] AS last_id,
               bit_xor(hashtextextended((e.pair_id, e.measured_at, e.finished_at,
                                        c.pair_id, c.merge_from)::text, 0)) AS revision
        FROM run_events e LEFT JOIN run_corrections c USING (pair_id)
        WHERE e.run_id = %s AND NOT e.is_run_end GROUP BY e.run_id
    """, (run_id,))
    return cur.fetchone()


def _neighbor(cur, edge_id, *, previous):
    # Inspect the immediate neighbor before testing eligibility. Filtering out a
    # different battery earlier in this query would silently skip a battery swap.
    op, order = ("<", "DESC") if previous else (">", "ASC")
    cur.execute(f"""
        SELECT n.run_id, n.battery_id = edge.battery_id AND NOT n.is_run_end AS eligible
        FROM run_events edge JOIN run_events n ON n.stream = edge.stream
        WHERE edge.pair_id = %s AND (n.measured_at, n.is_run_end, n.pair_id)
              {op} (edge.measured_at, edge.is_run_end, edge.pair_id)
        ORDER BY n.measured_at {order}, n.is_run_end {order}, n.pair_id {order} LIMIT 1
    """, (edge_id,))
    row = cur.fetchone()
    return _summary(cur, row["run_id"]) if row and row["eligible"] else None


@contextmanager
def _locked_run(run_id, *, write=False):
    # Use the same channel lock as the upload trigger. Re-read membership after
    # acquiring it in case the requested run was merged or closed while waiting.
    lock = "pg_advisory_xact_lock" if write else "pg_advisory_xact_lock_shared"
    with closing(database.get_db_connection()) as conn, conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(f"SELECT {lock}(hashtextextended(stream, 51)) FROM run_events WHERE pair_id = %s",
                    (str(run_id),))
        if not cur.fetchone():
            raise HTTPException(404, "Run not found")
        current = _summary(cur, str(run_id))
        if current is None:
            raise HTTPException(409, _STALE)
        previous = _neighbor(cur, current["first_id"], previous=True)
        following = _neighbor(cur, current["last_id"], previous=False)
        snapshot = (previous, current, following)
        version = sha256(repr(snapshot).encode()).hexdigest()
        yield cur, current, previous, following, version


def _public(summary):
    if summary:
        return {key: summary[key] for key in ("run_id", "measurement_count", "started_at")}


def editor(run_id, limit, offset):
    with _locked_run(run_id) as (cur, current, previous, following, version):
        cur.execute("""
            SELECT e.pair_id, e.measured_at, fp.experiment_name,
                   CASE WHEN c.merge_from IS NULL THEN 'split' ELSE 'merge' END AS action
            FROM run_corrections c JOIN run_events e USING (pair_id)
            JOIN file_pairs fp USING (pair_id)
            WHERE e.run_id = %s ORDER BY e.measured_at, e.pair_id
        """, (str(run_id),))
        corrections = cur.fetchall()
        actions = {row["pair_id"]: row["action"] for row in corrections}
        cur.execute("""
            SELECT e.pair_id, e.measured_at, fp.experiment_name
            FROM run_events e JOIN file_pairs fp USING (pair_id)
            WHERE e.run_id = %s AND NOT e.is_run_end
            ORDER BY e.measured_at, e.pair_id LIMIT %s OFFSET %s
        """, (str(run_id), limit, offset))
        measurements = [
            dict(row, position=i, correction=actions.get(row["pair_id"]))
            for i, row in enumerate(cur.fetchall(), offset + 1)
        ]
        return {**_public(current), "version": version, "previous": _public(previous),
                "next": _public(following), "measurements": measurements, "corrections": corrections,
                "has_more": offset + limit < current["measurement_count"]}


def _keep_merge_prefix(cur, target):
    # A and C were merged, then B arrived in the gap. A split before C must
    # leave A and B together. Preserve the earlier span on the last intervening
    # measurement that does not already have an explicit boundary of its own.
    cur.execute("""
        INSERT INTO run_corrections (pair_id, merge_from)
        SELECT e.pair_id, lo.pair_id FROM run_corrections c
        JOIN run_events lo ON lo.pair_id = c.merge_from
        JOIN run_events hi ON hi.pair_id = c.pair_id
        JOIN run_events e ON e.stream = hi.stream AND e.battery_id = hi.battery_id
        WHERE c.pair_id = %s AND NOT e.is_run_end
          AND (e.measured_at, e.pair_id) > (lo.measured_at, lo.pair_id)
          AND (e.measured_at, e.pair_id) < (hi.measured_at, hi.pair_id)
          AND NOT EXISTS (SELECT FROM run_corrections other WHERE other.pair_id = e.pair_id)
        ORDER BY e.measured_at DESC, e.pair_id DESC LIMIT 1
    """, (target,))


def apply_edit(run_id, action, target_id, expected_version):
    target = str(target_id)
    with _locked_run(run_id, write=True) as (cur, current, previous, following, version):
        if expected_version != version:
            raise HTTPException(409, _STALE)

        affected = {current["run_id"]}
        merge_from = None
        if action == "merge":
            if previous and target == previous["run_id"]:
                left, right = previous, current
            elif following and target == following["run_id"]:
                left, right = current, following
            else:
                raise HTTPException(422, "Choose an adjacent run on the same battery and tester channel "
                                         "without an intervening final state.")
            affected.add(target)
            merge_from, target = left["last_id"], right["first_id"]
        else:
            cur.execute("SELECT FROM run_events WHERE pair_id = %s AND run_id = %s AND NOT is_run_end",
                        (target, current["run_id"]))
            if cur.fetchone() is None:
                raise HTTPException(422, "Choose a measurement in this run.")
            if action == "split" and target == current["first_id"]:
                raise HTTPException(422, "Both parts of a split need at least one measurement.")

        # A previous merge may now span several groups after a late arrival.
        # Re-evaluate the whole original interval if that correction is removed.
        cur.execute("""
            SELECT DISTINCT e.run_id FROM run_corrections c
            JOIN run_events lo ON lo.pair_id = c.merge_from
            JOIN run_events hi ON hi.pair_id = c.pair_id
            JOIN run_events e ON e.stream = hi.stream AND (e.measured_at, e.is_run_end, e.pair_id)
                BETWEEN (lo.measured_at, lo.is_run_end, lo.pair_id) AND (hi.measured_at, hi.is_run_end, hi.pair_id)
            WHERE c.pair_id = %s
        """, (target,))
        affected.update(row["run_id"] for row in cur.fetchall())
        if action == "reset":
            cur.execute("DELETE FROM run_corrections WHERE pair_id = %s", (target,))
            if not cur.rowcount:
                raise HTTPException(422, "This measurement has no manual correction.")
            if previous and target == current["first_id"]:
                affected.add(previous["run_id"])
        else:
            if action == "split":
                _keep_merge_prefix(cur, target)
            cur.execute("""
                INSERT INTO run_corrections (pair_id, merge_from) VALUES (%s, %s)
                ON CONFLICT (pair_id) DO UPDATE SET merge_from = EXCLUDED.merge_from
            """, (target, merge_from))
        cur.execute("SELECT regroup_runs(%s::uuid[])", (list(affected),))
        cur.execute("SELECT run_id FROM run_events WHERE pair_id = %s", (target,))
        return dict(cur.fetchone())
