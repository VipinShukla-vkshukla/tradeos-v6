from swing.brain.engine_coordinator import run_coordinator_cycle
result = run_coordinator_cycle(run_optimization=True)
print(f"Applied: {result.get('applied', 0)}, Rejected: {result.get('rejected', 0)}")