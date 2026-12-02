from sim_command_bridge import PHYSICAL_SAFETY as p
print(p)
assert p == {'enabled': False, 'command_enable': False, 'dry_run': True}
print('PHYSICAL_BLOCKED')
