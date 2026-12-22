"""DL Sentinel's monitoring, scheduling, reporting, and fleet-service package.

``dl_sentinel.py`` is the stable launcher; :mod:`sentinel.app` builds the
headless Flask/Waitress service. The package owns codec polling, schedule
materialization, call orchestration, Pexip integration, reports, in-app alerts,
maintenance, and the typed agent/MCP service boundary. See
``docs/developer_guide.md`` for the current module map and threading model.
"""

__version__ = "2.17.3"
