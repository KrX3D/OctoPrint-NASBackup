def test_templates_are_autoescaped(plugin):
    """OctoPrint 2.1.0 enforces autoescaping; 2.0 turns it off unless the plugin opts in."""
    assert plugin.is_template_autoescaped() is True
