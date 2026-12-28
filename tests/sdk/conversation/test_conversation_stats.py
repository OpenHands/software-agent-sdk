import tempfile
import uuid
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, ConversationStats, LLMRegistry, RegistryEvent
from openhands.sdk.io.local import LocalFileStore
from openhands.sdk.llm.utils.metrics import Metrics


# Test UUIDs
TEST_CONVERSATION_ID = uuid.UUID("12345678-1234-5678-9abc-123456789abc")
CONV_MERGE_A_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
CONV_MERGE_B_ID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


@pytest.fixture
def mock_file_store():
    """Create a mock file store for testing."""
    return LocalFileStore(root=tempfile.mkdtemp())


@pytest.fixture
def conversation_stats(mock_file_store):
    """Create a ConversationStats instance for testing."""
    return ConversationStats()


@pytest.fixture
def mock_llm_registry():
    """Create a mock LLM registry that properly simulates LLM registration."""
    registry = LLMRegistry()
    return registry


@pytest.fixture
def connected_registry_and_stats(mock_llm_registry, conversation_stats):
    """Connect the LLMRegistry and ConversationStats properly."""
    # Subscribe to LLM registry events to track metrics
    mock_llm_registry.subscribe(conversation_stats.register_llm)
    return mock_llm_registry, conversation_stats


def test_get_combined_metrics(conversation_stats):
    """Test that combined metrics are calculated correctly."""
    # Add multiple usage groups with metrics
    usage1 = "usage1"
    metrics1 = Metrics(model_name="gpt-4")
    metrics1.add_cost(0.05)
    metrics1.add_token_usage(
        prompt_tokens=100,
        completion_tokens=50,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=8000,
        response_id="resp1",
    )

    usage2 = "usage2"
    metrics2 = Metrics(model_name="gpt-3.5")
    metrics2.add_cost(0.02)
    metrics2.add_token_usage(
        prompt_tokens=200,
        completion_tokens=100,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=4000,
        response_id="resp2",
    )

    conversation_stats.usage_to_metrics[usage1] = metrics1
    conversation_stats.usage_to_metrics[usage2] = metrics2

    # Get combined metrics
    combined = conversation_stats.get_combined_metrics()

    # Verify combined metrics
    assert combined.accumulated_cost == 0.07  # 0.05 + 0.02
    assert combined.accumulated_token_usage.prompt_tokens == 300  # 100 + 200
    assert combined.accumulated_token_usage.completion_tokens == 150  # 50 + 100
    assert (
        combined.accumulated_token_usage.context_window == 8000
    )  # max of 8000 and 4000


def test_get_combined_metrics_attributes_single_model(
    conversation_stats,
):
    """Combined metrics carry the model name when all usages used one model.

    Regression for OHE-4216: sub-agent entries (task:*, delegate:*) are built
    by get_combined_metrics() and showed up as model_name "default" in
    dashboards even though every usage record carried the real model.
    """
    usage1 = "usage1"
    metrics1 = Metrics(model_name="anthropic/claude-sonnet-5-5")
    metrics1.add_cost(0.05)
    metrics1.add_token_usage(
        prompt_tokens=100,
        completion_tokens=50,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=8000,
        response_id="resp1",
    )
    conversation_stats.usage_to_metrics[usage1] = metrics1

    combined = conversation_stats.get_combined_metrics()

    assert combined.model_name == "anthropic/claude-sonnet-5-5"
    assert combined.accumulated_token_usage.model == "anthropic/claude-sonnet-5-5"
    assert combined.accumulated_cost == 0.05
    assert combined.accumulated_token_usage.prompt_tokens == 100
    # Detailed records keep their per-call model attribution
    assert combined.costs[0].model == "anthropic/claude-sonnet-5-5"
    assert combined.token_usages[0].model == "anthropic/claude-sonnet-5-5"


