"""Creator-specific plugins: every .py file directly in this folder is a menu entry (see README.md).

A plugin's own helper modules do NOT go here as extra files -- they would be picked up as menu items or warnings. Put them
in a sub-package named after the creator (creator_scripts/pize/, creator_scripts/bekscript/, ...) and import them with
`from creator_scripts.<creator> import <module>`.
"""
