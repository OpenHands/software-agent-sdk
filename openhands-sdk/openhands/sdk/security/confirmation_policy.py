from abc import ABC, abstractmethod

from pydantic import Field, field_validator

from openhands.sdk.security.risk import SecurityRisk
from openhands.sdk.utils.models import DiscriminatedUnionMixin


class ConfirmationPolicyBase(DiscriminatedUnionMixin, ABC):
    @abstractmethod
    def should_confirm(self, risk: SecurityRisk = SecurityRisk.UNKNOWN) -> bool:
        """Determine if an action with the given risk level requires confirmation.

        This method defines the core logic for determining whether user confirmation
        is required before executing an action based on its security risk level.

        Args:
            risk: The security risk level of the action to be evaluated.
                 Defaults to SecurityRisk.UNKNOWN if not specified.

        Returns:
            True if the action requires user confirmation before execution,
            False if the action can proceed without confirmation.
        """


class AlwaysConfirm(ConfirmationPolicyBase):
    def should_confirm(
        self,
        risk: SecurityRisk = SecurityRisk.UNKNOWN,  # noqa: ARG002
    ) -> bool:
        return True


class NeverConfirm(ConfirmationPolicyBase):
    def should_confirm(
        self,
        risk: SecurityRisk = SecurityRisk.UNKNOWN,  # noqa: ARG002
    ) -> bool:
        return False


class ConfirmRisky(ConfirmationPolicyBase):
    threshold: SecurityRisk = SecurityRisk.HIGH
    confirm_unknown: bool = True

    @field_validator("threshold")
    def validate_threshold(cls, v: SecurityRisk) -> SecurityRisk:
        if v == SecurityRisk.UNKNOWN:
            raise ValueError("Threshold cannot be UNKNOWN")
        return v

    def should_confirm(self, risk: SecurityRisk = SecurityRisk.UNKNOWN) -> bool:
        if risk == SecurityRisk.UNKNOWN:
            return self.confirm_unknown

        # This comparison is reflexive by default, so if the threshold is HIGH we will
        # still require confirmation for HIGH risk actions. And since the threshold is
        # guaranteed to never be UNKNOWN (by the validator), we're guaranteed to get a
        # boolean here.
        return risk.is_riskier(self.threshold)


class ExplicitConfirm(ConfirmationPolicyBase):
    """Opt-in explicit confirmation mode wrapping another policy.

    ``policy`` decides which new tool-call batches pause. A paused batch then
    runs only after an approval bound to its confirmation request
    (``decide_confirmation``); calling ``run()`` again is not an approval.
    Once a conversation uses this policy, its confirmation policy and
    security analyzer can no longer be changed. SDK versions that predate
    this policy fail to load a conversation that uses it.

    A sub-agent task started without its own permission mode inherits this
    policy unchanged. Nothing lets a person approve a sub-agent's batch, so
    when one pauses for approval the task fails with an error instead of
    waiting forever, and the paused calls are not run; batches the wrapped
    policy lets through still run.
    """

    policy: ConfirmationPolicyBase = Field(default_factory=AlwaysConfirm)

    @field_validator("policy")
    def validate_policy(cls, v: ConfirmationPolicyBase) -> ConfirmationPolicyBase:
        if isinstance(v, ExplicitConfirm):
            raise ValueError("ExplicitConfirm cannot wrap ExplicitConfirm")
        return v

    def should_confirm(self, risk: SecurityRisk = SecurityRisk.UNKNOWN) -> bool:
        return self.policy.should_confirm(risk)
