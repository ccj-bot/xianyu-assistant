"""Intentional task control signals shared by orchestration and step handlers."""


class WorkflowStopRequested(Exception):
    """An intentional stop must escape ordinary request failure handling."""
