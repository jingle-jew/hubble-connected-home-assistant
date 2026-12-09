"""Simulated validation transactions without a Home Assistant installation."""

from __future__ import annotations

import asyncio
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "hubble_connected"
    / "validation_7101.py"
)
SPEC = importlib.util.spec_from_file_location("validation_7101_test", PATH)
assert SPEC is not None and SPEC.loader is not None
validation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validation)


class TransactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_initial_unavailable_never_writes(self):
        read = AsyncMock(side_effect=ValueError("secret"))
        write = AsyncMock()
        result = await validation.async_validate_setting("brightness", read, write)
        self.assertEqual(result["result"], "not_tested")
        self.assertEqual(result["reason"], "initial_invalid_response")
        write.assert_not_awaited()
        self.assertNotIn("secret", str(result))

    async def test_initial_outside_write_range_never_writes(self):
        read = AsyncMock(return_value=0)
        write = AsyncMock()
        result = await validation.async_validate_setting("brightness", read, write)
        self.assertEqual(result["result"], "not_tested")
        write.assert_not_awaited()

    async def test_ignored_write_still_restores(self):
        read = AsyncMock(return_value=5)
        write = AsyncMock()
        result = await validation.async_validate_setting("brightness", read, write)
        self.assertEqual(result["result"], "failed")
        self.assertEqual(result["reason"], "value_unchanged")
        self.assertEqual(result["restoration"], "confirmed")
        self.assertEqual([c.args for c in write.await_args_list], [(6,), (5,)])

    async def test_applied_and_restored(self):
        read = AsyncMock(side_effect=[5, 6, 5])
        write = AsyncMock()
        result = await validation.async_validate_setting("brightness", read, write)
        self.assertEqual(result["result"], "applied")
        self.assertEqual(result["restoration"], "confirmed")
        self.assertEqual(result["restored"], 5)
        self.assertEqual([c.args for c in write.await_args_list], [(6,), (5,)])

    async def test_ack_failure_still_rechecks_and_restores(self):
        read = AsyncMock(side_effect=[0, 1, 0])
        write = AsyncMock(side_effect=[TimeoutError("private address"), None])
        result = await validation.async_validate_setting("image_flip_code", read, write)
        self.assertEqual(result["result"], "applied")
        self.assertEqual(result["setter_reason"], "timeout")
        self.assertEqual(result["restoration"], "confirmed")
        self.assertEqual([c.args for c in write.await_args_list], [(1,), (0,)])
        self.assertNotIn("private address", str(result))

    async def test_cancelled_setter_attempts_restore(self):
        read = AsyncMock(side_effect=[0, 1, 0])
        write = AsyncMock(side_effect=[asyncio.CancelledError, None])
        result = await validation.async_validate_setting("image_flip_code", read, write)
        self.assertEqual(result["setter_reason"], "cancelled")
        self.assertEqual(result["restoration"], "confirmed")
        self.assertEqual(write.await_count, 2)

    async def test_failed_restoration_is_not_success(self):
        read = AsyncMock(side_effect=[0, 1, 1])
        write = AsyncMock()
        result = await validation.async_validate_setting("image_flip_code", read, write)
        self.assertEqual(result["result"], "failed")
        self.assertEqual(result["restoration"], "unconfirmed")
        self.assertEqual(result["manual_check"], "image_flip_code")

    async def test_unreadable_verification_still_attempts_restore(self):
        read = AsyncMock(side_effect=[0, TimeoutError, ValueError])
        write = AsyncMock()
        result = await validation.async_validate_setting("image_flip_code", read, write)
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(result["restore_reason"], "invalid_response")
        self.assertEqual(result["restoration"], "unconfirmed")
        self.assertEqual(write.await_count, 2)

    def test_invalid_numeric_values_rejected(self):
        for field in validation.FIELDS:
            for value in (None, True, "5", float("nan"), float("inf")):
                self.assertFalse(validation.valid_value(field, value))
        self.assertFalse(validation.valid_value("night_vision_code", 3))
        self.assertFalse(validation.valid_value("image_flip_code", 2))
        self.assertTrue(validation.valid_value("temperature", 0.0))
