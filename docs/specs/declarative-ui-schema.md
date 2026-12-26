# Declarative UI Schema (`fabricgate-ui/v1`)

A declarative UI document lays out panels of widgets (displays, LEDs, toggles, sliders, ...) bound to the
registers of a `nanopynq` design. It is data only: no code, no expressions, no URLs. A client (for example the
registry's web frontend) renders it and reads and writes the registers through its own connection to the board.

| | |
|---|---|
| File | `<name>.fgui.json`, published as the `ui` of a `nanopynq` platform (platform-manifest-schema.md §5.2) |
| Models | `fabricgate.models.declarative_ui` (`DeclarativeUi`, `parse_declarative_ui_bytes`) |
| JSON Schema | [`../contracts/schemas/declarative-ui.schema.json`](../contracts/schemas/declarative-ui.schema.json) (`urn:fabricgate:schema:declarative-ui:v1`) |
| Conformance vectors | [`../contracts/ui_vectors.json`](../contracts/ui_vectors.json) (§7) |

The JSON Schema covers the structure. The rules it cannot express (unique ids, `min < max`, the widget total,
unique select values, `scale != 0` as a finite number) are marked *(validator)* below; the models enforce all of them.

## 1. Who checks what

- `fabricgate build --npq ... --ui <file>` validates the document (§2–§4) and exits 3 when it is not valid
  (cli-specification.md, `build`).
- `fabricgate push` and the registry do not read the document. They check only its file name (§2) and digest, as for
  any top-level file reference.
- A client MUST validate the document itself before rendering it, because the registry serves whatever was
  published. A document that is not valid is not rendered. A valid document is then planned against the design's
  register map (§6): a widget that cannot be planned is shown disabled with its reason, and the other widgets work
  (fail-soft).
- Every string (`title`, `label`, `description`, `unit`, option labels) is plain text. A renderer MUST NOT
  interpret it as HTML or Markdown.
- Free-text fields (`title`, `label`, `description`, `unit`, option labels) must not contain control characters
  (Unicode `Cc`), invisible or bidirectional format characters (`Cf`, except U+200C and U+200D), lone surrogates
  (`Cs`), U+2028 or U+2029 *(validator)*. `description` (document, panel and widget) accepts line feeds and tabs
  (not carriage returns); `title`, `label`, `unit` and option labels are single-line and refuse line feeds and tabs
  too. Documents already in the registry are not checked for these characters
  (`parse_declarative_ui_bytes(..., published=True)`), so they stay readable.

## 2. File

- UTF-8 JSON, at most 262144 bytes (256 KiB). A leading byte order mark is allowed.
- `NaN`, `Infinity`, `-Infinity`, and numbers that overflow to infinity (such as `1e999`) are rejected.
- The file name ends in `.fgui.json`, in lowercase, and is more than just `.fgui.json`. No other file of the
  platform may end in `.fgui.json` in any case (platform-manifest-schema.md §5.2).
- Unknown keys are rejected at every level, and so are unknown widget types. A v1 client therefore rejects, as a
  whole, a document that uses a key or widget type added later.

## 3. Document

```json
{
  "format": "fabricgate-ui/v1",
  "title": "Blink demo",
  "layout": "stack",
  "panels": [
    {
      "id": "leds",
      "title": "LEDs",
      "widgets": [
        { "type": "toggle", "id": "led0", "label": "LED 0", "target": "gpio.ctrl.led0" },
        { "type": "numeric_display", "id": "count", "label": "Counter", "target": "timer.count", "poll_ms": 500 }
      ]
    }
  ]
}
```

| Field | Type | Rule |
|---|---|---|
| `format` | string | `"fabricgate-ui/v1"` (the default when omitted) |
| `title` | string | Optional, at most 120 characters |
| `description` | string | Optional, at most 500 characters |
| `layout` | `"stack"` \| `"grid"` | Default `"stack"`: panels one below another; `"grid"`: panels side by side as space allows |
| `panels` | array of panels | 1 to 32 |

A panel:

| Field | Type | Rule |
|---|---|---|
| `id` | string | `^[a-zA-Z0-9_-]{1,64}$`, unique in the document *(validator)* |
| `title` | string | 1 to 120 characters |
| `description` | string | Optional, at most 500 characters |
| `widgets` | array of widgets | At least 1. Widget ids are unique in their panel *(validator)* |

The document has at most 128 widgets across all panels *(validator)*.

## 4. Widgets

Every widget has these fields:

| Field | Type | Rule |
|---|---|---|
| `type` | string | One of the seven types below |
| `id` | string | `^[a-zA-Z0-9_-]{1,64}$` |
| `label` | string | 1 to 80 characters |
| `target` | string | `<ip>.<register>` or `<ip>.<register>.<field>`, each part `[a-z][a-z0-9_]*` (`^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)?$`) |
| `description` | string | Optional, at most 200 characters |

`numeric_display`, `slider` and `number_input` show or take a value in display units (§5.1) and also have:

| Field | Type | Rule |
|---|---|---|
| `scale` | number | Default `1`. Finite and not `0` |
| `offset` | number | Default `0`. Finite |
| `unit` | string | Optional, at most 24 characters, shown after the value |

| `type` | Reads | Writes | Fields |
|---|---|---|---|
| `numeric_display` | yes | no | `format`: `"dec"` (default) \| `"hex"` \| `"fixed"` (§5.5); `digits`: 0–6, default 0, the decimal places of `"fixed"`; `poll_ms`: optional, 100–60000 |
| `led` | yes | no | `color`: `"green"` (default) \| `"amber"` \| `"red"` \| `"blue"`; `active_low`: default `false`; `poll_ms`: optional, 100–60000. Lit when the value is not 0 (is 0 with `active_low`) |
| `toggle` | yes | yes | `active_low`: default `false`. On writes 1 and off writes 0 (the reverse with `active_low`). The target is 1 bit wide (§6.3) |
| `slider` | yes | yes | `min`, `max`: required, finite, `min < max` *(validator)*, in display units; `step`: default 1, finite, `> 0`, in display units; `live`: default `false`, write while dragging instead of on release |
| `number_input` | yes | yes | `min`, `max`: optional, finite, `min <= max` when both are set *(validator)*, in display units; `radix`: `"dec"` \| `"hex"` (with a `0x` prefix) \| `"any"` (default), the notations the input accepts |
| `select` | yes | yes | `options`: 1 to 32 of `{ "label": 1–80 characters, "value": 0–4294967295 }`, values unique *(validator)*. Writes the chosen option's `value` as the raw value |
| `button` | no | yes | `action`: `"write"` (default) writes `value`; `"pulse"` writes `value`, waits `pulse_ms`, then writes `release_value`. `value`: 0–4294967295, default 1; `release_value`: 0–4294967295, default 0; `pulse_ms`: 10–5000, default 100 |

## 5. Values

A raw value is the unsigned integer in the target's bits, at most 32 bits wide. Implementations MUST keep it
unsigned: 32-bit signed operations (such as JavaScript's bitwise operators) turn `0xFFFFFFFF` into `-1`.

### 5.1 Conversion

`display = raw * scale + offset` and `raw = (display - offset) / scale`, computed in IEEE 754 double precision in
that order (multiply then add, without a fused multiply-add), so that every implementation gets the same bits.

### 5.2 Integer snap

`snap(x)`: when `|x - n| <= 1e-9` for the integer `n` nearest to `x`, the result is `n`; otherwise it is `x`. It
absorbs the error of decimal scales: `0.7 / 0.1` is `6.999999999999999` and snaps to `7`.

### 5.3 Rounding

`roundHalfAway(x)` rounds half away from zero: with `a = |x|` and `r = floor(a)`, add 1 to `r` when `a - r >= 0.5`,
then give `r` the sign of `x`; a result of zero is `0`, never `-0`. So `2.5 → 3`, `3.5 → 4`, `-2.5 → -3`,
`-3.5 → -4`. Do not compute it as `floor(x + 0.5)`, which turns `0.49999999999999994` into `1`, nor with a
half-to-even function such as Python's `round()`.

### 5.4 Writing a display value

`raw = roundHalfAway(snap((display - offset) / scale))`. The client writes it only when it is in
`[rawMin, rawMax]` (§5.6) for `slider` and `number_input`, and in `[0, 2^bitWidth - 1]` in any case.

### 5.5 Formatting (`numeric_display`)

With `display = raw * scale + offset`:

- `"dec"`: `roundHalfAway(display)` in decimal, with `-` only when it is negative. `raw = 10, scale = 0.5` gives
  `"5"`; `raw = 5, scale = 0.5` gives `"3"`.
- `"fixed"`: `n = roundHalfAway(display * 10^digits)`; the decimal digits of `|n|`, padded with leading zeros to
  at least `digits + 1` digits, with a `.` before the last `digits` of them (no `.` when `digits` is 0), and `-` in
  front only when `n < 0`. `raw = 150, scale = -0.01, digits = 2` gives `"-1.50"`.
- `"hex"`: when `scale` is exactly 1 and `offset` exactly 0, `0x` followed by the uppercase hexadecimal digits of
  `raw` without padding (`"0xFF"`, `"0xFFFFFFFF"`). Otherwise the value is formatted as `"dec"`.

`unit` is shown after the formatted value; it is presentation, not part of the formatted string.

### 5.6 Raw bounds (`slider`, `number_input`)

The display bounds `min` and `max` (either may be absent for `number_input`) become raw bounds
`[rawMin, rawMax]`:

1. `rMin = snap((min - offset) / scale)` and `rMax = snap((max - offset) / scale)` for the bounds that are set.
2. With `scale > 0`, `lower = ceil(rMin)` and `upper = floor(rMax)`. With `scale < 0` the order flips:
   `lower = ceil(rMax)` and `upper = floor(rMin)`. A bound that is not set leaves `lower` at 0 or `upper` at
   `2^bitWidth - 1`.
3. `rawMin = max(lower, 0)` and `rawMax = min(upper, 2^bitWidth - 1)`. When `rawMin > rawMax` the range is empty
   and the widget is not valid (`empty_range`, §6.3).

Examples: `max = 0.7, scale = 0.1, offset = 0, bitWidth = 8` gives `rawMax = 7`; `min = 1.1, scale = 0.1,
offset = 1.0` gives `rawMin = 1`; `min = 0, max = 10, scale = -0.5, offset = 10` gives `[0, 20]`;
`min = 100, max = 200, scale = 1, bitWidth = 4` is empty.

## 6. Planning

Planning (`planUi(ips, document)`) binds each widget of a valid document to the design's register map and decides
how the client may read and write it. Its result is defined exactly, so that clients behave the same on the same
design.

### 6.1 Register map

The planner works on this view of the design's register map:

```json
{
  "<ip>": {
    "registers": {
      "<register>": {
        "address": 0,
        "access": "rw",
        "width": 32,
        "read_effect": false,
        "fields": { "<field>": { "bit_offset": 0, "bit_width": 1 } }
      }
    }
  }
}
```

- `address`: the register's address, an integer. Two targets on the same address read the same register.
- `access`: `"ro"` (read only), `"wo"` (write only) or `"rw"`.
- `width`: the register's width in bits, 1 to 32.
- `read_effect` (default `false`): reading the register changes the design's state (it pops a FIFO, clears a
  flag, ...).
- `fields` (default none): bit fields of the register. A field has the `access` and `read_effect` of its register.

A client derives this view from the platform's `.npq` (`artifacts.metadata`). The `.npq` format is defined by
nanopynq, and this document does not define that mapping. The planner assumes a well-formed map (fields inside
their register).

### 6.2 Resolving a target

The target is split at `.` into the IP, the register and, optionally, the field, and each is looked up among the
**own** keys of `ips`, of the IP's `registers` and of the register's `fields`. Inherited properties are never a
match: in JavaScript, `constructor`, `toString` or `__proto__` must not resolve through the prototype (use
`Object.hasOwn` or a `Map`). A part that is not found makes the widget not valid (`unknown_target`).

For a register target, `bitOffset` is 0 and `bitWidth` is the register's `width`. For a field target they are the
field's `bit_offset` and `bit_width`. `address` is the register's address in both cases.

### 6.3 Rules

The rules are checked in this order, and the first that fails gives the widget's `reason`. The widgets that write
are `toggle`, `slider`, `number_input`, `select` and `button`.

| `reason` | The widget is not valid when |
|---|---|
| `unknown_target` | The target does not resolve (§6.2) |
| `not_readable` | It is a `numeric_display` or `led` and the register is `wo` |
| `not_writable` | It writes and the register is `ro` |
| `wo_field` | It writes a field of a `wo` register and is not a `button` with `action: "write"`. Writing a field of a register that cannot be read clears the register's other bits, which only a one-off write states plainly |
| `read_effect_field` | It writes a field of an `rw` register with `read_effect`. Writing a field reads the register first (read-modify-write), and the client never reads such a register on its own |
| `bit_width` | It is a `toggle` and `bitWidth` is not 1 |
| `value_range` | A `select` option `value`, or a `button` `value` or `release_value`, is greater than `2^bitWidth - 1` |
| `empty_range` | It is a `slider` or `number_input` and its raw bounds are empty (§5.6) |

### 6.4 Result

The result lists the widgets in document order (panels in order, then the widgets of each panel). A widget that is
not valid is `{ "panel", "id", "status": "invalid", "reason" }`. A valid widget is:

| Key | Value |
|---|---|
| `panel`, `id` | The panel's and the widget's `id` |
| `status` | `"valid"` |
| `address`, `bitOffset`, `bitWidth` | The resolved target (§6.2) |
| `autoRead` | `true` when the widget reads (every type but `button`) and the register is `ro` or `rw` without `read_effect`. The client then reads the target on its own (when the panel is shown, after a write, and every `pollMs`). When `false`, the client reads only when the user asks, and never a `wo` register |
| `pollMs` | The widget's `poll_ms` when `autoRead` is `true` and the poll budget allows it (§6.5); otherwise `null` |
| `writeMode` | `null` for `numeric_display` and `led`. `"whole"` for a register target: the raw value is the register's value. `"rmw"` for a field of an `rw` register: read the register, replace the field's bits, write the register. `"wo_whole"` for a field of a `wo` register: write `raw << bitOffset` with every other bit 0 |
| `rawMin`, `rawMax` | The raw bounds (§5.6) for `slider` and `number_input`; `null` for the other types |

### 6.5 Poll budget

A client polls at most 32 distinct register addresses for one document. Going through the valid widgets in
document order, a widget whose `pollMs` would be set keeps it when its address is already counted or fewer than
32 addresses are counted (its address is then counted). Otherwise its `pollMs` is `null`; the widget stays valid
and keeps its `autoRead`.

## 7. Conformance vectors

[`../contracts/ui_vectors.json`](../contracts/ui_vectors.json) holds test vectors for implementations in any
language. Documents and register maps in it are written as in their files (`snake_case`); the inputs and results of
the functions of §5 and §6 use the names above (`bitWidth`, `rawMin`, `autoRead`, ...).

| Key | Each entry |
|---|---|
| `schema_invalid` | `document`: a document that is not valid. `semantic`: `true` when only the rules marked *(validator)* reject it, so that `declarative-ui.schema.json` alone accepts it |
| `rounding` | `op` and its inputs, and `expected`. `"round"`: `x` → `roundHalfAway(x)` (§5.3). `"to_raw"`: `value`, `scale`, `offset`, `bitWidth` → the raw value to write (§5.4), or `null` when it is outside `[0, 2^bitWidth - 1]`. `"format"`: `raw`, `scale`, `offset`, `format`, `digits` → the formatted string (§5.5) |
| `bounds` | `min`, `max` (`null` when not set), `scale`, `offset`, `bitWidth` → `{ "rawMin", "rawMax" }`, or `null` when the range is empty (§5.6) |
| `plan` | `ips` (§6.1) and a valid `document` → `expected`, the planner's result (§6.4) |
