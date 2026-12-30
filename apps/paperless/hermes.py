"""Run in Paperless's Django shell. Only manage Hermes' direct document reads."""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from documents.models import Document, Tag
from documents.tasks import index_document
from guardian.models import UserObjectPermission

with transaction.atomic():
    users = get_user_model().objects
    reader = users.get(username='hermes', is_active=True, is_superuser=False)
    owner = users.get(username='bschafer')
    permission = Permission.objects.get(content_type__app_label='documents', codename='view_document')
    grants = UserObjectPermission.objects.filter(user=reader, permission=permission)
    current = set(grants.values_list('object_pk', flat=True))
    private = Tag.objects.filter(owner=owner, name__iexact='Private')
    wanted = set()
    if private.count() == 1 and reader.has_perm('documents.view_tag', private.get()):
        docs = Document.objects.filter(owner=owner).exclude(tags__in=private)
        wanted = {str(pk) for pk in docs.values_list('pk', flat=True)}
    grants.filter(object_pk__in=current - wanted).delete()
    UserObjectPermission.objects.bulk_create([
        UserObjectPermission(user=reader, permission=permission, content_type_id=permission.content_type_id, object_pk=pk)
        for pk in wanted - current
    ], ignore_conflicts=True)
print(f'Granted {len(wanted - current)}, revoked {len(current - wanted)}')

# The full-text index stores viewer IDs. Only the web worker has its volume.
for pk in current ^ wanted:
    index_document.delay(int(pk))
