"""Optional AMO (Autonomous Multi-agent Oversight) integration.

# Layer: Persistent (optional, requires minimal-oversight)

From a governed source checkout, install the AMO extra with `python -m pip install '.[amo]'`.
"""

try:
    from governed_agents._amo.dynamic_vt import DynamicVTHandler

    __all__ = ["DynamicVTHandler"]
except ImportError:
    __all__ = []
