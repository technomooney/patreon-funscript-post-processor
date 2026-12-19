"""Menu of creator-agnostic tools (the 't' option): generic utilities that work on any creator's folder, as
opposed to the creator-specific scripts ('n'). A tool is a module in scripts/generic_tools/ (see its __init__ for the
contract); it is independent of creator_scripts.

Usage: python scripts/tools_menu.py
"""
import os

import generic_tools


def _ask_dir(prompt: str) -> str | None:
    entered = input(prompt).strip().strip('"\'')
    base_path = os.path.abspath(entered)
    if not entered or not os.path.isdir(base_path):
        print(f'Directory not found: {base_path}')
        return None
    return base_path


def _undo_menu(tools: list[tuple[str, object]]) -> None:
    for i, (label, module) in enumerate(tools, start=1):
        print(f'  {i}) {label} [{generic_tools.script_id(module)}]')
    choice = input(f"Undo which tool's last run? (1-{len(tools)}): ").strip()
    if not (choice.isdigit() and 1 <= int(choice) <= len(tools)):
        print('Cancelled.')
        return
    module = tools[int(choice) - 1][1]
    base_path = _ask_dir('Folder it ran against: ')
    if base_path is None:
        return
    import undo_last_action
    undo_last_action.main(base_path, journal=generic_tools.script_id(module))


def main() -> None:
    tools = generic_tools.discover()
    print()
    print('========================================')
    print('  Tools (work on any creator)')
    print('========================================')
    print()
    if not tools:
        print('  No tools found.')
        return
    for i, (label, module) in enumerate(tools, start=1):
        print(f'  {i}) {label}')
        for line in (getattr(module, 'MENU_DESCRIPTION', '') or '').strip().splitlines():
            print(f'     {line}')
        print()
    print('  u) Undo a tool\'s last run')
    print('  q) Back to main menu')
    print()
    while True:
        choice = input(f'Choose (1-{len(tools)}, u=undo, q=back): ').strip().lower()
        if choice in ('q', ''):
            return
        if choice == 'u':
            _undo_menu(tools)
            return
        if choice.isdigit() and 1 <= int(choice) <= len(tools):
            break
        print('Invalid choice.')
    label, module = tools[int(choice) - 1]
    base_path = _ask_dir('Enter full directory path to process: ')
    if base_path is None:
        return
    print(f'\nRunning: {label}\n')
    generic_tools.run_tool(module, base_path)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\n\nCancelled.')
