"""
Small, idempotent schema top-ups applied on every startup (2026-10-06).

Production missed migration 024 (packing-list event date/time/venue), which
made "Save & get staff link" fail with a 500. The migrations listed here only
ADD missing columns / tables (IF NOT EXISTS), so running them again is
harmless; anything that fails is logged and skipped - startup never stops.
"""
import logging
import os
import re

from database import database

logger = logging.getLogger(__name__)

SAFE_MIGRATIONS = [
    "023_packaging_submit.sql",
    "024_packaging_event_details.sql",
    "040_to_be_confirmed.sql",
    "041_decor_reference_images.sql",
    "042_status_did_not_enquire.sql",
    "043_sales_call_log.sql",
    "044_decor_rate_cards.sql",
    "045_activity_ref_images.sql",
    "046_volunteer_profile.sql",
    "047_partner_update_link.sql",
    "048_party_feedback.sql",
    "049_event_team.sql",
    "050_feedback_category_remarks.sql",
    "051_vendor_bank_account_type.sql",
    "052_vendor_mobile_placeholder.sql",
    "053_carnival_partners.sql",
    "054_mascot_name.sql",
    "055_aisensy_instagram_leads.sql",
    "056_wsr_repeat_leads.sql",
    "057_booking_invites.sql",
    "058_booking_invite_website_image.sql",
    "059_host_profile.sql",
    "060_finance.sql",
    "061_old_leads_import.sql",
    "062_call_disposition_rename.sql",
    "063_normalize_sales_lead.sql",
    "064_status_reengage_later.sql",
    "065_next_year_from_booking.sql",
    "066_marketing_spend.sql",
    "067_finance_cost_date_lead_source.sql",
    "068_lead_source_instagram.sql",
    "069_sorting_hat.sql",
    "070_slack_lead_posts.sql",
    "071_sales_targets.sql",
    "072_commission_base.sql",
    "073_status_unanswered.sql",
    "074_dj_profile.sql",
    "075_status_column_width.sql",
    "077_vendor_notes.sql",
    "078_sales_lead_names.sql",
    "081_live_stations_rename.sql",
    "079_spy_reg_gender_override.sql",
    "080_venue_info.sql",
    "082_partner_categories.sql",
    "083_base_salary.sql",
    "084_vendor_items.sql",
    "085_venues.sql",   # 2026-11-13 venue master + lead links
    "087_packing_one_per_booking.sql",   # 2026-11-16 one packing list per booking + Slack packing bot
    "088_decor_job_cards.sql",   # 2026-11-16 decorator job card (booking page + decorator link)
    "089_spy_reg_host_view.sql",   # 2026-11-17 host link to see their party's registrations
    "090_spy_clue_matrices.sql",   # 2026-11-19 spy clue matrices + clue-prep link for ops
    "091_clue_rooms_and_themes.sql",   # 2026-11-19 standard room names per theme (Spy, Harry Potter)
    "092_bank_branch.sql",   # 2026-11-27 bank branch name on partners
    "093_slack_meeting_posts.sql",   # 2026-11-29 Slack meeting bot (Google Calendar invites)
    "094_sample_cost_to_other.sql",   # 2026-11-30 Sample costs -> Other
    "095_packup_strict.sql",   # 2026-12-05 strict packup checkbox (restaurants)
    "096_decor_checks.sql",   # 2026-12-05 AI decor checks (components, photo vs mockup)
    "097_host_checklists.sql",   # 2026-12-05 host checklist page
    "098_booking_calendar.sql",   # 2026-12-07 bookings on contact@ Google Calendar
    "099_video_invite_rename.sql",   # 2026-12-12 Video + Reminder -> Video Invite
    "100_status_followed_up_no_response.sql",   # 2026-12-13 new lead status
    "101_finance_reimbursed_to.sql",   # 2026-12-18 + Other costs: Reimbursed to
    "102_training_portal.sql",   # 2026-12-24 team training: 6-digit codes + guide content
    "103_child_birth_date.sql",   # 2026-12-30 child's birth date (sales panel)
    "104_packing_icards.sql",   # 2027-01-01 icards on spy packing lists
    "105_theme_content.sql",   # 2027-01-01 host app content per theme + per party
    "106_kit_docs.sql",   # 2027-01-01 host folder docs (library + per packing list)
    "107_spy_hunt.sql",   # 2027-01-01 scavenger / Horcrux hunt on spy clue jobs
    "108_host_floor_plan.sql",   # 2027-01-01 floor plan picture on the host checklist
    "109_host_docs_import.sql",   # 2027-01-01 Shruti's host docs (HP, under the sea, defence)
    "110_kit_doc_files.sql",   # 2027-01-01 library docs as files (Horcrux picture sheet)
    "111_script_placeholders.sql",   # 2027-01-01 <birthday child> / <client name> in default scripts
    "112_hp_quiz.sql",   # 2027-01-01 Harry Potter quiz (50 questions)
    "113_icards_link.sql",   # 2027-01-02 icards = a Google Drive link on the packing list
    "098_decor_rating.sql",   # 2026-12-06 decor rating + comments (decor approvals)
]


