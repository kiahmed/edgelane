"""Platform listeners (spec §18.2). One shared listener per platform, never per source.

Every listener has the same surface (``base.Listener``): ``set_targets``,
``run(emit)`` (forever, reconnects/backs off on its own, returns only when
cancelled), and ``health()``.
"""
