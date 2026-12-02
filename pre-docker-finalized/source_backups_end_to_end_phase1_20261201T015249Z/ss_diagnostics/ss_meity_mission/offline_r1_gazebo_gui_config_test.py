#!/usr/bin/env python3
"""Offline validation of the participant-owned GUI config injection.

No simulation, no Gazebo start, no MAVLink commands.
"""
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import r1_participant_gazebo_launch as g

ROOT = Path('/home/surya/pushpak_native')
CFG = ROOT/'final_evidence/participant_part2/gui_lowmem.config'

# 1. XML syntax validation (gz GUI config files have multiple top-level elements).
text = CFG.read_text(encoding='utf-8')
assert text.lstrip().startswith('<?xml')
wrapped = '<root>' + text.split('?>', 1)[1] + '</root>'
root = ET.fromstring(wrapped)
win = root.find('window')
assert win is not None
assert win.findtext('width') == '960'
assert win.findtext('height') == '640'
print('PASS xml_syntax_and_window 960x640')

plugins = [p.attrib.get('filename') for p in root.findall('plugin')]
required = {'MinimalScene', 'ImageDisplay', 'GzSceneManager', 'InteractiveViewControl',
            'CameraTracking', 'WorldControl', 'WorldStats', 'EntityTree'}
removed = {'MarkerManager', 'SelectEntities', 'EntityContextMenuPlugin',
           'VisualizationCapabilities', 'Spawn', 'Shapes', 'Lights',
           'TransformControl', 'Screenshot', 'CopyPaste', 'ComponentInspector'}
assert required.issubset(set(plugins)), sorted(required - set(plugins))
assert not (removed & set(plugins)), sorted(removed & set(plugins))
print('PASS plugins_preserved', sorted(required))
print('PASS hidden_helpers_removed', sorted(removed & set(plugins)))

# 2. Exact argv: GUI enabled, no -s, no --headless-rendering.
argv = g.gazebo_argv(verbosity=3, world='/w.sdf', gui_config='/c.config')
assert argv == ['gz', 'sim', '-v3', '-r', '--gui-config', '/c.config', '/w.sdf'], argv
assert '-s' not in argv and '--headless-rendering' not in argv
print('PASS gazebo_argv', argv)

# 3. Spec injection is opt-in and idempotent.
class Spec:
    def __init__(self, name, cmd):
        self.name = name
        self.cmd = list(cmd)

saved = os.environ.get(g.GUI_CONFIG_ENV)
try:
    spec = Spec('gazebo', ['gz', 'sim', '-v3', '-r', '/w.sdf'])
    g.inject_gui_config(spec)
    assert spec.cmd == ['gz', 'sim', '-v3', '-r', '/w.sdf'], spec.cmd
    os.environ[g.GUI_CONFIG_ENV] = str(CFG)
    g.inject_gui_config(spec)
    assert spec.cmd == ['gz', 'sim', '-v3', '-r', '--gui-config', str(CFG), '/w.sdf'], spec.cmd
    g.inject_gui_config(spec)
    assert spec.cmd.count('--gui-config') == 1
    other = Spec('other', ['echo', 'x'])
    g.inject_gui_config(other)
    assert other.cmd == ['echo', 'x']
    print('PASS injection_opt_in_idempotent_and_scoped')
finally:
    if saved is None:
        os.environ.pop(g.GUI_CONFIG_ENV, None)
    else:
        os.environ[g.GUI_CONFIG_ENV] = saved

# 4. Headless and GUI-config are mutually exclusive (fail closed).
saved_h = os.environ.get(g.HEADLESS_ENV)
saved_g = os.environ.get(g.GUI_CONFIG_ENV)
try:
    os.environ[g.HEADLESS_ENV] = '1'
    os.environ[g.GUI_CONFIG_ENV] = str(CFG)
    try:
        g.install()
    except RuntimeError as exc:
        assert 'mutually exclusive' in str(exc)
        print('PASS mutually_exclusive_fail_closed')
    else:
        raise AssertionError('conflicting modes were not rejected')
finally:
    for key, val in ((g.HEADLESS_ENV, saved_h), (g.GUI_CONFIG_ENV, saved_g)):
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val

# 5. Plugin libraries exist (preserved plugins only).
libs = [
    '/usr/lib/x86_64-linux-gnu/gz-gui-8/plugins/libMinimalScene.so',
    '/usr/lib/x86_64-linux-gnu/gz-gui-8/plugins/libImageDisplay.so',
    '/usr/lib/x86_64-linux-gnu/gz-gui-8/plugins/libInteractiveViewControl.so',
    '/usr/lib/x86_64-linux-gnu/gz-gui-8/plugins/libCameraTracking.so',
    '/usr/lib/x86_64-linux-gnu/gz-gui-8/plugins/libWorldControl.so',
    '/usr/lib/x86_64-linux-gnu/gz-gui-8/plugins/libWorldStats.so',
    '/usr/lib/x86_64-linux-gnu/gz-sim-8/plugins/gui/libGzSceneManager.so',
    '/usr/lib/x86_64-linux-gnu/gz-sim-8/plugins/gui/libEntityTree.so',
]
missing = [p for p in libs if not Path(p).exists()]
assert not missing, missing
print('PASS plugin_libraries_available', len(libs))

# 6. Physical MAVLink stays fail-closed.
import sim_command_bridge
assert sim_command_bridge.PHYSICAL_SAFETY == {
    'enabled': False, 'command_enable': False, 'dry_run': True}
print('PASS physical_mavlink_blocked')
print('ALL_GUI_CONFIG_OFFLINE_TESTS_PASS')
