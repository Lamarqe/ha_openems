/**
 * Dashboard cards of the OpenEMS integration, loaded by the integration itself.
 *
 * A card has one explicitly selected device per role (e.g. charging station and
 * charging controller). It finds the entities by device and translation key, so
 * they can be renamed, and builds its content from built-in Home Assistant cards.
 */

const PLATFORM = "openems";

// Only the names and the description of the cards are translated here: Home
// Assistant reads them when the file is loaded, before translations are available. All other texts are
// translations of Home Assistant or names and states of the entities.
const CARD_NAMES = {
  en: {
    "openems-evcs-card": "OpenEMS charging station (EVCS)",
    "openems-evse-card": "OpenEMS charging station (EVSE)",
    "openems-grid-optimized-charge-card": "OpenEMS grid optimized charge",
    "openems-emergency-reserve-card": "OpenEMS emergency capacity reserve",
    "openems-heating-element-card": "OpenEMS heating element",
    "openems-heat-pump-card": "OpenEMS heat pump",
  },
  de: {
    "openems-evcs-card": "OpenEMS Ladestation (EVCS)",
    "openems-evse-card": "OpenEMS Ladestation (EVSE)",
    "openems-grid-optimized-charge-card": "OpenEMS Netzdienliche Beladung",
    "openems-emergency-reserve-card": "OpenEMS Notstromreserve",
    "openems-heating-element-card": "OpenEMS Heizstab",
    "openems-heat-pump-card": "OpenEMS Wärmepumpe",
  },
};

// followed by the names of the components
const CARD_DESCRIPTION = {
  en: "Status and settings. Required OpenEMS components:",
  de: "Status und Einstellungen. Benötigte OpenEMS-Komponenten:",
};

const browserLanguage = navigator.language.split("-")[0];
const LANGUAGE = browserLanguage in CARD_NAMES ? browserLanguage : "en";

/** Return the entity IDs of a device by "<domain>.<translation key>". */
function deviceEntities(hass, deviceId) {
  const entities = {};
  for (const entity of Object.values(hass.entities)) {
    if (entity.platform === PLATFORM && entity.device_id === deviceId) {
      const domain = entity.entity_id.split(".")[0];
      entities[`${domain}.${entity.translation_key}`] = entity.entity_id;
    }
  }
  return entities;
}

/**
 * Return the alias of a component, undefined if it has none.
 *
 * Components are child devices, which have no model: Home Assistant shows the
 * one of the parent device. The alias is part of the name set by the
 * integration, e.g. "ess0 (Speichersystem)".
 */
const componentAlias = (device) => device.name?.match(/^\S+ \((.*)\)$/)?.[1];

/** Return the select options of the devices matching a device role. */
function deviceOptions(hass, { entities: requiredKeys, deviceName }) {
  const keysByDevice = new Map();
  for (const entity of Object.values(hass.entities)) {
    if (entity.platform !== PLATFORM || !entity.device_id) continue;
    if (!keysByDevice.has(entity.device_id)) {
      keysByDevice.set(entity.device_id, new Set());
    }
    const domain = entity.entity_id.split(".")[0];
    keysByDevice
      .get(entity.device_id)
      .add(`${domain}.${entity.translation_key}`);
  }
  return [...keysByDevice]
    .filter(
      ([deviceId, keys]) =>
        hass.devices[deviceId] &&
        requiredKeys.every((key) => keys.has(key)) &&
        (!deviceName || deviceName.test(hass.devices[deviceId].name ?? "")),
    )
    .map(([deviceId]) => {
      const device = hass.devices[deviceId];
      const edge = hass.devices[device.parent_device_id];
      // the name of the edge distinguishes the components of several systems
      const label = [edge, device]
        .map((entry) => entry?.name_by_user || entry?.name)
        .filter(Boolean)
        .join(" ");
      return { value: deviceId, label };
    })
    .sort((a, b) => a.label.localeCompare(b.label));
}

/**
 * Return the devices to preselect in a new card by role, {} if there are none.
 *
 * Devices of two roles have to belong together, e.g. a charging station and its
 * controller. The registry does not have this relation. So they are only
 * selected if they are the only match on their edge, or the only match with the
 * same alias.
 */
