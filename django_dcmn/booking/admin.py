"""Read only: an appointment is changed in the panel or in Square, never here."""

from django.contrib import admin

from billing.admin import may_administer

from .models import Appointment, Notice


class ReadOnly:
    def has_module_permission(self, request):
        return may_administer(request.user)

    def has_view_permission(self, request, obj=None):
        return may_administer(request.user)

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class NoticeInline(ReadOnly, admin.TabularInline):
    model = Notice
    extra = 0
    fields = ('audience', 'event', 'sequence', 'state', 'attempts', 'error_code', 'sent_at')
    readonly_fields = fields


@admin.register(Appointment)
class AppointmentAdmin(ReadOnly, admin.ModelAdmin):
    list_display = ('ref', 'start_at', 'service_name', 'team_name', 'kind', 'stage', 'square_status', 'made_by',
                    'source')
    list_filter = ('stage', 'square_status', 'kind', 'source')
    search_fields = ('ref', 'square_booking_id', 'account__record_id')
    date_hierarchy = 'start_at'
    exclude = ('body', 'change', 'nonce')
    inlines = [NoticeInline]
