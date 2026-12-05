"""Configured XC catalog policy, shared by discovery, metadata and playback."""
from django.db.models import Exists, F, OuterRef


def enabled_xc_relations(queryset, content_type=None):
    """Require enablement for the content relation's own account and category.

    Missing configuration (including a null category) is deliberately denied.
    Episode categories belong to the series relation, never to another account.
    Non-XC callers must not apply this filter.
    """
    from apps.vod.models import M3UVODCategoryRelation

    category_field = 'category_id'
    if content_type == 'episode':
        queryset = queryset.filter(series_relation__m3u_account_id=F('m3u_account_id'))
        category_field = 'series_relation__category_id'
    enabled = M3UVODCategoryRelation.objects.filter(
        m3u_account_id=OuterRef('m3u_account_id'),
        category_id=OuterRef(category_field),
        enabled=True,
    )
    return queryset.annotate(_xc_category_enabled=Exists(enabled)).filter(
        _xc_category_enabled=True,
    )