function suggestedDevices(hass, deviceRoles) {
  const [first, second] = Object.entries(deviceRoles).map(([name, role]) => ({
    name,
    devices: deviceOptions(hass, role).map(({ value }) => hass.devices[value]),
  }));
  if (!second) {
    return first.devices.length ? { [first.name]: first.devices[0].id } : {};
  }
  const sameEdge = first.devices.flatMap((a) =>
    second.devices
      .filter((b) => a.parent_device_id === b.parent_device_id)
      .map((b) => [a, b]),
  );
  const sameAlias = sameEdge.filter(
    ([a, b]) => componentAlias(a) && componentAlias(a) === componentAlias(b),
  );
  for (const pairs of [sameAlias, sameEdge]) {
    const unique = pairs.find(
      ([a, b]) => pairs.filter(([c, d]) => a === c || b === d).length === 1,
    );
    if (unique) {
      return { [first.name]: unique[0].id, [second.name]: unique[1].id };
    }
  }
  return {};
}

/** Base class: resolves the devices and renders the built-in cards. */
class OpenEMSCard extends HTMLElement {
  // config key -> how to select the device:
  //   component: name of the OpenEMS component, shown in the label
  //   entities: entities a device must have to be offered
  //   deviceName: optional pattern of the device name, which starts with the
  //     name of the component
  static deviceRoles = {};

  static getConfigElement() {
    const editor = document.createElement("openems-card-editor");
    editor.deviceRoles = this.deviceRoles;
    return editor;
  }

  /** Return the initial configuration, also used for the preview. */
  static getStubConfig(hass) {
    return suggestedDevices(hass, this.deviceRoles);
  }

  static get description() {
    const components = Object.values(this.deviceRoles).map(
      ({ component }) => component,
    );
    return `${CARD_DESCRIPTION[LANGUAGE]} ${components.join(", ")}`;
  }

  setConfig(config) {
    if (!config) throw new Error("Invalid configuration");
    this._config = config;
    this._signature = undefined;
    this._update();
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
  }

  getCardSize() {
    return this._card?.getCardSize?.() ?? 6;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  _update() {
    if (!this._hass || !this._config) return;
    const hass = this._hass;

    // the entity registry changes rarely, state updates only need the new hass
    if (
      this._signature !== undefined &&
      this._entities === hass.entities &&
      this._devices === hass.devices &&
      this._localize === hass.localize
    ) {
      if (this._card) this._card.hass = hass;
      return;
    }
    this._entities = hass.entities;
    this._devices = hass.devices;
    // changes with the language and when translations have been loaded
    this._localize = hass.localize;

    const cardConfig = this._cardConfig();
    const signature = JSON.stringify(cardConfig);
    if (signature === this._signature) {
      if (this._card) this._card.hass = hass;
      return;
    }
    this._signature = signature;
    this._render(cardConfig, signature);
  }

  async _render(cardConfig, signature) {
    const helpers = await window.loadCardHelpers();
    // the configuration changed while the helpers were loading
    if (signature !== this._signature) return;
    this._card = helpers.createCardElement(cardConfig);
    this._card.hass = this._hass;
    this.replaceChildren(this._card);
  }

  _heading(role, icon) {
    const device = this._hass.devices[this._config[role]];
    const heading =
      componentAlias(device) || device.name_by_user || device.name;
    return { type: "heading", icon, heading };
  }

  _cardConfig() {
    const roles = Object.keys(this.constructor.deviceRoles);
    if (roles.some((role) => !this._hass.devices[this._config[role]])) {
      const hint = this._hass.localize(
        "ui.components.device-picker.placeholder",
      );
      return {
        type: "markdown",
        content: `${this.constructor.description}\n\n${hint}`,
      };
    }
    const missing = [];
    const entities = {};
    for (const role of roles) {
      const found = deviceEntities(this._hass, this._config[role]);
      entities[role] = (key) => {
        if (!found[key]) missing.push(key);
        return found[key];
      };
    }
    const cards = this.buildCards(entities).filter(Boolean);
    if (missing.length) {
      const label = this._hass.localize("ui.card.common.entity_not_found");
      const keys = [...new Set(missing)].map((key) => `\`${key}\``);
      cards.push({ type: "markdown", content: `${label}: ${keys.join(", ")}` });
    }
    return { type: "vertical-stack", cards };
  }

  /**
   * Return the card for a limit: its row, and a row to set the limit to 0.
   *
   * 0 may be below the minimum of the number entity, so it is written as
   * component property. The second row is only shown while the limit is set.
   */
  _limit(entity, icon, property, visibility) {
    const card = rows([{ entity, icon }], visibility);
    const state = this._hass.states[entity];
    if (!card || !state) return card;
    card.entities.push({
      type: "conditional",
      conditions: [{ condition: "numeric_state", entity, above: 0 }],
      row: {
        type: "button",
        icon: "mdi:lock-reset",
        // the name shows what is disabled
        name: this._hass.formatEntityName(state, { type: "entity" }),
        action_name: this._hass.localize("ui.common.disable"),
        tap_action: {
          action: "perform-action",
          perform_action: "openems.update_component_config",
          data: {
            device_id: this._config.controller_device,
            properties: { [property]: 0 },
          },
        },
      },
    });
    return card;
  }
}

/** Return an entities card with the existing entities, undefined if there are none. */
function rows(entities, visibility) {
  const existing = entities.filter((row) => row.entity);
  return existing.length
    ? {
        type: "entities",
        show_header_toggle: false,
        entities: existing.map((row) => ({ name: { type: "entity" }, ...row })),
        ...(visibility && { visibility }),
      }
    : undefined;
}

/** Return a tile to select one of the options. */
const optionSelect = (
  entity,
  options,
  { style = "buttons", visibility } = {},
) =>
  entity && {
    type: "tile",
    entity,
    name: { type: "entity" },
    features: [{ type: "select-options", style, options }],
    ...(visibility && { visibility }),
  };

const whenState = (entity, state) =>
  entity ? [{ condition: "state", entity, state }] : [];

class OpenEMSEvcsCard extends OpenEMSCard {
  static deviceRoles = {
    evcs_device: {
      component: "evcs",
      entities: ["sensor.status", "sensor.energy_session"],
    },
    controller_device: {
      component: "ctrlEvcs",
      entities: ["select.charge_mode", "switch.enabled_charging"],
    },
  };

