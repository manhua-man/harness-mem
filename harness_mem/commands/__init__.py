"""Maintenance CLI exports, loaded only when a caller requests a command."""

from importlib import import_module


_COMMANDS = {
    "cmd_doctor": "doctor",
    "cmd_import": "import_bridge",
    "cmd_export_json_snapshot": "maintenance",
    "cmd_migrate_store_v2": "maintenance",
    "cmd_migrate_legacy_accepted": "maintenance",
    "cmd_state_audit": "maintenance",
    "cmd_erase": "purge",
    "cmd_purge": "purge",
    "cmd_reset_runtime": "runtime_reset",
    "cmd_quickstart": "onboarding",
    "cmd_config_get": "config_cmds",
    "cmd_config_set": "config_cmds",
    "cmd_config_list": "config_cmds",
    "cmd_config_validate": "config_cmds",
    "cmd_install_hook_suite": "integration_cmds",
    "cmd_transcript_evidence": "integration_cmds",
}
__all__ = list(_COMMANDS)


def __getattr__(name: str):
    if name not in _COMMANDS:
        raise AttributeError(name)
    return getattr(import_module(f".{_COMMANDS[name]}", __name__), name)