def test_get_combined_metrics_mixed_models_keep_default_fallback(
    conversation_stats,
):
    """Mixed or indeterminate usage keeps the "default" aggregate model.

    A condenser or nested sub-agent on another model must not cause the whole
    rolled-up entry to be attributed to one of the models.
    """
    metrics1 = Metrics(model_name="gpt-4o")
    metrics1.add_cost(0.05)
    metrics2 = Metrics(model_name="claude-sonnet-5-5")
    metrics2.add_cost(0.02)
    conversation_stats.usage_to_metrics["usage1"] = metrics1
    conversation_stats.usage_to_metrics["usage2"] = metrics2

    combined = conversation_stats.get_combined_metrics()

    assert combined.model_name == "default"
    assert combined.accumulated_cost == 0.07
    assert len(combined.costs) == 2


def test_get_combined_metrics_keeps_default_when_child_rollup_is_mixed(
    conversation_stats,
):
    """A parent's rollup stays "default" when a child entry is already a mixed
    rollup, instead of attributing the child's usage to the parent's model.
    """
    parent = Metrics(model_name="anthropic/claude-sonnet-5-5")
    parent.add_cost(0.05)
    child_mixed = Metrics(model_name="default")
    child_mixed.add_cost(0.02)
    conversation_stats.usage_to_metrics["main"] = parent
    conversation_stats.usage_to_metrics["task:task_00000001"] = child_mixed

    combined = conversation_stats.get_combined_metrics()

    assert combined.model_name == "default"
    assert combined.accumulated_cost == 0.07
    assert len(combined.costs) == 2


@pytest.mark.parametrize(
    "cost_models, usage_models, expected",
    [
        # The second call reported no tokens, or its model has no known price.
        (["gpt-4o", "gpt-4o-mini"], ["gpt-4o"], "default"),
        (["gpt-4o"], ["gpt-4o", "gpt-4o-mini"], "default"),
        # Another model served every call.
        (["gpt-4o-mini"], ["gpt-4o-mini"], "gpt-4o-mini"),
    ],
)
def test_get_combined_metrics_names_the_models_that_served_an_entry(
    conversation_stats, cost_models, usage_models, expected
):
    """After an LLM switch or a fallback, an entry named after its first LLM
    holds calls to other models.
    """
    metrics = Metrics(model_name="gpt-4o")
    for model in cost_models:
        metrics.add_cost(0.05, model_name=model)
    for model in usage_models:
        metrics.add_token_usage(100, 50, 0, 0, 8000, "resp", model_name=model)
    conversation_stats.usage_to_metrics["agent"] = metrics

    combined = conversation_stats.get_combined_metrics()

    assert combined.model_name == expected
    assert combined.accumulated_token_usage.model == expected


def test_get_combined_metrics_snapshot_preserves_model_attribution(
    conversation_stats,
):
    """Model attribution survives snapshot serialization (OHE-4216)."""
    metrics1 = Metrics(model_name="anthropic/claude-sonnet-5-5")
    metrics1.add_cost(0.05)
    metrics1.add_token_usage(
        prompt_tokens=100,
        completion_tokens=50,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=8000,
        response_id="resp1",
    )
    conversation_stats.usage_to_metrics["usage1"] = metrics1

    data = conversation_stats.model_dump(mode="json", context={"use_snapshot": True})[
        "usage_to_metrics"
    ]
    snapshot = data["usage1"]
    assert snapshot["model_name"] == "anthropic/claude-sonnet-5-5"

    combined = conversation_stats.get_combined_metrics()
    assert combined.get_snapshot().model_name == "anthropic/claude-sonnet-5-5"


def test_get_combined_metrics_all_default_keeps_default(conversation_stats):
    """When nothing identifies a model, the aggregate stays at "default"."""
    conversation_stats.usage_to_metrics["usage1"] = Metrics()
    conversation_stats.usage_to_metrics["usage2"] = Metrics()

    combined = conversation_stats.get_combined_metrics()

    assert combined.model_name == "default"


def test_get_metrics_for_usage(conversation_stats):
    """Test that metrics for a specific usage are retrieved correctly."""
    # Add a usage with metrics
    usage_id = "test-usage"
    metrics = Metrics(model_name="gpt-4")
    metrics.add_cost(0.05)
    conversation_stats.usage_to_metrics[usage_id] = metrics

    # Get metrics for the usage
    retrieved_metrics = conversation_stats.get_metrics_for_usage(usage_id)

    # Verify metrics
    assert retrieved_metrics.accumulated_cost == 0.05
    assert retrieved_metrics is metrics  # Should be the same object

    # Test getting metrics for non-existent usage
    # Use a specific exception message pattern instead of a blind Exception
    with pytest.raises(Exception, match="LLM usage does not exist"):
        conversation_stats.get_metrics_for_usage("non-existent-usage")


