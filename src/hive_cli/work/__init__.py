"""Layer 2: `hive work` domain: workflow models, lookup, validation, templates.

Pure: reads workflow files and renders templates, never spawns or touches the
network. The runner, stores and forges live in `services/` (layer 3).
"""
