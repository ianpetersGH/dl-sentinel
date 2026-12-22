/**
 * Series management, occurrence list, and CSV import helpers for DL Sentinel UI.
 */
import { asDate } from "./dates.js";

const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

export function whenText(s) {
  if (s.one_off) {
    const d = asDate(s.start_date);
    return "once · " + DAY_NAMES[(d.getDay() + 6) % 7] + " " + s.start_date;
  }
  const days = s.days_of_week.split(",").filter(d => d !== "")
                 .map(d => DAY_NAMES[parseInt(d)] || d).join(",");
  return `${days} · ${s.start_date} → ${s.end_date}`;
}

// -- external destinations ---------------------------------------------
//
// A class dials one of our VMRs or somebody else's bridge. The label for
// every view is worked out here from `destination_kind`,
// `external_destination_id`, `external_mode` and the fetched registry.

const EXTERNAL_KIND = "external";
const BRIDGED = "bridged";

/**
 * What one class dials: `{external, bridged, text, label, title}`.
 *
 * `text` is the bare value for a table cell, `label` the same thing
 * prefixed for a view where a bare alias would not read as one, and
 * `title` the tooltip (for a direct class, what Pexip cannot do for it).
 *
 * `rooms` is the id→row map from GET /api/external-destinations; a room
 * missing from it renders as "external room #<id>".
 */
export function destinationInfo(row, rooms) {
  const source = row || {};
  const alias = source.vmr_alias || "";
  if (source.destination_kind !== EXTERNAL_KIND) {
    return {external: false, bridged: false, text: alias,
            label: alias ? `VMR ${alias}` : "", title: ""};
  }
  const id = source.external_destination_id;
  const room = (rooms || {})[id];
  const name = room ? room.name : `external room #${id}`;
  const bridged = source.external_mode === BRIDGED;
  // The full dial string, passcode and host key included.
  const dials = room ? (room.destination_label || room.destination || "") : "";
  const text = bridged && alias ? `${name} · via VMR ${alias}` : name;
  const title = bridged
    ? [`Bridged: the class meets in VMR ${alias || "(not yet allocated)"} `
       + "and Pexip dials the bridge into it.",
       dials && `Pexip dials ${dials}.`,
       "Dial-out fallback, participant verification and quality stats all "
       + "work, because the conference is ours."].filter(Boolean).join("\n")
    : ["Direct: every room dials the bridge itself and no VMR is created.",
       dials && `Each room dials ${dials}.`,
       "There is no Pexip dial-out fallback and no participant "
       + "verification for this class — nothing else can pull a room in "
       + "if it does not join. Quality figures come from each room's "
       + "codec."].filter(Boolean).join("\n");
  return {external: true, bridged, text, label: text, title};
}

/**
 * How a registry row reads in a picker: the name, then what it dials.
 *
 * Both, so two similar names can be told apart by what they dial.
 */
export function externalRoomLabel(room) {
  const dials = (room && (room.destination_label || room.destination)) || "";
  if (!room || !room.name) return dials;
  return dials ? `${room.name} — ${dials}` : room.name;
}

/**
 * The CRC host a confirmed entry will actually be saved on.
 *
 * An emptied Domain box falls back to the parsed domain (always set), so
 * a regional host such as `eu01.zoomcrc.com` is never silently replaced
 * by the server's `zoomcrc.com` default.
 */
export function effectiveDomain(entry) {
  const parts = (entry && entry.parts) || {};
  const parsed = (entry && entry.parsed) || {};
  return String(parts.domain || "").trim()
      || String(parsed.domain || "").trim();
}

/**
 * The POST body for a new registry row, or `{error}` if it is not ready.
 *
 * A confirmed Zoom address submits the (editable) parts the operator
 * reviewed, not the raw paste; anything else is posted verbatim.
 *
 * `state` is "confirmed" (parse succeeded, `parts` filled in and `parsed`
 * holding what the parser said), "raw" (a non-Zoom bridge, saved as
 * pasted) or anything else, which means this paste has not been checked
 * yet and nothing is saved.
 */
