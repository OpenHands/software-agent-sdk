from collections.abc import Sequence
from logging import getLogger

from openhands.sdk.context.view.manipulation_indices import ManipulationIndices
from openhands.sdk.context.view.observation_disposition import (
    get_observation_dispositions,
)
from openhands.sdk.context.view.properties.base import ViewPropertyBase
from openhands.sdk.event import Event, EventID, LLMConvertibleEvent


logger = getLogger(__name__)


class ObservationUniquenessProperty(ViewPropertyBase):
    """Keep the first outcome for each native action."""

    def enforce(
        self,
        current_view_events: list[LLMConvertibleEvent],
        all_events: Sequence[Event],
    ) -> set[EventID]:
        current_ids = {event.id for event in current_view_events}
        return {
            event_id
            for disposition in get_observation_dispositions(all_events)
            for event_id in disposition.out_of_view_event_ids
            if event_id in current_ids
        }

    def manipulation_indices(
        self,
        current_view_events: list[LLMConvertibleEvent],
    ) -> ManipulationIndices:
        for disposition in get_observation_dispositions(current_view_events):
            if disposition.out_of_view_event_ids:
                logger.warning(
                    "Duplicate observation-like event for tool_call_id=%s",
                    disposition.tool_call_id,
                )
        return ManipulationIndices.complete(current_view_events)
