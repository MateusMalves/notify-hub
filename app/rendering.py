from __future__ import annotations

import string


class TemplateSyntaxError(ValueError):
    """Raised when a template has malformed placeholders."""


def extract_variables(template: str) -> list[str]:
    """Return placeholder names in order of first appearance.

    ``{{`` / ``}}`` are escaped braces (literal), not placeholders.
    Raises TemplateSyntaxError on unbalanced braces.
    """
    formatter = string.Formatter()
    names: list[str] = []
    try:
        parsed = list(formatter.parse(template))
    except ValueError as exc:
        raise TemplateSyntaxError(str(exc)) from exc
    for _literal, field_name, spec, conv in parsed:
        if field_name is None:
            continue
        # Only bare names are supported: {name}. Reject conversions
        # ({name!r}), format specs ({name:>20}) and nested specs.
        if conv is not None or spec:
            raise TemplateSyntaxError(
                f"unsupported placeholder {{{field_name}}}: conversions "
                "and format specs are not allowed, only {name}"
            )
        # Reject {a.b}, {a[0]}, {}.
        if not field_name.isidentifier():
            raise TemplateSyntaxError(
                f"unsupported placeholder {{{field_name}}}: "
                "only bare names like {name} are allowed"
            )
        if field_name not in names:
            names.append(field_name)
    return names


def render(template: str, variables: dict[str, object]) -> str:
    """Render with format_map; caller must validate required vars first."""
    return template.format_map(variables)
