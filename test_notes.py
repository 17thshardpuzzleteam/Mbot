import sqlite3
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from cogs.hunt import HuntCog


class NoteTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE hunts_Hunt (id, guild_id, category_id, nexus);
            CREATE TABLE hunts_Puzzle (hunt_id, channel_id, notes);
            INSERT INTO hunts_Hunt VALUES (1, 2, 3, 'test-nexus');
            INSERT INTO hunts_Puzzle VALUES (1, 4, NULL), (1, 5, 'untouched');
        """)
        self.enterContext(patch('utils.db.connect', return_value=self.db))
        channel = SimpleNamespace(id=4, category=SimpleNamespace(id=3))
        self.ctx = SimpleNamespace(guild=SimpleNamespace(id=2), channel=channel,
                                   message=SimpleNamespace(channel=channel), send=AsyncMock())
        self.cog = HuntCog.__new__(HuntCog)
        headings = ['Channel ID', 'Puzzle Name', 'Notes', 'Round', 'Number', 'Answer',
                    'Spreadsheet Link', 'Priority', 'Created At', 'Solved At', 'Voice Channel ID']
        self.row = ['4', 'Puzzle', ''] + [''] * (len(headings) - 3)
        sheet = Mock()
        sheet.get_all_values.return_value = [headings, [''] * len(headings), self.row]
        sheet.update_cell.side_effect = self.update_cell
        self.cog.nexus_get_sheet = Mock(return_value=sheet)

    def update_cell(self, row, col, value):
        self.assertEqual((row, col), (3, 3))
        self.row[2] = value

    async def add_note(self, note):
        await self.cog.update_nexus_note.callback(self.cog, self.ctx, query=note)
        return self.cog.get_puzzle_db_info(self.ctx, 3)['notes']

    async def test_repeated_notes_are_appended_in_both_places(self):
        self.assertEqual(await self.add_note('first'), 'first')
        self.assertEqual(await self.add_note('second'), 'first; second')
        self.assertEqual(self.row[2], 'first; second')
        other = self.db.execute('SELECT notes FROM hunts_Puzzle WHERE channel_id = 5')
        self.assertEqual(other.fetchone()[0], 'untouched')

    async def test_undo_after_append_leaves_the_first_note(self):
        await self.add_note("don't erase this")
        await self.add_note('second')
        await self.cog.remove_nexus_note.callback(self.cog, self.ctx)
        self.assertEqual(self.cog.get_puzzle_db_info(self.ctx, 3)['notes'], "don't erase this")
        self.assertEqual(self.row[2], "don't erase this")

    async def test_database_notes_survive_an_empty_sheet_cell(self):
        self.db.execute("UPDATE hunts_Puzzle SET notes = 'first' WHERE channel_id = 4")
        self.assertEqual(await self.add_note('second'), 'first; second')
        self.assertEqual(self.row[2], 'first; second')

    async def test_sheet_can_restore_notes_truncated_by_an_earlier_append(self):
        self.row[2] = 'first; second'
        self.db.execute("UPDATE hunts_Puzzle SET notes = 'second' WHERE channel_id = 4")
        self.assertEqual(await self.add_note('third'), 'first; second; third')
        self.assertEqual(self.row[2], 'first; second; third')

    async def test_sheet_only_notes_are_preserved(self):
        self.row[2] = 'first'
        self.assertEqual(await self.add_note('second'), 'first; second')
        self.assertEqual(self.row[2], 'first; second')

    async def test_stale_sheet_catches_up_with_the_database(self):
        self.row[2] = 'first'
        self.db.execute("UPDATE hunts_Puzzle SET notes = 'first; second' WHERE channel_id = 4")
        self.assertEqual(await self.add_note('third'), 'first; second; third')
        self.assertEqual(self.row[2], 'first; second; third')

    async def test_independent_notes_are_not_overwritten(self):
        self.row[2] = 'sheet note'
        self.db.execute("UPDATE hunts_Puzzle SET notes = 'db note' WHERE channel_id = 4")
        self.assertEqual(await self.add_note('next'), 'db note; next')
        self.assertEqual(self.row[2], 'sheet note; next')
