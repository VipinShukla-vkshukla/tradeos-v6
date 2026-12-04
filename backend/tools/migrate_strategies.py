"""
TradeOS v7 — Strategy Config Migration Script
==============================================
Automates migration of strategy files from cfg_* calls to engine_params.get_param().

Usage:
    python migrate_strategies.py --dry-run    # Preview changes
    python migrate_strategies.py --apply      # Apply changes
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# ═══════════════════════════════════════════════════════════════════════════════
# ENGINE MAPPING
# ═══════════════════════════════════════════════════════════════════════════════

STRATEGY_TO_ENGINE = {
    "orb": "ORB",
    "gap_and_go": "GAP_AND_GO",
    "gap_down_bounce": "GAP_DOWN_BOUNCE",
    "sdn": "SDN",
    "vwap_reclaim": "VWR",
    "squeeze": "SQUEEZE",
    "pullback": "PULLBACK",
    "prev_day_levels": "PREV_DAY_LEVELS",
    "ignition": "IGNITION",
    "range_fade": "RANGE_FADE",
    "short_distribution": "SHORT_DISTRIBUTION",
}

# ════════════════════════════════════════════════════════════════════════════════
# MIGRATION PATTERNS
# ═══════════════════════════════════════════════════════════════════════════════

# Pattern: cfg_float("param_name", default) -> get_param("ENGINE", "param_name", default)
CFG_FLOAT_PATTERN = re.compile(
    r'cfg_float\("([^"]+)",\s*([^)]+)\)'
)

# Pattern: cfg_int("param_name", default) -> get_param("ENGINE", "param_name", default)
CFG_INT_PATTERN = re.compile(
    r'cfg_int\("([^"]+)",\s*([^)]+)\)'
)

# Pattern: cfg_bool("param_name", default) -> get_param("ENGINE", "param_name", default)
CFG_BOOL_PATTERN = re.compile(
    r'cfg_bool\("([^"]+)",\s*([^)]+)\)'
)

# ═══════════════════════════════════════════════════════════════════════════════
# MIGRATION LOGIC
# ══════════════════════════════════════════════════════════════════════════════

def get_engine_for_file(file_path: Path) -> str:
    """Determine engine name from file path."""
    stem = file_path.stem.lower()
    return STRATEGY_TO_ENGINE.get(stem, "UNKNOWN")


def migrate_file(content: str, engine: str) -> tuple[str, list[str]]:
    """
    Migrate a single file's content.
    Returns (new_content, list_of_changes).
    """
    changes = []
    new_content = content
    
    # Add import if not present
    if 'from swing.signals.engine_params import get_param' not in new_content:
        # Find the config import line
        config_import_match = re.search(r'from config import (cfg_bool,?\s*cfg_float,?\s*cfg_int)', new_content)
        if config_import_match:
            # Replace config import with both imports
            old_import = config_import_match.group(0)
            new_import = f'{old_import}\nfrom swing.signals.engine_params import get_param'
            new_content = new_content.replace(old_import, new_import)
            changes.append(f"Added import: from swing.signals.engine_params import get_param")
    
    # Replace cfg_float calls
    def replace_cfg_float(match):
        param = match.group(1)
        default = match.group(2)
        return f'get_param("{engine}", "{param}", {default})'
    
    new_content = CFG_FLOAT_PATTERN.sub(replace_cfg_float, new_content)
    
    def replace_cfg_int(match):
        param = match.group(1)
        default = match.group(2)
        return f'get_param("{engine}", "{param}", {default})'
    
    new_content = CFG_INT_PATTERN.sub(replace_cfg_int, new_content)
    
    def replace_cfg_bool(match):
        param = match.group(1)
        default = match.group(2)
        return f'get_param("{engine}", "{param}", {default})'
    
    new_content = CFG_BOOL_PATTERN.sub(replace_cfg_bool, new_content)
    
    # Count changes (approximate)
    cfg_float_count = len(CFG_FLOAT_PATTERN.findall(content))
    cfg_int_count = len(CFG_INT_PATTERN.findall(content))
    cfg_bool_count = len(CFG_BOOL_PATTERN.findall(content))
    
    if cfg_float_count > 0:
        changes.append(f"Replaced {cfg_float_count} cfg_float calls")
    if cfg_int_count > 0:
        changes.append(f"Replaced {cfg_int_count} cfg_int calls")
    if cfg_bool_count > 0:
        changes.append(f"Replaced {cfg_bool_count} cfg_bool calls")
    
    return new_content, changes


def migrate_strategies(dry_run: bool = True) -> dict:
    """Migrate all strategy files."""
    strategies_dir = Path(__file__).parent.parent / "intraday" / "strategies"
    strategy_files = list(strategies_dir.glob("*.py"))
    
    results = {}
    
    for file_path in strategy_files:
        if file_path.name in ("__init__.py", "base.py", "registry.py"):
            continue
        
        engine = get_engine_for_file(file_path)
        if engine == "UNKNOWN":
            continue
        
        content = file_path.read_text()
        new_content, changes = migrate_file(content, engine)
        
        results[file_path.name] = {
            "engine": engine,
            "changes": changes,
            "modified": new_content != content,
        }
        
        if not dry_run and new_content != content:
            file_path.write_text(new_content)
    
    return results


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Migrate strategy configs to engine_params")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without applying")
    parser.add_argument("--apply", action="store_true", help="Apply changes")
    args = parser.parse_args()
    
    if not args.dry_run and not args.apply:
        parser.error("Must specify --dry-run or --apply")
    
    dry_run = args.dry_run
    results = migrate_strategies(dry_run=dry_run)
    
    print("Migration Results:")
    print("=" * 60)
    total_changes = 0
    for file_name, result in results.items():
        if result["changes"]:
            print(f"\n{file_name} (Engine: {result['engine']})")
            for change in result['changes']:
                print(f"  - {change}")
            total_changes += 1
    
    print(f"\nTotal files modified: {total_changes}")
    if dry_run:
        print("\nDRY RUN - no changes applied. Use --apply to apply changes.")


if __name__ == "__main__":
    main()
