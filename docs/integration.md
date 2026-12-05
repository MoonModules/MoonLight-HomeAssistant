# The MoonLight integration

One Home Assistant config entry is one MoonLight endpoint. The code is in `custom_components/moonlight/`. This page is the map of that code onto MoonLight's web interface and its API.

`MOONLIGHT_API_VERSION` in `const.py` is `info.version` of MoonLight's OpenAPI document. The tests in `tests/test_api.py` read that document from a MoonLight checkout and fail when the version, a client route, or a socket frame has moved. How to run them, and how to move the constant, is [the build](build.md).

## Devices follow the side nav

The web interface lists root modules in `NAV_GROUPS` (`src/ui/app.js`). That order is what a person looks for. It is not the order the modules run in.

`const.py` keeps the same groups:

1. Control
2. Layouts, Effects, Drivers
3. System, File Manager, Network, Devices, Services, Firmware

A root the list does not name is a device only when Other modules is on, after those, in the order the state document lists the roots.

Control is created with the entry. Layouts, Effects, Drivers, System, File Manager, Network, Devices, Services and Firmware wait for the matching option. System is the page that holds factory reset and the settings that can take the device off the network. The System note on the options form says so. Turning an option on reloads the entry, which adds or removes that child device and its entities. The socket names Control, Drivers alone, and each page that is on. Drivers alone carries the palette, so the light can read it while that page is hidden. A hidden page arrives as an outline, without its controls. Lite mode is on for a device that reports internal RAM (`freeInternal` or `freeHeap` above 0) and off for a computer or a container. The Lite mode option overrides that with On or Off. Lite mode leaves out System and Devices, whose list controls (`MoonShine/pipeline`, `Discovery/devices`) change every second and go out whole, 4 to 10 KB each. The firmware closes the socket with 1006 when two such frames queue past its 8192-byte backlog. The options form refuses a Lite selection that includes either page or that needs more than eight names.

The endpoint device is the status bar: the device name, the firmware version, and the Connected sensor. The name and version come from `GET /api/system` when that document has them. v6.0.0 and the v7.0.0 release omit both, and the integration reads `System.mac`, `System.deviceName` and `Firmware.version` from `GET /api/state` instead. A shown side-nav entry is a child device of that endpoint, named `<device name> <Module>`, for example `MM-abcd Control`, so two instances tell apart. Its entities take the id `<device name> <entity name>` without the parent prefix Home Assistant adds, so the light is `light.mm_abcd_control_light` and its friendly name is `MM-abcd Control Light`. Home Assistant has no nested card, so a child module is not a device. Its controls are entities on the root, and the entity name is the path of cards joined by ` · `. On the Effects device, the Pulse effect's speed is `Layer · Pulse · Speed`.

The unique id does not use that path. It is `{mac}_{module}_{control}`, and module names are unique across the tree, so a renamed parent does not orphan the entity. The displayed name is rebuilt when a full state document arrives.

## Control types

`models.entity_platform` is the one map from a MoonLight control type to a Home Assistant platform.

| Type | Entity |
|---|---|
| `bool` | switch, or a binary sensor when read-only |
| `uint8`, `uint16`, `int16`, `int32` | number, slider unless `numberField` is set |
| `pin` | number, a box, configuration category |
| `select`, `palette` | select. An index is shown as the option name and written back as the index. A stored name is written back as the name |
| `text`, `textarea`, `filepath`, `ipv4` | text |
| `button` | button. The write is `1`, which is the press |
| `display`, `display-int`, `progress` | sensor |
| read-only of any writable type | sensor or binary sensor |
| `password`, `list` | not an entity |
| anything else | skipped, and the type is logged once |

`enabled` is a pseudo-control. The state document puts it on the module header, and a module with `respectsEnabled` not false gets an Enabled switch even when the controls array has no such row. The Enabled switch on Control turns that module on or off. It does not turn the lights off. The light entity drives `switch1`, which the desk forwards to `Drivers.on`.

`minMode` 1 and 2 start disabled. That is the web interface hiding a control until expert or developer mode.

