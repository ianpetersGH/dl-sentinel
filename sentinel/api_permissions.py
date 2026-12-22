"""Explicit ordinary-API capabilities. Deployment signing is separate.

Unlisted endpoints are denied to scoped credentials. The legacy operator
credential retains the existing bearer allowlist; it does not grant browser
controls or deployment signing. No credential is granted scopes by this file.
"""

API_SCOPE_ENDPOINTS = {
    "fleet.read": frozenset({
        'fleet.api_status',
        'fleet.api_device',
        'fleet.api_room',
        'fleet.api_sweep',
        'fleet.api_log',
        'fleet.api_db_stats',
        'fleet.api_alerts',
        'fleet.api_sessions',
        'fleet.api_get_dial_direction',
        'board.api_board',
        'reports.api_report',
    }),
    "schedule.read": frozenset({
        'schedule.api_get_series',
        'schedule.api_get_occurrences',
        'schedule.api_get_occurrence',
        'schedule.api_get_exceptions',
        'schedule.api_schedule_export',
        'destinations.api_get_layouts',
        'destinations.api_get_vmrs',
        'destinations.api_get_external_destinations',
        'imports.api_import_template',
        'imports.api_junction_sites',
    }),
    "schedule.write": frozenset({
        'schedule.api_cancel_occurrence',
        'schedule.api_uncancel_occurrence',
        'schedule.api_post_series',
        'schedule.api_copy_series',
        'schedule.api_delete_series',
        'schedule.api_pause_series',
        'schedule.api_preview_exception',
        'schedule.api_post_exception',
        'schedule.api_delete_exception',
        'schedule.api_schedule_apply',
        'destinations.api_post_vmr',
        'destinations.api_delete_vmr',
        'destinations.api_parse_external_destination',
        'destinations.api_post_external_destination',
        'destinations.api_patch_external_destination',
        'destinations.api_delete_external_destination',
        'imports.api_import_dry_run',
        'imports.api_import_commit',
        'imports.api_junction_save_site',
        'imports.api_junction_dry_run',
        'imports.api_junction_commit',
    }),
    "diagnostics.read": frozenset({
        'agent.api_agent_jobs',
        'agent.api_agent_job',
        'agent.api_agent_codec_read',
        'agent.api_agent_codec_snapshot',
        'agent.api_agent_auto_answer_survey',
        'agent.api_agent_pexip_routing_report',
        'agent.api_agent_pexip_capture',
        'agent.api_agent_pexip_smoke_check',
        'agent.api_agent_crestron_probe',
        'configs.api_codec_configs',
        'configs.api_codec_config_room',
        'configs.api_codec_config_diff',
        'configs.api_codec_config_download',
        'configs.api_codec_config_check',
    }),
    "diagnostics.write": frozenset({
        'fleet.api_set_dial_direction',
        'agent.api_agent_listenport_prepare',
        'agent.api_agent_listenport_apply',
        'agent.api_agent_http_feedback_prepare',
        'agent.api_agent_http_feedback_apply',
        'agent.api_agent_reboot_prepare',
        'agent.api_agent_reboot_apply',
        'agent.api_agent_codec_config_prepare',
        'agent.api_agent_codec_config_apply',
        'agent.api_agent_hangup_prepare',
        'agent.api_agent_hangup_apply',
        'agent.api_agent_pexip_smoke_check_write',
    }),
    "zoom.read": frozenset({"zoom.api_get_zoom_meeting"}),
    "zoom.write": frozenset({"zoom.api_post_zoom_meeting"}),
    "closings.read": frozenset({
        'closings.api_health',
        'closings.api_sightings',
        'closings.api_decisions',
        'closings.api_timeline',
        'closings.api_fetch',
        'closings.api_truth_list',
    }),
    "closings.write": frozenset({"closings.api_fetch_now", "closings.api_truth"}),
}


# A migration crosses schedule and Zoom boundaries. These are conjunctive;
# zoom.write does not imply zoom.read, or schedule access.
REQUIRED_API_SCOPES = {
    "zoom_migration.journal": frozenset({"schedule.read", "zoom.read"}),
    "zoom_migration.status": frozenset({"schedule.read", "zoom.read"}),
    "zoom_migration.prepare": frozenset({"schedule.write", "zoom.read"}),
    "zoom_migration.apply": frozenset({"schedule.write", "zoom.read", "zoom.write"}),
    "zoom_migration.reconcile": frozenset({"schedule.write", "zoom.read"}),
    "zoom_migration.refresh_plan": frozenset({"schedule.write", "zoom.read"}),
    "zoom_migration.prepare_rollback": frozenset({"schedule.write", "zoom.read"}),
    "zoom_migration.rollback": frozenset({"schedule.write", "zoom.read"}),
    "zoom_migration.abandon": frozenset({"schedule.write", "zoom.read"}),
}


def scopes_permit(scopes, endpoint, tutoring_permissions):
    """Whether scopes grant a named endpoint, before the bearer-write gate."""
    if "operator" in scopes:
        return True
    if endpoint == "nav.api_nav":
        return True
    required = REQUIRED_API_SCOPES.get(endpoint)
    if required is not None:
        return required <= scopes
    required = tutoring_permissions.get(endpoint)
    if required is not None:
        return required <= scopes
    return any(endpoint in API_SCOPE_ENDPOINTS.get(scope, ()) for scope in scopes)
