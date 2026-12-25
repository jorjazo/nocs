<script lang="ts">
  // Profiles → Devices and connection (docs/ux.md §7, "Profiles"): a card per role
  // with its status and what it reads, the connection's progress and what failed,
  // the restarts of INDI and PHD2 (ADR 0027), and a role to add. A card opens the
  // role's sheet: its driver and port, and, connected, its controls.
  import Banner from "../../components/Banner.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import Icon from "../../components/Icon.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import { ApiError, restartService } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { slotLabel } from "../../lib/camera.svelte";
  import { choiceFor, type DriverChoice } from "../../lib/drivers";
  import { ROLE_ICONS, roleTone } from "../../lib/equipment";
  import { errorText } from "../../lib/errors";
  import { formatDecimal, formatPlain, formatTemperature } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { mountActivity } from "../../lib/mount.svelte";
  import { connectionSummary, DRAFT_ROLES, emptyDevice, type ProfileDraft } from "../../lib/profiledraft";
  import FilterWheelSheet from "../devices/FilterWheelSheet.svelte";
  import FocuserSheet from "../devices/FocuserSheet.svelte";
  import MountSheet from "../devices/MountSheet.svelte";
  import PowerSheet from "../devices/PowerSheet.svelte";
  import DeviceSheet from "./DeviceSheet.svelte";
  import type { ConnectionName, Role, RoleState } from "../../lib/types";

  let {
    draft = $bindable(),
    choices,
    connected,
    connection,
  }: {
    draft: ProfileDraft;
    choices: readonly DriverChoice[];
    // This profile is the one connected (or connecting): the cards show the live state.
    connected: boolean;
    connection: ConnectionName;
  } = $props();

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);
  const equipment = $derived(live.app.equipment ?? null);
  const cameras = $derived(live.app.cameras);
  const power = $derived(live.app.power ?? null);
  const weather = $derived(live.app.weather ?? null);
  const focuser = $derived(live.app.focuser ?? null);
  const wheel = $derived(live.app.filter_wheel ?? null);
  const mount = $derived(live.app.mount ?? null);
  const detecting = $derived(equipment?.detecting ?? null);
  const server = $derived(live.app.indi?.server ?? null);
  const phd2 = $derived(live.app.guiding?.phd2 ?? null);

  // The draft's roles, with their live state while this profile is connected.
  const cards = $derived(
    DRAFT_ROLES.flatMap((role): [Role, RoleState | null][] => {
      if (!draft.devices[role]) return [];
      return [[role, connected ? (equipment?.devices[role] ?? null) : null]];
    }),
  );
  const liveRoles = $derived(cards.filter((card): card is [Role, RoleState] => card[1] !== null));
  const summary = $derived(connectionSummary(liveRoles));
  const missing = $derived(DRAFT_ROLES.filter((role) => !draft.devices[role]));

  function title(role: Role, state: RoleState | null): string {
    const device = draft.devices[role];
    const model = device ? choiceFor(choices, device.driver, device.model)?.model : null;
    return state?.device || model || device?.driver || t.profiles.noDriver;
  }

  // What the device reads now, or else how it is reached.
  function detail(role: Role, state: RoleState | null): string {
    const device = draft.devices[role];
    const parts: string[] = [];
    if (state && detecting && state.device === detecting.device) {
      parts.push(t.rig.lookingForPort(detecting.attempt, detecting.attempts));
    }
    const ready = state?.status === "ready";
    const camera = role === "main_camera" || role === "guide_camera" ? cameras?.[role] : undefined;
    if (ready && camera) {
      const sensor = camera.sensor;
      if (sensor.pixel_size > 0) parts.push(`${formatDecimal(sensor.pixel_size, locale, 2)} µm`);
      if (sensor.width > 0) parts.push(`${sensor.width}×${sensor.height}`);
      if (camera.temperature != null) parts.push(`${formatDecimal(camera.temperature, locale, 1)} °C`);
    }
    if (ready && role === "power" && power?.input?.voltage != null) {
      parts.push(`${formatDecimal(power.input.voltage, locale, 1)} V`);
    }
    if (ready && role === "weather" && weather) {
      if (weather.temperature !== null) parts.push(`${formatDecimal(weather.temperature, locale, 1)} °C`);
      if (weather.humidity !== null) parts.push(`${formatDecimal(weather.humidity, locale, 0)} %`);
    }
    if (ready && role === "focuser" && focuser) {
      parts.push(t.rig.position(formatPlain(focuser.position, locale)));
      if (focuser.temperature !== null) parts.push(formatTemperature(focuser.temperature, locale));
    }
    if (ready && role === "mount" && mount) parts.push(mountActivity(mount, t).text);
    if (ready && role === "filter_wheel" && wheel) {
      if (wheel.slot) parts.push(slotLabel(wheel, wheel.slot, t));
      if (!wheel.confirmed && wheel.key) parts.push(t.rig.wheelNew);
    }
    if (parts.length === 0 && device) {
      parts.push(device.port ? device.port.replace("/dev/serial/by-id/", "") : device.driver || t.profiles.noDriver);
    }
    return parts.join(" · ");
  }

  function moving(role: Role): boolean {
    return (
      (role === "focuser" && !!focuser?.moving) ||
      (role === "filter_wheel" && !!wheel?.moving) ||
      (role === "mount" && !!mount && mountActivity(mount, t).moving)
    );
  }

  // -- Sheets ----------------------------------------------------------------------

  type Controls = "power" | "focuser" | "filter_wheel" | "mount";
  let editing = $state<Role | null>(null);
  let controls = $state<Controls | null>(null);
  let adding = $state(false);

  function controlsFor(role: Role): Controls | null {
    if (!connected) return null;
    if (role === "focuser" && focuser) return "focuser";
    if (role === "filter_wheel" && wheel) return "filter_wheel";
    if (role === "power" && power) return "power";
    if (role === "mount" && mount) return "mount";
    return null;
  }

  function add(role: Role): void {
    draft.devices[role] = emptyDevice();
    adding = false;
    editing = role;
  }

  // -- Services ----------------------------------------------------------------------

  const canRestart = $derived(auth.owner && (live.app.system?.operations.includes("services.restart") ?? false));
  let busy = $state<"indiserver" | "phd2" | null>(null);
  let error = $state("");
  // A restart refused because something runs: offer to force it.
  let refused = $state<"indiserver" | "phd2" | null>(null);
  let done = $state<"restartedIndi" | "restartedPhd2" | null>(null);

  async function restart(service: "indiserver" | "phd2", force = false): Promise<void> {
    busy = service;
    error = "";
    refused = null;
    done = null;
    try {
      await restartService(service, force);
      done = service === "indiserver" ? "restartedIndi" : "restartedPhd2";
    } catch (e) {
      error = errorText(e, t);
      if (e instanceof ApiError && e.status === 409) refused = service;
    } finally {
      busy = null;
    }
  }
