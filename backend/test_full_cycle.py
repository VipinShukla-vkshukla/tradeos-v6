"""Test full coordinator cycle with all intelligence enabled."""
import sys
sys.path.insert(0, '.')

from swing.brain.engine_coordinator import run_coordinator_cycle, load_intelligence

print('Testing full coordinator cycle with all intelligence enabled...')
result = run_coordinator_cycle()
print('Status:', result.get('status'))
print('Applied:', result.get('applied'))
print('Rejected:', result.get('rejected'))
print('Deferred:', result.get('deferred'))
print('Agent results:', list(result.get('agent_results', {}).keys()))

# Check intelligence was updated
intel = load_intelligence()
print('\nEngines in intelligence:', len(intel.get('engines', {})))
for eng, data in list(intel.get('engines', {}).items())[:3]:
    print('  {}: lifecycle={}, regime_weights={}'.format(
        eng, data.get('lifecycle'), len(data.get('regime_weights', {}))))
