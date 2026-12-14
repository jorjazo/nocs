<script lang="ts">
  // One role of the profile being edited (docs/ux.md §7, "Profiles"): its driver from
  // the rig's INDI catalog, the device among those the driver defines, and its serial
  // port by its stable name, with Detect to find it now (ADR 0048). Connected, the
  // device's controls (the mount, the focuser, the wheel, the power box) and the ways
  // back for one that dropped out. Edits go to the draft: Save on the page keeps them.
  import { untrack } from "svelte";
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import DriverField from "../../components/DriverField.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import TextField from "../../components/TextField.svelte";
  import { detectPort, listDriverDevices, listSerialPorts, powerCycle, restartDriver } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { choiceFor, type DriverChoice } from "../../lib/drivers";
  import { roleTone } from "../../lib/equipment";
  import { errorText } from "../../lib/errors";
  import { formatTime } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { DRAFT_ROLES, type DeviceDraft, type ProfileDraft } from "../../lib/profiledraft";
  import type { ConnectionName, Role, RoleState, SerialPortInfo } from "../../lib/types";

  let {
    role,
    draft = $bindable(),
    choices,
    roleState,
    connection,
    // Whether the device runs now with this profile: its controls and recovery apply.
    connected,
    oncontrols,
    onclose,
  }: {
    role: Role;
    draft: ProfileDraft;
    choices: readonly DriverChoice[];
    roleState: RoleState | null;
    connection: ConnectionName;
    connected: boolean;
    oncontrols: (() => void) | null;
    onclose: () => void;
  } = $props();

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);
  const device = $derived(draft.devices[role]);

  // Catalog groups (INDI's driver XML) offered first for each role.
  const ROLE_GROUPS: Record<Role, readonly string[]> = {
    main_camera: ["CCDs"],
    guide_camera: ["CCDs"],
    mount: ["Telescopes"],
    focuser: ["Focusers"],
    filter_wheel: ["Filter Wheels"],
    power: ["Power", "Auxiliary"],
    weather: ["Weather", "Auxiliary"],
  };
  // Cameras are USB devices of their own: never on a serial port.
  const SERIAL_ROLES = new Set<Role>(["mount", "focuser", "filter_wheel", "power", "weather"]);

  function choose(choice: DriverChoice): void {
    const current = draft.devices[role];
    if (!current) return;
    if (choice.driver !== current.driver) current.device = "";
    [current.driver, current.model] = [choice.driver, choice.model];
  }

  // -- Devices the driver defines --------------------------------------------------

  // Asked of the driver (started for the question when it does not run): a list to
  // choose from when there are several. `names` is null while asking, and when the
  // driver could not be asked.
  let listing = $state<{ driver: string; names: string[] | null; failed: boolean } | null>(null);
  $effect(() => {
    const driver = device?.driver;
    if (!auth.owner || !driver || !choices.some((choice) => choice.driver === driver)) return;
    if (untrack(() => listing?.driver) === driver) return;
    listing = { driver, names: null, failed: false };
    const settle = (names: string[] | null) => {
      if (listing?.driver === driver) listing = { driver, names, failed: names === null };
    };
    listDriverDevices(driver, role).then(settle, () => settle(null));
  });
  const names = $derived(listing && listing.driver === device?.driver ? listing : null);
  // A list when there is a choice to make, or a saved device the driver does not define now.
  const listed = $derived.by(() => {
    if (!names?.names || !device) return null;
    return names.names.length > 1 || (device.device && !names.names.includes(device.device)) ? names.names : null;
  });

  // Devices the driver defines right now, from the live INDI state.
  const running = $derived(
    device?.driver
      ? Object.entries(live.app.indi?.devices ?? {})
          .filter(([, d]) => d.properties?.DRIVER_INFO?.elements.DRIVER_EXEC?.value === device.driver)
          .map(([name]) => name)
          .sort()
      : [],
  );

  // -- Serial port (ADR 0048) ----------------------------------------------------------

  let ports = $state<SerialPortInfo[]>([]);
  $effect(() => {
    listSerialPorts()
      .then((list) => (ports = list))
      .catch(() => {});
  });
  let detecting = $state(false);
  let detected = $state<{ port: string } | { error: string } | null>(null);
  const progress = $derived(live.app.equipment?.detecting ?? null);

  // Roles played by the same device (a power box's weather): a role without a device
  // name takes its driver's device, as the server does.
  function sameDevice(a: DeviceDraft, b: DeviceDraft): boolean {
    const [x, y] = [a.device.trim(), b.device.trim()];
    return a.driver === b.driver && (!x || !y || x === y);
  }

  async function detect(): Promise<void> {
    const current = draft.devices[role];
    if (!current?.driver) return;
    detecting = true;
    detected = null;
    // The ports the other devices of the profile are on are theirs: never tried.
    const others = DRAFT_ROLES.map((other) => draft.devices[other]).filter(
      (other): other is DeviceDraft => !!other && !sameDevice(other, current),
    );
    try {
      ports = await listSerialPorts().catch(() => ports);
      const port = await detectPort({
        driver: current.driver,
        role,
        device: current.device.trim() || null,
        exclude: others.map((other) => other.port).filter(Boolean),
      });
      for (const other of DRAFT_ROLES) {
        const config = draft.devices[other];
        if (config && sameDevice(config, current)) config.port = port;
      }
      detected = { port };
    } catch (e) {
      detected = { error: errorText(e, t) };
    } finally {
      detecting = false;
    }
  }

  function portName(port: string): string {
    return port.replace("/dev/serial/by-id/", "");
  }

  // -- Recovery --------------------------------------------------------------------

  const failing = $derived(
    connected && !!roleState && (roleState.status === "error" || roleState.status === "disconnected" || roleState.status === "unresponsive"),
  );
  const fed = $derived(role !== "mount" && (live.app.power?.outputs.some((output) => output.feeds.includes(role)) ?? false));
  let busy = $state<"restart" | "cycle" | null>(null);
  let error = $state("");

  async function recover(kind: "restart" | "cycle"): Promise<void> {
    busy = kind;
    error = "";
    try {
      await (kind === "restart" ? restartDriver(role) : powerCycle(role));
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }

  let removing = $state(false);
</script>

<Sheet title={t.roles[role]} panel {onclose}>
  {#if device}
    {#if roleState && connected}
      <div class="status">
        <Chip tone={roleTone(roleState.status, connection)}>{t.deviceStatus[roleState.status]}</Chip>
        {#if roleState.device}<span class="mono muted">{roleState.device}</span>{/if}
      </div>
      {#if roleState.error}<Banner icon="alert" tone="error">{roleState.error}</Banner>{/if}
      {#if failing && auth.owner}
        <div class="recover">
          <p>
            {roleState.unresponsive_since
              ? t.rig.notAnsweringSince(roleState.device ?? t.roles[role], formatTime(roleState.unresponsive_since, locale))
              : t.rig.recover(roleState.device ?? t.roles[role])}
          </p>
          <div class="buttons">
            <Button small busy={busy === "restart"} onclick={() => recover("restart")}>{t.rig.restartDriver}</Button>
            {#if fed}
              <ConfirmButton
                small
                label={t.rig.powerCycle}
                confirmLabel={t.rig.confirmPowerCycle}
                busy={busy === "cycle"}
                onconfirm={() => recover("cycle")} />
            {/if}
          </div>
          {#if error}<p class="error">{error}</p>{/if}
        </div>
      {/if}
      {#if oncontrols}
        <Button onclick={oncontrols}>{t.profiles.controls}</Button>
      {/if}
    {/if}

    <fieldset class="fields" disabled={!auth.owner}>
      <DriverField
        label={t.editor.driver}
        context={t.roles[role]}
        {choices}
        groups={ROLE_GROUPS[role]}
        current={choiceFor(choices, device.driver, device.model)}
        onchoose={choose}
        autofocus={!device.driver} />

      {#if listed}
        <label class="select">
          <span class="label muted">{t.editor.deviceName}</span>
          <select class="select-field" bind:value={device.device}>
            <option value="" disabled>{t.editor.chooseDevice}</option>
            {#if device.device && !listed.includes(device.device)}
              <option value={device.device}>{device.device} ({t.editor.unplugged})</option>
            {/if}
            {#each listed as name (name)}<option value={name}>{name}</option>{/each}
          </select>
          <span class="caption muted">{t.editor.severalDevices}</span>
        </label>
      {:else if names?.names?.length === 1}
        <p class="caption muted">{t.editor.theDevice(names.names[0] ?? "")}</p>
      {:else if names && !names.failed && names.names === null}
        <p class="caption muted">{t.editor.askingDriver}</p>
      {:else if device.driver}
        <TextField
          label={t.profiles.deviceName}
          bind:value={device.device}
          placeholder={running[0] ?? ""}
          list="{role}-devices"
          hint={names?.names?.length === 0
            ? t.editor.noDevices
            : running.length > 0
              ? t.editor.running(running.join(", "))
              : t.editor.deviceHint} />
        <datalist id="{role}-devices">
          {#each running as name (name)}<option value={name}></option>{/each}
        </datalist>
      {/if}

      {#if SERIAL_ROLES.has(role) && device.driver}
        <div class="select">
          <label class="label muted" for="{role}-port">{t.editor.port}</label>
          <div class="port">
            <select class="select-field" id="{role}-port" bind:value={device.port} aria-describedby="{role}-port-hint">
              <option value="">{t.editor.noPort}</option>
              {#if device.port && !ports.some((port) => port.path === device.port)}
                <option value={device.port}>{portName(device.port)} ({t.editor.unplugged})</option>
              {/if}
              {#each ports as port (port.path)}
                <option value={port.path}>{portName(port.path)} → {port.device}</option>
              {/each}
            </select>
            <Button busy={detecting} onclick={() => void detect()}>{t.editor.detect}</Button>
          </div>
          <span class="caption muted" id="{role}-port-hint" role="status">
            {#if detecting}
              {progress ? t.editor.detecting(progress.attempt, progress.attempts, portName(progress.port)) : t.editor.detectStarting}
            {:else if detected && "port" in detected}
              {t.editor.detected(portName(detected.port))}
            {:else if ports.length === 0}
              {t.editor.noSerialPorts}
            {:else}
              {t.editor.portHint}
            {/if}
          </span>
          {#if !detecting && detected && "error" in detected}
            <Banner icon="alert" tone="error">{detected.error}</Banner>
          {/if}
        </div>
      {/if}
    </fieldset>
  {/if}

  {#snippet actions()}
    {#if auth.owner}
      {#if removing}
        <Button
          variant="danger"
          onclick={() => {
            delete draft.devices[role];
            onclose();
          }}>{t.profiles.confirmRemoveRole}</Button>
      {:else}
        <Button variant="text" onclick={() => (removing = true)}>{t.profiles.removeRole}</Button>
      {/if}
    {/if}
    <Button variant="primary" onclick={onclose}>{t.profiles.done}</Button>
  {/snippet}
</Sheet>

<style>
  .status {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    flex-wrap: wrap;
  }
  .recover {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .buttons {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .fields {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    min-width: 0;
    margin: 0;
    padding: 0;
    border: 0;
  }
  .select {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .port {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }
  .port select {
    flex: 1;
    min-width: 0;
  }
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
</style>
