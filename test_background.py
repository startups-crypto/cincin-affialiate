import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from background import BackgroundChecks

class BackgroundTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_check_returns_control_and_does_not_duplicate(self):
        checks=BackgroundChecks();gate=asyncio.Event();calls=[]
        async def slow():calls.append(1);await gate.wait()
        message=NS(reply_text=AsyncMock());app=NS(create_task=asyncio.create_task)
        self.assertTrue(await checks.launch(1,app,message,slow))
        await asyncio.sleep(0)
        self.assertTrue(checks.running(1))
        self.assertFalse(await checks.launch(1,app,message,slow))
        # A different user's update is processed while the first provider is still blocked.
        other=AsyncMock();await checks.launch(2,app,message,other)
        await asyncio.sleep(0);other.assert_awaited_once()
        self.assertEqual(calls,[1]);gate.set();await checks.tasks[1]
        self.assertFalse(checks.running(1))
    async def test_failure_delivered_and_task_slot_released(self):
        checks=BackgroundChecks();message=NS(reply_text=AsyncMock());app=NS(create_task=asyncio.create_task)
        async def fail():raise ValueError('Повторите проверку позже.')
        await checks.launch(1,app,message,fail);await checks.tasks[1]
        self.assertEqual(message.reply_text.call_args.args[0],'Повторите проверку позже.')
        self.assertFalse(checks.running(1))
