(() => {
  "use strict";

  const POLL_MS = 5000;
  const POLL_TIMEOUT_MS = 10000;

  // Fallback thresholds ONLY if /status doesn't carry them (older agent). The
  // server (truefan_control/policy.py THRESHOLDS) is the authoritative source.
  const DEFAULT_THRESHOLDS = {
    max_drive_c: { warm: 46, hot: 50 },
    cpu_c: { warm: 61, hot: 70 },
    nvme_c: { warm: 60, hot: 75 },
    recover: { drive: 45, cpu: 60 },
    idle_duty_percent: 22,
    warm_drive_c: 45,
    warm_duty_percent: 50,
  };
  // Mirrors policy.py WARM_HYSTERESIS_C, which /status does not report (tests/test_ui_contract.py compares them).
  const WARM_HYSTERESIS_C = 3;
  let thresholds = DEFAULT_THRESHOLDS;

  const byId = (id) => document.getElementById(id);
  const elements = {
    headline: byId("headline"),
    state: byId("safety-state"),
    reason: byId("safety-reason"),
    why: byId("safety-why"),
    duty: byId("duty-percent"),
    dutyLabel: byId("duty-label"),
    mode: byId("bmc-mode"),
    agent: byId("agent-state"),
    refresh: byId("last-refresh"),
    override: byId("override-left"),
    maxDrive: byId("temp-max-drive"),
    cpu: byId("temp-cpu"),
    avgDrive: byId("temp-avg-drive"),
    nvme: byId("temp-nvme"),
    driveGrid: byId("drive-grid"),
    driveCount: byId("drive-count"),
    driveCaption: byId("drive-caption"),
    driveEmpty: byId("drive-empty"),
    fanGrid: byId("fan-grid"),
    fanCount: byId("fan-count"),
    fanEmpty: byId("fan-empty"),
    boardFanGrid: byId("board-fan-grid"),
    boardFanCount: byId("board-fan-count"),
    backend: byId("backend-name"),
    dock: byId("dock"),
    dockToggle: byId("dock-toggle"),
    dockLock: byId("dock-lock"),
    lock: byId("control-lock"),
    lockHint: byId("lock-hint"),
    slider: byId("duty-slider"),
    sliderValue: byId("slider-value"),
    ttl: byId("ttl-seconds"),
    apply: byId("apply-duty"),
    result: byId("control-result"),
    profiles: Array.from(document.querySelectorAll("[data-profile]")),
  };

  let current = null;        // last rendered payload; null until the first answer
  let actionInFlight = false;
  let lastReadingAt = null;  // performance.now() of the last answer from /status
  let connectionLost = false;
  let overrideEndsAt = null; // on the performance.now() clock

  // Only touch the DOM on a change, so the role=status elements announce once.
  function text(element, value) {
    if (element.textContent !== String(value)) element.textContent = String(value);
  }

  function badge(element, kind, label) {
    element.className = `badge ${kind}`;
    text(element, label);
  }

  function sentenceCase(value) {
    const words = String(value || "unknown").replaceAll("-", " ").replaceAll("_", " ");
    return words.charAt(0).toUpperCase() + words.slice(1);
  }

  function object(value) {
    return value && typeof value === "object" ? value : {};
  }

  function finiteNumber(value) {
    if (value === null || value === undefined || value === "") return null;
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
  }

  const degrees = (value) => (value === null ? "--" : `${value.toFixed(1)}°`);
  const count = (number, noun) => `${number} ${noun}${number === 1 ? "" : "s"}`;

  function tier(sensorKey, value) {
    const t = thresholds[sensorKey] || DEFAULT_THRESHOLDS[sensorKey];
    if (value === null) return "";
    if (value > t.hot) return "hot";
    if (value >= t.warm) return "warm";
    return "";
  }

  function temperature(element, sensorKey, value) {
    const numeric = finiteNumber(value);
    const level = tier(sensorKey, numeric);
    element.classList.toggle("temp-hot", level === "hot");
    element.classList.toggle("temp-warm", level === "warm");
    text(element, degrees(numeric));
  }

  const isNvme = (drive) => /^nvme/i.test(drive.name || "");

  /* ---- the machine: fans and drive tiles ---- */

  const SVG = "http://www.w3.org/2000/svg";
  const BLADE = "M-4 -8C-12 -22 -8 -38 8 -41C20 -38 22 -28 16 -20C12 -14 6 -12 5 -7Z";
  const fanNodes = new Map();

  function svgNode(name, attributes) {
    const node = document.createElementNS(SVG, name);
    Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
  }

  function span(className, value) {
    const node = document.createElement("span");
    node.className = className;
    node.textContent = value;
    return node;
  }

  function createFan(name) {
    const root = document.createElement("div");
    root.className = "fan";
    const picture = svgNode("svg", { viewBox: "-50 -50 100 100", "aria-hidden": "true" });
    const rotor = svgNode("g", {});
    [0, 72, 144, 216, 288].forEach((angle) => rotor.append(svgNode("path", { transform: `rotate(${angle})`, d: BLADE })));
    picture.append(svgNode("circle", { r: 47 }), rotor, svgNode("circle", { r: 10, class: "hub" }));
    const label = document.createElement("div");
    const title = span("name", name);
    title.title = name;
    const reading = span("num", "--");
    const unit = document.createElement("small");
    unit.textContent = "RPM";
    label.append(title, reading, unit);
    root.append(picture, label);
    let spin = null;
    if (rotor.animate && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      spin = rotor.animate([{ transform: "rotate(0deg)" }, { transform: "rotate(360deg)" }], { duration: 1000, iterations: Infinity });
      spin.pause();
    }
    return { root, reading, spin };
  }

  // The turn follows the RPM, slowed 70 times so the eye can follow it (4200 RPM = one turn a second).
  function updateFan(fan, rpm) {
    text(fan.reading, rpm === null ? "--" : rpm);
    if (!fan.spin) return;
    if (rpm > 0) {
      fan.spin.playbackRate = rpm / 4200;
      fan.spin.play();
    } else {
      fan.spin.pause();
    }
  }

  // On the AST2600 board FAN1 is the CPU cooler; everything that is neither that nor a power supply moves chassis air.
  function onBoard(name, backendName) {
    return /psu|cpu/i.test(name) || (backendName === "ast2600_ipmi" && /^FAN1(_|$)/i.test(name));
  }

  function placeFans(container, entries) {
    const nodes = entries.map(([name, rpm]) => {
      if (!fanNodes.has(name)) fanNodes.set(name, createFan(name));
      const fan = fanNodes.get(name);
      updateFan(fan, finiteNumber(rpm));
      return fan.root;
    });
    const unchanged = nodes.length === container.children.length && nodes.every((node, i) => node === container.children[i]);
    if (!unchanged) container.replaceChildren(...nodes);
    container.hidden = !nodes.length;
  }

  function renderFans(backend) {
    const entries = Object.entries(object(backend.fan_rpms));
    const board = entries.filter(([name]) => onBoard(name, backend.backend));
    const chassis = entries.filter(([name]) => !onBoard(name, backend.backend));
    placeFans(elements.fanGrid, chassis);
    placeFans(elements.boardFanGrid, board);
    const share = (part) => (entries.length ? `${part.length} of ${count(entries.length, "fan")}` : "");
    text(elements.fanCount, share(chassis) || "unknown");
    text(elements.boardFanCount, share(board));
    text(elements.fanEmpty, entries.length ? "No chassis fan reports a speed." : "No fan speeds available.");
    elements.fanEmpty.hidden = chassis.length > 0;
  }

  function driveTile(drive) {
    const value = finiteNumber(drive.temperature_c);
    const sensorKey = isNvme(drive) ? "nvme_c" : "max_drive_c";
    const level = tier(sensorKey, value);
    // Below warm the tile still gets lighter as the drive heats up.
    const toWarm = value === null ? Infinity : (thresholds[sensorKey] || DEFAULT_THRESHOLDS[sensorKey]).warm - value;
    const shade = level || (toWarm <= 4 ? "close" : toWarm <= 8 ? "mild" : "");
    const tile = document.createElement("div");
    tile.className = `tile ${shade}`;
    const fullName = drive.name || "unknown";
    tile.title = fullName;
    const name = span("name", fullName.replace(/^(nvme\d+)n\d+$/i, "$1"));
    if (level === "hot") name.append(span("", "Hot"));
    tile.append(name, span("num", degrees(value)));
    return tile;
  }

  function renderDrives(drives) {
    elements.driveGrid.replaceChildren(...drives.map(driveTile));
    elements.driveGrid.hidden = !drives.length;
    elements.driveCaption.hidden = !drives.length;
    text(elements.driveEmpty, "No drive temperatures available.");
    elements.driveEmpty.hidden = drives.length > 0;
    text(elements.driveCount, drives.length ? `${count(drives.length, "drive")}, hottest first` : "unknown");
  }

  /* ---- what the policy is doing, in words ---- */

  const NUMBERS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"];

  const REASONS = {
    sensor_failure_fail_closed: "Sensor failure",
    sensor_failure_blind_floor: "Sensor failure, blind floor",
  };

  function describe(data, safety, temperatures, hdds) {
    const duty = finiteNumber(object(data.backend).duty_percent);
    const drive = thresholds.max_drive_c || DEFAULT_THRESHOLDS.max_drive_c;
    const cpu = thresholds.cpu_c || DEFAULT_THRESHOLDS.cpu_c;
    const recover = thresholds.recover || DEFAULT_THRESHOLDS.recover;
    const warmC = thresholds.warm_drive_c ?? DEFAULT_THRESHOLDS.warm_drive_c;
    const warmDuty = thresholds.warm_duty_percent ?? DEFAULT_THRESHOLDS.warm_duty_percent;
    const idleDuty = thresholds.idle_duty_percent ?? DEFAULT_THRESHOLDS.idle_duty_percent;
    const release = `drives are at ${recover.drive}° or less and the CPU is at ${recover.cpu}° or less`;
    const reason = REASONS[safety.reason] || sentenceCase(safety.reason);

    if (connectionLost) {
      return { kind: "bad", badge: "No connection", head: "This page cannot reach TrueFan.", reason: "Status unavailable",
        why: "The app does not answer, so nothing here is known. The page tries again every 5 seconds." };
    }
    if (!data.agent_available) {
      return { kind: "bad", badge: "Not in control", head: "TrueFan is not in control.", reason: "Control agent unavailable",
        why: "The control agent does not answer, so this page cannot read or set the fans. The external watchdog runs outside TrueFan and is the fallback." };
    }
    switch (safety.state) {
      case "normal":
        if (safety.reason === "manual_override") {
          return { kind: "good", badge: "Normal", head: "The fans are set by hand.", reason,
            why: "TrueFan takes over again when the time runs out." };
        }
        return { kind: "good", badge: "Normal", head: "Cool and quiet.", reason,
          why: `Every drive is under ${warmC}° and nothing is recovering, so the fans idle at ${idleDuty}%.` };
      case "warm":
        return { kind: "warn", badge: "Warm", head: "Warm, so the fans are up.", reason,
          why: `A drive reached ${warmC}°. The fans hold at least ${warmDuty}% until the hottest drive is back to ${warmC - WARM_HYSTERESIS_C}°.` };
      case "cooling":
        return { kind: "warn", badge: "Cooling", head: "Cooling down after a hot spell.", reason,
          why: `The fans hold at least 50% until ${release}.` };
      case "hot": {
        const hotDrives = hdds.filter((value) => value > drive.hot).length;
        const cpuC = finiteNumber(temperatures.cpu_c);
        const cpuHot = cpuC !== null && cpuC > cpu.hot;
        const many = `${NUMBERS[hotDrives] || hotDrives} ${hotDrives === 1 ? "drive" : "drives"}`;
        let head = "Too hot.";
        let label = "Hot";
        if (hotDrives && cpuHot) {
          head = `${many} and the CPU are too hot.`;
          label = `${count(hotDrives, "drive")} and CPU hot`;
        } else if (hotDrives) {
          head = `${many} ${hotDrives === 1 ? "is" : "are"} too hot.`;
          label = `${count(hotDrives, "drive")} hot, max ${degrees(Math.max(...hdds))}`;
        } else if (cpuHot) {
          head = "The CPU is too hot.";
          label = `CPU hot, ${degrees(cpuC)}`;
        }
        return { kind: "bad", badge: label, head, reason,
          why: `A drive over ${drive.hot}° or a CPU over ${cpu.hot}° forces the fans to 100%. After that they hold at least 50% until ${release}.` };
      }
      case "sensor-failure": {
        const noDrives = finiteNumber(temperatures.max_drive_c) === null;
        const noCpu = finiteNumber(temperatures.cpu_c) === null;
        const what = noDrives && noCpu ? "any temperature" : noDrives ? "the drives" : noCpu ? "the CPU" : "every sensor";
        return { kind: "bad", badge: "Sensor failure", head: `TrueFan cannot see ${what}.`, reason,
          why: safety.reason === "sensor_failure_blind_floor"
            ? "It is not steering by heat now. It runs the fans at 50% or more until readings return."
            : `It never lowers the fans while it cannot see.${duty === null || duty >= 50 ? "" : " If this lasts a minute, it runs them at 50% or more."}` };
      }
      default:
        return { kind: "idle", badge: sentenceCase(safety.state), head: "Waiting for the safety policy.", reason, why: "" };
    }
  }

  /* ---- controls ---- */

  // Why the controls are locked: { label, hint, emergency } or null when they are open.
  function lockState() {
    if (!current) return { label: "Checking", hint: "" };
    const safety = object(current.safety);
    const access = object(current.access);
    if (connectionLost) return { label: "Locked: no connection", hint: "This page cannot reach TrueFan, so nothing here can reach the fans." };
    if (access.writes_enabled === false) {
      // Checked before the hot lock: its Emergency exception must not enable a button the server refuses.
      return { label: "Locked: not set up", hint: "Fan control is off on this install: set TRUEFAN_ALLOWED_SOURCES and TRUEFAN_ALLOWED_HOSTS on truefan-core." };
    }
    if (current.pwm_control_enabled !== true) {
      return { label: "Locked: agent offline", hint: "The control agent is offline, so nothing here can reach the fans." };
    }
    if (safety.state === "hot") {
      // Before controls_locked: the answer to an accepted Emergency reports it false until the next policy tick.
      return { label: "Locked: hot threshold", hint: "Only Emergency (100%) is accepted while a drive or the CPU is too hot.", emergency: true };
    }
    if (safety.controls_locked !== true) return null;
    if (safety.state === "sensor-failure") {
      return { label: "Locked: sensor failure", hint: "Temperature readings are missing, so changing the fans from here is refused." };
    }
    return { label: "Locked", hint: `Controls locked: ${sentenceCase(safety.reason)}.` };
  }

  function renderControls() {
    const lock = lockState();
    const manualOff = actionInFlight || lock !== null;
    const emergencyOff = actionInFlight || (lock !== null && !lock.emergency);
    elements.slider.disabled = manualOff;
    elements.apply.disabled = manualOff;
    elements.ttl.disabled = emergencyOff;
    const byHand = current !== null && object(current.safety).reason === "manual_override";
    const duty = finiteNumber(object(current?.backend).duty_percent);
    elements.profiles.forEach((button) => {
      button.disabled = button.dataset.profile === "emergency" ? emergencyOff : manualOff;
      button.setAttribute("aria-pressed", String(byHand && `${duty}%` === button.querySelector(".num").textContent));
    });
    badge(elements.lock, lock ? "idle" : "good", lock ? lock.label : "Safety checks active");
    badge(elements.dockLock, lock ? "idle" : "good", lock ? (current ? "Locked" : "Checking") : "Unlocked");
    text(elements.lockHint, lock ? lock.hint : "");
    elements.lockHint.hidden = !lock || !lock.hint;
    elements.lock.parentElement.classList.toggle("notice", !elements.lockHint.hidden); // boxed only when it says something
  }

  function showResult(message, kind = "") {
    const mark = elements.result.querySelector(".badge");
    badge(mark, kind || "idle", kind === "good" ? "Done" : kind === "warn" ? "Not verified" : "Refused");
    mark.hidden = !kind;
    text(elements.result.querySelector("p"), message);
  }

  /* ---- render and poll ---- */

  function render(data) {
    current = data;
    const backend = object(data.backend);
    const safety = object(data.safety);
    const temperatures = object(backend.temperatures);
    // Adopt server-supplied thresholds (authoritative); keep the last known ones if absent.
    if (Object.keys(object(data.thresholds)).length) thresholds = data.thresholds;
    document.querySelectorAll("[data-hot]").forEach((node) => {
      text(node, (thresholds[node.dataset.hot] || DEFAULT_THRESHOLDS[node.dataset.hot]).hot);
    });

    const drives = Array.isArray(data.drives) ? data.drives : [];
    // Averaged over the pool drives; NVMe is a different device class with its own reading.
    const hdds = drives.filter((drive) => !isNvme(drive)).map((drive) => finiteNumber(drive.temperature_c)).filter((value) => value !== null);
    const avgHdd = hdds.length ? hdds.reduce((sum, value) => sum + value, 0) / hdds.length : null;

    const story = describe(data, safety, temperatures, hdds);
    const alarm = story.kind === "bad";
    document.body.dataset.alarm = String(alarm);
    document.title = `${alarm ? `${story.badge} · ` : ""}TrueFan · NAS cooling`;
    badge(elements.state, story.kind, story.badge);
    text(elements.headline, story.head);
    text(elements.reason, `${story.reason}.`);
    text(elements.why, story.why);

    const duty = finiteNumber(backend.duty_percent);
    text(elements.duty, duty === null ? "--%" : `${duty}%`);
    text(elements.dutyLabel, duty === null ? "fan duty unknown" : "verified fan duty");
    text(elements.mode, sentenceCase(backend.mode));
    text(elements.agent, connectionLost ? "Unknown" : data.agent_available ? "Online" : "Degraded");
    text(elements.backend, `Backend: ${backend.backend || "unknown"}`);

    temperature(elements.maxDrive, "max_drive_c", temperatures.max_drive_c);
    temperature(elements.avgDrive, "max_drive_c", avgHdd);
    temperature(elements.cpu, "cpu_c", temperatures.cpu_c);
    temperature(elements.nvme, "nvme_c", temperatures.nvme_c);
    renderFans(backend);
    renderDrives(drives);

    // Both times are the server's, so the countdown does not depend on this device's clock.
    const expires = finiteNumber(safety.override_expires_at);
    const now = finiteNumber(object(data.agent).last_refresh_epoch);
    overrideEndsAt = expires === null || now === null ? null : performance.now() + (expires - now) * 1000;

    renderControls();
    renderClock();
  }

  const minutes = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;

  function renderClock() {
    if (lastReadingAt !== null) {
      const age = Math.round((performance.now() - lastReadingAt) / 1000);
      text(elements.refresh, connectionLost ? `No reading for ${minutes(age)}` : age < 1 ? "Updated just now" : `Updated ${age}s ago`);
    } else if (connectionLost) {
      text(elements.refresh, "No reading yet");
    }
    const left = overrideEndsAt === null ? 0 : Math.ceil((overrideEndsAt - performance.now()) / 1000);
    elements.override.hidden = left <= 0;
    if (left > 0) text(elements.override, `Override ends in ${minutes(left)}`);
  }

  async function poll() {
    let data;
    try {
      const response = await fetch("/status", { cache: "no-store", signal: AbortSignal.timeout(POLL_TIMEOUT_MS) });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      data = object(await response.json());
      connectionLost = false;
      lastReadingAt = performance.now();
    } catch (_error) {
      connectionLost = true;
      data = {};
    }
    render(data);
  }

  async function post(path, body) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || payload.ok !== true) {
      throw new Error(payload?.error?.message || `Control request failed (HTTP ${response.status})`);
    }
    return payload.data || {};
  }

  async function runAction(button, path, body) {
    if (actionInFlight) return;
    actionInFlight = true;
    renderControls();
    showResult("Applying and verifying the requested duty.");
    try {
      const result = await post(path, body);
      const verified = result?.readback?.verified === true;
      showResult(
        `Requested ${result.requested_duty}% · effective ${result.effective_duty}% · read-back ${verified ? "verified" : "not verified"}`,
        verified ? "good" : "warn"
      );
      await poll();
    } catch (error) {
      showResult(error.message || "Control request failed.", "bad");
    } finally {
      actionInFlight = false;
      renderControls();
      // Disabling the pressed button dropped the keyboard focus; give it back.
      if (document.activeElement === document.body) button.focus({ preventScroll: true });
    }
  }

  function openDock(open) {
    elements.dock.classList.toggle("open", open);
    elements.dockToggle.setAttribute("aria-expanded", String(open));
  }

  elements.dockToggle.addEventListener("click", () => openDock(!elements.dock.classList.contains("open")));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") openDock(false);
  });
  document.addEventListener("click", (event) => {
    if (!elements.dock.contains(event.target)) openDock(false);
  });
  elements.slider.addEventListener("input", () => text(elements.sliderValue, `${elements.slider.value}%`));
  elements.apply.addEventListener("click", () => runAction(elements.apply, "/api/control", {
    duty_percent: Number(elements.slider.value),
    ttl_seconds: Number(elements.ttl.value),
  }));
  elements.profiles.forEach((button) => {
    button.addEventListener("click", () => runAction(button, `/api/profile/${button.dataset.profile}`, {
      ttl_seconds: Number(elements.ttl.value),
    }));
  });

  text(elements.sliderValue, `${elements.slider.value}%`); // a reload can restore the slider
  poll();
  window.setInterval(poll, POLL_MS);
  window.setInterval(renderClock, 1000);
})();