  buildCards({ evcs_device: evcs, controller_device: controller }) {
    const enabled = controller("switch.enabled_charging");
    const chargeMode = controller("select.charge_mode");
    const whenEnabled = whenState(enabled, "on");
    const whenForced = [
      ...whenEnabled,
      ...whenState(chargeMode, "force_charge"),
    ];
    const whenExcess = [
      ...whenEnabled,
      ...whenState(chargeMode, "excess_power"),
    ];

    return [
      this._heading("evcs_device", "mdi:ev-station"),
      rows([{ entity: enabled, icon: "mdi:ev-station" }]),
      rows(
        [
          { entity: evcs("sensor.status") },
          { entity: evcs("sensor.set_charge_power_limit") },
          { entity: evcs("sensor.charge_power") },
          { entity: evcs("sensor.energy_session") },
        ],
        whenEnabled,
      ),
      optionSelect(chargeMode, ["force_charge", "excess_power"], {
        visibility: whenEnabled,
      }),
      rows(
        [
          {
            entity: controller("number.force_charge_min_power"),
            icon: "mdi:arrow-collapse-up",
          },
        ],
        whenForced,
      ),
      this._limit(
        controller("number.default_charge_min_power"),
        "mdi:arrow-collapse-down",
        "defaultChargeMinPower",
        whenExcess,
      ),
      optionSelect(controller("select.priority"), ["car", "storage"], {
        visibility: whenExcess,
      }),
      this._limit(
        controller("number.energy_session_limit"),
        "mdi:arrow-collapse-up",
        "energySessionLimit",
        whenEnabled,
      ),
    ];
  }
}

class OpenEMSEvseCard extends OpenEMSCard {
  static deviceRoles = {
    evcs_device: {
      component: "evcs",
      entities: ["sensor.active_power"],
      // meters and inverters have an active power, too
      deviceName: /^evcs\d+\b/,
    },
    controller_device: {
      component: "ctrlEvseSingle",
      entities: ["select.mode", "sensor.state_machine", "sensor.actual_mode"],
    },
  };