A button the firmware marks `confirm`, and a control named `factory reset` or `format`, is a destructive action. It is created disabled. The integration options add a second gate, Expert mode, which is off until the user turns it on. A press is refused while Expert mode is off, including `moonlight.set_control`. Enabling the entity and turning Expert mode on are both required.

`switch1`, `fader1` and `encoder1` are not also a switch and two numbers. They are the Light on the Control device. `switch1` is power. `fader1` is brightness, already 0 to 255. `encoder1` selects the palette, which is the light's effect list, because a colour written to MoonLight snaps to a palette. A desk slot with no `target` is created and left unavailable. Its unique id stays `{mac}_Control_{slot}`.

Home Assistant lists the entities of one device by name. A desk slot's name starts with the bank the Control card draws, then the channel, then the control that slot drives: `2 Encoder 2 · Font`. An empty slot is `2 Encoder 3`. The banks are `1 Switch`, `2 Encoder` and `3 Fader`, which is the order of those strips on the card. The display strip is a sensor, so it stays on the Sensors list.

## Looks

The `presets` list on the module named `Control` is the preset list. A row whose `roles` is exactly `["effects"]` is a look. Any other role is left out, because a Drivers or Layouts preset rewires pins or geometry.

The Look select on the Control device applies a look, which is where the web interface keeps presets. Each filled effect pad is also a button, unique id `{mac}_pad_{slot}`, so a renamed look keeps the entity. The button's name is `4 Preset 1 · Rainbow`: the same bank number as the desk, the 1-based pad slot on the Control grid (or its 1-based place in the preset list when the device sends no grid slot), and the name on the pad. A driver or layout preset is not a look, so its pad is skipped. On v7.0.0 and later both call `POST /api/list/Control/presets/<id>/apply`. On older firmware both send `{"ps": ps}` on the socket, the 1-based place of that row in the full preset list.

## Lovelace cards

`www/moonlight-cards.js` is the file Home Assistant loads, from `/moonlight/moonlight-cards.js?v=<hash>`. The hash is the file, and that address stays cached until the file changes. Creating a card reads `config/device_registry/list` once, so the Effects lookup is the registry as it is now. Later updates use the registry subscription the frontend already holds. Each card is given the Control light. The visual editor is the built-in form. Its entity field is labelled MoonLight light and lists only lights from this integration, one per device. Basic and Pro read that light's device. Effects reads the Effects device of the same endpoint. That device is a child of the endpoint, and the card follows `parent_device_id`. `via_device_id` is the same link on an older Home Assistant. Home Assistant's entity registry does not include the unique id.

| Surface | How the card finds it | Write |
|---|---|---|
| Power, channel 1 | the configured light | `light.turn_on` and `light.turn_off` |
| Brightness, channel 1 | the light's `brightness`, or `level` when that is null because the light is off | `moonlight.set_control` on `Control` / `fader1` |
| Palette, channel 1 | the light's effect list | `set_control` on `encoder1`, value the palette index |
| Switch, encoder or fader 2 to 8 | `module` `Control` and `control` `switchN`, `encoderN` or `faderN` | `set_control` on that control |
| Display strip | `control` `display` | none |
| Effect list on Basic | attribute `moonlight` `look` | `select.select_option` |
| Preset pads | attribute `moonlight` `pad`, ordered by `slot` | `button.press` |
| Effect layer and effect | the Effects device. `path` is the cards above the control, `ordinal` its place, `place` the card's place under its parent, `kind` the MoonLight control type | the entity's own service: `number.set_value`, `switch.turn_on` or `turn_off`, `select.select_option`, `text.set_value`, `button.press`. Add and remove use `moonlight.add_module` and `moonlight.remove_module` |

`set_control` sends the value as a JSON string. `services.py` decodes that string, so `40`, `true` and `"Rainbow"` stay distinct. The device id is one string in that data. The action also accepts the one-item list Home Assistant substitutes when the same field arrives as a service target.

Channel 1 is the light, so that column is always present. A later channel with no entity stays in the row and ignores the pointer, which keeps switch N over encoder N over fader N. An unavailable entity publishes no attributes, so the card treats that slot the same way.

