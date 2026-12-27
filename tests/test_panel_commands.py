"""The panel may only send commands its server allows: every BMCU command that
web/panel.js sends must be in ALLOWED_PANEL_COMMANDS."""
import ast
import os
import re
import shutil
import subprocess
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


NODE_TEST = r'''
const made = () => ({children: [], className: '',
  classList: {contains(name) { return region.className === name; }, remove() {}},
  append(...nodes) { for (const n of [...nodes]) this.appendChild(n); },
  appendChild(n) {
    if (n.parentElement) n.parentElement.children.splice(n.parentElement.children.indexOf(n), 1);
    n.parentElement = this; this.children.push(n); },
  remove() { this.gone = true; }});
const page = made(), region = made();
region.className = 'dialog-toast-region';
const dialog = {id: 'stockPreloadDialog', open: true, close() { this.open = false; },
  classList: {remove() {}}, removeAttribute() {},
  querySelector: (q) => q === '.dialog-toast-region' && !region.gone ? region : null};
const ui = {}, $ = (id) => id === 'toastRegion' ? page : null;
const document = {createElement: made, documentElement: {classList: {remove() {}}},
  querySelectorAll: () => dialog.open ? [dialog] : [],
  querySelector: () => dialog.open ? dialog : null};
const setTimeout = () => {};
FUNCTIONS
toast('saved', 'success');
if (region.children.length !== 1) throw new Error('not shown in the open dialog');
closeDialog(dialog);
if (dialog.open || page.children.length !== 1 || page.children[0].textContent !== 'saved')
  throw new Error('the message closed with the dialog');
'''


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class MessageOutlivesItsDialogTest(unittest.TestCase):
    """F35: "Save preload" showed its message in the dialog and closed it at once."""

    def run_node(self, source):
        functions = '\n'.join(
            re.search(r'^function %s\(.*?^}' % name, source, re.S | re.M).group(0)
            for name in ('toast', 'closeDialog'))
        return subprocess.run(['node', '-e', NODE_TEST.replace('FUNCTIONS', functions)],
                              capture_output=True, text=True, timeout=30)

    def test_message_moves_to_the_page(self):
        result = self.run_node(read('web', 'panel.js'))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_negative_control_without_the_move(self):
        source = read('web', 'panel.js')
        broken = source.replace('if (messages) {', 'if (false) {')
        self.assertNotEqual(source, broken)
        self.assertIn('closed with the dialog', self.run_node(broken).stderr)


if __name__ == '__main__':
    unittest.main()