  buildCards({ evcs_device: evcs, controller_device: controller }) {
    // "State machine" is not a helpful name here
    const status = this._hass.localize(
      "component.openems.entity.sensor.status.name",
    );

    return [
      this._heading("controller_device", "mdi:ev-station"),
      rows([
        {
          entity: controller("sensor.state_machine"),
          ...(status && { name: status }),
        },
      ]),
      // the names of the modes are too long for buttons
      optionSelect(
        controller("select.mode"),
        ["zero", "surplus", "minimum", "force"],
        { style: "dropdown" },
      ),
      rows([
        { entity: controller("sensor.actual_mode") },
        { entity: evcs("sensor.active_power") },
        { entity: controller("sensor.session_energy") },
      ]),
      this._limit(
        controller("number.manual_energy_session_limit"),
        "mdi:arrow-collapse-down",
        "manualEnergySessionLimit",
      ),
      optionSelect(controller("select.phase_switching"), [
        "automatic",
        "force_single_phase",
        "force_three_phase",
      ]),
    ];
  }
}

class OpenEMSGridOptimizedChargeCard extends OpenEMSCard {
  static deviceRoles = {
    device: {
      component: "ctrlGridOptimizedCharge",
      entities: ["select.mode", "sensor.delay_charge_state"],
    },
  };

  buildCards({ device }) {
    const mode = device("select.mode");
    const targetMinute = device("sensor.target_minute");
    const targetState = this._hass.states[targetMinute];
    const name =
      targetState &&
      this._hass.formatEntityName(targetState, { type: "entity" });

    return [
      this._heading("device", "mdi:transmission-tower-import"),
      rows([
        { entity: device("sensor.delay_charge_state") },
        { entity: device("sensor.delay_charge_maximum_charge_limit") },
      ]),
      // the sensor has the minute of the day, no built-in row shows it as time
      targetMinute && {
        type: "markdown",
        content:
          `{% set minute = states("${targetMinute}") | int(-1) %}` +
          `<ha-icon icon="mdi:clock"></ha-icon> ${name}: ` +
          '**{{ "%02d:%02d" | format(minute // 60, minute % 60) ' +
          'if minute >= 0 else "–" }}**',
      },
      optionSelect(mode, ["off", "automatic", "manual"]),
      optionSelect(
        device("select.delay_charge_risk_level"),
        ["low", "medium", "high"],
        { visibility: whenState(mode, "automatic") },
      ),
      rows(
        [{ entity: device("time.manual_target_time") }],
        whenState(mode, "manual"),
      ),
    ];
  }
}

class OpenEMSEmergencyReserveCard extends OpenEMSCard {
  static deviceRoles = {
    device: {
      component: "ctrlEmergencyCapacityReserve",
      entities: ["switch.is_reserve_soc_enabled", "number.reserve_soc"],
    },
  };

  buildCards({ device }) {
    const enabled = device("switch.is_reserve_soc_enabled");

    return [
      this._heading("device", "mdi:battery-lock"),
      rows([{ entity: enabled, icon: "mdi:battery-lock" }]),
      rows(
        [
          { entity: device("number.reserve_soc") },
          { entity: this._chargeFromGrid() },
        ],
        whenState(enabled, "on"),
      ),
    ];
  }

  /** Return the switch of the _meta component of the same edge, if it exists. */
  _chargeFromGrid() {
    const { devices, entities } = this._hass;
    const edge = devices[this._config.device].parent_device_id;
    return Object.values(entities).find(
      (entity) =>
        entity.platform === PLATFORM &&
        entity.translation_key === "is_ess_charge_from_grid_allowed" &&
        edge &&
        devices[entity.device_id]?.parent_device_id === edge,
    )?.entity_id;
  }
}

class OpenEMSHeatingElementCard extends OpenEMSCard {
  static deviceRoles = {
    device: {
      component: "ctrlIoHeatingElement",
      entities: ["select.mode", "select.default_level"],
    },
  };

  buildCards({ device }) {
    const mode = device("select.mode");
    const status = device("sensor.status");
    const level = { entity: device("select.default_level") };

    return [
      {
        ...this._heading("device", "mdi:heating-coil"),
        badges: status
          ? [
              {
                type: "entity",
                entity: status,
                show_state: true,
                color: "state",
              },
            ]
          : [],
      },
      rows([level], whenState(mode, "manual_on")),
      rows(
        [
          level,
          { entity: device("time.end_time") },
          { entity: device("number.min_time") },
        ],
        whenState(mode, "automatic"),
      ),
      optionSelect(mode, ["manual_off", "automatic", "manual_on"]),
    ];
  }
}

class OpenEMSHeatPumpCard extends OpenEMSCard {
  static deviceRoles = {
    device: {
      component: "ctrlIoHeatPump",
      entities: ["select.mode", "select.manual_state"],
    },
  };