export function externalRoomBody(name, entry) {
  const trimmed = String(name || "").trim();
  if (!trimmed) {
    return {error: "Give this room a name — it is what you pick when you "
                   + "schedule a class on it."};
  }
  const state = entry && entry.state;
  if (state === "confirmed") {
    const parts = entry.parts || {};
    return {body: {name: trimmed, zoom: {
      meeting_id: parts.meeting_id || "",
      passcode: parts.passcode || "",
      host_key: parts.host_key || "",
      // Never `parts.domain || ""` — see effectiveDomain.
      domain: effectiveDomain(entry),
    }}};
  }
  if (state === "raw") {
    return {body: {name: trimmed,
                   destination: String(entry.paste || "").trim()}};
  }
  return {error: "Check the address first — the parts are worth a look "
                 + "before this is saved."};
}

// -- the series form's destination toggle ------------------------------
//
// Three pure functions the template's DOM wiring drives, rather than the
// logic living inline where nothing can reach it. What this form gets
// wrong is not a rendering detail: a body carrying both destinations, or
// neither, is refused by the API, and one carrying the *wrong* one
// silently converts a class onto a different bridge. That rule is worth
// being able to test without a browser.
//
// `state` is the plain shape the form reads out of its own controls:
//   {kind, vmr_alias, external_destination_id, bridged, customAlias}

/**
 * The form state that shows one existing class: a series row, or the
 * pre-filled body `POST /series/<id>/copy` hands back.
 *
 * A copy body has no `destination_kind`, so a present registry id is the
 * test for external. `vmr_alias` is carried across for either kind.
 */
export function destinationFormState(row) {
  const source = row || {};
  const id = source.external_destination_id;
  const external = id !== null && id !== undefined && id !== "";
  return {
    kind: external ? EXTERNAL_KIND : "vmr",
    vmr_alias: source.vmr_alias || "",
    external_destination_id: external ? String(id) : "",
    bridged: source.external_mode === BRIDGED,
  };
}

/**
 * Which halves of the form are shown, and which fields are required.
 *
 * "Required" is derived from the same state as "shown", so a hidden field
 * is never required. The layout picker shows only when a VMR is provisioned.
 */
export function destinationPanels(state) {
  const external = (state || {}).kind === EXTERNAL_KIND;
  const bridged = external && Boolean((state || {}).bridged);
  return {
    showVmr: !external,
    showExternal: external,
    showLayout: !external || bridged,
    requireAlias: !external && Boolean((state || {}).customAlias),
    requireRoom: external,
  };
}

/**
 * The destination half of a series body: `{fields}` or `{error}`.
 *
 * Exactly one destination, every time. `external_mode` is always sent for
 * an external class, since the server reads an absent mode on edit as
 * "keep the current one".
 */
export function destinationPayload(state) {
  const source = state || {};
  if (source.kind === EXTERNAL_KIND) {
    const id = String(source.external_destination_id || "").trim();
    if (!id) {
      return {error: "Pick an external room for this class, or switch it "
                     + "back to a VMR of ours."};
    }
    return {fields: {external_destination_id: parseInt(id, 10),
                     external_mode: source.bridged ? BRIDGED : "direct"}};
  }
  const alias = source.vmr_alias || "";
  if (!alias) return {error: "Pick a VMR for this class."};
  return {fields: {vmr_alias: alias}};
}

// -- connection-type filter -------------------------------------------------

/** The types the code owns: no far end, and a Zoom CRC. */
export const BUILTIN_CONNECTION_TYPES = ["local", "zoom"];

/**
 * The filterable types, in the order their checkboxes appear: the built-in
 * ones, then the partner types the server's config names (#473), which the
 * page reads from its rendered checkboxes through setConnectionTypes.
 */
export let CONNECTION_TYPES = [...BUILTIN_CONNECTION_TYPES];

