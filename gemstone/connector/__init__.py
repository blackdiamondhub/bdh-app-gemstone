"""Gemstone's connector: the only code that talks to Gemstone Lights.

The hub calls :func:`execute` for each command attempt (``write.py``; the
vendor writes are in ``apply``, ``vendor_config`` and ``library``, all through
``send.write``); the worker proposes and reports controllers and runs the
automations a hub command armed. It runs without Django; ``bdh_sdk.lint``
checks that nothing here imports Django or the rest of the app, and that the
rest of the app reaches it only through ``connector/reads.py``.

Nothing is imported here at module level, so ``plugin.py`` can read
``connector.contract`` without loading the Gemstone client.
"""

__all__ = ["execute"]


def execute(appliance, cmd):
    """The runtime's entry point for one command attempt (seam S4)."""
    from .write import execute as run

    return run(appliance, cmd)