  buildCards({ device }) {
    const mode = device("select.mode");
    const groups = [
      [
        "switch.automatic_recommendation_ctrl_enabled",
        "number.automatic_recommendation_surplus_power",
      ],
      [
        "switch.automatic_force_on_ctrl_enabled",
        "number.automatic_force_on_surplus_power",
        "number.automatic_force_on_soc",
      ],
      [
        "switch.automatic_lock_ctrl_enabled",
        "number.automatic_lock_grid_buy_power",
        "number.automatic_lock_soc",
      ],
      ["number.minimum_switching_time"],
    ];
    const automatic = rows(
      groups.flat().map((key) => ({ entity: device(key) })),
      whenState(mode, "automatic"),
    );
    if (automatic) {
      // a divider before each group except the first one
      const starts = new Set(groups.slice(1).map(([key]) => device(key)));
      automatic.entities = automatic.entities.flatMap((row) =>
        starts.has(row.entity) ? [{ type: "divider" }, row] : [row],
      );
    }

    return [
      this._heading("device", "mdi:heat-pump"),
      rows([{ entity: device("sensor.status") }]),
      optionSelect(mode, ["manual", "automatic"]),
      rows(
        [{ entity: device("select.manual_state") }],
        whenState(mode, "manual"),
      ),
      automatic,
    ];
  }
}

/** Editor with one select per device role, offering only matching devices. */
class OpenEMSCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = config;
    this._update();
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
  }

  _update() {
    if (!this._hass || !this._config) return;
    if (!this._form) {
      this._form = document.createElement("ha-form");
      this._form.computeLabel = (field) => {
        const label = this._hass.localize("ui.components.device-picker.device");
        return `${label} (${this.deviceRoles[field.name].component})`;
      };
      this._form.computeHelper = (field) =>
        field.selector.select.options.length
          ? undefined
          : this._hass.localize("ui.components.device-picker.no_devices");
      this._form.addEventListener("value-changed", (event) => {
        event.stopPropagation();
        this.dispatchEvent(
          new CustomEvent("config-changed", {
            bubbles: true,
            composed: true,
            detail: { config: event.detail.value },
          }),
        );
      });
      this.append(this._form);
    }
    // a new schema re-renders the form, so only create it on registry changes
    if (
      this._entities !== this._hass.entities ||
      this._devices !== this._hass.devices
    ) {
      this._entities = this._hass.entities;
      this._devices = this._hass.devices;
      this._form.schema = Object.entries(this.deviceRoles).map(
        ([name, role]) => ({
          name,
          required: true,
          selector: {
            select: {
              mode: "dropdown",
              options: deviceOptions(this._hass, role),
            },
          },
        }),
      );
    }
    this._form.hass = this._hass;
    this._form.data = this._config;
  }
}

// card type -> [class, README section]
const CARDS = {
  "openems-evcs-card": [OpenEMSEvcsCard, "ev-charging-evcs"],
  "openems-evse-card": [OpenEMSEvseCard, "ev-charging-evse"],
  "openems-grid-optimized-charge-card": [
    OpenEMSGridOptimizedChargeCard,
    "grid-optimized-charge",
  ],
  "openems-emergency-reserve-card": [
    OpenEMSEmergencyReserveCard,
    "emergency-capacity-reserve",
  ],
  "openems-heating-element-card": [
    OpenEMSHeatingElementCard,
    "heating-element",
  ],
  "openems-heat-pump-card": [OpenEMSHeatPumpCard, "sg-ready-heat-pump"],
};

if (!customElements.get("openems-card-editor")) {
  customElements.define("openems-card-editor", OpenEMSCardEditor);
  window.customCards ??= [];
  for (const [type, [cardClass, section]] of Object.entries(CARDS)) {
    customElements.define(type, cardClass);
    window.customCards.push({
      type,
      name: CARD_NAMES[LANGUAGE][type],
      description: cardClass.description,
      preview: true,
      documentationURL: `https://github.com/Lamarqe/ha_openems#${section}`,
    });
  }
}
