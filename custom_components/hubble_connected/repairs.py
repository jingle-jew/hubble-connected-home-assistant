"""Expose non-destructive identity review and an explicitly approved migration."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .migration import RegistryRow, review_counts


def update_identity_issues(hass, entry, rows: tuple[RegistryRow, ...]) -> None:
    """Publish counts only; no automatic registry deletion or device merge."""
    runtime = entry.runtime_data
    counts = runtime.identity_review = review_counts(runtime, rows)
    review_id = f"identity_review_{entry.entry_id}"
    if any(
        counts[key]
        for key in (
            "confirmed_duplicate_entries",
            "historical_camera_entries",
            "identity_conflicts",
            "provisional_routes",
        )
    ):
        ir.async_create_issue(
            hass,
            DOMAIN,
            review_id,
            config_entry_id=entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="identity_review",
            translation_placeholders={key: str(value) for key, value in counts.items()},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, review_id)

    migration_id = f"identity_migration_{entry.entry_id}"
    if runtime.identity_migration.actions:
        ir.async_create_issue(
            hass,
            DOMAIN,
            migration_id,
            config_entry_id=entry.entry_id,
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="identity_migration",
            translation_placeholders={
                "count": str(counts["proposed_registry_updates"])
            },
            data={"entry_id": entry.entry_id},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, migration_id)


class IdentityMigrationFlow(RepairsFlow):
    """Confirm the exact preview before requesting a single reload."""

    def __init__(self, entry_id: str) -> None:
        self.entry_id = entry_id
        self.preview: list[dict] | None = None

    async def async_step_init(self, user_input=None):
        return await self.async_step_confirm(user_input)

    async def async_step_confirm(self, user_input=None):
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        runtime = getattr(entry, "runtime_data", None)
        if runtime is None or not getattr(runtime, "identity_migration", None):
            return self.async_abort(reason="identity_plan_changed")
        plan = runtime.identity_migration.serialize()
        if not plan:
            return self.async_abort(reason="identity_plan_changed")
        if user_input is None:
            self.preview = plan
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={
                    "count": str(len(plan)),
                    "entities": "\n".join(f"- {item['entity_id']}" for item in plan),
                },
            )
        if self.preview is None or self.preview != plan:
            return self.async_abort(reason="identity_plan_changed")
        storage = runtime.identity_storage
        if storage.get("approved_migration"):
            return self.async_abort(reason="identity_plan_changed")
        storage["approved_migration"] = self.preview
        await runtime.identity_store.async_save(storage)
        try:
            reloaded = await self.hass.config_entries.async_reload(self.entry_id)
        except Exception:
            storage.pop("approved_migration", None)
            await runtime.identity_store.async_save(storage)
            raise
        if not reloaded:
            storage.pop("approved_migration", None)
            await runtime.identity_store.async_save(storage)
            return self.async_abort(reason="identity_reload_failed")
        current = self.hass.config_entries.async_get_entry(self.entry_id)
        new_runtime = getattr(current, "runtime_data", None)
        if new_runtime is None or new_runtime.identity_migration.actions:
            return self.async_abort(reason="identity_plan_changed")
        return self.async_create_entry(data={})


async def async_create_fix_flow(hass, issue_id, data):
    """Only migration previews are actionable; review never deletes anything."""
    return IdentityMigrationFlow(data["entry_id"])
