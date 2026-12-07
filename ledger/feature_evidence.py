"""Immutable archived technical observations, separate from classifications."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

CONTRACT = "ledger-feature-evidence-1"
# Recorded in newly sealed rows only. Bump it whenever derived content changes: replay
# keeps a row sealed at an older version as it is, but rejects any difference from a row
# sealed at this version as a mutation; see store_feature_evidence.
DERIVATION_VERSION = 3
NUMERIC_FEATURES = (
    "rsi", "volume_ratio", "sma_50", "sma_200", "pct_from_52w_high",
    "pct_from_52w_low", "daily_change_pct", "volume_ratio_z",
    "volume_ratio_baseline_n",
)
TEXT_FEATURES = ("trend", "rsi_divergence")
BOOL_FEATURES = ("volume_ratio_baseline_immature", "vulture")
SCHEMA = """
CREATE TABLE IF NOT EXISTS feature_evidence_runs (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  contract TEXT NOT NULL,
  brief_sha256 TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  PRIMARY KEY (run_id, contract)
);
CREATE TRIGGER IF NOT EXISTS feature_evidence_no_update
BEFORE UPDATE ON feature_evidence_runs
BEGIN SELECT RAISE(ABORT, 'feature evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS feature_evidence_no_delete
BEFORE DELETE ON feature_evidence_runs
BEGIN SELECT RAISE(ABORT, 'feature evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS feature_evidence_no_replace
BEFORE INSERT ON feature_evidence_runs
WHEN EXISTS (SELECT 1 FROM feature_evidence_runs
             WHERE run_id=NEW.run_id AND contract=NEW.contract)
BEGIN SELECT RAISE(ABORT, 'feature evidence is append-only'); END;
"""


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _sha(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _clock(value):
    if value is None:
        return None, "missing"
    if not isinstance(value, str):
        return None, "invalid"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None, "timezone_missing"
        return parsed.astimezone(timezone.utc), "declared"
    except (ValueError, OverflowError):
        return None, "invalid"


def _local_date(value):
    """Calendar date of a declared timestamp in its own UTC offset (exchange-local)."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError, OverflowError):
        return None
    return parsed.date().isoformat() if parsed.utcoffset() is not None else None


def _z(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def _session(value):
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _symbol(value):
    return value if isinstance(value, str) and value and value == value.strip().upper() else None


def _feature(row, name):
    value = row.get(name)
    if name not in row:
        status = "not_recorded"
    elif value is None:
        status = "unavailable"
    elif name in NUMERIC_FEATURES:
        try:
            valid = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            valid = False
        if valid:
            if name == "rsi":
                valid = 0 <= value <= 100
            elif name == "volume_ratio_baseline_n":
                valid = type(value) is int and value >= 0
            elif name in ("volume_ratio", "pct_from_52w_low"):
                valid = value >= 0
            elif name in ("sma_50", "sma_200"):
                valid = value > 0
            elif name == "pct_from_52w_high":
                valid = -100 <= value <= 0
            elif name == "daily_change_pct":
                valid = value >= -100
        status = "recorded" if valid else "invalid"
    elif name in BOOL_FEATURES:
        status = "recorded" if type(value) is bool else "invalid"
    else:
        status = "recorded" if isinstance(value, str) and value else "invalid"
    return {"feature": name, "status": status,
            "value": value if status == "recorded" else None}


def _observation(row, pointer, *, data, cohort, ticker, brief_sha256):
    features = [_feature(row, name) for name in NUMERIC_FEATURES + TEXT_FEATURES + BOOL_FEATURES]
    source, source_status = _clock(row.get("as_of"))
    observed, observed_status = _clock(row.get("observed_at"))
    completed, completed_status = _clock(data.get("generated_at"))
    context = data.get("run_context")
    context = context if isinstance(context, dict) else {}
    expected = _session(context.get("latest_completed_session"))
    source_session = _session(row.get("source_session"))
    blockers, unknowns = [], []
    if cohort["status"] != "valid":
        unknowns.append("archived_cohort_not_established")
    elif ticker not in cohort["members"]:
        blockers.append("outside_archived_instrumented_cohort")
    if row.get("signal_eligible") is False:
        blockers.append("explicitly_withheld_by_archive")
    elif "signal_eligible" in row and type(row["signal_eligible"]) is not bool:
        unknowns.append("invalid_signal_eligibility_marker")
    if row.get("error"):
        blockers.append("source_record_reports_error")
    # Boolean markers and the baseline-maturity fields annotate a measurement; alone they
    # are not one.
    if not any(item["status"] == "recorded"
               and item["feature"] not in BOOL_FEATURES + ("volume_ratio_baseline_n",)
               for item in features):
        unknowns.append("no_recorded_measurement")
    by_name = {item["feature"]: item for item in features}
    if (by_name["volume_ratio_z"]["status"] == "recorded"
            and by_name["volume_ratio_baseline_immature"]["status"] == "recorded"
            and by_name["volume_ratio_baseline_immature"]["value"] is True):
        blockers.append("volume_ratio_baseline_immature")
    if any(item["status"] == "invalid" for item in features):
        blockers.append("invalid_measurement")
    for label, stamp, status in (
        ("source", source, source_status), ("observation", observed, observed_status),
        ("archive_completion", completed, completed_status),
    ):
        if stamp is None:
            unknowns.append(f"{label}_time_{status}")
    if source and observed and source > observed:
        blockers.append("source_time_after_observation")
    if source and completed and source > completed:
        blockers.append("source_time_after_archive_completion")
    if observed and completed and observed > completed:
        blockers.append("observation_after_archive_completion")
    if source_session is None:
        unknowns.append("source_session_not_established")
    if expected is None:
        unknowns.append("latest_completed_session_not_recorded")
    if source_session and expected and source_session != expected:
        blockers.append("stale_source_session" if source_session < expected
                        else "source_session_after_latest_completed")
    if source and source_session and _local_date(row.get("as_of")) != source_session:
        blockers.append("source_timestamp_session_mismatch")
    if row.get("session_complete") is False:
        blockers.append("source_session_incomplete")
    elif row.get("session_complete") is not True:
        unknowns.append("source_session_completion_not_established")
    reasons = sorted(set(blockers + unknowns))
    eligibility = "ineligible" if blockers else "unknown" if unknowns else "eligible"
    declared_id = row.get("record_id")
    declared_id = declared_id if isinstance(declared_id, str) and declared_id else None
    alerts = row.get("alerts")
    return {
        "evidence_id": _sha([CONTRACT, brief_sha256, pointer]),
        "archive_pointer": pointer, "source_record_id": declared_id,
        "source": row.get("source") if isinstance(row.get("source"), str) else None,
        "features": features,
        "alerts": list(alerts) if isinstance(alerts, list)
                  and all(isinstance(item, str) for item in alerts) else None,
        "source_error": str(row["error"]) if row.get("error") else None,
        "source_as_of": _z(source), "source_time_status": source_status,
        "observed_at": _z(observed), "observation_time_status": observed_status,
        "source_session": source_session, "latest_completed_session": expected,
        "diagnostic_eligibility": eligibility, "eligibility_reasons": reasons,
        "explicitly_withheld": row.get("signal_eligible") is False,
    }


def build_feature_evidence(data, *, run_id, pipeline_version, brief_sha256, cohort,
                           run_evidence, signals):
    """Capture observations and missing members without altering classifications.

    Eligibility means only this contract's scope/time/completeness checks.
    Existing signals provide context, never inferred technical-source lineage.
    """
    sections = data.get("sections")
    sections = sections if isinstance(sections, dict) else {}
    raw = sections.get("technicals")
    section_status = "not_recorded" if raw is None else "recorded" if isinstance(raw, list) else "invalid"
    observations, unassigned = {}, []
    for index, row in enumerate(raw if isinstance(raw, list) else []):
        pointer = f"/sections/technicals/{index}"
        ticker = _symbol(row.get("ticker")) if isinstance(row, dict) else None
        if ticker is None:
            unassigned.append({"archive_pointer": pointer, "reason": "invalid_row_or_ticker"})
            continue
        observations.setdefault(ticker, []).append(_observation(
            row, pointer, data=data, cohort=cohort, ticker=ticker,
            brief_sha256=brief_sha256,
        ))
    admitted = {}
    for signal in signals:
        admitted.setdefault(signal["ticker"], []).append({
            "record_id": signal["record_id"], "source_record_id": signal["source_record_id"],
            "family": signal["family"], "subtype": signal["subtype"],
        })
    members = set(cohort["members"])
    rows = []
    for ticker in sorted(members | set(observations) | set(admitted)):
        records = observations.get(ticker, [])
        classifications = sorted(admitted.get(ticker, []), key=lambda item: item["record_id"])
        multiple_values = []
        for name in NUMERIC_FEATURES + TEXT_FEATURES + BOOL_FEATURES:
            values = {feature["value"]
                      for record in records for feature in record["features"]
                      if feature["feature"] == name and feature["status"] == "recorded"}
            if len(values) > 1:
                multiple_values.append(name)
        rows.append({
            "ticker": ticker, "in_archived_cohort": ticker in members,
            "technical_record_status": "recorded" if records else
                                       "unknown_section_format" if section_status == "invalid" else
                                       "not_recorded",
            "observations": records, "multiple_record_values": multiple_values,
            "emitted_classifications": classifications,
            "classification_source_ids": sorted({item["source_record_id"] for item in classifications}),
            "explicitly_withheld_technical_source_ids": sorted({
                record["source_record_id"] for record in records
                if record["explicitly_withheld"] and record["source_record_id"] is not None
            }),
            "classification_lineage_assessed": False,
        })
    return {
        "contract": CONTRACT, "derivation_version": DERIVATION_VERSION,
        "run_id": run_id, "pipeline_version": pipeline_version,
        "brief_sha256": brief_sha256, "cohort_sha256": cohort["cohort_sha256"],
        "archive_quality": run_evidence,
        "cohort_status": cohort["status"], "technical_section_status": section_status,
        "rows": rows, "unassigned_records": unassigned,
        "scope": "retained technical observations and existing classification context only",
        "diagnostic_checks": "scope_time_and_measurement_fields_only",
        "standalone_technical_classification": "not_implemented_in_this_contract",
        "interpretation": (
            "No recorded classification does not mean no source evidence. Missing records "
            "do not establish zero measurements or a healthy provider. Source IDs do not "
            "establish lineage between technical rows and classifications."
        ),
    }


def _binding(audit):
    return (audit.get("run_id"), audit.get("pipeline_version"), audit.get("brief_sha256"),
            audit.get("cohort_sha256"), _canonical(audit.get("archive_quality")))


def store_feature_evidence(conn, audit):
    """Seal the audit once. On replay the stored seal and archive binding must match.

    Derived content may differ only when the stored derivation_version is not the current
    one (older code); the first sealed row stays authoritative. Same-version differences
    are mutations.
    """
    payload = _canonical(audit)
    stored = (audit["brief_sha256"], payload, hashlib.sha256(payload.encode("utf-8")).hexdigest())
    existing = conn.execute(
        "SELECT brief_sha256,payload_json,payload_sha256 FROM feature_evidence_runs "
        "WHERE run_id=? AND contract=?", (audit["run_id"], CONTRACT),
    ).fetchone()
    if existing is not None:
        try:
            sealed = json.loads(existing[1])
            same = (existing[0] == audit["brief_sha256"] and isinstance(sealed, dict)
                    and hashlib.sha256(existing[1].encode("utf-8")).hexdigest() == existing[2]
                    and _binding(sealed) == _binding(audit)
                    and (sealed.get("derivation_version") != DERIVATION_VERSION
                         or _canonical(sealed) == payload))
        except (TypeError, ValueError):
            same = False
        if not same:
            raise ValueError(f"feature evidence mutation detected for run {audit['run_id']}")
    if existing is not None:
        return
    conn.execute(
        "INSERT OR IGNORE INTO feature_evidence_runs "
        "(run_id,contract,brief_sha256,payload_json,payload_sha256) VALUES(?,?,?,?,?)",
        (audit["run_id"], CONTRACT, *stored),
    )


def read_feature_evidence(db_path, run_id, *, ticker=None):
    """Read and verify a saved audit without creating/migrating a database."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        run = conn.execute("SELECT brief_sha256,pipeline_version FROM runs WHERE run_id=?",
                           (run_id,)).fetchone()
        if run is None:
            raise ValueError(f"unknown archive run: {run_id}")
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name='feature_evidence_runs'").fetchone()
        stored = conn.execute(
            "SELECT * FROM feature_evidence_runs WHERE run_id=? AND contract=?",
            (run_id, CONTRACT),
        ).fetchone() if table else None
        if stored is None:
            return {"contract": CONTRACT, "run_id": run_id, "status": "not_recorded",
                    "reason": "replay_the_exact_retained_archive_to_create_feature_evidence"}
        try:
            audit = json.loads(stored["payload_json"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid feature evidence JSON") from exc
        if (not isinstance(audit, dict) or _sha(audit) != stored["payload_sha256"]
                or audit.get("contract") != CONTRACT or audit.get("run_id") != run_id
                or audit.get("pipeline_version") != run["pipeline_version"]
                or audit.get("brief_sha256") != stored["brief_sha256"]
                or stored["brief_sha256"] != run["brief_sha256"]):
            raise ValueError("feature evidence digest or archive binding mismatch")
        cohort = conn.execute("SELECT cohort_sha256 FROM run_cohorts WHERE run_id=?",
                              (run_id,)).fetchone()
        quality = conn.execute(
            "SELECT metadata_json,metadata_sha256 FROM run_evidence WHERE run_id=?", (run_id,),
        ).fetchone()
        if (cohort is None or audit.get("cohort_sha256") != cohort["cohort_sha256"]
                or quality is None or _sha(audit.get("archive_quality")) != quality["metadata_sha256"]
                or _canonical(audit.get("archive_quality")) != quality["metadata_json"]):
            raise ValueError("feature evidence cohort or quality binding mismatch")
        # A row sealed by older derivation code stays authoritative; tell readers so.
        audit = {**audit, "derivation_current":
                 audit.get("derivation_version") == DERIVATION_VERSION}
        if ticker is not None:
            ticker = ticker.strip().upper()
            if not any(row["ticker"] == ticker for row in audit["rows"]):
                return {"status": "ticker_not_in_audit", **audit, "rows": [],
                        "ticker_filter": ticker}
            audit = {**audit, "rows": [row for row in audit["rows"] if row["ticker"] == ticker],
                     "ticker_filter": ticker}
        return {"status": "recorded", **audit}
    finally:
        conn.close()
