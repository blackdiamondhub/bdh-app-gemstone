from bdh_sdk import PluginSpec, Setting, SettingsPage, Tile
from bdh_sdk.plugins import LIFECYCLE_ALWAYS, NETWORK_OUTBOUND, SECRET, STR

from .connector.contract import GEMSTONE_LIGHTS

spec = PluginSpec(
    id="gemstone",
    app="gemstone",
    urls="gemstone.urls",
    tiles=(
        Tile("Gemstone", "gemstone_index", "gemstone/hub/icon.svg", section="lodge",
             subtitle="Gemstone patterns, colours and designs", order=40),
    ),
    status="gemstone.homepage.status",
    settings=(
        Setting("gemstone_email", "Gemstone email", type=STR, default="",
                help="The email you sign in to the Gemstone Lights app with."),
        Setting("gemstone_password", "Gemstone password", type=SECRET),
    ),
    settings_pages=(
        SettingsPage("Photos & light paths", "gemstone_settings", icon="fas fa-lightbulb",
                     subtitle="A photo of each controller's lights and where they run"),
    ),
    # The assistant says what the lights are doing. Changing them is a hub command, which
    # voice can't send yet, so set_lights points to the tile.
    tools="gemstone.assistant.tools",
    run_tool="gemstone.assistant.run_tool",
    # The connector half: the hub sends commands to gemstone.connector.write.execute; the worker
    # proposes each controller, and only connected ones are reported or written to.
    connector="gemstone.connector.write",
    appliance_types=("lights/1", "gemstone.lights/1"),
    extensions=(GEMSTONE_LIGHTS,),
    sources=("self",),
    permissions=("appliances.register", "appliances.report"),
    api_version=2,
    # The Gemstone cloud.
    network=NETWORK_OUTBOUND,
    # The connector reports and executes; "keep on until" turns the lights off at a set
    # minute, "lights off tonight" keeps them off till morning, and guest designs are
    # cleaned up daily, so the worker has to keep running.
    lifecycle=LIFECYCLE_ALWAYS,
    # Measured: ~52 MB idle, pycognito/boto3 add ~55 MB once signed in to
    # Gemstone, and stylizing an uploaded photo peaks ~40 MB more.
    memory_mb=160,
)