export function setConnectionTypes(partnerTypes) {
  CONNECTION_TYPES = [...BUILTIN_CONNECTION_TYPES,
    ...(partnerTypes || []).filter(t => t && t !== "all"
      && !BUILTIN_CONNECTION_TYPES.includes(t))];
  return CONNECTION_TYPES;
}

/** Every type shown — the state "Show all" stands for. */
export function allConnectionTypes() {
  return Object.fromEntries(CONNECTION_TYPES.map(t => [t, true]));
}

/**
 * The filter after one checkbox changes.
 *
 * `box` is "all" or a connection type. Ticking "all" ticks everything;
 * unticking it unticks everything, since a master box that could only be
 * switched on would leave no quick way to pick out one type. "All" itself
 * is never stored — it is `connectionShowsAll`, so it cannot disagree with
 * the boxes it summarises.
 */
export function toggleConnectionFilter(shown, box, checked) {
  if (box === "all") {
    return Object.fromEntries(CONNECTION_TYPES.map(t => [t, Boolean(checked)]));
  }
  return {...allConnectionTypes(), ...shown, [box]: Boolean(checked)};
}

export function connectionShowsAll(shown) {
  return CONNECTION_TYPES.every(t => (shown || {})[t] !== false);
}

/**
 * Whether a series or occurrence row passes the filter.
 *
 * A row whose type has no checkbox ("other", or an API that predates the
 * field) is always shown: a class nobody can classify vanishing from the
 * calendar is the one thing a filter must not do.
 */
export function connectionVisible(row, shown) {
  const type = (row || {}).connection_type;
  if (!CONNECTION_TYPES.includes(type)) return true;
  return (shown || {})[type] !== false;
}

// -- district closures ---------------------------------------------------
//
// A closed district's rooms are not in the class that day. The calendar
// reads `participants` everywhere — room counts, the Rooms view, clash
// detection — so the row is reshaped once, on arrival: `participants`
// becomes the rooms that take part, and the closed ones move aside to
// `closed_rooms` for the drawer to list.
export function withClosures(occ) {
  const closed = occ.closed_rooms || [];
  if (!closed.length) return {...occ, closed_rooms: []};
  return {
    ...occ,
    participants: (occ.participants || []).filter(r => !closed.includes(r)),
    closed_rooms: closed,
  };
}

// -- codec web pages -------------------------------------------------------
//
// The calendar names rooms by device name; someone chasing a room wants the
// codec's own web page. The scheme follows the device's port the way the
// dashboard and the board do (80 is the TC7 boxes on plain HTTP). An address
// that is not an IPv4 address or a host name gets no link: a link to nowhere
// is worse than none.
const IPV4 = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;
const HOSTNAME = /^(?=.*[A-Za-z])[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$/;

export function codecHref(dev) {
  const ip = String((dev || {}).ip || "").trim();
  if (!ip || ip === "0.0.0.0" || !(IPV4.test(ip) || HOSTNAME.test(ip))) return null;
  const port = Number(dev.port) || 443;
  if (port === 80) return "http://" + ip;
  if (port === 443) return "https://" + ip;
  return `https://${ip}:${port}`;
}

// {device name: url} for every codec with a usable address, from
// /api/status's device list.
export function codecHrefsByName(devices) {
  const out = {};
  (devices || []).forEach(d => {
    if (d.type && d.type !== "codec") return;
    const href = codecHref(d);
    if (href) out[d.name] = {href, ip: String(d.ip).trim()};
  });
  return out;
}

// {date: ["Valleyview closed (Snow day)", ...]} from the exceptions listing.
export function closureLabelsByDate(closures) {
  const out = {};
  (closures || []).forEach(c => {
    (out[c.date] = out[c.date] || []).push(
      `${c.district} closed` + (c.until ? ` until ${c.until}` : "")
      + (c.reason ? ` (${c.reason})` : ""));
  });
  return out;
}
