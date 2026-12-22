# Contributor safety

Run the tests with Python 3.11 or newer and Node on PATH. Use
`python tools/sandbox_server.py --port 8088` for local UI work.
The sandbox uses synthetic devices and a temporary database.

Never launch the real service or connect to a fleet from this checkout.
Keep real configurations, schedules, endpoint snapshots, exports, tokens and
logs outside version control. Use the fixtures in examples for demonstrations.
Review any live plan with the operator before applying it. Wait for asynchronous
jobs to finish and report failures. See docs/agent_mcp.md for the interface.
