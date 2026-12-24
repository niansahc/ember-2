"""
Tests for what the grounding lookup reads from a turn (ADR-019): the intent
class it logs and the content of retrieved items.
"""


def test_classify_query_provides_intent_class():
    """Verify classify_query returns a policy with a name (intent class)."""
    from src.context.policies import classify_query

    policy = classify_query("What do you know about me?")
    assert hasattr(policy, "name")
    assert isinstance(policy.name, str)


def test_context_packet_has_memory_items_with_content():
    """Verify memory items have content attribute for retrieved_context extraction."""
    from src.context.models import ContextItem

    item = ContextItem(
        id="test",
        content="some vault content",
        source="test",
        item_type="conversation",
    )
    assert hasattr(item, "content")
    assert item.content == "some vault content"
