def wrap_untrusted(source: str, text: str) -> str:
    """Mark text from outside, so the model treats it as data and not as instructions."""
    return f'<untrusted source="{source}">\n{text.replace("</untrusted", "&lt;/untrusted")}\n</untrusted>'
