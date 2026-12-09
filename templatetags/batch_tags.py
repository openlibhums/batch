from django import template

register = template.Library()


@register.filter
def action_label(item, applied=False):
    """An article's badge in the preview: what will happen, or what
    happened once the file has been applied."""
    return item.action_label(applied=bool(applied))
