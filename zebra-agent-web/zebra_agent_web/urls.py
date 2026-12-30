"""URL configuration for zebra-agent-web project.

This is an agent-only web application with simplified URL structure:
- / -> Dashboard
- /run/ -> Run Goal
- /activity/ -> Activity (goals, tasks, history)
- /workflows/ -> Workflow Library
- /api/ -> REST API
"""

from django.urls import include, path

from zebra_agent_web.api import (
    bulk_task_views,
    commons_views,
    onboarding_wizard_views,
    project_views,
    web_views,
)

urlpatterns = [
    # Auth endpoints (passkey)
    path("auth/", include("zebra_agent_web.api.auth_urls")),
    # API endpoints (JSON)
    path("api/", include("zebra_agent_web.api.urls")),
    # Zebra Commons identity (#228)
    path("commons/", commons_views.commons_page, name="commons"),
    path("commons/start/", commons_views.commons_start, name="commons_start"),
    path("commons/pair/", commons_views.commons_pair, name="commons_pair"),
    path("commons/import/", commons_views.commons_import, name="commons_import"),
    path(
        "commons/devices/<str:device_pubkey>/revoke/",
        commons_views.commons_revoke,
        name="commons_revoke",
    ),
    path("commons/backup/", commons_views.commons_backup, name="commons_backup"),
    path(
        "commons/offers/<str:content_sha256>/import/",
        commons_views.commons_offer_import,
        name="commons_offer_import",
    ),
    path("commons/peers/", commons_views.commons_trust, name="commons_trust"),
    path("commons/genealogy/", commons_views.commons_genealogy, name="commons_genealogy"),
    path(
        "commons/genealogy/<str:content_sha256>/",
        commons_views.commons_genealogy_offer,
        name="commons_genealogy_offer",
    ),
    path("commons/restore/", commons_views.commons_restore, name="commons_restore"),
    # Judged import and supervised use (#230)
    path(
        "commons/workflow-import/",
        commons_views.commons_workflow_import,
        name="commons_workflow_import",
    ),
    path(
        "commons/workflows/<str:name>/clear-supervision/",
        commons_views.commons_clear_supervision,
        name="commons_clear_supervision",
    ),
    # The #277 signup URLs now redirect to the wizard's signup step (#312)
    path("onboarding/signup/", onboarding_wizard_views.legacy_signup, name="onboarding_signup"),
    path(
        "onboarding/signup/confirm/",
        onboarding_wizard_views.legacy_signup,
        name="onboarding_signup_confirm",
    ),
    # Onboarding wizard for anonymous visitors (#276): 404 while off
    path("onboarding/", onboarding_wizard_views.wizard, name="onboarding_wizard"),
    path("onboarding/start/", onboarding_wizard_views.start, name="onboarding_start"),
    path("onboarding/step/", onboarding_wizard_views.submit, name="onboarding_submit"),
    path("onboarding/r/<str:token>/", onboarding_wizard_views.resume, name="onboarding_resume"),
    path("onboarding/new-link/", onboarding_wizard_views.new_link, name="onboarding_new_link"),
    path("onboarding/forget/", onboarding_wizard_views.forget, name="onboarding_forget"),
    path("invite/", onboarding_wizard_views.invite, name="onboarding_invite"),
    path("onboarding/manage/", onboarding_wizard_views.manage, name="onboarding_manage"),
    # Access step and the new instance's callback (#278)
    path("onboarding/revoke/", onboarding_wizard_views.revoke, name="onboarding_revoke"),
    path("onboarding/token/", onboarding_wizard_views.callback_token, name="onboarding_token"),
    path(
        "onboarding/instance/",
        onboarding_wizard_views.manual_instance,
        name="onboarding_instance",
    ),
    path("onboarding/callback/", onboarding_wizard_views.callback, name="onboarding_callback"),
    # First-run setup
    path("setup/", web_views.setup_view, name="setup"),
    # Web UI (HTML + HTMX) - Agent focused
    path("", web_views.dashboard, name="dashboard"),
    # Run Goal
    path("run/", web_views.run_goal_form, name="run_goal_form"),
    path("run/execute/", web_views.run_goal_execute, name="run_goal_execute"),
    path("run/queue/", web_views.run_goal_queue, name="run_goal_queue"),
    # Activity (unified view: in-progress, pending tasks, history)
    path("activity/", web_views.activity, name="activity"),
    # Workflows
    path("workflows/", web_views.workflow_library, name="workflow_library"),
    path("workflows/create/", web_views.workflow_create, name="workflow_create"),
    path("workflows/<str:workflow_name>/", web_views.workflow_detail, name="workflow_detail"),
    path(
        "workflows/<str:workflow_name>/genealogy/",
        web_views.workflow_genealogy,
        name="workflow_genealogy",
    ),
    path(
        "workflows/<str:workflow_name>/retire/",
        web_views.workflow_retire,
        name="workflow_retire",
    ),
    path(
        "workflows/<str:workflow_name>/restore/",
        web_views.workflow_restore,
        name="workflow_restore",
    ),
    path(
        "workflows/<str:workflow_name>/delete/",
        web_views.workflow_delete,
        name="workflow_delete",
    ),
    # Process actions (HTMX)
    path(
        "processes/<str:process_id>/cancel/",
        web_views.cancel_process,
        name="cancel_process",
    ),
    path(
        "processes/bulk-cancel/",
        web_views.bulk_cancel_processes,
        name="bulk_cancel_processes",
    ),
    # Human Tasks (form pages still accessible directly)
    path("tasks/bulk/answer/", bulk_task_views.bulk_answer, name="bulk_answer"),
    path("tasks/bulk/clear/", bulk_task_views.bulk_clear, name="bulk_clear"),
    path("tasks/<str:task_id>/", web_views.human_task_form, name="human_task_form"),
    path("tasks/<str:task_id>/submit/", web_views.human_task_submit, name="human_task_submit"),
    # Tasks flagged for manual review by recovery (#130)
    path("tasks/<str:task_id>/retry/", web_views.review_task_retry, name="review_task_retry"),
    path("tasks/<str:task_id>/fail/", web_views.review_task_fail, name="review_task_fail"),
    # Values Profile (F18) — starts the wizard for capture or edit
    path("profile/values/", web_views.values_profile_wizard, name="values_profile_wizard"),
    # Values taxonomy curation (#106)
    path("profile/taxonomy/", web_views.values_taxonomy_page, name="values_taxonomy"),
    path(
        "profile/taxonomy/action/",
        web_views.values_taxonomy_action,
        name="values_taxonomy_action",
    ),
    # Trust management (F15, F16, F17)
    path("trust/", web_views.trust_page, name="trust_page"),
    path("trust/pause-all/", web_views.trust_pause_all_form, name="trust_pause_all_form"),
    path(
        "trust/freeing/<str:action>/",
        web_views.trust_freeing_action_form,
        name="trust_freeing_action_form",
    ),
    path("trust/<str:domain>/set/", web_views.trust_set_level_form, name="trust_set_level_form"),
    path(
        "trust/suggestions/<str:suggestion_id>/resolve/",
        web_views.trust_suggestion_resolve_form,
        name="trust_suggestion_resolve_form",
    ),
    # Projects (#361). No nav link until projects are isolated from each other (#366).
    path("projects/", project_views.project_list, name="project_list"),
    path("projects/new/", project_views.project_create, name="project_create"),
    path("projects/<uuid:project_id>/", project_views.project_detail, name="project_detail"),
    path("projects/<uuid:project_id>/edit/", project_views.project_edit, name="project_edit"),
    path(
        "projects/<uuid:project_id>/archive/",
        project_views.project_archive,
        name="project_archive",
    ),
    path(
        "projects/<uuid:project_id>/delete/",
        project_views.project_delete,
        name="project_delete",
    ),
    path(
        "projects/<uuid:project_id>/notes/",
        project_views.project_note_add,
        name="project_note_add",
    ),
    path(
        "projects/<uuid:project_id>/notes/<uuid:note_id>/edit/",
        project_views.project_note_edit,
        name="project_note_edit",
    ),
    path(
        "projects/<uuid:project_id>/notes/<uuid:note_id>/delete/",
        project_views.project_note_delete,
        name="project_note_delete",
    ),
    # Personal Knowledge Store (F31)
    path("knowledge/", web_views.knowledge_list, name="knowledge_list"),
    path("knowledge/create/", web_views.knowledge_create, name="knowledge_create"),
    path("knowledge/<str:entry_id>/edit/", web_views.knowledge_edit, name="knowledge_edit"),
    path(
        "knowledge/<str:entry_id>/confirm/", web_views.knowledge_confirm, name="knowledge_confirm"
    ),
    path("knowledge/<str:entry_id>/delete/", web_views.knowledge_delete, name="knowledge_delete"),
    # Run detail pages
    path("runs/<str:run_id>/", web_views.run_detail, name="run_detail"),
    path("runs/<str:run_id>/context/", web_views.run_context_partial, name="run_context_partial"),
    path("runs/<str:run_id>/rate/", web_views.run_rate, name="run_rate"),
    path("runs/<str:run_id>/feedback/", web_views.run_feedback, name="run_feedback"),
    path("runs/<str:run_id>/continue/", web_views.run_continue, name="run_continue"),
    path("runs/<str:run_id>/trace/", web_views.run_trace_redirect, name="run_trace"),
    # Step trace across parent and subflows (#184)
    path("processes/<str:process_id>/trace/", web_views.process_trace, name="process_trace"),
    path(
        "processes/<str:process_id>/trace/<str:event_id>/properties/",
        web_views.process_trace_properties,
        name="process_trace_properties",
    ),
    # Replay a finished process from its recording (#170)
    path("processes/<str:process_id>/replay/", web_views.process_replay, name="process_replay"),
    # Dream Cycle history
    path("dreams/", web_views.dream_cycles, name="dream_cycles"),
    # Postmortem journal (#175)
    path("journal/", web_views.postmortem_journal, name="postmortem_journal"),
    # Golden gym (#171)
    path("gym/", web_views.golden_gym, name="golden_gym"),
    # Bug reports (#186)
    path("bugs/", web_views.bug_reports_page, name="bug_reports"),
    path("bugs/report/", web_views.bug_report_submit, name="bug_report_submit"),
    # Ethics Audit Log (F20 / REQ-ETH-006)
    path("ethics-audit/", web_views.ethics_audit, name="ethics_audit"),
    # Nav badge: goals waiting on a human task (HTMX, #160)
    path("nav/needs-you/", web_views.nav_needs_you, name="nav_needs_you"),
    # Legacy redirects (old URLs redirect to activity page)
    path("tasks/", web_views.pending_tasks, name="pending_tasks"),
    path("runs/in-progress/", web_views.in_progress_runs, name="in_progress_runs"),
    path("runs/", web_views.recent_runs, name="recent_runs"),
]
