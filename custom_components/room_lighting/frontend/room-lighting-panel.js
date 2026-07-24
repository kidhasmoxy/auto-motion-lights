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
    this.appState = null;
    this.room = null;
    this.loading = true;
    this.saving = false;
    this.creating = false;
    this.error = "";
    this.notice = "";
    this.activeTab = "overview";
    this.dirty = false;
    this.areaSuggestions = null;
    this.diagnostics = null;
    this.importPreview = null;
    this._hass = null;
    this._beforeUnload = (event) => {
      if (!this.dirty) return;
      event.preventDefault();
      event.returnValue = "";
    };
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
    window.addEventListener("beforeunload", this._beforeUnload);
    this.render();
    if (this._hass) this.loadRooms();
  }

  disconnectedCallback() {
    window.removeEventListener("beforeunload", this._beforeUnload);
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
      [this.rooms, this.appState] = await Promise.all([
        this.callWS({ type: `${DOMAIN}/panel/list` }),
        this.callWS({ type: `${DOMAIN}/panel/state` }),
      ]);
      const selected =
        preferredId || this.room?.room_id || this.rooms[0]?.room_id || null;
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

  async loadRoom(roomId, force = false) {
    if (!force && this.dirty && !window.confirm("Discard unsaved Room Lighting changes?")) return;
    this.loading = true;
    this.creating = false;
    this.error = "";
    this.notice = "";
    this.render();
    try {
      this.room = await this.callWS({
        type: `${DOMAIN}/panel/get`,
        room_id: roomId,
      });
      this.dirty = false;
      this.areaSuggestions = null;
      this.diagnostics = null;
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
    const conditional = (types, content) =>
      `<div data-control-types="${types.join(",")}">${content}</div>`;
    if (domain === "light") {
      fields.push(conditional(["auto", "dimmer", "color_temp", "rgb"], this.numberInput(`${prefix}.brightness_pct`, "Level %", target.brightness_pct, 0, 100)));
      fields.push(conditional(["auto", "color_temp"], this.numberInput(`${prefix}.color_temp_kelvin`, "Kelvin", target.color_temp_kelvin, 1000, 12000)));
      const rgb = Array.isArray(target.rgb_color) ? target.rgb_color : [];
      fields.push(conditional(["auto", "rgb"], this.numberInput(`${prefix}.rgb_r`, "R", rgb[0], 0, 255)));
      fields.push(conditional(["auto", "rgb"], this.numberInput(`${prefix}.rgb_g`, "G", rgb[1], 0, 255)));
      fields.push(conditional(["auto", "rgb"], this.numberInput(`${prefix}.rgb_b`, "B", rgb[2], 0, 255)));
      fields.push(conditional(["auto", "rgb"], `<label class="mini wide"><span>Effect</span><input data-field="${prefix}.effect" type="text" value="${escapeHtml(target.effect || "")}"></label>`));
    } else if (domain === "fan") {
      fields.push(conditional(["auto", "speed"], this.numberInput(`${prefix}.percentage`, "Speed %", target.percentage, 0, 100)));
    } else if (domain === "cover") {
      fields.push(conditional(["auto", "shade", "blind"], this.numberInput(`${prefix}.position`, "Position %", target.position, 0, 100)));
      fields.push(conditional(["auto", "blind"], this.numberInput(`${prefix}.tilt_position`, "Tilt %", target.tilt_position, 0, 100)));
    }
    return fields.join("");
  }

  deviceCell(modeIndex, device, row, scope = "mode") {
    const target = row.target || { state: "on" };
    const offTarget = row.off_target || { state: "off" };
    const identity = scope === "default"
      ? `data-default-entity="${escapeHtml(device.entity_id)}"`
      : `data-mode-index="${modeIndex}" data-entity="${escapeHtml(device.entity_id)}"`;
    return `<td class="device-cell" ${identity}>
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

  updateControlVisibility(cell) {
    const selected = cell.querySelector('[data-field="control_as"]')?.value || "auto";
    cell.querySelectorAll("[data-control-types]").forEach((field) => {
      field.hidden = !field.dataset.controlTypes.split(",").includes(selected);
    });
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

  pruneTarget(target, domain, controlAs) {
    const remove = (...keys) => keys.forEach((key) => delete target[key]);
    if (domain === "light") {
      if (controlAs === "switch") {
        remove("brightness_pct", "brightness_pct_entity", "color_temp_kelvin", "color_temp_kelvin_entity", "rgb_color", "hs_color", "xy_color", "effect");
      } else if (controlAs === "dimmer") {
        remove("color_temp_kelvin", "color_temp_kelvin_entity", "rgb_color", "hs_color", "xy_color", "effect");
      } else if (controlAs === "color_temp") {
        remove("rgb_color", "hs_color", "xy_color", "effect");
      } else if (controlAs === "rgb") {
        remove("color_temp_kelvin", "color_temp_kelvin_entity", "hs_color", "xy_color");
      }
    } else if (domain === "fan" && controlAs === "switch") {
      remove("percentage");
    } else if (domain === "cover" && controlAs === "shade") {
      remove("tilt_position");
    }
    return target;
  }

  readDeviceRow(cell, prior, domain) {
    const controlAs = cell.querySelector('[data-field="control_as"]').value;
    return {
      activate: cell.querySelector('[data-field="activate"]').checked,
      turn_off: cell.querySelector('[data-field="turn_off"]').checked,
      force: cell.querySelector('[data-field="force"]').checked,
      control_as: controlAs,
      target: this.pruneTarget(
        this.readTarget(cell, "target", prior.target, domain), domain, controlAs,
      ),
      off_target: this.pruneTarget(
        this.readTarget(cell, "off_target", prior.off_target, domain), domain, controlAs,
      ),
    };
  }

  collectModes() {
    return this.room.modes.map((mode, index) => {
      const row = this.shadowRoot.querySelector(`tr.mode-row[data-mode-index="${index}"]`);
      const devices = {};
      for (const device of this.room.devices) {
        const cell = row.querySelector(`td[data-entity="${CSS.escape(device.entity_id)}"]`);
        const prior = mode.devices[device.entity_id];
        devices[device.entity_id] = this.readDeviceRow(cell, prior, device.domain);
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

  collectDefaultProfile(config) {
    const profile = config.profiles.default ??= {
      name: "Default", activation_targets: {}, off_targets: {}, device_settings: {},
    };
    profile.activation_targets ??= {};
    profile.off_targets ??= {};
    profile.device_settings ??= {};
    for (const device of this.room.devices) {
      const cell = this.shadowRoot.querySelector(
        `td[data-default-entity="${CSS.escape(device.entity_id)}"]`,
      );
      if (!cell) continue;
      const prior = this.room.default_devices[device.entity_id] || device.base_row;
      const row = this.readDeviceRow(cell, prior, device.domain);
      config.device_settings[device.entity_id] = {
        ...(config.device_settings[device.entity_id] || {}), ...row,
      };
      profile.activation_targets[device.entity_id] = row.target;
      profile.off_targets[device.entity_id] = row.off_target;
      profile.device_settings[device.entity_id] = {
        ...(profile.device_settings[device.entity_id] || {}),
        activate: row.activate,
        turn_off: row.turn_off,
        force: row.force,
        control_as: row.control_as,
      };
    }
  }

  selectedControlledEntities() {
    return [...this.shadowRoot.querySelectorAll("[data-scope-entity]:checked")]
      .map((input) => input.dataset.scopeEntity);
  }

  parseJsonSection(name, fallback) {
    const field = this.shadowRoot.querySelector(`[data-json-section="${name}"]`);
    if (!field) return clone(fallback);
    try {
      return JSON.parse(field.value);
    } catch (error) {
      throw new Error(`${name.replaceAll("_", " ")} contains invalid JSON: ${error.message}`);
    }
  }

  setPath(target, path, value) {
    const parts = path.split(".");
    const key = parts.pop();
    let cursor = target;
    for (const part of parts) cursor = cursor[part] ??= {};
    cursor[key] = value;
  }

  draftConfig() {
    const config = clone(this.room.config);
    config.name = this.shadowRoot.querySelector("#room-name")?.value.trim() || config.name;
    config.profile_strategy = this.shadowRoot.querySelector("#profile-strategy")?.value || config.profile_strategy;
    config.mode_entity = this.shadowRoot.querySelector("#mode-entity")?.value || null;
    const area = this.shadowRoot.querySelector("#area-ids");
    if (area) {
      const selected = [...area.selectedOptions].map((option) => option.value);
      config.area_id = selected.length ? selected : null;
    }
    for (const section of [
      "activation",
      "turn_off",
      "activation_blockers",
      "off_blockers",
      "advanced",
      "profiles",
      "day_groups",
      "periods",
      "scene_transition",
    ]) config[section] = this.parseJsonSection(section, config[section]);
    this.shadowRoot.querySelectorAll("[data-config-path]").forEach((input) => {
      let value;
      if (input.type === "checkbox") value = input.checked;
      else if (input.multiple) {
        value = [...input.selectedOptions].map((option) => option.value);
      }
      else if (input.dataset.valueType === "number") {
        value = Number(input.value);
        if (!Number.isFinite(value)) throw new Error(`${input.dataset.configPath} must be numeric`);
      } else if (input.dataset.valueType === "json") {
        try {
          value = JSON.parse(input.value || "[]");
        } catch (error) {
          throw new Error(`${input.dataset.configPath} contains invalid JSON: ${error.message}`);
        }
      } else if (input.dataset.valueType === "list") {
        value = input.value.split(/[\n,]/).map((item) => item.trim()).filter(Boolean);
      } else value = input.value || null;
      this.setPath(config, input.dataset.configPath, value);
    });
    this.shadowRoot.querySelectorAll("[data-clear-paths]").forEach((toggle) => {
      if (toggle.checked) return;
      const clearPaths = JSON.parse(toggle.dataset.clearPaths);
      for (const [path, value] of Object.entries(clearPaths)) {
        this.setPath(config, path, clone(value));
      }
    });
    this.collectDefaultProfile(config);
    return config;
  }

  draftMessage(type) {
    return {
      type: `${DOMAIN}/panel/${type}`,
      room_id: this.room.room_id,
      config: this.draftConfig(),
      name: this.shadowRoot.querySelector("#room-name")?.value || this.room.name,
      profile_strategy: this.shadowRoot.querySelector("#profile-strategy")?.value || this.room.profile_strategy,
      mode_entity: this.shadowRoot.querySelector("#mode-entity")?.value || null,
      controlled_entities: this.selectedControlledEntities(),
      modes: this.collectModes(),
    };
  }

  markDirty() {
    this.dirty = true;
    const marker = this.shadowRoot.querySelector("#dirty-marker");
    if (marker) marker.hidden = false;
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
        area_id: [...(this.shadowRoot.querySelector("#new-room-area")?.selectedOptions || [])]
          .map((option) => option.value),
      });
      this.rooms = await this.callWS({ type: `${DOMAIN}/panel/list` });
      this.room = result;
      this.creating = false;
      this.loading = false;
      this.saving = false;
      this.notice = "Room created. It is inactive until you configure its devices and means.";
      this.dirty = false;
      this.render();
    } catch (error) {
      this.saving = false;
      this.error = error?.message || String(error);
      this.render();
    }
  }

  async validateDraft() {
    if (!this.room || this.saving) return;
    this.error = "";
    this.notice = "";
    this.renderStatus();
    try {
      const result = await this.callWS(this.draftMessage("validate"));
      this.notice = result.removed_entities.length
        ? `Draft is valid. Saving will remove ${result.removed_entities.length} controlled device(s).`
        : "Draft is valid and has not changed the active room.";
    } catch (error) {
      this.error = error?.message || String(error);
    }
    this.renderStatus();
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
        ...this.draftMessage("save"),
        revision: this.room.revision,
        confirmed_removals: removed,
      });
      this.room = result;
      this.rooms = this.rooms.map((room) =>
        room.room_id === result.room_id ? { ...room, title: result.title } : room,
      );
      this.notice = "Saved and reloaded this room.";
      this.saving = false;
      this.dirty = false;
      this.render();
    } catch (error) {
      this.saving = false;
      this.error = error?.message || String(error);
      this.render();
    }
  }

  async cloneRoom() {
    const name = window.prompt("Name for the paused clone", `${this.room.name} copy`);
    if (!name) return;
    try {
      const result = await this.callWS({ type: `${DOMAIN}/panel/clone`, room_id: this.room.room_id, name });
      await this.loadRooms(result.room_id);
      this.notice = "Clone created paused. Review it before enabling automation.";
      this.renderStatus();
    } catch (error) {
      this.error = error?.message || String(error);
      this.renderStatus();
    }
  }

  async deleteRoom() {
    if (!window.confirm(`Delete ${this.room.name}? This removes its virtual entities and runtime snapshot.`)) return;
    try {
      await this.callWS({ type: `${DOMAIN}/panel/delete`, room_id: this.room.room_id, confirm: true });
      this.dirty = false;
      this.room = null;
      await this.loadRooms();
    } catch (error) {
      this.error = error?.message || String(error);
      this.renderStatus();
    }
  }

  async exportRoom() {
    try {
      const exported = await this.callWS({ type: `${DOMAIN}/panel/export`, room_id: this.room.room_id });
      const blob = new Blob([JSON.stringify(exported, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const anchor = globalThis.document.createElement("a");
      anchor.href = url;
      anchor.download = `${this.room.name.replace(/[^a-z0-9]+/gi, "-").toLowerCase()}-room-lighting.json`;
      anchor.click();
      URL.revokeObjectURL(url);
      this.notice = "Room export downloaded.";
    } catch (error) {
      this.error = error?.message || String(error);
    }
    this.renderStatus();
  }

  async importRoom() {
    try {
      const exported = JSON.parse(this.shadowRoot.querySelector("#room-import")?.value || "{}");
      if (!window.confirm("Import this room paused for review?")) return;
      const result = await this.callWS({
        type: `${DOMAIN}/panel/import_room`, document: exported, confirm: true,
      });
      await this.loadRooms(result.room_id);
    } catch (error) {
      this.error = error?.message || String(error);
      this.renderStatus();
    }
  }

  async importHubitat(confirm = false) {
    try {
      const payload = this.shadowRoot.querySelector("#hubitat-import")?.value || "";
      const mappingText = this.shadowRoot.querySelector("#hubitat-map")?.value || "{}";
      const appId = this.shadowRoot.querySelector("#hubitat-app")?.value || undefined;
      this.hubitatDraft = { payload, mappingText, appId };
      const result = await this.callWS({
        type: `${DOMAIN}/panel/import_hubitat`,
        payload,
        app_id: appId,
        device_entity_map: JSON.parse(mappingText),
        mode_entity: this.shadowRoot.querySelector("#mode-entity")?.value || null,
        confirm,
      });
      this.importPreview = result;
      if (result.room) await this.loadRooms(result.room.room_id);
      else this.render();
    } catch (error) {
      this.error = error?.message || String(error);
      this.renderStatus();
    }
  }

  async suggestArea() {
    const areaId = [...(this.shadowRoot.querySelector("#area-ids")?.selectedOptions || [])][0]?.value;
    if (!areaId) {
      this.error = "Select an area before previewing suggestions.";
      this.notice = "";
      this.renderStatus();
      return;
    }
    this.error = "";
    this.notice = "";
    try {
      this.areaSuggestions = await this.callWS({
        type: `${DOMAIN}/panel/suggest_entities`, area_id: areaId, room_id: this.room.room_id,
      });
      this.render();
    } catch (error) {
      this.error = error?.message || String(error);
      this.renderStatus();
    }
  }

  addAreaSuggestions() {
    this.error = "";
    for (const suggestion of this.areaSuggestions?.suggestions || []) {
      const checkbox = this.shadowRoot.querySelector(`[data-scope-entity="${CSS.escape(suggestion.entity_id)}"]`);
      if (checkbox) checkbox.checked = true;
    }
    this.markDirty();
    this.notice = "Suggestions added to the draft. New Act, Off, and Force settings remain disabled.";
    this.renderStatus();
  }

  async probeEntity(entityId) {
    try {
      const result = await this.callWS({
        type: `${DOMAIN}/panel/probe`, room_id: this.room.room_id, entity_id: entityId,
      });
      this.notice = `${entityId}: ${result.result} — ${result.detail}`;
    } catch (error) {
      this.error = error?.message || String(error);
    }
    this.renderStatus();
  }

  async captureProfile(turningOff = false) {
    const profile = window.prompt("Profile key to capture (blank uses the active profile)", "");
    try {
      const result = await this.callWS({
        type: `${DOMAIN}/panel/capture`, room_id: this.room.room_id,
        profile: profile || null, turning_off: turningOff,
      });
      this.notice = `Captured ${result.captured_entities.length} entities.`;
      await this.loadRoom(this.room.room_id, true);
    } catch (error) {
      this.error = error?.message || String(error);
      this.renderStatus();
    }
  }

  async testAction(action) {
    if (["activate", "turn_off"].includes(action)
      && !window.confirm(`Run test ${action.replace("_", " ")} now? This controls devices but does not save the draft.`)) return;
    try {
      const result = await this.callWS({
        type: `${DOMAIN}/panel/test`, room_id: this.room.room_id, action,
      });
      this.notice = `Test-only action complete: ${result.action}.`;
    } catch (error) {
      this.error = error?.message || String(error);
    }
    this.renderStatus();
  }

  async loadDiagnostics() {
    try {
      this.diagnostics = await this.callWS({
        type: `${DOMAIN}/panel/diagnostics`, room_id: this.room.room_id,
      });
      this.render();
    } catch (error) {
      this.error = error?.message || String(error);
      this.renderStatus();
    }
  }

  renderStatus() {
    const status = this.shadowRoot.querySelector("#status-line");
    if (!status) return;
    status.innerHTML = this.saving
      ? '<span class="spinner"></span> Saving and reloading&hellip;'
      : this.error
        ? `<span class="error">${escapeHtml(this.error)}</span>`
        : this.notice
          ? `<span class="notice">${escapeHtml(this.notice)}</span>`
          : "";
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
        if (this.dirty && !window.confirm("Discard unsaved Room Lighting changes?")) return;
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
    this.shadowRoot.querySelector("#reload")?.addEventListener("click", () => this.loadRoom(this.room.room_id));
    this.shadowRoot.querySelector("#save")?.addEventListener("click", () => this.save());
    this.shadowRoot.querySelector("#validate")?.addEventListener("click", () => this.validateDraft());
    this.shadowRoot.querySelector("#clone")?.addEventListener("click", () => this.cloneRoom());
    this.shadowRoot.querySelector("#delete")?.addEventListener("click", () => this.deleteRoom());
    this.shadowRoot.querySelector("#export")?.addEventListener("click", () => this.exportRoom());
    this.shadowRoot.querySelector("#import-room")?.addEventListener("click", () => this.importRoom());
    this.shadowRoot.querySelector("#hubitat-preview")?.addEventListener("click", () => this.importHubitat(false));
    this.shadowRoot.querySelector("#hubitat-confirm")?.addEventListener("click", () => {
      if (window.confirm("Create this Hubitat import paused for review?")) this.importHubitat(true);
    });
    this.shadowRoot.querySelector("#suggest-area")?.addEventListener("click", () => this.suggestArea());
    this.shadowRoot.querySelector("#add-suggestions")?.addEventListener("click", () => this.addAreaSuggestions());
    this.shadowRoot.querySelector("#capture-act")?.addEventListener("click", () => this.captureProfile(false));
    this.shadowRoot.querySelector("#capture-off")?.addEventListener("click", () => this.captureProfile(true));
    this.shadowRoot.querySelector("#load-diagnostics")?.addEventListener("click", () => this.loadDiagnostics());
    this.shadowRoot.querySelectorAll("[data-probe]").forEach((button) =>
      button.addEventListener("click", () => this.probeEntity(button.dataset.probe)));
    this.shadowRoot.querySelectorAll("[data-test]").forEach((button) =>
      button.addEventListener("click", () => this.testAction(button.dataset.test)));
    this.shadowRoot.querySelectorAll("[data-tab]").forEach((button) => {
      button.addEventListener("click", () => {
        this.activeTab = button.dataset.tab;
        this.shadowRoot.querySelectorAll("[data-tab]").forEach((item) =>
          item.classList.toggle("selected", item.dataset.tab === this.activeTab));
        this.shadowRoot.querySelectorAll("[data-tab-panel]").forEach((panel) =>
          panel.hidden = panel.dataset.tabPanel !== this.activeTab);
      });
    });
    this.shadowRoot.querySelectorAll(".device-cell").forEach((cell) => {
      this.updateControlVisibility(cell);
      cell.querySelector('[data-field="control_as"]')?.addEventListener("change", () =>
        this.updateControlVisibility(cell));
    });
    this.shadowRoot.querySelectorAll("[data-clear-paths]").forEach((toggle) => {
      toggle.addEventListener("change", () => {
        const body = toggle.closest(".means-card")?.querySelector(":scope > .conditional-body");
        if (body) body.hidden = !toggle.checked;
      });
    });
    this.shadowRoot.querySelectorAll("[data-exclusive-section]").forEach((toggle) => {
      toggle.addEventListener("change", () => {
        const section = this.shadowRoot.querySelector(
          `[data-means-section="${CSS.escape(toggle.dataset.exclusiveSection)}"]`,
        );
        if (section) section.hidden = toggle.checked;
      });
    });
    this.shadowRoot.querySelectorAll("[data-show-controller]").forEach((control) => {
      const update = () => {
        const group = control.dataset.showController;
        this.shadowRoot.querySelectorAll(`[data-show-group="${CSS.escape(group)}"]`).forEach((body) => {
          body.hidden = !body.dataset.showValues.split(",").includes(control.value);
        });
      };
      control.addEventListener("change", update);
      update();
    });
    this.shadowRoot.querySelectorAll("[data-draft], [data-tab-panel] input:not(#device-filter):not(#new-mode), [data-tab-panel] select, [data-tab-panel] textarea[data-json-section]").forEach((input) => {
      input.addEventListener("input", () => this.markDirty());
      input.addEventListener("change", () => this.markDirty());
    });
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
      this.room.config = this.draftConfig();
      const selected = new Set(this.selectedControlledEntities());
      this.room.controlled_entity_options = this.room.controlled_entity_options.map((entity) => ({
        ...entity, selected: selected.has(entity.entity_id),
      }));
      this.room.modes.push(this.blankMode(name));
      this.dirty = true;
      this.render();
    });
  }

  renderCreateRoom() {
    const areas = (this.appState?.areas || [])
      .map((area) => `<option value="${escapeHtml(area.area_id)}">${escapeHtml(area.name)}</option>`)
      .join("");
    return `<div class="create-wrap"><section class="card create-card">
      <h2>Add a room</h2>
      <p>Create the room here, then select its devices, Home Mode source, and per-mode behavior in this same workspace.</p>
      <p class="safety-note">New rooms start inactive: no devices or activation means are selected automatically.</p>
      <form id="create-room-form">
        <label><span>Room name</span><input id="new-room-name" type="text" autocomplete="off" placeholder="Living Room"></label>
        <label><span>Optional Home Assistant area</span><select id="new-room-area" multiple>${areas}</select></label>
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
          <input type="checkbox" data-draft data-scope-entity="${escapeHtml(entity.entity_id)}" ${entity.selected ? "checked" : ""}>
          <span><strong>${escapeHtml(entity.name)}</strong><small>${escapeHtml(entity.entity_id)}${entity.available ? "" : " - unavailable"}</small></span>
          ${entity.selected ? `<button type="button" class="tiny secondary" data-probe="${escapeHtml(entity.entity_id)}">Probe</button>` : ""}
        </label>`;
      })
      .join("");
    return `<section class="card scope-card"><div class="section-title"><div>
      <h3>Controlled devices</h3>
      <p>Choose every light, switch, helper, fan, cover, button, or group this room may control.</p>
    </div><input id="device-filter" type="search" placeholder="Filter entities"></div>
      <div class="scope-list">${options || '<span class="muted-text">No supported entities are available.</span>'}</div>
      <p class="safety-note">Newly added devices start with Act, Off, and Force disabled. Save once to add their columns, then enable only the modes you want.</p>
    </section>`;
  }

  render() {
    const roomButtons = this.rooms
      .map(
        (room) => `<button class="room-button ${room.room_id === this.room?.room_id ? "selected" : ""}" data-room-id="${escapeHtml(room.room_id)}">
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
          : this.renderRoomV4();
    this.shadowRoot.innerHTML = `<style>${this.styles()}${this.workspaceStyles()}</style>
      <div class="app">
        <aside><div class="sidebar-title"><h1>Room Lighting</h1><button data-create-room class="icon-button" title="Add room" aria-label="Add room">+</button></div><p>Rooms</p>${roomButtons || '<small class="no-rooms">No rooms</small>'}</aside>
        <main>${content}</main>
      </div>`;
    this.bindEvents();
  }

  configValue(path) {
    return path.split(".").reduce((value, key) => value?.[key], this.room.config);
  }

  jsonEditor(section, title, description) {
    return `<details class="card expert-editor"><summary>Expert JSON: ${escapeHtml(title)}</summary><p class="muted-text">${escapeHtml(description)} Use this only for fields not covered by the guided controls.</p>
      <textarea class="json-editor" data-draft data-json-section="${escapeHtml(section)}" spellcheck="false">${escapeHtml(JSON.stringify(this.room.config[section], null, 2))}</textarea></details>`;
  }

  entityListField(path, label, { domains = [], deviceClasses = [] } = {}) {
    const selected = new Set(this.configValue(path) || []);
    const options = (this.room.entity_options || []).filter((entity) =>
      selected.has(entity.entity_id)
      || (!domains.length || domains.includes(entity.domain))
        && (!deviceClasses.length || deviceClasses.includes(entity.device_class)));
    return `<label class="setting"><span>${escapeHtml(label)}</span><select data-draft data-config-path="${escapeHtml(path)}" multiple size="${Math.min(7, Math.max(3, options.length))}">${options.map((entity) => `<option value="${escapeHtml(entity.entity_id)}" ${selected.has(entity.entity_id) ? "selected" : ""}>${escapeHtml(entity.name)} â€” ${escapeHtml(entity.entity_id)}${entity.available ? "" : " (unavailable)"}</option>`).join("")}</select></label>`;
  }

  jsonPathField(path, label, fallback = []) {
    const value = this.configValue(path) ?? fallback;
    return `<label class="setting"><span>${escapeHtml(label)}</span><textarea data-draft data-config-path="${escapeHtml(path)}" data-value-type="json" rows="5" spellcheck="false">${escapeHtml(JSON.stringify(value, null, 2))}</textarea></label>`;
  }

  weekdayField(path, label = "Weekdays") {
    const selected = new Set(this.configValue(path) || []);
    const days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
    return `<label class="setting"><span>${escapeHtml(label)}</span><select data-draft data-config-path="${escapeHtml(path)}" multiple size="7">${days.map((day) => `<option value="${day}" ${selected.has(day) ? "selected" : ""}>${day.toUpperCase()}</option>`).join("")}</select></label>`;
  }

  conditionalCard(label, clearPaths, content, help = "") {
    const entries = Object.entries(clearPaths);
    const enabled = entries.some(([path, disabledValue]) =>
      JSON.stringify(this.configValue(path)) !== JSON.stringify(disabledValue));
    const gatePath = entries.length === 1 && entries[0][1] === false ? entries[0][0] : null;
    return `<section class="card means-card"><label class="means-toggle"><input data-draft data-clear-paths="${escapeHtml(JSON.stringify(clearPaths))}" ${gatePath ? `data-config-path="${escapeHtml(gatePath)}"` : ""} type="checkbox" ${enabled ? "checked" : ""}><span><strong>${escapeHtml(label)}</strong>${help ? `<small>${escapeHtml(help)}</small>` : ""}</span></label><div class="conditional-body" ${enabled ? "" : "hidden"}>${content}</div></section>`;
  }

  booleanField(path, label, help = "") {
    return `<label class="setting toggle"><input data-draft data-config-path="${escapeHtml(path)}" type="checkbox" ${this.configValue(path) ? "checked" : ""}>
      <span><strong>${escapeHtml(label)}</strong>${help ? `<small>${escapeHtml(help)}</small>` : ""}</span></label>`;
  }

  numberField(path, label, min = 0, max = 86400, step = 1) {
    return `<label class="setting"><span>${escapeHtml(label)}</span><input data-draft data-config-path="${escapeHtml(path)}" data-value-type="number" type="number" min="${min}" max="${max}" step="${step}" value="${escapeHtml(this.configValue(path) ?? 0)}"></label>`;
  }

  textField(path, label, placeholder = "") {
    return `<label class="setting"><span>${escapeHtml(label)}</span><input data-draft data-config-path="${escapeHtml(path)}" type="text" placeholder="${escapeHtml(placeholder)}" value="${escapeHtml(this.configValue(path) ?? "")}"></label>`;
  }

  listField(path, label) {
    const value = this.configValue(path) || [];
    return `<label class="setting"><span>${escapeHtml(label)}</span><textarea data-draft data-config-path="${escapeHtml(path)}" data-value-type="list" rows="3">${escapeHtml(value.join("\n"))}</textarea></label>`;
  }

  selectField(path, label, options) {
    return `<label class="setting"><span>${escapeHtml(label)}</span><select data-draft data-config-path="${escapeHtml(path)}">${this.optionList(options, this.configValue(path))}</select></label>`;
  }

  tabPanel(key, content) {
    return `<div data-tab-panel="${key}" ${this.activeTab === key ? "" : "hidden"}>${content}</div>`;
  }

  renderOverviewPanel() {
    const room = this.room;
    const selectedAreas = new Set(Array.isArray(room.config.area_id)
      ? room.config.area_id : room.config.area_id ? [room.config.area_id] : []);
    const areas = room.areas.map((area) =>
      `<option value="${escapeHtml(area.area_id)}" ${selectedAreas.has(area.area_id) ? "selected" : ""}>${escapeHtml(area.name)}</option>`).join("");
    const entities = room.mode_entity_options.map((item) =>
      `<option value="${escapeHtml(item.entity_id)}" ${item.entity_id === room.mode_entity ? "selected" : ""}>${escapeHtml(item.name)} — ${escapeHtml(item.entity_id)}</option>`).join("");
    const missing = room.mode_entity && !room.mode_entity_options.some((item) => item.entity_id === room.mode_entity)
      ? `<option value="${escapeHtml(room.mode_entity)}" selected>${escapeHtml(room.mode_entity)} (currently unavailable)</option>` : "";
    const suggestions = this.areaSuggestions ? `<div class="suggestions"><p><strong>${this.areaSuggestions.suggestions.length}</strong> safe suggestions. Previewing never arms the room.</p><ul>${this.areaSuggestions.suggestions.map((item) => `<li>${escapeHtml(item.name)} <small>${escapeHtml(item.entity_id)}</small></li>`).join("")}</ul><button id="add-suggestions" type="button" class="secondary">Add suggestions to draft</button></div>` : "";
    return `<section class="card basics"><h3>Room and profile source</h3>
      <label><span>Room name</span><input data-draft id="room-name" type="text" value="${escapeHtml(room.name)}"></label>
      <label><span>Home Assistant areas</span><select data-draft id="area-ids" multiple>${areas}</select></label>
      <label><span>Profile source</span><select data-draft id="profile-strategy">${this.optionList(["default", "mode", "period"], room.profile_strategy)}</select></label>
      <label><span>Home Mode entity</span><select data-draft id="mode-entity"><option value="">None</option>${missing}${entities}</select></label>
      <div class="summary"><span>${room.devices.length} devices</span><span>${room.available_modes.length} current choices</span><span>${room.summary.activation_means} activation settings</span><span>${room.summary.turn_off_means} off settings</span></div>
      <div class="area-actions"><button id="suggest-area" type="button" class="secondary">Preview area suggestions</button></div>${suggestions}</section>`;
  }

  renderDevicesPanel() {
    const room = this.room;
    const table = room.modes.length
      ? `<div class="table-wrap"><table><thead><tr><th class="mode-head">Mode and stays</th>${room.devices.map((device) => `<th><span>${escapeHtml(device.name)}</span><small>${escapeHtml(device.entity_id)}</small></th>`).join("")}</tr></thead><tbody>${room.modes.map((mode, index) => this.modeRow(mode, index)).join("")}</tbody></table></div>`
      : '<div class="empty compact">No modes are configured. Add any Home Mode value below.</div>';
    return `${this.renderEntityScope()}<section class="card mode-card"><div class="section-title"><div><h3>Per-mode device table</h3><p>Act, Off, Force, targets, preset-off values, and stay times are independent by mode and device.</p></div><div class="add-mode"><input id="new-mode" type="text" placeholder="Add any mode value"><button id="add-mode" type="button" class="secondary">Add mode</button></div></div>${table}</section>`;
  }

  renderDefaultDeviceTable() {
    const cells = this.room.devices.map((device) =>
      this.deviceCell("default", device, this.room.default_devices[device.entity_id], "default")).join("");
    return `<section class="card mode-card"><div class="section-title"><div><h3>Default device profile</h3><p>Used directly for the default strategy and as the safe base for profiles that do not override a row.</p></div></div>${this.room.devices.length ? `<div class="table-wrap"><table><thead><tr><th class="mode-head">Profile</th>${this.room.devices.map((device) => `<th><span>${escapeHtml(device.name)}</span><small>${escapeHtml(device.entity_id)}</small></th>`).join("")}</tr></thead><tbody><tr><th scope="row" class="mode-cell">Default</th>${cells}</tr></tbody></table></div>` : '<div class="empty compact">Add controlled devices before editing the default profile.</div>'}</section>`;
  }

  renderActivationPanel() {
    const section = "activation";
    const doNot = Boolean(this.configValue(`${section}.do_not_activate`));
    const cards = [
      this.conditionalCard("Motion becomes active", { [`${section}.motion_entities`]: [] }, this.entityListField(`${section}.motion_entities`, "Motion sensors", { domains: ["binary_sensor"], deviceClasses: ["motion", "occupancy", "presence"] })),
      this.conditionalCard("Contact opens", { [`${section}.contact_entities`]: [] }, this.entityListField(`${section}.contact_entities`, "Contact sensors", { domains: ["binary_sensor"], deviceClasses: ["door", "garage_door", "opening", "window"] })),
      this.conditionalCard("Contact closes", { [`${section}.contact_close_entities`]: [] }, this.entityListField(`${section}.contact_close_entities`, "Contact sensors", { domains: ["binary_sensor"], deviceClasses: ["door", "garage_door", "opening", "window"] })),
      this.conditionalCard("Illuminance below threshold", { [`${section}.illuminance_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.illuminance_entities`, "Illuminance sensors", { domains: ["sensor"] })}${this.numberField(`${section}.illuminance_below`, "Below", 0, 100000, 0.1)}${this.textField(`${section}.illuminance_below_entity`, "Optional numeric threshold entity", "input_number.activation_lux")}</div>`),
      this.conditionalCard("Switch turns on", { [`${section}.switch_on_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.switch_on_entities`, "Switches", { domains: ["switch", "input_boolean"] })}${this.booleanField(`${section}.switch_on_physical_only`, "Physical events only")}</div>`),
      this.conditionalCard("Switch turns off", { [`${section}.switch_off_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.switch_off_entities`, "Switches", { domains: ["switch", "input_boolean"] })}${this.booleanField(`${section}.switch_off_physical_only`, "Physical events only")}</div>`),
      this.conditionalCard("Button event", { [`${section}.button_entities`]: [], [`${section}.button_triggers`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.button_entities`, "Button devices", { domains: ["event", "sensor", "binary_sensor", "button", "input_button"] })}${this.jsonPathField(`${section}.button_triggers`, "Home Assistant button triggers")}</div>`),
      this.conditionalCard("Toggle event", { [`${section}.toggle_entities`]: [], [`${section}.toggle_triggers`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.toggle_entities`, "Stateful toggle helpers", { domains: ["switch", "input_boolean"] })}${this.jsonPathField(`${section}.toggle_triggers`, "Home Assistant toggle triggers")}</div>`),
      this.conditionalCard("Presence arrives", { [`${section}.arrival_entities`]: [] }, this.entityListField(`${section}.arrival_entities`, "Presence entities", { domains: ["person", "device_tracker", "binary_sensor"] })),
      this.conditionalCard("Acceleration becomes active", { [`${section}.acceleration_entities`]: [] }, this.entityListField(`${section}.acceleration_entities`, "Acceleration sensors", { domains: ["binary_sensor"], deviceClasses: ["moving", "vibration"] })),
      this.conditionalCard("Boolean helper turns on", { [`${section}.boolean_entities`]: [] }, this.entityListField(`${section}.boolean_entities`, "Boolean helpers", { domains: ["input_boolean", "binary_sensor"] })),
      this.conditionalCard("Home Mode changes to values", { [`${section}.mode_values`]: [] }, this.listField(`${section}.mode_values`, "Home Mode values"), "Uses the Home Mode entity selected on Overview."),
      this.conditionalCard("Scheduled time or sun event", { [`${section}.time`]: null, [`${section}.time_event`]: "time", [`${section}.sun_offset`]: 0, [`${section}.day_time`]: null, [`${section}.day_time_event`]: "time", [`${section}.day_sun_offset`]: 0, [`${section}.weekdays`]: [] }, `<div class="settings-grid">${this.textField(`${section}.time`, "Time", "07:00:00")}${this.selectField(`${section}.time_event`, "Event", ["time", "sunrise", "sunset"])}${this.numberField(`${section}.sun_offset`, "Sun offset seconds", -86400, 86400)}${this.textField(`${section}.day_time`, "Optional day-specific time", "23:00:00")}${this.selectField(`${section}.day_time_event`, "Day-specific event", ["time", "sunrise", "sunset"])}${this.numberField(`${section}.day_sun_offset`, "Day-specific sun offset seconds", -86400, 86400)}${this.weekdayField(`${section}.weekdays`, "Day-specific weekdays")}</div>`),
      this.conditionalCard("Lock event", { [`${section}.lock_entities`]: [], [`${section}.lock_locked_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.lock_entities`, "Locks that unlock", { domains: ["lock"] })}${this.entityListField(`${section}.lock_locked_entities`, "Locks that lock", { domains: ["lock"] })}</div>`),
      this.conditionalCard("Custom Home Assistant trigger", { [`${section}.custom_triggers`]: [] }, this.jsonPathField(`${section}.custom_triggers`, "Triggers")),
    ].join("");
    return `<section class="card"><h3>Activation policy</h3><label class="setting toggle"><input data-draft data-config-path="${section}.do_not_activate" data-exclusive-section="activation" type="checkbox" ${doNot ? "checked" : ""}><span><strong>Vacancy / off-only room</strong><small>Do not Activate any devices, even from a forced normal Activate request.</small></span></label></section><div data-means-section="activation" ${doNot ? "hidden" : ""}>${cards}</div>${this.jsonEditor(section, "Activation means", "Exact normalized Activation document.")}`;
  }

  renderTurnOffPanel() {
    const section = "turn_off";
    const doNot = Boolean(this.configValue(`${section}.do_not_turn_off`));
    const cards = [
      this.conditionalCard("Any motion stays inactive", { [`${section}.any_motion_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.any_motion_entities`, "Motion sensors", { domains: ["binary_sensor"], deviceClasses: ["motion", "occupancy", "presence"] })}${this.numberField(`${section}.motion_stay_seconds`, "Stay seconds", 0, 86400)}</div>`),
      this.conditionalCard("All motion stays inactive", { [`${section}.all_motion_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.all_motion_entities`, "Motion sensors", { domains: ["binary_sensor"], deviceClasses: ["motion", "occupancy", "presence"] })}${this.numberField(`${section}.motion_stay_seconds`, "Stay seconds", 0, 86400)}</div>`),
      this.conditionalCard("Any contact stays closed", { [`${section}.any_contact_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.any_contact_entities`, "Contact sensors", { domains: ["binary_sensor"] })}${this.numberField(`${section}.contact_stay_seconds`, "Stay seconds", 0, 86400)}</div>`),
      this.conditionalCard("Any contact stays open", { [`${section}.any_contact_open_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.any_contact_open_entities`, "Contact sensors", { domains: ["binary_sensor"] })}${this.numberField(`${section}.contact_stay_seconds`, "Stay seconds", 0, 86400)}</div>`),
      this.conditionalCard("All contacts stay closed", { [`${section}.all_contact_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.all_contact_entities`, "Contact sensors", { domains: ["binary_sensor"] })}${this.numberField(`${section}.contact_stay_seconds`, "Stay seconds", 0, 86400)}</div>`),
      this.conditionalCard("Illuminance above threshold", { [`${section}.illuminance_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.illuminance_entities`, "Illuminance sensors", { domains: ["sensor"] })}${this.numberField(`${section}.illuminance_above`, "Above", 0, 100000, 0.1)}${this.textField(`${section}.illuminance_above_entity`, "Optional numeric threshold entity", "input_number.off_lux")}</div>`),
      this.conditionalCard("Switch turns on", { [`${section}.switch_on_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.switch_on_entities`, "Switches", { domains: ["switch", "input_boolean"] })}${this.booleanField(`${section}.switch_on_physical_only`, "Physical events only")}</div>`),
      this.conditionalCard("Switch turns off", { [`${section}.switch_off_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.switch_off_entities`, "Switches", { domains: ["switch", "input_boolean"] })}${this.booleanField(`${section}.switch_off_physical_only`, "Physical events only")}</div>`),
      this.conditionalCard("Button event", { [`${section}.button_entities`]: [], [`${section}.button_triggers`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.button_entities`, "Button devices")}${this.jsonPathField(`${section}.button_triggers`, "Home Assistant button triggers")}</div>`),
      this.conditionalCard("Presence departs", { [`${section}.departure_entities`]: [] }, this.entityListField(`${section}.departure_entities`, "Presence entities", { domains: ["person", "device_tracker", "binary_sensor"] })),
      this.conditionalCard("Lock event", { [`${section}.lock_locked_entities`]: [], [`${section}.lock_unlocked_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.lock_locked_entities`, "Locks that lock", { domains: ["lock"] })}${this.entityListField(`${section}.lock_unlocked_entities`, "Locks that unlock", { domains: ["lock"] })}</div>`),
      this.conditionalCard("Home Mode changes to values", { [`${section}.mode_values`]: [] }, this.listField(`${section}.mode_values`, "Home Mode values")),
      this.conditionalCard("Scheduled time or sun event", { [`${section}.time`]: null, [`${section}.time_event`]: "time", [`${section}.sun_offset`]: 0, [`${section}.day_time`]: null, [`${section}.day_time_event`]: "time", [`${section}.day_sun_offset`]: 0, [`${section}.weekdays`]: [] }, `<div class="settings-grid">${this.textField(`${section}.time`, "Time", "23:00:00")}${this.selectField(`${section}.time_event`, "Event", ["time", "sunrise", "sunset"])}${this.numberField(`${section}.sun_offset`, "Sun offset seconds", -86400, 86400)}${this.textField(`${section}.day_time`, "Optional day-specific time", "23:00:00")}${this.selectField(`${section}.day_time_event`, "Day-specific event", ["time", "sunrise", "sunset"])}${this.numberField(`${section}.day_sun_offset`, "Day-specific sun offset seconds", -86400, 86400)}${this.weekdayField(`${section}.weekdays`, "Day-specific weekdays")}</div>`),
      this.conditionalCard("Elapsed time", { [`${section}.elapsed_seconds`]: 0 }, `<div class="settings-grid">${this.numberField(`${section}.elapsed_seconds`, "Elapsed seconds", 0, 86400)}${this.selectField(`${section}.elapsed_from`, "Deadline policy", ["first", "last"])}${this.textField(`${section}.elapsed_entity`, "Optional duration entity", "input_number.room_timeout")}${this.selectField(`${section}.elapsed_entity_unit`, "Entity unit", ["seconds", "minutes"])}</div>`),
      this.conditionalCard("Custom Home Assistant trigger", { [`${section}.custom_triggers`]: [] }, this.jsonPathField(`${section}.custom_triggers`, "Triggers")),
    ].join("");
    return `<section class="card"><h3>Turn Off policy</h3><label class="setting toggle"><input data-draft data-config-path="${section}.do_not_turn_off" data-exclusive-section="turn_off" type="checkbox" ${doNot ? "checked" : ""}><span><strong>Activation-only room</strong><small>Never run normal Turn Off.</small></span></label></section><div data-means-section="turn_off" ${doNot ? "hidden" : ""}>${cards}</div>${this.jsonEditor(section, "Turn Off means", "Exact normalized Turn Off document.")}`;
  }

  renderBlockerCards(section, turningOff) {
    const label = turningOff ? "Turn Off" : "Activation";
    const cards = [
      this.conditionalCard("Switch state blocker", { [`${section}.switch_on_entities`]: [], [`${section}.switch_off_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.switch_on_entities`, "Blocked while on", { domains: ["switch", "input_boolean"] })}${this.entityListField(`${section}.switch_off_entities`, "Blocked while off", { domains: ["switch", "input_boolean"] })}</div>`),
      this.conditionalCard("Contact state blocker", { [`${section}.contact_entities`]: [], [`${section}.contact_close_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.contact_entities`, "Blocked while open", { domains: ["binary_sensor"] })}${this.entityListField(`${section}.contact_close_entities`, "Blocked while closed", { domains: ["binary_sensor"] })}</div>`),
      ...(turningOff ? [this.conditionalCard("Motion blocker", { [`${section}.motion_entities`]: [] }, this.entityListField(`${section}.motion_entities`, "Blocked while active", { domains: ["binary_sensor"], deviceClasses: ["motion", "occupancy", "presence"] }))] : []),
      this.conditionalCard("Illuminance blocker", { [`${section}.illuminance_entities`]: [] }, `<div class="settings-grid">${this.entityListField(`${section}.illuminance_entities`, "Illuminance sensors", { domains: ["sensor"] })}${this.numberField(`${section}.${turningOff ? "illuminance_below" : "illuminance_above"}`, turningOff ? "Block below" : "Block above", 0, 100000, 0.1)}${this.textField(`${section}.${turningOff ? "illuminance_below_entity" : "illuminance_above_entity"}`, "Optional numeric threshold entity")}</div>`),
      this.conditionalCard("Presence blocker", { [`${section}.presence_entities`]: [] }, this.entityListField(`${section}.presence_entities`, "Presence entities", { domains: ["person", "device_tracker", "binary_sensor"] })),
      this.conditionalCard("Time window blocker", { [`${section}.time_start`]: null, [`${section}.time_end`]: null }, `<div class="settings-grid">${this.textField(`${section}.time_start`, "Start", "22:00:00")}${this.textField(`${section}.time_end`, "End", "06:00:00")}${this.weekdayField(`${section}.weekdays`)}</div>`),
      this.conditionalCard("Home Mode blocker", { [`${section}.mode_values`]: [] }, this.listField(`${section}.mode_values`, "Blocked Home Mode values")),
      this.conditionalCard("Custom Home Assistant condition", { [`${section}.custom_conditions`]: [] }, this.jsonPathField(`${section}.custom_conditions`, "Conditions")),
    ];
    if (!turningOff) cards.push(this.conditionalCard("Manual-off latch", { [`${section}.manual_off`]: false }, '<p class="muted-text">Block Activation after a physical manual off until the configured reset behavior clears it.</p>'));
    if (turningOff) {
      cards.push(this.conditionalCard("Pre-existing device blocker", { [`${section}.preexisting_on`]: false }, '<p class="muted-text">Block Turn Off while the room is preserving devices that were already on.</p>'));
      cards.push(this.conditionalCard("Pending-stay blocker", { [`${section}.stays_pending`]: false }, '<p class="muted-text">Block Turn Off while a motion or contact stay timer remains pending.</p>'));
    }
    return `<section class="section-heading"><h3>${label} blockers</h3><p>Each enabled blocker is evaluated authoritatively by the server.</p></section>${cards.join("")}${this.jsonEditor(section, `${label} blockers`, "Exact normalized blocker document.")}`;
  }

  renderConditionsPanel() {
    const fields = [
      this.booleanField("behavior.activate_even_if_partial", "Activate even if partially on"),
      this.booleanField("behavior.turn_off_even_if_partial", "Turn off even if partially off"),
      this.booleanField("behavior.activate_only_triggering_switch", "Activate only triggering switch"),
      this.booleanField("behavior.force_all", "Force every participating device"),
      this.booleanField("behavior.manual_off_lockout", "Manual-off lockout"),
      this.booleanField("behavior.manual_off_reset_on_profile_change", "Reset manual-off on profile change"),
      this.booleanField("behavior.manual_level_override", "Manual-level override"),
      this.booleanField("behavior.manual_level_physical_only", "Physical-only manual-level detection"),
      this.booleanField("behavior.wait_for_both", "Wait for both motion and contact"),
      this.booleanField("behavior.block_while_stays_pending", "Block while stay timers are pending"),
      this.booleanField("behavior.preserve_preexisting_on", "Preserve pre-existing on devices"),
      this.booleanField("behavior.adjust_on_profile_change", "Adjust active room on profile change"),
      this.numberField("behavior.grace_seconds", "Manual-change grace period (seconds)"),
    ].join("");
    const advanced = [
      this.conditionalCard("Additional Activation conditions", { "advanced.activation_conditions": [] }, this.jsonPathField("advanced.activation_conditions", "Conditions")),
      this.conditionalCard("Additional Turn Off conditions", { "advanced.off_conditions": [] }, this.jsonPathField("advanced.off_conditions", "Conditions")),
      this.conditionalCard("Activation disable / re-enable latch", { "advanced.disable_activation_triggers": [], "advanced.enable_activation_triggers": [] }, `<div class="settings-grid">${this.jsonPathField("advanced.disable_activation_triggers", "Disable triggers")}${this.jsonPathField("advanced.enable_activation_triggers", "Required re-enable triggers")}</div>`),
      this.conditionalCard("Turn Off disable / re-enable latch", { "advanced.disable_off_triggers": [], "advanced.enable_off_triggers": [] }, `<div class="settings-grid">${this.jsonPathField("advanced.disable_off_triggers", "Disable triggers")}${this.jsonPathField("advanced.enable_off_triggers", "Required re-enable triggers")}</div>`),
      this.conditionalCard("Additional Activation triggers", { "advanced.activation_triggers": [] }, this.jsonPathField("advanced.activation_triggers", "Triggers")),
      this.conditionalCard("Additional Turn Off triggers", { "advanced.off_triggers": [] }, this.jsonPathField("advanced.off_triggers", "Triggers")),
      this.conditionalCard("Capture triggers", { "advanced.capture_triggers": [] }, this.jsonPathField("advanced.capture_triggers", "Triggers")),
    ].join("");
    return `${this.renderBlockerCards("activation_blockers", false)}${this.renderBlockerCards("off_blockers", true)}<section class="section-heading"><h3>Latches and native Home Assistant rules</h3></section>${advanced}${this.jsonEditor("advanced", "Advanced rules", "Exact normalized trigger and condition document.")}<section class="card"><h3>Partial state and manual overrides</h3><div class="settings-grid">${fields}</div></section>`;
  }

  renderProfilesPanel() {
    const periodEditor = this.room.profile_strategy === "period"
      ? `<section class="card"><h3>Day Groups</h3><p class="muted-text">Map stable group IDs to names and weekdays.</p><textarea class="json-editor compact-json" data-draft data-json-section="day_groups" spellcheck="false">${escapeHtml(JSON.stringify(this.room.config.day_groups, null, 2))}</textarea></section><section class="card"><h3>Lighting periods</h3><p class="muted-text">Configure fixed-time, sunrise, or sunset starts and the profile used by each day group.</p><textarea class="json-editor compact-json" data-draft data-json-section="periods" spellcheck="false">${escapeHtml(JSON.stringify(this.room.config.periods, null, 2))}</textarea></section>`
      : `<section class="card"><h3>${this.room.profile_strategy === "mode" ? "Mode profiles" : "Single default profile"}</h3><p class="muted-text">${this.room.profile_strategy === "mode" ? "Use Devices and modes to add arbitrary values and edit independent device rows." : "This room uses the default device profile below for every Activation."}</p></section>`;
    return `${this.renderDefaultDeviceTable()}${periodEditor}${this.jsonEditor("profiles", "All profile records", "Arbitrary named and time-period profiles, preset-off targets, and the Create Transition source record.")}<section class="card"><h3>Capture and re-capture</h3><p class="safety-note">Capture saves profile values immediately; it does not save unrelated draft fields.</p><div class="actions"><button id="capture-act" type="button">Capture Activation profile</button><button id="capture-off" type="button" class="secondary">Capture preset-off profile</button></div></section>`;
  }

  renderTransitionsPanel() {
    const offMethod = this.configValue("behavior.off_method");
    return `<section class="card"><h3>Command timing</h3><div class="settings-grid">${this.numberField("behavior.activation_delay", "Activation delay (seconds)")}${this.numberField("behavior.off_delay", "Turn-off delay (seconds)")}</div></section>
      ${this.conditionalCard("Native device fade", { "behavior.fade_seconds": 0 }, this.numberField("behavior.fade_seconds", "Fade seconds", 0, 86400, 0.1), "Sent once to compatible devices; distinct from app-driven transitions.")}
      ${this.conditionalCard("App-driven Activation transition", { "behavior.use_transition_for_activation": false }, `<div class="settings-grid">${this.selectField("behavior.transition_mode", "Implementation", ["native", "stepped"])}${this.numberField("behavior.transition_seconds", "Duration seconds", 0, 86400, 0.1)}${this.numberField("behavior.transition_interval", "Step interval seconds", 0.1, 3600, 0.1)}</div>`)}
      <section class="card"><h3>Turn Off method</h3><label class="setting"><span>Method</span><select data-draft data-config-path="behavior.off_method" data-show-controller="off-method">${this.optionList(["off", "restore", "preset"], offMethod)}</select></label><div class="conditional-body" data-show-group="off-method" data-show-values="preset" ${offMethod === "preset" ? "" : "hidden"}><div class="settings-grid">${this.numberField("behavior.off_transition_seconds", "Preset transition duration", 0, 86400, 0.1)}${this.numberField("behavior.off_transition_interval", "Preset transition interval", 0.1, 3600, 0.1)}${this.textField("behavior.off_transition_stop_entity", "Stop helper", "input_boolean.stop_transition")}</div></div><p class="muted-text" data-show-group="off-method" data-show-values="restore" ${offMethod === "restore" ? "" : "hidden"}>Restore uses the room's captured pre-activation snapshot.</p></section>
      ${this.conditionalCard("Create Transition", { "scene_transition.enabled": false }, `<div class="settings-grid">${this.numberField("scene_transition.duration", "Duration seconds", 0, 86400, 0.1)}${this.numberField("scene_transition.interval", "Step interval seconds", 0.1, 3600, 0.1)}${this.textField("scene_transition.stop_entity", "Stop helper")}</div><p class="safety-note">Capture the reserved source T from Profiles, periods, and capture. The destination is the active normal profile.</p>`)}
      ${this.jsonEditor("scene_transition", "Create Transition record", "Exact source, active destination, duration, interval, and stop helper.")}`;
  }

  renderActivatorPanel() {
    const indicator = this.configValue("behavior.indicator");
    return `<section class="card"><h3>Indicator</h3><div class="settings-grid"><label class="setting"><span>Method</span><select data-draft data-config-path="behavior.indicator" data-show-controller="indicator">${this.optionList(["last_command", "all_on", "any_on", "all_set"], indicator)}</select></label>${this.entityListField("behavior.all_off_entities", "All-off indicator entities")}</div><div class="conditional-body" data-show-group="indicator" data-show-values="all_on,any_on,all_set" ${indicator === "last_command" ? "hidden" : ""}>${this.entityListField("behavior.indicator_entities", "Additional indicator-only entities")}</div></section>
      ${this.conditionalCard("Room Lights Activator", { "behavior.create_activator": false }, `<div class="settings-grid">${this.textField("behavior.activator_name", "Activator name")}${this.selectField("behavior.activator_type", "Capability type", ["switch", "dimmer", "bulb", "full", "shade"])}${this.booleanField("behavior.activator_ignore_activation_conditions", "Bypass Activation conditions")}${this.booleanField("behavior.activator_ignore_off_conditions", "Bypass Turn Off conditions")}</div>${this.conditionalCard("Confirmed group transport", { "behavior.activator_group_on": false }, `<div class="settings-grid">${this.textField("behavior.zigbee_group_entity", "Home Assistant group entity")}${this.entityListField("behavior.zigbee_group_members", "Confirmed group members")}</div><p class="safety-note">A Home Assistant group call is only a transport selection; it is not radio-level Zigbee Group Messaging proof.</p>`)}`)}
      <section class="card"><h3>Capture surface</h3>${this.booleanField("behavior.create_capture_device", "Create the room Capture button")}</section>`;
  }

  renderDiagnosticsPanel() {
    const diagnosticText = this.diagnostics ? `<pre>${escapeHtml(JSON.stringify(this.diagnostics, null, 2))}</pre>` : '<p class="muted-text">Load shared-device ownership, command origins, conflicts, timers, and controller state.</p>';
    const apps = (this.importPreview?.apps || []).map((app) => `<option value="${escapeHtml(app.app_id)}" ${this.hubitatDraft?.appId === app.app_id ? "selected" : ""}>${escapeHtml(app.app_id)} — ${escapeHtml(app.kind || "unsupported")}</option>`).join("");
    const preview = this.importPreview ? `<section class="review"><h4>Hubitat import review</h4><pre>${escapeHtml(JSON.stringify(this.importPreview, null, 2))}</pre>${this.importPreview.candidate ? '<button id="hubitat-confirm" type="button">Create paused import</button>' : ""}</section>` : "";
    return `<section class="card"><h3>Runtime tests</h3><p class="safety-note">These actions run immediately and never save the draft.</p><div class="actions wrap">${["activate", "turn_off", "evaluate", "stop_transition", "enable", "disable"].map((action) => `<button type="button" data-test="${action}" class="${["activate", "turn_off"].includes(action) ? "" : "secondary"}">${action.replaceAll("_", " ")}</button>`).join("")}</div></section>
      <section class="card"><div class="section-title"><div><h3>Diagnostics</h3><p>Shared commands are serialized in request order; latest completed command wins and there is no hidden priority.</p></div><button id="load-diagnostics" type="button" class="secondary">Load diagnostics</button></div>${diagnosticText}</section>
      <section class="card"><h3>Room maintenance</h3><div class="actions wrap"><button id="clone" type="button" class="secondary">Clone paused</button><button id="export" type="button" class="secondary">Export</button><button id="delete" type="button" class="danger">Delete room</button></div><details><summary>Import Room Lighting export</summary><textarea id="room-import" class="json-editor" placeholder="Paste exported room JSON"></textarea><button id="import-room" type="button">Import paused</button></details></section>
      <section class="card"><h3>Hubitat import review</h3><p>Paste an Export/Import/Clone document, explicitly map device IDs, review warnings, then create the room paused.</p><label class="setting"><span>Hubitat export</span><textarea id="hubitat-import" rows="8">${escapeHtml(this.hubitatDraft?.payload || "")}</textarea></label><label class="setting"><span>Child app</span><select id="hubitat-app"><option value="">Auto-select when only one</option>${apps}</select></label><label class="setting"><span>Device mapping JSON</span><textarea id="hubitat-map" rows="5">${escapeHtml(this.hubitatDraft?.mappingText || "{}")}</textarea></label><button id="hubitat-preview" type="button" class="secondary">Preview import</button>${preview}</section>`;
  }

  renderRoomV4() {
    const tabs = [
      ["overview", "Overview"], ["devices", "Devices and modes"], ["activation", "Activation"],
      ["turn_off", "Turn off"], ["conditions", "Conditions and overrides"],
      ["profiles", "Profiles, periods, capture"], ["transitions", "Transitions"],
      ["activator", "Activator and indicator"], ["diagnostics", "Diagnostics and maintenance"],
    ];
    return `<header class="topbar"><div><h2>${escapeHtml(this.room.name)}</h2><p>One room subentry in the Room Lighting workspace. Unmapped Home Mode values stay inert.</p></div><div class="actions"><span id="dirty-marker" class="dirty" ${this.dirty ? "" : "hidden"}>Unsaved changes</span><button id="reload" class="secondary">Reload</button><button id="validate" class="secondary">Validate draft</button><button id="save" ${this.saving ? "disabled" : ""}>Save room</button></div></header>
      <div id="status-line">${this.error ? `<span class="error">${escapeHtml(this.error)}</span>` : this.notice ? `<span class="notice">${escapeHtml(this.notice)}</span>` : ""}</div>
      <nav class="tabs" aria-label="Room configuration sections">${tabs.map(([key, label]) => `<button type="button" data-tab="${key}" class="${key === this.activeTab ? "selected" : ""}">${label}</button>`).join("")}</nav>
      ${this.tabPanel("overview", this.renderOverviewPanel())}
      ${this.tabPanel("devices", this.renderDevicesPanel())}
      ${this.tabPanel("activation", this.renderActivationPanel())}
      ${this.tabPanel("turn_off", this.renderTurnOffPanel())}
      ${this.tabPanel("conditions", this.renderConditionsPanel())}
      ${this.tabPanel("profiles", this.renderProfilesPanel())}
      ${this.tabPanel("transitions", this.renderTransitionsPanel())}
      ${this.tabPanel("activator", this.renderActivatorPanel())}
      ${this.tabPanel("diagnostics", this.renderDiagnosticsPanel())}`;
  }

  workspaceStyles() {
    return `.sidebar-title{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:0 10px 24px}.sidebar-title h1{margin:0}.icon-button{display:grid;place-items:center;width:34px;height:34px;padding:0;border-radius:50%;font-size:22px;line-height:1}.no-rooms{display:block;margin:10px;color:var(--secondary-text-color)}.scope-card .section-title{align-items:flex-end}.scope-card #device-filter{width:min(320px,100%)}.scope-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px;max-height:320px;overflow:auto;margin-top:16px;padding:2px}.scope-option{align-items:flex-start;padding:10px;border:1px solid var(--divider-color);border-radius:9px;cursor:pointer}.scope-option:hover{border-color:var(--primary-color)}.scope-option>span{display:flex;flex-direction:column;gap:3px;min-width:0;flex:1}.scope-option strong,.scope-option small{overflow-wrap:anywhere}.scope-option small,.muted-text{color:var(--secondary-text-color)}.safety-note{color:var(--secondary-text-color);font-size:13px;margin:14px 0 0}.create-wrap{display:grid;place-items:start center;padding-top:8vh}.create-card{width:min(560px,100%)}.create-card h2{margin:0 0 8px}.create-card>p{color:var(--secondary-text-color)}.create-card form{display:grid;gap:16px;margin-top:24px}.create-card form>label{display:flex;flex-direction:column;align-items:stretch}.create-card .actions{justify-content:flex-end}.empty-stack{flex-direction:column}[hidden]{display:none!important}.tabs{display:flex;gap:6px;overflow:auto;padding:4px 0 8px}.tabs button{white-space:nowrap;background:transparent;color:var(--secondary-text-color);border:1px solid var(--divider-color)}.tabs button.selected{color:var(--primary-color);border-color:var(--primary-color);background:color-mix(in srgb,var(--primary-color) 10%,transparent)}.dirty{align-self:center;color:var(--warning-color,#ed6c02);font-size:12px;font-weight:700}.json-editor,textarea{width:100%;border:1px solid var(--divider-color);border-radius:8px;background:var(--input-fill-color,var(--primary-background-color));color:var(--primary-text-color);padding:10px;font:13px ui-monospace,SFMono-Regular,Consolas,monospace}.json-editor{min-height:220px;margin-top:12px}.section-heading{margin:28px 4px 8px}.section-heading h3{margin:0}.section-heading p{margin:5px 0 0;color:var(--secondary-text-color)}.means-card{border:1px solid var(--divider-color);box-shadow:none}.means-toggle{align-items:flex-start;cursor:pointer}.means-toggle>span{display:flex;flex-direction:column;gap:3px}.means-toggle small{color:var(--secondary-text-color);font-weight:400}.conditional-body{margin-top:16px;padding-top:16px;border-top:1px solid var(--divider-color)}.expert-editor{border-top:0;padding:16px}.expert-editor>summary{font-size:14px}.expert-editor .json-editor{min-height:180px}select[multiple]{min-height:104px}.settings-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}.setting{display:flex;flex-direction:column;align-items:stretch;gap:5px}.setting.toggle{flex-direction:row;align-items:flex-start}.setting.toggle>span{display:flex;flex-direction:column}.setting small{color:var(--secondary-text-color)}.actions.wrap{flex-wrap:wrap}.danger{background:var(--error-color,#db4437)}button.tiny{padding:5px 8px;font-size:11px}.suggestions{grid-column:1/-1;border:1px solid var(--divider-color);border-radius:9px;padding:12px}.suggestions ul{columns:2}.review pre,pre{max-height:420px;overflow:auto;background:var(--code-editor-background-color,var(--primary-background-color));padding:12px;border-radius:8px;white-space:pre-wrap}.area-actions{grid-column:1/-1}@media(max-width:900px){.tabs{position:sticky;top:0;z-index:5;background:var(--primary-background-color)}.settings-grid{grid-template-columns:1fr}.suggestions ul{columns:1}.means-card{padding:16px}}`;
  }

  styles() {
    return `:host{display:block;color:var(--primary-text-color);background:var(--primary-background-color);min-height:100vh;font-family:var(--paper-font-body1_-_font-family,system-ui,sans-serif)}*{box-sizing:border-box}.app{display:grid;grid-template-columns:230px minmax(0,1fr);min-height:100vh}aside{padding:24px 14px;background:var(--sidebar-background-color,var(--card-background-color));border-right:1px solid var(--divider-color);position:sticky;top:0;height:100vh;overflow:auto}aside h1{font-size:20px;margin:0 10px 28px}aside p{margin:0 10px 8px;color:var(--secondary-text-color);font-size:12px;text-transform:uppercase;letter-spacing:.08em}.room-button{display:flex;flex-direction:column;gap:3px;width:100%;padding:11px 12px;margin:3px 0;border:0;border-radius:10px;text-align:left;background:transparent;color:inherit;cursor:pointer}.room-button:hover,.room-button.selected{background:color-mix(in srgb,var(--primary-color) 16%,transparent)}.room-button small{color:var(--secondary-text-color)}main{padding:24px;min-width:0}.topbar{display:flex;justify-content:space-between;gap:20px;align-items:flex-start;margin-bottom:14px}.topbar h2{margin:0;font-size:28px}.topbar p,.section-title p,.advanced p{margin:5px 0 0;color:var(--secondary-text-color)}.actions{display:flex;gap:8px}button{border:0;border-radius:9px;padding:10px 16px;background:var(--primary-color);color:var(--text-primary-color,#fff);font-weight:600;cursor:pointer}button.secondary{background:transparent;color:var(--primary-color);border:1px solid var(--primary-color)}button:disabled{opacity:.55;cursor:default}.card{background:var(--card-background-color);border-radius:14px;padding:20px;margin:16px 0;box-shadow:var(--ha-card-box-shadow,0 2px 8px rgba(0,0,0,.12))}.card h3{margin:0 0 14px}.basics{display:grid;grid-template-columns:repeat(3,minmax(180px,1fr));gap:14px}.basics h3,.summary{grid-column:1/-1}label{display:flex;gap:8px;align-items:center}label>span{color:var(--secondary-text-color);font-size:12px}.basics label{display:flex;flex-direction:column;align-items:stretch}.basics input,.basics select,.add-mode input{width:100%}.summary{display:flex;gap:8px;flex-wrap:wrap}.summary span,.badge{padding:4px 8px;border-radius:999px;background:color-mix(in srgb,var(--primary-color) 12%,transparent);font-size:12px}.section-title,.advanced{display:flex;justify-content:space-between;align-items:center;gap:20px}.add-mode{display:flex;gap:8px;min-width:320px}input,select{border:1px solid var(--divider-color);border-radius:7px;background:var(--input-fill-color,var(--primary-background-color));color:var(--primary-text-color);padding:8px;font:inherit}.table-wrap{overflow:auto;margin:18px -20px -20px;border-radius:0 0 14px 14px}table{border-collapse:separate;border-spacing:0;min-width:100%;width:max-content;max-width:none}th,td{border-top:1px solid var(--divider-color);border-right:1px solid var(--divider-color);vertical-align:top;padding:12px;width:300px;max-width:300px}thead th{position:sticky;top:0;z-index:3;background:var(--card-background-color);text-align:left}thead th small{display:block;color:var(--secondary-text-color);font-weight:400;margin-top:4px;overflow-wrap:anywhere}.mode-head,.mode-cell{position:sticky;left:0;z-index:2;background:var(--card-background-color);width:230px;max-width:230px}.mode-head{z-index:4}.mode-row.inactive td{opacity:.62}.mode-toggle{justify-content:flex-start;font-size:16px}.badges{display:flex;flex-wrap:wrap;gap:4px;margin:8px 0 14px}.badge.current{background:color-mix(in srgb,#2e7d32 20%,transparent)}.badge.warn{background:color-mix(in srgb,#ed6c02 22%,transparent)}.badge.muted{background:var(--divider-color)}.stay-row{display:grid;grid-template-columns:1fr 76px;gap:6px;align-items:end;margin:9px 0}.stay-row>label{font-size:12px}.checks{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:10px}.checks label{font-size:12px}.mini{display:flex;flex-direction:column;align-items:stretch;gap:3px;min-width:70px}.mini.wide{width:100%;margin:7px 0}.mini input,.mini select{width:100%;padding:6px}.target-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:7px}details{border-top:1px solid var(--divider-color);padding-top:8px;margin-top:8px}summary{cursor:pointer;color:var(--primary-color);font-size:13px;font-weight:600}.empty{display:flex;align-items:center;justify-content:center;gap:10px;min-height:55vh;color:var(--secondary-text-color)}.empty.compact{min-height:140px}.spinner{display:inline-block;width:18px;height:18px;border:2px solid var(--divider-color);border-top-color:var(--primary-color);border-radius:50%;animation:spin .8s linear infinite}.error{color:var(--error-color,#db4437)}.notice{color:var(--success-color,#2e7d32)}#status-line{min-height:22px}@keyframes spin{to{transform:rotate(360deg)}}@media(max-width:900px){.app{grid-template-columns:1fr}aside{height:auto;position:static;border-right:0;border-bottom:1px solid var(--divider-color);display:flex;gap:6px;overflow:auto;padding:12px}aside h1,aside p{display:none}.room-button{min-width:160px}.basics{grid-template-columns:1fr}.topbar,.section-title,.advanced{flex-direction:column;align-items:stretch}.add-mode{min-width:0}main{padding:14px}}`;
  }
}

if (!customElements.get("room-lighting-panel")) {
  customElements.define("room-lighting-panel", RoomLightingPanel);
}
