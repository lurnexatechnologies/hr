from django import template

register = template.Library()

@register.simple_tag(takes_context=True)
def has_feature(context, feature_key):
    request = context.get('request')
    if request and hasattr(request, 'user'):
        from core.features import user_has_feature
        return user_has_feature(request.user, feature_key)
    return False
