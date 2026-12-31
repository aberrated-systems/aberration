"""Make local trial fixtures available to the contract suites."""

from tests.support.agent_trial import completed_trial, launcher, shadow_pair

__all__ = ["completed_trial", "launcher", "shadow_pair"]
