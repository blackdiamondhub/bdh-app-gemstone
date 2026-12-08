from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="gemstone_index"),
    path("settings/", views.settings_page, name="gemstone_settings"),
    path("api/state/", views.state, name="gemstone_state"),
    path("api/library/", views.library, name="gemstone_library"),
    path("api/ours/", views.ours, name="gemstone_ours"),
    path("api/autopilot/", views.autopilot_api, name="gemstone_autopilot_api"),
    path("api/plan/", views.plan, name="gemstone_plan"),
    path("api/command/", views.command, name="gemstone_command"),
    path("api/command/<str:command_id>/", views.command_status, name="gemstone_command_status"),
    path("api/activity/", views.activity, name="gemstone_activity"),
    path("api/design/", views.design, name="gemstone_design"),
    path("api/design/delete/", views.design_delete, name="gemstone_design_delete"),
    path("api/design/restore/", views.design_restore, name="gemstone_design_restore"),
    path("api/fav/", views.fav, name="gemstone_fav"),
    path("api/folders/", views.folders, name="gemstone_folders"),
    path("api/layout/<str:cid>/", views.layout_view, name="gemstone_layout"),
    path("api/photo/<str:cid>/", views.photo_upload, name="gemstone_photo_upload"),
    path("photo/<str:cid>.jpg", views.photo, name="gemstone_photo"),
]
