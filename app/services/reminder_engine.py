"""
services/reminder_engine.py
Core daily reminder algorithm.

Key design decisions (from pre-build review):
  - Dedup key: (resident_id, cycle_id, stage_type) — NOT date-keyed
  - Penalty computed fresh inside send_reminder() — not at batch start
  - Paid status re-checked inside send_reminder() — mid-batch pay handled
  - 300ms sleep between sends for Twilio rate-limit compliance
"""

import logging
import time
from datetime import date, datetime
from database.db import get_connection, execute_write, execute_write_txn
from services import settings_service, resident_service, template_service, messaging_service

log = logging.getLogger(__name__)


# ── Dedup & cadence helpers ─────────────────────────────────────────────────────

def already_sent(
    resident_id: int,
    cycle_id: int,
    stage_type: str,
    days_offset: int | None = None,
) -> bool:
    """
    Dedup key: (resident_id, cycle_id, stage_type, days_offset) with status='sent'.
    Each cadence offset (e.g. 7-day pre-due, 15-day post-due) is tracked separately
    so multiple reminders fire across the cycle, not just one per stage.
    """
    conn = get_connection()
    if days_offset is not None:
        row = conn.execute(
            """SELECT 1 FROM reminder_log
               WHERE resident_id=? AND cycle_id=? AND stage_type=?
                 AND days_offset=? AND status='sent'
               LIMIT 1""",
            (resident_id, cycle_id, stage_type, days_offset),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT 1 FROM reminder_log
               WHERE resident_id=? AND cycle_id=? AND stage_type=? AND status='sent'
               LIMIT 1""",
            (resident_id, cycle_id, stage_type),
        ).fetchone()
    return row is not None


def _next_pre_due_offset(days_until_due: int, pre_offsets: set[int]) -> int | None:
    """Largest pre-due offset we've reached but not yet passed (catch-up friendly)."""
    if days_until_due < 0 or not pre_offsets:
        return None
    eligible = sorted((d for d in pre_offsets if days_until_due <= d), reverse=True)
    return eligible[0] if eligible else None


def _next_post_due_offset(days_overdue: int, post_offsets: set[int]) -> int | None:
    """Smallest post-due offset we've reached (catch-up: sends missed offsets one per day)."""
    if days_overdue <= 0 or not post_offsets:
        return None
    eligible = sorted(d for d in post_offsets if days_overdue >= d)
    return eligible[0] if eligible else None


def _next_unsent_offset(
    resident_id: int,
    cycle_id: int,
    stage_type: str,
    offsets: list[int],
    predicate,
) -> int | None:
    for offset in offsets:
        if predicate(offset) and not already_sent(resident_id, cycle_id, stage_type, offset):
            return offset
    return None


# ── Log Write ─────────────────────────────────────────────────────────────────

def _log_send(
    resident_id: int,
    cycle_id: int,
    stage_type: str,
    days_offset: int,
    channel: str,
    status: str,
    error_message: str = "",
) -> None:
    """
    Records the outcome of a send for (resident_id, cycle_id, stage_type).

    Upserts rather than blindly inserting: if a 'sent' row already exists
    for this exact key (e.g. a deliberate force-resend, or two sends
    racing each other), it is UPDATED in place instead of adding a second
    row. This keeps the log to one row per key for successful sends while
    still letting force-resends refresh that row.

    Runs inside execute_write_txn so the "check, then insert-or-update" is
    a single atomic unit under the writer lock — no window for a second
    concurrent call to slip in between the check and the write.
    """
    def _txn(conn):
        existing = conn.execute(
            """SELECT id FROM reminder_log
               WHERE resident_id=? AND cycle_id=? AND stage_type=?
                 AND days_offset=? AND status='sent'""",
            (resident_id, cycle_id, stage_type, days_offset),
        ).fetchone()

        if existing is not None:
            conn.execute(
                """UPDATE reminder_log
                   SET days_offset=?, channel=?, status=?, error_message=?, sent_at=datetime('now')
                   WHERE id=?""",
                (days_offset, channel, status, error_message, existing["id"])
            )
        else:
            conn.execute(
                """INSERT INTO reminder_log
                   (resident_id, cycle_id, stage_type, days_offset, channel, status, error_message)
                   VALUES (?,?,?,?,?,?,?)""",
                (resident_id, cycle_id, stage_type, days_offset, channel, status, error_message)
            )

    execute_write_txn(_txn)


def _update_log(log_id: int, status: str, error_message: str = "") -> None:
    """Updates an EXISTING reminder_log row in place (used by retry_failed)."""
    execute_write(
        """UPDATE reminder_log
           SET status=?, error_message=?, sent_at=datetime('now')
           WHERE id=?""",
        (status, error_message, log_id)
    )


# ── Single Resident Send ──────────────────────────────────────────────────────

def send_reminder(
    resident_id: int,
    cycle: dict,
    stage_type: str,
    days_offset: int,
    channel: str | None = None,
    log_id: int | None = None,
) -> dict:
    """
    Sends a Marathi reminder to one resident.

    Point 3 compliance:
      1. Re-fetches resident from DB right now (not from batch snapshot)
      2. Skips if resident is now paid
      3. Computes penalty fresh at this exact moment

    log_id: if provided (retry path), the existing reminder_log row is
            UPDATED in place instead of inserting a new row — so a retry
            never leaves duplicate log entries behind, whether it
            succeeds or fails again.
    """
    # 1. Re-fetch — detect mid-batch mark_paid()
    resident = resident_service.get_resident_by_id(resident_id)
    if not resident:
        log.warning("send_reminder: resident %d not found, skipping", resident_id)
        return {"status": "skipped", "reason": "not_found"}

    # 2. Bail if paid since batch started
    if resident["payment_status"] == "paid":
        log.info("send_reminder: resident %d already paid, skipping", resident_id)
        return {"status": "skipped", "reason": "paid"}

    # 3. Compute penalty fresh NOW
    due_str      = cycle.get("due_date", "")
    today        = date.today()
    try:
        due_dt   = date.fromisoformat(due_str)
        days_overdue = max(0, (today - due_dt).days)
    except (ValueError, TypeError):
        days_overdue = 0

    arr = resident_service.get_resident_arrears(resident_id, before_cycle_id=cycle.get("id"))
    arrears = arr["arrears_total"]
    current_tax = resident["base_amount"]

    penalty  = settings_service.calculate_penalty(current_tax, cycle, days_overdue)
    rebate   = settings_service.calculate_rebate(current_tax, cycle)
    total_due = round(current_tax + arrears + penalty, 2)
    after_rebate = round((current_tax - rebate) + arrears, 2)

    gp_name = settings_service.get_app_setting("gram_panchayat_name", "Gram Panchayat")
    arrears_text_mr = f" | मागील थकबाकी: ₹{_fmt_currency(arrears)}" if arrears > 0 else ""
    arrears_text_en = f" | Previous Dues: ₹{_fmt_currency(arrears)}" if arrears > 0 else ""

    variables = {
        "name":            resident["name"],
        "due_date":        _fmt_date(due_str),
        "amount":          _fmt_currency(current_tax),
        "current_amount":  _fmt_currency(current_tax),
        "previous_amount": _fmt_currency(arrears),
        "arrears_amount":  _fmt_currency(arrears),
        "arrears_text":    arrears_text_mr,
        "arrears_text_en": arrears_text_en,
        "penalty_amount":  _fmt_currency(penalty),
        "rebate_deadline": _fmt_date(cycle.get("rebate_deadline", "")),
        "rebate_percent":  str(cycle.get("rebate_percent", 0)),
        "total":           _fmt_currency(total_due),
        "after_rebate":    _fmt_currency(after_rebate),
        "ward":            resident.get("ward", ""),
        "property_id":     resident.get("property_id", ""),
        "gram_panchayat":  gp_name,
    }

    # Determine template type to use
    template_map = {
        "pre_due":  "upcoming",
        "rebate":   "rebate",
        "post_due": "penalty" if penalty > 0 else "overdue",
    }
    template_type = template_map.get(stage_type, "upcoming")

    body_mr = template_service.render_template(template_type, "mr", variables)
    if not body_mr:
        # No template configured for this type/language — don't silently
        # send an empty SMS. Surface it as a failure so it shows up in
        # the failed-sends dashboard instead of vanishing.
        log.error(
            "send_reminder: empty template body for type=%s lang=mr (resident %d) — skipping send",
            template_type, resident_id,
        )
        result = {"status": "failed", "error": f"template_missing:{template_type}"}
    else:
        ch = channel or messaging_service.PRIMARY_CHANNEL
        result = messaging_service.send_message(resident["phone"], body_mr, channel=ch)

    status = result.get("status", "failed")
    error_msg = result.get("error", "") if status == "failed" else ""
    ch = channel or messaging_service.PRIMARY_CHANNEL

    if log_id is not None:
        _update_log(log_id, status, error_msg)
    else:
        _log_send(resident_id, cycle["id"], stage_type, days_offset, ch, status, error_msg)

    return result


# ── Main Daily Job ────────────────────────────────────────────────────────────

def run_daily_check() -> dict:
    """
    Called by APScheduler once per day.
    Returns a summary dict for logging / dashboard status.
    """
    log.info("=== Daily reminder check started ===")
    today = date.today()

    cycle = settings_service.get_active_cycle()
    if not cycle:
        log.warning("No active tax cycle found — skipping daily check")
        return {"status": "no_cycle", "sent": 0, "skipped": 0, "failed": 0}

    cadence_rows = settings_service.get_cadence(cycle["id"])
    pre_due_offsets  = {r["days_offset"] for r in cadence_rows if r["stage_type"] == "pre_due"}
    post_due_offsets = {r["days_offset"] for r in cadence_rows if r["stage_type"] == "post_due"}

    try:
        due_dt = date.fromisoformat(cycle["due_date"])
    except (ValueError, TypeError):
        log.error("Invalid due_date in cycle: %s", cycle.get("due_date"))
        return {"status": "invalid_cycle", "sent": 0, "skipped": 0, "failed": 0}

    days_until_due = (due_dt - today).days   # negative if past due
    days_overdue   = (today - due_dt).days   # negative if before due

    unpaid_residents = resident_service.get_unpaid_residents()
    log.info("Checking %d unpaid residents | days_until_due=%d", len(unpaid_residents), days_until_due)

    sent = skipped = failed = 0

    for resident in unpaid_residents:
        rid = resident["id"]
        result = None

        # ── Rebate reminder (pre-due, within rebate window) ──────────────────
        if (
            cycle.get("rebate_enabled")
            and cycle.get("rebate_deadline")
            and today.isoformat() <= cycle["rebate_deadline"]
            and days_until_due >= 0
        ):
            rebate_offset = _next_unsent_offset(
                rid, cycle["id"], "rebate",
                sorted(pre_due_offsets, reverse=True),
                lambda d: days_until_due <= d,
            )
            if rebate_offset is not None:
                result = send_reminder(rid, cycle, "rebate", rebate_offset)

        # ── Standard pre-due reminder (rebate window passed or disabled) ─────
        if result is None and days_until_due >= 0:
            pre_offset = _next_unsent_offset(
                rid, cycle["id"], "pre_due",
                sorted(pre_due_offsets, reverse=True),
                lambda d: days_until_due <= d,
            )
            if pre_offset is not None:
                result = send_reminder(rid, cycle, "pre_due", pre_offset)

        # ── Overdue / penalty reminder (post-due, with catch-up) ────────────
        if result is None and days_overdue > 0:
            post_offset = _next_unsent_offset(
                rid, cycle["id"], "post_due",
                sorted(post_due_offsets),
                lambda d: days_overdue >= d,
            )
            if post_offset is not None:
                result = send_reminder(rid, cycle, "post_due", post_offset)

        if result is None:
            skipped += 1
            continue

        if result.get("status") == "sent":
            sent += 1
        elif result.get("status") == "skipped":
            skipped += 1
        else:
            failed += 1

        time.sleep(0.3)   # 300ms inter-send — Twilio rate-limit compliance

    summary = {"status": "done", "sent": sent, "skipped": skipped, "failed": failed, "date": today.isoformat()}
    log.info("=== Daily check done: %s ===", summary)
    return summary


# ── Manual Send (triggered from UI) ──────────────────────────────────────────

def send_now(resident_id: int, stage_type: str = "pre_due", force: bool = False) -> dict:
    """
    Staff-triggered send for a single resident.
    If force=True, skips the already_sent() dedup check.
    """
    cycle = settings_service.get_active_cycle()
    if not cycle:
        return {"status": "error", "reason": "no_active_cycle"}

    due_dt = date.fromisoformat(cycle["due_date"])
    days_until = (due_dt - date.today()).days
    days_over  = (date.today() - due_dt).days

    cadence_rows = settings_service.get_cadence(cycle["id"])
    pre_offsets  = sorted(
        {r["days_offset"] for r in cadence_rows if r["stage_type"] == "pre_due"},
        reverse=True,
    )
    post_offsets = sorted(
        {r["days_offset"] for r in cadence_rows if r["stage_type"] == "post_due"},
    )

    if stage_type == "post_due":
        offset = _next_unsent_offset(
            resident_id, cycle["id"], stage_type, post_offsets,
            lambda d: days_over >= d,
        ) if not force else (days_over if days_over > 0 else 0)
    elif stage_type == "rebate":
        offset = _next_unsent_offset(
            resident_id, cycle["id"], stage_type, pre_offsets,
            lambda d: days_until >= 0 and days_until <= d,
        ) if not force else max(days_until, 0)
    else:
        offset = _next_unsent_offset(
            resident_id, cycle["id"], stage_type, pre_offsets,
            lambda d: days_until >= 0 and days_until <= d,
        ) if not force else max(days_until, 0)

    if not force and offset is None:
        return {"status": "skipped", "reason": "already_sent"}

    if offset is None:
        offset = days_until if days_until >= 0 else days_over

    return send_reminder(resident_id, cycle, stage_type, offset)


# ── Failed Sends Dashboard ────────────────────────────────────────────────────

def get_failed_sends(limit: int = 100) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        """SELECT rl.*, r.name, r.phone, r.property_id
           FROM reminder_log rl
           JOIN residents r ON r.id = rl.resident_id
           WHERE rl.status='failed'
           ORDER BY rl.sent_at DESC
           LIMIT ?""",
        (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def retry_failed(log_id: int) -> dict:
    """Re-sends based on a failed reminder_log row. Updates that row in place —
    never inserts a duplicate — whether the retry succeeds or fails again."""
    conn = get_connection()
    row = conn.execute(
        """SELECT rl.*, r.name, r.phone FROM reminder_log rl
           JOIN residents r ON r.id = rl.resident_id
           WHERE rl.id=?""",
        (log_id,)
    ).fetchone()

    if not row:
        return {"status": "error", "reason": "log_not_found"}

    row = dict(row)
    cycle = settings_service.get_cycle_by_id(row["cycle_id"])
    if not cycle:
        return {"status": "error", "reason": "cycle_not_found"}

    result = send_reminder(
        row["resident_id"], cycle,
        row["stage_type"], row["days_offset"],
        channel=row["channel"],
        log_id=log_id,
    )

    return result


def get_reminder_log(resident_id: int | None = None, limit: int = 200) -> list[dict]:
    conn = get_connection()
    if resident_id:
        rows = conn.execute(
            "SELECT * FROM reminder_log WHERE resident_id=? ORDER BY sent_at DESC LIMIT ?",
            (resident_id, limit)
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT rl.*, r.name, r.property_id FROM reminder_log rl
               JOIN residents r ON r.id = rl.resident_id
               ORDER BY rl.sent_at DESC LIMIT ?""",
            (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


# ── Preview (no send) ─────────────────────────────────────────────────────────

def preview_message(resident_id: int, template_type: str, language: str) -> str:
    """Renders a message preview for the reminders screen without sending."""
    resident = resident_service.get_resident_by_id(resident_id)
    cycle    = settings_service.get_active_cycle()
    if not resident or not cycle:
        return ""

    due_str = cycle.get("due_date", "")
    today   = date.today()
    try:
        due_dt       = date.fromisoformat(due_str)
        days_overdue = max(0, (today - due_dt).days)
    except (ValueError, TypeError):
        days_overdue = 0

    arr = resident_service.get_resident_arrears(resident_id, before_cycle_id=cycle.get("id"))
    arrears = arr["arrears_total"]
    current_tax = resident["base_amount"]

    penalty    = settings_service.calculate_penalty(current_tax, cycle, days_overdue)
    rebate     = settings_service.calculate_rebate(current_tax, cycle)
    total_due  = round(current_tax + arrears + penalty, 2)
    after_reb  = round((current_tax - rebate) + arrears, 2)
    gp_name    = settings_service.get_app_setting("gram_panchayat_name", "Gram Panchayat")

    arrears_text_mr = f" | मागील थकबाकी: ₹{_fmt_currency(arrears)}" if arrears > 0 else ""
    arrears_text_en = f" | Previous Dues: ₹{_fmt_currency(arrears)}" if arrears > 0 else ""

    variables = {
        "name":            resident["name"],
        "due_date":        _fmt_date(due_str),
        "amount":          _fmt_currency(current_tax),
        "current_amount":  _fmt_currency(current_tax),
        "previous_amount": _fmt_currency(arrears),
        "arrears_amount":  _fmt_currency(arrears),
        "arrears_text":    arrears_text_mr,
        "arrears_text_en": arrears_text_en,
        "penalty_amount":  _fmt_currency(penalty),
        "rebate_deadline": _fmt_date(cycle.get("rebate_deadline", "")),
        "rebate_percent":  str(cycle.get("rebate_percent", 0)),
        "total":           _fmt_currency(total_due),
        "after_rebate":    _fmt_currency(after_reb),
        "ward":            resident.get("ward", ""),
        "property_id":     resident.get("property_id", ""),
        "gram_panchayat":  gp_name,
    }
    return template_service.render_template(template_type, language, variables)


# ── Formatting helpers ────────────────────────────────────────────────────────

def _fmt_currency(amount: float) -> str:
    """₹2,500 style Indian number formatting."""
    try:
        s = f"{int(amount):,}"
        return s
    except Exception:
        return str(amount)


def _fmt_date(iso: str) -> str:
    """'2026-03-31' → '31 Mar 2026'"""
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%d %b %Y")
    except Exception:
        return iso