def test_register_llm_with_new_usage(conversation_stats):
    """Test registering a new LLM usage."""
    # Patch the LLM class to avoid actual API calls
    with patch("openhands.sdk.llm.llm.litellm_completion"):
        llm = LLM(
            usage_id="new-service",
            model="gpt-4o",
            api_key=SecretStr("test_key"),
            num_retries=2,
            retry_min_wait=1,
            retry_max_wait=2,
        )

        # Create a registry event for this usage
        usage_id = "new-service"
        event = RegistryEvent(llm=llm)

        # Register the LLM
        conversation_stats.register_llm(event)

        # Verify the usage was registered
        assert usage_id in conversation_stats.usage_to_metrics
        assert conversation_stats.usage_to_metrics[usage_id] is llm.metrics


def test_register_llm_with_restored_metrics(conversation_stats):
    """Test registering an LLM usage with restored metrics."""
    # Create restored metrics
    usage_id = "restored-service"
    restored_metrics = Metrics(model_name="gpt-4")
    restored_metrics.add_cost(0.1)
    conversation_stats.usage_to_metrics = {usage_id: restored_metrics}

    # Patch the LLM class to avoid actual API calls
    with patch("openhands.sdk.llm.llm.litellm_completion"):
        llm = LLM(
            usage_id=usage_id,
            model="gpt-4o",
            api_key=SecretStr("test_key"),
            num_retries=2,
            retry_min_wait=1,
            retry_max_wait=2,
        )

        # Create a registry event
        event = RegistryEvent(llm=llm)

        # Register the LLM
        conversation_stats.register_llm(event)

        # Verify the usage was registered with restored metrics
        assert usage_id in conversation_stats.usage_to_metrics
        assert conversation_stats.usage_to_metrics[usage_id] is llm.metrics
        assert llm.metrics is not None
        assert llm.metrics.accumulated_cost == 0.1  # Restored cost

        assert usage_id in conversation_stats._restored_usage_ids


