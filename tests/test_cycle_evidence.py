import unittest
from unittest.mock import Mock, AsyncMock, patch
from bootstrap_inventory_cycle import save_private_evidence


class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_local_file_lock_retries_only_persistence(self):
        target=Mock();temporary=target.with_suffix.return_value
        temporary.replace.side_effect=[PermissionError(),PermissionError(),None]
        with patch('bootstrap_inventory_cycle.protect',return_value=b'encrypted'),patch('bootstrap_inventory_cycle.asyncio.sleep',new_callable=AsyncMock) as sleep:
            await save_private_evidence(target,{'receipt':{'ok':True}})
        self.assertEqual(temporary.replace.call_count,3)
        self.assertEqual(sleep.await_count,2)

    async def test_persistent_permission_failure_is_bounded(self):
        target=Mock();target.with_suffix.return_value.replace.side_effect=PermissionError()
        with patch('bootstrap_inventory_cycle.protect',return_value=b'encrypted'),patch('bootstrap_inventory_cycle.asyncio.sleep',new_callable=AsyncMock),self.assertRaises(PermissionError):
            await save_private_evidence(target,{'receipt':{}})
        self.assertEqual(target.with_suffix.return_value.replace.call_count,4)