</script>

<section class="devices" aria-labelledby="devices-title">
  <div class="head">
    <div>
      <h2 class="heading" id="devices-title">{t.profiles.devices}</h2>
      {#if auth.owner}<p class="caption muted">{t.profiles.devicesHint}</p>{/if}
    </div>
    {#if canRestart}
      <div class="services">
        <ConfirmButton
          small
          label={refused === "indiserver" ? t.system.restartIndiAnyway : t.system.restartIndi}
          confirmLabel={t.system.confirmRestartIndi}
          busy={busy === "indiserver"}
          onconfirm={() => restart("indiserver", refused === "indiserver")} />
        <ConfirmButton
          small
          label={refused === "phd2" ? t.system.restartPhd2Anyway : t.system.restartPhd2}
          confirmLabel={t.system.confirmRestartPhd2}
          busy={busy === "phd2"}
          onconfirm={() => restart("phd2", refused === "phd2")} />
      </div>
    {/if}
  </div>

  {#if equipment?.error && connected}
    <Banner icon="alert" tone="error">{equipment.error}</Banner>
  {:else if connected && summary.total > 0 && (summary.pending > 0 || summary.failed.length > 0 || connection === "connecting")}
    {@const [failedRole, failedState] = summary.failed[0] ?? [null, null]}
    <div class="progress" class:failed={summary.failed.length > 0} role="status">
      <div class="progress-line">
        <span class="strong">
          {t.profiles.connected(summary.ready, summary.total)}
          {#if failedRole}· {t.profiles.failed(t.roles[failedRole], failedState?.device ?? failedState?.driver ?? "")}{/if}
        </span>
        <span class="mono">{Math.round((summary.ready / summary.total) * 100)} %</span>
      </div>
      <div class="bar"><span style:width="{(summary.ready / summary.total) * 100}%"></span></div>
      {#if failedState?.error}<p class="mono caption">{failedState.error}</p>{/if}
    </div>
  {/if}

  <ul class="grid">
    {#each cards as [role, state] (role)}
      <li>
        <button
          type="button"
          class="device"
          class:error={state?.status === "error"}
          onclick={() => (editing = role)}>
          <span class="top">
            <span class="role"><Icon name={ROLE_ICONS[role]} size={16} />{t.roles[role]}</span>
            {#if state}
              {#if moving(role)}
                <Chip tone="info">{t.rig.moving}</Chip>
              {:else}
                <Chip tone={roleTone(state.status, connection)}>{t.deviceStatus[state.status]}</Chip>
              {/if}
            {/if}
            <Icon name="chevronRight" size={18} />
          </span>
          <span class="name">{title(role, state)}</span>
          <span class="detail mono">{state?.status === "error" && state.error ? state.error : detail(role, state)}</span>
        </button>
      </li>
    {/each}
    {#if auth.owner && missing.length > 0}
      <li>
        <button type="button" class="device add" onclick={() => (adding = true)}>
          <span class="add-title"><Icon name="plus" size={18} />{t.profiles.addDevice}</span>
          <span class="caption muted">{t.profiles.addDeviceHint}</span>
        </button>
      </li>
    {/if}
  </ul>

  {#if server || phd2}
    <p class="services-line caption muted">
      {#if server}
        <span>
          {t.rig.indiServer}:
          {server.connected && !server.responsive
            ? t.rig.indiNotAnswering
            : server.connected
              ? t.rig.indiConnected
              : t.rig.indiOffline}
        </span>
      {/if}
      {#if phd2}<span>PHD2: {phd2.connected ? t.rig.indiConnected : t.rig.indiOffline}</span>{/if}
    </p>
  {/if}
  {#if server?.error}<p class="problem">{server.error}</p>{/if}
  {#if error}<p class="problem">{error}</p>{/if}
  {#if done}<p class="muted" role="status">{t.system[done]}</p>{/if}
</section>

{#if editing}
  {@const role = editing}
  <DeviceSheet
    {role}
    bind:draft
    {choices}
    roleState={connected ? (equipment?.devices[role] ?? null) : null}
    {connection}
    {connected}
    oncontrols={controlsFor(role)
      ? () => {
          controls = controlsFor(role);
          editing = null;
        }
      : null}
    onclose={() => (editing = null)} />
{/if}

{#if adding}
  <Sheet title={t.profiles.addDevice} onclose={() => (adding = false)}>
    <ul class="roles">
      {#each missing as role (role)}
        <li>
          <button type="button" class="role-option" onclick={() => add(role)}>
            <Icon name={ROLE_ICONS[role]} />
            <span>{t.roles[role]}</span>
            <Icon name="chevronRight" size={18} />
          </button>
        </li>
      {/each}
    </ul>
  </Sheet>
{/if}

{#if controls === "power"}
  <PowerSheet onclose={() => (controls = null)} />
{:else if controls === "focuser"}
  <FocuserSheet onclose={() => (controls = null)} />
{:else if controls === "mount"}
  <MountSheet onclose={() => (controls = null)} />
{:else if controls === "filter_wheel"}
  <FilterWheelSheet onclose={() => (controls = null)} />
{/if}

<style>
  .devices {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .head {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .services {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
  .progress {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .progress.failed {
    border-color: transparent;
    background: var(--error-container);
    color: var(--on-error-container);
  }
  .progress-line {
    display: flex;
    justify-content: space-between;
    gap: var(--space-3);
  }
  .strong {
    font-weight: 600;
  }
  .bar {
    height: 4px;
    border-radius: 2px;
    background: color-mix(in srgb, currentColor 18%, transparent);
    overflow: hidden;
  }
  .bar span {
    display: block;
    height: 100%;
    border-radius: 2px;
    background: currentColor;
  }
  .grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .device {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    width: 100%;
    height: 100%;
    min-height: 88px;
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
    color: var(--text);
    text-align: left;
    cursor: pointer;
  }
  .device:hover {
    border-color: var(--faint);
  }
  .device.error {
    border-color: var(--error);
  }
  .top {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }
  .top > :global(.icon:last-child) {
    color: var(--faint);
  }
  .role {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    flex: 1;
    min-width: 0;
    color: var(--muted);
    font-size: 12px;
  }
  .error .role {
    color: var(--error);
  }
  .name {
    font-weight: 600;
    font-size: 15px;
    overflow-wrap: anywhere;
  }
  .detail {
    color: var(--muted);
    font-size: 12px;
    line-height: 16px;
    overflow-wrap: anywhere;
  }
  .error .detail {
    color: var(--error);
  }
  .add {
    align-items: center;
    justify-content: center;
    border-style: dashed;
    background: transparent;
    text-align: center;
  }
  .add-title {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    color: var(--accent);
    font-weight: 600;
  }
  .services-line {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-1) var(--space-4);
  }
  .roles {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .role-option {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    width: 100%;
    min-height: 48px;
    padding: 0 var(--space-2);
    border: 0;
    border-bottom: 1px solid var(--line);
    background: transparent;
    color: var(--text);
    text-align: left;
    cursor: pointer;
  }
  .role-option span {
    flex: 1;
  }
  .problem {
    color: var(--error);
    overflow-wrap: anywhere;
  }
  @media (min-width: 600px) {
    .grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
  @media (min-width: 1200px) {
    .grid {
      grid-template-columns: repeat(3, minmax(0, 1fr));
    }
  }
</style>