A pointer held on a dial, a fader or a slider sets `_gesture`. The card skips `hass` updates until the pointer is up. Rebuilding the tree during the gesture would replace the control under the finger. When the pointer is up, the card replaces the tree only when the markup changed, so a state update elsewhere in Home Assistant does not redraw the dials.

The dial and the sixteen-segment glyphs follow `buildKnob` and `SEG16` in MoonLight's `src/ui/app.js`. A column is 52px and a name is 11px, so Brightness fits the column. The panel is limited to the card width. The desk strip scrolls horizontally and keeps the scrollbar's space, so the card height does not jump and a vertical bar does not take the width. A 500px editor preview fits the eight columns. Basic takes six columns of a section. The Pro card and the Effects card take the full width. The colours are MoonLight's `:root` tokens. A name on the desk is the control the slot drives. An empty slot keeps `Switch 2`. Preset pads sit under the desk and wrap.

Effects follows the Effects page. The layers are tabs, in the order those modules were added, and the card shows the open layer. The strip scrolls sideways. A disabled layer's tab is dimmed and still opens, so it can be enabled again. `+` at the end of the strip calls `moonlight.add_module` with the layer type under Effects, and the new layer becomes the open tab. Delete on the open layer asks a second time, then calls `moonlight.remove_module`, which removes that tab. The open layer shows its own controls, then one section per effect. A number is a slider. A bool is a pill. A select is a menu. A textarea grows with its lines, and a single line stays one line. `kind` on the entity is the MoonLight control type. `enabled` is the pill in the heading, for the layer and for each effect. Delete on an effect asks a second time and calls `remove_module`. A ↺ on a control writes that type's default from `defaults` on the Effect types sensor. Replace on an effect calls `moonlight.replace_module` and keeps the slot. Clear on a layer asks a second time, then calls `moonlight.clear_children`, which removes the effects and leaves the layer. Add effect is a menu of the effect and modifier types, narrowed by the search line, and calls `add_module` under that layer. The Effect types sensor on the Effects device holds that list, from `GET /api/types`. It is added when the Effects module is present and removed when it is not. The list is empty until the read answers, which takes about 8 s on an ESP32. A failed types read keeps the previous list, and the next socket connection tries again. A device that lists no effect types leaves the menu empty and the tree still loads. The card finds the Effects device as the sibling of the light's Control device, by the identifier `{mac}_Effects`, and when that identifier is absent by the name `<instance> Effects`, where `<instance>` is the Control device's name without ` Control`. The page option has to be on. With it off there is no Effects device, and the card says so.

## Connect, then the socket

`client.MoonLightClient` is the only place that builds a URL. An `http` address uses `http` and `ws`. An `https` address uses `https` and `wss`. An entry saved before that flag exists stays on `http`.

Setup calls `GET /api/system` and `GET /api/state`, then registers the platforms. Home Assistant starts every config entry of the domain together, which is how WLED runs dozens of devices. Each call allows 10 seconds, of which 3 are for TCP connect, and the wait yields so other tasks run. A host that does not accept the connection fails at 3 seconds and setup raises `ConfigEntryNotReady`. The entities already in the registry stay there, because the platforms are not loaded. During startup Home Assistant does not try the entry again until startup has finished. After that the wait is 5 seconds, then 10, 20, 40 and 80. Opening `/ws` happens only after the tree has loaded, under the same 10 seconds: `ws_connect` has no connect timer of its own, so the limit is around the call. A patch that names a control the tree does not have asks for the tree at most once a second. `GET /api/types` runs as a background task once the socket is subscribed, because a board takes seconds to answer it and nothing else waits on it. A connection failure and a body that is not MoonLight's API are different errors, and the config flow shows a different sentence for each. The MAC, from `/api/system` or from `System.mac`, is the config entry's unique id, formatted by Home Assistant.

