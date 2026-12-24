"""The panel may only send commands its server allows: every BMCU command that
web/panel.js sends must be in ALLOWED_PANEL_COMMANDS."""
import ast
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as stream:
        return stream.read()


def allowed_commands():
    # parsed, not imported: the server needs Linux-only modules
    for node in ast.parse(read('web', 'bmcu_panel_server.py')).body:
        if (isinstance(node, ast.Assign) and
                getattr(node.targets[0], 'id', '') == 'ALLOWED_PANEL_COMMANDS'):
            return ast.literal_eval(node.value)
    raise AssertionError('ALLOWED_PANEL_COMMANDS not found')


# text the panel shows for the slicer profile; never sent to the printer
SLICER_ONLY = {'BMCU_TOOL_CHANGE', 'BMCU_PRINT_BEGIN', 'BMCU_PRINT_END'}


class PanelCommandsTest(unittest.TestCase):
    def test_every_command_the_panel_sends_is_allowed(self):
        # a command at the start of a quoted string, followed by a parameter
        sent = set(re.findall(r"[`'\"](BMCU_[A-Z0-9_]+) [A-Z_]+=", read('web', 'panel.js')))
        self.assertIn('BMCU_SET_PRELOAD', sent)
        self.assertEqual(sent - SLICER_ONLY - allowed_commands(), set())


if __name__ == '__main__':
    unittest.main()
