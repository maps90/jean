"""Keeps the agent away from jean's own credentials.

jean holds the Slack, database and MCP credentials; the agent runs commands written
by a model that reads untrusted text. Matching "dangerous" commands cannot separate
the two (`python3 -c` spells anything), so the kernel does: see launch.py.
"""