The background task reads the version again, then opens `ws://<host>:<port>/ws` and sends the subscribe frame on every connection. Control is named with its children. Drivers is named in `only`, so its own controls arrive and its driver cards do not, until the Drivers option names it with its children. Each other page that is on is named with its children. Other modules are added when that option is on and a document has listed them. The current firmware keeps eight names and ignores the rest, so Control and Drivers are named first. A device that is not in Lite mode and needs more than eight names sends `{"subscribe": ["*"]}`, the whole tree. A Lite device keeps the first eight and logs one warning when its options name more. v6 ignores the frame and still pushes the tree, because a new socket calls `requestFullResync`. Current firmware sends the tree only after the subscription, and until then it sends a `{state, info}` compatibility frame, which is ignored. The generation is the version, not the first frame. `AwesomeVersion` compares it with `7.0.0`. A `7.0.0-dev` build compares below that release. v7.0.0 and `7.1.0-dev` answer a ping and `{"resync": n}`.

v6 does not answer a WebSocket ping. The client sets aiohttp's heartbeat only when the version is v7.0.0 or later. There is no timed read of the first frame: cancelling `receive()` marks the socket closed.

A document with `modules` replaces the modules the sent subscription covered, and keeps uncovered pages and child controls intact so options changed since that subscription take effect at the next subscribe. Every entity platform reconciles against the entity registry on each document and at load: a row for this entry that the tree no longer provides is removed, including a row left by an earlier run. The light is one entity for the endpoint. The Look select is provided while the Control card is present, the pads while Control has filled slots, and the Effect types sensor while the Effects page is on. A row that remains keeps the name, entity id and area the user gave it, and Home Assistant restores those when a removed row returns. Every entity row, enabled or disabled, follows its module to another side-nav device before any removed root device is pruned. A side-nav device whose root disappeared can be deleted from the device registry. The endpoint device cannot.

The config entry title belongs to the user. A document never renames it. The device registry name follows the device, and a name the user set on the device stays.

A `patch` list updates values in place. A patch that names a module or a control the tree does not have reads the tree again, and at most once a second: `{"resync": n}` on v7.0.0 and later, `GET /api/state` on older firmware.

A control write is `POST /api/control` on every version. The web interface posts a toggle the same way. The socket accepts `{"module", "control", "value"}` and does not say whether the device applied it, so that frame is not the command path. `rejection` checks the value first and uses the phrases the POST returns. A numeric float is truncated to an integer before that check, and that integer is what is sent. A document that still carries the value from before the write does not move the entity for two seconds. After that, the value the device keeps stands. Applying a look on v7.0.0 and later is `POST /api/list/Control/presets/<id>/apply`, then `{"resync": n}`. On older firmware it is `{"ps": slot}` and then `GET /api/state`. A down socket does not fall through to the apply route, which v6 does not have. A response that is not a command refusal and not a connection failure is reported as its own error.

A dropped socket sets `connected` false, logs the reason once per outage, and retries. The delay starts at 1 second and doubles up to 30 seconds. `async_shutdown` closes the socket so unload does not wait out that delay.

## Files

| File | Responsibility |
|---|---|
| `brand/icon.png` | Momo, the MoonLight icon, from MoonLight's `src/ui/momo.png`, at 256 by 256. Home Assistant serves it as the integration icon, and as the logo when no separate logo is present |
| `const.py` | Domain, platforms, nav order, timeouts, and `MOONLIGHT_API_VERSION` |
| `address.py` | What the user typed, as a host and a port |
| `client.py` | HTTP and the WebSocket |
| `models.py` | The tree, the nav order, and the control-to-entity map |
| `coordinator.py` | The live tree, the socket task, and the devices |
| `entity.py` | Identity, availability, and adding or removing entities |
| `config_flow.py` | User, zeroconf, reconfigure, page options, Expert mode. The WLED step runs only when that integration already has this host or MAC, because the board advertises `_wled._tcp` |
| `www/moonlight-cards.js` | The Basic, Pro and Effects Lovelace cards. The attributes they match are under Lovelace cards |
| platform modules | One Home Assistant platform each |
| `services.py` | `set_control`, `apply_look`, `add_module`, `remove_module`, `replace_module` and `clear_children` |
| `diagnostics.py` | The tree shape for a bug report |
| `system_health.py` | Whether each socket is up |

A new control type is one branch in `entity_platform`. The rest of the integration does not name effect types or driver types.
