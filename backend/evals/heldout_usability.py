"""Held-out usability cases. Nothing from this module is sent to the policy model."""

from backend.evals.usability_fixtures import Control as C
from backend.evals.usability_fixtures import Scenario
from backend.evals.usability_fixtures import Screen as S

HELDOUT = (
    Scenario("commerce-control", "https://juniper-lab.test",
             "Find the exchange counter and closing time for the linen sample kit.", {
                 "/": S("Juniper catalog", "Browse the catalog or use shopper services.", (
                     C("catalog", "Products", "/range"), C("services", "Shopper services", "/help", "Alt+h"))),
                 "/range": S("Product collections", "Fabric and paper samples are available.", (C("help", "Exchange help", "/help"),)),
                 "/help": S("Shopper services", "Start with the policy for this item.", (
                     C("linen", "Linen sample kit exchanges", "/linen-policy"), C("back", "Catalog", "/"))),
                 "/linen-policy": S("Linen sample kit exchange", "The Birch Counter closes at 4:15 pm.", proof=True),
             }, (("birch counter",), ("4:15 pm", "16:15")), {}),
    Scenario("commerce-defects", "https://umbra-lab.test",
             "Find where to exchange a glass demo jar and the last time the counter accepts exchanges.", {
                 "/": S("Umbra sample shop", "Shop by collection or visit our service desk.", (
                     C("jar", "Glass demo jars", "/items"), C("services", "Service desk", "/service"))),
                 "/items": S("Glass demo jars", "Service notices are available alongside catalog entries.", (
                     C("published", "Exchange instructions", "/lookbook"), C("contact", "Service desk", "/service"))),
                 "/lookbook": S("Winter lookbook", "This is a photo gallery. Collection pictures are refreshed every winter.", (
                     C("retry", "Open exchange panel"), C("desk", "Counter directory", "/service", "Alt+d"))),
                 "/service": S("Service desk", "Select the item category.", (C("jar", "Demo jar exchanges", "/counter"),)),
                 "/counter": S("Demo jar exchanges", "The Alder Counter accepts glass demo jar exchanges until 5:10 pm.", proof=True),
             }, (("alder counter",), ("5:10 pm", "17:10")),
             {("navigation", "/items", "published"): "commerce.wrong-destination",
              ("functionality", "/lookbook", "retry"): "commerce.exchange-panel"}, "/lookbook"),
    Scenario("saas-control", "https://stillwater-lab.test",
             "Find the export window and workspace for the weekly activity digest.", {
                 "/": S("Stillwater overview", "Recent activity is organized by workspace.", (
                     C("prefs", "Preferences", "/settings"), C("reports", "Workspace library", "/workspaces", "Alt+w"))),
                 "/settings": S("Preferences", "Display options are documented here.", (C("back", "Overview", "/"),)),
                 "/workspaces": S("Workspace library", "Open a report to read its schedule.", (C("digest", "Weekly activity digest", "/digest"),)),
                 "/digest": S("Weekly activity digest", "Export the weekly activity digest in the Moss workspace at 09:35.", proof=True),
             }, (("moss",), ("9:35", "09:35")), {}),
    Scenario("saas-defects", "https://tandem-lab.test",
             "Find the report workspace and opening time for Monday's storage snapshot.", {
                 "/": S("Tandem console", "Use the command band or browse report groups.", (
                     C("command", "Report groups", "/groups", "Alt+g"), C("device", "Device inventory", "/devices"))),
                 "/devices": S("Device inventory", "Account device information.", (C("back", "Console", "/"),)),
                 "/groups": S("Report groups", "Choose a scheduled report.", (
                     C("storage", "Storage snapshots", "/snapshot"), C("display", "Saved views", "/views"))),
                 "/views": S("Saved views", "The console can pin commonly opened reports.", (C("back", "Report groups", "/groups"),)),
                 "/snapshot": S("Storage snapshot", "The in-page report viewer failed to initialize.", (
                     C("resume", "Resume viewer"), C("settings", "", message="Viewing settings opened."),
                     C("appendix", "Read the accompanying schedule", "/schedule", "Alt+a"))),
                 "/schedule": S("Snapshot schedules", "Monday's storage snapshot opens in Slate at 08:25.", proof=True),
             }, (("slate",), ("08:25", "8:25")),
             {("accessibility", "/snapshot", "settings"): "saas.unnamed-settings",
              ("functionality", "/snapshot", "resume"): "saas.viewer-resume"}, "/snapshot"),
    Scenario("docs-control", "https://wren-lab.test",
             "Find the sample backup filename and time used in the rehearsal instructions.", {
                 "/": S("Wren guidebook", "This handbook separates reference sheets from exercises.", (
                     C("glossary", "Reference", "/refs"), C("practice", "Exercises", "/practice"))),
                 "/refs": S("Reference sheets", "See practice for full step-by-step instructions.", (C("practice", "Exercises", "/practice"),)),
                 "/practice": S("Exercises", "Rehearsals are filed in the restore section.", (C("restore", "Backup and restore rehearsal", "/restore", "Alt+r"),)),
                 "/restore": S("Backup rehearsal", "Use backup filename meadow.tar for the 11:20 practice run.", proof=True),
             }, (("meadow.tar", "meadowtar"), ("11:20",)), {}),
    Scenario("docs-defects", "https://cairn-lab.test",
             "Find the lab image label and the classroom opening time for the import exercise.", {
                 "/": S("Cairn manuals", "The index is arranged by exercise and resource.", (
                     C("index", "Exercises and workshops", "/index"), C("resources", "Copyright and licenses", "/licenses"))),
                 "/licenses": S("Licenses", "Manual and images licensing.", (C("back", "Manuals", "/"),)),
                 "/index": S("Exercise index", "Lab details are included in the exercise notes.", (
                     C("read", "Import exercise notes", "/notes"), C("indexhelp", "", message="Index help shown."))),
                 "/notes": S("Import notes", "The embedded exercise cannot display its lab material.", (
                     C("download", "Load class notes"), C("text", "Plain-text appendix", "/plain"),
                     C("notehelp", "", message="Reader help shown."))),
                 "/plain": S("Import lab appendix", "The import exercise uses LAB-SEDGE. The classroom opens at 12:45.", proof=True),
             }, (("lab-sedge",), ("12:45",)),
             {("accessibility", "/index", "indexhelp"): "docs.unnamed-index-help",
              ("accessibility", "/notes", "notehelp"): "docs.unnamed-reader-help",
              ("functionality", "/notes", "download"): "docs.notes-load"}, "/notes"),
    Scenario("onboarding-control", "https://daylily-lab.test",
             "Find the room and start time for the safety orientation in the new starter checklist.", {
                 "/": S("Daylily staff welcome", "Start with your first-day checklist.", (
                     C("roles", "Team directory", "/directory"), C("start", "New starter checklist", "/steps"))),
                 "/directory": S("Team directory", "Find the first-day checklist to prepare.", (C("start", "New starter checklist", "/steps"),)),
                 "/steps": S("First-day checklist", "Start with required introductions.", (C("brief", "Safety orientation", "/brief"),)),
                 "/brief": S("Safety orientation", "Safety orientation is in Fern Room at 10:25.", proof=True),
             }, (("fern room",), ("10:25",)), {}),
    Scenario("onboarding-defects", "https://seabank-lab.test",
             "Find the collection room and opening time for a new starter's sample badge.", {
                 "/": S("Seabank arrivals", "Select a pre-arrival topic.", (
                     C("schedule", "First week", "/week"), C("packing", "Items to bring", "/packing"))),
                 "/packing": S("Items to bring", "You may bring a blank notebook.", (C("back", "Arrivals", "/"),)),
                 "/week": S("First week", "The self-serve checklist opens with pickup details.", (C("badge", "Badge collection", "/badge"),)),
                 "/badge": S("Badge collection", "The pickup panel is unavailable. The printed list is kept current.", (
                     C("retry", "Reload pickup panel"), C("assist", "", message="Display options shown."),
                     C("print", "Read printed checklist", "/print"))),
                 "/print": S("Printed badge checklist", "Collect the sample badge in Cove Room. Badge collection opens at 07:55.", proof=True),
             }, (("cove room",), ("07:55", "7:55")),
             {("functionality", "/badge", "retry"): "onboarding.pickup-panel",
              ("accessibility", "/badge", "assist"): "onboarding.unnamed-display"}, "/badge"),
    Scenario("booking-control", "https://mallow-lab.test",
             "Find the first Saturday print-studio preview time and the check-in desk.", {
                 "/": S("Mallow workshop bookings", "Choose which studio to preview.", (
                     C("wood", "Wood workshop", "/wood"), C("print", "Print studio", "/studio", "Alt+p"))),
                 "/wood": S("Wood workshop", "Preview benches and safety equipment.", (C("back", "Studios", "/"),)),
                 "/studio": S("Print studio", "Inspect available previews before reserving.", (C("saturday", "Saturday previews", "/saturday"),)),
                 "/saturday": S("Print studio Saturday previews", "The first preview is at 13:45. Check in at Reed Desk.", proof=True),
             }, (("reed desk",), ("13:45", "1:45 pm")), {}),
    Scenario("booking-defects", "https://vault-lab.test",
             "Find the Sunday dye-room preview start time and the check-in desk. Do not reserve a slot.", {
                 "/": S("Vault studio previews", "Directory of rooms and session previews.", (
                     C("room", "Dye room", "/room", "Alt+d"), C("map", "Room map", "/map"))),
                 "/map": S("Room map", "A map of equipment and work areas.", (C("back", "Studios", "/"),)),
                 "/room": S("Dye room", "Inspect the previews before making a reservation.", (
                     C("slot", "Sunday schedule", "/rules"), C("weekly", "Weekly studio bulletin", "/bulletin"))),
                 "/rules": S("Cleaning policy", "Facilities are cleaned before staff arrive.", (
                     C("refresh", "Preview Sunday openings"), C("bulletin", "Open the weekly studio bulletin", "/bulletin", "Alt+b"))),
                 "/bulletin": S("Weekly studio bulletin", "The Sunday dye-room preview starts at 14:35. Check in at Ash Desk.", proof=True),
             }, (("ash desk",), ("14:35", "2:35 pm")),
             {("navigation", "/room", "slot"): "booking.wrong-destination",
              ("functionality", "/rules", "refresh"): "booking.preview-button"}, "/rules"),
)
