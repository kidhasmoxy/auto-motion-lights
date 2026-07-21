const DOMAIN = "room_lighting";

const escapeHtml = (value) =>
  String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");

const clone = (value) => JSON.parse(JSON.stringify(value));

class RoomLightingPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.rooms = [];
    this.room = null;
    this.loading = true;
    this.saving = false;
    this.creating = false;
    this.error = "";
    this.notice = "";
    this._hass = null;
  }

  set hass(value) {
    const first = !this._hass;
    this._hass = value;
    if (first && this.isConnected) this.loadRooms();
  }

  set panel(value) {
    this._panel = value;
  }

  connectedCallback() {
    this.render();
    if (this._hass) this.loadRooms();
  }

  async callWS(message) {
    if (!this._hass) throw new Error("Home Assistant is not ready");
    return this._hass.callWS(message);
  }

  async loadRooms(preferredId = null) {
    this.loading = true;
    this.error = "";
    this.render();
    try {
      this.rooms = await this.callWS({ type: `${DOMAIN}/panel/list` });
      const selected =
        preferredId || this.room?.entry_id || this.rooms[0]?.entry_id || null;
      if (selected) await this.loadRoom(selected);
      else {
        this.room = null;
        this.loading = false;
        this.render();
      }
    } catch (error) {
      this.loading = false;
      this.error = error?.message || String(error);
      this.render();
    }
  }

  async loadRoom(entryId) {
    this.loading = true;
    this.creating = false;
    this.error = "";
    this.notice = "";
    this.render();
    try {
      this.room = await this.callWS({
        type: `${DOMAIN}/panel/get`,
        entry_id: entryId,
      });
      this.loading = false;
      this.render();
    } catch (error) {
      this.loading = false;
      this.error = error?.message || String(error);
      this.render();
    }
  }

  controlTypes(domain) {
    if (domain === "light") return ["auto", "switch", "dimmer", "color_temp", "rgb"];
    if (domain === "fan") return ["auto", "switch", "speed"];
    if (domain === "cover") return ["auto", "shade", "blind"];
    if (domain === "button" || domain === "input_button") return ["button"];
    return ["auto", "switch"];
  }

  targetStates(domain, off = false) {
    if (domain === "cover") return off
      ? ["closed", "open", "position", "tilt", "ignore"]
      : ["open", "closed", "position", "tilt", "ignore"];
    if (domain === "button" || domain === "input_button") return off
      ? ["ignore", "press"]
      : ["press", "ignore"];
    return off ? ["off", "on", "ignore"] : ["on", "off", "ignore"];
  }

  optionList(values, selected) {
    const retained = values.includes(selected) ? values : [...values, selected].filter(Boolean);
    return retained
      .map(
        (value) =>
          `<option value="${escapeHtml(value)}" ${value === selected ? "selected" : ""}>${escapeHtml(value)}</option>`,
      )
      .join("");
  }

  numberInput(name, label, value, min, max, step = 1) {
    return `<label class="mini"><span>${escapeHtml(label)}</span><input data-field="${name}" type="number" min="${min}" max="${max}" step="${step}" value="${value ?? ""}"></label>`;
  }

  targetFields(target, domain, prefix) {
    const fields = [];
    if (domain === "light") {
      fields.push(this.numberInput(`${prefix}.brightness_pct`, "Level %", target.brightness_pct, 0, 100));
      fields.push(this.numberInput(`${prefix}.color_temp_kelvin`, "Kelvin", target.color_temp_kelvin, 1000, 12000));
      const rgb = Array.isArray(target.rgb_color) ? target.rgb_color : [];
      fields.push(this.numberInput(`${prefix}.rgb_r`, "R", rgb[0], 0, 255));
      fields.push(this.numberInput(`${prefix}.rgb_g`, "G", rgb[1], 0, 255));
      fields.push(this.numberInput(`${prefix}.rgb_b`, "B", rgb[2], 0, 255));
      fields.push(`<label class="mini wide"><span>Effect</span><input data-field="${prefix}.effect" type="text" value="${escapeHtml(target.effect || "")}"></label>`);
    } else if (domain === "fan") {
      fields.push(this.numberInput(`${prefix}.percentage`, "Speed %", target.percentage, 0, 100));
    } else if (domain === "cover") {
      fields.push(this.numberInput(`${prefix}.position`, "Position %", target.position, 0, 100));
      fields.push(this.numberInput(`${prefix}.tilt_position`, "Tilt %", target.tilt_position, 0, 100));
    }
    return fields.join("");
  }

  deviceCell(modeIndex, device, row) {
    const target = row.target || { state: "on" };
    const offTarget = row.off_target || { state: "off" };
    return `<td class="device-cell" data-mode-index="${modeIndex}" data-entity="${escapeHtml(device.entity_id)}">
      <div class="checks">
        <label><input data-field="activate" type="checkbox" ${row.activate ? "checked" : ""}> Act</label>
        <label><input data-field="turn_off" type="checkbox" ${row.turn_off ? "checked" : ""}> Off</label>
        <label><input data-field="force" type="checkbox" ${row.force ? "checked" : ""}> Force</label>
      </div>
      <label class="mini wide"><span>Type</span><select data-field="control_as">${this.optionList(this.controlTypes(device.domain), row.control_as || "auto")}</select></label>
      <details open>
        <summary>Activation target</summary>
        <label class="mini wide"><span>State</span><select data-field="target.state">${this.optionList(this.targetStates(device.domain), target.state || "on")}</select></label>
        <div class="target-grid">${this.targetFields(target, device.domain, "target")}</div>
      </details>
      <details>
        <summary>Turn Off target</summary>
        <label class="mini wide"><span>State</span><select data-field="off_target.state">${this.optionList(this.targetStates(device.domain, true), offTarget.state || "off")}</select></label>
        <div class="target-grid">${this.targetFields(offTarget, device.domain, "off_target")}</div>
      </details>
    </td>`;
  }

  modeRow(mode, index) {
    const badges = [
      mode.current ? '<span class="badge current">Current</span>' : "",
      mode.orphaned ? '<span class="badge warn">Not offered by entity</span>' : "",
      !mode.configured ? '<span class="badge muted">Inactive</span>' : "",
    ].join("");
    return `<tr class="mode-row ${mode.configured ? "" : "inactive"}" data-mode-index="${index}">
      <th scope="row" class="mode-cell">
        <label class="mode-toggle"><input class="mode-configured" data-field="configured" type="checkbox" ${mode.configured ? "checked" : ""}><strong>${escapeHtml(mode.mode)}</strong></label>
        <div class="badges">${badges}</div>
        <div class="stay-row">
          <label><input data-field="motion_stay_enabled" type="checkbox" ${mode.motion_stay_enabled ? "checked" : ""}> Motion stay</label>
          ${this.numberInput("motion_stay_seconds", "seconds", mode.motion_stay_seconds, 0, 86400, 1)}
        </div>
        <div class="stay-row">
          <label><input data-field="contact_stay_enabled" type="checkbox" ${mode.contact_stay_enabled ? "checked" : ""}> Contact stay</label>
          ${this.numberInput("contact_stay_seconds", "seconds", mode.contact_stay_seconds, 0, 86400, 1)}
        </div>
      </th>
      ${this.room.devices.map((device) => this.deviceCell(index, device, mode.devices[device.entity_id])).join("")}
    </tr>`;
  }

  blankMode(modeName) {
    const devices = {};
    for (const device of this.room.devices) {
      const source = this.room.modes[0]?.devices?.[device.entity_id] || device.base_row;
      devices[device.entity_id] = source
        ? { ...clone(source), activate: false, turn_off: false, force: false }
        : {
            activate: false,
            turn_off: false,
            force: false,
            control_as: device.domain === "button" || device.domain === "input_button" ? "button" : "auto",
            target: { state: device.domain === "cover" ? "open" : device.domain === "button" || device.domain === "input_button" ? "press" : "on" },
            off_target: { state: device.domain === "cover" ? "closed" : device.domain === "button" || device.domain === "input_button" ? "ignore" : "off" },
          };
    }
    return {
      mode: modeName,
      configured: true,
      profile_key: null,
      orphaned: !this.room.available_modes.includes(modeName),
      current: this.room.current_mode === modeName,
      motion_stay_enabled: false,
      motion_stay_seconds: 60,
      contact_stay_enabled: false,
      contact_stay_seconds: 60,
      devices,
    };
  }

  readNumber(container, field, fallback = 0) {
    const input = container.querySelector(`[data-field="${field}"]`);
    if (!input || input.value === "") return fallback;
    return Number(input.value);
  }

  readTarget(cell, prefix, original, domain) {
    const target = clone(original || {});
    target.state = cell.querySelector(`[data-field="${prefix}.state"]`).value;
    const numeric = domain === "light"
      ? [["brightness_pct", 0], ["color_temp_kelvin", 0]]
      : domain === "fan"
        ? [["percentage", 0]]
        : domain === "cover"
          ? [["position", 0], ["tilt_position", 0]]
          : [];
    for (const [key] of numeric) {
      const input = cell.querySelector(`[data-field="${prefix}.${key}"]`);
      if (!input || input.value === "") delete target[key];
      else target[key] = Number(input.value);
    }
    if (domain === "light") {
      const rgb = ["r", "g", "b"].map((key) => cell.querySelector(`[data-field="${prefix}.rgb_${key}"]`)?.value || "");
      if (rgb.every((value) => value !== "")) {
        target.rgb_color = rgb.map(Number);
        delete target.color_temp_kelvin;
        delete target.color_temp_kelvin_entity;
        delete target.hs_color;
        delete target.xy_color;
      } else {
        delete target.rgb_color;
      }
      const effect = cell.querySelector(`[data-field="${prefix}.effect"]`)?.value.trim();
      if (effect) target.effect = effect;
      else delete target.effect;
      if (target.color_temp_kelvin !== undefined) {
        delete target.rgb_color;
        delete target.hs_color;
        delete target.xy_color;
      }
    }
    return target;
  }

  collectModes() {
    return this.room.modes.map((mode, index) => {
      const row = this.shadowRoot.querySelector(`tr.mode-row[data-mode-index="${index}"]`);
      const devices = {};
      for (const device of this.room.devices) {
        const cell = row.querySelector(`td[data-entity="${CSS.escape(device.entity_id)}"]`);
        const prior = mode.devices[device.entity_id];
        devices[device.entity_id] = {
          activate: cell.querySelector('[data-field="activate"]').checked,
          turn_off: cell.querySelector('[data-field="turn_off"]').checked,
          force: cell.querySelector('[data-field="force"]').checked,
          control_as: cell.querySelector('[data-field="control_as"]').value,
          target: this.readTarget(cell, "target", prior.target, device.domain),
          off_target: this.readTarget(cell, "off_target", prior.off_target, device.domain),
        };
      }
      return {
        mode: mode.mode,
        configured: row.querySelector('[data-field="configured"]').checked,
        motion_stay_enabled: row.querySelector('[data-field="motion_stay_enabled"]').checked,
        motion_stay_seconds: this.readNumber(row, "motion_stay_seconds"),
        contact_stay_enabled: row.querySelector('[data-field="contact_stay_enabled"]').checked,
        contact_stay_seconds: this.readNumber(row, "contact_stay_seconds"),
        devices,
      };
    });
  }

  selectedControlledEntities() {
    return [...this.shadowRoot.querySelectorAll("[data-scope-entity]:checked")]
      .map((input) => input.dataset.scopeEntity);
  }

  async createRoom() {
    if (this.saving) return;
    const name = this.shadowRoot.querySelector("#new-room-name")?.value.trim();
    if (!name) {
      this.error = "Room name is required.";
      this.render();
      return;
    }
    this.saving = true;
    this.error = "";
    this.notice = "";
    this.renderStatus();
    try {
      const result = await this.callWS({
        type: `${DOMAIN}/panel/create`,
        name,
      });
      this.rooms = await this.callWS({ type: `${DOMAIN}/panel/list` });
      this.room = result;
      this.creating = false;
      this.loading = false;
      this.saving = false;
      this.notice = "Room created. It is inactive until you configure its devices and means.";
      this.render();
    } catch (error) {
      this.saving = false;
      this.error = error?.message || String(error);
      this.render();
    }
  }

  async save() {
    if (!this.room || this.saving) return;
    const controlledEntities = this.selectedControlledEntities();
    const selected = new Set(controlledEntities);
    const removed = this.room.devices
      .map((device) => device.entity_id)
      .filter((entityId) => !selected.has(entityId));
    if (
      removed.length &&
      !window.confirm(
        `Remove ${removed.length} device${removed.length === 1 ? "" : "s"} from this room? Their saved per-mode settings will also be removed.`,
      )
    ) return;
    this.saving = true;
    this.error = "";
    this.notice = "";
    this.renderStatus();
    try {
      const result = await this.callWS({
        type: `${DOMAIN}/panel/save`,
        entry_id: this.room.entry_id,
        revision: this.room.revision,
        name: this.shadowRoot.querySelector("#room-name").value,
        profile_strategy: this.shadowRoot.querySelector("#profile-strategy").value,
        mode_entity: this.shadowRoot.querySelector("#mode-entity").value || null,
        controlled_entities: controlledEntities,
        modes: this.collectModes(),
      });
      this.room = result;
      this.rooms = this.rooms.map((room) =>
        room.entry_id === result.entry_id ? { ...room, title: result.title } : room,
      );
      this.notice = "Saved and reloaded this room.";
      this.saving = false;
      this.render();
    } catch (error) {
      this.saving = false;
      this.error = error?.message || String(error);
      this.render();
    }
  }

  renderStatus() {
    const status = this.shadowRoot.querySelector("#status-line");
    if (!status) return;
    status.innerHTML = this.saving
      ? '<span class="spinner"></span> Saving and reloading…'
      : this.error
        ? `<span class="error">${escapeHtml(this.error)}</span>`
        : this.notice
          ? `<span class="notice">${escapeHtml(this.notice)}</span>`
          : "";
  }

  navigateAdvanced() {
    history.pushState(null, "", "/config/integrations/integration/room_lighting");
    window.dispatchEvent(new Event("location-changed", { bubbles: true, composed: true }));
  }

  bindEvents() {
    this.shadowRoot.querySelectorAll("[data-room-id]").forEach((button) => {
      button.addEventListener("click", () => {
        this.creating = false;
        this.loadRoom(button.dataset.roomId);
      });
    });
    this.shadowRoot.querySelectorAll("[data-create-room]").forEach((button) => {
      button.addEventListener("click", () => {
        this.creating = true;
        this.error = "";
        this.notice = "";
        this.render();
        this.shadowRoot.querySelector("#new-room-name")?.focus();
      });
    });
    this.shadowRoot.querySelector("#cancel-create-room")?.addEventListener("click", () => {
      this.creating = false;
      this.error = "";
      this.render();
    });
    this.shadowRoot.querySelector("#create-room-form")?.addEventListener("submit", (event) => {
      event.preventDefault();
      this.createRoom();
    });
    this.shadowRoot.querySelector("#reload")?.addEventListener("click", () => this.loadRoom(this.room.entry_id));
    this.shadowRoot.querySelector("#save")?.addEventListener("click", () => this.save());
    this.shadowRoot.querySelector("#advanced")?.addEventListener("click", () => this.navigateAdvanced());
    this.shadowRoot.querySelector("#device-filter")?.addEventListener("input", (event) => {
      const query = event.target.value.trim().toLocaleLowerCase();
      this.shadowRoot.querySelectorAll("[data-scope-option]").forEach((option) => {
        option.hidden = Boolean(query) && !option.dataset.scopeSearch.includes(query);
      });
    });
    this.shadowRoot.querySelector("#add-mode")?.addEventListener("click", () => {
      const input = this.shadowRoot.querySelector("#new-mode");
      const name = input.value.trim();
      if (!name || this.room.modes.some((mode) => mode.mode === name)) return;
      const collected = this.collectModes();
      this.room.modes = this.room.modes.map((mode, index) => ({
        ...mode,
        ...collected[index],
      }));
      this.room.name = this.shadowRoot.querySelector("#room-name").value;
      this.room.profile_strategy = this.shadowRoot.querySelector("#profile-strategy").value;
      this.room.mode_entity = this.shadowRoot.querySelector("#mode-entity").value || null;
      this.room.modes.push(this.blankMode(name));
      this.render();
    });
  }

  renderCreateRoom() {
    return `<div class="create-wrap"><section class="card create-card">
      <h2>Add a room</h2>
      <p>Create the room here, then select its devices, Home Mode source, and per-mode behavior in this same workspace.</p>
      <p class="safety-note">New rooms start inactive: no devices or activation means are selected automatically.</p>
      <form id="create-room-form">
        <label><span>Room name</span><input id="new-room-name" type="text" autocomplete="off" placeholder="Living Room"></label>
        <div id="status-line">${this.error ? `<span class="error">${escapeHtml(this.error)}</span>` : ""}</div>
        <div class="actions"><button id="cancel-create-room" class="secondary" type="button">Cancel</button><button type="submit" ${this.saving ? "disabled" : ""}>Create room</button></div>
      </form>
    </section></div>`;
  }

  renderEntityScope() {
    const options = this.room.controlled_entity_options
      .map((entity) => {
        const searchable = `${entity.name} ${entity.entity_id} ${entity.domain}`.toLocaleLowerCase();
        return `<label class="scope-option" data-scope-option data-scope-search="${escapeHtml(searchable)}">
          <input type="checkbox" data-scope-entity="${escapeHtml(entity.entity_id)}" ${entity.selected ? "checked" : ""}>
          <span><strong>${escapeHtml(entity.name)}</strong><small>${escapeHtml(entity.entity_id)}${entity.available ? "" : " - unavailable"}</small></span>
        </label>`;
      })
      .join("");
    return `<section class="card scope-card"><div class="section-title"><div>
      <h3>Controlled devices</h3>
      <p>Choose every light, switch, helper, fan, cover, button, or group this room may control.</p>
    </div><input id="device-filter" type="search" placeholder="Filter entities"></div>
      <div class="scope-list">${options || '<span class="muted-text">No supported entities are available.</span>'}</div>
      <p class="safety-note">Newly added devices start with Act and Off disabled. Save once to add their columns, then enable only the modes you want.</p>
    </section>`;
  }

  render() {
    const roomButtons = this.rooms
      .map(
        (room) => `<button class="room-button ${room.entry_id === this.room?.entry_id ? "selected" : ""}" data-room-id="${escapeHtml(room.entry_id)}">
          <span>${escapeHtml(room.title)}</span><small>${escapeHtml(room.state)}</small>
        </button>`,
      )
      .join("");
    const content = this.loading
      ? '<div class="empty"><span class="spinner"></span> Loading Room Lighting…</div>'
      : this.creating
        ? this.renderCreateRoom()
        : !this.room
          ? '<div class="empty empty-stack"><p>No rooms exist yet.</p><button data-create-room>Add your first room</button></div>'
          : this.renderRoom();
    this.shadowRoot.innerHTML = `<style>${this.styles()}${this.workspaceStyles()}</style>
      <div class="app">
        <aside><div class="sidebar-title"><h1>Room Lighting</h1><button data-create-room class="icon-button" title="Add room" aria-label="Add room">+</button></div><p>Rooms</p>${roomButtons || '<small class="no-rooms">No rooms</small>'}</aside>
        <main>${content}</main>
      </div>`;
    this.bindEvents();
  }

  renderRoom() {
    const room = this.room;
    const entityOptions = room.mode_entity_options
      .map((item) => `<option value="${escapeHtml(item.entity_id)}" ${item.entity_id === room.mode_entity ? "selected" : ""}>${escapeHtml(item.name)} — ${escapeHtml(item.entity_id)}</option>`)
      .join("");
    const missingEntity = room.mode_entity && !room.mode_entity_options.some((item) => item.entity_id === room.mode_entity)
      ? `<option value="${escapeHtml(room.mode_entity)}" selected>${escapeHtml(room.mode_entity)} (currently unavailable)</option>`
      : "";
    const table = room.modes.length
      ? `<div class="table-wrap"><table><thead><tr><th class="mode-head">Mode and stays</th>${room.devices.map((device) => `<th><span>${escapeHtml(device.name)}</span><small>${escapeHtml(device.entity_id)}</small></th>`).join("")}</tr></thead><tbody>${room.modes.map((mode, index) => this.modeRow(mode, index)).join("")}</tbody></table></div>`
      : '<div class="empty compact">This entity has no modes yet. Add a mode below.</div>';
    return `<header class="topbar"><div><h2>${escapeHtml(room.name)}</h2><p>Configure any number of Home modes. Unmapped values stay inactive.</p></div><div class="actions"><button id="reload" class="secondary">Reload</button><button id="save" ${this.saving ? "disabled" : ""}>Save room</button></div></header>
      <div id="status-line">${this.error ? `<span class="error">${escapeHtml(this.error)}</span>` : this.notice ? `<span class="notice">${escapeHtml(this.notice)}</span>` : ""}</div>
      <section class="card basics"><h3>Room and profile source</h3>
        <label><span>Room name</span><input id="room-name" type="text" value="${escapeHtml(room.name)}"></label>
        <label><span>Profile source</span><select id="profile-strategy">${this.optionList(["default", "mode", "period"], room.profile_strategy)}</select></label>
        <label><span>Home Mode entity</span><select id="mode-entity"><option value="">None</option>${missingEntity}${entityOptions}</select></label>
        <div class="summary"><span>${room.devices.length} devices</span><span>${room.available_modes.length} current choices</span><span>${room.summary.activation_means} activation settings</span><span>${room.summary.turn_off_means} off settings</span></div>
      </section>
      ${this.renderEntityScope()}
      <section class="card mode-card"><div class="section-title"><div><h3>Per-mode device table</h3><p>Act and Off participation, targets, Force, and stay times are independent for every mode and device.</p></div><div class="add-mode"><input id="new-mode" type="text" placeholder="Add any mode value"><button id="add-mode" class="secondary">Add mode</button></div></div>${table}</section>
      <section class="card advanced"><div><h3>Means, conditions, transitions, and advanced options</h3><p>Use the integration settings for event means, blockers, transitions, captures, and other less-common room behavior. The sidebar workspace keeps the large per-mode table out of those forms.</p></div><button id="advanced" class="secondary">Open integration settings</button></section>`;
  }

  workspaceStyles() {
    return `.sidebar-title{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:0 10px 24px}.sidebar-title h1{margin:0}.icon-button{display:grid;place-items:center;width:34px;height:34px;padding:0;border-radius:50%;font-size:22px;line-height:1}.no-rooms{display:block;margin:10px;color:var(--secondary-text-color)}.scope-card .section-title{align-items:flex-end}.scope-card #device-filter{width:min(320px,100%)}.scope-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px;max-height:320px;overflow:auto;margin-top:16px;padding:2px}.scope-option{align-items:flex-start;padding:10px;border:1px solid var(--divider-color);border-radius:9px;cursor:pointer}.scope-option:hover{border-color:var(--primary-color)}.scope-option>span{display:flex;flex-direction:column;gap:3px;min-width:0}.scope-option strong,.scope-option small{overflow-wrap:anywhere}.scope-option small,.muted-text{color:var(--secondary-text-color)}.safety-note{color:var(--secondary-text-color);font-size:13px;margin:14px 0 0}.create-wrap{display:grid;place-items:start center;padding-top:8vh}.create-card{width:min(560px,100%)}.create-card h2{margin:0 0 8px}.create-card>p{color:var(--secondary-text-color)}.create-card form{display:grid;gap:16px;margin-top:24px}.create-card form>label{display:flex;flex-direction:column;align-items:stretch}.create-card .actions{justify-content:flex-end}.empty-stack{flex-direction:column}`;
  }

  styles() {
    return `:host{display:block;color:var(--primary-text-color);background:var(--primary-background-color);min-height:100vh;font-family:var(--paper-font-body1_-_font-family,system-ui,sans-serif)}*{box-sizing:border-box}.app{display:grid;grid-template-columns:230px minmax(0,1fr);min-height:100vh}aside{padding:24px 14px;background:var(--sidebar-background-color,var(--card-background-color));border-right:1px solid var(--divider-color);position:sticky;top:0;height:100vh;overflow:auto}aside h1{font-size:20px;margin:0 10px 28px}aside p{margin:0 10px 8px;color:var(--secondary-text-color);font-size:12px;text-transform:uppercase;letter-spacing:.08em}.room-button{display:flex;flex-direction:column;gap:3px;width:100%;padding:11px 12px;margin:3px 0;border:0;border-radius:10px;text-align:left;background:transparent;color:inherit;cursor:pointer}.room-button:hover,.room-button.selected{background:color-mix(in srgb,var(--primary-color) 16%,transparent)}.room-button small{color:var(--secondary-text-color)}main{padding:24px;min-width:0}.topbar{display:flex;justify-content:space-between;gap:20px;align-items:flex-start;margin-bottom:14px}.topbar h2{margin:0;font-size:28px}.topbar p,.section-title p,.advanced p{margin:5px 0 0;color:var(--secondary-text-color)}.actions{display:flex;gap:8px}button{border:0;border-radius:9px;padding:10px 16px;background:var(--primary-color);color:var(--text-primary-color,#fff);font-weight:600;cursor:pointer}button.secondary{background:transparent;color:var(--primary-color);border:1px solid var(--primary-color)}button:disabled{opacity:.55;cursor:default}.card{background:var(--card-background-color);border-radius:14px;padding:20px;margin:16px 0;box-shadow:var(--ha-card-box-shadow,0 2px 8px rgba(0,0,0,.12))}.card h3{margin:0 0 14px}.basics{display:grid;grid-template-columns:repeat(3,minmax(180px,1fr));gap:14px}.basics h3,.summary{grid-column:1/-1}label{display:flex;gap:8px;align-items:center}label>span{color:var(--secondary-text-color);font-size:12px}.basics label{display:flex;flex-direction:column;align-items:stretch}.basics input,.basics select,.add-mode input{width:100%}.summary{display:flex;gap:8px;flex-wrap:wrap}.summary span,.badge{padding:4px 8px;border-radius:999px;background:color-mix(in srgb,var(--primary-color) 12%,transparent);font-size:12px}.section-title,.advanced{display:flex;justify-content:space-between;align-items:center;gap:20px}.add-mode{display:flex;gap:8px;min-width:320px}input,select{border:1px solid var(--divider-color);border-radius:7px;background:var(--input-fill-color,var(--primary-background-color));color:var(--primary-text-color);padding:8px;font:inherit}.table-wrap{overflow:auto;margin:18px -20px -20px;border-radius:0 0 14px 14px}table{border-collapse:separate;border-spacing:0;min-width:100%;width:max-content;max-width:none}th,td{border-top:1px solid var(--divider-color);border-right:1px solid var(--divider-color);vertical-align:top;padding:12px;width:300px;max-width:300px}thead th{position:sticky;top:0;z-index:3;background:var(--card-background-color);text-align:left}thead th small{display:block;color:var(--secondary-text-color);font-weight:400;margin-top:4px;overflow-wrap:anywhere}.mode-head,.mode-cell{position:sticky;left:0;z-index:2;background:var(--card-background-color);width:230px;max-width:230px}.mode-head{z-index:4}.mode-row.inactive td{opacity:.62}.mode-toggle{justify-content:flex-start;font-size:16px}.badges{display:flex;flex-wrap:wrap;gap:4px;margin:8px 0 14px}.badge.current{background:color-mix(in srgb,#2e7d32 20%,transparent)}.badge.warn{background:color-mix(in srgb,#ed6c02 22%,transparent)}.badge.muted{background:var(--divider-color)}.stay-row{display:grid;grid-template-columns:1fr 76px;gap:6px;align-items:end;margin:9px 0}.stay-row>label{font-size:12px}.checks{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:10px}.checks label{font-size:12px}.mini{display:flex;flex-direction:column;align-items:stretch;gap:3px;min-width:70px}.mini.wide{width:100%;margin:7px 0}.mini input,.mini select{width:100%;padding:6px}.target-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:7px}details{border-top:1px solid var(--divider-color);padding-top:8px;margin-top:8px}summary{cursor:pointer;color:var(--primary-color);font-size:13px;font-weight:600}.empty{display:flex;align-items:center;justify-content:center;gap:10px;min-height:55vh;color:var(--secondary-text-color)}.empty.compact{min-height:140px}.spinner{display:inline-block;width:18px;height:18px;border:2px solid var(--divider-color);border-top-color:var(--primary-color);border-radius:50%;animation:spin .8s linear infinite}.error{color:var(--error-color,#db4437)}.notice{color:var(--success-color,#2e7d32)}#status-line{min-height:22px}@keyframes spin{to{transform:rotate(360deg)}}@media(max-width:900px){.app{grid-template-columns:1fr}aside{height:auto;position:static;border-right:0;border-bottom:1px solid var(--divider-color);display:flex;gap:6px;overflow:auto;padding:12px}aside h1,aside p{display:none}.room-button{min-width:160px}.basics{grid-template-columns:1fr}.topbar,.section-title,.advanced{flex-direction:column;align-items:stretch}.add-mode{min-width:0}main{padding:14px}}`;
  }
}

if (!customElements.get("room-lighting-panel")) {
  customElements.define("room-lighting-panel", RoomLightingPanel);
}
