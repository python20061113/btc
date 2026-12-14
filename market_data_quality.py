"""Quality review policy. Unproven anomalies remain included and unmodified."""

DATA_QUALITY_REVISION = '20261211-retained-data-flat-payout-3'

# No date-based exclusion is justified merely by an unchanged price. Entries
# require evidence locating a concrete error, not a suspicious chart pattern.
REFERENCE_QUARANTINES_MS = ()
ROUND_QUARANTINES_SECONDS = ()


def usable_reference(stamp_ms):
    if stamp_ms is None:return False
    return not any(start <= stamp_ms < end for start,end in REFERENCE_QUARANTINES_MS)


def round_quality_reason(start_seconds, end_seconds):
    for start,end,reason in ROUND_QUARANTINES_SECONDS:
        if start_seconds < end and end_seconds > start:return reason
    return None