def _statements(sql: str):
    """Split on ';' outside $$ ... $$ blocks (function bodies, 2026-10-29)."""
    sql = re.sub(r"--[^\n]*", "", sql)
    out, buf, in_dollar = [], [], False
    for part in re.split(r"(\$\$|;)", sql):
        if part == "$$":
            in_dollar = not in_dollar
            buf.append(part)
        elif part == ";" and not in_dollar:
            st = "".join(buf).strip()
            if st:
                out.append(st)
            buf = []
        else:
            buf.append(part)
    st = "".join(buf).strip()
    if st:
        out.append(st)
    return out


async def ensure_schema() -> None:
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")
    for name in SAFE_MIGRATIONS:
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                stmts = _statements(fh.read())
        except OSError:
            logger.warning(f"ensure_schema: {name} not found - skipped")
            continue
        for st in stmts:
            try:
                await database.execute(st)
            except Exception as exc:
                logger.warning(f"ensure_schema: {name}: {exc}")
    logger.info("ensure_schema: done")
    try:   # 2026-11-16 - old "<parent>'s Party" packing-list titles -> "Ishani F8 Ghatkopar"
        from routers.packaging import rename_old_default_titles
        n = await rename_old_default_titles()
        if n:
            logger.info(f"ensure_schema: {n} packing list(s) renamed to the standard event name")
    except Exception as exc:
        logger.warning(f"rename_old_default_titles: {exc}")
    try:
        await rename_activities()
    except Exception as exc:
        logger.warning(f"rename_activities: {exc}")
    try:   # 2026-10-12 — old Assigned Value partners -> Partners & Expenses (once)
        from routers.event_team import carry_over_assignments
        await carry_over_assignments()
    except Exception as exc:
        logger.warning(f"carry_over_assignments: {exc}")


async def rename_activities() -> None:
    """2026-10-08 — activities renamed in catalogue_data.ACTIVITY_RENAMES
    (inflatables now carry their size). Bookings store activities by NAME
    (svc_activities "A, B x2", its assignments "A: vendor; B: vendor", the
    To be confirmed keys "act:<name>") and sales leads keep a name next to
    the id, so old names are rewritten to the new ones. Exact-name matches
    only, so running it again changes nothing."""
    import json
    from catalogue_data import ACTIVITY_RENAMES as REN, ACTIVITIES
    if not REN:
        return
    by_id = {aid: n for aid, n, _p, _f in ACTIVITIES}

    def csv_names(v, sep):
        if not v:
            return v
        out = []
        for seg in v.split(sep):
            core = seg.strip()
            m = re.match(r"^(.*?)(\s+x\d+)?$", core, flags=re.I)
            name, qty = m.group(1), m.group(2) or ""
            if sep == ";" and ":" in core:
                name, rest = core.split(":", 1)
                out.append(REN.get(name.strip(), name.strip()) + ":" + rest)
                continue
            out.append(REN.get(name, name) + qty if core else seg)
        return (sep + " ").join(x.strip() for x in out if x.strip())

    n_changed = 0
    rows = await database.fetch_all(
        "SELECT id, customer_choice_override, assigned_value FROM booking_field_overrides "
        "WHERE field_key = 'svc_activities'")
    for r in rows:
        cc, av = r["customer_choice_override"], r["assigned_value"]
        new_cc, new_av = csv_names(cc, ","), csv_names(av, ";")
        if (new_cc or None) != (cc or None) or (new_av or None) != (av or None):
            await database.execute(
                "UPDATE booking_field_overrides SET customer_choice_override = :cc, assigned_value = :av WHERE id = :id",
                values={"cc": new_cc if cc is not None else None, "av": new_av if av is not None else None, "id": r["id"]})
            n_changed += 1
    try:
        rows = await database.fetch_all("SELECT lead_id, tbc_items FROM leads WHERE tbc_items IS NOT NULL")
    except Exception:
        rows = []
    for r in rows:
        st = r["tbc_items"]
        st = json.loads(st) if isinstance(st, str) else st
        if not isinstance(st, dict):
            continue
        new = {(f"act:{REN[k[4:]]}" if k.startswith("act:") and k[4:] in REN else k): v for k, v in st.items()}
        if new != st:
            await database.execute("UPDATE leads SET tbc_items = CAST(:v AS JSONB) WHERE lead_id = :id",
                                   values={"v": json.dumps(new), "id": r["lead_id"]})
            n_changed += 1
    rows = await database.fetch_all("SELECT lead_id, activities FROM lead_sales_playbook WHERE activities IS NOT NULL")
    for r in rows:
        acts = r["activities"]
        acts = json.loads(acts) if isinstance(acts, str) else acts
        if not isinstance(acts, list):
            continue
        changed = False
        for a in acts:
            if isinstance(a, dict) and a.get("name") in REN and not a.get("custom"):
                a["name"] = by_id.get(a.get("id")) or REN[a["name"]]
                changed = True
        if changed:
            await database.execute("UPDATE lead_sales_playbook SET activities = CAST(:v AS JSONB) WHERE lead_id = :id",
                                   values={"v": json.dumps(acts), "id": r["lead_id"]})
            n_changed += 1
    if n_changed:
        logger.info(f"rename_activities: updated {n_changed} row(s) to the new activity names")