def test_llm_registry_notifications(connected_registry_and_stats):
    """Test that LLM registry notifications update usage metrics."""
    mock_llm_registry, conversation_stats = connected_registry_and_stats

    # Create a new LLM through the registry
    usage_id = "test-usage"

    # Create LLM directly
    llm = LLM(
        usage_id=usage_id,
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Add LLM to registry (this should trigger the notification)
    mock_llm_registry.add(llm)

    # Verify the usage was registered in conversation stats
    assert usage_id in conversation_stats.usage_to_metrics
    assert conversation_stats.usage_to_metrics[usage_id] is llm.metrics

    # Add some metrics to the LLM
    assert llm.metrics is not None
    llm.metrics.add_cost(0.05)
    llm.metrics.add_token_usage(
        prompt_tokens=100,
        completion_tokens=50,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=8000,
        response_id="resp1",
    )

    # Verify the metrics are reflected in conversation stats
    assert conversation_stats.usage_to_metrics[usage_id].accumulated_cost == 0.05
    assert (
        conversation_stats.usage_to_metrics[
            usage_id
        ].accumulated_token_usage.prompt_tokens
        == 100
    )
    assert (
        conversation_stats.usage_to_metrics[
            usage_id
        ].accumulated_token_usage.completion_tokens
        == 50
    )

    # Get combined metrics and verify
    combined = conversation_stats.get_combined_metrics()
    assert combined.accumulated_cost == 0.05
    assert combined.accumulated_token_usage.prompt_tokens == 100
    assert combined.accumulated_token_usage.completion_tokens == 50


def test_multiple_llm_usages(connected_registry_and_stats):
    """Test tracking metrics for multiple LLM usages."""
    mock_llm_registry, conversation_stats = connected_registry_and_stats

    # Create multiple LLMs through the registry
    usage1 = "usage1"
    usage2 = "usage2"

    # Create LLMs directly
    llm1 = LLM(
        usage_id=usage1,
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    llm2 = LLM(
        usage_id=usage2,
        model="gpt-3.5-turbo",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Add LLMs to registry (this should trigger notifications)
    mock_llm_registry.add(llm1)
    mock_llm_registry.add(llm2)

    # Add different metrics to each LLM
    assert llm1.metrics is not None
    llm1.metrics.add_cost(0.05)
    llm1.metrics.add_token_usage(
        prompt_tokens=100,
        completion_tokens=50,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=8000,
        response_id="resp1",
    )

    assert llm2.metrics is not None
    llm2.metrics.add_cost(0.02)
    llm2.metrics.add_token_usage(
        prompt_tokens=200,
        completion_tokens=100,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=4000,
        response_id="resp2",
    )

    # Verify usages were registered in conversation stats
    assert usage1 in conversation_stats.usage_to_metrics
    assert usage2 in conversation_stats.usage_to_metrics
    assert usage2 in conversation_stats.usage_to_metrics

    # Verify individual metrics
    assert conversation_stats.usage_to_metrics[usage1].accumulated_cost == 0.05
    assert conversation_stats.usage_to_metrics[usage2].accumulated_cost == 0.02

    # Get combined metrics and verify
    combined = conversation_stats.get_combined_metrics()
    assert combined.accumulated_cost == 0.07  # 0.05 + 0.02
    assert combined.accumulated_token_usage.prompt_tokens == 300  # 100 + 200
    assert combined.accumulated_token_usage.completion_tokens == 150  # 50 + 100
    assert (
        combined.accumulated_token_usage.context_window == 8000
    )  # max of 8000 and 4000


def test_register_llm_with_multiple_restored_usage_ids(conversation_stats):
    """
    Test that reproduces the bug where del self.restored_metrics
    deletes entire dict instead of specific usage.
    """

    # Create restored metrics for multiple usages
    usage_id_1 = "usage-1"
    usage_id_2 = "usage-2"

    restored_metrics_1 = Metrics(model_name="gpt-4")
    restored_metrics_1.add_cost(0.1)

    restored_metrics_2 = Metrics(model_name="gpt-3.5")
    restored_metrics_2.add_cost(0.05)

    # Set up restored metrics for both usages
    conversation_stats.usage_to_metrics = {
        usage_id_1: restored_metrics_1,
        usage_id_2: restored_metrics_2,
    }

    # Patch the LLM class to avoid actual API calls
    with patch("openhands.sdk.llm.llm.litellm_completion"):
        # Register first LLM
        llm_1 = LLM(
            usage_id=usage_id_1,
            model="gpt-4o",
            api_key=SecretStr("test_key"),
            num_retries=2,
            retry_min_wait=1,
            retry_max_wait=2,
        )
        event_1 = RegistryEvent(llm=llm_1)
        conversation_stats.register_llm(event_1)

        # Verify first usage was registered with restored metrics
        assert usage_id_1 in conversation_stats.usage_to_metrics
        assert llm_1.metrics is not None
        assert llm_1.metrics.accumulated_cost == 0.1

        # After registering first usage,
        # restored_metrics should still not contain usage_id_2
        assert usage_id_2 not in conversation_stats._restored_usage_ids

        # Register second LLM - this should also work with restored metrics
        llm_2 = LLM(
            usage_id=usage_id_2,
            model="gpt-3.5-turbo",
            api_key=SecretStr("test_key"),
            num_retries=2,
            retry_min_wait=1,
            retry_max_wait=2,
        )
        event_2 = RegistryEvent(llm=llm_2)
        conversation_stats.register_llm(event_2)

        # Verify second usage was registered with restored metrics
        assert usage_id_2 in conversation_stats.usage_to_metrics
        assert llm_2.metrics is not None
        assert llm_2.metrics.accumulated_cost == 0.05

        # After both usages are marked restored
        assert usage_id_2 in conversation_stats._restored_usage_ids
        assert len(conversation_stats._restored_usage_ids) == 2
